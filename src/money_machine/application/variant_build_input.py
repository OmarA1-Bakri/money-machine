"""Read the exact A07 build and A09 PASS authorized for one leased A08 variant job."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import or_, select

from money_machine.application.build_dispatch import strict_json_equal
from money_machine.application.build_settlement import (
    BuildSettlementError,
    load_settled_primary_build_evidence,
)
from money_machine.application.primary_qa_dispatch import (
    PrimaryQADispatchError,
    verify_primary_qa_pass,
)
from money_machine.domain.enums import AutonomyMode, JobStatus
from money_machine.domain.events import EventName
from money_machine.domain.models._base import ContractModel, PositiveInt
from money_machine.orchestration.successor_factory import (
    SuccessorFactory,
    _job_definition,  # pyright: ignore[reportPrivateUsage]
)
from money_machine.persistence import tables as t

if TYPE_CHECKING:
    from datetime import datetime
    from pathlib import Path

    from sqlalchemy.ext.asyncio import AsyncSession

    from money_machine.domain.models.product_spec import ProductSpec
    from money_machine.domain.models.products import BuildResult

_VARIANT_JOB_TYPE = "VariantBuildJob"
_VARIANT_AGENT = "A08"
_VARIANT_OUTPUT = "BuildResult"
_QA_JOB_TYPE = "ProductQAJob"
_QA_AGENT = "A09"
_QA_OUTPUT = "ProductQAResult"


class VariantBuildInputError(BuildSettlementError):
    """The A08 job does not name one verified A09 PASS over the exact A07 build."""


@dataclass(frozen=True, slots=True)
class VariantBuildInput:
    """Frozen lineage and bytes that one claimed A08 job may build from."""

    spec: ProductSpec
    build: BuildResult
    snapshot: bytes
    checkpoint: bytes
    variant_job_id: UUID
    workflow_id: UUID
    product_id: UUID
    spec_id: UUID
    build_job_id: UUID
    build_run_id: UUID
    qa_job_id: UUID
    qa_run_id: UUID
    qa_result_id: UUID


class _VariantBuildPin(ContractModel):
    """The exact eight pins the A09 PASS handoff wrote onto the A08 job."""

    mode: Literal["simulation"]
    agent_run_id: UUID
    qa_result_id: UUID
    build_result_id: UUID
    artifact_id: UUID
    parent_job_id: UUID
    spec_id: UUID
    spec_version: PositiveInt


async def load_variant_build_input(
    session: AsyncSession, *, job: t.Job, evidence_root: Path
) -> VariantBuildInput:
    """Validate A08 lineage and read its immutable A07 evidence without writes.

    The caller owns the lease, heartbeat, expiry and transaction boundary. This read
    can be repeated inside settlement to prove that the source still matches.
    """
    return await _load_variant_build_input(
        session, job=job, evidence_root=evidence_root, released_at=None
    )


async def _load_variant_build_input(
    session: AsyncSession, *, job: t.Job, evidence_root: Path, released_at: datetime | None
) -> VariantBuildInput:
    definition = _job_definition(_VARIANT_JOB_TYPE)
    qa_definition = _job_definition(_QA_JOB_TYPE)
    if (
        definition.owner_agent_id != _VARIANT_AGENT
        or AutonomyMode.SIMULATION not in definition.allowed_modes
        or _VARIANT_OUTPUT not in definition.output_contracts
        or qa_definition.owner_agent_id != _QA_AGENT
        or AutonomyMode.SIMULATION not in qa_definition.allowed_modes
        or _QA_OUTPUT not in qa_definition.output_contracts
        or _VARIANT_JOB_TYPE not in qa_definition.successor_job_types
    ):
        raise VariantBuildInputError("workflow configuration does not admit simulation variants")
    if (
        job.job_type != _VARIANT_JOB_TYPE
        or job.owner_agent_id != _VARIANT_AGENT
        or job.allowed_mode != AutonomyMode.SIMULATION
        or job.object_type != "products"
        or job.success_contract != {"output_model": _VARIANT_OUTPUT}
        or job.side_effect_class != definition.side_effect_class
        or job.retry_class != definition.retry_class
    ):
        raise VariantBuildInputError("variant build requires a canonical simulation A08 job")
    try:
        pinned = _VariantBuildPin.model_validate_json(json.dumps(job.input))
    except (TypeError, ValidationError):
        raise VariantBuildInputError(
            "variant build requires canonical simulation variant input"
        ) from None
    expected_input = pinned.model_dump(mode="json", exclude={"schema_version"})
    if not strict_json_equal(job.input, expected_input):
        raise VariantBuildInputError("variant build requires canonical simulation variant input")

    variant_id = SuccessorFactory._derive_successor_job_id(  # pyright: ignore[reportPrivateUsage]
        workflow_id=job.workflow_id,
        parent_job_id=pinned.parent_job_id,
        job_type=_VARIANT_JOB_TYPE,
    )
    variant_key = f"{_VARIANT_JOB_TYPE}:{job.workflow_id}:{pinned.parent_job_id}"
    if job.id != variant_id or job.idempotency_key != variant_key:
        raise VariantBuildInputError("variant build requires the canonical variant job identity")
    claim = (job.attempt, job.lease_owner)

    aliases = (
        await session.scalars(
            select(t.Job)
            .where(
                or_(
                    t.Job.id == variant_id,
                    t.Job.idempotency_key == variant_key,
                    (t.Job.job_type == _VARIANT_JOB_TYPE)
                    & or_(
                        t.Job.input["parent_job_id"].astext == str(pinned.parent_job_id),
                        t.Job.input["qa_result_id"].astext == str(pinned.qa_result_id),
                        t.Job.input["agent_run_id"].astext == str(pinned.agent_run_id),
                        select(t.JobDependency.id)
                        .where(
                            t.JobDependency.job_id == t.Job.id,
                            t.JobDependency.depends_on_job_id == pinned.parent_job_id,
                        )
                        .exists(),
                    ),
                )
            )
            .execution_options(populate_existing=True)
        )
    ).all()
    if len(aliases) != 1:
        raise VariantBuildInputError("variant build requires one canonical variant job")
    (saved,) = aliases
    if (
        saved.id != job.id
        or saved.workflow_id != job.workflow_id
        or saved.job_type != _VARIANT_JOB_TYPE
        or saved.object_type != "products"
        or saved.object_id != job.object_id
        or saved.owner_agent_id != _VARIANT_AGENT
        or saved.allowed_mode != AutonomyMode.SIMULATION
        or saved.success_contract != {"output_model": _VARIANT_OUTPUT}
        or saved.side_effect_class != definition.side_effect_class
        or saved.retry_class != definition.retry_class
        or saved.idempotency_key != variant_key
        or not strict_json_equal(saved.input, expected_input)
        or saved.attempt != claim[0]
        or saved.lease_owner != claim[1]
    ):
        raise VariantBuildInputError("variant build requires the persisted canonical variant job")
    if released_at is None:
        if (
            saved.status != JobStatus.RUNNING
            or not saved.lease_owner
            or saved.lease_expires_at is None
        ):
            raise VariantBuildInputError(
                "variant build requires the claimed simulation variant job"
            )
    elif (
        saved.status != JobStatus.SUCCEEDED
        or saved.lease_owner is not None
        or saved.lease_expires_at is not None
        or saved.heartbeat_at is not None
        or saved.updated_at != released_at
    ):
        raise VariantBuildInputError(
            "variant completion requires a released simulation variant job at its release time"
        )

    workflow = await session.get(t.WorkflowRun, job.workflow_id, populate_existing=True)
    product = await session.get(t.Product, job.object_id, populate_existing=True)
    if (
        workflow is None
        or product is None
        or product.workflow_id != workflow.id
        or product.shop_id != workflow.shop_id
    ):
        raise VariantBuildInputError("variant build requires its workflow and shop product")

    qa = await session.get(t.Job, pinned.parent_job_id, populate_existing=True)
    if (
        qa is None
        or qa.id != pinned.parent_job_id
        or qa.workflow_id != job.workflow_id
        or qa.job_type != _QA_JOB_TYPE
        or qa.owner_agent_id != _QA_AGENT
        or qa.allowed_mode != AutonomyMode.SIMULATION
        or qa.object_type != "products"
        or qa.object_id != product.id
        or qa.success_contract != {"output_model": _QA_OUTPUT}
        or qa.side_effect_class != qa_definition.side_effect_class
        or qa.retry_class != qa_definition.retry_class
        or qa.status != JobStatus.SUCCEEDED
        or qa.lease_owner is not None
        or qa.lease_expires_at is not None
    ):
        raise VariantBuildInputError("variant build requires one released simulation A09 PASS")

    qa_payload: dict[str, object] = {
        "mode": pinned.mode,
        "agent_run_id": str(pinned.agent_run_id),
        "qa_result_id": str(pinned.qa_result_id),
        "build_result_id": str(pinned.build_result_id),
        "artifact_id": str(pinned.artifact_id),
    }
    event_key = (
        f"{EventName.BUILD_QA_PASSED}:{pinned.parent_job_id}:{job.workflow_id}:"
        f"{pinned.parent_job_id}"
    )
    events = (
        await session.scalars(
            select(t.Event)
            .where(
                or_(
                    t.Event.dedupe_key == event_key,
                    (t.Event.event_name == EventName.BUILD_QA_PASSED)
                    & or_(
                        t.Event.job_id == pinned.parent_job_id,
                        (t.Event.aggregate_type == "Job")
                        & (t.Event.aggregate_id == pinned.parent_job_id),
                        t.Event.agent_run_id == pinned.agent_run_id,
                    ),
                )
            )
            .execution_options(populate_existing=True)
        )
    ).all()
    if len(events) != 1:
        raise VariantBuildInputError("variant build requires one canonical BUILD_QA_PASSED event")
    (event,) = events
    if (
        event.event_name != EventName.BUILD_QA_PASSED
        or event.dedupe_key != event_key
        or event.aggregate_type != "Job"
        or event.aggregate_id != pinned.parent_job_id
        or event.job_id != pinned.parent_job_id
        or event.workflow_id != job.workflow_id
        or event.agent_run_id != pinned.agent_run_id
        or event.occurred_at != saved.scheduled_at
        or not strict_json_equal(event.payload, qa_payload)
    ):
        raise VariantBuildInputError("BUILD_QA_PASSED event disagrees with the variant input")

    dependencies = (
        await session.scalars(
            select(t.JobDependency)
            .where(t.JobDependency.job_id == variant_id)
            .execution_options(populate_existing=True)
        )
    ).all()
    if (
        len(dependencies) != 1
        or dependencies[0].depends_on_job_id != pinned.parent_job_id
        or dependencies[0].satisfied_at != event.occurred_at
    ):
        raise VariantBuildInputError("variant build requires the satisfied A09 dependency")

    try:
        spec, qa_run_id, qa_result_id = await verify_primary_qa_pass(
            session, job=qa, payload=qa_payload, occurred_at=event.occurred_at
        )
    except PrimaryQADispatchError as error:
        raise VariantBuildInputError(str(error)) from error
    if (
        qa_run_id != pinned.agent_run_id
        or qa_result_id != pinned.qa_result_id
        or spec.spec_id != pinned.spec_id
        or spec.version != pinned.spec_version
        or spec.product_id != product.id
        or spec.workflow_id != job.workflow_id
    ):
        raise VariantBuildInputError("A09 PASS disagrees with the variant input")

    build_row = await session.get(t.NotionBuild, pinned.build_result_id, populate_existing=True)
    if build_row is None or build_row.agent_run_id is None:
        raise VariantBuildInputError("variant build requires the settled A07 build")
    build_run_id = build_row.agent_run_id
    build_job = await session.get(t.Job, build_row.job_id, populate_existing=True)
    if (
        build_job is None
        or build_job.workflow_id != job.workflow_id
        or build_job.object_id != product.id
        or build_job.status != JobStatus.SUCCEEDED
    ):
        raise VariantBuildInputError("variant build requires the settled A07 build")

    build_payload: dict[str, object] = {
        "mode": pinned.mode,
        "agent_run_id": str(build_run_id),
        "build_result_id": str(pinned.build_result_id),
        "artifact_id": str(pinned.artifact_id),
    }
    build_event_key = f"{EventName.BUILD_COMPLETED}:{build_job.id}:{job.workflow_id}:{build_job.id}"
    build_events = (
        await session.scalars(
            select(t.Event)
            .where(
                or_(
                    t.Event.dedupe_key == build_event_key,
                    (t.Event.event_name == EventName.BUILD_COMPLETED)
                    & or_(
                        t.Event.job_id == build_job.id,
                        (t.Event.aggregate_type == "Job") & (t.Event.aggregate_id == build_job.id),
                        t.Event.agent_run_id == build_run_id,
                    ),
                )
            )
            .execution_options(populate_existing=True)
        )
    ).all()
    if len(build_events) != 1:
        raise VariantBuildInputError("A07 build requires one canonical BUILD_COMPLETED event")
    (build_event,) = build_events
    if (
        build_event.event_name != EventName.BUILD_COMPLETED
        or build_event.dedupe_key != build_event_key
        or build_event.aggregate_type != "Job"
        or build_event.aggregate_id != build_job.id
        or build_event.job_id != build_job.id
        or build_event.workflow_id != job.workflow_id
        or build_event.agent_run_id != build_run_id
        or not strict_json_equal(build_event.payload, build_payload)
    ):
        raise VariantBuildInputError("BUILD_COMPLETED event disagrees with the variant input")

    try:
        build, snapshot, checkpoint = await load_settled_primary_build_evidence(
            session,
            job=build_job,
            payload=build_payload,
            spec=spec,
            evidence_root=evidence_root,
            event_occurred_at=build_event.occurred_at,
        )
    except BuildSettlementError as error:
        raise VariantBuildInputError(str(error)) from error
    if (
        build.result_id != pinned.build_result_id
        or build.spec_id != spec.spec_id
        or build.workflow_id != job.workflow_id
        or build.product_id != product.id
        or build.artifacts[0].artifact_id != pinned.artifact_id
        or build.artifacts[0].producing_agent_run_id != build_run_id
    ):
        raise VariantBuildInputError("A07 build disagrees with the variant input")

    return VariantBuildInput(
        spec=spec,
        build=build,
        snapshot=snapshot,
        checkpoint=checkpoint,
        variant_job_id=variant_id,
        workflow_id=job.workflow_id,
        product_id=product.id,
        spec_id=spec.spec_id,
        build_job_id=build_job.id,
        build_run_id=build_run_id,
        qa_job_id=qa.id,
        qa_run_id=qa_run_id,
        qa_result_id=qa_result_id,
    )
