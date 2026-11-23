# 0008 — No idempotency token or algo tag on orders; POSTs auto-retry and replay

**Status**: open
**Filed**: 2026-11-23 — workspace design review (root plan 0021) · **Kind**: design-flaw · **Severity**: critical
**Plan**: [0005](../plans/0005-design-review-2026-11.md)

## What's stubbed or hardcoded

- No Python adapter puts a tag, order tag or correlation id on the wire: `tantra_adapters/zerodha.py:140-150` payload has no `tag`; likewise `upstox.py:126-134`, `dhan.py:156-165`, `angelone.py:149-158`.
- `client_order_id` is only echoed into `Order.meta` (`tantra_adapters/common/models.py:202-211`) and used by `tantra_adapters/common/contract.py:177-189` for the Rust JSON mapping. `OrderRequest.tag` (`tantra_adapters/common/models.py:130`) is never sent.
- Rust adapters do send it: `tantra-exec/crates/tantra-exec-zerodha/src/lib.rs:162` (`form.insert("tag", req.algo_id.clone())`), `tantra-exec/crates/tantra-exec-upstox/src/lib.rs:148`.
- `tantra_adapters/common/transport.py:189-202`: `for _ in range(2)` retries ANY method, including `POST` order placement, after `HTTPException`/`OSError`. A read timeout after the broker accepted the order re-sends it.
- `tantra_adapters/common/base.py:244-249`: on HTTP 401 the request (a `POST place_order`) is replayed once.
- `BaseRestAdapter._request` has no idempotency awareness; callers cannot dedupe because the broker never saw an id.

## Why

A read timeout on `place_order` is retried automatically and produces a duplicate live order. The client-side `client_order_id` dedupe documented in closed plan 0002 Phase D is lost on restart. Orders are untagged, which breaks SEBI retail algo tagging if these classes are ever used live. Python half of root gap 0010 (end-to-end order idempotency and unknown-outcome handling).

## How to close it

1. Map `client_order_id`/`tag` to each broker's tag field: Kite `tag` (max 20 chars, alphanumeric), Upstox `tag`, Angel One `ordertag`, Dhan `correlationId`, Fyers `orderTag`. Fail closed when absent.
2. Mark non-idempotent requests (`idempotent=False`) so `PooledHttpTransport`/`RetryTransport` and the 401 replay never resend once bytes were sent.
3. On an ambiguous failure raise a typed `AmbiguousOrderError` and reconcile through an order-book lookup by tag.
4. Keep the Rust adapters as the live path; this closes the hazard for dev/research use and for any future live use.

**Verification**: `MockTransport` that raises after the request for `POST` asserts exactly one call (`tests/test_transport_pooling.py` style); golden payload tests per broker assert the tag is present; a 401-on-POST test asserts no replay. Gates: `ruff check .`, `ruff format --check .`, `mypy --strict`, `pytest -q tests`.

## Related

- Root gap 0010 (end-to-end order idempotency); `tantra-exec/docs/gaps/0004-idempotent-submit-and-outcome-unknown.md`.
- [0011](0011-live-order-gate.md) (live gate), [0014](0014-session-expiry-and-refresh.md) (401 replay).
- Root plan 0019 P2.4 touches order-id guards only; not the same defect.
