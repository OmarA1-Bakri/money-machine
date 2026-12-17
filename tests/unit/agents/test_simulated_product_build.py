"""Exercise A07 through the runtime context and its durable fixture files."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from money_machine.agents.base import AgentContext, AgentDefinition
from money_machine.agents.implementations import simulated_product_build
from money_machine.agents.implementations.notion_product_builder import (
    BUILD_PHASES,
    ProductBuildError,
)
from money_machine.agents.implementations.simulated_product_build import SimulatedProductBuildAgent
from money_machine.application.fixture_provider import durable_probe
from money_machine.config.settings import AgentCommissioningState
from money_machine.domain.enums import (
    AgentRunStatus,
    AutonomyMode,
    JobStatus,
    RetryClass,
    SideEffectClass,
)
from money_machine.domain.models.common import SuccessContract
from money_machine.domain.models.jobs import JobEnvelope
from money_machine.domain.models.product_spec import ProductSpec
from money_machine.domain.models.products import BuildResult
from money_machine.integrations.llm.fake_provider import FakeLLMProvider
from tests.unit.agents.test_notion_product_builder_variants import planner_spec

WHEN = datetime(2026, 12, 12, 12, tzinfo=UTC)


def _context(spec: ProductSpec) -> AgentContext:
    definition = AgentDefinition(
        agent_id="A07",
        name="Notion Product Builder",
        contract_version=1,
        system_prompt_reference="agent://A07/system/v1",
        input_contracts=("ProductSpec",),
        output_contracts=("BuildResult",),
        allowed_tools=(),
        default_side_effect_class="EXTERNAL_WRITE",
        timeout_seconds=300,
        commissioning_state=AgentCommissioningState.DESIGNED,
        commissioning_evidence=(),
    )
    return AgentContext(
        job=JobEnvelope(
            job_id=uuid4(),
            workflow_id=spec.workflow_id,
            object_id=spec.product_id,
            job_type="ProductBuildJob",
            object_type="products",
            owner_agent_id="A07",
            status=JobStatus.RUNNING,
            input={
                "mode": "simulation",
                "parent_job_id": str(uuid4()),
                "workflow_id": str(spec.workflow_id),
                "product_id": str(spec.product_id),
                "spec_id": str(spec.spec_id),
                "spec_version": spec.version,
                "dedupe_result_id": str(uuid4()),
            },
            scheduled_at=WHEN,
            attempt=1,
            max_attempts=3,
            idempotency_key="test-primary",
            side_effect_class=SideEffectClass.EXTERNAL_WRITE,
            retry_class=RetryClass.IDEMPOTENT,
            success_contract=SuccessContract(output_model="BuildResult"),
        ),
        definition=definition,
        run_id=uuid4(),
        prompt_text="",
        prompt_reference=definition.system_prompt_reference,
        prompt_sha256="0" * 64,
        prompt_version=1,
        provider=FakeLLMProvider(),
        run_at=WHEN,
    )


def _files(directory: Path) -> dict[Path, bytes]:
    return {path.relative_to(directory): path.read_bytes() for path in directory.iterdir()}


@pytest.mark.asyncio
async def test_a07_runs_six_primary_phases_and_produces_run_bound_manifest(tmp_path: Path) -> None:
    spec = planner_spec()
    context = _context(spec)
    agent = SimulatedProductBuildAgent(
        spec=spec, evidence_root=tmp_path, allowed_mode=AutonomyMode.SIMULATION
    )
    before = datetime.now(UTC)

    result = await agent.execute(context)
    after = datetime.now(UTC)

    assert result.status is AgentRunStatus.SUCCESS
    assert result.agent_id == "A07"
    assert result.effects == result.emitted_events == ()
    assert result.output["execution_mode"] == "simulation"
    assert result.output["inference_performed"] is False
    build = BuildResult.model_validate_json(json.dumps(result.output["build_result"]))
    assert (build.spec_id, build.product_id, build.workflow_id) == (
        spec.spec_id,
        spec.product_id,
        spec.workflow_id,
    )
    assert build.build_kind == "PRIMARY"
    assert build.checkpoint_names == BUILD_PHASES
    (artifact,) = result.artifacts
    assert build.artifacts == result.artifacts
    assert artifact.producing_job_id == context.job.job_id
    assert artifact.producing_agent_run_id == context.run_id
    path = Path(artifact.storage_reference)
    directory = tmp_path / str(context.job.job_id)
    assert path.parent == directory
    data = path.read_bytes()
    assert artifact.sha256 == sha256(data).hexdigest()
    assert artifact.byte_size == len(data)
    observation = json.loads((directory / f"primary-run-times-{context.run_id}.json").read_bytes())
    started_at = datetime.fromisoformat(observation["started_at"])
    completed_at = datetime.fromisoformat(observation["completed_at"])
    assert before <= started_at <= completed_at <= after
    assert build.completed_at == completed_at == artifact.created_at
    manifest = json.loads(data)
    assert manifest["producing_job_id"] == str(context.job.job_id)
    assert manifest["producing_agent_run_id"] == str(context.run_id)
    assert manifest["dedupe_result_id"] == context.job.input["dedupe_result_id"]
    assert manifest["checkpoint_names"] == list(BUILD_PHASES)
    assert manifest["execution_mode"] == "simulation"
    assert manifest["inference_performed"] is False
    assert set(manifest["files"]) == {
        "build-checkpoint.json",
        "product-spec.json",
        "fixture-notion.json",
        f"primary-run-times-{context.run_id}.json",
    }
    for filename, fingerprint in manifest["files"].items():
        body = (directory / filename).read_bytes()
        assert fingerprint == {"byte_size": len(body), "sha256": sha256(body).hexdigest()}
    checkpoint = json.loads((directory / "build-checkpoint.json").read_bytes())
    assert datetime.fromisoformat(checkpoint["recorded_at"]) == started_at
    references = checkpoint["provider_object_references"]
    assert {"variants", "qa", "fact_ledger"}.isdisjoint(references)
    probe = durable_probe(directory / "fixture-notion.json", require_existing=True)
    assert build.provider_object_references["page_id"] in probe.pages
    shared = {record["database_id"] for record in references["shared_databases"]}
    assert len(shared) == 6 and shared.issubset(probe.databases)
    assert all(page.is_published is False for page in probe.pages.values())

    before_replay = _files(directory)
    later = context.run_at + timedelta(hours=1)
    assert await agent.execute(replace(context, run_at=later)) == result
    assert _files(directory) == before_replay

    retry = replace(context, run_id=uuid4(), run_at=later)
    retried = await agent.execute(retry)
    (new_artifact,) = retried.artifacts
    new_observation = json.loads(
        (directory / f"primary-run-times-{retry.run_id}.json").read_bytes()
    )
    new_completed_at = datetime.fromisoformat(new_observation["completed_at"])
    retried_build = BuildResult.model_validate_json(json.dumps(retried.output["build_result"]))
    assert new_completed_at >= completed_at
    assert retried_build.completed_at == new_completed_at
    assert new_artifact.created_at == new_completed_at
    assert new_artifact.producing_agent_run_id == retry.run_id
    assert new_artifact.artifact_id != artifact.artifact_id
    after_retry = _files(directory)
    assert set(after_retry) - set(before_replay) == {
        Path(new_artifact.storage_reference).relative_to(directory),
        Path(f"primary-run-times-{retry.run_id}.json"),
    }
    assert all(after_retry[key] == value for key, value in before_replay.items())

    different_dedupe = JobEnvelope.model_validate(
        {
            **context.job.model_dump(),
            "input": {**context.job.input, "dedupe_result_id": str(uuid4())},
        }
    )
    with pytest.raises(ProductBuildError, match="manifest does not match"):
        await agent.execute(replace(retry, job=different_dedupe, run_id=uuid4()))
    assert _files(directory) == after_retry


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("job_type", "DedupeJob"),
        ("object_type", "product_specs"),
        ("owner_agent_id", "A06"),
        ("object_id", UUID(int=80)),
        ("workflow_id", UUID(int=81)),
        ("input.workflow_id", str(UUID(int=81))),
        ("input.product_id", str(UUID(int=80))),
        ("input.spec_id", str(UUID(int=82))),
        ("input.spec_version", 999),
        ("input.spec_version", True),
        ("input.dedupe_result_id", "bad"),
        ("input.parent_job_id", None),
        ("input.mode", "draft"),
        ("input.mode", None),
        ("definition.agent_id", "A06"),
    ],
)
@pytest.mark.asyncio
async def test_a07_rejects_unbound_jobs_before_writes(
    tmp_path: Path, field: str, value: object
) -> None:
    spec = planner_spec()
    context = _context(spec)
    root = tmp_path / "evidence"
    agent = SimulatedProductBuildAgent(
        spec=spec, evidence_root=root, allowed_mode=AutonomyMode.SIMULATION
    )
    if field == "definition.agent_id":
        context = replace(context, definition=replace(context.definition, agent_id="A06"))
    else:
        job = context.job.model_dump()
        if field.startswith("input."):
            job["input"][field.removeprefix("input.")] = value
        else:
            job[field] = value
        context = replace(context, job=type(context.job).model_validate(job))

    with pytest.raises(ProductBuildError):
        await agent.execute(context)

    assert not root.exists()


@pytest.mark.parametrize("mode", [AutonomyMode.DRAFT, AutonomyMode.LIVE])
@pytest.mark.asyncio
async def test_a07_rejects_non_simulation_authority(tmp_path: Path, mode: AutonomyMode) -> None:
    spec = planner_spec()
    agent = SimulatedProductBuildAgent(spec=spec, evidence_root=tmp_path, allowed_mode=mode)

    with pytest.raises(ProductBuildError, match="simulation"):
        await agent.execute(_context(spec))

    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "damage",
    [
        "build-checkpoint.json",
        "fixture-notion.json",
        "manifest",
        "missing-checkpoint",
        "missing-observation",
        "observation",
    ],
)
@pytest.mark.asyncio
async def test_a07_rejects_corrupt_state_without_overwriting_evidence(
    tmp_path: Path, damage: str
) -> None:
    spec = planner_spec()
    context = _context(spec)
    agent = SimulatedProductBuildAgent(
        spec=spec, evidence_root=tmp_path, allowed_mode=AutonomyMode.SIMULATION
    )
    result = await agent.execute(context)
    directory = tmp_path / str(context.job.job_id)
    observation = directory / f"primary-run-times-{context.run_id}.json"
    if damage == "missing-checkpoint":
        (directory / "build-checkpoint.json").unlink()
    elif damage == "missing-observation":
        observation.unlink()
    elif damage == "observation":
        observation.write_bytes(b"{invalid\n")
    elif damage == "manifest":
        path = Path(result.artifacts[0].storage_reference)
        path.write_bytes(path.read_bytes() + b" ")
    else:
        (directory / damage).write_bytes(b"{invalid\n")
    damaged = _files(directory)

    with pytest.raises(ProductBuildError):
        await agent.execute(context)

    assert _files(directory) == damaged


@pytest.mark.parametrize(
    ("damage", "message"),
    [
        ("missing-observation", "primary build evidence file is unavailable"),
        ("corrupt-observation", "primary build manifest does not match verified evidence"),
        ("corrupt-manifest", "primary build manifest does not match verified evidence"),
    ],
)
@pytest.mark.asyncio
async def test_a07_refuses_new_run_when_earlier_run_evidence_is_damaged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str, message: str
) -> None:
    monkeypatch.setattr(simulated_product_build, "_observed_now", lambda: WHEN)
    spec = planner_spec()
    first = replace(_context(spec), run_id=UUID(int=1))
    second = replace(first, run_id=UUID(int=2))
    retry = replace(first, run_id=UUID(int=3))
    agent = SimulatedProductBuildAgent(
        spec=spec, evidence_root=tmp_path, allowed_mode=AutonomyMode.SIMULATION
    )
    original = await agent.execute(first)
    later = await agent.execute(second)
    assert original.status is later.status is AgentRunStatus.SUCCESS
    directory = tmp_path / str(first.job.job_id)
    (manifest,) = original.artifacts
    observation = directory / f"primary-run-times-{first.run_id}.json"
    if damage == "missing-observation":
        observation.unlink()
    elif damage == "corrupt-observation":
        observation.write_bytes(observation.read_bytes() + b" ")
    else:
        path = Path(manifest.storage_reference)
        path.write_bytes(path.read_bytes() + b" ")
    damaged = _files(directory)

    with pytest.raises(ProductBuildError, match=message):
        await agent.execute(retry)

    assert set(directory.iterdir()) == {directory / name for name in damaged}
    assert _files(directory) == damaged
