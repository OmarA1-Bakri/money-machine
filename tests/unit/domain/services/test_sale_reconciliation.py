"""Deterministic tests for single digital line sale reconciliation.

The fixtures are synthetic. A reconciled result is arithmetic evidence from the
supplied observations only; it is not a publication or customer proof verdict.
"""

from datetime import UTC, datetime, timedelta
from typing import Final

import pytest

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
    ReconciliationOutcome,
    ReconciliationRefusal,
    RefusalReason,
    SaleEvidence,
    TransactionObservation,
    reconcile_sale,
)

CUTOFF: Final[datetime] = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)
PAID_AT: Final[datetime] = datetime(2026, 12, 13, 10, 0, tzinfo=UTC)
TRANSACTION_AT: Final[datetime] = PAID_AT - timedelta(hours=1)


def usd(amount: int) -> Money:
    """Return a USD money value at the vector divisor of 100."""
    return Money(amount=amount, divisor=100, currency_code="USD")


def make_receipt(
    *,
    shop_id: int = 1,
    receipt_id: int = 2,
    buyer: BuyerIndependence = BuyerIndependence.INDEPENDENT,
    paid: bool = True,
    cancelled: bool = False,
    total_price: Money | None = None,
    discount: Money | None = None,
    subtotal: Money | None = None,
    tax: Money | None = None,
    shipping: Money | None = None,
    grandtotal: Money | None = None,
) -> ReceiptObservation:
    return ReceiptObservation(
        shop_id=shop_id,
        receipt_id=receipt_id,
        buyer=buyer,
        paid=paid,
        cancelled=cancelled,
        total_price=usd(1200) if total_price is None else total_price,
        discount=usd(200) if discount is None else discount,
        subtotal=usd(1000) if subtotal is None else subtotal,
        tax=usd(80) if tax is None else tax,
        shipping=usd(0) if shipping is None else shipping,
        grandtotal=usd(1080) if grandtotal is None else grandtotal,
    )


def make_transaction(
    *,
    shop_id: int = 1,
    receipt_id: int = 2,
    transaction_id: int = 3,
    listing_id: int = 500,
    created_at: datetime | None = None,
    kind: LineKind = LineKind.DIGITAL,
    quantity: int = 1,
    price: Money | None = None,
) -> TransactionObservation:
    return TransactionObservation(
        shop_id=shop_id,
        receipt_id=receipt_id,
        transaction_id=transaction_id,
        listing_id=listing_id,
        created_at=TRANSACTION_AT if created_at is None else created_at,
        kind=kind,
        quantity=quantity,
        price=usd(1200) if price is None else price,
    )


def make_payment(
    *,
    shop_id: int = 1,
    receipt_id: int = 2,
    payment_id: int = 4,
    status: PaymentStatus = PaymentStatus.PAID,
    amount_gross: Money | None = None,
    adjusted_gross: Money | None = None,
    paid_at: datetime | None = PAID_AT,
) -> PaymentObservation:
    gross = usd(1080) if amount_gross is None else amount_gross
    return PaymentObservation(
        shop_id=shop_id,
        receipt_id=receipt_id,
        payment_id=payment_id,
        status=status,
        amount_gross=gross,
        adjusted_gross=gross if adjusted_gross is None else adjusted_gross,
        paid_at=paid_at,
    )


def make_adjustment(
    *,
    shop_id: int = 1,
    receipt_id: int = 2,
    payment_id: int = 4,
    adjustment_item_id: int = 11,
    transaction_id: int | None = 3,
    kind: AdjustmentKind = AdjustmentKind.MERCHANDISE,
    status: AdjustmentStatus = AdjustmentStatus.SUCCESS,
    amount: Money | None = None,
    effective_at: datetime | None = None,
) -> AdjustmentObservation:
    return AdjustmentObservation(
        shop_id=shop_id,
        receipt_id=receipt_id,
        payment_id=payment_id,
        adjustment_item_id=adjustment_item_id,
        transaction_id=transaction_id,
        kind=kind,
        status=status,
        amount=usd(250) if amount is None else amount,
        effective_at=(PAID_AT + timedelta(hours=1) if effective_at is None else effective_at),
    )


