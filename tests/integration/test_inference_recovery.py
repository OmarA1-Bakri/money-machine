"""A05 recovery using the original PostgreSQL job, run and local MLflow SDK."""

import asyncio
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select

from money_machine.cli import inference_recovery
from money_machine.integrations.llm.inference_trace import InferenceTrace
from money_machine.orchestration import engine, worker
from money_machine.persistence import tables as t
from tests.integration.test_inference_authorization import completion, setup_case


@pytest.mark.parametrize("fault", ["cancel", "trace", "unknown", "missing"])
async def test_recovery(
    session_factory, migrated_url, repository_root, tmp_path, monkeypatch, fault
):
    monkeypatch.setenv("MLFLOW_DISABLE_TELEMETRY", "true")
    monkeypatch.setenv("MLFLOW_ENABLE_ASYNC_TRACE_LOGGING", "false")
    monkeypatch.setenv("MLFLOW_ENABLE_OTLP_EXPORTER", "false")
    mlflow = pytest.importorskip("mlflow")
    uri = f"sqlite:///{tmp_path / 'tracking.sqlite3'}"
    monkeypatch.setenv("MLFLOW_TRACKING_URI", uri)
    monkeypatch.setenv("MONEY_MACHINE_DATABASE_URL", migrated_url)
    monkeypatch.setenv("APP_ENV", "test")
    tmp_path.chmod(0o700)
    requests = []

    async def handler(request: httpx.Request):
        requests.append(request)
        if fault == "unknown":
            raise asyncio.CancelledError
        return completion()

    class Interrupted(InferenceTrace):
        def finish(self, trace_id, draft, usage):
            if fault == "trace":
                raise RuntimeError("trace interrupted")
            super().finish(trace_id, draft, usage)
            raise asyncio.CancelledError

    # Restore the SDK's unset state so later launcher tests can select their own URI.
    from mlflow.tracking._tracking_service.utils import (
        _use_tracking_uri,  # pyright: ignore[reportPrivateUsage]
    )

    with _use_tracking_uri(uri):
        client = mlflow.MlflowClient()
        experiment = client.create_experiment(
            "synthetic", artifact_location=(tmp_path / "artifacts").as_uri()
        )
        case = await setup_case(
            session_factory, repository_root, tmp_path, handler, Interrupted(experiment)
        )
        if fault == "trace":
            result = await case.run(case.runtime)
            assert result and result.status == "BLOCKED"
        else:
            with pytest.raises(asyncio.CancelledError):
                await case.run(case.runtime)
        job_id = case.grant.job_id
        now = datetime.now(UTC) + timedelta(minutes=10)
        async with session_factory() as session:
            run = (await session.scalars(select(t.AgentRun))).one()
            run_id = run.id
            if fault != "unknown":
                assert run.output and "Weekly Planner" in str(run.output)
            if fault == "missing":
                run.output = {}
            await engine.run_scheduler_once(session, now=now)
            await session.commit()
        if fault != "trace":
            for state in ("CONFIRMED", "ABSENT"):
                async with session_factory() as session:
                    with pytest.raises(engine.EngineError, match="A05"):
                        await engine.reconcile_uncertain_effect(
                            session,
                            job_id=job_id,
                            effect_state=state,
                            provider_object_id="synthetic" if state == "CONFIRMED" else None,
                            now=now,
                        )
                    await session.commit()
        trace = InferenceTrace(experiment)
        expected = fault in ("cancel", "trace")
        monkeypatch.setenv("MONEY_MACHINE_A05_MLFLOW_EXPERIMENT_ID", experiment)
        args = [str(job_id), str(run_id)]
        if expected:
            async with session_factory() as holder, session_factory() as duplicate:
                await holder.get(t.Job, job_id, with_for_update=True)
                assert not await worker.recover_inference(duplicate, job_id, run_id, trace)

            def unavailable(*args, **kwargs):
                raise RuntimeError("synthetic readback failure")

            with monkeypatch.context() as failure:
                failure.setattr(mlflow.MlflowClient, "get_trace", unavailable)
                assert await asyncio.to_thread(inference_recovery.main, args) == 1
            async with session_factory() as session:
                assert await session.scalar(select(t.ProductSpec)) is None
                assert await session.scalar(select(t.AgentRun.status)) == "BLOCKED"
        assert await asyncio.to_thread(inference_recovery.main, args) == (0 if expected else 1)
        async with session_factory() as session:
            assert not await worker.recover_inference(session, job_id, run_id, trace)
            await session.commit()
        async with session_factory() as session:
            job = await session.get(t.Job, job_id)
            run = (await session.scalars(select(t.AgentRun))).one()
            assert run.id == run_id and job
            assert (job.status == "SUCCEEDED") == expected
            states = list(
                await session.scalars(
                    select(t.EffectAttempt.effect_state).order_by(
                        t.EffectAttempt.reconciliation_attempt
                    )
                )
            )
            assert states == (["UNKNOWN"] if fault == "unknown" else ["UNKNOWN", "CONFIRMED"])
            specs = list(await session.scalars(select(t.ProductSpec)))
            assert len(specs) == int(expected)
            if expected:
                assert run.status == "SUCCESS" and run.token_count == 356
                assert specs[0].build_spec == run.output["product_spec"]
                assert specs[0].title == "Weekly Planner"
                (record,) = client.search_traces(locations=[experiment])
                (span,) = client.get_trace(record.info.trace_id, display=False).data.spans
                assert span.inputs["agent_run_id"] == str(run_id)
                assert span.outputs["title"] == "Weekly Planner"
                assert "person@example" not in str(record.to_dict())
        assert len(requests) == 1


async def test_ordinary_worker_excludes_strategy(session_factory, repository_root, tmp_path):
    from tests.integration.test_inference_authorization import LocalTrace

    async def handler(request: httpx.Request):
        raise AssertionError

    case = await setup_case(session_factory, repository_root, tmp_path, handler, LocalTrace("0"))
    async with session_factory() as session:
        job = await session.get(t.Job, case.grant.job_id)
        assert job
        job.status = "READY"
        job.lease_owner = job.lease_expires_at = job.heartbeat_at = None
        await session.flush()
        assert (
            await engine.run_worker_once(session, worker_id="ordinary", now=datetime.now(UTC))
            is None
        )
