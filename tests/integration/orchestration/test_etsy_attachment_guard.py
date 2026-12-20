"""Keep Etsy attachment jobs on their dedicated execution path."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import NAMESPACE_URL, uuid5

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from money_machine.application.etsy_attachments import JOB_TYPE
from money_machine.domain.enums import JobStatus, RetryClass, SideEffectClass
from money_machine.orchestration import engine, worker
from money_machine.orchestration.idempotency import record_effect_attempt, reserve_idempotency_key
from money_machine.orchestration.leases import claim_ready_job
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
from money_machine.persistence.unit_of_work import UnitOfWork

NOW = datetime(2026, 12, 18, tzinfo=UTC)
JOB_ID = uuid5(NAMESPACE_URL, "etsy-attachment-guard/job")
WORKFLOW_ID = uuid5(NAMESPACE_URL, "etsy-attachment-guard/workflow")
SHOP_ID = uuid5(NAMESPACE_URL, "etsy-attachment-guard/shop")
KEY = f"etsy:attachments:{WORKFLOW_ID}"
OPERATION = "etsy.upload_file"
OBJECT_ID = "synthetic-file-id"


@pytest.fixture
async def uncertain_attachment(session_factory: async_sessionmaker[AsyncSession]) -> None:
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
                job_type=JOB_TYPE,
                object_type="workflow_runs",
                object_id=WORKFLOW_ID,
                owner_agent_id="A13",
                status=JobStatus.UNCERTAIN_EXTERNAL_EFFECT,
                input={},
                success_contract={},
                scheduled_at=NOW,
                attempt=1,
                max_attempts=3,
                idempotency_key=KEY,
                side_effect_class=SideEffectClass.EXTERNAL_WRITE,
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
            side_effect_class=SideEffectClass.EXTERNAL_WRITE,
            now=NOW,
        )
        await record_effect_attempt(
            session,
            idempotency_key=KEY,
            job_id=JOB_ID,
            agent_run_id=uuid5(NAMESPACE_URL, "etsy-attachment-guard/run"),
            provider="etsy",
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


@pytest.mark.usefixtures("uncertain_attachment")
@pytest.mark.parametrize("manual_claim", [False, True], ids=["worker-loop", "engine"])
async def test_ordinary_worker_claims_eligible_job_and_leaves_attachment_ready(
    session_factory: async_sessionmaker[AsyncSession],
    migrated_url: str,
    monkeypatch: pytest.MonkeyPatch,
    manual_claim: bool,
) -> None:
    attachment_id = uuid5(NAMESPACE_URL, "etsy-attachment-guard/ready")
    eligible_id = uuid5(NAMESPACE_URL, "etsy-attachment-guard/eligible")
    async with session_factory() as session:
        session.add_all(
            [
                Job(
                    id=attachment_id,
                    workflow_id=WORKFLOW_ID,
                    job_type=JOB_TYPE,
                    object_type="workflow_runs",
                    object_id=WORKFLOW_ID,
                    owner_agent_id="A13",
                    status=JobStatus.READY,
                    scheduled_at=NOW - timedelta(seconds=1),
                    idempotency_key=f"{KEY}:ready",
                    side_effect_class=SideEffectClass.EXTERNAL_WRITE,
                    retry_class=RetryClass.RECONCILE_FIRST,
                    allowed_mode="draft",
                ),
                Job(
                    id=eligible_id,
                    workflow_id=WORKFLOW_ID,
                    job_type="ProductQAJob",
                    object_type="workflow_runs",
                    object_id=WORKFLOW_ID,
                    owner_agent_id="A08",
                    status=JobStatus.READY,
                    scheduled_at=NOW,
                    idempotency_key=f"{KEY}:eligible",
                    side_effect_class=SideEffectClass.NONE,
                    retry_class=RetryClass.SAFE,
                    allowed_mode="simulation",
                ),
            ]
        )
        await session.commit()
        before = (await session.execute(select(Job.__table__).where(Job.id == attachment_id))).one()

    class ClaimObserved(Exception):
        pass

    async def observe_claim(
        _runner: object,
        _uow: UnitOfWork,
        job: Job,
        worker_id: str,
        _now: object,
        *,
        simulation_evidence_root: Path | None,
        inference: object,
    ) -> None:
        assert job.id == eligible_id
        assert job.lease_owner == worker_id
        assert simulation_evidence_root is None
        assert inference is None
        raise ClaimObserved

    async def unexpected_idle(_delay: float) -> None:
        pytest.fail("worker idled with an eligible job behind the attachment job")

    monkeypatch.setenv("MONEY_MACHINE_DATABASE_URL", migrated_url)
    monkeypatch.delenv("MONEY_MACHINE_ENABLE_SIMULATED_BUILDS", raising=False)
    monkeypatch.setattr(worker, "_execute_job_with_runner", observe_claim)
    monkeypatch.setattr(worker, "asyncio", SimpleNamespace(sleep=unexpected_idle))
    if manual_claim:
        async with session_factory() as session:
            claimed = await engine.run_worker_once(session, worker_id="test-worker", now=NOW)
            assert claimed is not None and claimed.id == eligible_id
            await session.commit()
    else:
        with pytest.raises(ClaimObserved):
            await worker._worker_loop()  # pyright: ignore[reportPrivateUsage]

    async with session_factory() as session:
        assert (
            await session.execute(select(Job.__table__).where(Job.id == attachment_id))
        ).one() == before
        assert (await session.get_one(Job, eligible_id)).status == JobStatus.RUNNING
        dedicated_claim = await claim_ready_job(
            session,
            worker_id="attachment-worker",
            now=NOW,
            lease_duration=timedelta(minutes=5),
            eligibility=Job.job_type == JOB_TYPE,
        )
        assert dedicated_claim is not None and dedicated_claim.id == attachment_id


@pytest.mark.usefixtures("uncertain_attachment")
async def test_generic_query_refuses_confirmation_of_one_attachment(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    before = await _read_records(session_factory)
    reconciler = AsyncMock(spec=ProviderReconciler)
    reconciler.query_effect_state.return_value = (EffectState.CONFIRMED, OBJECT_ID)
    async with session_factory() as session:
        with pytest.raises(ValueError, match="requires dedicated Etsy attachment recovery"):
            await reconcile_uncertain_effect(session, job_id=JOB_ID, reconciler=reconciler, now=NOW)
        await session.commit()

    reconciler.query_effect_state.assert_not_called()
    assert await _read_records(session_factory) == before


@pytest.mark.usefixtures("uncertain_attachment")
async def test_generic_apply_refuses_durable_confirmation_of_one_attachment(
    session_factory: async_sessionmaker[AsyncSession],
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
        session.add(
            EffectAttempt(
                id=observation_id,
                idempotency_key=KEY,
                job_id=JOB_ID,
                agent_run_id=None,
                provider="etsy",
                operation=OPERATION,
                effect_state=EffectState.CONFIRMED,
                provider_object_id=OBJECT_ID,
                reconciliation_attempt=1,
                observed_at=observed_at,
                recorded_at=observed_at,
            )
        )
        await session.commit()

    before = await _read_records(session_factory)
    async with session_factory() as session:
        with pytest.raises(ValueError, match="requires dedicated Etsy attachment recovery"):
            await apply_reconciliation_result(
                session,
                job_id=JOB_ID,
                result=ReconciliationResult(
                    effect_state=EffectState.CONFIRMED,
                    next_job_status=JobStatus.SUCCEEDED,
                    reconciliation_attempt=1,
                    provider_object_id=OBJECT_ID,
                    reason="synthetic single-file observation",
                    observation_id=observation_id,
                ),
                now=observed_at,
            )
        await session.commit()

    assert await _read_records(session_factory) == before


@pytest.mark.usefixtures("uncertain_attachment")
async def test_manual_reconciliation_refuses_confirmation_of_one_attachment(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    before = await _read_records(session_factory)
    async with session_factory() as session:
        with pytest.raises(engine.EngineError, match="requires dedicated Etsy attachment recovery"):
            await engine.reconcile_uncertain_effect(
                session,
                job_id=JOB_ID,
                effect_state=EffectState.CONFIRMED,
                provider_object_id=OBJECT_ID,
                now=NOW + timedelta(seconds=1),
            )
        await session.commit()

    assert await _read_records(session_factory) == before
