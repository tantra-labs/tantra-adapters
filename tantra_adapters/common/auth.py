"""Headless authentication: RFC 6238 TOTP and per-broker login flows (gap 0014).

Brokers require either a manually provisioned access token (Dhan, Kotak, IIFL,
Fyers) or a TOTP-authenticated OAuth/2FA handshake (Zerodha Kite, Upstox, Angel
One SmartAPI). This module provides:

- :func:`totp_code` — stdlib-only RFC 6238 TOTP generation (SHA-1, 30 s step,
  6 digits).
- Per-broker ``session_ttl`` policy table (Zerodha 06:00 IST, Upstox/AngelOne
  03:30 IST; token-only brokers carry ``expires_at=None`` and raise
  :class:`SessionExpired` on invalidation).
- Single-flight locked refresh via :func:`build_refresh` and wheel
  :func:`to_token_session` integration.
- Injected ``clock`` (callable returning epoch seconds) for deterministic tests.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import threading
import time
import warnings
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from pydantic import SecretStr
from tantra.adapters.session import SECOND_NS, Token, TokenSession

from tantra_adapters.common.config import BrokerCredentials
from tantra_adapters.common.errors import BrokerApiError, SessionExpired
from tantra_adapters.common.logging import _REDACTED
from tantra_adapters.common.protocols import HttpTransport

_IST = ZoneInfo("Asia/Kolkata")

#: Broker logins that require no interactive 2FA: a provisioned token suffices.
TOKEN_ONLY_BROKERS = ("dhan", "kotak", "iifl", "fyers")

#: Per-broker daily session roll-off time in IST ``(hour, minute)``.
SESSION_EXPIRY_IST: dict[str, tuple[int, int]] = {
    "zerodha": (6, 0),
    "upstox": (3, 30),
    "angelone": (3, 30),
}

ClockSeconds = Callable[[], int]


def _default_clock() -> int:
    return int(time.time())


def totp_code(
    secret: str,
    unix_time: int | None = None,
    digits: int = 6,
    step_secs: int = 30,
    *,
    clock: ClockSeconds | None = None,
) -> str:
    """Generate an RFC 6238 TOTP code from a Base32 secret."""
    now = (
        unix_time if unix_time is not None else (clock() if clock is not None else _default_clock())
    )
    key = _base32_decode(secret)
    counter = (now // step_secs).to_bytes(8, "big")
    mac = hmac.new(key, counter, hashlib.sha1).digest()
    offset = mac[-1] & 0x0F
    binary = int.from_bytes(mac[offset : offset + 4], "big") & 0x7FFFFFFF
    return str(binary % (10**digits)).zfill(digits)


def _base32_decode(secret: str) -> bytes:
    """Decode an RFC 4648 Base32 secret (uppercase/lowercase, no padding)."""
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"
    cleaned = "".join(secret.upper().split())
    bits = ""
    for char in cleaned:
        index = alphabet.find(char)
        if index == -1:
            raise ValueError("invalid Base32 character in TOTP secret")
        bits += f"{index:05b}"
    padding = (-len(bits)) % 8
    bits += "0" * padding
    return bytes(int(bits[i : i + 8], 2) for i in range(0, len(bits), 8))


@dataclass
class SessionState:
    """Tracks an access token's expiry so adapters refresh before a 401."""

    access_token: str = field(default="", repr=False)
    feed_token: str | None = field(default=None, repr=False)
    expires_at: int | None = 0
    clock: ClockSeconds = field(default=_default_clock, repr=False, compare=False)

    def __repr__(self) -> str:
        feed = repr(_REDACTED) if self.feed_token else "None"
        return (
            f"SessionState(access_token={_REDACTED!r}, feed_token={feed}, "
            f"expires_at={self.expires_at})"
        )

    def is_expired(self, unix_time: int | None = None) -> bool:
        if self.expires_at is None:
            return False
        now = unix_time if unix_time is not None else self.clock()
        return self.expires_at <= now

    def remaining(self, unix_time: int | None = None) -> int:
        if self.expires_at is None:
            return 0
        now = unix_time if unix_time is not None else self.clock()
        return max(self.expires_at - now, 0)


