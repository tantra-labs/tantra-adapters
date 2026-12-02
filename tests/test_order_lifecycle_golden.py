"""Replay of the tantra-core order-lifecycle golden fixture (root gap 0010 step 7)."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from tantra_adapters.common import (
    AmbiguousOrderError,
    MockTransport,
    decode_uuid_tag,
    encode_order_tag,
    tag_matches_client_order_id,
)
from tantra_adapters.common.models import OrderRequest, OrderSide, OrderType
from tantra_adapters.zerodha import ZerodhaAdapter

_FIXTURE_PATH = (
    Path(__file__).resolve().parents[2]
    / "tantra-core"
    / "schema"
    / "golden"
    / "order_lifecycle_golden.json"
)


def _load_fixture() -> dict[str, Any]:
    if not _FIXTURE_PATH.is_file():
        pytest.skip(
            f"tantra-core golden fixture not found (sibling checkout missing): {_FIXTURE_PATH}"
        )
    loaded: dict[str, Any] = json.loads(_FIXTURE_PATH.read_text(encoding="utf-8"))
    return loaded


class _FailingPostTransport(MockTransport):
    """MockTransport that raises a post-send error on POST calls and records them."""

    def __init__(self, exc: BaseException) -> None:
        super().__init__()
        self._exc = exc
        self.calls: list[tuple[str, str, bool]] = []

    def request(
        self,
        method: str,
        url: str,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        payload: dict[str, Any] | None = None,
        *,
        idempotent: bool = True,
    ) -> tuple[int, Any]:
        self.calls.append((method, url, idempotent))
        if method.upper() == "POST":
            self.history.append((f"POST {url}", url, payload, dict(headers or {})))
            raise self._exc
        return super().request(
            method, url, headers=headers, params=params, payload=payload, idempotent=idempotent
        )


def _request_from_fixture(fx: dict[str, Any]) -> OrderRequest:
    wire = fx["order_request"]
    assert wire["side"] == "BUY"
    assert wire["order_type"] == {"type": "market"}
    inst = wire["instrument"]
    return OrderRequest(
        instrument=f"{inst['exchange']}:{inst['symbol']}",
        side=OrderSide.BUY,
        quantity=Decimal(wire["quantity"]),
        order_type=OrderType.MARKET,
        client_order_id=wire["client_order_id"],
    )


def test_wire_tags_match_golden() -> None:
    fx = _load_fixture()
    cid = fx["client_order_id"]
    compact = fx["wire_tags"]["compact_20"]
    full = fx["wire_tags"]["full_26"]
    assert encode_order_tag(cid, max_len=20, alphanumeric_only=True) == compact
    assert encode_order_tag(cid, max_len=30, alphanumeric_only=True) == full
    assert decode_uuid_tag(full) == cid
    assert tag_matches_client_order_id(compact, cid)


def test_request_maps_to_golden_compact_tag() -> None:
    fx = _load_fixture()
    req = _request_from_fixture(fx)
    assert req.client_order_id == fx["client_order_id"]
    assert (
        encode_order_tag(req, max_len=20, alphanumeric_only=True) == fx["wire_tags"]["compact_20"]
    )

    transport = MockTransport()
    transport.add(
        "POST",
        "https://api.kite.trade/orders/regular",
        (200, {"data": {"order_id": fx["broker_order_id"]}}),
    )
    ZerodhaAdapter(transport=transport).place_order(req)
    sent = transport.history[0][2]
    assert sent is not None
    assert sent["tag"] == fx["wire_tags"]["compact_20"]


def test_ambiguous_submit_then_reconcile_from_order_book() -> None:
    fx = _load_fixture()
    cid = fx["client_order_id"]
    assert fx["submit"]["first_attempt"] == "outcome_unknown_after_send"
    book = fx["submit"]["book_after_timeout"]
    inst = fx["order_request"]["instrument"]

    transport = _FailingPostTransport(TimeoutError("read timed out"))
    transport.add(
        "GET",
        "https://api.kite.trade/orders",
        (
            200,
            {
                "data": [
                    {
                        "order_id": book["order_id"],
                        "exchange": inst["exchange"],
                        "tradingsymbol": inst["symbol"],
                        "transaction_type": "BUY",
                        "quantity": fx["order_request"]["quantity"],
                        "filled_quantity": book["filled_quantity"],
                        "average_price": "0",
                        "status": "OPEN",  # broker-shape equivalent of golden status "New"
                        "tag": book["tag"],
                    }
                ]
            },
        ),
    )
    adapter = ZerodhaAdapter(transport=transport)

    with pytest.raises(AmbiguousOrderError) as excinfo:
        adapter.place_order(_request_from_fixture(fx))
    assert excinfo.value.client_order_id == cid
    posts = [c for c in transport.calls if c[0] == "POST"]
    assert len(posts) == fx["expected"]["broker_orders_placed"]

    recovered = adapter.find_order_by_client_id(cid)
    assert recovered is not None
    assert recovered.order_id == fx["broker_order_id"]
    assert recovered.filled_quantity == Decimal(book["filled_quantity"])
