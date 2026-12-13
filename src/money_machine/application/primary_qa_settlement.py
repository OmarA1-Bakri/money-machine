"""Bind a leased simulation A09 verdict to its durable run and A07 evidence."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from uuid import UUID, uuid5

from pydantic import ValidationError

from money_machine.agents.implementations.simulated_product_qa import evaluate_primary_product_qa
from money_machine.application.build_settlement import BuildSettlementError
from money_machine.domain.enums import AgentRunStatus, AutonomyMode, BranchOutcome, JobStatus
from money_machine.domain.models.products import ProductQAResult
from money_machine.persistence import tables as t

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from money_machine.agents.runtime import AgentRunReceipt
    from money_machine.application.primary_qa_input import PrimaryQAInput
    from money_machine.domain.models.jobs import AgentResult


async def lock_qa_lease(
    session: AsyncSession, *, job_id: UUID, worker_id: str, attempt: int
) -> t.Job:
    """Refresh the claimed job and hold its row lock through settlement."""
    job = await session.get(t.Job, job_id, populate_existing=True, with_for_update=True)
    if (
        job is None
        or job.job_type != "ProductQAJob"
        or job.status != JobStatus.RUNNING
        or job.lease_owner != worker_id
        or job.attempt != attempt
        or job.lease_expires_at is None
        or job.lease_expires_at <= datetime.now(UTC)
    ):
        raise BuildSettlementError("simulation QA no longer holds its lease and attempt")
    return job


async def stage_primary_qa(
    session: AsyncSession,
    *,
    job: t.Job,
    result: AgentResult,
    receipt: AgentRunReceipt,
    source: PrimaryQAInput,
    settled_at: datetime,
) -> dict[str, object] | None:
    """Validate the terminal run and stage its verdict, returning only a PASS payload."""
    run = await session.get(t.AgentRun, receipt.run_id, populate_existing=True)
    if (
        run is None
        or run.id != result.agent_run_id
        or run.job_id != job.id
        or run.job_attempt != job.attempt
        or run.lease_owner != job.lease_owner
        or run.agent_id != "A09"
        or run.execution_context is not None
        or run.model is not None
        or run.status != result.status
        or run.output != result.output
        or run.started_at < source.build.completed_at
        or run.started_at != receipt.started_at
        or run.completed_at != receipt.completed_at
        or not run.started_at <= receipt.completed_at <= settled_at
        or result.artifacts
        or result.effects
        or result.emitted_events
    ):
        raise BuildSettlementError("primary QA result does not match the leased read-only run")

    mode = AutonomyMode.SIMULATION.value
    simulation_output = {"execution_mode": mode, "inference_performed": False}
    if result.status != AgentRunStatus.SUCCESS:
        valid_block = (
            result.status == AgentRunStatus.BLOCKED
            and result.error is not None
            and result.error.code == "PRIMARY_QA_BLOCKED"
            and result.output == simulation_output
            and result.output.get("inference_performed") is False
        )
        valid_failure = (
            result.status == AgentRunStatus.FAILURE
            and result.error is not None
            and result.error.code == "AGENT_EXECUTION_FAILED"
            and not result.output
        )
        if result.evidence or not (valid_block or valid_failure):
            raise BuildSettlementError("primary QA non-success run has unexpected output")
        return None

    try:
        qa = ProductQAResult.model_validate_json(json.dumps(result.output.get("qa_result")))
    except ValidationError as error:
        raise BuildSettlementError("primary QA requires a typed verdict") from error
    if not run.started_at <= qa.completed_at <= receipt.completed_at:
        raise BuildSettlementError("primary QA verdict must be observed during its run")

    # The verifier derives every check and member digest from the re-read A07 input.
    expected = await evaluate_primary_product_qa(
        source.spec,
        source.build,
        source.snapshot,
        source.checkpoint,
        result_id=uuid5(run.id, "primary-qa-result"),
        recorded_at=qa.completed_at,
    )
    if (
        qa != expected
        or result.evidence != expected.evidence
        or result.output.get("inference_performed") is not False
        or result.output != {**simulation_output, "qa_result": expected.model_dump(mode="json")}
    ):
        raise BuildSettlementError(
            "primary QA verdict or evidence disagrees with the settled build"
        )

    (manifest,) = source.build.artifacts
    session.add(
        t.QaResult(
            id=qa.result_id,
            job_id=job.id,
            build_id=qa.build_result_id,
            outcome=qa.outcome.value,
            checks=[check.model_dump(mode="json") for check in qa.checks],
            defect_codes=list(qa.defect_codes),
            completed_at=qa.completed_at,
        )
    )
    await session.flush()
    session.add(t.QaResultArtifact(qa_result_id=qa.result_id, artifact_id=manifest.artifact_id))
    session.add_all(
        t.EvidenceReference(
            id=item.evidence_id,
            owner_type="qa_results",
            owner_id=qa.result_id,
            evidence_type=item.evidence_type,
            source_reference=item.source_reference,
            safe_summary=item.safe_summary,
            sha256=item.sha256,
            artifact_id=item.artifact_id,
            producing_job_id=item.producing_job_id,
            observed_at=item.observed_at,
            recorded_at=settled_at,
        )
        for item in qa.evidence
    )
    await session.flush()
    if qa.outcome == BranchOutcome.FAIL:
        return None
    return {
        "mode": mode,
        "agent_run_id": str(run.id),
        "qa_result_id": str(qa.result_id),
        "build_result_id": str(qa.build_result_id),
        "artifact_id": str(manifest.artifact_id),
    }