def make_evidence(
    *,
    pages_complete: bool = True,
    receipts: tuple[ReceiptObservation, ...] | None = None,
    transactions: tuple[TransactionObservation, ...] | None = None,
    payments: tuple[PaymentObservation, ...] | None = None,
    adjustments: tuple[AdjustmentObservation, ...] = (),
) -> SaleEvidence:
    return SaleEvidence(
        pages_complete=pages_complete,
        receipts=(make_receipt(),) if receipts is None else receipts,
        transactions=(make_transaction(),) if transactions is None else transactions,
        payments=(make_payment(),) if payments is None else payments,
        adjustments=adjustments,
    )


def reconciled(outcome: ReconciliationOutcome) -> ReconciledLine:
    assert isinstance(outcome, ReconciledLine)
    return outcome


def assert_refusal(outcome: ReconciliationOutcome, reason: RefusalReason) -> None:
    assert isinstance(outcome, ReconciliationRefusal)
    assert outcome.reason == reason


class TestReconciledLine:
    """A complete paid digital line reconciles to merchandise without tax."""

    def test_single_paid_digital_line_returns_subtotal_merchandise(self) -> None:
        result = reconciled(reconcile_sale(make_evidence(), cutoff=CUTOFF))

        assert result.merchandise == usd(1000)
        assert result.paid_gross == usd(1080)
        assert result.adjusted_gross == usd(1080)
        assert result.shop_id == 1
        assert result.receipt_id == 2
        assert result.transaction_id == 3
        assert result.listing_id == 500
        assert result.transaction_created_at == TRANSACTION_AT
        assert result.payment_id == 4
        assert result.adjustment_item_ids == ()
        assert result.cutoff == CUTOFF

    def test_discount_reduces_merchandise_and_tax_is_excluded(self) -> None:
        result = reconciled(reconcile_sale(make_evidence(), cutoff=CUTOFF))

        assert result.merchandise.amount == 1000
        assert result.merchandise.amount != 1200
        assert result.merchandise.amount != 1080

    def test_multiple_units_reconcile_from_line_price_times_quantity(self) -> None:
        evidence = make_evidence(transactions=(make_transaction(price=usd(600), quantity=2),))

        result = reconciled(reconcile_sale(evidence, cutoff=CUTOFF))

        assert result.merchandise == usd(1000)

    def test_exact_repeated_imports_are_counted_once(self) -> None:
        receipt = make_receipt()
        transaction = make_transaction()
        payment = make_payment()
        evidence = make_evidence(
            receipts=(receipt, receipt),
            transactions=(transaction, transaction),
            payments=(payment, payment),
        )

        result = reconciled(reconcile_sale(evidence, cutoff=CUTOFF))

        assert result.merchandise == usd(1000)
        assert result.adjusted_gross == usd(1080)
        assert result.adjustment_item_ids == ()

    def test_overlapping_window_duplicates_are_counted_once(self) -> None:
        transaction = make_transaction()
        payment = make_payment()
        evidence = make_evidence(
            transactions=(transaction, transaction),
            payments=(payment, payment),
        )

        result = reconciled(reconcile_sale(evidence, cutoff=CUTOFF))

        assert result.merchandise == usd(1000)

    def test_partial_refund_reduces_merchandise_only(self) -> None:
        evidence = make_evidence(
            payments=(make_payment(adjusted_gross=usd(830)),),
            adjustments=(make_adjustment(amount=usd(250)),),
        )

        result = reconciled(reconcile_sale(evidence, cutoff=CUTOFF))

        assert result.merchandise == usd(750)
        assert result.adjusted_gross == usd(830)
        assert result.adjustment_item_ids == (11,)

    def test_merchandise_and_tax_reversals_are_separated(self) -> None:
        evidence = make_evidence(
            payments=(make_payment(adjusted_gross=usd(810)),),
            adjustments=(
                make_adjustment(adjustment_item_id=11, amount=usd(250)),
                make_adjustment(
                    adjustment_item_id=12,
                    kind=AdjustmentKind.TAX,
                    amount=usd(20),
                ),
            ),
        )

        result = reconciled(reconcile_sale(evidence, cutoff=CUTOFF))

        assert result.merchandise == usd(750)
        assert result.adjusted_gross == usd(810)

    def test_tax_only_reversal_does_not_reduce_merchandise(self) -> None:
        evidence = make_evidence(
            payments=(make_payment(adjusted_gross=usd(1060)),),
            adjustments=(make_adjustment(kind=AdjustmentKind.TAX, amount=usd(20)),),
        )

        result = reconciled(reconcile_sale(evidence, cutoff=CUTOFF))

        assert result.merchandise == usd(1000)
        assert result.adjusted_gross == usd(1060)

    def test_replayed_adjustments_are_counted_once(self) -> None:
        adjustment = make_adjustment(amount=usd(250))
        evidence = make_evidence(
            payments=(make_payment(adjusted_gross=usd(830)),),
            adjustments=(adjustment, adjustment, adjustment),
        )

        result = reconciled(reconcile_sale(evidence, cutoff=CUTOFF))

        assert result.merchandise == usd(750)
        assert result.adjusted_gross == usd(830)

    def test_reordered_events_do_not_change_the_answer(self) -> None:
        merchandise = make_adjustment(adjustment_item_id=11, amount=usd(250))
        tax = make_adjustment(
            adjustment_item_id=12,
            kind=AdjustmentKind.TAX,
            amount=usd(20),
        )
        first = make_evidence(
            payments=(make_payment(adjusted_gross=usd(810)),),
            adjustments=(merchandise, tax),
        )
        reversed_import = make_evidence(
            payments=(make_payment(adjusted_gross=usd(810)),),
            adjustments=(tax, merchandise),
        )

        left = reconciled(reconcile_sale(first, cutoff=CUTOFF))
        right = reconciled(reconcile_sale(reversed_import, cutoff=CUTOFF))

        assert left == right
        assert left.adjustment_item_ids == (11, 12)


