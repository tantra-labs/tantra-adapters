"""Wave 1 hardening tests for gaps 0012, 0014, 0016, 0017, 0018."""

from __future__ import annotations

import asyncio
import threading
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import SecretStr
from tantra.adapters.rate_limit import RateLimiterRegistry
from tantra.adapters.session import TokenSession

from tantra_adapters.common.auth import (
    TOKEN_ONLY_BROKERS,
    SessionState,
    build_refresh,
    exchange_zerodha_request_token,
    login_zerodha,
    next_expiry_ts,
    to_token_session,
)
from tantra_adapters.common.base import BackpressurePolicy, BaseRestAdapter
from tantra_adapters.common.config import AdapterConfig, BrokerCredentials
from tantra_adapters.common.errors import SessionExpired
from tantra_adapters.common.instruments import BrokerInstrument, CatalogInstrumentResolver
from tantra_adapters.common.models import (
    Bar,
    Order,
    OrderRequest,
    OrderSide,
    OrderStatus,
    OrderType,
    Quote,
    Tick,
)
from tantra_adapters.common.parse import IST, InstrumentNotFound, parse_ts, today_ist
from tantra_adapters.common.transport import MockTransport, PooledHttpTransport, UrllibTransport
from tantra_adapters.dhan import DhanAdapter
from tantra_adapters.upstox import UpstoxAdapter
from tantra_adapters.zerodha import ZerodhaAdapter

# ---------------------------------------------------------------------------
# Gap 0012: Instrument resolution & tokens
# ---------------------------------------------------------------------------


@given(
    exchange=st.sampled_from(["NSE", "BSE", "NFO", "MCX"]),
    symbol=st.text(
        alphabet="ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-",
        min_size=2,
        max_size=12,
    ),
    broker=st.sampled_from(["dhan", "zerodha", "angelone", "upstox", "fyers", "kotak", "iifl"]),
)
def test_instrument_resolver_round_trip_property(exchange: str, symbol: str, broker: str) -> None:
    canonical = f"{exchange}:{symbol}"
    resolver = CatalogInstrumentResolver()
    wire = resolver.to_wire(canonical, broker)
    back = resolver.to_canonical(
        broker,
        exchange_segment=wire.exchange_segment,
        symbol=wire.symbol,
        broker_token=wire.broker_token,
    )
    assert back == canonical


def test_instrument_resolver_strict_raises_and_loads_catalog_parquet(tmp_path: Path) -> None:
    strict_resolver = CatalogInstrumentResolver(strict=True)
    with pytest.raises(InstrumentNotFound):
        strict_resolver.to_wire("NSE:UNKNOWN", "zerodha")

    cat_dir = tmp_path / "catalog" / "instruments"
    cat_dir.mkdir(parents=True)
    table = pa.table(
        {
            "exchange": ["NSE"],
            "symbol": ["RELIANCE-EQ"],
            "isin": ["INE002A01018"],
            "broker_token": ["738561"],
        }
    )
    pq.write_table(table, cat_dir / "instruments.parquet")

    loaded = CatalogInstrumentResolver.from_data_catalog(tmp_path, strict=True)
    upstox_wire = loaded.to_wire("NSE:RELIANCE-EQ", "upstox")
    assert upstox_wire.broker_token == "NSE_EQ|INE002A01018"
    assert loaded.to_canonical("upstox", broker_token="NSE_EQ|INE002A01018") == "NSE:RELIANCE-EQ"

    dhan_wire = loaded.to_wire("NSE:RELIANCE-EQ", "dhan")
    assert dhan_wire.exchange_segment == "NSE_EQ"
    assert (
        loaded.to_canonical(
            "dhan",
            exchange_segment="NSE_EQ",
            symbol="RELIANCE-EQ",
            broker_token="738561",
        )
        == "NSE:RELIANCE-EQ"
    )


def test_zerodha_historical_uses_numeric_broker_token_when_catalogued() -> None:
    resolver = CatalogInstrumentResolver(
        broker_tokens={
            ("zerodha", "NSE:RELIANCE-EQ"): BrokerInstrument(
                canonical="NSE:RELIANCE-EQ",
                exchange="NSE",
                symbol="RELIANCE-EQ",
                broker_token="738561",
                exchange_segment="NSE",
            )
        },
        strict=True,
    )
    transport = MockTransport()
    transport.add(
        "GET",
        "https://api.kite.trade/instruments/historical/738561/day",
        (200, {"data": {"candles": [["2024-01-02 09:15:00", "1", "2", "1", "2", 10]]}}),
    )
    adapter = ZerodhaAdapter(transport=transport, resolver=resolver)
    bars = adapter.get_bars("NSE:RELIANCE-EQ")
    assert len(bars) == 1 and bars[0].instrument == "NSE:RELIANCE-EQ"


