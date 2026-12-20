"""Run the opted-in leased A08 simulation worker against saved A07 and A09 evidence."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta, tzinfo
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from money_machine.agents.base import AgentContext
from money_machine.agents.implementations.simulated_variant_agent import SimulatedVariantBuildAgent
from money_machine.agents.runtime import AgentRunner
from money_machine.application.variant_build_input import VariantBuildInput
from money_machine.domain.enums import AgentRunStatus, JobStatus
from money_machine.domain.events import EventName
from money_machine.domain.models.jobs import AgentResult
from money_machine.domain.models.products import BuildResult
from money_machine.integrations.llm.fake_provider import FakeLLMProvider
from money_machine.orchestration import worker as worker_module
from money_machine.orchestration.event_dispatcher import EventDispatcher
from money_machine.orchestration.leases import claim_ready_job
from money_machine.orchestration.scheduler import promote_due_jobs
from money_machine.orchestration.worker import (
    _execute_job_with_runner,  # pyright: ignore[reportPrivateUsage]
    _worker_loop,  # pyright: ignore[reportPrivateUsage]
)
from money_machine.persistence import tables as t
from money_machine.persistence.unit_of_work import UnitOfWork
from tests.integration.test_simulated_build_worker import (
    LEASE,
    evidence_files,
    execute_build,
    ready_build,
)
from tests.integration.test_simulated_qa_worker import claimed_qa as claimed_qa
from tests.integration.test_simulated_qa_worker import run_qa
from tests.integration.test_simulated_variant_agent import verified_claim as verified_claim
from tests.integration.test_variant_agent_runtime import (
    _fence,  # pyright: ignore[reportPrivateUsage]
)
from tests.integration.test_variant_build_input import claimed_variant as claimed_variant

WORKER = "worker-1"
type VerifiedClaim = tuple[VariantBuildInput, AgentContext, AgentRunner]


class WorkerPassedOneJob(Exception):
    """Stop the real worker loop after its first committed job."""


async def promote_saved_variant(
    session_factory: async_sessionmaker[AsyncSession],
    repository_root: Path,
    evidence_root: Path,
    qa_job_id: UUID,
) -> UUID:
    """Finish the leased A09 job and promote its saved pending A08 successor."""
    result = await run_qa(session_factory, repository_root, qa_job_id, evidence_root)
    assert result is not None and result.status is AgentRunStatus.SUCCESS
    async with session_factory() as session:
        variant = (
            await session.scalars(select(t.Job).where(t.Job.job_type == "VariantBuildJob"))
        ).one()
        (promoted,) = await promote_due_jobs(session, now=datetime.now(UTC))
        assert promoted.id == variant.id and promoted.status == JobStatus.READY
        await session.commit()
        return variant.id


async def run_claimed_variant(
    session_factory: async_sessionmaker[AsyncSession],
    repository_root: Path,
    job_id: UUID,
    evidence_root: Path | None,
) -> AgentResult | None:
    """Execute the worker branch for the job's recorded owner and attempt."""
    runner = AgentRunner.from_repository_root(repository_root, provider=FakeLLMProvider())
    async with session_factory() as session:
        job = await session.get_one(t.Job, job_id)
        assert job.lease_owner is not None
        return await _execute_job_with_runner(
            runner,
            UnitOfWork(session),
            job,
            job.lease_owner,
            datetime.now(UTC),
            simulation_evidence_root=evidence_root,
        )


async def assert_no_variant_settlement(session: AsyncSession, job_id: UUID) -> None:
    """Neither the A08 run nor any downstream or external row exists."""
    assert await session.scalar(select(t.AgentRun.id).where(t.AgentRun.job_id == job_id)) is None
    assert (
        await session.scalar(select(t.NotionBuild.id).where(t.NotionBuild.job_id == job_id)) is None
    )
    assert (
        await session.scalar(select(t.Artifact.id).where(t.Artifact.producing_job_id == job_id))
        is None
    )
    assert await session.scalar(select(t.ProductVariant.id).limit(1)) is None
    assert await session.scalar(select(t.AssetLink.id).limit(1)) is None
    assert (
        await session.scalar(
            select(t.Event.id).where(t.Event.event_name == EventName.VARIANTS_COMPLETED)
        )
        is None
    )
    assert (
        await session.scalar(select(t.Job.id).where(t.Job.job_type == "VariantPublishJob")) is None
    )
    assert (
        await session.scalar(select(t.EffectAttempt.id).where(t.EffectAttempt.job_id == job_id))
        is None
    )
    assert await session.scalar(select(t.Receipt.id).where(t.Receipt.job_id == job_id)) is None


