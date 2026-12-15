"""Durable, simulation-only publication of one immutable Etsy listing version.

The step is deliberately small. It accepts one existing ``PublishListingJob`` and one
injected in-process simulator; it never builds a URL, opens a socket, reads a credential
or imports a live transport.

Ordering is the safety property:

1. the job is locked, its simulation mode, type, version, package, idempotency key,
   passing preflight, lease and draft listing are checked;
2. the effect reservation and an ``UNKNOWN`` effect attempt bind the dispatch target;
3. only then is the simulated write dispatched;
4. confirmation comes from a separate simulated readback, never from the write's return;
5. fresh locks bind that readback to the saved target and job ownership before the
   confirmed attempt, immutable receipt and ``SUCCEEDED`` job transition commit together.

A duplicate event, a restart, or a concurrent redelivery that finds an existing
reservation never dispatches again. A lost response leaves the effect ``UNKNOWN`` and the
job ``UNCERTAIN_EXTERNAL_EFFECT``; only a later readback may reconcile it. A readback that
names another version or package is a conflict and is never promoted.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Final, Literal, Protocol
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from money_machine.domain.enums import AutonomyMode, JobStatus, SideEffectClass
from money_machine.domain.services.publication_attribution import (
    PUBLICATION_IDEMPOTENCY_PREFIX,
    PUBLICATION_JOB_TYPE,
    PUBLICATION_OPERATION,
    PUBLICATION_PROVIDER,
)
from money_machine.orchestration.idempotency import (
    IdempotencyKeyReservedError,
    get_latest_effect_attempt,
    mark_idempotency_completed,
    record_effect_attempt,
    record_receipt,
    reserve_idempotency_key,
)
from money_machine.orchestration.transition_guard import require_job_transition
from money_machine.persistence.tables import (
    EffectAttempt,
    EtsyListing,
    IdempotencyRecord,
    Job,
    ListingVersion,
    PreflightResult,
    Receipt,
    Shop,
    WorkflowRun,
)

_CONFIRMED: Final = "CONFIRMED"
_UNKNOWN: Final = "UNKNOWN"
_ACTIVE: Final = "ACTIVE"
_DRAFT: Final = "DRAFT"


class PublicationRefused(Exception):
    """No simulated write was dispatched. ``code`` names the fixed guard that fired."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class PublicationOutcomeUnknown(Exception):
    """The effect may exist but no independent readback has confirmed it yet."""


class PublicationReconciliationConflict(Exception):
    """The readback names a different effect than the one this job reserved."""


class SimulatedResponseLost(Exception):
    """The in-process write applied but its response was never delivered."""


class SimulatedPublicationConflict(Exception):
    """The simulator already holds a different version for this provider listing."""


@dataclass(frozen=True, slots=True)
class SimulatedListing:
    """The provider-shaped state an in-process simulator may hold."""

    provider_listing_id: str
    listing_version_id: UUID
    package_sha256: str
    effect_idempotency_key: str
    state: Literal["active"] = "active"


class PublicationSimulator(Protocol):
    """The only external-effect port this module knows: memory, never a transport."""

    async def publish(
        self,
        *,
        provider_listing_id: str,
        listing_version_id: UUID,
        package_sha256: str,
        effect_idempotency_key: str,
    ) -> None:
        """Apply one simulated write. The return value is never treated as evidence."""
        ...

    async def readback(self, *, provider_listing_id: str) -> SimulatedListing | None:
        """Read the simulated provider state without changing it."""
        ...


