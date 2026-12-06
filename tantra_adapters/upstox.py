"""Upstox (v2) REST adapter."""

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

_UPSTOX_WIRE_MAP = OrderWireMap(
    broker="upstox",
    order_types={
        OrderType.LIMIT: "LIMIT",
        OrderType.MARKET: "MARKET",
        OrderType.STOP_LIMIT: "SL",
        OrderType.STOP_MARKET: "SL-M",
    },
    products={
        ProductType.DELIVERY: "D",
        ProductType.INTRADAY: "I",
        ProductType.MARGIN: "I",
    },
    time_in_force={
        TimeInForce.DAY: "DAY",
        TimeInForce.IOC: "IOC",
    },
)


def _upstox_interval(interval: str) -> str:
    """Map a canonical interval string to an Upstox v2 historical interval."""
    return {
        "1m": "1minute",
        "5m": "5minute",
        "15m": "15minute",
        "30m": "30minute",
        "60m": "60minute",
        "1D": "1day",
        "1d": "1day",
    }.get(interval, interval)


class UpstoxAdapter(BaseRestAdapter):
    """REST adapter for the Upstox v2 API."""

    default_base_url = "https://api.upstox.com/v2"
    ws_url = "wss://api.upstox.com/v2/market-data-feed/stream"

    def _ws_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.credentials.access_token.get_secret_value()}"}

    def _subscribe_channels(self, instruments: list[str]) -> list[str]:
        return [self.resolver.to_wire(inst, "upstox").broker_token for inst in instruments]

    def _parse_tick_frame(self, frame: str, instruments: list[str]) -> list[Tick]:
        payload = json_frame(frame)
        data = payload.get("data", payload)
        records = data if isinstance(data, list) else [data]
        ticks: list[Tick] = []
        for record in records:
            if not isinstance(record, dict):
                continue
            raw_key = record.get("instrument_key") or record.get("instrument_token")
            if raw_key is None:
                continue
            canonical = (
                raw_key
                if raw_key in instruments
                else self.resolver.to_canonical("upstox", broker_token=str(raw_key))
            )
            ltp = record.get("ltp") or record.get("last_price")
            if canonical not in instruments or ltp is None:
                continue
            raw_ts = record.get("timestamp") or record.get("ltt") or record.get("ts")
            ticks.append(
                Tick(
                    instrument=canonical,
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
        wire = self.resolver.to_wire(instrument, "upstox")
        body = self._get("/market-quote/quote", params={"instrument_key": wire.broker_token})
        quotes = body.get("data") if isinstance(body, dict) else None
        data = (
            (quotes.get(wire.broker_token) or quotes.get(instrument))
            if isinstance(quotes, dict)
            else None
        )
        if not isinstance(data, dict) or not data:
            raise InstrumentNotFound(instrument)
        last = require_decimal(data, "last_price", context=f"get_quote {instrument}")
        return Quote(instrument=wire.canonical, last_price=last)

    def get_bars(self, instrument: str, interval: str = "1day", days: int = 100) -> list[Bar]:
        """Fetch historical OHLCV candles from Upstox's historical-candle API."""
        wire = self.resolver.to_wire(instrument, "upstox")
        from_date, to_date = self._bars_range(days)
        body = self._get(
            f"/historical-candle/{wire.broker_token}/{_upstox_interval(interval)}/{to_date}/{from_date}"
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
        wire_tag = encode_order_tag(request, max_len=40, alphanumeric_only=True)
        wire = self.resolver.to_wire(request.instrument, "upstox")
        payload = {
            "instrument_token": wire.broker_token,
            "transaction_type": "BUY" if request.side is OrderSide.BUY else "SELL",
            "order_type": _UPSTOX_WIRE_MAP.map_order_type(request.order_type),
            "product": _UPSTOX_WIRE_MAP.map_product(request.product_type),
            "quantity": str(request.quantity),
            "price": str(request.limit_price or 0),
            "validity": _UPSTOX_WIRE_MAP.map_tif(request.time_in_force),
            "tag": wire_tag,
        }
        if request.trigger_price is not None:
            payload["trigger_price"] = str(request.trigger_price)
        body = self._place_order_post(
            "/order/place",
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
        body = self._get("/order/retrieve-all")
        orders: list[Order] = []
        for item in require_list(body, "data", context="get_orders"):
            if not isinstance(item, dict):
                continue
            price_raw = item.get("average_price") or item.get("price")
            price = as_decimal(price_raw) if price_raw not in (None, "", 0, "0") else None
            meta: dict[str, object] = {}
            if item.get("tag") is not None:
                meta["tag"] = str(item["tag"])
            context = "get_orders"
            raw_side = str(require(item, "transaction_type", context=context)).upper()
            if raw_side not in ("BUY", "SELL"):
                raise ValueError(f"{context}: unknown transaction_type {raw_side!r}")
            side = OrderSide.BUY if raw_side == "BUY" else OrderSide.SELL
            instrument = self.resolver.to_canonical(
                "upstox",
                exchange_segment=str(item.get("exchange", "")),
                symbol=str(item.get("trading_symbol", "")),
                broker_token=str(item.get("instrument_token", "")),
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
                    message=str(item["status_message"]) if item.get("status_message") else None,
                    meta=meta,
                )
            )
        return orders

    def cancel_order(self, order_id: str) -> Order:
        body = self._delete(f"/order/cancel/{order_id}")
        data = body.get("data") if isinstance(body, dict) else None
        echoed = data.get("order_id") if isinstance(data, dict) else None
        return self._refetch_order(order_id, echoed)

    def get_positions(self) -> list[Position]:
        body = self._get("/portfolio/short-term-positions")
        positions: list[Position] = []
        for item in require_list(body, "data", context="get_positions"):
            instrument = self.resolver.to_canonical(
                "upstox",
                exchange_segment=str(item.get("exchange", "")),
                symbol=str(item.get("trading_symbol", "")),
                broker_token=str(item.get("instrument_token", "")),
            )
            positions.append(
                Position(
                    instrument=instrument,
                    quantity=require_decimal(item, "quantity", context="get_positions"),
                    average_price=require_decimal(item, "average_price", context="get_positions"),
                    unrealised_pnl=optional_decimal(item, "unrealised"),
                )
            )
        return positions

    def get_margin(self) -> Margin:
        body = self._get("/user/get-funds-and-margin")
        data = require_mapping(body, "data", context="get_margin")
        available = require_decimal(data, "available_margin", context="get_margin")
        used = require_decimal(data, "used_margin", context="get_margin")
        return Margin(available=available, used=used, total=available + used)
