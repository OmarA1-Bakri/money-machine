"""Bind a provider transaction instant to one machine-published version interval.

The provider records a listing-wide publication time and a transaction time, not the
listing version that was live or the actor that published it. This resolver is the
missing join. It is pure: it reads no database, calls no provider, and trusts no
caller-supplied "verified" flag. The caller projects persisted rows into the evidence
records below, and the resolver derives the answer from their typed values.

A match is only possible for a LIVE, machine-published interval whose immutable
listing version, build, package hash, successful publication job, passing QA and
preflight, confirmed publication effect, and matching post-publication readback all
agree. ``active_from`` is the timestamp of the active provider observation bound to
that specific opening. The result establishes publication identity. Simulation is
refused as ``SIMULATION_ONLY`` and is never promoted. Prepared,
draft, and manual publication are refused. Intervals are half-open, a purchase exactly
at either edge is a refused boundary, overlapping intervals are ambiguous, and a
purchase at or after a recorded pause is refused. A later opening permanently
supersedes the earlier interval. A new observation cannot reuse a publication.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from enum import StrEnum
from typing import Final, Literal, Self
from uuid import UUID

from pydantic import model_validator

from money_machine.domain.enums import (
    AutonomyMode,
    BranchOutcome,
    JobStatus,
    SideEffectClass,
)
from money_machine.domain.models._base import (
    AgentId,
    ContractModel,
    NonEmptyStr,
    PositiveInt,
    Sha256Hex,
    UtcDatetime,
)
from money_machine.domain.models.common import EffectReference

PUBLICATION_PROVIDER: Final = "etsy"
PUBLICATION_OPERATION: Final = "etsy.publish_listing"
PUBLICATION_JOB_TYPE: Final = "PublishListingJob"
PUBLICATION_IDEMPOTENCY_PREFIX: Final = "ETSY_PUBLISH"
POST_PUBLISH_VERIFICATION_JOB_TYPE: Final = "PostPublishVerificationJob"
POST_PUBLISH_VERIFICATION_IDEMPOTENCY_PREFIX: Final = "ETSY_POST_PUBLISH_CHECKOUT"


class PublicationActorKind(StrEnum):
    """Who performed the publication: a machine workflow or a human."""

    MACHINE = "MACHINE"
    MANUAL = "MANUAL"


class PublicationRefusalCode(StrEnum):
    """Why no single eligible automated publication interval could be named."""

    NO_INTERVAL = "NO_INTERVAL"
    OUTSIDE_INTERVAL = "OUTSIDE_INTERVAL"
    BOUNDARY_INSTANT = "BOUNDARY_INSTANT"
    AMBIGUOUS_INTERVAL = "AMBIGUOUS_INTERVAL"
    WRONG_SHOP_OR_LISTING = "WRONG_SHOP_OR_LISTING"
    PAUSED_INTERVAL = "PAUSED_INTERVAL"
    SIMULATION_ONLY = "SIMULATION_ONLY"
    DRAFT_ONLY = "DRAFT_ONLY"
    MANUAL_ACTOR = "MANUAL_ACTOR"
    ACTOR_MISMATCH = "ACTOR_MISMATCH"
    PREPARED_ONLY = "PREPARED_ONLY"
    MISSING_JOB = "MISSING_JOB"
    JOB_NOT_SUCCEEDED = "JOB_NOT_SUCCEEDED"
    JOB_IDENTITY_MISMATCH = "JOB_IDENTITY_MISMATCH"
    MISSING_QA = "MISSING_QA"
    QA_NOT_PASSED = "QA_NOT_PASSED"
    QA_IDENTITY_MISMATCH = "QA_IDENTITY_MISMATCH"
    BUILD_MISMATCH = "BUILD_MISMATCH"
    MISSING_PREFLIGHT = "MISSING_PREFLIGHT"
    PREFLIGHT_NOT_PASSED = "PREFLIGHT_NOT_PASSED"
    VERSION_MISMATCH = "VERSION_MISMATCH"
    PACKAGE_MISMATCH = "PACKAGE_MISMATCH"
    MISSING_EFFECT = "MISSING_EFFECT"
    EFFECT_ABSENT = "EFFECT_ABSENT"
    EFFECT_UNCERTAIN = "EFFECT_UNCERTAIN"
    EFFECT_OPERATION_MISMATCH = "EFFECT_OPERATION_MISMATCH"
    EFFECT_BINDING_MISMATCH = "EFFECT_BINDING_MISMATCH"
    MISSING_READBACK = "MISSING_READBACK"
    READBACK_MISMATCH = "READBACK_MISMATCH"
    MODE_MISMATCH = "MODE_MISMATCH"
    EVIDENCE_TIME_MISMATCH = "EVIDENCE_TIME_MISMATCH"


class PublicationActor(ContractModel):
    """The actor behind a publication interval."""

    kind: PublicationActorKind
    agent_id: AgentId | None = None

    @model_validator(mode="after")
    def validate_agent_binding(self) -> Self:
        if self.kind == PublicationActorKind.MACHINE and self.agent_id is None:
            raise ValueError("a machine actor must identify its agent")
        if self.kind == PublicationActorKind.MANUAL and self.agent_id is not None:
            raise ValueError("a manual actor cannot claim a machine agent")
        return self


class ListingVersionIdentity(ContractModel):
    """The immutable build/version/package identity of one published listing version."""

    listing_id: UUID
    listing_version_id: UUID
    listing_version: PositiveInt
    product_id: UUID
    spec_id: UUID
    qa_result_id: UUID
    build_id: UUID
    build_version: PositiveInt
    package_sha256: Sha256Hex


class PublicationJobEvidence(ContractModel):
    """The successful durable job that performed the publication."""

    job_id: UUID
    job_type: NonEmptyStr
    owner_agent_id: AgentId
    status: JobStatus
    side_effect_class: SideEffectClass
    idempotency_key: NonEmptyStr
    mode: AutonomyMode
    completed_at: UtcDatetime


class PublicationQaEvidence(ContractModel):
    """The product QA verdict for the build behind the published version."""

    qa_result_id: UUID
    build_id: UUID
    outcome: BranchOutcome
    completed_at: UtcDatetime


class PublicationPreflightEvidence(ContractModel):
    """The passing launch-readiness verdict pinned to this version and package."""

    preflight_result_id: UUID
    listing_version_id: UUID
    package_sha256: Sha256Hex
    outcome: BranchOutcome
    completed_at: UtcDatetime


class PublicationEffectEvidence(ContractModel):
    """The reconciled external publication effect and the job that owns it."""

    job_id: UUID
    mode: AutonomyMode
    reference: EffectReference


class PublicationReadbackEvidence(ContractModel):
    """A read-only provider observation bound to one activation of the listing version."""

    readback_id: UUID
    job_id: UUID
    job_type: NonEmptyStr
    job_status: JobStatus
    side_effect_class: SideEffectClass
    effect_idempotency_key: NonEmptyStr
    provider_listing_id: NonEmptyStr
    listing_version_id: UUID
    package_sha256: Sha256Hex
    observed_at: UtcDatetime
    mode: AutonomyMode
    # Older projections can still be parsed and will be refused without these fields.
    interval_id: UUID | None = None
    verification_idempotency_key: NonEmptyStr | None = None
    provider_shop_id: NonEmptyStr | None = None
    provider_listing_state: NonEmptyStr | None = None


class PublicationInterval(ContractModel):
    """One claimed period during which one immutable listing version was live."""

    interval_id: UUID
    shop_id: UUID
    provider_shop_id: NonEmptyStr
    provider_listing_id: NonEmptyStr
    version: ListingVersionIdentity
    actor: PublicationActor
    mode: AutonomyMode
    active_from: UtcDatetime
    active_until: UtcDatetime | None = None
    paused_at: UtcDatetime | None = None
    job: PublicationJobEvidence | None = None
    qa: PublicationQaEvidence | None = None
    preflight: PublicationPreflightEvidence | None = None
    effect: PublicationEffectEvidence | None = None
    readback: PublicationReadbackEvidence | None = None

    @model_validator(mode="after")
    def validate_window(self) -> Self:
        if self.active_until is not None and self.active_until <= self.active_from:
            raise ValueError("active_until must be after active_from")
        if self.paused_at is not None:
            if self.active_until is None:
                raise ValueError("a paused interval must be closed")
            if self.paused_at < self.active_from or self.paused_at > self.active_until:
                raise ValueError("paused_at must fall within the active interval")
        return self


class PublicationQuery(ContractModel):
    """The provider transaction instant to attribute to a shop/listing."""

    shop_id: UUID
    provider_shop_id: NonEmptyStr
    listing_id: UUID
    provider_listing_id: NonEmptyStr
    transaction_created_at: UtcDatetime


class AttributedPublication(ContractModel):
    """The one verified automated publication interval that covered the purchase."""

    outcome: Literal["ATTRIBUTED"] = "ATTRIBUTED"
    interval_id: UUID
    shop_id: UUID
    provider_shop_id: NonEmptyStr
    provider_listing_id: NonEmptyStr
    version: ListingVersionIdentity
    publication_job_id: UUID
    publication_actor_agent_id: AgentId
    readback_job_id: UUID
    qa_result_id: UUID
    preflight_result_id: UUID
    effect_idempotency_key: NonEmptyStr
    readback_id: UUID
    mode: AutonomyMode
    active_from: UtcDatetime
    active_until: UtcDatetime | None
    transaction_created_at: UtcDatetime

    @model_validator(mode="after")
    def validate_attributed_match(self) -> Self:
        if self.mode != AutonomyMode.LIVE:
            raise ValueError("an attributed publication must be live")
        if self.transaction_created_at <= self.active_from:
            raise ValueError("transaction_created_at must be after active_from")
        if self.active_until is not None:
            if self.active_until <= self.active_from:
                raise ValueError("active_until must be after active_from")
            if self.transaction_created_at >= self.active_until:
                raise ValueError("transaction_created_at must be before active_until")
        return self


class PublicationRefusal(ContractModel):
    """No single eligible automated publication interval could be named."""

    outcome: Literal["REFUSED"] = "REFUSED"
    code: PublicationRefusalCode
    interval_id: UUID | None = None


PublicationAttribution = AttributedPublication | PublicationRefusal


def resolve_publication_attribution(
    *,
    query: PublicationQuery,
    intervals: Sequence[PublicationInterval],
) -> PublicationAttribution:
    """Return the one eligible machine publication interval or a refusal.

    This is an identity join only. It does not decide whether a transaction was paid,
    whether an adjustment was valid, or how much revenue is recognized.
    """
    transaction_at = query.transaction_created_at
    matching = [interval for interval in intervals if _same_provider_identity(query, interval)]
    if not matching:
        same_listing = [
            interval
            for interval in intervals
            if interval.provider_listing_id == query.provider_listing_id
        ]
        if any(_covers(interval, transaction_at) for interval in same_listing):
            return _refuse(PublicationRefusalCode.WRONG_SHOP_OR_LISTING)
        if same_listing:
            return _refuse(PublicationRefusalCode.OUTSIDE_INTERVAL)
        return _refuse(PublicationRefusalCode.NO_INTERVAL)

    if any(_on_boundary(interval, transaction_at) for interval in matching):
        return _refuse(PublicationRefusalCode.BOUNDARY_INSTANT)
    covering = [interval for interval in matching if _covers(interval, transaction_at)]
    if len(covering) > 1:
        return _refuse(PublicationRefusalCode.AMBIGUOUS_INTERVAL)
    if not covering:
        return _refuse(PublicationRefusalCode.OUTSIDE_INTERVAL)
    return _evaluate(query, covering[0], matching)


def _same_provider_identity(
    query: PublicationQuery,
    interval: PublicationInterval,
) -> bool:
    return (
        interval.shop_id == query.shop_id
        and interval.provider_shop_id == query.provider_shop_id
        and interval.provider_listing_id == query.provider_listing_id
    )


def _covers(interval: PublicationInterval, instant: datetime) -> bool:
    if instant <= interval.active_from:
        return False
    return interval.active_until is None or instant < interval.active_until


def _on_boundary(interval: PublicationInterval, instant: datetime) -> bool:
    return instant == interval.active_from or (
        interval.active_until is not None and instant == interval.active_until
    )


def _evaluate(
    query: PublicationQuery,
    interval: PublicationInterval,
    history: Sequence[PublicationInterval],
) -> PublicationAttribution:
    if interval.mode == AutonomyMode.SIMULATION:
        return _refuse(PublicationRefusalCode.SIMULATION_ONLY, interval)
    if interval.mode == AutonomyMode.DRAFT:
        return _refuse(PublicationRefusalCode.DRAFT_ONLY, interval)
    if interval.version.listing_id != query.listing_id:
        return _refuse(PublicationRefusalCode.WRONG_SHOP_OR_LISTING, interval)
    if interval.actor.kind == PublicationActorKind.MANUAL:
        return _refuse(PublicationRefusalCode.MANUAL_ACTOR, interval)
    actor_agent_id = interval.actor.agent_id
    if actor_agent_id is None:
        return _refuse(PublicationRefusalCode.ACTOR_MISMATCH, interval)
    if interval.paused_at is not None and interval.paused_at <= query.transaction_created_at:
        return _refuse(PublicationRefusalCode.PAUSED_INTERVAL, interval)

    job = interval.job
    effect = interval.effect
    if job is None and effect is None:
        return _refuse(PublicationRefusalCode.PREPARED_ONLY, interval)
    if job is None:
        return _refuse(PublicationRefusalCode.MISSING_JOB, interval)
    if job.status != JobStatus.SUCCEEDED:
        return _refuse(PublicationRefusalCode.JOB_NOT_SUCCEEDED, interval)
    if job.job_type != PUBLICATION_JOB_TYPE:
        return _refuse(PublicationRefusalCode.JOB_IDENTITY_MISMATCH, interval)
    if job.side_effect_class != SideEffectClass.EXTERNAL_WRITE:
        return _refuse(PublicationRefusalCode.JOB_IDENTITY_MISMATCH, interval)
    expected_effect_key = _expected_effect_key(interval.version)
    if job.idempotency_key != expected_effect_key:
        return _refuse(PublicationRefusalCode.JOB_IDENTITY_MISMATCH, interval)
    if job.owner_agent_id != actor_agent_id:
        return _refuse(PublicationRefusalCode.ACTOR_MISMATCH, interval)
    if job.mode != interval.mode:
        return _refuse(PublicationRefusalCode.MODE_MISMATCH, interval)

    qa = interval.qa
    if qa is None:
        return _refuse(PublicationRefusalCode.MISSING_QA, interval)
    if qa.qa_result_id != interval.version.qa_result_id:
        return _refuse(PublicationRefusalCode.QA_IDENTITY_MISMATCH, interval)
    if qa.outcome != BranchOutcome.PASS:
        return _refuse(PublicationRefusalCode.QA_NOT_PASSED, interval)
    if qa.build_id != interval.version.build_id:
        return _refuse(PublicationRefusalCode.BUILD_MISMATCH, interval)

    preflight = interval.preflight
    if preflight is None:
        return _refuse(PublicationRefusalCode.MISSING_PREFLIGHT, interval)
    if preflight.outcome != BranchOutcome.PASS:
        return _refuse(PublicationRefusalCode.PREFLIGHT_NOT_PASSED, interval)
    if preflight.listing_version_id != interval.version.listing_version_id:
        return _refuse(PublicationRefusalCode.VERSION_MISMATCH, interval)
    if preflight.package_sha256 != interval.version.package_sha256:
        return _refuse(PublicationRefusalCode.PACKAGE_MISMATCH, interval)

    if effect is None:
        return _refuse(PublicationRefusalCode.MISSING_EFFECT, interval)
    if effect.mode != interval.mode:
        return _refuse(PublicationRefusalCode.MODE_MISMATCH, interval)
    reference = effect.reference
    if reference.effect_state == "ABSENT":
        return _refuse(PublicationRefusalCode.EFFECT_ABSENT, interval)
    if reference.effect_state == "UNKNOWN":
        return _refuse(PublicationRefusalCode.EFFECT_UNCERTAIN, interval)
    if reference.effect_state != "CONFIRMED":
        return _refuse(PublicationRefusalCode.EFFECT_UNCERTAIN, interval)
    if reference.provider != PUBLICATION_PROVIDER:
        return _refuse(PublicationRefusalCode.EFFECT_OPERATION_MISMATCH, interval)
    if reference.operation != PUBLICATION_OPERATION:
        return _refuse(PublicationRefusalCode.EFFECT_OPERATION_MISMATCH, interval)
    if effect.job_id != job.job_id:
        return _refuse(PublicationRefusalCode.EFFECT_BINDING_MISMATCH, interval)
    if reference.idempotency_key != expected_effect_key:
        return _refuse(PublicationRefusalCode.EFFECT_BINDING_MISMATCH, interval)
    provider_object_id = reference.provider_object_id
    if provider_object_id is None:
        return _refuse(PublicationRefusalCode.EFFECT_BINDING_MISMATCH, interval)
    if provider_object_id != query.provider_listing_id:
        return _refuse(PublicationRefusalCode.EFFECT_BINDING_MISMATCH, interval)

    readback = interval.readback
    if readback is None:
        return _refuse(PublicationRefusalCode.MISSING_READBACK, interval)
    if readback.mode != interval.mode:
        return _refuse(PublicationRefusalCode.MODE_MISMATCH, interval)
    if readback.job_status != JobStatus.SUCCEEDED:
        return _refuse(PublicationRefusalCode.READBACK_MISMATCH, interval)
    if readback.job_type != POST_PUBLISH_VERIFICATION_JOB_TYPE:
        return _refuse(PublicationRefusalCode.READBACK_MISMATCH, interval)
    verification_key = (
        f"{POST_PUBLISH_VERIFICATION_IDEMPOTENCY_PREFIX}:{interval.version.listing_version_id}"
    )
    if readback.verification_idempotency_key != verification_key:
        return _refuse(PublicationRefusalCode.READBACK_MISMATCH, interval)
    if readback.side_effect_class != SideEffectClass.EXTERNAL_READ:
        return _refuse(PublicationRefusalCode.READBACK_MISMATCH, interval)
    if readback.job_id == job.job_id:
        return _refuse(PublicationRefusalCode.READBACK_MISMATCH, interval)
    if readback.effect_idempotency_key != reference.idempotency_key:
        return _refuse(PublicationRefusalCode.READBACK_MISMATCH, interval)
    if (
        readback.interval_id != interval.interval_id
        or readback.provider_shop_id != query.provider_shop_id
        or readback.provider_listing_id != query.provider_listing_id
        or readback.provider_listing_state != "active"
    ):
        return _refuse(PublicationRefusalCode.READBACK_MISMATCH, interval)
    if readback.listing_version_id != interval.version.listing_version_id:
        return _refuse(PublicationRefusalCode.VERSION_MISMATCH, interval)
    if readback.package_sha256 != interval.version.package_sha256:
        return _refuse(PublicationRefusalCode.PACKAGE_MISMATCH, interval)

    if not _evidence_is_ordered(interval, job, qa, preflight, reference, readback):
        return _refuse(PublicationRefusalCode.EVIDENCE_TIME_MISMATCH, interval)
    for other in history:
        if other is interval or other.active_from > query.transaction_created_at:
            continue
        # Closing a successor never restores the predecessor.
        if other.active_from >= interval.active_from:
            return _refuse(PublicationRefusalCode.EVIDENCE_TIME_MISMATCH, interval)
        if other.readback is not None and other.readback.readback_id == readback.readback_id:
            return _refuse(PublicationRefusalCode.READBACK_MISMATCH, interval)
        # The canonical publish key permits only one write per version.
        if _expected_effect_key(other.version) == expected_effect_key:
            return _refuse(PublicationRefusalCode.EFFECT_BINDING_MISMATCH, interval)
        closed_at = other.paused_at or other.active_until
        if closed_at is None or reference.observed_at <= closed_at:
            return _refuse(PublicationRefusalCode.EVIDENCE_TIME_MISMATCH, interval)

    effective_until = interval.active_until
    if interval.paused_at is not None:
        effective_until = interval.paused_at
    return AttributedPublication(
        interval_id=interval.interval_id,
        shop_id=interval.shop_id,
        provider_shop_id=interval.provider_shop_id,
        provider_listing_id=interval.provider_listing_id,
        version=interval.version,
        publication_job_id=job.job_id,
        publication_actor_agent_id=actor_agent_id,
        readback_job_id=readback.job_id,
        qa_result_id=qa.qa_result_id,
        preflight_result_id=preflight.preflight_result_id,
        effect_idempotency_key=reference.idempotency_key,
        readback_id=readback.readback_id,
        mode=AutonomyMode.LIVE,
        active_from=interval.active_from,
        active_until=effective_until,
        transaction_created_at=query.transaction_created_at,
    )


def _evidence_is_ordered(
    interval: PublicationInterval,
    job: PublicationJobEvidence,
    qa: PublicationQaEvidence,
    preflight: PublicationPreflightEvidence,
    reference: EffectReference,
    readback: PublicationReadbackEvidence,
) -> bool:
    return (
        qa.completed_at <= preflight.completed_at
        and preflight.completed_at <= reference.observed_at
        and reference.observed_at <= job.completed_at
        and job.completed_at <= readback.observed_at == interval.active_from
    )


def _expected_effect_key(version: ListingVersionIdentity) -> str:
    return f"{PUBLICATION_IDEMPOTENCY_PREFIX}:{version.listing_version_id}"


def _refuse(
    code: PublicationRefusalCode,
    interval: PublicationInterval | None = None,
) -> PublicationRefusal:
    return PublicationRefusal(
        code=code,
        interval_id=None if interval is None else interval.interval_id,
    )


__all__ = [
    "POST_PUBLISH_VERIFICATION_IDEMPOTENCY_PREFIX",
    "POST_PUBLISH_VERIFICATION_JOB_TYPE",
    "PUBLICATION_IDEMPOTENCY_PREFIX",
    "PUBLICATION_JOB_TYPE",
    "PUBLICATION_OPERATION",
    "PUBLICATION_PROVIDER",
    "AttributedPublication",
    "ListingVersionIdentity",
    "PublicationActor",
    "PublicationActorKind",
    "PublicationAttribution",
    "PublicationEffectEvidence",
    "PublicationInterval",
    "PublicationJobEvidence",
    "PublicationPreflightEvidence",
    "PublicationQaEvidence",
    "PublicationQuery",
    "PublicationReadbackEvidence",
    "PublicationRefusal",
    "PublicationRefusalCode",
    "resolve_publication_attribution",
]
