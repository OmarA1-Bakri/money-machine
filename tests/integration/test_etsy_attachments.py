import asyncio
import json
from base64 import b64encode
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from money_machine.application import etsy_attachment_authorization as auth
from money_machine.application.etsy_attachments import (
    JOB_TYPE,
    AttachmentScope,
    EtsyAttachmentRuntime,
)
from money_machine.application.real_draft_authority import DraftRunRefused
from money_machine.application.real_draft_effects import DraftEffectUncertain
from money_machine.integrations.etsy.api_adapter import (
    DraftTarget,
    EtsyAccess,
    EtsyAPIRefused,
    ShopIdentity,
)
from money_machine.integrations.etsy.attachment_manifest import Attachment, AttachmentManifest
from money_machine.integrations.etsy.draft_client import DraftSpec, draft_marker, fixture_hash
from money_machine.persistence import tables as t

BUYER_FILES = {"guide.pdf": b"%PDF-guide-fixture", "gift.pdf": b"%PDF-gift-fixture"}
OWNER = "attachment-worker"
PACKAGE_SHA = "a" * 64


class EtsyTransport:
    def __init__(self, target: DraftTarget) -> None:
        self.target = target
        self.requests: list[httpx.Request] = []
        self.files: list[dict[str, str | int]] = []
        self.posts = 0
        self.owner_id = target.shop.owner_user_id
        self.lost_response = False
        self.fail_read_after_upload = False
        self.sent = asyncio.Event()
        self.release: asyncio.Event | None = None

    async def respond(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        shop = {"shop_id": 10, "user_id": self.owner_id, "shop_name": self.target.shop.shop_name}
        spec = self.target.spec
        match request.url.path:
            case "/v3/application/users/me" | "/v3/application/shops/10":
                return httpx.Response(200, json=shop)
            case "/v3/application/shops/10/listings":
                draft = {
                    **shop,
                    "listing_id": 20,
                    "state": "draft",
                    "listing_type": "download",
                    "title": spec.title,
                    "description": f"{spec.description}\n{draft_marker(1, fixture_hash(spec))}",
                }
                return httpx.Response(200, json={"count": 1, "results": [draft]})
            case "/v3/application/shops/10/listings/20/files":
                if request.method == "GET":
                    if self.files and self.fail_read_after_upload:
                        return httpx.Response(503)
                    return httpx.Response(
                        200, json={"count": len(self.files), "results": self.files}
                    )
                assert request.method == "POST"
                name, content = tuple(BUYER_FILES.items())[self.posts]
                self.posts += 1
                body = await request.aread()
                assert b'filename="' + name.encode() + b'"' in body
                assert b"\r\n" + content + b"\r\n" in body
                row = {
                    "listing_file_id": 30 + self.posts,
                    "listing_id": 20,
                    "rank": self.posts,
                    "filename": name,
                    "size_bytes": len(content),
                }
                self.files.append(row)
                self.sent.set()
                if self.release is not None:
                    await asyncio.wait_for(self.release.wait(), 10)
                if self.lost_response:
                    raise httpx.ReadTimeout("synthetic timeout")
                return httpx.Response(201, json=row)
            case _:
                raise AssertionError(request.url.path)


@dataclass
class Case:
    runtime: EtsyAttachmentRuntime
    job_id: UUID
    manifest: AttachmentManifest
    remote: EtsyTransport
    authorized: list[EtsyAccess]


@pytest.fixture
async def case(session_factory: async_sessionmaker[AsyncSession], tmp_path: Path) -> Case:
    product, version, job_id = uuid4(), uuid4(), uuid4()
    now = datetime.now(UTC)
    target = DraftTarget(
        ShopIdentity(10, 5, "QuietlyBuiltStudio"),
        DraftSpec(product, 1, 10, "Guide", "Approved copy", "4.00", 999, "i_did", "2020_2026", 9),
        20,
        version,
    )
    manifest = AttachmentManifest(
        product,
        version,
        10,
        20,
        tuple(
            Attachment(name, len(data), sha256(data).hexdigest())
            for name, data in BUYER_FILES.items()
        ),
    )
    async with session_factory() as db, db.begin():
        shop = t.Shop(
            name=target.shop.shop_name, provider_shop_id="10", connection_state="CONNECTED"
        )
        definition = t.AgentDefinition(
            agent_id="A13",
            name="Etsy publishing",
            implementation_version=1,
            contract_version=1,
            default_side_effect_class="EXTERNAL_WRITE",
            default_retry_class="RECONCILE_FIRST",
            timeout_seconds=60,
        )
        prompt = t.PromptVersion(
            prompt_reference="fixture-etsy", version=1, sha256="b" * 64, source_path="fixture"
        )
        db.add_all([shop, definition, prompt])
        await db.flush()
        workflow = t.WorkflowRun(
            shop_id=shop.id, workflow_type="RealProductDraft", workflow_version=1
        )
        db.add(workflow)
        await db.flush()
        db.add(
            t.Job(
                id=job_id,
                workflow_id=workflow.id,
                job_type=JOB_TYPE,
                owner_agent_id="A13",
                status="RUNNING",
                object_type="Product",
                object_id=product,
                allowed_mode="draft",
                side_effect_class="EXTERNAL_WRITE",
                retry_class="RECONCILE_FIRST",
                lease_owner=OWNER,
                lease_expires_at=now + timedelta(minutes=10),
                scheduled_at=now,
                idempotency_key=str(job_id),
                input={
                    "run_id": "etsy-attachments-test",
                    "listing_version_id": str(version),
                    "provider_listing_id": "20",
                    "provider_shop_id": "10",
                    "package_sha256": PACKAGE_SHA,
                    "draft_sha256": fixture_hash(target.spec),
                    "attachment_manifest_sha256": manifest.sha256,
                },
            )
        )
        await db.flush()
        run = t.AgentRun(
            job_id=job_id,
            agent_definition_id=definition.id,
            agent_id="A13",
            agent_definition_version=1,
            prompt_version_id=prompt.id,
            prompt_reference=prompt.prompt_reference,
            prompt_sha256=prompt.sha256,
            status="SUCCESS",
            started_at=now,
            completed_at=now,
        )
        db.add(run)
        db.add(
            t.Product(
                id=product,
                shop_id=shop.id,
                workflow_id=workflow.id,
                producing_job_id=job_id,
                identity="Guide",
                base_category="Guides",
                working_title="Guide",
            )
        )
        await db.flush()
        spec = t.ProductSpec(
            product_id=product,
            workflow_id=workflow.id,
            version=1,
            producing_job_id=job_id,
            producing_agent_run_id=run.id,
            identity="Guide",
            base_category="Guides",
            buyer_problem="Need a guide",
            title="Guide",
            tier="BASE",
            real_price=Decimal("4"),
            anchor_price=Decimal("4"),
            currency="GBP",
            experiment_plan="Fixture",
            concept_fingerprint="c" * 64,
            rule_version="fixture",
        )
        listing = t.EtsyListing(shop_id=shop.id, product_id=product, provider_listing_id="20")
        db.add_all([spec, listing])
        await db.flush()
        db.add(
            t.ListingVersion(
                id=version,
                listing_id=listing.id,
                product_id=product,
                spec_id=spec.id,
                producing_job_id=job_id,
                listing_version=1,
                title=target.spec.title,
                quantity=999,
                price=Decimal("4"),
                anchor_price=Decimal("4"),
                currency="GBP",
                rule_version="fixture",
                package_sha256=PACKAGE_SHA,
            )
        )
        await db.flush()
        for file, role in zip(manifest.files, ("delivery_pdf", "free_gift_pdf"), strict=True):
            (tmp_path / file.filename).write_bytes(BUYER_FILES[file.filename])
            artifact = t.Artifact(
                logical_role=role,
                media_type="application/pdf",
                sha256=file.sha256,
                byte_size=file.size_bytes,
                storage_reference=file.filename,
                retention_class="fixture",
                producing_job_id=job_id,
                producing_agent_run_id=run.id,
            )
            db.add(artifact)
            await db.flush()
            db.add(
                t.ListingVersionArtifact(
                    listing_version_id=version, artifact_id=artifact.id, role=role
                )
            )
    authorized: list[EtsyAccess] = []

    async def authorize(scope: AttachmentScope, access: EtsyAccess) -> None:
        assert scope == AttachmentScope(
            job_id, workflow.id, "etsy-attachments-test", PACKAGE_SHA, manifest.sha256
        )
        assert access.draft == target and access.shop == target.shop
        authorized.append(access)

    remote = EtsyTransport(target)
    runtime = EtsyAttachmentRuntime(
        session_factory,
        target,
        tmp_path,
        "synthetic",
        "fixture",
        "5.synthetic",
        authorize=authorize,
        mode="draft",
        transport=httpx.MockTransport(remote.respond),
    )
    return Case(runtime, job_id, manifest, remote, authorized)


async def test_exact_uploads_replay_and_read_back_sql_receipts(case: Case) -> None:
    first = await case.runtime.attach(case.job_id, OWNER)
    assert await replace(case.runtime).attach(case.job_id, OWNER) == first
    assert case.remote.posts == 2
    assert [r.approved_sha256 for r in first] == [f.sha256 for f in case.manifest.files]
    assert all(not r.byte_verified for r in first)
    async with case.runtime.factory() as db:
        receipts = (
            await db.scalars(select(t.Receipt).order_by(t.Receipt.provider_object_id))
        ).all()
    assert [r.provider_object_id for r in receipts] == ["31", "32"]
    for rank, receipt in enumerate(receipts, 1):
        assert receipt.job_id == case.job_id and receipt.effect_state == "CONFIRMED"
        assert receipt.idempotency_key.endswith(f":etsy.upload_file:{case.manifest.sha256}:{rank}")


async def test_concurrent_invocation_cannot_post_again(case: Case) -> None:
    case.remote.release = asyncio.Event()
    original = asyncio.create_task(case.runtime.attach(case.job_id, OWNER))
    try:
        await asyncio.wait_for(case.remote.sent.wait(), 10)
        with pytest.raises(DraftRunRefused, match="draft_attachments_in_progress"):
            await replace(case.runtime).attach(case.job_id, OWNER)
    finally:
        case.remote.release.set()
        await original
    assert case.remote.posts == 2


async def test_timeout_without_id_never_adopts_metadata_or_resends(case: Case) -> None:
    case.remote.lost_response = True
    with pytest.raises(DraftEffectUncertain):
        await case.runtime.attach(case.job_id, OWNER)
    with pytest.raises(DraftRunRefused, match="unresolved_attachment_attempt"):
        await replace(case.runtime).attach(case.job_id, OWNER)
    assert case.remote.posts == 1
    async with case.runtime.factory() as db:
        assert await db.scalar(select(t.Receipt)) is None


async def test_accepted_id_reconciles_after_readback_timeout(case: Case) -> None:
    case.remote.fail_read_after_upload = True
    with pytest.raises(DraftEffectUncertain):
        await case.runtime.attach(case.job_id, OWNER)
    async with case.runtime.factory() as db:
        assert await db.scalar(select(t.Receipt)) is None
        assert "31" in (await db.scalars(select(t.EffectAttempt.provider_object_id))).all()
    case.remote.fail_read_after_upload = False
    receipts = await replace(case.runtime).attach(case.job_id, OWNER)
    assert [r.file.listing_file_id for r in receipts] == [31, 32]
    assert case.remote.posts == 2


@pytest.mark.parametrize("failure", ["bytes", "symlink", "approval", "version", "lease", "shop"])
async def test_bound_inputs_refuse_before_any_request(case: Case, failure: str) -> None:
    owner = OWNER
    if failure == "bytes":
        (case.runtime.artifact_root / "gift.pdf").write_bytes(b"x" * len(BUYER_FILES["gift.pdf"]))
    elif failure == "symlink":
        root = case.runtime.artifact_root
        (root / "gift.pdf").rename(root / "other.pdf")
        (root / "gift.pdf").symlink_to(root / "other.pdf")
    elif failure == "lease":
        owner = "wrong-owner"
    else:
        async with case.runtime.factory() as db, db.begin():
            if failure == "approval":
                job = await db.get_one(t.Job, case.job_id)
                job.input = {**job.input, "attachment_manifest_sha256": "d" * 64}
            elif failure == "version":
                version = await db.get_one(t.ListingVersion, case.runtime.target.listing_version_id)
                db.add(
                    t.ListingVersion(
                        listing_id=version.listing_id,
                        product_id=version.product_id,
                        spec_id=version.spec_id,
                        producing_job_id=case.job_id,
                        listing_version=2,
                        title=version.title,
                        quantity=version.quantity,
                        price=version.price,
                        anchor_price=version.anchor_price,
                        currency=version.currency,
                        rule_version=version.rule_version,
                        package_sha256="d" * 64,
                    )
                )
            else:
                shop = (await db.scalars(select(t.Shop))).one()
                shop.provider_shop_id = "11"
    with pytest.raises(DraftRunRefused):
        await case.runtime.attach(case.job_id, owner)
    assert case.remote.requests == []


async def test_provider_shop_disagreement_refuses_draft_calls(case: Case) -> None:
    case.remote.owner_id = 6
    with pytest.raises(EtsyAPIRefused, match="authenticated_shop"):
        await case.runtime.attach(case.job_id, OWNER)
    assert [request.url.path for request in case.remote.requests] == ["/v3/application/users/me"]


@pytest.mark.parametrize("failure", ["size", "new_id", "extra", "missing"])
async def test_restart_requires_complete_bound_metadata(case: Case, failure: str) -> None:
    await case.runtime.attach(case.job_id, OWNER)
    match failure:
        case "size":
            case.remote.files[0]["size_bytes"] = 83
        case "new_id":
            case.remote.files[0]["listing_file_id"] = 50
        case "extra":
            case.remote.files.append(
                {
                    "listing_file_id": 50,
                    "listing_id": 20,
                    "rank": 3,
                    "filename": "extra.pdf",
                    "size_bytes": 9,
                }
            )
        case _:
            case.remote.files.pop()
    with pytest.raises(DraftRunRefused, match=r"attachment_(inventory|metadata)"):
        await replace(case.runtime).attach(case.job_id, OWNER)
    assert case.remote.posts == 2


async def test_grant_checked_again_at_wire_boundary(case: Case) -> None:
    async def authorize(_scope: AttachmentScope, access: EtsyAccess) -> None:
        if access.operation == "etsy.upload_file" and access in case.authorized:
            raise DraftRunRefused("expired_or_revoked_grant")
        case.authorized.append(access)

    with pytest.raises(DraftRunRefused, match="expired_or_revoked_grant"):
        await replace(case.runtime, authorize=authorize).attach(case.job_id, OWNER)
    assert case.remote.requests and case.remote.posts == 0


async def test_signed_grant_revoked_during_final_binding_prevents_transport(
    case: Case, engine: AsyncEngine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime.now(UTC)
    async with case.runtime.factory() as db:
        job = await db.get_one(t.Job, case.job_id)
    grant = auth.EtsyAttachmentGrant(
        job_id=case.job_id,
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
    private_key = Ed25519PrivateKey.generate()
    payload = grant.model_dump_json().encode()
    signature = private_key.sign(b"money-machine:etsy:attachment-grant:v1\x00" + payload)
    slot = tmp_path / "active-grant.json"
    slot.write_text(
        json.dumps(
            {"payload": b64encode(payload).decode(), "signature": b64encode(signature).decode()}
        ),
        encoding="utf-8",
    )
    slot_reads = 0

    def read_slot(directory: Path) -> bytes:
        nonlocal slot_reads
        slot_reads += 1
        return (directory / slot.name).read_bytes()

    monkeypatch.setattr(auth, "_read_active_envelope", read_slot)
    monkeypatch.setattr(auth, "_now", lambda: now)
    reader = auth.SignedEtsyAttachmentGrantReader(tmp_path, private_key.public_key())
    runtime = replace(case.runtime, authorize=reader.authorizer(reader.current(case.job_id)))

    def revoke_during_binding(*_: object) -> None:
        if slot_reads == 2 and slot.exists():
            # The first SQL response after the pre-SQL grant check.
            slot.unlink()

    event.listen(engine.sync_engine, "after_cursor_execute", revoke_during_binding)
    with pytest.raises(DraftRunRefused, match="attachment_grant_refused"):
        await runtime.attach(case.job_id, OWNER)
    assert case.remote.requests == []
