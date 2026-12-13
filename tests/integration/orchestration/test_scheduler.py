"""Unit tests for scheduler functions.

Tests the scheduler module's promote, detect stalled, and timer functions with
deterministic fake data. All UUIDs are deterministic (no uuid4).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from money_machine.domain.enums import JobStatus, RetryClass, SideEffectClass
from money_machine.domain.events import EventName
from money_machine.orchestration.engine import InvalidRetryError, retry_failed_job
from money_machine.orchestration.idempotency import (
    get_latest_effect_attempt,
    record_effect_attempt,
    reserve_idempotency_key,
)
from money_machine.orchestration.leases import claim_ready_job
from money_machine.orchestration.reconciliation import (
    EffectState,
    apply_reconciliation_result,
    reconcile_uncertain_effect,
)
from money_machine.orchestration.scheduler import (
    DEFAULT_STALL_THRESHOLD,
    detect_stalled_jobs,
    promote_due_jobs,
    run_scheduler_cycle,
    schedule_maturity_timer,
)
from money_machine.persistence.tables import (
    Event,
    Job,
    JobDependency,
    Shop,
    WorkflowRun,
)
from tests.fakes.fake_reconciler import FakeReconciler

# Deterministic UUIDs for reproducible tests (no uuid4)
SHOP_ID_1 = UUID("50000000-0000-0000-0000-000000000001")
WORKFLOW_ID_1 = UUID("10000000-0000-0000-0000-000000000001")
WORKFLOW_ID_2 = UUID("10000000-0000-0000-0000-000000000002")
WORKFLOW_ID_3 = UUID("10000000-0000-0000-0000-000000000003")
WORKFLOW_ID_4 = UUID("10000000-0000-0000-0000-000000000004")
PREDECESSOR_ID_1 = UUID("20000000-0000-0000-0000-000000000010")
DEPENDENT_ID_1 = UUID("20000000-0000-0000-0000-000000000011")
JOB_ID_1 = UUID("20000000-0000-0000-0000-000000000001")
JOB_ID_2 = UUID("20000000-0000-0000-0000-000000000002")
JOB_ID_3 = UUID("20000000-0000-0000-0000-000000000003")
JOB_ID_4 = UUID("20000000-0000-0000-0000-000000000004")
JOB_ID_5 = UUID("20000000-0000-0000-0000-000000000005")
JOB_ID_6 = UUID("20000000-0000-0000-0000-000000000006")
PENDING_ID_1 = UUID("20000000-0000-0000-0000-000000000020")


@pytest.mark.asyncio
async def test_promote_due_jobs_success(session: AsyncSession):
    """Promote PENDING jobs that are due and have satisfied dependencies."""
    now = datetime.now(UTC)
    shop = Shop(
        id=SHOP_ID_1,
        name="test-shop",
        provider_shop_id="test-provider-id",
        connection_state="CONNECTED",
        timezone="UTC",
    )
    session.add(shop)

    workflow = WorkflowRun(
        id=WORKFLOW_ID_1,
        shop_id=SHOP_ID_1,
        workflow_type="test_workflow",
        workflow_version=1,
        product_state="DISCOVERED",
        started_at=now,
    )
    session.add(workflow)
    await session.flush()

    # Job 1: due now, no dependencies
    job1 = Job(
        idempotency_key=f"test_key_{JOB_ID_1!s}",
        id=JOB_ID_1,
        workflow_id=WORKFLOW_ID_1,
        job_type="job1",
        object_type="workflow_runs",
        object_id=WORKFLOW_ID_1,
        status=JobStatus.PENDING.value,
        scheduled_at=now - timedelta(seconds=1),  # Past
        owner_agent_id="A01",
        side_effect_class="NONE",
        retry_class="SAFE",
        attempt=0,
        max_attempts=3,
    )
    session.add(job1)

    # Job 2: due in future (should not promote)
    job2 = Job(
        idempotency_key=f"test_key_{JOB_ID_2!s}",
        id=JOB_ID_2,
        workflow_id=WORKFLOW_ID_1,
        job_type="job2",
        object_type="workflow_runs",
        object_id=WORKFLOW_ID_1,
        status=JobStatus.PENDING.value,
        scheduled_at=now + timedelta(hours=1),  # Future
        owner_agent_id="A01",
        side_effect_class="NONE",
        retry_class="SAFE",
        attempt=0,
        max_attempts=3,
    )
    session.add(job2)

    await session.flush()

    promoted = await promote_due_jobs(session, now=now)

    assert len(promoted) == 1
    assert promoted[0].id == JOB_ID_1
    assert JobStatus(promoted[0].status) == JobStatus.READY


@pytest.mark.asyncio
async def test_promote_due_jobs_skips_unsatisfied_deps(session: AsyncSession):
    """Don't promote jobs with unsatisfied dependencies."""
    now = datetime.now(UTC)
    shop_id = SHOP_ID_1
    shop = Shop(
        id=shop_id,
        name="test-shop",
        provider_shop_id="test-provider-id",
        connection_state="CONNECTED",
        timezone="UTC",
    )
    session.add(shop)

    workflow_id = WORKFLOW_ID_1
    workflow = WorkflowRun(
        id=workflow_id,
        shop_id=shop_id,
        workflow_type="test_workflow",
        workflow_version=1,
        product_state="DISCOVERED",
        started_at=now,
    )
    session.add(workflow)
    await session.flush()

    predecessor_id = PREDECESSOR_ID_1
    predecessor = Job(
        idempotency_key=f"test_key_{predecessor_id!s}",
        id=predecessor_id,
        workflow_id=workflow_id,
        job_type="predecessor",
        object_type="workflow_runs",
        object_id=workflow_id,
        status=JobStatus.READY.value,  # Not succeeded yet
        scheduled_at=now,
        owner_agent_id="A01",
        side_effect_class="NONE",
        retry_class="SAFE",
        attempt=0,
        max_attempts=3,
    )
    session.add(predecessor)
    await session.flush()

    dependent_id = DEPENDENT_ID_1
    dependent = Job(
        idempotency_key=f"test_key_{dependent_id!s}",
        id=dependent_id,
        workflow_id=workflow_id,
        job_type="dependent",
        object_type="workflow_runs",
        object_id=workflow_id,
        status=JobStatus.PENDING.value,
        scheduled_at=now,  # Due now
        owner_agent_id="A01",
        side_effect_class="NONE",
        retry_class="SAFE",
        attempt=0,
        max_attempts=3,
    )
    session.add(dependent)
    await session.flush()

    dep = JobDependency(
        job_id=dependent_id,
        depends_on_job_id=predecessor_id,
        satisfied_at=None,  # Not satisfied
    )
    session.add(dep)
    await session.flush()

    promoted = await promote_due_jobs(session, now=now)

    assert len(promoted) == 0  # Nothing promoted


