# 0016 — Timestamp handling inconsistent: naive datetimes and mixed IST/UTC

**Status**: open
**Filed**: 2026-11-23 — workspace design review (root plan 0021) · **Kind**: design-flaw · **Severity**: medium
**Plan**: [0005](../plans/0005-design-review-2026-11.md)

## What's stubbed or hardcoded

- `tantra_adapters/zerodha.py:119-121` uses `datetime.fromisoformat(str(raw_ts))` for bars: naive if the broker omits an offset, with no IST handling. Other adapters use `parse_broker_ts` (`tantra_adapters/common/parse.py:77-98`, naive means IST), so Zerodha is the odd one out.
- `tantra_adapters/common/parse.py:58-70` `as_iso_ts` treats naive as UTC while `parse_broker_ts` treats naive as IST: two functions with opposite defaults for the same broker data. The Zerodha quote timestamp (`tantra_adapters/zerodha.py:109`) uses `as_iso_ts`, so naive Kite timestamps (IST) are read as UTC and are off by 5h30.
- `Tick.ts` is never populated from frames (`ts: datetime | None` in `tantra_adapters/common/models.py`).
- `bars_end_date` is `date.today()` (`tantra_adapters/common/base.py:75`): host-local timezone, not IST. A container in UTC requests the wrong window around IST midnight.

## Why

Bar and quote times shift by 5.5 hours; the wrong calendar day is requested near market open on UTC hosts. Python slice of root gap 0020 (time semantics: IST trading day vs UTC, naive datetimes, `date.today()`).

## How to close it

1. A single `parse_ts(value, naive_tz=IST)` in `tantra_adapters/common/parse.py` used by every adapter; remove the opposite-default `as_iso_ts` path.
2. A `today_ist()` helper taking an injected clock; replace `date.today()`.
3. Populate `Tick.ts` from frames where the broker supplies one.
4. Reject naive datetimes at model boundaries or normalise them explicitly.

**Verification**: hypothesis test that naive IST input and `+05:30` input yield the same UTC instant; test `today_ist()` with a fake clock at 18:45 UTC and 19:00 UTC. Gates: `ruff check .`, `mypy --strict`, `pytest -q tests`.

## Related

- Root gap 0020 (time semantics).
- `tantra-core/docs/gaps/0007-calendar-session-model.md` (session model owner).
