"""Strict parsing helpers for broker wire payloads.

Zero-floats invariant: ``float`` inputs are rejected outright so a raw broker
payload can never smuggle binary floating point into a financial field.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

_IST = timezone(timedelta(hours=5, minutes=30), name="IST")


class MissingBrokerField(ValueError):
    """A required field was absent from a broker response (never defaulted)."""

    def __init__(self, field: str, context: str) -> None:
        self.field = field
        self.context = context
        super().__init__(f"{context}: broker response is missing {field!r}")


class InstrumentNotFound(LookupError):
    """The broker response carried no data for the requested instrument."""

    def __init__(self, instrument: str) -> None:
        self.instrument = instrument
        super().__init__(f"broker response has no data for instrument {instrument!r}")


def _present(value: object) -> bool:
    return value is not None and value != ""


def require(mapping: Mapping[str, Any], *keys: str, context: str) -> Any:
    """First of ``keys`` present with a non-None, non-empty value, else raise."""
    for key in keys:
        value = mapping.get(key)
        if _present(value):
            return value
    raise MissingBrokerField("/".join(keys), context)


def require_decimal(mapping: Mapping[str, Any], *keys: str, context: str) -> Decimal:
    """Like :func:`require` but coerced to an exact ``Decimal``."""
    return as_decimal(require(mapping, *keys, context=context))


def optional_decimal(mapping: Mapping[str, Any], *keys: str) -> Decimal | None:
    """``Decimal`` of the first present key, or ``None`` (a real 0 stays 0)."""
    for key in keys:
        value = mapping.get(key)
        if value is not None and value != "":
            return as_decimal(value)
    return None


def optional_int_value(value: object) -> int | None:
    """Integer for a scalar, or ``None`` when absent/empty; floats and fractions rejected."""
    if value is None or value == "":
        return None
    if isinstance(value, float):
        raise TypeError("float is forbidden in financial fields")
    if isinstance(value, Decimal):
        if value != value.to_integral_value():
            raise ValueError(f"expected an integer, got {value}")
        return int(value)
    return int(value)  # type: ignore[call-overload,no-any-return]


def optional_int(mapping: Mapping[str, Any], *keys: str) -> int | None:
    """Integer of the first present key, or ``None``; floats are rejected."""
    for key in keys:
        value = mapping.get(key)
        if value is not None and value != "":
            return optional_int_value(value)
    return None


def require_list(mapping: Mapping[str, Any], *keys: str, context: str) -> list[Any]:
    """A required list container; a present empty list is a real empty book."""
    value = require(mapping, *keys, context=context)
    if not isinstance(value, list):
        raise ValueError(f"{context}: expected a list under {'/'.join(keys)!r}")
    return value


def require_mapping(mapping: Mapping[str, Any], *keys: str, context: str) -> Mapping[str, Any]:
    """A required object container."""
    value = require(mapping, *keys, context=context)
    if not isinstance(value, Mapping):
        raise ValueError(f"{context}: expected an object under {'/'.join(keys)!r}")
    return value


def json_frame(frame: str) -> dict[str, Any]:
    """Parse a WebSocket text frame as a JSON object.

    Broker tick sockets always emit JSON objects; a non-object frame is a wire
    violation and raises ``ValueError`` so the streaming loop surfaces it as a
    test failure rather than silently dropping the frame.
    """
    try:
        payload = json.loads(frame, parse_float=Decimal)
    except (ValueError, TypeError) as exc:
        raise ValueError(f"invalid tick frame: {frame!r}") from exc
    if not isinstance(payload, dict):
        raise ValueError(f"tick frame is not a JSON object: {frame!r}")
    return payload


def instrument_for_symbol(symbol: str | None, instruments: list[str]) -> str | None:
    """Match a broker-native symbol back to a requested canonical instrument.

    Broker tick sockets report the *native* security id (e.g. ``RELIANCE-EQ``
    for ``NSE:RELIANCE-EQ``), so the streaming loop maps it back to the
    canonical ``<EXCHANGE>:<SYMBOL>`` string the caller subscribed.
    """
    if not symbol:
        return None
    for instrument in instruments:
        if instrument.split(":", maxsplit=1)[-1] == symbol:
            return instrument
    return None


def as_decimal(value: Decimal | int | str) -> Decimal:
    """Coerce to an exact ``Decimal``; floats are rejected."""
    if isinstance(value, Decimal):
        return value
    if isinstance(value, float):
        raise TypeError("float is forbidden in financial fields; pass an exact Decimal or str")
    try:
        return Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError(f"invalid decimal value: {value!r}") from exc


def non_negative_decimal(value: Decimal | int | str, field: str) -> Decimal:
    d = as_decimal(value)
    if d < 0:
        raise ValueError(f"{field} must be non-negative, got {d}")
    return d


def as_iso_ts(value: str | None) -> datetime | None:
    """Parse an ISO-8601 timestamp (with or without timezone) to UTC."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"invalid ISO timestamp: {value!r}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def parse_broker_ts(value: object) -> datetime | None:
    """Parse a broker candle timestamp (ISO-8601 or ``"YYYY-MM-DD HH:MM:SS"``).

    Naive timestamps are treated as Indian Standard Time (UTC+05:30), matching
    how Indian exchanges report candle times; the result is UTC.
    """
    if value is None:
        return None
    text = str(value).strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        try:
            parsed = datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
        except ValueError as exc:
            raise ValueError(f"invalid broker timestamp: {value!r}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_IST)
    return parsed.astimezone(UTC)
