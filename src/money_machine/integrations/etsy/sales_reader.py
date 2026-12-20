"""Read one Etsy receipt, its lines and its payments, without a network.

Measured from the Etsy Open API v3 document
(``x-generated-from: https://www.etsy.com/openapi/generated/oas/3.0.0.json``,
read 2026-12-13):

- ``getShopReceipt`` — ``GET /v3/application/shops/{shop_id}/receipts/{receipt_id}``
- ``getShopReceiptTransactionsByReceipt`` — the same path plus ``/transactions``
- ``getShopPaymentByReceiptId`` — the same path plus ``/payments``

All three require an API key plus OAuth ``transactions_r``. None takes
pagination parameters, so a page is complete only when ``count`` equals
``len(results)``. This module never builds a URL from caller text, never opens
a socket, and never reads a credential. ``simulation`` is the only admitted
mode; ``draft`` and ``live`` are refused before the transport is called.

The result is a privacy-minimized observation, not a reconciliation verdict.
It keeps provider identifiers, status, currency amounts, divisors and UTC
timestamps. Buyer and seller account ids are compared in memory and dropped:
``buyer_independence`` is the domain ``BuyerIndependence.SELF`` when the
receipt buyer and seller ids match, and ``BuyerIndependence.UNKNOWN``
otherwise. Neither value proves independence. A buyer can never be proven
independent from these records alone, so ``UNKNOWN`` is the normal result.
Titles, descriptions, email addresses, postal addresses, messages, SKUs,
variations and raw bodies are never copied. The shared ``Money`` and
``BuyerIndependence`` contracts are imported from the domain service; raw
provider status and type tokens are retained only from fixed vocabularies.

Every receipt, line and payment amount is the provider's integer, its divisor
and its ISO currency. Adjustment totals and line-item amounts stay bare
minor-unit integers beside the currency they are reported in; this module does
not infer a divisor for them or allocate an adjustment to a transaction. It
does not add, subtract, prorate or convert those amounts. Reconciling them
remains the domain service's job.

Errors carry one fixed code and nothing else. A transport exception is
replaced, not chained, so provider text cannot reach a caller or a trace.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final, Literal, Protocol, cast

from money_machine.domain.services.sale_reconciliation import (
    BuyerIndependence,
    Money,
)

ORIGIN: Final = "https://openapi.etsy.com"
_RECEIPT_PATH: Final = "/v3/application/shops/{shop_id}/receipts/{receipt_id}"
_TRANSACTIONS_PATH: Final = _RECEIPT_PATH + "/transactions"
_PAYMENTS_PATH: Final = _RECEIPT_PATH + "/payments"
READ_PATHS: Final[frozenset[str]] = frozenset({_RECEIPT_PATH, _TRANSACTIONS_PATH, _PAYMENTS_PATH})

_MIN_EPOCH: Final = 946_684_800  # 2000-01-01T00:00:00Z
_MAX_EPOCH: Final = 253_402_300_799  # 9999-12-31T23:59:59Z
_MAX_ID: Final = 9_223_372_036_854_775_807
_MAX_DIVISOR: Final = 1_000_000

RECEIPT_STATUSES: Final[frozenset[str]] = frozenset(
    {
        "paid",
        "completed",
        "open",
        "payment processing",
        "canceled",
        "fully refunded",
        "partially refunded",
    }
)
RECEIPT_TYPES: Final[frozenset[int]] = frozenset({0, 1, 5})
_TRANSACTION_TYPES: Final = frozenset({"listing"})
_PAYMENT_STATUSES: Final = frozenset(
    {"authed", "settled", "unpaid", "pending", "canceled", "disputed"}
)
_ADJUSTMENT_STATUSES: Final = frozenset({"completed"})
_ADJUSTMENT_TYPES: Final = frozenset({"refund", "tax"})


class EtsySalesRefused(Exception):
    """The receipt was not read. ``code`` names the fixed guard that fired."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class ReceiptTotals:
    """The receipt's reported totals. No total is recomputed from a line."""

    total_price: Money
    subtotal: Money
    grandtotal: Money
    total_tax_cost: Money
    total_shipping_cost: Money
    total_vat_cost: Money
    discount_amt: Money


