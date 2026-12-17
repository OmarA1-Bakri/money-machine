"""Durable run lifecycle uses synthetic A07 jobs and isolated PostgreSQL only."""

from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import uuid4

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from money_machine.agents.prompt_store import PromptStore
from money_machine.agents.registry import AgentRegistry
from money_machine.config.settings import TelemetryConfig
from money_machine.domain.enums import AgentRunStatus, JobStatus, RetryClass, SideEffectClass
from money_machine.domain.models._base import JsonObject
from money_machine.domain.models.common import ContractError, SuccessContract
from money_machine.integrations.posthog.client import PostHogClient
from money_machine.observability.agent_runs import AgentRunObserver
from money_machine.observability.correlation import CorrelationContext
from money_machine.observability.logging import StructuredLogSink
from money_machine.persistence.tables import AgentDefinition, AgentRun, Job, PromptVersion
from money_machine.persistence.unit_of_work import UnitOfWork
from tests.integration.factories import make_job, make_shop, make_workflow


def observer(session: AsyncSession) -> AgentRunObserver:
    return AgentRunObserver(
        UnitOfWork(session),
        PostHogClient(config=TelemetryConfig(version=1, enabled=False, allowed_events=())),
        StructuredLogSink(capture=True),
    )


async def setup_run(session: AsyncSession):
    shop = await make_shop(session)
    workflow = await make_workflow(session, shop)
    job = await make_job(
        session, workflow, status="RUNNING", idempotency_key=f"lifecycle:{uuid4()}"
    )
    job.owner_agent_id = "A07"
    job.lease_owner = "fixture-worker"
    job.lease_expires_at = datetime.now(UTC) + timedelta(minutes=5)
    definition = AgentDefinition(
        agent_id="A07",
        name="Synthetic lifecycle builder",
        implementation_version=1,
        contract_version=1,
        default_side_effect_class="EXTERNAL_WRITE",
        default_retry_class="RECONCILE_FIRST",
        timeout_seconds=600,
        commissioning_state="DESIGNED",
        commissioning_evidence=[],
    )
    prompt = PromptVersion(
        prompt_reference="prompt://A07/synthetic-lifecycle",
        version=1,
        sha256="a" * 64,
        source_path="tests/integration/test_agent_run_lifecycle.py",
    )
    session.add_all([definition, prompt])
    await session.flush()
    active = observer(session)
    context = active.begin_run(
        correlation=CorrelationContext(job.id, "A07", workflow.id, attempt=job.attempt),
        agent_definition_id=definition.id,
        agent_definition_version=definition.contract_version,
        prompt_version_id=prompt.id,
        prompt_reference=prompt.prompt_reference,
        prompt_sha256=prompt.sha256,
        run_number=await active.next_run_number(job.id),
        model=None,
        input_payload={"kind": "synthetic lifecycle test"},
    )
    return job, active, context


async def wait_for_agent_runs_lock_waiter(
    session_factory: async_sessionmaker[AsyncSession], *, timeout: float = 30.0
) -> None:
    """Wait until a backend is blocked on an ``agent_runs`` table lock.

    PostgreSQL lock state is observed directly; no fixed delay decides the race.
    """
    import asyncio

    query = text(
        "SELECT count(*) FROM pg_locks WHERE relation = 'agent_runs'::regclass AND NOT granted"
    )
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        async with session_factory() as probe:
            waiting = await probe.scalar(query)
        if waiting:
            return
        await asyncio.sleep(0)
    raise AssertionError("downgrade never blocked on the agent_runs table lock")


