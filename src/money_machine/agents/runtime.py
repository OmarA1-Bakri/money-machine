"""Agent runner orchestration and durable run receipts.

Contract: Session 04 L1/W6 — AgentRunner core lane (W4) with bounded review
subagent coordination (W6). Exit 78 and the production claim path remain out of scope;
this module executes agents only when invoked directly.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Any, Final
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import SessionTransactionOrigin

from money_machine.agents.base import (
    AgentContext,
    AgentDefinition,
    AgentNotCommissionedError,
    AgentRegistryError,
    BaseAgent,
    assert_production_executable,
    parse_system_prompt_reference,
)
from money_machine.agents.implementations.product_strategy import A05ProductStrategy
from money_machine.agents.prompt_store import PromptStore
from money_machine.agents.registry import AgentRegistry
from money_machine.agents.review_subagent import ReviewSubagentBounds, ReviewSubagentCoordinator
from money_machine.agents.tool_registry import ToolRegistry
from money_machine.config.settings import TelemetryConfig
from money_machine.domain.enums import AgentRunStatus, AutonomyMode
from money_machine.domain.events import TelemetryEventName
from money_machine.domain.models.common import ContractError
from money_machine.domain.models.jobs import AgentResult, JobEnvelope
from money_machine.integrations.llm.interface import LLMCallMetadata, LLMProvider
from money_machine.integrations.llm.openai_provider import OpenAIProvider
from money_machine.integrations.posthog.client import PostHogClient
from money_machine.observability.agent_runs import AgentRunObserver
from money_machine.observability.correlation import CorrelationContext
from money_machine.observability.logging import StructuredLogSink
from money_machine.persistence.repositories.agents import (
    AgentDefinitionRepository,
    PromptVersionRepository,
)
from money_machine.persistence.tables import AgentDefinition as AgentDefinitionRow
from money_machine.persistence.tables import AgentRun, PromptVersion
from money_machine.persistence.unit_of_work import UnitOfWork

LOGGER: Final = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class AgentRunReceipt:
    """Durable receipt for one agent execution persisted to ``agent_runs``."""

    run_id: UUID
    job_id: UUID
    agent_id: str
    agent_definition_id: UUID
    agent_definition_version: int
    prompt_version_id: UUID
    prompt_reference: str
    prompt_sha256: str
    status: AgentRunStatus
    output: dict[str, Any]
    error: ContractError | None
    started_at: datetime
    completed_at: datetime
    metadata: LLMCallMetadata | None = None


class AgentRunner:
    """Orchestrate agent execution with commissioning gates and run receipts."""

    def __init__(
        self,
        *,
        registry: AgentRegistry,
        prompt_store: PromptStore,
        provider: LLMProvider,
        tool_registry: ToolRegistry | None = None,
        observer: AgentRunObserver | None = None,
    ) -> None:
        self._registry = registry
        self._prompt_store = prompt_store
        self._provider = provider
        self._tool_registry = tool_registry or ToolRegistry.canonical()
        self._observer = observer

    @classmethod
    def from_repository_root(
        cls,
        repository_root: Path | str,
        *,
        provider: LLMProvider,
    ) -> AgentRunner:
        root = Path(repository_root)
        return cls(
            registry=AgentRegistry.from_yaml(root),
            prompt_store=PromptStore(root),
            provider=provider,
        )

    def definition_for_job(self, job: JobEnvelope) -> AgentDefinition:
        """Resolve the owning agent definition for one job envelope."""
        return self._registry.get(job.owner_agent_id)

    def assert_production_executable(self, definition: AgentDefinition) -> None:
        """Fail closed when the agent is not executable in production."""
        assert_production_executable(definition)

    async def execute(
        self,
        session: AsyncSession,
        *,
        job: JobEnvelope,
        agent: BaseAgent,
        production: bool = True,
        run_at: datetime | None = None,
        lease_owner: str | None = None,
        inference_provider: OpenAIProvider | None = None,
        inference_checkpoint: Callable[[AgentResult], Awaitable[None]] | None = None,
        simulation_terminal_fence: Callable[[], Awaitable[None]] | None = None,
    ) -> tuple[AgentResult, AgentRunReceipt]:
        """Execute one agent for a job and return its durable receipt.

        A07 requires a dedicated owning session/UoW and its actual lease owner.
        Its start checkpoint commits that UoW. The canonical simulation worker
        supplies a lease fence and owns the terminal transaction. Other A07
        callers retain the runner's terminal commit. Caller-managed
        explicit/nested transactions are refused before executing or committing.
        Leased simulation A09 and A08 stage their observed start and terminal run
        in the same caller-owned transaction behind a required terminal fence;
        their run rows record no model. Other agents retain their transaction
        behavior.
        """
        logical_run_at = run_at or datetime.now(tz=UTC)
        definition = self.definition_for_job(job)
        durable_start = definition.agent_id == "A07"
        inference = agent.inference if isinstance(agent, A05ProductStrategy) else None
        if (inference is not None or inference_provider is not None) and (
            definition.agent_id != "A05"
            or job.job_type != "ProductStrategyJob"
            or not production
            or not lease_owner
            or inference is None
            or inference_provider is None
            or session.in_nested_transaction()
        ):
            raise AgentRegistryError("inference requires a dedicated authorized A05 lease")
        provider = inference_provider if inference_provider is not None else self._provider
        leased_qa = (
            not production
            and definition.agent_id == "A09"
            and job.job_type == "ProductQAJob"
            and job.input.get("mode") == AutonomyMode.SIMULATION
            and simulation_terminal_fence is not None
        )
        leased_variant = (
            not production
            and definition.agent_id == "A08"
            and job.job_type == "VariantBuildJob"
            and job.input.get("mode") == AutonomyMode.SIMULATION
            and simulation_terminal_fence is not None
        )
        leased = leased_qa or leased_variant
        if simulation_terminal_fence is not None and (
            not leased and (not durable_start or production or job.job_type != "ProductBuildJob")
        ):
            raise AgentRegistryError(
                "terminal settlement fence requires a simulation build, QA or variant build"
            )
        commit_terminal_run = durable_start and simulation_terminal_fence is None
        transaction = session.sync_session.get_transaction()
        if durable_start and (
            not lease_owner
            or session.in_nested_transaction()
            or (
                transaction is not None and transaction.origin != SessionTransactionOrigin.AUTOBEGIN
            )
        ):
            raise AgentRegistryError(
                "A07 requires a dedicated implicit-transaction UoW and lease owner"
            )
        if production:
            self.assert_production_executable(definition)

        db_definition = await self._load_database_definition(session, definition)
        prompt_version = await self._load_prompt_version(session, definition)
        prompt_agent_id, prompt_version_label = parse_system_prompt_reference(
            definition.system_prompt_reference
        )
        if prompt_agent_id != definition.agent_id:
            msg = (
                f"prompt reference agent {prompt_agent_id} does not match "
                f"definition agent {definition.agent_id}"
            )
            raise AgentRegistryError(msg)

        prompt_text = self._prompt_store.load(
            prompt_agent_id,
            prompt_version_label,
            expected_hash=prompt_version.sha256,
        )
        observer = self._observer_for(session)
        correlation = CorrelationContext(
            job_id=job.job_id,
            agent_id=definition.agent_id,
            workflow_id=job.workflow_id,
            job_type=job.job_type,
            attempt=job.attempt,
        )
        observation_context = observer.begin_run(
            correlation=correlation,
            agent_definition_id=db_definition.id,
            agent_definition_version=db_definition.contract_version,
            prompt_version_id=prompt_version.id,
            prompt_reference=prompt_version.prompt_reference,
            prompt_sha256=prompt_version.sha256,
            run_number=await observer.next_run_number(job.job_id),
            model=None if leased else _provider_model_name(provider),
            input_payload=dict(job.input),
        )
        observation_context.started_at = logical_run_at
        if durable_start or leased or inference is not None:
            if observer.uow.session is not session or not lease_owner:
                raise AgentRegistryError(
                    "leased execution requires the owning job session and lease"
                )
            await observer.persist_started_run(
                observation_context,
                lease_owner=lease_owner,
                registry_definition=definition,
                production=production,
            )
            if durable_start:
                # A07's separate ledger sessions must see the actual start.
                await observer.uow.commit()
            else:
                logical_run_at = observation_context.started_at
        run_id = observation_context.run_id
        review_coordinator = ReviewSubagentCoordinator(
            job_id=job.job_id,
            owning_run_id=run_id,
            agent_id=definition.agent_id,
            allowed_tools=frozenset(definition.allowed_tools),
            provider=provider,
            tool_registry=self._tool_registry,
            bounds=ReviewSubagentBounds.from_definition(definition),
        )
        context = AgentContext(
            job=job,
            definition=definition,
            run_id=run_id,
            prompt_text=prompt_text,
            prompt_reference=prompt_version.prompt_reference,
            prompt_sha256=prompt_version.sha256,
            prompt_version=prompt_version.version,
            provider=provider,
            run_at=logical_run_at,
            lease_owner=lease_owner,
            tool_registry=self._tool_registry,
            review_coordinator=review_coordinator,
        )
        try:
            result = await agent.execute(context)
        except AgentNotCommissionedError as error:
            if commit_terminal_run:
                await observer.finalize_run(
                    observation_context,
                    status=AgentRunStatus.BLOCKED,
                    output={},
                    error=ContractError(code="AGENT_NOT_COMMISSIONED", message=str(error)),
                )
                await observer.uow.commit()
            raise
        except Exception as error:
            if simulation_terminal_fence is not None:
                await simulation_terminal_fence()
            completed_at = datetime.now(tz=UTC)
            if completed_at < observation_context.started_at:
                completed_at = observation_context.started_at
            contract_error = ContractError(
                code="AGENT_EXECUTION_FAILED",
                message=str(error),
                retryable=False,
            )
            run = await observer.finalize_run(
                observation_context,
                status=AgentRunStatus.FAILURE,
                output={},
                error=contract_error,
                completed_at=completed_at,
            )
            if commit_terminal_run:
                await observer.uow.commit()
            receipt = _receipt_from_run(run, error=contract_error)
            failure = AgentResult(
                job_id=job.job_id,
                agent_run_id=run_id,
                agent_id=definition.agent_id,
                agent_definition_version=definition.contract_version,
                prompt_reference=prompt_version.prompt_reference,
                prompt_sha256=prompt_version.sha256,
                status=AgentRunStatus.FAILURE,
                output={},
                error=contract_error,
            )
            LOGGER.exception(
                "agent execution failed",
                extra={
                    "job_id": str(job.job_id),
                    "agent_id": definition.agent_id,
                    "run_id": str(run_id),
                },
            )
            return failure, receipt

        identity_error = None
        if result.agent_run_id != run_id:
            identity_error = "agent result must cite the run id assigned by AgentRunner"
        elif result.job_id != job.job_id:
            identity_error = "agent result job_id must match the job envelope"
        elif (durable_start or leased or inference is not None) and (
            result.agent_id != definition.agent_id
            or result.agent_definition_version != definition.contract_version
            or result.prompt_reference != prompt_version.prompt_reference
            or result.prompt_sha256 != prompt_version.sha256
        ):
            identity_error = "agent result must cite its actual agent and prompt identity"
        if identity_error is not None:
            if commit_terminal_run:
                await observer.finalize_run(
                    observation_context,
                    status=AgentRunStatus.FAILURE,
                    output={},
                    error=ContractError(code="AGENT_RESULT_IDENTITY", message=identity_error),
                )
                await observer.uow.commit()
            raise AgentRegistryError(identity_error)

        if simulation_terminal_fence is not None:
            await simulation_terminal_fence()
        if inference is not None and inference_checkpoint is not None:
            await inference_checkpoint(result)
        completed_at = datetime.now(tz=UTC)
        if completed_at < observation_context.started_at:
            completed_at = observation_context.started_at
        metadata = inference.metadata if inference is not None else None
        run = await observer.finalize_run(
            observation_context,
            status=result.status,
            token_count=metadata.total_tokens if metadata else None,
            cost_usd=metadata.cost_usd if metadata else None,
            output=dict(result.output),
            error=result.error,
            completed_at=completed_at,
        )
        if commit_terminal_run:
            await observer.uow.commit()
        receipt = _receipt_from_run(run, error=result.error, metadata=metadata)
        return result, receipt

    async def _load_database_definition(
        self,
        session: AsyncSession,
        definition: AgentDefinition,
    ) -> AgentDefinitionRow:
        row = await AgentDefinitionRepository(session).by_agent_id(definition.agent_id)
        if row is None:
            msg = f"agent definition row missing for {definition.agent_id}"
            raise AgentRegistryError(msg)
        if row.contract_version != definition.contract_version:
            msg = (
                f"database contract version {row.contract_version} "
                f"does not match config {definition.contract_version} for {definition.agent_id}"
            )
            raise AgentRegistryError(msg)
        return row

    async def _load_prompt_version(
        self,
        session: AsyncSession,
        definition: AgentDefinition,
    ) -> PromptVersion:
        prompt_repo = PromptVersionRepository(session)
        row = await prompt_repo.by_reference(definition.system_prompt_reference)
        if row is None:
            msg = f"prompt version missing for {definition.system_prompt_reference}"
            raise AgentRegistryError(msg)
        return row

    def _observer_for(self, session: AsyncSession) -> AgentRunObserver:
        if self._observer is not None:
            return self._observer
        return _default_observer(session)


def input_hash(job: JobEnvelope) -> str:
    """Return a stable SHA-256 digest of job input for receipt metadata."""
    payload = job.model_dump_json()
    return sha256(payload.encode("utf-8")).hexdigest()


def _default_observer(session: AsyncSession) -> AgentRunObserver:
    """Build the standard run observer for one database session."""
    return AgentRunObserver(
        uow=UnitOfWork(session),
        telemetry=PostHogClient(
            config=TelemetryConfig(
                version=1,
                enabled=False,
                allowed_events=(
                    TelemetryEventName.AGENT_RUN_STARTED,
                    TelemetryEventName.AGENT_RUN_COMPLETED,
                ),
            )
        ),
        log_sink=StructuredLogSink(),
    )


def _provider_model_name(provider: LLMProvider) -> str | None:
    """Return a provider default model name when one is exposed."""
    default_model = getattr(provider, "_default_model", None)
    if isinstance(default_model, str):
        return default_model
    return None


def _receipt_from_run(
    run: AgentRun,
    *,
    error: ContractError | None,
    metadata: LLMCallMetadata | None = None,
) -> AgentRunReceipt:
    """Map one persisted agent run row to the runner receipt contract."""
    if run.completed_at is None:
        raise AgentRegistryError("an active agent run has no terminal receipt")
    return AgentRunReceipt(
        run_id=run.id,
        job_id=run.job_id,
        agent_id=run.agent_id,
        agent_definition_id=run.agent_definition_id,
        agent_definition_version=run.agent_definition_version,
        prompt_version_id=run.prompt_version_id,
        prompt_reference=run.prompt_reference,
        prompt_sha256=run.prompt_sha256,
        status=AgentRunStatus(run.status),
        output=run.output,
        error=error,
        started_at=run.started_at,
        completed_at=run.completed_at,
        metadata=metadata,
    )
