# 0019 — `paper` config flag is advisory; `tantra-examples` gate not pointed at the adapter-side gate

**Status**: open
**Filed**: 2026-12-03 — residual of closed gap 0011 (root gap 0013) · **Kind**: residual · **Severity**: medium

## What's stubbed or hardcoded

- The `paper` flag in adapter config is advisory: the registry builds no adapter from a `paper=True` config, so the flag has no effect.
- `tantra-examples` `require_paper_adapter` keeps its own environment-variable check instead of relying on the adapter-side `LiveOrdersDisabled` gate (`BaseRestAdapter`, `5d2070e`).

## Why

Two independent live-order switches can drift; an advisory flag suggests protection that does not exist.

## How to close it

1. `tantra-examples` passes `allow_live` explicitly when constructing adapters and drops its own env var.
2. Either make the registry honour `paper=True` (build the paper adapter) or delete the flag from the config schema and templates.
