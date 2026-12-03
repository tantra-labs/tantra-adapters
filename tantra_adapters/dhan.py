"""Dhan (DhanHQ) REST v2 adapter."""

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
    Position,
    Quote,
    Tick,
    client_order_id_meta,
)
from tantra_adapters.common.parse import (
    InstrumentNotFound,
    as_decimal,
    instrument_for_symbol,
    json_frame,
    optional_decimal,
    optional_int,
    parse_broker_ts,
    require,
    require_decimal,
    require_list,
    require_mapping,
)


def _dhan_interval(interval: str) -> str:
    """Map a canonical interval string to a Dhan chart resolution code."""
    return {
        "1m": "1",
        "5m": "5",
        "15m": "15",
        "30m": "30",
        "60m": "60",
        "1D": "1D",
        "1d": "1D",
    }.get(interval, interval)


def _dhan_symbol(instrument: str) -> str:
    """The Dhan-native security id for a canonical instrument."""
    return instrument.split(":", maxsplit=1)[-1]


class DhanAdapter(BaseRestAdapter):
    """REST adapter for the Dhan v2 API (DhanHQ)."""

    default_base_url = "https://api.dhan.co"
    ws_url = "wss://api-feed.dhan.co"

    def _ws_headers(self) -> dict[str, str]:
        return {"access-token": self.credentials.access_token.get_secret_value()}

    def _subscribe_channels(self, instruments: list[str]) -> list[str]:
        return [_dhan_symbol(instrument) for instrument in instruments]

    def _parse_tick_frame(self, frame: str, instruments: list[str]) -> list[Tick]:
        payload = json_frame(frame)
        data = payload.get("data", payload)
        ticks: list[Tick] = []
        for item in data if isinstance(data, list) else [data]:
            if not isinstance(item, dict):
                continue
            symbol = item.get("securityId") or item.get("tradingSymbol")
            instrument = instrument_for_symbol(symbol, instruments)
            if instrument is None or item.get("ltp") is None:
                continue
            ticks.append(
                Tick(
                    instrument=instrument,
                    last_price=item["ltp"],
                    volume=item.get("volume"),
                    bid=item.get("bid"),
                    ask=item.get("ask"),
                )
            )
        return ticks

    def _headers(self) -> dict[str, str]:
        headers = super()._headers()
        if self.credentials.access_token.get_secret_value():
            headers["access-token"] = self.credentials.access_token.get_secret_value()
        if self.credentials.client_id:
            headers["client-id"] = self.credentials.client_id
        return headers

    @staticmethod
    def _exchange_segment(instrument: str) -> tuple[str, str]:
        if ":" not in instrument:
            raise ValueError(f"instrument must be <EXCHANGE>:<SYMBOL>, got {instrument!r}")
        exchange, symbol = instrument.split(":", maxsplit=1)
        segment = {"NSE": "NSE_EQ", "BSE": "BSE_EQ", "NFO": "NSE_FNO", "MCX": "MCX_COMM"}[
            exchange.upper()
        ]
        return segment, symbol

    def get_quote(self, instrument: str) -> Quote:
        _, symbol = self._exchange_segment(instrument)
        body = self._get(f"/v2/marketfeed/ltp/{symbol}")
        ltp_map = body.get("ltp") if isinstance(body, dict) else None
        if not isinstance(ltp_map, dict) or ltp_map.get(symbol) in (None, ""):
            raise InstrumentNotFound(instrument)
        last_price = as_decimal(ltp_map[symbol])
        return Quote(instrument=instrument, last_price=last_price)

    def get_bars(self, instrument: str, interval: str = "1D", days: int = 100) -> list[Bar]:
        """Fetch historical OHLCV candles from Dhan's charting endpoint."""
        segment, symbol = self._exchange_segment(instrument)
        resolution = _dhan_interval(interval)
        from_date, to_date = self._bars_range(days)
        body = self._get(
            "/v2/charts/historical",
            params={
                "securityId": symbol,
                "exchangeSegment": segment,
                "instrument": "EQUITY",
                "interval": resolution,
                "fromDate": from_date,
                "toDate": to_date,
            },
        )
        bars: list[Bar] = []
        for candle in require_list(body, "data", context="get_bars"):
            raw_ts = candle.get("timestamp") or candle.get("candleTime")
            ts = parse_broker_ts(raw_ts) if raw_ts else None
            if ts is None:
                continue
            bars.append(
                Bar(
                    instrument=instrument,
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
        segment, symbol = self._exchange_segment(request.instrument)
        order_type = {
            OrderType.LIMIT: "LIMIT",
            OrderType.MARKET: "MARKET",
            OrderType.STOP_LIMIT: "SL",
            OrderType.STOP_MARKET: "SL_M",
        }[request.order_type]
        payload = {
            "transactionType": "BUY" if request.side is OrderSide.BUY else "SELL",
            "exchangeSegment": segment,
            "productType": "CNC" if request.product_type.value == "delivery" else "INTRADAY",
            "orderType": order_type,
            "validity": "DAY",
            "securityId": symbol,
            "quantity": str(request.quantity),
            "price": str(request.limit_price or 0),
            "correlationId": wire_tag,
        }
        if request.trigger_price is not None:
            payload["triggerPrice"] = str(request.trigger_price)
        body = self._place_order_post(
            "/v2/orders",
            payload,
            client_order_id=request.client_order_id or wire_tag,
            tag=wire_tag,
        )
        order_id = body.get("orderId")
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
        body = self._get("/v2/orders")
        raw_items = (
            body if isinstance(body, list) else require_list(body, "data", context="get_orders")
        )
        orders: list[Order] = []
        for item in raw_items or []:
            if not isinstance(item, dict):
                continue
            price_raw = item.get("price") or item.get("averageTradedPrice")
            price = as_decimal(price_raw) if price_raw not in (None, "", 0, "0") else None
            meta: dict[str, object] = {}
            tag_val = item.get("correlationId") or item.get("tag")
            if tag_val is not None:
                meta["tag"] = str(tag_val)
            context = "get_orders"
            raw_side = str(require(item, "transactionType", context=context)).upper()
            if raw_side not in ("BUY", "SELL"):
                raise ValueError(f"{context}: unknown transactionType {raw_side!r}")
            side = OrderSide.BUY if raw_side == "BUY" else OrderSide.SELL
            orders.append(
                Order(
                    order_id=str(require(item, "orderId", context=context)),
                    instrument=f"{item.get('exchangeSegment', '')}:{item.get('tradingSymbol', '')}",
                    side=side,
                    quantity=require_decimal(item, "quantity", context=context),
                    filled_quantity=require_decimal(
                        item, "filledQty", "tradedQuantity", context=context
                    ),
                    price=price,
                    status=normalize_order_status(item.get("orderStatus")),
                    message=str(item["omsErrorDescription"])
                    if item.get("omsErrorDescription")
                    else None,
                    meta=meta,
                )
            )
        return orders

    def cancel_order(self, order_id: str) -> Order:
        body = self._delete(f"/v2/orders/{order_id}")
        data = body.get("data") if isinstance(body, dict) else None
        echoed = data.get("orderId") if isinstance(data, dict) else None
        return self._refetch_order(order_id, echoed)

    def get_positions(self) -> list[Position]:
        body = self._get("/v2/positions")
        positions: list[Position] = []
        for item in require_list(body, "data", context="get_positions"):
            context = "get_positions"
            positions.append(
                Position(
                    instrument=f"{item.get('exchangeSegment', '')}:{item.get('tradingSymbol', '')}",
                    quantity=require_decimal(item, "buyQty", context=context)
                    - require_decimal(item, "sellQty", context=context),
                    average_price=require_decimal(item, "avgTradedPrice", context=context),
                    unrealised_pnl=optional_decimal(item, "unrealizedProfitLoss"),
                )
            )
        return positions

    def get_margin(self) -> Margin:
        body = self._get("/v2/funds")
        funds = require_mapping(
            require_mapping(body, "data", context="get_margin"), "funds", context="get_margin"
        )
        context = "get_margin"
        available = require_decimal(funds, "availabelBalance", "availableBalance", context=context)
        used = require_decimal(funds, "utilisedAmount", context=context)
        return Margin(available=available, used=used, total=available + used)
