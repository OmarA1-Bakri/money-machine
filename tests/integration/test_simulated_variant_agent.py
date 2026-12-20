"""Exercise the A08 agent against a real promoted and claimed simulation job."""

import json
import logging
from dataclasses import asdict, replace
from datetime import datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from money_machine.agents.base import AgentContext
from money_machine.agents.implementations import simulated_variant_builder
from money_machine.agents.implementations.notion_variants import load_variant_checkpoint
from money_machine.agents.implementations.simulated_variant_agent import SimulatedVariantBuildAgent
from money_machine.agents.runtime import AgentRunner
from money_machine.application.fixture_provider import restore_probe
from money_machine.application.variant_build_input import (
    VariantBuildInput,
    load_variant_build_input,
)
from money_machine.assets.fixture_bundle import sha
from money_machine.domain.enums import AgentRunStatus, JobStatus
from money_machine.domain.models._base import JsonObject
from money_machine.domain.models.products import BuildResult
from money_machine.integrations.llm.fake_provider import FakeLLMProvider
from money_machine.orchestration.worker import _job_envelope  # pyright: ignore[reportPrivateUsage]
from money_machine.persistence import tables as t
from tests.integration.test_simulated_build_worker import evidence_files
from tests.integration.test_simulated_qa_worker import claimed_qa as claimed_qa
from tests.integration.test_variant_build_input import claimed_variant as claimed_variant


@pytest.fixture
async def verified_claim(
    claimed_variant: tuple[UUID, UUID, UUID],
    session_factory: async_sessionmaker[AsyncSession],
    repository_root: Path,
    tmp_path: Path,
) -> tuple[VariantBuildInput, AgentContext, AgentRunner]:
    _, _, job_id = claimed_variant
    async with session_factory() as session:
        job = await session.get_one(t.Job, job_id)
        verified = await load_variant_build_input(session, job=job, evidence_root=tmp_path)
        envelope = _job_envelope(job)
        lease_owner = job.lease_owner
        run_at = job.heartbeat_at
    assert run_at is not None
    provider = FakeLLMProvider()
    runner = AgentRunner.from_repository_root(repository_root, provider=provider)
    definition = runner.definition_for_job(envelope)
    prompt = (repository_root / "prompts/agents/A08/v1.md").read_bytes()
    return (
        verified,
        AgentContext(
            job=envelope,
            definition=definition,
            run_id=uuid4(),
            prompt_text=prompt.decode(),
            prompt_reference=definition.system_prompt_reference,
            prompt_sha256=sha(prompt),
            prompt_version=1,
            provider=provider,
            run_at=run_at,
            lease_owner=lease_owner,
        ),
        runner,
    )