@dataclass(frozen=True, slots=True)
class ReceiptLine:
    """One ``ShopReceiptTransaction`` without title, sku or variations."""

    transaction_id: int
    listing_id: int
    product_id: int | None
    quantity: int
    price: Money
    is_digital: bool
    transaction_type: str
    created_at: datetime
    paid_at: datetime | None


@dataclass(frozen=True, slots=True)
class AdjustmentItemReading:
    """One ``PaymentAdjustmentItem``. The amount is not allocated or prorated."""

    payment_adjustment_item_id: int
    adjustment_type: str | None
    amount: int
    amount_currency: str
    shop_amount: int
    shop_currency: str | None
    transaction_id: int | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class AdjustmentReading:
    """One ``PaymentAdjustment``. ``total_amount`` is a bare minor-unit integer."""

    payment_id: int
    payment_adjustment_id: int
    status: str
    is_success: bool
    total_amount: int
    currency: str
    created_at: datetime
    updated_at: datetime
    items: tuple[AdjustmentItemReading, ...]


@dataclass(frozen=True, slots=True)
class PaymentReading:
    """One ``Payment`` bound to this receipt. Fees are deliberately omitted."""

    payment_id: int
    status: str
    currency: str
    shop_currency: str | None
    amount_gross: Money
    adjusted_gross: Money | None
    created_at: datetime
    updated_at: datetime
    adjustments: tuple[AdjustmentReading, ...]


@dataclass(frozen=True, slots=True)
class ReceiptObservation:
    """One complete, privacy-minimized receipt read. Nothing is reconciled."""

    shop_id: int
    receipt_id: int
    receipt_type: int
    status: str
    is_paid: bool
    buyer_independence: BuyerIndependence
    totals: ReceiptTotals
    created_at: datetime
    updated_at: datetime
    lines: tuple[ReceiptLine, ...]
    payment: PaymentReading


@dataclass(frozen=True, slots=True)
class SalesRequest:
    """One fixed GET. There is no URL, header, body or credential field."""

    method: Literal["GET"]
    origin: str
    path: str


@dataclass(frozen=True, slots=True)
class SalesResponse:
    """A decoded response envelope. The transport must surface these signals."""

    status: int
    body: Mapping[str, object] | None
    truncated: bool = False
    redirected: bool = False


class SalesTransport(Protocol):
    """Injected stand-in for an Etsy HTTP client. It is not a socket."""

    async def get(self, request: SalesRequest) -> SalesResponse:
        """Return one decoded JSON object for an admitted GET request."""
        ...


