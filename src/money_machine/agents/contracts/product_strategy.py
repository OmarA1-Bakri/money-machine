"""A05 Product Strategy agent contract — Low-Ticket scoring and ProductSpec generation."""

from typing import Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from money_machine.domain.enums import AgentRunStatus
from money_machine.domain.models._base import (
    ContractModel,
    NonEmptyStr,
    NonNegativeInt,
    PositiveInt,
    UtcDatetime,
)
from money_machine.domain.models.common import ArtifactReference, ContractError, EvidenceReference
from money_machine.domain.models.product_spec import Hub, ProductSpec
from money_machine.domain.models.research import CandidateProfile


class DraftHub(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")
    name: NonEmptyStr = Field(max_length=64)
    description: NonEmptyStr = Field(max_length=500)
    page_count: PositiveInt


class ProductDraft(BaseModel):
    """Only creative fields are model-controlled. No score, price, or lineage."""

    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")
    title: NonEmptyStr = Field(max_length=500)
    buyer_problem: NonEmptyStr = Field(max_length=1000)
    flagship_feature: NonEmptyStr = Field(max_length=500)
    hubs: list[DraftHub] = Field(min_length=6, max_length=6)

    @model_validator(mode="after")
    def validate_plan(self) -> Self:
        if len({hub.name.casefold() for hub in self.hubs}) != len(self.hubs):
            raise ValueError("duplicate hub")
        if not 45 <= sum(hub.page_count for hub in self.hubs) <= 55:
            raise ValueError("invalid product length")
        return self

    def apply(self, spec: ProductSpec) -> ProductSpec:
        return ProductSpec.model_validate(
            {
                **spec.model_dump(),
                **self.model_dump(),
                "hubs": tuple(Hub(**hub.model_dump()) for hub in self.hubs),
            }
        )


class ProductStrategyInput(ContractModel):
    """Input for A05 Product Strategy agent."""

    job_id: UUID
    workflow_id: UUID
    research_run_id: UUID
    candidates: tuple[CandidateProfile, ...] = Field(min_length=1, max_length=5)
    scoring_threshold: PositiveInt = 30
    maximum_score: PositiveInt = 40


class ScoringReasoning(ContractModel):
    """Concise reasoning for one scoring dimension."""

    dimension: Literal[
        "impulse_priced",
        "tangible",
        "honest_promise",
        "trendy_but_tricky",
    ]
    score: NonNegativeInt
    reasoning: NonEmptyStr = Field(max_length=500)
    evidence_refs: tuple[NonEmptyStr, ...] = Field(min_length=1)


class ScoredCandidate(ContractModel):
    """One candidate with complete scoring breakdown."""

    candidate: CandidateProfile
    scoring: tuple[ScoringReasoning, ...] = Field(min_length=4, max_length=4)
    total_score: NonNegativeInt
    passed_threshold: bool
    rank: PositiveInt
    selection: Literal["PRIMARY", "BACKUP", "REJECTED"]


class ProductStrategyResult(ContractModel):
    """Output from A05 Product Strategy agent."""

    agent_run_id: UUID
    agent_id: Literal["A05"]
    agent_definition_version: PositiveInt
    prompt_reference: NonEmptyStr
    prompt_sha256: NonEmptyStr
    status: AgentRunStatus

    job_id: UUID
    workflow_id: UUID
    research_run_id: UUID
    scored_candidates: tuple[ScoredCandidate, ...] = Field(min_length=1, max_length=5)
    primary_candidate: ScoredCandidate
    backup_candidate: ScoredCandidate | None = None
    product_spec: ProductSpec | None = None

    qualification_outcome: Literal["QUALIFIED", "REJECTED"]
    artifacts: tuple[ArtifactReference, ...] = ()
    evidence: tuple[EvidenceReference, ...] = Field(min_length=1)
    error: ContractError | None = None
    completed_at: UtcDatetime
