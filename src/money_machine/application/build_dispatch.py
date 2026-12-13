"""Prove that a simulation build is authorized by a persisted A06 PASS."""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import func, or_, select

from money_machine.application.build_spec import load_build_spec
from money_machine.domain.enums import AutonomyMode, BranchOutcome, JobStatus
from money_machine.domain.events import EventName
from money_machine.domain.services.dedupe import normalize_title
from money_machine.persistence import tables as t

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from money_machine.domain.models.product_spec import ProductSpec


class BuildDispatchError(ValueError):
    """A delivery or build job lacks matching durable authorization."""


def _uuid(data: dict[str, object], name: str) -> UUID:
    value = data.get(name)
    if isinstance(value, str):
        try:
            parsed = UUID(value)
        except ValueError:
            pass
        else:
            if str(parsed) == value:
                return parsed
    raise BuildDispatchError(f"build dispatch requires a canonical {name}")


def strict_json_equal(left: object, right: object) -> bool:
    """Compare two JSON values type-for-type, ignoring only object key order.

    Python considers ``1 == True`` and ``1 == 1.0``. Persisted event payloads and
    pinned job inputs must not: a replayed or tampered delivery that changes a
    JSON type is not the stored document, even when the values compare equal.
    """
    if type(left) is not type(right):
        return False
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(
            strict_json_equal(left[key], right[key]) for key in left
        )
    if isinstance(left, (list, tuple)) and isinstance(right, (list, tuple)):
        return len(left) == len(right) and all(
            strict_json_equal(first, second) for first, second in zip(left, right, strict=True)
        )
    return left == right


def build_input(spec: ProductSpec, *, parent_job_id: UUID, result_id: UUID) -> dict[str, object]:
    return {
        "mode": AutonomyMode.SIMULATION.value,
        "parent_job_id": str(parent_job_id),
        "workflow_id": str(spec.workflow_id),
        "product_id": str(spec.product_id),
        "spec_id": str(spec.spec_id),
        "spec_version": spec.version,
        "dedupe_result_id": str(result_id),
    }


def dedupe_pass_key(workflow_id: UUID, parent_job_id: UUID) -> str:
    return f"{EventName.DEDUPE_PASSED}:{parent_job_id}:{workflow_id}:{parent_job_id}"


def require_matching_event(
    event: t.Event, *, workflow_id: UUID, parent_job_id: UUID, key: str
) -> None:
    if (
        event.event_name != EventName.DEDUPE_PASSED
        or event.aggregate_type != "Job"
        or event.aggregate_id != parent_job_id
        or event.job_id != parent_job_id
        or event.workflow_id != workflow_id
        or event.dedupe_key != key
    ):
        raise BuildDispatchError("persisted dedupe event identity disagrees with its delivery")


