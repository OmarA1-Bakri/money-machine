"""Prove the leased A08 runtime settles only the work it observed.

The claimed A07 -> A09 -> A08 lineage is real: the shared ``verified_claim``
fixture runs the leased primary build and primary QA, promotes the variant job
and claims it. These tests then call ``AgentRunner`` with the caller-owned
transaction and a terminal lease fence, exactly as a variant worker must.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from money_machine.agents.base import AgentContext, AgentRegistryError
from money_machine.agents.implementations import simulated_variant_builder
from money_machine.agents.implementations.simulated_variant_agent import SimulatedVariantBuildAgent
from money_machine.agents.runtime import AgentRunner
from money_machine.application.variant_build_input import (
    VariantBuildInput,
    load_variant_build_input,
)
from money_machine.domain.enums import AgentRunStatus, JobStatus
from money_machine.domain.events import EventName
from money_machine.domain.models.jobs import AgentResult, JobEnvelope
from money_machine.domain.models.products import BuildResult
from money_machine.persistence import tables as t
from tests.integration.test_simulated_qa_worker import claimed_qa as claimed_qa
from tests.integration.test_simulated_variant_agent import verified_claim as verified_claim
from tests.integration.test_variant_build_input import claimed_variant as claimed_variant

type VerifiedClaim = tuple[VariantBuildInput, AgentContext, AgentRunner]


class VariantLeaseLost(Exception):
    """The terminal fence found that the A08 claim no longer authorizes settlement."""


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _observed_clock(recorded: list[datetime]) -> Callable[[], datetime]:
    """Record a completion after the work without assuming wall-clock slack."""

    def observe() -> datetime:
        value = datetime.now(UTC) + timedelta(microseconds=1)
        recorded.append(value)
        return value

    return observe


def _fence(
    *,
    session: AsyncSession,
    verified: VariantBuildInput,
    job: JobEnvelope,
    worker: str,
    evidence_root: Path,
    now: Callable[[], datetime] | None = None,
    calls: list[str] | None = None,
) -> Callable[[], Awaitable[None]]:
    """Mirror the variant worker's terminal fence against the caller's transaction."""
    clock = _utc_now if now is None else now

    async def fence() -> None:
        if calls is not None:
            calls.append("fence")
        current = await session.get(t.Job, job.job_id, populate_existing=True, with_for_update=True)
        if (
            current is None
            or current.job_type != "VariantBuildJob"
            or current.status != JobStatus.RUNNING
            or current.lease_owner != worker
            or current.attempt != job.attempt
            or current.lease_expires_at is None
            or current.lease_expires_at <= clock()
        ):
            raise VariantLeaseLost("simulation variant no longer holds its lease and attempt")
        product = await session.get(
            t.Product, verified.product_id, populate_existing=True, with_for_update=True
        )
        if product is None:
            raise VariantLeaseLost("simulation variant source product disappeared")
        source = await load_variant_build_input(session, job=current, evidence_root=evidence_root)
        if source != verified:
            raise VariantLeaseLost("simulation variant source changed during execution")

    return fence


async def _assert_no_publication(session: AsyncSession, job_id: UUID) -> None:
    """An A08 run may not publish, stage a successor or settle its own rows."""
    assert (
        await session.scalar(select(t.Job.id).where(t.Job.job_type == "VariantPublishJob")) is None
    )
    assert (
        await session.scalar(
            select(t.Event.id).where(t.Event.event_name == EventName.VARIANTS_COMPLETED)
        )
        is None
    )
    assert await session.scalar(select(t.Event.id).where(t.Event.job_id == job_id)) is None
    assert (
        await session.scalar(select(t.Artifact.id).where(t.Artifact.producing_job_id == job_id))
        is None
    )


async def test_leased_a08_settles_observed_run_in_the_caller_transaction(
    verified_claim: VerifiedClaim,
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    verified, context, runner = verified_claim
    job = context.job
    worker = context.lease_owner
    assert worker is not None
    agent = SimulatedVariantBuildAgent(
        verified=verified, evidence_root=tmp_path, allowed_mode="simulation"
    )
    completions: list[datetime] = []
    monkeypatch.setattr(simulated_variant_builder, "_observed_now", _observed_clock(completions))
    executed: list[UUID] = []
    original_execute = SimulatedVariantBuildAgent.execute

    async def observe_start(
        candidate: SimulatedVariantBuildAgent, exc_context: AgentContext
    ) -> AgentResult:
        executed.append(exc_context.run_id)
        return await original_execute(candidate, exc_context)

    monkeypatch.setattr(SimulatedVariantBuildAgent, "execute", observe_start)
    caplog.set_level(logging.INFO)
    fence_calls: list[str] = []
    async with session_factory() as session:
        fence = _fence(
            session=session,
            verified=verified,
            job=job,
            worker=worker,
            evidence_root=tmp_path,
            calls=fence_calls,
        )
        result, receipt = await runner.execute(
            session,
            job=job,
            agent=agent,
            production=False,
            run_at=context.run_at,
            lease_owner=worker,
            simulation_terminal_fence=fence,
        )
        assert result.status is receipt.status is AgentRunStatus.SUCCESS, result.error
        assert fence_calls == ["fence"]
        assert executed == [receipt.run_id]
        staged = await session.get_one(t.AgentRun, receipt.run_id)
        assert AgentRunStatus(staged.status) is AgentRunStatus.SUCCESS
        staged_started_at, staged_completed_at = staged.started_at, staged.completed_at
        # The runner must leave both the start and terminal row in this transaction.
        async with session_factory() as independent:
            assert await independent.get(t.AgentRun, receipt.run_id) is None
        await session.commit()

    typed = agent.variant_build
    assert typed is not None
    build = BuildResult.model_validate_json(json.dumps(result.output["build_result"]))
    assert build == typed.build
    assert typed.build.build_kind == "VARIANT"
    assert typed.build.build_version == verified.build.build_version
    assert build.completed_at == completions[0]
    assert result.artifacts == typed.build.artifacts
    (artifact,) = result.artifacts
    manifest = Path(artifact.storage_reference)
    assert manifest.parent == tmp_path / "a08-variants" / str(job.job_id)
    document = json.loads(manifest.read_bytes())
    assert artifact.created_at == build.completed_at
    assert datetime.fromisoformat(document["started_at"]) == staged_started_at
    async with session_factory() as session:
        run = await session.get_one(t.AgentRun, receipt.run_id)
        saved_job = await session.get_one(t.Job, job.job_id)
        definition_row = (
            await session.scalars(
                select(t.AgentDefinition).where(t.AgentDefinition.agent_id == "A08")
            )
        ).one()
        prompt_row = (
            await session.scalars(
                select(t.PromptVersion).where(
                    t.PromptVersion.prompt_reference == "agent://A08/system/v1"
                )
            )
        ).one()
        assert result.agent_run_id == receipt.run_id == run.id
        assert result.job_id == receipt.job_id == run.job_id == job.job_id
        assert run.agent_id == receipt.agent_id == "A08"
        assert run.agent_definition_id == definition_row.id
        assert run.agent_definition_version == receipt.agent_definition_version
        assert run.agent_definition_version == definition_row.contract_version == 1
        assert run.prompt_version_id == prompt_row.id
        assert run.prompt_reference == receipt.prompt_reference == "agent://A08/system/v1"
        assert run.prompt_sha256 == receipt.prompt_sha256 == prompt_row.sha256
        assert run.prompt_sha256 == context.prompt_sha256
        assert run.status == AgentRunStatus.SUCCESS
        assert run.output == result.output and run.error is None
        assert run.lease_owner == worker and run.job_attempt == job.attempt == 0
        assert run.model is None and run.execution_context is None
        assert run.started_at == staged_started_at
        assert run.completed_at is not None
        completed_at = run.completed_at
        assert completed_at == staged_completed_at == receipt.completed_at
        assert receipt.started_at == run.started_at
        # Observed, unequal times: the claim time is not the durable start, and
        # completion was sampled after the generated and verified work.
        assert run.started_at != context.run_at
        assert run.started_at > context.run_at
        assert datetime.fromisoformat(document["started_at"]) == run.started_at
        assert datetime.fromisoformat(document["completed_at"]) == build.completed_at
        assert run.started_at < build.completed_at <= completed_at
        assert (saved_job.status, saved_job.lease_owner, saved_job.attempt) == (
            JobStatus.RUNNING,
            worker,
            job.attempt,
        )
        assert (
            await session.scalars(select(t.AgentRun.id).where(t.AgentRun.job_id == job.job_id))
        ).all() == [run.id]
        assert (
            await session.scalars(select(t.Job.id).where(t.Job.job_type == "VariantBuildJob"))
        ).all() == [job.job_id]
        await _assert_no_publication(session, job.job_id)
    captured = capsys.readouterr().out
    for row in typed.variants:
        assert row.secret_link not in caplog.text
        assert row.secret_link not in captured
        assert row.secret_link not in json.dumps(receipt.output)
    assert not result.emitted_events and not result.effects


async def test_terminal_fence_requires_exact_simulation_variant_authority(
    verified_claim: VerifiedClaim,
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    verified, context, runner = verified_claim
    job = context.job
    worker = context.lease_owner
    assert worker is not None
    agent = SimulatedVariantBuildAgent(
        verified=verified, evidence_root=tmp_path, allowed_mode="simulation"
    )
    executed: list[UUID] = []

    async def forbidden(
        candidate: SimulatedVariantBuildAgent, exc_context: AgentContext
    ) -> AgentResult:
        executed.append(exc_context.run_id)
        pytest.fail("A08 executed without exact simulation variant authority")

    monkeypatch.setattr(SimulatedVariantBuildAgent, "execute", forbidden)
    fence_calls: list[str] = []

    async def wrong_fence() -> None:
        fence_calls.append("fence")
        pytest.fail("terminal fence must not run without authority")

    cases: tuple[tuple[str, JobEnvelope, bool], ...] = (
        ("production", job, True),
        (
            "draft",
            job.model_copy(update={"input": {**job.input, "mode": "draft"}}),
            False,
        ),
        ("publish", job.model_copy(update={"job_type": "VariantPublishJob"}), False),
        ("build", job.model_copy(update={"job_type": "ProductBuildJob"}), False),
        ("owner", job.model_copy(update={"owner_agent_id": "A09"}), False),
    )
    for label, invalid_job, production in cases:
        async with session_factory() as session:
            with pytest.raises(AgentRegistryError, match="terminal settlement fence"):
                await runner.execute(
                    session,
                    job=invalid_job,
                    agent=agent,
                    production=production,
                    run_at=context.run_at,
                    lease_owner=worker,
                    simulation_terminal_fence=wrong_fence,
                )
            await session.rollback()
        assert executed == [], label
        assert fence_calls == [], label
        async with session_factory() as session:
            assert (
                await session.scalar(select(t.AgentRun.id).where(t.AgentRun.job_id == job.job_id))
                is None
            )
            current = await session.get_one(t.Job, job.job_id)
            assert (current.status, current.lease_owner, current.attempt) == (
                JobStatus.RUNNING,
                worker,
                job.attempt,
            )
    assert not (tmp_path / "a08-variants").exists()


async def test_leased_a08_refuses_missing_or_wrong_lease_before_the_agent(
    verified_claim: VerifiedClaim,
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    verified, context, runner = verified_claim
    job = context.job
    worker = context.lease_owner
    assert worker is not None
    agent = SimulatedVariantBuildAgent(
        verified=verified, evidence_root=tmp_path, allowed_mode="simulation"
    )
    executed: list[UUID] = []

    async def forbidden(
        candidate: SimulatedVariantBuildAgent, exc_context: AgentContext
    ) -> AgentResult:
        executed.append(exc_context.run_id)
        pytest.fail("A08 executed without the claimed lease")

    monkeypatch.setattr(SimulatedVariantBuildAgent, "execute", forbidden)

    async def valid_fence_placeholder() -> None:
        pytest.fail("terminal fence ran before the lease was validated")

    async with session_factory() as session:
        with pytest.raises(AgentRegistryError, match="owning job session and lease"):
            await runner.execute(
                session,
                job=job,
                agent=agent,
                production=False,
                run_at=context.run_at,
                lease_owner=None,
                simulation_terminal_fence=valid_fence_placeholder,
            )
        await session.rollback()
    async with session_factory() as session:
        with pytest.raises(ValueError, match="matching running job and lease"):
            await runner.execute(
                session,
                job=job,
                agent=agent,
                production=False,
                run_at=context.run_at,
                lease_owner="impostor-variant-worker",
                simulation_terminal_fence=valid_fence_placeholder,
            )
        await session.rollback()
    assert executed == []
    async with session_factory() as session:
        assert (
            await session.scalar(select(t.AgentRun.id).where(t.AgentRun.job_id == job.job_id))
            is None
        )
        current = await session.get_one(t.Job, job.job_id)
        assert (current.status, current.lease_owner, current.attempt) == (
            JobStatus.RUNNING,
            worker,
            job.attempt,
        )
    assert not (tmp_path / "a08-variants").exists()


async def test_stale_terminal_fence_rolls_back_after_the_work_without_repair(
    verified_claim: VerifiedClaim,
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    verified, context, runner = verified_claim
    job = context.job
    worker = context.lease_owner
    assert worker is not None
    agent = SimulatedVariantBuildAgent(
        verified=verified, evidence_root=tmp_path, allowed_mode="simulation"
    )
    completions: list[datetime] = []
    monkeypatch.setattr(simulated_variant_builder, "_observed_now", _observed_clock(completions))
    fence_calls: list[str] = []
    async with session_factory() as session:
        claimed_row = await session.get_one(t.Job, job.job_id)
        assert claimed_row.lease_expires_at is not None
        expired_at = claimed_row.lease_expires_at

        def expired_clock() -> datetime:
            return expired_at

        fence = _fence(
            session=session,
            verified=verified,
            job=job,
            worker=worker,
            evidence_root=tmp_path,
            now=expired_clock,
            calls=fence_calls,
        )
        with pytest.raises(VariantLeaseLost, match="no longer holds its lease"):
            await runner.execute(
                session,
                job=job,
                agent=agent,
                production=False,
                run_at=context.run_at,
                lease_owner=worker,
                simulation_terminal_fence=fence,
            )
        await session.rollback()
    assert fence_calls == ["fence"]
    assert len(completions) == 1
    async with session_factory() as session:
        assert (
            await session.scalar(select(t.AgentRun.id).where(t.AgentRun.job_id == job.job_id))
            is None
        )
        current = await session.get_one(t.Job, job.job_id)
        assert (current.status, current.lease_owner, current.attempt) == (
            JobStatus.RUNNING,
            worker,
            job.attempt,
        )
        await _assert_no_publication(session, job.job_id)
    directory = tmp_path / "a08-variants" / str(job.job_id)
    names = sorted(path.name for path in directory.iterdir() if path.is_file())
    assert len(names) == 3
    assert "build-checkpoint.json" in names and "fixture-notion.json" in names
    manifests = [name for name in names if name.startswith("variant-manifest-")]
    assert len(manifests) == 1
    manifest_name = manifests[0]
    document = json.loads((directory / manifest_name).read_bytes())
    assert UUID(document["producing_agent_run_id"]) == UUID(
        manifest_name.removeprefix("variant-manifest-").removesuffix(".json")
    )
    assert datetime.fromisoformat(document["completed_at"]) == completions[0]
    assert datetime.fromisoformat(document["started_at"]) >= verified.build.completed_at


async def test_caller_rollback_discards_the_successful_leased_a08_run(
    verified_claim: VerifiedClaim,
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    verified, context, runner = verified_claim
    job = context.job
    worker = context.lease_owner
    assert worker is not None
    agent = SimulatedVariantBuildAgent(
        verified=verified, evidence_root=tmp_path, allowed_mode="simulation"
    )
    completions: list[datetime] = []
    monkeypatch.setattr(simulated_variant_builder, "_observed_now", _observed_clock(completions))
    fence_calls: list[str] = []
    async with session_factory() as session:
        fence = _fence(
            session=session,
            verified=verified,
            job=job,
            worker=worker,
            evidence_root=tmp_path,
            calls=fence_calls,
        )
        result, receipt = await runner.execute(
            session,
            job=job,
            agent=agent,
            production=False,
            run_at=context.run_at,
            lease_owner=worker,
            simulation_terminal_fence=fence,
        )
        assert result.status is receipt.status is AgentRunStatus.SUCCESS, result.error
        await session.rollback()
    assert fence_calls == ["fence"]
    assert len(completions) == 1
    async with session_factory() as session:
        assert await session.get(t.AgentRun, receipt.run_id) is None
        assert (
            await session.scalar(select(t.AgentRun.id).where(t.AgentRun.job_id == job.job_id))
            is None
        )
        current = await session.get_one(t.Job, job.job_id)
        assert (current.status, current.lease_owner, current.attempt) == (
            JobStatus.RUNNING,
            worker,
            job.attempt,
        )
        await _assert_no_publication(session, job.job_id)