async def test_start_is_visible_before_terminal_result(
    session_factory: async_sessionmaker[AsyncSession],
):
    async with session_factory() as session:
        job, active, context = await setup_run(session)
        await active.persist_started_run(context, lease_owner="fixture-worker")
        await session.commit()
        job_id, run_id = job.id, context.run_id
    async with session_factory() as read:
        run = await read.get(AgentRun, run_id)
        assert run is not None
        assert (run.job_id, run.agent_id, run.status) == (job_id, "A07", "RUNNING")
        assert run.completed_at is None and run.error is None and run.output == {}
        assert run.prompt_sha256 == context.prompt_sha256
        assert run.input_hash == context.input_hash
        assert run.execution_context is None
        # Restart can finalize the same durable row, without inventing another run.
        terminal = await observer(read).finalize_run(
            context,
            status=AgentRunStatus.FAILURE,
            output={},
            error=ContractError(code="FIXTURE_INTERRUPTED", message="synthetic failure"),
        )
        await read.commit()
        assert terminal.id == run_id and terminal.completed_at is not None
    async with session_factory() as verify:
        rows = (await verify.scalars(select(AgentRun).where(AgentRun.job_id == job_id))).all()
        assert len(rows) == 1 and rows[0].status == "FAILURE"


async def test_unresolved_restart_and_terminal_replay_are_refused(session_factory):
    async with session_factory() as session:
        job, active, context = await setup_run(session)
        await active.persist_started_run(context, lease_owner="fixture-worker")
        await session.commit()
        job_id = job.id
    async with session_factory() as restarted:
        active = observer(restarted)
        # Reusing the old context cannot claim a fresh execution.
        with pytest.raises(ValueError, match=r"active|started|running"):
            await active.persist_started_run(context, lease_owner="fixture-worker")
        await restarted.rollback()
        await active.finalize_run(context, status=AgentRunStatus.SUCCESS, output={"test": True})
        await restarted.commit()
        with pytest.raises(ValueError, match="terminal"):
            await active.finalize_run(
                context,
                status=AgentRunStatus.FAILURE,
                output={},
                error=ContractError(code="BAD_REPLAY", message="must not replace success"),
            )
        await restarted.rollback()
        rows = (await restarted.scalars(select(AgentRun).where(AgentRun.job_id == job_id))).all()
        assert len(rows) == 1 and rows[0].status == "SUCCESS"


async def test_identity_change_cannot_finalize_another_run(session_factory):
    from dataclasses import replace

    async with session_factory() as session:
        _, active, context = await setup_run(session)
        await active.persist_started_run(context, lease_owner="fixture-worker")
        await session.commit()
        wrong = replace(context, input_hash="f" * 64)
        with pytest.raises(ValueError, match="identity"):
            await active.finalize_run(wrong, status=AgentRunStatus.SUCCESS, output={})
        await session.rollback()
        run = await session.get(AgentRun, context.run_id)
        assert run.status == "RUNNING" and run.completed_at is None


async def test_concurrent_starts_keep_one_unresolved_execution(session_factory):
    import asyncio
    from dataclasses import replace

    async with session_factory() as session:
        _, _, context = await setup_run(session)
        await session.commit()

    async def attempt(candidate):
        async with session_factory() as session:
            try:
                await observer(session).persist_started_run(candidate, lease_owner="fixture-worker")
                await session.commit()
                return True
            except ValueError:
                await session.rollback()
                return False

    outcomes = await asyncio.gather(attempt(context), attempt(replace(context, run_id=uuid4())))
    assert sorted(outcomes) == [False, True]
    async with session_factory() as session:
        rows = (
            await session.scalars(
                select(AgentRun).where(AgentRun.job_id == context.correlation.job_id)
            )
        ).all()
        assert len(rows) == 1 and rows[0].status == "RUNNING"