class EtsySalesReader:
    """Read one receipt through an injected transport, or refuse."""

    def __init__(self, transport: SalesTransport | None, *, mode: str) -> None:
        _refuse_mode(mode)
        if transport is None:
            raise EtsySalesRefused("sales transport")
        self._transport = transport

    async def read_receipt(self, shop_id: int, receipt_id: int) -> ReceiptObservation:
        """Return the complete observation. Every guard fails closed."""
        _require_identifier(shop_id, "shop_id")
        _require_identifier(receipt_id, "receipt_id")
        try:
            return await self._read_receipt(shop_id, receipt_id)
        except EtsySalesRefused as error:
            code = error.code
        except Exception:
            code = "malformed"
        # A new refusal outside the handler excludes provider exceptions and parser frames.
        raise EtsySalesRefused(code) from None

    async def _read_receipt(self, shop_id: int, receipt_id: int) -> ReceiptObservation:
        receipt_body = await self._get(_path(_RECEIPT_PATH, shop_id, receipt_id))
        receipt = _parse_receipt(receipt_body, receipt_id=receipt_id)
        transactions_body = await self._get(_path(_TRANSACTIONS_PATH, shop_id, receipt_id))
        lines = _parse_lines(
            transactions_body,
            receipt_id=receipt_id,
            currency=receipt.currency,
            divisor=receipt.totals.total_price.divisor,
            buyer_id=receipt.buyer_id,
            seller_id=receipt.seller_id,
        )
        payments_body = await self._get(_path(_PAYMENTS_PATH, shop_id, receipt_id))
        payment = _parse_payment(
            payments_body,
            shop_id=shop_id,
            receipt_id=receipt_id,
            currency=receipt.currency,
            divisor=receipt.totals.total_price.divisor,
            buyer_id=receipt.buyer_id,
        )
        independence = (
            BuyerIndependence.SELF
            if receipt.buyer_id == receipt.seller_id
            else BuyerIndependence.UNKNOWN
        )
        return ReceiptObservation(
            shop_id=shop_id,
            receipt_id=receipt_id,
            receipt_type=receipt.receipt_type,
            status=receipt.status,
            is_paid=receipt.is_paid,
            buyer_independence=independence,
            totals=receipt.totals,
            created_at=receipt.created_at,
            updated_at=receipt.updated_at,
            lines=lines,
            payment=payment,
        )

    async def _get(self, path: str) -> Mapping[str, object]:
        request = SalesRequest(method="GET", origin=ORIGIN, path=path)
        try:
            raw = cast(object, await self._transport.get(request))
        except Exception:
            raise EtsySalesRefused("transport") from None
        if not isinstance(raw, SalesResponse):
            raise EtsySalesRefused("response")
        if (
            type(raw.status) is not int
            or type(raw.truncated) is not bool
            or type(raw.redirected) is not bool
        ):
            raise EtsySalesRefused("response")
        if raw.redirected:
            raise EtsySalesRefused("redirect")
        if raw.status != 200:
            raise EtsySalesRefused("status")
        if raw.truncated:
            raise EtsySalesRefused("truncated")
        body = cast(object, raw.body)
        if body is None:
            raise EtsySalesRefused("missing")
        if not isinstance(body, Mapping):
            raise EtsySalesRefused("malformed")
        return body


@dataclass(frozen=True, slots=True)
class _ReceiptFields:
    receipt_type: int
    status: str
    is_paid: bool
    buyer_id: int
    seller_id: int
    currency: str
    totals: ReceiptTotals
    created_at: datetime
    updated_at: datetime


def _refuse_mode(mode: str) -> None:
    """Simulation is the only admitted mode. It is checked before any I/O."""
    if mode in {"draft", "live"}:
        raise EtsySalesRefused("sales live")
    if mode != "simulation":
        raise EtsySalesRefused("sales mode")


def _require_identifier(value: object, code: str) -> None:
    """A provider id is a positive int64. ``True`` is not an id."""
    if type(value) is not int or value < 1 or value > _MAX_ID:
        raise EtsySalesRefused(code)


def _path(template: str, shop_id: int, receipt_id: int) -> str:
    """Build a path from two already validated integers. No caller text."""
    return template.format(shop_id=shop_id, receipt_id=receipt_id)


