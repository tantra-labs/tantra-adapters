"""Base REST adapter shared by every broker connector."""

from __future__ import annotations

import functools
import http.client
import time
import urllib.error
from collections.abc import Callable
from datetime import date, timedelta
from typing import Any, ParamSpec, TypeVar

from tantra_adapters.common.auth import SessionState
from tantra_adapters.common.config import BrokerCredentials
from tantra_adapters.common.idempotency import AmbiguousOrderError, tag_matches_client_order_id
from tantra_adapters.common.live_gate import (
    guard_live_order,
    live_orders_enabled,
    warn_live_enabled,
)
from tantra_adapters.common.logging import log_call_summary, redact_payload
from tantra_adapters.common.models import Order, OrderRequest, Tick
from tantra_adapters.common.parse import (
    MissingBrokerField,
    json_frame,
    optional_int,
    require_decimal,
)
from tantra_adapters.common.protocols import HttpTransport, TickCallback, WebSocketTransport
from tantra_adapters.common.transport import PooledHttpTransport, RetryTransport

_AMBIGUOUS_TRANSPORT_ERRORS = (
    OSError,
    http.client.HTTPException,
    urllib.error.URLError,
    TimeoutError,
)
_AMBIGUOUS_HTTP_STATUSES = frozenset({502, 504})
_GATED_METHODS = ("place_order", "cancel_order", "modify_order")

_P = ParamSpec("_P")
_R = TypeVar("_R")


