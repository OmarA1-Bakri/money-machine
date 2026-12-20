"""Synthetic PostgreSQL evidence only. No Etsy client, production data or credentials."""

import asyncio
import json
from base64 import b64encode
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from money_machine.application import etsy_attachment_authorization as auth
from money_machine.application.etsy_attachment_job import EtsyAttachmentJobs
from money_machine.application.etsy_attachments import JOB_TYPE
from money_machine.application.real_draft_authority import DraftRunRefused
from money_machine.cli import etsy_attachment_job as cli
from money_machine.config.runtime import DatabaseSettings, RuntimeSettings
from money_machine.config.settings import RuntimeEnvironment
from money_machine.domain.enums import SideEffectClass
from money_machine.integrations.etsy.api_adapter import DraftTarget, ShopIdentity
from money_machine.integrations.etsy.attachment_manifest import Attachment, AttachmentManifest
from money_machine.integrations.etsy.draft_client import DraftSpec, fixture_hash
from money_machine.orchestration.idempotency import (
    derive_idempotency_key,
    mark_idempotency_completed,
    record_effect_attempt,
    record_receipt,
    reserve_idempotency_key,
)
from money_machine.orchestration.successor_factory import SuccessorFactory
from money_machine.persistence import tables as t

RUN = "attachment-preparation-test"
PACKAGE = "a" * 64
CREATE = "etsy.create_draft"


@dataclass
class Draft:
    jobs: EtsyAttachmentJobs
    grant: auth.EtsyAttachmentGrant
    signer: Ed25519PrivateKey
    draft_id: UUID
    delivery_id: UUID
    key: str

    def sign(self, grant: auth.EtsyAttachmentGrant) -> None:
        payload = grant.model_dump_json().encode()
        signature = self.signer.sign(b"money-machine:etsy:attachment-grant:v1\x00" + payload)
        (self.jobs.reader.directory / "active-grant.json").write_text(
            json.dumps(
                {"payload": b64encode(payload).decode(), "signature": b64encode(signature).decode()}
            )
        )

    async def attachments(self) -> list[t.Job]:
        async with self.jobs.factory() as db:
            return list(await db.scalars(select(t.Job).where(t.Job.job_type == JOB_TYPE)))