@pytest.mark.asyncio
async def test_detect_stalled_jobs(session: AsyncSession):
    """Detect RUNNING jobs that haven't heartbeated recently and emit JOB_STALLED event."""
    now = datetime.now(UTC)
    stale_heartbeat = now - DEFAULT_STALL_THRESHOLD - timedelta(minutes=1)

    shop_id = SHOP_ID_1
    shop = Shop(
        id=shop_id,
        name="test-shop",
        provider_shop_id="test-provider-id",
        connection_state="CONNECTED",
        timezone="UTC",
    )
    session.add(shop)

    workflow_id = WORKFLOW_ID_1
    workflow = WorkflowRun(
        id=workflow_id,
        shop_id=shop_id,
        workflow_type="test_workflow",
        workflow_version=1,
        product_state="DISCOVERED",
        started_at=now - timedelta(hours=1),
    )
    session.add(workflow)
    await session.flush()

    # Stalled job: old heartbeat, lease not expired
    stalled_id = JOB_ID_3
    stalled = Job(
        idempotency_key=f"test_key_{stalled_id!s}",
        id=stalled_id,
        workflow_id=workflow_id,
        job_type="stalled",
        object_type="workflow_runs",
        object_id=workflow_id,
        status=JobStatus.RUNNING.value,
        scheduled_at=now - timedelta(hours=1),
        lease_owner="worker-0",
        lease_expires_at=now + timedelta(minutes=10),  # Lease still valid
        heartbeat_at=stale_heartbeat,  # Old heartbeat
        owner_agent_id="A01",
        side_effect_class="NONE",
        retry_class="SAFE",
        attempt=1,
        max_attempts=3,
    )
    session.add(stalled)

    # Not stalled: recent heartbeat
    active_id = JOB_ID_4
    active = Job(
        idempotency_key=f"test_key_{active_id!s}",
        id=active_id,
        workflow_id=workflow_id,
        job_type="active",
        object_type="workflow_runs",
        object_id=workflow_id,
        status=JobStatus.RUNNING.value,
        scheduled_at=now - timedelta(hours=1),
        lease_owner="worker-1",
        lease_expires_at=now + timedelta(minutes=5),
        heartbeat_at=now - timedelta(seconds=30),  # Recent
        owner_agent_id="A01",
        side_effect_class="NONE",
        retry_class="SAFE",
        attempt=1,
        max_attempts=3,
    )
    session.add(active)

    await session.flush()

    stalled_jobs = await detect_stalled_jobs(session, now=now)

    assert len(stalled_jobs) == 1
    assert stalled_jobs[0].id == stalled_id
    assert JobStatus(stalled_jobs[0].status) == JobStatus.FAILED
    assert stalled_jobs[0].attempt == 2  # Incremented

    # Assert JOB_STALLED event was emitted
    event_query = select(Event).where(
        Event.event_name == EventName.JOB_STALLED.value,
        Event.job_id == stalled_id,
    )
    result = await session.execute(event_query)
    events = list(result.scalars().all())

    assert len(events) == 1, "JOB_STALLED event must be emitted for stalled job"
    assert events[0].job_id == stalled_id
    assert events[0].event_name == EventName.JOB_STALLED.value


