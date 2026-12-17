"""Join synthetic Etsy reads to publication evidence and a real PostgreSQL build."""

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast
from uuid import uuid4

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from money_machine.application.autonomous_sale_review import (
    SaleJoinRefusalReason,
    SimulatedAutonomousSaleRefusal,
    SimulatedAutonomousSaleReview,
    review_autonomous_sale,
)
from money_machine.application.build_provenance import BuildProvenanceReason
from money_machine.application.etsy_sale_review import SyntheticBuyerAssessment
from money_machine.application.simulated_delivery_package import (
    SimulatedDeliveryPackage,
    admit_simulated_preflight,
)
from money_machine.domain.enums import AutonomyMode
from money_machine.domain.services.publication_attribution import (
    PublicationActor,
    PublicationActorKind,
    PublicationInterval,
    PublicationRefusalCode,
)
from money_machine.domain.services.sale_reconciliation import BuyerIndependence, RefusalReason
from money_machine.integrations.etsy.sales_reader import EtsySalesReader
from money_machine.persistence import tables as t
from tests.integration.factories import NOW, make_shop
from tests.integration.test_build_provenance import SeededBuild
from tests.integration.test_build_provenance import legacy_build as legacy_build
from tests.integration.test_build_provenance import seeded_build as seeded_build

# Reuse the reader payloads and publication evidence from their focused suites.
from tests.unit.application.test_etsy_sale_review import (
    BUYER_ASSESSMENT,
    CREATED,
    LISTING,
    RECEIPT,
    SHOP,
    FakeTransport,
    _money,  # pyright: ignore[reportPrivateUsage]
    _refund,  # pyright: ignore[reportPrivateUsage]
    _usd,  # pyright: ignore[reportPrivateUsage]
)
from tests.unit.domain.services.test_publication_attribution import (
    _TRANSACTION_AT,  # pyright: ignore[reportPrivateUsage]
    _interval,  # pyright: ignore[reportPrivateUsage]
)

_SHIFT = int(_TRANSACTION_AT.timestamp()) - CREATED
_CUTOFF = _TRANSACTION_AT + timedelta(seconds=30)

# Fixed, ordered build evidence around the seeded rows: QA <= preflight <= effect
# <= publication job <= opening < purchase.
_QA_AT = NOW + timedelta(seconds=3)
_PREFLIGHT_AT = NOW + timedelta(seconds=5)
_EFFECT_AT = NOW + timedelta(seconds=6)
_PUBLICATION_JOB_AT = NOW + timedelta(seconds=7)
_OPENING_AT = NOW + timedelta(seconds=8)


def _shift_timestamps(row: dict[str, object]) -> None:
    for field, value in row.items():
        if field.endswith("timestamp") and isinstance(value, int):
            row[field] = value + _SHIFT


def _transport() -> FakeTransport:
    transport = FakeTransport()
    for row in (transport.receipt, transport.line, transport.payment):
        _shift_timestamps(row)
    return transport


def _shifted_refund(adjustment_id: int, merchandise: int, tax: int) -> dict[str, object]:
    refund = _refund(adjustment_id=adjustment_id, merchandise=merchandise, tax=tax)
    _shift_timestamps(refund)
    for item in cast("list[dict[str, object]]", refund["payment_adjustment_items"]):
        _shift_timestamps(item)
    return refund