class SimulatedEtsyPublication:
    """One process-local Etsy listing simulator. There is no live transport."""

    def __init__(self) -> None:
        self._listings: dict[str, SimulatedListing] = {}
        self._lose_next_response = False
        self.publish_calls = 0
        self.readback_calls = 0
        self.live_state: Mapping[str, SimulatedListing] = MappingProxyType({})
        """A stand-in for the real marketplace. The simulation never writes it."""

    def lose_next_response(self) -> None:
        """Apply the next simulated write, then suppress its response."""
        self._lose_next_response = True

    async def publish(
        self,
        *,
        provider_listing_id: str,
        listing_version_id: UUID,
        package_sha256: str,
        effect_idempotency_key: str,
    ) -> None:
        self.publish_calls += 1
        existing = self._listings.get(provider_listing_id)
        if existing is not None:
            if (
                existing.listing_version_id != listing_version_id
                or existing.package_sha256 != package_sha256
                or existing.effect_idempotency_key != effect_idempotency_key
            ):
                raise SimulatedPublicationConflict("provider listing already holds another version")
            return
        self._listings[provider_listing_id] = SimulatedListing(
            provider_listing_id=provider_listing_id,
            listing_version_id=listing_version_id,
            package_sha256=package_sha256,
            effect_idempotency_key=effect_idempotency_key,
        )
        if self._lose_next_response:
            self._lose_next_response = False
            raise SimulatedResponseLost("simulated response was lost after the write")

    async def readback(self, *, provider_listing_id: str) -> SimulatedListing | None:
        self.readback_calls += 1
        return self._listings.get(provider_listing_id)


@dataclass(frozen=True, slots=True)
class PublicationStepResult:
    """One confirmed simulated publication, or an idempotent replay of it."""

    job_id: UUID
    effect_idempotency_key: str
    listing_version_id: UUID
    provider_listing_id: str
    package_sha256: str
    receipt_id: UUID
    executed: bool
    """True only when this invocation dispatched the simulator."""
    replayed: bool
    """True when this invocation observed an already confirmed effect."""
    effect_state: Literal["CONFIRMED"] = "CONFIRMED"
    mode: Literal["simulation"] = field(default="simulation", init=False)


@dataclass(frozen=True, slots=True)
class _PendingPublication:
    job_id: UUID
    job_attempt: int
    lease_owner: str | None
    reservation_id: UUID
    dispatch_attempt_id: UUID
    listing_id: UUID
    target: SimulatedListing


async def publish_listing_simulation(
    session: AsyncSession,
    *,
    job_id: UUID,
    simulator: PublicationSimulator,
    now: datetime | None = None,
    worker_id: str | None = None,
) -> PublicationStepResult:
    """Publish one preflighted draft through the injected simulator, at most once.

    This step owns its transaction boundaries. A leased job requires the current
    worker ID. Recovery reads the reserved target without dispatching a new write.
    """
    moment = _utc(now)
    try:
        job = await _lock_job(session, job_id)
        if job is None:
            raise PublicationRefused("JOB_NOT_FOUND")
        version, listing = await _validated_target(session, job)
        target = _target(job, version, listing)
        record = await _lock_record(session, target.effect_idempotency_key)
        if record is not None:
            _require_reservation(record, job)
            if record.completed_at is not None:
                return await _replay(session, job=job, version=version, listing=listing)

        _require_lease(job, worker_id=worker_id, now=moment)
        executed = record is None
        if record is None:
            reservation_id, dispatch_attempt_id = await _reserve_dispatch(
                session, job=job, version=version, listing=listing, target=target, now=moment
            )
        else:
            _require_reconcilable(job)
            reservation_id = record.id
            dispatch_attempt_id = await _dispatch_attempt_id(session, job=job, target=target)
        pending = _PendingPublication(
            job_id=job.id,
            job_attempt=job.attempt,
            lease_owner=job.lease_owner,
            reservation_id=reservation_id,
            dispatch_attempt_id=dispatch_attempt_id,
            listing_id=listing.id,
            target=target,
        )
        await session.commit()

        observation = None
        failure = None
        try:
            if executed:
                await simulator.publish(
                    provider_listing_id=target.provider_listing_id,
                    listing_version_id=target.listing_version_id,
                    package_sha256=target.package_sha256,
                    effect_idempotency_key=target.effect_idempotency_key,
                )
            observation = await simulator.readback(provider_listing_id=target.provider_listing_id)
            if observation is not None and observation != target:
                failure = PublicationReconciliationConflict("simulated readback does not match")
        except SimulatedResponseLost:
            failure = PublicationOutcomeUnknown("simulated response was lost before any readback")
        except SimulatedPublicationConflict:
            failure = PublicationReconciliationConflict("simulator already holds another version")

        result = await _settle(
            session,
            pending=pending,
            matched=observation == target,
            now=now,
            executed=executed,
        )
        if isinstance(failure, PublicationReconciliationConflict):
            raise failure
        if result is not None:
            return result
        raise failure or PublicationOutcomeUnknown("no simulated listing was observed")
    except (PublicationRefused, PublicationReconciliationConflict, PublicationOutcomeUnknown):
        await session.rollback()
        raise


