"""Strict parsing: floats rejected, IST/UTC timestamps normalized via ``parse_ts``."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta, timezone

import pytest

from tantra_adapters.common.parse import (
    IST,
    as_decimal,
    non_negative_decimal,
    parse_ts,
    split_instrument,
    today_ist,
)


def test_as_decimal_accepts_exact_inputs() -> None:
    assert as_decimal("2456.70") == as_decimal(245670) / 100


def test_as_decimal_rejects_float() -> None:
    with pytest.raises(TypeError):
        as_decimal(2456.70)  # type: ignore[arg-type]


def test_as_decimal_rejects_garbage() -> None:
    with pytest.raises(ValueError):
        as_decimal("12,34.5")


def test_non_negative_decimal_rejects_negative() -> None:
    with pytest.raises(ValueError):
        non_negative_decimal("-0.01", "price")


def test_parse_ts_normalizes_naive_ist_and_aware_equivalently() -> None:
    aware = parse_ts("2024-01-02T15:30:00+05:30")
    naive = parse_ts("2024-01-02T15:30:00")
    assert aware == datetime(2024, 1, 2, 10, 0, tzinfo=UTC)
    assert naive == aware
    assert naive is not None
    assert naive.tzinfo is UTC


def test_parse_ts_handles_none_and_invalid() -> None:
    assert parse_ts(None) is None
    assert parse_ts("") is None
    with pytest.raises(ValueError):
        parse_ts("not-a-date")


def test_today_ist_uses_injected_clock() -> None:
    # 2024-01-02 20:00 UTC is 2024-01-03 01:30 IST
    utc_instant = datetime(2024, 1, 2, 20, 0, tzinfo=UTC)
    assert today_ist(lambda: utc_instant) == date(2024, 1, 3)
    assert today_ist(lambda: utc_instant.astimezone(IST)) == date(2024, 1, 3)
    with pytest.raises(ValueError):
        today_ist(lambda: datetime(2024, 1, 2, 20, 0))


def test_split_instrument_validates_format() -> None:
    assert split_instrument("nse:RELIANCE-EQ") == ("NSE", "RELIANCE-EQ")
    with pytest.raises(ValueError):
        split_instrument("RELIANCE")
    ist = timezone(timedelta(hours=5, minutes=30))
    assert ist.utcoffset(None) == timedelta(hours=5, minutes=30)
