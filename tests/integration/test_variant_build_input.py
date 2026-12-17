"""Verify the A08 loader against real leased A07 and A09 simulation runs."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm.attributes import flag_modified

from money_machine.application import build_settlement
from money_machine.application.build_spec import product_spec_record
from money_machine.application.variant_build_input import (
    VariantBuildInput,
    VariantBuildInputError,
    load_variant_build_input,
)
from money_machine.domain.enums import AgentRunStatus, JobStatus
from money_machine.orchestration.leases import claim_ready_job
from money_machine.orchestration.scheduler import promote_due_jobs
from money_machine.persistence import tables as t
from tests.integration.test_simulated_build_worker import LEASE, evidence_files
from tests.integration.test_simulated_qa_worker import claimed_qa as claimed_qa
from tests.integration.test_simulated_qa_worker import run_qa

A08_WORKER = "simulated-variant-input"
DAMAGE_MESSAGES: dict[str, str] = {
    "artifact_row": "exact run-linked artifact",
    "dependency": "satisfied A09 dependency",
    "dependency_only_alias": "one canonical variant job",
    "duplicate_event": "one canonical BUILD_QA_PASSED event",
    "extra_pin": "canonical simulation variant input",
    "json_alias": "one canonical variant job",
    "key": "canonical variant job identity",
    "mode": "canonical simulation A08 job",
    "owner": "canonical simulation A08 job",
    "pending": "claimed simulation variant job",
    "qa_event_time": "observed job settlement time",
    "qa_run_failed": "successful terminal A09 run",
    "qa_unreleased": "released simulation A09 PASS",
    "qa_verdict": "Persisted QA verdict",
    "spec_version": "A09 PASS disagrees with the variant input",
    "stale_spec": "stale product spec",
    "tampered_checkpoint": "manifest identity or evidence",
    "tampered_snapshot": "manifest identity or evidence",
    "tenant": "workflow and shop product",
}


@pytest.fixture
async def claimed_variant(
    session_factory: async_sessionmaker[AsyncSession],
    repository_root: Path,
    tmp_path: Path,
    claimed_qa: tuple[UUID, UUID],
) -> tuple[UUID, UUID, UUID]:
    """Run the real leased A07 and A09 jobs, promote, then claim the A08 job directly."""
    build_job_id, qa_job_id = claimed_qa
    result = await run_qa(session_factory, repository_root, qa_job_id, tmp_path)
    assert result is not None and result.status is AgentRunStatus.SUCCESS
    async with session_factory() as session:
        variant = (
            await session.scalars(select(t.Job).where(t.Job.job_type == "VariantBuildJob"))
        ).one()
        assert (variant.status, variant.owner_agent_id, variant.allowed_mode) == (
            JobStatus.PENDING,
            "A08",
            "simulation",
        )
        now = datetime.now(UTC)
        (promoted,) = await promote_due_jobs(session, now=now)
        assert promoted.id == variant.id and promoted.status == JobStatus.READY
        claimed = await claim_ready_job(
            session, worker_id=A08_WORKER, now=now, lease_duration=LEASE
        )
        assert claimed is not None and claimed.id == variant.id
        assert (claimed.status, claimed.lease_owner, claimed.attempt) == (
            JobStatus.RUNNING,
            A08_WORKER,
            0,
        )
        await session.commit()
        return build_job_id, qa_job_id, claimed.id


async def read_variant_input(
    session_factory: async_sessionmaker[AsyncSession], job_id: UUID, evidence_root: Path
) -> VariantBuildInput:
    async with session_factory() as session:
        job = await session.get_one(t.Job, job_id)
        source = await load_variant_build_input(session, job=job, evidence_root=evidence_root)
        await session.rollback()
        return source


async def test_real_leased_handoff_exposes_the_exact_primary_evidence(
    claimed_variant: tuple[UUID, UUID, UUID],
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    build_job_id, qa_job_id, variant_id = claimed_variant
    original = evidence_files(tmp_path / str(build_job_id))
    source = await read_variant_input(session_factory, variant_id, tmp_path)
    repeated = await read_variant_input(session_factory, variant_id, tmp_path)

    assert source == repeated
    assert source.variant_job_id == variant_id
    assert source.build_job_id == build_job_id
    assert source.qa_job_id == qa_job_id
    assert source.workflow_id == source.build.workflow_id == source.spec.workflow_id
    assert source.product_id == source.build.product_id == source.spec.product_id
    assert source.spec_id == source.spec.spec_id == source.build.spec_id
    assert source.snapshot == original["fixture-notion.json"]
    assert source.checkpoint == original["build-checkpoint.json"]
    assert source.build.build_kind == "PRIMARY"
    assert source.build_run_id == source.build.artifacts[0].producing_agent_run_id
    assert source.build.artifacts[0].producing_job_id == build_job_id
    with pytest.raises(FrozenInstanceError):
        source.snapshot = b"changed"  # pyright: ignore[reportAttributeAccessIssue]

    async with session_factory() as session:
        variant = await session.get_one(t.Job, variant_id)
        qa = await session.get_one(t.Job, qa_job_id)
        run = await session.get_one(t.AgentRun, source.qa_run_id)
        verdict = await session.get_one(t.QaResult, source.qa_result_id)
        expected_input = {
            "mode": "simulation",
            "agent_run_id": str(run.id),
            "qa_result_id": str(verdict.id),
            "build_result_id": str(source.build.result_id),
            "artifact_id": str(source.build.artifacts[0].artifact_id),
            "parent_job_id": str(qa.id),
            "spec_id": str(source.spec.spec_id),
            "spec_version": source.spec.version,
        }
        assert variant.input == expected_input
        assert set(variant.input) == set(expected_input)
        assert type(variant.input["spec_version"]) is int
        assert variant.status == JobStatus.RUNNING and variant.lease_owner == A08_WORKER
        assert variant.attempt == 0 and variant.heartbeat_at is not None
        assert run.job_id == qa.id and run.agent_id == "A09"
        assert run.status == AgentRunStatus.SUCCESS and run.lease_owner is not None
        assert verdict.job_id == qa.id and verdict.outcome == "PASS"
        assert (
            await session.scalar(select(t.AgentRun.id).where(t.AgentRun.job_id == variant_id))
            is None
        )
        assert (
            await session.scalar(
                select(t.Artifact.id).where(t.Artifact.producing_job_id == variant_id)
            )
            is None
        )
    assert evidence_files(tmp_path / str(build_job_id)) == original


async def test_returns_verified_bytes_before_any_replacement(
    claimed_variant: tuple[UUID, UUID, UUID],
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    build_job_id, _, variant_id = claimed_variant
    directory = tmp_path / str(build_job_id)
    checkpoint_path = directory / "build-checkpoint.json"
    snapshot_path = directory / "fixture-notion.json"
    originals = {path: path.read_bytes() for path in (checkpoint_path, snapshot_path)}
    read_local = build_settlement._read_local  # pyright: ignore[reportPrivateUsage]
    observed: list[Path] = []

    def replace_after_read(path: Path) -> bytes:
        data = read_local(path)
        if path in originals:
            observed.append(path)
            path.write_bytes(b"replaced after read")
        return data

    async with session_factory() as session:
        job = await session.get_one(t.Job, variant_id)
        with monkeypatch.context() as patch:
            patch.setattr(build_settlement, "_read_local", replace_after_read)
            source = await load_variant_build_input(session, job=job, evidence_root=tmp_path)
        assert sorted(observed) == sorted(originals)
        assert source.checkpoint == originals[checkpoint_path]
        assert source.snapshot == originals[snapshot_path]
        with pytest.raises(VariantBuildInputError, match="manifest identity or evidence"):
            await load_variant_build_input(session, job=job, evidence_root=tmp_path)
        await session.rollback()


async def test_refuses_a_stale_claim_object(
    claimed_variant: tuple[UUID, UUID, UUID],
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    _, _, variant_id = claimed_variant
    async with session_factory() as stale:
        job = await stale.get_one(t.Job, variant_id)
        async with session_factory() as writer:
            saved = await writer.get_one(t.Job, variant_id)
            saved.attempt += 1
            await writer.commit()
        with pytest.raises(VariantBuildInputError, match="persisted canonical variant job"):
            await load_variant_build_input(stale, job=job, evidence_root=tmp_path)


async def apply_damage(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    build_job_id: UUID,
    qa_job_id: UUID,
    variant_id: UUID,
    damage: str,
) -> None:
    """Commit one lineage violation after the real A07 and A09 settlement."""
    async with session_factory() as session:
        variant = await session.get_one(t.Job, variant_id)
        qa = await session.get_one(t.Job, qa_job_id)
        if damage == "pending":
            variant.status = JobStatus.READY
            variant.lease_owner = variant.lease_expires_at = variant.heartbeat_at = None
        elif damage == "mode":
            variant.allowed_mode = "draft"
        elif damage == "owner":
            variant.owner_agent_id = "A07"
        elif damage == "extra_pin":
            variant.input = {**variant.input, "redundant": True}
            flag_modified(variant, "input")
            await session.flush()
            await session.refresh(variant)
            assert variant.input["redundant"] is True
        elif damage == "key":
            variant.idempotency_key = f"tampered-variant:{uuid4()}"
        elif damage == "qa_unreleased":
            qa.lease_owner = "ghost-variant-input"
            qa.lease_expires_at = datetime.now(UTC) + LEASE
        elif damage == "qa_event_time":
            qa.updated_at = qa.updated_at + timedelta(seconds=1)
        elif damage == "qa_run_failed":
            run = await session.scalar(select(t.AgentRun).where(t.AgentRun.job_id == qa_job_id))
            assert run is not None
            run.status = AgentRunStatus.FAILURE
            run.error = {"code": "SYNTHETIC_FAILURE", "message": "synthetic failed QA run"}
        elif damage == "qa_verdict":
            verdict = await session.scalar(select(t.QaResult).where(t.QaResult.job_id == qa_job_id))
            assert verdict is not None
            verdict.checks = list(verdict.checks)[:-1]
        elif damage == "stale_spec":
            source = await load_variant_build_input(session, job=variant, evidence_root=tmp_path)
            session.add(
                product_spec_record(
                    source.spec.model_copy(
                        update={"spec_id": uuid4(), "version": source.spec.version + 1}
                    )
                )
            )
        elif damage == "dependency":
            dependency = await session.scalar(
                select(t.JobDependency).where(t.JobDependency.job_id == variant_id)
            )
            assert dependency is not None
            dependency.satisfied_at = None
        elif damage == "duplicate_event":
            session.add(
                t.Event(
                    event_name="BUILD_QA_PASSED",
                    aggregate_type="products",
                    aggregate_id=variant.object_id,
                    workflow_id=variant.workflow_id,
                    job_id=None,
                    agent_run_id=UUID(str(variant.input["agent_run_id"])),
                    payload={},
                    dedupe_key=f"alternate-pass:{uuid4()}",
                    occurred_at=variant.scheduled_at,
                )
            )
        elif damage in {"json_alias", "dependency_only_alias"}:
            alias = t.Job(
                workflow_id=variant.workflow_id,
                job_type="VariantBuildJob",
                object_type="products",
                object_id=variant.object_id,
                owner_agent_id="A08",
                status=JobStatus.PENDING,
                input=dict(variant.input) if damage == "json_alias" else {},
                success_contract={"output_model": "BuildResult"},
                scheduled_at=variant.scheduled_at,
                idempotency_key=f"variant-alias:{uuid4()}",
                side_effect_class=variant.side_effect_class,
                retry_class=variant.retry_class,
                allowed_mode="simulation",
            )
            session.add(alias)
            await session.flush()
            if damage == "dependency_only_alias":
                session.add(t.JobDependency(job_id=alias.id, depends_on_job_id=qa_job_id))
        elif damage == "spec_version":
            variant.input = {**variant.input, "spec_version": variant.input["spec_version"] + 1}
            flag_modified(variant, "input")
            await session.flush()
            await session.refresh(variant)
            assert variant.input["spec_version"] == 2
        elif damage == "tenant":
            other_shop = t.Shop(name=f"other-variant-tenant-{uuid4()}")
            session.add(other_shop)
            await session.flush()
            product = await session.get_one(t.Product, variant.object_id)
            product.shop_id = other_shop.id
        elif damage == "artifact_row":
            artifact = await session.get_one(t.Artifact, UUID(str(variant.input["artifact_id"])))
            artifact.byte_size += 1
        elif damage in {"tampered_checkpoint", "tampered_snapshot"}:
            name = (
                "build-checkpoint.json"
                if damage == "tampered_checkpoint"
                else "fixture-notion.json"
            )
            path = tmp_path / str(build_job_id) / name
            path.write_bytes(path.read_bytes() + b" ")
        else:
            raise AssertionError(f"unknown damage {damage}")
        await session.commit()


@pytest.mark.parametrize(("damage", "message"), sorted(DAMAGE_MESSAGES.items()))
async def test_refuses_committed_lineage_damage(
    claimed_variant: tuple[UUID, UUID, UUID],
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    damage: str,
    message: str,
) -> None:
    build_job_id, qa_job_id, variant_id = claimed_variant
    await apply_damage(session_factory, tmp_path, build_job_id, qa_job_id, variant_id, damage)
    async with session_factory() as session:
        job = await session.get_one(t.Job, variant_id)
        with pytest.raises(VariantBuildInputError, match=message):
            await load_variant_build_input(session, job=job, evidence_root=tmp_path)
        await session.rollback()


async def test_committed_damage_does_not_create_an_a08_run(
    claimed_variant: tuple[UUID, UUID, UUID],
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    build_job_id, qa_job_id, variant_id = claimed_variant
    await apply_damage(session_factory, tmp_path, build_job_id, qa_job_id, variant_id, "dependency")
    async with session_factory() as session:
        job = await session.get_one(t.Job, variant_id)
        with pytest.raises(VariantBuildInputError, match="satisfied A09 dependency"):
            await load_variant_build_input(session, job=job, evidence_root=tmp_path)
        await session.rollback()
    async with session_factory() as session:
        assert (
            await session.scalar(select(t.AgentRun.id).where(t.AgentRun.job_id == variant_id))
            is None
        )
        assert (
            await session.scalar(
                select(t.Artifact.id).where(t.Artifact.producing_job_id == variant_id)
            )
            is None
        )
        job = await session.get_one(t.Job, variant_id)
        assert (job.status, job.lease_owner, job.attempt) == (
            JobStatus.RUNNING,
            A08_WORKER,
            0,
        )
