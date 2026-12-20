import asyncio
import json
from base64 import b64encode
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Never

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from money_machine.application import etsy_attachment_authorization as auth
from money_machine.application import etsy_attachments as attachments
from money_machine.application.etsy_attachment_settlement import MANIFEST_OPERATION
from money_machine.application.real_draft_authority import DraftRunRefused
from money_machine.application.real_draft_effects import DraftEffectUncertain, SqlDraftEffects
from money_machine.cli import etsy_attachments as cli
from money_machine.config.runtime import DatabaseSettings
from money_machine.config.settings import RuntimeEnvironment
from money_machine.integrations.etsy.api_adapter import (
    AttachmentReceipt,
    DraftTarget,
    EtsyAPIAdapter,
    ListingFile,
)
from money_machine.integrations.etsy.attachment_manifest import AttachmentManifest
from money_machine.orchestration.leases import reclaim_expired_leases
from money_machine.persistence import tables as t
from tests.integration.test_etsy_attachments import OWNER, PACKAGE_SHA, Case
from tests.integration.test_etsy_attachments import case as case


@pytest.fixture
async def grant_reader(
    case: Case, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> auth.SignedEtsyAttachmentGrantReader:
    async with case.runtime.factory() as db:
        job = await db.get_one(t.Job, case.job_id)
    now = datetime.now(UTC)
    grant = auth.EtsyAttachmentGrant(
        job_id=job.id,
        workflow_id=job.workflow_id,
        run_id="etsy-attachments-test",
        package_sha256=PACKAGE_SHA,
        target=case.runtime.target,
        manifest=case.manifest,
        mode="draft",
        operations=("etsy.read_draft", "etsy.upload_file"),
        budget_microusd=0,
        valid_from=now - timedelta(minutes=1),
        expires_at=now + timedelta(minutes=1),
    )
    key = Ed25519PrivateKey.generate()
    payload = grant.model_dump_json().encode()
    signature = key.sign(b"money-machine:etsy:attachment-grant:v1\x00" + payload)
    envelope = json.dumps(
        {"payload": b64encode(payload).decode(), "signature": b64encode(signature).decode()}
    ).encode()

    def read_envelope(_: Path) -> bytes:
        return envelope

    monkeypatch.setattr(auth, "_read_active_envelope", read_envelope)
    return auth.SignedEtsyAttachmentGrantReader(tmp_path, key.public_key())


@pytest.fixture
def signed_runtime(
    case: Case, grant_reader: auth.SignedEtsyAttachmentGrantReader
) -> attachments.EtsyAttachmentRuntime:
    return replace(
        case.runtime,
        authorize=grant_reader.authorizer(grant_reader.current(case.job_id)),
        settle_on_attach=True,
    )


async def _expire(case: Case, *, reclaim: bool) -> None:
    now = datetime.now(UTC)
    async with case.runtime.factory() as db, db.begin():
        job = await db.get_one(t.Job, case.job_id)
        job.lease_expires_at = now - timedelta(seconds=1)
        if reclaim:
            await db.flush()
            assert [row.id for row in await reclaim_expired_leases(db, now=now)] == [job.id]


async def _assert_unsettled(case: Case, status: str) -> None:
    async with case.runtime.factory() as db:
        job = await db.get_one(t.Job, case.job_id)
        assert job.status == status
        assert (
            await db.scalar(
                select(t.IdempotencyRecord).where(
                    t.IdempotencyRecord.idempotency_key == job.idempotency_key
                )
            )
            is None
        )


async def test_configured_cli_finishes_the_job(
    case: Case,
    grant_reader: auth.SignedEtsyAttachmentGrantReader,
    engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def create_test_engine(_: DatabaseSettings) -> AsyncEngine:
        return engine

    monkeypatch.setattr(
        cli,
        "load_runtime_settings",
        lambda: SimpleNamespace(
            environment=RuntimeEnvironment.PRODUCTION,
            database=None,
            storage=SimpleNamespace(artifact_root=case.runtime.artifact_root),
        ),
    )
    monkeypatch.setattr(cli, "create_engine", create_test_engine)
    monkeypatch.setenv("MONEY_MACHINE_ETSY_GRANT_DIRECTORY", str(grant_reader.directory))
    monkeypatch.setenv(
        "MONEY_MACHINE_ETSY_OWNER_PUBLIC_KEY",
        grant_reader.owner_public_key.public_bytes_raw().hex(),
    )
    monkeypatch.setenv("MONEY_MACHINE_ETSY_KEYSTRING", "synthetic")
    monkeypatch.setenv("MONEY_MACHINE_ETSY_SHARED_SECRET", "fixture")
    monkeypatch.setenv("MONEY_MACHINE_ETSY_ACCESS_TOKEN", "5.synthetic")

    def runtime(
        *,
        factory: async_sessionmaker[AsyncSession],
        target: DraftTarget,
        artifact_root: Path,
        keystring: str,
        shared_secret: str,
        access_token: str,
        authorize: attachments.Authorize,
        mode: str,
        settle_on_attach: bool,
    ) -> attachments.EtsyAttachmentRuntime:
        return attachments.EtsyAttachmentRuntime(
            factory,
            target,
            artifact_root,
            keystring,
            shared_secret,
            access_token,
            authorize=authorize,
            mode=mode,
            transport=httpx.MockTransport(case.remote.respond),
            settle_on_attach=settle_on_attach,
        )

    monkeypatch.setattr(cli, "EtsyAttachmentRuntime", runtime)
    await engine.dispose()
    args = ["--mode", "draft", "--job-id", str(case.job_id)]
    assert await asyncio.to_thread(cli.main, [*args, "--lease-owner", OWNER]) == 0
    first = json.loads(capsys.readouterr().out)
    assert await asyncio.to_thread(cli.main, [*args, "--recover"]) == 0
    assert json.loads(capsys.readouterr().out) == first
    assert first["listing_file_ids"] == [31, 32]
    assert case.remote.posts == 2
    async with case.runtime.factory() as db:
        job = await db.get_one(t.Job, case.job_id)
        assert job.status == "SUCCEEDED"
        assert job.lease_owner is job.lease_expires_at is job.heartbeat_at is None
        receipt = await db.scalar(
            select(t.Receipt).where(t.Receipt.idempotency_key == job.idempotency_key)
        )
        assert receipt is not None and receipt.operation == MANIFEST_OPERATION
        assert receipt.provider_object_id == "20"
        assert receipt.safe_detail["listing_file_ids"] == ["31", "32"]
        assert receipt.safe_detail["manifest_sha256"] == case.manifest.sha256
        assert receipt.safe_detail["provider_bytes_verified"] is False


@pytest.mark.parametrize("reclaim", [False, True])
async def test_crash_rolls_back_aggregate_and_signed_recovery_replays(
    case: Case,
    signed_runtime: attachments.EtsyAttachmentRuntime,
    monkeypatch: pytest.MonkeyPatch,
    reclaim: bool,
) -> None:
    settle = attachments.settle_attachment_manifest

    async def crash(
        session: AsyncSession,
        job: t.Job,
        manifest: AttachmentManifest,
        known: dict[int, str],
        *,
        lease_owner: str | None,
        recover: bool,
    ) -> Never:
        await settle(session, job, manifest, known, lease_owner=lease_owner, recover=recover)
        raise RuntimeError("synthetic interruption before commit")

    with monkeypatch.context() as patch:
        patch.setattr(attachments, "settle_attachment_manifest", crash)
        with pytest.raises(RuntimeError, match="synthetic interruption"):
            await signed_runtime.attach(case.job_id, OWNER)

    await _assert_unsettled(case, "RUNNING")
    with pytest.raises(DraftRunRefused, match="attachment_job_or_listing_scope"):
        await signed_runtime.recover(case.job_id)
    await _expire(case, reclaim=reclaim)
    case.remote.requests.clear()
    first = await signed_runtime.recover(case.job_id)
    assert await signed_runtime.recover(case.job_id) == first
    assert [receipt.file.listing_file_id for receipt in first] == [31, 32]
    assert case.remote.requests and {request.method for request in case.remote.requests} == {"GET"}
    async with case.runtime.factory() as db:
        job = await db.get_one(t.Job, case.job_id)
        assert job.status == "SUCCEEDED"
        assert job.lease_owner is job.lease_expires_at is job.heartbeat_at is None
        assert len((await db.scalars(select(t.Receipt))).all()) == 3


@pytest.mark.parametrize("unknown", [False, True])
async def test_recovery_refuses_partial_or_unknown_manifest(
    case: Case,
    signed_runtime: attachments.EtsyAttachmentRuntime,
    monkeypatch: pytest.MonkeyPatch,
    unknown: bool,
) -> None:
    upload = EtsyAPIAdapter.upload_attachment

    async def interrupt_second(
        self: EtsyAPIAdapter,
        target: DraftTarget,
        manifest: AttachmentManifest,
        filename: str,
        data: bytes,
        *,
        effects: SqlDraftEffects,
    ) -> AttachmentReceipt:
        if filename == manifest.files[1].filename:
            raise RuntimeError("interrupted after first confirmation")
        return await upload(self, target, manifest, filename, data, effects=effects)

    if unknown:
        case.remote.lost_response = True
        with pytest.raises(DraftEffectUncertain):
            await signed_runtime.attach(case.job_id, OWNER)
    else:
        monkeypatch.setattr(EtsyAPIAdapter, "upload_attachment", interrupt_second)
        with pytest.raises(RuntimeError, match="interrupted after first confirmation"):
            await signed_runtime.attach(case.job_id, OWNER)
    await _expire(case, reclaim=True)
    case.remote.requests.clear()
    reason = "unresolved_attachment_attempt" if unknown else "attachment_sql_confirmation"
    with pytest.raises(DraftRunRefused, match=reason):
        await signed_runtime.recover(case.job_id)
    assert case.remote.posts == 1
    assert case.remote.requests and {request.method for request in case.remote.requests} == {"GET"}
    await _assert_unsettled(case, "UNCERTAIN_EXTERNAL_EFFECT")


async def test_settlement_refuses_replaced_attempt_after_final_read(
    case: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    await case.runtime.attach(case.job_id, OWNER)
    read = EtsyAPIAdapter.read_listing_files

    remaining_reads = 5  # Inventory and per-rank replay for both files, then final inventory.

    async def replace_attempt_after_read(
        self: EtsyAPIAdapter, target: DraftTarget
    ) -> tuple[ListingFile, ...]:
        nonlocal remaining_reads
        files = await read(self, target)
        remaining_reads -= 1
        if remaining_reads == 0:
            async with case.runtime.factory() as db, db.begin():
                job = await db.get_one(t.Job, case.job_id)
                job.attempt += 1
        return files

    monkeypatch.setattr(EtsyAPIAdapter, "read_listing_files", replace_attempt_after_read)
    with pytest.raises(DraftRunRefused, match="attachment_binding_changed"):
        await replace(case.runtime, settle_on_attach=True).attach(case.job_id, OWNER)
    assert case.remote.posts == 2
    await _assert_unsettled(case, "RUNNING")
