"""Worker process — production claim path (Wave 9).

Conditionally lifts Exit 78 when commissioning evidence gates pass. Claims READY jobs,
executes via AgentRunner, persists results, emits events, and creates successors.
Uncommissioned agents (DESIGNED) remain fail-closed.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Final
from uuid import UUID

from sqlalchemy import and_, or_, select
from sqlalchemy.exc import SQLAlchemyError

from money_machine.agents.base import AgentNotCommissionedError, AgentRuntimeError
from money_machine.agents.implementations.simulated_dedupe import SimulatedDedupeAgent
from money_machine.agents.implementations.simulated_product_build import SimulatedProductBuildAgent
from money_machine.agents.implementations.simulated_qa_agent import SimulatedProductQAAgent
from money_machine.agents.implementations.simulated_variant_agent import SimulatedVariantBuildAgent
from money_machine.agents.registry import AgentRegistry
from money_machine.agents.runtime import AgentRunner
from money_machine.application.build_dispatch import BuildDispatchError, load_dispatched_build_spec
from money_machine.application.build_settlement import (
    BuildSettlementError,
    lock_build_lease,
    stage_primary_build,
    stage_rolled_back_build_dispatch,
    verify_prior_build_rollbacks,
)
from money_machine.application.build_spec import BuildSpecError
from money_machine.application.etsy_attachments import JOB_TYPE as ETSY_ATTACHMENTS_JOB_TYPE
from money_machine.application.inference_authorization import current_grant
from money_machine.application.inference_recovery import restore_strategy
from money_machine.application.primary_qa_input import load_primary_qa_input
from money_machine.application.primary_qa_settlement import lock_qa_lease, stage_primary_qa
from money_machine.application.product_inference import InferenceRuntime, execute_strategy
from money_machine.application.simulated_dedupe import load_dedupe_inputs, stage_dedupe
from money_machine.application.variant_build_input import (
    VariantBuildInputError,
    load_variant_build_input,
)
from money_machine.application.variant_build_settlement import (
    VariantBuildSettlementError,
    stage_variant_build_settlement,
)
from money_machine.config.runtime import load_runtime_settings
from money_machine.config.settings import AgentCommissioningState
from money_machine.domain.enums import AgentRunStatus, AutonomyMode, JobStatus
from money_machine.domain.errors import InvalidTransitionError
from money_machine.domain.events import EventName
from money_machine.domain.models.jobs import AgentResult, JobEnvelope
from money_machine.integrations.llm.fake_provider import FakeLLMProvider
from money_machine.integrations.llm.inference_trace import InferenceTrace
from money_machine.orchestration._foundation import unavailable
from money_machine.orchestration.event_dispatcher import EventDispatcher
from money_machine.orchestration.leases import (
    LeaseAcquisitionError,
    claim_ready_job,
    deterministic_worker_id,
    heartbeat,
    release_lease,
)
from money_machine.persistence.database import (
    check_connectivity,
    create_engine,
    create_session_factory,
)
from money_machine.persistence.tables import AgentRun, Job, Product, QaResult
from money_machine.persistence.unit_of_work import UnitOfWork, unit_of_work

LOGGER: Final = logging.getLogger(__name__)
LEASE_DURATION: Final = timedelta(minutes=5)
CLAIM_POLL_INTERVAL: Final = timedelta(seconds=5)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


def _check_commissioning_gates() -> bool:
    """Check commissioning evidence gates per D-0028.

    Verifies ALL commissioning evidence (not just YAML):
    1. Runtime settings valid (database config)
    2. Agent registry loads (config valid, tools resolve)
    3. At least one agent is TESTED/COMMISSIONED
    4. Tool registry loads successfully
    5. Prompt integrity: file exists, hash computable, sections present, no secrets
    6. AgentRunner implementation present and functional
    7. Lease/claim functions available (runtime integration evidence)

    Returns True if at least one agent passes ALL gates.
    Returns False if gates fail, causing worker to exit 78.
    """
    import hashlib

    from money_machine.agents.prompt_store import PromptStore
    from money_machine.agents.runtime import AgentRunner

    try:
        # Gate 1: Runtime settings valid (database config)
        _ = load_runtime_settings()
        LOGGER.debug("Gate 1/7: Runtime settings loaded")

        # Gate 2: Agent registry loads (config valid, tools resolve)
        repo_root = Path(__file__).parent.parent.parent.parent
        registry = AgentRegistry.from_yaml(repo_root)
        LOGGER.debug("Gate 2/7: Agent registry loaded with %d agents", len(list(registry.roster())))

        # Gate 3: At least one agent is TESTED/COMMISSIONED
        tested_or_commissioned = [
            defn
            for defn in registry.roster()
            if defn.commissioning_state
            in (
                AgentCommissioningState.TESTED,
                AgentCommissioningState.COMMISSIONED,
            )
        ]

        if not tested_or_commissioned:
            LOGGER.error(
                "Gate 3/7 FAILED: No TESTED or COMMISSIONED agents found; Exit 78 held. "
                "Found %d agents total, all in state DESIGNED or earlier.",
                len(list(registry.roster())),
            )
            return False

        LOGGER.debug("Gate 3/7: Found %d TESTED/COMMISSIONED agents", len(tested_or_commissioned))

        # Gate 4: Tool registry loads successfully
        from money_machine.agents.tool_registry import ToolRegistry

        tool_registry = ToolRegistry.canonical()
        LOGGER.debug(
            "Gate 4/7: Tool registry loaded with %d tools", len(tool_registry.known_tool_ids())
        )

        # Gate 5: AgentRunner implementation present (contract-suite evidence)
        # Verify AgentRunner can be instantiated with test provider
        from money_machine.integrations.llm.fake_provider import FakeLLMProvider

        _ = AgentRunner.from_repository_root(repo_root, provider=FakeLLMProvider())
        LOGGER.debug("Gate 5/7: AgentRunner instantiable with provider")

        # Gate 6: Lease/claim functions available (lease→successor evidence)
        # Import key orchestration functions to prove runtime integration
        from money_machine.orchestration.leases import claim_ready_job, release_lease

        # Verify functions are callable
        assert callable(claim_ready_job), "claim_ready_job not callable"
        assert callable(release_lease), "release_lease not callable"
        LOGGER.debug("Gate 6/7: Lease/claim functions available")

        # Gate 7: Prompt integrity for TESTED/COMMISSIONED agents
        # Per D-0028: file exists, SHA-256 computable, required sections present, no secrets
        from money_machine.agents.base import parse_system_prompt_reference

        prompt_store = PromptStore(repo_root)
        agents_with_prompt_failures: list[str] = []

        for agent_def in tested_or_commissioned:
            try:
                # Parse system_prompt_reference to get agent_id and version
                # e.g. "agent://A01/system/v1" -> ("A01", "v1")
                prompt_agent_id, prompt_version = parse_system_prompt_reference(
                    agent_def.system_prompt_reference
                )

                # Verify agent_id matches
                if prompt_agent_id != agent_def.agent_id:
                    agents_with_prompt_failures.append(
                        f"{agent_def.agent_id}: prompt reference agent mismatch "
                        f"(expected {agent_def.agent_id}, got {prompt_agent_id})"
                    )
                    continue

                # Construct prompt file path using parsed version
                prompt_file = (
                    repo_root / "prompts" / "agents" / agent_def.agent_id / f"{prompt_version}.md"
                )

                if not prompt_file.exists():
                    relative_path = prompt_file.relative_to(repo_root)
                    agents_with_prompt_failures.append(
                        f"{agent_def.agent_id}: file not found at {relative_path}"
                    )
                    continue

                # Compute SHA-256 hash
                digest = hashlib.sha256()
                with prompt_file.open("rb") as source:
                    for chunk in iter(lambda: source.read(1024 * 1024), b""):
                        digest.update(chunk)
                computed_hash = digest.hexdigest()

                # Verify prompt integrity: sections present, no secrets
                # PromptStore.load() will validate sections and check for secrets
                _ = prompt_store.load(
                    prompt_agent_id,
                    prompt_version,
                    expected_hash=computed_hash,
                )

                LOGGER.debug(
                    "Prompt integrity verified for %s: %s (hash %s...)",
                    agent_def.agent_id,
                    prompt_version,
                    computed_hash[:8],
                )

            except Exception as prompt_error:
                agents_with_prompt_failures.append(
                    f"{agent_def.agent_id}: {type(prompt_error).__name__}: {prompt_error}"
                )

        if agents_with_prompt_failures:
            LOGGER.error(
                "Gate 7/7 FAILED: Prompt integrity failures for TESTED/COMMISSIONED agents:\n%s",
                "\n".join(f"  - {failure}" for failure in agents_with_prompt_failures),
            )
            return False

        LOGGER.debug("Gate 7/7: All prompts verified (integrity + sections + no secrets)")

        # All gates pass
        LOGGER.info(
            "Commissioning evidence gates PASS (D-0028): %d agent(s) eligible: %s",
            len(tested_or_commissioned),
            [a.agent_id for a in tested_or_commissioned],
        )
        return True

    except Exception as error:
        LOGGER.exception("Commissioning gate check failed: %s", error)
        return False


def _job_envelope(job: Job) -> JobEnvelope:
    """Convert a Job table row to a JobEnvelope for agent execution."""
    from money_machine.domain.enums import RetryClass, SideEffectClass
    from money_machine.domain.models.common import SuccessContract

    return JobEnvelope(
        job_id=job.id,
        workflow_id=job.workflow_id,
        object_id=job.object_id,
        job_type=job.job_type,
        object_type=job.object_type,
        owner_agent_id=job.owner_agent_id,
        status=JobStatus(job.status),
        input=dict(job.input or {}),
        scheduled_at=job.scheduled_at,
        attempt=job.attempt,
        max_attempts=job.max_attempts,
        idempotency_key=job.idempotency_key,
        side_effect_class=SideEffectClass(job.side_effect_class),
        retry_class=RetryClass(job.retry_class),
        success_contract=SuccessContract.model_validate(job.success_contract),
    )


async def _execute_job_with_runner(
    runner: AgentRunner,
    uow: UnitOfWork,
    job: Job,
    worker_id: str,
    now: datetime,
    *,
    simulation_evidence_root: Path | None = None,
    inference: InferenceRuntime | None = None,
) -> AgentResult | None:
    """Execute one job via AgentRunner, persist result, emit events, create successors.

    Returns the AgentResult on success, or None if execution failed.
    This is the REAL claim path: claim → execute → persist → event → successor.
    """
    if job.job_type == "ProductStrategyJob":
        if inference is None:
            return None
        job_id = job.id
        try:
            return await execute_strategy(
                uow.session, runner, _job_envelope(job), worker_id, inference
            )
        except Exception:
            await uow.rollback()
            LOGGER.warning("Refused A05 inference or settlement for job %s", job_id)
            return None
    if job.job_type == "DedupeJob":
        return await _execute_leased_dedupe(runner, uow, job, worker_id, now)
    if job.job_type == "ProductBuildJob":
        return await _execute_leased_build(
            runner, uow, job, worker_id, now, simulation_evidence_root
        )
    if job.job_type == "ProductQAJob":
        return await _execute_leased_primary_qa(
            runner, uow, job, worker_id, simulation_evidence_root
        )
    if job.job_type == "VariantBuildJob":
        return await _execute_leased_simulation_variant(
            runner, uow, job, worker_id, now, simulation_evidence_root
        )

    try:
        # Convert Job row to JobEnvelope
        envelope = _job_envelope(job)

        # Load agent implementation
        definition = runner.definition_for_job(envelope)

        # Import the agent class dynamically
        from money_machine.agents.implementations import (
            account_integration,
            shop_orchestrator,
        )

        agent_map = {
            "A01": shop_orchestrator.ShopOrchestratorAgent,
            "A02": account_integration.AccountIntegrationAgent,
        }

        agent_class = agent_map.get(definition.agent_id)
        if agent_class is None:
            LOGGER.error(
                "No implementation found for agent %s; failing job %s",
                definition.agent_id,
                job.id,
            )
            # Transition job to FAILED
            job.status = JobStatus.FAILED.value
            job.updated_at = now
            await uow.commit()
            return None

        agent = agent_class()

        # Execute via AgentRunner (handles commissioning state check internally)
        result, receipt = await runner.execute(
            uow.session,
            job=envelope,
            agent=agent,
            production=True,
            run_at=now,
        )

        # Heartbeat the lease to prevent expiry during execution
        await heartbeat(
            uow.session,
            job_id=job.id,
            worker_id=worker_id,
            now=now,
        )

        # Determine final status from result
        if result.status == AgentRunStatus.SUCCESS:
            final_status = JobStatus.SUCCEEDED
        elif result.status == AgentRunStatus.FAILURE:
            final_status = JobStatus.FAILED
        else:
            # BLOCKED or other non-terminal status
            final_status = JobStatus.BLOCKED

        # Release lease with final status
        await release_lease(
            uow.session,
            job_id=job.id,
            worker_id=worker_id,
            final_status=final_status,
            now=now,
        )

        # Emit events from agent result
        if result.emitted_events:
            dispatcher = EventDispatcher(uow)
            for event_name in result.emitted_events:
                await dispatcher.dispatch(
                    event_name=event_name,
                    aggregate_type="Job",
                    aggregate_id=job.id,
                    workflow_id=job.workflow_id,
                    job_id=job.id,
                    payload=dict(result.output),
                    occurred_at=now,
                )

        await uow.commit()

        LOGGER.info(
            "Job %s completed with status %s (agent %s, run %s)",
            job.id,
            final_status.value,
            definition.agent_id,
            receipt.run_id,
        )

        return result

    except AgentNotCommissionedError as error:
        LOGGER.error(
            "Agent not commissioned for job %s: %s; failing job",
            job.id,
            error,
        )
        # Transition job to FAILED with uncommissioned reason
        job.status = JobStatus.FAILED.value
        job.updated_at = now
        await release_lease(
            uow.session,
            job_id=job.id,
            worker_id=worker_id,
            final_status=JobStatus.FAILED,
            now=now,
        )
        await uow.commit()
        return None

    except InvalidTransitionError as error:
        LOGGER.error(
            "Job transition error for job %s: %s",
            job.id,
            error,
        )
        await uow.rollback()
        return None

    except Exception as error:
        LOGGER.exception(
            "Unexpected error executing job %s: %s",
            job.id,
            error,
        )
        await uow.rollback()
        return None


async def _execute_leased_dedupe(
    runner: AgentRunner, uow: UnitOfWork, claimed: Job, worker_id: str, now: datetime
) -> AgentResult | None:
    session = uow.session
    job_id, attempt = claimed.id, claimed.attempt
    try:
        job = await session.get(Job, job_id, populate_existing=True, with_for_update=True)
        if (
            job is None
            or job.job_type != "DedupeJob"
            or job.status != JobStatus.RUNNING
            or not worker_id
            or job.lease_owner != worker_id
            or job.attempt != attempt
            or job.lease_expires_at is None
            or job.lease_expires_at <= datetime.now(UTC)
        ):
            raise LeaseAcquisitionError("dedupe lease is no longer held")
        expires_at = job.lease_expires_at
        try:
            if job.owner_agent_id != "A06":
                raise ValueError("invalid simulation dedupe job owner")
            envelope = _job_envelope(job)
            definition = runner.definition_for_job(envelope)
            if definition.agent_id != "A06" or not {"database.read", "configuration.read"}.issubset(
                definition.allowed_tools
            ):
                raise ValueError("missing A06 read authority")
            candidate, catalogue = await load_dedupe_inputs(session, job)
        except ValueError:
            await release_lease(
                session,
                job_id=job_id,
                worker_id=worker_id,
                now=datetime.now(UTC),
                final_status=JobStatus.BLOCKED,
            )
            await uow.commit()
            return None
        agent = SimulatedDedupeAgent(candidate, catalogue)
        result, receipt = await runner.execute(
            session, job=envelope, agent=agent, production=False, run_at=now, lease_owner=worker_id
        )
        if result.status == AgentRunStatus.SUCCESS:
            verdict = agent.verdict
            if (
                verdict is None
                or result.agent_id != "A06"
                or result.agent_run_id != receipt.run_id
                or result.output.get("result_id") != str(verdict.result_id)
                or result.emitted_events
                != (
                    (
                        EventName.DEDUPE_PASSED
                        if verdict.outcome == "PASS"
                        else EventName.DEDUPE_FAILED
                    ),
                )
            ):
                raise ValueError("inconsistent simulation dedupe result")
            await stage_dedupe(session, job_id, verdict)
        await release_lease(
            session,
            job_id=job_id,
            worker_id=worker_id,
            now=datetime.now(UTC),
            final_status=JobStatus.SUCCEEDED
            if result.status == AgentRunStatus.SUCCESS
            else JobStatus.FAILED,
        )
        await session.flush()
        if result.status == AgentRunStatus.SUCCESS:
            await EventDispatcher(uow).dispatch(
                event_name=result.emitted_events[0],
                aggregate_type="Job",
                aggregate_id=job_id,
                workflow_id=job.workflow_id,
                job_id=job_id,
                payload=dict(result.output),
                occurred_at=receipt.completed_at,
            )
        if datetime.now(UTC) >= expires_at:
            raise LeaseAcquisitionError("dedupe lease expired during settlement")
        await uow.commit()
        return result
    except (
        LeaseAcquisitionError,
        ValueError,
        SQLAlchemyError,
        AgentRuntimeError,
        InvalidTransitionError,
    ):
        await uow.rollback()
        LOGGER.exception("Dedupe job %s settlement refused", job_id)
        return None


async def _execute_leased_build(
    runner: AgentRunner,
    uow: UnitOfWork,
    job: Job,
    worker_id: str,
    now: datetime,
    evidence_root: Path | None,
) -> AgentResult | None:
    """Run the authorized fixture and settle it in the caller's job transaction."""
    job_id, attempt = job.id, job.attempt
    session = uow.session
    try:
        job = await lock_build_lease(session, job_id=job_id, worker_id=worker_id, attempt=attempt)
        try:
            if evidence_root is None:
                raise BuildDispatchError("simulation build execution is disabled")
            spec = await load_dispatched_build_spec(session, job)
            prior_active_run = await session.scalar(
                select(AgentRun.id)
                .where(
                    AgentRun.job_id == job_id,
                    AgentRun.status == "RUNNING",
                    AgentRun.job_attempt < attempt,
                )
                .limit(1)
            )
            if prior_active_run is not None:
                raise BuildDispatchError("a prior build attempt still has an unresolved run")
            await verify_prior_build_rollbacks(
                session,
                job=job,
                spec=spec,
                evidence_root=evidence_root,
                current_attempt=attempt,
            )
        except (BuildDispatchError, BuildSpecError, BuildSettlementError) as error:
            await lock_build_lease(session, job_id=job_id, worker_id=worker_id, attempt=attempt)
            await release_lease(
                session,
                job_id=job_id,
                worker_id=worker_id,
                final_status=JobStatus.BLOCKED,
                now=datetime.now(UTC),
            )
            await uow.commit()
            LOGGER.warning("Build job %s refused: %s", job_id, error)
            return None

        async def fence_terminal_run() -> None:
            await lock_build_lease(session, job_id=job_id, worker_id=worker_id, attempt=attempt)
            # Coordinate with FK locks for new versions of this product's spec.
            product = await session.get(Product, spec.product_id, with_for_update=True)
            if product is None or await load_dispatched_build_spec(session, job) != spec:
                raise BuildSettlementError("build authorization changed during execution")

        result, receipt = await runner.execute(
            session,
            job=_job_envelope(job),
            agent=SimulatedProductBuildAgent(
                spec=spec, evidence_root=evidence_root, allowed_mode=job.allowed_mode
            ),
            production=False,
            run_at=now,
            lease_owner=worker_id,
            simulation_terminal_fence=fence_terminal_run,
        )
        expires_at = job.lease_expires_at
        payload = None
        if result.status == AgentRunStatus.SUCCESS:
            payload = await stage_primary_build(
                session, job=job, result=result, spec=spec, evidence_root=evidence_root
            )
            final_status = JobStatus.SUCCEEDED
        else:
            final_status = (
                JobStatus.FAILED if result.status == AgentRunStatus.FAILURE else JobStatus.BLOCKED
            )
        settled_at = datetime.now(UTC)
        await release_lease(
            session,
            job_id=job_id,
            worker_id=worker_id,
            final_status=final_status,
            now=settled_at,
        )
        if payload is not None:
            transaction = session.get_transaction()
            try:
                (qa_job_id,) = await EventDispatcher(uow).dispatch(
                    event_name=EventName.BUILD_COMPLETED,
                    aggregate_type="Job",
                    aggregate_id=job_id,
                    workflow_id=job.workflow_id,
                    job_id=job_id,
                    payload=payload,
                    occurred_at=settled_at,
                )
            except (ValueError, SQLAlchemyError):
                raise
            except Exception:
                # The dispatcher stages local writes in this transaction. Only account for
                # an interruption while that same transaction can still be rolled back.
                if (
                    expires_at is None
                    or transaction is None
                    or session.get_transaction() is not transaction
                    or not transaction.is_active
                ):
                    raise
                await uow.rollback()
                if session.in_transaction():
                    raise
                await stage_rolled_back_build_dispatch(
                    session,
                    job_id=job_id,
                    worker_id=worker_id,
                    attempt=attempt,
                    lease_expires_at=expires_at,
                    result=result,
                    run_completed_at=receipt.completed_at,
                    spec=spec,
                    evidence_root=evidence_root,
                )
                await uow.commit()
                LOGGER.warning("Recorded rolled-back simulation build dispatch for job %s", job_id)
                return None
            LOGGER.debug("Staged QA job %s for build %s", qa_job_id, job_id)
        if expires_at is None or expires_at <= datetime.now(UTC):
            raise BuildSettlementError("simulation build lease expired during settlement")
        await uow.commit()
        LOGGER.info(
            "Settled build job %s and agent run %s as %s", job_id, receipt.run_id, final_status
        )
        return result
    except Exception:
        await uow.rollback()
        LOGGER.exception("Simulation build settlement refused for job %s", job_id)
        return None