async def _synthetic_interval(
    session: AsyncSession, build: SeededBuild | SimulatedDeliveryPackage
) -> PublicationInterval:
    """Use LIVE-shaped synthetic evidence to exercise the structural resolver."""
    listing_id = build.identity.listing_id
    shop_id = await session.scalar(
        select(t.EtsyListing.shop_id).where(t.EtsyListing.id == listing_id)
    )
    assert shop_id is not None
    await session.execute(
        update(t.Shop).where(t.Shop.id == shop_id).values(provider_shop_id=str(SHOP))
    )
    await session.execute(
        update(t.EtsyListing)
        .where(t.EtsyListing.id == listing_id)
        .values(provider_listing_id=str(LISTING))
    )
    await session.commit()

    interval = _interval(
        version=build.identity, active_from=_OPENING_AT, active_until=_CUTOFF + timedelta(days=1)
    )
    qa = interval.qa
    preflight = interval.preflight
    effect = interval.effect
    job = interval.job
    readback = interval.readback
    assert qa is not None and preflight is not None and effect is not None
    assert job is not None and readback is not None
    interval = interval.model_copy(
        update={
            "qa": qa.model_copy(update={"completed_at": _QA_AT}),
            "preflight": preflight.model_copy(update={"completed_at": _PREFLIGHT_AT}),
            "effect": effect.model_copy(
                update={
                    "reference": effect.reference.model_copy(update={"observed_at": _EFFECT_AT})
                }
            ),
            "job": job.model_copy(update={"completed_at": _PUBLICATION_JOB_AT}),
        }
    )
    updated_effect = interval.effect
    updated_readback = interval.readback
    assert updated_effect is not None and updated_readback is not None
    return interval.model_copy(
        update={
            "shop_id": shop_id,
            "provider_shop_id": str(SHOP),
            "provider_listing_id": str(LISTING),
            "effect": updated_effect.model_copy(
                update={
                    "reference": updated_effect.reference.model_copy(
                        update={"provider_object_id": str(LISTING)}
                    ),
                }
            ),
            "readback": updated_readback.model_copy(
                update={
                    "provider_shop_id": str(SHOP),
                    "provider_listing_id": str(LISTING),
                }
            ),
        }
    )


async def _review(
    session: AsyncSession,
    transport: FakeTransport,
    *intervals: PublicationInterval,
    buyer: SyntheticBuyerAssessment | None = BUYER_ASSESSMENT,
) -> SimulatedAutonomousSaleReview | SimulatedAutonomousSaleRefusal:
    return await review_autonomous_sale(
        session,
        EtsySalesReader(transport, mode="simulation"),
        SHOP,
        RECEIPT,
        cutoff=_CUTOFF,
        buyer_assessment=buyer,
        synthetic_intervals=intervals,
    )


async def test_replays_saved_build_and_reconciles_current_refunds(
    session_factory: async_sessionmaker[AsyncSession],
    seeded_build: SeededBuild,
) -> None:
    transport = _transport()
    async with session_factory() as first_session:
        interval = await _synthetic_interval(first_session, seeded_build)
        # Payment is recorded after the old version closes. The order-line time
        # still belongs to that old version.
        version_change = _TRANSACTION_AT + timedelta(seconds=5)
        interval = interval.model_copy(update={"active_until": version_change})
        later = interval.model_copy(
            update={
                "interval_id": uuid4(),
                "active_from": version_change,
                "active_until": None,
                "version": interval.version.model_copy(
                    update={
                        "listing_version_id": uuid4(),
                        "listing_version": 2,
                    }
                ),
            }
        )
        original = await _review(first_session, transport, interval, later)
    assert isinstance(original, SimulatedAutonomousSaleReview)
    assert original.mode == "simulation"
    assert original.real_revenue_proven is False
    assert original.sale.line.merchandise == _money(1000)
    assert original.publication.transaction_created_at == datetime.fromtimestamp(
        CREATED + _SHIFT, UTC
    )
    assert original.publication.version == seeded_build.identity
    assert interval.job is not None
    assert original.publication.publication_job_id == interval.job.job_id
    assert original.publication.publication_actor_agent_id == interval.actor.agent_id
    assert original.build.reason is BuildProvenanceReason.NON_LIVE_JOB
    assert original.build.lineage is not None
    assert original.build.lineage.agent_run_id == seeded_build.run_id

    async with session_factory() as restarted:
        assert await _review(restarted, transport, interval, later) == original
        partial = _shifted_refund(80, 250, 20)
        transport.receipt["status"] = "partially refunded"
        transport.payment.update(payment_adjustments=[partial], adjusted_gross=_usd(810))
        adjusted = await _review(restarted, transport, interval, later)
        assert isinstance(adjusted, SimulatedAutonomousSaleReview)
        assert adjusted.sale.line.merchandise == _money(750)
        assert adjusted.publication == original.publication

        rest = _shifted_refund(81, 750, 60)
        transport.receipt["status"] = "fully refunded"
        transport.payment.update(payment_adjustments=[rest, partial], adjusted_gross=_usd(0))
        reversed_sale = await _review(restarted, transport, interval, later)
        assert reversed_sale == SimulatedAutonomousSaleRefusal(RefusalReason.NO_QUALIFYING_SALE)
        assert reversed_sale.mode == "simulation"
        assert reversed_sale.real_revenue_proven is False
        assert len(transport.calls) == 12