async def _reserve_dispatch(
    session: AsyncSession,
    *,
    job: Job,
    version: ListingVersion,
    listing: EtsyListing,
    target: SimulatedListing,
    now: datetime,
) -> tuple[UUID, UUID]:
    status = JobStatus(job.status)
    if status is JobStatus.READY:
        require_job_transition(status, JobStatus.RUNNING)
        job.status = JobStatus.RUNNING.value
        job.attempt += 1
    elif status is not JobStatus.RUNNING or job.attempt < 1:
        raise PublicationRefused("JOB_STATE")

    await _require_launch_ready(session, version, listing)
    try:
        reservation = await reserve_idempotency_key(
            session,
            idempotency_key=target.effect_idempotency_key,
            job_id=job.id,
            operation=PUBLICATION_OPERATION,
            side_effect_class=SideEffectClass.EXTERNAL_WRITE,
            now=now,
        )
    except IdempotencyKeyReservedError:
        raise PublicationRefused("RESERVATION_MISMATCH") from None

    dispatch_attempt = await record_effect_attempt(
        session,
        idempotency_key=target.effect_idempotency_key,
        job_id=job.id,
        agent_run_id=None,
        provider=PUBLICATION_PROVIDER,
        operation=PUBLICATION_OPERATION,
        effect_state=_UNKNOWN,
        provider_object_id=target.provider_listing_id,
        reconciliation_attempt=0,
        now=now,
    )
    job.updated_at = now
    return reservation.record_id, dispatch_attempt.id


