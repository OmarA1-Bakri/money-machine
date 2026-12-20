"""Exercise ordinary worker eligibility after the scheduler promotes handoffs."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from money_machine.application.product_inference import InferenceRuntime
from money_machine.domain.enums import (
    AgentRunStatus,
    AutonomyMode,
    JobStatus,
    RetryClass,
    SideEffectClass,
)
from money_machine.orchestration import worker
from money_machine.orchestration.scheduler import promote_due_jobs
from money_machine.orchestration.worker import _worker_loop  # pyright: ignore[reportPrivateUsage]
from money_machine.persistence import tables as t
from money_machine.persistence.unit_of_work import UnitOfWork
from tests.integration.test_simulated_qa_worker import claimed_qa as claimed_qa
from tests.integration.test_simulated_qa_worker import run_qa


class WorkerClaimObserved(Exception):
    """Stop the worker at its execution boundary."""


async def test_worker_leaves_promoted_simulation_variant_available(
    session_factory: async_sessionmaker[AsyncSession],
    migrated_url: str,
    repository_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    claimed_qa: tuple[UUID, UUID],
) -> None:
    _, qa_job_id = claimed_qa
    result = await run_qa(session_factory, repository_root, qa_job_id, tmp_path)
    assert result is not None and result.status == AgentRunStatus.SUCCESS

    async with session_factory() as session:
        variant = (
            await session.scalars(select(t.Job).where(t.Job.job_type == "VariantBuildJob"))
        ).one()
        assert (variant.status, variant.owner_agent_id, variant.allowed_mode) == (
            JobStatus.PENDING,
            "A08",
            "simulation",
        )
        variant_id = variant.id
        (promoted,) = await promote_due_jobs(session, now=variant.scheduled_at)
        assert promoted.id == variant_id and promoted.status == JobStatus.READY
        qa = await session.get_one(t.Job, qa_job_id)
        eligible = t.Job(
            workflow_id=qa.workflow_id,
            job_type=qa.job_type,
            object_type=qa.object_type,
            object_id=qa.object_id,
            owner_agent_id=qa.owner_agent_id,
            status=JobStatus.READY,
            scheduled_at=variant.scheduled_at + timedelta(microseconds=1),
            idempotency_key=f"eligible-after:{variant_id}",
            side_effect_class=qa.side_effect_class,
            retry_class=qa.retry_class,
            allowed_mode=qa.allowed_mode,
        )
        session.add(eligible)
        await session.flush()
        eligible_id = eligible.id
        await session.commit()

    async def observe_claim(
        _runner: object,
        _uow: UnitOfWork,
        job: t.Job,
        worker_id: str,
        _now: object,
        *,
        simulation_evidence_root: Path | None,
        inference: InferenceRuntime | None,
    ) -> None:
        assert job.id == eligible_id, "worker claimed the unsupported simulation variant"
        assert job.lease_owner == worker_id
        assert simulation_evidence_root is None
        assert inference is None
        raise WorkerClaimObserved

    async def unexpected_idle(_delay: float) -> None:
        pytest.fail("worker idled with an eligible job behind the variant")

    monkeypatch.setenv("MONEY_MACHINE_DATABASE_URL", migrated_url)
    monkeypatch.delenv("MONEY_MACHINE_ENABLE_SIMULATED_BUILDS", raising=False)
    monkeypatch.setattr(worker, "_execute_job_with_runner", observe_claim)
    monkeypatch.setattr(worker, "asyncio", SimpleNamespace(sleep=unexpected_idle))
    with pytest.raises(WorkerClaimObserved):
        await _worker_loop()

    async with session_factory() as session:
        variant = await session.get_one(t.Job, variant_id)
        assert variant.status == JobStatus.READY
        assert variant.attempt == 0
        assert variant.lease_owner is variant.lease_expires_at is variant.heartbeat_at is None
        assert (
            await session.scalar(select(t.AgentRun.id).where(t.AgentRun.job_id == variant_id))
            is None
        )
        eligible = await session.get_one(t.Job, eligible_id)
        assert eligible.status == JobStatus.RUNNING
        assert eligible.lease_owner is not None


@pytest.mark.parametrize("mode", ["draft", "live"])
async def test_worker_leaves_promoted_non_simulation_variant_available(
    session_factory: async_sessionmaker[AsyncSession],
    migrated_url: str,
    repository_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    claimed_qa: tuple[UUID, UUID],
    mode: str,
) -> None:
    _, qa_job_id = claimed_qa
    result = await run_qa(session_factory, repository_root, qa_job_id, tmp_path)
    assert result is not None and result.status == AgentRunStatus.SUCCESS

    async with session_factory() as session:
        variant = (
            await session.scalars(select(t.Job).where(t.Job.job_type == "VariantBuildJob"))
        ).one()
        variant.allowed_mode = mode
        variant_id = variant.id
        (promoted,) = await promote_due_jobs(session, now=variant.scheduled_at)
        assert promoted.id == variant_id and promoted.status == JobStatus.READY
        qa = await session.get_one(t.Job, qa_job_id)
        eligible = t.Job(
            workflow_id=qa.workflow_id,
            job_type=qa.job_type,
            object_type=qa.object_type,
            object_id=qa.object_id,
            owner_agent_id=qa.owner_agent_id,
            status=JobStatus.READY,
            scheduled_at=variant.scheduled_at + timedelta(microseconds=1),
            idempotency_key=f"eligible-after-non-simulation:{variant_id}",
            side_effect_class=qa.side_effect_class,
            retry_class=qa.retry_class,
            allowed_mode=qa.allowed_mode,
        )
        session.add(eligible)
        await session.flush()
        eligible_id = eligible.id
        await session.commit()

    async def observe_claim(
        _runner: object,
        _uow: UnitOfWork,
        job: t.Job,
        worker_id: str,
        _now: object,
        *,
        simulation_evidence_root: Path | None,
        inference: InferenceRuntime | None,
    ) -> None:
        assert job.id == eligible_id, f"worker claimed unsupported {mode} simulation variant"
        assert job.lease_owner == worker_id
        assert simulation_evidence_root is not None
        assert inference is None
        raise WorkerClaimObserved

    async def unexpected_idle(_delay: float) -> None:
        pytest.fail("worker idled with an eligible job behind a non-simulation variant")

    monkeypatch.setenv("MONEY_MACHINE_DATABASE_URL", migrated_url)
    monkeypatch.setenv("MONEY_MACHINE_ENABLE_SIMULATED_BUILDS", "1")
    monkeypatch.setattr(worker, "_execute_job_with_runner", observe_claim)
    monkeypatch.setattr(worker, "asyncio", SimpleNamespace(sleep=unexpected_idle))
    with pytest.raises(WorkerClaimObserved):
        await _worker_loop()

    async with session_factory() as session:
        variant = await session.get_one(t.Job, variant_id)
        assert variant.status == JobStatus.READY
        assert variant.attempt == 0
        assert variant.lease_owner is variant.lease_expires_at is variant.heartbeat_at is None
        assert (
            await session.scalar(select(t.AgentRun.id).where(t.AgentRun.job_id == variant_id))
            is None
        )
        assert (
            await session.scalar(
                select(t.Event.id).where(t.Event.event_name == "VARIANTS_COMPLETED")
            )
            is None
        )
        assert (
            await session.scalar(select(t.Job.id).where(t.Job.job_type == "VariantPublishJob"))
            is None
        )
        eligible = await session.get_one(t.Job, eligible_id)
        assert eligible.status == JobStatus.RUNNING
        assert eligible.lease_owner is not None


@pytest.mark.parametrize(
    ("job_type", "owner", "side_effect_class", "retry_class"),
    [
        ("VariantPublishJob", "A08", SideEffectClass.EXTERNAL_WRITE, RetryClass.RECONCILE_FIRST),
        ("PublishListingJob", "A13", SideEffectClass.EXTERNAL_WRITE, RetryClass.RECONCILE_FIRST),
        ("ScreenshotJob", "A11", SideEffectClass.EXTERNAL_READ, RetryClass.SAFE),
    ],
    ids=["variant-publication", "listing-publication", "screenshots"],
)
@pytest.mark.parametrize("mode", list(AutonomyMode))
@pytest.mark.parametrize("simulated_builds", [False, True], ids=["builds-off", "builds-on"])
async def test_worker_leaves_promoted_unsupported_job_available(
    session_factory: async_sessionmaker[AsyncSession],
    migrated_url: str,
    monkeypatch: pytest.MonkeyPatch,
    claimed_qa: tuple[UUID, UUID],
    job_type: str,
    owner: str,
    side_effect_class: SideEffectClass,
    retry_class: RetryClass,
    mode: AutonomyMode,
    simulated_builds: bool,
) -> None:
    _, qa_job_id = claimed_qa
    async with session_factory() as session:
        qa = await session.get_one(t.Job, qa_job_id)
        unsupported = t.Job(
            workflow_id=qa.workflow_id,
            job_type=job_type,
            object_type=qa.object_type,
            object_id=qa.object_id,
            owner_agent_id=owner,
            status=JobStatus.PENDING,
            scheduled_at=qa.scheduled_at - timedelta(seconds=1),
            idempotency_key=f"unsupported:{qa_job_id}",
            side_effect_class=side_effect_class,
            retry_class=retry_class,
            allowed_mode=mode,
        )
        eligible = t.Job(
            workflow_id=qa.workflow_id,
            job_type=qa.job_type,
            object_type=qa.object_type,
            object_id=qa.object_id,
            owner_agent_id=qa.owner_agent_id,
            status=JobStatus.READY,
            scheduled_at=qa.scheduled_at,
            idempotency_key=f"eligible-after-unsupported:{qa_job_id}",
            side_effect_class=qa.side_effect_class,
            retry_class=qa.retry_class,
            allowed_mode=qa.allowed_mode,
        )
        session.add_all([unsupported, eligible])
        await session.flush()
        (promoted,) = await promote_due_jobs(session, now=qa.scheduled_at)
        assert promoted.id == unsupported.id and promoted.status == JobStatus.READY
        unsupported_id, unsupported_version = promoted.id, promoted.version
        eligible_id = eligible.id
        await session.commit()

    async def observe_claim(
        _runner: object,
        _uow: UnitOfWork,
        job: t.Job,
        worker_id: str,
        _now: object,
        *,
        simulation_evidence_root: Path | None,
        inference: InferenceRuntime | None,
    ) -> None:
        assert job.id == eligible_id, f"worker claimed unsupported {mode} {job_type}"
        assert job.lease_owner == worker_id
        assert (simulation_evidence_root is not None) == simulated_builds
        assert inference is None
        raise WorkerClaimObserved

    async def unexpected_idle(_delay: float) -> None:
        pytest.fail(f"worker idled with an eligible job behind {job_type}")

    monkeypatch.setenv("MONEY_MACHINE_DATABASE_URL", migrated_url)
    if simulated_builds:
        monkeypatch.setenv("MONEY_MACHINE_ENABLE_SIMULATED_BUILDS", "1")
    else:
        monkeypatch.delenv("MONEY_MACHINE_ENABLE_SIMULATED_BUILDS", raising=False)
    monkeypatch.setattr(worker, "_execute_job_with_runner", observe_claim)
    monkeypatch.setattr(worker, "asyncio", SimpleNamespace(sleep=unexpected_idle))
    with pytest.raises(WorkerClaimObserved):
        await _worker_loop()

    async with session_factory() as session:
        unsupported = await session.get_one(t.Job, unsupported_id)
        assert unsupported.status == JobStatus.READY
        assert unsupported.version == unsupported_version
        assert unsupported.attempt == 0
        assert unsupported.lease_owner is None
        assert unsupported.lease_expires_at is None
        assert unsupported.heartbeat_at is None
        assert (
            await session.scalar(select(t.AgentRun.id).where(t.AgentRun.job_id == unsupported_id))
            is None
        )
        assert (
            await session.scalar(
                select(t.EffectAttempt.id).where(t.EffectAttempt.job_id == unsupported_id)
            )
            is None
        )
        assert (
            await session.scalar(select(t.Event.id).where(t.Event.job_id == unsupported_id)) is None
        )
        assert (
            await session.scalar(
                select(t.EvidenceReference.id).where(
                    t.EvidenceReference.producing_job_id == unsupported_id
                )
            )
            is None
        )
        eligible = await session.get_one(t.Job, eligible_id)
        assert eligible.status == JobStatus.RUNNING
        assert eligible.lease_owner is not None
