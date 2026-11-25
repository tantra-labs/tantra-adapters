"""Order idempotency tags, ambiguity errors, and order-book reconciliation helpers."""

from __future__ import annotations

import base64
import hashlib
import uuid

from tantra_adapters.common.models import OrderRequest, OrderStatus

WIRE_TAG_FULL_LEN = 26
WIRE_TAG_SHORT_LEN = 20
_BASE32_ALPHABET = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZ234567")


class AmbiguousOrderError(RuntimeError):
    """Raised when a non-idempotent order request fails with an unknown outcome.

    Re-sending automatically could create a duplicate live order; callers must
    reconcile against the broker order book via :meth:`find_order_by_client_id`
    or :meth:`reconcile_order`.
    """

    def __init__(
        self,
        client_order_id: str,
        tag: str | None = None,
        message: str = "",
        cause: BaseException | None = None,
    ) -> None:
        self.client_order_id = client_order_id
        self.tag = tag
        self.cause = cause
        detail = message or (str(cause) if cause is not None else "unknown post-send outcome")
        super().__init__(
            f"ambiguous order outcome (client_order_id={client_order_id!r}, tag={tag!r}): {detail}"
        )


def _uuid_bytes(value: str) -> bytes | None:
    try:
        return uuid.UUID(value).bytes
    except (ValueError, AttributeError, TypeError):
        return None


def _base32_nopad(raw: bytes) -> str:
    return base64.b32encode(raw).decode("ascii").rstrip("=")


def encode_order_tag(
    request_or_id: OrderRequest | str,
    *,
    max_len: int | None = None,
    alphanumeric_only: bool = False,
) -> str:
    """Encode an ``OrderRequest`` or correlation identifier into a broker wire tag.

    UUID ``client_order_id`` values use RFC 4648 uppercase Base32 matching Rust
    ``tantra_exec_core::OrderTag`` golden vectors (20-char 96-bit prefix when
    ``max_len < 26``, 26-char 128-bit full form otherwise). Fails closed with
    ``ValueError`` when both ``client_order_id`` and ``tag`` are absent/empty.
    """
    if isinstance(request_or_id, OrderRequest):
        client_id = (request_or_id.client_order_id or "").strip()
        explicit_tag = (request_or_id.tag or "").strip()
        raw = client_id or explicit_tag
    else:
        raw = request_or_id.strip()

    if not raw:
        raise ValueError("place_order requires a non-empty client_order_id or tag")

    raw_bytes = _uuid_bytes(raw)
    if raw_bytes is not None:
        if max_len is not None and max_len < WIRE_TAG_FULL_LEN:
            if max_len < WIRE_TAG_SHORT_LEN:
                digest = hashlib.sha256(raw_bytes).digest()
                return _base32_nopad(digest)[:max_len]
            return _base32_nopad(raw_bytes[:12])
        return _base32_nopad(raw_bytes)

    needs_sanitize = (alphanumeric_only and not raw.isalnum()) or (
        max_len is not None and len(raw) > max_len
    )
    if needs_sanitize:
        digest = hashlib.sha256(raw.encode("utf-8")).digest()
        limit = max_len if max_len is not None else WIRE_TAG_SHORT_LEN
        return _base32_nopad(digest)[:limit]
    return raw


def decode_uuid_tag(wire_tag: str) -> str | None:
    """Decode a 26-char RFC 4648 Base32 wire tag back into a canonical UUID string."""
    candidate = wire_tag.strip().upper()
    if len(candidate) != WIRE_TAG_FULL_LEN or any(ch not in _BASE32_ALPHABET for ch in candidate):
        return None
    try:
        raw = base64.b32decode(candidate + "======")
    except ValueError:
        return None
    if len(raw) != 16:
        return None
    return str(uuid.UUID(bytes=raw))


def tag_matches_client_order_id(
    wire_tag: str | None,
    client_order_id: str,
    *,
    max_len: int | None = None,
    alphanumeric_only: bool = False,
) -> bool:
    """Return True if a broker wire tag matches ``client_order_id`` (full, 20-char, or exact)."""
    if not wire_tag or not client_order_id:
        return False
    tag_clean = wire_tag.strip()
    cid_clean = client_order_id.strip()
    if not tag_clean or not cid_clean:
        return False
    if tag_clean == cid_clean:
        return True
    encoded = encode_order_tag(cid_clean, max_len=max_len, alphanumeric_only=alphanumeric_only)
    if tag_clean == encoded or tag_clean.upper() == encoded.upper():
        return True
    raw_bytes = _uuid_bytes(cid_clean)
    if raw_bytes is not None:
        tag_upper = tag_clean.upper()
        return tag_upper in (_base32_nopad(raw_bytes), _base32_nopad(raw_bytes[:12]))
    return False


def normalize_order_status(raw: object) -> OrderStatus:
    """Map heterogeneous broker order-book statuses onto canonical :class:`OrderStatus`."""
    text = str(raw or "").strip().lower()
    if text in {"complete", "filled", "traded", "executed", "2"}:
        return OrderStatus.COMPLETE
    if text in {"partially_filled", "partial", "partially traded", "5"}:
        return OrderStatus.PARTIALLY_FILLED
    if text in {"cancelled", "canceled", "4"}:
        return OrderStatus.CANCELLED
    if text in {"rejected", "failed", "1"}:
        return OrderStatus.REJECTED
    if text in {"open", "pending", "new", "transit", "6"}:
        return OrderStatus.OPEN if text in {"open", "new", "6"} else OrderStatus.PENDING
    if "partial" in text:
        return OrderStatus.PARTIALLY_FILLED
    if "complete" in text or "fill" in text or "trad" in text:
        return OrderStatus.COMPLETE
    if "cancel" in text:
        return OrderStatus.CANCELLED
    if "reject" in text:
        return OrderStatus.REJECTED
    if "open" in text:
        return OrderStatus.OPEN
    return OrderStatus.PENDING
