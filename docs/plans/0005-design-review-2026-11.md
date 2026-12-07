# 0005 — tantra-adapters design review (2026-11): safe order path, broker-contract conformance & ACL hygiene

**Status**: In Progress (2026-12-07 — Gaps 0008, 0009, 0011–0019 closed; negative product/TIF contract tests added for 0010; Gap 0010 Rust golden-vector sync deferred to Wave 4)
**Scope**: `tantra-adapters` · **Umbrella**: root `docs/plans/0021-workspace-design-review-2026-11.md`

## 0. Executive Summary & Objective

Plan 0001 settled that Python adapters are dev/research only and Rust (`tantra-exec`) is the production order path. The review found the Python order path is nonetheless live-capable and unsafe: it never sends a client order id or algo tag, retries `POST` order placement after transport errors and replays it on HTTP 401, fabricates zero prices, maps the same brokers differently from Rust, and its entry points do not satisfy the wheel's `Adapter` contract. This plan makes the package safe to use as a dev/research ACL: an explicit live gate, idempotent and tagged orders with typed ambiguity handling, mappings sourced from the Rust golden vectors, typed missing-data errors, redacted secrets, IST-correct timestamps and proactive rate limiting.

Non-goals: the shared helper dedupe, `RateLimiter.available_tokens`, `discovery_errors` and `FileSecretStore.rotate_key` items already owned by root `docs/plans/0019-codebase-audit-refactoring-unification-and-wiring.md` (P2.4, P2.5, P4.5); live routing, which stays Rust-owned.

## 1. Context & Gaps Covered

Broker boundary (plan 0001 decision, commit `4f497aa`: Python = dev/research only, Rust = production):

| Broker | Python here (`tantra_adapters/`) | Rust exec | Rust market feed | Authoritative for live orders |
|---|---|---|---|---|
| zerodha | `zerodha.py` (REST + ws) | `tantra-exec-zerodha` (tag=algo_id, validity, postback, ticker) | `tantra-market-zerodha` | Rust |
| upstox | `upstox.py` | `tantra-exec-upstox` (tag=algo_id) | none | Rust |
| angelone | `angelone.py` | `tantra-exec-angelone` (tag=algo_id) | none | Rust |
| dhan | `dhan.py` | none | `tantra-market-dhan` | Python only for orders (no Rust exec) |
| fyers, kotak, iifl | `fyers.py`, `kotak.py`, `iifl.py` | none | none | Python only |

Python adapters send no tag/algo id and ignore TIF/product on 5 of 7 brokers; Rust sends `algo_id` as `tag`. The same 3 brokers are mapped twice with divergent semantics. Nothing in the repo prevents Python live orders being used in production.

