"""Lease acquisition, heartbeat, expiry, and release primitives.

Session 03 wave 2: library primitives with deterministic concurrency tests. Worker and
scheduler remain fail-closed (exit 78); commissioning is Session 04.

These helpers implement the FOR UPDATE SKIP LOCKED pattern for exclusive job claiming,
lease lifecycle management (heartbeat, expiry, release), and deterministic worker IDs.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import select

from money_machine.domain.enums import JobStatus, RetryClass
from money_machine.orchestration.transition_guard import require_job_transition
from money_machine.persistence.tables import Job

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.sql.elements import ColumnElement


class LeaseAcquisitionError(Exception):
    """Raised when a lease cannot be acquired for a specific reason."""


class LeaseExpiredError(LeaseAcquisitionError):
    """Raised when attempting to operate on a lease that has expired."""


class LeaseNotHeldError(LeaseAcquisitionError):
    """Raised when attempting to release a lease not held by the worker."""


# Legal final statuses when releasing from RUNNING (per JOB_TRANSITIONS)
_LEGAL_RELEASE_STATUSES = frozenset(
    {
        JobStatus.SUCCEEDED,
        JobStatus.FAILED,
        JobStatus.BLOCKED,
        JobStatus.UNCERTAIN_EXTERNAL_EFFECT,
    }
)


async def claim_ready_job(
    session: AsyncSession,
    *,
    worker_id: str,
    now: datetime,
    lease_duration: timedelta,
    limit: int = 1,
    eligibility: ColumnElement[bool] | None = None,
) -> Job | None:
    """Claim exactly one ready job using FOR UPDATE SKIP LOCKED.

    Returns the claimed job on success, or None if no job was available. The job's
    status transitions READY -> RUNNING, and lease fields are populated atomically.

    Uses FOR UPDATE SKIP LOCKED to ensure exactly one worker claims each job even
    under concurrent access. Other workers skip locked rows and move to the next
    candidate.

    Args:
        session: Active database session for the transaction
        worker_id: Deterministic worker identifier (e.g., "worker-1")
        now: Current timestamp for lease_expires_at and heartbeat_at
        lease_duration: How long the lease is valid before expiry
        limit: Maximum jobs to consider (default 1, claims the oldest)
            Note: Currently always claims exactly one job. Multi-claim is deferred.
        eligibility: Optional SQL predicate applied before choosing the oldest job.

    Returns:
        The claimed Job row with RUNNING status and lease fields set, or None
    """
    # Find ready jobs, oldest first, and lock exactly one
    # limit parameter is honored in the query but we only claim the first
    # (multi-claim deferred to future work when batching is needed)
    statement = (
        select(Job)
        .where(
            Job.status == JobStatus.READY.value,
            Job.scheduled_at <= now,
        )
        .order_by(Job.scheduled_at)
        .limit(1)  # Always force 1 for now; multi-claim is future work
        .with_for_update(skip_locked=True)
    )
    if eligibility is not None:
        statement = statement.where(eligibility)

    result = await session.execute(statement)
    job = result.scalars().first()

    if job is None:
        return None

    # Validate and perform the READY → RUNNING transition
    require_job_transition(JobStatus.READY, JobStatus.RUNNING)

    job.status = JobStatus.RUNNING.value
    job.lease_owner = worker_id
    job.lease_expires_at = now + lease_duration
    job.heartbeat_at = now
    job.updated_at = now

    await session.flush()
    return job


async def _lock_active_lease(
    session: AsyncSession, *, job_id: UUID, worker_id: str, now: datetime
) -> Job:
    statement = (
        select(Job)
        .where(Job.id == job_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    job = (await session.scalars(statement)).one_or_none()
    if job is None:
        raise LeaseNotHeldError(f"Job {job_id} not found")
    if job.lease_owner != worker_id:
        raise LeaseNotHeldError(f"Job {job_id} is owned by {job.lease_owner}, not {worker_id}")
    if job.status != JobStatus.RUNNING.value or job.lease_expires_at is None:
        raise LeaseNotHeldError(f"Job {job_id} has no active lease")
    if job.lease_expires_at <= now:
        raise LeaseExpiredError(f"Lease for job {job_id} expired at {job.lease_expires_at}")
    return job


async def heartbeat(
    session: AsyncSession,
    *,
    job_id: UUID,
    worker_id: str,
    now: datetime,
    lease_extension: timedelta | None = None,
) -> None:
    """Update the heartbeat timestamp and optionally extend the lease.

    Verifies the worker still holds the lease before updating. This is called
    periodically during job execution to prove the worker is still alive.

    If lease_extension is provided, the lease_expires_at is extended by that duration
    from now, preventing the job from being reclaimed while the worker is active.

    Args:
        session: Active database session
        job_id: The job to heartbeat
        worker_id: The worker that should hold the lease
        now: Current timestamp
        lease_extension: Optional duration to extend lease from now

    Raises:
        LeaseExpiredError: If the lease has expired
        LeaseNotHeldError: If the worker doesn't hold the lease
    """
    job = await _lock_active_lease(session, job_id=job_id, worker_id=worker_id, now=now)

    job.heartbeat_at = now
    job.updated_at = now

    # Extend lease if requested
    if lease_extension is not None:
        job.lease_expires_at = now + lease_extension

    await session.flush()


async def release_lease(
    session: AsyncSession,
    *,
    job_id: UUID,
    worker_id: str,
    now: datetime,
    final_status: JobStatus,
) -> None:
    """Gracefully release a lease and transition the job to its final status.

    Used when a job completes (SUCCEEDED/FAILED) or is blocked. The lease fields
    are cleared and the status is updated atomically.

    Only accepts legal transitions from RUNNING per JOB_TRANSITIONS:
    - SUCCEEDED
    - FAILED
    - BLOCKED
    - UNCERTAIN_EXTERNAL_EFFECT

    Args:
        session: Active database session
        job_id: The job to release
        worker_id: The worker that should hold the lease
        now: Current timestamp
        final_status: The status to transition to (must be legal from RUNNING)

    Raises:
        LeaseNotHeldError: If the worker doesn't hold the lease
        LeaseExpiredError: If the lease has expired
        ValueError: If final_status is not legal from RUNNING
    """
    if final_status not in _LEGAL_RELEASE_STATUSES:
        raise ValueError(
            f"Cannot release to {final_status}; legal from RUNNING: "
            f"{', '.join(s.value for s in _LEGAL_RELEASE_STATUSES)}"
        )

    job = await _lock_active_lease(session, job_id=job_id, worker_id=worker_id, now=now)

    # Validate the RUNNING → final_status transition
    require_job_transition(JobStatus.RUNNING, final_status)

    # Clear lease fields and transition to final status
    job.status = final_status.value
    job.lease_owner = None
    job.lease_expires_at = None
    job.heartbeat_at = None
    job.updated_at = now

    await session.flush()


async def reclaim_expired_leases(
    session: AsyncSession,
    *,
    now: datetime,
    limit: int = 50,
) -> tuple[Job, ...]:
    """Find and reset jobs with expired leases.

    A RECONCILE_FIRST lease expiring means the external effect may already have happened.
    Those jobs transition RUNNING → UNCERTAIN_EXTERNAL_EFFECT, so they can be neither
    claimed nor retried until reconciliation resolves the effect. Other classes use the
    legal RUNNING → FAILED → READY path (TERMINAL_FAILURE when budget is exhausted), so
    another worker can claim them when retry budget remains. Lease fields are cleared for
    every reclaimed job.

    Uses the partial index ix_jobs_lease_expiry for efficient queries.

    Args:
        session: Active database session
        now: Current timestamp to compare against lease_expires_at
        limit: Maximum jobs to reclaim in one call

    Returns:
        Tuple of jobs that were reclaimed
    """
    # Find expired leases
    statement = (
        select(Job)
        .where(
            Job.status == JobStatus.RUNNING.value,
            Job.lease_expires_at <= now,
        )
        .order_by(Job.lease_expires_at)
        .limit(limit)
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    )

    result = await session.execute(statement)
    expired_jobs = tuple(result.scalars().all())

    # Reset each expired job via a legal path.
    # Respect RetryClass: NEVER and MANUAL_RESUME must NOT transition to READY.
    for job in expired_jobs:
        retry_class = RetryClass(job.retry_class)
        if job.attempt < job.max_attempts:
            job.attempt += 1
        job.lease_owner = None
        job.lease_expires_at = None
        job.heartbeat_at = None
        job.updated_at = now

        if retry_class == RetryClass.RECONCILE_FIRST:
            # The worker may have reached the provider before it died, so an expired
            # lease is ambiguity rather than a resolved failure. Enter the legal
            # uncertainty state; ordinary retry stays prohibited until a fresh
            # reconciliation read resolves the effect (never a repeat of the write).
            # No stale ABSENT/CONFIRMED row from an earlier attempt may authorize a
            # retry: only a reconciliation recorded after this expiry can.
            require_job_transition(JobStatus.RUNNING, JobStatus.UNCERTAIN_EXTERNAL_EFFECT)
            job.status = JobStatus.UNCERTAIN_EXTERNAL_EFFECT.value
            continue

        # Other classes follow the existing failed attempt path:
        # RUNNING → FAILED → READY (or TERMINAL_FAILURE) when budget remains.
        require_job_transition(JobStatus.RUNNING, JobStatus.FAILED)
        job.status = JobStatus.FAILED.value

        # Check RetryClass before allowing retry:
        # - NEVER: non-retryable failure → TERMINAL_FAILURE
        # - MANUAL_RESUME: requires operator intervention → BLOCKED (stays FAILED)
        # - Others (SAFE, IDEMPOTENT): check budget, retry

        if retry_class == RetryClass.NEVER:
            # Non-retryable failure: always move to TERMINAL_FAILURE
            require_job_transition(JobStatus.FAILED, JobStatus.TERMINAL_FAILURE)
            job.status = JobStatus.TERMINAL_FAILURE.value

        elif retry_class == RetryClass.MANUAL_RESUME:
            # Requires operator intervention: stay in FAILED, do NOT transition to READY
            # (FAILED is the correct state for jobs awaiting manual intervention)
            pass  # Stay in FAILED

        else:
            # SAFE or IDEMPOTENT: check retry budget
            if job.attempt >= job.max_attempts:
                # Retry budget exhausted; move to terminal failure
                require_job_transition(JobStatus.FAILED, JobStatus.TERMINAL_FAILURE)
                job.status = JobStatus.TERMINAL_FAILURE.value
            else:
                # Budget remains; eligible for retry
                require_job_transition(JobStatus.FAILED, JobStatus.READY)
                job.status = JobStatus.READY.value

    await session.flush()
    return expired_jobs


def deterministic_worker_id(worker_index: int) -> str:
    """Generate a deterministic worker ID for testing.

    In production, worker IDs would typically be container IDs, pod names, or
    process IDs. For tests, we use deterministic sequential IDs to enable
    reproducible concurrency scenarios.

    Args:
        worker_index: Zero-based worker index (0, 1, 2, ...)

    Returns:
        A deterministic worker ID like "worker-0", "worker-1", etc.
    """
    return f"worker-{worker_index}"


def now_utc() -> datetime:
    """Current UTC timestamp, replacement for datetime.now(UTC) in tests."""
    return datetime.now(UTC)