@pytest.mark.parametrize(
    "outcome,production,database_evidence",
    [
        ("success", False, ()),
        ("success", True, ("fixture:accepted",)),
        ("success", True, ("fixture:different",)),
        ("success", False, ("fixture:accepted",)),
        ("failure", False, ()),
        ("cancelled", False, ()),
        ("wrong_run", False, ()),
        ("wrong_agent", False, ()),
        ("wrong_prompt", False, ()),
    ],
)
async def test_runner_commits_actual_a07_identity_before_execution(
    session_factory, repository_root, outcome, production, database_evidence
):
    import asyncio
    import json
    from dataclasses import replace

    from money_machine.agents.base import AgentRegistryError, BaseAgent
    from money_machine.agents.runtime import AgentRunner
    from money_machine.config.settings import AgentCommissioningState
    from money_machine.domain.models.jobs import AgentResult, JobEnvelope
    from money_machine.integrations.llm.fake_provider import FakeLLMProvider
    from money_machine.persistence.seed import seed

    async with session_factory() as session:
        await seed(session, repository_root=repository_root)
        # The seeded default prompt supplies real lineage; the agent remains a probe.
        shop = await make_shop(session)
        workflow = await make_workflow(session, shop)
        job = await make_job(
            session, workflow, status="RUNNING", idempotency_key=f"runner-lifecycle:{uuid4()}"
        )
        job.owner_agent_id, job.job_type = "A07", "BuildRepairJob"
        job.lease_owner = "fixture-runner"
        job.lease_expires_at = datetime.now(UTC) + timedelta(minutes=5)
        await session.flush()
        envelope = JobEnvelope(
            job_id=job.id,
            workflow_id=workflow.id,
            object_id=job.object_id,
            job_type=job.job_type,
            object_type=job.object_type,
            owner_agent_id="A07",
            status=JobStatus.RUNNING,
            input=job.input,
            scheduled_at=job.scheduled_at,
            attempt=job.attempt,
            max_attempts=job.max_attempts,
            idempotency_key=job.idempotency_key,
            side_effect_class=SideEffectClass(job.side_effect_class),
            retry_class=RetryClass(job.retry_class),
            success_contract=SuccessContract(output_model="AgentResult"),
        )
        seen = []
        registry = AgentRegistry.from_yaml(repository_root)
        definition = registry.get("A07")
        state = (
            AgentCommissioningState.COMMISSIONED
            if database_evidence
            else definition.commissioning_state
        )
        registry_evidence = ("fixture:accepted",) if database_evidence else ()
        registry_definition = replace(
            definition, commissioning_state=state, commissioning_evidence=registry_evidence
        )

        class ProbeRunner(AgentRunner):
            def definition_for_job(self, job):
                return registry_definition

        database_definition = await session.scalar(
            select(AgentDefinition).where(AgentDefinition.agent_id == "A07")
        )
        assert database_definition is not None
        await session.commit()
        async with session_factory() as update:
            updated_definition = await update.get(AgentDefinition, database_definition.id)
            assert updated_definition is not None
            updated_definition.commissioning_state = state.value
            updated_definition.commissioning_evidence = list(database_evidence)
            locked_job = await update.get(Job, envelope.job_id)
            assert locked_job is not None
            locked_job.allowed_mode = "draft"
            await update.commit()

        expected_execution_context = {
            "version": 1,
            "registry_commissioning_state": state.value,
            "database_commissioning_state": state.value,
            "registry_commissioning_evidence_sha256": sha256(
                json.dumps(registry_evidence, separators=(",", ":")).encode()
            ).hexdigest()
            if registry_evidence
            else None,
            "database_commissioning_evidence_sha256": sha256(
                json.dumps(database_evidence, separators=(",", ":")).encode()
            ).hexdigest()
            if database_evidence
            else None,
            "commissioning_agrees": registry_evidence == database_evidence,
            "commissioning_checks_applied": production,
            "allowed_mode_ceiling": "draft",
        }
        forged_context: JsonObject = {"version": 999, "allowed_mode_ceiling": "live"}

        class ProbeAgent(BaseAgent):
            async def execute(self, context):
                nonlocal registry_definition
                async with session_factory() as read:
                    row = await read.get(AgentRun, context.run_id)
                    assert row is not None
                    seen.append(row.id)
                    assert row.status == "RUNNING" and row.completed_at is None
                    assert row.job_id == context.job.job_id and row.agent_id == "A07"
                    assert row.job_attempt == context.job.attempt
                    assert row.prompt_reference == context.prompt_reference
                    assert row.prompt_sha256 == context.prompt_sha256
                    assert row.execution_context == expected_execution_context
                    if outcome == "success":
                        current = await read.get(AgentDefinition, row.agent_definition_id)
                        assert current is not None
                        current.commissioning_state = "SUSPENDED"
                        current.commissioning_evidence = []
                        await read.commit()
                        registry_definition = replace(
                            registry_definition,
                            commissioning_state=AgentCommissioningState.SUSPENDED,
                            commissioning_evidence=(),
                        )
                if outcome == "failure":
                    raise RuntimeError("synthetic agent error")
                if outcome == "cancelled":
                    raise asyncio.CancelledError()
                return AgentResult(
                    job_id=context.job.job_id,
                    agent_run_id=uuid4() if outcome == "wrong_run" else context.run_id,
                    agent_id="A06" if outcome == "wrong_agent" else "A07",
                    agent_definition_version=context.definition.contract_version,
                    prompt_reference=context.prompt_reference,
                    prompt_sha256="b" * 64 if outcome == "wrong_prompt" else context.prompt_sha256,
                    status=AgentRunStatus.SUCCESS,
                    output={"execution_context": forged_context},
                )

        active = observer(session)
        runner = ProbeRunner(
            registry=registry,
            prompt_store=PromptStore(repository_root),
            provider=FakeLLMProvider(),
            observer=active,
        )
        if outcome == "cancelled":
            with pytest.raises(asyncio.CancelledError):
                await runner.execute(
                    session,
                    job=envelope,
                    agent=ProbeAgent(),
                    production=False,
                    lease_owner="fixture-runner",
                )
            await session.rollback()
            with pytest.raises(ValueError, match="unresolved active"):
                await runner.execute(
                    session,
                    job=envelope,
                    agent=ProbeAgent(),
                    production=False,
                    lease_owner="fixture-runner",
                )
        elif outcome.startswith("wrong_"):
            with pytest.raises(AgentRegistryError):
                await runner.execute(
                    session,
                    job=envelope,
                    agent=ProbeAgent(),
                    production=False,
                    lease_owner="fixture-runner",
                )
        else:
            result, receipt = await runner.execute(
                session,
                job=envelope,
                agent=ProbeAgent(),
                production=production,
                lease_owner="fixture-runner",
            )
            assert result.agent_run_id == receipt.run_id == seen[0]
        await session.rollback()
        assert len(seen) == 1
        async with session_factory() as read:
            row = await read.get(AgentRun, seen[0])
            assert row is not None
            expected = (
                "RUNNING"
                if outcome == "cancelled"
                else ("SUCCESS" if outcome == "success" else "FAILURE")
            )
            assert row.status == expected
            assert row.execution_context == expected_execution_context
            if outcome == "success":
                assert row.output == {"execution_context": forged_context}
            assert (row.completed_at is None) == (outcome == "cancelled")
        if outcome != "cancelled":
            assert all(record["agent_run_id"] == str(seen[0]) for record in active.log_sink.records)


