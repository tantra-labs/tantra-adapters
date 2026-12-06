"""Async ``tantra.adapters.Adapter`` facade over the sync broker ACL classes (gap 0009, 0019).

Bridges ``tantra_adapters`` broker classes to the canonical ``tantra`` wheel
contract (:class:`tantra.adapters.base.Adapter`, :class:`MarketDataAdapter`,
:class:`ExecutionAdapter`) via ``asyncio.to_thread`` so synchronous HTTP/sleep
work never stalls the caller's event loop, and honours ``paper=True`` by
routing to :class:`PaperBroker` in :attr:`RunMode.PAPER`.
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, cast

from tantra.adapters.base import Adapter
from tantra.adapters.capabilities import AdapterCapabilities, Capability
from tantra.adapters.errors import (
    AdapterError,
    CapabilityError,
)
from tantra.adapters.errors import (
    SessionExpired as WheelSessionExpired,
)
from tantra.adapters.models import (
    Funds,
    Holding,
    MarginReport,
    MarketDepth,
    OrderReport,
    Product,
    RunMode,
    SessionInfo,
    StreamCallback,
    StreamMode,
    Subscription,
)
from tantra.adapters.session import SECOND_NS
from tantra.bar import Bar as WheelBar
from tantra.instrument import Instrument, InstrumentId, InstrumentKind
from tantra.order import OrderIntent
from tantra.order import OrderSide as WheelOrderSide
from tantra.order import OrderStatus as WheelOrderStatus
from tantra.order import OrderType as WheelOrderType
from tantra.order import TimeInForce as WheelTimeInForce
from tantra.position import Position as WheelPosition
from tantra.position import PositionSide
from tantra.tick import QuoteTick
from tantra.trade import Trade

from tantra_adapters.angelone import AngelOneAdapter
from tantra_adapters.common.base import BaseRestAdapter
from tantra_adapters.common.config import AdapterConfig, BrokerCredentials
from tantra_adapters.common.errors import (
    BrokerApiError,
    SessionExpired,
    UnsupportedOrderParameter,
)
from tantra_adapters.common.models import (
    Order,
    OrderRequest,
    OrderSide,
    OrderStatus,
    OrderType,
    ProductType,
    Tick,
    TimeInForce,
)
from tantra_adapters.common.parse import InstrumentNotFound, MissingBrokerField, split_instrument
from tantra_adapters.dhan import DhanAdapter
from tantra_adapters.fyers import FyersAdapter
from tantra_adapters.iifl import IIFLAdapter
from tantra_adapters.kotak import KotakAdapter
from tantra_adapters.paper import PaperBroker
from tantra_adapters.upstox import UpstoxAdapter
from tantra_adapters.zerodha import ZerodhaAdapter

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

_ORDER_SIDE_TO_ACL: dict[WheelOrderSide, OrderSide] = {
    WheelOrderSide.BUY: OrderSide.BUY,
    WheelOrderSide.SELL: OrderSide.SELL,
}

_ORDER_SIDE_TO_WHEEL: dict[OrderSide, WheelOrderSide] = {
    OrderSide.BUY: WheelOrderSide.BUY,
    OrderSide.SELL: WheelOrderSide.SELL,
}

_ORDER_TYPE_TO_ACL: dict[WheelOrderType, OrderType] = {
    WheelOrderType.LIMIT: OrderType.LIMIT,
    WheelOrderType.MARKET: OrderType.MARKET,
    WheelOrderType.STOP_LIMIT: OrderType.STOP_LIMIT,
    WheelOrderType.STOP_MARKET: OrderType.STOP_MARKET,
}

_PRODUCT_TO_ACL: dict[Product, ProductType] = {
    Product.DELIVERY: ProductType.DELIVERY,
    Product.INTRADAY: ProductType.INTRADAY,
    Product.CARRY: ProductType.MARGIN,
}

_TIF_TO_ACL: dict[WheelTimeInForce, TimeInForce] = {
    WheelTimeInForce.DAY: TimeInForce.DAY,
    WheelTimeInForce.IOC: TimeInForce.IOC,
    WheelTimeInForce.GTD: TimeInForce.GTD,
    WheelTimeInForce.GTC: TimeInForce.GTD,
}

_STATUS_TO_WHEEL: dict[OrderStatus, WheelOrderStatus] = {
    OrderStatus.PENDING: WheelOrderStatus.SUBMITTED,
    OrderStatus.OPEN: WheelOrderStatus.ACCEPTED,
    OrderStatus.PARTIALLY_FILLED: WheelOrderStatus.PARTIALLY_FILLED,
    OrderStatus.COMPLETE: WheelOrderStatus.FILLED,
    OrderStatus.REJECTED: WheelOrderStatus.REJECTED,
    OrderStatus.CANCELLED: WheelOrderStatus.CANCELLED,
}


def _to_unix_ns(ts: datetime | None) -> int:
    if ts is None:
        return 0
    aware = ts.astimezone(UTC) if ts.tzinfo is not None else ts.replace(tzinfo=UTC)
    delta = aware - _EPOCH
    return (delta.days * 86400 + delta.seconds) * SECOND_NS + delta.microseconds * 1000


def _to_canonical_str(instrument_id: InstrumentId) -> str:
    return f"{instrument_id.exchange.upper()}:{instrument_id.symbol}"


def _to_instrument_id(canonical: str) -> InstrumentId:
    exchange, symbol = split_instrument(canonical)
    return InstrumentId(symbol=symbol, exchange=exchange)


def _to_order_report(
    order: Order,
    *,
    product: Product = Product.INTRADAY,
    order_type: WheelOrderType = WheelOrderType.MARKET,
    time_in_force: WheelTimeInForce = WheelTimeInForce.DAY,
) -> OrderReport:
    status = _STATUS_TO_WHEEL.get(order.status, WheelOrderStatus.SUBMITTED)
    avg_price = (
        order.price if order.price is not None and order.filled_quantity > 0 else Decimal("0")
    )
    if order.filled_quantity > 0 and avg_price <= 0:
        avg_price = Decimal("1")
    reject_reason: str | None = None
    if status is WheelOrderStatus.REJECTED:
        reject_reason = (order.message or "rejected").strip() or "rejected"
    return OrderReport(
        order_id=str(order.order_id),
        instrument_id=_to_instrument_id(order.instrument),
        side=_ORDER_SIDE_TO_WHEEL[order.side],
        quantity=order.quantity,
        status=status,
        product=product,
        order_type=order_type,
        time_in_force=time_in_force,
        filled_quantity=order.filled_quantity,
        average_price=avg_price,
        price=order.price,
        reject_reason=reject_reason,
        ts_event=_to_unix_ns(order.ts),
    )


class BrokerWheelAdapter(Adapter):
    """Async ``tantra.adapters.Adapter`` implementation wrapping a broker REST or Paper adapter."""

    rest_cls: type[BaseRestAdapter] = BaseRestAdapter
    name: str = "broker"

    def __init__(
        self,
        *,
        config: AdapterConfig | None = None,
        rest_adapter: BaseRestAdapter | None = None,
        paper: bool | None = None,
        paper_quotes: dict[str, Decimal | str] | None = None,
        credentials: BrokerCredentials | None = None,
        allow_live: bool | None = None,
        clock: Callable[[], datetime] | None = None,
        **rest_kwargs: Any,
    ) -> None:
        eff_paper = bool(
            paper if paper is not None else (config.paper if config is not None else False)
        )
        eff_creds = credentials or (
            config.credentials if config is not None else BrokerCredentials()
        )
        self._is_paper = eff_paper
        self._mode = RunMode.PAPER if eff_paper else RunMode.LIVE
        self._credentials = eff_creds
        self._clock = clock
        self._connected = False
        self._subscriptions: dict[str, asyncio.Task[None]] = {}
        self._order_params: dict[str, tuple[Product, WheelOrderType, WheelTimeInForce]] = {}
        self._paper_quotes = paper_quotes or {"NSE:RELIANCE-EQ": Decimal("2456.70")}
        if eff_paper:
            self._paper: PaperBroker | None = PaperBroker(quotes=self._paper_quotes)
            self._rest: BaseRestAdapter | None = rest_adapter
        else:
            self._paper = None
            if rest_adapter is not None:
                self._rest = rest_adapter
            else:
                if config is not None:
                    rest_kwargs.setdefault("base_url", config.base_url)
                    rest_kwargs.setdefault("proxy_url", config.proxy_url)
                    rest_kwargs.setdefault("source_address", config.source_address)
                self._rest = self.rest_cls(
                    credentials=eff_creds,
                    allow_live=allow_live,
                    clock=clock,
                    **rest_kwargs,
                )

    def _backend(self) -> PaperBroker | BaseRestAdapter:
        if self._paper is not None:
            return self._paper
        assert self._rest is not None
        return self._rest

    def capabilities(self) -> AdapterCapabilities:
        features = frozenset(
            {
                Capability.PLACE_ORDER,
                Capability.CANCEL_ORDER,
                Capability.ORDER_BOOK,
                Capability.POSITIONS,
                Capability.FUNDS,
                Capability.MARGIN,
                Capability.QUOTES,
                Capability.HISTORICAL_BARS,
                Capability.INSTRUMENT_MASTER,
            }
        )
        return AdapterCapabilities(
            name=self.name,
            exchanges=frozenset({"NSE", "BSE", "NFO", "MCX"}),
            stream_modes=frozenset({StreamMode.LTP, StreamMode.QUOTE}),
            features=features,
        )

    async def connect(self) -> SessionInfo:
        if self._connected:
            raise AdapterError(f"adapter {self.name} is already connected")
        await asyncio.to_thread(self._backend().connect)
        self._connected = True
        return await self.session()

    async def disconnect(self) -> None:
        for task in list(self._subscriptions.values()):
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._subscriptions.clear()
        self._connected = False
        await asyncio.to_thread(self._backend().disconnect)

    def is_connected(self) -> bool:
        return self._connected

    async def session(self) -> SessionInfo:
        self.require_connected()
        user_id = self._credentials.client_id or self.name
        expires_ns: int | None = None
        if (
            self._rest is not None
            and self._rest.session is not None
            and self._rest.session.expires_at is not None
        ):
            expires_ns = self._rest.session.expires_at * SECOND_NS
        return SessionInfo(user_id=user_id, mode=self._mode, expires_at=expires_ns)

    # --- MarketDataAdapter ----------------------------------------------------

    async def instruments(self) -> list[Instrument]:
        self.require_connected()
        self.require_capabilities(Capability.INSTRUMENT_MASTER)
        if self._paper is not None:
            return [
                Instrument(
                    instrument_id=_to_instrument_id(inst),
                    kind=InstrumentKind.EQUITY,
                    lot_size=Decimal("1"),
                    tick_size=Decimal("0.05"),
                )
                for inst in sorted(self._paper_quotes)
            ]
        return []

    async def search_instruments(self, query: str) -> list[Instrument]:
        q = query.strip().upper()
        all_insts = await self.instruments()
        return [
            inst
            for inst in all_insts
            if q in inst.instrument_id.symbol.upper() or q in str(inst.instrument_id).upper()
        ]

    async def quote(self, instrument_id: InstrumentId) -> QuoteTick:
        self.require_connected()
        self.require_capabilities(Capability.QUOTES)
        canonical = _to_canonical_str(instrument_id)
        try:
            q = await asyncio.to_thread(self._backend().get_quote, canonical)
        except (
            BrokerApiError,
            InstrumentNotFound,
            KeyError,
            MissingBrokerField,
            ValueError,
        ) as exc:
            raise AdapterError(str(exc)) from exc
        except SessionExpired as exc:
            raise WheelSessionExpired(str(exc)) from exc
        return QuoteTick(
            instrument_id=instrument_id,
            ts=_to_unix_ns(q.timestamp),
            bid_price=q.last_price,
            ask_price=q.last_price,
            bid_size=Decimal("1"),
            ask_size=Decimal("1"),
        )

    async def depth(self, instrument_id: InstrumentId, levels: int = 5) -> MarketDepth:
        del instrument_id, levels
        self.require_connected()
        self.require_capabilities(Capability.DEPTH)
        raise CapabilityError(f"adapter {self.name} does not support depth")

    async def historical_bars(
        self,
        instrument_id: InstrumentId,
        *,
        timeframe: str,
        start: datetime,
        end: datetime,
    ) -> list[WheelBar]:
        self.require_connected()
        self.require_capabilities(Capability.HISTORICAL_BARS)
        canonical = _to_canonical_str(instrument_id)
        if self._paper is not None and canonical not in self._paper_quotes:
            raise AdapterError(f"unknown instrument {canonical!r}")
        days = max(1, (end - start).days or 1)
        try:
            raw_bars = await asyncio.to_thread(
                self._backend().get_bars, canonical, interval=timeframe, days=days
            )
        except (
            BrokerApiError,
            InstrumentNotFound,
            KeyError,
            MissingBrokerField,
            ValueError,
        ) as exc:
            raise AdapterError(str(exc)) from exc
        start_ns = _to_unix_ns(start)
        end_ns = _to_unix_ns(end)
        wheel_bars = [
            WheelBar(
                instrument_id=instrument_id,
                ts=_to_unix_ns(b.ts),
                open=b.open,
                high=b.high,
                low=b.low,
                close=b.close,
                volume=Decimal(b.volume or 0),
            )
            for b in raw_bars
        ]
        filtered = [b for b in wheel_bars if start_ns <= b.ts < end_ns]
        return sorted(filtered, key=lambda b: b.ts)

    async def subscribe(
        self,
        instruments: tuple[InstrumentId, ...],
        *,
        mode: StreamMode,
        callback: StreamCallback,
    ) -> Subscription:
        self.require_connected()
        if not self.capabilities().supports_stream_mode(mode):
            raise CapabilityError(f"adapter {self.name} does not support stream mode {mode.value}")
        if self._paper is None:
            assert self._rest is not None
            if self._rest.ws_transport is None and not self._rest.supports_streaming:
                raise CapabilityError(
                    f"adapter {self.name} streaming is provided by Rust tantra-market; "
                    "inject ws_transport for dev testing"
                )
        sub_id = uuid.uuid4().hex
        canonical_list = [_to_canonical_str(iid) for iid in instruments]

        def _on_tick(tick: Tick) -> None:
            price = tick.last_price
            bid = tick.bid if tick.bid is not None else price
            ask = tick.ask if tick.ask is not None else price
            if bid > ask:
                bid = ask
            callback(
                QuoteTick(
                    instrument_id=_to_instrument_id(tick.instrument),
                    ts=_to_unix_ns(tick.ts),
                    bid_price=bid,
                    ask_price=ask,
                    bid_size=Decimal("1"),
                    ask_size=Decimal("1"),
                )
            )

        if self._rest is not None and self._rest.ws_transport is not None:
            task = asyncio.create_task(self._rest.subscribe_ticks(canonical_list, _on_tick))
            self._subscriptions[sub_id] = task
        else:
            # Paper mode with no active socket emits a lightweight done task
            async def _noop() -> None:
                return None

            self._subscriptions[sub_id] = asyncio.create_task(_noop())
        return Subscription(id=sub_id, instruments=instruments, mode=mode)

    async def unsubscribe(self, subscription_id: str) -> None:
        self.require_connected()
        task = self._subscriptions.pop(subscription_id, None)
        if task is None:
            raise AdapterError(f"unknown subscription {subscription_id!r}")
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    # --- ExecutionAdapter -----------------------------------------------------

    async def place_order(
        self,
        intent: OrderIntent,
        *,
        product: Product,
        client_order_id: str | None = None,
    ) -> OrderReport:
        self.require_connected()
        self.require_capabilities(Capability.PLACE_ORDER)
        self.capabilities().require_product(product)
        self.capabilities().require_order_type(intent.order_type)
        self.capabilities().require_time_in_force(intent.time_in_force)

        order_type = _ORDER_TYPE_TO_ACL.get(intent.order_type)
        product_type = _PRODUCT_TO_ACL.get(product)
        tif = _TIF_TO_ACL.get(intent.time_in_force)
        if order_type is None or product_type is None or tif is None:
            raise CapabilityError(
                f"adapter {self.name} cannot express order parameters "
                f"({intent.order_type}, {product}, {intent.time_in_force})"
            )

        if client_order_id is not None:
            existing = await asyncio.to_thread(
                self._backend().find_order_by_client_id, client_order_id
            )
            if existing is not None:
                self._order_params.setdefault(
                    str(existing.order_id),
                    (product, intent.order_type, intent.time_in_force),
                )
                return _to_order_report(
                    existing,
                    product=product,
                    order_type=intent.order_type,
                    time_in_force=intent.time_in_force,
                )

        request = OrderRequest(
            instrument=_to_canonical_str(intent.instrument_id),
            side=_ORDER_SIDE_TO_ACL[intent.side],
            quantity=intent.quantity,
            order_type=order_type,
            limit_price=intent.price,
            trigger_price=intent.trigger_price,
            product_type=product_type,
            time_in_force=tif,
            client_order_id=client_order_id,
        )
        try:
            placed = await asyncio.to_thread(self._backend().place_order, request)
        except UnsupportedOrderParameter as exc:
            raise CapabilityError(str(exc)) from exc
        except SessionExpired as exc:
            raise WheelSessionExpired(str(exc)) from exc
        except Exception as exc:
            raise AdapterError(str(exc)) from exc
        self._order_params[str(placed.order_id)] = (
            product,
            intent.order_type,
            intent.time_in_force,
        )
        return _to_order_report(
            placed,
            product=product,
            order_type=intent.order_type,
            time_in_force=intent.time_in_force,
        )

    async def modify_order(
        self,
        order_id: str,
        *,
        quantity: Decimal | None = None,
        price: Decimal | None = None,
        trigger_price: Decimal | None = None,
    ) -> None:
        del order_id, quantity, price, trigger_price
        self.require_connected()
        self.require_capabilities(Capability.MODIFY_ORDER)

    async def cancel_order(self, order_id: str) -> None:
        self.require_connected()
        self.require_capabilities(Capability.CANCEL_ORDER)
        try:
            await asyncio.to_thread(self._backend().cancel_order, order_id)
        except (BrokerApiError, KeyError, MissingBrokerField, ValueError) as exc:
            raise AdapterError(str(exc)) from exc

    async def cancel_all(
        self,
        *,
        instrument_id: InstrumentId | None = None,
        product: Product | None = None,
    ) -> None:
        del instrument_id, product
        self.require_connected()
        self.require_capabilities(Capability.CANCEL_ALL)

    async def order_status(self, order_id: str) -> OrderReport:
        self.require_connected()
        self.require_capabilities(Capability.ORDER_BOOK)
        for report in await self.orders():
            if report.order_id == order_id:
                return report
        raise AdapterError(f"unknown order {order_id!r}")

    async def orders(self) -> list[OrderReport]:
        self.require_connected()
        self.require_capabilities(Capability.ORDER_BOOK)
        try:
            raw_orders = await asyncio.to_thread(self._backend().get_orders)
        except (BrokerApiError, MissingBrokerField, ValueError) as exc:
            raise AdapterError(str(exc)) from exc
        reports: list[OrderReport] = []
        for order in raw_orders:
            prod, otype, tif = self._order_params.get(
                str(order.order_id),
                (Product.INTRADAY, WheelOrderType.MARKET, WheelTimeInForce.DAY),
            )
            reports.append(
                _to_order_report(
                    order,
                    product=prod,
                    order_type=otype,
                    time_in_force=tif,
                )
            )
        return reports

    async def trades(self) -> list[Trade]:
        self.require_connected()
        self.require_capabilities(Capability.TRADE_BOOK)
        return []

    async def positions(self) -> list[WheelPosition]:
        self.require_connected()
        self.require_capabilities(Capability.POSITIONS)
        try:
            raw_positions = await asyncio.to_thread(self._backend().get_positions)
        except (BrokerApiError, MissingBrokerField, ValueError) as exc:
            raise AdapterError(str(exc)) from exc
        out: list[WheelPosition] = []
        for pos in raw_positions:
            side = PositionSide.LONG if pos.quantity >= 0 else PositionSide.SHORT
            out.append(
                WheelPosition(
                    instrument_id=_to_instrument_id(pos.instrument),
                    side=side,
                    quantity=abs(pos.quantity),
                    avg_price=pos.average_price,
                )
            )
        return out

    async def holdings(self) -> list[Holding]:
        self.require_connected()
        self.require_capabilities(Capability.HOLDINGS)
        return []

    async def funds(self) -> Funds:
        self.require_connected()
        self.require_capabilities(Capability.FUNDS)
        try:
            margin = await asyncio.to_thread(self._backend().get_margin)
        except (BrokerApiError, MissingBrokerField, ValueError) as exc:
            raise AdapterError(str(exc)) from exc
        return Funds(
            available_cash=margin.available,
            opening_balance=margin.total,
            currency=margin.currency,
            margin_used=margin.used,
        )

    async def margin(self, instrument_id: InstrumentId | None = None) -> MarginReport:
        self.require_connected()
        self.require_capabilities(Capability.MARGIN)
        try:
            m = await asyncio.to_thread(self._backend().get_margin)
        except (BrokerApiError, MissingBrokerField, ValueError) as exc:
            raise AdapterError(str(exc)) from exc
        return MarginReport(
            initial=m.used,
            maintenance=Decimal("0"),
            currency=m.currency,
            instrument_id=instrument_id,
        )


class DhanPortAdapter(BrokerWheelAdapter):
    """Wheel :class:`Adapter` entrypoint for Dhan."""

    name = "dhan"
    rest_cls = DhanAdapter


class ZerodhaPortAdapter(BrokerWheelAdapter):
    """Wheel :class:`Adapter` entrypoint for Zerodha Kite."""

    name = "zerodha"
    rest_cls = ZerodhaAdapter


class AngelOnePortAdapter(BrokerWheelAdapter):
    """Wheel :class:`Adapter` entrypoint for Angel One SmartAPI."""

    name = "angelone"
    rest_cls = AngelOneAdapter


class UpstoxPortAdapter(BrokerWheelAdapter):
    """Wheel :class:`Adapter` entrypoint for Upstox v2."""

    name = "upstox"
    rest_cls = UpstoxAdapter


class FyersPortAdapter(BrokerWheelAdapter):
    """Wheel :class:`Adapter` entrypoint for Fyers v3."""

    name = "fyers"
    rest_cls = FyersAdapter


class KotakPortAdapter(BrokerWheelAdapter):
    """Wheel :class:`Adapter` entrypoint for Kotak Securities Neo."""

    name = "kotak"
    rest_cls = KotakAdapter


class IIFLPortAdapter(BrokerWheelAdapter):
    """Wheel :class:`Adapter` entrypoint for IIFL Trade Smart."""

    name = "iifl"
    rest_cls = IIFLAdapter


PORT_ADAPTERS: dict[str, type[BrokerWheelAdapter]] = {
    "dhan": DhanPortAdapter,
    "zerodha": ZerodhaPortAdapter,
    "angelone": AngelOnePortAdapter,
    "upstox": UpstoxPortAdapter,
    "fyers": FyersPortAdapter,
    "kotak": KotakPortAdapter,
    "iifl": IIFLPortAdapter,
}


def as_adapter_cast(adapter: BrokerWheelAdapter) -> Adapter:
    return cast(Adapter, adapter)


__all__ = [
    "PORT_ADAPTERS",
    "AngelOnePortAdapter",
    "BrokerWheelAdapter",
    "DhanPortAdapter",
    "FyersPortAdapter",
    "IIFLPortAdapter",
    "KotakPortAdapter",
    "UpstoxPortAdapter",
    "ZerodhaPortAdapter",
]
