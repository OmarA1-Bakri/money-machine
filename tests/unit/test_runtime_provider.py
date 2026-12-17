"""Only a separately authorized one-shot provider can produce model-backed A05 work."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from pydantic import ValidationError

from money_machine.agents.contracts.product_strategy import ProductDraft
from money_machine.application.inference_authorization import InferenceGrant


def test_reserve_full_context_and_capped_completion() -> None:
    grant = InferenceGrant(
        grant_id=uuid4(),
        job_id=uuid4(),
        workflow_id=uuid4(),
        shop_id=uuid4(),
        project="proj_synthetic",
        model="synthetic-model",
        mode="simulation",
        input_sha256="a" * 64,
        prompt_sha256="b" * 64,
        valid_from=datetime.now(UTC),
        expires_at=datetime.now(UTC) + timedelta(minutes=2),
        budget_microusd=21000,
        context_tokens=10000,
        max_completion_tokens=200,
        input_microusd_per_token=2,
        output_microusd_per_token=5,
    )
    assert grant.reservation == 21000
    for key, value in (
        ("budget_microusd", 20999),
        ("input_microusd_per_token", 0),
        ("output_microusd_per_token", -1),
        ("max_completion_tokens", True),
        ("expires_at", grant.valid_from),
    ):
        with pytest.raises(ValidationError):
            InferenceGrant.model_validate({**grant.model_dump(), key: value})


def test_product_model_cannot_supply_score_or_invalid_hubs() -> None:
    draft = dict(
        title="Planner",
        buyer_problem="Scheduling",
        flagship_feature="Daily view",
        hubs=[dict(name=f"Section {i}", description="Plan", page_count=8) for i in range(6)],
    )
    assert ProductDraft.model_validate(draft).title == "Planner"
    for override in (
        {"total_score": 40},
        {"title": "  "},
        {"hubs": draft["hubs"][:5]},
        {"hubs": draft["hubs"][:1] * 6},
        {"identity": "replacement"},
    ):
        with pytest.raises(ValidationError):
            ProductDraft.model_validate({**draft, **override})
