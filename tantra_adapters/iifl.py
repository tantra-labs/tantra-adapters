"""IIFL (Trade Smart) REST adapter."""

from __future__ import annotations

from decimal import Decimal

from tantra_adapters.common.base import BaseRestAdapter
from tantra_adapters.common.idempotency import encode_order_tag, normalize_order_status
from tantra_adapters.common.models import (
    Bar,
    Margin,
    Order,
    OrderRequest,
    OrderSide,
    OrderStatus,
    OrderType,
    OrderWireMap,
    Position,
    ProductType,
    Quote,
    Tick,
    TimeInForce,
    client_order_id_meta,
)
from tantra_adapters.common.parse import (
    InstrumentNotFound,
    as_decimal,
    instrument_for_symbol,
    json_frame,
    optional_decimal,
    optional_int,
    parse_ts,
    require,
    require_decimal,
    require_list,
    require_mapping,
)

_IIFL_WIRE_MAP = OrderWireMap(
    broker="iifl",
    order_types={
        OrderType.LIMIT: "LIMIT",
        OrderType.MARKET: "MARKET",
        OrderType.STOP_LIMIT: "STOP_LIMIT",
        OrderType.STOP_MARKET: "STOP_LOSS_MARKET",
    },
    products={
        ProductType.DELIVERY: "DELIVERY",
        ProductType.INTRADAY: "INTRADAY",
        ProductType.MARGIN: "MARGIN",
    },
    time_in_force={
        TimeInForce.DAY: "DAY",
        TimeInForce.IOC: "IOC",
    },
)


def _iifl_interval(interval: str) -> str:
    """Map a canonical interval string to an IIFL historical interval code."""
    return {
        "1m": "1m",
        "5m": "5m",
        "15m": "15m",
        "30m": "30m",
        "60m": "60m",
        "1D": "1d",
        "1d": "1d",
    }.get(interval, interval)


