"""Instrument resolution Protocol and canonical<->broker symbol mapping (gap 0012).

Prevents raw broker tokens/segments (``NSE_EQ``, ``NSE_EQ|INE...``, numeric Kite
tokens) from leaking across the Anti-Corruption Layer.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable

from tantra_adapters.common.parse import InstrumentNotFound, split_instrument

_SEGMENT_TO_CANONICAL_EXCHANGE: dict[str, str] = {
    "NSE": "NSE",
    "NSE_EQ": "NSE",
    "NSE_CM": "NSE",
    "BSE": "BSE",
    "BSE_EQ": "BSE",
    "BSE_CM": "BSE",
    "NFO": "NFO",
    "NSE_FNO": "NFO",
    "NSE_FO": "NFO",
    "BFO": "BFO",
    "BSE_FO": "BFO",
    "MCX": "MCX",
    "MCX_COMM": "MCX",
    "MCX_FO": "MCX",
    "CDS": "CDS",
    "NSE_CUR": "CDS",
    "NSE_CURRENCY": "CDS",
    "NCD_FO": "CDS",
}

_BROKER_EXCHANGE_SEGMENTS: dict[str, dict[str, str]] = {
    "dhan": {
        "NSE": "NSE_EQ",
        "BSE": "BSE_EQ",
        "NFO": "NSE_FNO",
        "MCX": "MCX_COMM",
        "CDS": "NSE_CURRENCY",
    },
    "upstox": {
        "NSE": "NSE_EQ",
        "BSE": "BSE_EQ",
        "NFO": "NSE_FO",
        "MCX": "MCX_FO",
        "CDS": "NCD_FO",
    },
}


@dataclass(frozen=True, slots=True)
class BrokerInstrument:
    """Resolved broker-wire identity for one canonical ``EXCHANGE:SYMBOL``."""

    canonical: str
    exchange: str
    symbol: str
    broker_token: str
    exchange_segment: str
    isin: str | None = None


@runtime_checkable
class InstrumentResolver(Protocol):
    """Translates between canonical ``EXCHANGE:SYMBOL`` and broker wire identifiers."""

    def to_wire(self, canonical: str, broker: str) -> BrokerInstrument:
        """Resolve a canonical ``EXCHANGE:SYMBOL`` into a broker-specific wire identity."""
        ...

    def to_canonical(
        self,
        broker: str,
        *,
        exchange_segment: str = "",
        symbol: str = "",
        broker_token: str = "",
    ) -> str:
        """Translate broker-wire symbol/segment/token fields back into ``EXCHANGE:SYMBOL``."""
        ...


class CatalogInstrumentResolver:
    """Catalog-backed :class:`InstrumentResolver` using tantra-data instrument master rows.

    When ``strict=True``, uncatalogued instruments raise :class:`InstrumentNotFound`.
    When ``strict=False`` (default for offline mock compatibility), registered catalog
    entries take priority and unregistered instruments normalize deterministically via
    exchange segment canonicalization.
    """

    def __init__(
        self,
        records: Iterable[BrokerInstrument] = (),
        *,
        broker_tokens: Mapping[tuple[str, str], BrokerInstrument] | None = None,
        strict: bool = False,
    ) -> None:
        self._strict = strict
        self._by_canonical: dict[tuple[str, str], BrokerInstrument] = {}
        self._by_token: dict[tuple[str, str], str] = {}
        self._generic_by_canonical: dict[str, BrokerInstrument] = {}
        for rec in records:
            self._generic_by_canonical[rec.canonical] = rec
            if rec.broker_token:
                self._by_token[("*", rec.broker_token)] = rec.canonical
            if rec.isin:
                upstox_seg = _BROKER_EXCHANGE_SEGMENTS["upstox"].get(rec.exchange, rec.exchange)
                self._by_token.setdefault(("upstox", f"{upstox_seg}|{rec.isin}"), rec.canonical)
                self._by_token.setdefault(("*", rec.isin), rec.canonical)
        if broker_tokens:
            for (broker, canonical), rec in broker_tokens.items():
                key = broker.lower()
                self._by_canonical[(key, canonical)] = rec
                if rec.broker_token:
                    self._by_token[(key, rec.broker_token)] = canonical

    @classmethod
    def from_data_catalog(
        cls,
        data_root: str | Path,
        *,
        strict: bool = False,
    ) -> CatalogInstrumentResolver:
        """Load instrument definitions from a ``tantra-data`` Lakehouse catalog root."""
        root = Path(data_root)
        candidates = [
            root / "catalog" / "instruments" / "instruments.parquet",
            root / "reference" / "instruments" / "instruments.parquet",
            root / "catalog" / "instruments.parquet",
        ]
        pq_path = next((p for p in candidates if p.exists()), None)
        if pq_path is None:
            return cls((), strict=strict)
        import pyarrow.parquet as pq

        table = pq.read_table(pq_path)
        cols = set(table.column_names)
        records: list[BrokerInstrument] = []
        for idx in range(table.num_rows):
            sym = str(table["symbol"][idx].as_py() or "").strip()
            exch = (
                str(table["exchange"][idx].as_py() or "NSE").strip().upper()
                if "exchange" in cols
                else "NSE"
            )
            isin = str(table["isin"][idx].as_py() or "").strip() if "isin" in cols else None
            canonical = f"{exch}:{sym}" if ":" not in sym else sym
            token = (
                str(table["broker_token"][idx].as_py() or "")
                if "broker_token" in cols
                else (isin or sym)
            )
            records.append(
                BrokerInstrument(
                    canonical=canonical,
                    exchange=exch,
                    symbol=sym,
                    broker_token=token,
                    exchange_segment=exch,
                    isin=isin or None,
                )
            )
        return cls(records, strict=strict)

    def to_wire(self, canonical: str, broker: str) -> BrokerInstrument:
        broker_key = broker.lower()
        exchange, symbol = split_instrument(canonical)
        norm_canonical = f"{exchange}:{symbol}"
        explicit = self._by_canonical.get((broker_key, norm_canonical))
        if explicit is not None:
            return explicit
        generic = self._generic_by_canonical.get(norm_canonical)
        seg = _BROKER_EXCHANGE_SEGMENTS.get(broker_key, {}).get(exchange, exchange)
        if generic is not None:
            token = generic.broker_token or symbol
            if broker_key == "upstox" and generic.isin:
                token = f"{seg}|{generic.isin}"
            return BrokerInstrument(
                canonical=norm_canonical,
                exchange=exchange,
                symbol=symbol,
                broker_token=token,
                exchange_segment=seg,
                isin=generic.isin,
            )
        if self._strict:
            raise InstrumentNotFound(norm_canonical)
        token = f"{seg}|{symbol}" if broker_key == "upstox" and "|" not in symbol else symbol
        if broker_key == "upstox":
            # Preserve EXCH:SYMBOL for existing offline mocks when no ISIN is catalogued
            token = norm_canonical
        return BrokerInstrument(
            canonical=norm_canonical,
            exchange=exchange,
            symbol=symbol,
            broker_token=token,
            exchange_segment=seg,
            isin=None,
        )

    def to_canonical(
        self,
        broker: str,
        *,
        exchange_segment: str = "",
        symbol: str = "",
        broker_token: str = "",
    ) -> str:
        broker_key = broker.lower()
        if broker_token:
            found = self._by_token.get((broker_key, broker_token)) or self._by_token.get(
                ("*", broker_token)
            )
            if found is not None:
                return found
            if "|" in broker_token:
                raw_seg, raw_sym = broker_token.split("|", maxsplit=1)
                exch = _SEGMENT_TO_CANONICAL_EXCHANGE.get(raw_seg.upper(), raw_seg.upper())
                if not exchange_segment:
                    exchange_segment = exch
                if not symbol:
                    symbol = raw_sym
        if ":" in symbol and not exchange_segment:
            exch, sym = split_instrument(symbol)
            return f"{_SEGMENT_TO_CANONICAL_EXCHANGE.get(exch, exch)}:{sym}"
        seg_key = exchange_segment.strip().upper()
        norm_exch = _SEGMENT_TO_CANONICAL_EXCHANGE.get(seg_key, seg_key)
        clean_sym = symbol.strip()
        if ":" in clean_sym:
            raw_e, clean_sym = split_instrument(clean_sym)
            if not norm_exch:
                norm_exch = _SEGMENT_TO_CANONICAL_EXCHANGE.get(raw_e, raw_e)
        if not norm_exch or not clean_sym:
            if self._strict:
                raise InstrumentNotFound(broker_token or symbol or exchange_segment)
            if clean_sym:
                return clean_sym
            return ""
        return f"{norm_exch}:{clean_sym}"


__all__ = [
    "BrokerInstrument",
    "CatalogInstrumentResolver",
    "InstrumentResolver",
]
