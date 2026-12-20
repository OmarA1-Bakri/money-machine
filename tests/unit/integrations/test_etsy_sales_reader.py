"""Simulated Etsy receipt reader. Every guard has its own synthetic fixture.

No fixture here is provider evidence. The transport is an in-process fake, the
socket is blocked, and no Etsy credential is read.
"""

from __future__ import annotations

import socket
from collections.abc import Mapping
from dataclasses import fields
from datetime import UTC, datetime
from typing import cast

import pytest

from money_machine.domain.services.sale_reconciliation import (
    BuyerIndependence,
    Money,
)
from money_machine.integrations.etsy.sales_reader import (
    ORIGIN,
    READ_PATHS,
    AdjustmentReading,
    EtsySalesReader,
    EtsySalesRefused,
    ReceiptObservation,
    SalesRequest,
    SalesResponse,
)

_SHOP = 123_456
_RECEIPT = 9_001
_TRANSACTION = 5_001
_LISTING = 6_001
_PRODUCT = 4_001
_PAYMENT = 3_001
_ADJUSTMENT = 2_501
_ITEM = 2_401
_TAX_ITEM = 2_402
_BUYER = 777_001
_SELLER = 888_001
_OTHER_BUYER = 777_002
_OTHER_SELLER = 888_002

_CREATED = 1_767_225_600  # 2026-01-01T00:00:00Z
_UPDATED = 1_767_225_700  # 2026-01-01T00:01:40Z
_PAID = 1_767_225_650  # 2026-01-01T00:00:50Z
_ADJUSTED = 1_767_225_690  # 2026-01-01T00:01:30Z

_TEMPLATE = "/v3/application/shops/{shop_id}/receipts/{receipt_id}"
_BASE = f"/v3/application/shops/{_SHOP}/receipts/{_RECEIPT}"

_SECRETS = (
    "buyer@example.invalid",
    "seller@example.invalid",
    "Private Buyer",
    "1 Secret Lane",
    "Private title",
    "Private description",
    "SECRET-SKU",
    "private variation",
    "private buyer message",
    "private seller note",
    "private reason",
    "secret-token",
)


async def test_free_text_is_replaced_in_retained_provider_tokens() -> None:
    sentinel = "buyer@example.invalid"
    item = _adjustment_item(adjustment_type=sentinel)
    adjustment = _adjustment(items=[item], status=sentinel)
    transport = FakeTransport(
        transactions=_transactions(_transaction(transaction_type=sentinel)),
        payments=_payments(_payment(adjustments=[adjustment], status=sentinel)),
    )

    observation = await _read(transport)

    assert sentinel not in repr(observation)
    assert observation.lines[0].transaction_type == "unknown"
    assert observation.payment.status == "unknown"
    assert observation.payment.adjustments[0].status == "unknown"
    assert observation.payment.adjustments[0].items[0].adjustment_type == "unknown"


async def test_transport_refusal_drops_private_exception_chain() -> None:
    sentinel = "buyer@example.invalid"
    try:
        raise ValueError(sentinel)
    except ValueError as cause:
        error = RuntimeError(sentinel)
        error.__cause__ = cause

    with pytest.raises(EtsySalesRefused, match=r"^transport$") as caught:
        await _read(FakeTransport(error=error))

    assert sentinel not in repr(caught.value)
    assert caught.value.__context__ is None
    assert caught.value.__cause__ is None


async def test_malformed_body_refusal_drops_private_exception_chain() -> None:
    sentinel = "buyer@example.invalid"

    class MalformedBody(dict[str, object]):
        def __contains__(self, key: object) -> bool:
            raise RuntimeError(sentinel)

    with pytest.raises(EtsySalesRefused, match=r"^malformed$") as caught:
        await _read(FakeTransport(receipt=MalformedBody()))

    assert sentinel not in repr(caught.value)
    assert caught.value.__context__ is None
    assert caught.value.__cause__ is None


@pytest.mark.parametrize("target", ["parent", "item"])
@pytest.mark.parametrize("problem", ["missing", "conflict", "reversed", "after_payment"])
async def test_adjustment_timing_requires_consistent_update_evidence(
    target: str, problem: str
) -> None:
    item = _adjustment_item()
    adjustment = _adjustment(items=[item])
    row = adjustment if target == "parent" else item
    if problem == "missing":
        row.pop("update_timestamp", None)
        row.pop("updated_timestamp")
    elif problem == "conflict":
        row.update(update_timestamp=_ADJUSTED + 1, updated_timestamp=_ADJUSTED)
    else:
        updated = _ADJUSTED - 1 if problem == "reversed" else _ADJUSTED + 2
        row.update(update_timestamp=updated, updated_timestamp=updated)
    payment = _payment(
        adjustments=[adjustment],
        update_timestamp=_ADJUSTED + 1,
        updated_timestamp=_ADJUSTED + 1,
    )

    assert await _refusal(FakeTransport(payments=_payments(payment))) == "timestamp"


def _usd(amount: int) -> dict[str, object]:
    return {"amount": amount, "divisor": 100, "currency_code": "USD"}


def _money(amount: int) -> Money:
    return Money(amount=amount, divisor=100, currency_code="USD")


def _receipt(**overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "receipt_id": _RECEIPT,
        "receipt_type": 0,
        "seller_user_id": _SELLER,
        "buyer_user_id": _BUYER,
        "status": "paid",
        "is_paid": True,
        "create_timestamp": _CREATED,
        "created_timestamp": _CREATED,
        "update_timestamp": _UPDATED,
        "updated_timestamp": _UPDATED,
        "total_price": _usd(1200),
        "discount_amt": _usd(200),
        "subtotal": _usd(1000),
        "total_tax_cost": _usd(80),
        "total_shipping_cost": _usd(0),
        "total_vat_cost": _usd(0),
        "grandtotal": _usd(1080),
        "seller_email": "seller@example.invalid",
        "buyer_email": "buyer@example.invalid",
        "name": "Private Buyer",
        "first_line": "1 Secret Lane",
        "message_from_buyer": "private buyer message",
        "message_from_seller": "private seller note",
    }
    body.update(overrides)
    return body


