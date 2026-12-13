"""Require dispatch to recheck the configured prompt and the original A07 manifest."""

from __future__ import annotations

from hashlib import sha256
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from money_machine.application.build_settlement import BuildSettlementError
from money_machine.application.primary_qa_dispatch import PrimaryQADispatchError
from money_machine.application.primary_qa_input import load_primary_qa_input
from money_machine.persistence import tables as t
from tests.integration.test_primary_qa_dispatch import (
    Settlement,
    assert_dispatch,
    assert_no_dispatch,
    dispatch,
)
from tests.integration.test_primary_qa_dispatch import settled as settled
from tests.integration.test_primary_qa_input import qa_lease as qa_lease


@pytest.mark.parametrize("settled", ["alternate_prompt"], indirect=True)
async def test_pass_rejects_valid_alternate_prompt_at_run_insert(
    settled: Settlement, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    async with session_factory() as session:
        run = await session.get_one(t.AgentRun, settled.run_id)
        prompt = await session.get_one(t.PromptVersion, run.prompt_version_id)
        assert run.prompt_reference == prompt.prompt_reference == "agent://A09/system/v2"
        assert run.prompt_sha256 == prompt.sha256
        with pytest.raises(PrimaryQADispatchError, match="configured A09 prompt"):
            await dispatch(session, settled)
        await assert_no_dispatch(session)


@pytest.mark.parametrize("replay", [False, True], ids=["first-delivery", "replay"])
@pytest.mark.parametrize("member", ["checkpoint", "snapshot"])
async def test_pass_checks_original_a07_member_when_qa_copies_agree(
    settled: Settlement,
    session_factory: async_sessionmaker[AsyncSession],
    replay: bool,
    member: str,
) -> None:
    variant_id = None
    async with session_factory.begin() as session:
        if replay:
            (variant_id,) = await dispatch(session, settled)
            assert await dispatch(session, settled) == ()
        run = await session.get_one(t.AgentRun, settled.run_id)
        verdict = await session.get_one(t.QaResult, settled.result_id)
        result = run.output["qa_result"]
        digest = sha256(f"replacement {member}".encode()).hexdigest()
        evidence = [
            {**reference, "sha256": digest}
            if reference["evidence_type"] == f"primary_build_{member}"
            else reference
            for reference in result["evidence"]
        ]
        checks = [{**check, "evidence": evidence} for check in result["checks"]]
        run.output = {
            **run.output,
            "qa_result": {**result, "evidence": evidence, "checks": checks},
        }
        verdict.checks = checks
        reference = next(item for item in evidence if item["sha256"] == digest)
        row = await session.get_one(t.EvidenceReference, UUID(reference["evidence_id"]))
        row.sha256 = digest

    async with session_factory() as session:
        with pytest.raises(PrimaryQADispatchError, match="evidence reference disagrees"):
            await dispatch(session, settled)
        if variant_id is None:
            await assert_no_dispatch(session)
        else:
            await assert_dispatch(session, settled, variant_id)


@pytest.mark.parametrize("replay", [False, True], ids=["first-delivery", "replay"])
async def test_pass_rejects_dependency_only_qa_alias(
    settled: Settlement, session_factory: async_sessionmaker[AsyncSession], replay: bool
) -> None:
    variant_id = None
    async with session_factory.begin() as session:
        if replay:
            (variant_id,) = await dispatch(session, settled)
            assert await dispatch(session, settled) == ()
        await add_dependency_alias(session, settled.build_job_id, settled.job_id)

    async with session_factory() as session:
        with pytest.raises(PrimaryQADispatchError, match="one canonical QA job"):
            await dispatch(session, settled)
        if variant_id is None:
            await assert_no_dispatch(session)
        else:
            await assert_dispatch(session, settled, variant_id)


async def test_input_rejects_dependency_only_qa_alias(
    qa_lease: tuple[UUID, UUID],
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    build_id, job_id = qa_lease
    async with session_factory.begin() as session:
        await add_dependency_alias(session, build_id, job_id)
    async with session_factory() as session:
        job = await session.get_one(t.Job, job_id)
        with pytest.raises(BuildSettlementError, match="one canonical QA job"):
            await load_primary_qa_input(session, job=job, evidence_root=tmp_path)
        assert job.status == "RUNNING" and job.lease_owner == "qa-input"


async def add_dependency_alias(session: AsyncSession, build_id: UUID, job_id: UUID) -> None:
    job = await session.get_one(t.Job, job_id)
    alias = t.Job(
        id=uuid4(),
        workflow_id=job.workflow_id,
        job_type=job.job_type,
        owner_agent_id=job.owner_agent_id,
        object_type=job.object_type,
        object_id=job.object_id,
        status="PENDING",
        allowed_mode=job.allowed_mode,
        side_effect_class=job.side_effect_class,
        idempotency_key=f"dependency-only:{job.id}",
        retry_class=job.retry_class,
        input={},
        success_contract=job.success_contract,
        scheduled_at=job.scheduled_at,
    )
    session.add(alias)
    await session.flush()
    session.add(t.JobDependency(job_id=alias.id, depends_on_job_id=build_id))