class TestReversals:
    """Partial and full reversals, including replays."""

    def test_partial_then_remaining_reversal_leaves_no_qualifying_sale(self) -> None:
        partial = make_adjustment(adjustment_item_id=11, amount=usd(250))
        remaining = make_adjustment(adjustment_item_id=13, amount=usd(750))
        evidence = make_evidence(
            payments=(make_payment(adjusted_gross=usd(80)),),
            adjustments=(partial, remaining),
        )

        assert_refusal(
            reconcile_sale(evidence, cutoff=CUTOFF),
            RefusalReason.NO_QUALIFYING_SALE,
        )

    def test_full_merchandise_reversal_leaves_no_qualifying_sale(self) -> None:
        evidence = make_evidence(
            payments=(make_payment(adjusted_gross=usd(80)),),
            adjustments=(make_adjustment(amount=usd(1000)),),
        )

        assert_refusal(
            reconcile_sale(evidence, cutoff=CUTOFF),
            RefusalReason.NO_QUALIFYING_SALE,
        )

    def test_full_reversal_replay_still_leaves_no_qualifying_sale(self) -> None:
        adjustment = make_adjustment(amount=usd(1000))
        evidence = make_evidence(
            payments=(make_payment(adjusted_gross=usd(80)),),
            adjustments=(adjustment, adjustment),
        )

        assert_refusal(
            reconcile_sale(evidence, cutoff=CUTOFF),
            RefusalReason.NO_QUALIFYING_SALE,
        )


