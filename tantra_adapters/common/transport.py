"""HTTP transports: production (urllib + pooled keep-alive), retry, and deterministic mock.

Phase B (plan 0004) adds :class:`PooledHttpTransport`, a keep-alive
``http.client`` transport that reuses one connection per host, with optional
``proxy_url`` and ``source_address`` binding for SEBI static-egress IP compliance.
Non-idempotent requests (``idempotent=False``, e.g. ``POST`` order placement) are
never automatically retried on connection drops, timeouts, or ``429``.
"""

from __future__ import annotations

import contextlib
import http.client
import json
import random
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from decimal import Decimal
from email.message import Message
from typing import Any

from tantra_adapters.common.errors import BrokerApiError
from tantra_adapters.common.protocols import HttpTransport

#: Lower-cased response headers as a plain dict.
ResponseHeaders = dict[str, str]
#: A canned mock response: ``(status, body)``.
Response = tuple[int, Any]
#: Per-URL canned responses (``headers`` map carries response headers).
Responses = dict[str, Response | list[Response]]


def _decode_json(raw: bytes) -> Any:
    """Decode a broker response body with ``parse_float=decimal.Decimal``."""
    text = raw.decode("utf-8", errors="replace")
    if not text.strip():
        return text
    try:
        return json.loads(text, parse_float=Decimal)
    except ValueError:
        return text


def _headers_map(headers: Message | None) -> ResponseHeaders:
    """Normalise stdlib response headers into a lower-cased plain dict."""
    if headers is None:
        return {}
    return {str(key).lower(): str(value) for key, value in headers.items()}


def _normalize_source_address(
    source_address: tuple[str, int] | str | None,
) -> tuple[str, int] | None:
    if source_address is None:
        return None
    if isinstance(source_address, tuple):
        return source_address
    return (source_address, 0)


class _KeepAliveHTTPConnection(http.client.HTTPConnection):
    """``http.client`` connection with TCP_NODELAY for low-latency keep-alive."""

    def connect(self) -> None:
        super().connect()
        if self.sock is not None:
            self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)


class _KeepAliveHTTPSConnection(http.client.HTTPSConnection):
    """TLS variant of :class:`_KeepAliveHTTPConnection`."""

    def connect(self) -> None:
        super().connect()
        if self.sock is not None:
            self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)


class UrllibTransport:
    """Standard-library HTTP transport (no external dependencies)."""

    def __init__(
        self,
        timeout: float = 15.0,
        *,
        proxy_url: str | None = None,
        source_address: tuple[str, int] | str | None = None,
    ) -> None:
        self.timeout = timeout
        self.proxy_url = proxy_url
        self.source_address = _normalize_source_address(source_address)
        #: Lower-cased headers of the most recent response.
        self.last_headers: ResponseHeaders = {}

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
        del idempotent
        if params:
            url = f"{url}?{urllib.parse.urlencode(params)}"
        body: bytes | None = None
        if payload is not None:
            body = json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
        handlers: list[urllib.request.BaseHandler] = []
        if self.proxy_url:
            handlers.append(
                urllib.request.ProxyHandler({"http": self.proxy_url, "https": self.proxy_url})
            )
        opener = urllib.request.build_opener(*handlers)
        try:
            with opener.open(request, timeout=self.timeout) as response:
                raw = response.read()
                self.last_headers = _headers_map(response.headers)
                return response.status, _decode_json(raw)
        except urllib.error.HTTPError as exc:
            self.last_headers = _headers_map(exc.headers)
            return exc.code, _decode_json(exc.read())


