"""Zerodha Kite Connect REST adapter.

Translates Kite wire payloads to canonical Tantra models. Prices arrive as
exact ``Decimal`` values (the transport decodes JSON numbers with
``parse_float=Decimal``); no ``float`` is used in any financial field.
"""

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
    optional_int,
    optional_int_value,
    parse_ts,
    require,
    require_decimal,
    require_list,
    require_mapping,
)

_ZERODHA_WIRE_MAP = OrderWireMap(
    broker="zerodha",
    order_types={
        OrderType.LIMIT: "LIMIT",
        OrderType.MARKET: "MARKET",
        OrderType.STOP_LIMIT: "SL",
        OrderType.STOP_MARKET: "SL-M",
    },
    products={
        ProductType.DELIVERY: "CNC",
        ProductType.INTRADAY: "MIS",
        ProductType.MARGIN: "MIS",
    },
    time_in_force={
        TimeInForce.DAY: "DAY",
        TimeInForce.IOC: "IOC",
    },
)


def _best_quote(levels: object) -> Decimal | None:
    """The best bid/ask price from a Kite depth level list."""
    if not isinstance(levels, list) or not levels:
        return None
    first = levels[0]
    if isinstance(first, dict) and first.get("price") is not None:
        return as_decimal(first["price"])
    return None


