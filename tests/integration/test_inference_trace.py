"""Execution-time trace read back via the local SDK. All HTTP is synthetic."""

from __future__ import annotations

import json

import httpx
import pytest
from sqlalchemy import select

from money_machine.integrations.llm.inference_trace import InferenceTrace
from money_machine.persistence import tables as t
from tests.integration.test_inference_authorization import completion, setup_case


async def test_local_sdk_trace_and_pinned_spec(
    session_factory, repository_root, tmp_path, monkeypatch
):
    monkeypatch.setenv("MLFLOW_DISABLE_TELEMETRY", "true")
    monkeypatch.setenv("MLFLOW_ENABLE_ASYNC_TRACE_LOGGING", "false")
    monkeypatch.setenv("MLFLOW_ENABLE_OTLP_EXPORTER", "false")
    mlflow = pytest.importorskip("mlflow")
    # Restore the SDK's unset state so later launcher tests can select their own URI.
    from mlflow.tracking._tracking_service.utils import (
        _use_tracking_uri,  # pyright: ignore[reportPrivateUsage]
    )

    uri = f"sqlite:///{tmp_path / 'tracking.sqlite3'}"
    monkeypatch.setenv("MLFLOW_TRACKING_URI", uri)
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request):
        requests.append(request)
        return completion()

    with _use_tracking_uri(uri):
        client = mlflow.MlflowClient(tracking_uri=uri)
        experiment = client.create_experiment(
            "synthetic", artifact_location=(tmp_path / "artifacts").as_uri()
        )
        case = await setup_case(
            session_factory, repository_root, tmp_path, handler, InferenceTrace(experiment)
        )
        result = await case.run(case.runtime)
        assert result and result.status == "SUCCESS"
        (request,) = requests
        assert request.url.host == "synthetic.invalid"
        assert request.headers["OpenAI-Project"] == case.grant.project
        body = json.loads(request.content)
        assert body["model"] == case.grant.model
        assert body["max_completion_tokens"] == 1024
        assert body["response_format"]["json_schema"]["strict"]
        assert "Synthetic planner" in body["messages"][0]["content"]
        async with session_factory() as session:
            run = await session.get(t.AgentRun, result.agent_run_id)
            spec = await session.scalar(select(t.ProductSpec))
            job = await session.get(t.Job, case.grant.job_id)
            assert job and job.status == "SUCCEEDED"
            assert run and run.token_count == 356 and run.model == case.grant.model
            assert run.output["primary_candidate"]["total_score"] == 34
            assert spec and spec.build_spec == run.output["product_spec"]
            assert spec.title == "Weekly Planner" and spec.producing_agent_run_id == run.id
            assert spec.hubs[0]["name"] == "Plan"
        (trace,) = client.search_traces(locations=[experiment])
        (span,) = client.get_trace(trace.info.trace_id, display=False).data.spans
        assert span.inputs["agent_run_id"] == str(result.agent_run_id)
        assert span.inputs["mode"] == "synthetic"
        assert span.outputs["title"] == "Weekly Planner"
        assert span.outputs["usage"]["request_id"] == "req_synthetic"
        assert span.outputs["usage"]["response_id"] == "chatcmpl-synthetic"
        assert span.outputs["usage"]["total_tokens"] == 356
        assert span.outputs["flagship_feature"] == "[redacted]"
        for hidden in ("person@example", "private.invalid", "internal secret", "Synthetic planner"):
            assert hidden not in str(trace.to_dict())
