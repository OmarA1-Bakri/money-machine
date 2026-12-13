"""Prove the released A08 variant completion creates one exact publication handoff."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import event as sa_event
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from money_machine.agents.base import AgentContext
from money_machine.agents.implementations import simulated_variant_builder
from money_machine.agents.implementations.simulated_variant_agent import SimulatedVariantBuildAgent
from money_machine.application.variant_build_settlement import stage_variant_build_settlement
from money_machine.domain.enums import AgentRunStatus, JobStatus
from money_machine.domain.events import EventName
from money_machine.domain.models.jobs import AgentResult
from money_machine.orchestration import successor_factory as successor_module
from money_machine.orchestration.event_dispatcher import EventDispatcher
from money_machine.orchestration.leases import claim_ready_job, release_lease
from money_machine.orchestration.scheduler import promote_due_jobs
from money_machine.orchestration.successor_factory import SuccessorFactory
from money_machine.orchestration.variant_successor import (
    VariantSuccessorError,
    completion_payload,
    variant_publish_input,
    variant_publish_key,
    variants_completed_key,
)
from money_machine.persistence import tables as t
from money_machine.persistence.unit_of_work import UnitOfWork
from tests.integration.test_simulated_build_worker import LEASE
from tests.integration.test_simulated_qa_worker import claimed_qa as claimed_qa
from tests.integration.test_simulated_variant_agent import verified_claim as verified_claim
from tests.integration.test_variant_agent_runtime import (
    VerifiedClaim,
    _fence,  # pyright: ignore[reportPrivateUsage]
)
from tests.integration.test_variant_build_input import claimed_variant as claimed_variant

if TYPE_CHECKING:
    from money_machine.config.settings import WorkflowJobDefinition
    from money_machine.domain.models.product_spec import ProductSpec


@dataclass(frozen=True, slots=True)
class ReleasedVariant:
    """The committed A08 run and release time a publication dispatch must prove."""

    job_id: UUID
    workflow_id: UUID
    product_id: UUID
    spec: ProductSpec
    agent_run_id: UUID
    build_result_id: UUID
    artifact_id: UUID
    artifact_path: Path
    released_at: datetime
    payload: dict[str, object]
    evidence_root: Path


@pytest.fixture
async def released_variant(
    verified_claim: VerifiedClaim,
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> ReleasedVariant:
    source, context, runner = verified_claim
    job = context.job
    worker = context.lease_owner
    assert worker is not None
    agent = SimulatedVariantBuildAgent(
        verified=source, evidence_root=tmp_path, allowed_mode="simulation"
    )
    execute = agent.execute

    async def observe_completion(candidate: AgentContext) -> AgentResult:
        monkeypatch.setattr(
            simulated_variant_builder,
            "_observed_now",
            lambda: candidate.run_at + timedelta(microseconds=1),
        )
        return await execute(candidate)

    monkeypatch.setattr(agent, "execute", observe_completion)
    async with session_factory.begin() as session:
        result, receipt = await runner.execute(
            session,
            job=job,
            agent=agent,
            production=False,
            run_at=context.run_at,
            lease_owner=worker,
            simulation_terminal_fence=_fence(
                session=session,
                verified=source,
                job=job,
                worker=worker,
                evidence_root=tmp_path,
            ),
        )
        assert result.status is receipt.status is AgentRunStatus.SUCCESS, result.error
        build = await stage_variant_build_settlement(
            session,
            job_id=job.job_id,
            worker_id=worker,
            attempt=job.attempt,
            verified=source,
            result=result,
            receipt=receipt,
            evidence_root=tmp_path,
        )
        released_at = receipt.completed_at + timedelta(microseconds=1)
        await release_lease(
            session,
            job_id=job.job_id,
            worker_id=worker,
            now=released_at,
            final_status=JobStatus.SUCCEEDED,
        )
    (artifact,) = build.artifacts
    return ReleasedVariant(
        job_id=job.job_id,
        workflow_id=source.workflow_id,
        product_id=source.product_id,
        spec=source.spec,
        agent_run_id=receipt.run_id,
        build_result_id=build.result_id,
        artifact_id=artifact.artifact_id,
        artifact_path=Path(artifact.storage_reference),
        released_at=released_at,
        payload=completion_payload(
            agent_run_id=receipt.run_id,
            build_result_id=build.result_id,
            artifact_id=artifact.artifact_id,
        ),
        evidence_root=tmp_path,
    )


def _dispatch_kwargs(released: ReleasedVariant) -> dict[str, Any]:
    return {
        "event_name": EventName.VARIANTS_COMPLETED,
        "aggregate_type": "Job",
        "aggregate_id": released.job_id,
        "workflow_id": released.workflow_id,
        "job_id": released.job_id,
        "payload": released.payload,
        "occurred_at": released.released_at,
        "evidence_root": released.evidence_root,
    }


async def _dispatch(session: AsyncSession, released: ReleasedVariant) -> tuple[UUID, ...]:
    return await EventDispatcher(UnitOfWork(session)).dispatch(**_dispatch_kwargs(released))


def _successor_id(released: ReleasedVariant) -> UUID:
    return SuccessorFactory._derive_successor_job_id(  # pyright: ignore[reportPrivateUsage]
        workflow_id=released.workflow_id,
        parent_job_id=released.job_id,
        job_type="VariantPublishJob",
    )


def _expected_input(released: ReleasedVariant) -> dict[str, object]:
    return variant_publish_input(
        spec=released.spec, parent_job_id=released.job_id, payload=released.payload
    )


async def _publication(
    session: AsyncSession, released: ReleasedVariant
) -> tuple[t.Job, t.Event, t.JobDependency]:
    job = await session.get_one(t.Job, _successor_id(released))
    event = (
        await session.scalars(
            select(t.Event).where(t.Event.event_name == EventName.VARIANTS_COMPLETED)
        )
    ).one()
    dependency = (
        await session.scalars(select(t.JobDependency).where(t.JobDependency.job_id == job.id))
    ).one()
    return job, event, dependency


async def _assert_no_publication(
    session_factory: async_sessionmaker[AsyncSession], released: ReleasedVariant
) -> None:
    async with session_factory() as session:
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
            await session.scalar(
                select(t.JobDependency.id)
                .join(t.Job, t.Job.id == t.JobDependency.job_id)
                .where(
                    t.JobDependency.depends_on_job_id == released.job_id,
                    t.Job.job_type == "VariantPublishJob",
                )
            )
            is None
        )


def _publish_job(
    released: ReleasedVariant,
    *,
    job_id: UUID | None = None,
    idempotency_key: str | None = None,
    job_input: dict[str, object] | None = None,
) -> t.Job:
    return t.Job(
        id=job_id or uuid4(),
        workflow_id=released.workflow_id,
        job_type="VariantPublishJob",
        object_type="products",
        object_id=released.product_id,
        owner_agent_id="A08",
        status=JobStatus.PENDING.value,
        input=job_input or {},
        success_contract={"output_model": "AgentResult"},
        scheduled_at=released.released_at,
        attempt=0,
        max_attempts=3,
        idempotency_key=idempotency_key or f"alias:{uuid4()}",
        side_effect_class="EXTERNAL_WRITE",
        retry_class="RECONCILE_FIRST",
        allowed_mode="simulation",
    )


def _event(
    released: ReleasedVariant,
    *,
    dedupe_key: str | None = None,
    aggregate_id: UUID | None = None,
    agent_run_id: UUID | None = None,
) -> t.Event:
    return t.Event(
        event_name=EventName.VARIANTS_COMPLETED.value,
        aggregate_type="Job",
        aggregate_id=aggregate_id or released.job_id,
        workflow_id=released.workflow_id,
        job_id=released.job_id,
        agent_run_id=agent_run_id or released.agent_run_id,
        payload=released.payload,
        dedupe_key=dedupe_key
        or variants_completed_key(job_id=released.job_id, workflow_id=released.workflow_id),
        occurred_at=released.released_at,
    )


async def test_stages_one_exact_product_bound_pending_publication(
    released_variant: ReleasedVariant,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    released = released_variant
    evidence = {
        path: path.read_bytes()
        for path in sorted(released.evidence_root.rglob("*"))
        if path.is_file()
    }
    async with session_factory() as session:
        before_events = set((await session.scalars(select(t.Event.id))).all())
        workflow = await session.get_one(t.WorkflowRun, released.workflow_id)
        workflow_state = (workflow.product_state, workflow.version)

    async with session_factory() as session:
        assert await _dispatch(session, released) == (_successor_id(released),)
        await session.commit()

    async with session_factory() as session:
        job, event, dependency = await _publication(session, released)
        assert job.workflow_id == released.workflow_id
        assert job.job_type == "VariantPublishJob" and job.object_type == "products"
        assert job.object_id == released.product_id
        assert (job.owner_agent_id, job.allowed_mode) == ("A08", "simulation")
        assert (job.status, job.attempt) == (JobStatus.PENDING, 0)
        assert job.lease_owner is job.lease_expires_at is job.heartbeat_at is None
        assert job.side_effect_class == "EXTERNAL_WRITE"
        assert job.retry_class == "RECONCILE_FIRST"
        assert job.success_contract == {"output_model": "AgentResult"}
        assert job.idempotency_key == variant_publish_key(
            workflow_id=released.workflow_id, parent_job_id=released.job_id
        )
        assert job.scheduled_at == released.released_at
        assert job.input == _expected_input(released)
        assert type(job.input["spec_version"]) is int
        assert event.event_name == EventName.VARIANTS_COMPLETED
        assert event.aggregate_type == "Job"
        assert event.aggregate_id == event.job_id == released.job_id
        assert event.workflow_id == released.workflow_id
        assert event.agent_run_id == released.agent_run_id
        assert event.dedupe_key == variants_completed_key(
            job_id=released.job_id, workflow_id=released.workflow_id
        )
        assert event.occurred_at == released.released_at
        assert event.payload == released.payload
        assert dependency.depends_on_job_id == released.job_id
        assert dependency.satisfied_at == released.released_at
        assert (
            await session.scalar(select(t.AgentRun.id).where(t.AgentRun.job_id == job.id)) is None
        )
        assert set((await session.scalars(select(t.Event.id))).all()) == before_events | {event.id}
        workflow = await session.get_one(t.WorkflowRun, released.workflow_id)
        assert (workflow.product_state, workflow.version) == workflow_state

    assert {
        path: path.read_bytes()
        for path in sorted(released.evidence_root.rglob("*"))
        if path.is_file()
    } == evidence


async def test_exact_replay_never_resets_a_promoted_publication(
    released_variant: ReleasedVariant,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    released = released_variant
    successor_id = _successor_id(released)
    async with session_factory() as session:
        assert await _dispatch(session, released) == (successor_id,)
        await session.commit()

    async with session_factory() as session:
        job, event, dependency = await _publication(session, released)
        event_id, dependency_id = event.id, dependency.id
        pending_updated_at = job.updated_at
        assert await _dispatch(session, released) == ()
        await session.commit()
    async with session_factory() as session:
        job = await session.get_one(t.Job, successor_id)
        assert job.status == JobStatus.PENDING and job.updated_at == pending_updated_at

    async with session_factory() as session:
        (promoted,) = [
            row
            for row in await promote_due_jobs(session, now=released.released_at)
            if row.id == successor_id
        ]
        assert promoted.status == JobStatus.READY
        claimed = await claim_ready_job(
            session,
            worker_id="variant-handoff",
            now=released.released_at,
            lease_duration=LEASE,
            eligibility=t.Job.id == successor_id,
        )
        assert claimed is not None and claimed.id == successor_id
        await session.commit()
    async with session_factory() as session:
        claimed_job = await session.get_one(t.Job, successor_id)
        assert (claimed_job.status, claimed_job.lease_owner) == (
            JobStatus.RUNNING,
            "variant-handoff",
        )
        claimed_at = claimed_job.updated_at

    async with session_factory() as session:
        assert await _dispatch(session, released) == ()
        await session.commit()
    async with session_factory() as session:
        job, event, dependency = await _publication(session, released)
        assert (job.status, job.lease_owner) == (JobStatus.RUNNING, "variant-handoff")
        assert job.updated_at == claimed_at
        assert (event.id, dependency.id) == (event_id, dependency_id)
        assert (
            len(
                (
                    await session.scalars(
                        select(t.Event).where(t.Event.event_name == EventName.VARIANTS_COMPLETED)
                    )
                ).all()
            )
            == 1
        )


async def test_rejects_invalid_time_payload_and_lineage_before_writes(
    released_variant: ReleasedVariant,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    released = released_variant
    base = _dispatch_kwargs(released)
    invalids: list[dict[str, Any]] = [
        {"evidence_root": None},
        {"occurred_at": None},
        {"aggregate_type": "products"},
        {"aggregate_id": uuid4()},
        {"workflow_id": None},
        {"payload": {**released.payload, "mode": "draft"}},
        {"payload": {**released.payload, "agent_run_id": str(uuid4())}},
        {"payload": {**released.payload, "agent_run_id": released.agent_run_id}},
        {"payload": {**released.payload, "artifact_id": released.artifact_id.hex}},
        {"payload": {**released.payload, "build_result_id": str(uuid4())}},
        {"payload": {**released.payload, "artifact_id": str(uuid4())}},
        {
            "payload": {
                key: value for key, value in released.payload.items() if key != "artifact_id"
            }
        },
        {"payload": {**released.payload, "product_id": str(released.product_id)}},
        {"occurred_at": released.released_at - timedelta(microseconds=1)},
        {"occurred_at": released.released_at + timedelta(microseconds=1)},
    ]
    for invalid in invalids:
        async with session_factory() as session:
            with pytest.raises(VariantSuccessorError):
                await EventDispatcher(UnitOfWork(session)).dispatch(**{**base, **invalid})
            await session.rollback()
        await _assert_no_publication(session_factory, released)

    mutations: list[dict[str, object]] = [
        {
            "status": JobStatus.RUNNING.value,
            "lease_owner": "variant-handoff",
            "lease_expires_at": released.released_at + timedelta(minutes=1),
        },
        {"status": JobStatus.FAILED.value},
        {"updated_at": released.released_at + timedelta(microseconds=1)},
        {"allowed_mode": "draft"},
        {"object_id": uuid4()},
    ]
    for changes in mutations:
        async with session_factory() as session:
            parent = await session.get_one(t.Job, released.job_id)
            for field, value in changes.items():
                setattr(parent, field, value)
            await session.flush()
            with pytest.raises(VariantSuccessorError):
                await EventDispatcher(UnitOfWork(session)).dispatch(**base)
            await session.rollback()
        await _assert_no_publication(session_factory, released)


async def test_rejects_aliases_orphans_and_partial_graphs_before_mutation(
    released_variant: ReleasedVariant,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    released = released_variant
    base = _dispatch_kwargs(released)
    canonical_id = _successor_id(released)
    canonical_key = variants_completed_key(job_id=released.job_id, workflow_id=released.workflow_id)
    expected_input = _expected_input(released)

    async def reject(kind: str) -> None:
        async with session_factory() as session:
            match kind:
                case "json-alias":
                    session.add(
                        _publish_job(
                            released,
                            job_input={"parent_job_id": str(released.job_id)},
                        )
                    )
                case "key-alias":
                    session.add(
                        _publish_job(
                            released,
                            idempotency_key=variant_publish_key(
                                workflow_id=released.workflow_id,
                                parent_job_id=released.job_id,
                            ),
                        )
                    )
                case "dependency-only":
                    alias = _publish_job(released)
                    session.add(alias)
                    await session.flush()
                    session.add(
                        t.JobDependency(
                            job_id=alias.id,
                            depends_on_job_id=released.job_id,
                            satisfied_at=None,
                        )
                    )
                case "orphan-event":
                    session.add(_event(released))
                case "partial-job":
                    session.add(
                        _publish_job(
                            released,
                            job_id=canonical_id,
                            idempotency_key=variant_publish_key(
                                workflow_id=released.workflow_id,
                                parent_job_id=released.job_id,
                            ),
                            job_input=expected_input,
                        )
                    )
                case "partial-graph":
                    session.add(_event(released))
                    session.add(
                        _publish_job(
                            released,
                            job_id=canonical_id,
                            idempotency_key=variant_publish_key(
                                workflow_id=released.workflow_id,
                                parent_job_id=released.job_id,
                            ),
                            job_input=expected_input,
                        )
                    )
                case "job-with-dependency":
                    session.add(
                        _publish_job(
                            released,
                            job_id=canonical_id,
                            idempotency_key=variant_publish_key(
                                workflow_id=released.workflow_id,
                                parent_job_id=released.job_id,
                            ),
                            job_input=expected_input,
                        )
                    )
                    await session.flush()
                    session.add(
                        t.JobDependency(
                            job_id=canonical_id,
                            depends_on_job_id=released.job_id,
                            satisfied_at=released.released_at,
                        )
                    )
                case "duplicate-event":
                    session.add(_event(released))
                    session.add(_event(released, dedupe_key=f"{canonical_key}:alias"))
                    session.add(
                        _publish_job(
                            released,
                            job_id=canonical_id,
                            idempotency_key=variant_publish_key(
                                workflow_id=released.workflow_id,
                                parent_job_id=released.job_id,
                            ),
                            job_input=expected_input,
                        )
                    )
                    await session.flush()
                    session.add(
                        t.JobDependency(
                            job_id=canonical_id,
                            depends_on_job_id=released.job_id,
                            satisfied_at=released.released_at,
                        )
                    )
                case "conflicting-event":
                    session.add(_event(released, agent_run_id=uuid4()))
                    session.add(
                        _publish_job(
                            released,
                            job_id=canonical_id,
                            idempotency_key=variant_publish_key(
                                workflow_id=released.workflow_id,
                                parent_job_id=released.job_id,
                            ),
                            job_input=expected_input,
                        )
                    )
                    await session.flush()
                    session.add(
                        t.JobDependency(
                            job_id=canonical_id,
                            depends_on_job_id=released.job_id,
                            satisfied_at=released.released_at,
                        )
                    )
                case _:
                    raise AssertionError(kind)
            await session.flush()
            with pytest.raises(VariantSuccessorError):
                await EventDispatcher(UnitOfWork(session)).dispatch(**base)
            await session.rollback()
        await _assert_no_publication(session_factory, released)

    for kind in (
        "json-alias",
        "key-alias",
        "dependency-only",
        "orphan-event",
        "partial-job",
        "partial-graph",
        "job-with-dependency",
        "duplicate-event",
        "conflicting-event",
    ):
        await reject(kind)


async def test_tampered_manifest_fails_replay_without_mutating_the_graph(
    released_variant: ReleasedVariant,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    released = released_variant
    successor_id = _successor_id(released)
    async with session_factory() as session:
        assert await _dispatch(session, released) == (successor_id,)
        await session.commit()
    async with session_factory() as session:
        _, event, dependency = await _publication(session, released)
        graph = (event.id, dependency.id, event.payload)

    manifest = released.artifact_path.read_bytes()
    try:
        released.artifact_path.write_bytes(manifest + b" ")
        async with session_factory() as session:
            with pytest.raises(VariantSuccessorError):
                await _dispatch(session, released)
            await session.rollback()
    finally:
        released.artifact_path.write_bytes(manifest)

    async with session_factory() as session:
        job, event, dependency = await _publication(session, released)
        assert job.status == JobStatus.PENDING
        assert (event.id, dependency.id, event.payload) == graph
        assert (
            await session.scalar(
                select(t.JobDependency.id)
                .join(t.Job, t.Job.id == t.JobDependency.job_id)
                .where(t.Job.job_type == "VariantPublishJob")
            )
            == dependency.id
        )


async def test_concurrent_duplicates_create_one_exact_graph(
    released_variant: ReleasedVariant,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    released = released_variant
    base = _dispatch_kwargs(released)

    async def attempt() -> tuple[UUID, ...]:
        async with session_factory() as session, session.begin():
            return await EventDispatcher(UnitOfWork(session)).dispatch(**base)

    results = await asyncio.gather(attempt(), attempt())
    successor_id = _successor_id(released)
    assert sorted(len(result) for result in results) == [0, 1]
    assert (successor_id,) in results

    async with session_factory() as session:
        job, event, dependency = await _publication(session, released)
        assert job.status == JobStatus.PENDING
        assert event.payload == released.payload
        assert dependency.satisfied_at == released.released_at
        assert (
            len(
                (
                    await session.scalars(
                        select(t.Event).where(t.Event.event_name == EventName.VARIANTS_COMPLETED)
                    )
                ).all()
            )
            == 1
        )


async def test_failed_dependency_write_rolls_back_event_and_successor(
    released_variant: ReleasedVariant,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    released = released_variant
    base = _dispatch_kwargs(released)
    async with session_factory() as session:

        def fail_on_dependency(*args: Any) -> None:
            current = args[0]
            if any(isinstance(row, t.JobDependency) for row in current.new):
                raise RuntimeError("injected publication dependency failure")

        sync_session = session.sync_session
        sa_event.listen(sync_session, "before_flush", fail_on_dependency)
        try:
            with pytest.raises(RuntimeError, match="injected publication dependency failure"):
                await EventDispatcher(UnitOfWork(session)).dispatch(**base)
        finally:
            sa_event.remove(sync_session, "before_flush", fail_on_dependency)
        await session.rollback()

    await _assert_no_publication(session_factory, released)
    async with session_factory() as session:
        parent = await session.get_one(t.Job, released.job_id)
        assert parent.status == JobStatus.SUCCEEDED
        assert parent.lease_owner is parent.lease_expires_at is None


async def test_configured_map_and_authority_are_required(
    released_variant: ReleasedVariant,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    released = released_variant
    base = _dispatch_kwargs(released)
    real_map = successor_module.load_event_successor_map()
    with monkeypatch.context() as patch:
        patch.setattr(
            successor_module,
            "load_event_successor_map",
            lambda: {**real_map, "VARIANTS_COMPLETED": ["ScreenshotJob"]},
        )
        async with session_factory() as session:
            with pytest.raises(VariantSuccessorError, match="configuration"):
                await EventDispatcher(UnitOfWork(session)).dispatch(**base)
            await session.rollback()
        await _assert_no_publication(session_factory, released)

    real_definition = successor_module._job_definition  # pyright: ignore[reportPrivateUsage]

    def altered_definition(job_type: str) -> WorkflowJobDefinition:
        definition = real_definition(job_type)
        if job_type == "VariantPublishJob":
            return definition.model_copy(update={"owner_agent_id": "A13"})
        return definition

    with monkeypatch.context() as patch:
        patch.setattr(successor_module, "_job_definition", altered_definition)
        async with session_factory() as session:
            with pytest.raises(VariantSuccessorError, match="configuration"):
                await EventDispatcher(UnitOfWork(session)).dispatch(**base)
            await session.rollback()
        await _assert_no_publication(session_factory, released)


async def test_evidence_free_factory_and_dispatcher_cannot_prepare_publication(
    tmp_path: Path,
) -> None:
    mock_uow = MagicMock()
    factory = SuccessorFactory(mock_uow)
    with pytest.raises(VariantSuccessorError, match="requires validated event dispatch"):
        await factory.create_successors(
            event_name=EventName.VARIANTS_COMPLETED,
            workflow_id=UUID(int=1),
            parent_job_id=UUID(int=2),
        )
    mock_uow.session.add.assert_not_called()

    with pytest.raises(VariantSuccessorError, match="requires validated event dispatch"):
        await factory._create_successor_job(  # pyright: ignore[reportPrivateUsage]
            workflow_id=UUID(int=1),
            parent_job_id=UUID(int=2),
            aggregate_id=UUID(int=3),
            job_type="VariantPublishJob",
            occurred_at=datetime.now(UTC),
        )
    mock_uow.session.add.assert_not_called()

    dispatcher = EventDispatcher(mock_uow)
    with pytest.raises(VariantSuccessorError, match="evidence root"):
        await dispatcher.dispatch(
            event_name=EventName.VARIANTS_COMPLETED,
            aggregate_type="Job",
            aggregate_id=UUID(int=1),
            workflow_id=UUID(int=2),
            job_id=UUID(int=1),
            occurred_at=datetime.now(UTC),
        )
    mock_uow.events.append.assert_not_called()
    with pytest.raises(VariantSuccessorError, match="release timestamp"):
        await dispatcher.dispatch(
            event_name=EventName.VARIANTS_COMPLETED,
            aggregate_type="Job",
            aggregate_id=UUID(int=1),
            workflow_id=UUID(int=2),
            job_id=UUID(int=1),
            evidence_root=tmp_path,
        )
    mock_uow.events.append.assert_not_called()


async def _handoff_rows(session: AsyncSession) -> tuple[set[UUID], set[UUID], set[UUID]]:
    return (
        set(await session.scalars(select(t.Event.id))),
        set(await session.scalars(select(t.Job.id))),
        set(await session.scalars(select(t.JobDependency.id))),
    )


@pytest.mark.parametrize("alias", ["agent_run_id", "build_result_id", "artifact_id", "product"])
async def test_rejects_committed_legacy_variant_event(
    released_variant: ReleasedVariant,
    session_factory: async_sessionmaker[AsyncSession],
    alias: str,
) -> None:
    released = released_variant
    async with session_factory.begin() as session:
        legacy = _event(released, dedupe_key=f"legacy:{alias}", aggregate_id=uuid4())
        legacy.job_id = legacy.agent_run_id = None
        if alias == "product":
            legacy.aggregate_type = "products"
            legacy.aggregate_id = released.product_id
            legacy.dedupe_key = (
                f"VARIANTS_COMPLETED:{released.product_id}:{released.workflow_id}:null"
            )
            legacy.payload = {}
        else:
            legacy.payload = {alias: released.payload[alias]}
        session.add(legacy)

    async with session_factory.begin() as session:
        before = await _handoff_rows(session)
        with pytest.raises(VariantSuccessorError, match="conflicting or partial"):
            await _dispatch(session, released)

    async with session_factory() as session:
        assert await _handoff_rows(session) == before


@pytest.mark.parametrize("same_workflow", [True, False])
async def test_legacy_null_parent_publication_is_scoped_to_its_workflow(
    released_variant: ReleasedVariant,
    session_factory: async_sessionmaker[AsyncSession],
    same_workflow: bool,
) -> None:
    released = released_variant
    workflow_id = released.workflow_id if same_workflow else uuid4()
    async with session_factory.begin() as session:
        if not same_workflow:
            original = await session.get_one(t.WorkflowRun, released.workflow_id)
            session.add(
                t.WorkflowRun(
                    id=workflow_id,
                    shop_id=original.shop_id,
                    workflow_type=original.workflow_type,
                    workflow_version=original.workflow_version,
                )
            )
            await session.flush()
            session.add(
                t.Event(
                    event_name=EventName.VARIANTS_COMPLETED.value,
                    aggregate_type="products",
                    aggregate_id=uuid4(),
                    workflow_id=workflow_id,
                    payload={},
                    dedupe_key=f"unrelated:{workflow_id}",
                    occurred_at=released.released_at,
                )
            )
        legacy = _publish_job(
            released,
            job_id=SuccessorFactory._derive_successor_job_id(  # pyright: ignore[reportPrivateUsage]
                workflow_id=workflow_id, parent_job_id=None, job_type="VariantPublishJob"
            ),
            idempotency_key=f"VariantPublishJob:{workflow_id}:none",
            job_input={"parent_job_id": None},
        )
        legacy.workflow_id = workflow_id
        legacy.object_id = workflow_id
        session.add(legacy)

    async with session_factory.begin() as session:
        events, jobs, dependencies = await _handoff_rows(session)
        if same_workflow:
            with pytest.raises(VariantSuccessorError, match="conflicting or partial"):
                await _dispatch(session, released)
        else:
            assert await _dispatch(session, released) == (_successor_id(released),)

    async with session_factory() as session:
        after_events, after_jobs, after_dependencies = await _handoff_rows(session)
        if same_workflow:
            assert (after_events, after_jobs, after_dependencies) == (events, jobs, dependencies)
        else:
            assert after_jobs - jobs == {_successor_id(released)}
            assert len(after_events - events) == len(after_dependencies - dependencies) == 1
            assert (
                events <= after_events and jobs <= after_jobs and dependencies <= after_dependencies
            )


async def test_rejects_changed_publication_attempt_budget_after_promotion(
    released_variant: ReleasedVariant,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    released = released_variant
    async with session_factory.begin() as session:
        assert await _dispatch(session, released) == (_successor_id(released),)
    async with session_factory.begin() as session:
        await promote_due_jobs(session, now=released.released_at)
        job = await session.get_one(t.Job, _successor_id(released))
        assert job.status == JobStatus.READY
        assert await _dispatch(session, released) == ()
        job.max_attempts += 1

    async with session_factory.begin() as session:
        before = await _handoff_rows(session)
        job = await session.get_one(t.Job, _successor_id(released))
        assert (job.status, job.max_attempts) == (JobStatus.READY, 4)
        updated_at = job.updated_at
        with pytest.raises(VariantSuccessorError, match="conflicts with the stored"):
            await _dispatch(session, released)

    async with session_factory() as session:
        assert await _handoff_rows(session) == before
        job = await session.get_one(t.Job, _successor_id(released))
        assert (job.status, job.max_attempts, job.updated_at) == (JobStatus.READY, 4, updated_at)


@pytest.mark.parametrize("entry_point", ["dispatcher", "factory", "job helper"])
async def test_unverified_links_cannot_create_a_screenshot_job(
    released_variant: ReleasedVariant,
    session_factory: async_sessionmaker[AsyncSession],
    entry_point: Literal["dispatcher", "factory", "job helper"],
) -> None:
    released = released_variant
    publication_id = _successor_id(released)
    async with session_factory.begin() as session:
        assert await _dispatch(session, released) == (publication_id,)

    async with session_factory.begin() as session:
        publication = await session.get_one(t.Job, publication_id)
        assert publication.status == JobStatus.PENDING
        before = await _handoff_rows(session)
        uow = UnitOfWork(session)
        factory = SuccessorFactory(uow)
        with pytest.raises(VariantSuccessorError, match="verified publication links"):
            match entry_point:
                case "dispatcher":
                    await EventDispatcher(uow).dispatch(
                        event_name=EventName.VARIANT_LINKS_VERIFIED,
                        workflow_id=released.workflow_id,
                        job_id=publication_id,
                        aggregate_type="Job",
                        aggregate_id=publication_id,
                        payload={},
                        occurred_at=released.released_at,
                    )
                case "factory":
                    await factory.create_successors(
                        event_name=EventName.VARIANT_LINKS_VERIFIED,
                        workflow_id=released.workflow_id,
                        parent_job_id=publication_id,
                        payload={},
                        occurred_at=released.released_at,
                    )
                case "job helper":
                    await factory._create_successor_job(  # pyright: ignore[reportPrivateUsage]
                        workflow_id=released.workflow_id,
                        parent_job_id=publication_id,
                        aggregate_id=publication_id,
                        job_type="ScreenshotJob",
                        occurred_at=released.released_at,
                    )

    async with session_factory() as session:
        assert await _handoff_rows(session) == before
        publication = await session.get_one(t.Job, publication_id)
        assert publication.status == JobStatus.PENDING