class TestCutoff:
    """Only settled evidence at or before the UTC cutoff participates."""

    def test_adjustment_after_cutoff_is_ignored(self) -> None:
        evidence = make_evidence(
            adjustments=(
                make_adjustment(
                    amount=usd(1000),
                    effective_at=CUTOFF + timedelta(seconds=1),
                ),
            )
        )

        result = reconciled(reconcile_sale(evidence, cutoff=CUTOFF))

        assert result.merchandise == usd(1000)
        assert result.adjusted_gross == usd(1080)
        assert result.adjustment_item_ids == ()

    def test_adjustment_exactly_at_cutoff_is_included(self) -> None:
        evidence = make_evidence(
            payments=(make_payment(adjusted_gross=usd(830)),),
            adjustments=(make_adjustment(amount=usd(250), effective_at=CUTOFF),),
        )

        result = reconciled(reconcile_sale(evidence, cutoff=CUTOFF))

        assert result.merchandise == usd(750)

    def test_pending_adjustment_after_cutoff_does_not_poison_earlier_evidence(self) -> None:
        evidence = make_evidence(
            adjustments=(
                make_adjustment(
                    status=AdjustmentStatus.PENDING,
                    effective_at=CUTOFF + timedelta(seconds=1),
                ),
            )
        )

        result = reconciled(reconcile_sale(evidence, cutoff=CUTOFF))

        assert result.merchandise == usd(1000)

    def test_payment_after_cutoff_is_not_a_qualifying_sale(self) -> None:
        evidence = make_evidence(payments=(make_payment(paid_at=CUTOFF + timedelta(seconds=1)),))

        assert_refusal(
            reconcile_sale(evidence, cutoff=CUTOFF),
            RefusalReason.PAYMENT_AFTER_CUTOFF,
        )

    def test_successful_reversal_before_payment_is_refused(self) -> None:
        evidence = make_evidence(
            adjustments=(make_adjustment(effective_at=PAID_AT - timedelta(seconds=1)),)
        )

        assert_refusal(
            reconcile_sale(evidence, cutoff=CUTOFF),
            RefusalReason.ADJUSTMENT_BEFORE_PAYMENT,
        )

    def test_naive_cutoff_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="timezone-aware"):
            reconcile_sale(
                make_evidence(),
                cutoff=datetime(2026, 12, 13, 12, 0),
            )


class TestCompleteness:
    """Missing pages, receipts, lines or payments are refusals."""

    def test_incomplete_pages_are_refused(self) -> None:
        evidence = make_evidence(pages_complete=False)

        assert_refusal(
            reconcile_sale(evidence, cutoff=CUTOFF),
            RefusalReason.INCOMPLETE_PAGES,
        )

    def test_missing_receipt_is_refused(self) -> None:
        evidence = make_evidence(receipts=())

        assert_refusal(
            reconcile_sale(evidence, cutoff=CUTOFF),
            RefusalReason.NO_RECEIPT,
        )

    def test_multiple_receipts_are_refused(self) -> None:
        evidence = make_evidence(
            receipts=(make_receipt(), make_receipt(receipt_id=20)),
        )

        assert_refusal(
            reconcile_sale(evidence, cutoff=CUTOFF),
            RefusalReason.MULTIPLE_RECEIPTS,
        )

    def test_missing_transaction_is_refused(self) -> None:
        evidence = make_evidence(transactions=())

        assert_refusal(
            reconcile_sale(evidence, cutoff=CUTOFF),
            RefusalReason.NO_TRANSACTION,
        )

    def test_multiple_transactions_are_refused(self) -> None:
        evidence = make_evidence(
            transactions=(make_transaction(), make_transaction(transaction_id=5)),
        )

        assert_refusal(
            reconcile_sale(evidence, cutoff=CUTOFF),
            RefusalReason.MULTIPLE_TRANSACTIONS,
        )

    def test_missing_payment_is_refused(self) -> None:
        evidence = make_evidence(payments=())

        assert_refusal(
            reconcile_sale(evidence, cutoff=CUTOFF),
            RefusalReason.NO_PAYMENT,
        )

    def test_multiple_payment_ids_for_one_receipt_are_refused(self) -> None:
        evidence = make_evidence(
            payments=(make_payment(), make_payment(payment_id=5)),
        )

        assert_refusal(
            reconcile_sale(evidence, cutoff=CUTOFF),
            RefusalReason.MULTIPLE_PAYMENTS,
        )

    def test_non_digital_line_is_refused(self) -> None:
        evidence = make_evidence(transactions=(make_transaction(kind=LineKind.PHYSICAL),))

        assert_refusal(
            reconcile_sale(evidence, cutoff=CUTOFF),
            RefusalReason.NON_DIGITAL_LINE,
        )

    def test_transaction_created_after_payment_is_refused(self) -> None:
        evidence = make_evidence(
            transactions=(make_transaction(created_at=PAID_AT + timedelta(seconds=1)),)
        )

        assert_refusal(
            reconcile_sale(evidence, cutoff=CUTOFF),
            RefusalReason.TRANSACTION_AFTER_PAYMENT,
        )


