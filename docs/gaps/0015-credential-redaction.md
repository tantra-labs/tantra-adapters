# 0015 — Secrets: plain `str` fields, no redaction in repr/dump or exception text

**Status**: open
**Filed**: 2026-11-23 — workspace design review (root plan 0021) · **Kind**: design-flaw · **Severity**: medium
**Plan**: [0005](../plans/0005-design-review-2026-11.md)

## What's stubbed or hardcoded

- `tantra_adapters/common/config.py:12-25` `BrokerCredentials(BaseModel)` holds `api_secret`, `totp_seed`, `password`, `access_token` as plain `str`. pydantic `repr` and `model_dump` print all of them, so a stray `logger.info(config)` or exception context leaks the TOTP seed and password. Not `SecretStr`, not zeroized; the wheel ships `tantra.adapters.secrets` (`SecretStore`, `FileSecretStore`) which is unused here.
- `tantra_adapters/common/auth.py:90` `SessionState` dataclass auto-`repr` includes `access_token` and `feed_token`.
- `tantra_adapters/common/base.py:136-137` `BrokerApiError.__init__` embeds `detail!r` of the full response body in the message; login failure bodies can echo tokens. `tantra_adapters/common/auth.py:263` `_require` also echoes `body!r` in `ValueError`.
- `tantra_adapters/common/base.py:216-227` call-summary logging redacts headers by fragment (`tantra_adapters/common/logging.py:16-23`) but not request bodies or `BrokerApiError` text.
- `from_toml` (`tantra_adapters/common/config.py:32-47`) reads credentials from files with no permission check (no 0600 enforcement).
- The `configs/*.toml` templates contain only `YOUR_*` placeholders; no secrets are committed in this repo.

## Why

Credentials in logs and tracebacks on a trading host; a leaked TOTP seed lets an attacker mint sessions indefinitely. Breaks `.agents/rules/security-and-secrets.md` §3.3 (redacted `Debug`, protected serialization).

## How to close it

1. `SecretStr` for all credential fields; redacted `__repr__` on `SessionState`.
2. Load from env or `SecretStore` (`TANTRA_<BROKER>_*`) with the TOML file as fallback only.
3. Scrub `detail` through the `redact_*` helpers before embedding in `BrokerApiError` and `_require`.
4. Reject group/world-readable credential files in `from_toml`.

**Verification**: tests assert `repr()`, `str(exc)` and `model_dump()` contain no seed, password or token; permission-check test with a 0644 temp file. Gates: `ruff check .`, `mypy --strict`, `pytest -q tests`.

## Related

- Root gap 0011 (credential and token leaks across Rust and Python); root gap 0028 (configuration contract and env prefixes).
- Root plan 0019 P2.5 (`FileSecretStore.rotate_key`) only.