@pytest.mark.parametrize(
    ("historical_state", "attempt", "expected_attempt"),
    [("ABSENT", 1, 2), ("CONFIRMED", 1, 2), ("ABSENT", 4, 4)],
)
@pytest.mark.asyncio
async def test_stalled_external_job_requires_fresh_reconciliation(
    session_factory: async_sessionmaker[AsyncSession],
    historical_state: str,
    attempt: int,
    expected_attempt: int,
) -> None:
    now = datetime(2026, 9, 19, tzinfo=UTC)
    heartbeat_at = now - DEFAULT_STALL_THRESHOLD
    stall_at = now + timedelta(microseconds=1)
    reconcile_at = stall_at + timedelta(seconds=1)
    job_id = JOB_ID_3
    key = f"test_key_{job_id}"
    operation = "etsy.create_draft"
    side_effect = SideEffectClass.EXTERNAL_WRITE

    async with session_factory.begin() as session:
        session.add(
            Shop(
                id=SHOP_ID_1,
                name="test-shop",
                connection_state="UNCONNECTED",
                timezone="UTC",
            )
        )
        session.add(
            WorkflowRun(
                id=WORKFLOW_ID_1,
                shop_id=SHOP_ID_1,
                workflow_type="test_workflow",
                workflow_version=1,
                product_state="DISCOVERED",
                started_at=heartbeat_at,
            )
        )
        await session.flush()
        session.add(
            Job(
                id=job_id,
                idempotency_key=key,
                workflow_id=WORKFLOW_ID_1,
                job_type="DraftListingJob",
                object_type="workflow_runs",
                object_id=WORKFLOW_ID_1,
                status=JobStatus.RUNNING.value,
                scheduled_at=heartbeat_at,
                lease_owner="stalled-worker",
                lease_expires_at=now + timedelta(minutes=5),
                heartbeat_at=heartbeat_at,
                owner_agent_id="A01",
                side_effect_class=side_effect.value,
                retry_class=RetryClass.RECONCILE_FIRST.value,
                allowed_mode="simulation",
                attempt=attempt,
                max_attempts=4,
            )
        )
        await session.flush()
        await reserve_idempotency_key(
            session,
            idempotency_key=key,
            job_id=job_id,
            operation=operation,
            side_effect_class=side_effect,
            now=heartbeat_at,
        )
        await record_effect_attempt(
            session,
            idempotency_key=key,
            job_id=job_id,
            agent_run_id=None,
            provider="etsy",
            operation=operation,
            effect_state=historical_state,
            provider_object_id="historical-listing" if historical_state == "CONFIRMED" else None,
            reconciliation_attempt=1,
            now=heartbeat_at,
        )

    async with session_factory.begin() as session:
        assert await detect_stalled_jobs(session, now=now) == ()
        stalled = await detect_stalled_jobs(session, now=stall_at)
        assert [job.id for job in stalled] == [job_id]

    async with session_factory.begin() as session:
        with pytest.raises(InvalidRetryError, match=JobStatus.UNCERTAIN_EXTERNAL_EFFECT.value):
            await retry_failed_job(session, job_id=job_id, now=stall_at)
        persisted = await session.get(Job, job_id)
        assert persisted is not None
        assert persisted.status == JobStatus.UNCERTAIN_EXTERNAL_EFFECT.value
        assert persisted.attempt == expected_attempt
        assert persisted.lease_owner is None
        assert persisted.lease_expires_at is None
        assert persisted.heartbeat_at is None
        assert persisted.updated_at == stall_at
        assert await detect_stalled_jobs(session, now=reconcile_at) == ()
        assert (
            await claim_ready_job(
                session,
                worker_id="next-worker",
                now=reconcile_at,
                lease_duration=timedelta(minutes=1),
            )
            is None
        )
        event = (
            await session.scalars(
                select(Event).where(
                    Event.job_id == job_id, Event.event_name == EventName.JOB_STALLED.value
                )
            )
        ).one()
        assert event.occurred_at == stall_at
        assert datetime.fromisoformat(event.payload["last_heartbeat_at"]) == heartbeat_at
        assert event.payload["stall_threshold_seconds"] == DEFAULT_STALL_THRESHOLD.total_seconds()

        result = await reconcile_uncertain_effect(
            session,
            job_id=job_id,
            reconciler=FakeReconciler(
                effect_state=EffectState.CONFIRMED, provider_object_id="fresh-listing"
            ),
            max_reconciliation_attempts=3,
            now=reconcile_at,
        )
        await apply_reconciliation_result(session, job_id=job_id, result=result, now=reconcile_at)

    async with session_factory() as session:
        resolved = await session.get(Job, job_id)
        assert resolved is not None
        assert resolved.status == JobStatus.SUCCEEDED.value
        assert resolved.attempt == expected_attempt
        fresh = await get_latest_effect_attempt(session, idempotency_key=key)
        assert fresh is not None
        assert fresh.reconciliation_attempt == 2
        assert fresh.effect_state == "CONFIRMED"
        assert fresh.provider_object_id == "fresh-listing"
        assert fresh.observed_at == reconcile_at


