# 0009 — Entry-point plugins do not satisfy the wheel's `Adapter` contract

**Status**: open
**Filed**: 2026-11-23 — workspace design review (root plan 0021) · **Kind**: design-flaw · **Severity**: high
**Plan**: [0005](../plans/0005-design-review-2026-11.md)

## What's stubbed or hardcoded

- `pyproject.toml:25-31` registers `DhanAdapter` etc. under entry-point group `tantra.adapters`.
- `tantra-ffi/python/tantra/adapters/registry.py` `create()` raises `AdapterError` unless the factory returns an `Adapter` (ABC at `tantra-ffi/python/tantra/adapters/base.py:71`, async `connect`/`disconnect`/`capabilities`).
- `tantra_adapters/common/base.py:20` `BaseRestAdapter` is a sync, non-`Adapter` class: sync `connect()` at `tantra_adapters/common/base.py:157`, no `capabilities`, no `session()`.
- `tantra_adapters/registry.py:30-43` has a parallel `load_adapters()` that never checks the `Adapter` contract: a bare `except Exception` (`:36-38`) swallows the entry-point load error and re-imports the same target by hand, and the built-in `BROKER_ADAPTERS` map is used only when no entry point loads at all (`:41-42`). So the sync classes pass this registry and fail only in the wheel's `create()`, which records them in `discovery_errors`.
- Nothing under `tantra_adapters/` imports `tantra.adapters.*`; only `tantra_adapters/_compat.py:13` imports `tantra`. `pyproject.toml:13` depends on `tantra>=0.1.0` but it is effectively unused.

## Why

Installing `tantra-adapters` makes `tantra.adapters.AdapterRegistry.create("zerodha")` fail for every broker. Consumers (examples, runtime) fall back to ad-hoc paths, which explains the examples' entry-point-bypasses-paper-fallback failures. Breaks the interface-first rule (`.agents/rules/interface-first-and-modularity.md` §1): implementations must satisfy the port they register under.

## How to close it

1. Decide the target: thin async `Adapter` wrappers (for example `ZerodhaAdapterPort`) composing the REST classes via `asyncio.to_thread`, or deprecate the sync classes.
2. Add a shared conformance test in `tests/`: for each entry point, call `AdapterRegistry().create(name, ...)` and assert `isinstance(..., Adapter)`.
3. Delete `tantra_adapters/registry.py::load_adapters` in favour of the wheel registry.
4. Either use the `tantra` wheel dependency for real or drop it from `pyproject.toml`.

**Verification**: new `tests/contract/test_entry_points.py` parametrized over all 7 brokers; CI job installs the built wheel (see plan 0005 R1). Gates: `ruff check .`, `ruff format --check .`, `mypy --strict`, `pytest -q tests`.

## Related

- Contract owner: `tantra-ffi` (python-fallback and stub gates, `tantra-ffi/docs/gaps/0006-python-fallback-parity-vectors.md`).
- Root plan 0019 P2.5 (`discovery_errors` wiring); related but not the same defect.
- Plan 0005 R1 (shared contract suite and CI wheel install).
