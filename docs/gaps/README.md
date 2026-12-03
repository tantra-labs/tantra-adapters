# Gaps Index — `tantra-adapters`

Per workspace rule `.agents/rules/gap-tracking.md`:
- **Gaps** (`docs/gaps/XXXX-*.md`): individual missing features, stubs, or rule violations.
- **Plans** (`docs/plans/XXXX-*.md`): collections of gaps.
- Numbering is per-repo, sequential, never reused.

## Open Gaps

| # | Title | Severity | Status | Plan |
|---|-------|----------|--------|------|
| [0009](0009-entry-point-adapter-contract.md) | Entry-point plugins do not satisfy the wheel `Adapter` contract | high | open | [0005](../plans/0005-design-review-2026-11.md) |
| [0010](0010-python-rust-mapping-divergence.md) | Same brokers mapped twice with divergent, lossy semantics | high | open | [0005](../plans/0005-design-review-2026-11.md) |
| [0019](0019-paper-flag-advisory-and-examples-gate.md) | Residual of 0011: `paper` config flag is advisory; `tantra-examples` gate not pointed at the adapter-side gate | medium | open | [0005](../plans/0005-design-review-2026-11.md) |
| [0012](0012-instrument-resolution-and-tokens.md) | Raw broker identifiers leak through the ACL; no instrument master | high | open | [0005](../plans/0005-design-review-2026-11.md) |
| [0014](0014-session-expiry-and-refresh.md) | Session expiry hardcoded; unlocked refresh; unofficial login | medium | open | [0005](../plans/0005-design-review-2026-11.md) |
| [0016](0016-timestamp-normalisation.md) | Naive datetimes and mixed IST/UTC | medium | open | [0005](../plans/0005-design-review-2026-11.md) |
| [0017](0017-tick-stream-resilience.md) | Tick streaming lacks reconnect/resubscribe/backpressure | medium | open | [0005](../plans/0005-design-review-2026-11.md) |
| [0018](0018-proactive-rate-limiting.md) | Rate limiting reactive only, not per API key | medium | open | [0005](../plans/0005-design-review-2026-11.md) |

## Closed Gaps

| # | Title | Closed In |
|---|-------|-----------|
| 0011 | Python live order path un-gated | Closed 2026-12-03 (`5d2070e`): `BaseRestAdapter.__init_subclass__` wraps place/cancel/modify of every subclass; `LiveOrdersDisabled` unless `allow_live=True` or env `TANTRA_ALLOW_LIVE_PYTHON_ORDERS=1`; WARNING when enabled; paper/recording/replaying adapters ungated; test `test_live_gate`. Residual: gap [0019](0019-paper-flag-advisory-and-examples-gate.md). Root gap 0013. |
| 0015 | Secrets were plain `str`; no redaction in repr/dump/exceptions | Closed 2026-12-03 (`9360b1c`): `SecretStr` credential fields (`validate_assignment`), redacted `SessionState` repr, `BrokerApiError`/`_require` messages scrubbed via `logging.redact_payload`, `BrokerCredentials.from_env` (`TANTRA_<BROKER>_<FIELD>`, `_FILE` precedence) + `AdapterConfig.load` (env over TOML), `from_toml` rejects group/world-accessible files holding real secrets. Tests `test_credential_redaction.py`; `pytest` 305, `mypy --strict`, `ruff`. |
| 0001 | Missing broker contract tests for angelone, upstox, fyers, kotak, iifl | plan 0002 Phase A — `tests/test_{angelone,upstox,fyers,kotak,iifl}.py` mirroring `test_dhan.py` (`MockTransport` canned payloads; exact `Decimal` assertions; error paths), `2026-11-13` |
| 0002 | `get_bars` returns a single `Quote` stub instead of OHLCV history (6 of 7 brokers) | plan 0002 Phase A — real historical-candle endpoints per broker (`dhan` charts, `angelone` historical, `upstox` historical-candle, `fyers` history, `kotak` historical, `iifl` historical) returning `list[Bar]` honoring `interval`/`days`, `2026-11-13` |
| 0003 | `cancel_order` fabricates an `Order` without parsing the broker response (all 7 brokers) | plan 0002 Phase A — every adapter parses its cancel response body into the canonical `Order` (order id + status), `2026-11-13` |
| 0004 | No WebSocket / tick streaming support; REST-only adapters | plan 0002 Phase B — `WebSocketTransport` protocol + `MockWebSocketTransport` in-memory mock + per-broker `subscribe_ticks(instruments, callback)` translating frames to canonical `Tick` (`tests/test_streaming.py`), `2026-11-13` |
| 0005 | No TOTP / headless authentication flow | plan 0002 Phase B — `common/auth.py`: stdlib RFC 6238 `totp_code` + `login_zerodha`/`login_angelone`/`login_upstox` + `SessionState` expiry tracking (`tests/test_auth.py`), `2026-11-13` |
| 0006 | `PaperBroker` uses a single price; no order-book or partial-fill realism | plan 0002 Phase C — optional `order_book` depth (bid/ask qty caps), `slippage`, `latency_ms` (on `Order.meta`), seeded `reject_rate`/`reject_seed` risk-limit rejection; defaults stay deterministic for CI, `2026-11-13` |
| 0007 | `configs/` TOML templates: 3 of 7 present, no loader, no parse tests | plan 0002 Phase C — `AdapterConfig.from_toml(path)` (stdlib `tomllib`) + `angelone/upstox/fyers/kotak/iifl.toml` templates + directory-driven `tests/test_config.py` parse suite + credential-sourcing guidance, `2026-11-13` |
| 0008 | No idempotency token or algo tag on orders; POSTs auto-retry and replay | plan 0005 Phase A — `common/idempotency.py` (`encode_order_tag` matching Rust Base32 golden vectors, `AmbiguousOrderError`), fail-closed `place_order` tag emission across all 7 REST adapters (`tag`/`ordertag`/`correlationId`/`orderTag`), `idempotent=False` non-retry on `PooledHttpTransport`/`RetryTransport`, no 401 replay on non-idempotent POSTs, and `get_orders`/`find_order_by_client_id`/`reconcile_order` order-book lookup (`tests/test_idempotency_and_replay.py`), `2026-11-25` |
| 0013 | Missing data fabricated as zero (fake prices, margins, cancel acks) | `64cf83f` (2026-12-03) — `common/parse.py` `require*`/`optional*` helpers, `MissingBrokerField`/`InstrumentNotFound`; all 7 brokers: required price/qty/balance/side/id, optional market fields → None, missing containers raise, margin needs both components, `cancel_order` re-fetches the requested order; `Quote/Tick.last_price` positive finite; `Bar.volume` optional and `to_rust_bar` refuses a volume-less bar. Root gap 0012. |

Closed gap docs were removed from `docs/gaps/` on closure per `.agents/rules/gap-tracking.md`
§4 (the active `docs/gaps/` set holds open gaps only; history records the documents).
