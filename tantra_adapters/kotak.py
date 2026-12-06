"""Kotak Neo REST adapter."""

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

_KOTAK_WIRE_MAP = OrderWireMap(
    broker="kotak",
    order_types={
        OrderType.LIMIT: "L",
        OrderType.MARKET: "MKT",
        OrderType.STOP_LIMIT: "SL",
        OrderType.STOP_MARKET: "SL-M",
    },
    products={
        ProductType.DELIVERY: "C",
        ProductType.INTRADAY: "M",
        ProductType.MARGIN: "M",
    },
    time_in_force={
        TimeInForce.DAY: "DAY",
        TimeInForce.IOC: "IOC",
    },
)


def _kotak_interval(interval: str) -> str:
    """Map a canonical interval string to a Kotak historical interval code."""
    return {
        "1m": "1m",
        "5m": "5m",
        "15m": "15m",
        "30m": "30m",
        "60m": "60m",
        "1D": "1D",
        "1d": "1D",
    }.get(interval, interval)


class KotakAdapter(BaseRestAdapter):
    """REST adapter for the Kotak Securities Neo API."""

    default_base_url = "https://gw-napi.kotaksecurities.com/Orders/1.0"
    ws_url = "wss://gw-napi.kotaksecurities.com/marketdata/1.0/stream"

    def _ws_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.credentials.access_token.get_secret_value()}"}

    def _subscribe_channels(self, instruments: list[str]) -> list[str]:
        return [self.resolver.to_wire(inst, "kotak").broker_token for inst in instruments]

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
        return headers

    def get_quote(self, instrument: str) -> Quote:
        wire = self.resolver.to_wire(instrument, "kotak")
        body = self._get(
            "/marketdata/v1/quote/ltp",
            params={"exchange": wire.exchange, "tradingsymbol": wire.symbol},
        )
        data = body.get("data") if isinstance(body, dict) else None
        if not isinstance(data, dict) or not data:
            raise InstrumentNotFound(instrument)
        last = require_decimal(data, "ltp", context=f"get_quote {instrument}")
        return Quote(instrument=wire.canonical, last_price=last)

    def get_bars(self, instrument: str, interval: str = "1D", days: int = 100) -> list[Bar]:
        """Fetch historical OHLCV candles from Kotak's market-data history API."""
        wire = self.resolver.to_wire(instrument, "kotak")
        from_date, to_date = self._bars_range(days)
        body = self._get(
            "/marketdata/v1/historical",
            params={
                "exchange": wire.exchange,
                "tradingsymbol": wire.symbol,
                "interval": _kotak_interval(interval),
                "from": from_date,
                "to": to_date,
            },
        )
        bars: list[Bar] = []
        for candle in require_list(body, "data", context="get_bars"):
            raw_ts = candle.get("date") or candle.get("timestamp")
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
        wire_tag = encode_order_tag(request, max_len=20, alphanumeric_only=True)
        wire = self.resolver.to_wire(request.instrument, "kotak")
        payload = {
            "exchange": wire.exchange,
            "tradingSymbol": wire.symbol,
            "transactionType": "BUY" if request.side is OrderSide.BUY else "SELL",
            "orderType": _KOTAK_WIRE_MAP.map_order_type(request.order_type),
            "productType": _KOTAK_WIRE_MAP.map_product(request.product_type),
            "validity": _KOTAK_WIRE_MAP.map_tif(request.time_in_force),
            "quantity": str(request.quantity),
            "price": str(request.limit_price or 0),
            "triggerPrice": str(request.trigger_price or 0),
            "tag": wire_tag,
        }
        body = self._place_order_post(
            "/orders/place",
            payload,
            client_order_id=request.client_order_id or wire_tag,
            tag=wire_tag,
        )
        order_id = (body.get("data") or {}).get("orderid")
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
            price_raw = item.get("averagePrice") or item.get("price")
            price = as_decimal(price_raw) if price_raw not in (None, "", 0, "0") else None
            meta: dict[str, object] = {}
            if item.get("tag") is not None:
                meta["tag"] = str(item["tag"])
            context = "get_orders"
            raw_side = str(require(item, "transactionType", context=context)).upper()
            if raw_side not in ("BUY", "SELL"):
                raise ValueError(f"{context}: unknown transactionType {raw_side!r}")
            side = OrderSide.BUY if raw_side == "BUY" else OrderSide.SELL
            instrument = self.resolver.to_canonical(
                "kotak",
                exchange_segment=str(item.get("exchange", "")),
                symbol=str(item.get("tradingSymbol", "")),
            )
            orders.append(
                Order(
                    order_id=str(require(item, "orderid", "orderId", context=context)),
                    instrument=instrument,
                    side=side,
                    quantity=require_decimal(item, "quantity", context=context),
                    filled_quantity=require_decimal(
                        item, "filledQty", "filledQuantity", context=context
                    ),
                    price=price,
                    status=normalize_order_status(item.get("status")),
                    meta=meta,
                )
            )
        return orders

    def cancel_order(self, order_id: str) -> Order:
        body = self._delete(f"/orders/cancel/{order_id}")
        data = body.get("data") if isinstance(body, dict) else None
        echoed = data.get("orderid") if isinstance(data, dict) else None
        return self._refetch_order(order_id, echoed)

    def get_positions(self) -> list[Position]:
        body = self._get("/positions")
        positions: list[Position] = []
        for item in require_list(body, "data", context="get_positions"):
            instrument = self.resolver.to_canonical(
                "kotak",
                exchange_segment=str(item.get("exchange", "")),
                symbol=str(item.get("tradingSymbol", "")),
            )
            positions.append(
                Position(
                    instrument=instrument,
                    quantity=require_decimal(item, "netQuantity", context="get_positions"),
                    average_price=require_decimal(item, "averagePrice", context="get_positions"),
                    unrealised_pnl=optional_decimal(item, "unrealizedMTOM"),
                )
            )
        return positions

    def get_margin(self) -> Margin:
        body = self._get("/funds/balance")
        data = require_mapping(body, "data", context="get_margin")
        available = require_decimal(data, "availableBalance", context="get_margin")
        used = require_decimal(data, "utilizedBalance", context="get_margin")
        return Margin(available=available, used=used, total=available + used)
