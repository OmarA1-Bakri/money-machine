"""Review one simulated Etsy receipt using the sale reconciliation service.

Only the synthetic fixture vocabulary is mapped here. Receipt type 0 and
transaction type ``listing`` describe the supported fixture. Payment ``settled``
maps to paid, and known negative states can only yield refusals. A completed,
successful adjustment and its items require update evidence by the cutoff. Positive
item amounts of type ``refund`` and ``tax`` reverse merchandise and tax,
respectively. Each item must name the line, agree in payment and shop units,
and contribute to its parent's total. VAT, shipping, and conversion are out
of scope. These mappings assume common minor units only within the fixture.

The receipt and payment snapshots must have update timestamps at or before the
cutoff. Later updates are refused because this reader cannot reconstruct
historical payment or receipt state. The transaction creation
instant binds a publication lookup. Its separate paid timestamp establishes
the payment timeline. The review is stateless and always labeled simulation.
"""

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Literal

from money_machine.domain.models._base import ContractModel, PositiveInt, normalize_utc
from money_machine.domain.services.sale_reconciliation import (
    AdjustmentKind,
    AdjustmentObservation,
    AdjustmentStatus,
    BuyerIndependence,
    LineKind,
    Money,
    PaymentObservation,
    PaymentStatus,
    ReceiptObservation,
    ReconciledLine,
    ReconciliationRefusal,
    RefusalReason,
    SaleEvidence,
    TransactionObservation,
    reconcile_sale,
)
from money_machine.integrations.etsy import sales_reader


class SyntheticBuyerAssessment(ContractModel):
    """Separate test evidence about the buyer for one exact receipt line."""

    shop_id: PositiveInt
    receipt_id: PositiveInt
    transaction_id: PositiveInt
    independence: BuyerIndependence


class ReviewRefusalReason(StrEnum):
    """Reasons specific to the reader and fixture mapping."""

    READER_REFUSED = "READER_REFUSED"
    UNSUPPORTED_RECEIPT = "UNSUPPORTED_RECEIPT"
    UNSUPPORTED_LINE = "UNSUPPORTED_LINE"
    UNSUPPORTED_PAYMENT = "UNSUPPORTED_PAYMENT"
    INCONSISTENT_STATUS = "INCONSISTENT_STATUS"
    INCONSISTENT_TIMELINE = "INCONSISTENT_TIMELINE"


@dataclass(frozen=True, slots=True)
class SimulatedSaleReview:
    """Positive simulated merchandise and identifiers for an attribution query."""

    line: ReconciledLine
    mode: Literal["simulation"] = field(default="simulation", init=False)

    @property
    def purchase_at(self) -> datetime:
        """The order-line creation instant used to look up the publication interval."""
        return self.line.transaction_created_at


@dataclass(frozen=True, slots=True)
class SimulatedSaleRefusal:
    """A refusal without amounts or purchase identifiers."""

    reason: ReviewRefusalReason | RefusalReason
    reader_code: str | None = None
    mode: Literal["simulation"] = field(default="simulation", init=False)


_PAYMENT_STATUSES = {
    "settled": PaymentStatus.PAID,
    "unpaid": PaymentStatus.UNPAID,
    "pending": PaymentStatus.PENDING,
    "canceled": PaymentStatus.CANCELLED,
    "disputed": PaymentStatus.DISPUTED,
}
_ADJUSTMENT_KINDS = {"refund": AdjustmentKind.MERCHANDISE, "tax": AdjustmentKind.TAX}


class _MappingRefusal(Exception):
    def __init__(self, reason: ReviewRefusalReason | RefusalReason) -> None:
        self.reason = reason
        super().__init__(reason)


async def review_etsy_sale(
    reader: sales_reader.EtsySalesReader,
    shop_id: int,
    receipt_id: int,
    *,
    cutoff: datetime,
    buyer_assessment: SyntheticBuyerAssessment | None = None,
) -> SimulatedSaleReview | SimulatedSaleRefusal:
    """Read and reconcile one receipt with a timezone-aware cutoff.

    A fixture assessment may qualify an UNKNOWN buyer for this exercise only.
    A SELF buyer always fails. Each call reviews one complete reader snapshot.
    """
    cutoff = normalize_utc(cutoff)
    try:
        reading = await reader.read_receipt(shop_id, receipt_id)
    except sales_reader.EtsySalesRefused as error:
        return SimulatedSaleRefusal(ReviewRefusalReason.READER_REFUSED, reader_code=error.code)

    try:
        evidence = _normalize(reading, cutoff, buyer_assessment)
    except _MappingRefusal as error:
        return SimulatedSaleRefusal(error.reason)

    result = reconcile_sale(evidence, cutoff=cutoff)
    if isinstance(result, ReconciliationRefusal):
        return SimulatedSaleRefusal(result.reason)
    return SimulatedSaleReview(result)


