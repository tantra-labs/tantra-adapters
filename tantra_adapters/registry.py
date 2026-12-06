"""Adapter registry: delegates discovery and instantiation to the ``tantra`` wheel."""

from __future__ import annotations

from typing import Any

from tantra.adapters.base import Adapter
from tantra.adapters.registry import AdapterRegistry, default_registry

from tantra_adapters.angelone import AngelOneAdapter
from tantra_adapters.common.base import BaseRestAdapter
from tantra_adapters.common.config import AdapterConfig
from tantra_adapters.dhan import DhanAdapter
from tantra_adapters.fyers import FyersAdapter
from tantra_adapters.iifl import IIFLAdapter
from tantra_adapters.kotak import KotakAdapter
from tantra_adapters.upstox import UpstoxAdapter
from tantra_adapters.wheel_adapter import PORT_ADAPTERS
from tantra_adapters.zerodha import ZerodhaAdapter

BROKER_ADAPTERS: dict[str, type[BaseRestAdapter]] = {
    "dhan": DhanAdapter,
    "zerodha": ZerodhaAdapter,
    "angelone": AngelOneAdapter,
    "upstox": UpstoxAdapter,
    "fyers": FyersAdapter,
    "kotak": KotakAdapter,
    "iifl": IIFLAdapter,
}


def register_builtin_adapters(
    registry: AdapterRegistry | None = None,
    *,
    replace: bool = True,
) -> AdapterRegistry:
    """Register all seven built-in wheel ``Adapter`` factories on ``registry``."""
    target = registry if registry is not None else default_registry()
    for name, factory in PORT_ADAPTERS.items():
        target.register(name, factory, replace=replace)
    return target


def create_adapter(
    name: str,
    *,
    config: AdapterConfig | None = None,
    paper: bool | None = None,
    registry: AdapterRegistry | None = None,
    **kwargs: Any,
) -> Adapter:
    """Resolve and build an ``Adapter`` from the wheel registry, honouring ``paper=True``."""
    target = registry if registry is not None else default_registry()
    if name not in target.available():
        register_builtin_adapters(target, replace=False)
    eff_paper = bool(
        paper if paper is not None else (config.paper if config is not None else False)
    )
    return target.create(name, config=config, paper=eff_paper, **kwargs)


__all__ = [
    "BROKER_ADAPTERS",
    "PORT_ADAPTERS",
    "create_adapter",
    "register_builtin_adapters",
]
