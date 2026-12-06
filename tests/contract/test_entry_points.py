"""Entry-point plugin and wheel Adapter contract conformance tests (gap 0009, 0019)."""

from __future__ import annotations

import asyncio
from importlib.metadata import entry_points

import pytest
from tantra.adapters.base import Adapter
from tantra.adapters.contract import verify_adapter_contract
from tantra.adapters.models import RunMode
from tantra.adapters.registry import AdapterRegistry

from tantra_adapters.common.config import AdapterConfig
from tantra_adapters.registry import BROKER_ADAPTERS, create_adapter, register_builtin_adapters

BROKERS = ("dhan", "zerodha", "angelone", "upstox", "fyers", "kotak", "iifl")


def test_metadata_entry_points_resolve_to_wheel_adapter_subclasses() -> None:
    eps = entry_points(group="tantra.adapters")
    by_name = {ep.name: ep for ep in eps}
    assert set(BROKERS).issubset(set(by_name))
    for name in BROKERS:
        cls = by_name[name].load()
        assert isinstance(cls, type) and issubclass(cls, Adapter)


@pytest.mark.parametrize("name", BROKERS)
def test_registry_create_returns_valid_adapter_with_matching_name(name: str) -> None:
    registry = AdapterRegistry()
    register_builtin_adapters(registry)
    adapter = registry.create(name)
    assert isinstance(adapter, Adapter)
    assert adapter.name == name
    assert adapter.capabilities().name == name


@pytest.mark.parametrize("name", BROKERS)
def test_create_adapter_paper_mode_passes_shared_wheel_contract(name: str) -> None:
    adapter = create_adapter(name, config=AdapterConfig(broker=name, paper=True))
    assert isinstance(adapter, Adapter)

    async def _run() -> None:
        session = await adapter.connect()
        try:
            assert session.mode is RunMode.PAPER
        finally:
            await adapter.disconnect()
        await verify_adapter_contract(adapter)

    asyncio.run(_run())


def test_builtin_rest_broker_map_matches_wheel_ports() -> None:
    assert set(BROKER_ADAPTERS) == set(BROKERS)
