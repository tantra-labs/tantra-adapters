# 0011 — Python live order path is un-gated despite the dev/research-only decision

**Status**: open
**Filed**: 2026-11-23 — workspace design review (root plan 0021) · **Kind**: design-flaw · **Severity**: high
**Plan**: [0005](../plans/0005-design-review-2026-11.md)

## What's stubbed or hardcoded

- Plan 0001 (`docs/plans/README.md`) records Python adapters as non-production, yet `place_order` on every adapter hits real endpoints with no environment or `allow_live` flag: constructor at `tantra_adapters/common/base.py:35-60`.
- `tantra_adapters/common/config.py:34` `paper` flag is advisory only; nothing consults it.
- The guard lives in a consumer: `tantra-examples/tantra_examples/cli.py:30` `require_paper_adapter`, not in the adapter.
- No Rust-side or runtime check that Python adapters are not wired into `tantra-runtime`.

## Why

One config typo (`paper=false`) routes real money through an untagged, non-retry-safe path (see [0008](0008-order-idempotency-and-replay.md)). The decision in plan 0001 is documentation only; nothing enforces it. Related to root gap 0013 (pre-trade risk gate not single, shared or fail-closed): this path never touches `RiskEngine`.

## How to close it

1. Require explicit `live=True` or env `TANTRA_ALLOW_LIVE_PYTHON_ORDERS=1` in the `place_order`/`cancel_order`/`modify_order` wrappers of `BaseRestAdapter`; otherwise raise a typed `LiveOrdersDisabled` error.
2. Alternatively expose a per-adapter capability `execution="dev"` and refuse live endpoints unless overridden.
3. Log a WARNING banner when live mode is enabled.
4. Move the `require_paper_adapter` guard from the examples into this package and have the examples call it.

**Verification**: test that default construction raises on `place_order`; test that `paper=True` never reaches a transport; test that the env override emits the warning. Gates: `ruff check .`, `mypy --strict`, `pytest -q tests`.

## Related

- Root gap 0013 (single fail-closed risk gate).
- Plan 0001 (implemented) is the decision; this gap is its enforcement.
- [0008](0008-order-idempotency-and-replay.md).