def _gated(fn: Callable[_P, _R]) -> Callable[_P, _R]:
    """Wrap an order-mutating method so it fails closed without the live opt-in."""

    @functools.wraps(fn)
    def wrapper(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        adapter: Any = args[0]
        guard_live_order(type(adapter).__name__, adapter._live_orders_enabled)
        return fn(*args, **kwargs)

    return wrapper


class BaseRestAdapter:
    """Injected-transport REST adapter skeleton.

    Subclasses provide ``default_base_url`` and the canonical method mappings;
    production uses :class:`PooledHttpTransport` (keep-alive connection
    reuse), tests inject :class:`MockTransport` with canned payloads. Every
    call runs through :meth:`_request`, which applies 429 backoff/retry (via
    :class:`RetryTransport` when ``idempotent=True``), optional
    ``401 -> refresh -> retry`` (only when ``idempotent=True``; non-idempotent
    ``POST`` orders never replay), and emits one redacted call-summary log record.
    """

    default_base_url = "https://api.example.invalid"
    #: Broker data-socket URL; subclasses that support tick streaming set this.
    ws_url: str | None = None

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        for name in _GATED_METHODS:
            method = cls.__dict__.get(name)
            if callable(method):
                setattr(cls, name, _gated(method))

    def __init__(
        self,
        transport: HttpTransport | None = None,
        base_url: str | None = None,
        credentials: BrokerCredentials | None = None,
        bars_end_date: date | None = None,
        ws_transport: WebSocketTransport | None = None,
        *,
        retry: bool = True,
        max_retries: int = 3,
        retry_delay: float = 0.25,
        retry_max_delay: float = 8.0,
        session: SessionState | None = None,
        token_refresh: Callable[[], None] | None = None,
        allow_live: bool | None = None,
    ) -> None:
        #: Live-order opt-in (root gap 0013): explicit flag, else env var.
        self._live_orders_enabled = live_orders_enabled(allow_live)
        if self._live_orders_enabled:
            warn_live_enabled(type(self).__name__)
        transport = transport or PooledHttpTransport()
        if retry and not isinstance(transport, RetryTransport):
            transport = RetryTransport(
                transport,
                max_attempts=max_retries,
                base_delay=retry_delay,
                max_delay=retry_max_delay,
            )
        self.transport: HttpTransport = transport
        self.base_url = base_url or self.default_base_url
        self.credentials = credentials or BrokerCredentials()
        # Historical-candle range anchor. Defaults to today for production;
        # tests pin a fixed date so MockTransport URLs stay deterministic.
        self.bars_end_date = bars_end_date or date.today()
        # Injected WebSocket transport (mock in offline tests, production
        # implementations plugged by the concrete adapter).
        self.ws_transport = ws_transport
        #: Expiry tracking for the broker access token (``common/auth.py``).
        self.session: SessionState | None = session
        #: Zero-argument callback re-running the broker login (rotates the
        #: token and updates ``credentials`` + ``session`` in place).
        self.token_refresh: Callable[[], None] | None = token_refresh

    def _bars_range(self, days: int) -> tuple[str, str]:
        """Inclusive ``(from_date, to_date)`` ISO strings covering ``days``."""
        end = self.bars_end_date
        start = end - timedelta(days=max(days, 1))
        return start.isoformat(), end.isoformat()

    def _refetch_order(self, order_id: str, echoed: object = None) -> Order:
        """Re-read the REQUESTED ``order_id`` from the order book; never fabricate an ``Order``.

        If the broker echoed a different id on cancel, that is a contradiction and raises.
        """
        if echoed is not None and str(echoed) != order_id:
            raise MissingBrokerField(
                "order_id", f"cancel_order {order_id}: broker echoed {echoed!r}"
            )
        for order in self.get_orders():
            if order.order_id == order_id:
                return order
        raise MissingBrokerField("order_id", f"cancel_order {order_id}")

    def _ws_url(self) -> str:
        if self.ws_url is None:
            raise NotImplementedError(f"{type(self).__name__} has no tick stream")
        return self.ws_url

    def _ws_headers(self) -> dict[str, str]:
        """WebSocket handshake headers (overridden per broker for auth)."""
        return {}

    def _subscribe_channels(self, instruments: list[str]) -> list[str]:
        """Broker-specific channel/token names for the requested instruments."""
        return list(instruments)

    def _parse_tick_frame(self, frame: str, instruments: list[str]) -> list[Tick]:
        """Parse one WebSocket frame into canonical :class:`Tick` records."""
        del instruments
        payload = json_frame(frame)
        ticks: list[Tick] = []
        for instrument, data in payload.items():
            if not isinstance(data, dict):
                continue
            ticks.append(
                Tick(
                    instrument=instrument,
                    last_price=require_decimal(data, "last_price", context="tick"),
                    volume=optional_int(data, "volume"),
                    bid=data.get("bid"),
                    ask=data.get("ask"),
                )
            )
        return ticks

    async def subscribe_ticks(
        self,
        instruments: list[str],
        callback: TickCallback,
    ) -> None:
        """Stream ticks for ``instruments`` until the socket closes."""
        if self.ws_transport is None:
            raise NotImplementedError(
                f"{type(self).__name__} requires an injected ws_transport (or a broker ws impl)"
            )
        await self.ws_transport.connect(self._ws_url(), self._ws_headers())
        try:
            await self.ws_transport.subscribe(self._subscribe_channels(instruments))
            while True:
                try:
                    frame = await self.ws_transport.receive()
                except ConnectionError:
                    return
                for tick in self._parse_tick_frame(frame, instruments):
                    callback(tick)
        finally:
            await self.ws_transport.disconnect()

    def connect(self) -> None:
        """Establish the authenticated session (no-op for stateless tokens)."""
        return None

    def disconnect(self) -> None:
        """Close pooled transport connections (keep-alive teardown)."""
        close = getattr(self.transport, "close", None)
        if callable(close):
            close()
        return None

    def _headers(self) -> dict[str, str]:
        return {
            "User-Agent": "tantra-adapters/0.1.0",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    def _broker_name(self) -> str:
        name = type(self).__name__
        return name.removesuffix("Adapter").lower() or name

    def _log_call(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        status: int,
        elapsed_secs: float,
        attempts: int,
    ) -> None:
        log_call_summary(
            broker=self._broker_name(),
            method=method,
            url=url,
            status=status,
            latency_ms=elapsed_secs * 1000.0,
            attempts=attempts,
            headers=headers,
        )

    def _request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        payload: dict[str, Any] | None = None,
        *,
        idempotent: bool = True,
    ) -> Any:
        """Perform one adapter call: refresh, transport, 401 handling, log, validate.

        - Refreshes the access token *before* the request when ``SessionState``
          has expired (safe for all methods because nothing was sent yet).
        - On ``401`` with ``token_refresh`` configured, refreshes the token.
          Only retries automatically when ``idempotent=True``; non-idempotent
          requests (such as ``POST`` order placement) are never replayed.
        - Emits a single redacted call-summary record (see ``common/logging``).
        """
        if (
            self.session is not None
            and self.token_refresh is not None
            and self.session.is_expired()
        ):
            self.token_refresh()
        url = f"{self.base_url}{path}"
        started = time.monotonic()
        req_headers = self._headers()
        try:
            status, body = self.transport.request(
                method,
                url,
                headers=req_headers,
                params=params,
                payload=payload,
                idempotent=idempotent,
            )
        except BrokerApiError as exc:
            self._log_call(
                method,
                url,
                req_headers,
                exc.status,
                time.monotonic() - started,
                self._attempts(),
            )
            raise
        attempts = self._attempts()
        if status == 401 and self.token_refresh is not None:
            self.token_refresh()
            if idempotent:
                req_headers = self._headers()
                status, body = self.transport.request(
                    method,
                    url,
                    headers=req_headers,
                    params=params,
                    payload=payload,
                    idempotent=True,
                )
                attempts += self._attempts()
        self._log_call(method, url, req_headers, status, time.monotonic() - started, attempts)
        self._raise_for_status(status, body)
        return body

    def _attempts(self) -> int:
        """Total requests the wrapped transport made for its last call."""
        return int(getattr(self.transport, "last_request_attempts", 1))

    def _get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        return self._request("GET", path, params=params, idempotent=True)

    def _post(
        self,
        path: str,
        payload: dict[str, Any],
        *,
        idempotent: bool = False,
    ) -> Any:
        return self._request("POST", path, payload=payload, idempotent=idempotent)

    def _place_order_post(
        self,
        path: str,
        payload: dict[str, Any],
        *,
        client_order_id: str,
        tag: str,
    ) -> Any:
        """Send an order-placement POST with strict non-retry and typed ambiguity."""
        url = f"{self.base_url}{path}"
        started = time.monotonic()
        try:
            return self._request("POST", path, payload=payload, idempotent=False)
        except _AMBIGUOUS_TRANSPORT_ERRORS as exc:
            self._log_call(
                "POST",
                url,
                self._headers(),
                0,
                time.monotonic() - started,
                self._attempts(),
            )
            raise AmbiguousOrderError(
                client_order_id=client_order_id,
                tag=tag,
                cause=exc,
            ) from exc
        except BrokerApiError as exc:
            if exc.status in _AMBIGUOUS_HTTP_STATUSES:
                raise AmbiguousOrderError(
                    client_order_id=client_order_id,
                    tag=tag,
                    message=f"HTTP {exc.status}",
                    cause=exc,
                ) from exc
            raise

    def _delete(self, path: str) -> Any:
        return self._request("DELETE", path, idempotent=True)

    def get_orders(self) -> list[Order]:
        """Fetch today's order book from the broker (override per adapter)."""
        raise NotImplementedError(f"{type(self).__name__} does not implement get_orders()")

    def find_order_by_client_id(self, client_order_id: str) -> Order | None:
        """Locate an order in the broker's order book matching ``client_order_id``."""
        for order in self.get_orders():
            raw_cid = order.meta.get("client_order_id")
            if isinstance(raw_cid, str) and raw_cid == client_order_id:
                return order
            raw_tag = order.meta.get("tag")
            if isinstance(raw_tag, str) and tag_matches_client_order_id(raw_tag, client_order_id):
                return order
        return None

    def reconcile_order(self, request: OrderRequest) -> Order | None:
        """Reconcile an ambiguous order submission via broker order-book lookup."""
        lookup_key = (request.client_order_id or request.tag or "").strip()
        if not lookup_key:
            raise ValueError("reconcile_order requires client_order_id or tag")
        return self.find_order_by_client_id(lookup_key)

    @staticmethod
    def _raise_for_status(status: int, body: Any) -> None:
        if status >= 400:
            detail = body if isinstance(body, (dict, str)) else None
            raise BrokerApiError(status, detail)


class BrokerApiError(RuntimeError):
    """Raised when a broker endpoint returns an HTTP error status."""

    def __init__(self, status: int, detail: object = None) -> None:
        self.status = status
        self.detail = detail
        super().__init__(f"broker API error {status}: {redact_payload(detail)!r}")
