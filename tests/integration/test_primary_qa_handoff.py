"""Prove the variant handoff from committed A07 and A09 simulation runs."""

from __future__ import annotations

from pathlib import Path
from uuid import UUID

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from money_machine.application.primary_qa_dispatch import PrimaryQADispatchError
from money_machine.domain.enums import AgentRunStatus, JobStatus
from money_machine.domain.events import EventName
from money_machine.orchestration.event_dispatcher import EventDispatcher
from money_machine.persistence import tables as t
from money_machine.persistence.unit_of_work import UnitOfWork
from tests.integration.test_simulated_qa_worker import WORKER, run_qa
from tests.integration.test_simulated_qa_worker import claimed_qa as claimed_qa


async def test_leased_qa_persists_exact_variant_handoff(
    session_factory: async_sessionmaker[AsyncSession],
    repository_root: Path,
    tmp_path: Path,
    claimed_qa: tuple[UUID, UUID],
) -> None:
    build_job_id, qa_job_id = claimed_qa
    variants = select(t.Job).where(t.Job.job_type == "VariantBuildJob")
    pass_events = select(t.Event).where(t.Event.event_name == EventName.BUILD_QA_PASSED)
    async with session_factory() as session:
        claimed = await session.get_one(t.Job, qa_job_id)
        assert (claimed.status, claimed.lease_owner) == (JobStatus.RUNNING, WORKER)
        assert (await session.scalars(variants)).one_or_none() is None
        assert (await session.scalars(pass_events)).one_or_none() is None

    result = await run_qa(session_factory, repository_root, qa_job_id, tmp_path)
    assert result is not None and result.status == AgentRunStatus.SUCCESS

    async with session_factory() as session:
        build = (
            await session.scalars(select(t.NotionBuild).where(t.NotionBuild.job_id == build_job_id))
        ).one()
        spec = await session.get_one(t.ProductSpec, build.spec_id)
        product = await session.get_one(t.Product, build.product_id)
        qa_job = await session.get_one(t.Job, qa_job_id)
        run = (
            await session.scalars(select(t.AgentRun).where(t.AgentRun.job_id == qa_job_id))
        ).one()
        verdict = (
            await session.scalars(select(t.QaResult).where(t.QaResult.job_id == qa_job_id))
        ).one()
        checked = (
            await session.scalars(
                select(t.QaResultArtifact).where(t.QaResultArtifact.qa_result_id == verdict.id)
            )
        ).one()
        artifact = await session.get_one(t.Artifact, checked.artifact_id)
        assert artifact.producing_job_id == build_job_id
        assert verdict.build_id == build.id and verdict.outcome == "PASS"
        assert run.id == result.agent_run_id and run.agent_id == "A09"
        assert run.lease_owner == WORKER and run.job_attempt == qa_job.attempt
        assert run.status == AgentRunStatus.SUCCESS and qa_job.status == JobStatus.SUCCEEDED
        assert build.completed_at is not None and run.completed_at is not None
        assert build.completed_at <= run.started_at <= verdict.completed_at <= run.completed_at
        assert run.completed_at <= qa_job.updated_at

        event = (await session.scalars(pass_events)).one()
        payload: dict[str, object] = {
            "mode": "simulation",
            "agent_run_id": str(run.id),
            "qa_result_id": str(verdict.id),
            "build_result_id": str(build.id),
            "artifact_id": str(artifact.id),
        }
        assert event.payload == payload and event.agent_run_id == run.id
        assert event.aggregate_type == "Job" and event.aggregate_id == event.job_id == qa_job_id
        assert event.workflow_id == qa_job.workflow_id == spec.workflow_id == product.workflow_id
        assert event.occurred_at == qa_job.updated_at

        variant = (await session.scalars(variants)).one()
        assert (variant.status, variant.owner_agent_id, variant.allowed_mode) == (
            JobStatus.PENDING,
            "A08",
            "simulation",
        )
        assert variant.workflow_id == product.workflow_id
        assert variant.object_type == "products"
        assert variant.object_id == product.id == spec.product_id == qa_job.object_id
        expected_input = {
            **payload,
            "parent_job_id": str(qa_job_id),
            "spec_id": str(spec.id),
            "spec_version": spec.version,
        }
        assert type(variant.input["spec_version"]) is int
        assert variant.input == expected_input
        assert variant.idempotency_key == f"VariantBuildJob:{variant.workflow_id}:{qa_job_id}"
        assert variant.scheduled_at == event.occurred_at

        dependencies = select(t.JobDependency).where(t.JobDependency.job_id == variant.id)
        dependency = (await session.scalars(dependencies)).one()
        assert dependency.depends_on_job_id == qa_job_id
        assert dependency.satisfied_at == event.occurred_at
        variant_id, event_id, dependency_id = variant.id, event.id, dependency.id
        settled_at = event.occurred_at
        workflow_id = variant.workflow_id
        assert build.agent_run_id is not None and build.agent_run_id != run.id
        build_run_id = build.agent_run_id

    async def replay(session: AsyncSession, replay_payload: dict[str, object]) -> tuple[UUID, ...]:
        return await EventDispatcher(UnitOfWork(session)).dispatch(
            event_name=EventName.BUILD_QA_PASSED,
            aggregate_type="Job",
            aggregate_id=qa_job_id,
            workflow_id=workflow_id,
            job_id=qa_job_id,
            occurred_at=settled_at,
            payload=replay_payload,
        )

    async with session_factory() as session:
        assert await replay(session, payload) == ()
        await session.commit()

    async with session_factory() as session:
        with pytest.raises(PrimaryQADispatchError, match="payload disagrees"):
            await replay(session, {**payload, "agent_run_id": str(build_run_id)})
        await session.commit()

    async with session_factory() as session:
        variant = (await session.scalars(variants)).one()
        assert variant.id == variant_id and variant.status == JobStatus.PENDING
        assert type(variant.input["spec_version"]) is int and variant.input == expected_input
        assert variant.attempt == 0
        assert variant.lease_owner is variant.lease_expires_at is variant.heartbeat_at is None
        assert (await session.scalars(pass_events)).one().id == event_id
        assert (await session.scalars(dependencies)).one().id == dependency_id
        variant_runs = select(t.AgentRun.id).where(t.AgentRun.job_id == variant_id)
        assert (await session.scalars(variant_runs)).one_or_none() is None
