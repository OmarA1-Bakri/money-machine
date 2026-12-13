"""Exercise receipt review through the real reader with API-shaped fixtures."""

from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from typing import cast
from unittest.mock import AsyncMock

import pytest

from money_machine.application.etsy_sale_review import (
    ReviewRefusalReason,
    SimulatedSaleRefusal,
    SimulatedSaleReview,
    SyntheticBuyerAssessment,
    review_etsy_sale,
)
from money_machine.domain.services.sale_reconciliation import (
    BuyerIndependence,
    Money,
    RefusalReason,
)
from money_machine.integrations.etsy.sales_reader import (
    EtsySalesReader,
    SalesRequest,
    SalesResponse,
)

SHOP, RECEIPT, TRANSACTION, LISTING, PAYMENT = 10, 20, 30, 40, 50
BUYER, SELLER = 60, 70
CREATED = 1_767_225_600
PAID = CREATED + 10
REFUNDED = CREATED + 20
UPDATED = CREATED + 30
CUTOFF = datetime.fromtimestamp(UPDATED, timezone(timedelta(hours=7)))
BASE = f"/v3/application/shops/{SHOP}/receipts/{RECEIPT}"


def _usd(amount: int) -> dict[str, object]:
    return {"amount": amount, "divisor": 100, "currency_code": "USD"}


def _money(amount: int) -> Money:
    return Money(amount=amount, divisor=100, currency_code="USD")


def _page(*rows: Mapping[str, object]) -> dict[str, object]:
    return {"count": len(rows), "results": list(rows)}


def _refund(
    *,
    adjustment_id: int = 80,
    merchandise: int = 250,
    tax: int = 20,
) -> dict[str, object]:
    return {
        "payment_adjustment_id": adjustment_id,
        "payment_id": PAYMENT,
        "status": "completed",
        "is_success": True,
        "total_adjustment_amount": merchandise + tax,
        "create_timestamp": REFUNDED,
        "update_timestamp": REFUNDED + 1,
        "payment_adjustment_items": [
            {
                "payment_adjustment_id": adjustment_id,
                "payment_adjustment_item_id": adjustment_id * 10 + index,
                "adjustment_type": kind,
                "created_timestamp": REFUNDED,
                "updated_timestamp": REFUNDED + 1,
                "amount": amount,
                "shop_amount": amount,
                "transaction_id": TRANSACTION,
            }
            for index, (kind, amount) in enumerate((("refund", merchandise), ("tax", tax)))
        ],
    }


class FakeTransport:
    def __init__(self) -> None:
        self.calls: list[SalesRequest] = []
        self.receipt: dict[str, object] = {
            "receipt_id": RECEIPT,
            "receipt_type": 0,
            "seller_user_id": SELLER,
            "buyer_user_id": BUYER,
            "is_paid": True,
            "status": "paid",
            "create_timestamp": CREATED,
            "update_timestamp": UPDATED,
            "total_price": _usd(1200),
            "discount_amt": _usd(200),
            "subtotal": _usd(1000),
            "total_tax_cost": _usd(80),
            "total_shipping_cost": _usd(0),
            "total_vat_cost": _usd(0),
            "grandtotal": _usd(1080),
        }
        self.line: dict[str, object] = {
            "transaction_id": TRANSACTION,
            "receipt_id": RECEIPT,
            "seller_user_id": SELLER,
            "buyer_user_id": BUYER,
            "listing_id": LISTING,
            "transaction_type": "listing",
            "is_digital": True,
            "quantity": 1,
            "price": _usd(1200),
            "create_timestamp": CREATED,
            "paid_timestamp": PAID,
        }
        self.payment: dict[str, object] = {
            "payment_id": PAYMENT,
            "shop_id": SHOP,
            "receipt_id": RECEIPT,
            "buyer_user_id": BUYER,
            "status": "settled",
            "currency": "USD",
            "shop_currency": "USD",
            "amount_gross": _usd(1080),
            "adjusted_gross": _usd(1080),
            "create_timestamp": CREATED,
            "update_timestamp": UPDATED,
            "payment_adjustments": [],
        }
        self.overrides: dict[str, Mapping[str, object]] = {}

    async def get(self, request: SalesRequest) -> SalesResponse:
        self.calls.append(request)
        assert request.method == "GET"
        bodies = {
            BASE: self.receipt,
            BASE + "/transactions": _page(self.line),
            BASE + "/payments": _page(self.payment),
        }
        return SalesResponse(
            status=200, body=self.overrides.get(request.path, bodies[request.path])
        )


