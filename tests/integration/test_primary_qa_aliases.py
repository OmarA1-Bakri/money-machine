"""Refuse a QA successor that reaches its parent only through a durable dependency."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from money_machine.application.build_settlement import BuildSettlementError
from money_machine.application.primary_qa_dispatch import PrimaryQADispatchError
from money_machine.domain.events import EventName
from money_machine.domain.models.products import BuildResult
from money_machine.orchestration.event_dispatcher import EventDispatcher
from money_machine.persistence import tables as t
from money_machine.persistence.unit_of_work import UnitOfWork
from tests.integration.test_primary_qa_dispatch import Settlement, assert_dispatch, dispatch
from tests.integration.test_primary_qa_dispatch import settled as settled
from tests.integration.test_simulated_build_worker import execute_build, ready_build


@dataclass(frozen=True)
class UnlinkedBuild:
    """A settled A07 build whose BUILD_COMPLETED event was withheld for this test."""

    job_id: UUID
    payload: dict[str, object]
    completed_at: datetime


@pytest.fixture
async def unlinked_build(
    session_factory: async_sessionmaker[AsyncSession],
    repository_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> UnlinkedBuild:
    """Settle a real simulated build without dispatching its canonical QA successor."""
    _, job_id = await ready_build(session_factory, repository_root)
    original = EventDispatcher.dispatch

    async def withhold_build_completion(
        dispatcher: EventDispatcher, **kwargs: object
    ) -> tuple[UUID, ...]:
        if kwargs.get("event_name") is EventName.BUILD_COMPLETED:
            return (uuid4(),)
        return await original(dispatcher, **kwargs)  # type: ignore[arg-type]

    with monkeypatch.context() as patch:
        patch.setattr(EventDispatcher, "dispatch", withhold_build_completion)
        result = await execute_build(session_factory, repository_root, tmp_path, job_id)
    assert result is not None and result.status == "SUCCESS"
    build = BuildResult.model_validate_json(json.dumps(result.output["build_result"]))
    (manifest,) = build.artifacts
    async with session_factory() as session:
        assert (
            await session.scalar(
                select(t.Event.id).where(t.Event.event_name == EventName.BUILD_COMPLETED)
            )
            is None
        )
        run = await session.get_one(t.AgentRun, manifest.producing_agent_run_id)
        assert run.completed_at is not None
        return UnlinkedBuild(
            job_id=job_id,
            payload={
                "mode": "simulation",
                "agent_run_id": str(run.id),
                "build_result_id": str(build.result_id),
                "artifact_id": str(manifest.artifact_id),
            },
            completed_at=run.completed_at,
        )


async def snapshot(session: AsyncSession) -> tuple[tuple[UUID, ...], ...]:
    """Every job, event and dependency identity currently persisted."""
    jobs = tuple((await session.scalars(select(t.Job.id).order_by(t.Job.id))).all())
    events = tuple((await session.scalars(select(t.Event.id).order_by(t.Event.id))).all())
    dependencies = tuple(
        (await session.scalars(select(t.JobDependency.id).order_by(t.JobDependency.id))).all()
    )
    return jobs, events, dependencies


async def add_dependency_alias(
    session: AsyncSession,
    *,
    parent: t.Job,
    job_type: str,
    owner_agent_id: str,
    side_effect_class: str,
    retry_class: str,
    output_model: str,
    satisfied_at: datetime | None,
) -> t.Job:
    """Add a random-identity successor that names its parent only in the dependency table."""
    alias = t.Job(
        id=uuid4(),
        workflow_id=parent.workflow_id,
        job_type=job_type,
        object_type="products",
        object_id=parent.object_id,
        owner_agent_id=owner_agent_id,
        status="PENDING",
        input={},
        success_contract={"output_model": output_model},
        scheduled_at=parent.scheduled_at,
        idempotency_key=f"dependency-only:{uuid4()}",
        side_effect_class=side_effect_class,
        retry_class=retry_class,
        allowed_mode="simulation",
    )
    session.add(alias)
    await session.flush()
    session.add(
        t.JobDependency(job_id=alias.id, depends_on_job_id=parent.id, satisfied_at=satisfied_at)
    )
    await session.flush()
    return alias


async def add_variant_alias(
    session: AsyncSession, parent: t.Job, *, satisfied_at: datetime | None
) -> t.Job:
    return await add_dependency_alias(
        session,
        parent=parent,
        job_type="VariantBuildJob",
        owner_agent_id="A08",
        side_effect_class="EXTERNAL_WRITE",
        retry_class="IDEMPOTENT",
        output_model="BuildResult",
        satisfied_at=satisfied_at,
    )


async def add_qa_alias(
    session: AsyncSession, parent: t.Job, *, satisfied_at: datetime | None
) -> t.Job:
    return await add_dependency_alias(
        session,
        parent=parent,
        job_type="ProductQAJob",
        owner_agent_id="A09",
        side_effect_class="EXTERNAL_READ",
        retry_class="SAFE",
        output_model="ProductQAResult",
        satisfied_at=satisfied_at,
    )


async def dispatch_build_completion(
    session: AsyncSession, build: UnlinkedBuild, *, occurred_at: datetime
) -> tuple[UUID, ...]:
    parent = await session.get_one(t.Job, build.job_id)
    return await EventDispatcher(UnitOfWork(session)).dispatch(
        event_name=EventName.BUILD_COMPLETED,
        aggregate_type="Job",
        aggregate_id=build.job_id,
        workflow_id=parent.workflow_id,
        job_id=build.job_id,
        payload=build.payload,
        occurred_at=occurred_at,
    )


@pytest.mark.parametrize("satisfied", [False, True], ids=["unsatisfied", "satisfied"])
@pytest.mark.parametrize("aliases", [1, 2], ids=["one-alias", "duplicate-aliases"])
async def test_dependency_only_variant_alias_is_refused_before_first_dispatch(
    session: AsyncSession, settled: Settlement, satisfied: bool, aliases: int
) -> None:
    parent = await session.get_one(t.Job, settled.job_id)
    for _ in range(aliases):
        await add_variant_alias(
            session, parent, satisfied_at=settled.settled_at if satisfied else None
        )
    before = await snapshot(session)

    with pytest.raises(PrimaryQADispatchError, match="dependent successor"):
        await dispatch(session, settled)

    assert await snapshot(session) == before
    assert (
        await session.scalar(
            select(t.Event.id).where(
                t.Event.event_name.in_((EventName.BUILD_QA_PASSED, EventName.BUILD_QA_FAILED))
            )
        )
        is None
    )


async def test_dependency_only_variant_alias_is_refused_on_replay(
    session: AsyncSession, settled: Settlement
) -> None:
    (variant_id,) = await dispatch(session, settled)
    assert await dispatch(session, settled) == ()
    parent = await session.get_one(t.Job, settled.job_id)
    alias = await add_variant_alias(session, parent, satisfied_at=settled.settled_at)
    before = await snapshot(session)

    with pytest.raises(PrimaryQADispatchError, match="replay"):
        await dispatch(session, settled)

    assert await snapshot(session) == before
    variants = (
        await session.scalars(select(t.Job).where(t.Job.job_type == "VariantBuildJob"))
    ).all()
    assert {job.id for job in variants} == {variant_id, alias.id}
    canonical = await session.get_one(t.Job, variant_id)
    assert canonical.idempotency_key == f"VariantBuildJob:{canonical.workflow_id}:{settled.job_id}"
    assert (
        await session.scalar(
            select(t.Event.id).where(t.Event.event_name == EventName.BUILD_QA_PASSED)
        )
        is not None
    )


async def test_legitimate_replay_keeps_one_exact_successor(
    session: AsyncSession, settled: Settlement
) -> None:
    (variant_id,) = await dispatch(session, settled)
    before = await snapshot(session)

    assert await dispatch(session, settled) == ()

    assert await snapshot(session) == before
    await assert_dispatch(session, settled, variant_id)


async def test_unrelated_dependency_does_not_block_the_canonical_successor(
    session: AsyncSession, settled: Settlement
) -> None:
    build = await session.get_one(t.Job, settled.build_job_id)
    unrelated = await add_variant_alias(session, build, satisfied_at=None)

    (variant_id,) = await dispatch(session, settled)

    assert variant_id != unrelated.id
    canonical = await session.get_one(t.Job, variant_id)
    assert canonical.status == "PENDING" and canonical.owner_agent_id == "A08"
    assert await session.get_one(t.Job, unrelated.id) is not None
    assert (
        await session.scalar(
            select(t.Event.id).where(t.Event.event_name == EventName.BUILD_QA_PASSED)
        )
        is not None
    )


async def test_dependency_only_qa_alias_is_refused_before_first_dispatch(
    session: AsyncSession, unlinked_build: UnlinkedBuild
) -> None:
    parent = await session.get_one(t.Job, unlinked_build.job_id)
    alias = await add_qa_alias(session, parent, satisfied_at=None)
    before = await snapshot(session)

    with pytest.raises(BuildSettlementError, match="dependent QA job"):
        await dispatch_build_completion(
            session, unlinked_build, occurred_at=unlinked_build.completed_at
        )

    assert await snapshot(session) == before
    assert await session.get_one(t.Job, alias.id) is not None


async def test_dependency_only_qa_alias_is_refused_on_replay(
    session: AsyncSession, settled: Settlement
) -> None:
    event = (
        await session.scalars(
            select(t.Event).where(
                t.Event.event_name == EventName.BUILD_COMPLETED,
                t.Event.job_id == settled.build_job_id,
            )
        )
    ).one()
    parent = await session.get_one(t.Job, settled.build_job_id)
    alias = await add_qa_alias(session, parent, satisfied_at=None)
    before = await snapshot(session)

    with pytest.raises(BuildSettlementError, match="replay conflicts"):
        await EventDispatcher(UnitOfWork(session)).dispatch(
            event_name=EventName.BUILD_COMPLETED,
            aggregate_type="Job",
            aggregate_id=settled.build_job_id,
            workflow_id=settled.spec.workflow_id,
            job_id=settled.build_job_id,
            payload=event.payload,
            occurred_at=event.occurred_at,
        )

    assert await snapshot(session) == before
    assert await session.get_one(t.Job, alias.id) is not None
    canonical = await session.get_one(t.Job, settled.job_id)
    assert canonical.status == "SUCCEEDED"


async def test_legitimate_build_completion_replay_is_accepted(
    session: AsyncSession, settled: Settlement
) -> None:
    event = (
        await session.scalars(
            select(t.Event).where(
                t.Event.event_name == EventName.BUILD_COMPLETED,
                t.Event.job_id == settled.build_job_id,
            )
        )
    ).one()
    before = await snapshot(session)

    assert (
        await EventDispatcher(UnitOfWork(session)).dispatch(
            event_name=EventName.BUILD_COMPLETED,
            aggregate_type="Job",
            aggregate_id=settled.build_job_id,
            workflow_id=settled.spec.workflow_id,
            job_id=settled.build_job_id,
            payload=event.payload,
            occurred_at=event.occurred_at,
        )
        == ()
    )

    assert await snapshot(session) == before


async def test_build_completion_accepts_the_producing_run_completion_boundary(
    session: AsyncSession, unlinked_build: UnlinkedBuild
) -> None:
    (qa_id,) = await dispatch_build_completion(
        session, unlinked_build, occurred_at=unlinked_build.completed_at
    )

    qa = await session.get_one(t.Job, qa_id)
    assert qa.job_type == "ProductQAJob" and qa.owner_agent_id == "A09"
    assert qa.input == {
        "parent_job_id": str(unlinked_build.job_id),
        **unlinked_build.payload,
    }
    dependency = (
        await session.scalars(select(t.JobDependency).where(t.JobDependency.job_id == qa_id))
    ).one()
    assert dependency.satisfied_at == unlinked_build.completed_at
    event = (
        await session.scalars(
            select(t.Event).where(t.Event.event_name == EventName.BUILD_COMPLETED)
        )
    ).one()
    assert event.occurred_at == unlinked_build.completed_at


async def test_build_completion_before_the_producing_run_finishes_is_refused(
    session: AsyncSession, unlinked_build: UnlinkedBuild
) -> None:
    before = await snapshot(session)

    with pytest.raises(BuildSettlementError, match="precedes its producing run"):
        await dispatch_build_completion(
            session,
            unlinked_build,
            occurred_at=unlinked_build.completed_at - timedelta(microseconds=1),
        )

    assert await snapshot(session) == before
    assert (
        await session.scalar(
            select(t.Event.id).where(t.Event.event_name == EventName.BUILD_COMPLETED)
        )
        is None
    )