async def test_reviews_legacy_build_only_as_simulation(
    session: AsyncSession, legacy_build: SeededBuild
) -> None:
    interval = await _synthetic_interval(session, legacy_build)

    result = await _review(session, _transport(), interval)
    assert isinstance(result, SimulatedAutonomousSaleReview)
    assert result.mode == "simulation"
    assert result.real_revenue_proven is False
    assert result.build.reason is BuildProvenanceReason.RUN_LINK_MISSING
    assert result.build.lineage is not None
    assert result.build.lineage.agent_run_id is None


async def test_refuses_ambiguous_paused_simulated_manual_and_wrong_shop_intervals(
    session: AsyncSession, seeded_build: SeededBuild
) -> None:
    interval = await _synthetic_interval(session, seeded_build)
    for intervals, code in (
        (
            (interval, interval.model_copy(update={"interval_id": uuid4()})),
            PublicationRefusalCode.AMBIGUOUS_INTERVAL,
        ),
        (
            (interval.model_copy(update={"paused_at": _TRANSACTION_AT - timedelta(minutes=1)}),),
            PublicationRefusalCode.PAUSED_INTERVAL,
        ),
        (
            (interval.model_copy(update={"mode": AutonomyMode.SIMULATION}),),
            PublicationRefusalCode.SIMULATION_ONLY,
        ),
        (
            (
                interval.model_copy(
                    update={"actor": PublicationActor(kind=PublicationActorKind.MANUAL)}
                ),
            ),
            PublicationRefusalCode.MANUAL_ACTOR,
        ),
        (
            (interval.model_copy(update={"shop_id": uuid4()}),),
            PublicationRefusalCode.WRONG_SHOP_OR_LISTING,
        ),
    ):
        assert await _review(session, _transport(), *intervals) == SimulatedAutonomousSaleRefusal(
            code
        )


async def test_joins_persisted_shop_mapping_and_exact_version_only(
    session: AsyncSession, seeded_build: SeededBuild
) -> None:
    interval = await _synthetic_interval(session, seeded_build)
    wrong_version = interval.version.model_copy(update={"listing_version": 2})
    wrong_interval = interval.model_copy(update={"version": wrong_version})
    assert await _review(session, _transport(), wrong_interval) == SimulatedAutonomousSaleRefusal(
        BuildProvenanceReason.VERSION_MISMATCH
    )

    await session.execute(
        update(t.ListingVersion)
        .where(t.ListingVersion.id == interval.version.listing_version_id)
        .values(created_at=_TRANSACTION_AT + timedelta(seconds=1))
    )
    assert await _review(session, _transport(), interval) == SimulatedAutonomousSaleRefusal(
        SaleJoinRefusalReason.VERSION_NOT_READY_AT_PUBLICATION
    )

    await session.execute(
        update(t.Shop).where(t.Shop.id == interval.shop_id).values(provider_shop_id=str(SHOP + 1))
    )
    other_shop = await make_shop(session, "other-shop")
    other_shop.provider_shop_id = str(SHOP)
    await session.flush()
    assert await _review(session, _transport(), interval) == SimulatedAutonomousSaleRefusal(
        SaleJoinRefusalReason.LISTING_MAPPING_MISSING
    )


