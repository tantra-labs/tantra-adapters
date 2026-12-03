"""Opt-in gate for the Python live order path (root gap 0013).

Python adapters are dev/research only. Live ``place_order`` / ``cancel_order`` /
``modify_order`` calls fail closed unless the caller opts in explicitly with
``allow_live=True`` or the ``TANTRA_ALLOW_LIVE_PYTHON_ORDERS=1`` environment variable.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping

ALLOW_LIVE_ENV = "TANTRA_ALLOW_LIVE_PYTHON_ORDERS"

_log = logging.getLogger("tantra_adapters.live_gate")


class LiveOrdersDisabled(RuntimeError):
    """Raised when an order-mutating call is made without the live-order opt-in."""


def live_orders_enabled(explicit: bool | None, environ: Mapping[str, str] | None = None) -> bool:
    """Explicit ``True``/``False`` wins; ``None`` falls back to the environment flag."""
    if explicit is not None:
        return explicit
    env = os.environ if environ is None else environ
    return env.get(ALLOW_LIVE_ENV) == "1"


def guard_live_order(adapter_name: str, enabled: bool) -> None:
    """Raise :class:`LiveOrdersDisabled` unless live orders are enabled."""
    if not enabled:
        raise LiveOrdersDisabled(
            f"{adapter_name}: live order placement is disabled; pass allow_live=True or set "
            f"{ALLOW_LIVE_ENV}=1; Python adapters are dev/research only, root gap 0013"
        )


def warn_live_enabled(adapter_name: str) -> None:
    """Log a WARNING that live order placement is enabled for this adapter instance."""
    _log.warning(
        "%s: LIVE order placement enabled (Python adapters are dev/research only, root gap 0013)",
        adapter_name,
    )
