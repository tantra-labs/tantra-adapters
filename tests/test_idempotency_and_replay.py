"""Gap 0008 — order idempotency tags, no-retry/no-401-replay POSTs, and ambiguity recovery."""

from __future__ import annotations

import http.client
import json
import socket
import threading
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, cast

import pytest
from pydantic import SecretStr

from tantra_adapters.angelone import AngelOneAdapter
from tantra_adapters.common import (
    AmbiguousOrderError,
    BrokerApiError,
    MockTransport,
    SessionState,
    decode_uuid_tag,
    encode_order_tag,
    tag_matches_client_order_id,
)
from tantra_adapters.common.config import BrokerCredentials
from tantra_adapters.common.models import OrderRequest, OrderSide, OrderStatus, OrderType
from tantra_adapters.common.transport import PooledHttpTransport, RetryTransport
from tantra_adapters.dhan import DhanAdapter
from tantra_adapters.fyers import FyersAdapter
from tantra_adapters.iifl import IIFLAdapter
from tantra_adapters.kotak import KotakAdapter
from tantra_adapters.upstox import UpstoxAdapter
from tantra_adapters.zerodha import ZerodhaAdapter

GOLDEN_UUID = "01234567-89ab-4cde-8123-456789abcdef"
GOLDEN_TAG_20 = "AERUKZ4JVNGN5AJDIVTQ"
GOLDEN_TAG_26 = "AERUKZ4JVNGN5AJDIVTYTK6N54"


def _sample_request(
    *,
    client_order_id: str | None = GOLDEN_UUID,
    tag: str | None = None,
) -> OrderRequest:
    return OrderRequest(
        instrument="NSE:RELIANCE-EQ",
        side=OrderSide.BUY,
        quantity=Decimal("10"),
        order_type=OrderType.LIMIT,
        limit_price=Decimal("2450.00"),
        client_order_id=client_order_id,
        tag=tag,
    )


class _FailingPostTransport(MockTransport):
    """MockTransport that raises a post-send error on matching POST calls."""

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


class _DropFirstPostServer(ThreadingHTTPServer):
    """Loopback server dropping the first request socket after reading bytes."""

    post_requests = 0
    get_requests = 0