BUYER_ASSESSMENT = SyntheticBuyerAssessment(
    shop_id=SHOP,
    receipt_id=RECEIPT,
    transaction_id=TRANSACTION,
    independence=BuyerIndependence.INDEPENDENT,
)


async def _review(
    transport: FakeTransport,
    assessment: SyntheticBuyerAssessment | None = BUYER_ASSESSMENT,
) -> SimulatedSaleReview | SimulatedSaleRefusal:
    return await review_etsy_sale(
        EtsySalesReader(transport, mode="simulation"),
        SHOP,
        RECEIPT,
        cutoff=CUTOFF,
        buyer_assessment=assessment,
    )


async def test_paid_single_line_has_purchase_identity_and_repeat_is_identical() -> None:
    transport = FakeTransport()
    result = await _review(transport)

    assert isinstance(result, SimulatedSaleReview)
    assert result.mode == "simulation"
    assert result.purchase_at == datetime.fromtimestamp(CREATED, UTC)
    assert result.line.cutoff.tzinfo is UTC
    assert (result.line.shop_id, result.line.receipt_id) == (SHOP, RECEIPT)
    assert (result.line.transaction_id, result.line.listing_id) == (TRANSACTION, LISTING)
    assert result.line.payment_id == PAYMENT
    assert result.line.merchandise == _money(1000)
    assert result.line.paid_gross == _money(1080)
    assert await _review(transport) == result
    assert [call.path for call in transport.calls] == [
        BASE,
        BASE + "/transactions",
        BASE + "/payments",
    ] * 2


async def test_partial_and_full_refunds_reconcile_in_either_order() -> None:
    transport = FakeTransport()
    partial = _refund()
    rest = _refund(adjustment_id=81, merchandise=750, tax=60)
    transport.receipt["status"] = "partially refunded"
    transport.payment.update(payment_adjustments=[partial], adjusted_gross=_usd(810))

    result = await _review(transport)

    assert isinstance(result, SimulatedSaleReview)
    assert result.line.merchandise == _money(750)
    assert result.line.adjusted_gross == _money(810)
    assert result.line.adjustment_item_ids == (800, 801)
    assert await _review(transport) == result

    transport.receipt["status"] = "fully refunded"
    transport.payment.update(payment_adjustments=[rest, partial], adjusted_gross=_usd(0))
    full = await _review(transport)
    assert isinstance(full, SimulatedSaleRefusal)
    assert full.reason is RefusalReason.NO_QUALIFYING_SALE
    transport.payment["payment_adjustments"] = [partial, rest]
    assert await _review(transport) == full


@pytest.mark.parametrize(
    ("shop", "receipt", "line", "independence"),
    [
        (SHOP + 1, RECEIPT, TRANSACTION, BuyerIndependence.INDEPENDENT),
        (SHOP, RECEIPT + 1, TRANSACTION, BuyerIndependence.INDEPENDENT),
        (SHOP, RECEIPT, TRANSACTION + 1, BuyerIndependence.INDEPENDENT),
        (SHOP, RECEIPT, TRANSACTION, BuyerIndependence.TEST),
        (SHOP, RECEIPT, TRANSACTION, BuyerIndependence.SELF),
        (SHOP, RECEIPT, TRANSACTION, BuyerIndependence.UNKNOWN),
    ],
)
async def test_buyer_assessment_must_be_independent_and_scoped(
    shop: int, receipt: int, line: int, independence: BuyerIndependence
) -> None:
    assessment = SyntheticBuyerAssessment(
        shop_id=shop, receipt_id=receipt, transaction_id=line, independence=independence
    )
    result = await _review(FakeTransport(), assessment)
    assert isinstance(result, SimulatedSaleRefusal)
    assert result.mode == "simulation"
    assert result.reason is RefusalReason.BUYER_NOT_INDEPENDENT


async def test_omitting_a_buyer_assessment_fails_closed() -> None:
    result = await review_etsy_sale(
        EtsySalesReader(FakeTransport(), mode="simulation"), SHOP, RECEIPT, cutoff=CUTOFF
    )
    assert isinstance(result, SimulatedSaleRefusal)
    assert result.reason is RefusalReason.BUYER_NOT_INDEPENDENT