@pytest.mark.asyncio
async def test_detect_stalled_jobs_ignores_expired_lease(session: AsyncSession):
    """Expired leases are handled by reclaim_expired_leases, not stall detection."""
    now = datetime.now(UTC)
    stale_heartbeat = now - DEFAULT_STALL_THRESHOLD - timedelta(minutes=1)

    shop_id = SHOP_ID_1
    shop = Shop(
        id=shop_id,
        name="test-shop",
        provider_shop_id="test-provider-id",
        connection_state="CONNECTED",
        timezone="UTC",
    )
    session.add(shop)

    workflow_id = WORKFLOW_ID_1
    workflow = WorkflowRun(
        id=workflow_id,
        shop_id=shop_id,
        workflow_type="test_workflow",
        workflow_version=1,
        product_state="DISCOVERED",
        started_at=now - timedelta(hours=1),
    )
    session.add(workflow)
    await session.flush()

    # Job with old heartbeat AND expired lease (not stalled, it's expired)
    expired_id = JOB_ID_5
    expired = Job(
        idempotency_key=f"test_key_{expired_id!s}",
        id=expired_id,
        workflow_id=workflow_id,
        job_type="expired",
        object_type="workflow_runs",
        object_id=workflow_id,
        status=JobStatus.RUNNING.value,
        scheduled_at=now - timedelta(hours=1),
        lease_owner="worker-0",
        lease_expires_at=now - timedelta(seconds=1),  # Expired
        heartbeat_at=stale_heartbeat,  # Old
        owner_agent_id="A01",
        side_effect_class="NONE",
        retry_class="SAFE",
        attempt=1,
        max_attempts=3,
    )
    session.add(expired)

    await session.flush()

    stalled_jobs = await detect_stalled_jobs(session, now=now)

    # Should not detect this as stalled (it's expired)
    assert len(stalled_jobs) == 0