class _DropHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:
        server = cast(_DropFirstPostServer, self.server)
        server.get_requests += 1
        if server.get_requests == 1:
            self.connection.close()
            return
        body = json.dumps({"ok": True}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        if length:
            self.rfile.read(length)
        server = cast(_DropFirstPostServer, self.server)
        server.post_requests += 1
        # Simulate broker accepting order then TCP resetting before response headers.
        self.connection.close()

    def log_message(self, format: str, *args: Any) -> None:
        del format, args


def _start_drop_server() -> tuple[_DropFirstPostServer, str]:
    server = _DropFirstPostServer(("127.0.0.1", 0), _DropHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    _host, port, *_ = server.server_address
    return server, f"http://127.0.0.1:{port}"


# --- Golden Tag Encoding & Matching Parity with Rust --------------------------


def test_order_tag_matches_rust_golden_vectors() -> None:
    req = _sample_request(client_order_id=GOLDEN_UUID)
    tag20 = encode_order_tag(req, max_len=20, alphanumeric_only=True)
    tag26 = encode_order_tag(req, max_len=30, alphanumeric_only=True)

    assert tag20 == GOLDEN_TAG_20
    assert len(tag20) == 20
    assert tag20.isalnum()

    assert tag26 == GOLDEN_TAG_26
    assert len(tag26) == 26
    assert tag26.isalnum()

    assert decode_uuid_tag(tag26) == GOLDEN_UUID
    assert decode_uuid_tag(tag20) is None

    assert tag_matches_client_order_id(tag20, GOLDEN_UUID)
    assert tag_matches_client_order_id(tag26, GOLDEN_UUID)
    assert not tag_matches_client_order_id("OTHERVALUE1234567890", GOLDEN_UUID)


# --- Broker Payload Mapping & Fail-Closed Guard -------------------------------


@pytest.mark.parametrize(
    ("adapter_cls", "method", "url", "ok_body", "tag_key", "expected_tag"),
    [
        (
            ZerodhaAdapter,
            "POST",
            "https://api.kite.trade/orders/regular",
            {"data": {"order_id": "K-1"}},
            "tag",
            GOLDEN_TAG_20,
        ),
        (
            UpstoxAdapter,
            "POST",
            "https://api.upstox.com/v2/order/place",
            {"data": {"order_id": "U-1"}},
            "tag",
            GOLDEN_TAG_26,
        ),
        (
            AngelOneAdapter,
            "POST",
            "https://apiconnect.angelbroking.com/rest/secure/angelbroking/order/v1/placeOrder",
            {"status": True, "data": {"orderid": "A-1"}},
            "ordertag",
            GOLDEN_TAG_20,
        ),
        (
            DhanAdapter,
            "POST",
            "https://api.dhan.co/v2/orders",
            {"orderId": "D-1"},
            "correlationId",
            GOLDEN_TAG_26,
        ),
        (
            FyersAdapter,
            "POST",
            "https://api-t1.fyers.in/api/v3/orders",
            {"data": {"id": "F-1"}},
            "orderTag",
            GOLDEN_TAG_26,
        ),
        (
            IIFLAdapter,
            "POST",
            "https://tools.iiflsec.com/a/equities/1.0/orders/place",
            {"data": {"order_id": "I-1"}},
            "orderTag",
            GOLDEN_TAG_26,
        ),
        (
            KotakAdapter,
            "POST",
            "https://gw-napi.kotaksecurities.com/Orders/1.0/orders/place",
            {"data": {"orderid": "KT-1"}},
            "tag",
            GOLDEN_TAG_20,
        ),
    ],
)
def test_every_broker_emits_wire_tag_and_fails_closed_when_absent(
    adapter_cls: type[Any],
    method: str,
    url: str,
    ok_body: dict[str, Any],
    tag_key: str,
    expected_tag: str,
) -> None:
    transport = MockTransport()
    transport.add(method, url, (200, ok_body))
    adapter = adapter_cls(transport=transport)

    # Absent client_order_id AND absent tag -> fail closed before any HTTP call.
    with pytest.raises(ValueError, match=r"client_order_id|tag"):
        adapter.place_order(_sample_request(client_order_id=None, tag=None))
    assert len(transport.history) == 0

    order = adapter.place_order(_sample_request(client_order_id=GOLDEN_UUID))
    assert len(transport.history) == 1
    sent_payload = transport.history[0][2]
    assert sent_payload is not None
    assert sent_payload[tag_key] == expected_tag
    assert order.meta.get("client_order_id") == GOLDEN_UUID
    assert order.meta.get("tag") == expected_tag


def test_explicit_tag_without_client_order_id_is_sanitized_and_sent() -> None:
    transport = MockTransport()
    transport.add(
        "POST",
        "https://api.kite.trade/orders/regular",
        (200, {"data": {"order_id": "K-2"}}),
    )
    adapter = ZerodhaAdapter(transport=transport)
    order = adapter.place_order(_sample_request(client_order_id=None, tag="ALGO01"))
    sent_payload = transport.history[0][2]
    assert sent_payload is not None
    assert sent_payload["tag"] == "ALGO01"
    assert order.meta.get("tag") == "ALGO01"


# --- Non-Idempotent Transport Guarantees --------------------------------------


def test_pooled_transport_never_retries_non_idempotent_post_after_drop() -> None:
    server, base = _start_drop_server()
    try:
        transport = PooledHttpTransport(timeout=1.0)
        # Idempotent GET drops once then succeeds on retry.
        status, body = transport.request("GET", f"{base}/ok", idempotent=True)
        assert status == 200
        assert body == {"ok": True}
        assert server.get_requests == 2

        # Non-idempotent POST drops -> MUST NOT retry.
        with pytest.raises((http.client.HTTPException, OSError, socket.error)):
            transport.request(
                "POST",
                f"{base}/orders",
                payload={"qty": "10"},
                idempotent=False,
            )
        assert server.post_requests == 1
        transport.close()
    finally:
        server.shutdown()
        server.server_close()


def test_retry_transport_never_retries_429_for_non_idempotent_post() -> None:
    inner = MockTransport()
    inner.add("POST", "https://api.example.invalid/orders", (429, {"error": "rate limit"}))
    transport = RetryTransport(inner, max_attempts=3, sleep=lambda _s: None)

    with pytest.raises(BrokerApiError) as excinfo:
        transport.request(
            "POST",
            "https://api.example.invalid/orders",
            payload={"qty": "10"},
            idempotent=False,
        )
    assert excinfo.value.status == 429
    assert len(inner.history) == 1
    assert transport.last_request_attempts == 1


# --- 401 on POST Place Order Must Never Replay --------------------------------


def test_401_on_place_order_does_not_replay_post() -> None:
    transport = MockTransport()
    transport.add(
        "POST",
        "https://api.dhan.co/v2/orders",
        [(401, {"error": "expired"}), (200, {"orderId": "SHOULD-NOT-RUN"})],
    )
    refresh_calls = 0

    def _refresh() -> None:
        nonlocal refresh_calls
        refresh_calls += 1
        adapter.credentials.access_token = SecretStr(f"fresh-{refresh_calls}")
        adapter.session = SessionState(access_token=f"fresh-{refresh_calls}", expires_at=4102444800)

    adapter = DhanAdapter(
        transport=transport,
        credentials=BrokerCredentials(access_token=SecretStr("stale")),
        session=SessionState(access_token="stale", expires_at=4102444800),
        token_refresh=_refresh,
    )
    with pytest.raises(BrokerApiError) as excinfo:
        adapter.place_order(_sample_request(client_order_id=GOLDEN_UUID))
    assert excinfo.value.status == 401
    # Token refreshes for subsequent calls, but POST place_order MUST run only once.
    assert refresh_calls == 1
    assert len(transport.history) == 1


# --- AmbiguousOrderError & Order-Book Reconciliation --------------------------


def test_post_timeout_raises_ambiguous_order_error_and_reconciles_by_tag() -> None:
    failing = _FailingPostTransport(TimeoutError("read timed out"))
    failing.add(
        "GET",
        "https://api.kite.trade/orders",
        (
            200,
            {
                "data": [
                    {
                        "order_id": "K-RECON-99",
                        "exchange": "NSE",
                        "tradingsymbol": "RELIANCE-EQ",
                        "transaction_type": "BUY",
                        "quantity": "10",
                        "filled_quantity": "10",
                        "average_price": "2450.00",
                        "status": "COMPLETE",
                        "tag": GOLDEN_TAG_20,
                    }
                ]
            },
        ),
    )
    adapter = ZerodhaAdapter(transport=failing)

    with pytest.raises(AmbiguousOrderError) as excinfo:
        adapter.place_order(_sample_request(client_order_id=GOLDEN_UUID))

    assert excinfo.value.client_order_id == GOLDEN_UUID
    assert excinfo.value.tag == GOLDEN_TAG_20
    # Never retried after timeout.
    assert sum(1 for m, _u, _idem in failing.calls if m == "POST") == 1
    assert all(not idem for m, _u, idem in failing.calls if m == "POST")

    recovered = adapter.find_order_by_client_id(GOLDEN_UUID)
    assert recovered is not None
    assert recovered.order_id == "K-RECON-99"
    assert recovered.status is OrderStatus.COMPLETE
    assert recovered.filled_quantity == Decimal("10")
    assert recovered.meta.get("tag") == GOLDEN_TAG_20


def test_gateway_timeout_504_raises_ambiguous_order_error() -> None:
    transport = MockTransport()
    transport.add(
        "POST",
        "https://api.upstox.com/v2/order/place",
        (504, {"message": "gateway timeout"}),
    )
    adapter = UpstoxAdapter(transport=transport)
    with pytest.raises(AmbiguousOrderError) as excinfo:
        adapter.place_order(_sample_request(client_order_id=GOLDEN_UUID))
    assert excinfo.value.client_order_id == GOLDEN_UUID
    assert excinfo.value.tag == GOLDEN_TAG_26
    assert len(transport.history) == 1