def _normalize(
    reading: sales_reader.ReceiptObservation,
    cutoff: datetime,
    assessment: SyntheticBuyerAssessment | None,
) -> SaleEvidence:
    if len(reading.lines) != 1:
        raise _MappingRefusal(RefusalReason.MULTIPLE_TRANSACTIONS)
    line = reading.lines[0]
    if (
        reading.buyer_independence is not BuyerIndependence.UNKNOWN
        or not isinstance(assessment, SyntheticBuyerAssessment)
        or assessment.independence is not BuyerIndependence.INDEPENDENT
        or (assessment.shop_id, assessment.receipt_id, assessment.transaction_id)
        != (reading.shop_id, reading.receipt_id, line.transaction_id)
    ):
        raise _MappingRefusal(RefusalReason.BUYER_NOT_INDEPENDENT)
    totals = reading.totals
    if (
        reading.receipt_type != 0
        or totals.total_vat_cost.amount
        or totals.total_shipping_cost.amount
    ):
        raise _MappingRefusal(ReviewRefusalReason.UNSUPPORTED_RECEIPT)
    if reading.status not in {
        "paid",
        "completed",
        "canceled",
        "partially refunded",
        "fully refunded",
    }:
        raise _MappingRefusal(ReviewRefusalReason.UNSUPPORTED_RECEIPT)
    if line.transaction_type != "listing":
        raise _MappingRefusal(ReviewRefusalReason.UNSUPPORTED_LINE)
    if line.quantity == 0:
        raise _MappingRefusal(RefusalReason.INVALID_AMOUNT)

    payment = reading.payment
    payment_status = _PAYMENT_STATUSES.get(payment.status)
    adjusted_gross = payment.adjusted_gross
    if payment_status is None or adjusted_gross is None:
        raise _MappingRefusal(ReviewRefusalReason.UNSUPPORTED_PAYMENT)
    if payment.shop_currency != payment.currency:
        raise _MappingRefusal(RefusalReason.CURRENCY_MISMATCH)
    if (reading.status == "fully refunded" and adjusted_gross.amount != 0) or (
        reading.status == "partially refunded"
        and not 0 < adjusted_gross.amount < payment.amount_gross.amount
    ):
        raise _MappingRefusal(ReviewRefusalReason.INCONSISTENT_STATUS)
    if (
        not reading.created_at <= line.created_at <= reading.updated_at <= cutoff
        or not reading.created_at <= payment.created_at <= payment.updated_at <= cutoff
        or (
            line.paid_at is not None
            and not payment.created_at
            <= line.paid_at
            <= min(reading.updated_at, payment.updated_at)
        )
    ):
        raise _MappingRefusal(ReviewRefusalReason.INCONSISTENT_TIMELINE)

    return SaleEvidence(
        pages_complete=True,
        receipts=(
            ReceiptObservation(
                shop_id=reading.shop_id,
                receipt_id=reading.receipt_id,
                buyer=assessment.independence,
                paid=reading.is_paid,
                cancelled=reading.status == "canceled",
                total_price=totals.total_price,
                discount=totals.discount_amt,
                subtotal=totals.subtotal,
                tax=totals.total_tax_cost,
                shipping=totals.total_shipping_cost,
                grandtotal=totals.grandtotal,
            ),
        ),
        transactions=(
            TransactionObservation(
                shop_id=reading.shop_id,
                receipt_id=reading.receipt_id,
                transaction_id=line.transaction_id,
                listing_id=line.listing_id,
                created_at=line.created_at,
                kind=LineKind.DIGITAL if line.is_digital else LineKind.PHYSICAL,
                quantity=line.quantity,
                price=line.price,
            ),
        ),
        payments=(
            PaymentObservation(
                shop_id=reading.shop_id,
                receipt_id=reading.receipt_id,
                payment_id=payment.payment_id,
                paid_at=line.paid_at,
                status=payment_status,
                amount_gross=payment.amount_gross,
                adjusted_gross=adjusted_gross,
            ),
        ),
        adjustments=_normalize_adjustments(reading, cutoff),
    )


def _normalize_adjustments(
    reading: sales_reader.ReceiptObservation,
    cutoff: datetime,
) -> tuple[AdjustmentObservation, ...]:
    payment = reading.payment
    paid_at = reading.lines[0].paid_at
    latest = min(payment.updated_at, cutoff)
    normalized: list[AdjustmentObservation] = []
    for parent in payment.adjustments:
        if parent.status != "completed" or not parent.is_success:
            raise _MappingRefusal(RefusalReason.ADJUSTMENT_NOT_SETTLED)
        if not payment.created_at <= parent.created_at <= parent.updated_at <= latest:
            raise _MappingRefusal(ReviewRefusalReason.INCONSISTENT_TIMELINE)
        if paid_at is not None and parent.created_at < paid_at:
            raise _MappingRefusal(RefusalReason.ADJUSTMENT_BEFORE_PAYMENT)
        if not parent.items:
            raise _MappingRefusal(RefusalReason.UNMAPPED_ADJUSTMENT)

        total = 0
        for item in parent.items:
            if not parent.created_at <= item.created_at <= item.updated_at <= latest:
                raise _MappingRefusal(ReviewRefusalReason.INCONSISTENT_TIMELINE)
            kind = _ADJUSTMENT_KINDS.get(item.adjustment_type or "")
            if kind is None:
                raise _MappingRefusal(RefusalReason.UNMAPPED_ADJUSTMENT)
            if item.amount <= 0:
                raise _MappingRefusal(RefusalReason.INVALID_AMOUNT)
            if item.shop_amount != item.amount:
                raise _MappingRefusal(RefusalReason.TOTAL_MISMATCH)
            total += item.amount
            normalized.append(
                AdjustmentObservation(
                    shop_id=reading.shop_id,
                    receipt_id=reading.receipt_id,
                    payment_id=parent.payment_id,
                    adjustment_item_id=item.payment_adjustment_item_id,
                    transaction_id=item.transaction_id,
                    kind=kind,
                    status=AdjustmentStatus.SUCCESS,
                    amount=Money(
                        amount=item.amount,
                        divisor=payment.amount_gross.divisor,
                        currency_code=item.amount_currency,
                    ),
                    effective_at=max(parent.updated_at, item.updated_at),
                )
            )
        if parent.total_amount != total:
            raise _MappingRefusal(RefusalReason.TOTAL_MISMATCH)

    return tuple(normalized)
