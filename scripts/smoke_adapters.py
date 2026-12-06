#!/usr/bin/env python3
"""Smoke-run every broker adapter through the wheel ``AdapterRegistry``."""

from __future__ import annotations

import asyncio

from tantra.adapters.registry import AdapterRegistry

from tantra_adapters.common.transport import MockTransport
from tantra_adapters.registry import register_builtin_adapters


async def _smoke_async() -> int:
    registry = AdapterRegistry()
    register_builtin_adapters(registry)
    failures = 0
    for name in registry.available():
        adapter = registry.create(name, transport=MockTransport())
        try:
            await adapter.connect()
            await adapter.disconnect()
            print(f"ok: {name} ({type(adapter).__name__})")
        except Exception as exc:
            failures += 1
            print(f"FAIL: {name}: {exc}")
    return failures


def smoke() -> int:
    return asyncio.run(_smoke_async())


if __name__ == "__main__":
    raise SystemExit(smoke())
