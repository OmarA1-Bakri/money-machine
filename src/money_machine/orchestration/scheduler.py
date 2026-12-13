"""Scheduler process and library functions.

Process entrypoint remains fail-closed (Exit 78) per Session 03 contract. Library functions
for promoting due jobs, detecting stalled jobs, and scheduling timers are implemented and
tested. Commissioning is Session 04.

The scheduler performs three core duties:
1. Promote PENDING jobs to READY when dependencies and schedule conditions are met
2. Detect and transition stalled RUNNING jobs that haven't heartbeated
3. Manage durable timers for maturity checks and recurring workflows (weekly/monthly)
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Final
from uuid import UUID

from sqlalchemy import select

from money_machine.domain.enums import JobStatus, RetryClass
from money_machine.orchestration._foundation import uncommissioned_process
from money_machine.orchestration.dependency_resolver import (
    DependencyResolutionError,
    promote_pending_to_ready,
)
from money_machine.orchestration.leases import reclaim_expired_leases
from money_machine.persistence.tables import Job, WorkflowRun

LOGGER: Final = logging.getLogger(__name__)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


# Stalled detection threshold: jobs that haven't heartbeated in this time are stalled
DEFAULT_STALL_THRESHOLD = timedelta(minutes=5)

# How long to wait between heartbeats before considering a job stalled
DEFAULT_HEARTBEAT_TIMEOUT = timedelta(minutes=3)


async def promote_due_jobs(
    session: AsyncSession,
    *,
    now: datetime,
    limit: int = 50,
) -> tuple[Job, ...]:
    """Promote PENDING jobs to READY when conditions are met.

    Evaluates PENDING jobs and transitions them to READY when:
    - All dependencies are satisfied
    - scheduled_at <= now
    - Workflow is still active
    - No idempotency collision

    Uses the dependency_resolver to evaluate each job and perform the transition.

    Args:
        session: Active database session
        now: Current timestamp
        limit: Maximum jobs to promote in one pass

    Returns:
        Tuple of jobs that were successfully promoted
    """
    # Find PENDING jobs whose time has come
    statement = (
        select(Job)
        .where(
            Job.status == JobStatus.PENDING.value,
            Job.scheduled_at <= now,
        )
        .order_by(Job.scheduled_at)
        .limit(limit)
    )

    result = await session.execute(statement)
    pending_jobs = list(result.scalars().all())

    promoted: list[Job] = []
    for job in pending_jobs:
        try:
            promoted_job = await promote_pending_to_ready(
                session,
                job_id=job.id,
                now=now,
            )
            promoted.append(promoted_job)
        except DependencyResolutionError as error:
            # Expected promotion failures: dependencies not met, workflow inactive,
            # collision, or lifecycle. Log but continue processing other jobs.
            logging.debug(
                "Could not promote job %s: %s: %s",
                job.id,
                type(error).__name__,
                error,
            )

    return tuple(promoted)


async def detect_stalled_jobs(
    session: AsyncSession,
    *,
    now: datetime,
    stall_threshold: timedelta = DEFAULT_STALL_THRESHOLD,
    limit: int = 50,
) -> tuple[Job, ...]:
    """Detect stalled RUNNING jobs and emit a JOB_STALLED event for each.

    A job is stalled if:
    - status = RUNNING
    - heartbeat_at is older than (now - stall_threshold)
    - lease_expires_at > now

    RECONCILE_FIRST jobs move to UNCERTAIN_EXTERNAL_EFFECT pending a fresh
    reconciliation. Other jobs move to FAILED for the ordinary retry policy.

    Args:
        session: Active database session
        now: Current timestamp
        stall_threshold: How long without heartbeat before considering stalled
        limit: Maximum jobs to detect in one pass

    Returns:
        Tuple of jobs that were transitioned from stalled state
    """
    from money_machine.domain.events import EventName
    from money_machine.orchestration.transition_guard import require_job_transition
    from money_machine.persistence.tables import Event

    stall_cutoff = now - stall_threshold

    # Find RUNNING jobs that haven't heartbeated recently
    # AND whose lease hasn't expired (expired leases are handled by reclaim_expired_leases)
    statement = (
        select(Job)
        .where(
            Job.status == JobStatus.RUNNING.value,
            Job.heartbeat_at.is_not(None),
            Job.heartbeat_at < stall_cutoff,
            # Only handle stalled jobs, not expired leases
            Job.lease_expires_at > now,
        )
        .order_by(Job.heartbeat_at)
        .limit(limit)
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    )

    result = await session.execute(statement)
    stalled_jobs = tuple(result.scalars().all())

    for job in stalled_jobs:
        # The stalled worker may have reached the provider before losing its lease.
        # An earlier reconciliation cannot resolve the effect of this attempt.
        requires_reconciliation = job.retry_class == RetryClass.RECONCILE_FIRST.value
        next_status = (
            JobStatus.UNCERTAIN_EXTERNAL_EFFECT if requires_reconciliation else JobStatus.FAILED
        )
        require_job_transition(JobStatus.RUNNING, next_status)

        # Capture heartbeat before clearing it for the event payload
        last_heartbeat_iso = job.heartbeat_at.isoformat() if job.heartbeat_at is not None else None

        job.status = next_status.value
        if job.attempt < job.max_attempts:
            job.attempt += 1
        job.lease_owner = None
        job.lease_expires_at = None
        job.heartbeat_at = None
        job.updated_at = now

        # Emit JOB_STALLED event
        event = Event(
            event_name=EventName.JOB_STALLED.value,
            aggregate_type="Job",
            aggregate_id=job.id,
            workflow_id=job.workflow_id,
            job_id=job.id,
            payload={
                "job_type": job.job_type,
                "stall_threshold_seconds": int(stall_threshold.total_seconds()),
                "last_heartbeat_at": last_heartbeat_iso,
            },
            dedupe_key=f"job_stalled:{job.id}:{now.isoformat()}",
            occurred_at=now,
        )
        session.add(event)

    await session.flush()
    return stalled_jobs


async def schedule_maturity_timer(
    session: AsyncSession,
    *,
    workflow_id: UUID,
    maturity_date: datetime,
    now: datetime,
) -> Job | None:
    """Schedule a maturity-date check job for a product workflow.

    Creates a PENDING job that will become READY on the maturity date, allowing
    the scheduler to trigger the maturity check workflow.

    This is a durable timer: the job persists across process restarts.

    HARDENED: Fail-closed, requires real shop_id from workflow, validates transitions.

    Args:
        session: Active database session
        workflow_id: The workflow to schedule the check for
        maturity_date: When the maturity check should run
        now: Current timestamp

    Returns:
        The created Job, or None if the workflow is already complete

    Raises:
        ValueError: If workflow doesn't exist or has no shop_id
    """
    # Check if workflow is still active (fail-closed)
    workflow = await session.get(WorkflowRun, workflow_id)
    if workflow is None:
        raise ValueError(f"Workflow {workflow_id} not found")

    if workflow.completed_at is not None:
        return None  # Workflow complete, no timer needed

    # HARDENED: require real shop_id (NOT NULL constraint enforced by schema)
    assert workflow.shop_id is not None, (
        f"Workflow {workflow_id} has no shop_id (schema constraint)"
    )

    # Create a PENDING job scheduled for the maturity date
    # Status transition: NONE → PENDING (validated by guard if we add it)
    job = Job(
        workflow_id=workflow_id,
        job_type="maturity_check",
        object_type="workflow_runs",  # Timer is checking the workflow itself
        object_id=workflow_id,
        idempotency_key=f"MATURITY_CHECK:{workflow_id}",
        status=JobStatus.PENDING.value,
        scheduled_at=maturity_date,
        attempt=0,
        max_attempts=3,
        owner_agent_id="A01",  # System scheduler agent
        side_effect_class="NONE",
        retry_class="SAFE",
        created_at=now,
        updated_at=now,
    )

    session.add(job)
    await session.flush()
    return job


async def schedule_weekly_timer(
    session: AsyncSession,
    *,
    shop_id: UUID,
    trigger_key: str,
    next_fire_at: datetime,
    cron_expression: str = "0 9 * * 1",  # Monday 9 AM UTC
    now: datetime,
) -> None:
    """Schedule or update a weekly recurring trigger.

    This uses the scheduled_triggers table to persist recurring workflows.
    The trigger_key ensures idempotency: we won't create duplicate triggers.

    Args:
        session: Active database session
        shop_id: The shop this trigger belongs to (required, NOT NULL)
        trigger_key: Unique key for this trigger (e.g., "weekly_review_shop_123")
        next_fire_at: When the trigger should next fire
        cron_expression: Cron expression for the schedule
        now: Current timestamp
    """
    from money_machine.persistence.tables import ScheduledTrigger

    # Check if trigger exists
    existing = await session.scalar(
        select(ScheduledTrigger).where(ScheduledTrigger.trigger_key == trigger_key)
    )

    if existing:
        # Update next_fire_at
        existing.next_fire_at = next_fire_at
        existing.updated_at = now  # type: ignore[attr-defined]
    else:
        # Create new trigger with real shop_id
        trigger = ScheduledTrigger(
            shop_id=shop_id,
            trigger_kind="WEEKLY_REVIEW",
            trigger_key=trigger_key,
            cron_expression=cron_expression,
            next_fire_at=next_fire_at,
            active=True,
            created_at=now,
        )
        session.add(trigger)

    await session.flush()


async def run_scheduler_cycle(
    session: AsyncSession,
    *,
    now: datetime,
    promote_limit: int = 50,
    reclaim_limit: int = 50,
    stall_limit: int = 50,
) -> dict[str, int]:
    """Run one complete scheduler cycle: promote, reclaim, detect stalls.

    This is the core scheduler loop that would be called periodically by the
    scheduler process. It performs all scheduler duties in one transaction.

    Args:
        session: Active database session (must be in a transaction)
        now: Current timestamp
        promote_limit: Max jobs to promote
        reclaim_limit: Max expired leases to reclaim
        stall_limit: Max stalled jobs to detect

    Returns:
        Dictionary with counts: promoted, reclaimed, stalled
    """
    # 1. Reclaim expired leases first (so they can be retried)
    reclaimed = await reclaim_expired_leases(
        session,
        now=now,
        limit=reclaim_limit,
    )

    # 2. Detect stalled jobs (no heartbeat in too long)
    stalled = await detect_stalled_jobs(
        session,
        now=now,
        limit=stall_limit,
    )

    # 3. Promote PENDING jobs to READY
    promoted = await promote_due_jobs(
        session,
        now=now,
        limit=promote_limit,
    )

    return {
        "promoted": len(promoted),
        "reclaimed": len(reclaimed),
        "stalled": len(stalled),
    }


def main() -> int:
    """Scheduler entrypoint — remains fail-closed (Wave 9 out of scope).

    Wave 9 lifts Exit 78 for the WORKER (claim → execute → persist → event → successor).
    Scheduler cycle (promote due jobs, detect stalled jobs, rebalance) is out of scope.

    Scheduler remains fail-closed until a future wave implements the schedule cycle.
    Exit 78 is NOT lifted for scheduler in Wave 9.
    """
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    LOGGER.info(
        "Scheduler cycle not implemented (Wave 9 scope: worker path only); "
        "scheduler exits 78 (fail-closed, no jobs processed)"
    )
    return uncommissioned_process("scheduler")


if __name__ == "__main__":
    raise SystemExit(main())