class TestReferences:
    """Cross-record identifiers and shop scope must agree."""

    def test_transaction_for_another_receipt_is_refused(self) -> None:
        evidence = make_evidence(transactions=(make_transaction(receipt_id=99),))

        assert_refusal(
            reconcile_sale(evidence, cutoff=CUTOFF),
            RefusalReason.REFERENCE_MISMATCH,
        )

    def test_payment_for_another_receipt_is_refused(self) -> None:
        evidence = make_evidence(payments=(make_payment(receipt_id=99),))

        assert_refusal(
            reconcile_sale(evidence, cutoff=CUTOFF),
            RefusalReason.REFERENCE_MISMATCH,
        )

    def test_adjustment_for_another_transaction_is_refused(self) -> None:
        evidence = make_evidence(adjustments=(make_adjustment(transaction_id=99),))

        assert_refusal(
            reconcile_sale(evidence, cutoff=CUTOFF),
            RefusalReason.REFERENCE_MISMATCH,
        )

    def test_transaction_from_another_shop_is_refused(self) -> None:
        evidence = make_evidence(transactions=(make_transaction(shop_id=99),))

        assert_refusal(
            reconcile_sale(evidence, cutoff=CUTOFF),
            RefusalReason.SHOP_MISMATCH,
        )

    def test_payment_from_another_shop_is_refused(self) -> None:
        evidence = make_evidence(payments=(make_payment(shop_id=99),))

        assert_refusal(
            reconcile_sale(evidence, cutoff=CUTOFF),
            RefusalReason.SHOP_MISMATCH,
        )

    def test_adjustment_from_another_shop_is_refused(self) -> None:
        evidence = make_evidence(adjustments=(make_adjustment(shop_id=99),))

        assert_refusal(
            reconcile_sale(evidence, cutoff=CUTOFF),
            RefusalReason.SHOP_MISMATCH,
        )

    def test_adjustment_with_another_parent_payment_is_refused(self) -> None:
        evidence = make_evidence(adjustments=(make_adjustment(payment_id=99),))

        assert_refusal(
            reconcile_sale(evidence, cutoff=CUTOFF),
            RefusalReason.REFERENCE_MISMATCH,
        )


class TestPaymentAndBuyerState:
    """Only an independent buyer with a settled, undisputed payment counts."""

    def test_unpaid_receipt_is_refused(self) -> None:
        evidence = make_evidence(receipts=(make_receipt(paid=False),))

        assert_refusal(
            reconcile_sale(evidence, cutoff=CUTOFF),
            RefusalReason.RECEIPT_NOT_PAID,
        )

    def test_cancelled_receipt_is_refused(self) -> None:
        evidence = make_evidence(receipts=(make_receipt(cancelled=True),))

        assert_refusal(
            reconcile_sale(evidence, cutoff=CUTOFF),
            RefusalReason.RECEIPT_CANCELLED,
        )

    @pytest.mark.parametrize(
        "status",
        [PaymentStatus.UNPAID, PaymentStatus.PENDING],
    )
    def test_unsettled_payment_is_refused(self, status: PaymentStatus) -> None:
        evidence = make_evidence(payments=(make_payment(status=status),))

        assert_refusal(
            reconcile_sale(evidence, cutoff=CUTOFF),
            RefusalReason.PAYMENT_NOT_PAID,
        )

    def test_cancelled_payment_is_refused(self) -> None:
        evidence = make_evidence(payments=(make_payment(status=PaymentStatus.CANCELLED),))

        assert_refusal(
            reconcile_sale(evidence, cutoff=CUTOFF),
            RefusalReason.PAYMENT_CANCELLED,
        )

    def test_disputed_payment_is_refused(self) -> None:
        evidence = make_evidence(payments=(make_payment(status=PaymentStatus.DISPUTED),))

        assert_refusal(
            reconcile_sale(evidence, cutoff=CUTOFF),
            RefusalReason.PAYMENT_DISPUTED,
        )

    def test_missing_payment_time_is_refused(self) -> None:
        evidence = make_evidence(payments=(make_payment(paid_at=None),))

        assert_refusal(
            reconcile_sale(evidence, cutoff=CUTOFF),
            RefusalReason.MISSING_PAYMENT_TIME,
        )

    def test_adjusted_gross_mismatch_is_refused(self) -> None:
        evidence = make_evidence(payments=(make_payment(adjusted_gross=usd(1079)),))

        assert_refusal(
            reconcile_sale(evidence, cutoff=CUTOFF),
            RefusalReason.TOTAL_MISMATCH,
        )

    @pytest.mark.parametrize(
        "buyer",
        [
            BuyerIndependence.SELF,
            BuyerIndependence.TEST,
            BuyerIndependence.UNKNOWN,
        ],
    )
    def test_non_independent_buyer_is_refused(
        self,
        buyer: BuyerIndependence,
    ) -> None:
        evidence = make_evidence(receipts=(make_receipt(buyer=buyer),))

        assert_refusal(
            reconcile_sale(evidence, cutoff=CUTOFF),
            RefusalReason.BUYER_NOT_INDEPENDENT,
        )