def _parse_receipt(
    body: Mapping[str, object],
    *,
    receipt_id: int,
) -> _ReceiptFields:
    found_id = _positive_int(_required(body, "receipt_id", "receipt_id"), "receipt_id")
    if found_id != receipt_id:
        raise EtsySalesRefused("receipt_id")
    receipt_type = _integer(
        _required(body, "receipt_type", "receipt_type"),
        "receipt_type",
        low=0,
    )
    if receipt_type not in RECEIPT_TYPES:
        raise EtsySalesRefused("receipt_type")
    status = _text(
        _required(body, "status", "receipt_status"),
        "receipt_status",
        max_length=32,
    )
    if status not in RECEIPT_STATUSES:
        raise EtsySalesRefused("receipt_status")
    is_paid = _boolean(_required(body, "is_paid", "is_paid"), "is_paid")
    buyer_id = _positive_int(_required(body, "buyer_user_id", "buyer"), "buyer")
    seller_id = _positive_int(_required(body, "seller_user_id", "seller"), "seller")
    totals = ReceiptTotals(
        total_price=_money(_required(body, "total_price", "money"), "money"),
        subtotal=_money(_required(body, "subtotal", "money"), "money"),
        grandtotal=_money(_required(body, "grandtotal", "money"), "money"),
        total_tax_cost=_money(_required(body, "total_tax_cost", "money"), "money"),
        total_shipping_cost=_money(_required(body, "total_shipping_cost", "money"), "money"),
        total_vat_cost=_money(_required(body, "total_vat_cost", "money"), "money"),
        discount_amt=_money(_required(body, "discount_amt", "money"), "money"),
    )
    currency = totals.total_price.currency_code
    divisor = totals.total_price.divisor
    for total in (
        totals.subtotal,
        totals.grandtotal,
        totals.total_tax_cost,
        totals.total_shipping_cost,
        totals.total_vat_cost,
        totals.discount_amt,
    ):
        if total.currency_code != currency:
            raise EtsySalesRefused("currency")
        if total.divisor != divisor:
            raise EtsySalesRefused("money")
    return _ReceiptFields(
        receipt_type=receipt_type,
        status=status,
        is_paid=is_paid,
        buyer_id=buyer_id,
        seller_id=seller_id,
        currency=currency,
        totals=totals,
        created_at=_alias_timestamp(body, "create_timestamp", "created_timestamp", "timestamp"),
        updated_at=_alias_timestamp(body, "update_timestamp", "updated_timestamp", "timestamp"),
    )


def _parse_lines(
    body: Mapping[str, object],
    *,
    receipt_id: int,
    currency: str,
    divisor: int,
    buyer_id: int,
    seller_id: int,
) -> tuple[ReceiptLine, ...]:
    rows = _page(body, "transactions")
    if not rows:
        raise EtsySalesRefused("transactions")
    seen: set[int] = set()
    lines: list[ReceiptLine] = []
    for raw in rows:
        row = _mapping(raw, "transaction")
        transaction_id = _positive_int(
            _required(row, "transaction_id", "transaction"), "transaction"
        )
        if transaction_id in seen:
            raise EtsySalesRefused("duplicate")
        seen.add(transaction_id)
        found_receipt = _positive_int(_required(row, "receipt_id", "transaction"), "transaction")
        if found_receipt != receipt_id:
            raise EtsySalesRefused("transaction")
        line_buyer = _positive_int(_required(row, "buyer_user_id", "buyer"), "buyer")
        if line_buyer != buyer_id:
            raise EtsySalesRefused("buyer")
        line_seller = _positive_int(_required(row, "seller_user_id", "seller"), "seller")
        if line_seller != seller_id:
            raise EtsySalesRefused("seller")
        listing_id = _positive_int(_required(row, "listing_id", "listing"), "listing")
        product_value = row.get("product_id")
        product_id = None if product_value is None else _positive_int(product_value, "transaction")
        quantity = _integer(_required(row, "quantity", "quantity"), "quantity", low=0)
        price = _money(_required(row, "price", "money"), "money")
        if price.currency_code != currency:
            raise EtsySalesRefused("currency")
        if price.divisor != divisor:
            raise EtsySalesRefused("money")
        is_digital = _boolean(_required(row, "is_digital", "transaction"), "transaction")
        transaction_type = _provider_token(
            _required(row, "transaction_type", "transaction"),
            "transaction",
            _TRANSACTION_TYPES,
            max_length=32,
        )
        paid_value = row.get("paid_timestamp")
        lines.append(
            ReceiptLine(
                transaction_id=transaction_id,
                listing_id=listing_id,
                product_id=product_id,
                quantity=quantity,
                price=price,
                is_digital=is_digital,
                transaction_type=transaction_type,
                created_at=_alias_timestamp(
                    row, "create_timestamp", "created_timestamp", "timestamp"
                ),
                paid_at=(None if paid_value is None else _timestamp(paid_value, "timestamp")),
            )
        )
    return tuple(sorted(lines, key=lambda line: line.transaction_id))


