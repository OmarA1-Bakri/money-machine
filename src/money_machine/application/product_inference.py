"""Bound one authorized A05 completion to its leased job and immutable spec."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

import httpx
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from money_machine.agents.base import AgentContext
from money_machine.agents.contracts.product_strategy import (
    ProductDraft,
    ProductStrategyInput,
    ProductStrategyResult,
)
from money_machine.agents.implementations.product_strategy import A05ProductStrategy
from money_machine.agents.runtime import AgentRunner
from money_machine.application.inference_authorization import (
    InferenceGrant,
    ReadGrant,
    current_grant,
    digest,
)
from money_machine.application.inference_recovery import save_spec
from money_machine.config.runtime import RuntimeSettings
from money_machine.config.settings import RuntimeEnvironment
from money_machine.domain.enums import AgentRunStatus, JobStatus, RetryClass, SideEffectClass
from money_machine.domain.models.common import ContractError, EffectReference, SuccessContract
from money_machine.domain.models.jobs import AgentResult, JobEnvelope
from money_machine.domain.models.research import CandidateProfile
from money_machine.integrations.llm.inference_trace import InferenceTrace
from money_machine.integrations.llm.interface import LLMCallMetadata
from money_machine.integrations.llm.openai_provider import OpenAIProvider
from money_machine.orchestration.leases import release_lease
from money_machine.persistence import tables as t


@dataclass(frozen=True)
class InferenceRuntime:
    """Trusted process dependencies. None can be supplied by the queued job."""

    job_id: UUID
    settings: RuntimeSettings
    read_grant: ReadGrant
    project: str
    model: str
    trace: InferenceTrace
    transport: httpx.MockTransport | None = None

    def provider(self, grant: InferenceGrant) -> OpenAIProvider:
        config = self.settings.provider("llm")
        synthetic = self.transport is not None
        if (
            config is None
            or not config.api_key
            or self.job_id != grant.job_id
            or config.effect_mode != grant.mode
            or self.project != grant.project
            or self.model != grant.model
            or (
                synthetic
                and (
                    type(self.transport) is not httpx.MockTransport
                    or self.settings.environment != RuntimeEnvironment.TEST
                    or grant.mode != "simulation"
                )
            )
            or (
                not synthetic
                and (
                    grant.mode != "live"
                    or self.settings.environment != RuntimeEnvironment.PRODUCTION
                )
            )
        ):
            raise PermissionError("provider configuration does not match authority")
        return OpenAIProvider(
            api_key=config.api_key.reveal(),
            base_url="https://synthetic.invalid/v1"
            if synthetic
            else OpenAIProvider.DEFAULT_BASE_URL,
            default_model=self.model,
            project=self.project,
            max_completion_tokens=grant.max_completion_tokens,
            transport=self.transport,
        )


class _TraceInterrupted(Exception):
    def __init__(self, result: AgentResult):
        self.result = result


@dataclass
class _Call:
    session: AsyncSession
    runtime: InferenceRuntime
    grant: InferenceGrant
    envelope: JobEnvelope
    owner: str
    effect: EffectReference | None = None
    metadata: LLMCallMetadata | None = None
    draft: ProductDraft | None = None
    trace_id: str = ""

    @property
    def key(self) -> str:
        # Independent of grant, model, attempt, lease and replacement job keys.
        return f"a05:strategy:{self.grant.workflow_id}"

    async def lock_scope(self) -> None:
        session, grant = self.session, self.grant
        job = await session.get(
            t.Job, grant.job_id, populate_existing=True, with_for_update={"skip_locked": True}
        )
        if (
            job is None
            or job.job_type != "ProductStrategyJob"
            or job.owner_agent_id != "A05"
            or job.object_type != "workflow_runs"
            or job.object_id != grant.workflow_id
            or job.workflow_id != grant.workflow_id
            or job.allowed_mode != grant.mode
            or job.side_effect_class != SideEffectClass.EXTERNAL_SPEND
            or job.retry_class != RetryClass.RECONCILE_FIRST
            or job.status != JobStatus.RUNNING
            or not self.owner
            or job.lease_owner != self.owner
            or job.attempt != self.envelope.attempt
            or job.lease_expires_at is None
            or job.lease_expires_at <= datetime.now(UTC)
            or self.envelope.job_id != grant.job_id
            or self.envelope.workflow_id != grant.workflow_id
            or self.envelope.owner_agent_id != job.owner_agent_id
            or self.envelope.job_type != job.job_type
            or self.envelope.idempotency_key != job.idempotency_key
            or job.idempotency_key != self.key
            or self.envelope.success_contract
            != SuccessContract(output_model="ProductStrategyResult")
            or SuccessContract.model_validate(job.success_contract)
            != self.envelope.success_contract
            or digest(job.input) != grant.input_sha256
            or digest(self.envelope.input) != grant.input_sha256
        ):
            raise PermissionError("invalid inference job or lease")
        source = ProductStrategyInput.model_validate(job.input, strict=False)
        workflow = await session.get(
            t.WorkflowRun, grant.workflow_id, populate_existing=True, with_for_update=True
        )
        shop = await session.get(
            t.Shop, grant.shop_id, populate_existing=True, with_for_update=True
        )
        research = await session.get(
            t.ResearchRun, source.research_run_id, populate_existing=True, with_for_update=True
        )
        if (
            source.job_id != job.id
            or source.workflow_id != grant.workflow_id
            or source.scoring_threshold != 30
            or source.maximum_score != 40
            or workflow is None
            or workflow.shop_id != grant.shop_id
            or workflow.completed_at
            or shop is None
            or not shop.active
            or shop.deactivated_at
            or research is None
            or research.workflow_id != grant.workflow_id
            or research.completed_at is None
            or await session.scalar(
                select(t.ProductSpec.id)
                .where(t.ProductSpec.workflow_id == grant.workflow_id)
                .limit(1)
            )
            is not None
        ):
            raise PermissionError("invalid inference source")
        definition = await session.scalar(
            select(t.AgentDefinition)
            .where(t.AgentDefinition.agent_id == "A05")
            .order_by(t.AgentDefinition.contract_version.desc())
            .limit(1)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if definition is None or definition.commissioning_state not in ("TESTED", "COMMISSIONED"):
            raise PermissionError("database A05 not executable")

    async def generate(self, context: AgentContext, primary: CandidateProfile) -> ProductDraft:
        session, grant = self.session, self.grant
        if (
            context.prompt_sha256 != grant.prompt_sha256
            or current_grant(self.runtime.read_grant, grant.job_id) != grant
        ):
            raise PermissionError("inference authority changed")
        # Reserve the entire one-call budget and persist UNKNOWN together with
        # the active run. The reservation is never refunded automatically.
        operation = f"A05:{grant.reservation}:{digest(grant.model_dump(mode='json'))}"
        reservation = t.IdempotencyRecord(
            idempotency_key=self.key,
            job_id=grant.job_id,
            operation=operation,
            side_effect_class=SideEffectClass.EXTERNAL_SPEND,
        )
        effect = EffectReference(
            idempotency_key=self.key,
            provider="openai",
            operation=operation,
            effect_state="UNKNOWN",
            observed_at=datetime.now(UTC),
        )
        session.add_all(
            [
                reservation,
                t.EffectAttempt(
                    job_id=grant.job_id,
                    agent_run_id=context.run_id,
                    **effect.model_dump(exclude={"schema_version"}),
                ),
            ]
        )
        await session.commit()
        self.effect = effect
        bindings = {
            "job_id": str(grant.job_id),
            "workflow_id": str(grant.workflow_id),
            "agent_run_id": str(context.run_id),
            "shop_id": str(grant.shop_id),
            "prompt_sha256": context.prompt_sha256,
            "input_sha256": grant.input_sha256,
            "model": grant.model,
            "mode": "synthetic" if grant.mode == "simulation" else "live",
        }
        trace_id = self.runtime.trace.start(bindings)
        self.trace_id = trace_id
        try:
            await self.lock_scope()
            active = await session.get(
                t.IdempotencyRecord, reservation.id, populate_existing=True, with_for_update=True
            )
            latest = await session.scalar(
                select(t.EffectAttempt)
                .where(t.EffectAttempt.idempotency_key == self.key)
                .order_by(t.EffectAttempt.reconciliation_attempt.desc())
                .limit(1)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            run = await session.get(
                t.AgentRun, context.run_id, populate_existing=True, with_for_update=True
            )
            if (
                active is None
                or active.completed_at is not None
                or active.operation != operation
                or active.job_id != grant.job_id
                or active.idempotency_key != self.key
                or active.side_effect_class != SideEffectClass.EXTERNAL_SPEND
                or latest is None
                or latest.reconciliation_attempt != 0
                or latest.effect_state != "UNKNOWN"
                or latest.operation != operation
                or latest.job_id != grant.job_id
                or latest.agent_run_id != context.run_id
                or run is None
                or run.status != "RUNNING"
                or run.job_id != grant.job_id
                or run.prompt_sha256 != grant.prompt_sha256
                or run.input_hash != grant.input_sha256
                or run.model != grant.model
                or current_grant(self.runtime.read_grant, grant.job_id) != grant
            ):
                raise PermissionError("inference reservation changed")
            response = await context.provider.complete_structured(
                messages=[
                    {"role": "system", "content": context.prompt_text},
                    {
                        "role": "user",
                        "content": json.dumps(
                            {"identity": primary.identity, "base_category": primary.base_category}
                        ),
                    },
                ],
                response_model=ProductDraft,
                model=grant.model,
                prompt_version=context.prompt_reference,
                timeout=45,
                max_retries=0,
            )
            usage = response.metadata
            if (
                usage.model_name != grant.model
                or not usage.response_id
                or not re.fullmatch(r"chatcmpl-[\w-]{1,100}", usage.response_id)
                or not usage.request_id
                or not re.fullmatch(r"req_[\w-]{1,100}", usage.request_id)
                or not usage.prompt_tokens
                or usage.prompt_tokens > grant.context_tokens
                or not usage.completion_tokens
                or usage.completion_tokens > grant.max_completion_tokens
                or usage.total_tokens != usage.prompt_tokens + usage.completion_tokens
            ):
                raise ValueError("invalid inference receipt")
        except Exception:
            self.runtime.trace.failed(trace_id)
            raise
        self.metadata = usage
        observed_at = datetime.now(UTC)
        confirmed = EffectReference(
            idempotency_key=self.key,
            provider="openai",
            operation=operation,
            provider_object_id=usage.response_id,
            effect_state="CONFIRMED",
            observed_at=observed_at,
            reconciliation_attempt=1,
        )
        session.add(
            t.EffectAttempt(
                job_id=grant.job_id,
                agent_run_id=context.run_id,
                **confirmed.model_dump(exclude={"schema_version"}),
            )
        )
        active.completed_at = observed_at
        self.effect = confirmed
        self.draft = response.content
        return response.content

    async def checkpoint(self, result: AgentResult) -> None:
        """Commit confirmation only together with the exact locally generated IDs and draft."""
        if self.draft is None or self.metadata is None:
            return
        run = await self.session.get(t.AgentRun, result.agent_run_id)
        if run is None or run.status != "RUNNING" or result.status != AgentRunStatus.SUCCESS:
            raise ValueError("missing validated A05 strategy")
        strategy = ProductStrategyResult.model_validate_json(json.dumps(result.output))
        if strategy.product_spec is None:
            raise ValueError("missing A05 specification")
        payload = {
            "strategy": strategy.model_dump(mode="json"),
            "draft": self.draft.model_dump(mode="json"),
            "usage": self.metadata.model_dump(mode="json"),
            "experiment": self.runtime.trace.experiment_id,
            "shop_id": str(self.grant.shop_id),
            "mode": self.grant.mode,
        }
        run.output = {"checkpoint": payload, "sha256": digest(payload)}
        pending = ContractError(
            code="TRACE_UNVERIFIED", message="A05 trace pending", retryable=False
        )
        # A RUNNING row must have empty output. Hold the result until readback.
        run.status = AgentRunStatus.BLOCKED
        run.error = pending.model_dump(mode="json")
        run.completed_at = datetime.now(UTC)
        run.token_count = self.metadata.total_tokens
        run.cost_usd = self.metadata.cost_usd
        await self.session.commit()
        try:
            self.runtime.trace.finish(self.trace_id, self.draft, self.metadata)
        except Exception:
            blocked = result.model_copy(
                update={
                    "status": AgentRunStatus.BLOCKED,
                    "output": {},
                    "evidence": (),
                    "error": pending,
                }
            )
            raise _TraceInterrupted(blocked) from None
        # Resume the observer inside settlement only. A rollback retains the hold.
        await self.lock_scope()
        await self.session.refresh(run, with_for_update=True)
        if run.status != AgentRunStatus.BLOCKED or run.output.get("sha256") != digest(payload):
            raise ValueError("A05 checkpoint changed")
        run.status = "RUNNING"
        run.output = {}
        run.error = None
        run.completed_at = None
        await self.session.flush()


async def execute_strategy(
    session: AsyncSession,
    runner: AgentRunner,
    envelope: JobEnvelope,
    owner: str,
    runtime: InferenceRuntime,
) -> AgentResult:
    grant = current_grant(runtime.read_grant, envelope.job_id)
    provider = runtime.provider(grant)
    call = _Call(session, runtime, grant, envelope, owner)
    await call.lock_scope()
    definition = runner.definition_for_job(envelope)
    runner.assert_production_executable(definition)
    prompt = await session.scalar(
        select(t.PromptVersion.sha256)
        .where(t.PromptVersion.prompt_reference == definition.system_prompt_reference)
        .order_by(t.PromptVersion.version.desc())
        .limit(1)
    )
    if prompt != grant.prompt_sha256:
        raise PermissionError("inference prompt not authorized")
    for table in (t.IdempotencyRecord, t.EffectAttempt):
        if (
            await session.scalar(
                select(table.id)
                .where(or_(table.idempotency_key == call.key, table.job_id == grant.job_id))
                .limit(1)
            )
            is not None
        ):
            raise PermissionError("inference already reserved")
    try:
        result, receipt = await runner.execute(
            session,
            job=envelope,
            agent=A05ProductStrategy(call),
            production=True,
            lease_owner=owner,
            inference_provider=provider,
            inference_checkpoint=call.checkpoint,
        )
    except _TraceInterrupted as interrupted:
        await release_lease(
            session,
            job_id=grant.job_id,
            worker_id=owner,
            now=datetime.now(UTC),
            final_status=JobStatus.BLOCKED,
        )
        await session.commit()
        return interrupted.result
    await call.lock_scope()
    if result.status == AgentRunStatus.SUCCESS:
        strategy = ProductStrategyResult.model_validate_json(json.dumps(result.output))
        spec = strategy.product_spec
        if spec is not None:
            if (
                receipt.metadata is None
                or call.effect is None
                or call.effect.effect_state != "CONFIRMED"
                or spec.producing_agent_run_id != receipt.run_id
                or spec.producing_job_id != grant.job_id
                or spec.workflow_id != grant.workflow_id
            ):
                raise ValueError("unbound inference")
            await save_spec(session, spec, grant.shop_id)
        final = JobStatus.SUCCEEDED
    elif result.status == AgentRunStatus.UNCERTAIN_EXTERNAL_EFFECT:
        final = JobStatus.UNCERTAIN_EXTERNAL_EFFECT
    else:
        final = JobStatus.BLOCKED
    await release_lease(
        session, job_id=grant.job_id, worker_id=owner, now=datetime.now(UTC), final_status=final
    )
    await session.commit()
    return result