class TestMoneyAndTotals:
    """Exact minor units and independent totals must agree."""

    def test_conflicting_currency_is_refused(self) -> None:
        evidence = make_evidence(
            transactions=(
                make_transaction(price=Money(amount=1200, divisor=100, currency_code="EUR")),
            )
        )

        assert_refusal(
            reconcile_sale(evidence, cutoff=CUTOFF),
            RefusalReason.CURRENCY_MISMATCH,
        )

    def test_conflicting_divisor_is_refused(self) -> None:
        evidence = make_evidence(
            adjustments=(
                make_adjustment(amount=Money(amount=250, divisor=10, currency_code="USD")),
            )
        )

        assert_refusal(
            reconcile_sale(evidence, cutoff=CUTOFF),
            RefusalReason.DIVISOR_MISMATCH,
        )

    def test_line_total_mismatch_is_refused(self) -> None:
        evidence = make_evidence(transactions=(make_transaction(price=usd(1100)),))

        assert_refusal(
            reconcile_sale(evidence, cutoff=CUTOFF),
            RefusalReason.TOTAL_MISMATCH,
        )

    def test_subtotal_mismatch_is_refused(self) -> None:
        evidence = make_evidence(receipts=(make_receipt(discount=usd(100)),))

        assert_refusal(
            reconcile_sale(evidence, cutoff=CUTOFF),
            RefusalReason.TOTAL_MISMATCH,
        )

    def test_grandtotal_mismatch_is_refused(self) -> None:
        evidence = make_evidence(receipts=(make_receipt(tax=usd(90)),))

        assert_refusal(
            reconcile_sale(evidence, cutoff=CUTOFF),
            RefusalReason.TOTAL_MISMATCH,
        )

    def test_payment_that_drops_tax_is_refused(self) -> None:
        evidence = make_evidence(payments=(make_payment(amount_gross=usd(1000)),))

        assert_refusal(
            reconcile_sale(evidence, cutoff=CUTOFF),
            RefusalReason.TOTAL_MISMATCH,
        )

    def test_negative_receipt_amount_is_refused(self) -> None:
        evidence = make_evidence(
            receipts=(
                make_receipt(
                    tax=usd(-80),
                    grandtotal=usd(920),
                ),
            ),
            payments=(make_payment(amount_gross=usd(920)),),
        )

        assert_refusal(
            reconcile_sale(evidence, cutoff=CUTOFF),
            RefusalReason.INVALID_AMOUNT,
        )


