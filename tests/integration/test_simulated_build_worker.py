"""Verify canonical leased A07 simulation and settlement on PostgreSQL."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from money_machine.agents.base import AgentContext
from money_machine.agents.implementations import simulated_product_build as simulated_build_module
from money_machine.agents.implementations.notion_product_builder import BUILD_PHASES
from money_machine.agents.implementations.simulated_product_build import SimulatedProductBuildAgent
from money_machine.agents.runtime import AgentRunner
from money_machine.application.autonomous_sale_review import SimulatedAutonomousSaleRefusal
from money_machine.application.build_dispatch import load_dispatched_build_spec
from money_machine.application.build_provenance import (
    BuildProvenanceReason,
    inspect_build_provenance,
)
from money_machine.application.build_spec import product_spec_record
from money_machine.domain.events import EventName
from money_machine.domain.models.jobs import AgentResult
from money_machine.domain.models.products import BuildResult
from money_machine.domain.services.publication_attribution import ListingVersionIdentity
from money_machine.integrations.llm.fake_provider import FakeLLMProvider
from money_machine.orchestration import worker as worker_module
from money_machine.orchestration.engine import retry_failed_job
from money_machine.orchestration.event_dispatcher import EventDispatcher
from money_machine.orchestration.leases import claim_ready_job, reclaim_expired_leases
from money_machine.orchestration.scheduler import promote_due_jobs
from money_machine.orchestration.worker import (
    _execute_job_with_runner,  # pyright: ignore[reportPrivateUsage]
)
from money_machine.persistence import tables as t
from money_machine.persistence.seed import seed
from money_machine.persistence.unit_of_work import UnitOfWork
from tests.integration.factories import money
from tests.integration.test_autonomous_sale_review import (
    _review,  # pyright: ignore[reportPrivateUsage]
    _synthetic_interval,  # pyright: ignore[reportPrivateUsage]
    _transport,  # pyright: ignore[reportPrivateUsage]
)
from tests.integration.test_build_dispatch import Candidate, assert_counts, dispatch
from tests.integration.test_build_dispatch import seed as seed_dedupe
from tests.integration.test_build_provenance import SeededBuild

WORKER = "simulated-build-worker"
LEASE = timedelta(minutes=5)


async def ready_build(
    factory: async_sessionmaker[AsyncSession], repository_root: Path
) -> tuple[Candidate, UUID]:
    async with factory() as session:
        candidate = await seed_dedupe(session)
        await seed(session, repository_root=repository_root)
        (job_id,) = await dispatch(session, candidate)
        (ready,) = await promote_due_jobs(session, now=datetime.now(UTC))
        assert ready.id == job_id
        await session.commit()
    return candidate, job_id


async def completion(
    session: AsyncSession, candidate: Candidate, job_id: UUID, payload: dict[str, object]
) -> tuple[UUID, ...]:
    return await EventDispatcher(UnitOfWork(session)).dispatch(
        event_name=EventName.BUILD_COMPLETED,
        aggregate_type="Job",
        aggregate_id=job_id,
        workflow_id=candidate.spec.workflow_id,
        job_id=job_id,
        payload=payload,
    )


async def replay_dedupe_pass(session: AsyncSession, event: t.Event) -> tuple[UUID, ...]:
    return await EventDispatcher(UnitOfWork(session)).dispatch(
        event_name=EventName.DEDUPE_PASSED,
        aggregate_type=event.aggregate_type,
        aggregate_id=event.aggregate_id,
        workflow_id=event.workflow_id,
        job_id=event.job_id,
        payload=event.payload,
        occurred_at=event.occurred_at,
    )


async def execute_build(
    factory: async_sessionmaker[AsyncSession],
    repository_root: Path,
    evidence_root: Path | None,
    job_id: UUID,
    *,
    run_at: datetime | None = None,
) -> AgentResult | None:
    runner = AgentRunner.from_repository_root(repository_root, provider=FakeLLMProvider())
    async with factory() as session:
        claimed_at = datetime.now(UTC)
        job = await claim_ready_job(session, worker_id=WORKER, now=claimed_at, lease_duration=LEASE)
        assert job is not None and job.id == job_id
        return await _execute_job_with_runner(
            runner,
            UnitOfWork(session),
            job,
            WORKER,
            run_at or claimed_at,
            simulation_evidence_root=evidence_root,
        )


async def assert_no_settlement(session: AsyncSession, job_id: UUID) -> None:
    assert await session.scalar(select(t.NotionBuild).where(t.NotionBuild.job_id == job_id)) is None
    assert (
        await session.scalar(select(t.Artifact).where(t.Artifact.producing_job_id == job_id))
        is None
    )
    assert await session.scalar(select(t.Job).where(t.Job.job_type == "ProductQAJob")) is None
    assert (
        await session.scalar(select(t.Event).where(t.Event.event_name == EventName.BUILD_COMPLETED))
        is None
    )


def evidence_files(directory: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in sorted(directory.iterdir()) if path.is_file()}


async def record_dispatch_rollback(
    factory: async_sessionmaker[AsyncSession],
    repository_root: Path,
    evidence_root: Path,
    job_id: UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[UUID, Path, dict[str, bytes], dict[str, bytes]]:
    """Run one real build and force its successor transaction to roll back."""
    dispatch_event = EventDispatcher.dispatch

    async def abort(dispatcher: EventDispatcher, **kwargs: object) -> tuple[UUID, ...]:
        ids = await dispatch_event(dispatcher, **kwargs)  # type: ignore[arg-type]
        assert kwargs["event_name"] == EventName.BUILD_COMPLETED and len(ids) == 1
        raise RuntimeError("settlement interrupted after successor insertion")

    monkeypatch.setattr(EventDispatcher, "dispatch", abort)
    assert (
        await execute_build(
            factory,
            repository_root,
            evidence_root,
            job_id,
            run_at=datetime.now(UTC) - timedelta(seconds=1),
        )
        is None
    )
    monkeypatch.setattr(EventDispatcher, "dispatch", dispatch_event)
    directory = evidence_root / str(job_id)
    manifests = {path.name: path.read_bytes() for path in directory.glob("primary-manifest-*.json")}
    observations = {
        path.name: path.read_bytes() for path in directory.glob("primary-run-times-*.json")
    }
    assert len(manifests) == len(observations) == 1
    async with factory() as recovery:
        old_run = (
            await recovery.scalars(select(t.AgentRun).where(t.AgentRun.job_id == job_id))
        ).one()
        assert old_run.status == "FAILURE" and old_run.completed_at is not None
        assert old_run.error is not None
        assert old_run.error["code"] == "SETTLEMENT_ROLLED_BACK"
        assert isinstance(old_run.error.get("settlement_rollback"), dict)
        old_run_id = old_run.id
    return old_run_id, directory, manifests, observations


async def reclaim_rolled_back_attempt(
    factory: async_sessionmaker[AsyncSession], job_id: UUID
) -> None:
    async with factory() as recovery:
        (reclaimed,) = await reclaim_expired_leases(
            recovery, now=datetime.now(UTC) + LEASE + timedelta(seconds=1)
        )
        assert reclaimed.id == job_id and reclaimed.attempt == 1
        await recovery.commit()


@pytest.mark.parametrize("case", ["duplicate", "stale", "draft", "wrong_worker"])
async def test_leased_dedupe_never_builds_rejected_candidates(
    session_factory: async_sessionmaker[AsyncSession], repository_root: Path, case: str
) -> None:
    async with session_factory() as setup:
        candidate = await seed_dedupe(setup, "unexecuted")
        spec = candidate.spec
        other_id = uuid4()
        if case == "duplicate":
            product = await setup.get(t.Product, spec.product_id)
            assert product is not None
            other = t.Product(
                id=uuid4(),
                shop_id=product.shop_id,
                workflow_id=product.workflow_id,
                producing_job_id=spec.producing_job_id,
                identity=spec.identity,
                base_category=spec.base_category,
                working_title=spec.title,
            )
            setup.add(other)
            await setup.flush()
            setup.add(
                product_spec_record(
                    spec.model_copy(update={"spec_id": other_id, "product_id": other.id})
                )
            )
        elif case == "stale":
            setup.add(
                product_spec_record(
                    spec.model_copy(update={"spec_id": other_id, "version": spec.version + 1})
                )
            )
        elif case == "draft":
            parent = await setup.get(t.Job, candidate.parent_id)
            assert parent is not None
            parent.allowed_mode = "draft"
        await seed(setup, repository_root=repository_root)
        await promote_due_jobs(setup, now=datetime.now(UTC))
        await setup.commit()

    runner = AgentRunner.from_repository_root(repository_root, provider=FakeLLMProvider())
    async with session_factory() as worker:
        now = datetime.now(UTC)
        job = await claim_ready_job(worker, worker_id=WORKER, now=now, lease_duration=LEASE)
        assert job is not None and job.id == candidate.parent_id
        await worker.commit()
        result = await _execute_job_with_runner(
            runner, UnitOfWork(worker), job, "other" if case == "wrong_worker" else WORKER, now
        )

    async with session_factory() as readback:
        await assert_counts(readback, 0)
        verdict = (await readback.scalars(select(t.DedupeResult))).one_or_none()
        run = (
            await readback.scalars(
                select(t.AgentRun).where(t.AgentRun.job_id == candidate.parent_id)
            )
        ).one_or_none()
        if case != "duplicate":
            assert result is None and verdict is None and run is None
            parent = await readback.get(t.Job, candidate.parent_id)
            assert parent is not None and parent.status == (
                "RUNNING" if case == "wrong_worker" else "BLOCKED"
            )
            return
        assert result is not None and result.emitted_events == (EventName.DEDUPE_FAILED,)
        assert run is not None and run.status == "SUCCESS"
        assert verdict is not None and verdict.outcome == "TOO_CLOSE"
        assert len(result.evidence) == len({item.evidence_id for item in result.evidence}) == 3
        assert verdict.id == UUID(str(result.output["result_id"]))
        comparison = (await readback.scalars(select(t.DedupeComparison))).one()
        assert (comparison.dedupe_result_id, comparison.compared_spec_id) == (verdict.id, other_id)
        collisions = (await readback.scalars(select(t.DedupeCollision))).all()
        assert {c.reason for c in collisions} == {
            "TITLE_SIMILARITY",
            "EXACT_IDENTITY_CATEGORY",
            "CONCEPT_FINGERPRINT",
        }
        assert all(
            c.dedupe_result_id == verdict.id and c.other_spec_id == other_id for c in collisions
        )


async def execute_dedupe(
    session_factory: async_sessionmaker[AsyncSession],
    repository_root: Path,
) -> tuple[Candidate, AgentResult]:
    async with session_factory() as setup:
        candidate = await seed_dedupe(setup, "unexecuted")
        await seed(setup, repository_root=repository_root)
        (ready,) = await promote_due_jobs(setup, now=datetime.now(UTC))
        assert ready.id == candidate.parent_id
        await setup.commit()

    runner = AgentRunner.from_repository_root(repository_root, provider=FakeLLMProvider())
    async with session_factory() as dedupe_worker:
        assert (await dedupe_worker.scalars(select(t.DedupeResult.id))).one_or_none() is None
        await assert_counts(dedupe_worker, 0)
        assert (
            await dedupe_worker.scalar(
                select(t.AgentRun.id).where(t.AgentRun.job_id == candidate.parent_id)
            )
            is None
        )
        claimed_at = datetime.now(UTC)
        dedupe_job = await claim_ready_job(
            dedupe_worker, worker_id=WORKER, now=claimed_at, lease_duration=LEASE
        )
        assert dedupe_job is not None and dedupe_job.id == candidate.parent_id
        dedupe = await _execute_job_with_runner(
            runner, UnitOfWork(dedupe_worker), dedupe_job, WORKER, claimed_at
        )
        assert dedupe is not None, "the canonical worker must execute the leased A06 job"
        assert (dedupe.agent_id, dedupe.status) == ("A06", "SUCCESS")
    return candidate, dedupe


async def test_leased_build_executes_from_committed_dedupe_and_dispatch_replay(
    session_factory: async_sessionmaker[AsyncSession],
    repository_root: Path,
    tmp_path: Path,
) -> None:
    candidate, dedupe = await execute_dedupe(session_factory, repository_root)
    spec = candidate.spec
    build_jobs = select(t.Job).where(t.Job.job_type == "ProductBuildJob")
    qa_jobs = select(t.Job).where(t.Job.job_type == "ProductQAJob")
    effect_ids = select(t.EffectAttempt.id)
    async with session_factory() as readback:
        parent = await readback.get(t.Job, candidate.parent_id)
        assert parent is not None and parent.status == "SUCCEEDED"
        dedupe_run = await readback.get(t.AgentRun, dedupe.agent_run_id)
        assert dedupe_run is not None and (dedupe_run.job_id, dedupe_run.status) == (
            parent.id,
            "SUCCESS",
        )
        verdict = (await readback.scalars(select(t.DedupeResult))).one()
        assert (verdict.job_id, verdict.workflow_id, verdict.spec_id, verdict.outcome) == (
            parent.id,
            spec.workflow_id,
            spec.spec_id,
            "PASS",
        )
        assert verdict.concept_fingerprint == spec.concept_fingerprint
        assert dedupe.output["result_id"] == str(verdict.id)
        event = (
            await readback.scalars(
                select(t.Event).where(t.Event.event_name == EventName.DEDUPE_PASSED)
            )
        ).one()
        assert (event.job_id, event.aggregate_id, event.workflow_id) == (
            parent.id,
            parent.id,
            spec.workflow_id,
        )
        assert event.payload["result_id"] == str(verdict.id)
        job = (await readback.scalars(build_jobs)).one()
        job_id = job.id
        assert (job.owner_agent_id, job.object_id, job.status) == (
            "A07",
            spec.product_id,
            "PENDING",
        )
        assert job.input["dedupe_result_id"] == str(verdict.id)
        assert await load_dispatched_build_spec(readback, job) == spec
    build_runs = select(t.AgentRun).where(t.AgentRun.job_id == job_id)
    build_artifacts = select(t.Artifact).where(t.Artifact.producing_job_id == job_id)

    async with session_factory() as pending_replay:
        assert await replay_dedupe_pass(pending_replay, event) == ()
        await pending_replay.commit()

    async with session_factory() as pending_readback:
        await assert_counts(pending_readback, 1)
        pending_job = (await pending_readback.scalars(build_jobs)).one()
        assert (pending_job.id, pending_job.status) == (job_id, "PENDING")
        assert (await pending_readback.scalars(build_runs)).one_or_none() is None
        assert (await pending_readback.scalars(effect_ids)).one_or_none() is None
        await assert_no_settlement(pending_readback, job_id)
        assert not tuple(tmp_path.iterdir())
        (ready,) = await promote_due_jobs(pending_readback, now=datetime.now(UTC))
        assert ready.id == job_id
        await pending_readback.commit()

    result = await execute_build(session_factory, repository_root, tmp_path, job_id)
    assert result is not None and result.status == "SUCCESS"
    async with session_factory() as replay:
        built_job = (await replay.scalars(build_jobs)).one()
        assert (built_job.id, built_job.status) == (job_id, "SUCCEEDED")
        run = (await replay.scalars(build_runs)).one()
        assert (run.id, run.status) == (result.agent_run_id, "SUCCESS")
        build = (await replay.scalars(select(t.NotionBuild))).one()
        assert (build.job_id, build.agent_run_id, build.spec_id) == (
            job_id,
            result.agent_run_id,
            spec.spec_id,
        )
        assert build.completed_at is not None
        artifact = (await replay.scalars(build_artifacts)).one()
        assert artifact.producing_agent_run_id == result.agent_run_id
        manifest = Path(artifact.storage_reference)
        assert manifest.parent == tmp_path / str(job_id)
        assert sha256(manifest.read_bytes()).hexdigest() == artifact.sha256
        qa = (await replay.scalars(qa_jobs)).one()
        qa_dependency = (
            await replay.scalars(select(t.JobDependency).where(t.JobDependency.job_id == qa.id))
        ).one()
        assert qa_dependency.depends_on_job_id == job_id
        assert qa_dependency.satisfied_at is not None
        assert qa.input["build_result_id"] == str(build.id)
        assert qa.input["artifact_id"] == str(artifact.id)
        effects = set(await replay.scalars(effect_ids))
        assert await replay_dedupe_pass(replay, event) == ()
        await replay.commit()

    async with session_factory() as final:
        await assert_counts(final, 1)
        final_job = (await final.scalars(build_jobs)).one()
        assert (final_job.id, final_job.status) == (job_id, "SUCCEEDED")
        assert (await final.scalars(build_runs)).one().id == run.id
        assert (await final.scalars(select(t.NotionBuild.id))).one() == build.id
        assert (await final.scalars(build_artifacts)).one().id == artifact.id
        assert (await final.scalars(qa_jobs)).one().id == qa.id
        assert set(await final.scalars(effect_ids)) == effects


async def test_leased_build_settles_one_run_bound_artifact_and_qa_job(
    session_factory: async_sessionmaker[AsyncSession],
    repository_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    candidate, job_id = await ready_build(session_factory, repository_root)
    original = SimulatedProductBuildAgent.execute

    async def observe_start(
        agent: SimulatedProductBuildAgent, context: AgentContext
    ) -> AgentResult:
        async with session_factory() as independent:
            job = await independent.get(t.Job, job_id)
            run = await independent.get(t.AgentRun, context.run_id)
            assert job is not None and (job.status, job.lease_owner) == ("RUNNING", WORKER)
            assert run is not None and (run.status, run.lease_owner) == ("RUNNING", WORKER)
            assert run.job_attempt == job.attempt and context.lease_owner == WORKER
            await assert_no_settlement(independent, job_id)
        return await original(agent, context)

    monkeypatch.setattr(SimulatedProductBuildAgent, "execute", observe_start)
    logical_claim_at = datetime.now(UTC) - timedelta(seconds=1)
    result = await execute_build(
        session_factory, repository_root, tmp_path, job_id, run_at=logical_claim_at
    )
    assert result is not None and result.status == "SUCCESS"
    build = BuildResult.model_validate_json(json.dumps(result.output["build_result"]))
    (proof,) = build.artifacts
    async with session_factory() as independent:
        job = await independent.get(t.Job, job_id)
        run = await independent.get(t.AgentRun, result.agent_run_id)
        notion = await independent.get(t.NotionBuild, build.result_id)
        artifact = await independent.get(t.Artifact, proof.artifact_id)
        assert job is not None and (job.status, job.lease_owner) == ("SUCCEEDED", None)
        assert run is not None and (run.job_id, run.status) == (job.id, "SUCCESS")
        assert run.execution_context is not None
        assert run.execution_context["allowed_mode_ceiling"] == "simulation"
        assert run.execution_context["commissioning_checks_applied"] is False
        assert notion is not None and (notion.job_id, notion.agent_run_id) == (job.id, run.id)
        assert (notion.product_id, notion.spec_id) == (
            candidate.spec.product_id,
            candidate.spec.spec_id,
        )
        assert tuple(notion.checkpoint_names) == BUILD_PHASES
        notion_completed_at = notion.completed_at
        run_completed_at = run.completed_at
        assert notion_completed_at is not None and run_completed_at is not None
        assert run.started_at > logical_claim_at
        assert run.started_at <= notion.created_at <= notion_completed_at <= run_completed_at
        assert notion_completed_at > logical_claim_at
        assert artifact is not None
        assert artifact.created_at == notion_completed_at == build.completed_at
        manifest = Path(artifact.storage_reference)
        assert manifest.parent == tmp_path / str(job_id)
        assert artifact.sha256 == sha256(manifest.read_bytes()).hexdigest()
        assert (artifact.producing_job_id, artifact.producing_agent_run_id) == (job.id, run.id)
        observation = json.loads(
            (manifest.parent / f"primary-run-times-{run.id}.json").read_bytes()
        )
        observed_start = datetime.fromisoformat(observation["started_at"])
        observed_end = datetime.fromisoformat(observation["completed_at"])
        assert observed_start == notion.created_at
        assert observed_end == notion.completed_at
        checkpoint = json.loads((manifest.parent / "build-checkpoint.json").read_bytes())
        assert datetime.fromisoformat(checkpoint["recorded_at"]) <= observed_start
        request = json.loads(manifest.read_bytes())
        assert set(request["files"]) == {
            "build-checkpoint.json",
            "fixture-notion.json",
            "product-spec.json",
            f"primary-run-times-{run.id}.json",
        }
        event = (
            await independent.scalars(
                select(t.Event).where(t.Event.event_name == EventName.BUILD_COMPLETED)
            )
        ).one()
        assert (event.job_id, event.aggregate_id, event.workflow_id) == (
            job.id,
            job.id,
            job.workflow_id,
        )
        assert event.agent_run_id == run.id
        qa = (
            await independent.scalars(select(t.Job).where(t.Job.job_type == "ProductQAJob"))
        ).one()
        dependency = (
            await independent.scalars(
                select(t.JobDependency).where(t.JobDependency.job_id == qa.id)
            )
        ).one()
        assert (qa.object_type, qa.object_id, qa.workflow_id) == (
            "products",
            candidate.spec.product_id,
            job.workflow_id,
        )
        assert (qa.owner_agent_id, qa.status, qa.allowed_mode) == ("A09", "PENDING", "simulation")
        identity = f"{job.workflow_id}:{job.id}:ProductQAJob".encode()
        assert qa.id == UUID(bytes=sha256(identity).digest()[:16])
        assert qa.input["build_result_id"] == str(build.result_id)
        assert (
            dependency.depends_on_job_id == job.id and dependency.satisfied_at == event.occurred_at
        )
        assert await completion(independent, candidate, job_id, event.payload) == ()
        await independent.commit()
    async with session_factory() as independent:
        for change in ({"mode": "live"}, {"agent_run_id": str(uuid4())}):
            with pytest.raises(ValueError):
                await completion(independent, candidate, job_id, {**event.payload, **change})
        assert (
            await independent.scalars(select(t.Job.id).where(t.Job.job_type == "ProductQAJob"))
        ).one() == qa.id


async def test_retry_after_failed_settlement_reuses_completed_checkpoint(
    session_factory: async_sessionmaker[AsyncSession],
    repository_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A recovered attempt keeps the old checkpoint but observes its own run times."""
    _, job_id = await ready_build(session_factory, repository_root)
    old_run_id, directory, first_manifests, first_observations = await record_dispatch_rollback(
        session_factory, repository_root, tmp_path, job_id, monkeypatch
    )
    checkpoint_bytes = (directory / "build-checkpoint.json").read_bytes()
    (manifest_name,) = first_manifests
    (observation_name,) = first_observations
    async with session_factory() as recovery:
        old_run = await recovery.get(t.AgentRun, old_run_id)
        assert old_run is not None
        assert old_run.status == "FAILURE"
        assert old_run.completed_at is not None
        assert old_run.error is not None
        pin = old_run.error["settlement_rollback"]
        assert pin["schema_version"] == 1
        assert pin["job_id"] == str(job_id)
        assert pin["agent_run_id"] == str(old_run_id)
        assert pin["job_attempt"] == 0
        assert pin["manifest"]["sha256"] == sha256(first_manifests[manifest_name]).hexdigest()
        assert pin["manifest"]["byte_size"] == len(first_manifests[manifest_name])
        assert pin["times"]["sha256"] == sha256(first_observations[observation_name]).hexdigest()
        assert pin["times"]["byte_size"] == len(first_observations[observation_name])
        assert (
            pin["evidence"][observation_name]["sha256"]
            == sha256(first_observations[observation_name]).hexdigest()
        )
        job = await recovery.get(t.Job, job_id)
        assert job is not None and (job.status, job.lease_owner, job.attempt) == (
            "RUNNING",
            WORKER,
            0,
        )
        await assert_no_settlement(recovery, job_id)
        (reclaimed,) = await reclaim_expired_leases(
            recovery, now=datetime.now(UTC) + LEASE + timedelta(seconds=1)
        )
        assert reclaimed.id == job_id and reclaimed.attempt == 1
        await recovery.commit()

    result = await execute_build(
        session_factory,
        repository_root,
        tmp_path,
        job_id,
        run_at=datetime.now(UTC) - timedelta(seconds=1),
    )
    assert result is not None and result.status == "SUCCESS"
    build = BuildResult.model_validate_json(json.dumps(result.output["build_result"]))
    async with session_factory() as independent:
        job = await independent.get(t.Job, job_id)
        old = await independent.get(t.AgentRun, old_run_id)
        run = await independent.get(t.AgentRun, result.agent_run_id)
        notion = await independent.get(t.NotionBuild, build.result_id)
        assert job is not None and (job.status, job.lease_owner, job.attempt) == (
            "SUCCEEDED",
            None,
            1,
        )
        assert old is not None and (old.status, old.job_attempt) == ("FAILURE", 0)
        assert run is not None and (run.status, run.job_attempt) == ("SUCCESS", 1)
        assert notion is not None
        assert (
            await independent.scalars(
                select(t.NotionBuild.id).where(t.NotionBuild.job_id == job_id)
            )
        ).one() == build.result_id
        assert (
            await independent.scalars(
                select(t.Artifact.id).where(t.Artifact.producing_job_id == job_id)
            )
        ).one() == build.artifacts[0].artifact_id
        event = (
            await independent.scalars(
                select(t.Event).where(
                    t.Event.job_id == job_id, t.Event.event_name == EventName.BUILD_COMPLETED
                )
            )
        ).one()
        assert event.agent_run_id == run.id
        qa = (
            await independent.scalars(select(t.Job).where(t.Job.job_type == "ProductQAJob"))
        ).one()
        assert qa.input["agent_run_id"] == str(run.id)
        old_completed_at = old.completed_at
        notion_completed_at = notion.completed_at
        run_completed_at = run.completed_at
        assert (
            old_completed_at is not None
            and notion_completed_at is not None
            and run_completed_at is not None
        )
        assert run.started_at <= notion.created_at <= notion_completed_at <= run_completed_at
        assert notion_completed_at > old_completed_at
        assert (directory / "build-checkpoint.json").read_bytes() == checkpoint_bytes
        assert {path.name for path in directory.glob("primary-manifest-*.json")} == set(
            first_manifests
        ) | {Path(result.artifacts[0].storage_reference).name}
        assert {path.name for path in directory.glob("primary-run-times-*.json")} == set(
            first_observations
        ) | {f"primary-run-times-{run.id}.json"}
        for name, data in {**first_manifests, **first_observations}.items():
            assert (directory / name).read_bytes() == data


