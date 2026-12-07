"""Base REST adapter shared by every broker connector."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import http.client
import inspect
import threading
import time
import urllib.error
from collections.abc import Callable
from datetime import date, datetime, timedelta
from enum import StrEnum
from typing import Any, ParamSpec, TypeVar

from tantra.adapters.rate_limit import RateLimiter, RateLimiterRegistry

from tantra_adapters.common.auth import TOKEN_ONLY_BROKERS, SessionState
from tantra_adapters.common.config import BrokerCredentials
from tantra_adapters.common.errors import BrokerApiError, SessionExpired
from tantra_adapters.common.idempotency import AmbiguousOrderError, tag_matches_client_order_id
from tantra_adapters.common.instruments import CatalogInstrumentResolver, InstrumentResolver
from tantra_adapters.common.live_gate import (
    guard_live_order,
    live_orders_enabled,
    warn_live_enabled,
)
from tantra_adapters.common.logging import log_call_summary
from tantra_adapters.common.models import Bar, Margin, Order, OrderRequest, Position, Quote, Tick
from tantra_adapters.common.parse import (
    MissingBrokerField,
    json_frame,
    optional_int,
    parse_ts,
    require_decimal,
    split_instrument,
    today_ist,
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

#: Per-broker token-bucket budgets: ``{"order": (cap, rate/s), "data": (cap, rate/s)}``.
BROKER_RATE_LIMITS: dict[str, dict[str, tuple[float, float]]] = {
    "zerodha": {"order": (10.0, 10.0), "data": (3.0, 3.0)},
    "dhan": {"order": (10.0, 10.0), "data": (5.0, 5.0)},
    "upstox": {"order": (10.0, 10.0), "data": (5.0, 5.0)},
    "angelone": {"order": (10.0, 10.0), "data": (5.0, 5.0)},
    "fyers": {"order": (10.0, 10.0), "data": (5.0, 5.0)},
    "kotak": {"order": (10.0, 10.0), "data": (5.0, 5.0)},
    "iifl": {"order": (10.0, 10.0), "data": (5.0, 5.0)},
}

_SHARED_RATE_LIMITERS = RateLimiterRegistry()

_P = ParamSpec("_P")
_R = TypeVar("_R")


class BackpressurePolicy(StrEnum):
    """Explicit bounded-queue policy for streaming ticks (gap 0017)."""

    DROP_OLDEST = "drop_oldest"
    DROP_NEWEST = "drop_newest"
    BLOCK = "block"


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

    Sync-only REST adapter base (async callers wrap via
    :class:`~tantra_adapters.wheel_adapter.BrokerWheelAdapter` using
    ``asyncio.to_thread`` so sleeps/HTTP I/O never stall an event loop).
    """

    default_base_url = "https://api.example.invalid"
    #: Broker data-socket URL; production live feeds live in Rust ``tantra-market``.
    ws_url: str | None = None
    _split_instrument = staticmethod(split_instrument)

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
        resolver: InstrumentResolver | None = None,
        clock: Callable[[], datetime] | None = None,
        proxy_url: str | None = None,
        source_address: tuple[str, int] | str | None = None,
        rate_limiter_registry: RateLimiterRegistry | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock_ns: Callable[[], int] = time.monotonic_ns,
        ws_queue_maxsize: int = 1024,
        ws_backpressure: BackpressurePolicy = BackpressurePolicy.DROP_OLDEST,
        ws_max_reconnects: int = 0,
        ws_reconnect_delay: float = 0.05,
        ws_heartbeat_interval: float | None = None,
    ) -> None:
        self._live_orders_enabled = live_orders_enabled(allow_live)
        if self._live_orders_enabled:
            warn_live_enabled(type(self).__name__)
        if transport is None:
            transport = PooledHttpTransport(proxy_url=proxy_url, source_address=source_address)
        if retry and not isinstance(transport, RetryTransport):
            transport = RetryTransport(
                transport,
                max_attempts=max_retries,
                base_delay=retry_delay,
                max_delay=retry_max_delay,
                sleep=sleep,
            )
        self.transport: HttpTransport = transport
        self.base_url = base_url or self.default_base_url
        self.credentials = credentials or BrokerCredentials()
        self._clock = clock
        self.bars_end_date = bars_end_date or today_ist(clock)
        self.ws_transport = ws_transport
        self.session: SessionState | None = session
        self.token_refresh: Callable[[], None] | None = token_refresh
        self.resolver: InstrumentResolver = resolver or CatalogInstrumentResolver()
        self._refresh_lock = threading.Lock()
        self._rate_limiters = rate_limiter_registry
        self._sleep = sleep
        self._clock_ns = clock_ns
        self._ws_queue_maxsize = ws_queue_maxsize
        self._ws_backpressure = ws_backpressure
        self._ws_max_reconnects = ws_max_reconnects
        self._ws_reconnect_delay = ws_reconnect_delay
        self._ws_heartbeat_interval = ws_heartbeat_interval

    @property
    def supports_streaming(self) -> bool:
        """Streaming stays False unless an explicit WebSocket transport is plugged (gap 0017)."""
        return False

    def capabilities(self) -> dict[str, bool]:
        """Lightweight capability summary matching gap 0017 ``streaming=False`` contract."""
        return {
            "orders": True,
            "quotes": True,
            "historical_bars": True,
            "streaming": self.supports_streaming,
        }

    def _bars_range(self, days: int) -> tuple[str, str]:
        """Inclusive ``(from_date, to_date)`` ISO strings covering ``days``."""
        end = self.bars_end_date
        start = end - timedelta(days=max(days, 1))
        return start.isoformat(), end.isoformat()

    def _refetch_order(self, order_id: str, echoed: object = None) -> Order:
        """Re-read the REQUESTED ``order_id`` from the order book."""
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
        return {}

    def _subscribe_channels(self, instruments: list[str]) -> list[str]:
        return list(instruments)

    def _parse_tick_frame(self, frame: str, instruments: list[str]) -> list[Tick]:
        """Parse one WebSocket frame into canonical :class:`Tick` records."""
        del instruments
        payload = json_frame(frame)
        ticks: list[Tick] = []
        for instrument, data in payload.items():
            if not isinstance(data, dict):
                continue
            raw_ts = data.get("timestamp") or data.get("ts") or data.get("ltt")
            ticks.append(
                Tick(
                    instrument=instrument,
                    last_price=require_decimal(data, "last_price", context="tick"),
                    ts=parse_ts(raw_ts) if raw_ts else None,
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
        """Stream ticks via bounded queue, decoupled worker, reconnect/resubscribe & heartbeat."""
        if self.ws_transport is None:
            raise NotImplementedError(
                f"{type(self).__name__} requires an injected ws_transport "
                "(production WebSocket feeds are provided by Rust tantra-market)"
            )

        queue: asyncio.Queue[Tick | None] = asyncio.Queue(maxsize=self._ws_queue_maxsize)

        async def _consumer() -> None:
            while True:
                item = await queue.get()
                try:
                    if item is None:
                        return
                    callback(item)
                finally:
                    queue.task_done()

        async def _enqueue(tick: Tick) -> None:
            if self._ws_backpressure is BackpressurePolicy.BLOCK:
                await queue.put(tick)
                return
            if queue.full():
                if self._ws_backpressure is BackpressurePolicy.DROP_NEWEST:
                    return
                with contextlib.suppress(asyncio.QueueEmpty):
                    queue.get_nowait()
                    queue.task_done()
            queue.put_nowait(tick)

        consumer_task = asyncio.create_task(_consumer())
        reconnects = 0
        channels = self._subscribe_channels(instruments)
        try:
            while True:
                await self.ws_transport.connect(self._ws_url(), self._ws_headers())
                await self.ws_transport.subscribe(channels)
                try:
                    while True:
                        try:
                            if self._ws_heartbeat_interval is not None:
                                frame = await asyncio.wait_for(
                                    self.ws_transport.receive(),
                                    timeout=self._ws_heartbeat_interval,
                                )
                            else:
                                frame = await self.ws_transport.receive()
                        except TimeoutError:
                            ping = getattr(self.ws_transport, "ping", None)
                            if callable(ping):
                                result = ping()
                                if inspect.isawaitable(result):
                                    await result
                            continue
                        except ConnectionError:
                            if reconnects < self._ws_max_reconnects:
                                reconnects += 1
                                await asyncio.sleep(self._ws_reconnect_delay * reconnects)
                                break
                            return
                        for tick in self._parse_tick_frame(frame, instruments):
                            await _enqueue(tick)
                finally:
                    await self.ws_transport.disconnect()
        finally:
            await queue.put(None)
            await consumer_task

    def connect(self) -> None:
        return None

    def disconnect(self) -> None:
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

    def _rate_limiter_for(self, kind: str) -> RateLimiter:
        broker = self._broker_name()
        api_key = self.credentials.api_key
        registry = self._rate_limiters
        if registry is None:
            registry = _SHARED_RATE_LIMITERS
            bucket_owner = f"{broker}:{api_key}" if api_key else f"{broker}:anon-{id(self)}"
        else:
            bucket_owner = f"{broker}:{api_key or 'default'}"
        cap, rate = BROKER_RATE_LIMITS.get(broker, {"order": (10.0, 10.0), "data": (5.0, 5.0)})[
            kind
        ]
        return registry.get(bucket_owner, kind, capacity=cap, refill_rate=rate)

    def _acquire_rate_limit(self, kind: str) -> None:
        limiter = self._rate_limiter_for(kind)
        while not limiter.try_acquire(1.0, now_ns=self._clock_ns()):
            available = limiter.available_tokens(now_ns=self._clock_ns())
            deficit = max(0.0, 1.0 - available)
            delay_s = deficit / limiter.refill_rate if limiter.refill_rate > 0 else 0.05
            self._sleep(delay_s)

    def _ensure_fresh_session(self) -> None:
        if self.session is None:
            return
        if not self.session.is_expired():
            return
        if self.token_refresh is None:
            if self._broker_name() in TOKEN_ONLY_BROKERS:
                raise SessionExpired(self._broker_name(), "provisioned token expired")
            return
        with self._refresh_lock:
            if self.session.is_expired():
                self.token_refresh()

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
        bucket: str = "data",
    ) -> Any:
        self._ensure_fresh_session()
        self._acquire_rate_limit(bucket)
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
            with self._refresh_lock:
                self.token_refresh()
            if idempotent:
                self._acquire_rate_limit(bucket)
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
        return int(getattr(self.transport, "last_request_attempts", 1))

    def _get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        return self._request("GET", path, params=params, idempotent=True, bucket="data")

    def _post(
        self,
        path: str,
        payload: dict[str, Any],
        *,
        idempotent: bool = False,
        bucket: str = "order",
    ) -> Any:
        return self._request("POST", path, payload=payload, idempotent=idempotent, bucket=bucket)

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
            return self._request("POST", path, payload=payload, idempotent=False, bucket="order")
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
        return self._request("DELETE", path, idempotent=True, bucket="order")

    def get_quote(self, instrument: str) -> Quote:
        raise NotImplementedError(f"{type(self).__name__} does not implement get_quote()")

    def get_bars(self, instrument: str, interval: str = "1d", days: int = 100) -> list[Bar]:
        raise NotImplementedError(f"{type(self).__name__} does not implement get_bars()")

    def place_order(self, request: OrderRequest) -> Order:
        raise NotImplementedError(f"{type(self).__name__} does not implement place_order()")

    def cancel_order(self, order_id: str) -> Order:
        raise NotImplementedError(f"{type(self).__name__} does not implement cancel_order()")

    def get_orders(self) -> list[Order]:
        raise NotImplementedError(f"{type(self).__name__} does not implement get_orders()")

    def get_positions(self) -> list[Position]:
        raise NotImplementedError(f"{type(self).__name__} does not implement get_positions()")

    def get_margin(self) -> Margin:
        raise NotImplementedError(f"{type(self).__name__} does not implement get_margin()")

    def find_order_by_client_id(self, client_order_id: str) -> Order | None:
        for order in self.get_orders():
            raw_cid = order.meta.get("client_order_id")
            if isinstance(raw_cid, str) and raw_cid == client_order_id:
                return order
            raw_tag = order.meta.get("tag")
            if isinstance(raw_tag, str) and tag_matches_client_order_id(raw_tag, client_order_id):
                return order
        return None

    def reconcile_order(self, request: OrderRequest) -> Order | None:
        lookup_key = (request.client_order_id or request.tag or "").strip()
        if not lookup_key:
            raise ValueError("reconcile_order requires client_order_id or tag")
        return self.find_order_by_client_id(lookup_key)

    @staticmethod
    def _raise_for_status(status: int, body: Any) -> None:
        if status >= 400:
            detail = body if isinstance(body, (dict, str)) else None
            raise BrokerApiError(status, detail)


__all__ = [
    "BROKER_RATE_LIMITS",
    "BackpressurePolicy",
    "BaseRestAdapter",
    "BrokerApiError",
]
