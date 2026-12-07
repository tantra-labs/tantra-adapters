"""Parametrized cross-broker contract suite across all seven Indian brokers (plan 0005 R1)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import UTC, date
from decimal import Decimal
from typing import Any

import pytest

from tantra_adapters.angelone import AngelOneAdapter
from tantra_adapters.common.base import BaseRestAdapter
from tantra_adapters.common.errors import UnsupportedOrderParameter
from tantra_adapters.common.models import (
    Bar,
    Margin,
    Order,
    OrderRequest,
    OrderSide,
    OrderStatus,
    OrderType,
    Position,
    ProductType,
    Quote,
    TimeInForce,
)
from tantra_adapters.common.transport import MockTransport
from tantra_adapters.dhan import DhanAdapter
from tantra_adapters.fyers import FyersAdapter
from tantra_adapters.iifl import IIFLAdapter
from tantra_adapters.kotak import KotakAdapter
from tantra_adapters.upstox import UpstoxAdapter
from tantra_adapters.zerodha import ZerodhaAdapter

INSTRUMENT = "NSE:RELIANCE-EQ"
BARS_END_DATE = date(2024, 1, 5)


@dataclass(frozen=True)
class _BrokerSpec:
    cls: type[BaseRestAdapter]
    base: str
    tag_key: str
    responses: list[tuple[str, str, Any]]


def _specs() -> dict[str, _BrokerSpec]:
    return {
        "zerodha": _BrokerSpec(
            cls=ZerodhaAdapter,
            base="https://api.kite.trade",
            tag_key="tag",
            responses=[
                ("GET", "/quote", {"data": {INSTRUMENT: {"last_price": "2456.70"}}}),
                (
                    "GET",
                    "/instruments/historical/RELIANCE-EQ/day",
                    {
                        "data": {
                            "candles": [
                                ["2024-01-02 09:15:00", "2440", "2470", "2435", "2450", 100]
                            ]
                        }
                    },
                ),
                ("POST", "/orders/regular", {"data": {"order_id": "ORD-1"}}),
                ("DELETE", "/orders/regular/ORD-1", {"data": {"order_id": "ORD-1"}}),
                (
                    "GET",
                    "/orders",
                    {
                        "data": [
                            {
                                "order_id": "ORD-1",
                                "exchange": "NSE",
                                "tradingsymbol": "RELIANCE-EQ",
                                "transaction_type": "BUY",
                                "quantity": "1",
                                "filled_quantity": "0",
                                "status": "CANCELLED",
                            }
                        ]
                    },
                ),
                (
                    "GET",
                    "/portfolio/positions",
                    {
                        "data": {
                            "net": [
                                {
                                    "exchange": "NSE",
                                    "tradingsymbol": "RELIANCE-EQ",
                                    "quantity": "5",
                                    "average_price": "2450.00",
                                }
                            ]
                        }
                    },
                ),
                (
                    "GET",
                    "/user/margins",
                    {"data": {"equity": {"net": "10000.00", "used": {"debits": "500.00"}}}},
                ),
            ],
        ),
        "dhan": _BrokerSpec(
            cls=DhanAdapter,
            base="https://api.dhan.co",
            tag_key="correlationId",
            responses=[
                ("GET", "/v2/marketfeed/ltp/RELIANCE-EQ", {"ltp": {"RELIANCE-EQ": "2456.70"}}),
                (
                    "GET",
                    "/v2/charts/historical",
                    {
                        "data": [
                            {
                                "timestamp": "2024-01-02 09:15:00",
                                "open": "2440",
                                "high": "2470",
                                "low": "2435",
                                "close": "2450",
                                "volume": 100,
                            }
                        ]
                    },
                ),
                ("POST", "/v2/orders", {"orderId": "ORD-1"}),
                ("DELETE", "/v2/orders/ORD-1", {"data": {"orderId": "ORD-1"}}),
                (
                    "GET",
                    "/v2/orders",
                    {
                        "data": [
                            {
                                "orderId": "ORD-1",
                                "exchangeSegment": "NSE_EQ",
                                "tradingSymbol": "RELIANCE-EQ",
                                "transactionType": "BUY",
                                "quantity": "1",
                                "filledQty": "0",
                                "orderStatus": "CANCELLED",
                            }
                        ]
                    },
                ),
                (
                    "GET",
                    "/v2/positions",
                    {
                        "data": [
                            {
                                "exchangeSegment": "NSE_EQ",
                                "tradingSymbol": "RELIANCE-EQ",
                                "buyQty": "5",
                                "sellQty": "0",
                                "avgTradedPrice": "2450.00",
                            }
                        ]
                    },
                ),
                (
                    "GET",
                    "/v2/funds",
                    {
                        "data": {
                            "funds": {"availableBalance": "10000.00", "utilisedAmount": "500.00"}
                        }
                    },
                ),
            ],
        ),
        "angelone": _BrokerSpec(
            cls=AngelOneAdapter,
            base="https://apiconnect.angelbroking.com",
            tag_key="ordertag",
            responses=[
                ("GET", "/rest/secure/angelbroking/market/v1/quote/", {"data": {"ltp": "2456.70"}}),
                (
                    "GET",
                    "/rest/secure/angelbroking/market/v1/historical/",
                    {
                        "data": [
                            {
                                "timestamp": "2024-01-02 09:15:00",
                                "open": "2440",
                                "high": "2470",
                                "low": "2435",
                                "close": "2450",
                                "volume": 100,
                            }
                        ]
                    },
                ),
                (
                    "POST",
                    "/rest/secure/angelbroking/order/v1/placeOrder",
                    {"data": {"orderid": "ORD-1"}},
                ),
                (
                    "POST",
                    "/rest/secure/angelbroking/order/v1/cancelOrder",
                    {"data": {"orderid": "ORD-1"}},
                ),
                (
                    "GET",
                    "/rest/secure/angelbroking/order/v1/getOrderBook",
                    {
                        "data": [
                            {
                                "orderid": "ORD-1",
                                "exchange": "NSE",
                                "tradingsymbol": "RELIANCE-EQ",
                                "transactiontype": "BUY",
                                "quantity": "1",
                                "filledshares": "0",
                                "orderstatus": "cancelled",
                            }
                        ]
                    },
                ),
                (
                    "GET",
                    "/rest/secure/angelbroking/order/v1/getPosition",
                    {
                        "data": [
                            {
                                "exchange": "NSE",
                                "tradingsymbol": "RELIANCE-EQ",
                                "quantity": "5",
                                "avgprice": "2450.00",
                            }
                        ]
                    },
                ),
                (
                    "GET",
                    "/rest/secure/angelbroking/portfolio/v1/getAllHolding",
                    {"data": {"availablecash": "10000.00", "utiliseddebits": "500.00"}},
                ),
            ],
        ),
        "upstox": _BrokerSpec(
            cls=UpstoxAdapter,
            base="https://api.upstox.com/v2",
            tag_key="tag",
            responses=[
                ("GET", "/market-quote/quote", {"data": {INSTRUMENT: {"last_price": "2456.70"}}}),
                (
                    "GET",
                    f"/historical-candle/{INSTRUMENT}/1day/2024-01-05/2024-01-04",
                    {
                        "data": {
                            "candles": [
                                ["2024-01-02 09:15:00", "2440", "2470", "2435", "2450", 100]
                            ]
                        }
                    },
                ),
                ("POST", "/order/place", {"data": {"order_id": "ORD-1"}}),
                ("DELETE", "/order/cancel/ORD-1", {"data": {"order_id": "ORD-1"}}),
                (
                    "GET",
                    "/order/retrieve-all",
                    {
                        "data": [
                            {
                                "order_id": "ORD-1",
                                "exchange": "NSE",
                                "trading_symbol": "RELIANCE-EQ",
                                "transaction_type": "BUY",
                                "quantity": "1",
                                "filled_quantity": "0",
                                "status": "cancelled",
                            }
                        ]
                    },
                ),
                (
                    "GET",
                    "/portfolio/short-term-positions",
                    {
                        "data": [
                            {
                                "exchange": "NSE",
                                "trading_symbol": "RELIANCE-EQ",
                                "quantity": "5",
                                "average_price": "2450.00",
                            }
                        ]
                    },
                ),
                (
                    "GET",
                    "/user/get-funds-and-margin",
                    {"data": {"available_margin": "10000.00", "used_margin": "500.00"}},
                ),
            ],
        ),
        "fyers": _BrokerSpec(
            cls=FyersAdapter,
            base="https://api-t1.fyers.in/api/v3",
            tag_key="orderTag",
            responses=[
                ("POST", "/quotes", {"d": {"ltp": "2456.70"}}),
                (
                    "POST",
                    "/history",
                    {
                        "data": {
                            "candles": [
                                ["2024-01-02 09:15:00", "2440", "2470", "2435", "2450", 100]
                            ]
                        }
                    },
                ),
                ("POST", "/orders", {"data": {"id": "ORD-1"}}),
                ("DELETE", "/orders/ORD-1", {"s": "ok"}),
                (
                    "GET",
                    "/orders",
                    {
                        "orderBook": [
                            {
                                "id": "ORD-1",
                                "symbol": INSTRUMENT,
                                "side": 1,
                                "qty": "1",
                                "filledQty": "0",
                                "status": "cancelled",
                            }
                        ]
                    },
                ),
                (
                    "GET",
                    "/positions",
                    {"netPositions": [{"symbol": INSTRUMENT, "netQty": "5", "netAvg": "2450.00"}]},
                ),
                ("GET", "/funds", {"fund_limit": {"cash": "10000.00", "used_margin": "500.00"}}),
            ],
        ),
        "kotak": _BrokerSpec(
            cls=KotakAdapter,
            base="https://gw-napi.kotaksecurities.com/Orders/1.0",
            tag_key="tag",
            responses=[
                ("GET", "/marketdata/v1/quote/ltp", {"data": {"ltp": "2456.70"}}),
                (
                    "GET",
                    "/marketdata/v1/historical",
                    {
                        "data": [
                            {
                                "date": "2024-01-02 09:15:00",
                                "open": "2440",
                                "high": "2470",
                                "low": "2435",
                                "close": "2450",
                                "volume": 100,
                            }
                        ]
                    },
                ),
                ("POST", "/orders/place", {"data": {"orderid": "ORD-1"}}),
                ("DELETE", "/orders/cancel/ORD-1", {"data": {"orderid": "ORD-1"}}),
                (
                    "GET",
                    "/orders",
                    {
                        "data": [
                            {
                                "orderid": "ORD-1",
                                "exchange": "NSE",
                                "tradingSymbol": "RELIANCE-EQ",
                                "transactionType": "BUY",
                                "quantity": "1",
                                "filledQty": "0",
                                "status": "cancelled",
                            }
                        ]
                    },
                ),
                (
                    "GET",
                    "/positions",
                    {
                        "data": [
                            {
                                "exchange": "NSE",
                                "tradingSymbol": "RELIANCE-EQ",
                                "netQuantity": "5",
                                "averagePrice": "2450.00",
                            }
                        ]
                    },
                ),
                (
                    "GET",
                    "/funds/balance",
                    {"data": {"availableBalance": "10000.00", "utilizedBalance": "500.00"}},
                ),
            ],
        ),
        "iifl": _BrokerSpec(
            cls=IIFLAdapter,
            base="https://tools.iiflsec.com/a/equities/1.0",
            tag_key="orderTag",
            responses=[
                ("GET", "/marketdata/instruments/quotes", {"data": {"ltp": "2456.70"}}),
                (
                    "GET",
                    "/marketdata/instruments/historical",
                    {
                        "data": [
                            {
                                "datetime": "2024-01-02 09:15:00",
                                "open": "2440",
                                "high": "2470",
                                "low": "2435",
                                "close": "2450",
                                "volume": 100,
                            }
                        ]
                    },
                ),
                ("POST", "/orders/place", {"data": {"order_id": "ORD-1"}}),
                ("DELETE", "/orders/cancel/ORD-1", {"data": {"order_id": "ORD-1"}}),
                (
                    "GET",
                    "/orders",
                    {
                        "data": [
                            {
                                "order_id": "ORD-1",
                                "exchange": "NSE",
                                "tradingsymbol": "RELIANCE-EQ",
                                "transaction_type": "BUY",
                                "quantity": "1",
                                "filled_quantity": "0",
                                "status": "cancelled",
                            }
                        ]
                    },
                ),
                (
                    "GET",
                    "/portfolio/positions",
                    {
                        "data": [
                            {
                                "exchange": "NSE",
                                "tradingsymbol": "RELIANCE-EQ",
                                "net_quantity": "5",
                                "average_price": "2450.00",
                            }
                        ]
                    },
                ),
                (
                    "GET",
                    "/portfolio/funds",
                    {"data": {"available_margin": "10000.00", "utilised_margin": "500.00"}},
                ),
            ],
        ),
    }


SPECS = _specs()
BROKER_NAMES = tuple(SPECS)


def _assert_no_floats(value: object) -> None:
    assert not isinstance(value, float), f"float value leaked: {value!r}"


def _build(
    name: str, *, allow_live: bool = True
) -> tuple[BaseRestAdapter, MockTransport, _BrokerSpec]:
    spec = SPECS[name]
    transport = MockTransport()
    for method, path, body in spec.responses:
        transport.add(method, f"{spec.base}{path}", (200, body))
    adapter = spec.cls(
        transport=transport,
        bars_end_date=BARS_END_DATE,
        allow_live=allow_live,
    )
    return adapter, transport, spec


@pytest.mark.parametrize("name", BROKER_NAMES)
def test_cross_broker_canonical_models_and_zero_floats(name: str) -> None:
    adapter, transport, spec = _build(name)

    quote = adapter.get_quote(INSTRUMENT)
    assert isinstance(quote, Quote)
    assert quote.instrument == INSTRUMENT
    assert isinstance(quote.last_price, Decimal)
    _assert_no_floats(quote.last_price)

    bars = adapter.get_bars(INSTRUMENT, days=1)
    assert len(bars) == 1 and isinstance(bars[0], Bar)
    assert bars[0].instrument == INSTRUMENT
    assert bars[0].ts.tzinfo is UTC
    for price in (bars[0].open, bars[0].high, bars[0].low, bars[0].close):
        assert isinstance(price, Decimal)
        _assert_no_floats(price)

    placed = adapter.place_order(
        OrderRequest(
            instrument=INSTRUMENT,
            side=OrderSide.BUY,
            quantity=Decimal("1"),
            order_type=OrderType.LIMIT,
            limit_price=Decimal("2450.00"),
            client_order_id="cid-contract-001",
        )
    )
    assert isinstance(placed, Order)
    assert placed.order_id == "ORD-1"
    assert placed.instrument == INSTRUMENT
    assert isinstance(placed.quantity, Decimal)
    assert placed.status is OrderStatus.PENDING
    post_payload = transport.history[-1][2]
    assert isinstance(post_payload, dict) and bool(post_payload.get(spec.tag_key))

    orders = adapter.get_orders()
    assert len(orders) == 1 and orders[0].instrument == INSTRUMENT

    cancelled = adapter.cancel_order("ORD-1")
    assert cancelled.order_id == "ORD-1" and cancelled.status is OrderStatus.CANCELLED

    positions = adapter.get_positions()
    assert len(positions) == 1 and isinstance(positions[0], Position)
    assert positions[0].instrument == INSTRUMENT
    assert isinstance(positions[0].quantity, Decimal)
    assert isinstance(positions[0].average_price, Decimal)

    margin = adapter.get_margin()
    assert isinstance(margin, Margin)
    assert isinstance(margin.available, Decimal)
    assert isinstance(margin.used, Decimal)
    assert margin.total == margin.available + margin.used


@pytest.mark.parametrize("name", BROKER_NAMES)
def test_cross_broker_rejects_unsupported_tif(name: str) -> None:
    adapter, _, _ = _build(name)
    with pytest.raises(UnsupportedOrderParameter):
        adapter.place_order(
            OrderRequest(
                instrument=INSTRUMENT,
                side=OrderSide.BUY,
                quantity=Decimal("1"),
                order_type=OrderType.MARKET,
                time_in_force=TimeInForce.GTD,
                client_order_id="cid-unsupported-tif",
            )
        )


@pytest.mark.parametrize("name", BROKER_NAMES)
@pytest.mark.parametrize("product", [ProductType.COVER_ORDER, ProductType.BRACKET_ORDER])
def test_cross_broker_rejects_unsupported_product(name: str, product: ProductType) -> None:
    adapter, _, _ = _build(name)
    with pytest.raises(UnsupportedOrderParameter):
        adapter.place_order(
            OrderRequest(
                instrument=INSTRUMENT,
                side=OrderSide.BUY,
                quantity=Decimal("1"),
                order_type=OrderType.MARKET,
                product_type=product,
                client_order_id="cid-unsupported-product",
            )
        )


@pytest.mark.live
@pytest.mark.skipif(
    os.environ.get("TANTRA_LIVE_TESTS") != "1",
    reason="live broker integration tests require TANTRA_LIVE_TESTS=1",
)
def test_live_broker_smoke_requires_opt_in() -> None:
    assert os.environ.get("TANTRA_LIVE_TESTS") == "1"
