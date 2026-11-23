# 0013 — Missing data fabricated as zero (fake prices and margins)

**Status**: open
**Filed**: 2026-11-23 — workspace design review (root plan 0021) · **Kind**: design-flaw · **Severity**: high
**Plan**: [0005](../plans/0005-design-review-2026-11.md)

## What's stubbed or hardcoded

- `tantra_adapters/zerodha.py:97-109` `get_quote`: `data = ...get(instrument, {})` then `as_decimal(data.get("last_price", 0))`; an unknown instrument returns a `Quote` with price 0 and zero OHLC. There are 47 `get("...", 0)` default sites across `tantra_adapters/*.py` (`rg 'get\("[a-z_]*", 0\)'`).
- `tantra_adapters/dhan.py:101-105` returns `last_price` 0 if the symbol is absent from the LTP map.
- `tantra_adapters/common/base.py:97-103` default `_parse_tick_frame` uses `data.get("last_price", 0)`.
- `tantra_adapters/zerodha.py:200-205` margin: `available`/`used` default 0 and are summed into `total`; `Margin` accepts 0 (non-negative check only in `tantra_adapters/common/models.py`).
- `tantra_adapters/zerodha.py:174-186` `cancel_order` fabricates an `Order` with `quantity=0`, `instrument=""`, side BUY regardless of reality (closed gap 0003 claimed this was fixed; Zerodha still fabricates fields).

## Why

Violates the rule that missing upstream capability returns an explicit unavailable error, never fake defaults (`.agents/rules/interface-first-and-modularity.md` §1.3). A zero `last_price` silently feeds sizing and risk. Python slice of root gap 0012 (fabricated or synthetic data presented as real).

## How to close it

1. Add a `require()` helper in `tantra_adapters/common/parse.py` that raises `BrokerApiError`/`InstrumentNotFound` on a missing key; replace every `get(..., 0)` site on a price, quantity or balance.
2. Make `Quote.last_price` strictly positive in `tantra_adapters/common/models.py`.
3. `cancel_order` returns a minimal `CancelAck` type or re-fetches order status instead of building an `Order`.
4. Margin requires both `available` and `used` present.

**Verification**: hypothesis and golden tests with empty/partial response bodies per broker assert a typed error, never a zero value; `rg 'get\("[a-z_]*", 0\)' tantra_adapters` returns no price/qty/balance hits. Gates: `ruff check .`, `mypy --strict`, `pytest -q tests`.

## Related

- Root gap 0012 (fabricated data presented as real).
- Closed gap 0003 (cancel parsing) was incomplete for Zerodha.
- [0012](0012-instrument-resolution-and-tokens.md).