def _parse_payment(
    body: Mapping[str, object],
    *,
    shop_id: int,
    receipt_id: int,
    currency: str,
    divisor: int,
    buyer_id: int,
) -> PaymentReading:
    rows = _page(body, "payments")
    if len(rows) != 1:
        raise EtsySalesRefused("payment")
    payment = _mapping(rows[0], "payment")
    payment_id = _positive_int(_required(payment, "payment_id", "payment_id"), "payment_id")
    found_shop = _positive_int(_required(payment, "shop_id", "payment"), "payment")
    if found_shop != shop_id:
        raise EtsySalesRefused("payment")
    found_receipt = _positive_int(_required(payment, "receipt_id", "payment"), "payment")
    if found_receipt != receipt_id:
        raise EtsySalesRefused("payment")
    payer = _positive_int(_required(payment, "buyer_user_id", "buyer"), "buyer")
    if payer != buyer_id:
        raise EtsySalesRefused("buyer")
    status = _provider_token(
        _required(payment, "status", "payment_status"),
        "payment_status",
        _PAYMENT_STATUSES,
        max_length=32,
    )
    payment_currency = _currency(_required(payment, "currency", "currency"), "currency")
    if payment_currency != currency:
        raise EtsySalesRefused("currency")
    shop_currency_value = payment.get("shop_currency")
    shop_currency = (
        None if shop_currency_value is None else _currency(shop_currency_value, "currency")
    )
    amount_gross = _money(_required(payment, "amount_gross", "money"), "money")
    if amount_gross.currency_code != payment_currency:
        raise EtsySalesRefused("currency")
    if amount_gross.divisor != divisor:
        raise EtsySalesRefused("money")
    adjusted_value = _required(payment, "adjusted_gross", "money")
    adjusted_gross = None if adjusted_value is None else _money(adjusted_value, "money")
    if adjusted_gross is not None and adjusted_gross.currency_code != payment_currency:
        raise EtsySalesRefused("currency")
    if adjusted_gross is not None and adjusted_gross.divisor != divisor:
        raise EtsySalesRefused("money")
    created_at = _alias_timestamp(payment, "create_timestamp", "created_timestamp", "timestamp")
    updated_at = _alias_timestamp(payment, "update_timestamp", "updated_timestamp", "timestamp")
    adjustments = _parse_adjustments(
        payment,
        payment_id=payment_id,
        currency=payment_currency,
        shop_currency=shop_currency,
        payment_created_at=created_at,
        payment_updated_at=updated_at,
    )
    return PaymentReading(
        payment_id=payment_id,
        status=status,
        currency=payment_currency,
        shop_currency=shop_currency,
        amount_gross=amount_gross,
        adjusted_gross=adjusted_gross,
        created_at=created_at,
        updated_at=updated_at,
        adjustments=adjustments,
    )


