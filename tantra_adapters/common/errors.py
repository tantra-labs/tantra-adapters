"""Typed exception hierarchy for the broker ACL."""

from __future__ import annotations

from tantra_adapters.common.logging import redact_payload


class BrokerApiError(RuntimeError):
    """Raised when a broker endpoint returns an HTTP error status."""

    def __init__(self, status: int, detail: object = None) -> None:
        self.status = status
        self.detail = detail
        super().__init__(f"broker API error {status}: {redact_payload(detail)!r}")


class SessionExpired(RuntimeError):
    """Raised when a broker session/token is expired or unprovisioned for token-only brokers."""

    def __init__(self, broker: str, detail: str = "") -> None:
        self.broker = broker
        suffix = f": {detail}" if detail else ""
        super().__init__(f"session expired for broker {broker!r}{suffix}")


class UnsupportedOrderParameter(ValueError):
    """Raised when an OrderRequest parameter cannot be represented by a broker wire format."""

    def __init__(self, broker: str, parameter: str, value: object) -> None:
        self.broker = broker
        self.parameter = parameter
        self.value = value
        super().__init__(f"broker {broker!r} does not support {parameter}={value!r}")


__all__ = [
    "BrokerApiError",
    "SessionExpired",
    "UnsupportedOrderParameter",
]
