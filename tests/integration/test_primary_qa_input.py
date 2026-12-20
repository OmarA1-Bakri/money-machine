"""Verify a leased A09 job loads the exact evidence settled by the A07 worker."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from money_machine.agents.implementations.simulated_product_qa import evaluate_primary_product_qa
from money_machine.application import build_settlement
from money_machine.application.build_settlement import BuildSettlementError
from money_machine.application.build_spec import product_spec_record
from money_machine.application.primary_qa_input import load_primary_qa_input
from money_machine.domain.enums import BranchOutcome
from money_machine.domain.events import EventName
from money_machine.orchestration.leases import claim_ready_job
from money_machine.orchestration.scheduler import promote_due_jobs
from money_machine.persistence import tables as t
from tests.integration.test_simulated_build_worker import LEASE, execute_build, ready_build
from tests.integration.test_simulated_qa_worker import assert_no_qa_writes, run_qa


@pytest.fixture
async def qa_lease(
    session_factory: async_sessionmaker[AsyncSession], repository_root: Path, tmp_path: Path
) -> tuple[UUID, UUID]:
    _, build_id = await ready_build(session_factory, repository_root)
    assert await execute_build(session_factory, repository_root, tmp_path, build_id) is not None
    async with session_factory() as session:
        now = datetime.now(UTC)
        (ready,) = await promote_due_jobs(session, now=now)
        claimed = await claim_ready_job(
            session, worker_id="qa-input", now=now, lease_duration=LEASE
        )
        assert claimed is not None and claimed.id == ready.id
        assert claimed.job_type == "ProductQAJob"
        await session.commit()
        return build_id, claimed.id


async def set_build_completion_boundary(
    session: AsyncSession, build_job_id: UUID, qa_job_id: UUID, *, early: bool
) -> None:
    event = (
        await session.scalars(
            select(t.Event).where(
                t.Event.event_name == EventName.BUILD_COMPLETED, t.Event.job_id == build_job_id
            )
        )
    ).one()
    dependency = (
        await session.scalars(select(t.JobDependency).where(t.JobDependency.job_id == qa_job_id))
    ).one()
    assert event.agent_run_id is not None
    run = await session.get_one(t.AgentRun, event.agent_run_id)
    build = await session.get_one(t.NotionBuild, UUID(event.payload["build_result_id"]))
    assert build.completed_at is not None
    tick = timedelta(microseconds=1)
    run_finished_at = build.completed_at + 2 * tick
    # Inject a corrupt timestamp into the disposable database, then restore the guard.
    await session.execute(text("ALTER TABLE events DISABLE TRIGGER events_are_append_only"))
    run.completed_at = run_finished_at
    event.occurred_at = run_finished_at - tick if early else run_finished_at
    dependency.satisfied_at = event.occurred_at
    await session.flush()
    await session.execute(text("ALTER TABLE events ENABLE TRIGGER events_are_append_only"))


@pytest.mark.parametrize("early", [True, False], ids=["before-run-finish", "at-run-finish"])
async def test_qa_requires_build_event_at_or_after_producing_run_finish(
    qa_lease: tuple[UUID, UUID],
    session_factory: async_sessionmaker[AsyncSession],
    repository_root: Path,
    tmp_path: Path,
    early: bool,
) -> None:
    build_id, qa_id = qa_lease
    async with session_factory() as session:
        await set_build_completion_boundary(session, build_id, qa_id, early=early)
        await session.commit()
    result = await run_qa(session_factory, repository_root, qa_id, tmp_path, worker_id="qa-input")
    async with session_factory() as session:
        if early:
            assert result is None
            await assert_no_qa_writes(session, qa_id)
        else:
            assert result is not None and result.status == "SUCCESS"
            assert await session.scalar(select(t.QaResult.id).where(t.QaResult.job_id == qa_id))


async def test_evaluator_consumes_only_the_verified_bytes(
    qa_lease: tuple[UUID, UUID],
    session: AsyncSession,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    build_id, qa_id = qa_lease
    directory = tmp_path / str(build_id)
    snapshot_path = directory / "fixture-notion.json"
    checkpoint_path = directory / "build-checkpoint.json"
    originals = {path: path.read_bytes() for path in (snapshot_path, checkpoint_path)}
    read_local = build_settlement._read_local  # pyright: ignore[reportPrivateUsage]
    observed: list[Path] = []

    def replace_after_read(path: Path) -> bytes:
        data = read_local(path)
        if path in originals:
            observed.append(path)
            path.write_bytes(b"replaced after read")
        return data

    job = await session.get_one(t.Job, qa_id)
    with monkeypatch.context() as patch:
        patch.setattr(build_settlement, "_read_local", replace_after_read)
        loaded = await load_primary_qa_input(session, job=job, evidence_root=tmp_path)

    assert sorted(observed) == sorted(originals)
    assert loaded.snapshot == originals[snapshot_path]
    assert loaded.checkpoint == originals[checkpoint_path]
    with pytest.raises(FrozenInstanceError):
        loaded.snapshot = b"changed"  # pyright: ignore[reportAttributeAccessIssue]
    result = await evaluate_primary_product_qa(
        loaded.spec,
        loaded.build,
        loaded.snapshot,
        loaded.checkpoint,
        result_id=uuid4(),
        recorded_at=datetime.now(UTC),
    )
    assert result.outcome == BranchOutcome.PASS
    assert result.build_result_id == loaded.build.result_id
    assert result.checked_artifact_ids == (loaded.build.artifacts[0].artifact_id,)
    assert all(path.read_bytes() == b"replaced after read" for path in originals)
    with pytest.raises(BuildSettlementError, match="manifest identity or evidence"):
        await load_primary_qa_input(session, job=job, evidence_root=tmp_path)


@pytest.mark.parametrize(
    "member",
    [
        "fixture-notion.json",
        "build-checkpoint.json",
        "primary-manifest-*.json",
        "primary-run-times-*.json",
    ],
)
@pytest.mark.parametrize("remove", [True, False])
async def test_refuses_missing_or_modified_evidence(
    qa_lease: tuple[UUID, UUID], session: AsyncSession, tmp_path: Path, member: str, remove: bool
) -> None:
    build_id, qa_id = qa_lease
    (path,) = (tmp_path / str(build_id)).glob(member)
    if remove:
        path.unlink()
    else:
        path.write_bytes(path.read_bytes() + b" ")
    job = await session.get_one(t.Job, qa_id)
    with pytest.raises(BuildSettlementError, match=r"evidence|manifest|run observation"):
        await load_primary_qa_input(session, job=job, evidence_root=tmp_path)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ("fixture", "canonical simulation QA"),
        ("extra_input", "canonical simulation QA"),
        ("owner", "canonical simulation QA"),
        ("mode", "canonical simulation QA"),
        ("identity", "canonical QA job"),
        ("dependency", "satisfied build dependency"),
        ("duplicate_event", "one canonical BUILD_COMPLETED"),
        ("alternate_run", "BUILD_COMPLETED event disagrees"),
        ("artifact_row", "exact run-linked artifact"),
        ("tenant", "QA tenant"),
        ("stale_spec", "stale product spec"),
    ],
)
async def test_refuses_altered_lineage(
    qa_lease: tuple[UUID, UUID], session: AsyncSession, tmp_path: Path, change: str, message: str
) -> None:
    build_id, qa_id = qa_lease
    job = await session.get_one(t.Job, qa_id)
    if change == "fixture":
        job.input = {"parent_job_id": str(build_id), "mode": "fixture", "run_id": "fixture"}
    elif change == "extra_input":
        job.input = {**job.input, "redundant": True}
    elif change == "owner":
        job.owner_agent_id = "A07"
    elif change == "mode":
        job.allowed_mode = "draft"
    elif change == "identity":
        job.idempotency_key = "wrong-qa-key"
    elif change == "dependency":
        dependency = (
            await session.scalars(select(t.JobDependency).where(t.JobDependency.job_id == qa_id))
        ).one()
        dependency.satisfied_at = None
    elif change == "duplicate_event":
        event = (
            await session.scalars(
                select(t.Event).where(t.Event.event_name == EventName.BUILD_COMPLETED)
            )
        ).one()
        session.add(
            t.Event(
                event_name=event.event_name,
                aggregate_type=event.aggregate_type,
                aggregate_id=event.aggregate_id,
                workflow_id=event.workflow_id,
                job_id=event.job_id,
                agent_run_id=event.agent_run_id,
                payload=event.payload,
                dedupe_key="duplicate-build-completion",
                occurred_at=event.occurred_at,
            )
        )
    elif change == "alternate_run":
        job.input = {**job.input, "agent_run_id": str(uuid4())}
    elif change == "artifact_row":
        artifact = await session.get_one(t.Artifact, UUID(job.input["artifact_id"]))
        artifact.byte_size += 1
    elif change == "tenant":
        other_shop = t.Shop(name="other-qa-tenant")
        session.add(other_shop)
        await session.flush()
        product = await session.get_one(t.Product, job.object_id)
        product.shop_id = other_shop.id
    elif change == "stale_spec":
        loaded = await load_primary_qa_input(session, job=job, evidence_root=tmp_path)
        session.add(
            product_spec_record(
                loaded.spec.model_copy(
                    update={"spec_id": uuid4(), "version": loaded.spec.version + 1}
                )
            )
        )
    await session.flush()
    with pytest.raises(BuildSettlementError, match=message):
        await load_primary_qa_input(session, job=job, evidence_root=tmp_path)