| Gap | Title | Kind | Severity |
|---|---|---|---|
| ~~[0008](../gaps/README.md#closed-gaps)~~ | No idempotency token or algo tag; POSTs auto-retry and replay | design-flaw | **closed (2026-11-25)** |
| ~~[0009](../gaps/README.md#closed-gaps)~~ | Entry-point plugins do not satisfy the wheel `Adapter` contract | design-flaw | **closed (2026-12-06)** |
| [0010](../gaps/0010-python-rust-mapping-divergence.md) | Same brokers mapped twice with divergent, lossy semantics | duplication | high *(negative contract tests added; Wave 4 vector sync deferred)* |
| ~~0011~~ | Python live order path un-gated | design-flaw | **closed (`5d2070e`)** |
| ~~[0012](../gaps/README.md#closed-gaps)~~ | Raw broker identifiers leak through the ACL; no instrument master | design-flaw | **closed (2026-12-06)** |
| ~~0013~~ | Missing data fabricated as zero | design-flaw | **closed (`64cf83f`)** |
| ~~[0014](../gaps/README.md#closed-gaps)~~ | Session expiry hardcoded; unlocked refresh; unofficial login | design-flaw | **closed (2026-12-06)** |
| ~~0015~~ | Secrets are plain `str`; no redaction | design-flaw | **closed (`9360b1c`)** |
| ~~[0016](../gaps/README.md#closed-gaps)~~ | Naive datetimes and mixed IST/UTC | design-flaw | **closed (2026-12-06)** |
| ~~[0017](../gaps/README.md#closed-gaps)~~ | Tick streaming lacks reconnect/resubscribe/backpressure | design-flaw | **closed (2026-12-06)** |
| ~~[0018](../gaps/README.md#closed-gaps)~~ | Rate limiting reactive only, not per API key | design-flaw | **closed (2026-12-06)** |
| ~~[0019](../gaps/README.md#closed-gaps)~~ | Residual of 0011: `paper` config flag is advisory; `tantra-examples` gate not pointed at adapter gate | residual | **closed (2026-12-07)** |

Plan-only items (no standalone gap doc):
- R1 — Shared contract suite, live-test gating and CI wheel install: `tests/contract/test_broker_contracts.py` + `test_entry_points.py` implemented with `@pytest.mark.live` gated by `TANTRA_LIVE_TESTS=1`; CI wheel install wired in Root Plan `0023`.
- R2 — Boilerplate duplication beyond root 0019 P2.4: `common/errors.py` extracted, unified `split_instrument` in `common/parse.py`, `OrderWireMap` / declarative wire profiles pending Wave 4 golden vector sync (`0010`).

## 2. Component Specifications & Phases

### Phase A — Safe order path (complete)
1. ~~Gap 0011~~: `allow_live=True`/`TANTRA_ALLOW_LIVE_PYTHON_ORDERS=1` gate in `BaseRestAdapter` order wrappers; WARNING banner.
2. ~~Gap 0008~~ (closed 2026-11-25): `idempotent` flag on transport requests; no resend of `POST` after bytes sent and no 401 replay for orders; `AmbiguousOrderError`; map `client_order_id`/`tag` per broker.
3. ~~Gap 0013~~ (closed `64cf83f`): `require*()` helpers in `common/parse.py`; remove price/qty/balance `get(..., 0)` defaults; `CancelAck`/re-fetch.
4. ~~Gap 0015~~ (closed `9360b1c`): `SecretStr` fields, redacted `SessionState` repr, scrubbed exception details, credential-file permission check.
5. ~~Gap 0016~~ (closed 2026-12-06): single `parse_ts(value, naive_tz=IST)` and `today_ist()` with injected clock.

**Gate**: `ruff check .`, `ruff format --check .`, `mypy --strict`, `pytest -q tests` — green.

### Phase B — Contract conformance and de-duplication (Wave 1–2 items complete; Gap 0010 deferred to Wave 4)
1. R1: `tests/contract/` parametrized suite over all 7 brokers (including unsupported TIF/product negative tests) + `@pytest.mark.live` marker (`pyproject.toml`).
2. ~~Gap 0009~~ (closed 2026-12-06): async `BrokerWheelAdapter` wrappers + 7 `*PortAdapter` entry points in `wheel_adapter.py`; removed `load_adapters()`.
3. Gap 0010 (deferred to Wave 4): consume Rust golden mapping vectors (`tantra-exec/crates/tantra-exec-*/tests/fixtures/`).
4. R2: moved `BrokerApiError` & domain errors to `common/errors.py`; unified `split_instrument` in `common/parse.py`.
5. ~~Gap 0012~~ (closed 2026-12-06): `InstrumentResolver` Protocol + `CatalogInstrumentResolver` backed by `tantra-data` catalog; round-trip hypothesis test.

**Gate**: Phase A gate plus `pytest -q tests/contract` — green.

### Phase C — Runtime hardening and deployment readiness (complete)
1. ~~Gap 0014~~ (closed 2026-12-06): per-broker `SESSION_POLICIES` TTL table, single-flight refresh lock, `SessionExpired` for token-only brokers, `TokenSession` bridge, Zerodha checksum exchange & gated unofficial login.
2. ~~Gap 0018~~ (closed 2026-12-06): shared `RateLimiterRegistry` per `(broker, api_key)`, `proxy_url`/`source_address`, async-safe acquire.
3. ~~Gap 0017~~ (closed 2026-12-06): reconnecting/resubscribing/heartbeat `subscribe_ticks()` decoupled with bounded queue & `BackpressurePolicy`; `supports_streaming=False` capability default until real transport is injected.
4. Packaging: `AdapterConfig.load` env-var overlay beside `from_toml` and `paper=True` execution routing in `create_adapter`; `tantra-examples` (`0019`) delegated to `allow_live` / `LiveOrdersDisabled`.

**Gate**: Phase A gate plus fake-clock rate-limit, fuzz, smoke, and reconnect tests — green.

## 3. Relationship to Other Plans

- Root plan 0019 P2.4 (shared helpers), P2.5 (`discovery_errors`, `ensure_valid`, `RateLimiter.available_tokens`, `FileSecretStore.rotate_key`), P4.5 (models): not duplicated here; this plan adds order-wire maps, the error module and tests.
- Root gaps fed: 0010 (idempotency), 0011 (credentials), 0012 (fabricated data), 0013 (risk gate), 0017 (broker consolidation), 0019 (instrument master), 0020 (time), 0027 (session gateway, egress IP).
- Root plans 0022 (deployment: session ownership, egress, observability hooks) and 0023 (wheel build, CI, version sync).
- Providers: `tantra-exec` (canonical mapping tables and golden vectors), `tantra-ffi` (`Adapter` contract, `RateLimiter`, `TokenSession`, `SecretStore`), `tantra-data` (instrument catalog).
- Closed plan 0001 is the decision enforced by gap 0011.

## 4. Exit Criteria

1. Default construction of any adapter raises on `place_order` without the explicit live opt-in.
2. A `POST` order is never sent twice on transport error or 401; ambiguous outcomes raise `AmbiguousOrderError`; every broker payload carries its tag field.
3. `AdapterRegistry().create(name, ...)` returns an `Adapter` for all 7 entry points in CI with the wheel installed.
4. Python order mapping tests consume the Rust golden vectors; unsupported combinations raise typed errors. *(Wave 4)*
5. No `get(..., 0)` default remains on a price, quantity or balance.
6. `repr()`/`str(exc)` of credentials, sessions and API errors contain no secrets.
7. Naive and `+05:30` timestamps yield the same UTC instant; no `date.today()` in `tantra_adapters/`.
8. Rate limiting is proactive and shared per `(broker, api_key)`; streaming either removed or reconnecting and bounded.