# ---------------------------------------------------------------------------
# Gap 0016: Timestamps (IST naive == +05:30 UTC instant, today_ist rollover)
# ---------------------------------------------------------------------------


@given(
    year=st.integers(2020, 2028),
    month=st.integers(1, 12),
    day=st.integers(1, 28),
    hour=st.integers(0, 23),
    minute=st.integers(0, 59),
    second=st.integers(0, 59),
)
def test_parse_ts_naive_ist_matches_explicit_plus_0530(
    year: int, month: int, day: int, hour: int, minute: int, second: int
) -> None:
    naive = f"{year:04d}-{month:02d}-{day:02d} {hour:02d}:{minute:02d}:{second:02d}"
    explicit = f"{year:04d}-{month:02d}-{day:02d}T{hour:02d}:{minute:02d}:{second:02d}+05:30"
    parsed_naive = parse_ts(naive)
    parsed_explicit = parse_ts(explicit)
    assert parsed_naive is not None and parsed_explicit is not None
    assert parsed_naive == parsed_explicit
    assert parsed_naive.tzinfo is UTC


def test_today_ist_utc_evening_rollover() -> None:
    # 18:29 UTC == 23:59 IST same day; 18:45 UTC == 00:15 IST next day
    assert today_ist(lambda: datetime(2024, 1, 2, 18, 29, tzinfo=UTC)).isoformat() == "2024-01-02"
    assert today_ist(lambda: datetime(2024, 1, 2, 18, 45, tzinfo=UTC)).isoformat() == "2024-01-03"
    assert today_ist(lambda: datetime(2024, 1, 2, 19, 0, tzinfo=UTC)).isoformat() == "2024-01-03"


def test_models_reject_naive_datetimes() -> None:
    naive = datetime(2024, 1, 2, 9, 15)
    with pytest.raises(ValueError, match="timezone-aware"):
        Quote(instrument="NSE:X", last_price=Decimal("10"), timestamp=naive)
    with pytest.raises(ValueError, match="timezone-aware"):
        Bar(
            instrument="NSE:X",
            interval="1d",
            ts=naive,
            open=Decimal("1"),
            high=Decimal("2"),
            low=Decimal("1"),
            close=Decimal("2"),
        )
    with pytest.raises(ValueError, match="timezone-aware"):
        Tick(instrument="NSE:X", last_price=Decimal("10"), ts=naive)
    with pytest.raises(ValueError, match="timezone-aware"):
        Order(
            order_id="1",
            instrument="NSE:X",
            side=OrderSide.BUY,
            quantity=Decimal("1"),
            filled_quantity=Decimal("0"),
            price=None,
            status=OrderStatus.PENDING,
            ts=naive,
        )


# ---------------------------------------------------------------------------
# Gap 0014: Per-broker TTL, single-flight refresh, token-only SessionExpired
# ---------------------------------------------------------------------------


def test_per_broker_expiry_ttl_policy_with_fake_clock() -> None:
    # 2024-01-02 04:00 IST == 2024-01-01 22:30 UTC
    now = int(datetime(2024, 1, 2, 4, 0, tzinfo=IST).timestamp())
    zerodha_exp = next_expiry_ts("zerodha", now)
    upstox_exp = next_expiry_ts("upstox", now)
    angel_exp = next_expiry_ts("angelone", now)
    assert zerodha_exp is not None and upstox_exp is not None and angel_exp is not None
    # Zerodha expires at 06:00 IST (same morning) while Upstox/AngelOne roll to next 03:30 IST
    assert datetime.fromtimestamp(zerodha_exp, tz=UTC).astimezone(IST).hour == 6
    assert datetime.fromtimestamp(upstox_exp, tz=UTC).astimezone(IST).hour == 3
    assert datetime.fromtimestamp(angel_exp, tz=UTC).astimezone(IST).hour == 3
    assert zerodha_exp < upstox_exp
    for broker in TOKEN_ONLY_BROKERS:
        assert next_expiry_ts(broker, now) is None


def test_build_refresh_single_flight_locking_across_threads() -> None:
    login_calls = 0
    count_lock = threading.Lock()
    clock_now = [int(datetime(2024, 1, 2, 10, 0, tzinfo=IST).timestamp())]

    class _CountingTransport:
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
            del method, headers, params, payload, idempotent
            nonlocal login_calls
            if url.endswith("loginByPassword"):
                with count_lock:
                    login_calls += 1
                return 200, {"status": True, "data": {"jwtToken": "fresh-jwt", "feedToken": "ft"}}
            raise AssertionError(f"unexpected URL {url}")

    creds = BrokerCredentials(
        api_key="k",
        client_id="c",
        password=SecretStr("pw"),
        totp_seed=SecretStr("JBSWY3DPEHPK3PXP"),
    )
    session = SessionState(
        access_token="stale", expires_at=clock_now[0] - 5, clock=lambda: clock_now[0]
    )
    refresh = build_refresh(
        "angelone",
        _CountingTransport(),
        creds,
        session,
        clock=lambda: clock_now[0],
    )

    barrier = threading.Barrier(8)
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            barrier.wait(timeout=2)
            refresh()
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)

    assert not errors
    assert login_calls == 1
    assert session.access_token == "fresh-jwt"


