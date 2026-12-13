"""Persist and load the complete domain contract for an exact product version."""

import json
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from money_machine.domain.models.product_spec import ProductSpec
from money_machine.persistence import tables as t

MONEY_QUANTUM = Decimal("0.01")
# Numeric(14, 2) holds twelve integer digits; 10^12 is the first value it cannot hold.
MONEY_LIMIT = Decimal("1000000000000")


class BuildSpecError(ValueError):
    """The requested product version has no usable build spec."""


def _validate_money(field: str, value: Decimal) -> None:
    """Refuse a price that PostgreSQL Numeric(14, 2) would round or reject."""
    # A model_copy can bypass ProductSpec validation and smuggle a non-Decimal value.
    if not isinstance(value, Decimal):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise BuildSpecError(f"{field} must be a finite decimal")
    if not value.is_finite():
        raise BuildSpecError(f"{field} must be a finite decimal")
    if value <= 0:
        raise BuildSpecError(f"{field} must be positive")
    if value >= MONEY_LIMIT:
        raise BuildSpecError(f"{field} exceeds the Numeric(14,2) range")
    try:
        exact = value.quantize(MONEY_QUANTUM)
    except InvalidOperation:
        raise BuildSpecError(f"{field} is not exactly representable as Numeric(14,2)") from None
    if exact != value:
        raise BuildSpecError(f"{field} is not exactly representable as Numeric(14,2)")


def validate_build_spec_prices(spec: ProductSpec) -> None:
    """Require both money fields to roundtrip through the storage column exactly."""
    _validate_money("real_price", spec.real_price)
    _validate_money("anchor_price", spec.anchor_price)


def _projection(spec: ProductSpec) -> dict[str, Any]:
    return {
        "id": spec.spec_id,
        "product_id": spec.product_id,
        "workflow_id": spec.workflow_id,
        "version": spec.version,
        "producing_job_id": spec.producing_job_id,
        "producing_agent_run_id": spec.producing_agent_run_id,
        "research_run_id": spec.research_run_id,
        "teardown_report_id": spec.teardown_report_id,
        "lineage_kind": spec.lineage_kind,
        "parent_spec_id": spec.parent_spec_id,
        "parent_product_id": spec.parent_product_id,
        "parent_decision_id": spec.parent_decision_id,
        "parent_workflow_id": spec.parent_workflow_id,
        "identity": spec.identity,
        "base_category": spec.base_category,
        "buyer_problem": spec.buyer_problem,
        "title": spec.title,
        "tier": spec.tier,
        "real_price": spec.real_price,
        "anchor_price": spec.anchor_price,
        "currency": spec.currency,
        "hubs": [hub.model_dump(mode="json") for hub in spec.hubs],
        "colour_variants": list(spec.colour_variants),
        "features": [spec.flagship_feature],
        "experiment_plan": spec.experiment_hypothesis,
        "concept_fingerprint": spec.concept_fingerprint,
        "rule_version": spec.rule_version,
        "created_at": spec.created_at,
    }


def product_spec_record(spec: ProductSpec) -> t.ProductSpec:
    """Build one version row with its searchable projection and lossless payload."""
    validate_build_spec_prices(spec)
    return t.ProductSpec(**_projection(spec), build_spec=spec.model_dump(mode="json"))


async def load_build_spec(
    session: AsyncSession,
    *,
    spec_id: UUID,
    product_id: UUID,
    workflow_id: UUID,
    version: int,
) -> ProductSpec:
    """Read an exact version from the database and verify its complete payload."""
    result = await session.execute(
        select(t.ProductSpec.__table__).where(
            t.ProductSpec.id == spec_id,
            t.ProductSpec.product_id == product_id,
            t.ProductSpec.workflow_id == workflow_id,
            t.ProductSpec.version == version,
        )
    )
    row = result.mappings().one_or_none()
    if row is None:
        raise BuildSpecError("product spec version was not found for this identity")
    payload = row["build_spec"]
    if payload is None:
        raise BuildSpecError("product spec version has no build spec")
    encoded = json.dumps(payload, sort_keys=True)
    try:
        spec = ProductSpec.model_validate_json(encoded)
    except ValidationError:
        raise BuildSpecError("stored build spec is malformed") from None
    validate_build_spec_prices(spec)
    # Validate presence of every serialized field, including defaults on nested models.
    if encoded != json.dumps(spec.model_dump(mode="json"), sort_keys=True):
        raise BuildSpecError("stored build spec differs from the complete serialized contract")
    for column, expected in _projection(spec).items():
        stored = row[column]
        if isinstance(expected, list):
            expected = json.dumps(expected, sort_keys=True)
            stored = json.dumps(stored, sort_keys=True)
        if stored != expected:
            raise BuildSpecError("stored build spec disagrees with its product spec projection")
    return spec