async def test_boolean_buyer_assessment_is_refused() -> None:
    result = await _review(FakeTransport(), cast(SyntheticBuyerAssessment, True))
    assert isinstance(result, SimulatedSaleRefusal)
    assert result.reason is RefusalReason.BUYER_NOT_INDEPENDENT


async def test_self_purchase_cannot_be_overridden() -> None:
    transport = FakeTransport()
    for row in (transport.receipt, transport.line, transport.payment):
        row["buyer_user_id"] = SELLER

    result = await _review(transport)

    assert isinstance(result, SimulatedSaleRefusal)
    assert result.reason is RefusalReason.BUYER_NOT_INDEPENDENT


@pytest.mark.parametrize(
    ("row", "field", "value", "reason"),
    [
        ("receipt", "status", "open", ReviewRefusalReason.UNSUPPORTED_RECEIPT),
        ("receipt", "status", "fully refunded", ReviewRefusalReason.INCONSISTENT_STATUS),
        ("receipt", "is_paid", False, RefusalReason.RECEIPT_NOT_PAID),
        ("receipt", "total_vat_cost", _usd(5), ReviewRefusalReason.UNSUPPORTED_RECEIPT),
        ("receipt", "total_shipping_cost", _usd(5), ReviewRefusalReason.UNSUPPORTED_RECEIPT),
        ("receipt", "subtotal", _usd(999), RefusalReason.TOTAL_MISMATCH),
        ("line", "paid_timestamp", None, RefusalReason.MISSING_PAYMENT_TIME),
        ("line", "transaction_type", "unknown", ReviewRefusalReason.UNSUPPORTED_LINE),
        ("line", "quantity", 0, RefusalReason.INVALID_AMOUNT),
        ("line", "is_digital", False, RefusalReason.NON_DIGITAL_LINE),
        ("line", "paid_timestamp", CREATED - 1, ReviewRefusalReason.INCONSISTENT_TIMELINE),
        ("payment", "status", "mystery", ReviewRefusalReason.UNSUPPORTED_PAYMENT),
        ("payment", "status", "disputed", RefusalReason.PAYMENT_DISPUTED),
        ("payment", "adjusted_gross", None, ReviewRefusalReason.UNSUPPORTED_PAYMENT),
        ("payment", "adjusted_gross", _usd(1079), RefusalReason.TOTAL_MISMATCH),
        ("payment", "shop_currency", "EUR", RefusalReason.CURRENCY_MISMATCH),
        ("payment", "currency", "EUR", ReviewRefusalReason.READER_REFUSED),
        ("payment", "shop_id", SHOP + 1, ReviewRefusalReason.READER_REFUSED),
        ("payment", "update_timestamp", UPDATED + 1, ReviewRefusalReason.INCONSISTENT_TIMELINE),
    ],
)
async def test_inconsistent_or_unsupported_sale_is_refused(
    row: str, field: str, value: object, reason: ReviewRefusalReason | RefusalReason
) -> None:
    transport = FakeTransport()
    rows = {"receipt": transport.receipt, "line": transport.line, "payment": transport.payment}
    rows[row][field] = value

    result = await _review(transport)

    assert isinstance(result, SimulatedSaleRefusal)
    assert result.reason is reason


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("status", "chargeback", RefusalReason.ADJUSTMENT_NOT_SETTLED),
        ("is_success", False, RefusalReason.ADJUSTMENT_NOT_SETTLED),
        ("total_adjustment_amount", 271, RefusalReason.TOTAL_MISMATCH),
        ("payment_adjustment_items", [], RefusalReason.UNMAPPED_ADJUSTMENT),
        ("create_timestamp", UPDATED + 1, ReviewRefusalReason.READER_REFUSED),
        ("create_timestamp", PAID - 1, RefusalReason.ADJUSTMENT_BEFORE_PAYMENT),
    ],
)
async def test_unsettled_or_inconsistent_adjustment_parent_is_refused(
    field: str, value: object, reason: ReviewRefusalReason | RefusalReason
) -> None:
    transport = FakeTransport()
    refund = _refund()
    refund[field] = value
    transport.payment.update(payment_adjustments=[refund], adjusted_gross=_usd(810))

    result = await _review(transport)

    assert isinstance(result, SimulatedSaleRefusal)
    assert result.reason is reason


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("adjustment_type", "fee", RefusalReason.UNMAPPED_ADJUSTMENT),
        ("adjustment_type", None, RefusalReason.UNMAPPED_ADJUSTMENT),
        ("transaction_id", None, RefusalReason.UNASSIGNED_ADJUSTMENT),
        ("transaction_id", TRANSACTION + 1, RefusalReason.REFERENCE_MISMATCH),
        ("shop_amount", 249, RefusalReason.TOTAL_MISMATCH),
        ("amount", -250, RefusalReason.INVALID_AMOUNT),
    ],
)
async def test_unallocated_or_unmapped_adjustment_item_is_refused(
    field: str, value: object, reason: RefusalReason
) -> None:
    transport = FakeTransport()
    refund = _refund()
    items = cast(list[dict[str, object]], refund["payment_adjustment_items"])
    items[0][field] = value
    transport.payment.update(payment_adjustments=[refund], adjusted_gross=_usd(810))

    result = await _review(transport)

    assert isinstance(result, SimulatedSaleRefusal)
    assert result.reason is reason


