"""Canonical proof and pins for the A08 variant publication handoff.

An A08 ``VariantBuildJob`` finishes with a typed variant ``BuildResult``. Only the
released, settled job may hand that result to one product-bound simulation
``VariantPublishJob``. This module holds the exact payload, input and identity
documents; the proof itself is read from the owning run and evidence by
``verify_variant_build_completion``.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Literal
from uuid import UUID

from pydantic import ValidationError

from money_machine.application.build_dispatch import strict_json_equal
from money_machine.domain.events import EventName
from money_machine.domain.models._base import ContractModel, PositiveInt

if TYPE_CHECKING:
    from money_machine.domain.models.product_spec import ProductSpec


class VariantSuccessorError(ValueError):
    """A VARIANTS_COMPLETED delivery lacks the exact proof for one publication successor."""


class VariantPublishPin(ContractModel):
    """The exact pins one simulation ``VariantPublishJob`` may carry."""

    mode: Literal["simulation"]
    agent_run_id: UUID
    build_result_id: UUID
    artifact_id: UUID
    parent_job_id: UUID
    spec_id: UUID
    spec_version: PositiveInt


def completion_payload(
    *, agent_run_id: UUID, build_result_id: UUID, artifact_id: UUID
) -> dict[str, object]:
    """The exact four-key VARIANTS_COMPLETED payload for one released A08 run."""
    return {
        "mode": "simulation",
        "agent_run_id": str(agent_run_id),
        "build_result_id": str(build_result_id),
        "artifact_id": str(artifact_id),
    }


def variant_publish_input(
    *, spec: ProductSpec, parent_job_id: UUID, payload: dict[str, object]
) -> dict[str, object]:
    """Pin the predecessor, run, build, manifest, spec and version on the successor."""
    return {
        **payload,
        "parent_job_id": str(parent_job_id),
        "spec_id": str(spec.spec_id),
        "spec_version": spec.version,
    }


def validate_publish_input(data: dict[str, object]) -> VariantPublishPin:
    """Require the exact canonical pin document, including JSON types and no aliases."""
    try:
        pin = VariantPublishPin.model_validate_json(json.dumps(data))
    except (TypeError, ValidationError):
        raise VariantSuccessorError("variant publication requires its canonical pins") from None
    expected = pin.model_dump(mode="json", exclude={"schema_version"})
    if not strict_json_equal(data, expected):
        raise VariantSuccessorError("variant publication requires its canonical pins")
    return pin


def variants_completed_key(*, job_id: UUID, workflow_id: UUID) -> str:
    """One A08 job completes its variants once inside its workflow."""
    return f"{EventName.VARIANTS_COMPLETED}:{job_id}:{workflow_id}:{job_id}"


def variant_publish_key(*, workflow_id: UUID, parent_job_id: UUID) -> str:
    """One deterministic publication successor for one A08 parent job."""
    return f"VariantPublishJob:{workflow_id}:{parent_job_id}"
