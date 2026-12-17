"""Rehearse a synthetic receipt against disposable PostgreSQL across process restart."""

import asyncio
import os
import sys
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import cast
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from money_machine.application.etsy_sale_review import ReviewRefusalReason, SyntheticBuyerAssessment
from money_machine.application.simulated_delivery_package import SimulatedDeliveryPackage
from money_machine.application.simulated_sale_replay import (
    ReplayRefusal,
    ReplayRefusalReason,
    SaleReplayReceipt,
    import_simulated_sale,
    read_simulated_sale_history,
)
from money_machine.config.runtime import DatabaseSettings
from money_machine.integrations.etsy.sales_reader import SalesRequest, SalesResponse
from money_machine.persistence import tables as t
from money_machine.persistence.database import create_engine, create_session_factory
from tests.integration.test_simulated_delivery_package import (
    claimed_qa as claimed_qa,
)
from tests.integration.test_simulated_delivery_package import (
    claimed_variant as claimed_variant,
)
from tests.integration.test_simulated_delivery_package import (
    delivery as delivery,
)
from tests.integration.test_simulated_delivery_package import (
    pending_publication as pending_publication,
)
from tests.integration.test_simulated_delivery_package import (
    released_variant as released_variant,
)
from tests.integration.test_simulated_delivery_package import (
    verified_claim as verified_claim,
)
from tests.unit.application.test_etsy_sale_review import (
    BASE,
    BUYER_ASSESSMENT,
    CREATED,
    LISTING,
    PAID,
    SHOP,
    UPDATED,
    FakeTransport,
    _money,  # pyright: ignore[reportPrivateUsage]
    _refund,  # pyright: ignore[reportPrivateUsage]
    _usd,  # pyright: ignore[reportPrivateUsage]
)

_DATABASE_ENV = "MONEY_MACHINE_SYNTHETIC_REPLAY_DATABASE"


@dataclass(frozen=True)
class _SaleFixture:
    shop_id: int
    listing_id: int
    created: int

    @property
    def assessment(self) -> SyntheticBuyerAssessment:
        return SyntheticBuyerAssessment(
            shop_id=self.shop_id,
            receipt_id=BUYER_ASSESSMENT.receipt_id,
            transaction_id=BUYER_ASSESSMENT.transaction_id,
            independence=BUYER_ASSESSMENT.independence,
        )

    def cutoff(self, refunds: int) -> datetime:
        return datetime.fromtimestamp(self.created + 30 * (refunds + 1), UTC)


class _ReplayTransport(FakeTransport):
    def __init__(self, fixture: _SaleFixture) -> None:
        super().__init__()
        assessment = fixture.assessment
        self.receipt_path = (
            f"/v3/application/shops/{assessment.shop_id}/receipts/{assessment.receipt_id}"
        )
        updated = fixture.created + (UPDATED - CREATED)
        self.receipt.update(create_timestamp=fixture.created, update_timestamp=updated)
        self.line.update(
            listing_id=fixture.listing_id,
            create_timestamp=fixture.created,
            paid_timestamp=fixture.created + (PAID - CREATED),
        )
        self.payment.update(
            shop_id=fixture.shop_id, create_timestamp=fixture.created, update_timestamp=updated
        )

    async def get(self, request: SalesRequest) -> SalesResponse:
        assert request.path.startswith(self.receipt_path)
        path = BASE + request.path.removeprefix(self.receipt_path)
        return await super().get(replace(request, path=path))


def _snapshot(fixture: _SaleFixture, refunds: int) -> FakeTransport:
    transport = _ReplayTransport(fixture)
    if refunds:
        transport.receipt.update(
            status="partially refunded" if refunds == 1 else "fully refunded",
            update_timestamp=int(fixture.cutoff(refunds).timestamp()),
        )
        partial = _refund()
        _date_refund(partial, fixture.created + 40)
        adjustments = [partial]
        if refunds == 2:
            rest = _refund(adjustment_id=81, merchandise=750, tax=60)
            _date_refund(rest, fixture.created + 70)
            adjustments.insert(0, rest)
        transport.payment.update(
            payment_adjustments=adjustments,
            adjusted_gross=_usd(810 if refunds == 1 else 0),
            update_timestamp=transport.receipt["update_timestamp"],
        )
    return transport


