"""Launch one durable A05 job with signed fixture authority and synthetic HTTP."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import timedelta
from hashlib import sha256
from pathlib import Path

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from sqlalchemy import select

from money_machine.agents.registry import AgentRegistry
from money_machine.cli import inference
from money_machine.config.runtime import load_runtime_settings
from money_machine.config.settings import AgentCommissioningState
from money_machine.integrations.llm.inference_trace import InferenceTrace
from money_machine.persistence import tables as t
from tests.integration.factories import make_job
from tests.integration.test_inference_authorization import completion, setup_case
from tests.unit.test_inference_launcher import (
    launcher_env,
    mock_read_only_mount,
    revoke_grant,
    write_grant,
)


@pytest.mark.parametrize("scenario", ["valid", "revoked_before_call", "wrong_prompt"])
async def test_launcher_runs_only_exact_authorized_job(
    scenario, migrated_url, session_factory, repository_root, tmp_path, monkeypatch
):
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return completion()

    directory = tmp_path / "authority"
    mock_read_only_mount(monkeypatch, directory)
    key = Ed25519PrivateKey.generate()
    trace_root = tmp_path / "mlflow"
    env = launcher_env(directory, key, trace_root)
    env["MONEY_MACHINE_DATABASE_URL"] = migrated_url
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    import mlflow

    client = mlflow.MlflowClient(tracking_uri=env["MLFLOW_TRACKING_URI"])
    experiment = client.create_experiment(
        "synthetic", artifact_location=(trace_root / "artifacts").as_uri()
    )
    monkeypatch.setenv("MONEY_MACHINE_A05_MLFLOW_EXPERIMENT_ID", experiment)
    case = await setup_case(
        session_factory, repository_root, tmp_path, handler, InferenceTrace(experiment)
    )

    prompt = repository_root / "prompts/agents/A05/v1.md"
    prompt_digest = sha256(prompt.read_bytes()).hexdigest()
    async with session_factory() as session:
        job = await session.get(t.Job, case.grant.job_id)
        workflow = await session.get(t.WorkflowRun, case.grant.workflow_id)
        prompt_record = await session.scalar(
            select(t.PromptVersion).where(
                t.PromptVersion.prompt_reference == "agent://A05/system/v1"
            )
        )
        assert job and workflow and prompt_record
        job.status = "READY"
        job.attempt = 0
        job.lease_owner = None
        job.lease_expires_at = None
        prompt_record.sha256 = prompt_digest
        unrelated = await make_job(
            session,
            workflow,
            retry_class="RECONCILE_FIRST",
            scheduled_at=job.scheduled_at - timedelta(seconds=1),
        )
        unrelated.owner_agent_id = "A05"
        unrelated.job_type = "ProductStrategyJob"
        unrelated_id = unrelated.id
        await session.commit()

    grant = case.grant.model_copy(
        update={"prompt_sha256": "0" * 64 if scenario == "wrong_prompt" else prompt_digest}
    )
    path = write_grant(directory, key, grant)
    if scenario == "revoked_before_call":
        start_trace = InferenceTrace.start

        def start_and_revoke(trace, bindings):
            trace_id = start_trace(trace, bindings)
            revoke_grant(path)
            return trace_id

        monkeypatch.setattr(InferenceTrace, "start", start_and_revoke)

    definitions = {d.agent_id: d for d in AgentRegistry.from_yaml(repository_root).roster()}
    definitions["A05"] = replace(
        definitions["A05"], commissioning_state=AgentCommissioningState.TESTED
    )

    def fixture_registry(_: Path) -> AgentRegistry:
        return AgentRegistry(definitions)

    monkeypatch.setattr(AgentRegistry, "from_yaml", fixture_registry)
    build_runtime = inference.build_runtime
    test_environment = {**env, "APP_ENV": "test", "MONEY_MACHINE_LLM_API_KEY": "synthetic"}

    def build_synthetic_runtime(job_id, settings):
        return build_runtime(
            job_id,
            replace(settings, runtime=load_runtime_settings(test_environment)),
            transport=httpx.MockTransport(handler),
        )

    monkeypatch.setattr(inference, "build_runtime", build_synthetic_runtime)
    exit_code = await asyncio.to_thread(inference.main, [str(grant.job_id)])
    if scenario == "revoked_before_call":
        assert not path.exists()
    async with session_factory() as session:
        job = await session.get(t.Job, grant.job_id)
        other = await session.get(t.Job, unrelated_id)
        spec = await session.scalar(select(t.ProductSpec))
        assert other and other.status == "READY" and other.attempt == 0
        assert job
        if scenario != "valid":
            assert exit_code == 1 and not requests and spec is None
            return
        assert exit_code == 0 and job.status == "SUCCEEDED"
        assert spec and spec.producing_job_id == grant.job_id
        assert spec.title == "Weekly Planner"

    (request,) = requests
    assert request.url.host == "synthetic.invalid"
    assert request.headers["OpenAI-Project"] == grant.project
    body = json.loads(request.content)
    assert body["model"] == grant.model
    assert body["max_completion_tokens"] == grant.max_completion_tokens
    (trace,) = client.search_traces(locations=[experiment])
    (span,) = client.get_trace(trace.info.trace_id, display=False).data.spans
    assert span.inputs["job_id"] == str(grant.job_id)
    assert span.inputs["prompt_sha256"] == prompt_digest
    assert span.inputs["mode"] == "synthetic"
    assert span.outputs["title"] == "Weekly Planner"