def _transaction(**overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "transaction_id": _TRANSACTION,
        "receipt_id": _RECEIPT,
        "seller_user_id": _SELLER,
        "buyer_user_id": _BUYER,
        "listing_id": _LISTING,
        "product_id": _PRODUCT,
        "quantity": 1,
        "price": _usd(1200),
        "is_digital": True,
        "transaction_type": "listing",
        "create_timestamp": _CREATED,
        "created_timestamp": _CREATED,
        "paid_timestamp": _PAID,
        "title": "Private title",
        "description": "Private description",
        "sku": "SECRET-SKU",
        "variations": [{"value": "private variation"}],
    }
    body.update(overrides)
    return body


def _adjustment_item(**overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "payment_adjustment_id": _ADJUSTMENT,
        "payment_adjustment_item_id": _ITEM,
        "adjustment_type": "refund",
        "amount": 250,
        "shop_amount": 250,
        "transaction_id": _TRANSACTION,
        "created_timestamp": _ADJUSTED,
        "updated_timestamp": _ADJUSTED,
    }
    body.update(overrides)
    return body


def _adjustment(
    *, items: list[dict[str, object]] | None = None, **overrides: object
) -> dict[str, object]:
    body: dict[str, object] = {
        "payment_adjustment_id": _ADJUSTMENT,
        "payment_id": _PAYMENT,
        "status": "completed",
        "is_success": True,
        "total_adjustment_amount": 270,
        "reason_code": "private reason",
        "create_timestamp": _ADJUSTED,
        "created_timestamp": _ADJUSTED,
        "update_timestamp": _ADJUSTED,
        "updated_timestamp": _ADJUSTED,
        "payment_adjustment_items": (
            [
                _adjustment_item(),
                _adjustment_item(
                    payment_adjustment_item_id=_TAX_ITEM,
                    adjustment_type="tax",
                    amount=20,
                    shop_amount=20,
                    transaction_id=None,
                ),
            ]
            if items is None
            else items
        ),
    }
    body.update(overrides)
    return body


def _payment(
    *, adjustments: list[dict[str, object]] | None = None, **overrides: object
) -> dict[str, object]:
    body: dict[str, object] = {
        "payment_id": _PAYMENT,
        "buyer_user_id": _BUYER,
        "shop_id": _SHOP,
        "receipt_id": _RECEIPT,
        "amount_gross": _usd(1080),
        "adjusted_gross": _usd(810),
        "currency": "USD",
        "shop_currency": "USD",
        "status": "settled",
        "create_timestamp": _CREATED,
        "created_timestamp": _CREATED,
        "update_timestamp": _UPDATED,
        "updated_timestamp": _UPDATED,
        "shipping_user_id": 999_001,
        "shipping_address_id": 999_002,
        "payment_adjustments": [_adjustment()] if adjustments is None else adjustments,
    }
    body.update(overrides)
    return body


def _transactions(*rows: dict[str, object]) -> dict[str, object]:
    return {"count": len(rows), "results": list(rows)}


def _payments(*rows: dict[str, object]) -> dict[str, object]:
    return {"count": len(rows), "results": list(rows)}


def _response_key(path: str) -> str:
    if path.endswith("/transactions"):
        return "transactions"
    if path.endswith("/payments"):
        return "payments"
    return "receipt"


