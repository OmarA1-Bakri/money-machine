"""Record the verified attachment set and finish its canonical job atomically."""

from datetime import UTC, datetime
from typing import Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from money_machine.application.real_draft_authority import DraftRunRefused
from money_machine.domain.enums import JobStatus, SideEffectClass
from money_machine.integrations.etsy.attachment_manifest import AttachmentManifest
from money_machine.orchestration.idempotency import (
    get_idempotency_record,
    get_latest_effect_attempt,
    mark_idempotency_completed,
    record_effect_attempt,
    record_receipt,
    reserve_idempotency_key,
)
from money_machine.orchestration.transition_guard import require_job_transition
from money_machine.persistence import tables as t

MANIFEST_OPERATION: Final = "etsy.attachment_manifest"


def require_attachment_job(job: t.Job, *, lease_owner: str | None, recover: bool) -> JobStatus:
    status = JobStatus(job.status)
    expires = job.lease_expires_at
    now = datetime.now(UTC)
    if recover:
        if status is JobStatus.RUNNING and expires is not None and expires <= now:
            return status
        if (
            status in {JobStatus.UNCERTAIN_EXTERNAL_EFFECT, JobStatus.SUCCEEDED}
            and job.lease_owner is None
            and expires is None
            and job.heartbeat_at is None
        ):
            return status
    elif (
        status is JobStatus.RUNNING
        and lease_owner
        and job.lease_owner == lease_owner
        and expires is not None
        and expires > now
    ):
        return status
    raise DraftRunRefused("attachment_job_or_listing_scope")


async def settle_attachment_manifest(
    session: AsyncSession,
    job: t.Job,
    manifest: AttachmentManifest,
    known: dict[int, str],
    *,
    lease_owner: str | None,
    recover: bool,
) -> None:
    """Persist a full-manifest readback under the job key with the job row locked."""
    status = require_attachment_job(job, lease_owner=lease_owner, recover=recover)
    key = job.idempotency_key
    object_id = str(manifest.listing_id)
    detail: dict[str, object] = {
        "manifest_sha256": manifest.sha256,
        "listing_version_id": str(manifest.listing_version_id),
        "provider_shop_id": manifest.shop_id,
        "listing_file_ids": [known[rank] for rank in range(1, len(manifest.files) + 1)],
        "provider_bytes_verified": False,
    }
    record = await get_idempotency_record(session, idempotency_key=key)
    if status is JobStatus.SUCCEEDED:
        attempt = await get_latest_effect_attempt(session, idempotency_key=key)
        receipt = await session.scalar(select(t.Receipt).where(t.Receipt.idempotency_key == key))
        if (
            record is None
            or record.completed_at is None
            or record.job_id != job.id
            or record.operation != MANIFEST_OPERATION
            or record.side_effect_class != SideEffectClass.EXTERNAL_WRITE.value
            or attempt is None
            or attempt.job_id != job.id
            or attempt.provider != "etsy"
            or attempt.operation != MANIFEST_OPERATION
            or attempt.effect_state != "CONFIRMED"
            or attempt.provider_object_id != object_id
            or receipt is None
            or receipt.job_id != job.id
            or receipt.provider != "etsy"
            or receipt.operation != MANIFEST_OPERATION
            or receipt.effect_state != "CONFIRMED"
            or receipt.side_effect_class != SideEffectClass.EXTERNAL_WRITE.value
            or receipt.autonomy_mode != "draft"
            or receipt.provider_object_id != object_id
            or receipt.safe_detail != detail
        ):
            raise DraftRunRefused("attachment_manifest_settlement_mismatch")
        return

    if record is not None:
        raise DraftRunRefused("attachment_manifest_settlement_conflict")
    await reserve_idempotency_key(
        session,
        idempotency_key=key,
        job_id=job.id,
        operation=MANIFEST_OPERATION,
        side_effect_class=SideEffectClass.EXTERNAL_WRITE,
    )
    await record_effect_attempt(
        session,
        idempotency_key=key,
        job_id=job.id,
        agent_run_id=None,
        provider="etsy",
        operation=MANIFEST_OPERATION,
        effect_state="CONFIRMED",
        provider_object_id=object_id,
        reconciliation_attempt=0,
    )
    await record_receipt(
        session,
        job_id=job.id,
        idempotency_key=key,
        provider="etsy",
        operation=MANIFEST_OPERATION,
        side_effect_class=SideEffectClass.EXTERNAL_WRITE,
        autonomy_mode="draft",
        effect_state="CONFIRMED",
        provider_object_id=object_id,
        safe_detail=detail,
    )
    await mark_idempotency_completed(session, idempotency_key=key)
    require_attachment_job(job, lease_owner=lease_owner, recover=recover)
    require_job_transition(status, JobStatus.SUCCEEDED)
    job.status = JobStatus.SUCCEEDED.value
    job.updated_at = datetime.now(UTC)
    job.lease_owner = None
    job.lease_expires_at = None
    job.heartbeat_at = None