class PooledHttpTransport:
    """Keep-alive ``http.client`` transport reusing one connection per host.

    Supports ``proxy_url`` (HTTP/HTTPS CONNECT tunnel) and ``source_address``
    for static-egress IP compliance (SEBI retail algo framework).
    """

    def __init__(
        self,
        timeout: float = 15.0,
        max_connections: int = 8,
        *,
        proxy_url: str | None = None,
        source_address: tuple[str, int] | str | None = None,
    ) -> None:
        self.timeout = timeout
        self.max_connections = max_connections
        self.proxy_url = proxy_url
        self.source_address = _normalize_source_address(source_address)
        self._connections: dict[tuple[str, str, int], http.client.HTTPConnection] = {}
        self.last_headers: ResponseHeaders = {}

    def close(self) -> None:
        """Close every pooled connection (keep-alive teardown)."""
        for connection in self._connections.values():
            with contextlib.suppress(OSError):
                connection.close()
        self._connections.clear()

    def _new_connection(self, scheme: str, host: str, port: int) -> http.client.HTTPConnection:
        if self.proxy_url:
            proxy = urllib.parse.urlsplit(self.proxy_url)
            proxy_host = proxy.hostname or ""
            proxy_port = proxy.port or (443 if proxy.scheme == "https" else 80)
            if scheme == "https":
                conn: http.client.HTTPConnection = _KeepAliveHTTPSConnection(
                    proxy_host,
                    port=proxy_port,
                    timeout=self.timeout,
                    source_address=self.source_address,
                )
            else:
                conn = _KeepAliveHTTPConnection(
                    proxy_host,
                    port=proxy_port,
                    timeout=self.timeout,
                    source_address=self.source_address,
                )
            conn.set_tunnel(host, port)
            return conn
        if scheme == "https":
            return _KeepAliveHTTPSConnection(
                host,
                port=port,
                timeout=self.timeout,
                source_address=self.source_address,
            )
        return _KeepAliveHTTPConnection(
            host,
            port=port,
            timeout=self.timeout,
            source_address=self.source_address,
        )

    def _get_connection(self, scheme: str, host: str, port: int) -> http.client.HTTPConnection:
        key = (scheme, host, port)
        connection = self._connections.get(key)
        if connection is not None:
            return connection
        if len(self._connections) >= self.max_connections:
            _, evicted = self._connections.popitem()
            evicted.close()
        connection = self._new_connection(scheme, host, port)
        self._connections[key] = connection
        return connection

    def _drop_connection(self, scheme: str, host: str, port: int) -> None:
        connection = self._connections.pop((scheme, host, port), None)
        if connection is not None:
            with contextlib.suppress(OSError):
                connection.close()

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
        if params:
            url = f"{url}?{urllib.parse.urlencode(params)}"
        split = urllib.parse.urlsplit(url)
        scheme = split.scheme or "https"
        host = split.hostname or ""
        port = split.port or (443 if scheme == "https" else 80)
        path = split.path or "/"
        if split.query:
            path = f"{path}?{split.query}"
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        last_error: BaseException | None = None
        max_attempts = 2 if idempotent else 1
        for _ in range(max_attempts):
            connection = self._get_connection(scheme, host, port)
            try:
                connection.request(method, path, body=body, headers=headers or {})
                response = connection.getresponse()
                raw = response.read()
                self.last_headers = _headers_map(response.headers)
                return response.status, _decode_json(raw)
            except (http.client.HTTPException, OSError) as exc:
                self._drop_connection(scheme, host, port)
                last_error = exc
        assert last_error is not None
        raise last_error