@pytest.mark.parametrize("change", ["cancel", "attempt", "lease"])
async def test_start_refreshes_cached_job_under_lock(session_factory, change):

    async with session_factory() as cached:
        job, active, context = await setup_run(cached)
        await cached.commit()
        async with session_factory() as other:
            current = await other.get(Job, job.id)
            if change == "cancel":
                current.status = "CANCELLED"
            elif change == "attempt":
                current.attempt += 1
            else:
                current.lease_owner = "new-worker"
            await other.commit()
        with pytest.raises(ValueError, match="matching running job and lease"):
            await active.persist_started_run(context, lease_owner="fixture-worker")
        await cached.rollback()
        assert list(await cached.scalars(select(AgentRun))) == []


async def test_explicit_transaction_is_refused_without_committing_caller(
    session_factory, repository_root
):
    from sqlalchemy import text

    from money_machine.agents.base import AgentRegistryError, BaseAgent
    from money_machine.agents.runtime import AgentRunner
    from money_machine.integrations.llm.fake_provider import FakeLLMProvider

    class UncalledAgent(BaseAgent):
        async def execute(self, context):
            raise AssertionError("must not execute")

    runner = AgentRunner.from_repository_root(repository_root, provider=FakeLLMProvider())
    async with session_factory() as session, session.begin():
        job_row, _, _ = await setup_run(session)
        from money_machine.domain.models.jobs import JobEnvelope

        job = JobEnvelope(
            job_id=job_row.id,
            workflow_id=job_row.workflow_id,
            object_id=job_row.object_id,
            job_type=job_row.job_type,
            object_type=job_row.object_type,
            owner_agent_id="A07",
            status=JobStatus.RUNNING,
            input=job_row.input,
            scheduled_at=job_row.scheduled_at,
            attempt=job_row.attempt,
            max_attempts=job_row.max_attempts,
            idempotency_key=job_row.idempotency_key,
            side_effect_class=SideEffectClass(job_row.side_effect_class),
            retry_class=RetryClass(job_row.retry_class),
            success_contract=SuccessContract(output_model="AgentResult"),
        )
        with pytest.raises(AgentRegistryError, match="dedicated implicit-transaction"):
            await runner.execute(
                session,
                job=job,
                agent=UncalledAgent(),
                production=False,
                lease_owner="fixture-worker",
            )
        assert await session.scalar(text("SELECT 1")) == 1
        assert list(await session.scalars(select(AgentRun))) == []