def _parse_adjustments(
    payment: Mapping[str, object],
    *,
    payment_id: int,
    currency: str,
    shop_currency: str | None,
    payment_created_at: datetime,
    payment_updated_at: datetime,
) -> tuple[AdjustmentReading, ...]:
    raw_adjustments = _required(payment, "payment_adjustments", "adjustments")
    if not isinstance(raw_adjustments, list):
        raise EtsySalesRefused("adjustments")
    seen_adjustments: set[int] = set()
    seen_items: set[int] = set()
    adjustments: list[AdjustmentReading] = []
    for raw in raw_adjustments:
        row = _mapping(raw, "adjustment")
        adjustment_id = _positive_int(
            _required(row, "payment_adjustment_id", "adjustment"),
            "adjustment",
        )
        if adjustment_id in seen_adjustments:
            raise EtsySalesRefused("duplicate")
        seen_adjustments.add(adjustment_id)
        found_payment = _positive_int(_required(row, "payment_id", "adjustment"), "adjustment")
        if found_payment != payment_id:
            raise EtsySalesRefused("adjustment")
        status = _provider_token(
            _required(row, "status", "adjustment_status"),
            "adjustment_status",
            _ADJUSTMENT_STATUSES,
            max_length=32,
        )
        is_success = _boolean(_required(row, "is_success", "adjustment"), "adjustment")
        total_amount = _integer(
            _required(row, "total_adjustment_amount", "adjustment"),
            "adjustment",
            low=0,
        )
        created_at, updated_at = _adjustment_timestamps(
            row, earliest=payment_created_at, latest=payment_updated_at
        )
        adjustments.append(
            AdjustmentReading(
                payment_id=payment_id,
                payment_adjustment_id=adjustment_id,
                status=status,
                is_success=is_success,
                total_amount=total_amount,
                currency=currency,
                created_at=created_at,
                updated_at=updated_at,
                items=_parse_items(
                    row,
                    adjustment_id=adjustment_id,
                    currency=currency,
                    shop_currency=shop_currency,
                    seen=seen_items,
                    adjustment_created_at=created_at,
                    payment_updated_at=payment_updated_at,
                ),
            )
        )
    return tuple(sorted(adjustments, key=lambda item: item.payment_adjustment_id))


def _parse_items(
    adjustment: Mapping[str, object],
    *,
    adjustment_id: int,
    currency: str,
    shop_currency: str | None,
    seen: set[int],
    adjustment_created_at: datetime,
    payment_updated_at: datetime,
) -> tuple[AdjustmentItemReading, ...]:
    raw_items = _required(adjustment, "payment_adjustment_items", "adjustment_item")
    if not isinstance(raw_items, list):
        raise EtsySalesRefused("adjustment_item")
    items: list[AdjustmentItemReading] = []
    for raw in raw_items:
        row = _mapping(raw, "adjustment_item")
        item_id = _positive_int(
            _required(row, "payment_adjustment_item_id", "adjustment_item"),
            "adjustment_item",
        )
        if item_id in seen:
            raise EtsySalesRefused("duplicate")
        seen.add(item_id)
        found_adjustment = _positive_int(
            _required(row, "payment_adjustment_id", "adjustment_item"),
            "adjustment_item",
        )
        if found_adjustment != adjustment_id:
            raise EtsySalesRefused("adjustment_item")
        adjustment_type_value = row.get("adjustment_type")
        adjustment_type = (
            None
            if adjustment_type_value is None
            else _provider_token(
                adjustment_type_value, "adjustment_item", _ADJUSTMENT_TYPES, max_length=64
            )
        )
        amount = _signed_int(_required(row, "amount", "adjustment_item"), "adjustment_item")
        shop_amount = _signed_int(
            _required(row, "shop_amount", "adjustment_item"),
            "adjustment_item",
        )
        transaction_value = row.get("transaction_id")
        transaction_id = (
            None
            if transaction_value is None
            else _positive_int(transaction_value, "adjustment_item")
        )
        created_at, updated_at = _adjustment_timestamps(
            row, earliest=adjustment_created_at, latest=payment_updated_at
        )
        items.append(
            AdjustmentItemReading(
                payment_adjustment_item_id=item_id,
                adjustment_type=adjustment_type,
                amount=amount,
                amount_currency=currency,
                shop_amount=shop_amount,
                shop_currency=shop_currency,
                transaction_id=transaction_id,
                created_at=created_at,
                updated_at=updated_at,
            )
        )
    return tuple(sorted(items, key=lambda item: item.payment_adjustment_item_id))


def _page(body: Mapping[str, object], code: str) -> list[object]:
    """Return one complete page. A count mismatch means truncation."""
    count = _required(body, "count", code)
    results = _required(body, "results", code)
    if type(count) is not int or count < 0:
        raise EtsySalesRefused(code)
    if not isinstance(results, list):
        raise EtsySalesRefused(code)
    if count != len(results):
        raise EtsySalesRefused("truncated")
    return results


