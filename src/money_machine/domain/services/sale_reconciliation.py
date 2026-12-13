"""Deterministic reconciliation for one paid digital sale line.

The service consumes typed, normalized provider observations. It deduplicates
overlapping page reads, refuses conflicting, incomplete or unsettled evidence,
separates merchandise from tax and shipping, applies successful adjustments
through a UTC cutoff, and returns the reconciled merchandise amount with the
listing, transaction and payment identifiers that support it. The transaction
time and payment time form an inclusive timeline ending at the cutoff, and the
provider-reported adjusted gross must agree with the derived total.

A reconciled result is arithmetic evidence for the supplied observations only.
It does not establish publication attribution, provider authenticity or a
genuine customer payment, and it must not be promoted to a proof verdict.
"""

from collections.abc import Callable, Hashable, Iterable
from datetime import datetime
from enum import StrEnum

from money_machine.domain.models._base import (
    ContractModel,
    CurrencyCode,
    PositiveInt,
    UtcDatetime,
    normalize_utc,
)


class Money(ContractModel):
    """Exact amount in minor units with an explicit divisor and currency."""

    amount: int
    divisor: PositiveInt
    currency_code: CurrencyCode


class BuyerIndependence(StrEnum):
    """Normalized relationship between the buyer and the seller."""

    INDEPENDENT = "INDEPENDENT"
    SELF = "SELF"
    TEST = "TEST"
    UNKNOWN = "UNKNOWN"


class LineKind(StrEnum):
    """Normalized transaction line kind."""

    DIGITAL = "DIGITAL"
    PHYSICAL = "PHYSICAL"


class PaymentStatus(StrEnum):
    """Normalized payment lifecycle state."""

    PAID = "PAID"
    UNPAID = "UNPAID"
    PENDING = "PENDING"
    CANCELLED = "CANCELLED"
    DISPUTED = "DISPUTED"


class AdjustmentKind(StrEnum):
    """Normalized payment adjustment component."""

    MERCHANDISE = "MERCHANDISE"
    TAX = "TAX"
    SHIPPING = "SHIPPING"
    OTHER = "OTHER"


class AdjustmentStatus(StrEnum):
    """Normalized payment adjustment settlement state."""

    SUCCESS = "SUCCESS"
    PENDING = "PENDING"
    FAILED = "FAILED"


class ReceiptObservation(ContractModel):
    """One normalized shop receipt for a single-order evidence set."""

    shop_id: PositiveInt
    receipt_id: PositiveInt
    buyer: BuyerIndependence
    paid: bool
    cancelled: bool
    total_price: Money
    discount: Money
    subtotal: Money
    tax: Money
    shipping: Money
    grandtotal: Money


class TransactionObservation(ContractModel):
    """One normalized receipt line."""

    shop_id: PositiveInt
    receipt_id: PositiveInt
    transaction_id: PositiveInt
    listing_id: PositiveInt
    created_at: UtcDatetime
    kind: LineKind
    quantity: PositiveInt
    price: Money


class PaymentObservation(ContractModel):
    """One normalized payment for a receipt."""

    shop_id: PositiveInt
    receipt_id: PositiveInt
    payment_id: PositiveInt
    status: PaymentStatus
    amount_gross: Money
    adjusted_gross: Money
    paid_at: UtcDatetime | None


class AdjustmentObservation(ContractModel):
    """One normalized payment adjustment item."""

    shop_id: PositiveInt
    receipt_id: PositiveInt
    payment_id: PositiveInt
    adjustment_item_id: PositiveInt
    transaction_id: PositiveInt | None
    kind: AdjustmentKind
    status: AdjustmentStatus
    amount: Money
    effective_at: UtcDatetime


class SaleEvidence(ContractModel):
    """Observations from one or more provider page reads through a cutoff."""

    pages_complete: bool
    receipts: tuple[ReceiptObservation, ...] = ()
    transactions: tuple[TransactionObservation, ...] = ()
    payments: tuple[PaymentObservation, ...] = ()
    adjustments: tuple[AdjustmentObservation, ...] = ()