async def test_enabled_loop_runs_a08_and_queues_one_pending_publication(
    session_factory: async_sessionmaker[AsyncSession],
    migrated_url: str,
    repository_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    evidence_root = tmp_path / "simulated-builds"
    _, build_job_id = await ready_build(session_factory, repository_root)
    assert (
        await execute_build(session_factory, repository_root, evidence_root, build_job_id)
        is not None
    )
    primary_before = evidence_files(evidence_root / str(build_job_id))
    async with session_factory() as session:
        now = datetime.now(UTC)
        (ready,) = await promote_due_jobs(session, now=now)
        qa = await claim_ready_job(
            session, worker_id="simulated-qa-worker", now=now, lease_duration=LEASE
        )
        assert qa is not None and qa.id == ready.id and qa.job_type == "ProductQAJob"
        await session.commit()
        qa_job_id = qa.id
    variant_id = await promote_saved_variant(
        session_factory, repository_root, evidence_root, qa_job_id
    )

    monkeypatch.setenv("MONEY_MACHINE_DATABASE_URL", migrated_url)
    monkeypatch.setenv("MONEY_MACHINE_ENABLE_SIMULATED_BUILDS", "1")
    real = worker_module.load_runtime_settings()
    # Point the opt-in evidence root at this test's real A07/A09 evidence.
    monkeypatch.setattr(
        worker_module,
        "load_runtime_settings",
        lambda: SimpleNamespace(
            database=real.database,
            storage=SimpleNamespace(artifact_root=str(tmp_path)),
        ),
    )
    execute = worker_module._execute_job_with_runner  # pyright: ignore[reportPrivateUsage]
    executed: list[AgentResult] = []

    async def stop_after_one(*args: object, **kwargs: object) -> object:
        outcome = await execute(*args, **kwargs)  # type: ignore[arg-type]
        assert isinstance(outcome, AgentResult)
        executed.append(outcome)
        raise WorkerPassedOneJob

    async def unexpected_idle(_delay: float) -> None:
        pytest.fail("worker idled after claiming its only eligible simulation variant")

    monkeypatch.setattr(worker_module, "_execute_job_with_runner", stop_after_one)
    monkeypatch.setattr(worker_module, "asyncio", SimpleNamespace(sleep=unexpected_idle))
    with pytest.raises(WorkerPassedOneJob):
        await _worker_loop()
    assert len(executed) == 1 and executed[0].job_id == variant_id
    assert not executed[0].effects

    async with session_factory() as session:
        job = await session.get_one(t.Job, variant_id)
        assert (job.status, job.lease_owner) == (JobStatus.SUCCEEDED, None)
        assert job.lease_expires_at is None and job.heartbeat_at is None
        run = (
            await session.scalars(select(t.AgentRun).where(t.AgentRun.job_id == variant_id))
        ).one()
        assert (run.agent_id, run.status) == ("A08", AgentRunStatus.SUCCESS)
        assert run.lease_owner == WORKER and run.job_attempt == job.attempt
        assert run.model is None and run.execution_context is None
        assert executed[0].agent_run_id == run.id and executed[0].output == run.output
        build_result = BuildResult.model_validate_json(json.dumps(run.output["build_result"]))
        assert executed[0].artifacts == build_result.artifacts
        (artifact_reference,) = build_result.artifacts
        build = await session.get_one(t.NotionBuild, build_result.result_id)
        artifact = await session.get_one(t.Artifact, artifact_reference.artifact_id)
        assert (build.job_id, build.agent_run_id) == (variant_id, run.id)
        assert build.product_id == build_result.product_id == job.object_id
        assert build.spec_id == build_result.spec_id
        assert build.build_kind == "VARIANT"
        assert (artifact.producing_job_id, artifact.producing_agent_run_id) == (
            variant_id,
            run.id,
        )
        manifest = Path(artifact.storage_reference)
        assert manifest.parent == evidence_root / "a08-variants" / str(variant_id)
        assert artifact.sha256 == sha256(manifest.read_bytes()).hexdigest()
        document = json.loads(manifest.read_bytes())
        assert document["producing_job_id"] == str(variant_id)
        assert document["producing_agent_run_id"] == str(run.id)

        variants = (
            await session.scalars(
                select(t.ProductVariant).where(t.ProductVariant.product_id == job.object_id)
            )
        ).all()
        links = (
            await session.scalars(
                select(t.AssetLink).where(t.AssetLink.link_role == "simulation_variant_delivery")
            )
        ).all()
        assert sorted(row.variant_name for row in variants) == sorted(
            str(row["name"]) for row in document["variants"]
        )
        assert {row.id for row in variants} == {link.variant_id for link in links}
        assert all(not row.active for row in variants)
        assert all(link.asset_id is None for link in links)

        event = (
            await session.scalars(
                select(t.Event).where(t.Event.event_name == EventName.VARIANTS_COMPLETED)
            )
        ).one()
        assert (event.aggregate_type, event.aggregate_id, event.job_id) == (
            "Job",
            variant_id,
            variant_id,
        )
        assert event.workflow_id == job.workflow_id
        assert event.occurred_at == job.updated_at
        assert event.payload == {
            "mode": "simulation",
            "agent_run_id": str(run.id),
            "build_result_id": str(build.id),
            "artifact_id": str(artifact.id),
        }

        (publication,) = (
            await session.scalars(select(t.Job).where(t.Job.job_type == "VariantPublishJob"))
        ).all()
        assert publication.status == JobStatus.PENDING
        assert (publication.owner_agent_id, publication.allowed_mode) == ("A08", "simulation")
        assert (publication.object_type, publication.object_id) == ("products", job.object_id)
        assert publication.workflow_id == job.workflow_id
        assert publication.lease_owner is None and publication.lease_expires_at is None
        assert publication.heartbeat_at is None and publication.attempt == 0
        assert publication.input["mode"] == "simulation"
        assert UUID(str(publication.input["agent_run_id"])) == run.id
        assert UUID(str(publication.input["build_result_id"])) == build.id
        assert UUID(str(publication.input["artifact_id"])) == artifact.id
        assert UUID(str(publication.input["parent_job_id"])) == variant_id
        (dependency,) = (
            await session.scalars(
                select(t.JobDependency).where(t.JobDependency.job_id == publication.id)
            )
        ).all()
        assert dependency.depends_on_job_id == variant_id
        assert dependency.satisfied_at == event.occurred_at
        assert (
            await session.scalar(select(t.AgentRun.id).where(t.AgentRun.job_id == publication.id))
            is None
        )
        assert (
            await session.scalar(
                select(t.EffectAttempt.id).where(t.EffectAttempt.job_id == publication.id)
            )
            is None
        )

    assert evidence_files(evidence_root / str(build_job_id)) == primary_before
    assert sorted(
        path.name for path in (evidence_root / "a08-variants" / str(variant_id)).iterdir()
    ) == [
        "build-checkpoint.json",
        "fixture-notion.json",
        f"variant-manifest-{run.id}.json",
    ]


async def test_disabled_evidence_refuses_before_the_agent(
    session_factory: async_sessionmaker[AsyncSession],
    repository_root: Path,
    tmp_path: Path,
    claimed_variant: tuple[UUID, UUID, UUID],
) -> None:
    build_job_id, _, variant_id = claimed_variant
    primary_before = evidence_files(tmp_path / str(build_job_id))
    assert await run_claimed_variant(session_factory, repository_root, variant_id, None) is None
    async with session_factory() as session:
        job = await session.get_one(t.Job, variant_id)
        assert (job.status, job.lease_owner, job.attempt) == (JobStatus.BLOCKED, None, 0)
        await assert_no_variant_settlement(session, variant_id)
    assert evidence_files(tmp_path / str(build_job_id)) == primary_before
    assert not (tmp_path / "a08-variants").exists()


@pytest.mark.parametrize("problem", ["wrong-mode", "wrong-owner", "checkpoint", "snapshot"])
async def test_refuses_wrong_authority_or_damaged_source_before_the_agent(
    session_factory: async_sessionmaker[AsyncSession],
    repository_root: Path,
    tmp_path: Path,
    claimed_variant: tuple[UUID, UUID, UUID],
    problem: str,
) -> None:
    build_job_id, _, variant_id = claimed_variant
    damaged: Path | None = None
    damaged_bytes: bytes | None = None
    if problem in {"checkpoint", "snapshot"}:
        name = "build-checkpoint.json" if problem == "checkpoint" else "fixture-notion.json"
        damaged = tmp_path / str(build_job_id) / name
        damaged.write_bytes(damaged.read_bytes() + b" ")
        damaged_bytes = damaged.read_bytes()
    else:
        async with session_factory() as session:
            job = await session.get_one(t.Job, variant_id)
            if problem == "wrong-mode":
                job.allowed_mode = "draft"
            else:
                job.owner_agent_id = "A07"
            await session.commit()
    assert await run_claimed_variant(session_factory, repository_root, variant_id, tmp_path) is None
    async with session_factory() as session:
        job = await session.get_one(t.Job, variant_id)
        assert (job.status, job.lease_owner, job.attempt) == (JobStatus.BLOCKED, None, 0)
        await assert_no_variant_settlement(session, variant_id)
    if damaged is not None:
        assert damaged.read_bytes() == damaged_bytes
    assert not (tmp_path / "a08-variants").exists()


async def test_refuses_a_variant_that_already_has_an_attempt(
    session_factory: async_sessionmaker[AsyncSession],
    repository_root: Path,
    tmp_path: Path,
    verified_claim: VerifiedClaim,
) -> None:
    verified, context, runner = verified_claim
    job = context.job
    worker = context.lease_owner
    assert worker is not None
    agent = SimulatedVariantBuildAgent(
        verified=verified, evidence_root=tmp_path, allowed_mode="simulation"
    )
    async with session_factory() as session:
        result, receipt = await runner.execute(
            session,
            job=job,
            agent=agent,
            production=False,
            run_at=context.run_at,
            lease_owner=worker,
            simulation_terminal_fence=_fence(
                session=session,
                verified=verified,
                job=job,
                worker=worker,
                evidence_root=tmp_path,
            ),
        )
        assert result.status is receipt.status is AgentRunStatus.SUCCESS, result.error
        await session.commit()
        first_run = receipt.run_id

    assert await run_claimed_variant(session_factory, repository_root, job.job_id, tmp_path) is None
    async with session_factory() as session:
        saved = await session.get_one(t.Job, job.job_id)
        assert (saved.status, saved.lease_owner) == (JobStatus.BLOCKED, None)
        runs = (
            await session.scalars(select(t.AgentRun).where(t.AgentRun.job_id == job.job_id))
        ).all()
        assert [run.id for run in runs] == [first_run]
        assert (
            await session.scalar(
                select(t.Event.id).where(t.Event.event_name == EventName.VARIANTS_COMPLETED)
            )
            is None
        )
        assert (
            await session.scalar(select(t.Job.id).where(t.Job.job_type == "VariantPublishJob"))
            is None
        )
        assert (
            await session.scalar(select(t.NotionBuild.id).where(t.NotionBuild.job_id == job.job_id))
            is None
        )


async def test_terminal_fence_loss_rolls_back_the_whole_variant_transaction(
    session_factory: async_sessionmaker[AsyncSession],
    repository_root: Path,
    tmp_path: Path,
    verified_claim: VerifiedClaim,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _verified, context, _runner = verified_claim
    job = context.job
    worker = context.lease_owner
    assert worker is not None
    state = {"expired": False}
    original_execute = SimulatedVariantBuildAgent.execute
    real_datetime = datetime

    async def expire_after_work(
        agent: SimulatedVariantBuildAgent, exc_context: AgentContext
    ) -> AgentResult:
        result = await original_execute(agent, exc_context)
        state["expired"] = True
        return result

    class ExpiredClock(real_datetime):  # type: ignore[misc]
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:
            value = real_datetime.now(tz)
            return value + LEASE if state["expired"] else value

    monkeypatch.setattr(SimulatedVariantBuildAgent, "execute", expire_after_work)
    monkeypatch.setattr(worker_module, "datetime", ExpiredClock)
    assert await run_claimed_variant(session_factory, repository_root, job.job_id, tmp_path) is None
    async with session_factory() as session:
        saved = await session.get_one(t.Job, job.job_id)
        assert (saved.status, saved.lease_owner, saved.attempt) == (
            JobStatus.RUNNING,
            worker,
            job.attempt,
        )
        await assert_no_variant_settlement(session, job.job_id)
    directory = tmp_path / "a08-variants" / str(job.job_id)
    assert len(sorted(directory.glob("variant-manifest-*.json"))) == 1


@pytest.mark.parametrize("expires_during_stage", [False, True], ids=["active", "exact-expiry"])
async def test_release_observes_clock_after_variant_staging(
    session_factory: async_sessionmaker[AsyncSession],
    repository_root: Path,
    tmp_path: Path,
    claimed_variant: tuple[UUID, UUID, UUID],
    monkeypatch: pytest.MonkeyPatch,
    expires_during_stage: bool,
) -> None:
    _, _, variant_id = claimed_variant
    async with session_factory() as session:
        claimed = await session.get_one(t.Job, variant_id)
        owner, attempt = claimed.lease_owner, claimed.attempt
        expires_at = claimed.lease_expires_at
        assert owner is not None and expires_at is not None

    after = expires_at if expires_during_stage else expires_at - timedelta(microseconds=1)
    observed_at: datetime | None = None
    original_stage = worker_module.stage_variant_build_settlement
    original_dispatch = EventDispatcher.dispatch
    dispatch_times: list[object] = []

    async def stage_then_advance(*args: object, **kwargs: object) -> BuildResult:
        nonlocal observed_at
        build = await original_stage(*args, **kwargs)  # type: ignore[arg-type]
        observed_at = after
        return build

    async def observe_dispatch(dispatcher: EventDispatcher, **kwargs: object) -> tuple[UUID, ...]:
        dispatch_times.append(kwargs["occurred_at"])
        return await original_dispatch(dispatcher, **kwargs)  # type: ignore[arg-type]

    def worker_now(tz: tzinfo | None) -> datetime:
        return observed_at or datetime.now(tz)

    monkeypatch.setattr(worker_module, "datetime", SimpleNamespace(now=worker_now))
    monkeypatch.setattr(worker_module, "stage_variant_build_settlement", stage_then_advance)
    monkeypatch.setattr(EventDispatcher, "dispatch", observe_dispatch)
    result = await run_claimed_variant(session_factory, repository_root, variant_id, tmp_path)
    assert observed_at == after

    async with session_factory() as session:
        job = await session.get_one(t.Job, variant_id)
        if expires_during_stage:
            assert result is None
            assert (job.status, job.lease_owner, job.attempt, job.lease_expires_at) == (
                JobStatus.RUNNING,
                owner,
                attempt,
                expires_at,
            )
            await assert_no_variant_settlement(session, variant_id)
            assert not dispatch_times
            return

        assert result is not None and result.status is AgentRunStatus.SUCCESS
        assert job.status == JobStatus.SUCCEEDED
        assert job.lease_owner is job.lease_expires_at is job.heartbeat_at is None
        event = (await session.scalars(select(t.Event).where(t.Event.job_id == variant_id))).one()
        publication = (
            await session.scalars(select(t.Job).where(t.Job.job_type == "VariantPublishJob"))
        ).one()
        dependency = (
            await session.scalars(
                select(t.JobDependency).where(t.JobDependency.job_id == publication.id)
            )
        ).one()
        assert job.updated_at == event.occurred_at == dependency.satisfied_at == after
        assert publication.scheduled_at == after
        assert publication.status == JobStatus.PENDING
        assert dispatch_times == [after]


async def test_expiry_after_dispatch_rolls_back_the_staged_publication(
    session_factory: async_sessionmaker[AsyncSession],
    repository_root: Path,
    tmp_path: Path,
    claimed_variant: tuple[UUID, UUID, UUID],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, variant_id = claimed_variant
    async with session_factory() as session:
        claimed = await session.get_one(t.Job, variant_id)
        owner = claimed.lease_owner
        assert owner is not None and claimed.lease_expires_at is not None
    original_dispatch = EventDispatcher.dispatch
    state = {"expired": False}
    real_datetime = datetime

    async def dispatch_then_expire(
        dispatcher: EventDispatcher, **kwargs: object
    ) -> tuple[UUID, ...]:
        successors = await original_dispatch(dispatcher, **kwargs)  # type: ignore[arg-type]
        assert len(successors) == 1
        state["expired"] = True
        return successors

    class ExpiredClock(real_datetime):  # type: ignore[misc]
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:
            value = real_datetime.now(tz)
            return value + LEASE if state["expired"] else value

    monkeypatch.setattr(EventDispatcher, "dispatch", dispatch_then_expire)
    monkeypatch.setattr(worker_module, "datetime", ExpiredClock)
    assert await run_claimed_variant(session_factory, repository_root, variant_id, tmp_path) is None
    assert state["expired"]
    async with session_factory() as session:
        saved = await session.get_one(t.Job, variant_id)
        assert (saved.status, saved.lease_owner, saved.attempt) == (
            JobStatus.RUNNING,
            owner,
            0,
        )
        await assert_no_variant_settlement(session, variant_id)


async def test_dispatch_rollback_replays_to_one_exact_publication(
    session_factory: async_sessionmaker[AsyncSession],
    repository_root: Path,
    tmp_path: Path,
    claimed_variant: tuple[UUID, UUID, UUID],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, variant_id = claimed_variant
    async with session_factory() as session:
        owner = (await session.get_one(t.Job, variant_id)).lease_owner
    assert owner is not None
    original_dispatch = EventDispatcher.dispatch
    staged: list[tuple[UUID, ...]] = []

    async def abort_after_staging(
        dispatcher: EventDispatcher, **kwargs: object
    ) -> tuple[UUID, ...]:
        successors = await original_dispatch(dispatcher, **kwargs)  # type: ignore[arg-type]
        staged.append(successors)
        raise RuntimeError("interrupted after the variant successor was staged")

    monkeypatch.setattr(EventDispatcher, "dispatch", abort_after_staging)
    assert await run_claimed_variant(session_factory, repository_root, variant_id, tmp_path) is None
    assert len(staged) == 1 and len(staged[0]) == 1
    async with session_factory() as session:
        job = await session.get_one(t.Job, variant_id)
        assert (job.status, job.lease_owner, job.attempt) == (JobStatus.RUNNING, owner, 0)
        await assert_no_variant_settlement(session, variant_id)

    monkeypatch.setattr(EventDispatcher, "dispatch", original_dispatch)
    result = await run_claimed_variant(session_factory, repository_root, variant_id, tmp_path)
    assert result is not None and result.status is AgentRunStatus.SUCCESS
    async with session_factory() as session:
        job = await session.get_one(t.Job, variant_id)
        assert (job.status, job.lease_owner) == (JobStatus.SUCCEEDED, None)
        run = (
            await session.scalars(select(t.AgentRun).where(t.AgentRun.job_id == variant_id))
        ).one()
        event = (
            await session.scalars(
                select(t.Event).where(t.Event.event_name == EventName.VARIANTS_COMPLETED)
            )
        ).one()
        (publication,) = (
            await session.scalars(select(t.Job).where(t.Job.job_type == "VariantPublishJob"))
        ).all()
        assert event.payload["agent_run_id"] == str(run.id)
        assert publication.status == JobStatus.PENDING
        assert publication.input["agent_run_id"] == str(run.id)
        assert (
            await session.scalar(select(t.NotionBuild.id).where(t.NotionBuild.job_id == variant_id))
            is not None
        )
        # Exact dispatch replay adds nothing and leaves the single pending successor.
        assert (
            await EventDispatcher(UnitOfWork(session)).dispatch(
                event_name=EventName.VARIANTS_COMPLETED,
                aggregate_type="Job",
                aggregate_id=variant_id,
                workflow_id=job.workflow_id,
                job_id=variant_id,
                payload=dict(event.payload),
                occurred_at=event.occurred_at,
                evidence_root=tmp_path,
            )
            == ()
        )
        assert (
            await session.scalars(select(t.Job.id).where(t.Job.job_type == "VariantPublishJob"))
        ).all() == [publication.id]
        run_id, event_id = run.id, event.id
        publication_id = publication.id

    # A released job cannot be replayed by the worker, even with its old owner name.
    runner = AgentRunner.from_repository_root(repository_root, provider=FakeLLMProvider())
    async with session_factory() as session:
        released = await session.get_one(t.Job, variant_id)
        assert released.lease_owner is None and released.status == JobStatus.SUCCEEDED
        assert (
            await _execute_job_with_runner(
                runner,
                UnitOfWork(session),
                released,
                owner,
                datetime.now(UTC),
                simulation_evidence_root=tmp_path,
            )
            is None
        )
    async with session_factory() as session:
        assert (
            await session.scalars(select(t.AgentRun.id).where(t.AgentRun.job_id == variant_id))
        ).all() == [run_id]
        assert (
            await session.scalars(select(t.Event.id).where(t.Event.job_id == variant_id))
        ).all() == [event_id]
        assert (
            await session.scalars(select(t.Job.id).where(t.Job.job_type == "VariantPublishJob"))
        ).all() == [publication_id]