@pytest.mark.parametrize("broker", TOKEN_ONLY_BROKERS)
def test_token_only_broker_refresh_raises_session_expired(broker: str) -> None:
    creds = BrokerCredentials(access_token=SecretStr("tok"))
    session = SessionState(access_token="tok", expires_at=100, clock=lambda: 200)
    refresh = build_refresh(broker, MockTransport(), creds, session, clock=lambda: 200)
    with pytest.raises(SessionExpired):
        refresh()

    if broker == "dhan":
        adapter = DhanAdapter(transport=MockTransport(), credentials=creds, session=session)
        with pytest.raises(SessionExpired):
            adapter.get_margin()


def test_zerodha_official_token_exchange_and_unofficial_gate() -> None:
    transport = MockTransport()
    transport.add(
        "POST",
        "https://api.kite.trade/session/token",
        (200, {"data": {"access_token": "kite-official-tok"}}),
    )
    creds = BrokerCredentials(
        api_key="ak",
        api_secret=SecretStr("sec"),
        client_id="cid",
        totp_seed=SecretStr("JBSWY3DPEHPK3PXP"),
    )
    state = exchange_zerodha_request_token(transport, creds, "req-123", unix_time=1_700_000_000)
    assert state.access_token == "kite-official-tok"

    with pytest.raises(PermissionError, match="unofficial"):
        login_zerodha(transport, creds, allow_unofficial_web_login=False)

    token_session = to_token_session("zerodha", transport, creds, state)
    assert isinstance(token_session, TokenSession)


# ---------------------------------------------------------------------------
# Gap 0018: Proactive shared rate limiting & proxy/source_address plumbing
# ---------------------------------------------------------------------------


def test_proactive_rate_limiter_blocks_11th_order_and_shares_key_quota() -> None:
    now_ns = [1_000_000_000_000]
    sleeps: list[float] = []

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now_ns[0] += int(seconds * 1_000_000_000) + 1

    registry = RateLimiterRegistry(clock=lambda: now_ns[0])
    transport = MockTransport()
    transport.add(
        "POST", "https://api.kite.trade/orders/regular", (200, {"data": {"order_id": "O"}})
    )
    transport.add(
        "GET", "https://api.kite.trade/quote", (200, {"data": {"NSE:X": {"last_price": "10"}}})
    )

    creds = BrokerCredentials(api_key="shared-key", access_token=SecretStr("tok"))
    adapter_a = ZerodhaAdapter(
        transport=transport,
        credentials=creds,
        allow_live=True,
        rate_limiter_registry=registry,
        sleep=fake_sleep,
        clock_ns=lambda: now_ns[0],
    )
    adapter_b = ZerodhaAdapter(
        transport=transport,
        credentials=creds,
        allow_live=True,
        rate_limiter_registry=registry,
        sleep=fake_sleep,
        clock_ns=lambda: now_ns[0],
    )

    req = OrderRequest(
        instrument="NSE:X",
        side=OrderSide.BUY,
        quantity=Decimal("1"),
        order_type=OrderType.MARKET,
        client_order_id="cid-rate-limit-001",
    )
    # Burst 10 orders split across two adapters sharing (zerodha, shared-key) -> zero sleeps
    for i in range(10):
        (adapter_a if i % 2 == 0 else adapter_b).place_order(req)
    assert sleeps == []

    # Data bucket is separate from order bucket so a quote succeeds without waiting
    adapter_a.get_quote("NSE:X")
    assert sleeps == []

    # 11th order within the same second hits empty bucket and waits via injected sleep
    adapter_b.place_order(req)
    assert len(sleeps) == 1 and sleeps[0] > 0


def test_proxy_and_source_address_plumbing() -> None:
    urllib_t = UrllibTransport(proxy_url="http://127.0.0.1:8888", source_address="10.0.0.2")
    assert urllib_t.proxy_url == "http://127.0.0.1:8888"
    assert urllib_t.source_address == ("10.0.0.2", 0)

    pooled_t = PooledHttpTransport(
        proxy_url="http://127.0.0.1:8888", source_address=("10.0.0.2", 0)
    )
    assert pooled_t.proxy_url == "http://127.0.0.1:8888"
    assert pooled_t.source_address == ("10.0.0.2", 0)

    cfg = AdapterConfig(
        broker="zerodha",
        proxy_url="http://127.0.0.1:8888",
        source_address="10.0.0.2",
    )
    adapter = BaseRestAdapter(
        proxy_url=cfg.proxy_url,
        source_address=cfg.source_address,
    )
    inner = adapter.transport.inner  # type: ignore[attr-defined]
    assert isinstance(inner, PooledHttpTransport)
    assert inner.proxy_url == "http://127.0.0.1:8888"
    assert inner.source_address == ("10.0.0.2", 0)