def _date_refund(refund: dict[str, object], timestamp: int) -> None:
    refund.update(create_timestamp=timestamp, update_timestamp=timestamp + 1)
    for item in cast(list[dict[str, object]], refund["payment_adjustment_items"]):
        item.update(created_timestamp=timestamp, updated_timestamp=timestamp + 1)


async def _import(
    sessions: async_sessionmaker[AsyncSession],
    version_id: UUID,
    fixture: _SaleFixture,
    transport: FakeTransport,
    cutoff: datetime,
) -> SaleReplayReceipt | ReplayRefusal:
    async with sessions.begin() as session:
        return await import_simulated_sale(
            session, transport, version_id, buyer_assessment=fixture.assessment, cutoff=cutoff
        )


async def _replay_after_restart(database_url: str, version_id: UUID, fixture: _SaleFixture) -> None:
    paid_cutoff, partial_cutoff, full_cutoff = (fixture.cutoff(refunds) for refunds in range(3))
    engine = create_engine(DatabaseSettings(url=database_url))
    try:
        sessions = create_session_factory(engine)

        async def import_snapshot(
            refunds: int, offset: timedelta = timedelta()
        ) -> SaleReplayReceipt | ReplayRefusal:
            return await _import(
                sessions,
                version_id,
                fixture,
                _snapshot(fixture, refunds),
                fixture.cutoff(refunds) + offset,
            )

        async with sessions() as reader:
            initial = await read_simulated_sale_history(reader, fixture.assessment)
        assert len(initial) == 1
        paid = initial[0]
        assert paid.listing_version_id == version_id
        assert paid.cutoff == paid_cutoff
        assert paid.merchandise == _money(1000)
        assert paid.adjustment_sha256 == ()

        partial = await import_snapshot(1)
        assert isinstance(partial, SaleReplayReceipt)
        assert partial.cutoff == partial_cutoff
        assert partial.merchandise == _money(750)
        full = await import_snapshot(2)
        assert isinstance(full, SaleReplayReceipt)
        assert full.cutoff == full_cutoff
        assert full.merchandise == _money(0)

        assert await import_snapshot(1) == partial
        assert await import_snapshot(0) == paid
        reordered = _snapshot(fixture, 2)
        cast(list[object], reordered.payment["payment_adjustments"]).reverse()
        assert await _import(sessions, version_id, fixture, reordered, full_cutoff) == full
        async with sessions() as reader:
            assert await read_simulated_sale_history(reader, fixture.assessment) == (
                paid,
                partial,
                full,
            )

        assert await import_snapshot(0, timedelta(seconds=1)) == ReplayRefusal(
            ReplayRefusalReason.STALE_CUTOFF
        )

        conflict = _snapshot(fixture, 0)
        conflict.line["listing_id"] = LISTING if fixture.listing_id != LISTING else LISTING + 1
        assert await _import(sessions, version_id, fixture, conflict, paid_cutoff) == ReplayRefusal(
            ReplayRefusalReason.LISTING_MISMATCH
        )
        conflict = _snapshot(fixture, 0)
        conflict.payment["payment_id"] = 51
        assert await _import(sessions, version_id, fixture, conflict, paid_cutoff) == ReplayRefusal(
            ReplayRefusalReason.CONFLICTING_EVIDENCE
        )
        incomplete = _snapshot(fixture, 0)
        incomplete.overrides[BASE + "/transactions"] = {"count": 2, "results": [incomplete.line]}
        refusal = await _import(
            sessions, version_id, fixture, incomplete, full_cutoff + timedelta(seconds=1)
        )
        assert refusal == ReplayRefusal(ReviewRefusalReason.READER_REFUSED, "truncated")
        assert await _import(
            sessions, version_id, fixture, _snapshot(fixture, 0), full_cutoff + timedelta(seconds=1)
        ) == ReplayRefusal(ReplayRefusalReason.CONFLICTING_EVIDENCE)
    finally:
        await engine.dispose()


