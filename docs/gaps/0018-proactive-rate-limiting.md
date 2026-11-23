# 0018 — Rate limiting is reactive only (429 retry) and not per API key

**Status**: open
**Filed**: 2026-11-23 — workspace design review (root plan 0021) · **Kind**: design-flaw · **Severity**: medium
**Plan**: [0005](../plans/0005-design-review-2026-11.md)

## What's stubbed or hardcoded

- `rg RateLimiter|throttle tantra_adapters` has no hits. Only `RetryTransport` (`tantra_adapters/common/transport.py:206-296`) reacts to HTTP 429, with a blocking `time.sleep` backoff.
- Each adapter instance builds its own `PooledHttpTransport` (`tantra_adapters/common/base.py:63`), so two adapters or processes sharing one API key each assume the full quota (Kite: 10 orders/s, 3 req/s historical).
- Rust `tantra-exec` has a token-bucket rate limiter; the wheel ships `tantra.adapters.rate_limit.RateLimiter`, unused here.
- `PooledHttpTransport` has no proxy or source-address option, so a static egress IP (SEBI retail algo framework) cannot be configured per adapter.
- `time.sleep` inside `RetryTransport` blocks an async caller; there is no async variant.

## Why

Repeated 429s on order endpoints can lead to broker-side key suspension, and SEBI OPS-threshold compliance relies on client-side limiting. Blocking sleeps stall an event loop if these adapters are called from the runtime or FFI path.

## How to close it

1. Inject the wheel `RateLimiter` keyed by `(broker, api_key)` with separate order and data buckets, shared through a module-level registry.
2. Acquire before send; keep 429 backoff as the fallback, with an injected sleep/clock.
3. Add `proxy_url`/`source_address` options to the transport.
4. Provide an async-safe variant or document sync-only use.

**Verification**: fake-clock tests (`tests/test_rate_limit.py` extended) asserting 11 order calls in one second block the 11th; two adapters on one key share the bucket; proxy option reaches the connection. Gates: `ruff check .`, `mypy --strict`, `pytest -q tests`.

## Related

- Root gap 0027 (static egress IP and proxy in all outbound broker clients, singleton session gateway); root plan 0022 (deployment architecture).
- Root plan 0019 P2.5 (`RateLimiter.available_tokens`) partial.
- [0014](0014-session-expiry-and-refresh.md).
