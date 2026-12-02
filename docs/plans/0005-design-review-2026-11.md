# 0005 — tantra-adapters design review (2026-11): safe order path, broker-contract conformance & ACL hygiene

**Status**: Proposed (2026-11-23)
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
| [0009](../gaps/0009-entry-point-adapter-contract.md) | Entry-point plugins do not satisfy the wheel `Adapter` contract | design-flaw | high |
| [0010](../gaps/0010-python-rust-mapping-divergence.md) | Same brokers mapped twice with divergent, lossy semantics | duplication | high |
| [0011](../gaps/0011-live-order-gate.md) | Python live order path un-gated | design-flaw | high |
| [0012](../gaps/0012-instrument-resolution-and-tokens.md) | Raw broker identifiers leak through the ACL; no instrument master | design-flaw | high |
| ~~0013~~ (closed `64cf83f`) | Missing data fabricated as zero | design-flaw | high |
| [0014](../gaps/0014-session-expiry-and-refresh.md) | Session expiry hardcoded; unlocked refresh; unofficial login | design-flaw | medium |
| [0015](../gaps/0015-credential-redaction.md) | Secrets are plain `str`; no redaction | design-flaw | medium |
| [0016](../gaps/0016-timestamp-normalisation.md) | Naive datetimes and mixed IST/UTC | design-flaw | medium |
| [0017](../gaps/0017-tick-stream-resilience.md) | Tick streaming lacks reconnect/resubscribe/backpressure | design-flaw | medium |
| [0018](../gaps/0018-proactive-rate-limiting.md) | Rate limiting reactive only, not per API key | design-flaw | medium |

Plan-only items (no standalone gap doc):
- R1 — Shared contract suite, live-test gating and CI wheel install: `tests/` holds seven near-identical `test_<broker>.py` and one `tests/fixtures/canonical_replay.json`; no parametrized cross-broker class (only `tests/test_registry.py:48`, `tests/test_config.py:30` parametrize); no `live`/`integration` marker (`pyproject.toml:46-48` has no `markers`); `.github/workflows` CI installs `pydantic ruff mypy pytest` only, so the wheel contract is never exercised; `scripts/fuzz_parse.py` is not in CI.
- R2 — Boilerplate duplication beyond root 0019 P2.4: `_split_instrument` copies (`tantra_adapters/zerodha.py:84-88`, `angelone.py:215-218`, `kotak.py:205-208`, `iifl.py:209-212`, variant `dhan.py:91-98`); `_headers()`/`_ws_headers` pairs; inline `order_type` dicts (`zerodha.py:131-136`, `dhan.py:150-155`, `upstox.py:121-126`, `angelone.py:141-146`); repeated fabricated-`Order` cancel blocks; `BrokerApiError` defined at the bottom of `tantra_adapters/common/base.py:126` and imported lazily inside `auth.py` functions (circular-import workaround, `auth.py:75,113,152`).

## 2. Component Specifications & Phases

### Phase A — Safe order path (quick, low risk)
1. Gap 0011: `live=True`/`TANTRA_ALLOW_LIVE_PYTHON_ORDERS=1` gate in `BaseRestAdapter` order wrappers; WARNING banner.
2. ~~Gap 0008~~ (closed 2026-11-25): `idempotent` flag on transport requests; no resend of `POST` after bytes sent and no 401 replay for orders; `AmbiguousOrderError`; map `client_order_id`/`tag` per broker.
3. ~~Gap 0013~~ (closed `64cf83f`; cancel re-fetches the order instead of a `CancelAck`): `require()` helper in `common/parse.py`; remove price/qty/balance `get(..., 0)` defaults; `CancelAck`.
4. Gap 0015: `SecretStr` fields, redacted `SessionState` repr, scrubbed exception details, credential-file permission check.
5. Gap 0016: single `parse_ts(value, naive_tz=IST)` and `today_ist()` with injected clock.

**Gate**: `ruff check .`, `ruff format --check .`, `mypy --strict`, `pytest -q tests`.

### Phase B — Contract conformance and de-duplication
1. R1: `tests/contract/` abstract suite parametrized over the 7 brokers (place/cancel/positions/margin/bars shape, tag present, no float); recorded fixtures under `tests/fixtures/<broker>/`; `@pytest.mark.live` skipped unless `TANTRA_LIVE_TESTS=1`; CI installs the built `tantra` wheel and runs registry conformance.
2. Gap 0009: async `Adapter` wrappers or deprecation; remove `tantra_adapters/registry.py::load_adapters`; use or drop the `tantra` dependency.
3. Gap 0010: consume Rust golden mapping vectors (`tantra-exec/crates/tantra-exec-*/tests/fixtures/`); `UnsupportedOrderParameter` for unsupported combinations.
4. R2: move `BrokerApiError` to `common/errors.py`; declarative `OrderWireMap`; one `split_instrument`.
5. Gap 0012: `InstrumentResolver` Protocol backed by the `tantra-data` catalog; round-trip hypothesis test.

**Gate**: Phase A gate plus `pytest -q tests/contract`; CI job for wheel install green.

### Phase C — Runtime hardening and deployment readiness
1. Gap 0014: per-broker `session_ttl` table, single-flight refresh, `SessionExpired` for token-only brokers, wheel `TokenSession`.
2. Gap 0018: shared `RateLimiter` per `(broker, api_key)`, `proxy_url`/`source_address`, async-safe sleep.
3. Gap 0017: delete streaming and point to Rust feeds, or implement a bounded, reconnecting `websockets` transport; `streaming=False` capability until then.
4. Packaging notes: per-broker extras, unpinned/unused `tantra>=0.1.0` (`pyproject.toml:13`), sdist/wheel build in CI, version sync with `tantra` (0.1.0 hardcoded in `base.py` `User-Agent` and `pyproject.toml`); env-var config overlay beside `AdapterConfig.from_toml`.

**Gate**: Phase A gate plus fake-clock rate-limit and reconnect tests.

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
4. Python order mapping tests consume the Rust golden vectors; unsupported combinations raise typed errors.
5. No `get(..., 0)` default remains on a price, quantity or balance.
6. `repr()`/`str(exc)` of credentials, sessions and API errors contain no secrets.
7. Naive and `+05:30` timestamps yield the same UTC instant; no `date.today()` in `tantra_adapters/`.
8. Rate limiting is proactive and shared per `(broker, api_key)`; streaming either removed or reconnecting and bounded.