class TestAdjustmentValidity:
    """Every adjustment must be settled, mapped and assigned to the line."""

    def test_unassigned_adjustment_is_refused(self) -> None:
        evidence = make_evidence(adjustments=(make_adjustment(transaction_id=None),))

        assert_refusal(
            reconcile_sale(evidence, cutoff=CUTOFF),
            RefusalReason.UNASSIGNED_ADJUSTMENT,
        )

    @pytest.mark.parametrize(
        "status",
        [AdjustmentStatus.PENDING, AdjustmentStatus.FAILED],
    )
    def test_unsettled_adjustment_is_refused(
        self,
        status: AdjustmentStatus,
    ) -> None:
        evidence = make_evidence(adjustments=(make_adjustment(status=status),))

        assert_refusal(
            reconcile_sale(evidence, cutoff=CUTOFF),
            RefusalReason.ADJUSTMENT_NOT_SETTLED,
        )

    def test_unmapped_adjustment_is_refused(self) -> None:
        evidence = make_evidence(adjustments=(make_adjustment(kind=AdjustmentKind.OTHER),))

        assert_refusal(
            reconcile_sale(evidence, cutoff=CUTOFF),
            RefusalReason.UNMAPPED_ADJUSTMENT,
        )

    def test_adjustment_above_merchandise_is_refused(self) -> None:
        evidence = make_evidence(adjustments=(make_adjustment(amount=usd(1001)),))

        assert_refusal(
            reconcile_sale(evidence, cutoff=CUTOFF),
            RefusalReason.EXCESSIVE_ADJUSTMENT,
        )

    def test_tax_adjustment_above_tax_is_refused(self) -> None:
        evidence = make_evidence(
            adjustments=(make_adjustment(kind=AdjustmentKind.TAX, amount=usd(81)),)
        )

        assert_refusal(
            reconcile_sale(evidence, cutoff=CUTOFF),
            RefusalReason.EXCESSIVE_ADJUSTMENT,
        )

    def test_shipping_adjustment_on_a_digital_line_is_refused(self) -> None:
        evidence = make_evidence(
            adjustments=(make_adjustment(kind=AdjustmentKind.SHIPPING, amount=usd(1)),)
        )

        assert_refusal(
            reconcile_sale(evidence, cutoff=CUTOFF),
            RefusalReason.EXCESSIVE_ADJUSTMENT,
        )

    def test_zero_adjustment_amount_is_refused(self) -> None:
        evidence = make_evidence(adjustments=(make_adjustment(amount=usd(0)),))

        assert_refusal(
            reconcile_sale(evidence, cutoff=CUTOFF),
            RefusalReason.INVALID_AMOUNT,
        )


class TestConflictingObservations:
    """The same identity may not carry different immutable contents."""

    def test_conflicting_receipt_is_refused(self) -> None:
        evidence = make_evidence(
            receipts=(make_receipt(), make_receipt(grandtotal=usd(1079))),
        )

        assert_refusal(
            reconcile_sale(evidence, cutoff=CUTOFF),
            RefusalReason.CONFLICTING_OBSERVATION,
        )

    def test_conflicting_transaction_is_refused(self) -> None:
        evidence = make_evidence(
            transactions=(make_transaction(), make_transaction(price=usd(1100))),
        )

        assert_refusal(
            reconcile_sale(evidence, cutoff=CUTOFF),
            RefusalReason.CONFLICTING_OBSERVATION,
        )

    def test_conflicting_payment_id_is_refused(self) -> None:
        evidence = make_evidence(
            payments=(make_payment(), make_payment(amount_gross=usd(1000))),
        )

        assert_refusal(
            reconcile_sale(evidence, cutoff=CUTOFF),
            RefusalReason.CONFLICTING_OBSERVATION,
        )

    def test_conflicting_adjustment_item_is_refused(self) -> None:
        evidence = make_evidence(
            adjustments=(
                make_adjustment(amount=usd(250)),
                make_adjustment(amount=usd(260)),
            )
        )

        assert_refusal(
            reconcile_sale(evidence, cutoff=CUTOFF),
            RefusalReason.CONFLICTING_OBSERVATION,
        )

    def test_conflicting_adjustment_after_cutoff_is_not_hidden(self) -> None:
        before = make_adjustment(
            amount=usd(250),
            effective_at=PAID_AT + timedelta(hours=1),
        )
        after = make_adjustment(
            amount=usd(250),
            effective_at=CUTOFF + timedelta(seconds=1),
        )
        evidence = make_evidence(adjustments=(before, after))

        assert_refusal(
            reconcile_sale(evidence, cutoff=CUTOFF),
            RefusalReason.CONFLICTING_OBSERVATION,
        )


class TestNoProofVerdict:
    """The result reports amounts and identifiers, never a proof verdict."""

    def test_reconciled_result_has_no_proof_or_attribution_fields(self) -> None:
        forbidden = ("proof", "verified", "genuine", "attribution", "live")
        assert all(
            token not in field_name
            for field_name in ReconciledLine.model_fields
            for token in forbidden
        )

    def test_refusal_has_no_amount_or_identifier_outcome(self) -> None:
        assert "merchandise" not in ReconciliationRefusal.model_fields
        assert "adjusted_gross" not in ReconciliationRefusal.model_fields
        assert "paid_gross" not in ReconciliationRefusal.model_fields