async def exercise_sale_replay(
    database_url: str,
    version_id: UUID,
    *,
    provider_shop_id: int,
    provider_listing_id: int,
    created: int,
) -> None:
    """Exercise a saved listing version using only synthetic Etsy receipts."""
    fixture = _SaleFixture(provider_shop_id, provider_listing_id, created)
    assessment = fixture.assessment
    engine = create_engine(DatabaseSettings(url=database_url))
    try:
        sessions = create_session_factory(engine)
        cutoff = fixture.cutoff(0)
        paid = await _import(sessions, version_id, fixture, _snapshot(fixture, 0), cutoff)
        assert isinstance(paid, SaleReplayReceipt)
        assert paid.merchandise == _money(1000)
        assert await _import(sessions, version_id, fixture, _snapshot(fixture, 0), cutoff) == paid
        async with sessions() as reader:
            assert await read_simulated_sale_history(reader, assessment) == (paid,)
    finally:
        await engine.dispose()

    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        __name__,
        str(version_id),
        str(provider_shop_id),
        str(provider_listing_id),
        str(created),
        env={**os.environ, _DATABASE_ENV: database_url},
    )
    assert await process.wait() == 0

    independent = create_engine(DatabaseSettings(url=database_url))
    try:
        async with create_session_factory(independent)() as session:
            history = await read_simulated_sale_history(session, assessment)
            assert len(history) == 3
            assert history[0] == paid
            assert all(item.listing_version_id == version_id for item in history)
            assert all(item.purchase_sha256 == paid.purchase_sha256 for item in history)
            assert [len(item.adjustment_sha256) for item in history] == [0, 1, 2]
            assert len({item.evidence_id for item in history}) == 3
            assert [item.cutoff for item in history] == [fixture.cutoff(i) for i in range(3)]
            assert all(
                item.mode == "simulation" and not item.real_revenue_proven for item in history
            )
            assert [item.merchandise for item in history] == [_money(1000), _money(750), _money(0)]
            rows = await session.execute(
                select(
                    t.EvidenceReference.id,
                    t.EvidenceReference.observed_at,
                    t.EvidenceReference.sha256,
                    t.EvidenceReference.source_reference,
                )
                .where(t.EvidenceReference.owner_id == version_id)
                .order_by(t.EvidenceReference.observed_at)
            )
            subject = (
                f"simulation://etsy/{provider_shop_id}/{assessment.receipt_id}/"
                f"{assessment.transaction_id}"
            )
            assert rows.all() == [
                (
                    item.evidence_id,
                    item.cutoff,
                    item.observation_sha256,
                    f"{subject}/{item.cutoff.isoformat()}",
                )
                for item in history
            ]
    finally:
        await independent.dispose()


async def test_simulated_sale_replay_after_restart(
    migrated_url: str, session: AsyncSession, delivery: SimulatedDeliveryPackage
) -> None:
    shop_id = await session.scalar(
        select(t.EtsyListing.shop_id).where(t.EtsyListing.id == delivery.identity.listing_id)
    )
    assert shop_id is not None
    await session.execute(
        update(t.Shop).where(t.Shop.id == shop_id).values(provider_shop_id=str(SHOP))
    )
    await session.execute(
        update(t.EtsyListing)
        .where(t.EtsyListing.id == delivery.identity.listing_id)
        .values(provider_listing_id=str(LISTING))
    )
    await session.commit()
    await exercise_sale_replay(
        migrated_url,
        delivery.identity.listing_version_id,
        provider_shop_id=SHOP,
        provider_listing_id=LISTING,
        created=CREATED,
    )


if __name__ == "__main__":
    _, version_id, shop_id, listing_id, created = sys.argv
    asyncio.run(
        _replay_after_restart(
            os.environ[_DATABASE_ENV],
            UUID(version_id),
            _SaleFixture(int(shop_id), int(listing_id), int(created)),
        )
    )
