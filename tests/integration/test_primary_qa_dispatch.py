"""Exercise QA dispatch using an executed A07 and explicitly synthetic A09 settlement."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from uuid import UUID, uuid4, uuid5

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm.attributes import flag_modified

from money_machine.agents.implementations.simulated_product_qa import evaluate_primary_product_qa
from money_machine.application.build_spec import product_spec_record
from money_machine.application.primary_qa_dispatch import PrimaryQADispatchError
from money_machine.application.primary_qa_input import load_primary_qa_input
from money_machine.domain.enums import JobStatus
from money_machine.domain.events import EventName
from money_machine.domain.models.product_spec import ProductSpec
from money_machine.orchestration.event_dispatcher import EventDispatcher
from money_machine.orchestration.leases import claim_ready_job, release_lease
from money_machine.orchestration.scheduler import promote_due_jobs
from money_machine.persistence import tables as t
from money_machine.persistence.unit_of_work import UnitOfWork
from tests.integration.test_primary_qa_input import set_build_completion_boundary
from tests.integration.test_simulated_build_worker import LEASE, execute_build, ready_build

SYNTHETIC_WORKER = "synthetic-qa-dispatch-test"


@dataclass(frozen=True)
class Settlement:
    build_job_id: UUID
    job_id: UUID
    run_id: UUID
    result_id: UUID
    spec: ProductSpec
    payload: dict[str, object]
    settled_at: datetime


@pytest.fixture
async def settled(
    session_factory: async_sessionmaker[AsyncSession],
    repository_root: Path,
    tmp_path: Path,
    request: pytest.FixtureRequest,
) -> Settlement:
    _, build_job_id = await ready_build(session_factory, repository_root)
    built = await execute_build(session_factory, repository_root, tmp_path, build_job_id)
    assert built is not None and built.status == "SUCCESS"
    async with session_factory() as session:
        started_at = datetime.now(UTC)
        (ready,) = await promote_due_jobs(session, now=started_at)
        job = await claim_ready_job(
            session, worker_id=SYNTHETIC_WORKER, now=started_at, lease_duration=LEASE
        )
        assert job is not None and job.id == ready.id and job.job_type == "ProductQAJob"
        loaded = await load_primary_qa_input(session, job=job, evidence_root=tmp_path)
        run_id = uuid4()
        completed_at = datetime.now(UTC)
        qa = await evaluate_primary_product_qa(
            loaded.spec,
            loaded.build,
            loaded.snapshot,
            loaded.checkpoint,
            result_id=uuid5(run_id, "primary-qa-result"),
            recorded_at=completed_at,
        )
        assert qa.outcome == "PASS"
        settled_at = datetime.now(UTC)
        definition = (
            await session.scalars(
                select(t.AgentDefinition).where(t.AgentDefinition.agent_id == "A09")
            )
        ).one()
        prompt = (
            await session.scalars(
                select(t.PromptVersion).where(
                    t.PromptVersion.prompt_reference == "agent://A09/system/v1"
                )
            )
        ).one()
        if getattr(request, "param", None) == "alternate_prompt":
            prompt = t.PromptVersion(
                id=uuid4(),
                prompt_reference="agent://A09/system/v2",
                version=2,
                sha256=sha256(b"alternate A09 prompt").hexdigest(),
                source_path="prompts/agents/A09/v2.md",
            )
            session.add(prompt)
            await session.flush()
        session.add(
            t.AgentRun(
                id=run_id,
                job_id=job.id,
                agent_definition_id=definition.id,
                agent_id="A09",
                agent_definition_version=definition.contract_version,
                prompt_version_id=prompt.id,
                prompt_reference=prompt.prompt_reference,
                prompt_sha256=prompt.sha256,
                input_hash=sha256(
                    json.dumps(job.input, sort_keys=True, separators=(",", ":")).encode()
                ).hexdigest(),
                job_attempt=job.attempt,
                lease_owner=SYNTHETIC_WORKER,
                status="SUCCESS",
                output={
                    "execution_mode": "simulation",
                    "inference_performed": False,
                    "qa_result": qa.model_dump(mode="json"),
                },
                started_at=started_at,
                completed_at=completed_at,
            )
        )
        session.add(
            t.QaResult(
                id=qa.result_id,
                job_id=job.id,
                build_id=qa.build_result_id,
                outcome=qa.outcome,
                checks=[check.model_dump(mode="json") for check in qa.checks],
                defect_codes=list(qa.defect_codes),
                completed_at=qa.completed_at,
            )
        )
        await session.flush()
        (manifest_id,) = qa.checked_artifact_ids
        session.add(t.QaResultArtifact(qa_result_id=qa.result_id, artifact_id=manifest_id))
        for reference in qa.evidence:
            session.add(
                t.EvidenceReference(
                    id=reference.evidence_id,
                    owner_type="qa_results",
                    owner_id=qa.result_id,
                    recorded_at=settled_at,
                    **reference.model_dump(exclude={"schema_version", "evidence_id"}),
                )
            )
        await release_lease(
            session,
            job_id=job.id,
            worker_id=SYNTHETIC_WORKER,
            now=settled_at,
            final_status=JobStatus.SUCCEEDED,
        )
        await session.commit()
        return Settlement(
            build_job_id=build_job_id,
            job_id=job.id,
            run_id=run_id,
            result_id=qa.result_id,
            spec=loaded.spec,
            payload={
                "mode": "simulation",
                "agent_run_id": str(run_id),
                "qa_result_id": str(qa.result_id),
                "build_result_id": str(qa.build_result_id),
                "artifact_id": str(manifest_id),
            },
            settled_at=settled_at,
        )


async def dispatch(
    session: AsyncSession,
    settled: Settlement,
    *,
    payload: dict[str, object] | None = None,
    event: EventName = EventName.BUILD_QA_PASSED,
    product_aggregate: bool = False,
    fake_parent: bool = False,
    occurred_at: datetime | None = None,
) -> tuple[UUID, ...]:
    job_id = settled.build_job_id if fake_parent else settled.job_id
    return await EventDispatcher(UnitOfWork(session)).dispatch(
        event_name=event,
        aggregate_type="products" if product_aggregate else "Job",
        aggregate_id=settled.spec.product_id if product_aggregate else job_id,
        workflow_id=settled.spec.workflow_id,
        job_id=job_id,
        payload=settled.payload if payload is None else payload,
        occurred_at=occurred_at or settled.settled_at,
    )


async def assert_no_dispatch(session: AsyncSession) -> None:
    assert (
        await session.scalar(
            select(t.Job.id).where(t.Job.job_type.in_(("VariantBuildJob", "BuildRepairJob")))
        )
        is None
    )
    assert (
        await session.scalar(
            select(t.Event.id).where(
                t.Event.event_name.in_((EventName.BUILD_QA_PASSED, EventName.BUILD_QA_FAILED))
            )
        )
        is None
    )


async def assert_dispatch(session: AsyncSession, settled: Settlement, variant_id: UUID) -> None:
    variant = (
        await session.scalars(select(t.Job).where(t.Job.job_type == "VariantBuildJob"))
    ).one()
    assert variant.id == variant_id
    assert variant.workflow_id == settled.spec.workflow_id
    assert (variant.status, variant.owner_agent_id, variant.allowed_mode) == (
        "PENDING",
        "A08",
        "simulation",
    )
    assert variant.object_type == "products" and variant.object_id == settled.spec.product_id
    assert variant.idempotency_key == f"VariantBuildJob:{variant.workflow_id}:{settled.job_id}"
    assert variant.success_contract == {"output_model": "BuildResult"}
    assert variant.input == {
        **settled.payload,
        "parent_job_id": str(settled.job_id),
        "spec_id": str(settled.spec.spec_id),
        "spec_version": settled.spec.version,
    }
    dependency = (
        await session.scalars(select(t.JobDependency).where(t.JobDependency.job_id == variant.id))
    ).one()
    assert dependency.depends_on_job_id == settled.job_id
    assert dependency.satisfied_at == variant.scheduled_at == settled.settled_at
    event = (
        await session.scalars(
            select(t.Event).where(t.Event.event_name == EventName.BUILD_QA_PASSED)
        )
    ).one()
    assert event.aggregate_type == "Job" and event.aggregate_id == event.job_id == settled.job_id
    assert event.agent_run_id == settled.run_id and event.workflow_id == variant.workflow_id
    assert event.payload == settled.payload and event.occurred_at == settled.settled_at


async def test_pass_exact_replay_and_transaction_rollback(
    settled: Settlement, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    async with session_factory() as session:
        (rolled_back_id,) = await dispatch(session, settled)
        await assert_dispatch(session, settled, rolled_back_id)
        await session.rollback()
    async with session_factory() as session:
        await assert_no_dispatch(session)
        (variant_id,) = await dispatch(session, settled)
        assert variant_id == rolled_back_id
        await session.commit()
    async with session_factory() as session:
        assert await dispatch(session, settled) == ()
        await assert_dispatch(session, settled, variant_id)


@pytest.mark.parametrize("replay", [False, True], ids=["first-delivery", "replay"])
async def test_pass_requires_build_event_at_or_after_producing_run_finish(
    session: AsyncSession, settled: Settlement, replay: bool
) -> None:
    variant_id = None
    if replay:
        await set_build_completion_boundary(
            session, settled.build_job_id, settled.job_id, early=False
        )
        (variant_id,) = await dispatch(session, settled)
        assert await dispatch(session, settled) == ()

    await set_build_completion_boundary(session, settled.build_job_id, settled.job_id, early=True)
    with pytest.raises(PrimaryQADispatchError, match="precedes its producing run"):
        await dispatch(session, settled)

    if variant_id is not None:
        await assert_dispatch(session, settled, variant_id)
    else:
        await assert_no_dispatch(session)


@pytest.mark.parametrize(
    "spoof",
    ["other_run", "no_payload", "product_aggregate", "fake_parent", "canonical_fail", "time"],
)
async def test_spoofed_delivery_creates_nothing(
    session: AsyncSession, settled: Settlement, spoof: str
) -> None:
    with pytest.raises(PrimaryQADispatchError):
        if spoof == "other_run":
            await dispatch(
                session, settled, payload={**settled.payload, "agent_run_id": str(uuid4())}
            )
        elif spoof == "no_payload":
            await dispatch(session, settled, payload={})
        elif spoof == "product_aggregate":
            await dispatch(session, settled, product_aggregate=True, payload={})
        elif spoof == "fake_parent":
            await dispatch(session, settled, fake_parent=True)
        elif spoof == "canonical_fail":
            await dispatch(session, settled, event=EventName.BUILD_QA_FAILED)
        else:
            await dispatch(session, settled, occurred_at=settled.settled_at + timedelta(seconds=1))
    await assert_no_dispatch(session)


@pytest.mark.parametrize(
    ("damage", "message"),
    [
        ("failed_run", "successful terminal"),
        ("incomplete_checks", "exact checked simulation PASS"),
        ("verdict", "Persisted QA verdict"),
        ("missing_link", "checked manifest link"),
        ("member_hash", "evidence reference disagrees"),
        ("dependency", "satisfied build dependency"),
        ("stale_spec", "stale product spec"),
    ],
)
async def test_corrupt_proof_creates_nothing(
    session: AsyncSession, settled: Settlement, damage: str, message: str
) -> None:
    if damage in {"failed_run", "incomplete_checks"}:
        run = await session.get_one(t.AgentRun, settled.run_id)
        if damage == "failed_run":
            run.status = "FAILURE"
            run.error = {"code": "SYNTHETIC_FAILURE", "message": "synthetic failed QA run"}
        else:
            qa = run.output["qa_result"]
            run.output = {**run.output, "qa_result": {**qa, "checks": qa["checks"][:-1]}}
    elif damage == "verdict":
        result = await session.get_one(t.QaResult, settled.result_id)
        result.checks = result.checks[:-1]
    elif damage == "missing_link":
        link = (
            await session.scalars(
                select(t.QaResultArtifact).where(
                    t.QaResultArtifact.qa_result_id == settled.result_id
                )
            )
        ).one()
        await session.delete(link)
    elif damage == "member_hash":
        checkpoint = await session.get_one(
            t.EvidenceReference, uuid5(settled.result_id, "primary-qa:checkpoint")
        )
        manifest = await session.get_one(
            t.EvidenceReference, uuid5(settled.result_id, "primary-qa:manifest")
        )
        assert checkpoint.sha256 != manifest.sha256
        checkpoint.sha256 = manifest.sha256
    elif damage == "dependency":
        dependency = (
            await session.scalars(
                select(t.JobDependency).where(t.JobDependency.job_id == settled.job_id)
            )
        ).one()
        dependency.satisfied_at = None
    else:
        spec = settled.spec.model_copy(
            update={"spec_id": uuid4(), "version": settled.spec.version + 1}
        )
        session.add(product_spec_record(spec))
    await session.flush()
    with pytest.raises(PrimaryQADispatchError, match=message):
        await dispatch(session, settled)
    await assert_no_dispatch(session)


@pytest.mark.parametrize("damage", ["missing_dependency", "type_changed_pin", "extra_pass"])
async def test_conflicting_or_partial_replay(
    session: AsyncSession, settled: Settlement, damage: str
) -> None:
    (variant_id,) = await dispatch(session, settled)
    if damage == "missing_dependency":
        dependency = (
            await session.scalars(
                select(t.JobDependency).where(t.JobDependency.job_id == variant_id)
            )
        ).one()
        await session.delete(dependency)
    elif damage == "type_changed_pin":
        variant = await session.get_one(t.Job, variant_id)
        assert variant.input["spec_version"] == 1
        variant.input = {**variant.input, "spec_version": True}
        # ORM dirty checking uses Python equality and treats 1 and True as equal.
        flag_modified(variant, "input")
        await session.flush()
        await session.refresh(variant)
        assert variant.input["spec_version"] is True
    else:
        await UnitOfWork(session).events.append(
            event_name=EventName.BUILD_QA_PASSED,
            aggregate_type="products",
            aggregate_id=settled.spec.product_id,
            workflow_id=settled.spec.workflow_id,
            job_id=settled.job_id,
            payload={},
            occurred_at=settled.settled_at,
            dedupe_key="duplicated-pass-under-another-key",
        )
    await session.flush()
    with pytest.raises(PrimaryQADispatchError, match="replay"):
        await dispatch(session, settled)
    variants = (
        await session.scalars(select(t.Job.id).where(t.Job.job_type == "VariantBuildJob"))
    ).all()
    assert list(variants) == [variant_id]


async def test_concurrent_first_and_duplicate_delivery(
    settled: Settlement, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    async with session_factory() as first, session_factory() as duplicate:
        first_pid = await first.scalar(text("SELECT pg_backend_pid()"))
        duplicate_pid = await duplicate.scalar(text("SELECT pg_backend_pid()"))
        assert isinstance(first_pid, int) and isinstance(duplicate_pid, int)
        assert first_pid != duplicate_pid
        (variant_id,) = await dispatch(first, settled)
        duplicate_delivery = asyncio.create_task(dispatch(duplicate, settled))
        try:
            async with session_factory() as observer, asyncio.timeout(10):
                while True:
                    blockers = await observer.scalar(
                        text("SELECT pg_blocking_pids(:pid)").bindparams(pid=duplicate_pid)
                    )
                    assert isinstance(blockers, list)
                    if first_pid in blockers:
                        break
                    assert not duplicate_delivery.done()
            await first.commit()
            assert await asyncio.wait_for(duplicate_delivery, timeout=10) == ()
            await duplicate.commit()
        finally:
            if not duplicate_delivery.done():
                duplicate_delivery.cancel()
            await asyncio.gather(duplicate_delivery, return_exceptions=True)
    async with session_factory() as session:
        await assert_dispatch(session, settled, variant_id)
