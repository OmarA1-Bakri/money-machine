"""Exercise the canonical A09 AgentResult with real A07 fixture bytes."""

import json
from dataclasses import replace
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from uuid import UUID

import pytest

from money_machine.agents.base import AgentContext, AgentDefinition
from money_machine.agents.implementations import simulated_qa_agent
from money_machine.agents.implementations.simulated_qa_agent import SimulatedProductQAAgent
from money_machine.agents.prompt_store import PromptIntegrityError, PromptStore
from money_machine.config.settings import AgentCommissioningState
from money_machine.domain.enums import (
    AgentRunStatus,
    AutonomyMode,
    BranchOutcome,
    JobStatus,
    RetryClass,
    SideEffectClass,
)
from money_machine.domain.models._base import JsonObject, JsonValue
from money_machine.domain.models.common import SuccessContract
from money_machine.domain.models.jobs import AgentResult, JobEnvelope
from money_machine.domain.models.product_spec import ProductSpec
from money_machine.domain.models.products import BuildResult, ProductQAResult
from money_machine.integrations.llm.fake_provider import FakeLLMProvider
from tests.unit.agents.test_simulated_product_qa import (
    _damaged,  # pyright: ignore[reportPrivateUsage]
    _files,  # pyright: ignore[reportPrivateUsage]
    _remove_home_accent,  # pyright: ignore[reportPrivateUsage]
)
from tests.unit.agents.test_simulated_product_qa import built as built

Built = tuple[ProductSpec, BuildResult, Path, bytes, bytes]


def _context(build: BuildResult) -> AgentContext:
    (manifest,) = build.artifacts
    definition = AgentDefinition(
        agent_id="A09",
        name="Product QA",
        contract_version=1,
        system_prompt_reference="agent://A09/system/v1",
        input_contracts=("JobEnvelope", "BuildResult"),
        output_contracts=("AgentResult", "ProductQAResult"),
        allowed_tools=(),
        default_side_effect_class="EXTERNAL_READ",
        timeout_seconds=300,
        commissioning_state=AgentCommissioningState.DESIGNED,
        commissioning_evidence=(),
    )
    return AgentContext(
        job=JobEnvelope(
            job_id=UUID(int=90),
            workflow_id=build.workflow_id,
            object_id=build.product_id,
            job_type="ProductQAJob",
            object_type="products",
            owner_agent_id="A09",
            status=JobStatus.RUNNING,
            input={
                "mode": "simulation",
                "parent_job_id": str(manifest.producing_job_id),
                "agent_run_id": str(manifest.producing_agent_run_id),
                "build_result_id": str(build.result_id),
                "artifact_id": str(manifest.artifact_id),
            },
            scheduled_at=build.completed_at,
            attempt=1,
            max_attempts=3,
            idempotency_key="test-primary-qa",
            side_effect_class=SideEffectClass.EXTERNAL_READ,
            retry_class=RetryClass.SAFE,
            success_contract=SuccessContract(output_model="ProductQAResult"),
        ),
        definition=definition,
        run_id=UUID(int=91),
        prompt_text="A09",
        prompt_reference=definition.system_prompt_reference,
        prompt_sha256="a" * 64,
        prompt_version=1,
        provider=FakeLLMProvider(),
        run_at=build.completed_at,
    )


def _agent(
    built: Built, *, mode: str = AutonomyMode.SIMULATION, snapshot: bytes | None = None
) -> SimulatedProductQAAgent:
    spec, build, _, saved_snapshot, checkpoint = built
    return SimulatedProductQAAgent(
        spec=spec,
        build=build,
        snapshot=saved_snapshot if snapshot is None else snapshot,
        checkpoint=checkpoint,
        allowed_mode=mode,
    )


def _result(result: AgentResult) -> ProductQAResult:
    assert result.status is AgentRunStatus.SUCCESS
    assert result.output["execution_mode"] == "simulation"
    assert result.output["inference_performed"] is False
    qa = ProductQAResult.model_validate_json(json.dumps(result.output["qa_result"]))
    assert result.evidence == qa.evidence
    assert not (result.artifacts or result.effects or result.emitted_events)
    return qa


def _assert_blocked(result: AgentResult) -> None:
    assert result.status is AgentRunStatus.BLOCKED
    assert result.error is not None and not result.error.retryable
    assert "qa_result" not in result.output
    assert not (result.artifacts or result.evidence or result.effects or result.emitted_events)