class RetryTransport:
    """Bounded ``429`` backoff/retry wrapper around any :class:`HttpTransport`."""

    def __init__(
        self,
        inner: HttpTransport,
        max_attempts: int = 3,
        base_delay: float = 0.25,
        max_delay: float = 8.0,
        jitter: float = 0.2,
        sleep: Callable[[float], None] = time.sleep,
        random_source: random.Random | None = None,
    ) -> None:
        self.inner = inner
        self.max_attempts = max_attempts
        self.base_delay = base_delay
        self.max_delay = max_delay
        self.jitter = jitter
        self._sleep = sleep
        self._random = random_source or random.Random()
        self.last_request_attempts = 1

    def close(self) -> None:
        close = getattr(self.inner, "close", None)
        if callable(close):
            close()

    def _retry_after(self) -> float | None:
        headers: object = getattr(self.inner, "last_headers", None)
        if not isinstance(headers, dict):
            return None
        raw = headers.get("retry-after")
        if raw is None:
            return None
        try:
            return float(raw)
        except (TypeError, ValueError):
            return None

    def _delay(self, attempt: int) -> float:
        retry_after = self._retry_after()
        if retry_after is not None:
            return min(retry_after, self.max_delay)
        exponential = min(self.base_delay * (2.0**attempt), self.max_delay)
        return exponential + self._random.random() * self.jitter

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
        effective_attempts = self.max_attempts if idempotent else 1
        attempts = 0
        last_body: Any = None
        while attempts < effective_attempts:
            attempts += 1
            status, body = self.inner.request(
                method, url, headers=headers, params=params, payload=payload, idempotent=idempotent
            )
            if status != 429:
                self.last_request_attempts = attempts
                return status, body
            last_body = body
            if attempts >= effective_attempts:
                break
            self._sleep(self._delay(attempts - 1))
        self.last_request_attempts = attempts
        raise BrokerApiError(429, last_body)


class MockTransport:
    """Deterministic transport serving canned responses from a URL map."""

    def __init__(
        self,
        responses: Responses | None = None,
        headers: dict[str, ResponseHeaders] | None = None,
    ) -> None:
        self.responses: dict[str, Response | list[Response]] = dict(responses or {})
        self.headers: dict[str, ResponseHeaders] = {
            key: {str(name).lower(): str(value) for name, value in response_headers.items()}
            for key, response_headers in (headers or {}).items()
        }
        self.history: list[tuple[str, str, dict[str, Any] | None, dict[str, str]]] = []
        self.idempotent_history: list[bool] = []
        self.last_headers: ResponseHeaders = {}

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
        del params
        key = f"{method.upper()} {url}"
        self.history.append((key, url, payload, dict(headers or {})))
        self.idempotent_history.append(idempotent)
        if key not in self.responses:
            raise MockTransportError(key, url, sorted(self.responses))
        entry = self.responses[key]
        if isinstance(entry, list):
            if not entry:
                raise MockTransportError(key, url, sorted(self.responses))
            status, body = entry.pop(0)
        else:
            status, body = entry
        self.last_headers = self.headers.get(key, {})
        return status, body

    def add(
        self,
        method: str,
        url: str,
        response: Response | list[Response],
        headers: ResponseHeaders | None = None,
    ) -> None:
        key = f"{method.upper()} {url}"
        self.responses[key] = response
        if headers is not None:
            self.headers[key] = {str(name).lower(): str(value) for name, value in headers.items()}


class MockTransportError(KeyError):
    """Raised when a mock has no canned response for a requested URL."""

    def __init__(self, key: str, url: str, recorded: list[str]) -> None:
        self.key = key
        self.url = url
        self.recorded = recorded
        super().__init__(f"no canned response for {key!r}; recorded {recorded}")


class MockWebSocketTransport:
    """Deterministic in-memory WebSocket for offline tick-stream contract tests."""

    def __init__(self, frames: list[str] | None = None) -> None:
        self.frames: list[str] = list(frames or [])
        self.history: list[tuple[str, object]] = []
        self._cursor = 0
        self._open = False

    async def connect(self, url: str, headers: dict[str, str] | None = None) -> None:
        del headers
        self.history.append(("connect", url))
        self._open = True

    async def subscribe(self, channels: list[str]) -> None:
        self.history.append(("subscribe", list(channels)))
        self._open = True

    async def unsubscribe(self, channels: list[str]) -> None:
        self.history.append(("unsubscribe", list(channels)))
        self._open = True

    async def receive(self) -> str:
        if not self._open or self._cursor >= len(self.frames):
            raise ConnectionError("mock websocket closed")
        frame = self.frames[self._cursor]
        self._cursor += 1
        return frame

    async def disconnect(self) -> None:
        self.history.append(("disconnect", None))
        self._open = False

    def on_message(self, callback: object) -> None:
        del callback
