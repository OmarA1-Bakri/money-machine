"""Read the exact settled simulation build named by a leased primary QA job."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import or_, select

from money_machine.application.build_dispatch import BuildDispatchError, load_dispatched_build_spec
from money_machine.application.build_settlement import (
    BuildSettlementError,
    load_settled_primary_build_evidence,
)
from money_machine.application.build_spec import BuildSpecError
from money_machine.domain.enums import AutonomyMode, JobStatus
from money_machine.domain.events import EventName
from money_machine.domain.models._base import ContractModel
from money_machine.orchestration.successor_factory import (
    SuccessorFactory,
    _job_definition,  # pyright: ignore[reportPrivateUsage]
)
from money_machine.persistence import tables as t

if TYPE_CHECKING:
    from pathlib import Path

    from sqlalchemy.ext.asyncio import AsyncSession

    from money_machine.domain.models.product_spec import ProductSpec
    from money_machine.domain.models.products import BuildResult

_QA_JOB_TYPE = "ProductQAJob"
_QA_OUTPUT = "ProductQAResult"


class _PrimaryQAJobInput(ContractModel):
    parent_job_id: UUID
    mode: Literal["simulation"]
    agent_run_id: UUID
    build_result_id: UUID
    artifact_id: UUID


@dataclass(frozen=True, slots=True)
class PrimaryQAInput:
    """The exact specification, build, and manifest-verified evidence for A09."""

    spec: ProductSpec
    build: BuildResult
    snapshot: bytes
    checkpoint: bytes


async def load_primary_qa_input(
    session: AsyncSession, *, job: t.Job, evidence_root: Path
) -> PrimaryQAInput:
    """Validate primary QA lineage and read its evidence without writes or locks.

    The caller owns lease fencing and transaction locks. This read can be
    repeated inside settlement to verify that the source still matches.
    """
    definition = _job_definition(_QA_JOB_TYPE)
    if (
        definition.owner_agent_id != "A09"
        or AutonomyMode.SIMULATION not in definition.allowed_modes
        or _QA_OUTPUT not in definition.output_contracts
    ):
        raise BuildSettlementError("workflow configuration does not admit simulation QA")
    if (
        job.job_type != _QA_JOB_TYPE
        or job.owner_agent_id != "A09"
        or job.allowed_mode != AutonomyMode.SIMULATION
        or job.object_type != "products"
        or job.success_contract != {"output_model": _QA_OUTPUT}
        or job.side_effect_class != definition.side_effect_class
        or job.retry_class != definition.retry_class
    ):
        raise BuildSettlementError("primary QA requires a canonical simulation QA job")
    try:
        pinned = _PrimaryQAJobInput.model_validate_json(json.dumps(job.input))
    except (TypeError, ValidationError):
        raise BuildSettlementError("primary QA requires canonical simulation QA input") from None
    expected_input = pinned.model_dump(mode="json", exclude={"schema_version"})
    if job.input != expected_input:
        raise BuildSettlementError("primary QA requires canonical simulation QA input")

    workflow_id = job.workflow_id
    product_id = job.object_id
    parent_id = pinned.parent_job_id
    qa_id = SuccessorFactory._derive_successor_job_id(  # pyright: ignore[reportPrivateUsage]
        workflow_id=workflow_id, parent_job_id=parent_id, job_type=_QA_JOB_TYPE
    )
    qa_key = f"{_QA_JOB_TYPE}:{workflow_id}:{parent_id}"
    if job.id != qa_id or job.idempotency_key != qa_key:
        raise BuildSettlementError("primary QA requires the canonical QA job identity")
    lease = (job.attempt, job.lease_owner)
    candidates = (
        await session.scalars(
            select(t.Job)
            .where(
                or_(
                    t.Job.id == qa_id,
                    t.Job.idempotency_key == qa_key,
                    (t.Job.job_type == _QA_JOB_TYPE)
                    & or_(
                        t.Job.input["parent_job_id"].astext == str(parent_id),
                        select(t.JobDependency.id)
                        .where(
                            t.JobDependency.job_id == t.Job.id,
                            t.JobDependency.depends_on_job_id == parent_id,
                        )
                        .exists(),
                    ),
                )
            )
            .execution_options(populate_existing=True)
        )
    ).all()
    if len(candidates) != 1:
        raise BuildSettlementError("primary QA requires one canonical QA job")
    (saved,) = candidates
    if (
        saved.id != qa_id
        or saved.idempotency_key != qa_key
        or saved.workflow_id != workflow_id
        or saved.job_type != _QA_JOB_TYPE
        or saved.owner_agent_id != "A09"
        or saved.allowed_mode != AutonomyMode.SIMULATION
        or saved.object_type != "products"
        or saved.object_id != product_id
        or saved.success_contract != {"output_model": _QA_OUTPUT}
        or saved.side_effect_class != definition.side_effect_class
        or saved.retry_class != definition.retry_class
        or saved.input != expected_input
    ):
        raise BuildSettlementError("primary QA requires the persisted canonical QA job")
    if (
        saved.status != JobStatus.RUNNING
        or not saved.lease_owner
        or saved.lease_expires_at is None
        or (saved.attempt, saved.lease_owner) != lease
    ):
        raise BuildSettlementError("primary QA requires the claimed job")

    parent = await session.get(t.Job, parent_id, populate_existing=True)
    if parent is None or parent.workflow_id != workflow_id or parent.object_id != saved.object_id:
        raise BuildSettlementError("QA parent build does not belong to the QA product and workflow")
    workflow = await session.get(t.WorkflowRun, workflow_id, populate_existing=True)
    product = await session.get(t.Product, saved.object_id, populate_existing=True)
    if (
        workflow is None
        or product is None
        or product.workflow_id != workflow.id
        or product.shop_id != workflow.shop_id
    ):
        raise BuildSettlementError("QA tenant does not match the workflow and product")

    payload = pinned.model_dump(mode="json", exclude={"schema_version", "parent_job_id"})
    event_key = f"{EventName.BUILD_COMPLETED}:{parent_id}:{workflow_id}:{parent_id}"
    events = (
        await session.scalars(
            select(t.Event)
            .where(
                or_(
                    t.Event.dedupe_key == event_key,
                    (t.Event.event_name == EventName.BUILD_COMPLETED)
                    & or_(
                        t.Event.job_id == parent_id,
                        (t.Event.aggregate_type == "Job") & (t.Event.aggregate_id == parent_id),
                        t.Event.agent_run_id == pinned.agent_run_id,
                    ),
                )
            )
            .execution_options(populate_existing=True)
        )
    ).all()
    if len(events) != 1:
        raise BuildSettlementError("primary QA requires one canonical BUILD_COMPLETED event")
    (event,) = events
    if (
        event.event_name != EventName.BUILD_COMPLETED
        or event.dedupe_key != event_key
        or event.aggregate_type != "Job"
        or event.aggregate_id != parent_id
        or event.job_id != parent_id
        or event.workflow_id != workflow_id
        or event.agent_run_id != pinned.agent_run_id
        or event.payload != payload
    ):
        raise BuildSettlementError("BUILD_COMPLETED event disagrees with the QA input")

    dependencies = (
        await session.scalars(
            select(t.JobDependency)
            .where(t.JobDependency.job_id == qa_id)
            .execution_options(populate_existing=True)
        )
    ).all()
    if (
        len(dependencies) != 1
        or dependencies[0].depends_on_job_id != parent_id
        or dependencies[0].satisfied_at != event.occurred_at
    ):
        raise BuildSettlementError("primary QA requires the exact satisfied build dependency")
    try:
        spec = await load_dispatched_build_spec(session, parent)
    except (BuildDispatchError, BuildSpecError) as error:
        raise BuildSettlementError(str(error)) from error
    build, snapshot, checkpoint = await load_settled_primary_build_evidence(
        session,
        job=parent,
        payload=payload,
        spec=spec,
        evidence_root=evidence_root,
        event_occurred_at=event.occurred_at,
    )
    return PrimaryQAInput(spec=spec, build=build, snapshot=snapshot, checkpoint=checkpoint)