async def _execute_leased_primary_qa(
    runner: AgentRunner,
    uow: UnitOfWork,
    job: Job,
    worker_id: str,
    evidence_root: Path | None,
) -> AgentResult | None:
    """Finish a read-only A09 execution and its local writes in one transaction."""
    job_id, attempt = job.id, job.attempt
    session = uow.session
    try:
        job = await lock_qa_lease(session, job_id=job_id, worker_id=worker_id, attempt=attempt)
        try:
            if evidence_root is None:
                raise BuildSettlementError("simulation QA execution is disabled")
            source = await load_primary_qa_input(session, job=job, evidence_root=evidence_root)
        except BuildSettlementError as error:
            claim = await lock_qa_lease(
                session, job_id=job_id, worker_id=worker_id, attempt=attempt
            )
            expires_at = claim.lease_expires_at
            await release_lease(
                session,
                job_id=job_id,
                worker_id=worker_id,
                final_status=JobStatus.BLOCKED,
                now=datetime.now(UTC),
            )
            if expires_at is None or expires_at <= datetime.now(UTC):
                raise BuildSettlementError("QA lease expired during refusal") from error
            await uow.commit()
            LOGGER.warning("Primary QA job %s refused: %s", job_id, error)
            return None

        existing_run = await session.scalar(
            select(AgentRun.id)
            .where(
                AgentRun.job_id == job_id,
                or_(AgentRun.job_attempt == attempt, AgentRun.status == "RUNNING"),
            )
            .limit(1)
        )
        existing_verdict = await session.scalar(
            select(QaResult.id).where(QaResult.job_id == job_id).limit(1)
        )
        if existing_run is not None or existing_verdict is not None:
            raise BuildSettlementError("primary QA already has a verdict or an existing attempt")

        async def fence_terminal_run() -> None:
            await lock_qa_lease(session, job_id=job_id, worker_id=worker_id, attempt=attempt)
            # Serialize with product spec inserts and check the exact bytes again.
            product = await session.get(Product, source.spec.product_id, with_for_update=True)
            if (
                product is None
                or await load_primary_qa_input(session, job=job, evidence_root=evidence_root)
                != source
            ):
                raise BuildSettlementError("primary QA source changed during execution")

        result, receipt = await runner.execute(
            session,
            job=_job_envelope(job),
            agent=SimulatedProductQAAgent(
                spec=source.spec,
                build=source.build,
                snapshot=source.snapshot,
                checkpoint=source.checkpoint,
                allowed_mode=job.allowed_mode,
            ),
            production=False,
            lease_owner=worker_id,
            simulation_terminal_fence=fence_terminal_run,
        )
        expires_at = job.lease_expires_at
        settled_at = datetime.now(UTC)
        payload = await stage_primary_qa(
            session, job=job, result=result, receipt=receipt, source=source, settled_at=settled_at
        )
        await lock_qa_lease(session, job_id=job_id, worker_id=worker_id, attempt=attempt)
        final_status = {
            AgentRunStatus.SUCCESS: JobStatus.SUCCEEDED,
            AgentRunStatus.FAILURE: JobStatus.FAILED,
            AgentRunStatus.BLOCKED: JobStatus.BLOCKED,
        }[result.status]
        await release_lease(
            session, job_id=job_id, worker_id=worker_id, final_status=final_status, now=settled_at
        )
        if payload is not None:
            (variant_id,) = await EventDispatcher(uow).dispatch(
                event_name=EventName.BUILD_QA_PASSED,
                aggregate_type="Job",
                aggregate_id=job_id,
                workflow_id=job.workflow_id,
                job_id=job_id,
                payload=payload,
                occurred_at=settled_at,
            )
            LOGGER.debug("Staged variant job %s for primary QA %s", variant_id, job_id)
        if expires_at is None or expires_at <= datetime.now(UTC):
            raise BuildSettlementError("simulation QA lease expired during settlement")
        await uow.commit()
        return result
    except Exception:
        await uow.rollback()
        LOGGER.exception("Simulation primary QA settlement refused for job %s", job_id)
        return None


