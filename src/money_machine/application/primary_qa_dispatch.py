"""Validate the durable A09 PASS and its primary build before creating a successor."""

from __future__ import annotations

import json
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from uuid import UUID, uuid5

from pydantic import ValidationError
from sqlalchemy import or_, select

from money_machine.agents.base import AgentRegistryError, parse_system_prompt_reference
from money_machine.agents.prompt_store import PromptStore
from money_machine.agents.registry import AgentRegistry
from money_machine.application.build_dispatch import (
    BuildDispatchError,
    load_dispatched_build_spec,
    strict_json_equal,
)
from money_machine.application.build_settlement import (
    BuildSettlementError,
    verify_settled_primary_build_members,
)
from money_machine.application.build_spec import BuildSpecError
from money_machine.domain.enums import AgentRunStatus, AutonomyMode, BranchOutcome
from money_machine.domain.events import EventName
from money_machine.domain.models._base import ContractModel
from money_machine.domain.models.products import ProductQAResult
from money_machine.persistence import tables as t
from money_machine.persistence.repositories.agents import (
    AgentDefinitionRepository,
    PromptVersionRepository,
)

if TYPE_CHECKING:
    from datetime import datetime

    from sqlalchemy.ext.asyncio import AsyncSession

    from money_machine.domain.models.common import ArtifactReference
    from money_machine.domain.models.product_spec import ProductSpec

_CHECKS = (
    "structure",
    "spec_coverage",
    "design_shell",
    "identity_content",
    "linked_views",
    "formulas_compile",
    "notification_row",
    "palette",
    "page_count",
    "isolation",
)


class PrimaryQADispatchError(ValueError):
    """The delivered event disagrees with the saved QA proof or successor."""


class _BuildPin(ContractModel):
    parent_job_id: UUID
    mode: Literal["simulation"]
    agent_run_id: UUID
    build_result_id: UUID
    artifact_id: UUID


def _parse_pin(job: t.Job) -> _BuildPin:
    try:
        pin = _BuildPin.model_validate_json(json.dumps(job.input))
    except (TypeError, ValidationError):
        raise PrimaryQADispatchError("QA job lacks the canonical A07 build pin") from None
    if job.input != pin.model_dump(mode="json", exclude={"schema_version"}):
        raise PrimaryQADispatchError("QA job lacks the canonical A07 build pin")
    return pin


async def _verify_build(
    session: AsyncSession, job: t.Job, pin: _BuildPin
) -> tuple[ProductSpec, ArtifactReference, datetime, dict[str, str]]:
    parent = await session.get(t.Job, pin.parent_job_id, populate_existing=True)
    workflow = await session.get(t.WorkflowRun, job.workflow_id, populate_existing=True)
    # Hold the product row through dispatch so a new spec cannot supersede the pin.
    product = await session.get(
        t.Product, job.object_id, populate_existing=True, with_for_update=True
    )
    if (
        parent is None
        or parent.workflow_id != job.workflow_id
        or parent.object_id != job.object_id
        or workflow is None
        or product is None
        or product.workflow_id != workflow.id
        or product.shop_id != workflow.shop_id
    ):
        raise PrimaryQADispatchError("QA build, product and workflow must share exact lineage")

    key = f"{EventName.BUILD_COMPLETED}:{parent.id}:{workflow.id}:{parent.id}"
    events = (
        await session.scalars(
            select(t.Event)
            .where(
                or_(
                    t.Event.dedupe_key == key,
                    (t.Event.event_name == EventName.BUILD_COMPLETED)
                    & or_(
                        t.Event.job_id == parent.id,
                        (t.Event.aggregate_type == "Job") & (t.Event.aggregate_id == parent.id),
                        t.Event.agent_run_id == pin.agent_run_id,
                    ),
                )
            )
            .execution_options(populate_existing=True)
        )
    ).all()
    if len(events) != 1:
        raise PrimaryQADispatchError("QA requires one canonical BUILD_COMPLETED event")
    (event,) = events
    payload = pin.model_dump(mode="json", exclude={"schema_version", "parent_job_id"})
    if (
        event.event_name != EventName.BUILD_COMPLETED
        or event.dedupe_key != key
        or event.aggregate_type != "Job"
        or event.aggregate_id != parent.id
        or event.job_id != parent.id
        or event.workflow_id != workflow.id
        or event.agent_run_id != pin.agent_run_id
        or event.payload != payload
    ):
        raise PrimaryQADispatchError("BUILD_COMPLETED event disagrees with the QA build pin")

    dependencies = (
        await session.scalars(
            select(t.JobDependency)
            .where(t.JobDependency.job_id == job.id)
            .execution_options(populate_existing=True)
        )
    ).all()
    if (
        len(dependencies) != 1
        or dependencies[0].depends_on_job_id != parent.id
        or dependencies[0].satisfied_at != event.occurred_at
    ):
        raise PrimaryQADispatchError("QA requires the exact satisfied build dependency")
    try:
        spec = await load_dispatched_build_spec(session, parent)
        build, digests = await verify_settled_primary_build_members(
            session, job=parent, payload=payload, spec=spec, event_occurred_at=event.occurred_at
        )
    except (BuildDispatchError, BuildSpecError, BuildSettlementError) as error:
        raise PrimaryQADispatchError(str(error)) from error

    (manifest,) = build.artifacts
    ambiguous = await session.scalar(
        select(
            select(t.AgentRun.id)
            .where(
                t.AgentRun.job_id == parent.id,
                t.AgentRun.id != pin.agent_run_id,
                t.AgentRun.status == AgentRunStatus.SUCCESS,
            )
            .exists()
            | select(t.NotionBuild.id)
            .where(t.NotionBuild.job_id == parent.id, t.NotionBuild.id != build.result_id)
            .exists()
            | select(t.Artifact.id)
            .where(
                t.Artifact.producing_job_id == parent.id,
                t.Artifact.logical_role == manifest.logical_role,
                t.Artifact.id != manifest.artifact_id,
            )
            .exists()
        )
    )
    if ambiguous or build.spec_id != spec.spec_id:
        raise PrimaryQADispatchError("QA build evidence or spec is inconsistent")
    return spec, manifest, event.occurred_at, digests


