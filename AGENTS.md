# tantra-adapters (L6)
Broker REST/WS Python adapters (Zerodha Kite, Upstox, Angel One, Dhan): normalise responses into canonical types (`Bar`, `Order`, `Position`, `Margin`), headless TOTP auth, paper-trading mocks with recorded fixtures for deterministic CI. Check `.agents/HANDOFF.md` for pending migrations.

## Invariants
- Raw broker symbols never leave the adapter (anti-corruption layer).
- `decimal.Decimal` for all financial values; PEP 621 `pyproject.toml`; strict typing.
- Tests only in `tests/` (e.g. `tests/test_dhan.py`).

## Required skills & rules
- Skills: `simplify`, `code-review` (reviewer pass after non-trivial implementation).
- Rules (auto-load on matching files): testing-and-verification, coding-and-ddd (Decimal from strings, never floats), interface-first-and-modularity, security-and-secrets (credentials/TOTP never logged); plus gap-tracking/handoff-hygiene when touching `docs/{gaps,plans}` or `.agents/HANDOFF.md`.

## Verify
`ruff check . && ruff format --check . && mypy --strict && pytest -v`