async def test_a07_cannot_insert_a_terminal_run_without_its_start(session_factory):
    async with session_factory() as session:
        _, active, context = await setup_run(session)
        with pytest.raises(ValueError, match="persisted started run"):
            await active.finalize_run(context, status=AgentRunStatus.SUCCESS, output={})
        assert list(await session.scalars(select(AgentRun))) == []


@pytest.mark.parametrize(
    "invalid",
    ["running_completed", "running_output", "terminal_incomplete", "failure_without_error"],
)
async def test_database_enforces_active_and_terminal_shapes(session_factory, invalid):
    from sqlalchemy.exc import IntegrityError

    async with session_factory() as session:
        _, active, context = await setup_run(session)
        run = await active.persist_started_run(context, lease_owner="fixture-worker")
        await session.commit()
        if invalid == "running_completed":
            run.completed_at = datetime.now(UTC)
        elif invalid == "running_output":
            run.output = {"fake": "success"}
        elif invalid == "terminal_incomplete":
            run.status = "SUCCESS"
        else:
            run.status, run.completed_at = "FAILURE", datetime.now(UTC)
        with pytest.raises(IntegrityError):
            await session.flush()
        await session.rollback()
        kept = await session.get(AgentRun, context.run_id)
        assert kept.status == "RUNNING" and kept.completed_at is None


async def test_lifecycle_migration_preserves_terminal_history_and_refuses_unresolved_downgrade(
    session_factory, migrated_url, repository_root
):
    import asyncio

    from tests.integration.alembic_support import downgrade, upgrade

    async with session_factory() as session:
        _, active, context = await setup_run(session)
        await active.persist_started_run(context, lease_owner="fixture-worker")
        await session.commit()
    with pytest.raises(RuntimeError, match="remain RUNNING"):
        await asyncio.to_thread(downgrade, migrated_url, repository_root, "b2c3d4e5f6a7")
    async with session_factory() as session:
        active = observer(session)
        run = await active.finalize_run(
            context, status=AgentRunStatus.SUCCESS, output={"test": True}
        )
        await session.commit()
        before = (run.id, run.started_at, run.completed_at, run.prompt_sha256, run.output)
    await asyncio.to_thread(downgrade, migrated_url, repository_root, "b2c3d4e5f6a7")
    await asyncio.to_thread(upgrade, migrated_url, repository_root)
    async with session_factory() as session:
        run = await session.get(AgentRun, context.run_id)
        assert (run.id, run.started_at, run.completed_at, run.prompt_sha256, run.output) == before
        assert run.status == "SUCCESS"
        assert run.execution_context is None


async def test_persisted_start_stamps_the_observed_utc_clock(session_factory):
    """A caller-supplied context clock cannot backdate the durable start."""
    async with session_factory() as session:
        _, active, context = await setup_run(session)
        context.started_at = datetime.now(UTC) - timedelta(days=3)
        before = datetime.now(UTC)
        run = await active.persist_started_run(context, lease_owner="fixture-worker")
        after = datetime.now(UTC)
        assert before <= run.started_at <= after
        assert context.started_at == run.started_at
        await session.commit()