@pytest.mark.parametrize(
    "damage",
    [
        "manifest-only",
        "both-files",
        "observation-only",
        "manifest-bytes",
        "observation-bytes",
        "unpinned",
    ],
)
async def test_retry_refuses_damaged_recorded_rollback_before_any_new_attempt(
    session_factory: async_sessionmaker[AsyncSession],
    repository_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    damage: str,
) -> None:
    _, job_id = await ready_build(session_factory, repository_root)
    old_run_id, directory, manifests, observations = await record_dispatch_rollback(
        session_factory, repository_root, tmp_path, job_id, monkeypatch
    )
    await reclaim_rolled_back_attempt(session_factory, job_id)
    (manifest_name,) = manifests
    (observation_name,) = observations
    manifest_path = directory / manifest_name
    observation_path = directory / observation_name
    if damage == "manifest-only":
        manifest_path.unlink()
    elif damage == "both-files":
        manifest_path.unlink()
        observation_path.unlink()
    elif damage == "observation-only":
        observation_path.unlink()
    elif damage == "manifest-bytes":
        manifest_path.write_bytes(b"{}")
    elif damage == "observation-bytes":
        observation = json.loads(observation_path.read_bytes())
        observation["completed_at"] = (
            datetime.fromisoformat(observation["completed_at"]) + timedelta(seconds=1)
        ).isoformat()
        observation_path.write_text(json.dumps(observation, sort_keys=True) + "\n")
    else:
        async with session_factory() as tamper:
            run = await tamper.get(t.AgentRun, old_run_id)
            assert run is not None and run.error is not None
            run.error = {"code": run.error["code"], "message": run.error["message"]}
            await tamper.commit()

    before = evidence_files(directory)
    assert (
        await execute_build(
            session_factory,
            repository_root,
            tmp_path,
            job_id,
            run_at=datetime.now(UTC) - timedelta(seconds=1),
        )
        is None
    )
    assert evidence_files(directory) == before
    async with session_factory() as independent:
        job = await independent.get(t.Job, job_id)
        assert job is not None and (job.status, job.lease_owner, job.attempt) == (
            "BLOCKED",
            None,
            1,
        )
        runs = (
            await independent.scalars(select(t.AgentRun).where(t.AgentRun.job_id == job_id))
        ).all()
        assert [run.id for run in runs] == [old_run_id]
        await assert_no_settlement(independent, job_id)


