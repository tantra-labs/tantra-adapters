"""Zerodha Kite Connect REST adapter.

Translates Kite wire payloads to canonical Tantra models. Prices arrive as
exact ``Decimal`` values (the transport decodes JSON numbers with
``parse_float=Decimal``); no ``float`` is used in any financial field.
"""

from __future__ import annotations

from datetime import datetime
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
    Position,
    Quote,
    Tick,
    TimeInForce,
    client_order_id_meta,
)
from tantra_adapters.common.parse import as_decimal, as_iso_ts, json_frame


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
            "Authorization": (f"token {self.credentials.api_key}:{self.credentials.access_token}")
        }

    def _subscribe_channels(self, instruments: list[str]) -> list[str]:
        return list(instruments)

    def _parse_tick_frame(self, frame: str, instruments: list[str]) -> list[Tick]:
        payload = json_frame(frame)
        ticks: list[Tick] = []
        for instrument, data in payload.items():
            if not isinstance(data, dict) or instrument not in instruments:
                continue
            ltp = data.get("last_price")
            if ltp is None:
                continue
            depth = data.get("depth")
            buy_levels = depth.get("buy") if isinstance(depth, dict) else None
            sell_levels = depth.get("sell") if isinstance(depth, dict) else None
            ticks.append(
                Tick(
                    instrument=instrument,
                    last_price=ltp,
                    volume=data.get("volume"),
                    change=data.get("change"),
                    bid=_best_quote(buy_levels),
                    ask=_best_quote(sell_levels),
                )
            )
        return ticks

    def _headers(self) -> dict[str, str]:
        headers = super()._headers()
        if self.credentials.api_key and self.credentials.access_token:
            headers["authorization"] = (
                f"token {self.credentials.api_key}:{self.credentials.access_token}"
            )
        return headers

    @staticmethod
    def _split_instrument(instrument: str) -> tuple[str, str]:
        if ":" not in instrument:
            raise ValueError(f"instrument must be <EXCHANGE>:<SYMBOL>, got {instrument!r}")
        exchange, symbol = instrument.split(":", maxsplit=1)
        return exchange.upper(), symbol

    def get_quote(self, instrument: str) -> Quote:
        body = self._get("/quote", params={"i": instrument})
        data = body.get("data", {}).get(instrument, {})
        last_price = as_decimal(data.get("last_price", 0))
        ohlc = data.get("ohlc", {}) or {}
        return Quote(
            instrument=instrument,
            last_price=last_price,
            open=as_decimal(ohlc.get("open", 0)),
            high=as_decimal(ohlc.get("high", 0)),
            low=as_decimal(ohlc.get("low", 0)),
            close=as_decimal(ohlc.get("close", 0)),
            volume=int(data.get("volume") or 0),
            timestamp=as_iso_ts(str(data["timestamp"])) if data.get("timestamp") else None,
        )

    def get_bars(self, instrument: str, interval: str = "day", days: int = 100) -> list[Bar]:
        _exchange, symbol = self._split_instrument(instrument)
        body = self._get(f"/instruments/historical/{symbol}/{interval}")
        bars: list[Bar] = []
        for candle in body.get("data", {}).get("candles", []):
            raw_ts, o, h, low, close, volume, *_ = candle
            ts = datetime.fromisoformat(str(raw_ts))
            bars.append(
                Bar(
                    instrument=instrument,
                    interval=interval,
                    ts=ts,
                    open=as_decimal(o),
                    high=as_decimal(h),
                    low=as_decimal(low),
                    close=as_decimal(close),
                    volume=int(volume),
                )
            )
        return bars[-days:] if days else bars

    def place_order(self, request: OrderRequest) -> Order:
        wire_tag = encode_order_tag(request, max_len=20, alphanumeric_only=True)
        exchange, symbol = self._split_instrument(request.instrument)
        order_type = {
            OrderType.LIMIT: "LIMIT",
            OrderType.MARKET: "MARKET",
            OrderType.STOP_LIMIT: "SL",
            OrderType.STOP_MARKET: "SL-M",
        }[request.order_type]
        payload = {
            "tradingsymbol": symbol,
            "exchange": exchange,
            "transaction_type": "BUY" if request.side is OrderSide.BUY else "SELL",
            "order_type": order_type,
            "quantity": str(request.quantity),
            "product": "CNC" if request.product_type.value == "delivery" else "MIS",
            "validity": "DAY" if request.time_in_force is TimeInForce.DAY else "IOC",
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
            instrument=request.instrument,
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
        for item in body.get("data", []):
            if not isinstance(item, dict):
                continue
            price_raw = item.get("average_price") or item.get("price")
            price = as_decimal(price_raw) if price_raw not in (None, "", 0, "0") else None
            meta: dict[str, object] = {}
            if item.get("tag") is not None:
                meta["tag"] = str(item["tag"])
            side = (
                OrderSide.BUY
                if str(item.get("transaction_type", "BUY")).upper() == "BUY"
                else OrderSide.SELL
            )
            orders.append(
                Order(
                    order_id=str(item.get("order_id", "")),
                    instrument=f"{item.get('exchange', '')}:{item.get('tradingsymbol', '')}",
                    side=side,
                    quantity=as_decimal(item.get("quantity", 0)),
                    filled_quantity=as_decimal(item.get("filled_quantity", 0)),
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
        if isinstance(data, dict) and data.get("order_id"):
            order_id = data["order_id"]
        return Order(
            order_id=order_id,
            instrument="",
            side=OrderSide.BUY,
            quantity=Decimal(0),
            filled_quantity=Decimal(0),
            price=None,
            status=OrderStatus.CANCELLED,
        )

    def get_positions(self) -> list[Position]:
        body = self._get("/portfolio/positions")
        positions: list[Position] = []
        for item in body.get("data", {}).get("net", []):
            positions.append(
                Position(
                    instrument=f"{item.get('exchange', '')}:{item.get('tradingsymbol', '')}",
                    quantity=as_decimal(item.get("quantity", 0)),
                    average_price=as_decimal(item.get("average_price", 0)),
                    unrealised_pnl=as_decimal(item.get("unrealised", 0)),
                )
            )
        return positions

    def get_margin(self) -> Margin:
        body = self._get("/user/margins")
        equity = body.get("data", {}).get("equity", {})
        available = equity.get("net", 0) or equity.get("available", {}).get("cash", 0)
        used = equity.get("used", {}).get("debits", 0) or 0
        return Margin(
            available=as_decimal(available),
            used=as_decimal(used),
            total=as_decimal(available) + as_decimal(used),
        )