@pytest.mark.parametrize("offset", [timedelta(days=-2), timedelta(days=2)])
async def test_runner_keeps_logical_run_at_and_stamps_the_observed_start(
    session_factory, repository_root, offset
):
    """Logical run_at reaches the agent; the durable start and completion are real."""
    from money_machine.agents.base import BaseAgent
    from money_machine.agents.runtime import AgentRunner
    from money_machine.domain.models.jobs import AgentResult, JobEnvelope
    from money_machine.integrations.llm.fake_provider import FakeLLMProvider
    from money_machine.persistence.seed import seed

    logical_run_at = datetime.now(UTC) + offset
    seen = []
    async with session_factory() as session:
        await seed(session, repository_root=repository_root)
        shop = await make_shop(session)
        workflow = await make_workflow(session, shop)
        job = await make_job(
            session, workflow, status="RUNNING", idempotency_key=f"observed:{uuid4()}"
        )
        job.owner_agent_id, job.job_type = "A07", "BuildRepairJob"
        job.lease_owner = "fixture-runner"
        job.lease_expires_at = datetime.now(UTC) + timedelta(minutes=5)
        await session.flush()
        envelope = JobEnvelope(
            job_id=job.id,
            workflow_id=workflow.id,
            object_id=job.object_id,
            job_type=job.job_type,
            object_type=job.object_type,
            owner_agent_id="A07",
            status=JobStatus.RUNNING,
            input=job.input,
            scheduled_at=job.scheduled_at,
            attempt=job.attempt,
            max_attempts=job.max_attempts,
            idempotency_key=job.idempotency_key,
            side_effect_class=SideEffectClass(job.side_effect_class),
            retry_class=RetryClass(job.retry_class),
            success_contract=SuccessContract(output_model="AgentResult"),
        )

        class ClockProbe(BaseAgent):
            async def execute(self, context):
                seen.append(context.run_at)
                return AgentResult(
                    job_id=context.job.job_id,
                    agent_run_id=context.run_id,
                    agent_id="A07",
                    agent_definition_version=context.definition.contract_version,
                    prompt_reference=context.prompt_reference,
                    prompt_sha256=context.prompt_sha256,
                    status=AgentRunStatus.SUCCESS,
                    output={"logical_run_at": context.run_at.isoformat()},
                )

        active = observer(session)
        runner = AgentRunner(
            registry=AgentRegistry.from_yaml(repository_root),
            prompt_store=PromptStore(repository_root),
            provider=FakeLLMProvider(),
            observer=active,
        )
        result, receipt = await runner.execute(
            session,
            job=envelope,
            agent=ClockProbe(),
            production=False,
            run_at=logical_run_at,
            lease_owner="fixture-runner",
        )
        assert result.status is AgentRunStatus.SUCCESS
        async with session_factory() as read:
            row = await read.get(AgentRun, result.agent_run_id)
            assert row is not None
            assert row.started_at != logical_run_at
            if offset < timedelta(0):
                assert logical_run_at < row.started_at
            else:
                assert logical_run_at > row.completed_at
            assert row.completed_at >= row.started_at
            assert row.completed_at - row.started_at < timedelta(seconds=60)
            assert receipt.started_at == row.started_at
            assert receipt.completed_at == row.completed_at
        await session.rollback()
    assert seen == [logical_run_at]


async def test_started_run_derives_the_commissioning_gate_it_executes(
    session_factory, repository_root
):
    from dataclasses import replace

    from money_machine.agents.base import AgentNotCommissionedError
    from money_machine.config.settings import AgentCommissioningState

    registry_definition = AgentRegistry.from_yaml(repository_root).get("A07")

    async with session_factory() as session:
        _, active, context = await setup_run(session)
        # The retired caller attestation cannot be supplied at all.
        with pytest.raises(TypeError, match="commissioning_checks_applied"):
            await active.persist_started_run(
                context,
                lease_owner="fixture-worker",
                commissioning_checks_applied=True,
            )
        await session.rollback()

    async with session_factory() as session:
        _, active, context = await setup_run(session)
        # Requesting production makes the persisted gate itself run and fail closed.
        with pytest.raises(AgentNotCommissionedError, match="production execution requires"):
            await active.persist_started_run(
                context,
                lease_owner="fixture-worker",
                registry_definition=registry_definition,
                production=True,
            )
        await session.rollback()
        assert list(await session.scalars(select(AgentRun))) == []

    commissioned = replace(
        registry_definition,
        commissioning_state=AgentCommissioningState.COMMISSIONED,
        commissioning_evidence=("fixture:accepted",),
    )
    async with session_factory() as session:
        _, active, context = await setup_run(session)
        run = await active.persist_started_run(
            context,
            lease_owner="fixture-worker",
            registry_definition=commissioned,
            production=True,
        )
        assert run.execution_context is not None
        assert run.execution_context["commissioning_checks_applied"] is True
        await session.commit()


