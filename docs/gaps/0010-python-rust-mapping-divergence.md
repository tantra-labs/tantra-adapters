# 0010 — Same brokers mapped twice with divergent, silently lossy semantics

**Status**: open
**Filed**: 2026-11-23 — workspace design review (root plan 0021) · **Kind**: duplication · **Severity**: high
**Plan**: [0005](../plans/0005-design-review-2026-11.md)

## What's stubbed or hardcoded

- `tantra_adapters/zerodha.py:134-137`: `product` is CNC if delivery else MIS (MARGIN/COVER/BRACKET become MIS); `validity` is DAY else IOC (GTD becomes IOC). Rust: `tantra-exec/crates/tantra-exec-zerodha/src/lib.rs:155-160` and `src/mapping.rs` (typed `ProductType` incl. NRML).
- `dhan.py:159-161`, `upstox.py:130-133`, `fyers.py:140-143`, `angelone.py:154`, `kotak.py:144`, `iifl.py:151` (all under `tantra_adapters/`): product is always delivery-vs-intraday.
- Validity is hardcoded `"DAY"` in `dhan.py:161`, `upstox.py:133`, `fyers.py:143`: an IOC request becomes a resting DAY order.
- `tantra_adapters/dhan.py:95-96` maps only NSE/BSE/NFO/MCX via dict index (`KeyError` on `BFO`, `CDS`, `NSE_INDEX`); other exchanges pass through raw.
- `tantra_adapters/angelone.py:149-150` sets `tradingsymbol` and `symboltoken` both to the symbol (the token must be numeric).

## Why

A strategy tested on Python adapters or paper and then run through the Rust executors gets different order semantics. IOC, NRML and F&O intent is altered with no error. 5 of 7 brokers ignore TIF/product intent.

## How to close it

1. One mapping table per broker, owned by Rust (`tantra-exec-*/src/mapping.rs`), exported as golden JSON vectors under `tantra-exec/crates/tantra-exec-*/tests/fixtures/`.
2. Python tests consume the same vectors (no hand-written dict literals).
3. Unsupported combinations raise `UnsupportedOrderParameter` instead of defaulting.
4. Replace the inline per-adapter dicts with a declarative `OrderWireMap` (plan 0005 R2).

**Verification**: parametrized `tests/contract/test_order_mapping.py` reading the shared vectors; negative tests for GTD, COVER, BRACKET and `BFO` asserting a typed error. Gates: `ruff check .`, `mypy --strict`, `pytest -q tests`.

## Related

- Root gap 0017 (broker integration consolidation); `tantra-exec` mapping tables are canonical.
- Root plan 0019 P2.4 (shared helpers) does not cover the mapping tables.
- [0008](0008-order-idempotency-and-replay.md), [0012](0012-instrument-resolution-and-tokens.md).