async def test_claim_builds_separate_typed_variants_and_replays(
    verified_claim: tuple[VariantBuildInput, AgentContext, AgentRunner],
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    verified, context, runner = verified_claim
    primary = tmp_path / str(verified.build_job_id)
    original = evidence_files(primary)
    completed_at = context.run_at + timedelta(microseconds=1)
    completed_calls: list[datetime] = []

    def observed_clock() -> datetime:
        candidates = list((tmp_path / "a08-variants").rglob("build-checkpoint.json"))
        assert len(candidates) == 1
        staged, _ = load_variant_checkpoint(candidates[0])
        assert tuple(row.name for row in staged.variants) == verified.spec.colour_variants
        completed_calls.append(completed_at)
        return completed_at

    monkeypatch.setattr(simulated_variant_builder, "_observed_now", observed_clock)
    agent = SimulatedVariantBuildAgent(
        verified=verified, evidence_root=tmp_path, allowed_mode="simulation"
    )
    caplog.set_level(logging.INFO)
    async with session_factory() as session:
        result, receipt = await runner.execute(
            session,
            job=context.job,
            agent=agent,
            production=False,
            run_at=context.run_at,
            lease_owner=context.lease_owner,
        )
        await session.rollback()

    assert result.status is receipt.status is AgentRunStatus.SUCCESS, result.error
    assert result.job_id == receipt.job_id == context.job.job_id
    assert result.agent_run_id == receipt.run_id
    assert result.agent_id == receipt.agent_id == "A08"
    assert result.agent_definition_version == receipt.agent_definition_version == 1
    assert result.prompt_reference == receipt.prompt_reference == "agent://A08/system/v1"
    assert result.prompt_sha256 == receipt.prompt_sha256 == context.prompt_sha256
    assert result.output["execution_mode"] == "simulation"
    assert result.output["inference_performed"] is False
    assert not result.emitted_events and not result.effects

    typed = agent.variant_build
    assert typed is not None
    assert BuildResult.model_validate_json(json.dumps(result.output["build_result"])) == typed.build
    assert typed.build.build_kind == "VARIANT"
    assert typed.build.build_version == verified.build.build_version
    assert typed.build.workflow_id == verified.workflow_id
    assert typed.build.product_id == verified.product_id
    assert typed.build.spec_id == verified.spec_id
    assert typed.build.completed_at == completed_at
    assert completed_calls == [completed_at]
    (artifact,) = result.artifacts
    assert result.artifacts == typed.build.artifacts
    assert artifact.created_at == completed_at
    assert artifact.producing_job_id == result.job_id
    assert artifact.producing_agent_run_id == result.agent_run_id
    assert artifact.logical_role == "variant_build_manifest"
    manifest = Path(artifact.storage_reference)
    assert manifest.parent == tmp_path / "a08-variants" / str(result.job_id)
    raw = manifest.read_bytes()
    assert (len(raw), sha(raw)) == (artifact.byte_size, artifact.sha256)
    document = json.loads(raw)
    assert document["started_at"] == context.run_at.isoformat()
    assert document["completed_at"] == completed_at.isoformat()
    assert document["producing_job_id"] == str(result.job_id)
    assert document["producing_agent_run_id"] == str(result.agent_run_id)
    assert document["primary_build_result_id"] == str(verified.build.result_id)
    assert document["variants"] == [asdict(row) for row in typed.variants]
    assert tuple(row.name for row in typed.variants) == verified.spec.colour_variants
    assert tuple(row.token_name for row in typed.variants) == tuple(
        token.name for token in verified.spec.palette_tokens
    )
    assert len({row.page_id for row in typed.variants}) == len(typed.variants)
    assert len({row.secret_link for row in typed.variants}) == len(typed.variants)
    shared_files = ("build-checkpoint.json", "fixture-notion.json")
    for name in shared_files:
        member = (manifest.parent / name).read_bytes()
        assert document["files"][name] == {"byte_size": len(member), "sha256": sha(member)}
        assert document["inputs"][name]["sha256"] == sha(original[name])
    snapshot = restore_probe((manifest.parent / shared_files[1]).read_bytes())
    checkpoint, _ = load_variant_checkpoint(manifest.parent / shared_files[0])
    assert checkpoint.recorded_at == completed_at
    assert tuple(row.page_id for row in checkpoint.variants) == tuple(
        row.page_id for row in typed.variants
    )
    assert typed.build.provider_object_references == {
        **verified.build.provider_object_references,
        **{f"variant_page_{i}": row.page_id for i, row in enumerate(typed.variants, 1)},
    }
    structured_log = capsys.readouterr().out
    for row in typed.variants:
        assert await snapshot.get_public_url(row.page_id) == row.secret_link
        assert row.secret_link not in json.dumps(receipt.output)
        assert row.secret_link not in caplog.text
        assert row.secret_link not in structured_log

    saved = evidence_files(manifest.parent)
    same_run = replace(context, run_id=result.agent_run_id)
    assert await agent.execute(same_run) == result
    assert completed_calls == [completed_at, completed_at]
    assert evidence_files(manifest.parent) == saved
    replay_at = completed_at
    completed_at = replay_at + timedelta(seconds=1)
    replay = await agent.execute(replace(context, run_id=uuid4(), run_at=replay_at))
    replayed = agent.variant_build
    assert replay.status is AgentRunStatus.SUCCESS and replayed is not None
    assert replayed.variants == typed.variants
    assert replayed.build.result_id != typed.build.result_id
    assert replayed.build.completed_at == completed_at
    (replay_artifact,) = replay.artifacts
    assert replay_artifact.created_at == completed_at
    replay_path = Path(replay_artifact.storage_reference)
    replay_document = json.loads(replay_path.read_bytes())
    assert replay_document["completed_at"] == completed_at.isoformat()
    assert checkpoint.recorded_at == replay_at
    assert completed_calls == [replay_at, replay_at, completed_at]
    with_replay = {**saved, replay_path.name: replay_path.read_bytes()}
    assert evidence_files(manifest.parent) == with_replay
    assert (await agent.execute(same_run)).status is AgentRunStatus.BLOCKED
    assert agent.variant_build is None
    assert evidence_files(manifest.parent) == with_replay
    assert evidence_files(primary) == original

    async with session_factory() as session:
        job = await session.get_one(t.Job, verified.variant_job_id)
        assert job.status == JobStatus.RUNNING
        assert (
            await session.scalar(select(t.Job.id).where(t.Job.job_type == "VariantPublishJob"))
            is None
        )
        assert (
            await session.scalar(
                select(t.Event.id).where(t.Event.event_name == "VARIANTS_COMPLETED")
            )
            is None
        )


async def test_invalid_context_or_evidence_blocks_before_writes(
    verified_claim: tuple[VariantBuildInput, AgentContext, AgentRunner],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    verified, context, _ = verified_claim
    primary = tmp_path / str(verified.build_job_id)
    original = evidence_files(primary)
    observed = context.run_at
    monkeypatch.setattr(simulated_variant_builder, "_observed_now", lambda: observed)
    job = context.job
    agent = SimulatedVariantBuildAgent(
        verified=verified, evidence_root=tmp_path, allowed_mode="simulation"
    )
    for key in job.input:
        bad_value = True if key == "spec_version" else str(uuid4())
        invalid = job.model_copy(update={"input": {**job.input, key: bad_value}})
        assert (
            await agent.execute(replace(context, job=invalid))
        ).status is AgentRunStatus.BLOCKED, key

    extra_pin: JsonObject = {**job.input, "extra": "ignored"}
    invalid_contexts = (
        replace(context, job=job.model_copy(update={"input": extra_pin})),
        replace(context, job=job.model_copy(update={"job_id": uuid4()})),
        replace(context, job=job.model_copy(update={"object_id": uuid4()})),
        replace(context, job=job.model_copy(update={"workflow_id": uuid4()})),
        replace(context, job=job.model_copy(update={"status": JobStatus.READY})),
        replace(context, job=job.model_copy(update={"job_type": "VariantPublishJob"})),
        replace(context, lease_owner=None),
        replace(context, run_id=verified.qa_run_id),
        replace(context, prompt_sha256="0" * 64),
        replace(context, run_at=verified.build.completed_at - timedelta(microseconds=1)),
        replace(context, run_at=observed + timedelta(microseconds=1)),
        replace(context, run_at=context.run_at.replace(tzinfo=None)),
    )
    cases = [(verified, "simulation", invalid) for invalid in invalid_contexts]
    cases += [
        (verified, "draft", context),
        (replace(verified, snapshot=verified.snapshot + b" "), "simulation", context),
        (replace(verified, checkpoint=verified.checkpoint + b" "), "simulation", context),
    ]
    for source, mode, invalid_context in cases:
        candidate = SimulatedVariantBuildAgent(
            verified=source, evidence_root=tmp_path, allowed_mode=mode
        )
        blocked = await candidate.execute(invalid_context)
        assert blocked.status is AgentRunStatus.BLOCKED
        assert blocked.error is not None and blocked.error.code == "VARIANT_BUILD_BLOCKED"
        assert "build_result" not in blocked.output and not blocked.artifacts
        assert candidate.variant_build is None
        namespace = tmp_path / "a08-variants"
        assert not namespace.exists() or not any(namespace.rglob("*"))

    observed = observed.replace(tzinfo=None)
    assert (await agent.execute(context)).status is AgentRunStatus.BLOCKED
    namespace = tmp_path / "a08-variants"
    assert not namespace.exists() or not any(namespace.rglob("*"))
    assert evidence_files(primary) == original
