"""Angel One (SmartAPI) REST adapter."""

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


def _angelone_interval(interval: str) -> str:
    """Map a canonical interval string to an Angel One SmartAPI interval code."""
    return {
        "1m": "ONE_MINUTE",
        "5m": "FIVE_MINUTE",
        "15m": "FIFTEEN_MINUTE",
        "30m": "THIRTY_MINUTE",
        "60m": "ONE_HOUR",
        "1D": "ONE_DAY",
        "1d": "ONE_DAY",
    }.get(interval, interval)


class AngelOneAdapter(BaseRestAdapter):
    """REST adapter for the Angel One SmartAPI."""

    default_base_url = "https://apiconnect.angelbroking.com"
    ws_url = "wss://smartapisocket.angelone.in/smartstream"

    def _ws_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.credentials.access_token.get_secret_value()}"}

    def _subscribe_channels(self, instruments: list[str]) -> list[str]:
        return list(instruments)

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
            ticks.append(
                Tick(
                    instrument=instrument,
                    last_price=ltp,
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
        if self.credentials.client_id:
            headers["X-ClientCode"] = self.credentials.client_id
        if self.credentials.api_key:
            headers["X-ApiKey"] = self.credentials.api_key
        return headers

    def get_quote(self, instrument: str) -> Quote:
        exchange, symbol = self._split_instrument(instrument)
        body = self._get(
            "/rest/secure/angelbroking/market/v1/quote/",
            params={"exchange": exchange, "symboltoken": symbol},
        )
        data = body.get("data") if isinstance(body, dict) else None
        if not isinstance(data, dict) or not data:
            raise InstrumentNotFound(instrument)
        ltp = require_decimal(data, "ltp", context=f"get_quote {instrument}")
        return Quote(instrument=instrument, last_price=ltp)

    def get_bars(self, instrument: str, interval: str = "ONE_DAY", days: int = 100) -> list[Bar]:
        """Fetch historical OHLCV candles from Angel One's historical endpoint."""
        exchange, symbol = self._split_instrument(instrument)
        from_date, to_date = self._bars_range(days)
        body = self._get(
            "/rest/secure/angelbroking/market/v1/historical/",
            params={
                "exchange": exchange,
                "symboltoken": symbol,
                "interval": _angelone_interval(interval),
                "fromdate": from_date,
                "todate": to_date,
            },
        )
        bars: list[Bar] = []
        for candle in require_list(body, "data", context="get_bars"):
            raw_ts = candle.get("timestamp")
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
        wire_tag = encode_order_tag(request, max_len=20, alphanumeric_only=True)
        exchange, symbol = self._split_instrument(request.instrument)
        order_type = {
            OrderType.LIMIT: "LIMIT",
            OrderType.MARKET: "MARKET",
            OrderType.STOP_LIMIT: "STOPLOSS_LIMIT",
            OrderType.STOP_MARKET: "STOPLOSS_MARKET",
        }[request.order_type]
        payload = {
            "variety": "NORMAL",
            "tradingsymbol": symbol,
            "symboltoken": symbol,
            "exchange": exchange,
            "transactiontype": "BUY" if request.side is OrderSide.BUY else "SELL",
            "ordertype": order_type,
            "producttype": "DELIVERY" if request.product_type.value == "delivery" else "INTRADAY",
            "quantity": str(request.quantity),
            "price": str(request.limit_price or 0),
            "triggerprice": str(request.trigger_price or 0),
            "ordertag": wire_tag,
        }
        body = self._place_order_post(
            "/rest/secure/angelbroking/order/v1/placeOrder",
            payload,
            client_order_id=request.client_order_id or wire_tag,
            tag=wire_tag,
        )
        order_id = (body.get("data") or {}).get("orderid")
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
        body = self._get("/rest/secure/angelbroking/order/v1/getOrderBook")
        orders: list[Order] = []
        for item in require_list(body, "data", context="get_orders"):
            if not isinstance(item, dict):
                continue
            price_raw = item.get("averageprice") or item.get("price")
            price = as_decimal(price_raw) if price_raw not in (None, "", 0, "0") else None
            meta: dict[str, object] = {}
            tag_val = item.get("ordertag") or item.get("tag")
            if tag_val is not None:
                meta["tag"] = str(tag_val)
            context = "get_orders"
            raw_side = str(require(item, "transactiontype", context=context)).upper()
            if raw_side not in ("BUY", "SELL"):
                raise ValueError(f"{context}: unknown transactiontype {raw_side!r}")
            side = OrderSide.BUY if raw_side == "BUY" else OrderSide.SELL
            orders.append(
                Order(
                    order_id=str(require(item, "orderid", context=context)),
                    instrument=f"{item.get('exchange', '')}:{item.get('tradingsymbol', '')}",
                    side=side,
                    quantity=require_decimal(item, "quantity", context=context),
                    filled_quantity=require_decimal(item, "filledshares", context=context),
                    price=price,
                    status=normalize_order_status(item.get("orderstatus") or item.get("status")),
                    message=str(item["text"]) if item.get("text") else None,
                    meta=meta,
                )
            )
        return orders

    def cancel_order(self, order_id: str) -> Order:
        body = self._post(
            "/rest/secure/angelbroking/order/v1/cancelOrder",
            {"variety": "NORMAL", "orderid": order_id},
        )
        data = body.get("data") if isinstance(body, dict) else None
        echoed = data.get("orderid") if isinstance(data, dict) else None
        return self._refetch_order(order_id, echoed)

    def get_positions(self) -> list[Position]:
        body = self._get("/rest/secure/angelbroking/order/v1/getPosition")
        positions: list[Position] = []
        for item in require_list(body, "data", context="get_positions"):
            positions.append(
                Position(
                    instrument=f"{item.get('exchange', '')}:{item.get('tradingsymbol', '')}",
                    quantity=require_decimal(item, "quantity", context="get_positions"),
                    average_price=require_decimal(item, "avgprice", context="get_positions"),
                    unrealised_pnl=optional_decimal(item, "unrealised"),
                )
            )
        return positions

    def get_margin(self) -> Margin:
        body = self._get("/rest/secure/angelbroking/portfolio/v1/getAllHolding")
        data = require_mapping(body, "data", context="get_margin")
        context = "get_margin"
        available = require_decimal(data, "totalholdingvalue", "availablecash", context=context)
        used = require_decimal(data, "utiliseddebits", context=context)
        return Margin(available=available, used=used, total=available + used)

    @staticmethod
    def _split_instrument(instrument: str) -> tuple[str, str]:
        if ":" not in instrument:
            raise ValueError(f"instrument must be <EXCHANGE>:<SYMBOL>, got {instrument!r}")
        exchange, symbol = instrument.split(":", maxsplit=1)
        return exchange.upper(), symbol