class FakeTransport:
    """In-process fixture transport. It records calls and opens no socket."""

    def __init__(
        self,
        *,
        receipt: Mapping[str, object] | None = None,
        transactions: Mapping[str, object] | None = None,
        payments: Mapping[str, object] | None = None,
        overrides: Mapping[str, SalesResponse] | None = None,
        error: Exception | None = None,
    ) -> None:
        self.responses: dict[str, Mapping[str, object]] = {
            "receipt": _receipt() if receipt is None else receipt,
            "transactions": _transactions(_transaction()) if transactions is None else transactions,
            "payments": _payments(_payment()) if payments is None else payments,
        }
        self.overrides = {} if overrides is None else dict(overrides)
        self.error = error
        self.calls: list[SalesRequest] = []

    async def get(self, request: SalesRequest) -> SalesResponse:
        self.calls.append(request)
        if self.error is not None:
            raise self.error
        key = _response_key(request.path)
        if key in self.overrides:
            return self.overrides[key]
        return SalesResponse(status=200, body=self.responses[key])


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:  # pyright: ignore[reportUnusedFunction]
    def _blocked(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("socket")

    monkeypatch.setattr(socket.socket, "connect", _blocked)
    monkeypatch.setattr(socket.socket, "connect_ex", _blocked)
    monkeypatch.setattr(socket, "create_connection", _blocked)
    for name in (
        "ETSY_API_KEY",
        "ETSY_SHARED_SECRET",
        "ETSY_ACCESS_TOKEN",
        "ETSY_REFRESH_TOKEN",
        "ETSY_SHOP_ID",
    ):
        monkeypatch.delenv(name, raising=False)


def _reader(transport: FakeTransport, *, mode: str = "simulation") -> EtsySalesReader:
    return EtsySalesReader(transport, mode=mode)


async def _read(
    transport: FakeTransport | None = None,
    *,
    shop_id: int = _SHOP,
    receipt_id: int = _RECEIPT,
) -> ReceiptObservation:
    selected = FakeTransport() if transport is None else transport
    return await _reader(selected).read_receipt(shop_id, receipt_id)


async def _refusal(
    transport: FakeTransport,
    *,
    shop_id: int = _SHOP,
    receipt_id: int = _RECEIPT,
) -> str:
    with pytest.raises(EtsySalesRefused) as caught:
        await _reader(transport).read_receipt(shop_id, receipt_id)
    return caught.value.code


class TestMode:
    """Simulation is the only admitted mode and it is checked before I/O."""

    def test_draft_is_refused_before_the_transport_can_be_used(self) -> None:
        transport = FakeTransport()
        with pytest.raises(EtsySalesRefused) as caught:
            _reader(transport, mode="draft")
        assert caught.value.code == "sales live"
        assert transport.calls == []

    def test_live_is_refused_before_the_transport_can_be_used(self) -> None:
        transport = FakeTransport()
        with pytest.raises(EtsySalesRefused) as caught:
            _reader(transport, mode="live")
        assert caught.value.code == "sales live"
        assert transport.calls == []

    @pytest.mark.parametrize("mode", ["fixture", "api", "SIMULATION", ""])
    def test_an_unknown_mode_is_refused(self, mode: str) -> None:
        transport = FakeTransport()
        with pytest.raises(EtsySalesRefused) as caught:
            _reader(transport, mode=mode)
        assert caught.value.code == "sales mode"
        assert transport.calls == []

    def test_live_wins_over_a_missing_transport(self) -> None:
        with pytest.raises(EtsySalesRefused) as caught:
            EtsySalesReader(None, mode="live")
        assert caught.value.code == "sales live"

    def test_simulation_refuses_a_missing_transport(self) -> None:
        with pytest.raises(EtsySalesRefused) as caught:
            EtsySalesReader(None, mode="simulation")
        assert caught.value.code == "sales transport"


class TestRequest:
    """Three fixed GET paths, two validated positive identifiers, no URL."""

    def test_the_admitted_paths_are_only_the_three_receipt_reads(self) -> None:
        assert (
            frozenset(
                {
                    _TEMPLATE,
                    _TEMPLATE + "/transactions",
                    _TEMPLATE + "/payments",
                }
            )
            == READ_PATHS
        )

    async def test_calls_are_fixed_get_paths_at_the_fixed_origin(self) -> None:
        transport = FakeTransport()

        observation = await _read(transport)

        assert transport.calls == [
            SalesRequest(method="GET", origin=ORIGIN, path=_BASE),
            SalesRequest(method="GET", origin=ORIGIN, path=_BASE + "/transactions"),
            SalesRequest(method="GET", origin=ORIGIN, path=_BASE + "/payments"),
        ]
        assert ORIGIN == "https://openapi.etsy.com"
        assert observation.shop_id == _SHOP

    async def test_the_observation_has_no_raw_body_or_request(self) -> None:
        observation = await _read()

        names = {field.name for field in fields(ReceiptObservation)}
        assert "body" not in names
        assert "request" not in names
        assert "raw" not in names
        assert not hasattr(observation, "body")

    @pytest.mark.parametrize("value", [0, -1, True, "1", 1.0, 2**63])
    async def test_a_bad_shop_id_is_refused_before_any_call(self, value: object) -> None:
        transport = FakeTransport()

        with pytest.raises(EtsySalesRefused) as caught:
            await _reader(transport).read_receipt(cast(int, value), _RECEIPT)

        assert caught.value.code == "shop_id"
        assert transport.calls == []

    @pytest.mark.parametrize("value", [0, -1, False, "1", 1.0, 2**63])
    async def test_a_bad_receipt_id_is_refused_before_any_call(self, value: object) -> None:
        transport = FakeTransport()

        with pytest.raises(EtsySalesRefused) as caught:
            await _reader(transport).read_receipt(_SHOP, cast(int, value))

        assert caught.value.code == "receipt_id"
        assert transport.calls == []


class TestEnvelope:
    """Every transport envelope defect is refused with a fixed code."""

    @pytest.mark.parametrize(
        ("response", "code"),
        [
            (SalesResponse(status=302, body={}), "status"),
            (SalesResponse(status=500, body={}), "status"),
            (SalesResponse(status=200, body={}, redirected=True), "redirect"),
            (SalesResponse(status=200, body={}, truncated=True), "truncated"),
            (SalesResponse(status=200, body=None), "missing"),
            (
                SalesResponse(
                    status=200,
                    body=cast(Mapping[str, object], ["not", "a", "mapping"]),
                ),
                "malformed",
            ),
        ],
    )
    async def test_a_bad_receipt_response_is_refused(
        self,
        response: SalesResponse,
        code: str,
    ) -> None:
        transport = FakeTransport(overrides={"receipt": response})

        assert await _refusal(transport) == code
        assert len(transport.calls) == 1

    async def test_a_redirect_is_refused_even_with_a_200_status(self) -> None:
        transport = FakeTransport(
            overrides={"receipt": SalesResponse(status=200, body={}, redirected=True)}
        )

        assert await _refusal(transport) == "redirect"

    async def test_a_wrong_response_type_is_refused(self) -> None:
        transport = FakeTransport(overrides={"receipt": cast(SalesResponse, "not-a-response")})

        assert await _refusal(transport) == "response"

    @pytest.mark.parametrize(
        "response",
        [
            SalesResponse(status=True, body={}),
            SalesResponse(status=200, body={}, truncated=cast(bool, 1)),
            SalesResponse(status=200, body={}, redirected=cast(bool, "yes")),
        ],
    )
    async def test_a_wrongly_typed_envelope_field_is_refused(
        self,
        response: SalesResponse,
    ) -> None:
        transport = FakeTransport(overrides={"receipt": response})

        assert await _refusal(transport) == "response"

    async def test_a_transport_exception_is_scrubbed(self) -> None:
        secret = "secret-token"
        transport = FakeTransport(error=RuntimeError(f"provider said {secret}"))

        with pytest.raises(EtsySalesRefused) as caught:
            await _reader(transport).read_receipt(_SHOP, _RECEIPT)

        assert caught.value.code == "transport"
        assert caught.value.__cause__ is None
        assert caught.value.__suppress_context__ is True
        assert secret not in str(caught.value)
        assert secret not in repr(caught.value)

    async def test_a_refused_receipt_stops_before_transactions(self) -> None:
        transport = FakeTransport(receipt=_receipt(receipt_id=_RECEIPT + 1))

        assert await _refusal(transport) == "receipt_id"
        assert len(transport.calls) == 1

    async def test_a_refused_transactions_read_stops_before_payments(self) -> None:
        transport = FakeTransport(transactions={"count": 2, "results": []})

        assert await _refusal(transport) == "truncated"
        assert len(transport.calls) == 2


class TestReceipt:
    """Identity, status, money and timestamps from one receipt."""

    async def test_a_paid_receipt_becomes_a_typed_observation(self) -> None:
        observation = await _read()

        assert observation.shop_id == _SHOP
        assert observation.receipt_id == _RECEIPT
        assert observation.receipt_type == 0
        assert observation.status == "paid"
        assert observation.is_paid is True
        assert observation.buyer_independence is BuyerIndependence.UNKNOWN
        assert observation.created_at == datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
        assert observation.updated_at == datetime(2026, 1, 1, 0, 1, 40, tzinfo=UTC)
        assert isinstance(observation.totals.subtotal, Money)
        assert observation.totals.total_price == _money(1200)
        assert observation.totals.discount_amt == _money(200)
        assert observation.totals.subtotal == _money(1000)
        assert observation.totals.total_tax_cost == _money(80)
        assert observation.totals.total_shipping_cost == _money(0)
        assert observation.totals.total_vat_cost == _money(0)
        assert observation.totals.grandtotal == _money(1080)

    async def test_the_line_is_preserved_without_arithmetic(self) -> None:
        observation = await _read()
        line = observation.lines[0]

        assert line.transaction_id == _TRANSACTION
        assert line.listing_id == _LISTING
        assert line.product_id == _PRODUCT
        assert line.quantity == 1
        assert line.price == _money(1200)
        assert line.is_digital is True
        assert line.transaction_type == "listing"
        assert line.created_at == datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
        assert line.paid_at == datetime(2026, 1, 1, 0, 0, 50, tzinfo=UTC)

    async def test_the_payment_and_adjustments_are_preserved(self) -> None:
        observation = await _read()
        payment = observation.payment

        assert payment.payment_id == _PAYMENT
        assert payment.status == "settled"
        assert payment.currency == "USD"
        assert payment.shop_currency == "USD"
        assert payment.amount_gross == _money(1080)
        assert payment.adjusted_gross == _money(810)
        assert payment.created_at == datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
        assert payment.updated_at == datetime(2026, 1, 1, 0, 1, 40, tzinfo=UTC)

        adjustment = payment.adjustments[0]
        assert isinstance(adjustment, AdjustmentReading)
        assert adjustment.payment_id == _PAYMENT
        assert adjustment.payment_adjustment_id == _ADJUSTMENT
        assert adjustment.status == "completed"
        assert adjustment.is_success is True
        assert adjustment.total_amount == 270
        assert adjustment.currency == "USD"
        assert adjustment.created_at == datetime.fromtimestamp(_ADJUSTED, UTC)
        assert adjustment.updated_at == datetime.fromtimestamp(_ADJUSTED, UTC)
        assert [item.payment_adjustment_item_id for item in adjustment.items] == [
            _ITEM,
            _TAX_ITEM,
        ]
        assert adjustment.items[0].adjustment_type == "refund"
        assert adjustment.items[0].created_at == datetime.fromtimestamp(_ADJUSTED, UTC)
        assert adjustment.items[0].updated_at == datetime.fromtimestamp(_ADJUSTED, UTC)
        assert adjustment.items[0].amount == 250
        assert adjustment.items[0].amount_currency == "USD"
        assert adjustment.items[0].shop_amount == 250
        assert adjustment.items[0].shop_currency == "USD"
        assert adjustment.items[0].transaction_id == _TRANSACTION
        assert adjustment.items[1].adjustment_type == "tax"
        assert adjustment.items[1].amount == 20
        assert adjustment.items[1].transaction_id is None

    @pytest.mark.parametrize(
        "status",
        [
            "paid",
            "completed",
            "open",
            "payment processing",
            "canceled",
            "fully refunded",
            "partially refunded",
        ],
    )
    async def test_every_documented_receipt_status_is_admitted(self, status: str) -> None:
        observation = await _read(FakeTransport(receipt=_receipt(status=status)))

        assert observation.status == status

    async def test_an_unknown_receipt_status_is_refused(self) -> None:
        transport = FakeTransport(receipt=_receipt(status="maybe"))

        assert await _refusal(transport) == "receipt_status"

    async def test_a_mismatched_receipt_id_is_refused(self) -> None:
        transport = FakeTransport(receipt=_receipt(receipt_id=_RECEIPT + 1))

        assert await _refusal(transport) == "receipt_id"

    async def test_a_missing_receipt_id_is_refused(self) -> None:
        body = _receipt()
        del body["receipt_id"]
        transport = FakeTransport(receipt=body)

        assert await _refusal(transport) == "receipt_id"

    async def test_a_missing_or_wrong_is_paid_is_refused(self) -> None:
        body = _receipt()
        del body["is_paid"]
        assert await _refusal(FakeTransport(receipt=body)) == "is_paid"
        assert await _refusal(FakeTransport(receipt=_receipt(is_paid="true"))) == "is_paid"

    async def test_an_unknown_receipt_type_is_refused(self) -> None:
        transport = FakeTransport(receipt=_receipt(receipt_type=2))

        assert await _refusal(transport) == "receipt_type"

    async def test_a_missing_receipt_type_or_status_is_refused(self) -> None:
        without_type = _receipt()
        del without_type["receipt_type"]
        assert await _refusal(FakeTransport(receipt=without_type)) == "receipt_type"

        without_status = _receipt()
        del without_status["status"]
        assert await _refusal(FakeTransport(receipt=without_status)) == "receipt_status"

    @pytest.mark.parametrize("value", [0, -1, True, "buyer"])
    async def test_a_non_identifier_buyer_or_seller_is_refused(
        self,
        value: object,
    ) -> None:
        assert await _refusal(FakeTransport(receipt=_receipt(buyer_user_id=value))) == "buyer"
        assert await _refusal(FakeTransport(receipt=_receipt(seller_user_id=value))) == "seller"

    async def test_a_missing_seller_or_buyer_is_refused(self) -> None:
        without_seller = _receipt()
        del without_seller["seller_user_id"]
        assert await _refusal(FakeTransport(receipt=without_seller)) == "seller"

        without_buyer = _receipt()
        del without_buyer["buyer_user_id"]
        assert await _refusal(FakeTransport(receipt=without_buyer)) == "buyer"

    async def test_a_matching_buyer_and_seller_is_reported_without_ids(self) -> None:
        transport = FakeTransport(
            receipt=_receipt(buyer_user_id=_SELLER, seller_user_id=_SELLER),
            transactions=_transactions(_transaction(buyer_user_id=_SELLER, seller_user_id=_SELLER)),
            payments=_payments(_payment(buyer_user_id=_SELLER)),
        )

        observation = await _read(transport)

        assert observation.buyer_independence is BuyerIndependence.SELF
        assert str(_SELLER) not in repr(observation)

    @pytest.mark.parametrize(
        "field",
        [
            "total_price",
            "discount_amt",
            "subtotal",
            "total_tax_cost",
            "total_shipping_cost",
            "total_vat_cost",
            "grandtotal",
        ],
    )
    async def test_a_missing_receipt_money_field_is_refused(self, field: str) -> None:
        body = _receipt()
        del body[field]
        transport = FakeTransport(receipt=body)

        assert await _refusal(transport) == "money"

    @pytest.mark.parametrize(
        "money",
        [
            {"amount": True, "divisor": 100, "currency_code": "USD"},
            {"amount": 1000, "divisor": 0, "currency_code": "USD"},
            {"amount": 1000, "divisor": 100, "currency_code": "usd"},
            {"amount": 1000, "divisor": 100, "currency_code": "USDX"},
            {"amount": -1, "divisor": 100, "currency_code": "USD"},
            {"amount": 1000, "divisor": 100},
        ],
    )
    async def test_a_malformed_receipt_money_value_is_refused(
        self,
        money: dict[str, object],
    ) -> None:
        transport = FakeTransport(receipt=_receipt(subtotal=money))

        assert await _refusal(transport) == "money"

    async def test_a_line_currency_must_match_the_receipt_currency(self) -> None:
        transport = FakeTransport(
            transactions=_transactions(
                _transaction(price={"amount": 1200, "divisor": 100, "currency_code": "EUR"})
            )
        )

        assert await _refusal(transport) == "currency"

    async def test_a_payment_currency_must_match_the_receipt_currency(self) -> None:
        transport = FakeTransport(payments=_payments(_payment(currency="EUR")))

        assert await _refusal(transport) == "currency"

    async def test_a_payment_money_currency_must_match_the_payment_currency(self) -> None:
        transport = FakeTransport(
            payments=_payments(
                _payment(
                    amount_gross={
                        "amount": 1080,
                        "divisor": 100,
                        "currency_code": "EUR",
                    }
                )
            )
        )

        assert await _refusal(transport) == "currency"

    async def test_a_receipt_total_divisor_must_match_the_total_price(self) -> None:
        transport = FakeTransport(
            receipt=_receipt(subtotal={"amount": 1000, "divisor": 1, "currency_code": "USD"})
        )

        assert await _refusal(transport) == "money"

    async def test_a_line_divisor_must_match_the_receipt_divisor(self) -> None:
        transport = FakeTransport(
            transactions=_transactions(
                _transaction(price={"amount": 1200, "divisor": 1, "currency_code": "USD"})
            )
        )

        assert await _refusal(transport) == "money"

    @pytest.mark.parametrize("field", ["amount_gross", "adjusted_gross"])
    async def test_a_payment_divisor_must_match_the_receipt_divisor(
        self,
        field: str,
    ) -> None:
        body = _payment()
        body[field] = {"amount": 1080, "divisor": 1, "currency_code": "USD"}
        transport = FakeTransport(payments=_payments(body))

        assert await _refusal(transport) == "money"

    async def test_a_missing_create_timestamp_is_refused(self) -> None:
        body = _receipt()
        del body["create_timestamp"]
        del body["created_timestamp"]
        transport = FakeTransport(receipt=body)

        assert await _refusal(transport) == "timestamp"

    async def test_conflicting_timestamp_aliases_are_refused(self) -> None:
        transport = FakeTransport(receipt=_receipt(created_timestamp=_CREATED + 1))

        assert await _refusal(transport) == "timestamp"

    async def test_the_created_alias_is_used_when_the_primary_is_absent(self) -> None:
        body = _receipt()
        del body["create_timestamp"]
        observation = await _read(FakeTransport(receipt=body))

        assert observation.created_at == datetime(2026, 1, 1, 0, 0, tzinfo=UTC)

    @pytest.mark.parametrize("value", [True, 0, -1, "1767225600"])
    async def test_an_invalid_timestamp_is_refused(self, value: object) -> None:
        transport = FakeTransport(receipt=_receipt(create_timestamp=value))

        assert await _refusal(transport) == "timestamp"

    async def test_an_optional_paid_time_can_be_missing(self) -> None:
        observation = await _read(
            FakeTransport(transactions=_transactions(_transaction(paid_timestamp=None)))
        )

        assert observation.lines[0].paid_at is None

    async def test_an_optional_product_id_can_be_missing(self) -> None:
        observation = await _read(
            FakeTransport(transactions=_transactions(_transaction(product_id=None)))
        )

        assert observation.lines[0].product_id is None

    async def test_an_optional_adjusted_gross_can_be_missing(self) -> None:
        observation = await _read(FakeTransport(payments=_payments(_payment(adjusted_gross=None))))

        assert observation.payment.adjusted_gross is None

    async def test_an_optional_shop_currency_can_be_missing(self) -> None:
        observation = await _read(FakeTransport(payments=_payments(_payment(shop_currency=None))))

        assert observation.payment.shop_currency is None

    async def test_absent_optional_keys_are_preserved_as_unknown(self) -> None:
        transaction = _transaction()
        del transaction["product_id"]
        del transaction["paid_timestamp"]
        payment = _payment()
        del payment["shop_currency"]
        observation = await _read(
            FakeTransport(
                transactions=_transactions(transaction),
                payments=_payments(payment),
            )
        )

        assert observation.lines[0].product_id is None
        assert observation.lines[0].paid_at is None
        assert observation.payment.shop_currency is None

    async def test_a_missing_adjusted_gross_key_is_refused(self) -> None:
        payment = _payment()
        del payment["adjusted_gross"]
        transport = FakeTransport(payments=_payments(payment))

        assert await _refusal(transport) == "money"


class TestTransactions:
    """Completeness, identity and line fields from the transactions read."""

    @pytest.mark.parametrize(
        "body",
        [
            {"results": []},
            {"count": "1", "results": []},
            {"count": 0, "results": {}},
            {"count": 0},
        ],
    )
    async def test_a_malformed_transactions_envelope_is_refused(
        self,
        body: dict[str, object],
    ) -> None:
        transport = FakeTransport(transactions=body)

        assert await _refusal(transport) == "transactions"

    async def test_a_count_that_exceeds_the_page_is_truncated(self) -> None:
        transport = FakeTransport(transactions={"count": 2, "results": [_transaction()]})

        assert await _refusal(transport) == "truncated"

    async def test_a_count_below_the_page_is_conflicting(self) -> None:
        transport = FakeTransport(transactions={"count": 0, "results": [_transaction()]})

        assert await _refusal(transport) == "truncated"

    async def test_an_empty_transactions_page_is_incomplete(self) -> None:
        transport = FakeTransport(transactions={"count": 0, "results": []})

        assert await _refusal(transport) == "transactions"

    async def test_a_non_mapping_transaction_row_is_refused(self) -> None:
        transport = FakeTransport(
            transactions={"count": 1, "results": [cast(dict[str, object], "row")]}
        )

        assert await _refusal(transport) == "transaction"

    async def test_duplicate_transaction_ids_are_refused(self) -> None:
        transport = FakeTransport(transactions=_transactions(_transaction(), _transaction()))

        assert await _refusal(transport) == "duplicate"

    @pytest.mark.parametrize("value", [None, 0, -1, True, "5001"])
    async def test_a_bad_transaction_id_is_refused(self, value: object) -> None:
        body = _transaction()
        body["transaction_id"] = value
        transport = FakeTransport(transactions=_transactions(body))

        assert await _refusal(transport) == "transaction"

    @pytest.mark.parametrize("value", [0, -1, True, "4001"])
    async def test_an_invalid_product_id_is_refused(self, value: object) -> None:
        transport = FakeTransport(transactions=_transactions(_transaction(product_id=value)))

        assert await _refusal(transport) == "transaction"

    @pytest.mark.parametrize("value", [1, True, ""])
    async def test_a_non_string_transaction_type_is_refused(
        self,
        value: object,
    ) -> None:
        transport = FakeTransport(transactions=_transactions(_transaction(transaction_type=value)))

        assert await _refusal(transport) == "transaction"

    async def test_a_transaction_for_another_receipt_is_refused(self) -> None:
        transport = FakeTransport(transactions=_transactions(_transaction(receipt_id=_RECEIPT + 1)))

        assert await _refusal(transport) == "transaction"

    @pytest.mark.parametrize("listing", [None, 0, -1, "6001", True])
    async def test_a_missing_or_invalid_listing_id_is_refused(
        self,
        listing: object,
    ) -> None:
        transport = FakeTransport(transactions=_transactions(_transaction(listing_id=listing)))

        assert await _refusal(transport) == "listing"

    @pytest.mark.parametrize("quantity", [True, -1, "1"])
    async def test_an_invalid_quantity_is_refused(self, quantity: object) -> None:
        transport = FakeTransport(transactions=_transactions(_transaction(quantity=quantity)))

        assert await _refusal(transport) == "quantity"

    async def test_a_missing_transaction_price_is_refused(self) -> None:
        body = _transaction()
        del body["price"]
        transport = FakeTransport(transactions=_transactions(body))

        assert await _refusal(transport) == "money"

    @pytest.mark.parametrize("field", ["is_digital", "transaction_type"])
    async def test_a_missing_line_classifier_is_refused(self, field: str) -> None:
        body = _transaction()
        del body[field]
        transport = FakeTransport(transactions=_transactions(body))

        assert await _refusal(transport) == "transaction"

    async def test_a_mismatched_line_buyer_or_seller_is_refused(self) -> None:
        buyer = FakeTransport(transactions=_transactions(_transaction(buyer_user_id=_OTHER_BUYER)))
        seller = FakeTransport(
            transactions=_transactions(_transaction(seller_user_id=_OTHER_SELLER))
        )

        assert await _refusal(buyer) == "buyer"
        assert await _refusal(seller) == "seller"

    @pytest.mark.parametrize("value", [True, 0, -1])
    async def test_an_invalid_paid_timestamp_is_refused(self, value: object) -> None:
        transport = FakeTransport(transactions=_transactions(_transaction(paid_timestamp=value)))

        assert await _refusal(transport) == "timestamp"


class TestPayments:
    """Exactly one payment, bound to this receipt and shop."""

    @pytest.mark.parametrize(
        "body",
        [
            {"results": []},
            {"count": "1", "results": []},
            {"count": 0, "results": {}},
            {"count": 0},
        ],
    )
    async def test_a_malformed_payments_envelope_is_refused(
        self,
        body: dict[str, object],
    ) -> None:
        transport = FakeTransport(payments=body)

        assert await _refusal(transport) == "payments"

    async def test_a_truncated_payment_page_is_refused(self) -> None:
        transport = FakeTransport(payments={"count": 2, "results": [_payment()]})

        assert await _refusal(transport) == "truncated"

    async def test_zero_payments_is_refused(self) -> None:
        transport = FakeTransport(payments={"count": 0, "results": []})

        assert await _refusal(transport) == "payment"

    async def test_more_than_one_payment_is_refused(self) -> None:
        transport = FakeTransport(payments=_payments(_payment(), _payment(payment_id=_PAYMENT + 1)))

        assert await _refusal(transport) == "payment"

    async def test_a_non_mapping_payment_row_is_refused(self) -> None:
        transport = FakeTransport(
            payments={"count": 1, "results": [cast(dict[str, object], "row")]}
        )

        assert await _refusal(transport) == "payment"

    async def test_a_missing_payment_id_is_refused(self) -> None:
        body = _payment()
        del body["payment_id"]
        transport = FakeTransport(payments=_payments(body))

        assert await _refusal(transport) == "payment_id"

    @pytest.mark.parametrize("field", ["shop_id", "receipt_id"])
    async def test_a_payment_for_another_shop_or_receipt_is_refused(
        self,
        field: str,
    ) -> None:
        body = _payment()
        body[field] = 1
        transport = FakeTransport(payments=_payments(body))

        assert await _refusal(transport) == "payment"

    async def test_a_payment_buyer_mismatch_is_refused(self) -> None:
        transport = FakeTransport(payments=_payments(_payment(buyer_user_id=_OTHER_BUYER)))

        assert await _refusal(transport) == "buyer"

    async def test_a_missing_or_empty_payment_status_is_refused(self) -> None:
        missing = _payment()
        del missing["status"]
        assert await _refusal(FakeTransport(payments=_payments(missing))) == "payment_status"
        assert (
            await _refusal(FakeTransport(payments=_payments(_payment(status=""))))
            == "payment_status"
        )

    async def test_an_authed_payment_status_is_preserved(self) -> None:
        observation = await _read(FakeTransport(payments=_payments(_payment(status="authed"))))

        assert observation.payment.status == "authed"

    async def test_a_missing_payment_currency_is_refused(self) -> None:
        body = _payment()
        del body["currency"]
        transport = FakeTransport(payments=_payments(body))

        assert await _refusal(transport) == "currency"

    async def test_a_missing_gross_is_refused(self) -> None:
        body = _payment()
        del body["amount_gross"]
        transport = FakeTransport(payments=_payments(body))

        assert await _refusal(transport) == "money"

    async def test_a_malformed_adjusted_gross_is_refused(self) -> None:
        transport = FakeTransport(
            payments=_payments(
                _payment(adjusted_gross={"amount": -1, "divisor": 100, "currency_code": "USD"})
            )
        )

        assert await _refusal(transport) == "money"

    async def test_a_missing_payment_timestamp_is_refused(self) -> None:
        body = _payment()
        del body["create_timestamp"]
        del body["created_timestamp"]
        transport = FakeTransport(payments=_payments(body))

        assert await _refusal(transport) == "timestamp"

    async def test_a_conflicting_payment_timestamp_alias_is_refused(self) -> None:
        transport = FakeTransport(payments=_payments(_payment(updated_timestamp=_UPDATED + 1)))

        assert await _refusal(transport) == "timestamp"


class TestAdjustments:
    """Adjustments keep their provider identity, status and raw amounts."""

    async def test_a_missing_adjustment_list_is_refused(self) -> None:
        body = _payment()
        del body["payment_adjustments"]
        transport = FakeTransport(payments=_payments(body))

        assert await _refusal(transport) == "adjustments"

    async def test_a_non_list_adjustment_list_is_refused(self) -> None:
        transport = FakeTransport(payments=_payments(_payment(payment_adjustments={})))

        assert await _refusal(transport) == "adjustments"

    async def test_a_non_mapping_adjustment_row_is_refused(self) -> None:
        transport = FakeTransport(
            payments=_payments(_payment(adjustments=[cast(dict[str, object], "row")]))
        )

        assert await _refusal(transport) == "adjustment"

    async def test_a_missing_adjustment_id_is_refused(self) -> None:
        body = _adjustment()
        del body["payment_adjustment_id"]
        transport = FakeTransport(payments=_payments(_payment(adjustments=[body])))

        assert await _refusal(transport) == "adjustment"

    async def test_duplicate_adjustment_ids_are_refused(self) -> None:
        transport = FakeTransport(
            payments=_payments(_payment(adjustments=[_adjustment(), _adjustment()]))
        )

        assert await _refusal(transport) == "duplicate"

    async def test_an_adjustment_for_another_payment_is_refused(self) -> None:
        transport = FakeTransport(
            payments=_payments(_payment(adjustments=[_adjustment(payment_id=_PAYMENT + 1)]))
        )

        assert await _refusal(transport) == "adjustment"

    async def test_a_missing_adjustment_status_is_refused(self) -> None:
        body = _adjustment()
        del body["status"]
        transport = FakeTransport(payments=_payments(_payment(adjustments=[body])))

        assert await _refusal(transport) == "adjustment_status"

    async def test_a_non_boolean_success_flag_is_refused(self) -> None:
        transport = FakeTransport(
            payments=_payments(_payment(adjustments=[_adjustment(is_success=1)]))
        )

        assert await _refusal(transport) == "adjustment"

    @pytest.mark.parametrize("amount", [-1, True, "270"])
    async def test_an_invalid_adjustment_total_is_refused(self, amount: object) -> None:
        transport = FakeTransport(
            payments=_payments(_payment(adjustments=[_adjustment(total_adjustment_amount=amount)]))
        )

        assert await _refusal(transport) == "adjustment"

    async def test_a_missing_adjustment_total_is_refused(self) -> None:
        body = _adjustment()
        del body["total_adjustment_amount"]
        transport = FakeTransport(payments=_payments(_payment(adjustments=[body])))

        assert await _refusal(transport) == "adjustment"

    async def test_a_missing_adjustment_timestamp_is_refused(self) -> None:
        body = _adjustment()
        del body["create_timestamp"]
        del body["created_timestamp"]
        transport = FakeTransport(payments=_payments(_payment(adjustments=[body])))

        assert await _refusal(transport) == "timestamp"

    async def test_a_missing_adjustment_items_list_is_refused(self) -> None:
        body = _adjustment()
        del body["payment_adjustment_items"]
        transport = FakeTransport(payments=_payments(_payment(adjustments=[body])))

        assert await _refusal(transport) == "adjustment_item"

    async def test_a_non_list_adjustment_items_value_is_refused(self) -> None:
        transport = FakeTransport(
            payments=_payments(
                _payment(
                    adjustments=[
                        _adjustment(payment_adjustment_items=cast(list[dict[str, object]], {}))
                    ]
                )
            )
        )

        assert await _refusal(transport) == "adjustment_item"

    async def test_a_non_mapping_adjustment_item_is_refused(self) -> None:
        transport = FakeTransport(
            payments=_payments(
                _payment(
                    adjustments=[
                        _adjustment(payment_adjustment_items=[cast(dict[str, object], "item")])
                    ]
                )
            )
        )

        assert await _refusal(transport) == "adjustment_item"

    @pytest.mark.parametrize("value", [None, 0, -1, "2401", True])
    async def test_a_bad_adjustment_item_id_is_refused(self, value: object) -> None:
        transport = FakeTransport(
            payments=_payments(
                _payment(
                    adjustments=[
                        _adjustment(
                            payment_adjustment_items=[
                                _adjustment_item(payment_adjustment_item_id=value)
                            ]
                        )
                    ]
                )
            )
        )

        assert await _refusal(transport) == "adjustment_item"

    async def test_duplicate_adjustment_item_ids_are_refused(self) -> None:
        transport = FakeTransport(
            payments=_payments(
                _payment(
                    adjustments=[
                        _adjustment(
                            payment_adjustment_items=[
                                _adjustment_item(),
                                _adjustment_item(),
                            ]
                        )
                    ]
                )
            )
        )

        assert await _refusal(transport) == "duplicate"

    async def test_an_item_for_another_adjustment_is_refused(self) -> None:
        transport = FakeTransport(
            payments=_payments(
                _payment(
                    adjustments=[
                        _adjustment(
                            payment_adjustment_items=[
                                _adjustment_item(payment_adjustment_id=_ADJUSTMENT + 1)
                            ]
                        )
                    ]
                )
            )
        )

        assert await _refusal(transport) == "adjustment_item"

    @pytest.mark.parametrize("field", ["amount", "shop_amount"])
    async def test_a_missing_or_invalid_item_amount_is_refused(self, field: str) -> None:
        body = _adjustment_item()
        del body[field]
        transport = FakeTransport(
            payments=_payments(_payment(adjustments=[_adjustment(payment_adjustment_items=[body])]))
        )

        assert await _refusal(transport) == "adjustment_item"

        broken = FakeTransport(
            payments=_payments(
                _payment(
                    adjustments=[
                        _adjustment(payment_adjustment_items=[_adjustment_item(**{field: True})])
                    ]
                )
            )
        )
        assert await _refusal(broken) == "adjustment_item"

    async def test_a_bad_item_transaction_id_is_refused(self) -> None:
        transport = FakeTransport(
            payments=_payments(
                _payment(
                    adjustments=[
                        _adjustment(payment_adjustment_items=[_adjustment_item(transaction_id=0)])
                    ]
                )
            )
        )

        assert await _refusal(transport) == "adjustment_item"

    async def test_a_non_string_adjustment_type_is_refused(self) -> None:
        transport = FakeTransport(
            payments=_payments(
                _payment(
                    adjustments=[
                        _adjustment(payment_adjustment_items=[_adjustment_item(adjustment_type=7)])
                    ]
                )
            )
        )

        assert await _refusal(transport) == "adjustment_item"

    async def test_an_overlong_adjustment_type_is_refused(self) -> None:
        transport = FakeTransport(
            payments=_payments(
                _payment(
                    adjustments=[
                        _adjustment(
                            payment_adjustment_items=[_adjustment_item(adjustment_type="x" * 65)]
                        )
                    ]
                )
            )
        )

        assert await _refusal(transport) == "adjustment_item"

    async def test_an_absent_adjustment_type_is_preserved_as_unknown(self) -> None:
        body = _adjustment_item()
        del body["adjustment_type"]
        observation = await _read(
            FakeTransport(
                payments=_payments(
                    _payment(adjustments=[_adjustment(payment_adjustment_items=[body])])
                )
            )
        )

        assert observation.payment.adjustments[0].items[0].adjustment_type is None

    async def test_an_adjustment_without_items_is_preserved_unmapped(self) -> None:
        observation = await _read(
            FakeTransport(
                payments=_payments(_payment(adjustments=[_adjustment(payment_adjustment_items=[])]))
            )
        )

        assert observation.payment.adjustments[0].items == ()

    async def test_raw_adjustment_amounts_are_not_reconciled(self) -> None:
        observation = await _read(
            FakeTransport(
                payments=_payments(
                    _payment(
                        adjustments=[
                            _adjustment(
                                total_adjustment_amount=999_999,
                                payment_adjustment_items=[
                                    _adjustment_item(
                                        amount=999_999,
                                        shop_amount=888_888,
                                    )
                                ],
                            )
                        ]
                    )
                )
            )
        )

        adjustment = observation.payment.adjustments[0]
        assert adjustment.total_amount == 999_999
        assert adjustment.items[0].amount == 999_999
        assert adjustment.items[0].shop_amount == 888_888


class TestDeterminism:
    """Provider ordering never changes the observation."""

    async def test_lines_adjustments_and_items_are_sorted_by_provider_id(self) -> None:
        second_line = _transaction(
            transaction_id=_TRANSACTION + 1,
            listing_id=_LISTING + 1,
        )
        second_adjustment = _adjustment(
            payment_adjustment_id=_ADJUSTMENT + 1,
            payment_adjustment_items=[
                _adjustment_item(
                    payment_adjustment_id=_ADJUSTMENT + 1,
                    payment_adjustment_item_id=_ITEM + 10,
                )
            ],
        )
        observation = await _read(
            FakeTransport(
                transactions=_transactions(second_line, _transaction()),
                payments=_payments(_payment(adjustments=[second_adjustment, _adjustment()])),
            )
        )

        assert [line.transaction_id for line in observation.lines] == [
            _TRANSACTION,
            _TRANSACTION + 1,
        ]
        assert [
            adjustment.payment_adjustment_id for adjustment in observation.payment.adjustments
        ] == [
            _ADJUSTMENT,
            _ADJUSTMENT + 1,
        ]
        assert [
            item.payment_adjustment_item_id for item in observation.payment.adjustments[0].items
        ] == [_ITEM, _TAX_ITEM]

    async def test_shuffled_input_produces_the_same_observation(self) -> None:
        item = _adjustment_item()
        tax = _adjustment_item(
            payment_adjustment_item_id=_TAX_ITEM,
            adjustment_type="tax",
            amount=20,
            shop_amount=20,
            transaction_id=None,
        )
        first = await _read(
            FakeTransport(
                transactions=_transactions(_transaction()),
                payments=_payments(
                    _payment(adjustments=[_adjustment(payment_adjustment_items=[item, tax])])
                ),
            )
        )
        second = await _read(
            FakeTransport(
                transactions=_transactions(_transaction()),
                payments=_payments(
                    _payment(adjustments=[_adjustment(payment_adjustment_items=[tax, item])])
                ),
            )
        )

        assert first == second


class TestPrivacy:
    """Customer fields, credentials, ids and raw bodies never reach the result."""

    async def test_private_fields_and_credentials_are_absent(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("ETSY_ACCESS_TOKEN", "secret-token")
        transport = FakeTransport()

        observation = await _read(transport)

        text = repr(observation)
        for secret in _SECRETS:
            assert secret not in text
        assert "buyer_user_id" not in text
        assert "seller_user_id" not in text
        assert "buyer_email" not in text
        assert "seller_email" not in text
        assert str(_BUYER) not in text
        assert str(_SELLER) not in text

    async def test_the_transport_receives_no_credential_or_header(self) -> None:
        transport = FakeTransport()
        await _read(transport)

        for call in transport.calls:
            assert call.method == "GET"
            assert call.origin == ORIGIN
            assert call.path.startswith("/v3/application/shops/")
            assert "token" not in repr(call).lower()
            assert "key" not in repr(call).lower()

    async def test_refusals_carry_no_provider_text(self) -> None:
        transport = FakeTransport(
            receipt=_receipt(
                receipt_id=_RECEIPT + 1,
                buyer_email="buyer@example.invalid",
            )
        )

        with pytest.raises(EtsySalesRefused) as caught:
            await _reader(transport).read_receipt(_SHOP, _RECEIPT)

        assert repr(caught.value) == "EtsySalesRefused('receipt_id')"
        assert "buyer@example.invalid" not in repr(caught.value)
        assert str(_RECEIPT + 1) not in repr(caught.value)
