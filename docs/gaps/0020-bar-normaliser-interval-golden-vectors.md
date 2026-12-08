# 0020 — No golden vectors for per-broker bar normalisers with `interval`

**Status**: open (2026-12-08)
**Area**: `tantra-adapters` Python bar normalisers (`get_bars` / `to_rust_bar`) · **Severity**: low
**Provider**: `tantra-core` 0009 (remaining #3)

## What's stubbed or hardcoded

Core `Bar` now carries `interval` and OHLC invariants, with the timestamp being the bar open time. Python per-broker bar normalisers have no recorded-payload vectors asserting the interval mapping, open-time semantics or invariant rejection.

## How to close it

1. Add per-broker golden fixtures (raw payload -> normalised `Bar` incl. `interval`) for all 7 brokers.
2. Negative vectors: unknown interval, high < low, naive timestamp, missing volume (see 0013).
3. Share the interval mapping table with `tantra-core` vectors; related to 0010.

## Verify

`ruff check . && ruff format --check .`; `mypy --strict`; `pytest -v`.

## Dependencies

`tantra-core` 0009; related `tantra-adapters` 0010, 0013.
