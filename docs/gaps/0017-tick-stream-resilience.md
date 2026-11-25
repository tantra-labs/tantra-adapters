# 0017 — Tick streaming has no reconnect, resubscribe, heartbeat or backpressure; no production WebSocket

**Status**: open
**Filed**: 2026-11-23 — workspace design review (root plan 0021) · **Kind**: design-flaw · **Severity**: medium
**Plan**: [0005](../plans/0005-design-review-2026-11.md)

## What's stubbed or hardcoded

- `tantra_adapters/common/base.py:128-151` `subscribe_ticks`: on `ConnectionError` the loop simply returns. There is no reconnect or backoff, no resubscribe, no ping/heartbeat. The callback runs synchronously inside the receive loop, so a slow callback stalls the socket.
- `ws_transport` defaults to `None` (`tantra_adapters/common/base.py:57-58`) and the code raises `NotImplementedError` otherwise. No production WebSocket implementation exists in this package; only `MockWebSocketTransport`. Live streaming is not runnable.
- `tantra_adapters/zerodha.py:65-66` and `tantra_adapters/angelone.py:50-53` subscribe with canonical strings, not numeric tokens (comment: "offline mock parity"). Kite's real ticker is a binary protocol, not JSON frames; `json_frame` (`tantra_adapters/common/parse.py:23-35`) cannot parse it.
- Production versions exist in Rust: `tantra-exec/crates/tantra-exec-zerodha/src/ticker.rs`, `tantra-market` crates `tantra-market-zerodha` and `tantra-market-dhan`.

## Why

Closed gap 0004 delivered a mock-verified shape only; the claim "streaming supported" is untrue against real brokers. Breaks `.agents/rules/scalability-and-concurrency.md` §1 (bounded queues with an explicit backpressure policy).

## How to close it

1. Either delete streaming from this package and point to the Rust feeds, or implement a `websockets`-based transport with reconnect/backoff, resubscribe and a bounded queue with an explicit `BackpressurePolicy`.
2. Mark `capabilities` `streaming=False` until a real transport exists.
3. Decouple the callback from the receive loop.

**Verification**: fake-transport tests for drop-and-reconnect resubscribing the same set; slow-callback test asserts bounded queue behaviour; capability flag test. Gates: `ruff check .`, `mypy --strict`, `pytest -q tests/test_streaming.py`.

## Related

- Root gap 0017 (broker integration consolidation; one Kite WS client); `tantra-market/docs/gaps/README.md#closed-gaps` (`0010`, closed 2026-11-25).
- Root plan 0019 P2.4 (shared `_subscribe_channels`) only partly.
- [0012](0012-instrument-resolution-and-tokens.md) (numeric tokens).