class ZerodhaAdapter(BaseRestAdapter):
    """REST adapter for the Zerodha Kite Connect API."""

    default_base_url = "https://api.kite.trade"
    ws_url = "wss://ws.kite.trade"

    def _ws_headers(self) -> dict[str, str]:
        return {
            "Authorization": (
                f"token {self.credentials.api_key}:"
                f"{self.credentials.access_token.get_secret_value()}"
            )
        }

    def _subscribe_channels(self, instruments: list[str]) -> list[str]:
        return [self.resolver.to_wire(inst, "zerodha").broker_token for inst in instruments]

    def _parse_tick_frame(self, frame: str, instruments: list[str]) -> list[Tick]:
        payload = json_frame(frame)
        ticks: list[Tick] = []
        for raw_key, data in payload.items():
            if not isinstance(data, dict):
                continue
            canonical = (
                raw_key
                if raw_key in instruments
                else self.resolver.to_canonical(
                    "zerodha", broker_token=str(raw_key), symbol=str(raw_key)
                )
            )
            if canonical not in instruments:
                continue
            ltp = data.get("last_price")
            if ltp is None:
                continue
            depth = data.get("depth")
            buy_levels = depth.get("buy") if isinstance(depth, dict) else None
            sell_levels = depth.get("sell") if isinstance(depth, dict) else None
            raw_ts = data.get("timestamp") or data.get("ts")
            ticks.append(
                Tick(
                    instrument=canonical,
                    last_price=ltp,
                    ts=parse_ts(raw_ts) if raw_ts else None,
                    volume=data.get("volume"),
                    change=data.get("change"),
                    bid=_best_quote(buy_levels),
                    ask=_best_quote(sell_levels),
                )
            )
        return ticks

    def _headers(self) -> dict[str, str]:
        headers = super()._headers()
        if self.credentials.api_key and self.credentials.access_token.get_secret_value():
            headers["authorization"] = (
                f"token {self.credentials.api_key}:"
                f"{self.credentials.access_token.get_secret_value()}"
            )
        return headers

    def get_quote(self, instrument: str) -> Quote:
        wire = self.resolver.to_wire(instrument, "zerodha")
        body = self._get("/quote", params={"i": wire.canonical})
        quotes = body.get("data") if isinstance(body, dict) else None
        data = (
            (quotes.get(wire.canonical) or quotes.get(instrument))
            if isinstance(quotes, dict)
            else None
        )
        if not isinstance(data, dict) or not data:
            raise InstrumentNotFound(instrument)
        context = f"get_quote {instrument}"
        ohlc = data.get("ohlc")
        if not isinstance(ohlc, dict):
            ohlc = {}
        return Quote(
            instrument=wire.canonical,
            last_price=require_decimal(data, "last_price", context=context),
            open=optional_decimal(ohlc, "open"),
            high=optional_decimal(ohlc, "high"),
            low=optional_decimal(ohlc, "low"),
            close=optional_decimal(ohlc, "close"),
            volume=optional_int(data, "volume"),
            timestamp=parse_ts(data["timestamp"]) if data.get("timestamp") else None,
        )

    def get_bars(self, instrument: str, interval: str = "day", days: int = 100) -> list[Bar]:
        wire = self.resolver.to_wire(instrument, "zerodha")
        body = self._get(f"/instruments/historical/{wire.broker_token}/{interval}")
        bars: list[Bar] = []
        bars_ctx = "get_bars"
        for candle in require_list(
            require_mapping(body, "data", context=bars_ctx), "candles", context=bars_ctx
        ):
            raw_ts, o, h, low, close, volume, *_ = candle
            ts = parse_ts(raw_ts)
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
        wire_tag = encode_order_tag(request, max_len=20, alphanumeric_only=True)
        wire = self.resolver.to_wire(request.instrument, "zerodha")
        payload = {
            "tradingsymbol": wire.symbol,
            "exchange": wire.exchange,
            "transaction_type": "BUY" if request.side is OrderSide.BUY else "SELL",
            "order_type": _ZERODHA_WIRE_MAP.map_order_type(request.order_type),
            "quantity": str(request.quantity),
            "product": _ZERODHA_WIRE_MAP.map_product(request.product_type),
            "validity": _ZERODHA_WIRE_MAP.map_tif(request.time_in_force),
            "variety": "regular",
            "tag": wire_tag,
        }
        if request.limit_price is not None:
            payload["price"] = str(request.limit_price)
        else:
            payload["price"] = "0"
        if request.trigger_price is not None:
            payload["trigger_price"] = str(request.trigger_price)
        body = self._place_order_post(
            "/orders/regular",
            payload,
            client_order_id=request.client_order_id or wire_tag,
            tag=wire_tag,
        )
        order_id = body.get("data", {}).get("order_id")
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
            if item.get("tag") is not None:
                meta["tag"] = str(item["tag"])
            context = "get_orders"
            raw_side = str(require(item, "transaction_type", context=context)).upper()
            if raw_side not in ("BUY", "SELL"):
                raise ValueError(f"{context}: unknown transaction_type {raw_side!r}")
            side = OrderSide.BUY if raw_side == "BUY" else OrderSide.SELL
            instrument = self.resolver.to_canonical(
                "zerodha",
                exchange_segment=str(item.get("exchange", "")),
                symbol=str(item.get("tradingsymbol", "")),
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
        body = self._delete(f"/orders/regular/{order_id}")
        data = body.get("data") if isinstance(body, dict) else None
        echoed = data.get("order_id") if isinstance(data, dict) else None
        return self._refetch_order(order_id, echoed)

    def get_positions(self) -> list[Position]:
        body = self._get("/portfolio/positions")
        positions: list[Position] = []
        positions_ctx = "get_positions"
        for item in require_list(
            require_mapping(body, "data", context=positions_ctx), "net", context=positions_ctx
        ):
            context = positions_ctx
            instrument = self.resolver.to_canonical(
                "zerodha",
                exchange_segment=str(item.get("exchange", "")),
                symbol=str(item.get("tradingsymbol", "")),
                broker_token=str(item.get("instrument_token", "")),
            )
            positions.append(
                Position(
                    instrument=instrument,
                    quantity=require_decimal(item, "quantity", context=context),
                    average_price=require_decimal(item, "average_price", context=context),
                    unrealised_pnl=optional_decimal(item, "unrealised"),
                )
            )
        return positions

    def get_margin(self) -> Margin:
        body = self._get("/user/margins")
        equity = require_mapping(
            require_mapping(body, "data", context="get_margin"), "equity", context="get_margin"
        )
        context = "get_margin"
        available = optional_decimal(equity, "net")
        if available is None:
            cash = equity.get("available")
            available = require_decimal(
                cash if isinstance(cash, dict) else {}, "cash", context=context
            )
        used_block = equity.get("used")
        used = require_decimal(
            used_block if isinstance(used_block, dict) else {}, "debits", context=context
        )
        return Margin(available=available, used=used, total=available + used)