async def _dispatch_attempt_id(
    session: AsyncSession, *, job: Job, target: SimulatedListing
) -> UUID:
    dispatch_attempt = (
        await session.scalars(
            select(EffectAttempt)
            .where(
                EffectAttempt.idempotency_key == target.effect_idempotency_key,
                EffectAttempt.reconciliation_attempt == 0,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).one_or_none()
    if dispatch_attempt is None or dispatch_attempt.provider_object_id is None:
        raise PublicationOutcomeUnknown("reservation has no bound dispatch target")
    if (
        dispatch_attempt.job_id != job.id
        or dispatch_attempt.provider != PUBLICATION_PROVIDER
        or dispatch_attempt.operation != PUBLICATION_OPERATION
        or dispatch_attempt.effect_state != _UNKNOWN
        or dispatch_attempt.provider_object_id != target.provider_listing_id
    ):
        raise PublicationReconciliationConflict("listing does not match the reserved dispatch")
    return dispatch_attempt.id


async def _settle(
    session: AsyncSession,
    *,
    pending: _PendingPublication,
    matched: bool,
    now: datetime | None,
    executed: bool,
) -> PublicationStepResult | None:
    job = await _lock_job(session, pending.job_id)
    if job is None:
        raise PublicationRefused("JOB_NOT_FOUND")
    version, listing = await _validated_target(session, job)
    if listing.id != pending.listing_id or _target(job, version, listing) != pending.target:
        raise PublicationReconciliationConflict("publication target changed during simulation")

    record = await _lock_record(session, pending.target.effect_idempotency_key)
    if record is None or record.id != pending.reservation_id:
        raise PublicationRefused("RESERVATION_MISMATCH")
    _require_reservation(record, job)
    if (
        await _dispatch_attempt_id(session, job=job, target=pending.target)
        != pending.dispatch_attempt_id
    ):
        raise PublicationRefused("DISPATCH_ATTEMPT_CHANGED")
    if record.completed_at is not None:
        return await _replay(session, job=job, version=version, listing=listing, executed=executed)

    moment = _utc(now)
    if job.attempt != pending.job_attempt:
        raise PublicationRefused("JOB_OWNERSHIP")
    _require_lease(job, worker_id=pending.lease_owner, now=moment)
    status = _require_reconcilable(job)
    if not matched:
        if status is JobStatus.RUNNING:
            _finish_job(job, status=JobStatus.UNCERTAIN_EXTERNAL_EFFECT, now=moment)
        await session.commit()
        return None

    return await _confirm(
        session, job=job, version=version, listing=listing, now=moment, executed=executed
    )


async def _confirm(
    session: AsyncSession,
    *,
    job: Job,
    version: ListingVersion,
    listing: EtsyListing,
    now: datetime,
    executed: bool,
) -> PublicationStepResult:
    receipt = await _one_receipt(session, job.idempotency_key)
    if receipt is not None:
        _require_receipt_matches(receipt, job=job, version=version, listing=listing)
    elif job.status == JobStatus.SUCCEEDED.value:
        raise PublicationRefused("RECEIPT_MISSING")

    if listing.listing_state not in {_DRAFT, _ACTIVE}:
        raise PublicationRefused("LISTING_STATE_CONFLICT")
    provider_listing_id = _provider_listing_id(listing)
    if receipt is None:
        latest = await get_latest_effect_attempt(session, idempotency_key=job.idempotency_key)
        assert latest is not None  # The dispatch attempt is locked.
        await record_effect_attempt(
            session,
            idempotency_key=job.idempotency_key,
            job_id=job.id,
            agent_run_id=None,
            provider=PUBLICATION_PROVIDER,
            operation=PUBLICATION_OPERATION,
            effect_state=_CONFIRMED,
            provider_object_id=provider_listing_id,
            reconciliation_attempt=latest.reconciliation_attempt + 1,
            now=now,
        )
        receipt = await record_receipt(
            session,
            job_id=job.id,
            idempotency_key=job.idempotency_key,
            provider=PUBLICATION_PROVIDER,
            operation=PUBLICATION_OPERATION,
            side_effect_class=SideEffectClass.EXTERNAL_WRITE,
            autonomy_mode=AutonomyMode.SIMULATION.value,
            effect_state=_CONFIRMED,
            provider_object_id=provider_listing_id,
            safe_detail={
                "listing_version_id": str(version.id),
                "package_sha256": version.package_sha256,
                "readback": "matched",
                "simulation": True,
            },
            now=now,
        )

    await mark_idempotency_completed(session, idempotency_key=job.idempotency_key, now=now)
    if job.status != JobStatus.SUCCEEDED.value:
        _finish_job(job, status=JobStatus.SUCCEEDED, now=now)
    listing.listing_state = _ACTIVE
    if listing.published_at is None:
        listing.published_at = now
    await session.commit()

    return _result(
        job=job,
        receipt=receipt,
        version=version,
        provider_listing_id=provider_listing_id,
        executed=executed,
        replayed=not executed,
    )


async def _replay(
    session: AsyncSession,
    *,
    job: Job,
    version: ListingVersion,
    listing: EtsyListing,
    executed: bool = False,
) -> PublicationStepResult:
    receipt = await _one_receipt(session, job.idempotency_key)
    if receipt is None:
        raise PublicationRefused("RECEIPT_MISSING")
    _require_receipt_matches(receipt, job=job, version=version, listing=listing)
    if job.status != JobStatus.SUCCEEDED.value:
        raise PublicationRefused("JOB_STATE")

    await session.commit()
    return _result(
        job=job,
        receipt=receipt,
        version=version,
        provider_listing_id=_provider_listing_id(listing),
        executed=executed,
        replayed=True,
    )


def _require_reservation(record: IdempotencyRecord, job: Job) -> None:
    if (
        record.job_id != job.id
        or record.operation != PUBLICATION_OPERATION
        or record.side_effect_class != SideEffectClass.EXTERNAL_WRITE.value
    ):
        raise PublicationRefused("RESERVATION_MISMATCH")


def _require_lease(job: Job, *, worker_id: str | None, now: datetime) -> None:
    if job.lease_owner != worker_id:
        raise PublicationRefused("JOB_OWNERSHIP")
    if worker_id is not None and (
        job.status != JobStatus.RUNNING.value
        or job.lease_expires_at is None
        or job.lease_expires_at <= now
    ):
        raise PublicationRefused("JOB_OWNERSHIP")


def _require_reconcilable(job: Job) -> JobStatus:
    status = JobStatus(job.status)
    if status not in {JobStatus.RUNNING, JobStatus.UNCERTAIN_EXTERNAL_EFFECT, JobStatus.SUCCEEDED}:
        raise PublicationRefused("JOB_STATE")
    return status


def _finish_job(job: Job, *, status: JobStatus, now: datetime) -> None:
    require_job_transition(JobStatus(job.status), status)
    job.status = status.value
    job.updated_at = now
    job.lease_owner = None
    job.lease_expires_at = None
    job.heartbeat_at = None


def _target(job: Job, version: ListingVersion, listing: EtsyListing) -> SimulatedListing:
    return SimulatedListing(
        provider_listing_id=_provider_listing_id(listing),
        listing_version_id=version.id,
        package_sha256=version.package_sha256,
        effect_idempotency_key=job.idempotency_key,
    )


async def _validated_target(session: AsyncSession, job: Job) -> tuple[ListingVersion, EtsyListing]:
    if job.job_type != PUBLICATION_JOB_TYPE:
        raise PublicationRefused("JOB_TYPE")
    if job.side_effect_class != SideEffectClass.EXTERNAL_WRITE.value:
        raise PublicationRefused("SIDE_EFFECT")
    if job.allowed_mode != AutonomyMode.SIMULATION.value:
        raise PublicationRefused("MODE_NOT_SIMULATION")

    version_id = _listing_version_id(job)
    version = await session.get(ListingVersion, version_id, populate_existing=True)
    if version is None:
        raise PublicationRefused("LISTING_VERSION_NOT_FOUND")
    if job.object_type == "listing_versions":
        if job.object_id != version.id:
            raise PublicationRefused("VERSION_MISMATCH")
    elif job.object_type == "EtsyListing":
        if job.object_id != version.listing_id:
            raise PublicationRefused("LISTING_MISMATCH")
    else:
        raise PublicationRefused("OBJECT_TYPE")

    expected_key = f"{PUBLICATION_IDEMPOTENCY_PREFIX}:{version.id}"
    if job.idempotency_key != expected_key:
        raise PublicationRefused("IDEMPOTENCY_KEY_MISMATCH")
    packet = job.input.get("package_sha256")
    if not isinstance(packet, str):
        raise PublicationRefused("PACKAGE_INPUT")
    if packet != version.package_sha256:
        raise PublicationRefused("PACKAGE_MISMATCH")

    listing = await _lock_listing(session, version)
    workflow = await session.get(WorkflowRun, job.workflow_id, populate_existing=True)
    if workflow is None or workflow.shop_id != listing.shop_id:
        raise PublicationRefused("SHOP_MISMATCH")
    await _validate_fixture_draft(session, job, version, listing)
    return version, listing


async def _validate_fixture_draft(
    session: AsyncSession, job: Job, version: ListingVersion, listing: EtsyListing
) -> None:
    from money_machine.application.simulated_publication import fixture_draft_id
    from money_machine.orchestration.successor_factory import SuccessorFactory

    if not SuccessorFactory.is_simulated_publication(job.id, job.workflow_id, version.id):
        return
    shop = await session.get(Shop, listing.shop_id, populate_existing=True)
    raw = job.input.get("run_id")
    if not isinstance(raw, str) or shop is None or shop.name != f"fixture:{raw}":
        raise PublicationRefused("DRAFT_MISMATCH")
    try:
        run_id = UUID(raw)
    except ValueError as exc:
        raise PublicationRefused("DRAFT_MISMATCH") from exc
    pin = job.input.get("provider_listing_id")
    if pin != listing.provider_listing_id or pin != str(fixture_draft_id(run_id, version.id)):
        raise PublicationRefused("DRAFT_MISMATCH")


async def _require_launch_ready(
    session: AsyncSession,
    version: ListingVersion,
    listing: EtsyListing,
) -> None:
    if listing.listing_state != _DRAFT:
        raise PublicationRefused("LISTING_STATE")
    _provider_listing_id(listing)
    preflight = (
        await session.scalars(
            select(PreflightResult)
            .where(PreflightResult.listing_version_id == version.id)
            .order_by(PreflightResult.completed_at.desc(), PreflightResult.id.desc())
        )
    ).first()
    if preflight is None:
        raise PublicationRefused("MISSING_PREFLIGHT")
    if preflight.outcome != "PASS":
        raise PublicationRefused("PREFLIGHT_NOT_PASSED")
    if preflight.listing_package_sha256 != version.package_sha256:
        raise PublicationRefused("PACKAGE_MISMATCH")


async def _lock_job(session: AsyncSession, job_id: UUID) -> Job | None:
    return (
        await session.scalars(
            select(Job)
            .where(Job.id == job_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).one_or_none()


async def _lock_record(session: AsyncSession, key: str) -> IdempotencyRecord | None:
    return (
        await session.scalars(
            select(IdempotencyRecord)
            .where(IdempotencyRecord.idempotency_key == key)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).one_or_none()


async def _lock_listing(session: AsyncSession, version: ListingVersion) -> EtsyListing:
    listing = (
        await session.scalars(
            select(EtsyListing)
            .where(EtsyListing.id == version.listing_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).one_or_none()
    if listing is None:
        raise PublicationRefused("LISTING_NOT_FOUND")
    return listing


async def _one_receipt(session: AsyncSession, key: str) -> Receipt | None:
    rows = list(
        (
            await session.scalars(
                select(Receipt).where(
                    Receipt.idempotency_key == key,
                    Receipt.operation == PUBLICATION_OPERATION,
                )
            )
        ).all()
    )
    if len(rows) > 1:
        raise PublicationRefused("RECEIPT_INCONSISTENT")
    return rows[0] if rows else None


def _require_receipt_matches(
    receipt: Receipt,
    *,
    job: Job,
    version: ListingVersion,
    listing: EtsyListing,
) -> None:
    detail = receipt.safe_detail
    if (
        receipt.job_id != job.id
        or receipt.idempotency_key != job.idempotency_key
        or receipt.effect_state != _CONFIRMED
        or receipt.operation != PUBLICATION_OPERATION
        or receipt.provider != PUBLICATION_PROVIDER
        or receipt.side_effect_class != SideEffectClass.EXTERNAL_WRITE.value
        or receipt.autonomy_mode != AutonomyMode.SIMULATION.value
        or receipt.provider_object_id != _provider_listing_id(listing)
        or detail.get("listing_version_id") != str(version.id)
        or detail.get("package_sha256") != version.package_sha256
        or detail.get("readback") != "matched"
        or detail.get("simulation") is not True
    ):
        raise PublicationRefused("RECEIPT_MISMATCH")


def _listing_version_id(job: Job) -> UUID:
    raw = job.input.get("listing_version_id")
    if raw is None:
        if job.object_type == "listing_versions":
            return job.object_id
        raise PublicationRefused("LISTING_VERSION_INPUT")
    if isinstance(raw, str):
        try:
            return UUID(raw)
        except ValueError as exc:
            raise PublicationRefused("LISTING_VERSION_INPUT") from exc
    raise PublicationRefused("LISTING_VERSION_INPUT")


def _provider_listing_id(listing: EtsyListing) -> str:
    provider_listing_id = listing.provider_listing_id
    if (
        provider_listing_id is None
        or not provider_listing_id.isdigit()
        or provider_listing_id != str(int(provider_listing_id))
        or int(provider_listing_id) < 1
    ):
        raise PublicationRefused("PROVIDER_LISTING_ID")
    return provider_listing_id


def _result(
    *,
    job: Job,
    receipt: Receipt,
    version: ListingVersion,
    provider_listing_id: str,
    executed: bool,
    replayed: bool,
) -> PublicationStepResult:
    return PublicationStepResult(
        job_id=job.id,
        effect_idempotency_key=job.idempotency_key,
        listing_version_id=version.id,
        provider_listing_id=provider_listing_id,
        package_sha256=version.package_sha256,
        receipt_id=receipt.id,
        executed=executed,
        replayed=replayed,
    )


def _utc(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(UTC)
    if now.tzinfo is None:
        raise PublicationRefused("NAIVE_TIMESTAMP")
    return now.astimezone(UTC)


__all__ = [
    "PublicationOutcomeUnknown",
    "PublicationReconciliationConflict",
    "PublicationRefused",
    "PublicationSimulator",
    "PublicationStepResult",
    "SimulatedEtsyPublication",
    "SimulatedListing",
    "SimulatedPublicationConflict",
    "SimulatedResponseLost",
    "publish_listing_simulation",
]
