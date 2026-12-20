"""PostgreSQL 16 one-shot execution with synthetic OpenAI transport only."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Coroutine
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from money_machine.agents.prompt_store import PromptStore
from money_machine.agents.registry import AgentRegistry
from money_machine.agents.runtime import AgentRunner
from money_machine.application.inference_authorization import InferenceGrant, digest
from money_machine.application.product_inference import InferenceRuntime
from money_machine.config.runtime import load_runtime_settings
from money_machine.config.settings import AgentCommissioningState
from money_machine.domain.models.jobs import AgentResult
from money_machine.integrations.llm.fake_provider import FakeLLMProvider
from money_machine.integrations.llm.inference_trace import InferenceTrace
from money_machine.orchestration.leases import claim_ready_job
from money_machine.orchestration.worker import (
    _execute_job_with_runner,  # pyright: ignore[reportPrivateUsage]
)
from money_machine.persistence import tables as t
from money_machine.persistence.seed import seed
from money_machine.persistence.unit_of_work import UnitOfWork
from tests.fixtures.product_strategy_fixtures import QUALIFIED_CANDIDATE
from tests.integration.factories import make_job, make_shop, make_workflow


class LocalTrace(InferenceTrace):
    def start(self, bindings):
        return "synthetic"

    def failed(self, trace_id):
        pass

    def finish(self, trace_id, draft, usage):
        pass


@dataclass
class Case:
    sessions: async_sessionmaker[AsyncSession]
    runner: AgentRunner
    runtime: InferenceRuntime
    grant: InferenceGrant

    async def run(self, runtime: InferenceRuntime | None) -> AgentResult | None:
        async with self.sessions() as session:
            row = await session.get(t.Job, self.grant.job_id)
            assert row
            return await _execute_job_with_runner(
                self.runner,
                UnitOfWork(session),
                row,
                "test-worker",
                datetime.now(UTC),
                inference=runtime,
            )


async def setup_case(
    session_factory: async_sessionmaker[AsyncSession],
    repository_root: Path,
    tmp_path: Path,
    handler: Callable[[httpx.Request], Coroutine[None, None, httpx.Response]],
    trace: InferenceTrace,
) -> Case:
    prompt = tmp_path / "prompts/agents/A05/v1.md"
    prompt.parent.mkdir(parents=True)
    prompt.write_text(
        "## Purpose\nSynthetic planner\n## Input Contract\nCandidate\n"
        "## Output Contract\nProductDraft\n## Instructions\nSix hubs, 45-55 pages\n"
        "## Tool Permissions\nNone\n"
    )
    registry = AgentRegistry.from_yaml(repository_root)
    definitions = {d.agent_id: d for d in registry.roster()}
    definitions["A05"] = replace(
        definitions["A05"], commissioning_state=AgentCommissioningState.TESTED
    )
    runner = AgentRunner(
        registry=AgentRegistry(definitions),
        prompt_store=PromptStore(tmp_path),
        provider=FakeLLMProvider(),
    )
    now = datetime.now(UTC)
    async with session_factory() as session:
        await seed(session, repository_root=repository_root)
        definition = await session.scalar(
            select(t.AgentDefinition).where(t.AgentDefinition.agent_id == "A05")
        )
        assert definition
        definition.commissioning_state = "TESTED"
        prompt_sha = sha256(prompt.read_bytes()).hexdigest()
        existing = await session.scalar(
            select(t.PromptVersion).where(
                t.PromptVersion.prompt_reference == "agent://A05/system/v1"
            )
        )
        if existing is None:
            session.add(
                t.PromptVersion(
                    prompt_reference="agent://A05/system/v1",
                    version=1,
                    sha256=prompt_sha,
                    source_path="prompts/agents/A05/v1.md",
                )
            )
        else:
            existing.sha256 = prompt_sha
        shop = await make_shop(session)
        workflow = await make_workflow(session, shop)
        research_job = await make_job(session, workflow, status="SUCCEEDED")
        research = t.ResearchRun(
            id=uuid4(),
            job_id=research_job.id,
            workflow_id=workflow.id,
            source_policy_version="synthetic",
            completed_at=now,
        )
        session.add(research)
        job = await make_job(session, workflow, retry_class="RECONCILE_FIRST", scheduled_at=now)
        job.owner_agent_id = "A05"
        job.job_type = "ProductStrategyJob"
        job.idempotency_key = f"a05:strategy:{workflow.id}"
        job.side_effect_class = "EXTERNAL_SPEND"
        job.success_contract = {"output_model": "ProductStrategyResult"}
        job.input = {
            "job_id": str(job.id),
            "workflow_id": str(workflow.id),
            "research_run_id": str(research.id),
            "candidates": [json.loads(json.dumps(asdict(QUALIFIED_CANDIDATE), default=str))],
        }
        grant = InferenceGrant(
            grant_id=uuid4(),
            job_id=job.id,
            workflow_id=workflow.id,
            shop_id=shop.id,
            project="proj_test",
            model="synthetic-model",
            mode="simulation",
            input_sha256=digest(job.input),
            prompt_sha256=prompt_sha,
            valid_from=now,
            expires_at=now + timedelta(minutes=5),
            budget_microusd=50000,
            context_tokens=20000,
            max_completion_tokens=1024,
            input_microusd_per_token=2,
            output_microusd_per_token=5,
        )
        await session.flush()
        assert (
            await claim_ready_job(
                session, worker_id="test-worker", now=now, lease_duration=timedelta(minutes=5)
            )
            is job
        )
        await session.commit()
    settings = load_runtime_settings(
        environ={"APP_ENV": "test", "MONEY_MACHINE_LLM_API_KEY": "synthetic"}
    )
    runtime = InferenceRuntime(
        job.id,
        settings,
        lambda _: grant,
        grant.project,
        grant.model,
        trace,
        httpx.MockTransport(handler),
    )
    return Case(session_factory, runner, runtime, grant)


def completion() -> httpx.Response:
    return httpx.Response(
        200,
        headers={"x-request-id": "req_synthetic"},
        json={
            "id": "chatcmpl-synthetic",
            "model": "synthetic-model",
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {
                        "content": json.dumps(
                            {
                                "title": "Weekly Planner",
                                "buyer_problem": "person@example.test",
                                "flagship_feature": "https://private.invalid",
                                "hubs": [
                                    {
                                        "name": name,
                                        "description": "internal secret",
                                        "page_count": 8,
                                    }
                                    for name in (
                                        "Plan",
                                        "Track",
                                        "Reflect",
                                        "Goals",
                                        "Review",
                                        "Archive",
                                    )
                                ],
                            }
                        )
                    },
                }
            ],
            "usage": {"prompt_tokens": 156, "completion_tokens": 200, "total_tokens": 356},
        },
    )


async def test_authority_and_commissioning_before_any_call(
    session_factory, repository_root, tmp_path
):
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request):
        requests.append(request)
        return completion()

    case = await setup_case(session_factory, repository_root, tmp_path, handler, LocalTrace("0"))
    assert await case.run(None) is None
    grant = case.grant
    for changes in (
        {"shop_id": uuid4()},
        {"workflow_id": uuid4()},
        {"job_id": uuid4()},
        {"input_sha256": "b" * 64},
        {"prompt_sha256": "b" * 64},
        {"model": "different"},
        {"project": "proj_different"},
        {"mode": "live"},
        {"budget_microusd": 1},
        {"expires_at": datetime.now(UTC) - timedelta(seconds=1)},
    ):
        invalid = grant.model_copy(update=changes)

        def read(_, g: InferenceGrant = invalid) -> InferenceGrant:
            return g

        await case.run(replace(case.runtime, read_grant=read))

    def revoked(_: UUID) -> None:
        return None

    await case.run(replace(case.runtime, read_grant=revoked))
    await case.run(replace(case.runtime, transport=None))
    case.runner = AgentRunner.from_repository_root(repository_root, provider=FakeLLMProvider())
    await case.run(case.runtime)
    async with session_factory() as session:
        assert await session.scalar(select(t.IdempotencyRecord)) is None
    assert requests == []


@pytest.mark.parametrize("failure", ["timeout", "trace", "invalid", "revoked", "crash"])
async def test_no_replay(session_factory, repository_root, tmp_path, failure):
    requests: list[httpx.Request] = []

    class Trace(LocalTrace):
        def finish(self, trace_id, draft, usage):
            if failure == "trace":
                raise RuntimeError("trace unavailable")

    async def handler(request: httpx.Request):
        requests.append(request)
        async with session_factory() as session:
            reservation = await session.scalar(select(t.IdempotencyRecord))
            attempt = await session.scalar(select(t.EffectAttempt))
            assert reservation and reservation.operation.startswith("A05:45120:")
            assert reservation.completed_at is None
            assert attempt and attempt.effect_state == "UNKNOWN"
        if failure == "timeout":
            raise httpx.ReadTimeout("synthetic")
        if failure == "crash":
            raise asyncio.CancelledError
        if failure == "invalid":
            return httpx.Response(200, json={"model": "substitution"})
        return completion()

    case = await setup_case(session_factory, repository_root, tmp_path, handler, Trace("0"))
    if failure == "revoked":
        reads = iter([case.grant, case.grant, None])

        def revoke(_: UUID) -> InferenceGrant | None:
            return next(reads, None)

        case.runtime = replace(case.runtime, read_grant=revoke)
    if failure == "crash":
        with pytest.raises(asyncio.CancelledError):
            await case.run(case.runtime)
    else:
        result = await case.run(case.runtime)
        assert result and result.status == (
            "BLOCKED" if failure == "trace" else "UNCERTAIN_EXTERNAL_EFFECT"
        )
    async with session_factory() as session:
        job = await session.get(t.Job, case.grant.job_id)
        assert job
        attempts = list(
            await session.scalars(
                select(t.EffectAttempt).order_by(t.EffectAttempt.reconciliation_attempt)
            )
        )
        assert [a.effect_state for a in attempts] == (
            ["UNKNOWN", "CONFIRMED"] if failure == "trace" else ["UNKNOWN"]
        )
        assert all(a.idempotency_key == job.idempotency_key for a in attempts)
        assert job.status == {"trace": "BLOCKED", "crash": "RUNNING"}.get(
            failure, "UNCERTAIN_EXTERNAL_EFFECT"
        )
        assert await session.scalar(select(t.ProductSpec)) is None
        job.status = "RUNNING"
        job.lease_owner = "test-worker"
        job.lease_expires_at = datetime.now(UTC) + timedelta(minutes=2)
        job.attempt += 1
        await session.commit()

    def renewed(_: UUID) -> InferenceGrant:
        return case.grant

    assert await case.run(replace(case.runtime, read_grant=renewed)) is None
    assert len(requests) == (0 if failure == "revoked" else 1)


async def test_concurrent_duplicate(session_factory, repository_root, tmp_path):
    entered = asyncio.Event()
    resume = asyncio.Event()
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request):
        requests.append(request)
        entered.set()
        await resume.wait()
        return completion()

    case = await setup_case(session_factory, repository_root, tmp_path, handler, LocalTrace("0"))
    async with asyncio.TaskGroup() as group:
        first = group.create_task(case.run(case.runtime))
        try:
            await asyncio.wait_for(entered.wait(), timeout=15)
            assert await case.run(case.runtime) is None
        finally:
            resume.set()
    result = first.result()
    assert result and result.status == "SUCCESS"
    assert len(requests) == 1
