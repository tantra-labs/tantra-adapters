"""Fyers REST v3 adapter."""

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
    json_frame,
    optional_decimal,
    optional_int_value,
    parse_ts,
    require,
    require_decimal,
    require_list,
    require_mapping,
)

_FYERS_WIRE_MAP = OrderWireMap(
    broker="fyers",
    order_types={
        OrderType.LIMIT: "1",
        OrderType.MARKET: "2",
        OrderType.STOP_LIMIT: "3",
        OrderType.STOP_MARKET: "4",
    },
    products={
        ProductType.DELIVERY: "CNC",
        ProductType.INTRADAY: "INTRADAY",
        ProductType.MARGIN: "MARGIN",
    },
    time_in_force={
        TimeInForce.DAY: "DAY",
        TimeInForce.IOC: "IOC",
    },
)


def _fyers_resolution(interval: str) -> str:
    """Map a canonical interval string to a Fyers history resolution code."""
    return {
        "1m": "1",
        "5m": "5",
        "15m": "15",
        "30m": "30",
        "60m": "60",
        "1D": "D",
        "1d": "D",
    }.get(interval, interval)


class FyersAdapter(BaseRestAdapter):
    """REST adapter for the Fyers v3 API."""

    default_base_url = "https://api-t1.fyers.in/api/v3"
    ws_url = "wss://api-t1.fyers.in/v3/data/socket"

    def _ws_headers(self) -> dict[str, str]:
        return {"Authorization": f"{self.credentials.access_token.get_secret_value()}"}

    def _subscribe_channels(self, instruments: list[str]) -> list[str]:
        return [self.resolver.to_wire(inst, "fyers").canonical for inst in instruments]

    def _parse_tick_frame(self, frame: str, instruments: list[str]) -> list[Tick]:
        payload = json_frame(frame)
        data = payload.get("d", payload)
        records = data if isinstance(data, list) else [data]
        ticks: list[Tick] = []
        for record in records:
            if not isinstance(record, dict):
                continue
            symbol = record.get("symbol") or record.get("sym")
            instrument = (
                symbol
                if symbol in instruments
                else (
                    self.resolver.to_canonical(
                        "fyers", broker_token=str(symbol), symbol=str(symbol)
                    )
                    if symbol
                    else None
                )
            )
            ltp = record.get("ltp") or record.get("last_price")
            if instrument not in instruments or ltp is None:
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
            headers["Authorization"] = f"{self.credentials.access_token.get_secret_value()}"
        return headers

    def get_quote(self, instrument: str) -> Quote:
        wire = self.resolver.to_wire(instrument, "fyers")
        body = self._post("/quotes", {"symbols": wire.canonical}, idempotent=True)
        data = body.get("d") if isinstance(body, dict) else None
        if not isinstance(data, dict) or not data:
            raise InstrumentNotFound(instrument)
        last = require_decimal(data, "ltp", context=f"get_quote {instrument}")
        return Quote(instrument=wire.canonical, last_price=last)

    def get_bars(self, instrument: str, interval: str = "1D", days: int = 100) -> list[Bar]:
        """Fetch historical OHLCV candles from Fyers' history API."""
        wire = self.resolver.to_wire(instrument, "fyers")
        from_date, to_date = self._bars_range(days)
        body = self._post(
            "/history",
            {
                "symbol": wire.canonical,
                "resolution": _fyers_resolution(interval),
                "date_format": "1",
                "range_from": from_date,
                "range_to": to_date,
                "cont_flag": "1",
            },
            idempotent=True,
        )
        bars: list[Bar] = []
        bars_ctx = "get_bars"
        for candle in require_list(
            require_mapping(body, "data", context=bars_ctx), "candles", context=bars_ctx
        ):
            if not isinstance(candle, list) or len(candle) < 6:
                continue
            raw_ts, o, h, low, close, volume, *_ = candle
            ts = parse_ts(raw_ts) if raw_ts else None
            if ts is None:
                continue
            bars.append(
                Bar(
                    instrument=wire.canonical,
                    interval=interval,
                    ts=ts,
                    open=as_decimal(o),
                    high=as_decimal(h),
                    low=as_decimal(low),
                    close=as_decimal(close),
                    volume=optional_int_value(volume),
                )
            )
        return bars[-days:] if days else bars

    def place_order(self, request: OrderRequest) -> Order:
        wire_tag = encode_order_tag(request, max_len=30, alphanumeric_only=True)
        wire = self.resolver.to_wire(request.instrument, "fyers")
        payload = {
            "symbol": wire.canonical,
            "qty": str(request.quantity),
            "type": _FYERS_WIRE_MAP.map_order_type(request.order_type),
            "side": 1 if request.side is OrderSide.BUY else -1,
            "productType": _FYERS_WIRE_MAP.map_product(request.product_type),
            "limitPrice": str(request.limit_price or 0),
            "stopPrice": str(request.trigger_price or 0),
            "validity": _FYERS_WIRE_MAP.map_tif(request.time_in_force),
            "orderTag": wire_tag,
        }
        body = self._place_order_post(
            "/orders",
            payload,
            client_order_id=request.client_order_id or wire_tag,
            tag=wire_tag,
        )
        order_id = (body.get("data") or {}).get("id")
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
        raw_items = require_list(body, "orderBook", "data", context="get_orders")
        orders: list[Order] = []
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            price_raw = item.get("tradedPrice") or item.get("limitPrice") or item.get("price")
            price = as_decimal(price_raw) if price_raw not in (None, "", 0, "0") else None
            meta: dict[str, object] = {}
            tag_val = item.get("orderTag") or item.get("tag")
            if tag_val is not None:
                meta["tag"] = str(tag_val)
            context = "get_orders"
            raw_side = require(item, "side", context=context)
            if raw_side in (-1, "-1", "SELL", "sell"):
                side = OrderSide.SELL
            elif raw_side in (1, "1", "BUY", "buy"):
                side = OrderSide.BUY
            else:
                raise ValueError(f"{context}: unknown side {raw_side!r}")
            instrument = self.resolver.to_canonical(
                "fyers",
                symbol=str(item.get("symbol", "")),
            )
            orders.append(
                Order(
                    order_id=str(require(item, "id", "order_id", context=context)),
                    instrument=instrument,
                    side=side,
                    quantity=require_decimal(item, "qty", "quantity", context=context),
                    filled_quantity=require_decimal(item, "filledQty", context=context),
                    price=price,
                    status=normalize_order_status(item.get("status")),
                    message=str(item["message"]) if item.get("message") else None,
                    meta=meta,
                )
            )
        return orders

    def cancel_order(self, order_id: str) -> Order:
        self._delete(f"/orders/{order_id}")
        return self._refetch_order(order_id)

    def get_positions(self) -> list[Position]:
        body = self._get("/positions")
        positions: list[Position] = []
        for item in require_list(body, "netPositions", context="get_positions"):
            instrument = self.resolver.to_canonical(
                "fyers",
                symbol=str(item.get("symbol", "")),
            )
            positions.append(
                Position(
                    instrument=instrument,
                    quantity=require_decimal(item, "netQty", context="get_positions"),
                    average_price=require_decimal(item, "netAvg", context="get_positions"),
                    unrealised_pnl=optional_decimal(item, "pl"),
                )
            )
        return positions

    def get_margin(self) -> Margin:
        body = self._get("/funds")
        data = require_mapping(body, "fund_limit", context="get_margin")
        available = require_decimal(data, "cash", context="get_margin")
        used = require_decimal(data, "used_margin", context="get_margin")
        return Margin(available=available, used=used, total=available + used)
