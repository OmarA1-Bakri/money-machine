"""Keep A05 inference effects out of the generic reconciliation APIs."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import NAMESPACE_URL, uuid5

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from money_machine.domain.enums import JobStatus, RetryClass, SideEffectClass
from money_machine.orchestration.idempotency import record_effect_attempt, reserve_idempotency_key
from money_machine.orchestration.reconciliation import (
    EffectState,
    ProviderReconciler,
    ReconciliationResult,
    _observation_id,  # pyright: ignore[reportPrivateUsage]
    apply_reconciliation_result,
    reconcile_uncertain_effect,
)
from money_machine.persistence.tables import (
    EffectAttempt,
    IdempotencyRecord,
    Job,
    Shop,
    WorkflowRun,
)

NOW = datetime(2026, 12, 18, tzinfo=UTC)
JOB_ID = uuid5(NAMESPACE_URL, "a05-reconciliation-guard/job")
WORKFLOW_ID = uuid5(NAMESPACE_URL, "a05-reconciliation-guard/workflow")
SHOP_ID = uuid5(NAMESPACE_URL, "a05-reconciliation-guard/shop")
KEY = f"a05:strategy:{WORKFLOW_ID}"
OPERATION = f"A05:guard:{'a' * 64}"
OBJECT_ID = "synthetic-response-id"


@pytest.fixture
async def uncertain_inference(session_factory: async_sessionmaker[AsyncSession]) -> None:
    async with session_factory() as session:
        session.add(
            Shop(
                id=SHOP_ID,
                name="guard-test",
                connection_state="UNCONNECTED",
                timezone="UTC",
                active=True,
            )
        )
        await session.flush()
        session.add(
            WorkflowRun(
                id=WORKFLOW_ID,
                shop_id=SHOP_ID,
                workflow_type="ProductLifecycleWorkflow",
                workflow_version=1,
                product_state="DISCOVERED",
                started_at=NOW,
            )
        )
        await session.flush()
        session.add(
            Job(
                id=JOB_ID,
                workflow_id=WORKFLOW_ID,
                job_type="ProductStrategyJob",
                object_type="workflow_runs",
                object_id=WORKFLOW_ID,
                owner_agent_id="A05",
                status=JobStatus.UNCERTAIN_EXTERNAL_EFFECT,
                input={},
                success_contract={"output_model": "ProductStrategyResult"},
                scheduled_at=NOW,
                attempt=1,
                max_attempts=3,
                idempotency_key=KEY,
                side_effect_class=SideEffectClass.EXTERNAL_SPEND,
                retry_class=RetryClass.RECONCILE_FIRST,
                allowed_mode="simulation",
                created_at=NOW,
                updated_at=NOW,
            )
        )
        await session.flush()
        await reserve_idempotency_key(
            session,
            idempotency_key=KEY,
            job_id=JOB_ID,
            operation=OPERATION,
            side_effect_class=SideEffectClass.EXTERNAL_SPEND,
            now=NOW,
        )
        await record_effect_attempt(
            session,
            idempotency_key=KEY,
            job_id=JOB_ID,
            agent_run_id=uuid5(NAMESPACE_URL, "a05-reconciliation-guard/run"),
            provider="openai",
            operation=OPERATION,
            effect_state=EffectState.UNKNOWN,
            provider_object_id=None,
            reconciliation_attempt=0,
            now=NOW,
        )
        await session.commit()


async def _read_records(session_factory: async_sessionmaker[AsyncSession]) -> tuple[object, ...]:
    async with session_factory() as session:
        return (
            (await session.execute(select(Job.__table__).where(Job.id == JOB_ID))).one(),
            (
                await session.execute(
                    select(IdempotencyRecord.__table__).where(
                        IdempotencyRecord.idempotency_key == KEY
                    )
                )
            ).one(),
            (
                await session.execute(
                    select(EffectAttempt.__table__)
                    .where(EffectAttempt.idempotency_key == KEY)
                    .order_by(EffectAttempt.reconciliation_attempt)
                )
            ).all(),
        )


@pytest.mark.usefixtures("uncertain_inference")
async def test_generic_query_refuses_a05_before_provider_call(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    before = await _read_records(session_factory)
    reconciler = AsyncMock(spec=ProviderReconciler)
    reconciler.query_effect_state.side_effect = AssertionError("A05 provider query was called")

    async with session_factory() as session:
        with pytest.raises(ValueError, match="requires A05 product recovery"):
            await reconcile_uncertain_effect(session, job_id=JOB_ID, reconciler=reconciler, now=NOW)
        await session.commit()

    reconciler.query_effect_state.assert_not_called()
    assert await _read_records(session_factory) == before


@pytest.mark.usefixtures("uncertain_inference")
@pytest.mark.parametrize(
    ("effect_state", "next_status", "provider_object_id"),
    [
        (EffectState.CONFIRMED, JobStatus.SUCCEEDED, OBJECT_ID),
        (EffectState.ABSENT, JobStatus.FAILED, None),
    ],
)
async def test_generic_apply_refuses_a05_even_with_a_matching_observation(
    session_factory: async_sessionmaker[AsyncSession],
    effect_state: EffectState,
    next_status: JobStatus,
    provider_object_id: str | None,
) -> None:
    observed_at = NOW + timedelta(seconds=1)
    async with session_factory() as session:
        job = await session.get_one(Job, JOB_ID)
        reservation = (
            await session.scalars(
                select(IdempotencyRecord).where(IdempotencyRecord.job_id == JOB_ID)
            )
        ).one()
        observation_id = _observation_id(job, reservation, 1, 3)
        # Simulate a durable result from before the guard, with valid generic observation identity.
        session.add(
            EffectAttempt(
                id=observation_id,
                idempotency_key=KEY,
                job_id=JOB_ID,
                agent_run_id=None,
                provider="openai",
                operation=OPERATION,
                effect_state=effect_state,
                provider_object_id=provider_object_id,
                reconciliation_attempt=1,
                observed_at=observed_at,
                recorded_at=observed_at,
            )
        )
        await session.commit()

    before = await _read_records(session_factory)
    async with session_factory() as session:
        with pytest.raises(ValueError, match="requires A05 product recovery"):
            await apply_reconciliation_result(
                session,
                job_id=JOB_ID,
                result=ReconciliationResult(
                    effect_state=effect_state,
                    next_job_status=next_status,
                    reconciliation_attempt=1,
                    provider_object_id=provider_object_id,
                    reason="synthetic observation",
                    observation_id=observation_id,
                ),
                now=observed_at,
            )
        await session.commit()

    assert await _read_records(session_factory) == before