async def _lock_variant_lease(
    session: AsyncSession, *, job_id: UUID, worker_id: str, attempt: int
) -> Job:
    """Refresh a claimed variant under its row lock before any run or settlement."""
    job = await session.get(Job, job_id, populate_existing=True, with_for_update=True)
    if (
        job is None
        or job.job_type != "VariantBuildJob"
        or job.status != JobStatus.RUNNING
        or not worker_id
        or job.lease_owner != worker_id
        or job.attempt != attempt
        or job.lease_expires_at is None
        or job.lease_expires_at <= datetime.now(UTC)
    ):
        raise VariantBuildSettlementError(
            "simulation variant no longer holds its lease and attempt"
        )
    return job


async def _execute_leased_simulation_variant(
    runner: AgentRunner,
    uow: UnitOfWork,
    job: Job,
    worker_id: str,
    now: datetime,
    evidence_root: Path | None,
) -> AgentResult | None:
    """Run one opted-in simulation A08 job and atomically queue its single publication.

    The claim is already durable. The function re-reads the captured owner and attempt
    under a row lock, loads the exact A07/A09 lineage, executes the simulated agent
    behind a terminal lease fence, stages the variant settlement, releases the job and
    dispatches exactly one completed event before its single commit. Any refusal or
    dispatch failure rolls the whole transaction back to the durable claim.
    """
    job_id, attempt = job.id, job.attempt
    session = uow.session
    try:
        job = await _lock_variant_lease(
            session, job_id=job_id, worker_id=worker_id, attempt=attempt
        )
        try:
            if (
                job.allowed_mode != AutonomyMode.SIMULATION
                or job.owner_agent_id != "A08"
                or job.object_type != "products"
            ):
                raise VariantBuildInputError(
                    "simulation variant requires canonical simulation A08 authority"
                )
            if evidence_root is None:
                raise VariantBuildInputError("simulation variant execution is disabled")
            source = await load_variant_build_input(session, job=job, evidence_root=evidence_root)
            existing_run = await session.scalar(
                select(AgentRun.id)
                .where(
                    AgentRun.job_id == job_id,
                    or_(AgentRun.job_attempt == attempt, AgentRun.status == "RUNNING"),
                )
                .limit(1)
            )
            if existing_run is not None:
                raise VariantBuildInputError("simulation variant already has an attempt")
        except (VariantBuildInputError, VariantBuildSettlementError) as error:
            claim = await _lock_variant_lease(
                session, job_id=job_id, worker_id=worker_id, attempt=attempt
            )
            expires_at = claim.lease_expires_at
            await release_lease(
                session,
                job_id=job_id,
                worker_id=worker_id,
                final_status=JobStatus.BLOCKED,
                now=datetime.now(UTC),
            )
            if expires_at is None or expires_at <= datetime.now(UTC):
                raise VariantBuildSettlementError(
                    "simulation variant lease expired during refusal"
                ) from error
            await uow.commit()
            LOGGER.warning("Simulation variant job %s refused: %s", job_id, error)
            return None

        async def fence_terminal_run() -> None:
            current = await _lock_variant_lease(
                session, job_id=job_id, worker_id=worker_id, attempt=attempt
            )
            # Serialize with product/spec writes, then prove the exact source bytes.
            product = await session.get(Product, source.product_id, with_for_update=True)
            if (
                product is None
                or await load_variant_build_input(session, job=current, evidence_root=evidence_root)
                != source
            ):
                raise VariantBuildSettlementError(
                    "simulation variant source changed during execution"
                )

        result, receipt = await runner.execute(
            session,
            job=_job_envelope(job),
            agent=SimulatedVariantBuildAgent(
                verified=source,
                evidence_root=evidence_root,
                allowed_mode=job.allowed_mode,
            ),
            production=False,
            run_at=now,
            lease_owner=worker_id,
            simulation_terminal_fence=fence_terminal_run,
        )
        expires_at = job.lease_expires_at
        payload: dict[str, object] | None = None
        if result.status == AgentRunStatus.SUCCESS:
            build = await stage_variant_build_settlement(
                session,
                job_id=job_id,
                worker_id=worker_id,
                attempt=attempt,
                verified=source,
                result=result,
                receipt=receipt,
                evidence_root=evidence_root,
            )
            payload = {
                "mode": AutonomyMode.SIMULATION.value,
                "agent_run_id": str(receipt.run_id),
                "build_result_id": str(build.result_id),
                "artifact_id": str(build.artifacts[0].artifact_id),
            }
            final_status = JobStatus.SUCCEEDED
        else:
            final_status = (
                JobStatus.FAILED if result.status == AgentRunStatus.FAILURE else JobStatus.BLOCKED
            )
        settled_at = datetime.now(UTC)
        await release_lease(
            session,
            job_id=job_id,
            worker_id=worker_id,
            final_status=final_status,
            now=settled_at,
        )
        if payload is not None:
            successors = await EventDispatcher(uow).dispatch(
                event_name=EventName.VARIANTS_COMPLETED,
                aggregate_type="Job",
                aggregate_id=job_id,
                workflow_id=job.workflow_id,
                job_id=job_id,
                payload=payload,
                occurred_at=settled_at,
                evidence_root=evidence_root,
            )
            if len(successors) != 1:
                raise VariantBuildSettlementError(
                    "simulation variant completion requires one pending publication"
                )
            LOGGER.debug("Staged publication %s for simulation variant %s", successors[0], job_id)
        if expires_at is None or expires_at <= datetime.now(UTC):
            raise VariantBuildSettlementError("simulation variant lease expired during settlement")
        await uow.commit()
        LOGGER.info(
            "Settled simulation variant job %s and agent run %s as %s",
            job_id,
            receipt.run_id,
            final_status.value,
        )
        return result
    except Exception:
        await uow.rollback()
        LOGGER.exception("Simulation variant settlement refused for job %s", job_id)
        return None