async def test_refuses_saved_qa_completed_at_that_disagrees_with_interval(
    session: AsyncSession, seeded_build: SeededBuild
) -> None:
    interval = await _synthetic_interval(session, seeded_build)
    await session.execute(
        update(t.QaResult)
        .where(t.QaResult.id == seeded_build.identity.qa_result_id)
        .values(completed_at=_QA_AT + timedelta(milliseconds=500))
    )
    assert await _review(session, _transport(), interval) == SimulatedAutonomousSaleRefusal(
        SaleJoinRefusalReason.QA_NOT_READY_AT_PUBLICATION
    )


async def test_refuses_saved_qa_and_version_moved_after_effect_before_opening(
    session: AsyncSession, seeded_build: SeededBuild
) -> None:
    interval = await _synthetic_interval(session, seeded_build)
    after_effect = _EFFECT_AT + timedelta(milliseconds=500)
    assert after_effect < _OPENING_AT
    await session.execute(
        update(t.QaResult)
        .where(t.QaResult.id == seeded_build.identity.qa_result_id)
        .values(completed_at=after_effect)
    )
    await session.execute(
        update(t.ListingVersion)
        .where(t.ListingVersion.id == seeded_build.identity.listing_version_id)
        .values(created_at=after_effect + timedelta(milliseconds=100))
    )
    assert await _review(session, _transport(), interval) == SimulatedAutonomousSaleRefusal(
        SaleJoinRefusalReason.QA_NOT_READY_AT_PUBLICATION
    )


@pytest.mark.parametrize(
    "created_at",
    [
        _PREFLIGHT_AT + timedelta(milliseconds=500),
        _EFFECT_AT + timedelta(milliseconds=500),
    ],
)
async def test_refuses_version_created_after_publication_evidence(
    session: AsyncSession, seeded_build: SeededBuild, created_at: datetime
) -> None:
    interval = await _synthetic_interval(session, seeded_build)
    assert created_at < _OPENING_AT
    await session.execute(
        update(t.ListingVersion)
        .where(t.ListingVersion.id == seeded_build.identity.listing_version_id)
        .values(created_at=created_at)
    )
    assert await _review(session, _transport(), interval) == SimulatedAutonomousSaleRefusal(
        SaleJoinRefusalReason.VERSION_NOT_READY_AT_PUBLICATION
    )


async def test_accepts_version_created_exactly_at_preflight(
    session: AsyncSession, seeded_build: SeededBuild
) -> None:
    interval = await _synthetic_interval(session, seeded_build)
    await session.execute(
        update(t.ListingVersion)
        .where(t.ListingVersion.id == seeded_build.identity.listing_version_id)
        .values(created_at=_PREFLIGHT_AT)
    )
    review = await _review(session, _transport(), interval)
    assert isinstance(review, SimulatedAutonomousSaleReview)
    assert review.build.lineage is not None
    assert review.build.lineage.version_created_at == _PREFLIGHT_AT


async def test_refuses_post_purchase_delivery_artifact(
    session: AsyncSession, seeded_build: SeededBuild
) -> None:
    interval = await _synthetic_interval(session, seeded_build)
    await session.execute(
        update(t.Artifact)
        .where(t.Artifact.id == seeded_build.delivery_id)
        .values(created_at=_TRANSACTION_AT + timedelta(seconds=1))
    )
    assert await _review(session, _transport(), interval) == SimulatedAutonomousSaleRefusal(
        BuildProvenanceReason.DELIVERY_MISMATCH
    )