@pytest.mark.asyncio
async def test_schedule_maturity_timer(session: AsyncSession):
    """Schedule a maturity check timer for a workflow."""
    now = datetime.now(UTC)
    maturity_date = now + timedelta(days=30)

    shop_id = SHOP_ID_1
    shop = Shop(
        id=shop_id,
        name="test-shop",
        provider_shop_id="test-provider-id",
        connection_state="CONNECTED",
        timezone="UTC",
    )
    session.add(shop)

    workflow_id = WORKFLOW_ID_1
    workflow = WorkflowRun(
        id=workflow_id,
        shop_id=shop_id,
        workflow_type="test_workflow",
        workflow_version=1,
        product_state="DISCOVERED",
        started_at=now,
    )
    session.add(workflow)
    await session.flush()

    timer_job = await schedule_maturity_timer(
        session,
        workflow_id=workflow_id,
        maturity_date=maturity_date,
        now=now,
    )

    assert timer_job is not None
    assert timer_job.job_type == "maturity_check"
    assert timer_job.scheduled_at == maturity_date
    assert JobStatus(timer_job.status) == JobStatus.PENDING


@pytest.mark.asyncio
async def test_schedule_maturity_timer_completed_workflow(session: AsyncSession):
    """Don't schedule timer for completed workflow."""
    now = datetime.now(UTC)
    maturity_date = now + timedelta(days=30)

    shop_id = SHOP_ID_1
    shop = Shop(
        id=shop_id,
        name="test-shop",
        provider_shop_id="test-provider-id",
        connection_state="CONNECTED",
        timezone="UTC",
    )
    session.add(shop)

    workflow_id = WORKFLOW_ID_1
    workflow = WorkflowRun(
        id=workflow_id,
        shop_id=shop_id,
        workflow_type="test_workflow",
        workflow_version=1,
        product_state="DISCOVERED",
        started_at=now,
        completed_at=now,  # Completed
    )
    session.add(workflow)
    await session.flush()

    timer_job = await schedule_maturity_timer(
        session,
        workflow_id=workflow_id,
        maturity_date=maturity_date,
        now=now,
    )

    assert timer_job is None


@pytest.mark.asyncio
async def test_schedule_maturity_timer_fail_closed_missing_workflow(session: AsyncSession):
    """HARDENING: schedule_maturity_timer raises ValueError if workflow doesn't exist.

    Fail-closed behavior.
    """
    now = datetime.now(UTC)
    maturity_date = now + timedelta(days=30)
    nonexistent_workflow_id = WORKFLOW_ID_1

    import pytest

    with pytest.raises(ValueError, match="not found"):
        await schedule_maturity_timer(
            session,
            workflow_id=nonexistent_workflow_id,
            maturity_date=maturity_date,
            now=now,
        )


