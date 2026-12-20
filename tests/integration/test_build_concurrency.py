"""Prove build completion and post-version dedupe refusal under PostgreSQL concurrency."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from money_machine.application.build_dispatch import (
    BuildDispatchError,
    build_input,
    dedupe_pass_key,
)
from money_machine.application.build_spec import product_spec_record
from money_machine.domain.events import EventName
from money_machine.domain.models.jobs import AgentResult
from money_machine.domain.models.product_spec import ProductSpec as SpecContract
from money_machine.domain.models.products import BuildResult
from money_machine.orchestration import successor_factory as successor_factory_module
from money_machine.orchestration import worker as worker_module
from money_machine.persistence import tables as t
from money_machine.persistence.unit_of_work import UnitOfWork
from tests.integration.factories import NOW
from tests.integration.test_build_dispatch import (
    assert_event_and_build_counts,
    dispatch,
    seed,
)
from tests.integration.test_simulated_build_worker import (
    completion,
    execute_build,
    ready_build,
)


async def _backend_pid(session: AsyncSession) -> int:
    pid = await session.scalar(text("SELECT pg_backend_pid()"))
    assert isinstance(pid, int)
    return pid


async def test_simultaneous_build_completion_replays_leave_one_event_qa_and_dependency(
    session_factory: async_sessionmaker[AsyncSession],
    repository_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two concurrent identical redeliveries serialize on the build job and create nothing."""
    candidate, job_id = await ready_build(session_factory, repository_root)
    result = await execute_build(
        session_factory,
        repository_root,
        tmp_path,
        job_id,
        run_at=datetime.now(UTC) - timedelta(seconds=1),
    )
    assert result is not None and result.status == "SUCCESS"
    async with session_factory() as readback:
        event = (
            await readback.scalars(
                select(t.Event).where(t.Event.event_name == EventName.BUILD_COMPLETED)
            )
        ).one()
        payload = dict(event.payload)
        event_id, occurred_at = event.id, event.occurred_at
        qa_id = await readback.scalar(select(t.Job.id).where(t.Job.job_type == "ProductQAJob"))
        assert qa_id is not None

    barrier = asyncio.Barrier(2)
    paused = asyncio.Event()
    release = asyncio.Event()
    paused_pid: int | None = None
    original_verify = successor_factory_module.verify_settled_primary_build

    async def paused_verify(
        session: AsyncSession,
        *,
        job: t.Job,
        payload: dict[str, object],
        event_occurred_at: datetime | None = None,
    ) -> BuildResult:
        nonlocal paused_pid
        build = await original_verify(
            session,
            job=job,
            payload=payload,
            event_occurred_at=event_occurred_at,
        )
        if paused_pid is None:
            paused_pid = await _backend_pid(session)
            paused.set()
            await release.wait()
        return build

    monkeypatch.setattr(successor_factory_module, "verify_settled_primary_build", paused_verify)

    async with session_factory() as first, session_factory() as second:
        first_pid = await _backend_pid(first)
        second_pid = await _backend_pid(second)
        assert first_pid != second_pid

        async def deliver(session: AsyncSession) -> tuple[UUID, ...]:
            try:
                await barrier.wait()
                delivered = await completion(session, candidate, job_id, payload)
                await session.commit()
                return delivered
            except BaseException:
                await session.rollback()
                raise

        first_task = asyncio.create_task(deliver(first))
        second_task = asyncio.create_task(deliver(second))
        results: list[tuple[UUID, ...]] = []
        try:
            await asyncio.wait_for(paused.wait(), timeout=10)
            assert paused_pid in {first_pid, second_pid}
            blocked_pid = second_pid if paused_pid == first_pid else first_pid
            async with session_factory() as observer:
                async with asyncio.timeout(10):
                    while True:
                        blockers = await observer.scalar(
                            text("SELECT pg_blocking_pids(:pid)").bindparams(pid=blocked_pid)
                        )
                        assert isinstance(blockers, list)
                        if paused_pid in blockers:
                            break
                        assert not first_task.done() and not second_task.done(), (
                            "both redeliveries finished before their contention was observed"
                        )
            release.set()
            results = await asyncio.gather(first_task, second_task)
        finally:
            release.set()
            for task in (first_task, second_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(first_task, second_task, return_exceptions=True)

    assert results == [(), ()]
    async with session_factory() as readback:
        events = (
            await readback.scalars(
                select(t.Event).where(t.Event.event_name == EventName.BUILD_COMPLETED)
            )
        ).all()
        assert [event.id for event in events] == [event_id]
        assert events[0].occurred_at == occurred_at
        assert events[0].payload == payload
        qa_jobs = (
            await readback.scalars(select(t.Job).where(t.Job.job_type == "ProductQAJob"))
        ).all()
        assert [job.id for job in qa_jobs] == [qa_id]
        assert qa_jobs[0].input == {"parent_job_id": str(job_id), **payload}
        dependencies = (
            await readback.scalars(select(t.JobDependency).where(t.JobDependency.job_id == qa_id))
        ).all()
        assert len(dependencies) == 1
        assert dependencies[0].depends_on_job_id == job_id
        assert dependencies[0].satisfied_at == occurred_at


async def test_spec_version_insert_waits_for_final_product_lock_then_commits_after_settlement(
    session_factory: async_sessionmaker[AsyncSession],
    repository_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The fence's Product lock precedes the freshness recheck and blocks version advance."""
    candidate, job_id = await ready_build(session_factory, repository_root)
    newer = candidate.spec.model_copy(
        update={"spec_id": uuid4(), "version": candidate.spec.version + 1}
    )
    staged = asyncio.Event()
    writer_ready = asyncio.Event()
    waiting = asyncio.Event()
    allow_commit = asyncio.Event()
    worker_pid: int | None = None
    writer_pid: int | None = None
    original_stage = worker_module.stage_primary_build

    async def paused_stage(
        session: AsyncSession,
        *,
        job: t.Job,
        result: AgentResult,
        spec: SpecContract,
        evidence_root: Path,
    ) -> dict[str, object]:
        nonlocal worker_pid
        worker_pid = await _backend_pid(session)
        staged.set()
        await waiting.wait()
        return await original_stage(
            session, job=job, result=result, spec=spec, evidence_root=evidence_root
        )

    monkeypatch.setattr(worker_module, "stage_primary_build", paused_stage)

    async def run_worker() -> AgentResult | None:
        return await execute_build(
            session_factory,
            repository_root,
            tmp_path,
            job_id,
            run_at=datetime.now(UTC) - timedelta(seconds=1),
        )

    async def write_version() -> None:
        nonlocal writer_pid
        async with session_factory() as writer:
            writer_pid = await _backend_pid(writer)
            writer_ready.set()
            writer.add(product_spec_record(newer))
            await writer.flush()
            await allow_commit.wait()
            await writer.commit()

    worker_task = asyncio.create_task(run_worker())
    writer_task: asyncio.Task[None] | None = None
    try:
        await asyncio.wait_for(staged.wait(), timeout=10)
        assert worker_pid is not None
        writer_task = asyncio.create_task(write_version())
        await asyncio.wait_for(writer_ready.wait(), timeout=10)
        assert writer_pid is not None
        async with session_factory() as observer:
            async with asyncio.timeout(10):
                while True:
                    blockers = await observer.scalar(
                        text("SELECT pg_blocking_pids(:pid)").bindparams(pid=writer_pid)
                    )
                    assert isinstance(blockers, list)
                    if worker_pid in blockers:
                        break
                    assert not writer_task.done()
            locked = await observer.scalar(
                text(
                    "SELECT count(*) FROM pg_locks WHERE pid = :pid "
                    "AND locktype = 'transactionid' AND mode = 'ExclusiveLock' AND granted"
                ).bindparams(pid=worker_pid)
            )
            blocked = await observer.scalar(
                text(
                    "SELECT count(*) FROM pg_locks WHERE pid = :pid "
                    "AND locktype = 'transactionid' AND mode = 'ShareLock' AND NOT granted"
                ).bindparams(pid=writer_pid)
            )
            assert locked == 1
            assert blocked == 1
            worker_relation = await observer.scalar(
                text(
                    "SELECT count(*) FROM pg_locks WHERE pid = :pid "
                    "AND relation = 'products'::regclass AND mode = 'RowShareLock' AND granted"
                ).bindparams(pid=worker_pid)
            )
            writer_relation = await observer.scalar(
                text(
                    "SELECT count(*) FROM pg_locks WHERE pid = :pid "
                    "AND relation = 'products'::regclass AND mode = 'RowShareLock' AND granted"
                ).bindparams(pid=writer_pid)
            )
            assert worker_relation == 1
            assert writer_relation == 1
            assert (
                await observer.scalar(select(t.Job.status).where(t.Job.id == job_id)) == "RUNNING"
            )
            assert (
                await observer.scalar(
                    select(func.count())
                    .select_from(t.NotionBuild)
                    .where(t.NotionBuild.job_id == job_id)
                )
                == 0
            )
        async with session_factory() as prober:
            try:
                async with asyncio.timeout(5):
                    with pytest.raises(DBAPIError) as refusal:
                        await prober.execute(
                            select(t.Product.id)
                            .where(t.Product.id == candidate.spec.product_id)
                            .with_for_update(nowait=True)
                        )
                assert getattr(refusal.value.orig, "sqlstate", None) == "55P03"
            finally:
                await prober.rollback()
        waiting.set()
        settled = await asyncio.wait_for(worker_task, timeout=20)
        assert settled is not None and settled.status == "SUCCESS"
        async with session_factory() as readback:
            job = await readback.get(t.Job, job_id)
            assert job is not None and (job.status, job.lease_owner) == ("SUCCEEDED", None)
            notion = (
                await readback.scalars(select(t.NotionBuild).where(t.NotionBuild.job_id == job_id))
            ).one()
            assert notion.spec_id == candidate.spec.spec_id
            assert job.input["spec_version"] == candidate.spec.version
            advanced = await readback.scalar(
                select(func.count())
                .select_from(t.ProductSpec)
                .where(
                    t.ProductSpec.product_id == candidate.spec.product_id,
                    t.ProductSpec.version == newer.version,
                )
            )
            assert advanced == 0
        allow_commit.set()
        await asyncio.wait_for(writer_task, timeout=10)
        async with session_factory() as readback:
            saved = (
                await readback.scalars(
                    select(t.ProductSpec).where(
                        t.ProductSpec.product_id == candidate.spec.product_id,
                        t.ProductSpec.version == newer.version,
                    )
                )
            ).one()
            assert saved.id == newer.spec_id
            latest = await readback.scalar(
                select(func.max(t.ProductSpec.version)).where(
                    t.ProductSpec.product_id == candidate.spec.product_id
                )
            )
            assert latest == newer.version
    finally:
        waiting.set()
        allow_commit.set()
        for task in (worker_task, writer_task):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(
            *(task for task in (worker_task, writer_task) if task is not None),
            return_exceptions=True,
        )


@pytest.mark.parametrize("existing_build", [True, False], ids=["with-build", "missing-successor"])
async def test_old_dedupe_pass_redelivery_after_version_advance_refuses_without_recovery(
    session_factory: async_sessionmaker[AsyncSession], existing_build: bool
) -> None:
    """A stale exact DEDUPE_PASSED delivery neither mutates rows nor recovers a build."""
    async with session_factory() as writer:
        candidate = await seed(writer)
        if existing_build:
            (build_id,) = await dispatch(writer, candidate)
            build_ids = (build_id,)
        else:
            await UnitOfWork(writer).events.append(
                event_name=EventName.DEDUPE_PASSED,
                aggregate_type="Job",
                aggregate_id=candidate.parent_id,
                workflow_id=candidate.spec.workflow_id,
                job_id=candidate.parent_id,
                payload=candidate.payload(),
                dedupe_key=dedupe_pass_key(candidate.spec.workflow_id, candidate.parent_id),
                occurred_at=NOW,
            )
            build_ids = ()
        await writer.commit()
    newer = candidate.spec.model_copy(
        update={"spec_id": uuid4(), "version": candidate.spec.version + 1}
    )
    async with session_factory() as advance:
        advance.add(product_spec_record(newer))
        await advance.commit()
    async with session_factory() as replay:
        with pytest.raises(BuildDispatchError, match="stale product spec"):
            await dispatch(replay, candidate)
        await replay.rollback()
    async with session_factory() as verify:
        await assert_event_and_build_counts(verify, events=1, builds=1 if existing_build else 0)
        event = (
            await verify.scalars(
                select(t.Event).where(t.Event.event_name == EventName.DEDUPE_PASSED)
            )
        ).one()
        assert event.payload == candidate.payload()
        specs = (
            await verify.scalars(
                select(t.ProductSpec)
                .where(t.ProductSpec.product_id == candidate.spec.product_id)
                .order_by(t.ProductSpec.version)
            )
        ).all()
        assert [(row.id, row.version) for row in specs] == [
            (candidate.spec.spec_id, candidate.spec.version),
            (newer.spec_id, newer.version),
        ]
        builds = (
            await verify.scalars(select(t.Job).where(t.Job.job_type == "ProductBuildJob"))
        ).all()
        assert [job.id for job in builds] == list(build_ids)
        if existing_build:
            assert builds[0].status == "PENDING"
            assert builds[0].input == build_input(
                candidate.spec,
                parent_job_id=candidate.parent_id,
                result_id=candidate.verdict_id,
            )
        dependencies = await verify.scalar(select(func.count()).select_from(t.JobDependency))
        assert dependencies == (2 if existing_build else 1)