async def test_production_a07_start_without_registry_definition_fails_before_insert(
    session_factory,
):
    """A requested production start cannot silently skip its evidence stamp."""
    async with session_factory() as session:
        _, active, context = await setup_run(session)
        with pytest.raises(ValueError, match="registry definition"):
            await active.persist_started_run(context, lease_owner="fixture-worker", production=True)
        assert list(await session.scalars(select(AgentRun))) == []
        # Explicit simulation remains allowed and stores a historical SQL NULL.
        run = await active.persist_started_run(context, lease_owner="fixture-worker")
        assert run.execution_context is None
        await session.commit()
    async with session_factory() as verify:
        kept = await verify.get(AgentRun, context.run_id)
        assert kept is not None and kept.execution_context is None
        assert kept.status == "RUNNING" and kept.completed_at is None


async def test_start_evidence_and_identity_are_write_once_across_sessions(
    session_factory, repository_root
):
    registry_definition = AgentRegistry.from_yaml(repository_root).get("A07")
    async with session_factory() as session:
        _, active, context = await setup_run(session)
        run = await active.persist_started_run(
            context, lease_owner="fixture-worker", registry_definition=registry_definition
        )
        await session.commit()
        run_id = run.id
        started_at = run.started_at
        execution_context = run.execution_context
    assert execution_context is not None

    async with session_factory() as other:
        refused = (
            {"execution_context": {**execution_context, "allowed_mode_ceiling": "live"}},
            {"execution_context": None},
            {"started_at": started_at - timedelta(seconds=1)},
            {"lease_owner": "second-session"},
        )
        for values in refused:
            with pytest.raises(IntegrityError, match="write-once"):
                await other.execute(update(AgentRun).where(AgentRun.id == run_id).values(**values))
            await other.rollback()

        terminal_at = started_at + timedelta(seconds=1)
        result = await other.execute(
            update(AgentRun)
            .where(AgentRun.id == run_id)
            .values(status="SUCCESS", output={"terminal": True}, completed_at=terminal_at)
        )
        assert result.rowcount == 1
        await other.commit()

    async with session_factory() as verify:
        row = await verify.get(AgentRun, run_id)
        assert row is not None
        assert row.status == "SUCCESS" and row.completed_at == terminal_at
        assert row.started_at == started_at
        assert row.lease_owner == "fixture-worker"
        assert row.execution_context == execution_context


async def test_historical_null_start_context_cannot_be_retrofitted(session_factory):
    async with session_factory() as session:
        _, active, context = await setup_run(session)
        await active.persist_started_run(context, lease_owner="fixture-worker")
        await session.commit()
        run_id = context.run_id
    async with session_factory() as other:
        row = await other.get(AgentRun, run_id)
        assert row is not None and row.execution_context is None
        with pytest.raises(IntegrityError, match="write-once"):
            await other.execute(
                update(AgentRun)
                .where(AgentRun.id == run_id)
                .values(
                    execution_context={
                        "version": 1,
                        "registry_commissioning_state": "COMMISSIONED",
                        "database_commissioning_state": "COMMISSIONED",
                        "registry_commissioning_evidence_sha256": "a" * 64,
                        "database_commissioning_evidence_sha256": "a" * 64,
                        "commissioning_agrees": True,
                        "commissioning_checks_applied": True,
                        "allowed_mode_ceiling": "live",
                    }
                )
            )
        await other.rollback()
    async with session_factory() as verify:
        kept = await verify.get(AgentRun, run_id)
        assert kept is not None and kept.execution_context is None


