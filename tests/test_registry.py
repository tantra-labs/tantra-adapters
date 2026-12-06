"""Adapter registry: wheel Adapter conformance and entry-point declarations."""

from __future__ import annotations

import asyncio
import tomllib
from pathlib import Path

import pytest
from tantra.adapters.base import Adapter
from tantra.adapters.models import RunMode
from tantra.adapters.registry import AdapterRegistry

from tantra_adapters.common.config import AdapterConfig
from tantra_adapters.dhan import DhanAdapter
from tantra_adapters.registry import (
    BROKER_ADAPTERS,
    PORT_ADAPTERS,
    create_adapter,
    register_builtin_adapters,
)

BROKERS = ("dhan", "zerodha", "angelone", "upstox", "fyers", "kotak", "iifl")


def test_registry_exposes_all_brokers() -> None:
    assert set(BROKER_ADAPTERS) == set(BROKERS)
    assert set(PORT_ADAPTERS) == set(BROKERS)


def test_register_builtin_adapters_satisfies_wheel_contract() -> None:
    registry = AdapterRegistry()
    register_builtin_adapters(registry)
    assert set(registry.available()) >= set(BROKERS)
    for name in BROKERS:
        adapter = registry.create(name)
        assert isinstance(adapter, Adapter)
        assert adapter.name == name
        assert adapter.capabilities().name == name


def test_create_adapter_honours_paper_flag() -> None:
    adapter = create_adapter("zerodha", config=AdapterConfig(broker="zerodha", paper=True))
    assert isinstance(adapter, Adapter)
    session = asyncio.run(adapter.connect())
    assert session.mode is RunMode.PAPER
    asyncio.run(adapter.disconnect())


def test_pyproject_declares_all_entry_points() -> None:
    pyproject = tomllib.loads(
        (Path(__file__).resolve().parent.parent / "pyproject.toml").read_text()
    )
    entry_points = pyproject["project"]["entry-points"]["tantra.adapters"]
    assert set(entry_points) == set(BROKERS)
    for name in BROKERS:
        assert entry_points[name].startswith("tantra_adapters.wheel_adapter:")


def test_dhan_adapter_importable() -> None:
    assert DhanAdapter.default_base_url == "https://api.dhan.co"


def test_registry_types_are_subclasses_of_base_adapter() -> None:
    from tantra_adapters.common.base import BaseRestAdapter

    for adapter_type in BROKER_ADAPTERS.values():
        assert issubclass(adapter_type, BaseRestAdapter)


@pytest.mark.parametrize("name", BROKERS)
def test_every_adapter_builds_with_mock_transport(name: str) -> None:
    from tantra_adapters.common.transport import MockTransport

    adapter_type = BROKER_ADAPTERS[name]
    adapter = adapter_type(transport=MockTransport())
    adapter.connect()
    adapter.disconnect()
