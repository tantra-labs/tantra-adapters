"""Suite-wide fixtures."""

from __future__ import annotations

import pytest

from tantra_adapters.common.live_gate import ALLOW_LIVE_ENV


@pytest.fixture(autouse=True)
def _allow_live_python_orders(monkeypatch: pytest.MonkeyPatch) -> None:
    # Existing adapter tests drive place/cancel through MockTransport; the live-order
    # gate (root gap 0013) is exercised explicitly in test_live_gate.py, which removes this.
    monkeypatch.setenv(ALLOW_LIVE_ENV, "1")