def _required(row: Mapping[str, object], key: str, code: str) -> object:
    if key not in row:
        raise EtsySalesRefused(code)
    return row[key]


def _mapping(value: object, code: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise EtsySalesRefused(code)
    return value


def _integer(
    value: object,
    code: str,
    *,
    low: int,
    high: int | None = None,
) -> int:
    if type(value) is not int or value < low:
        raise EtsySalesRefused(code)
    if high is not None and value > high:
        raise EtsySalesRefused(code)
    return value


def _positive_int(value: object, code: str) -> int:
    return _integer(value, code, low=1, high=_MAX_ID)


def _signed_int(value: object, code: str) -> int:
    if type(value) is not int:
        raise EtsySalesRefused(code)
    return value


def _boolean(value: object, code: str) -> bool:
    if type(value) is not bool:
        raise EtsySalesRefused(code)
    return value


def _text(value: object, code: str, *, max_length: int) -> str:
    if type(value) is not str or not 1 <= len(value) <= max_length:
        raise EtsySalesRefused(code)
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise EtsySalesRefused(code)
    return value


def _provider_token(value: object, code: str, allowed: frozenset[str], *, max_length: int) -> str:
    token = _text(value, code, max_length=max_length)
    return token if token in allowed else "unknown"


def _currency(value: object, code: str) -> str:
    if type(value) is not str or len(value) != 3:
        raise EtsySalesRefused(code)
    if any(character < "A" or character > "Z" for character in value):
        raise EtsySalesRefused(code)
    return value


def _money(value: object, code: str) -> Money:
    row = _mapping(value, code)
    amount = _integer(_required(row, "amount", code), code, low=0)
    divisor = _integer(_required(row, "divisor", code), code, low=1, high=_MAX_DIVISOR)
    currency_code = _currency(_required(row, "currency_code", code), code)
    try:
        return Money(amount=amount, divisor=divisor, currency_code=currency_code)
    except ValueError:
        raise EtsySalesRefused(code) from None


def _timestamp(value: object, code: str) -> datetime:
    seconds = _integer(value, code, low=_MIN_EPOCH, high=_MAX_EPOCH)
    try:
        return datetime.fromtimestamp(seconds, UTC)
    except (OSError, OverflowError, ValueError):
        raise EtsySalesRefused(code) from None


def _alias_timestamp(
    row: Mapping[str, object],
    primary: str,
    alias: str,
    code: str,
) -> datetime:
    """Read the duplicated Etsy timestamp fields. They must not disagree."""
    primary_present = primary in row
    alias_present = alias in row
    if not primary_present and not alias_present:
        raise EtsySalesRefused(code)
    primary_value = _timestamp(row[primary], code) if primary_present else None
    alias_value = _timestamp(row[alias], code) if alias_present else None
    if primary_value is not None and alias_value is not None and primary_value != alias_value:
        raise EtsySalesRefused(code)
    if primary_value is not None:
        return primary_value
    if alias_value is not None:
        return alias_value
    raise EtsySalesRefused(code)


def _adjustment_timestamps(
    row: Mapping[str, object], *, earliest: datetime, latest: datetime
) -> tuple[datetime, datetime]:
    created_at = _alias_timestamp(row, "create_timestamp", "created_timestamp", "timestamp")
    updated_at = _alias_timestamp(row, "update_timestamp", "updated_timestamp", "timestamp")
    if not earliest <= created_at <= updated_at <= latest:
        raise EtsySalesRefused("timestamp")
    return created_at, updated_at


__all__ = [
    "ORIGIN",
    "READ_PATHS",
    "RECEIPT_STATUSES",
    "RECEIPT_TYPES",
    "AdjustmentItemReading",
    "AdjustmentReading",
    "BuyerIndependence",
    "EtsySalesReader",
    "EtsySalesRefused",
    "PaymentReading",
    "ReceiptLine",
    "ReceiptObservation",
    "ReceiptTotals",
    "SalesRequest",
    "SalesResponse",
    "SalesTransport",
]
