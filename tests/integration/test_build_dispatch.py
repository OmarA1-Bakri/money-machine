"""Exercise canonical dedupe dispatch with independent PostgreSQL transactions."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from money_machine.agents.base import AgentDefinition
from money_machine.agents.runtime import AgentRunner
from money_machine.application.build_dispatch import (
    BuildDispatchError,
    dedupe_pass_key,
    load_dispatched_build_spec,
)
from money_machine.application.build_spec import product_spec_record
from money_machine.domain.events import EventName
from money_machine.domain.models.jobs import AgentResult, JobEnvelope
from money_machine.domain.models.product_spec import ProductSpec
from money_machine.domain.services.dedupe import normalize_title
from money_machine.integrations.llm.fake_provider import FakeLLMProvider
from money_machine.orchestration import worker
from money_machine.orchestration.event_dispatcher import EventDispatcher
from money_machine.orchestration.leases import claim_ready_job
from money_machine.orchestration.scheduler import promote_due_jobs
from money_machine.orchestration.worker import (
    _execute_job_with_runner,  # pyright: ignore[reportPrivateUsage]
)
from money_machine.persistence import tables as t
from money_machine.persistence.seed import seed as seed_registry
from money_machine.persistence.unit_of_work import UnitOfWork
from tests.integration.factories import NOW, make_agent_run, make_job, make_shop, make_workflow
from tests.unit.agents.test_notion_product_builder_variants import planner_spec


@dataclass(frozen=True)
class Candidate:
    spec: ProductSpec
    parent_id: UUID
    verdict_id: UUID
    prerequisite_id: UUID

    def payload(self) -> dict[str, object]:
        return {
            "result_id": str(self.verdict_id),
            "spec_id": str(self.spec.spec_id),
            "outcome": "PASS",
            "rule_version": "1.0.0-D0013",
            "collisions": 0,
            "collision_reasons": [],
            "compared_specs": 0,
        }


async def seed(session: AsyncSession, problem: str = "") -> Candidate:
    shop = await make_shop(session)
    workflow = await make_workflow(session, shop)
    prerequisite = await make_job(
        session, workflow, status="FAILED" if problem == "failed_dependency" else "SUCCEEDED"
    )
    run = await make_agent_run(session, prerequisite)
    product = t.Product(
        id=uuid4(),
        shop_id=shop.id,
        workflow_id=workflow.id,
        producing_job_id=prerequisite.id,
        identity="Weekly Planner",
        base_category="planner",
        working_title="Home Dashboard Planner",
    )
    session.add(product)
    await session.flush()
    spec = planner_spec().model_copy(
        update={
            "product_id": product.id,
            "workflow_id": workflow.id,
            "producing_job_id": prerequisite.id,
            "producing_agent_run_id": run.id,
        }
    )
    row = product_spec_record(spec)
    if problem == "legacy_spec":
        row.build_spec = None
    session.add(row)
    if problem == "stale":
        session.add(
            product_spec_record(
                spec.model_copy(update={"version": spec.version + 1, "spec_id": uuid4()})
            )
        )
    await session.flush()
    parent = await make_job(
        session, workflow, status="PENDING" if problem in {"early", "unexecuted"} else "SUCCEEDED"
    )
    parent.job_type = "ResearchCollectionJob" if problem == "wrong_job" else "DedupeJob"
    parent.owner_agent_id = "A03" if problem == "wrong_agent" else "A06"
    parent.object_id = spec.spec_id
    parent.object_type = "product_specs"
    parent.input = {"spec_id": str(spec.spec_id)}
    parent.success_contract = {"output_model": "DedupeResult"}
    parent.side_effect_class = "NONE"
    parent.allowed_mode = "draft" if problem == "draft" else "simulation"
    session.add(
        t.JobDependency(
            job_id=parent.id,
            depends_on_job_id=prerequisite.id,
            satisfied_at=None if problem == "unsatisfied" else NOW,
        )
    )
    verdict_id = uuid4()
    if problem not in {"missing", "unexecuted"}:
        verdict_workflow = (
            await make_workflow(session, shop) if problem == "wrong_workflow" else workflow
        )
        session.add(
            t.DedupeResult(
                id=verdict_id,
                job_id=prerequisite.id if problem == "wrong_verdict_job" else parent.id,
                spec_id=spec.spec_id,
                workflow_id=verdict_workflow.id,
                outcome="TOO_CLOSE" if problem == "too_close" else "PASS",
                rule_version="1.0.0-D0013",
                normalized_title=normalize_title(spec.title),
                concept_fingerprint="0" * 64
                if problem == "wrong_fingerprint"
                else spec.concept_fingerprint,
                title_similarity_threshold=Decimal("0.700"),
                differentiation_evidence=[]
                if problem == "too_close"
                else ["Distinct buyer workflow"],
                completed_at=NOW,
            )
        )
    await session.commit()
    return Candidate(spec, parent.id, verdict_id, prerequisite.id)


async def dispatch(
    session: AsyncSession,
    candidate: Candidate,
    changes: Mapping[str, object] | None = None,
    *,
    extra: Mapping[str, object] | None = None,
    aggregate_id: UUID | None = None,
    workflow_id: UUID | None = None,
) -> tuple[UUID, ...]:
    return await EventDispatcher(UnitOfWork(session)).dispatch(
        event_name=EventName.DEDUPE_PASSED,
        aggregate_type="Job",
        aggregate_id=aggregate_id or candidate.parent_id,
        workflow_id=workflow_id or candidate.spec.workflow_id,
        job_id=candidate.parent_id,
        payload={**candidate.payload(), **(extra or {}), **(changes or {})},
        occurred_at=NOW + timedelta(seconds=10),
    )


async def assert_event_and_build_counts(session: AsyncSession, *, events: int, builds: int) -> None:
    assert (
        await session.scalar(
            select(func.count()).select_from(t.Event).where(t.Event.event_name == "DEDUPE_PASSED")
        )
        == events
    )
    assert (
        await session.scalar(
            select(func.count()).select_from(t.Job).where(t.Job.job_type == "ProductBuildJob")
        )
        == builds
    )


async def assert_counts(session: AsyncSession, count: int) -> None:
    await assert_event_and_build_counts(session, events=count, builds=count)


async def execute_dedupe(
    session_factory: async_sessionmaker[AsyncSession], runner: AgentRunner, candidate: Candidate
) -> AgentResult | None:
    worker_id = "dedupe-catalogue-worker"
    async with session_factory() as scheduler:
        (ready,) = await promote_due_jobs(scheduler, now=datetime.now(UTC))
        assert ready.id == candidate.parent_id
        await scheduler.commit()
    async with session_factory() as execution:
        now = datetime.now(UTC)
        job = await claim_ready_job(
            execution, worker_id=worker_id, now=now, lease_duration=timedelta(minutes=5)
        )
        assert job is not None and job.id == candidate.parent_id
        assert job.status == "RUNNING"
        return await _execute_job_with_runner(runner, UnitOfWork(execution), job, worker_id, now)


async def assert_dedupe_blocked(session: AsyncSession, candidate: Candidate) -> None:
    job = await session.get(t.Job, candidate.parent_id)
    assert job is not None
    assert (job.status, job.lease_owner, job.lease_expires_at) == ("BLOCKED", None, None)
    assert await session.scalar(select(t.AgentRun.id).where(t.AgentRun.job_id == job.id)) is None
    assert await session.scalar(select(t.DedupeResult.id)) is None
    assert await session.scalar(select(t.Event.id).where(t.Event.job_id == job.id)) is None
    await assert_counts(session, 0)


@pytest.mark.parametrize("active", [True, False], ids=["active", "inactive"])
async def test_dedupe_requires_a_spec_for_each_active_product(
    session_factory: async_sessionmaker[AsyncSession], repository_root: Path, active: bool
) -> None:
    async with session_factory() as setup:
        candidate = await seed(setup, "unexecuted")
        await seed_registry(setup, repository_root=repository_root)
        product = await setup.get(t.Product, candidate.spec.product_id)
        assert product is not None
        setup.add(
            t.Product(
                id=uuid4(),
                shop_id=product.shop_id,
                workflow_id=product.workflow_id,
                producing_job_id=candidate.prerequisite_id,
                identity="Budget Tracker",
                base_category="finance",
                working_title="Monthly Budget Tracker",
                active=active,
                deactivated_at=None if active else NOW,
            )
        )
        await setup.commit()

    runner = AgentRunner.from_repository_root(repository_root, provider=FakeLLMProvider())
    result = await execute_dedupe(session_factory, runner, candidate)
    async with session_factory() as readback:
        if active:
            await assert_dedupe_blocked(readback, candidate)
            assert result is None
        else:
            assert result is not None and result.status == "SUCCESS"
            verdict = (await readback.scalars(select(t.DedupeResult))).one()
            assert (verdict.job_id, verdict.spec_id, verdict.outcome) == (
                candidate.parent_id,
                candidate.spec.spec_id,
                "PASS",
            )
            assert result.output["compared_specs"] == 0
            await assert_counts(readback, 1)


@pytest.mark.parametrize("missing_grant", ["database.read", "configuration.read"])
async def test_dedupe_requires_both_read_grants_before_loading_inputs(
    session_factory: async_sessionmaker[AsyncSession],
    repository_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    missing_grant: str,
) -> None:
    async with session_factory() as setup:
        candidate = await seed(setup, "unexecuted")
        await seed_registry(setup, repository_root=repository_root)
        await setup.commit()

    runner = AgentRunner.from_repository_root(repository_root, provider=FakeLLMProvider())
    definition_for_job = runner.definition_for_job

    def without_grant(job: JobEnvelope) -> AgentDefinition:
        definition = definition_for_job(job)
        assert definition.agent_id == "A06" and missing_grant in definition.allowed_tools
        allowed_tools = tuple(tool for tool in definition.allowed_tools if tool != missing_grant)
        return replace(definition, allowed_tools=allowed_tools)

    loader = AsyncMock(wraps=worker.load_dedupe_inputs)
    monkeypatch.setattr(runner, "definition_for_job", without_grant)
    monkeypatch.setattr(worker, "load_dedupe_inputs", loader)

    assert await execute_dedupe(session_factory, runner, candidate) is None
    async with session_factory() as readback:
        await assert_dedupe_blocked(readback, candidate)
    loader.assert_not_called()


async def test_dispatch_pins_one_build_and_revalidates_at_execution(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as first:
        candidate = await seed(first)
        (job_id,) = await dispatch(first, candidate)
        async with session_factory() as independent:
            await assert_counts(independent, 0)
        await first.commit()

    async with session_factory() as readback:
        job = await readback.get(t.Job, job_id)
        assert job is not None
        assert (job.workflow_id, job.object_type, job.object_id) == (
            candidate.spec.workflow_id,
            "products",
            candidate.spec.product_id,
        )
        assert (job.owner_agent_id, job.status, job.allowed_mode) == (
            "A07",
            "PENDING",
            "simulation",
        )
        assert job.success_contract == {"output_model": "BuildResult"}
        assert job.input == {
            "mode": "simulation",
            "parent_job_id": str(candidate.parent_id),
            "workflow_id": str(candidate.spec.workflow_id),
            "product_id": str(candidate.spec.product_id),
            "dedupe_result_id": str(candidate.verdict_id),
            "spec_id": str(candidate.spec.spec_id),
            "spec_version": candidate.spec.version,
        }
        dependency = (
            await readback.scalars(select(t.JobDependency).where(t.JobDependency.job_id == job_id))
        ).one()
        assert (dependency.depends_on_job_id, dependency.satisfied_at) == (
            candidate.parent_id,
            NOW + timedelta(seconds=10),
        )
        assert await load_dispatched_build_spec(readback, job) == candidate.spec
        assert await dispatch(readback, candidate) == ()
        await readback.commit()
    async with session_factory() as fresh:
        await assert_counts(fresh, 1)


@pytest.mark.parametrize(
    "problem",
    [
        "missing",
        "too_close",
        "wrong_verdict_job",
        "wrong_fingerprint",
        "wrong_workflow",
        "wrong_job",
        "wrong_agent",
        "draft",
        "unsatisfied",
        "failed_dependency",
        "legacy_spec",
        "stale",
    ],
)
async def test_invalid_persisted_proof_writes_nothing(session: AsyncSession, problem: str) -> None:
    candidate = await seed(session, problem)
    with pytest.raises(ValueError):
        await dispatch(session, candidate)
    await session.commit()
    await assert_counts(session, 0)


async def test_early_event_does_not_consume_key_and_conflicting_replays_fail(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as first:
        candidate = await seed(first, "early")
        with pytest.raises(ValueError):
            await dispatch(first, candidate)
        await first.commit()
    async with session_factory() as second:
        await assert_counts(second, 0)
        parent = await second.get(t.Job, candidate.parent_id)
        assert parent is not None
        parent.status = "SUCCEEDED"
        await second.commit()
        for changes in (
            {"mode": "live"},
            {"allowed_mode": "draft"},
            {"result_id": str(uuid4())},
            {"spec_id": str(uuid4())},
            {"outcome": "TOO_CLOSE"},
            {"rule_version": "wrong"},
            {"spec_version": True},
            {"product_id": str(uuid4())},
            {"workflow_id": str(uuid4())},
            {"collisions": 1},
            {"collision_reasons": ["CONCEPT_FINGERPRINT"]},
            {"compared_specs": 1},
        ):
            with pytest.raises(ValueError):
                await dispatch(second, candidate, changes)
        with pytest.raises(ValueError):
            await dispatch(second, candidate, aggregate_id=candidate.spec.spec_id)
        with pytest.raises(ValueError):
            await dispatch(second, candidate, workflow_id=uuid4())
        assert len(await dispatch(second, candidate)) == 1
        await second.commit()
    async with session_factory() as third:
        with pytest.raises(ValueError):
            await dispatch(third, candidate, {"description": "conflicting extra metadata"})
        await third.commit()
        await assert_counts(third, 1)


@pytest.mark.parametrize("conflict", [False, True])
async def test_reordered_delivery_checks_persisted_event_before_recovery(
    session_factory: async_sessionmaker[AsyncSession], conflict: bool
) -> None:
    async with session_factory() as first:
        candidate = await seed(first)
        payload = candidate.payload()
        if conflict:
            payload["result_id"] = str(uuid4())
        await UnitOfWork(first).events.append(
            event_name=EventName.DEDUPE_PASSED,
            aggregate_type="Job",
            aggregate_id=candidate.parent_id,
            workflow_id=candidate.spec.workflow_id,
            job_id=candidate.parent_id,
            payload=payload,
            dedupe_key=f"DEDUPE_PASSED:{candidate.parent_id}:{candidate.spec.workflow_id}:{candidate.parent_id}",
            occurred_at=NOW,
        )
        await first.commit()
    async with session_factory() as replay:
        if conflict:
            with pytest.raises(ValueError):
                await dispatch(replay, candidate)
            assert not await replay.scalar(
                select(t.Job.id).where(t.Job.job_type == "ProductBuildJob")
            )
        else:
            assert len(await dispatch(replay, candidate)) == 1
            await assert_counts(replay, 1)
        await replay.commit()


@pytest.mark.parametrize(
    ("stored", "superseded", "reordered"),
    [
        ({"confidence": 1}, {"confidence": True}, {"confidence": 1}),
        ({"confidence": 1}, {"confidence": 1.0}, {"confidence": 1}),
        (
            {"evidence": {"score": 1, "checks": [{"weight": 1}]}},
            {"evidence": {"score": True, "checks": [{"weight": 1.0}]}},
            {"evidence": {"checks": [{"weight": 1}], "score": 1}},
        ),
        ({"reasons": [1, 2]}, {"reasons": [True, 2]}, {"reasons": [1, 2]}),
    ],
)
async def test_exact_replay_requires_same_json_types_but_not_key_order(
    session_factory: async_sessionmaker[AsyncSession],
    stored: dict[str, object],
    superseded: dict[str, object],
    reordered: dict[str, object],
) -> None:
    async with session_factory() as writer:
        candidate = await seed(writer)
        (job_id,) = await dispatch(writer, candidate, extra=stored)
        await writer.commit()
    async with session_factory() as replay:
        with pytest.raises(BuildDispatchError, match="replay conflicts"):
            await dispatch(replay, candidate, extra=superseded)
        await replay.rollback()
    async with session_factory() as untouched:
        await assert_counts(untouched, 1)
        assert (
            await untouched.scalar(
                select(func.count())
                .select_from(t.JobDependency)
                .where(t.JobDependency.job_id == job_id)
            )
            == 1
        )
    async with session_factory() as ordered:
        assert await dispatch(ordered, candidate, extra=reordered) == ()
        await ordered.commit()


@pytest.mark.parametrize("retyped", ["true", "1.0"])
async def test_retyped_stored_build_input_is_not_an_exact_replay(
    session_factory: async_sessionmaker[AsyncSession], retyped: str
) -> None:
    async with session_factory() as writer:
        candidate = await seed(writer)
        (job_id,) = await dispatch(writer, candidate)
        await writer.commit()
    async with session_factory() as edit:
        # Write the retyped JSON directly: the ORM skips a JSONB update whose
        # value is Python-equal, which is the very confusion under test.
        await edit.execute(
            text(
                "UPDATE jobs SET input = jsonb_set(input, '{spec_version}', CAST(:value AS jsonb)) "
                "WHERE id = :id"
            ).bindparams(value=retyped, id=job_id)
        )
        assert (
            await edit.scalar(
                text("SELECT input ->> 'spec_version' FROM jobs WHERE id = :id").bindparams(
                    id=job_id
                )
            )
            == retyped
        )
        await edit.commit()
    async with session_factory() as replay:
        with pytest.raises(BuildDispatchError, match="conflicts with an existing build job"):
            await dispatch(replay, candidate)
        await replay.rollback()
    async with session_factory() as worker:
        job = await worker.get(t.Job, job_id)
        assert job is not None
        with pytest.raises(BuildDispatchError, match="pinned simulation A07 job"):
            await load_dispatched_build_spec(worker, job)
    async with session_factory() as untouched:
        await assert_counts(untouched, 1)


@pytest.mark.parametrize(
    ("stored", "superseded"),
    [
        (
            {"evidence": {"score": 1, "checks": [1]}},
            {"evidence": {"score": True, "checks": [True]}},
        ),
        (
            {"evidence": {"score": True, "checks": [True]}},
            {"evidence": {"score": 1, "checks": [1]}},
        ),
    ],
)
async def test_superseded_event_payload_cannot_recover_a_missing_build(
    session_factory: async_sessionmaker[AsyncSession],
    stored: dict[str, object],
    superseded: dict[str, object],
) -> None:
    async with session_factory() as first:
        candidate = await seed(first)
        await UnitOfWork(first).events.append(
            event_name=EventName.DEDUPE_PASSED,
            aggregate_type="Job",
            aggregate_id=candidate.parent_id,
            workflow_id=candidate.spec.workflow_id,
            job_id=candidate.parent_id,
            payload={**candidate.payload(), **stored},
            dedupe_key=dedupe_pass_key(candidate.spec.workflow_id, candidate.parent_id),
            occurred_at=NOW,
        )
        await first.commit()
    async with session_factory() as conflict:
        with pytest.raises(BuildDispatchError, match="replay conflicts"):
            await dispatch(conflict, candidate, extra=superseded)
        await conflict.rollback()
    async with session_factory() as untouched:
        await assert_event_and_build_counts(untouched, events=1, builds=0)
        assert await untouched.scalar(select(func.count()).select_from(t.JobDependency)) == 1
    async with session_factory() as recovery:
        (job_id,) = await dispatch(recovery, candidate, extra=stored)
        await recovery.commit()
    async with session_factory() as readback:
        job = await readback.get(t.Job, job_id)
        assert job is not None
        assert job.scheduled_at == NOW
        dependency = (
            await readback.scalars(select(t.JobDependency).where(t.JobDependency.job_id == job_id))
        ).one()
        assert (dependency.depends_on_job_id, dependency.satisfied_at) == (
            candidate.parent_id,
            NOW,
        )
        await assert_counts(readback, 1)


async def test_concurrent_superseded_delivery_waits_then_refuses(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    stored = {"evidence": {"score": 1}}
    superseded = {"evidence": {"score": True}}
    async with session_factory() as writer, session_factory() as contender:
        candidate = await seed(writer)
        assert len(await dispatch(writer, candidate, extra=stored)) == 1
        pid = await contender.scalar(text("SELECT pg_backend_pid()"))
        assert pid is not None
        other = asyncio.create_task(dispatch(contender, candidate, extra=superseded))
        try:
            async with session_factory() as observer:
                async with asyncio.timeout(10):
                    while not await observer.scalar(
                        text("SELECT cardinality(pg_blocking_pids(:pid)) > 0").bindparams(pid=pid)
                    ):
                        assert not other.done(), (
                            "superseded delivery should wait for the first transaction"
                        )
            await writer.commit()
            with pytest.raises(BuildDispatchError, match="replay conflicts"):
                await asyncio.wait_for(other, timeout=10)
            await contender.rollback()
        finally:
            if not other.done():
                other.cancel()
                await asyncio.gather(other, return_exceptions=True)
    async with session_factory() as fresh:
        await assert_counts(fresh, 1)


async def test_simultaneous_deliveries_share_one_job(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as writer, session_factory() as contender:
        candidate = await seed(writer)
        assert len(await dispatch(writer, candidate)) == 1
        pid = await contender.scalar(text("SELECT pg_backend_pid()"))
        assert pid is not None
        other = asyncio.create_task(dispatch(contender, candidate))
        try:
            async with session_factory() as observer:
                async with asyncio.timeout(10):
                    while not await observer.scalar(
                        text("SELECT cardinality(pg_blocking_pids(:pid)) > 0").bindparams(pid=pid)
                    ):
                        assert not other.done(), (
                            "second delivery should wait for the first transaction"
                        )
            await writer.commit()
            assert await asyncio.wait_for(other, timeout=10) == ()
            await contender.commit()
        finally:
            if not other.done():
                other.cancel()
                await asyncio.gather(other, return_exceptions=True)
    async with session_factory() as fresh:
        await assert_counts(fresh, 1)


async def test_build_pin_tampering_is_rejected_on_execution(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as dispatch_session:
        candidate = await seed(dispatch_session)
        (job_id,) = await dispatch(dispatch_session, candidate)
        await dispatch_session.commit()
    async with session_factory() as edit:
        job = await edit.get(t.Job, job_id)
        assert job is not None
        job.input = {**job.input, "dedupe_result_id": str(uuid4())}
        await edit.commit()
    async with session_factory() as worker:
        job = await worker.get(t.Job, job_id)
        assert job is not None
        with pytest.raises(BuildDispatchError, match="pin disagrees"):
            await load_dispatched_build_spec(worker, job)


async def test_interrupted_successor_write_rolls_back_event_within_caller_transaction(
    session_factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    async with session_factory() as writer:
        candidate = await seed(writer)
        add = writer.add

        def interrupt(row: object) -> None:
            if isinstance(row, t.JobDependency):
                raise RuntimeError("interrupted after inserting event and build")
            add(row)

        with monkeypatch.context() as scoped:
            scoped.setattr(writer, "add", interrupt)
            with pytest.raises(RuntimeError, match="interrupted after inserting"):
                await dispatch(writer, candidate)
        await writer.commit()

    async with session_factory() as retry:
        await assert_counts(retry, 0)
        assert len(await dispatch(retry, candidate)) == 1
        await retry.commit()

    async with session_factory() as independent:
        await assert_counts(independent, 1)