async def test_destructive_downgrade_refuses_stamped_start_evidence(
    session_factory, migrated_url, repository_root
):
    import asyncio

    from tests.integration.alembic_support import downgrade

    registry_definition = AgentRegistry.from_yaml(repository_root).get("A07")
    async with session_factory() as session:
        _, active, context = await setup_run(session)
        await active.persist_started_run(
            context, lease_owner="fixture-worker", registry_definition=registry_definition
        )
        await session.commit()
    async with session_factory() as session:
        await observer(session).finalize_run(
            context, status=AgentRunStatus.SUCCESS, output={"test": True}
        )
        await session.commit()
    with pytest.raises(RuntimeError, match="retain start evidence"):
        await asyncio.to_thread(downgrade, migrated_url, repository_root, "c3d4e5f6a7b8")
    async with session_factory() as session:
        row = await session.get(AgentRun, context.run_id)
        assert row is not None and row.execution_context is not None
        assert row.status == "SUCCESS"


async def test_downgrade_holds_the_agent_runs_lock_across_its_evidence_check(
    test_database, repository_root
):
    """Evidence committed while a downgrade waits must still stop the drop.

    A writer persists start evidence and leaves it uncommitted. The downgrade must
    take the table lock before reading evidence, so it waits instead of deciding on
    the pre-insert snapshot. Once the writer commits, the evidence is seen and the
    downgrade refuses rather than dropping the column underneath it.
    """
    import asyncio
    from contextlib import suppress

    from money_machine.config.runtime import DatabaseSettings
    from money_machine.persistence.database import create_engine, create_session_factory
    from tests.integration.alembic_support import downgrade, upgrade

    registry_definition = AgentRegistry.from_yaml(repository_root).get("A07")
    await asyncio.to_thread(upgrade, test_database, repository_root, "d4e5f6a7b8c9")
    engine = create_engine(DatabaseSettings(url=test_database))
    session_factory = create_session_factory(engine)
    try:
        async with session_factory() as setup:
            _, _, context = await setup_run(setup)
            await setup.commit()

        async with session_factory() as writer:
            await observer(writer).persist_started_run(
                context,
                lease_owner="fixture-worker",
                registry_definition=registry_definition,
            )
            task = asyncio.create_task(
                asyncio.to_thread(downgrade, test_database, repository_root, "c3d4e5f6a7b8")
            )
            try:
                await wait_for_agent_runs_lock_waiter(session_factory)
                await writer.commit()
                with pytest.raises(RuntimeError, match="retain start evidence"):
                    await task
            finally:
                if not task.done():
                    await writer.rollback()
                    with suppress(Exception):
                        await task

        async with session_factory() as verify:
            row = await verify.get(AgentRun, context.run_id)
            assert row is not None and row.execution_context is not None
            column = await verify.scalar(
                text(
                    "SELECT count(*) FROM information_schema.columns"
                    " WHERE table_name = 'agent_runs' AND column_name = 'execution_context'"
                )
            )
            trigger = await verify.scalar(
                text(
                    "SELECT count(*) FROM pg_trigger"
                    " WHERE tgname = 'agent_runs_start_is_write_once' AND NOT tgisinternal"
                )
            )
            version = await verify.scalar(text("SELECT version_num FROM alembic_version"))
        assert column == 1 and trigger == 1
        assert version == "d4e5f6a7b8c9"
    finally:
        await engine.dispose()


async def test_start_evidence_trigger_and_function_are_live(engine):
    async with engine.connect() as connection:
        trigger = await connection.scalar(
            text(
                "SELECT count(*) FROM pg_trigger"
                " WHERE tgname = 'agent_runs_start_is_write_once' AND NOT tgisinternal"
            )
        )
        function = await connection.scalar(
            text(
                "SELECT count(*) FROM pg_proc"
                " WHERE proname = 'money_machine_protect_agent_run_start'"
            )
        )
    assert trigger == 1
    assert function == 1
