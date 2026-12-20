"""Read and apply durable observations for generic uncertain external effects."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Protocol
from uuid import uuid5

from sqlalchemy import select

from money_machine.application.etsy_attachments import JOB_TYPE as ETSY_ATTACHMENTS_JOB_TYPE
from money_machine.domain.enums import AutonomyMode, JobStatus
from money_machine.domain.services.publication_attribution import PUBLICATION_JOB_TYPE
from money_machine.orchestration.transition_guard import require_job_transition
from money_machine.persistence.tables import EffectAttempt, IdempotencyRecord, Job

if TYPE_CHECKING:
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncSession


class EffectState(StrEnum):
    """Reconciliation outcome for one attempted external effect (matches database taxonomy)."""

    CONFIRMED = "CONFIRMED"
    """The effect definitely happened; provider confirmed the object exists."""

    ABSENT = "ABSENT"
    """The effect definitely did not happen; provider has no record of it."""

    UNKNOWN = "UNKNOWN"
    """Cannot determine; provider query failed or returned ambiguous result."""


@dataclass(frozen=True, kw_only=True)
class ReconciliationResult:
    """The outcome of reconciling one uncertain external effect."""

    effect_state: EffectState
    """The determined state: CONFIRMED, ABSENT, or UNKNOWN."""

    next_job_status: JobStatus
    """The job status to transition to: SUCCEEDED, FAILED, or BLOCKED."""

    reconciliation_attempt: int
    """The reconciliation attempt number (0 = initial, increments per query)."""

    provider_object_id: str | None
    """Provider's ID for the object if CONFIRMED, None otherwise."""

    reason: str
    """Human-readable explanation of the reconciliation outcome."""

    observation_id: UUID | None = None
    max_reconciliation_attempts: int = 3


class ReconciliationBudgetExhausted(Exception):
    """Raised when a job has exhausted its reconciliation attempt budget."""


class ProviderReconciler(Protocol):
    """Protocol for provider-specific reconciliation implementations.

    A reconciler queries the provider to determine whether an uncertain external effect
    actually succeeded. This is always an EXTERNAL_READ that uses the idempotency_key
    to look up the object.

    Session 03 uses fake/stub implementations. Session 04 wires real provider adapters.
    """

    async def query_effect_state(
        self,
        *,
        idempotency_key: str,
        operation: str,
    ) -> tuple[EffectState, str | None]:
        """Query the provider to determine effect state.

        Args:
            idempotency_key: The effect's unique key
            operation: Operation name (e.g., "etsy.create_draft")

        Returns:
            (effect_state, provider_object_id):
            - (CONFIRMED, object_id) if the object exists
            - (ABSENT, None) if the provider has no record of it
            - (UNKNOWN, None) if the query failed or returned ambiguous result
        """
        ...


async def reconcile_uncertain_effect(
    session: AsyncSession,
    *,
    job_id: UUID,
    reconciler: ProviderReconciler,
    max_reconciliation_attempts: int = 3,
    now: datetime | None = None,
) -> ReconciliationResult:
    """Query the provider and persist the observation under the current job lock."""
    job, reservation, latest = await _lock_uncertain_effect(session, job_id)
    if now is None:
        now = datetime.now(UTC)
    if now < job.updated_at or (latest is not None and now < latest.observed_at):
        raise ValueError(f"reconciliation time precedes the current effect for job {job_id}")

    attempt = 1 if latest is None else latest.reconciliation_attempt + 1
    if attempt > max_reconciliation_attempts:
        raise ReconciliationBudgetExhausted(
            f"job {job_id} reconciliation budget exhausted "
            f"({attempt}/{max_reconciliation_attempts})"
        )

    effect_state, provider_object_id = await reconciler.query_effect_state(
        idempotency_key=job.idempotency_key,
        operation=reservation.operation,
    )
    if (effect_state == EffectState.CONFIRMED) != bool(provider_object_id) or (
        effect_state != EffectState.CONFIRMED and provider_object_id is not None
    ):
        raise ValueError(f"provider object ID does not match {effect_state} for job {job_id}")

    observation = EffectAttempt(
        id=_observation_id(job, reservation, attempt, max_reconciliation_attempts),
        idempotency_key=job.idempotency_key,
        job_id=job_id,
        agent_run_id=None,
        provider=reservation.operation.partition(".")[0],
        operation=reservation.operation,
        effect_state=effect_state.value,
        provider_object_id=provider_object_id,
        reconciliation_attempt=attempt,
        observed_at=now,
        recorded_at=now,
    )
    session.add(observation)
    await session.flush()

    next_status = _next_status(effect_state, attempt, max_reconciliation_attempts)
    if next_status == JobStatus.BLOCKED:
        reason = f"reconciliation budget exhausted after {attempt} attempts"
    elif effect_state == EffectState.UNKNOWN:
        reason = f"still UNKNOWN after {attempt} attempts"
    else:
        reason = f"reconciled as {effect_state} (attempt {attempt})"

    return ReconciliationResult(
        effect_state=effect_state,
        next_job_status=next_status,
        reconciliation_attempt=attempt,
        provider_object_id=provider_object_id,
        reason=reason,
        observation_id=observation.id,
        max_reconciliation_attempts=max_reconciliation_attempts,
    )