def next_expiry_ts(
    broker: str,
    unix_time: int | None = None,
    *,
    clock: ClockSeconds | None = None,
) -> int | None:
    """Compute the next broker-specific daily roll-off unix timestamp in seconds.

    Token-only brokers return ``None`` (user-provisioned tokens carry no fake 03:30 TTL).
    """
    key = broker.lower()
    if key in TOKEN_ONLY_BROKERS:
        return None
    hour, minute = SESSION_EXPIRY_IST.get(key, (3, 30))
    now_s = (
        unix_time if unix_time is not None else (clock() if clock is not None else _default_clock())
    )
    now_ist = datetime.fromtimestamp(now_s, tz=UTC).astimezone(_IST)
    candidate = now_ist.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate <= now_ist:
        candidate += timedelta(days=1)
    return int(candidate.astimezone(UTC).timestamp())


def exchange_zerodha_request_token(
    transport: HttpTransport,
    credentials: BrokerCredentials,
    request_token: str,
    *,
    unix_time: int | None = None,
    clock: ClockSeconds | None = None,
) -> SessionState:
    """Official Kite Connect OAuth checksum exchange (``request_token`` -> ``access_token``)."""
    checksum = hashlib.sha256(
        f"{credentials.api_key}{request_token}{credentials.api_secret.get_secret_value()}".encode()
    ).hexdigest()
    status, body = transport.request(
        "POST",
        "https://api.kite.trade/session/token",
        payload={
            "api_key": credentials.api_key,
            "request_token": request_token,
            "checksum": checksum,
        },
    )
    if status >= 400:
        raise BrokerApiError(status, body)
    data = body.get("data", body) if isinstance(body, dict) else {}
    access_token = _require(data, "access_token")
    eff_clock = clock or _default_clock
    return SessionState(
        access_token=access_token,
        expires_at=next_expiry_ts("zerodha", unix_time, clock=eff_clock),
        clock=eff_clock,
    )


def login_zerodha(
    transport: HttpTransport,
    credentials: BrokerCredentials,
    unix_time: int | None = None,
    *,
    clock: ClockSeconds | None = None,
    allow_unofficial_web_login: bool = True,
) -> SessionState:
    """Kite Connect login flow.

    Prefer :func:`exchange_zerodha_request_token` with an interactive OAuth
    ``request_token``. Using the undocumented ``kite.zerodha.com/api/{login,totp}``
    endpoints is deprecated and can be disabled via ``allow_unofficial_web_login=False``.
    """
    if not allow_unofficial_web_login:
        raise PermissionError(
            "unofficial kite.zerodha.com web login is disabled; use exchange_zerodha_request_token"
        )
    warnings.warn(
        "login_zerodha uses undocumented kite.zerodha.com endpoints; "
        "use exchange_zerodha_request_token for production",
        DeprecationWarning,
        stacklevel=2,
    )
    base = "https://kite.zerodha.com/api"
    eff_clock = clock or _default_clock
    code = totp_code(credentials.totp_seed.get_secret_value(), unix_time, clock=eff_clock)

    status, body = transport.request(
        "POST",
        f"{base}/login",
        payload={"user_id": credentials.client_id},
    )
    if status >= 400:
        raise BrokerApiError(status, body)
    request_id = _require(body, "request_id")

    status, body = transport.request(
        "POST",
        f"{base}/totp",
        payload={"user_id": credentials.client_id, "request_id": request_id, "totp": code},
    )
    if status >= 400:
        raise BrokerApiError(status, body)
    request_token = _require(body, "request_token")
    return exchange_zerodha_request_token(
        transport, credentials, request_token, unix_time=unix_time, clock=eff_clock
    )