async def _verify_prompt(session: AsyncSession, run: t.AgentRun) -> None:
    root = Path(__file__).resolve().parents[3]
    try:
        definition = AgentRegistry.from_yaml(root).get("A09")
        reference = definition.system_prompt_reference
        agent_id, version = parse_system_prompt_reference(reference)
        if agent_id != definition.agent_id:
            raise ValueError("configured A09 prompt names another agent")
        version_number = int(version.removeprefix("v"))
    except (AgentRegistryError, ValueError, OSError) as error:
        raise PrimaryQADispatchError("QA PASS requires the configured A09 prompt") from error
    saved = await AgentDefinitionRepository(session).by_agent_id(agent_id)
    prompt = await PromptVersionRepository(session).by_reference(reference, populate_existing=True)
    if (
        saved is None
        or saved.id != run.agent_definition_id
        or saved.contract_version != definition.contract_version
        or run.agent_definition_version != definition.contract_version
        or prompt is None
        or prompt.version != version_number
        or prompt.id != run.prompt_version_id
        or run.prompt_reference != reference
        or run.prompt_sha256 != prompt.sha256
    ):
        raise PrimaryQADispatchError("QA PASS requires the configured A09 prompt")
    try:
        PromptStore(root).load(agent_id, version, expected_hash=prompt.sha256)
    except (ValueError, OSError) as error:
        raise PrimaryQADispatchError("QA PASS requires the configured A09 prompt bytes") from error


def _parse_pass(run: t.AgentRun) -> ProductQAResult:
    try:
        qa = ProductQAResult.model_validate_json(json.dumps(run.output.get("qa_result")))
    except (TypeError, ValidationError):
        raise PrimaryQADispatchError("A09 run lacks a typed QA result") from None
    expected_output = {
        "execution_mode": AutonomyMode.SIMULATION.value,
        "inference_performed": False,
        "qa_result": qa.model_dump(mode="json"),
    }
    if (
        qa.outcome != BranchOutcome.PASS
        or qa.result_id != uuid5(run.id, "primary-qa-result")
        or tuple(check.name for check in qa.checks) != _CHECKS
        or any(check.evidence != qa.evidence for check in qa.checks)
        or not strict_json_equal(run.output, expected_output)
    ):
        raise PrimaryQADispatchError("A09 run lacks the exact checked simulation PASS")
    return qa


async def _verify_evidence(
    session: AsyncSession,
    qa: ProductQAResult,
    manifest: ArtifactReference,
    spec_id: UUID,
    settled_at: datetime,
    digests: dict[str, str],
) -> None:
    artifact_ids = (
        await session.scalars(
            select(t.QaResultArtifact.artifact_id).where(
                t.QaResultArtifact.qa_result_id == qa.result_id
            )
        )
    ).all()
    if list(artifact_ids) != [manifest.artifact_id]:
        raise PrimaryQADispatchError("QA requires one checked manifest link")
    rows = (
        await session.scalars(
            select(t.EvidenceReference)
            .where(t.EvidenceReference.owner_id == qa.result_id)
            .execution_options(populate_existing=True)
        )
    ).all()
    evidence = {row.id: row for row in rows}
    names = ("manifest", "checkpoint", "snapshot")
    if (
        len(rows) != len(names)
        or len(qa.evidence) != len(names)
        or len({reference.sha256 for reference in qa.evidence}) != len(names)
    ):
        raise PrimaryQADispatchError("QA requires exact manifest and member evidence references")
    for name, reference in zip(names, qa.evidence, strict=True):
        row = evidence.get(reference.evidence_id)
        if (
            row is None
            or row.owner_type != "qa_results"
            or row.recorded_at != settled_at
            or reference.evidence_id != uuid5(qa.result_id, f"primary-qa:{name}")
            or reference.evidence_type != f"primary_build_{name}"
            or reference.source_reference != f"primary-qa/{spec_id}/{name}"
            or reference.safe_summary != f"Immutable A07 primary build {name} evidence"
            or reference.artifact_id != manifest.artifact_id
            or reference.producing_job_id != manifest.producing_job_id
            or reference.observed_at != qa.completed_at
            or reference.sha256 != digests[name]
            or any(
                getattr(row, field) != value
                for field, value in reference.model_dump(
                    exclude={"schema_version", "evidence_id"}
                ).items()
            )
        ):
            raise PrimaryQADispatchError("QA evidence reference disagrees with the checked build")