async def apply_reconciliation_result(
    session: AsyncSession,
    *,
    job_id: UUID,
    result: ReconciliationResult,
    now: datetime | None = None,
) -> None:
    """Transition a locked uncertain job using its latest durable provider observation."""
    job, reservation, latest = await _lock_uncertain_effect(session, job_id)
    if now is None:
        now = datetime.now(UTC)
    budget = result.max_reconciliation_attempts
    if (
        latest is None
        or latest.id != result.observation_id
        or latest.agent_run_id is not None
        or not 0 < latest.reconciliation_attempt <= budget
        or latest.id != _observation_id(job, reservation, latest.reconciliation_attempt, budget)
        or not job.updated_at <= latest.observed_at <= now
        or latest.effect_state != result.effect_state
        or latest.provider_object_id != result.provider_object_id
        or latest.reconciliation_attempt != result.reconciliation_attempt
    ):
        raise ValueError(
            f"result does not match the current reconciliation observation for job {job_id}"
        )

    current = JobStatus.UNCERTAIN_EXTERNAL_EFFECT
    target = _next_status(EffectState(latest.effect_state), latest.reconciliation_attempt, budget)
    if target != result.next_job_status:
        raise ValueError(f"reconciliation result has an invalid target status for job {job_id}")
    if target == current:
        return

    require_job_transition(current, target)
    job.status = target.value
    job.updated_at = now
    await session.flush()


def requires_publication_readback(job: Job) -> bool:
    """Identify jobs settled exclusively through the canonical simulation readback."""
    return (
        job.job_type == PUBLICATION_JOB_TYPE and job.allowed_mode == AutonomyMode.SIMULATION.value
    )


def requires_inference_recovery(job: Job) -> bool:
    """Identify A05 jobs whose effects require product recovery."""
    return job.job_type == "ProductStrategyJob" and job.owner_agent_id == "A05"


async def lock_current_job(session: AsyncSession, job_id: UUID) -> Job | None:
    """Lock the job and overwrite any older version cached by the session."""
    return await session.scalar(
        select(Job)
        .where(Job.id == job_id)
        .execution_options(populate_existing=True)
        .with_for_update()
    )


async def _lock_uncertain_effect(
    session: AsyncSession, job_id: UUID
) -> tuple[Job, IdempotencyRecord, EffectAttempt | None]:
    job = await lock_current_job(session, job_id)
    if job is None:
        raise ValueError(f"job {job_id} not found")
    if requires_publication_readback(job):
        raise ValueError(f"job {job_id} requires canonical publication readback")
    if requires_inference_recovery(job):
        raise ValueError(f"job {job_id} requires A05 product recovery")
    if job.job_type == ETSY_ATTACHMENTS_JOB_TYPE:
        raise ValueError(f"job {job_id} requires dedicated Etsy attachment recovery")
    if job.status != JobStatus.UNCERTAIN_EXTERNAL_EFFECT.value:
        raise ValueError(f"job {job_id} is {job.status}, expected UNCERTAIN_EXTERNAL_EFFECT")

    reservation = await session.scalar(
        select(IdempotencyRecord)
        .where(IdempotencyRecord.idempotency_key == job.idempotency_key)
        .execution_options(populate_existing=True)
        .with_for_update()
    )
    if reservation is None or reservation.job_id != job_id:
        raise ValueError(f"no idempotency record for job {job_id} key {job.idempotency_key!r}")

    latest = await session.scalar(
        select(EffectAttempt)
        .where(EffectAttempt.idempotency_key == job.idempotency_key)
        .order_by(EffectAttempt.reconciliation_attempt.desc())
        .limit(1)
        .execution_options(populate_existing=True)
        .with_for_update()
    )
    if latest is not None and (
        latest.job_id != job_id or latest.operation != reservation.operation
    ):
        raise ValueError(f"effect attempt does not match the current reservation for job {job_id}")
    return job, reservation, latest


def _observation_id(job: Job, reservation: IdempotencyRecord, attempt: int, budget: int) -> UUID:
    # Bind the persisted row to the uncertainty episode even if two episodes share a timestamp.
    # Including the budget prevents a result from rewriting the decision for a durable UNKNOWN.
    episode_time = job.updated_at.astimezone(UTC).isoformat()
    return uuid5(
        reservation.id,
        f"reconciliation:{job.id}:{job.attempt}:{episode_time}:{attempt}:{budget}:{reservation.operation}",
    )


def _next_status(state: EffectState, attempt: int, budget: int) -> JobStatus:
    if state == EffectState.CONFIRMED:
        return JobStatus.SUCCEEDED
    if state == EffectState.ABSENT:
        return JobStatus.FAILED
    if attempt >= budget:
        return JobStatus.BLOCKED
    return JobStatus.UNCERTAIN_EXTERNAL_EFFECT