@pytest.fixture
async def draft(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> Draft:
    now = datetime.now(UTC)
    product, version, workflow = uuid4(), uuid4(), uuid4()
    target = DraftTarget(
        ShopIdentity(10, 5, "QuietlyBuiltStudio"),
        DraftSpec(product, 1, 10, "Guide", "Copy", "4.00", 999, "i_did", "2020_2026", 9),
        20,
        version,
    )
    data = b"%PDF-synthetic"
    root = tmp_path / "runtime" / "artifacts"
    root.mkdir(parents=True)
    (root / "guide.pdf").write_bytes(data)
    file = Attachment("guide.pdf", len(data), sha256(data).hexdigest())
    grant = auth.EtsyAttachmentGrant(
        job_id=uuid4(),
        workflow_id=workflow,
        run_id=RUN,
        target=target,
        package_sha256=PACKAGE,
        manifest=AttachmentManifest(product, version, 10, 20, (file,)),
        mode="draft",
        operations=("etsy.read_draft", "etsy.upload_file"),
        budget_microusd=0,
        valid_from=now - timedelta(minutes=1),
        expires_at=now + timedelta(minutes=10),
    )
    signer = Ed25519PrivateKey.generate()
    reader = auth.SignedEtsyAttachmentGrantReader(tmp_path, signer.public_key())

    def read(directory: Path) -> bytes:
        return (directory / "active-grant.json").read_bytes()

    monkeypatch.setattr(auth, "_read_active_envelope", read)
    draft_id = SuccessorFactory.derive_product_job_id(product, "DraftListingJob")
    key = derive_idempotency_key(
        job_type="DraftListingJob", workflow_id=workflow, object_id=product, operation=CREATE
    )
    case = Draft(
        EtsyAttachmentJobs(session_factory, reader, root), grant, signer, draft_id, uuid4(), key
    )
    case.sign(grant)
    async with session_factory() as db, db.begin():
        shop = t.Shop(
            name=target.shop.shop_name, provider_shop_id="10", connection_state="CONNECTED"
        )
        prompt = t.PromptVersion(
            prompt_reference="test", version=1, sha256="b" * 64, source_path="test"
        )
        db.add_all([shop, prompt])
        await db.flush()
        db.add(
            t.WorkflowRun(
                id=workflow,
                shop_id=shop.id,
                workflow_type=f"RealProductDraft:{RUN}",
                workflow_version=1,
                product_state="DRAFT_READY",
            )
        )
        await db.flush()
        strategy_id = uuid4()
        runs: dict[str, UUID] = {}
        for jid, kind, agent in (
            (strategy_id, "ProductStrategyJob", "A05"),
            (case.delivery_id, "DeliveryBuildJob", "A11"),
            (draft_id, "DraftListingJob", "A13"),
        ):
            definition = t.AgentDefinition(
                agent_id=agent,
                name=kind,
                implementation_version=1,
                contract_version=1,
                default_side_effect_class="NONE",
                default_retry_class="SAFE",
                timeout_seconds=60,
            )
            db.add(definition)
            db.add(
                t.Job(
                    id=jid,
                    workflow_id=workflow,
                    job_type=kind,
                    owner_agent_id=agent,
                    status="SUCCEEDED",
                    object_type="Product",
                    object_id=product,
                    allowed_mode="draft",
                    side_effect_class="EXTERNAL_WRITE" if jid == draft_id else "NONE",
                    retry_class="RECONCILE_FIRST" if jid == draft_id else "SAFE",
                    scheduled_at=now,
                    idempotency_key=f"{kind}:{product}",
                    input={
                        "run_id": RUN,
                        "listing_version_id": str(version),
                        "provider_shop_id": "10",
                        "draft_sha256": fixture_hash(target.spec),
                        "package_sha256": PACKAGE,
                    },
                )
            )
            await db.flush()
            runs[agent] = uuid4()
            db.add(
                t.AgentRun(
                    id=runs[agent],
                    job_id=jid,
                    agent_definition_id=definition.id,
                    agent_id=agent,
                    agent_definition_version=1,
                    prompt_version_id=prompt.id,
                    prompt_reference=prompt.prompt_reference,
                    prompt_sha256=prompt.sha256,
                    status="SUCCESS",
                    started_at=now,
                    completed_at=now,
                    job_attempt=0,
                    lease_owner="producer",
                )
            )
        db.add(
            t.Product(
                id=product,
                shop_id=shop.id,
                workflow_id=workflow,
                producing_job_id=strategy_id,
                identity="Guide",
                base_category="Guides",
                working_title="Guide",
            )
        )
        await db.flush()
        spec = t.ProductSpec(
            product_id=product,
            workflow_id=workflow,
            version=1,
            producing_job_id=strategy_id,
            producing_agent_run_id=runs["A05"],
            identity="Guide",
            base_category="Guides",
            buyer_problem="Guide",
            title="Guide",
            tier="BASE",
            real_price=Decimal("4"),
            anchor_price=Decimal("4"),
            currency="GBP",
            experiment_plan="test",
            concept_fingerprint="c" * 64,
            rule_version="v1",
        )
        listing = t.EtsyListing(shop_id=shop.id, product_id=product, provider_listing_id="20")
        artifact = t.Artifact(
            logical_role="delivery_pdf",
            media_type="application/pdf",
            sha256=file.sha256,
            byte_size=file.size_bytes,
            storage_reference=file.filename,
            retention_class="delivery",
            producing_job_id=case.delivery_id,
            producing_agent_run_id=runs["A11"],
        )
        db.add_all([spec, listing, artifact])
        await db.flush()
        db.add(
            t.ListingVersion(
                id=version,
                listing_id=listing.id,
                product_id=product,
                spec_id=spec.id,
                producing_job_id=case.delivery_id,
                listing_version=1,
                title="Guide",
                quantity=999,
                price=Decimal("4"),
                anchor_price=Decimal("4"),
                currency="GBP",
                rule_version="v1",
                package_sha256=PACKAGE,
            )
        )
        await db.flush()
        db.add(
            t.ListingVersionArtifact(
                listing_version_id=version, artifact_id=artifact.id, role="delivery_pdf"
            )
        )
        await reserve_idempotency_key(
            db,
            idempotency_key=key,
            job_id=draft_id,
            operation=CREATE,
            side_effect_class=SideEffectClass.EXTERNAL_WRITE,
        )
        await record_effect_attempt(
            db,
            idempotency_key=key,
            job_id=draft_id,
            agent_run_id=runs["A13"],
            provider="etsy",
            operation=CREATE,
            effect_state="CONFIRMED",
            provider_object_id="20",
            reconciliation_attempt=0,
        )
        await record_receipt(
            db,
            idempotency_key=key,
            job_id=draft_id,
            provider="etsy",
            operation=CREATE,
            side_effect_class=SideEffectClass.EXTERNAL_WRITE,
            autonomy_mode="draft",
            effect_state="CONFIRMED",
            provider_object_id="20",
            safe_detail={
                "run_id": RUN,
                "product_id": str(product),
                "agent_run_id": str(runs["A13"]),
                "scope": "one_private_product_etsy_draft",
                "provenance": getattr(request, "param", "real_provider_readback"),
            },
        )
        await mark_idempotency_completed(db, idempotency_key=key)
    return case


async def test_exact_preparation_and_exclusive_claim(draft: Draft) -> None:
    grant, jobs = draft.grant, draft.jobs
    first, second = await asyncio.gather(jobs.prepare(grant.job_id), jobs.prepare(grant.job_id))
    assert first.id == second.id == grant.job_id
    assert first.status == second.status == "READY"
    assert first.input["attachment_manifest_sha256"] == grant.manifest.sha256
    assert first.input["draft_sha256"] == fixture_hash(grant.target.spec)
    assert first.allowed_mode == "draft" and first.owner_agent_id == "A13"
    results = await asyncio.gather(
        jobs.claim(grant.job_id, "one"), jobs.claim(grant.job_id, "two"), return_exceptions=True
    )
    assert sum(isinstance(r, DraftRunRefused) for r in results) == 1
    assert sum(isinstance(r, t.Job) for r in results) == 1
    [row] = await draft.attachments()
    assert row.status == "RUNNING" and row.lease_owner in {"one", "two"}
    assert row.lease_expires_at and datetime.now(UTC) < row.lease_expires_at <= grant.expires_at
    with pytest.raises(DraftRunRefused):
        await jobs.claim(grant.job_id, row.lease_owner)
    async with jobs.factory() as db:
        assert (await db.scalars(select(t.Receipt.operation))).all() == [CREATE]
        assert (await db.scalars(select(t.IdempotencyRecord.operation))).all() == [CREATE]


@pytest.mark.parametrize("draft", ["fixture", None], indirect=True)
async def test_unproven_readback_is_refused(draft: Draft) -> None:
    with pytest.raises(DraftRunRefused):
        await draft.jobs.prepare(draft.grant.job_id)
    assert not await draft.attachments()


async def test_refuse_grant_mismatch_and_historical_hold(draft: Draft) -> None:
    g = draft.grant
    changed = replace(g.target, spec=replace(g.target.spec, description="different"))
    for fields in (
        {"run_id": "20261021T184946Z"},
        {"workflow_id": uuid4()},
        {"package_sha256": "d" * 64},
        {"target": changed},
        {"expires_at": datetime.now(UTC) - timedelta(seconds=1)},
        {"manifest": replace(g.manifest, files=(replace(g.manifest.files[0], sha256="e" * 64),))},
    ):
        draft.sign(g.model_copy(update=fields))
        with pytest.raises((PermissionError, DraftRunRefused)):
            await draft.jobs.prepare(g.job_id)
    assert not await draft.attachments()


async def test_claim_requires_preparation_and_rechecks_bytes_and_provenance(draft: Draft) -> None:
    jobs, grant = draft.jobs, draft.grant
    with pytest.raises(DraftRunRefused):
        await jobs.claim(grant.job_id, "one")
    await jobs.prepare(grant.job_id)
    other = grant.model_copy(update={"job_id": uuid4()})
    draft.sign(other)
    with pytest.raises(DraftRunRefused):
        await jobs.prepare(other.job_id)
    with pytest.raises(PermissionError):
        await jobs.claim(grant.job_id, "one")
    draft.sign(grant)
    path = jobs.artifact_root / "guide.pdf"
    data = path.read_bytes()
    path.write_bytes(b"changed")
    with pytest.raises(DraftRunRefused):
        await jobs.claim(grant.job_id, "one")
    path.write_bytes(data)
    async with jobs.factory() as db, db.begin():
        producer = await db.get(t.Job, draft.delivery_id)
        assert producer
        producer.allowed_mode = "simulation"
    with pytest.raises(DraftRunRefused):
        await jobs.claim(grant.job_id, "one")
    [row] = await draft.attachments()
    assert row.status == "READY" and row.lease_owner is None


async def test_latest_unknown_overrides_old_receipt(draft: Draft) -> None:
    async with draft.jobs.factory() as db, db.begin():
        await record_effect_attempt(
            db,
            idempotency_key=draft.key,
            job_id=draft.draft_id,
            agent_run_id=None,
            provider="etsy",
            operation=CREATE,
            effect_state="UNKNOWN",
            provider_object_id=None,
            reconciliation_attempt=1,
        )
    with pytest.raises(DraftRunRefused, match="unconfirmed_etsy_draft"):
        await draft.jobs.prepare(draft.grant.job_id)
    assert not await draft.attachments()


async def test_revoked_slot_rolls_back_claim(draft: Draft, monkeypatch: pytest.MonkeyPatch) -> None:
    await draft.jobs.prepare(draft.grant.job_id)
    reads = 0

    def revoke(directory: Path) -> bytes:
        nonlocal reads
        reads += 1
        if reads > 1:
            raise PermissionError
        return (directory / "active-grant.json").read_bytes()

    monkeypatch.setattr(auth, "_read_active_envelope", revoke)
    with pytest.raises(PermissionError):
        await draft.jobs.claim(draft.grant.job_id, "worker")
    [job] = await draft.attachments()
    assert job.status == "READY" and job.lease_owner is None and job.lease_expires_at is None


async def test_cli_uses_signed_slot_and_only_local_database(
    draft: Draft,
    migrated_url: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    settings = RuntimeSettings(
        environment=RuntimeEnvironment.PRODUCTION, database=DatabaseSettings(url=migrated_url)
    )
    monkeypatch.setattr(cli, "load_runtime_settings", lambda: settings)
    monkeypatch.chdir(draft.jobs.reader.directory)
    monkeypatch.setenv("MONEY_MACHINE_ETSY_GRANT_DIRECTORY", str(draft.jobs.reader.directory))
    monkeypatch.setenv(
        "MONEY_MACHINE_ETSY_OWNER_PUBLIC_KEY", draft.signer.public_key().public_bytes_raw().hex()
    )
    common = ["--mode", "draft", "--job-id", str(draft.grant.job_id)]
    assert await asyncio.to_thread(cli.main, ["prepare", *common]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "READY"
    claim = ["claim", *common, "--lease-owner", "worker"]
    assert await asyncio.to_thread(cli.main, claim) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "RUNNING"
    assert await asyncio.to_thread(cli.main, claim) == 78
    assert capsys.readouterr().err.strip() == "etsy_attachment_job_refused"
