"""Integration tests for uncertain-effect reconciliation.

These tests use a real PostgreSQL database to verify the reconciliation workflow:
1. Job in UNCERTAIN_EXTERNAL_EFFECT
2. Query idempotency_records and effect_attempts
3. Call provider reconciler (fake for tests)
4. Record new effect_attempts row
5. Transition job to appropriate status

All tests use deterministic UUIDs (no uuid4) for reproducibility.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from money_machine.domain.enums import JobStatus, RetryClass, SideEffectClass
from money_machine.orchestration.idempotency import (
    get_latest_effect_attempt,
    record_effect_attempt,
    reserve_idempotency_key,
)
from money_machine.orchestration.reconciliation import (
    EffectState,
    ReconciliationBudgetExhausted,
    ReconciliationResult,
    apply_reconciliation_result,
    reconcile_uncertain_effect,
)
from money_machine.persistence.tables import Job, Shop, WorkflowRun
from tests.fakes.fake_reconciler import FakeReconciler
from tests.integration.factories import make_job

# Deterministic UUIDs for tests (no uuid4)
JOB_ID_1 = UUID("00000000-0000-0000-0000-000000000001")
WORKFLOW_ID_1 = UUID("10000000-0000-0000-0000-000000000001")
SHOP_ID_1 = UUID("50000000-0000-0000-0000-000000000001")
OBJECT_ID_1 = UUID("20000000-0000-0000-0000-000000000001")
AGENT_RUN_ID_1 = UUID("30000000-0000-0000-0000-000000000001")


async def create_uncertain_job(
    session: AsyncSession,
    *,
    job_id: UUID,
    idempotency_key: str,
    now: datetime,
) -> Job:
    """Helper to create a job in UNCERTAIN_EXTERNAL_EFFECT."""
    # Create shop first (required by workflow_runs)
    shop = Shop(
        id=SHOP_ID_1,
        name="test-shop",
        connection_state="UNCONNECTED",
        timezone="UTC",
        active=True,
    )
    session.add(shop)
    await session.flush()

    # Create workflow run (required by jobs)
    workflow_run = WorkflowRun(
        id=WORKFLOW_ID_1,
        shop_id=shop.id,
        workflow_type="ProductLifecycleWorkflow",
        workflow_version=1,
        product_state="DISCOVERED",
        started_at=now,
    )
    session.add(workflow_run)
    await session.flush()

    # Now create the job
    job = Job(
        id=job_id,
        workflow_id=WORKFLOW_ID_1,
        job_type="DraftListingJob",
        object_type="EtsyListing",
        object_id=OBJECT_ID_1,
        owner_agent_id="A01",
        status=JobStatus.UNCERTAIN_EXTERNAL_EFFECT.value,
        input={},
        success_contract={},
        scheduled_at=now,
        attempt=0,
        max_attempts=3,
        idempotency_key=idempotency_key,
        side_effect_class=SideEffectClass.EXTERNAL_WRITE.value,
        retry_class=RetryClass.RECONCILE_FIRST.value,
        allowed_mode="simulation",
        created_at=now,
        updated_at=now,
    )
    session.add(job)
    await session.flush()
    return job


@pytest.mark.asyncio
async def test_reconcile_uncertain_effect_confirmed(session: AsyncSession) -> None:
    """Reconcile UNCERTAIN_EXTERNAL_EFFECT job to SUCCEEDED when effect is CONFIRMED."""
    now = datetime(2026, 9, 19, 2, 0, 0, tzinfo=UTC)
    idempotency_key = "test-key-1"

    # Create job
    await create_uncertain_job(session, job_id=JOB_ID_1, idempotency_key=idempotency_key, now=now)

    # Reserve idempotency key
    await reserve_idempotency_key(
        session,
        idempotency_key=idempotency_key,
        job_id=JOB_ID_1,
        operation="etsy.create_draft",
        side_effect_class=SideEffectClass.EXTERNAL_WRITE,
        now=now,
    )

    # Record initial uncertain effect
    await record_effect_attempt(
        session,
        idempotency_key=idempotency_key,
        job_id=JOB_ID_1,
        agent_run_id=AGENT_RUN_ID_1,
        provider="etsy",
        operation="etsy.create_draft",
        effect_state="UNKNOWN",
        provider_object_id=None,
        reconciliation_attempt=0,
        now=now,
    )

    # Reconcile with fake reconciler that returns CONFIRMED
    reconciler = FakeReconciler(
        effect_state=EffectState.CONFIRMED,
        provider_object_id="listing-123",
    )

    result = await reconcile_uncertain_effect(
        session,
        job_id=JOB_ID_1,
        reconciler=reconciler,
        max_reconciliation_attempts=3,
        now=now,
    )

    assert result.effect_state == EffectState.CONFIRMED
    assert result.next_job_status == JobStatus.SUCCEEDED
    assert result.reconciliation_attempt == 1
    assert result.provider_object_id == "listing-123"
    assert "CONFIRMED" in result.reason

    # Verify effect_attempts row was created
    latest = await get_latest_effect_attempt(session, idempotency_key=idempotency_key)
    assert latest is not None
    assert latest.reconciliation_attempt == 1
    assert latest.effect_state == "CONFIRMED"
    assert latest.provider_object_id == "listing-123"


@pytest.mark.asyncio
async def test_reconcile_uncertain_effect_absent(session: AsyncSession) -> None:
    """Reconcile UNCERTAIN_EXTERNAL_EFFECT job to FAILED when effect is ABSENT."""
    now = datetime(2026, 9, 19, 2, 0, 0, tzinfo=UTC)
    idempotency_key = "test-key-1"

    # Create job
    await create_uncertain_job(session, job_id=JOB_ID_1, idempotency_key=idempotency_key, now=now)

    # Reserve idempotency key
    await reserve_idempotency_key(
        session,
        idempotency_key=idempotency_key,
        job_id=JOB_ID_1,
        operation="etsy.create_draft",
        side_effect_class=SideEffectClass.EXTERNAL_WRITE,
        now=now,
    )

    # Record initial uncertain effect
    await record_effect_attempt(
        session,
        idempotency_key=idempotency_key,
        job_id=JOB_ID_1,
        agent_run_id=AGENT_RUN_ID_1,
        provider="etsy",
        operation="etsy.create_draft",
        effect_state="UNKNOWN",
        provider_object_id=None,
        reconciliation_attempt=0,
        now=now,
    )

    # Reconcile with fake reconciler that returns ABSENT
    reconciler = FakeReconciler(
        effect_state=EffectState.ABSENT,
        provider_object_id=None,
    )

    result = await reconcile_uncertain_effect(
        session,
        job_id=JOB_ID_1,
        reconciler=reconciler,
        max_reconciliation_attempts=3,
        now=now,
    )

    assert result.effect_state == EffectState.ABSENT
    assert result.next_job_status == JobStatus.FAILED
    assert result.reconciliation_attempt == 1
    assert result.provider_object_id is None
    assert "ABSENT" in result.reason

    # Verify effect_attempts row
    latest = await get_latest_effect_attempt(session, idempotency_key=idempotency_key)
    assert latest is not None
    assert latest.effect_state == "ABSENT"
    assert latest.provider_object_id is None


@pytest.mark.asyncio
async def test_reconcile_uncertain_effect_unknown_stays_uncertain(
    session: AsyncSession,
) -> None:
    """Reconcile UNCERTAIN_EXTERNAL_EFFECT stays uncertain if budget remains."""
    now = datetime(2026, 9, 19, 2, 0, 0, tzinfo=UTC)
    idempotency_key = "test-key-1"

    # Create job
    await create_uncertain_job(session, job_id=JOB_ID_1, idempotency_key=idempotency_key, now=now)

    # Reserve idempotency key
    await reserve_idempotency_key(
        session,
        idempotency_key=idempotency_key,
        job_id=JOB_ID_1,
        operation="etsy.create_draft",
        side_effect_class=SideEffectClass.EXTERNAL_WRITE,
        now=now,
    )

    # Record initial uncertain effect
    await record_effect_attempt(
        session,
        idempotency_key=idempotency_key,
        job_id=JOB_ID_1,
        agent_run_id=AGENT_RUN_ID_1,
        provider="etsy",
        operation="etsy.create_draft",
        effect_state="UNKNOWN",
        provider_object_id=None,
        reconciliation_attempt=0,
        now=now,
    )

    # Reconcile with fake reconciler that returns UNKNOWN
    reconciler = FakeReconciler(
        effect_state=EffectState.UNKNOWN,
        provider_object_id=None,
    )

    result = await reconcile_uncertain_effect(
        session,
        job_id=JOB_ID_1,
        reconciler=reconciler,
        max_reconciliation_attempts=3,
        now=now,
    )

    assert result.effect_state == EffectState.UNKNOWN
    assert result.next_job_status == JobStatus.UNCERTAIN_EXTERNAL_EFFECT
    assert result.reconciliation_attempt == 1
    assert "still UNKNOWN after 1 attempts" in result.reason


@pytest.mark.asyncio
async def test_reconcile_uncertain_effect_budget_exhausted(session: AsyncSession) -> None:
    """Reconcile moves to BLOCKED when reconciliation budget is exhausted."""
    now = datetime(2026, 9, 19, 2, 0, 0, tzinfo=UTC)
    idempotency_key = "test-key-1"

    # Create job
    await create_uncertain_job(session, job_id=JOB_ID_1, idempotency_key=idempotency_key, now=now)

    # Reserve idempotency key
    await reserve_idempotency_key(
        session,
        idempotency_key=idempotency_key,
        job_id=JOB_ID_1,
        operation="etsy.create_draft",
        side_effect_class=SideEffectClass.EXTERNAL_WRITE,
        now=now,
    )

    # Record initial uncertain effect
    await record_effect_attempt(
        session,
        idempotency_key=idempotency_key,
        job_id=JOB_ID_1,
        agent_run_id=AGENT_RUN_ID_1,
        provider="etsy",
        operation="etsy.create_draft",
        effect_state="UNKNOWN",
        provider_object_id=None,
        reconciliation_attempt=0,
        now=now,
    )

    # Reconcile twice more to reach attempt 2
    await record_effect_attempt(
        session,
        idempotency_key=idempotency_key,
        job_id=JOB_ID_1,
        agent_run_id=None,
        provider="etsy",
        operation="etsy.create_draft",
        effect_state="UNKNOWN",
        provider_object_id=None,
        reconciliation_attempt=1,
        now=now,
    )

    await record_effect_attempt(
        session,
        idempotency_key=idempotency_key,
        job_id=JOB_ID_1,
        agent_run_id=None,
        provider="etsy",
        operation="etsy.create_draft",
        effect_state="UNKNOWN",
        provider_object_id=None,
        reconciliation_attempt=2,
        now=now,
    )

    # Reconcile with fake reconciler that returns UNKNOWN (attempt 3, at budget)
    reconciler = FakeReconciler(
        effect_state=EffectState.UNKNOWN,
        provider_object_id=None,
    )

    result = await reconcile_uncertain_effect(
        session,
        job_id=JOB_ID_1,
        reconciler=reconciler,
        max_reconciliation_attempts=3,
        now=now,
    )

    assert result.effect_state == EffectState.UNKNOWN
    assert result.next_job_status == JobStatus.BLOCKED
    assert result.reconciliation_attempt == 3
    assert "reconciliation budget exhausted" in result.reason

    await apply_reconciliation_result(session, job_id=JOB_ID_1, result=result, now=now)
    job = await session.get(Job, JOB_ID_1)
    assert job is not None and job.status == JobStatus.BLOCKED.value


@pytest.mark.asyncio
async def test_reconcile_raises_if_not_uncertain(session: AsyncSession) -> None:
    """reconcile_uncertain_effect raises ValueError if job is not UNCERTAIN_EXTERNAL_EFFECT."""
    now = datetime(2026, 9, 19, 2, 0, 0, tzinfo=UTC)
    idempotency_key = "test-key-1"

    # Create shop first
    shop = Shop(
        id=SHOP_ID_1,
        name="test-shop",
        connection_state="UNCONNECTED",
        timezone="UTC",
        active=True,
    )
    session.add(shop)
    await session.flush()

    # Create workflow run
    workflow_run = WorkflowRun(
        id=WORKFLOW_ID_1,
        shop_id=shop.id,
        workflow_type="ProductLifecycleWorkflow",
        workflow_version=1,
        product_state="DISCOVERED",
        started_at=now,
    )
    session.add(workflow_run)
    await session.flush()

    # Create job in FAILED status
    job = Job(
        id=JOB_ID_1,
        workflow_id=WORKFLOW_ID_1,
        job_type="DraftListingJob",
        object_type="EtsyListing",
        object_id=OBJECT_ID_1,
        owner_agent_id="A01",
        status=JobStatus.FAILED.value,
        input={},
        success_contract={},
        scheduled_at=now,
        attempt=0,
        max_attempts=3,
        idempotency_key=idempotency_key,
        side_effect_class=SideEffectClass.EXTERNAL_WRITE.value,
        retry_class=RetryClass.SAFE.value,
        allowed_mode="simulation",
        created_at=now,
        updated_at=now,
    )
    session.add(job)
    await session.flush()

    # Reserve idempotency key
    await reserve_idempotency_key(
        session,
        idempotency_key=idempotency_key,
        job_id=JOB_ID_1,
        operation="etsy.create_draft",
        side_effect_class=SideEffectClass.EXTERNAL_WRITE,
        now=now,
    )

    reconciler = FakeReconciler(effect_state=EffectState.CONFIRMED)

    with pytest.raises(ValueError, match="expected UNCERTAIN_EXTERNAL_EFFECT"):
        await reconcile_uncertain_effect(
            session,
            job_id=JOB_ID_1,
            reconciler=reconciler,
            now=now,
        )


@pytest.mark.asyncio
async def test_apply_reconciliation_rejects_unrecorded_result(session: AsyncSession) -> None:
    now = datetime(2026, 9, 19, 2, 0, 0, tzinfo=UTC)
    job = await create_uncertain_job(
        session, job_id=JOB_ID_1, idempotency_key="unrecorded-observation", now=now
    )
    result = ReconciliationResult(
        effect_state=EffectState.CONFIRMED,
        next_job_status=JobStatus.SUCCEEDED,
        reconciliation_attempt=1,
        provider_object_id="listing-123",
        reason="caller assertion",
    )

    with pytest.raises(ValueError):
        await apply_reconciliation_result(session, job_id=job.id, result=result, now=now)

    assert job.status == JobStatus.UNCERTAIN_EXTERNAL_EFFECT.value


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mismatch",
    [
        "running",
        "cross-job",
        "later-episode",
        "same-tick-episode",
        "superseded",
        "outcome",
        "block-with-budget",
        "forged-budget",
    ],
)
async def test_apply_reconciliation_requires_current_observation(
    session: AsyncSession, mismatch: str
) -> None:
    now = datetime(2026, 9, 19, 2, 0, 0, tzinfo=UTC)
    job = await create_uncertain_job(
        session, job_id=JOB_ID_1, idempotency_key="bound-observation", now=now
    )
    await reserve_idempotency_key(
        session,
        idempotency_key=job.idempotency_key,
        job_id=job.id,
        operation="etsy.create_draft",
        side_effect_class=SideEffectClass.EXTERNAL_WRITE,
        now=now,
    )
    reconciler = FakeReconciler(effect_state=EffectState.UNKNOWN, provider_object_id=None)
    result = await reconcile_uncertain_effect(
        session, job_id=job.id, reconciler=reconciler, now=now
    )
    if mismatch == "running":
        job.status = JobStatus.RUNNING.value
    elif mismatch == "cross-job":
        workflow = await session.get(WorkflowRun, job.workflow_id)
        assert workflow is not None
        job = await make_job(session, workflow, status=JobStatus.UNCERTAIN_EXTERNAL_EFFECT.value)
        job.updated_at = now
        await session.flush()
        await reserve_idempotency_key(
            session,
            idempotency_key=job.idempotency_key,
            job_id=job.id,
            operation="etsy.create_draft",
            side_effect_class=SideEffectClass.EXTERNAL_WRITE,
            now=now,
        )
        await reconcile_uncertain_effect(session, job_id=job.id, reconciler=reconciler, now=now)
    elif mismatch == "later-episode":
        now += timedelta(seconds=1)
        job.updated_at = now
    elif mismatch == "same-tick-episode":
        job.attempt += 1
    elif mismatch == "superseded":
        await reconcile_uncertain_effect(session, job_id=job.id, reconciler=reconciler, now=now)
    elif mismatch == "outcome":
        result = replace(result, effect_state=EffectState.ABSENT, next_job_status=JobStatus.FAILED)
    elif mismatch == "block-with-budget":
        result = replace(result, next_job_status=JobStatus.BLOCKED)
    elif mismatch == "forged-budget":
        result = replace(result, next_job_status=JobStatus.BLOCKED, max_reconciliation_attempts=1)
    await session.flush()
    previous = job.status

    with pytest.raises(ValueError):
        await apply_reconciliation_result(session, job_id=job.id, result=result, now=now)

    assert job.status == previous


@pytest.mark.asyncio
@pytest.mark.parametrize("advanced", [False, True])
async def test_apply_reconciliation_refreshes_job_and_reads_committed_observation(
    session_factory: async_sessionmaker[AsyncSession], advanced: bool
) -> None:
    now = datetime(2026, 9, 19, 2, 0, 0, tzinfo=UTC)
    key = "committed-observation"
    async with session_factory.begin() as writer:
        await create_uncertain_job(writer, job_id=JOB_ID_1, idempotency_key=key, now=now)
        await reserve_idempotency_key(
            writer,
            idempotency_key=key,
            job_id=JOB_ID_1,
            operation="etsy.create_draft",
            side_effect_class=SideEffectClass.EXTERNAL_WRITE,
            now=now,
        )
        result = await reconcile_uncertain_effect(
            writer,
            job_id=JOB_ID_1,
            reconciler=FakeReconciler(effect_state=EffectState.ABSENT),
            now=now,
        )

    async with session_factory.begin() as reader:
        cached = await reader.get(Job, JOB_ID_1)
        assert cached is not None and cached.status == JobStatus.UNCERTAIN_EXTERNAL_EFFECT.value
        if advanced:
            async with session_factory.begin() as writer:
                changed = await writer.get(Job, JOB_ID_1)
                assert changed is not None
                changed.status = JobStatus.RUNNING.value
            assert cached.status == JobStatus.UNCERTAIN_EXTERNAL_EFFECT.value
            with pytest.raises(ValueError, match="expected UNCERTAIN_EXTERNAL_EFFECT"):
                await apply_reconciliation_result(reader, job_id=JOB_ID_1, result=result, now=now)
            assert cached.status == JobStatus.RUNNING.value
        else:
            await apply_reconciliation_result(reader, job_id=JOB_ID_1, result=result, now=now)
            assert cached.status == JobStatus.FAILED.value


@pytest.mark.asyncio
async def test_reconcile_raises_if_budget_exceeded(session: AsyncSession) -> None:
    """reconcile_uncertain_effect raises ReconciliationBudgetExhausted if attempts > max."""
    now = datetime(2026, 9, 19, 2, 0, 0, tzinfo=UTC)
    idempotency_key = "test-key-1"

    # Create job
    await create_uncertain_job(session, job_id=JOB_ID_1, idempotency_key=idempotency_key, now=now)

    # Reserve idempotency key
    await reserve_idempotency_key(
        session,
        idempotency_key=idempotency_key,
        job_id=JOB_ID_1,
        operation="etsy.create_draft",
        side_effect_class=SideEffectClass.EXTERNAL_WRITE,
        now=now,
    )

    # Exhaust the budget (attempts 0, 1, 2, 3)
    for attempt in range(4):
        await record_effect_attempt(
            session,
            idempotency_key=idempotency_key,
            job_id=JOB_ID_1,
            agent_run_id=AGENT_RUN_ID_1 if attempt == 0 else None,
            provider="etsy",
            operation="etsy.create_draft",
            effect_state="UNKNOWN",
            provider_object_id=None,
            reconciliation_attempt=attempt,
            now=now,
        )

    # Next reconciliation should raise
    reconciler = FakeReconciler(effect_state=EffectState.UNKNOWN)

    with pytest.raises(ReconciliationBudgetExhausted, match="reconciliation budget exhausted"):
        await reconcile_uncertain_effect(
            session,
            job_id=JOB_ID_1,
            reconciler=reconciler,
            max_reconciliation_attempts=3,
            now=now,
        )


@pytest.mark.asyncio
async def test_absent_to_failed_allows_retry_after_reconciliation(session: AsyncSession) -> None:
    """After reconciliation determines ABSENT → FAILED, retry evaluation is allowed.

    This is the blocker fix: RECONCILE_FIRST should not block retry after reconciliation
    has resolved the effect state. The is_reconciliation_resolved helper returns True,
    allowing evaluate_retry to proceed.
    """
    now = datetime(2026, 9, 19, 2, 0, 0, tzinfo=UTC)
    idempotency_key = "test-key-1"

    # Create job in UNCERTAIN state with RECONCILE_FIRST retry class
    job = await create_uncertain_job(
        session, job_id=JOB_ID_1, idempotency_key=idempotency_key, now=now
    )

    # Create idempotency record
    await reserve_idempotency_key(
        session,
        idempotency_key=idempotency_key,
        job_id=JOB_ID_1,
        operation="etsy.create_draft",
        side_effect_class=SideEffectClass.EXTERNAL_WRITE,
        now=now,
    )

    # Reconcile: provider says ABSENT
    reconciler = FakeReconciler(effect_state=EffectState.ABSENT, provider_object_id=None)
    result = await reconcile_uncertain_effect(
        session, job_id=JOB_ID_1, reconciler=reconciler, max_reconciliation_attempts=3, now=now
    )

    assert result.effect_state == EffectState.ABSENT
    assert result.next_job_status == JobStatus.FAILED

    # Apply the result: UNCERTAIN → FAILED
    await apply_reconciliation_result(session, job_id=JOB_ID_1, result=result, now=now)

    # Verify job is now FAILED
    await session.refresh(job)
    assert job.status == JobStatus.FAILED.value
    assert job.retry_class == RetryClass.RECONCILE_FIRST.value

    # Prove reconciliation is resolved
    from money_machine.orchestration.idempotency import is_reconciliation_resolved

    resolved = await is_reconciliation_resolved(session, idempotency_key=idempotency_key)
    assert resolved is True

    # Before fix: must_reconcile_first would return True, blocking retry
    # After fix: with reconciliation_resolved=True, must_reconcile_first returns False
    from money_machine.orchestration.retry import evaluate_retry, must_reconcile_first

    # Check gate
    requires_reconcile = must_reconcile_first(
        JobStatus.FAILED, RetryClass.RECONCILE_FIRST, reconciliation_resolved=True
    )
    assert requires_reconcile is False

    # Now evaluate_retry with RECONCILE_FIRST and reconciliation_resolved=True should allow retry
    decision = evaluate_retry(
        retry_class=RetryClass.RECONCILE_FIRST,  # Keep original retry class (no SAFE swap)
        current_attempt=job.attempt,
        max_attempts=job.max_attempts,
        reconciliation_resolved=True,  # Pass resolved flag to evaluate_retry
        now=now,
    )

    # Retry should be allowed (budget permitting)
    assert decision.can_retry is True
    assert "resolved" in decision.reason


@pytest.mark.asyncio
async def test_reconcile_first_can_retry_after_absent_via_engine(session: AsyncSession) -> None:
    """R5 proving test: RECONCILE_FIRST job can retry after ABSENT reconciliation.

    Uses engine.retry_failed_job to prove the full retry path works.

    Flow:
    1. Job fails with UNCERTAIN_EXTERNAL_EFFECT (RECONCILE_FIRST)
    2. Reconcile → ABSENT (job → FAILED)
    3. retry_failed_job should detect resolved reconciliation and allow retry
    """
    from money_machine.orchestration.engine import retry_failed_job

    now = datetime(2026, 9, 19, 12, 0, 0, tzinfo=UTC)
    idempotency_key = "publish-123-attempt-1"

    # Create job in UNCERTAIN_EXTERNAL_EFFECT (RECONCILE_FIRST)
    job = await create_uncertain_job(
        session,
        job_id=JOB_ID_1,
        idempotency_key=idempotency_key,
        now=now,
    )

    # Create idempotency record
    await reserve_idempotency_key(
        session,
        idempotency_key=idempotency_key,
        job_id=JOB_ID_1,
        operation="etsy.create_draft",
        side_effect_class=SideEffectClass.EXTERNAL_WRITE,
        now=now,
    )

    # Reconcile: provider says ABSENT → job transitions to FAILED
    reconciler = FakeReconciler(effect_state=EffectState.ABSENT, provider_object_id=None)
    result = await reconcile_uncertain_effect(
        session,
        job_id=JOB_ID_1,
        reconciler=reconciler,
        max_reconciliation_attempts=3,
        now=now,
    )

    assert result.effect_state == EffectState.ABSENT
    assert result.next_job_status == JobStatus.FAILED

    # Apply the result: UNCERTAIN → FAILED
    await apply_reconciliation_result(session, job_id=JOB_ID_1, result=result, now=now)

    # Verify job is now FAILED
    await session.refresh(job)
    assert job.status == JobStatus.FAILED.value
    assert job.retry_class == RetryClass.RECONCILE_FIRST.value

    # Now retry the job via engine.retry_failed_job
    # This should detect that reconciliation is resolved and allow retry
    retried_job = await retry_failed_job(
        session,
        job_id=JOB_ID_1,
        now=now,
    )

    # Verify retry succeeded
    assert retried_job.status == JobStatus.READY.value
    # Attempt stays at 0 (will increment when claimed/executed, not when retried)
    assert retried_job.attempt == 0
    assert retried_job.scheduled_at is not None  # Has a scheduled time (backoff applied)


@pytest.mark.asyncio
async def test_engine_reconcile_uncertain_effect_e2e(session: AsyncSession) -> None:
    """E2E test: engine.reconcile_uncertain_effect operator path.

    Proves the full reconciliation path through engine:
    1. Create UNCERTAIN_EXTERNAL_EFFECT job with effect_attempt
    2. Call engine.reconcile_uncertain_effect (operator surface)
    3. Verify job transitions to determined state (SUCCEEDED or FAILED)
    4. Verify effect_attempt record updated
    """
    from money_machine.orchestration.engine import reconcile_uncertain_effect as engine_reconcile

    now = datetime(2026, 9, 19, 15, 0, 0, tzinfo=UTC)
    idempotency_key = "listing-456-publish-attempt"

    # Create job in UNCERTAIN_EXTERNAL_EFFECT
    job = await create_uncertain_job(
        session,
        job_id=JOB_ID_1,
        idempotency_key=idempotency_key,
        now=now,
    )

    # Create idempotency record
    await reserve_idempotency_key(
        session,
        idempotency_key=idempotency_key,
        job_id=JOB_ID_1,
        operation="etsy.create_draft",
        side_effect_class=SideEffectClass.EXTERNAL_WRITE,
        now=now,
    )

    # Record initial uncertain effect
    await record_effect_attempt(
        session,
        idempotency_key=idempotency_key,
        job_id=JOB_ID_1,
        agent_run_id=AGENT_RUN_ID_1,
        provider="etsy",
        operation="etsy.create_draft",
        effect_state="UNKNOWN",
        provider_object_id=None,
        reconciliation_attempt=0,
        now=now,
    )

    # Operator determines effect was CONFIRMED after manual verification
    effect_attempt = await engine_reconcile(
        session,
        job_id=JOB_ID_1,
        effect_state="CONFIRMED",
        provider_object_id="listing-etsy-789",
        now=now,
    )

    # Verify effect_attempt updated
    assert effect_attempt.effect_state == "CONFIRMED"
    assert effect_attempt.provider_object_id == "listing-etsy-789"
    # reconciliation_attempt tracks automated queries, not manual operator reconciliation
    # So it should remain 0 (no automated queries were made)
    assert effect_attempt.reconciliation_attempt == 0

    # Verify job transitioned to SUCCEEDED
    await session.refresh(job)
    assert job.status == JobStatus.SUCCEEDED.value

    # Prove engine path recorded the outcome
    latest = await get_latest_effect_attempt(session, idempotency_key=idempotency_key)
    assert latest is not None
    assert latest.effect_state == "CONFIRMED"
    assert latest.provider_object_id == "listing-etsy-789"


@pytest.mark.asyncio
async def test_engine_reconcile_absent_to_failed_e2e(session: AsyncSession) -> None:
    """E2E test: engine.reconcile_uncertain_effect with ABSENT outcome.

    Proves reconciliation with ABSENT transitions job to FAILED and
    allows subsequent retry through engine.retry_failed_job.
    """
    from money_machine.orchestration.engine import (
        reconcile_uncertain_effect as engine_reconcile,
    )
    from money_machine.orchestration.engine import (
        retry_failed_job,
    )

    now = datetime(2026, 9, 19, 16, 0, 0, tzinfo=UTC)
    idempotency_key = "listing-999-draft-attempt"

    # Create job in UNCERTAIN_EXTERNAL_EFFECT
    job = await create_uncertain_job(
        session,
        job_id=JOB_ID_1,
        idempotency_key=idempotency_key,
        now=now,
    )

    # Create idempotency record
    await reserve_idempotency_key(
        session,
        idempotency_key=idempotency_key,
        job_id=JOB_ID_1,
        operation="etsy.create_draft",
        side_effect_class=SideEffectClass.EXTERNAL_WRITE,
        now=now,
    )

    # Record initial uncertain effect
    await record_effect_attempt(
        session,
        idempotency_key=idempotency_key,
        job_id=JOB_ID_1,
        agent_run_id=AGENT_RUN_ID_1,
        provider="etsy",
        operation="etsy.create_draft",
        effect_state="UNKNOWN",
        provider_object_id=None,
        reconciliation_attempt=0,
        now=now,
    )

    # Operator determines effect was ABSENT (not applied)
    effect_attempt = await engine_reconcile(
        session,
        job_id=JOB_ID_1,
        effect_state="ABSENT",
        provider_object_id=None,
        now=now,
    )

    # Verify effect_attempt updated
    assert effect_attempt.effect_state == "ABSENT"
    assert effect_attempt.provider_object_id is None
    # reconciliation_attempt tracks automated queries, not manual operator reconciliation
    assert effect_attempt.reconciliation_attempt == 0

    # Verify job transitioned to FAILED
    await session.refresh(job)
    assert job.status == JobStatus.FAILED.value

    # Prove retry is now allowed (reconciliation resolved)
    retried_job = await retry_failed_job(session, job_id=JOB_ID_1, now=now)
    assert retried_job.status == JobStatus.READY.value
