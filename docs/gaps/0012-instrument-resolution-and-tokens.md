# 0012 — Raw broker identifiers leak through the ACL; no instrument master

**Status**: open
**Filed**: 2026-11-23 — workspace design review (root plan 0021) · **Kind**: design-flaw · **Severity**: high
**Plan**: [0005](../plans/0005-design-review-2026-11.md)

## What's stubbed or hardcoded

- The canonical instrument is a free-form `"EXCH:SYMBOL"` string split ad hoc: `tantra_adapters/zerodha.py:84-88`, `angelone.py:217-218`, `kotak.py:207-208`, `iifl.py:211-212` (four copies of `_split_instrument`).
- `tantra_adapters/upstox.py:127` sends `"instrument_token": request.instrument` (canonical `NSE:RELIANCE`) where Upstox requires `NSE_EQ|<ISIN>`.
- `tantra_adapters/angelone.py:149-150` uses the trading symbol as `symboltoken`.
- `tantra_adapters/zerodha.py:115-116` fetches `/instruments/historical/{symbol}/...` with a tradingsymbol where Kite needs the numeric instrument token (a comment admits production callers pass the numeric token).
- Positions round-trip asymmetrically: `dhan.py:205`, `angelone.py:199`, `kotak.py:188`, `iifl.py:192` return `f"{exchangeSegment}:{tradingSymbol}"` (Dhan yields `NSE_EQ:...` while orders took `NSE:...`).
- No instrument-master loader exists in this repo; `tantra-market` (normalizer) and `tantra-data` each have their own.

## Why

Order and historical calls would be rejected or hit the wrong contract live. Strategies cannot compare positions to the requests they made. Raw broker symbols pass through the anti-corruption layer, contrary to `.agents/rules/coding-and-ddd.md` §1.1.

## How to close it

1. Introduce an `InstrumentResolver` Protocol (canonical `InstrumentId` to broker token/segment), backed by the `tantra-data` instrument catalog; adapters receive it by injection.
2. One `split_instrument` in `tantra_adapters/common/` (replaces the four copies).
3. Positions and orders use the same canonical form in both directions.
4. Unresolvable instruments raise `InstrumentNotFound` (`InstrumentNotFound` exists since closed gap 0013, `64cf83f`).

**Verification**: hypothesis round-trip test canonical to wire to canonical per broker; golden tests for Upstox `NSE_EQ|<ISIN>` and Kite numeric tokens. Gates: `ruff check .`, `mypy --strict`, `pytest -q tests`.

## Related

- Root gap 0019 (calendar, instrument master and corporate-action single sources); providers `tantra-data` (catalog) and `tantra-market` (normalizer).
- Root plan 0019 P4.5 (models) only partly overlaps.
- [0010](0010-python-rust-mapping-divergence.md).