# ---------------------------------------------------------------------------
# Gap 0017: Streaming capabilities, reconnect/resubscribe, bounded backpressure, heartbeat
# ---------------------------------------------------------------------------


def test_streaming_capability_is_false_by_default() -> None:
    adapter = ZerodhaAdapter(transport=MockTransport())
    assert adapter.supports_streaming is False
    assert adapter.capabilities()["streaming"] is False


def test_streaming_reconnect_resubscribe_and_heartbeat_and_tick_ts() -> None:
    class _ReconnectWS:
        def __init__(self) -> None:
            self.actions: list[tuple[str, object]] = []
            self.pings = 0
            self._step = 0

        async def connect(self, url: str, headers: dict[str, str] | None = None) -> None:
            del headers
            self.actions.append(("connect", url))

        async def subscribe(self, channels: list[str]) -> None:
            self.actions.append(("subscribe", list(channels)))

        async def unsubscribe(self, channels: list[str]) -> None:
            self.actions.append(("unsubscribe", list(channels)))

        async def ping(self) -> None:
            self.pings += 1
            self.actions.append(("ping", self.pings))

        async def receive(self) -> str:
            self._step += 1
            if self._step == 1:
                raise ConnectionError("drop #1")
            if self._step == 2:
                await asyncio.sleep(0.05)  # triggers ws_heartbeat_interval TimeoutError
                return "{}"
            if self._step == 3:
                return (
                    '{"NSE:RELIANCE-EQ": '
                    '{"last_price": "2456.70", "timestamp": "2024-01-02 09:15:00"}}'
                )
            raise ConnectionError("final close")

        async def disconnect(self) -> None:
            self.actions.append(("disconnect", None))

        def on_message(self, callback: object) -> None:
            del callback

    ws = _ReconnectWS()
    adapter = UpstoxAdapter(
        transport=MockTransport(),
        ws_transport=ws,
        ws_max_reconnects=1,
        ws_reconnect_delay=0.001,
        ws_heartbeat_interval=0.01,
    )
    base = BaseRestAdapter(
        transport=MockTransport(),
        ws_transport=ws,
        ws_max_reconnects=1,
        ws_reconnect_delay=0.001,
        ws_heartbeat_interval=0.01,
    )
    base.ws_url = "wss://example.invalid/ws"
    seen: list[Tick] = []
    asyncio.run(base.subscribe_ticks(["NSE:RELIANCE-EQ"], seen.append))

    subscribe_calls = [a for a in ws.actions if a[0] == "subscribe"]
    assert len(subscribe_calls) == 2
    assert ws.pings >= 1
    assert len(seen) == 1
    assert seen[0].ts == datetime(2024, 1, 2, 3, 45, tzinfo=UTC)
    assert adapter.supports_streaming is False


@pytest.mark.parametrize(
    ("policy", "expected_prices"),
    [
        (BackpressurePolicy.DROP_OLDEST, [Decimal("3")]),
        (BackpressurePolicy.DROP_NEWEST, [Decimal("1")]),
        (BackpressurePolicy.BLOCK, [Decimal("1"), Decimal("2"), Decimal("3")]),
    ],
)
def test_streaming_bounded_queue_backpressure(
    policy: BackpressurePolicy, expected_prices: list[Decimal]
) -> None:
    class _BurstWS:
        def __init__(self) -> None:
            self._idx = 0
            self._frames = [
                '{"NSE:X": {"last_price": "1"}}',
                '{"NSE:X": {"last_price": "2"}}',
                '{"NSE:X": {"last_price": "3"}}',
            ]

        async def connect(self, url: str, headers: dict[str, str] | None = None) -> None:
            del url, headers

        async def subscribe(self, channels: list[str]) -> None:
            del channels

        async def unsubscribe(self, channels: list[str]) -> None:
            del channels

        async def receive(self) -> str:
            if self._idx >= len(self._frames):
                raise ConnectionError("done")
            frame = self._frames[self._idx]
            self._idx += 1
            return frame

        async def disconnect(self) -> None:
            return None

        def on_message(self, callback: object) -> None:
            del callback

    seen: list[Tick] = []
    base = BaseRestAdapter(
        transport=MockTransport(),
        ws_transport=_BurstWS(),
        ws_queue_maxsize=1,
        ws_backpressure=policy,
    )
    base.ws_url = "wss://example.invalid/ws"
    asyncio.run(base.subscribe_ticks(["NSE:X"], seen.append))
    assert [t.last_price for t in seen] == expected_prices
