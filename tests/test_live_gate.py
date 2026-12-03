"""Live-order gate: Python adapters fail closed without an explicit opt-in (root gap 0013)."""

from __future__ import annotations

import logging
from decimal import Decimal

import pytest

from tantra_adapters.angelone import AngelOneAdapter
from tantra_adapters.common.live_gate import ALLOW_LIVE_ENV, LiveOrdersDisabled
from tantra_adapters.common.models import OrderRequest, OrderSide, OrderType
from tantra_adapters.common.transport import MockTransport
from tantra_adapters.dhan import DhanAdapter
from tantra_adapters.fyers import FyersAdapter
from tantra_adapters.iifl import IIFLAdapter
from tantra_adapters.kotak import KotakAdapter
from tantra_adapters.paper import PaperBroker
from tantra_adapters.upstox import UpstoxAdapter
from tantra_adapters.zerodha import ZerodhaAdapter

ALL_ADAPTERS = [
    DhanAdapter,
    AngelOneAdapter,
    KotakAdapter,
    FyersAdapter,
    IIFLAdapter,
    UpstoxAdapter,
    ZerodhaAdapter,
]


@pytest.fixture(autouse=True)
def _no_live_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ALLOW_LIVE_ENV, raising=False)


def _request() -> OrderRequest:
    return OrderRequest(
        instrument="NSE:RELIANCE-EQ",
        side=OrderSide.BUY,
        quantity=Decimal("10"),
        order_type=OrderType.LIMIT,
        limit_price=Decimal("2450.00"),
        client_order_id="01234567-89ab-4cde-8123-456789abcdef",
    )


@pytest.mark.parametrize("cls", ALL_ADAPTERS)
def test_all_adapters_gated_by_default(cls: type) -> None:
    transport = MockTransport()
    adapter = cls(transport=transport)
    with pytest.raises(LiveOrdersDisabled, match="TANTRA_ALLOW_LIVE_PYTHON_ORDERS"):
        adapter.place_order(_request())
    with pytest.raises(LiveOrdersDisabled):
        adapter.cancel_order("1")
    assert transport.history == []


def test_allow_live_true_passes_through_and_warns(caplog: pytest.LogCaptureFixture) -> None:
    transport = MockTransport()
    transport.add(
        "POST",
        "https://api.kite.trade/orders/regular",
        (200, {"data": {"order_id": "2501010001"}}),
    )
    transport.add("GET", "https://api.kite.trade/orders", (200, {"data": []}))
    with caplog.at_level(logging.WARNING, logger="tantra_adapters.live_gate"):
        adapter = ZerodhaAdapter(transport=transport, allow_live=True)
    assert any("LIVE order placement enabled" in r.message for r in caplog.records)
    try:
        adapter.place_order(_request())
    except LiveOrdersDisabled:  # pragma: no cover - the assertion below is the point
        pytest.fail("gate blocked an explicitly enabled adapter")
    except Exception:
        pass
    assert transport.history


def test_env_enables_and_explicit_false_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ALLOW_LIVE_ENV, "1")
    enabled = ZerodhaAdapter(transport=MockTransport())
    assert enabled._live_orders_enabled is True
    disabled = ZerodhaAdapter(transport=MockTransport(), allow_live=False)
    transport = disabled.transport
    with pytest.raises(LiveOrdersDisabled):
        disabled.place_order(_request())
    assert transport is disabled.transport


def test_paper_broker_unaffected() -> None:
    broker = PaperBroker({"NSE:RELIANCE-EQ": "2450"})
    broker.place_order(_request())