@pytest.mark.parametrize("case", ["missing page", "multiple lines", "conflicting payment"])
async def test_incomplete_or_ambiguous_reads_are_refused(case: str) -> None:
    transport = FakeTransport()
    if case == "missing page":
        transport.overrides[BASE + "/transactions"] = {"count": 2, "results": [transport.line]}
    elif case == "multiple lines":
        transport.overrides[BASE + "/transactions"] = _page(
            transport.line, transport.line | {"transaction_id": TRANSACTION + 1}
        )
    else:
        transport.overrides[BASE + "/payments"] = _page(
            transport.payment, transport.payment | {"amount_gross": _usd(1000)}
        )

    result = await _review(transport)

    assert isinstance(result, SimulatedSaleRefusal)
    assert result.reason is (
        RefusalReason.MULTIPLE_TRANSACTIONS
        if case == "multiple lines"
        else ReviewRefusalReason.READER_REFUSED
    )


async def test_conflicting_adjustment_id_is_refused() -> None:
    transport = FakeTransport()
    transport.payment["payment_adjustments"] = [_refund(), _refund(merchandise=260)]

    result = await _review(transport)

    assert isinstance(result, SimulatedSaleRefusal)
    assert result.reason is ReviewRefusalReason.READER_REFUSED
    assert result.reader_code == "duplicate"


@pytest.mark.parametrize("target", ["parent", "item"])
@pytest.mark.parametrize("seconds_after_cutoff", [-1, 0, 1])
async def test_adjustment_current_state_requires_update_evidence_by_cutoff(
    target: str, seconds_after_cutoff: int
) -> None:
    transport = FakeTransport()
    refund = _refund()
    items = cast(list[dict[str, object]], refund["payment_adjustment_items"])
    update = UPDATED + seconds_after_cutoff
    if target == "parent":
        refund["update_timestamp"] = update
    else:
        items[0]["updated_timestamp"] = update
    transport.payment.update(payment_adjustments=[refund], adjusted_gross=_usd(810))

    result = await _review(transport)

    if seconds_after_cutoff <= 0:
        assert isinstance(result, SimulatedSaleReview)
    else:
        assert isinstance(result, SimulatedSaleRefusal)
        assert result.reason is ReviewRefusalReason.READER_REFUSED
        assert result.reader_code == "timestamp"


@pytest.mark.parametrize("target", ["parent", "item"])
async def test_mapper_refuses_adjustment_observed_after_cutoff(
    target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    transport = FakeTransport()
    transport.payment.update(payment_adjustments=[_refund()], adjusted_gross=_usd(810))
    reader = EtsySalesReader(transport, mode="simulation")
    reading = await reader.read_receipt(SHOP, RECEIPT)
    (adjustment,) = reading.payment.adjustments
    after_cutoff = CUTOFF + timedelta(seconds=1)
    if target == "parent":
        adjustment = replace(adjustment, updated_at=after_cutoff)
    else:
        first, *rest = adjustment.items
        adjustment = replace(adjustment, items=(replace(first, updated_at=after_cutoff), *rest))
    payment = replace(reading.payment, adjustments=(adjustment,))
    monkeypatch.setattr(
        reader, "read_receipt", AsyncMock(return_value=replace(reading, payment=payment))
    )

    result = await review_etsy_sale(
        reader, SHOP, RECEIPT, cutoff=CUTOFF, buyer_assessment=BUYER_ASSESSMENT
    )

    assert isinstance(result, SimulatedSaleRefusal)
    assert result.reason is ReviewRefusalReason.INCONSISTENT_TIMELINE
