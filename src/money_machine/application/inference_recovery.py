"""Local settlement of an interrupted, confirmed A05 result. Never dispatch inference."""

import json
import re
from datetime import UTC, datetime, timedelta
from uuid import UUID

from pydantic import BaseModel, ConfigDict
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from money_machine.agents.contracts.product_strategy import (
    ProductDraft,
    ProductStrategyInput,
    ProductStrategyResult,
)
from money_machine.application.build_spec import product_spec_record
from money_machine.application.inference_authorization import digest
from money_machine.domain.enums import AgentRunStatus, JobStatus, RetryClass, SideEffectClass
from money_machine.domain.models.common import SuccessContract
from money_machine.domain.models.product_spec import ProductSpec
from money_machine.integrations.llm.inference_trace import InferenceTrace
from money_machine.integrations.llm.interface import LLMCallMetadata
from money_machine.orchestration.leases import claim_ready_job, release_lease
from money_machine.orchestration.reconciliation import requires_inference_recovery
from money_machine.orchestration.transition_guard import require_job_transition
from money_machine.persistence import tables as t


class _Checkpoint(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    strategy: ProductStrategyResult
    draft: ProductDraft
    usage: LLMCallMetadata
    experiment: str
    shop_id: UUID
    mode: str


async def save_spec(session: AsyncSession, spec: ProductSpec, shop_id: UUID) -> None:
    session.add(
        t.Product(
            id=spec.product_id,
            shop_id=shop_id,
            workflow_id=spec.workflow_id,
            producing_job_id=spec.producing_job_id,
            identity=spec.identity,
            base_category=spec.base_category,
            working_title=spec.title,
        )
    )
    await session.flush()
    session.add(product_spec_record(spec))


async def restore_strategy(
    session: AsyncSession, job: t.Job, run_id: UUID, trace: InferenceTrace
) -> bool:
    """Caller holds the job lock. Refuse legacy confirmations without a checkpoint."""
    if (
        not requires_inference_recovery(job)
        or job.status not in (JobStatus.UNCERTAIN_EXTERNAL_EFFECT, JobStatus.BLOCKED)
        or job.lease_owner is not None
        or job.lease_expires_at is not None
        or job.object_type != "workflow_runs"
        or job.object_id != job.workflow_id
        or job.retry_class != RetryClass.RECONCILE_FIRST
        or job.side_effect_class != SideEffectClass.EXTERNAL_SPEND
        or job.idempotency_key != f"a05:strategy:{job.workflow_id}"
        or SuccessContract.model_validate(job.success_contract)
        != SuccessContract(output_model="ProductStrategyResult")
    ):
        return False
    run = await session.get(t.AgentRun, run_id, populate_existing=True, with_for_update=True)
    if (
        run is None
        or run.job_id != job.id
        or run.agent_id != "A05"
        or run.status != AgentRunStatus.BLOCKED
        or not run.error
        or run.error.get("code") != "TRACE_UNVERIFIED"
        or run.completed_at is None
        or not run.input_hash
        or run.input_hash != digest(job.input)
        or not run.lease_owner
        or run.job_attempt is None
        or job.attempt not in (run.job_attempt, run.job_attempt + 1)
    ):
        return False
    payload = run.output.get("checkpoint")
    if not isinstance(payload, dict) or digest(payload) != run.output.get("sha256"):
        return False
    saved = _Checkpoint.model_validate_json(json.dumps(payload))
    source = ProductStrategyInput.model_validate(job.input, strict=False)
    strategy, usage = saved.strategy, saved.usage
    spec = strategy.product_spec
    if (
        saved.experiment != trace.experiment_id
        or saved.mode != job.allowed_mode
        or source.workflow_id != job.workflow_id
        or source.job_id != job.id
        or strategy.agent_run_id != run.id
        or strategy.job_id != job.id
        or strategy.workflow_id != job.workflow_id
        or strategy.research_run_id != source.research_run_id
        or strategy.prompt_sha256 != run.prompt_sha256
        or strategy.prompt_reference != run.prompt_reference
        or strategy.agent_definition_version != run.agent_definition_version
        or strategy.status != AgentRunStatus.SUCCESS
        or strategy.qualification_outcome != "QUALIFIED"
        or spec is None
        or spec.producing_agent_run_id != run.id
        or spec.producing_job_id != job.id
        or spec.workflow_id != job.workflow_id
        or spec.research_run_id != source.research_run_id
        or saved.draft.apply(spec) != spec
        or usage.model_name != run.model
        or usage.total_tokens != run.token_count
        or usage.prompt_version != run.prompt_reference
        or not re.fullmatch(r"chatcmpl-[\w-]{1,100}", usage.response_id or "")
        or not re.fullmatch(r"req_[\w-]{1,100}", usage.request_id or "")
        or not usage.prompt_tokens
        or not usage.completion_tokens
        or usage.total_tokens != usage.prompt_tokens + usage.completion_tokens
    ):
        return False
    reservation = await session.scalar(
        select(t.IdempotencyRecord)
        .where(t.IdempotencyRecord.idempotency_key == job.idempotency_key)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    effects = list(
        await session.scalars(
            select(t.EffectAttempt)
            .where(
                or_(
                    t.EffectAttempt.job_id == job.id,
                    t.EffectAttempt.idempotency_key == job.idempotency_key,
                )
            )
            .order_by(t.EffectAttempt.reconciliation_attempt)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    )
    if (
        reservation is None
        or reservation.job_id != job.id
        or reservation.side_effect_class != SideEffectClass.EXTERNAL_SPEND
        or not re.fullmatch(r"A05:[0-9]+:[a-f0-9]{64}", reservation.operation)
        or reservation.completed_at is None
        or [(e.reconciliation_attempt, e.effect_state) for e in effects]
        != [(0, "UNKNOWN"), (1, "CONFIRMED")]
        or effects[1].provider_object_id != usage.response_id
        or effects[1].observed_at != reservation.completed_at
        or any(
            e.job_id != job.id
            or e.agent_run_id != run.id
            or e.provider != "openai"
            or e.operation != reservation.operation
            or e.idempotency_key != job.idempotency_key
            for e in effects
        )
    ):
        return False
    workflow = await session.get(
        t.WorkflowRun, job.workflow_id, populate_existing=True, with_for_update=True
    )
    shop = await session.get(t.Shop, saved.shop_id, populate_existing=True, with_for_update=True)
    research = await session.get(
        t.ResearchRun, source.research_run_id, populate_existing=True, with_for_update=True
    )
    if (
        workflow is None
        or workflow.completed_at
        or workflow.shop_id != saved.shop_id
        or shop is None
        or not shop.active
        or shop.deactivated_at
        or research is None
        or research.workflow_id != job.workflow_id
        or research.completed_at is None
        or await session.scalar(
            select(t.ProductSpec.id).where(t.ProductSpec.workflow_id == job.workflow_id)
        )
        is not None
        or await session.scalar(select(t.Product.id).where(t.Product.producing_job_id == job.id))
        is not None
    ):
        return False
    trace.recover(
        {
            "job_id": str(job.id),
            "workflow_id": str(job.workflow_id),
            "agent_run_id": str(run.id),
            "shop_id": str(shop.id),
            "prompt_sha256": run.prompt_sha256,
            "input_sha256": run.input_hash,
            "model": usage.model_name,
            "mode": "synthetic" if saved.mode == "simulation" else "live",
        },
        saved.draft,
        usage,
    )
    now = datetime.now(UTC)
    if job.status == JobStatus.BLOCKED:
        # The intermediate READY claim is private to this locked transaction.
        require_job_transition(JobStatus.BLOCKED, JobStatus.READY)
        job.status = JobStatus.READY
        await session.flush()
        if (
            await claim_ready_job(
                session,
                worker_id="a05-recovery",
                now=now,
                lease_duration=timedelta(minutes=5),
                eligibility=t.Job.id == job.id,
            )
            is None
        ):
            raise ValueError("A05 recovery claim refused")
        await release_lease(
            session,
            job_id=job.id,
            worker_id="a05-recovery",
            now=now,
            final_status=JobStatus.SUCCEEDED,
        )
    else:
        require_job_transition(JobStatus.UNCERTAIN_EXTERNAL_EFFECT, JobStatus.SUCCEEDED)
        job.status = JobStatus.SUCCEEDED
        job.updated_at = now
    run.status = AgentRunStatus.SUCCESS
    run.error = None
    run.output = strategy.model_dump(mode="json")
    run.token_count = usage.total_tokens
    run.cost_usd = usage.cost_usd
    run.completed_at = now
    await save_spec(session, spec, saved.shop_id)
    await session.flush()
    return True