class RefusalReason(StrEnum):
    """Why the observations cannot support a reconciled merchandise amount."""

    INCOMPLETE_PAGES = "INCOMPLETE_PAGES"
    NO_RECEIPT = "NO_RECEIPT"
    MULTIPLE_RECEIPTS = "MULTIPLE_RECEIPTS"
    SHOP_MISMATCH = "SHOP_MISMATCH"
    CURRENCY_MISMATCH = "CURRENCY_MISMATCH"
    DIVISOR_MISMATCH = "DIVISOR_MISMATCH"
    CONFLICTING_OBSERVATION = "CONFLICTING_OBSERVATION"
    NO_TRANSACTION = "NO_TRANSACTION"
    MULTIPLE_TRANSACTIONS = "MULTIPLE_TRANSACTIONS"
    NON_DIGITAL_LINE = "NON_DIGITAL_LINE"
    NO_PAYMENT = "NO_PAYMENT"
    MULTIPLE_PAYMENTS = "MULTIPLE_PAYMENTS"
    RECEIPT_NOT_PAID = "RECEIPT_NOT_PAID"
    RECEIPT_CANCELLED = "RECEIPT_CANCELLED"
    PAYMENT_NOT_PAID = "PAYMENT_NOT_PAID"
    PAYMENT_CANCELLED = "PAYMENT_CANCELLED"
    PAYMENT_DISPUTED = "PAYMENT_DISPUTED"
    MISSING_PAYMENT_TIME = "MISSING_PAYMENT_TIME"
    PAYMENT_AFTER_CUTOFF = "PAYMENT_AFTER_CUTOFF"
    TRANSACTION_AFTER_PAYMENT = "TRANSACTION_AFTER_PAYMENT"
    BUYER_NOT_INDEPENDENT = "BUYER_NOT_INDEPENDENT"
    REFERENCE_MISMATCH = "REFERENCE_MISMATCH"
    UNASSIGNED_ADJUSTMENT = "UNASSIGNED_ADJUSTMENT"
    UNMAPPED_ADJUSTMENT = "UNMAPPED_ADJUSTMENT"
    ADJUSTMENT_NOT_SETTLED = "ADJUSTMENT_NOT_SETTLED"
    ADJUSTMENT_BEFORE_PAYMENT = "ADJUSTMENT_BEFORE_PAYMENT"
    INVALID_AMOUNT = "INVALID_AMOUNT"
    TOTAL_MISMATCH = "TOTAL_MISMATCH"
    EXCESSIVE_ADJUSTMENT = "EXCESSIVE_ADJUSTMENT"
    NO_QUALIFYING_SALE = "NO_QUALIFYING_SALE"


class ReconciledLine(ContractModel):
    """Reconciled merchandise for one line after mapped adjustments.

    ``merchandise`` excludes tax and shipping. ``paid_gross`` is the payment
    gross before adjustments and ``adjusted_gross`` is that gross less every
    successful mapped adjustment. ``listing_id`` and ``transaction_created_at``
    are returned so a separate attribution step can bind the line to one
    publication interval. These amounts are not a proof verdict.
    """

    shop_id: PositiveInt
    receipt_id: PositiveInt
    transaction_id: PositiveInt
    listing_id: PositiveInt
    transaction_created_at: UtcDatetime
    payment_id: PositiveInt
    adjustment_item_ids: tuple[PositiveInt, ...]
    merchandise: Money
    paid_gross: Money
    adjusted_gross: Money
    cutoff: UtcDatetime


class ReconciliationRefusal(ContractModel):
    """The observations cannot support a reconciled merchandise amount."""

    reason: RefusalReason
    cutoff: UtcDatetime


type ReconciliationOutcome = ReconciledLine | ReconciliationRefusal


