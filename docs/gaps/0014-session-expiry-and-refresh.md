# 0014 — Session expiry hardcoded to 03:30 IST; unlocked refresh; unofficial Zerodha login

**Status**: open
**Filed**: 2026-11-23 — workspace design review (root plan 0021) · **Kind**: design-flaw · **Severity**: medium
**Plan**: [0005](../plans/0005-design-review-2026-11.md)

## What's stubbed or hardcoded

- `tantra_adapters/common/auth.py:296-309` `_day_expiry` returns the next 03:30 IST for every broker. Kite documents about 06:00 IST token expiry; Upstox 03:30; Dhan tokens have an independent TTL. Token-only brokers (`tantra_adapters/common/auth.py:240-244`) also get a 03:30 expiry though the token is user-provisioned.
- `tantra_adapters/common/auth.py:96-135` `login_zerodha` posts to `https://kite.zerodha.com/api/login` and `/api/totp`: undocumented web endpoints with terms-of-service risk (Kite Connect officially requires interactive login).
- `tantra_adapters/common/base.py:236-241`: refresh-before-expiry only runs when both `session` and `token_refresh` are supplied; both default to `None`, so by default nothing refreshes. `SessionState.expires_at` is an `int` unix time read from `time.time()`.
- Refresh is a callback that re-runs the full TOTP login with no lock: concurrent threads sharing one adapter can each re-login and invalidate each other's token (one session per key).
- `tantra_adapters/common/base.py:256` retries on 401 and replays a non-idempotent POST (see [0008](0008-order-idempotency-and-replay.md)).

## Why

Sessions expire mid-day around 03:30-06:00 IST and concurrent refreshes race, each evicting the other's session.

## How to close it

1. Per-broker `session_ttl` policy table instead of one `_day_expiry`.
2. Single-flight (lock) refresh.
3. Token-only brokers raise `SessionExpired` instead of carrying a fake expiry.
4. Move login to the wheel's `TokenSession`; gate or remove `login_zerodha` web-endpoint scraping.
5. Injected clock instead of `time.time()`.

**Verification**: fake-clock tests for per-broker TTL; N-thread refresh test asserts exactly one login call. Gates: `ruff check .`, `mypy --strict`, `pytest -q tests`.

## Related

- Root plan 0019 P2.5 (covers `ensure_valid` wiring only); root gap 0027 (singleton session gateway per API key).
- [0008](0008-order-idempotency-and-replay.md).