def login_angelone(
    transport: HttpTransport,
    credentials: BrokerCredentials,
    unix_time: int | None = None,
    *,
    clock: ClockSeconds | None = None,
) -> SessionState:
    """SmartAPI 2.0 ``loginByPassword`` flow (SHA-256 password + TOTP)."""
    base = "https://apiconnect.angelone.in"
    eff_clock = clock or _default_clock
    password_b64 = base64.b64encode(
        hashlib.sha256(credentials.password.get_secret_value().encode()).digest()
    ).decode()
    code = totp_code(credentials.totp_seed.get_secret_value(), unix_time, clock=eff_clock)

    headers = {
        "X-PrivateKey": credentials.api_key,
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    status, body = transport.request(
        "POST",
        f"{base}/rest/auth/angelbroking/user/v1/loginByPassword",
        headers=headers,
        payload={
            "clientcode": credentials.client_id,
            "password": password_b64,
            "totp": code,
        },
    )
    if status >= 400:
        raise BrokerApiError(status, body)
    if isinstance(body, dict) and body.get("status") is not True:
        raise BrokerApiError(401, body)
    data = body.get("data", {}) if isinstance(body, dict) else {}
    access_token = _require(data, "jwtToken")
    return SessionState(
        access_token=access_token,
        feed_token=data.get("feedToken"),
        expires_at=next_expiry_ts("angelone", unix_time, clock=eff_clock),
        clock=eff_clock,
    )


def login_upstox(
    transport: HttpTransport,
    credentials: BrokerCredentials,
    unix_time: int | None = None,
    *,
    clock: ClockSeconds | None = None,
) -> SessionState:
    """Upstox v2 TOTP headless flow: authenticate/v3/totp -> authorized_code."""
    base = "https://api.upstox.com"
    eff_clock = clock or _default_clock
    code = totp_code(credentials.totp_seed.get_secret_value(), unix_time, clock=eff_clock)
    status, body = transport.request(
        "POST",
        f"{base}/service/login/authenticate/v3/totp",
        payload={"client_id": credentials.api_key, "totp": code},
    )
    if status >= 400:
        raise BrokerApiError(status, body)
    redirect = None
    if isinstance(body, dict):
        redirect = body.get("redirect_uri") or body.get("redirectUrl") or body.get("url")
    location = redirect or _body_text(body)
    auth_code = _extract_code(location)
    if auth_code is None:
        raise ValueError(f"no authorization code in TOTP reply: {location!r}")

    status, body = transport.request(
        "POST",
        f"{base}/v2/login/authorized_code",
        payload={
            "code": auth_code,
            "client_id": credentials.api_key,
            "client_secret": credentials.api_secret.get_secret_value(),
            "grant_type": "authorization_code",
        },
    )
    if status >= 400:
        raise BrokerApiError(status, body)
    data = body.get("data", body) if isinstance(body, dict) else {}
    access_token = _require(data, "access_token")
    return SessionState(
        access_token=access_token,
        expires_at=next_expiry_ts("upstox", unix_time, clock=eff_clock),
        clock=eff_clock,
    )


def login(
    broker: str,
    transport: HttpTransport,
    credentials: BrokerCredentials,
    *,
    clock: ClockSeconds | None = None,
    allow_unofficial_web_login: bool = True,
) -> SessionState:
    """Dispatch to the broker's login flow.

    Token-only brokers (Dhan, Kotak, IIFL, Fyers) carry ``expires_at=None``;
    without a provisioned token they fail closed with :class:`ValueError`.
    """
    eff_clock = clock or _default_clock
    if broker == "zerodha":
        return login_zerodha(
            transport,
            credentials,
            clock=eff_clock,
            allow_unofficial_web_login=allow_unofficial_web_login,
        )
    if broker == "angelone":
        return login_angelone(transport, credentials, clock=eff_clock)
    if broker == "upstox":
        return login_upstox(transport, credentials, clock=eff_clock)
    if broker in TOKEN_ONLY_BROKERS:
        if not credentials.access_token.get_secret_value():
            raise ValueError(
                f"broker '{broker}' requires a provisioned access_token (no interactive login)"
            )
        return SessionState(
            access_token=credentials.access_token.get_secret_value(),
            expires_at=None,
            clock=eff_clock,
        )
    raise ValueError(f"unknown broker for headless login: {broker!r}")


def build_refresh(
    broker: str,
    transport: HttpTransport,
    credentials: BrokerCredentials,
    session: SessionState,
    *,
    clock: ClockSeconds | None = None,
    allow_unofficial_web_login: bool = True,
) -> Callable[[], None]:
    """Build a single-flight thread-safe ``token_refresh`` callback.

    Token-only brokers (Dhan/Kotak/IIFL/Fyers) cannot refresh programmatically,
    so refreshing a stale token-only session raises :class:`SessionExpired`.
    """
    eff_clock = clock or session.clock
    lock = threading.Lock()

    def _refresh() -> None:
        with lock:
            # Double-checked locking: if another thread just renewed the session, skip re-login.
            if session.expires_at is not None and not session.is_expired(eff_clock()):
                return
            if broker in TOKEN_ONLY_BROKERS:
                raise SessionExpired(
                    broker, "token-only broker cannot auto-refresh; supply a new access_token"
                )
            state = login(
                broker,
                transport,
                credentials,
                clock=eff_clock,
                allow_unofficial_web_login=allow_unofficial_web_login,
            )
            credentials.access_token = SecretStr(state.access_token)
            session.access_token = state.access_token
            session.feed_token = state.feed_token
            session.expires_at = state.expires_at

    return _refresh


def to_token_session(
    broker: str,
    transport: HttpTransport,
    credentials: BrokerCredentials,
    initial_state: SessionState,
    *,
    clock: ClockSeconds | None = None,
    allow_unofficial_web_login: bool = True,
) -> TokenSession:
    """Wrap broker authentication inside the wheel's :class:`TokenSession`."""
    eff_clock = clock or initial_state.clock
    exp_ns = None if initial_state.expires_at is None else initial_state.expires_at * SECOND_NS

    async def _refresh_async() -> Token:
        if broker in TOKEN_ONLY_BROKERS:
            raise SessionExpired(
                broker, "token-only broker cannot auto-refresh; supply a new access_token"
            )
        state = login(
            broker,
            transport,
            credentials,
            clock=eff_clock,
            allow_unofficial_web_login=allow_unofficial_web_login,
        )
        credentials.access_token = SecretStr(state.access_token)
        next_exp = None if state.expires_at is None else state.expires_at * SECOND_NS
        return Token(value=state.access_token, expires_at=next_exp)

    return TokenSession(
        Token(value=initial_state.access_token, expires_at=exp_ns),
        refresh_fn=_refresh_async,
        clock=lambda: eff_clock() * SECOND_NS,
    )


def _require(body: object, field: str) -> str:
    data = body.get("data", body) if isinstance(body, dict) else body
    if not isinstance(data, dict) or not data.get(field):
        keys = sorted(str(k) for k in data) if isinstance(data, dict) else []
        raise ValueError(f"missing {field!r} in login response (keys: {keys})")
    return str(data[field])


def _body_text(body: object) -> str:
    if isinstance(body, str):
        return body
    import json

    return json.dumps(body, default=str)


def _extract_code(text: str) -> str | None:
    """Extract an OAuth ``code`` from a redirect URL or query string."""
    query = text.split("?", maxsplit=1)[-1]
    for pair in query.split("&"):
        if pair.startswith("code=") and pair[5:]:
            return pair[5:]
    return None


def _day_expiry(unix_time: int | None = None) -> int:
    """Legacy 03:30 IST expiry helper (delegates to ``next_expiry_ts('upstox')``)."""
    exp = next_expiry_ts("upstox", unix_time)
    assert exp is not None
    return exp