def reconcile_sale(
    evidence: SaleEvidence,
    *,
    cutoff: UtcDatetime,
) -> ReconciliationOutcome:
    """Reconcile one paid digital line from normalized observations.

    Observations are deduplicated by provider identity. Conflicting duplicates,
    incomplete pages, unsettled or unassigned adjustments and inconsistent
    totals are refused. Only successful adjustments effective at or before the
    UTC cutoff participate, and a successful adjustment may not precede the
    payment. The transaction must be created no later than the payment, which
    must itself be no later than the cutoff. The payment's independently
    reported adjusted gross must equal the derived adjusted gross. A refund that
    removes all merchandise yields a refusal, not a zero-valued result.

    This function returns arithmetic reconciliation and identifiers only. It
    deliberately does not decide whether the supplied observations prove real
    revenue, publication attribution or an independent customer.
    """
    cutoff_utc = normalize_utc(cutoff)

    if not evidence.pages_complete:
        return _refusal(RefusalReason.INCOMPLETE_PAGES, cutoff_utc)

    receipts = _deduplicate(
        evidence.receipts,
        lambda item: (item.shop_id, item.receipt_id),
    )
    if receipts is None:
        return _refusal(RefusalReason.CONFLICTING_OBSERVATION, cutoff_utc)

    transactions = _deduplicate(
        evidence.transactions,
        lambda item: (item.shop_id, item.receipt_id, item.transaction_id),
    )
    if transactions is None:
        return _refusal(RefusalReason.CONFLICTING_OBSERVATION, cutoff_utc)

    payments = _deduplicate(
        evidence.payments,
        lambda item: (item.shop_id, item.receipt_id, item.payment_id),
    )
    if payments is None:
        return _refusal(RefusalReason.CONFLICTING_OBSERVATION, cutoff_utc)

    deduplicated_adjustments = _deduplicate(
        evidence.adjustments,
        lambda item: (item.shop_id, item.receipt_id, item.adjustment_item_id),
    )
    if deduplicated_adjustments is None:
        return _refusal(RefusalReason.CONFLICTING_OBSERVATION, cutoff_utc)

    adjustments = tuple(
        item for item in deduplicated_adjustments if item.effective_at <= cutoff_utc
    )

    if not receipts:
        return _refusal(RefusalReason.NO_RECEIPT, cutoff_utc)
    if len(receipts) > 1:
        return _refusal(RefusalReason.MULTIPLE_RECEIPTS, cutoff_utc)

    receipt = next(iter(receipts))

    if any(item.receipt_id != receipt.receipt_id for item in transactions):
        return _refusal(RefusalReason.REFERENCE_MISMATCH, cutoff_utc)
    if any(item.receipt_id != receipt.receipt_id for item in payments):
        return _refusal(RefusalReason.REFERENCE_MISMATCH, cutoff_utc)
    if any(item.receipt_id != receipt.receipt_id for item in adjustments):
        return _refusal(RefusalReason.REFERENCE_MISMATCH, cutoff_utc)

    shop_ids = {receipt.shop_id}
    shop_ids.update(item.shop_id for item in transactions)
    shop_ids.update(item.shop_id for item in payments)
    shop_ids.update(item.shop_id for item in adjustments)
    if len(shop_ids) != 1:
        return _refusal(RefusalReason.SHOP_MISMATCH, cutoff_utc)

    monies: list[Money] = [
        receipt.total_price,
        receipt.discount,
        receipt.subtotal,
        receipt.tax,
        receipt.shipping,
        receipt.grandtotal,
    ]
    monies.extend(item.price for item in transactions)
    monies.extend(item.amount_gross for item in payments)
    monies.extend(item.adjusted_gross for item in payments)
    monies.extend(item.amount for item in adjustments)

    currencies = {money.currency_code for money in monies}
    if len(currencies) != 1:
        return _refusal(RefusalReason.CURRENCY_MISMATCH, cutoff_utc)
    divisors = {money.divisor for money in monies}
    if len(divisors) != 1:
        return _refusal(RefusalReason.DIVISOR_MISMATCH, cutoff_utc)

    if not receipt.paid:
        return _refusal(RefusalReason.RECEIPT_NOT_PAID, cutoff_utc)
    if receipt.cancelled:
        return _refusal(RefusalReason.RECEIPT_CANCELLED, cutoff_utc)
    if receipt.buyer is not BuyerIndependence.INDEPENDENT:
        return _refusal(RefusalReason.BUYER_NOT_INDEPENDENT, cutoff_utc)

    receipt_monies = (
        receipt.total_price,
        receipt.discount,
        receipt.subtotal,
        receipt.tax,
        receipt.shipping,
        receipt.grandtotal,
    )
    if any(money.amount < 0 for money in receipt_monies):
        return _refusal(RefusalReason.INVALID_AMOUNT, cutoff_utc)
    if receipt.total_price.amount == 0:
        return _refusal(RefusalReason.INVALID_AMOUNT, cutoff_utc)

    if not transactions:
        return _refusal(RefusalReason.NO_TRANSACTION, cutoff_utc)
    if len(transactions) > 1:
        return _refusal(RefusalReason.MULTIPLE_TRANSACTIONS, cutoff_utc)

    transaction = next(iter(transactions))
    if transaction.kind is not LineKind.DIGITAL:
        return _refusal(RefusalReason.NON_DIGITAL_LINE, cutoff_utc)
    if transaction.price.amount <= 0:
        return _refusal(RefusalReason.INVALID_AMOUNT, cutoff_utc)

    if not payments:
        return _refusal(RefusalReason.NO_PAYMENT, cutoff_utc)
    if len(payments) > 1:
        return _refusal(RefusalReason.MULTIPLE_PAYMENTS, cutoff_utc)

    payment = next(iter(payments))
    if payment.status is PaymentStatus.UNPAID or payment.status is PaymentStatus.PENDING:
        return _refusal(RefusalReason.PAYMENT_NOT_PAID, cutoff_utc)
    if payment.status is PaymentStatus.CANCELLED:
        return _refusal(RefusalReason.PAYMENT_CANCELLED, cutoff_utc)
    if payment.status is PaymentStatus.DISPUTED:
        return _refusal(RefusalReason.PAYMENT_DISPUTED, cutoff_utc)
    if payment.paid_at is None:
        return _refusal(RefusalReason.MISSING_PAYMENT_TIME, cutoff_utc)
    if payment.paid_at > cutoff_utc:
        return _refusal(RefusalReason.PAYMENT_AFTER_CUTOFF, cutoff_utc)
    if transaction.created_at > payment.paid_at:
        return _refusal(RefusalReason.TRANSACTION_AFTER_PAYMENT, cutoff_utc)
    if payment.amount_gross.amount <= 0:
        return _refusal(RefusalReason.INVALID_AMOUNT, cutoff_utc)

    if any(item.payment_id != payment.payment_id for item in adjustments):
        return _refusal(RefusalReason.REFERENCE_MISMATCH, cutoff_utc)

    line_total = transaction.price.amount * transaction.quantity
    if receipt.total_price.amount != line_total:
        return _refusal(RefusalReason.TOTAL_MISMATCH, cutoff_utc)
    if receipt.discount.amount > receipt.total_price.amount:
        return _refusal(RefusalReason.TOTAL_MISMATCH, cutoff_utc)
    if receipt.subtotal.amount != receipt.total_price.amount - receipt.discount.amount:
        return _refusal(RefusalReason.TOTAL_MISMATCH, cutoff_utc)
    if (
        receipt.grandtotal.amount
        != receipt.subtotal.amount + receipt.tax.amount + receipt.shipping.amount
    ):
        return _refusal(RefusalReason.TOTAL_MISMATCH, cutoff_utc)
    if payment.amount_gross.amount != receipt.grandtotal.amount:
        return _refusal(RefusalReason.TOTAL_MISMATCH, cutoff_utc)

    merchandise_reversed = 0
    tax_reversed = 0
    shipping_reversed = 0
    adjustment_item_ids: list[int] = []

    for adjustment in sorted(adjustments, key=lambda item: item.adjustment_item_id):
        if adjustment.status is not AdjustmentStatus.SUCCESS:
            return _refusal(RefusalReason.ADJUSTMENT_NOT_SETTLED, cutoff_utc)
        if adjustment.effective_at < payment.paid_at:
            return _refusal(RefusalReason.ADJUSTMENT_BEFORE_PAYMENT, cutoff_utc)
        if adjustment.kind is AdjustmentKind.OTHER:
            return _refusal(RefusalReason.UNMAPPED_ADJUSTMENT, cutoff_utc)
        if adjustment.transaction_id is None:
            return _refusal(RefusalReason.UNASSIGNED_ADJUSTMENT, cutoff_utc)
        if adjustment.transaction_id != transaction.transaction_id:
            return _refusal(RefusalReason.REFERENCE_MISMATCH, cutoff_utc)
        if adjustment.amount.amount <= 0:
            return _refusal(RefusalReason.INVALID_AMOUNT, cutoff_utc)

        adjustment_item_ids.append(adjustment.adjustment_item_id)
        if adjustment.kind is AdjustmentKind.MERCHANDISE:
            merchandise_reversed += adjustment.amount.amount
        elif adjustment.kind is AdjustmentKind.TAX:
            tax_reversed += adjustment.amount.amount
        else:
            shipping_reversed += adjustment.amount.amount

    if merchandise_reversed > receipt.subtotal.amount:
        return _refusal(RefusalReason.EXCESSIVE_ADJUSTMENT, cutoff_utc)
    if tax_reversed > receipt.tax.amount:
        return _refusal(RefusalReason.EXCESSIVE_ADJUSTMENT, cutoff_utc)
    if shipping_reversed > receipt.shipping.amount:
        return _refusal(RefusalReason.EXCESSIVE_ADJUSTMENT, cutoff_utc)

    total_reversed = merchandise_reversed + tax_reversed + shipping_reversed
    if total_reversed > payment.amount_gross.amount:
        return _refusal(RefusalReason.EXCESSIVE_ADJUSTMENT, cutoff_utc)

    adjusted_gross_amount = payment.amount_gross.amount - total_reversed
    if payment.adjusted_gross.amount != adjusted_gross_amount:
        return _refusal(RefusalReason.TOTAL_MISMATCH, cutoff_utc)

    merchandise_amount = receipt.subtotal.amount - merchandise_reversed
    if merchandise_amount <= 0:
        return _refusal(RefusalReason.NO_QUALIFYING_SALE, cutoff_utc)

    currency = next(iter(currencies))
    divisor = next(iter(divisors))
    return ReconciledLine(
        shop_id=receipt.shop_id,
        receipt_id=receipt.receipt_id,
        transaction_id=transaction.transaction_id,
        listing_id=transaction.listing_id,
        transaction_created_at=transaction.created_at,
        payment_id=payment.payment_id,
        adjustment_item_ids=tuple(adjustment_item_ids),
        merchandise=_money(merchandise_amount, currency, divisor),
        paid_gross=payment.amount_gross,
        adjusted_gross=_money(adjusted_gross_amount, currency, divisor),
        cutoff=cutoff_utc,
    )


def _deduplicate[ObservationT: ContractModel](
    observations: Iterable[ObservationT],
    key: Callable[[ObservationT], Hashable],
) -> tuple[ObservationT, ...] | None:
    """Return unique observations, or ``None`` when an identity conflicts."""
    unique: dict[Hashable, ObservationT] = {}
    for observation in observations:
        identity = key(observation)
        existing = unique.get(identity)
        if existing is None:
            unique[identity] = observation
        elif existing != observation:
            return None
    return tuple(unique.values())


def _money(amount: int, currency_code: CurrencyCode, divisor: PositiveInt) -> Money:
    return Money(amount=amount, divisor=divisor, currency_code=currency_code)


def _refusal(reason: RefusalReason, cutoff: datetime) -> ReconciliationRefusal:
    return ReconciliationRefusal(reason=reason, cutoff=cutoff)
