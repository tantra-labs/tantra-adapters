"""Missing broker data must raise, never be fabricated as zero (gap 0013 part A)."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from tantra_adapters.common.instruments import BrokerInstrument, CatalogInstrumentResolver
from tantra_adapters.common.models import Quote, Tick
from tantra_adapters.common.parse import (
    InstrumentNotFound,
    MissingBrokerField,
    optional_decimal,
    optional_int,
    require_decimal,
)
from tantra_adapters.common.transport import MockTransport
from tantra_adapters.dhan import DhanAdapter
from tantra_adapters.zerodha import ZerodhaAdapter

ZB = "https://api.kite.trade"
DB = "https://api.dhan.co"
ZI = "NSE:RELIANCE-EQ"
DI = "NSE:NIFTY50-INDEX"


def _z(path: str, body: dict[str, Any]) -> ZerodhaAdapter:
    t = MockTransport()
    t.add("GET", f"{ZB}{path}", (200, body))
    return ZerodhaAdapter(transport=t)


def _d(path: str, body: Any) -> DhanAdapter:
    t = MockTransport()
    t.add("GET", f"{DB}{path}", (200, body))
    return DhanAdapter(transport=t)


# --- quotes -----------------------------------------------------------------


def test_zerodha_quote_empty_data_is_instrument_not_found() -> None:
    with pytest.raises(InstrumentNotFound):
        _z("/quote", {"data": {}}).get_quote(ZI)


def test_zerodha_quote_missing_last_price() -> None:
    with pytest.raises(MissingBrokerField):
        _z("/quote", {"data": {ZI: {"volume": 1}}}).get_quote(ZI)


def test_zerodha_quote_without_ohlc_volume_is_none() -> None:
    q = _z("/quote", {"data": {ZI: {"last_price": "10.5"}}}).get_quote(ZI)
    assert (q.open, q.high, q.low, q.close, q.volume) == (None, None, None, None, None)


def test_zerodha_quote_zero_price_rejected() -> None:
    with pytest.raises(ValueError, match="positive"):
        _z("/quote", {"data": {ZI: {"last_price": "0"}}}).get_quote(ZI)


def test_dhan_quote_absent_symbol_is_instrument_not_found() -> None:
    with pytest.raises(InstrumentNotFound):
        _d("/v2/marketfeed/ltp/NIFTY50-INDEX", {"ltp": {}}).get_quote(DI)


def test_dhan_quote_zero_price_rejected() -> None:
    with pytest.raises(ValueError, match="positive"):
        _d("/v2/marketfeed/ltp/NIFTY50-INDEX", {"ltp": {"NIFTY50-INDEX": "0"}}).get_quote(DI)


def test_models_reject_non_positive_last_price() -> None:
    with pytest.raises(ValueError):
        Quote(instrument=ZI, last_price=Decimal(0))
    with pytest.raises(ValueError):
        Tick(instrument=ZI, last_price=Decimal(0))


def test_default_tick_frame_missing_last_price() -> None:
    from tantra_adapters.common.base import BaseRestAdapter

    adapter = BaseRestAdapter(transport=MockTransport())
    with pytest.raises(MissingBrokerField):
        adapter._parse_tick_frame('{"NSE:X": {"volume": 1}}', ["NSE:X"])


# --- margin -----------------------------------------------------------------


def test_zerodha_margin_missing_used() -> None:
    with pytest.raises(MissingBrokerField):
        _z("/user/margins", {"data": {"equity": {"net": 100}}}).get_margin()


def test_dhan_margin_missing_used() -> None:
    body = {"data": {"funds": {"availabelBalance": "10"}}}
    with pytest.raises(MissingBrokerField):
        _d("/v2/funds", body).get_margin()


# --- orders -----------------------------------------------------------------

Z_ORDER = {
    "order_id": "1",
    "exchange": "NSE",
    "tradingsymbol": "X",
    "transaction_type": "BUY",
    "quantity": 1,
    "filled_quantity": 0,
}
D_ORDER = {
    "orderId": "1",
    "exchangeSegment": "NSE_EQ",
    "tradingSymbol": "X",
    "transactionType": "BUY",
    "quantity": 1,
    "filledQty": 0,
}


@pytest.mark.parametrize("missing", ["quantity", "transaction_type", "order_id", "filled_quantity"])
def test_zerodha_order_missing_field(missing: str) -> None:
    item = {k: v for k, v in Z_ORDER.items() if k != missing}
    with pytest.raises(MissingBrokerField):
        _z("/orders", {"data": [item]}).get_orders()


@pytest.mark.parametrize("missing", ["quantity", "transactionType", "orderId", "filledQty"])
def test_dhan_order_missing_field(missing: str) -> None:
    item = {k: v for k, v in D_ORDER.items() if k != missing}
    with pytest.raises(MissingBrokerField):
        _d("/v2/orders", {"data": [item]}).get_orders()


# --- cancel -----------------------------------------------------------------


def test_zerodha_cancel_returns_refetched_order_and_raises_when_absent() -> None:
    t = MockTransport()
    t.add("DELETE", f"{ZB}/orders/regular/1", (200, {"data": {"order_id": "1"}}))
    t.add("GET", f"{ZB}/orders", (200, {"data": [Z_ORDER]}))
    order = ZerodhaAdapter(transport=t).cancel_order("1")
    assert order.instrument == "NSE:X" and order.quantity == Decimal(1)

    t2 = MockTransport()
    t2.add("DELETE", f"{ZB}/orders/regular/9", (200, {"data": {"order_id": "9"}}))
    t2.add("GET", f"{ZB}/orders", (200, {"data": [Z_ORDER]}))
    with pytest.raises(MissingBrokerField):
        ZerodhaAdapter(transport=t2).cancel_order("9")


def test_dhan_cancel_returns_refetched_order_and_raises_when_absent() -> None:
    t = MockTransport()
    t.add("DELETE", f"{DB}/v2/orders/1", (200, {"data": {"orderId": "1"}}))
    t.add("GET", f"{DB}/v2/orders", (200, {"data": [D_ORDER]}))
    order = DhanAdapter(transport=t).cancel_order("1")
    assert order.instrument == "NSE:X" and order.quantity == Decimal(1)

    t2 = MockTransport()
    t2.add("DELETE", f"{DB}/v2/orders/9", (200, {"data": {"orderId": "9"}}))
    t2.add("GET", f"{DB}/v2/orders", (200, {"data": [D_ORDER]}))
    with pytest.raises(MissingBrokerField):
        DhanAdapter(transport=t2).cancel_order("9")


# --- helpers (property) -----------------------------------------------------


@given(
    other=st.dictionaries(st.sampled_from(["a", "b", "c"]), st.integers(0, 10**6)),
)
def test_missing_key_never_becomes_zero(other: dict[str, int]) -> None:
    mapping: dict[str, Any] = {k: v for k, v in other.items() if k != "x"}
    assert optional_decimal(mapping, "x") is None
    assert optional_int(mapping, "x") is None
    with pytest.raises(MissingBrokerField):
        require_decimal(mapping, "x", context="t")


@given(value=st.integers(0, 10**9))
def test_present_value_round_trips_including_zero(value: int) -> None:
    mapping = {"x": value}
    assert optional_decimal(mapping, "x") == Decimal(value)
    assert require_decimal(mapping, "x", context="t") == Decimal(value)
    assert optional_int(mapping, "x") == value


def test_optional_helpers_reject_floats() -> None:
    with pytest.raises(TypeError):
        optional_decimal({"x": 1.5}, "x")
    with pytest.raises(TypeError):
        optional_int({"x": 1.5}, "x")


# --- part B brokers ------------------------------------------------------------
# Each case: (adapter factory, base url, quote GET/POST spec, ...). Written as
# explicit data so every broker shares the same negative cases.

from collections.abc import Callable  # noqa: E402

from tantra_adapters.angelone import AngelOneAdapter  # noqa: E402
from tantra_adapters.common.protocols import HttpTransport  # noqa: E402
from tantra_adapters.fyers import FyersAdapter  # noqa: E402
from tantra_adapters.iifl import IIFLAdapter  # noqa: E402
from tantra_adapters.kotak import KotakAdapter  # noqa: E402
from tantra_adapters.upstox import UpstoxAdapter  # noqa: E402

AB = "https://apiconnect.angelbroking.com/rest/secure/angelbroking"
FB = "https://api-t1.fyers.in/api/v3"
IB = "https://tools.iiflsec.com/a/equities/1.0"
KB = "https://gw-napi.kotaksecurities.com/Orders/1.0"
UB = "https://api.upstox.com/v2"
UI = "NSE_EQ|INE002A01018"
UPSTOX_CANONICAL = "NSE:RELIANCE-EQ"
_UPSTOX_RESOLVER = CatalogInstrumentResolver(
    [
        BrokerInstrument(
            canonical=UPSTOX_CANONICAL,
            exchange="NSE",
            symbol="RELIANCE-EQ",
            broker_token=UI,
            exchange_segment="NSE_EQ",
            isin="INE002A01018",
        )
    ]
)

Factory = Callable[[MockTransport], Any]


def _mk(cls: Any) -> Factory:
    return lambda t: cls(transport=t)


# name: (factory, quote method/url, quote body ok-builder, empty body, margin url,
#        margin ok body, orders url, order item, cancel method/url, quantity key, side key, id key)
BROKERS: dict[str, dict[str, Any]] = {
    "angelone": {
        "make": _mk(AngelOneAdapter),
        "instrument": "NSE:X",
        "quote": ("GET", f"{AB}/market/v1/quote/"),
        "quote_body": lambda d: {"data": d},
        "margin": ("GET", f"{AB}/portfolio/v1/getAllHolding"),
        "margin_ok": {"availablecash": "10", "utiliseddebits": "2"},
        "margin_drop": "utiliseddebits",
        "orders": ("GET", f"{AB}/order/v1/getOrderBook"),
        "orders_body": lambda items: {"data": items},
        "item": {
            "orderid": "1",
            "exchange": "NSE",
            "tradingsymbol": "X",
            "transactiontype": "BUY",
            "quantity": "1",
            "filledshares": "0",
        },
        "cancel": ("POST", f"{AB}/order/v1/cancelOrder"),
        "cancel_body": {"data": {"orderid": "1"}},
        "ltp_key": "ltp",
        "bars": ("GET", f"{AB}/market/v1/historical/"),
        "bars_body": lambda: {
            "data": [
                {
                    "timestamp": "2024-01-02 09:15:00",
                    "open": "1",
                    "high": "2",
                    "low": "1",
                    "close": "2",
                }
            ]
        },
    },
    "fyers": {
        "make": _mk(FyersAdapter),
        "instrument": "NSE:X",
        "quote": ("POST", f"{FB}/quotes"),
        "quote_body": lambda d: {"d": d},
        "margin": ("GET", f"{FB}/funds"),
        "margin_ok": {"cash": "10", "used_margin": "2"},
        "margin_drop": "used_margin",
        "margin_wrap": "fund_limit",
        "orders": ("GET", f"{FB}/orders"),
        "orders_body": lambda items: {"orderBook": items},
        "item": {"id": "1", "symbol": "NSE:X", "side": 1, "qty": 1, "filledQty": 0},
        "cancel": ("DELETE", f"{FB}/orders/1"),
        "cancel_body": {"s": "ok"},
        "ltp_key": "ltp",
        "bars": ("POST", f"{FB}/history"),
        "bars_body": lambda: {
            "data": {"candles": [["2024-01-02 09:15:00", "1", "2", "1", "2", None]]}
        },
    },
    "iifl": {
        "make": _mk(IIFLAdapter),
        "instrument": "NSE:X",
        "quote": ("GET", f"{IB}/marketdata/instruments/quotes"),
        "quote_body": lambda d: {"data": d},
        "margin": ("GET", f"{IB}/portfolio/funds"),
        "margin_ok": {"available_margin": "10", "utilised_margin": "2"},
        "margin_drop": "utilised_margin",
        "orders": ("GET", f"{IB}/orders"),
        "orders_body": lambda items: {"data": items},
        "item": {
            "order_id": "1",
            "exchange": "NSE",
            "tradingsymbol": "X",
            "transaction_type": "BUY",
            "quantity": "1",
            "filled_quantity": "0",
        },
        "cancel": ("DELETE", f"{IB}/orders/cancel/1"),
        "cancel_body": {"data": {"order_id": "1"}},
        "ltp_key": "ltp",
        "bars": ("GET", f"{IB}/marketdata/instruments/historical"),
        "bars_body": lambda: {
            "data": [
                {
                    "datetime": "2024-01-02 09:15:00",
                    "open": "1",
                    "high": "2",
                    "low": "1",
                    "close": "2",
                }
            ]
        },
    },
    "kotak": {
        "make": _mk(KotakAdapter),
        "instrument": "NSE:X",
        "quote": ("GET", f"{KB}/marketdata/v1/quote/ltp"),
        "quote_body": lambda d: {"data": d},
        "margin": ("GET", f"{KB}/funds/balance"),
        "margin_ok": {"availableBalance": "10", "utilizedBalance": "2"},
        "margin_drop": "utilizedBalance",
        "orders": ("GET", f"{KB}/orders"),
        "orders_body": lambda items: {"data": items},
        "item": {
            "orderid": "1",
            "exchange": "NSE",
            "tradingSymbol": "X",
            "transactionType": "BUY",
            "quantity": "1",
            "filledQty": "0",
        },
        "cancel": ("DELETE", f"{KB}/orders/cancel/1"),
        "cancel_body": {"data": {"orderid": "1"}},
        "ltp_key": "ltp",
        "bars": ("GET", f"{KB}/marketdata/v1/historical"),
        "bars_body": lambda: {
            "data": [
                {"date": "2024-01-02 09:15:00", "open": "1", "high": "2", "low": "1", "close": "2"}
            ]
        },
    },
    "upstox": {
        "make": lambda t: UpstoxAdapter(transport=t, resolver=_UPSTOX_RESOLVER),
        "instrument": UPSTOX_CANONICAL,
        "quote": ("GET", f"{UB}/market-quote/quote"),
        "quote_body": lambda d: {"data": {UI: d} if d else {}},
        "margin": ("GET", f"{UB}/user/get-funds-and-margin"),
        "margin_ok": {"available_margin": "10", "used_margin": "2"},
        "margin_drop": "used_margin",
        "orders": ("GET", f"{UB}/order/retrieve-all"),
        "orders_body": lambda items: {"data": items},
        "item": {
            "order_id": "1",
            "instrument_token": UI,
            "transaction_type": "BUY",
            "quantity": "1",
            "filled_quantity": "0",
        },
        "cancel": ("DELETE", f"{UB}/order/cancel/1"),
        "cancel_body": {"data": {"order_id": "1"}},
        "ltp_key": "last_price",
        "bars": None,
    },
}
NAMES = sorted(BROKERS)


def _t(*entries: tuple[tuple[str, str], Any]) -> MockTransport:
    t: HttpTransport = MockTransport()
    for (method, url), body in entries:
        t.add(method, url, (200, body))  # type: ignore[attr-defined]
    return t  # type: ignore[return-value]


@pytest.mark.parametrize("name", NAMES)
def test_b_quote_unknown_instrument(name: str) -> None:
    c = BROKERS[name]
    t = _t((c["quote"], c["quote_body"]({})))
    with pytest.raises(InstrumentNotFound):
        c["make"](t).get_quote(c["instrument"])


@pytest.mark.parametrize("name", NAMES)
def test_b_quote_missing_last_price(name: str) -> None:
    c = BROKERS[name]
    t = _t((c["quote"], c["quote_body"]({"volume": 5})))
    with pytest.raises(MissingBrokerField):
        c["make"](t).get_quote(c["instrument"])


@pytest.mark.parametrize("name", NAMES)
def test_b_quote_zero_price_rejected(name: str) -> None:
    c = BROKERS[name]
    t = _t((c["quote"], c["quote_body"]({c["ltp_key"]: "0"})))
    with pytest.raises(ValueError, match="positive"):
        c["make"](t).get_quote(c["instrument"])


@pytest.mark.parametrize("name", NAMES)
def test_b_quote_without_ohlc_is_none(name: str) -> None:
    c = BROKERS[name]
    t = _t((c["quote"], c["quote_body"]({c["ltp_key"]: "10.5"})))
    q = c["make"](t).get_quote(c["instrument"])
    assert q.last_price == Decimal("10.5")
    assert (q.open, q.high, q.low, q.close, q.volume) == (None,) * 5


@pytest.mark.parametrize("name", NAMES)
def test_b_margin_missing_component(name: str) -> None:
    c = BROKERS[name]
    ok = dict(c["margin_ok"])
    wrap = c.get("margin_wrap")

    def body(d: dict[str, Any]) -> dict[str, Any]:
        return {wrap: d} if wrap else {"data": d}

    margin = c["make"](_t((c["margin"], body(ok)))).get_margin()
    assert margin.total == margin.available + margin.used
    ok.pop(c["margin_drop"])
    with pytest.raises(MissingBrokerField):
        c["make"](_t((c["margin"], body(ok)))).get_margin()


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("missing", ["quantity", "side"])
def test_b_order_missing_quantity_or_side(name: str, missing: str) -> None:
    c = BROKERS[name]
    item = dict(c["item"])
    keys = (
        [k for k in item if "quant" in k.lower() or k == "qty"]
        if missing == "quantity"
        else [k for k in item if k.lower() in ("side", "transactiontype", "transaction_type")]
    )
    for k in keys:
        item.pop(k)
    with pytest.raises(MissingBrokerField):
        c["make"](_t((c["orders"], c["orders_body"]([item])))).get_orders()


@pytest.mark.parametrize("name", NAMES)
def test_b_cancel_refetches_and_raises_when_absent(name: str) -> None:
    c = BROKERS[name]
    item = dict(c["item"])
    t = _t((c["cancel"], c["cancel_body"]), (c["orders"], c["orders_body"]([item])))
    order = c["make"](t).cancel_order("1")
    assert order.order_id == "1" and order.quantity == Decimal(1)

    t2 = _t((c["cancel"], c["cancel_body"]), (c["orders"], c["orders_body"]([])))
    with pytest.raises(MissingBrokerField):
        c["make"](t2).cancel_order("1")


@pytest.mark.parametrize("name", [n for n in NAMES if BROKERS[n]["bars"] is not None])
def test_b_candle_without_volume_is_none(name: str) -> None:
    c = BROKERS[name]
    bars = c["make"](_t((c["bars"], c["bars_body"]()))).get_bars(c["instrument"])
    assert len(bars) == 1 and bars[0].volume is None


def test_upstox_candle_without_volume_is_none() -> None:
    t = MockTransport()
    t.add(
        "GET",
        f"{UB}/historical-candle/{UI}/1day/2024-01-05/2023-09-27",
        (200, {"data": {"candles": [["2024-01-02 09:15:00", "1", "2", "1", "2", None]]}}),
    )
    from datetime import date

    adapter = UpstoxAdapter(transport=t, bars_end_date=date(2024, 1, 5), resolver=_UPSTOX_RESOLVER)
    assert adapter.get_bars(UPSTOX_CANONICAL)[0].volume is None


def test_zerodha_dhan_candle_without_volume_is_none() -> None:
    from datetime import date

    zt = MockTransport()
    zt.add(
        "GET",
        f"{ZB}/instruments/historical/RELIANCE-EQ/day",
        (200, {"data": {"candles": [["2024-01-02T09:15:00+05:30", "1", "2", "1", "2", None]]}}),
    )
    assert ZerodhaAdapter(transport=zt).get_bars(ZI)[0].volume is None
    dt = MockTransport()
    dt.add(
        "GET",
        f"{DB}/v2/charts/historical",
        (
            200,
            {
                "data": [
                    {
                        "timestamp": "2024-01-02 09:15:00",
                        "open": "1",
                        "high": "2",
                        "low": "1",
                        "close": "2",
                    }
                ]
            },
        ),
    )
    adapter = DhanAdapter(transport=dt, bars_end_date=date(2024, 1, 5))
    assert adapter.get_bars(DI)[0].volume is None


# --- review follow-ups ------------------------------------------------------------

POSITIONS: dict[str, tuple[tuple[str, str], Callable[[Any], dict[str, Any]], str]] = {
    "zerodha": (("GET", f"{ZB}/portfolio/positions"), lambda v: {"data": {"net": v}}, "net"),
    "dhan": (("GET", f"{DB}/v2/positions"), lambda v: {"data": v}, "data"),
    "angelone": (("GET", f"{AB}/order/v1/getPosition"), lambda v: {"data": v}, "data"),
    "fyers": (("GET", f"{FB}/positions"), lambda v: {"netPositions": v}, "netPositions"),
    "iifl": (("GET", f"{IB}/portfolio/positions"), lambda v: {"data": v}, "data"),
    "kotak": (("GET", f"{KB}/positions"), lambda v: {"data": v}, "data"),
    "upstox": (("GET", f"{UB}/portfolio/short-term-positions"), lambda v: {"data": v}, "data"),
}
MAKERS: dict[str, Factory] = {
    "zerodha": _mk(ZerodhaAdapter),
    "dhan": _mk(DhanAdapter),
    **{n: BROKERS[n]["make"] for n in NAMES},
}


@pytest.mark.parametrize("name", sorted(POSITIONS))
def test_positions_container_missing_raises_empty_is_ok(name: str) -> None:
    spec, wrap, _ = POSITIONS[name]
    assert MAKERS[name](_t((spec, wrap([])))).get_positions() == []
    with pytest.raises(MissingBrokerField):
        MAKERS[name](_t((spec, {}))).get_positions()


ORDERS: dict[str, tuple[tuple[str, str], Callable[[Any], dict[str, Any]]]] = {
    "zerodha": (("GET", f"{ZB}/orders"), lambda v: {"data": v}),
    "dhan": (("GET", f"{DB}/v2/orders"), lambda v: {"data": v}),
    **{n: (BROKERS[n]["orders"], BROKERS[n]["orders_body"]) for n in NAMES},
}


@pytest.mark.parametrize("name", sorted(ORDERS))
def test_orders_container_missing_raises_empty_is_ok(name: str) -> None:
    spec, wrap = ORDERS[name]
    assert MAKERS[name](_t((spec, wrap([])))).get_orders() == []
    with pytest.raises(MissingBrokerField):
        MAKERS[name](_t((spec, {}))).get_orders()


def test_default_tick_frame_rejects_float_volume() -> None:
    from tantra_adapters.common.base import BaseRestAdapter

    adapter = BaseRestAdapter(transport=MockTransport())
    with pytest.raises((TypeError, ValueError)):
        adapter._parse_tick_frame('{"NSE:X": {"last_price": "1", "volume": 1.5}}', ["NSE:X"])
    ticks = adapter._parse_tick_frame('{"NSE:X": {"last_price": 1.5, "volume": 3}}', ["NSE:X"])
    assert ticks[0].last_price == Decimal("1.5") and ticks[0].volume == 3


@pytest.mark.parametrize("bad", ["NaN", "Infinity", "-Infinity"])
def test_models_reject_non_finite_last_price(bad: str) -> None:
    with pytest.raises(ValueError, match="positive finite"):
        Quote(instrument=ZI, last_price=Decimal(bad))
    with pytest.raises(ValueError, match="positive finite"):
        Tick(instrument=ZI, last_price=Decimal(bad))


def test_cancel_with_echoed_different_id_raises() -> None:
    t = MockTransport()
    t.add("DELETE", f"{ZB}/orders/regular/1", (200, {"data": {"order_id": "2"}}))
    t.add("GET", f"{ZB}/orders", (200, {"data": [Z_ORDER, {**Z_ORDER, "order_id": "2"}]}))
    with pytest.raises(MissingBrokerField, match="echoed"):
        ZerodhaAdapter(transport=t).cancel_order("1")