@pytest.mark.asyncio
async def test_agent_runs_real_primary_qa_and_leaves_evidence_unchanged(
    built: Built, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, build, directory, snapshot, checkpoint = built
    before = _files(directory)
    context = _context(build)
    completed_at = context.run_at + timedelta(seconds=1)
    monkeypatch.setattr(simulated_qa_agent, "_observed_now", lambda: completed_at)
    agent = _agent(built)

    result = await agent.execute(context)
    qa = _result(result)

    assert result == await agent.execute(context)
    other_run = replace(context, run_id=UUID(int=92))
    assert _result(await agent.execute(other_run)).result_id != qa.result_id
    assert result.job_id == context.job.job_id
    assert result.agent_run_id == context.run_id
    assert result.agent_id == "A09"
    assert result.agent_definition_version == context.definition.contract_version
    assert result.prompt_reference == context.prompt_reference
    assert result.prompt_sha256 == context.prompt_sha256
    assert qa.outcome is BranchOutcome.PASS
    assert qa.build_result_id == build.result_id
    (manifest,) = build.artifacts
    assert qa.checked_artifact_ids == (manifest.artifact_id,)
    assert qa.completed_at == completed_at
    assert {e.observed_at for e in qa.evidence} == {completed_at}
    assert all(check.passed and check.evidence == qa.evidence for check in qa.checks)
    assert {e.sha256 for e in qa.evidence} == {
        manifest.sha256,
        sha256(snapshot).hexdigest(),
        sha256(checkpoint).hexdigest(),
    }
    assert _files(directory) == before


@pytest.mark.asyncio
async def test_agent_returns_typed_content_failure(built: Built) -> None:
    _, build, directory, snapshot, _ = built
    before = _files(directory)
    page_id = str(build.provider_object_references["page_id"])
    damaged = _damaged(snapshot, lambda doc: _remove_home_accent(doc, page_id))
    qa = _result(await _agent(built, snapshot=damaged).execute(_context(build)))
    assert qa.outcome is BranchOutcome.FAIL
    assert "PALETTE" in qa.defect_codes
    assert any(check.name == "palette" and not check.passed for check in qa.checks)
    assert _files(directory) == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field", ["parent_job_id", "agent_run_id", "build_result_id", "artifact_id"]
)
async def test_agent_blocks_incorrect_build_lineage(built: Built, field: str) -> None:
    context = _context(built[1])
    changed_input: JsonObject = {**context.job.input, field: str(UUID(int=903))}
    job = context.job.model_copy(update={"input": changed_input})
    _assert_blocked(await _agent(built).execute(replace(context, job=job)))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("job_type", "VariantLinkQAJob"),
        ("owner_agent_id", "A07"),
        ("object_type", "specs"),
        ("status", JobStatus.PENDING),
        ("workflow_id", UUID(int=93)),
        ("object_id", UUID(int=94)),
        ("success_contract", SuccessContract(output_model="BuildResult")),
    ],
)
async def test_agent_blocks_noncanonical_envelope(built: Built, field: str, value: object) -> None:
    context = _context(built[1])
    job = context.job.model_copy(update={field: value})
    _assert_blocked(await _agent(built).execute(replace(context, job=job)))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("persisted", "requested"),
    [
        ("draft", "simulation"),
        ("live", "simulation"),
        ("simulation", "draft"),
        ("simulation", "live"),
    ],
)
async def test_agent_requires_both_simulation_modes(
    built: Built, persisted: str, requested: str
) -> None:
    context = _context(built[1])
    job = context.job.model_copy(update={"input": {**context.job.input, "mode": requested}})
    _assert_blocked(await _agent(built, mode=persisted).execute(replace(context, job=job)))


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", ["fixture_run_id", "spec_id"])
async def test_agent_blocks_noncanonical_input_fields(built: Built, extra: str) -> None:
    context = _context(built[1])
    value: JsonValue = str(UUID(int=95))
    job = context.job.model_copy(update={"input": {**context.job.input, extra: value}})
    _assert_blocked(await _agent(built).execute(replace(context, job=job)))


@pytest.mark.asyncio
async def test_agent_blocks_corrupt_snapshot(built: Built) -> None:
    context = _context(built[1])
    _assert_blocked(await _agent(built, snapshot=b"corrupt").execute(context))


@pytest.mark.asyncio
@pytest.mark.parametrize("observed", ["early", "naive"])
async def test_agent_blocks_invalid_completion_chronology(
    built: Built, monkeypatch: pytest.MonkeyPatch, observed: str
) -> None:
    context = _context(built[1])
    early = context.run_at - timedelta(microseconds=1)
    completed_at = early if observed == "early" else early.replace(tzinfo=None)
    monkeypatch.setattr(simulated_qa_agent, "_observed_now", lambda: completed_at)
    _assert_blocked(await _agent(built).execute(context))


def test_a09_runtime_prompt_loads_with_its_verified_hash() -> None:
    root = Path(__file__).resolve().parents[3]
    expected = (root / "prompts/agents/A09/v1.md").read_text(encoding="utf-8")
    store = PromptStore(root)
    assert store.load("A09", "v1", sha256(expected.encode()).hexdigest()) == expected
    with pytest.raises(PromptIntegrityError):
        store.load("A09", "v1", "0" * 64)
