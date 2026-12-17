"""Single-use A05 grants. Only an authenticated owner service can supply the reader."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from money_machine.domain.models._base import PositiveInt, Sha256Hex, UtcDatetime


def digest(payload: Mapping[str, object]) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


class InferenceGrant(BaseModel):
    """One authorized completion. Rates are trusted upper bounds in millionths of USD.

    The issuer must attest the full model context ceiling and conservative billing
    rates (including any surcharges). Never estimate prompt tokens from user text.
    """

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)
    grant_id: UUID
    job_id: UUID
    workflow_id: UUID
    shop_id: UUID
    project: str = Field(pattern=r"^proj_[a-zA-Z0-9_-]{1,100}$")
    model: str = Field(pattern=r"^[a-zA-Z0-9._-]{1,100}$")
    mode: Literal["simulation", "live"]
    input_sha256: Sha256Hex
    prompt_sha256: Sha256Hex
    valid_from: UtcDatetime
    expires_at: UtcDatetime
    budget_microusd: PositiveInt = Field(le=99_999_999_999_999)
    context_tokens: PositiveInt
    max_completion_tokens: PositiveInt
    input_microusd_per_token: PositiveInt
    output_microusd_per_token: PositiveInt

    @property
    def reservation(self) -> int:
        return (
            self.context_tokens * self.input_microusd_per_token
            + self.max_completion_tokens * self.output_microusd_per_token
        )

    @model_validator(mode="after")
    def check_bounds(self) -> Self:
        if (
            self.valid_from >= self.expires_at
            or self.max_completion_tokens > self.context_tokens
            or self.budget_microusd < self.reservation
        ):
            raise ValueError("invalid inference authority or budget")
        return self


# The caller must verify provenance and revocation on EVERY read. No job or
# environment field is ever interpreted as owner authorization.
ReadGrant = Callable[[UUID], InferenceGrant | None]


def current_grant(read: ReadGrant, job_id: UUID) -> InferenceGrant:
    value = read(job_id)
    if value is None:
        raise PermissionError("no inference grant")
    grant = InferenceGrant.model_validate(value.model_dump())
    if grant.job_id != job_id or not grant.valid_from <= datetime.now(UTC) < grant.expires_at:
        raise PermissionError("invalid inference grant")
    return grant