async def verify_dedupe_pass(
    session: AsyncSession,
    *,
    workflow_id: UUID,
    parent_job_id: UUID,
    payload: dict[str, object],
    lock: bool = False,
) -> tuple[ProductSpec, UUID]:
    """Load the exact spec proven by the event payload and its completed A06 job."""
    spec_id = _uuid(payload, "spec_id")
    result_id = _uuid(payload, "result_id")
    if payload.get("outcome") != BranchOutcome.PASS:
        raise BuildDispatchError("dedupe event must carry a PASS verdict")

    parent_query = select(t.Job).where(t.Job.id == parent_job_id)
    if lock:
        parent_query = parent_query.with_for_update(key_share=True)
    parent = await session.scalar(parent_query.execution_options(populate_existing=True))
    if (
        parent is None
        or parent.workflow_id != workflow_id
        or parent.job_type != "DedupeJob"
        or parent.owner_agent_id != "A06"
        or parent.status != JobStatus.SUCCEEDED
        or parent.allowed_mode != AutonomyMode.SIMULATION
        or parent.object_type != "product_specs"
        or parent.object_id != spec_id
        or parent.input.get("spec_id", parent.input.get("successor_spec_id")) != str(spec_id)
        or parent.input.get("successor_spec_id", str(spec_id)) != str(spec_id)
    ):
        raise BuildDispatchError("dedupe event requires its successful simulation A06 job")

    unsatisfied = await session.scalar(
        select(t.JobDependency.id)
        .join(t.Job, t.Job.id == t.JobDependency.depends_on_job_id)
        .where(
            t.JobDependency.job_id == parent_job_id,
            or_(t.JobDependency.satisfied_at.is_(None), t.Job.status != JobStatus.SUCCEEDED),
        )
        .limit(1)
    )
    if unsatisfied is not None:
        raise BuildDispatchError("dedupe event has an unsatisfied prerequisite")

    verdict = await session.get(t.DedupeResult, result_id, populate_existing=True)
    if (
        verdict is None
        or verdict.job_id != parent_job_id
        or verdict.workflow_id != workflow_id
        or verdict.spec_id != spec_id
        or verdict.outcome != BranchOutcome.PASS
        or not strict_json_equal(verdict.rule_version, payload.get("rule_version"))
    ):
        raise BuildDispatchError("dedupe event has no matching persisted PASS")
    collision = await session.scalar(
        select(t.DedupeCollision.id).where(t.DedupeCollision.dedupe_result_id == result_id).limit(1)
    )
    if collision is not None:
        raise BuildDispatchError("persisted PASS conflicts with a dedupe collision")
    compared = await session.scalar(
        select(func.count())
        .select_from(t.DedupeComparison)
        .where(t.DedupeComparison.dedupe_result_id == result_id)
    )
    if compared and not verdict.differentiation_evidence:
        raise BuildDispatchError("persisted PASS lacks differentiation evidence")

    spec_identity = (
        await session.execute(
            select(t.ProductSpec.product_id, t.ProductSpec.version).where(
                t.ProductSpec.id == spec_id, t.ProductSpec.workflow_id == workflow_id
            )
        )
    ).one_or_none()
    if spec_identity is None:
        raise BuildDispatchError("dedupe spec does not belong to the workflow")
    product_id, version = spec_identity
    if lock:
        # Serialize different A06 deliveries for the same product and coordinate
        # with the product FK lock taken by inserts of new specification versions.
        await session.scalar(
            select(t.Product.id).where(t.Product.id == product_id).with_for_update()
        )
    latest = await session.scalar(
        select(t.ProductSpec.version)
        .where(t.ProductSpec.product_id == product_id)
        .order_by(t.ProductSpec.version.desc())
        .limit(1)
    )
    if latest != version:
        raise BuildDispatchError("dedupe event targets a stale product spec")

    spec = await load_build_spec(
        session, spec_id=spec_id, product_id=product_id, workflow_id=workflow_id, version=version
    )
    if (
        verdict.concept_fingerprint != spec.concept_fingerprint
        or verdict.normalized_title != normalize_title(spec.title)
    ):
        raise BuildDispatchError("dedupe PASS disagrees with the saved build spec")
    event_fields = {
        **build_input(spec, parent_job_id=parent_job_id, result_id=result_id),
        "allowed_mode": AutonomyMode.SIMULATION.value,
        "collisions": 0,
        "collision_reasons": [],
        "compared_specs": compared,
    }
    for key, expected in event_fields.items():
        if key in payload and not strict_json_equal(payload[key], expected):
            raise BuildDispatchError(f"dedupe event conflicts with its persisted {key}")
    return spec, result_id


async def load_dispatched_build_spec(session: AsyncSession, job: t.Job) -> ProductSpec:
    """Validate the job's durable event, predecessor, and spec before build execution."""
    if (
        job.job_type != "ProductBuildJob"
        or job.owner_agent_id != "A07"
        or job.allowed_mode != AutonomyMode.SIMULATION
        or job.object_type != "products"
        or job.success_contract != {"output_model": "BuildResult"}
        or type(job.input.get("spec_version")) is not int
    ):
        raise BuildDispatchError("build execution requires a pinned simulation A07 job")

    parent_job_id = _uuid(job.input, "parent_job_id")
    event_key = dedupe_pass_key(job.workflow_id, parent_job_id)
    event = await session.scalar(select(t.Event).where(t.Event.dedupe_key == event_key))
    if event is None:
        raise BuildDispatchError("build job has no persisted dedupe event")
    require_matching_event(
        event, workflow_id=job.workflow_id, parent_job_id=parent_job_id, key=event_key
    )
    spec, result_id = await verify_dedupe_pass(
        session, workflow_id=job.workflow_id, parent_job_id=parent_job_id, payload=event.payload
    )
    expected = build_input(spec, parent_job_id=parent_job_id, result_id=result_id)
    if job.object_id != spec.product_id or not strict_json_equal(job.input, expected):
        raise BuildDispatchError("build job pin disagrees with the persisted dedupe proof")
    dependencies = (
        await session.scalars(select(t.JobDependency).where(t.JobDependency.job_id == job.id))
    ).all()
    if (
        len(dependencies) != 1
        or dependencies[0].depends_on_job_id != parent_job_id
        or dependencies[0].satisfied_at is None
    ):
        raise BuildDispatchError("build job lacks its satisfied A06 dependency")
    return spec