@pytest.mark.parametrize("target", ["manifest", "observation"])
async def test_retry_refuses_recorded_rollback_damaged_after_precheck_at_settlement(
    session_factory: async_sessionmaker[AsyncSession],
    repository_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    target: str,
) -> None:
    _, job_id = await ready_build(session_factory, repository_root)
    old_run_id, directory, manifests, observations = await record_dispatch_rollback(
        session_factory, repository_root, tmp_path, job_id, monkeypatch
    )
    await reclaim_rolled_back_attempt(session_factory, job_id)
    (target_name,) = manifests if target == "manifest" else observations
    target_path = directory / target_name
    original_stage = worker_module.stage_primary_build
    tampered = False

    async def tamper_before_stage(*args: object, **kwargs: object) -> dict[str, object]:
        nonlocal tampered
        if not tampered:
            tampered = True
            target_path.write_bytes(b"{}")
        return await original_stage(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(worker_module, "stage_primary_build", tamper_before_stage)
    assert (
        await execute_build(
            session_factory,
            repository_root,
            tmp_path,
            job_id,
            run_at=datetime.now(UTC) - timedelta(seconds=1),
        )
        is None
    )
    assert tampered
    async with session_factory() as independent:
        job = await independent.get(t.Job, job_id)
        assert job is not None and (job.status, job.lease_owner, job.attempt) == (
            "RUNNING",
            WORKER,
            1,
        )
        runs = (
            await independent.scalars(
                select(t.AgentRun)
                .where(t.AgentRun.job_id == job_id)
                .order_by(t.AgentRun.started_at, t.AgentRun.id)
            )
        ).all()
        assert len(runs) == 2 and runs[0].id == old_run_id
        assert (runs[0].status, runs[0].job_attempt) == ("FAILURE", 0)
        assert (runs[1].status, runs[1].job_attempt) == ("RUNNING", 1)
        assert (directory / f"primary-manifest-{runs[1].id}.json").is_file()
        await assert_no_settlement(independent, job_id)


async def test_standalone_premanifest_failure_does_not_require_a_rollback_pin(
    session_factory: async_sessionmaker[AsyncSession],
    repository_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run that failed before producing evidence is not a recorded rollback."""
    _, job_id = await ready_build(session_factory, repository_root)
    original = SimulatedProductBuildAgent.execute

    async def interrupted(agent: SimulatedProductBuildAgent, context: AgentContext) -> AgentResult:
        raise OSError("fixture unavailable before manifest")

    monkeypatch.setattr(SimulatedProductBuildAgent, "execute", interrupted)
    failed = await execute_build(session_factory, repository_root, tmp_path, job_id)
    assert failed is not None and failed.status == "FAILURE"
    assert not (tmp_path / str(job_id)).exists()
    async with session_factory() as requeue:
        run = await requeue.get(t.AgentRun, failed.agent_run_id)
        assert run is not None and run.status == "FAILURE"
        assert run.error is not None and run.error["code"] == "AGENT_EXECUTION_FAILED"
        assert run.error.get("settlement_rollback") is None
        await retry_failed_job(
            requeue, job_id=job_id, now=datetime.now(UTC) - timedelta(minutes=10)
        )
        await requeue.commit()
    monkeypatch.setattr(SimulatedProductBuildAgent, "execute", original)
    result = await execute_build(
        session_factory,
        repository_root,
        tmp_path,
        job_id,
        run_at=datetime.now(UTC) - timedelta(seconds=1),
    )
    assert result is not None and result.status == "SUCCESS"
    async with session_factory() as independent:
        job = await independent.get(t.Job, job_id)
        assert job is not None and (job.status, job.lease_owner) == ("SUCCEEDED", None)
        assert (
            await independent.scalars(
                select(t.NotionBuild.id).where(t.NotionBuild.job_id == job_id)
            )
        ).one()


@pytest.mark.parametrize("placement", ["before-start", "after-completion"])
async def test_settlement_refuses_run_observation_outside_its_execution(
    session_factory: async_sessionmaker[AsyncSession],
    repository_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    placement: str,
) -> None:
    now = datetime.now(UTC)
    observed = (
        iter((now - timedelta(hours=2), now - timedelta(hours=1)))
        if placement == "before-start"
        else iter((now + timedelta(hours=1), now + timedelta(hours=2)))
    )
    monkeypatch.setattr(simulated_build_module, "_observed_now", lambda: next(observed))
    _, job_id = await ready_build(session_factory, repository_root)
    assert (
        await execute_build(
            session_factory,
            repository_root,
            tmp_path,
            job_id,
            run_at=now - timedelta(seconds=1),
        )
        is None
    )
    async with session_factory() as independent:
        job = await independent.get(t.Job, job_id)
        run = (
            await independent.scalars(select(t.AgentRun).where(t.AgentRun.job_id == job_id))
        ).one()
        assert job is not None and (job.status, job.lease_owner) == ("RUNNING", WORKER)
        assert (run.status, run.completed_at) == ("RUNNING", None)
        await assert_no_settlement(independent, job_id)


async def test_worker_build_is_mock_excluded_before_run_matching_with_zero_credit(
    session_factory: async_sessionmaker[AsyncSession],
    repository_root: Path,
    tmp_path: Path,
) -> None:
    candidate, job_id = await ready_build(session_factory, repository_root)
    result = await execute_build(
        session_factory,
        repository_root,
        tmp_path,
        job_id,
        run_at=datetime.now(UTC) - timedelta(seconds=1),
    )
    assert result is not None and result.status == "SUCCESS"
    build = BuildResult.model_validate_json(json.dumps(result.output["build_result"]))
    async with session_factory() as session:
        run = await session.get(t.AgentRun, result.agent_run_id)
        product = await session.get(t.Product, candidate.spec.product_id)
        assert run is not None and product is not None
        qa_completed_at = datetime.now(UTC) + timedelta(seconds=1)
        qa = t.QaResult(
            id=uuid4(),
            build_id=build.result_id,
            job_id=job_id,
            outcome="PASS",
            checks=[],
            defect_codes=[],
            completed_at=qa_completed_at,
        )
        listing = t.EtsyListing(
            id=uuid4(),
            shop_id=product.shop_id,
            product_id=product.id,
        )
        session.add_all([qa, listing])
        await session.flush()
        package_sha256 = "c" * 64
        version = t.ListingVersion(
            id=uuid4(),
            listing_id=listing.id,
            product_id=product.id,
            spec_id=candidate.spec.spec_id,
            producing_job_id=job_id,
            qa_result_id=qa.id,
            listing_version=1,
            title=candidate.spec.title,
            currency="USD",
            price=money("5.00"),
            anchor_price=money("7.00"),
            quantity=1,
            rule_version="test",
            package_sha256=package_sha256,
            created_at=qa_completed_at + timedelta(seconds=1),
        )
        session.add(version)
        await session.flush()
        identity = ListingVersionIdentity(
            listing_id=listing.id,
            listing_version_id=version.id,
            listing_version=1,
            product_id=product.id,
            spec_id=candidate.spec.spec_id,
            qa_result_id=qa.id,
            build_id=build.result_id,
            build_version=1,
            package_sha256=package_sha256,
        )
        inspection = await inspect_build_provenance(session, identity)
        assert inspection.reason is BuildProvenanceReason.MOCK_EXECUTION
        assert inspection.lineage is None
        seeded = SeededBuild(
            identity=identity,
            job_id=job_id,
            run_id=run.id,
            definition_id=run.agent_definition_id,
            delivery_id=uuid4(),
        )
        interval = await _synthetic_interval(session, seeded)
        refusal = await _review(session, _transport(), interval)
        assert isinstance(refusal, SimulatedAutonomousSaleRefusal)
        assert refusal.reason is BuildProvenanceReason.MOCK_EXECUTION
        assert refusal.real_revenue_proven is False


async def test_premature_build_completion_refused(
    session_factory: async_sessionmaker[AsyncSession], repository_root: Path
) -> None:
    candidate, job_id = await ready_build(session_factory, repository_root)
    async with session_factory() as session:
        with pytest.raises(ValueError):
            await completion(session, candidate, job_id, {})
        with pytest.raises(ValueError, match="requires validated event dispatch"):
            await EventDispatcher(UnitOfWork(session)).factory.create_successors(
                event_name=EventName.BUILD_COMPLETED,
                workflow_id=candidate.spec.workflow_id,
                parent_job_id=job_id,
            )
        await session.commit()
    async with session_factory() as independent:
        await assert_no_settlement(independent, job_id)


async def test_reclaimed_lease_fences_old_attempt_even_with_same_owner(
    session_factory: async_sessionmaker[AsyncSession],
    repository_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, job_id = await ready_build(session_factory, repository_root)
    original = SimulatedProductBuildAgent.execute

    async def reclaim(agent: SimulatedProductBuildAgent, context: AgentContext) -> AgentResult:
        result = await original(agent, context)
        async with session_factory() as current:
            expired = context.run_at + LEASE
            (reclaimed,) = await reclaim_expired_leases(current, now=expired)
            job = await claim_ready_job(
                current, worker_id=WORKER, now=expired, lease_duration=LEASE
            )
            assert job is not None and job is reclaimed and job.id == job_id and job.attempt == 1
            await current.commit()
        return result

    monkeypatch.setattr(SimulatedProductBuildAgent, "execute", reclaim)
    assert await execute_build(session_factory, repository_root, tmp_path, job_id) is None
    async with session_factory() as independent:
        current = await independent.get(t.Job, job_id)
        run = (
            await independent.scalars(select(t.AgentRun).where(t.AgentRun.job_id == job_id))
        ).one()
        assert current is not None
        assert (current.status, current.lease_owner, current.attempt) == ("RUNNING", WORKER, 1)
        assert (run.status, run.job_attempt) == ("RUNNING", 0)
        await assert_no_settlement(independent, job_id)
    runner = AgentRunner.from_repository_root(repository_root, provider=FakeLLMProvider())
    async with session_factory() as new_owner:
        current = await new_owner.get(t.Job, job_id)
        assert current is not None
        assert (
            await _execute_job_with_runner(
                runner,
                UnitOfWork(new_owner),
                current,
                WORKER,
                datetime.now(UTC),
                simulation_evidence_root=tmp_path,
            )
            is None
        )
    async with session_factory() as independent:
        current = await independent.get(t.Job, job_id)
        assert current is not None and (current.status, current.lease_owner) == ("BLOCKED", None)
        run = (
            await independent.scalars(select(t.AgentRun).where(t.AgentRun.job_id == job_id))
        ).one()
        assert (run.status, run.job_attempt) == ("RUNNING", 0)
        await assert_no_settlement(independent, job_id)


async def test_new_spec_version_fences_old_build_before_settlement(
    session_factory: async_sessionmaker[AsyncSession],
    repository_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    candidate, job_id = await ready_build(session_factory, repository_root)
    original = SimulatedProductBuildAgent.execute
    newer = candidate.spec.model_copy(
        update={"spec_id": uuid4(), "version": candidate.spec.version + 1}
    )

    async def supersede(agent: SimulatedProductBuildAgent, context: AgentContext) -> AgentResult:
        result = await original(agent, context)
        async with session_factory() as version_writer:
            version_writer.add(product_spec_record(newer))
            await version_writer.commit()
        return result

    monkeypatch.setattr(SimulatedProductBuildAgent, "execute", supersede)
    assert await execute_build(session_factory, repository_root, tmp_path, job_id) is None
    async with session_factory() as independent:
        assert await independent.get(t.ProductSpec, newer.spec_id) is not None
        job = await independent.get(t.Job, job_id)
        run = (
            await independent.scalars(select(t.AgentRun).where(t.AgentRun.job_id == job_id))
        ).one()
        assert job is not None and (job.status, job.lease_owner) == ("RUNNING", WORKER)
        assert run.status == "RUNNING" and run.completed_at is None
        await assert_no_settlement(independent, job_id)


@pytest.mark.parametrize(
    "problem",
    ["manifest", "dispatch", "commit", "reclaimed", "manifest-after-dispatch", "unknown"],
)
async def test_build_settlement_rollback_accounts_only_for_confirmed_dispatch_failure(
    session_factory: async_sessionmaker[AsyncSession],
    repository_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    problem: str,
) -> None:
    _, job_id = await ready_build(session_factory, repository_root)
    original = SimulatedProductBuildAgent.execute
    dispatch_event = EventDispatcher.dispatch
    commit = UnitOfWork.commit
    rollback = UnitOfWork.rollback
    injected = False
    commit_failed = False
    reclaimed = False
    unknown_recorded = False

    async def tamper(agent: SimulatedProductBuildAgent, context: AgentContext) -> AgentResult:
        nonlocal injected
        result = await original(agent, context)
        (manifest,) = result.artifacts
        Path(manifest.storage_reference).write_bytes(b"{}")
        injected = True
        return result

    async def abort(dispatcher: EventDispatcher, **kwargs: object) -> tuple[UUID, ...]:
        nonlocal injected
        ids = await dispatch_event(dispatcher, **kwargs)  # type: ignore[arg-type]
        assert kwargs["event_name"] == EventName.BUILD_COMPLETED and len(ids) == 1
        async with session_factory() as independent:
            job = await independent.get(t.Job, job_id)
            assert job is not None and job.status == "RUNNING"
            await assert_no_settlement(independent, job_id)
        injected = True
        if problem == "commit":
            return ids
        if problem == "manifest-after-dispatch":
            (manifest,) = (tmp_path / str(job_id)).glob("primary-manifest-*.json")
            manifest.write_bytes(b"{}")
        raise RuntimeError("settlement interrupted after successor insertion")

    async def interrupt_commit(uow: UnitOfWork) -> None:
        nonlocal commit_failed
        if injected and not commit_failed:
            commit_failed = True
            raise RuntimeError("settlement commit outcome unavailable")
        await commit(uow)

    async def reclaim_after_rollback(uow: UnitOfWork) -> None:
        nonlocal reclaimed
        await rollback(uow)
        if injected and not reclaimed:
            reclaimed = True
            async with session_factory() as current:
                expired = datetime.now(UTC) + LEASE + timedelta(seconds=1)
                (expired_job,) = await reclaim_expired_leases(current, now=expired)
                replacement = await claim_ready_job(
                    current, worker_id=WORKER, now=expired, lease_duration=LEASE
                )
                assert replacement is not None and replacement is expired_job
                assert replacement.id == job_id
                await current.commit()

    async def record_unknown_after_rollback(uow: UnitOfWork) -> None:
        nonlocal unknown_recorded
        await rollback(uow)
        if injected and not unknown_recorded:
            unknown_recorded = True
            async with session_factory() as current:
                current.add(
                    t.EffectAttempt(
                        idempotency_key="simulated-build-unknown",
                        job_id=job_id,
                        provider="synthetic",
                        operation="fixture",
                        effect_state="UNKNOWN",
                        observed_at=datetime.now(UTC),
                    )
                )
                await current.commit()

    if problem == "manifest":
        monkeypatch.setattr(SimulatedProductBuildAgent, "execute", tamper)
    else:
        monkeypatch.setattr(EventDispatcher, "dispatch", abort)
    if problem == "commit":
        monkeypatch.setattr(UnitOfWork, "commit", interrupt_commit)
    if problem == "reclaimed":
        monkeypatch.setattr(UnitOfWork, "rollback", reclaim_after_rollback)
    if problem == "unknown":
        monkeypatch.setattr(UnitOfWork, "rollback", record_unknown_after_rollback)
    assert await execute_build(session_factory, repository_root, tmp_path, job_id) is None
    assert injected
    assert commit_failed == (problem == "commit")
    assert reclaimed == (problem == "reclaimed")
    assert unknown_recorded == (problem == "unknown")
    async with session_factory() as independent:
        job = await independent.get(t.Job, job_id)
        run = (
            await independent.scalars(select(t.AgentRun).where(t.AgentRun.job_id == job_id))
        ).one()
        assert job is not None and (job.status, job.lease_owner, job.attempt) == (
            "RUNNING",
            WORKER,
            int(reclaimed),
        )
        if problem == "dispatch":
            assert run.status == "FAILURE" and run.completed_at is not None
        else:
            assert run.status == "RUNNING" and run.completed_at is None and run.error is None
        await assert_no_settlement(independent, job_id)


async def test_execution_failure_settles_run_and_job_without_successors(
    session_factory: async_sessionmaker[AsyncSession],
    repository_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, job_id = await ready_build(session_factory, repository_root)

    async def interrupted(agent: SimulatedProductBuildAgent, context: AgentContext) -> AgentResult:
        raise OSError("fixture unavailable")

    monkeypatch.setattr(SimulatedProductBuildAgent, "execute", interrupted)
    result = await execute_build(session_factory, repository_root, tmp_path, job_id)
    assert result is not None and result.status == "FAILURE"
    async with session_factory() as independent:
        job = await independent.get(t.Job, job_id)
        run = await independent.get(t.AgentRun, result.agent_run_id)
        assert job is not None and (job.status, job.lease_owner) == ("FAILED", None)
        assert run is not None and run.status == "FAILURE"
        await assert_no_settlement(independent, job_id)


@pytest.mark.parametrize("mode,enabled", [("draft", True), ("live", True), ("simulation", False)])
async def test_disabled_or_non_simulation_build_refuses_execution(
    session_factory: async_sessionmaker[AsyncSession],
    repository_root: Path,
    tmp_path: Path,
    mode: str,
    enabled: bool,
) -> None:
    _, job_id = await ready_build(session_factory, repository_root)
    async with session_factory() as session:
        job = await session.get(t.Job, job_id)
        assert job is not None
        job.allowed_mode = mode
        await session.commit()
    root = tmp_path if enabled else None
    assert await execute_build(session_factory, repository_root, root, job_id) is None
    assert not tuple(tmp_path.iterdir())
    async with session_factory() as independent:
        assert (
            await independent.scalar(select(t.AgentRun).where(t.AgentRun.job_id == job_id)) is None
        )
        job = await independent.get(t.Job, job_id)
        assert job is not None and (job.status, job.lease_owner) == ("BLOCKED", None)
        await assert_no_settlement(independent, job_id)
