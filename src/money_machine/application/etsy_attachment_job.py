"""Prepare and lease an attachment job for an already confirmed private Etsy draft."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from money_machine.application.etsy_attachment_authorization import (
    EtsyAttachmentGrant,
    SignedEtsyAttachmentGrantReader,
)
from money_machine.application.etsy_attachments import (
    _BUYER_ROLES,  # pyright: ignore[reportPrivateUsage]
    JOB_TYPE,
    _load_bytes,  # pyright: ignore[reportPrivateUsage]
    _price,  # pyright: ignore[reportPrivateUsage]
)
from money_machine.application.real_draft_authority import DraftRunRefused
from money_machine.domain.enums import JobStatus
from money_machine.integrations.etsy.draft_client import fixture_hash
from money_machine.orchestration.idempotency import (
    derive_idempotency_key,
    get_latest_effect_attempt,
)
from money_machine.orchestration.leases import claim_ready_job
from money_machine.orchestration.successor_factory import SuccessorFactory
from money_machine.orchestration.transition_guard import require_job_transition
from money_machine.persistence import tables as t

_CREATE = "etsy.create_draft"
# D-0040 holds these identities even if a different run name is signed.
_HELD_PRODUCT = UUID("0403629f-54ec-5ea0-ab98-3714f2f3d419")
_HELD_WORKFLOW = UUID("d5dc559a-6b60-5e53-916f-6ccea9c7d4df")


def _draft_pins(grant: EtsyAttachmentGrant) -> dict[str, str]:
    return {
        "run_id": grant.run_id,
        "listing_version_id": str(grant.target.listing_version_id),
        "provider_shop_id": str(grant.target.shop.shop_id),
        "package_sha256": grant.package_sha256,
        "draft_sha256": fixture_hash(grant.target.spec),
    }


async def _require_source(
    db: AsyncSession, grant: EtsyAttachmentGrant, job_id: UUID, run_id: UUID | None = None
) -> t.Job:
    """Only successful, leased producers in the same private workflow qualify."""
    stmt = (
        select(t.Job, t.AgentRun)
        .join(t.AgentRun, t.AgentRun.job_id == t.Job.id)
        .where(
            t.Job.id == job_id,
            t.Job.workflow_id == grant.workflow_id,
            t.Job.object_id == grant.target.spec.product_id,
            t.Job.status == "SUCCEEDED",
            t.Job.allowed_mode == "draft",
            t.AgentRun.agent_id == t.Job.owner_agent_id,
            t.AgentRun.status == "SUCCESS",
            t.AgentRun.completed_at >= t.AgentRun.started_at,
            t.AgentRun.job_attempt == t.Job.attempt,
            t.AgentRun.lease_owner != "",
        )
        .with_for_update()
    )
    if run_id is not None:
        stmt = stmt.where(t.AgentRun.id == run_id)
    rows = (await db.execute(stmt.limit(2))).all()
    if len(rows) != 1:
        raise DraftRunRefused("unproven_attachment_producer")
    job, run = rows[0]
    if (
        job.input.get("run_id") != grant.run_id
        or job.input.get("execution_kind") is not None
        or run.output.get("execution_kind") is not None
        or (run.model or "").casefold().startswith(("mock", "fake", "fixture"))
    ):
        raise DraftRunRefused("unproven_attachment_producer")
    return job


async def _confirmed_draft(db: AsyncSession, grant: EtsyAttachmentGrant) -> UUID:
    """A listing ID or a fixture marker alone cannot prove provider creation."""
    product = grant.target.spec.product_id
    draft_id = SuccessorFactory.derive_product_job_id(product, "DraftListingJob")
    key = derive_idempotency_key(
        job_type="DraftListingJob",
        workflow_id=grant.workflow_id,
        object_id=product,
        operation=_CREATE,
    )
    record = await db.scalar(
        select(t.IdempotencyRecord)
        .where(t.IdempotencyRecord.idempotency_key == key)
        .with_for_update()
    )
    latest = await get_latest_effect_attempt(db, idempotency_key=key)
    receipts = (
        await db.scalars(select(t.Receipt).where(t.Receipt.idempotency_key == key).limit(2))
    ).all()
    listing_id = str(grant.target.listing_id)
    if (
        record is None
        or record.completed_at is None
        or record.job_id != draft_id
        or record.operation != _CREATE
        or record.side_effect_class != "EXTERNAL_WRITE"
        or latest is None
        or latest.job_id != draft_id
        or latest.agent_run_id is None
        or latest.provider != "etsy"
        or latest.operation != _CREATE
        or latest.effect_state != "CONFIRMED"
        or latest.provider_object_id != listing_id
        or len(receipts) != 1
    ):
        raise DraftRunRefused("unconfirmed_etsy_draft")
    receipt = receipts[0]
    if (
        receipt.job_id != draft_id
        or receipt.provider != "etsy"
        or receipt.operation != _CREATE
        or receipt.side_effect_class != "EXTERNAL_WRITE"
        or receipt.autonomy_mode != "draft"
        or receipt.effect_state != "CONFIRMED"
        or receipt.provider_object_id != listing_id
        or receipt.safe_detail.get("provenance") != "real_provider_readback"
        or receipt.safe_detail.get("scope") != "one_private_product_etsy_draft"
        or receipt.safe_detail.get("run_id") != grant.run_id
        or receipt.safe_detail.get("product_id") != str(product)
        or receipt.safe_detail.get("agent_run_id") != str(latest.agent_run_id)
    ):
        raise DraftRunRefused("unproven_etsy_draft_receipt")
    draft = await _require_source(db, grant, draft_id, latest.agent_run_id)
    if (
        draft.job_type != "DraftListingJob"
        or draft.owner_agent_id != "A13"
        or draft.idempotency_key != f"DraftListingJob:{product}"
        or draft.object_type != "Product"
        or draft.side_effect_class != "EXTERNAL_WRITE"
        or draft.retry_class != "RECONCILE_FIRST"
        or any(draft.input.get(k) != v for k, v in _draft_pins(grant).items())
    ):
        raise DraftRunRefused("attachment_draft_scope")
    return draft.id


async def _validate_package(db: AsyncSession, grant: EtsyAttachmentGrant, root: Path) -> None:
    target = grant.target
    if grant.workflow_id == _HELD_WORKFLOW or target.spec.product_id == _HELD_PRODUCT:
        raise DraftRunRefused("held_attachment_scope")
    # Lock the listing before checking for newer versions and duplicate jobs.
    row = (
        await db.execute(
            select(t.ListingVersion, t.ProductSpec, t.Product)
            .select_from(t.ListingVersion)
            .join(t.EtsyListing, t.EtsyListing.id == t.ListingVersion.listing_id)
            .join(t.Product, t.Product.id == t.EtsyListing.product_id)
            .join(t.ProductSpec, t.ProductSpec.id == t.ListingVersion.spec_id)
            .join(t.Shop, t.Shop.id == t.EtsyListing.shop_id)
            .join(t.WorkflowRun, t.WorkflowRun.id == t.Product.workflow_id)
            .where(
                t.WorkflowRun.id == grant.workflow_id,
                t.WorkflowRun.shop_id == t.Shop.id,
                t.WorkflowRun.workflow_type == f"RealProductDraft:{grant.run_id}",
                t.WorkflowRun.completed_at.is_(None),
                t.WorkflowRun.product_state.in_(("DRAFTING", "DRAFT_READY")),
                t.Shop.active,
                t.Shop.deactivated_at.is_(None),
                t.Shop.connection_state == "CONNECTED",
                t.Shop.name == target.shop.shop_name,
                t.Shop.provider_shop_id == str(target.shop.shop_id),
                t.Product.active,
                t.Product.shop_id == t.Shop.id,
                t.Product.deactivated_at.is_(None),
                t.Product.id == target.spec.product_id,
                t.ProductSpec.workflow_id == grant.workflow_id,
                t.ProductSpec.product_id == t.Product.id,
                t.ProductSpec.version == target.spec.spec_version,
                t.EtsyListing.provider_listing_id == str(target.listing_id),
                t.EtsyListing.listing_state == "DRAFT",
                t.EtsyListing.published_at.is_(None),
                t.EtsyListing.deactivated_at.is_(None),
                t.ListingVersion.id == target.listing_version_id,
                t.ListingVersion.product_id == t.Product.id,
                t.ListingVersion.package_sha256 == grant.package_sha256,
                t.ListingVersion.digital_product,
                t.ListingVersion.title == target.spec.title,
                t.ListingVersion.quantity == target.spec.quantity,
                t.ListingVersion.price == _price(target.spec.price),
            )
            .with_for_update()
        )
    ).one_or_none()
    if row is None:
        raise DraftRunRefused("attachment_package_scope")
    version, spec, product = row
    if await db.scalar(
        select(t.ListingVersion.id).where(
            t.ListingVersion.listing_id == version.listing_id,
            t.ListingVersion.listing_version > version.listing_version,
        )
    ):
        raise DraftRunRefused("stale_listing_version")
    await _require_source(db, grant, spec.producing_job_id, spec.producing_agent_run_id)
    if product.producing_job_id != spec.producing_job_id:
        await _require_source(db, grant, product.producing_job_id)
    await _require_source(db, grant, version.producing_job_id)
    member = t.ListingVersionArtifact
    rows = (
        await db.execute(
            select(member.role, t.Artifact)
            .join(t.Artifact, t.Artifact.id == member.artifact_id)
            .where(member.listing_version_id == version.id, member.role.in_(_BUYER_ROLES))
            .order_by(member.role, member.ordinal)
            .with_for_update()
        )
    ).all()
    if len(rows) != len(grant.manifest.files) or rows[0].role != "delivery_pdf":
        raise DraftRunRefused("attachment_membership")
    for (role, artifact), file in zip(rows, grant.manifest.files, strict=True):
        reference = Path(artifact.storage_reference)
        if (
            artifact.sensitivity == "DENIED"
            or artifact.media_type != "application/pdf"
            or artifact.logical_role != role
            or artifact.retention_class in {"fixture", "simulation"}
            or reference.name != file.filename
            or artifact.byte_size != file.size_bytes
            or artifact.sha256 != file.sha256
        ):
            raise DraftRunRefused("attachment_artifact_scope")
        await _require_source(db, grant, artifact.producing_job_id, artifact.producing_agent_run_id)
        _load_bytes(root, reference, file)


@dataclass(frozen=True, slots=True)
class EtsyAttachmentJobs:
    factory: async_sessionmaker[AsyncSession]
    reader: SignedEtsyAttachmentGrantReader
    artifact_root: Path

    async def prepare(self, job_id: UUID) -> t.Job:
        """Idempotently prepare only the job named by the active signed slot."""
        return await self._admit(job_id, None, timedelta())

    async def claim(
        self, job_id: UUID, lease_owner: str, *, duration: timedelta = timedelta(minutes=5)
    ) -> t.Job:
        if not lease_owner.strip() or len(lease_owner) > 100 or duration <= timedelta():
            raise DraftRunRefused("attachment_lease_scope")
        return await self._admit(job_id, lease_owner, duration)

    async def _admit(self, job_id: UUID, owner: str | None, duration: timedelta) -> t.Job:
        grant = self.reader.current(job_id)
        target = grant.target
        key = f"{JOB_TYPE}:{target.shop.shop_id}:{target.listing_id}"
        async with self.factory() as db, db.begin():
            await _validate_package(db, grant, self.artifact_root)
            draft_id = await _confirmed_draft(db, grant)
            pins = {
                **_draft_pins(grant),
                "provider_listing_id": str(target.listing_id),
                "owner_user_id": str(target.shop.owner_user_id),
                "draft_job_id": str(draft_id),
                "attachment_manifest_sha256": grant.manifest.sha256,
            }
            matches = (
                await db.scalars(
                    select(t.Job)
                    .where(
                        or_(
                            t.Job.id == job_id,
                            t.Job.idempotency_key == key,
                            and_(
                                t.Job.job_type == JOB_TYPE,
                                t.Job.input["provider_listing_id"].astext == str(target.listing_id),
                            ),
                        )
                    )
                    .limit(2)
                    .with_for_update()
                )
            ).all()
            now = datetime.now(UTC)
            if not matches and owner is None:
                require_job_transition(JobStatus.PENDING, JobStatus.READY)
                job = t.Job(
                    id=job_id,
                    workflow_id=grant.workflow_id,
                    job_type=JOB_TYPE,
                    owner_agent_id="A13",
                    status="READY",
                    object_type="Product",
                    object_id=target.spec.product_id,
                    allowed_mode="draft",
                    side_effect_class="EXTERNAL_WRITE",
                    retry_class="RECONCILE_FIRST",
                    scheduled_at=now,
                    idempotency_key=key,
                    input=pins,
                )
                db.add(job)
                await db.flush()
            elif len(matches) == 1:
                job = matches[0]
                if (
                    job.id != job_id
                    or job.workflow_id != grant.workflow_id
                    or job.job_type != JOB_TYPE
                    or job.idempotency_key != key
                    or job.input != pins
                    or job.owner_agent_id != "A13"
                    or job.object_type != "Product"
                    or job.object_id != target.spec.product_id
                    or job.allowed_mode != "draft"
                    or job.side_effect_class != "EXTERNAL_WRITE"
                    or job.retry_class != "RECONCILE_FIRST"
                    or job.status != "READY"
                    or job.lease_owner is not None
                    or job.lease_expires_at is not None
                    or job.attempt >= job.max_attempts
                ):
                    raise DraftRunRefused("attachment_job_conflict")
            else:
                raise DraftRunRefused("attachment_job_missing_or_ambiguous")
            if owner is not None and (
                now >= grant.expires_at
                or await claim_ready_job(
                    db,
                    worker_id=owner,
                    now=now,
                    lease_duration=min(duration, grant.expires_at - now),
                    eligibility=and_(t.Job.id == job_id, t.Job.job_type == JOB_TYPE),
                )
                is None
            ):
                raise DraftRunRefused("attachment_claim_refused")
            if self.reader.current(job_id) != grant:
                raise DraftRunRefused("attachment_grant_changed")
            return job
