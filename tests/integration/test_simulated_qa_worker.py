"""Verify the leased A09 path against the saved A07 build on PostgreSQL."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta, tzinfo
from hashlib import sha256
from pathlib import Path
from typing import Any
from uuid import UUID, uuid5

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from money_machine.agents.base import AgentContext
from money_machine.agents.implementations import simulated_product_build
from money_machine.agents.implementations.simulated_qa_agent import SimulatedProductQAAgent
from money_machine.agents.runtime import AgentRunner
from money_machine.application.build_spec import product_spec_record
from money_machine.application.primary_qa_input import load_primary_qa_input
from money_machine.assets.fixture_bundle import write_json
from money_machine.domain.enums import AgentRunStatus, JobStatus
from money_machine.domain.events import EventName
from money_machine.domain.models.jobs import AgentResult
from money_machine.domain.models.products import ProductQAResult
from money_machine.integrations.llm.fake_provider import FakeLLMProvider
from money_machine.orchestration import worker as worker_module
from money_machine.orchestration.event_dispatcher import EventDispatcher
from money_machine.orchestration.leases import claim_ready_job
from money_machine.orchestration.scheduler import promote_due_jobs
from money_machine.orchestration.worker import (
    _execute_job_with_runner,  # pyright: ignore[reportPrivateUsage]
)
from money_machine.persistence import tables as t
from money_machine.persistence.unit_of_work import UnitOfWork
from tests.integration.test_simulated_build_worker import (
    LEASE,
    evidence_files,
    execute_build,
    execute_dedupe,
    ready_build,
)

WORKER = "simulated-qa-worker"
EXECUTED_DEDUPE = "executed-dedupe"


@pytest.fixture
async def claimed_qa(
    session_factory: async_sessionmaker[AsyncSession],
    repository_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> tuple[UUID, UUID]:
    condition = getattr(request, "param", None)
    if condition == EXECUTED_DEDUPE:
        candidate, _ = await execute_dedupe(session_factory, repository_root)
        async with session_factory.begin() as session:
            (build,) = await promote_due_jobs(session, now=datetime.now(UTC))
            assert build.job_type == "ProductBuildJob"
            assert build.workflow_id == candidate.spec.workflow_id
            assert build.input["parent_job_id"] == str(candidate.parent_id)
            build_job_id = build.id
        condition = None
    else:
        _, build_job_id = await ready_build(session_factory, repository_root)
    build_fixture = simulated_product_build.build_primary_fixture

    async def build_with_defect(*args: Any, **kwargs: Any):
        probe, checkpoint = await build_fixture(*args, **kwargs)
        # Inject a defect before A07 generates the manifest. A09 sees intact evidence
        # of the defective build, which differs from evidence tampered with later.
        snapshot_path = tmp_path / str(build_job_id) / "fixture-notion.json"
        snapshot = json.loads(snapshot_path.read_bytes())
        if condition == "content-fail":
            snapshot["blocks"][checkpoint.shell_block_id]["fields"]["content"] = "damaged shell"
        else:
            snapshot["pages"][checkpoint.page_id]["fields"]["title"] = "wrong product"
        write_json(snapshot_path, snapshot)
        return probe, checkpoint

    with monkeypatch.context() as patch:
        if condition is not None:
            patch.setattr(simulated_product_build, "build_primary_fixture", build_with_defect)
        assert (
            await execute_build(session_factory, repository_root, tmp_path, build_job_id)
            is not None
        )
    async with session_factory() as session:
        now = datetime.now(UTC)
        (ready,) = await promote_due_jobs(session, now=now)
        job = await claim_ready_job(session, worker_id=WORKER, now=now, lease_duration=LEASE)
        assert job is not None and job.id == ready.id and job.job_type == "ProductQAJob"
        await session.commit()
        return build_job_id, job.id


async def run_qa(
    session_factory: async_sessionmaker[AsyncSession],
    repository_root: Path,
    job_id: UUID,
    evidence_root: Path | None,
    *,
    worker_id: str = WORKER,
) -> AgentResult | None:
    runner = AgentRunner.from_repository_root(repository_root, provider=FakeLLMProvider())
    async with session_factory() as session:
        job = await session.get_one(t.Job, job_id)
        return await _execute_job_with_runner(
            runner,
            UnitOfWork(session),
            job,
            worker_id,
            datetime.now(UTC),
            simulation_evidence_root=evidence_root,
        )


async def test_leased_qa_settles_exact_verdict_and_dispatches_once(
    session_factory: async_sessionmaker[AsyncSession],
    repository_root: Path,
    tmp_path: Path,
    claimed_qa: tuple[UUID, UUID],
) -> None:
    build_job_id, job_id = claimed_qa
    original = evidence_files(tmp_path / str(build_job_id))
    result = await run_qa(session_factory, repository_root, job_id, tmp_path)
    assert result is not None and result.status is AgentRunStatus.SUCCESS
    assert await run_qa(session_factory, repository_root, job_id, tmp_path) is None
    async with session_factory() as session:
        job = await session.get_one(t.Job, job_id)
        assert job.status == JobStatus.SUCCEEDED
        assert job.lease_owner is job.lease_expires_at is job.heartbeat_at is None
        run = (await session.scalars(select(t.AgentRun).where(t.AgentRun.job_id == job_id))).one()
        assert run.id == result.agent_run_id and run.status == AgentRunStatus.SUCCESS
        assert run.job_attempt == job.attempt and run.lease_owner == WORKER and run.model is None
        assert run.output == result.output
        qa = ProductQAResult.model_validate_json(json.dumps(run.output["qa_result"]))
        assert qa.result_id == uuid5(run.id, "primary-qa-result")
        assert run.completed_at is not None
        assert run.started_at <= qa.completed_at <= run.completed_at <= job.updated_at
        row = (await session.scalars(select(t.QaResult).where(t.QaResult.job_id == job_id))).one()
        assert row.id == qa.result_id and row.build_id == qa.build_result_id
        assert row.outcome == "PASS" and row.defect_codes == []
        assert row.completed_at == qa.completed_at
        assert row.checks == [check.model_dump(mode="json") for check in qa.checks]
        link = (
            await session.scalars(
                select(t.QaResultArtifact).where(t.QaResultArtifact.qa_result_id == row.id)
            )
        ).one()
        artifact = await session.get_one(t.Artifact, link.artifact_id)
        assert (
            qa.checked_artifact_ids == (artifact.id,) and artifact.producing_job_id == build_job_id
        )
        evidence = (
            await session.scalars(
                select(t.EvidenceReference).where(
                    t.EvidenceReference.owner_type == "qa_results",
                    t.EvidenceReference.owner_id == row.id,
                )
            )
        ).all()
        manifest_bytes = next(
            data for name, data in original.items() if name.startswith("primary-manifest-")
        )
        expected_bytes = {
            "primary_build_manifest": manifest_bytes,
            "primary_build_checkpoint": original["build-checkpoint.json"],
            "primary_build_snapshot": original["fixture-notion.json"],
        }
        assert {item.id for item in evidence} == {item.evidence_id for item in qa.evidence}
        assert {item.evidence_type for item in evidence} == set(expected_bytes)
        for item in evidence:
            assert item.sha256 == sha256(expected_bytes[item.evidence_type]).hexdigest()
            assert (item.sha256 == artifact.sha256) is (
                item.evidence_type == "primary_build_manifest"
            )
            assert item.artifact_id == artifact.id and item.producing_job_id == build_job_id
            assert item.observed_at == qa.completed_at and item.recorded_at == job.updated_at
        event = (await session.scalars(select(t.Event).where(t.Event.job_id == job_id))).one()
        assert event.event_name == EventName.BUILD_QA_PASSED and event.occurred_at == job.updated_at
        assert event.payload == {
            "mode": "simulation",
            "agent_run_id": str(run.id),
            "qa_result_id": str(row.id),
            "build_result_id": str(row.build_id),
            "artifact_id": str(artifact.id),
        }
        variant = (
            await session.scalars(select(t.Job).where(t.Job.job_type == "VariantBuildJob"))
        ).one()
        assert variant.status == JobStatus.PENDING and variant.allowed_mode == "simulation"
        assert (
            await EventDispatcher(UnitOfWork(session)).dispatch(
                event_name=EventName.BUILD_QA_PASSED,
                aggregate_type="Job",
                aggregate_id=job_id,
                workflow_id=job.workflow_id,
                job_id=job_id,
                payload=event.payload,
                occurred_at=event.occurred_at,
            )
            == ()
        )
    assert evidence_files(tmp_path / str(build_job_id)) == original


async def assert_no_successor(session: AsyncSession, job_id: UUID) -> None:
    assert await session.scalar(select(t.Job.id).where(t.Job.job_type == "VariantBuildJob")) is None
    assert await session.scalar(select(t.Event.id).where(t.Event.job_id == job_id)) is None


async def assert_no_qa_writes(session: AsyncSession, job_id: UUID) -> None:
    await assert_no_successor(session, job_id)
    assert await session.scalar(select(t.AgentRun.id).where(t.AgentRun.job_id == job_id)) is None
    assert await session.scalar(select(t.QaResult.id).where(t.QaResult.job_id == job_id)) is None
    assert await session.scalar(select(t.QaResultArtifact.id)) is None
    assert (
        await session.scalar(
            select(t.EvidenceReference.id).where(t.EvidenceReference.owner_type == "qa_results")
        )
        is None
    )


@pytest.mark.parametrize("claimed_qa", ["content-fail", "unbound"], indirect=True)
async def test_only_observed_content_failure_gets_a_fail_verdict(
    session_factory: async_sessionmaker[AsyncSession],
    repository_root: Path,
    tmp_path: Path,
    claimed_qa: tuple[UUID, UUID],
) -> None:
    build_job_id, job_id = claimed_qa
    original = evidence_files(tmp_path / str(build_job_id))
    result = await run_qa(session_factory, repository_root, job_id, tmp_path)
    assert result is not None
    async with session_factory() as session:
        await assert_no_successor(session, job_id)
        job = await session.get_one(t.Job, job_id)
        run = await session.get_one(t.AgentRun, result.agent_run_id)
        assert run.job_id == job_id and run.output == result.output
        assert job.lease_owner is job.lease_expires_at is None
        verdict = await session.scalar(select(t.QaResult).where(t.QaResult.job_id == job_id))
        snapshot = json.loads(original["fixture-notion.json"])
        unbound = any(
            record["fields"]["title"] == "wrong product" for record in snapshot["pages"].values()
        )
        if unbound:
            assert job.status == JobStatus.BLOCKED and run.status == AgentRunStatus.BLOCKED
            assert run.error and run.error["code"] == "PRIMARY_QA_BLOCKED"
            assert verdict is None and "qa_result" not in run.output
            assert await session.scalar(select(t.QaResultArtifact.id)) is None
            assert (
                await session.scalar(
                    select(t.EvidenceReference.id).where(
                        t.EvidenceReference.owner_type == "qa_results"
                    )
                )
                is None
            )
        else:
            assert job.status == JobStatus.SUCCEEDED and run.status == AgentRunStatus.SUCCESS
            assert verdict is not None and verdict.outcome == "FAIL"
            assert verdict.defect_codes == ["PRIMARY_STRUCTURE", "DESIGN_SHELL"]
            assert (
                await session.scalar(
                    select(t.QaResultArtifact.id).where(
                        t.QaResultArtifact.qa_result_id == verdict.id
                    )
                )
                is not None
            )
    assert evidence_files(tmp_path / str(build_job_id)) == original


@pytest.mark.parametrize(
    "problem", ["disabled", "wrong-mode", "tampered", "wrong-owner", "expired"]
)
async def test_qa_refuses_invalid_authority_before_starting(
    session_factory: async_sessionmaker[AsyncSession],
    repository_root: Path,
    tmp_path: Path,
    claimed_qa: tuple[UUID, UUID],
    problem: str,
) -> None:
    build_job_id, job_id = claimed_qa
    if problem == "tampered":
        (tmp_path / str(build_job_id) / "fixture-notion.json").write_bytes(b"changed")
    async with session_factory() as session:
        job = await session.get_one(t.Job, job_id)
        if problem == "wrong-mode":
            job.allowed_mode = "draft"
        elif problem == "expired":
            job.lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await session.commit()
    assert (
        await run_qa(
            session_factory,
            repository_root,
            job_id,
            None if problem == "disabled" else tmp_path,
            worker_id="different-owner" if problem == "wrong-owner" else WORKER,
        )
        is None
    )
    async with session_factory() as session:
        await assert_no_qa_writes(session, job_id)
        job = await session.get_one(t.Job, job_id)
        if problem in {"wrong-owner", "expired"}:
            assert (job.status, job.lease_owner) == (JobStatus.RUNNING, WORKER)
        else:
            assert (job.status, job.lease_owner) == (JobStatus.BLOCKED, None)


async def test_qa_rejects_stale_attempt_for_same_owner(
    session_factory: async_sessionmaker[AsyncSession],
    repository_root: Path,
    tmp_path: Path,
    claimed_qa: tuple[UUID, UUID],
) -> None:
    _, job_id = claimed_qa
    runner = AgentRunner.from_repository_root(repository_root, provider=FakeLLMProvider())
    async with session_factory() as stale, session_factory() as current:
        previous_claim = await stale.get_one(t.Job, job_id)
        current_job = await current.get_one(t.Job, job_id)
        current_job.attempt += 1
        await current.commit()
        assert (
            await _execute_job_with_runner(
                runner,
                UnitOfWork(stale),
                previous_claim,
                WORKER,
                datetime.now(UTC),
                simulation_evidence_root=tmp_path,
            )
            is None
        )
    async with session_factory() as session:
        job = await session.get_one(t.Job, job_id)
        assert (job.attempt, job.status, job.lease_owner) == (1, JobStatus.RUNNING, WORKER)
        await assert_no_qa_writes(session, job_id)


@pytest.mark.parametrize("problem", ["bytes", "spec", "forged-check"])
async def test_qa_rolls_back_when_execution_no_longer_matches_source(
    session_factory: async_sessionmaker[AsyncSession],
    repository_root: Path,
    tmp_path: Path,
    claimed_qa: tuple[UUID, UUID],
    monkeypatch: pytest.MonkeyPatch,
    problem: str,
) -> None:
    build_job_id, job_id = claimed_qa
    execute = SimulatedProductQAAgent.execute
    executed: list[UUID] = []

    async def change(agent: SimulatedProductQAAgent, context: AgentContext) -> AgentResult:
        result = await execute(agent, context)
        assert result.status == AgentRunStatus.SUCCESS
        if problem == "bytes":
            (tmp_path / str(build_job_id) / "fixture-notion.json").write_bytes(
                b"changed after read"
            )
        elif problem == "spec":
            async with session_factory() as writer:
                job = await writer.get_one(t.Job, job_id)
                source = await load_primary_qa_input(writer, job=job, evidence_root=tmp_path)
                spec = source.spec.model_copy(
                    update={
                        "spec_id": uuid5(job_id, "newer-spec"),
                        "version": source.spec.version + 1,
                    }
                )
                writer.add(product_spec_record(spec))
                await writer.commit()
        else:
            qa = ProductQAResult.model_validate_json(json.dumps(result.output["qa_result"]))
            # A valid typed PASS with a check omitted is still a forged result.
            forged = qa.model_copy(update={"checks": qa.checks[:-1]})
            result.output["qa_result"] = forged.model_dump(mode="json")
        executed.append(result.agent_run_id)
        return result

    monkeypatch.setattr(SimulatedProductQAAgent, "execute", change)
    assert await run_qa(session_factory, repository_root, job_id, tmp_path) is None
    assert len(executed) == 1
    async with session_factory() as session:
        job = await session.get_one(t.Job, job_id)
        assert (job.status, job.lease_owner) == (JobStatus.RUNNING, WORKER)
        await assert_no_qa_writes(session, job_id)


@pytest.mark.parametrize("problem", ["interrupt", "expire"])
async def test_qa_rolls_back_staged_dispatch(
    session_factory: async_sessionmaker[AsyncSession],
    repository_root: Path,
    tmp_path: Path,
    claimed_qa: tuple[UUID, UUID],
    monkeypatch: pytest.MonkeyPatch,
    problem: str,
) -> None:
    build_job_id, job_id = claimed_qa
    original = evidence_files(tmp_path / str(build_job_id))
    dispatch = EventDispatcher.dispatch
    staged: list[UUID] = []

    class ExpiredClock(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:
            return datetime.now(tz) + LEASE

    async def after_dispatch(dispatcher: EventDispatcher, **kwargs: Any) -> tuple[UUID, ...]:
        variant_ids = await dispatch(dispatcher, **kwargs)
        (variant_id,) = variant_ids
        job = await dispatcher.uow.session.get_one(t.Job, job_id)
        assert job.status == JobStatus.SUCCEEDED
        staged.append(variant_id)
        if problem == "interrupt":
            raise RuntimeError("interrupted after staging QA PASS dispatch")
        monkeypatch.setattr(worker_module, "datetime", ExpiredClock)
        return variant_ids

    monkeypatch.setattr(EventDispatcher, "dispatch", after_dispatch)
    assert await run_qa(session_factory, repository_root, job_id, tmp_path) is None
    assert len(staged) == 1
    async with session_factory() as session:
        job = await session.get_one(t.Job, job_id)
        assert (job.status, job.lease_owner) == (JobStatus.RUNNING, WORKER)
        await assert_no_qa_writes(session, job_id)
    assert evidence_files(tmp_path / str(build_job_id)) == original