class IIFLAdapter(BaseRestAdapter):
    """REST adapter for the IIFL Markets / Trade Smart API."""

    default_base_url = "https://tools.iiflsec.com/a/equities/1.0"
    ws_url = "wss://tools.iiflsec.com/a/equities/1.0/stream"

    def _ws_headers(self) -> dict[str, str]:
        headers = {"Authorization": f"Bearer {self.credentials.access_token.get_secret_value()}"}
        if self.credentials.api_key:
            headers["client_id"] = self.credentials.api_key
        return headers

    def _subscribe_channels(self, instruments: list[str]) -> list[str]:
        return [self.resolver.to_wire(inst, "iifl").broker_token for inst in instruments]

    def _parse_tick_frame(self, frame: str, instruments: list[str]) -> list[Tick]:
        payload = json_frame(frame)
        data = payload.get("data", payload)
        records = data if isinstance(data, list) else [data]
        ticks: list[Tick] = []
        for record in records:
            if not isinstance(record, dict):
                continue
            symbol = record.get("tradingsymbol") or record.get("symbol")
            instrument = instrument_for_symbol(symbol, instruments)
            ltp = record.get("ltp") or record.get("last_price")
            if instrument is None or ltp is None:
                continue
            raw_ts = record.get("timestamp") or record.get("ts")
            ticks.append(
                Tick(
                    instrument=instrument,
                    last_price=ltp,
                    ts=parse_ts(raw_ts) if raw_ts else None,
                    volume=record.get("volume"),
                    bid=record.get("bid"),
                    ask=record.get("ask"),
                )
            )
        return ticks

    def _headers(self) -> dict[str, str]:
        headers = super()._headers()
        if self.credentials.access_token.get_secret_value():
            headers["Authorization"] = f"Bearer {self.credentials.access_token.get_secret_value()}"
        if self.credentials.api_key:
            headers["client_id"] = self.credentials.api_key
        return headers

    def get_quote(self, instrument: str) -> Quote:
        wire = self.resolver.to_wire(instrument, "iifl")
        body = self._get(
            "/marketdata/instruments/quotes",
            params={"exchange": wire.exchange, "symbol": wire.symbol},
        )
        data = body.get("data") if isinstance(body, dict) else None
        if not isinstance(data, dict) or not data:
            raise InstrumentNotFound(instrument)
        last = require_decimal(data, "ltp", "LastTradedPrice", context=f"get_quote {instrument}")
        return Quote(instrument=wire.canonical, last_price=last)

    def get_bars(self, instrument: str, interval: str = "1d", days: int = 100) -> list[Bar]:
        """Fetch historical OHLCV candles from IIFL's market-data history API."""
        wire = self.resolver.to_wire(instrument, "iifl")
        from_date, to_date = self._bars_range(days)
        body = self._get(
            "/marketdata/instruments/historical",
            params={
                "exchange": wire.exchange,
                "symbol": wire.symbol,
                "interval": _iifl_interval(interval),
                "from": from_date,
                "to": to_date,
            },
        )
        bars: list[Bar] = []
        for candle in require_list(body, "data", context="get_bars"):
            raw_ts = candle.get("datetime") or candle.get("date") or candle.get("timestamp")
            ts = parse_ts(raw_ts) if raw_ts else None
            if ts is None:
                continue
            bars.append(
                Bar(
                    instrument=wire.canonical,
                    interval=interval,
                    ts=ts,
                    open=require_decimal(candle, "open", context="get_bars"),
                    high=require_decimal(candle, "high", context="get_bars"),
                    low=require_decimal(candle, "low", context="get_bars"),
                    close=require_decimal(candle, "close", context="get_bars"),
                    volume=optional_int(candle, "volume"),
                )
            )
        return bars[-days:] if days else bars

    def place_order(self, request: OrderRequest) -> Order:
        wire_tag = encode_order_tag(request, max_len=30, alphanumeric_only=True)
        wire = self.resolver.to_wire(request.instrument, "iifl")
        payload = {
            "exchange": wire.exchange,
            "tradingsymbol": wire.symbol,
            "transaction_type": "BUY" if request.side is OrderSide.BUY else "SELL",
            "order_type": _IIFL_WIRE_MAP.map_order_type(request.order_type),
            "product_type": _IIFL_WIRE_MAP.map_product(request.product_type),
            "validity": _IIFL_WIRE_MAP.map_tif(request.time_in_force),
            "quantity": str(request.quantity),
            "price": str(request.limit_price or 0),
            "trigger_price": str(request.trigger_price or 0),
            "orderTag": wire_tag,
        }
        body = self._place_order_post(
            "/orders/place",
            payload,
            client_order_id=request.client_order_id or wire_tag,
            tag=wire_tag,
        )
        order_id = (body.get("data") or {}).get("order_id")
        if order_id is None:
            raise ValueError(f"order submission failed: {body!r}")
        return Order(
            order_id=order_id,
            instrument=wire.canonical,
            side=request.side,
            quantity=request.quantity,
            filled_quantity=Decimal(0),
            price=request.limit_price,
            status=OrderStatus.PENDING,
            meta=client_order_id_meta(request, tag=wire_tag),
        )

    def get_orders(self) -> list[Order]:
        body = self._get("/orders")
        orders: list[Order] = []
        for item in require_list(body, "data", context="get_orders"):
            if not isinstance(item, dict):
                continue
            price_raw = item.get("average_price") or item.get("price")
            price = as_decimal(price_raw) if price_raw not in (None, "", 0, "0") else None
            meta: dict[str, object] = {}
            tag_val = item.get("orderTag") or item.get("tag")
            if tag_val is not None:
                meta["tag"] = str(tag_val)
            context = "get_orders"
            raw_side = str(require(item, "transaction_type", context=context)).upper()
            if raw_side not in ("BUY", "SELL"):
                raise ValueError(f"{context}: unknown transaction_type {raw_side!r}")
            side = OrderSide.BUY if raw_side == "BUY" else OrderSide.SELL
            instrument = self.resolver.to_canonical(
                "iifl",
                exchange_segment=str(item.get("exchange", "")),
                symbol=str(item.get("tradingsymbol", "")),
            )
            orders.append(
                Order(
                    order_id=str(require(item, "order_id", context=context)),
                    instrument=instrument,
                    side=side,
                    quantity=require_decimal(item, "quantity", context=context),
                    filled_quantity=require_decimal(item, "filled_quantity", context=context),
                    price=price,
                    status=normalize_order_status(item.get("status")),
                    meta=meta,
                )
            )
        return orders

    def cancel_order(self, order_id: str) -> Order:
        body = self._delete(f"/orders/cancel/{order_id}")
        data = body.get("data") if isinstance(body, dict) else None
        echoed = data.get("order_id") if isinstance(data, dict) else None
        return self._refetch_order(order_id, echoed)

    def get_positions(self) -> list[Position]:
        body = self._get("/portfolio/positions")
        positions: list[Position] = []
        for item in require_list(body, "data", context="get_positions"):
            instrument = self.resolver.to_canonical(
                "iifl",
                exchange_segment=str(item.get("exchange", "")),
                symbol=str(item.get("tradingsymbol", "")),
            )
            positions.append(
                Position(
                    instrument=instrument,
                    quantity=require_decimal(item, "net_quantity", context="get_positions"),
                    average_price=require_decimal(item, "average_price", context="get_positions"),
                    unrealised_pnl=optional_decimal(item, "unrealised_mtm"),
                )
            )
        return positions

    def get_margin(self) -> Margin:
        body = self._get("/portfolio/funds")
        data = require_mapping(body, "data", context="get_margin")
        available = require_decimal(data, "available_margin", context="get_margin")
        used = require_decimal(data, "utilised_margin", context="get_margin")
        return Margin(available=available, used=used, total=available + used)
