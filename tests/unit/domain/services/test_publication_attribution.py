"""Publication provenance must name exactly one machine-published version interval.

A provider listing timestamp is listing-wide and does not say which version was live or
who published it. These tests pin the pure resolver's refusals: overlap, boundary,
pause, manual work, simulation, draft, missing or uncertain effects, and mismatched
build/version/package evidence. No test establishes revenue.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from money_machine.domain.enums import (
    AutonomyMode,
    BranchOutcome,
    JobStatus,
    SideEffectClass,
)
from money_machine.domain.models.common import EffectReference
from money_machine.domain.services.publication_attribution import (
    PUBLICATION_IDEMPOTENCY_PREFIX,
    AttributedPublication,
    ListingVersionIdentity,
    PublicationActor,
    PublicationActorKind,
    PublicationEffectEvidence,
    PublicationInterval,
    PublicationJobEvidence,
    PublicationPreflightEvidence,
    PublicationQaEvidence,
    PublicationQuery,
    PublicationReadbackEvidence,
    PublicationRefusal,
    PublicationRefusalCode,
    resolve_publication_attribution,
)

_QA_AT = datetime(2026, 11, 1, 10, 0, tzinfo=UTC)
_PREFLIGHT_AT = _QA_AT + timedelta(hours=1)
_EFFECT_AT = _PREFLIGHT_AT + timedelta(hours=1)
_JOB_COMPLETED_AT = _EFFECT_AT + timedelta(minutes=1)
_ACTIVE_FROM = _JOB_COMPLETED_AT + timedelta(hours=1)
_TRANSACTION_AT = _ACTIVE_FROM + timedelta(hours=1)
_ACTIVE_UNTIL = _TRANSACTION_AT + timedelta(days=1)


def _version(
    *,
    listing_id=None,
    listing_version_id=None,
    build_id=None,
    qa_result_id=None,
) -> ListingVersionIdentity:
    return ListingVersionIdentity(
        listing_id=listing_id or uuid4(),
        listing_version_id=listing_version_id or uuid4(),
        listing_version=1,
        product_id=uuid4(),
        spec_id=uuid4(),
        qa_result_id=qa_result_id or uuid4(),
        build_id=build_id or uuid4(),
        build_version=1,
        package_sha256="a" * 64,
    )


def _actor() -> PublicationActor:
    return PublicationActor(kind=PublicationActorKind.MACHINE, agent_id="A13")


def _job(
    *,
    version: ListingVersionIdentity,
    job_id=None,
    status: JobStatus = JobStatus.SUCCEEDED,
    job_type: str = "PublishListingJob",
    side_effect_class: SideEffectClass = SideEffectClass.EXTERNAL_WRITE,
    idempotency_key: str | None = None,
    mode: AutonomyMode = AutonomyMode.LIVE,
    completed_at: datetime = _JOB_COMPLETED_AT,
) -> PublicationJobEvidence:
    return PublicationJobEvidence(
        job_id=job_id or uuid4(),
        job_type=job_type,
        owner_agent_id="A13",
        status=status,
        side_effect_class=side_effect_class,
        idempotency_key=idempotency_key
        or f"{PUBLICATION_IDEMPOTENCY_PREFIX}:{version.listing_version_id}",
        mode=mode,
        completed_at=completed_at,
    )


def _qa(
    *,
    version: ListingVersionIdentity,
    outcome: BranchOutcome = BranchOutcome.PASS,
    completed_at: datetime = _QA_AT,
) -> PublicationQaEvidence:
    return PublicationQaEvidence(
        qa_result_id=version.qa_result_id,
        build_id=version.build_id,
        outcome=outcome,
        completed_at=completed_at,
    )


def _preflight(
    *,
    version: ListingVersionIdentity,
    outcome: BranchOutcome = BranchOutcome.PASS,
    listing_version_id=None,
    package_sha256: str | None = None,
    completed_at: datetime = _PREFLIGHT_AT,
) -> PublicationPreflightEvidence:
    return PublicationPreflightEvidence(
        preflight_result_id=uuid4(),
        listing_version_id=listing_version_id or version.listing_version_id,
        package_sha256=package_sha256 or version.package_sha256,
        outcome=outcome,
        completed_at=completed_at,
    )


def _effect(
    *,
    job: PublicationJobEvidence,
    version: ListingVersionIdentity,
    job_id=None,
    provider: str = "etsy",
    operation: str = "etsy.publish_listing",
    idempotency_key: str | None = None,
    effect_state: Literal["CONFIRMED", "ABSENT", "UNKNOWN"] = "CONFIRMED",
    provider_object_id: str | None = "1234567890",
    observed_at: datetime = _EFFECT_AT,
    mode: AutonomyMode = AutonomyMode.LIVE,
) -> PublicationEffectEvidence:
    return PublicationEffectEvidence(
        job_id=job_id or job.job_id,
        mode=mode,
        reference=EffectReference(
            idempotency_key=idempotency_key
            or f"{PUBLICATION_IDEMPOTENCY_PREFIX}:{version.listing_version_id}",
            provider=provider,
            operation=operation,
            provider_object_id=provider_object_id,
            effect_state=effect_state,
            observed_at=observed_at,
        ),
    )


def _readback(
    *,
    job: PublicationJobEvidence,
    version: ListingVersionIdentity,
    interval_id: UUID,
    readback_job_id=None,
    job_type: str = "PostPublishVerificationJob",
    job_status: JobStatus = JobStatus.SUCCEEDED,
    side_effect_class: SideEffectClass = SideEffectClass.EXTERNAL_READ,
    effect_idempotency_key: str | None = None,
    provider_listing_id: str = "1234567890",
    listing_version_id=None,
    package_sha256: str | None = None,
    observed_at: datetime = _ACTIVE_FROM,
    mode: AutonomyMode = AutonomyMode.LIVE,
) -> PublicationReadbackEvidence:
    return PublicationReadbackEvidence(
        readback_id=uuid4(),
        job_id=readback_job_id or uuid4(),
        job_type=job_type,
        job_status=job_status,
        side_effect_class=side_effect_class,
        effect_idempotency_key=effect_idempotency_key or job.idempotency_key,
        provider_listing_id=provider_listing_id,
        listing_version_id=listing_version_id or version.listing_version_id,
        package_sha256=package_sha256 or version.package_sha256,
        observed_at=observed_at,
        mode=mode,
        interval_id=interval_id,
        verification_idempotency_key=f"ETSY_POST_PUBLISH_CHECKOUT:{version.listing_version_id}",
        provider_shop_id="987654321",
        provider_listing_state="active",
    )


def _interval(
    *,
    version: ListingVersionIdentity | None = None,
    actor: PublicationActor | None = None,
    mode: AutonomyMode = AutonomyMode.LIVE,
    active_from: datetime = _ACTIVE_FROM,
    active_until: datetime | None = _ACTIVE_UNTIL,
    paused_at: datetime | None = None,
) -> PublicationInterval:
    version = version or _version()
    job = _job(version=version, mode=mode)
    interval_id = uuid4()
    return PublicationInterval(
        interval_id=interval_id,
        shop_id=uuid4(),
        provider_shop_id="987654321",
        provider_listing_id="1234567890",
        version=version,
        actor=actor or _actor(),
        mode=mode,
        active_from=active_from,
        active_until=active_until,
        paused_at=paused_at,
        job=job,
        qa=_qa(version=version),
        preflight=_preflight(version=version),
        effect=_effect(job=job, version=version),
        readback=_readback(
            job=job, version=version, interval_id=interval_id, observed_at=active_from
        ),
    )


def _query(
    interval: PublicationInterval, *, transaction_at: datetime = _TRANSACTION_AT
) -> PublicationQuery:
    return PublicationQuery(
        shop_id=interval.shop_id,
        provider_shop_id=interval.provider_shop_id,
        listing_id=interval.version.listing_id,
        provider_listing_id=interval.provider_listing_id,
        transaction_created_at=transaction_at,
    )


def _resolve(interval: PublicationInterval, *, transaction_at: datetime = _TRANSACTION_AT):
    query = _query(interval, transaction_at=transaction_at)
    return resolve_publication_attribution(query=query, intervals=(interval,))


def _code(result) -> PublicationRefusalCode:
    assert isinstance(result, PublicationRefusal), result
    return result.code


def _with_version(interval: PublicationInterval, **updates) -> PublicationInterval:
    return interval.model_copy(update={"version": interval.version.model_copy(update=updates)})


def _with_job(interval: PublicationInterval, **updates) -> PublicationInterval:
    assert interval.job is not None
    return interval.model_copy(update={"job": interval.job.model_copy(update=updates)})


def _with_qa(interval: PublicationInterval, **updates) -> PublicationInterval:
    assert interval.qa is not None
    return interval.model_copy(update={"qa": interval.qa.model_copy(update=updates)})


def _with_preflight(interval: PublicationInterval, **updates) -> PublicationInterval:
    assert interval.preflight is not None
    return interval.model_copy(update={"preflight": interval.preflight.model_copy(update=updates)})


def _with_effect(interval: PublicationInterval, **updates) -> PublicationInterval:
    assert interval.effect is not None
    return interval.model_copy(update={"effect": interval.effect.model_copy(update=updates)})


def test_matching_live_automated_publication_is_attributed() -> None:
    interval = _interval()
    result = _resolve(interval)

    assert isinstance(result, AttributedPublication)
    assert result.outcome == "ATTRIBUTED"
    assert result.interval_id == interval.interval_id
    assert result.shop_id == interval.shop_id
    assert result.provider_listing_id == interval.provider_listing_id
    assert result.version == interval.version
    assert interval.job is not None
    assert interval.qa is not None
    assert interval.preflight is not None
    assert interval.readback is not None
    assert result.publication_job_id == interval.job.job_id
    assert result.qa_result_id == interval.qa.qa_result_id
    assert result.preflight_result_id == interval.preflight.preflight_result_id
    assert result.readback_id == interval.readback.readback_id
    assert result.mode is AutonomyMode.LIVE
    assert result.transaction_created_at == _TRANSACTION_AT


def test_open_ended_interval_matches_after_its_start() -> None:
    interval = _interval(active_until=None)
    result = _resolve(interval)

    assert isinstance(result, AttributedPublication)
    assert result.active_until is None


def test_attributed_identity_contains_no_financial_verdict_fields() -> None:
    forbidden = {"amount", "currency", "gross", "net", "paid", "price", "revenue"}

    assert forbidden.isdisjoint(AttributedPublication.model_fields)


def test_no_interval_is_refused() -> None:
    interval = _interval()
    query = _query(interval)
    result = resolve_publication_attribution(query=query, intervals=())

    assert _code(result) is PublicationRefusalCode.NO_INTERVAL


def test_interval_outside_the_purchase_time_is_refused() -> None:
    interval = _interval()
    result = _resolve(interval, transaction_at=_ACTIVE_UNTIL + timedelta(seconds=1))

    assert _code(result) is PublicationRefusalCode.OUTSIDE_INTERVAL


def test_purchase_exactly_at_interval_start_is_a_refused_boundary() -> None:
    interval = _interval()
    result = _resolve(interval, transaction_at=_ACTIVE_FROM)

    assert _code(result) is PublicationRefusalCode.BOUNDARY_INSTANT


def test_purchase_exactly_at_interval_end_is_a_refused_boundary() -> None:
    interval = _interval()
    result = _resolve(interval, transaction_at=_ACTIVE_UNTIL)

    assert _code(result) is PublicationRefusalCode.BOUNDARY_INSTANT


def test_purchase_at_a_shared_version_boundary_is_refused() -> None:
    first = _interval()
    assert first.active_until is not None
    second = first.model_copy(
        update={
            "interval_id": uuid4(),
            "active_from": first.active_until,
            "active_until": first.active_until + timedelta(days=1),
        }
    )
    query = _query(first, transaction_at=first.active_until)
    result = resolve_publication_attribution(query=query, intervals=(first, second))

    assert _code(result) is PublicationRefusalCode.BOUNDARY_INSTANT


def test_overlapping_intervals_are_ambiguous() -> None:
    first = _interval()
    second = first.model_copy(update={"interval_id": uuid4()})
    query = _query(first)
    result = resolve_publication_attribution(query=query, intervals=(first, second))

    assert _code(result) is PublicationRefusalCode.AMBIGUOUS_INTERVAL


def test_duplicate_interval_evidence_is_ambiguous() -> None:
    interval = _interval()
    query = _query(interval)
    result = resolve_publication_attribution(query=query, intervals=(interval, interval))

    assert _code(result) is PublicationRefusalCode.AMBIGUOUS_INTERVAL


def test_wrong_shop_is_refused() -> None:
    interval = _interval()
    query = PublicationQuery(
        shop_id=uuid4(),
        provider_shop_id=interval.provider_shop_id,
        listing_id=interval.version.listing_id,
        provider_listing_id=interval.provider_listing_id,
        transaction_created_at=_TRANSACTION_AT,
    )
    result = resolve_publication_attribution(query=query, intervals=(interval,))

    assert _code(result) is PublicationRefusalCode.WRONG_SHOP_OR_LISTING


def test_wrong_provider_shop_is_refused() -> None:
    interval = _interval()
    query = PublicationQuery(
        shop_id=interval.shop_id,
        provider_shop_id="111111111",
        listing_id=interval.version.listing_id,
        provider_listing_id=interval.provider_listing_id,
        transaction_created_at=_TRANSACTION_AT,
    )
    result = resolve_publication_attribution(query=query, intervals=(interval,))

    assert _code(result) is PublicationRefusalCode.WRONG_SHOP_OR_LISTING


def test_wrong_listing_is_refused() -> None:
    interval = _interval()
    query = PublicationQuery(
        shop_id=interval.shop_id,
        provider_shop_id=interval.provider_shop_id,
        listing_id=interval.version.listing_id,
        provider_listing_id="9999999999",
        transaction_created_at=_TRANSACTION_AT,
    )
    result = resolve_publication_attribution(query=query, intervals=(interval,))

    assert _code(result) is PublicationRefusalCode.NO_INTERVAL


def test_internal_listing_id_mismatch_is_refused() -> None:
    base = _interval()
    query = _query(base)
    interval = _with_version(base, listing_id=uuid4())
    result = resolve_publication_attribution(query=query, intervals=(interval,))

    assert _code(result) is PublicationRefusalCode.WRONG_SHOP_OR_LISTING


def test_paused_interval_is_refused_after_pause() -> None:
    interval = _interval(
        paused_at=_TRANSACTION_AT - timedelta(minutes=1),
        active_until=_TRANSACTION_AT + timedelta(hours=1),
    )
    result = _resolve(interval)

    assert _code(result) is PublicationRefusalCode.PAUSED_INTERVAL


def test_purchase_before_a_later_pause_is_still_attributed() -> None:
    pause_at = _TRANSACTION_AT + timedelta(minutes=1)
    interval = _interval(
        paused_at=pause_at,
        active_until=_TRANSACTION_AT + timedelta(hours=1),
    )
    result = _resolve(interval)

    assert isinstance(result, AttributedPublication)
    assert result.active_until == pause_at


@pytest.mark.parametrize(
    "updates",
    [
        {"job_type": "DraftListingReadbackJob"},
        {"verification_idempotency_key": "ETSY_PUBLISH:wrong-purpose"},
        {"verification_idempotency_key": "ETSY_POST_PUBLISH_CHECKOUT:another-version"},
        {"verification_idempotency_key": None},
        {"provider_shop_id": "111111111"},
        {"provider_listing_state": "inactive"},
        {"interval_id": uuid4()},
    ],
)
def test_readback_must_verify_this_active_opening(updates: dict[str, object]) -> None:
    interval = _interval()
    assert interval.readback is not None
    readback = interval.readback.model_copy(update=updates)

    assert _code(_resolve(interval.model_copy(update={"readback": readback}))) is (
        PublicationRefusalCode.READBACK_MISMATCH
    )


def test_closed_successor_does_not_restore_an_open_ended_predecessor() -> None:
    first = _interval(active_until=None)
    version = _version(listing_id=first.version.listing_id).model_copy(
        update={"listing_version": 2}
    )
    end = _TRANSACTION_AT + timedelta(hours=1)
    second = _interval(version=version, active_from=_TRANSACTION_AT, active_until=end)
    job = _job(version=version, completed_at=_TRANSACTION_AT - timedelta(minutes=1))
    effect = _effect(job=job, version=version, observed_at=_TRANSACTION_AT - timedelta(minutes=2))
    second = second.model_copy(update={"shop_id": first.shop_id, "job": job, "effect": effect})
    history = (second, first)
    before = _query(first, transaction_at=_TRANSACTION_AT - timedelta(minutes=3))
    after = _query(first, transaction_at=end + timedelta(minutes=1))

    assert isinstance(
        resolve_publication_attribution(query=before, intervals=history), AttributedPublication
    )
    assert _code(resolve_publication_attribution(query=after, intervals=history)) is (
        PublicationRefusalCode.EVIDENCE_TIME_MISMATCH
    )


@pytest.mark.parametrize("paused_at", [None, _TRANSACTION_AT + timedelta(minutes=1)])
@pytest.mark.parametrize("switch_version", [False, True])
def test_reopening_requires_a_distinct_publication(
    switch_version: bool, paused_at: datetime | None
) -> None:
    first = _interval(paused_at=paused_at)
    assert first.readback is not None
    reopening_at = _ACTIVE_UNTIL + timedelta(hours=1)
    version = first.version
    if switch_version:
        version = _version(listing_id=first.version.listing_id).model_copy(
            update={"listing_version": 2}
        )
    fresh = _interval(version=version, active_from=reopening_at, active_until=None)
    fresh = fresh.model_copy(update={"shop_id": first.shop_id})
    assert fresh.readback is not None
    if not switch_version:
        fresh = fresh.model_copy(
            update={
                "job": first.job,
                "effect": first.effect,
                "readback": fresh.readback.model_copy(update={"job_id": first.readback.job_id}),
            }
        )
        assert fresh.readback is not None
    stale = fresh.model_copy(
        update={
            "readback": fresh.readback.model_copy(
                update={"observed_at": first.readback.observed_at}
            )
        },
    )
    after_opening = _query(fresh, transaction_at=reopening_at + timedelta(minutes=1))

    assert _code(_resolve(stale, transaction_at=after_opening.transaction_created_at)) is (
        PublicationRefusalCode.EVIDENCE_TIME_MISMATCH
    )
    result = resolve_publication_attribution(query=after_opening, intervals=(first, fresh))
    if switch_version:
        assert _code(result) is PublicationRefusalCode.EVIDENCE_TIME_MISMATCH
    else:
        assert _code(result) is PublicationRefusalCode.EFFECT_BINDING_MISMATCH

    job = _job(version=version, completed_at=reopening_at - timedelta(minutes=1))
    effect = _effect(job=job, version=version, observed_at=reopening_at - timedelta(minutes=2))
    later = fresh.model_copy(update={"job": job, "effect": effect})
    result = resolve_publication_attribution(query=after_opening, intervals=(later, first))
    if switch_version:
        assert isinstance(result, AttributedPublication)
        assert result.interval_id == later.interval_id
    else:
        assert _code(result) is PublicationRefusalCode.EFFECT_BINDING_MISMATCH
    assert isinstance(
        resolve_publication_attribution(query=_query(first), intervals=(first, stale)),
        AttributedPublication,
    )


def test_reused_readback_identity_cannot_open_a_later_interval() -> None:
    first = _interval(paused_at=_TRANSACTION_AT + timedelta(minutes=1))
    reopening_at = _ACTIVE_UNTIL + timedelta(hours=1)
    later = _interval(version=first.version, active_from=reopening_at, active_until=None)
    assert first.readback is not None and later.readback is not None
    readback = later.readback.model_copy(
        update={"readback_id": first.readback.readback_id, "job_id": first.readback.job_id}
    )
    later = later.model_copy(update={"shop_id": first.shop_id, "readback": readback})

    result = resolve_publication_attribution(
        query=_query(later, transaction_at=reopening_at + timedelta(minutes=1)),
        intervals=(first, later),
    )
    assert _code(result) is PublicationRefusalCode.READBACK_MISMATCH
    assert isinstance(
        resolve_publication_attribution(query=_query(first), intervals=(later, first)),
        AttributedPublication,
    )


def test_copying_the_original_opening_time_cannot_extend_a_paused_interval() -> None:
    first = _interval(paused_at=_TRANSACTION_AT + timedelta(minutes=1))
    copied = _interval(version=first.version, active_until=None)
    copied = copied.model_copy(update={"shop_id": first.shop_id})
    query = _query(copied, transaction_at=_ACTIVE_UNTIL + timedelta(seconds=1))

    assert _code(resolve_publication_attribution(query=query, intervals=(first, copied))) is (
        PublicationRefusalCode.EVIDENCE_TIME_MISMATCH
    )


def test_simulation_is_refused_as_synthetic() -> None:
    interval = _interval(mode=AutonomyMode.SIMULATION)
    result = _resolve(interval)

    assert _code(result) is PublicationRefusalCode.SIMULATION_ONLY
    assert not isinstance(result, AttributedPublication)


def test_draft_is_refused() -> None:
    interval = _interval(mode=AutonomyMode.DRAFT)
    result = _resolve(interval)

    assert _code(result) is PublicationRefusalCode.DRAFT_ONLY


def test_manual_actor_is_refused() -> None:
    interval = _interval(actor=PublicationActor(kind=PublicationActorKind.MANUAL))
    result = _resolve(interval)

    assert _code(result) is PublicationRefusalCode.MANUAL_ACTOR


def test_prepared_interval_without_job_or_effect_is_refused() -> None:
    interval = _interval().model_copy(update={"job": None, "effect": None})
    result = _resolve(interval)

    assert _code(result) is PublicationRefusalCode.PREPARED_ONLY


def test_missing_job_is_refused() -> None:
    interval = _interval().model_copy(update={"job": None})
    result = _resolve(interval)

    assert _code(result) is PublicationRefusalCode.MISSING_JOB


def test_missing_qa_is_refused() -> None:
    interval = _interval().model_copy(update={"qa": None})
    result = _resolve(interval)

    assert _code(result) is PublicationRefusalCode.MISSING_QA


def test_missing_preflight_is_refused() -> None:
    interval = _interval().model_copy(update={"preflight": None})
    result = _resolve(interval)

    assert _code(result) is PublicationRefusalCode.MISSING_PREFLIGHT


def test_missing_effect_is_refused() -> None:
    interval = _interval().model_copy(update={"effect": None})
    result = _resolve(interval)

    assert _code(result) is PublicationRefusalCode.MISSING_EFFECT


def test_missing_readback_is_refused() -> None:
    interval = _interval().model_copy(update={"readback": None})
    result = _resolve(interval)

    assert _code(result) is PublicationRefusalCode.MISSING_READBACK


def test_failed_publication_job_is_refused() -> None:
    interval = _with_job(_interval(), status=JobStatus.FAILED)
    result = _resolve(interval)

    assert _code(result) is PublicationRefusalCode.JOB_NOT_SUCCEEDED


def test_wrong_publication_job_type_is_refused() -> None:
    interval = _with_job(_interval(), job_type="DraftListingJob")
    result = _resolve(interval)

    assert _code(result) is PublicationRefusalCode.JOB_IDENTITY_MISMATCH


def test_publication_job_must_be_an_external_write() -> None:
    interval = _with_job(_interval(), side_effect_class=SideEffectClass.EXTERNAL_READ)
    result = _resolve(interval)

    assert _code(result) is PublicationRefusalCode.JOB_IDENTITY_MISMATCH


def test_wrong_publication_job_key_is_refused() -> None:
    interval = _with_job(_interval(), idempotency_key="ETSY_PUBLISH:another-version")
    result = _resolve(interval)

    assert _code(result) is PublicationRefusalCode.JOB_IDENTITY_MISMATCH


def test_job_owner_actor_mismatch_is_refused() -> None:
    interval = _with_job(_interval(), owner_agent_id="A12")
    result = _resolve(interval)

    assert _code(result) is PublicationRefusalCode.ACTOR_MISMATCH


def test_failed_qa_is_refused() -> None:
    interval = _with_qa(_interval(), outcome=BranchOutcome.FAIL)
    result = _resolve(interval)

    assert _code(result) is PublicationRefusalCode.QA_NOT_PASSED


def test_build_mismatch_is_refused() -> None:
    interval = _with_qa(_interval(), build_id=uuid4())
    result = _resolve(interval)

    assert _code(result) is PublicationRefusalCode.BUILD_MISMATCH


def test_qa_result_for_another_version_is_refused() -> None:
    interval = _with_qa(_interval(), qa_result_id=uuid4())
    result = _resolve(interval)

    assert _code(result) is PublicationRefusalCode.QA_IDENTITY_MISMATCH


def test_failed_preflight_is_refused() -> None:
    interval = _with_preflight(_interval(), outcome=BranchOutcome.FAIL)
    result = _resolve(interval)

    assert _code(result) is PublicationRefusalCode.PREFLIGHT_NOT_PASSED


def test_preflight_version_mismatch_is_refused() -> None:
    interval = _with_preflight(_interval(), listing_version_id=uuid4())
    result = _resolve(interval)

    assert _code(result) is PublicationRefusalCode.VERSION_MISMATCH


def test_preflight_package_mismatch_is_refused() -> None:
    interval = _with_preflight(_interval(), package_sha256="b" * 64)
    result = _resolve(interval)

    assert _code(result) is PublicationRefusalCode.PACKAGE_MISMATCH


def test_absent_effect_is_refused() -> None:
    interval = _interval()
    assert interval.job is not None
    effect = _effect(
        job=interval.job,
        version=interval.version,
        effect_state="ABSENT",
        provider_object_id=None,
    )
    result = _resolve(interval.model_copy(update={"effect": effect}))

    assert _code(result) is PublicationRefusalCode.EFFECT_ABSENT


def test_uncertain_effect_is_refused() -> None:
    interval = _interval()
    assert interval.job is not None
    effect = _effect(
        job=interval.job,
        version=interval.version,
        effect_state="UNKNOWN",
        provider_object_id=None,
    )
    result = _resolve(interval.model_copy(update={"effect": effect}))

    assert _code(result) is PublicationRefusalCode.EFFECT_UNCERTAIN


def test_wrong_effect_operation_is_refused() -> None:
    interval = _interval()
    assert interval.job is not None
    effect = _effect(job=interval.job, version=interval.version, operation="etsy.update_listing")
    result = _resolve(interval.model_copy(update={"effect": effect}))

    assert _code(result) is PublicationRefusalCode.EFFECT_OPERATION_MISMATCH


def test_wrong_effect_provider_is_refused() -> None:
    interval = _interval()
    assert interval.job is not None
    effect = _effect(job=interval.job, version=interval.version, provider="not-etsy")
    result = _resolve(interval.model_copy(update={"effect": effect}))

    assert _code(result) is PublicationRefusalCode.EFFECT_OPERATION_MISMATCH


def test_effect_for_another_job_is_refused() -> None:
    interval = _interval()
    assert interval.job is not None
    effect = _effect(job=interval.job, version=interval.version, job_id=uuid4())
    result = _resolve(interval.model_copy(update={"effect": effect}))

    assert _code(result) is PublicationRefusalCode.EFFECT_BINDING_MISMATCH


def test_effect_for_another_version_key_is_refused() -> None:
    interval = _interval()
    assert interval.job is not None
    effect = _effect(
        job=interval.job,
        version=interval.version,
        idempotency_key="ETSY_PUBLISH:another-version",
    )
    result = _resolve(interval.model_copy(update={"effect": effect}))

    assert _code(result) is PublicationRefusalCode.EFFECT_BINDING_MISMATCH


def test_effect_for_another_provider_object_is_refused() -> None:
    interval = _interval()
    assert interval.job is not None
    effect = _effect(
        job=interval.job,
        version=interval.version,
        provider_object_id="9999999999",
    )
    result = _resolve(interval.model_copy(update={"effect": effect}))

    assert _code(result) is PublicationRefusalCode.EFFECT_BINDING_MISMATCH


def test_readback_by_the_publication_job_is_refused() -> None:
    interval = _interval()
    assert interval.job is not None
    readback = _readback(
        job=interval.job,
        version=interval.version,
        interval_id=interval.interval_id,
        readback_job_id=interval.job.job_id,
    )
    result = _resolve(interval.model_copy(update={"readback": readback}))

    assert _code(result) is PublicationRefusalCode.READBACK_MISMATCH


def test_readback_with_another_effect_key_is_refused() -> None:
    interval = _interval()
    assert interval.job is not None
    readback = _readback(
        job=interval.job,
        version=interval.version,
        interval_id=interval.interval_id,
        effect_idempotency_key="ETSY_PUBLISH:another-version",
    )
    result = _resolve(interval.model_copy(update={"readback": readback}))

    assert _code(result) is PublicationRefusalCode.READBACK_MISMATCH


def test_readback_with_another_provider_listing_is_refused() -> None:
    interval = _interval()
    assert interval.job is not None
    readback = _readback(
        job=interval.job,
        version=interval.version,
        interval_id=interval.interval_id,
        provider_listing_id="9999999999",
    )
    result = _resolve(interval.model_copy(update={"readback": readback}))

    assert _code(result) is PublicationRefusalCode.READBACK_MISMATCH


def test_failed_readback_job_is_refused() -> None:
    interval = _interval()
    assert interval.job is not None
    readback = _readback(
        job=interval.job,
        version=interval.version,
        interval_id=interval.interval_id,
        job_status=JobStatus.FAILED,
    )
    result = _resolve(interval.model_copy(update={"readback": readback}))

    assert _code(result) is PublicationRefusalCode.READBACK_MISMATCH


@pytest.mark.parametrize(
    "side_effect_class",
    [SideEffectClass.EXTERNAL_WRITE, SideEffectClass.EXTERNAL_SPEND],
)
def test_non_read_only_readback_is_refused(side_effect_class: SideEffectClass) -> None:
    interval = _interval()
    assert interval.job is not None
    readback = _readback(
        job=interval.job,
        version=interval.version,
        interval_id=interval.interval_id,
        side_effect_class=side_effect_class,
    )
    result = _resolve(interval.model_copy(update={"readback": readback}))

    assert _code(result) is PublicationRefusalCode.READBACK_MISMATCH


def test_readback_version_mismatch_is_refused() -> None:
    interval = _interval()
    assert interval.job is not None
    readback = _readback(
        job=interval.job,
        version=interval.version,
        interval_id=interval.interval_id,
        listing_version_id=uuid4(),
    )
    result = _resolve(interval.model_copy(update={"readback": readback}))

    assert _code(result) is PublicationRefusalCode.VERSION_MISMATCH


def test_readback_package_mismatch_is_refused() -> None:
    interval = _interval()
    assert interval.job is not None
    readback = _readback(
        job=interval.job,
        version=interval.version,
        interval_id=interval.interval_id,
        package_sha256="b" * 64,
    )
    result = _resolve(interval.model_copy(update={"readback": readback}))

    assert _code(result) is PublicationRefusalCode.PACKAGE_MISMATCH


def test_job_mode_mismatch_is_refused() -> None:
    interval = _with_job(_interval(), mode=AutonomyMode.SIMULATION)
    result = _resolve(interval)

    assert _code(result) is PublicationRefusalCode.MODE_MISMATCH


def test_effect_mode_mismatch_is_refused() -> None:
    interval = _with_effect(_interval(), mode=AutonomyMode.DRAFT)
    result = _resolve(interval)

    assert _code(result) is PublicationRefusalCode.MODE_MISMATCH


def test_evidence_time_inversion_is_refused() -> None:
    interval = _with_qa(_interval(), completed_at=_PREFLIGHT_AT + timedelta(minutes=1))
    result = _resolve(interval)

    assert _code(result) is PublicationRefusalCode.EVIDENCE_TIME_MISMATCH


def test_readback_before_job_completion_is_refused() -> None:
    interval = _interval()
    assert interval.job is not None
    readback = _readback(
        job=interval.job,
        version=interval.version,
        interval_id=interval.interval_id,
        observed_at=_JOB_COMPLETED_AT - timedelta(seconds=1),
    )
    result = _resolve(interval.model_copy(update={"readback": readback}))

    assert _code(result) is PublicationRefusalCode.EVIDENCE_TIME_MISMATCH


def test_interval_window_must_be_ordered() -> None:
    with pytest.raises(ValidationError):
        _interval(active_until=_ACTIVE_FROM)


def test_paused_interval_must_be_closed() -> None:
    with pytest.raises(ValidationError):
        _interval(paused_at=_TRANSACTION_AT, active_until=None)


def test_naive_query_time_is_rejected() -> None:
    interval = _interval()
    with pytest.raises(ValidationError):
        PublicationQuery(
            shop_id=interval.shop_id,
            provider_shop_id=interval.provider_shop_id,
            listing_id=interval.version.listing_id,
            provider_listing_id=interval.provider_listing_id,
            transaction_created_at=datetime(2026, 11, 3, 12, 0),
        )


def test_extra_publication_interval_field_is_rejected() -> None:
    interval = _interval()
    with pytest.raises(ValidationError):
        PublicationInterval.model_validate({**interval.model_dump(), "verified": True})