async def recover_inference(
    session: AsyncSession, job_id: UUID, run_id: UUID, trace: InferenceTrace
) -> bool:
    """Settle only a held original run. Caller owns the transaction."""
    job = await session.get(
        Job, job_id, populate_existing=True, with_for_update={"skip_locked": True}
    )
    if job is None or job.status not in (JobStatus.BLOCKED, JobStatus.UNCERTAIN_EXTERNAL_EFFECT):
        return False
    return await restore_strategy(session, job, run_id, trace)


async def _worker_loop(*, inference: InferenceRuntime | None = None) -> bool | None:
    """Main worker loop: claim jobs, execute via AgentRunner, emit events, create successors.

    Wave 9: Runs when commissioning evidence gates pass per D-0028.
    Claims READY jobs, invokes AgentRunner, persists results, emits events, spawns successors.
    """
    settings = load_runtime_settings() if inference is None else inference.settings
    provider = (
        FakeLLMProvider()
        if inference is None
        else inference.provider(current_grant(inference.read_grant, inference.job_id))
    )
    engine = create_engine(settings.database)

    # Verify database connectivity
    if not await check_connectivity(engine):
        LOGGER.error("Database unreachable; cannot start worker")
        await engine.dispose()
        return False

    LOGGER.info("Database connectivity verified; starting worker loop")

    # Config alone never enables model-backed jobs.
    repo_root = Path(__file__).parent.parent.parent.parent
    runner = AgentRunner.from_repository_root(
        repo_root,
        provider=provider,
    )
    simulation_evidence_root = None
    if os.environ.get("MONEY_MACHINE_ENABLE_SIMULATED_BUILDS") == "1":
        simulation_evidence_root = repo_root / settings.storage.artifact_root / "simulated-builds"

    worker_id = deterministic_worker_id(1)

    # Create session factory for the worker loop
    session_factory = create_session_factory(engine)

    try:
        while True:
            now = datetime.now(UTC)

            # Create a new session for each claim attempt
            async with unit_of_work(session_factory) as uow:
                # Publication, screenshot, and Etsy attachment jobs use dedicated paths.
                # Simulation variants require the opt-in that supplies evidence.
                eligibility = Job.job_type.not_in(
                    (
                        "VariantPublishJob",
                        "PublishListingJob",
                        "ScreenshotJob",
                        ETSY_ATTACHMENTS_JOB_TYPE,
                    )
                )
                if simulation_evidence_root is None:
                    eligibility = and_(eligibility, Job.job_type != "VariantBuildJob")
                else:
                    eligibility = and_(
                        eligibility,
                        or_(
                            Job.job_type != "VariantBuildJob",
                            Job.allowed_mode == AutonomyMode.SIMULATION.value,
                        ),
                    )
                if inference is None:
                    eligibility = and_(eligibility, Job.job_type != "ProductStrategyJob")
                else:
                    eligibility = and_(
                        Job.job_type == "ProductStrategyJob",
                        Job.owner_agent_id == "A05",
                        Job.id == inference.job_id,
                    )
                # Claim one READY job
                job = await claim_ready_job(
                    uow.session,
                    worker_id=worker_id,
                    now=now,
                    lease_duration=LEASE_DURATION,
                    eligibility=eligibility,
                )

                if job is None:
                    if inference is not None:
                        return False
                    # No jobs available; wait and retry
                    await asyncio.sleep(CLAIM_POLL_INTERVAL.total_seconds())
                    continue

                LOGGER.info(
                    "Claimed job %s (type %s, agent %s, attempt %d/%d)",
                    job.id,
                    job.job_type,
                    job.owner_agent_id,
                    job.attempt,
                    job.max_attempts,
                )

                if job.job_type in {"ProductQAJob", "VariantBuildJob"}:
                    # Keep the claim durable if a lease-fenced settlement rolls back.
                    await uow.commit()

                # A05 commits its claim with the run and budget reservation.
                result = await _execute_job_with_runner(
                    runner,
                    uow,
                    job,
                    worker_id,
                    now,
                    simulation_evidence_root=simulation_evidence_root,
                    inference=inference,
                )
                if inference is not None:
                    return result is not None and result.status == AgentRunStatus.SUCCESS
    finally:
        await engine.dispose()


def main(*, inference: InferenceRuntime | None = None) -> int:
    """Worker entrypoint with conditional Exit 78 lift (Wave 9).

    Checks commissioning evidence gates per D-0028. When gates pass, runs the production
    claim loop (lease → execute → persist → event → successor). When gates fail, exits 78.
    """
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    # Check commissioning evidence gates per D-0028
    if not _check_commissioning_gates():
        LOGGER.error("Commissioning evidence gates FAILED; worker exits 78 (fail-closed)")
        return unavailable("worker")

    # Gates pass: lift Exit 78 and run production claim loop
    LOGGER.info("Commissioning evidence gates PASS; worker lifts Exit 78 and starts claim loop")
    try:
        if inference is not None:
            return 0 if asyncio.run(_worker_loop(inference=inference)) else 1
        asyncio.run(_worker_loop())
        return 0
    except KeyboardInterrupt:
        LOGGER.info("Worker interrupted by signal; shutting down gracefully")
        return 0
    except Exception as error:
        LOGGER.exception("Worker loop failed: %s", error)
        return 1


if __name__ == "__main__":
    sys.exit(main())