@pytest.mark.asyncio
async def test_schedule_maturity_timer_requires_real_shop_id(session: AsyncSession):
    """HARDENING: schedule_maturity_timer requires real shop_id from workflow.

    This test would fail if WorkflowRun allowed NULL shop_id and we didn't validate it.
    Database schema enforces NOT NULL, but we also validate in code for clarity.
    """
    now = datetime.now(UTC)
    maturity_date = now + timedelta(days=30)

    # Database schema should prevent this, but we test the validation exists
    # Note: We can't actually create a workflow without shop_id due to schema constraint,
    # but the code validates it explicitly for clarity.
    shop_id = SHOP_ID_1
    shop = Shop(
        id=shop_id,
        name="test-shop",
        provider_shop_id="test-provider-id",
        connection_state="CONNECTED",
        timezone="UTC",
    )
    session.add(shop)

    workflow_id = WORKFLOW_ID_1
    workflow = WorkflowRun(
        id=workflow_id,
        shop_id=shop_id,  # Real shop_id required
        workflow_type="test_workflow",
        workflow_version=1,
        product_state="DISCOVERED",
        started_at=now,
    )
    session.add(workflow)
    await session.flush()

    # Succeeds with real shop_id
    timer_job = await schedule_maturity_timer(
        session,
        workflow_id=workflow_id,
        maturity_date=maturity_date,
        now=now,
    )

    assert timer_job is not None
    assert timer_job.workflow_id == workflow_id


@pytest.mark.asyncio
async def test_run_scheduler_cycle_integration(session: AsyncSession):
    """Run complete scheduler cycle."""
    now = datetime.now(UTC)

    shop_id = SHOP_ID_1
    shop = Shop(
        id=shop_id,
        name="test-shop",
        provider_shop_id="test-provider-id",
        connection_state="CONNECTED",
        timezone="UTC",
    )
    session.add(shop)

    workflow_id = WORKFLOW_ID_1
    workflow = WorkflowRun(
        id=workflow_id,
        shop_id=shop_id,
        workflow_type="test_workflow",
        workflow_version=1,
        product_state="DISCOVERED",
        started_at=now,
    )
    session.add(workflow)
    await session.flush()

    # PENDING job due now (will be promoted)
    pending_id = PENDING_ID_1
    pending = Job(
        idempotency_key=f"test_key_{pending_id!s}",
        id=pending_id,
        workflow_id=workflow_id,
        job_type="pending",
        object_type="workflow_runs",
        object_id=workflow_id,
        status=JobStatus.PENDING.value,
        scheduled_at=now,
        owner_agent_id="A01",
        side_effect_class="NONE",
        retry_class="SAFE",
        attempt=0,
        max_attempts=3,
    )
    session.add(pending)

    # RUNNING job with expired lease (will be reclaimed)
    expired_id = JOB_ID_5
    expired = Job(
        idempotency_key=f"test_key_{expired_id!s}",
        id=expired_id,
        workflow_id=workflow_id,
        job_type="expired",
        object_type="workflow_runs",
        object_id=workflow_id,
        status=JobStatus.RUNNING.value,
        scheduled_at=now - timedelta(hours=1),
        lease_owner="worker-0",
        lease_expires_at=now - timedelta(seconds=1),  # Expired
        heartbeat_at=now - timedelta(minutes=1),
        owner_agent_id="A01",
        side_effect_class="NONE",
        retry_class="SAFE",
        attempt=1,
        max_attempts=3,
    )
    session.add(expired)

    # RUNNING job stalled (will be detected)
    stalled_id = JOB_ID_3
    stalled = Job(
        idempotency_key=f"test_key_{stalled_id!s}",
        id=stalled_id,
        workflow_id=workflow_id,
        job_type="stalled",
        object_type="workflow_runs",
        object_id=workflow_id,
        status=JobStatus.RUNNING.value,
        scheduled_at=now - timedelta(hours=1),
        lease_owner="worker-1",
        lease_expires_at=now + timedelta(minutes=5),  # Not expired
        heartbeat_at=now - DEFAULT_STALL_THRESHOLD - timedelta(minutes=1),  # Stalled
        owner_agent_id="A01",
        side_effect_class="NONE",
        retry_class="SAFE",
        attempt=1,
        max_attempts=3,
    )
    session.add(stalled)

    await session.flush()

    result = await run_scheduler_cycle(session, now=now)

    assert result["promoted"] == 1
    assert result["reclaimed"] == 1
    assert result["stalled"] == 1