async def test_refuses_post_purchase_build_run(
    session: AsyncSession, seeded_build: SeededBuild
) -> None:
    interval = await _synthetic_interval(session, seeded_build)
    await session.execute(
        update(t.AgentRun)
        .where(t.AgentRun.id == seeded_build.run_id)
        .values(completed_at=_TRANSACTION_AT + timedelta(seconds=1))
    )
    assert await _review(session, _transport(), interval) == SimulatedAutonomousSaleRefusal(
        BuildProvenanceReason.RUN_MISMATCH
    )


async def test_refuses_unknown_buyer_and_fixture_build(
    session: AsyncSession, seeded_build: SeededBuild
) -> None:
    interval = await _synthetic_interval(session, seeded_build)
    test_buyer = BUYER_ASSESSMENT.model_copy(update={"independence": BuyerIndependence.TEST})
    for buyer in (None, test_buyer):
        assert await _review(session, _transport(), interval, buyer=buyer) == (
            SimulatedAutonomousSaleRefusal(RefusalReason.BUYER_NOT_INDEPENDENT)
        )
    await session.execute(
        update(t.AgentRun)
        .where(t.AgentRun.id == seeded_build.run_id)
        .values(output={"execution_kind": "deterministic_fixture_library"})
    )
    assert await _review(session, _transport(), interval) == SimulatedAutonomousSaleRefusal(
        BuildProvenanceReason.FIXTURE_EXECUTION
    )


async def exercise_staged_sale(
    session: AsyncSession,
    delivery: SimulatedDeliveryPackage,
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = sys.modules[__name__]
    start = delivery.qa_at
    for field, seconds in (
        ("_QA_AT", 0),
        ("_PREFLIGHT_AT", 1),
        ("_EFFECT_AT", 2),
        ("_PUBLICATION_JOB_AT", 3),
        ("_OPENING_AT", 4),
    ):
        monkeypatch.setattr(module, field, start + timedelta(seconds=seconds))
    purchase = start + timedelta(minutes=1)
    monkeypatch.setattr(module, "_SHIFT", int(purchase.timestamp()) - CREATED)
    monkeypatch.setattr(module, "_CUTOFF", purchase + timedelta(seconds=30))
    saved = await admit_simulated_preflight(
        session, package=delivery, evidence_root=root, completed_at=_PREFLIGHT_AT
    )
    interval = await _synthetic_interval(session, delivery)
    assert interval.preflight is not None
    bound = interval.model_copy(
        update={
            "preflight": interval.preflight.model_copy(update={"preflight_result_id": saved.id})
        }
    )

    async def review(candidate: PublicationInterval):
        return await review_autonomous_sale(
            session,
            EtsySalesReader(_transport(), mode="simulation"),
            SHOP,
            RECEIPT,
            cutoff=_CUTOFF,
            buyer_assessment=BUYER_ASSESSMENT,
            synthetic_intervals=[candidate],
            delivery_package=delivery,
            evidence_root=root,
        )

    result = await review(bound)
    assert isinstance(result, SimulatedAutonomousSaleRefusal)
    assert result.reason is BuildProvenanceReason.MOCK_EXECUTION
    assert result.delivery_package == delivery
    assert result.real_revenue_proven is False
    mismatch = SimulatedAutonomousSaleRefusal(SaleJoinRefusalReason.DELIVERY_PACKAGE_MISMATCH)
    assert await review(interval) == mismatch
    assert await _review(session, _transport(), bound) == mismatch
    artifact = await session.get_one(t.Artifact, delivery.delivery_id)
    version = await session.get_one(t.ListingVersion, delivery.identity.listing_version_id)
    job = await session.get_one(t.Job, version.producing_job_id)
    labels = version.rule_version, job.job_type
    version.rule_version, job.job_type = "other", "other"
    await session.flush()
    assert await _review(session, _transport(), bound) == mismatch
    version.rule_version, job.job_type = labels
    await session.flush()
    (root / artifact.storage_reference).write_bytes(b"changed")
    assert await review(bound) == mismatch