async def verify_primary_qa_pass(
    session: AsyncSession, *, job: t.Job, payload: dict[str, object], occurred_at: datetime
) -> tuple[ProductSpec, UUID, UUID]:
    """Validate the worker's terminal proof under the caller's QA job lock."""
    pin = _parse_pin(job)
    aliases = (
        await session.scalars(
            select(t.Job.id).where(
                t.Job.job_type == "ProductQAJob",
                or_(
                    t.Job.input["parent_job_id"].astext == str(pin.parent_job_id),
                    select(t.JobDependency.id)
                    .where(
                        t.JobDependency.job_id == t.Job.id,
                        t.JobDependency.depends_on_job_id == pin.parent_job_id,
                    )
                    .exists(),
                ),
            )
        )
    ).all()
    if list(aliases) != [job.id]:
        raise PrimaryQADispatchError("A07 build requires one canonical QA job")
    if job.heartbeat_at is not None or job.updated_at != occurred_at:
        raise PrimaryQADispatchError("QA PASS must use the observed job settlement time")
    runs = (
        await session.scalars(
            select(t.AgentRun)
            .where(t.AgentRun.job_id == job.id, t.AgentRun.status.in_(("SUCCESS", "RUNNING")))
            .execution_options(populate_existing=True)
        )
    ).all()
    if len(runs) != 1:
        raise PrimaryQADispatchError("QA PASS requires one successful terminal A09 run")
    (run,) = runs
    input_hash = sha256(json.dumps(job.input, sort_keys=True, separators=(",", ":")).encode())
    if (
        run.agent_id != "A09"
        or run.status != AgentRunStatus.SUCCESS
        or run.completed_at is None
        or run.error is not None
        or run.model is not None
        or run.execution_context is not None
        or run.input_hash != input_hash.hexdigest()
        or not run.lease_owner
        or run.job_attempt != job.attempt
    ):
        raise PrimaryQADispatchError("QA PASS requires one successful terminal A09 run")
    await _verify_prompt(session, run)
    if (
        await session.scalar(
            select(t.Artifact.id).where(t.Artifact.producing_agent_run_id == run.id).limit(1)
        )
        is not None
    ):
        raise PrimaryQADispatchError("Simulation A09 must only reference A07 artifacts")
    qa = _parse_pass(run)
    if payload != {
        "mode": AutonomyMode.SIMULATION.value,
        "agent_run_id": str(run.id),
        "qa_result_id": str(qa.result_id),
        "build_result_id": str(qa.build_result_id),
        "artifact_id": str(pin.artifact_id),
    }:
        raise PrimaryQADispatchError("QA PASS payload disagrees with the terminal A09 run")
    spec, manifest, built_at, digests = await _verify_build(session, job, pin)
    if (
        qa.build_result_id != pin.build_result_id
        or qa.checked_artifact_ids != (manifest.artifact_id,)
        or not built_at <= run.started_at <= qa.completed_at <= run.completed_at <= occurred_at
    ):
        raise PrimaryQADispatchError("A09 verdict disagrees with the checked build or chronology")

    rows = (
        await session.scalars(
            select(t.QaResult)
            .where(t.QaResult.job_id == job.id)
            .execution_options(populate_existing=True)
        )
    ).all()
    if len(rows) != 1:
        raise PrimaryQADispatchError("A09 run requires one persisted QA verdict")
    (saved,) = rows
    if (
        saved.id != qa.result_id
        or saved.build_id != qa.build_result_id
        or saved.completed_at != qa.completed_at
        or saved.outcome != BranchOutcome.PASS
        or not strict_json_equal(
            saved.checks, [check.model_dump(mode="json") for check in qa.checks]
        )
        or not strict_json_equal(saved.defect_codes, list(qa.defect_codes))
    ):
        raise PrimaryQADispatchError("Persisted QA verdict disagrees with the terminal A09 result")
    await _verify_evidence(session, qa, manifest, spec.spec_id, occurred_at, digests)
    return spec, run.id, qa.result_id
