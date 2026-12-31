from __future__ import annotations

import contextlib
import datetime
import logging
import os
import time
from decimal import Decimal
from typing import Any

import pandas as pd
import shioaji as sj
from shioaji.constant import (
    Action as SJAction,
)
from shioaji.constant import (
    OrderState as SJOrderState,
)
from shioaji.constant import (
    OrderType as SJOrderType,
)
from shioaji.constant import (
    StockOrderLot as SJStockOrderLot,
)
from shioaji.constant import (
    StockPriceType as SJStockPriceType,
)
from shioaji.constant import (
    Unit as SJUnit,
)
from shioaji.order import Trade as SJTrade
from shioaji.position import SettlementV1 as SJSettlementV1
from shioaji.position import StockPosition as SJStockPosition

from finlab import data
from finlab.markets.tw import TWMarket
from finlab.markets.us import USMarket
from ..core.account import Account, Order, Stock, TWSession, TWStockAccount
from ..core.enums import *
from ..core.position import Position
from ..core.realtime_models import (
    BalanceUpdate,
    BidAsk,
    ConnectionState,
    Fill,
    OrderUpdate,
    Tick,
)
from ..core.realtime_normalizers import (
    finalize_backfilled_ticks,
    get_field_value,
    get_first_valid_float,
    normalize_backfill_window,
    to_optional_datetime,
    to_optional_float,
)
from ..core.realtime_provider import RealtimeProvider
from ..core.utils import _round_to_us_tick

logger = logging.getLogger(__name__)


class OddLotRepriceError(RuntimeError):
    """An odd-lot order was cancelled for repricing but could not be re-placed.

    The original order no longer exists at the broker, so the caller must
    re-submit it (or deliberately give it up); it is never safe to ignore.
    """


def _login(
    api_key: str | None,
    secret_key: str | None,
    certificate_person_id: str | None,
    certificate_password: str | None,
    certificate_path: str | None,
    simulation: bool = False,
) -> tuple[Any, Any]:
    """登入 shioaji，回傳 (api, 帳號清單)；模擬環境不需要憑證"""
    api_key = api_key or os.getenv("SHIOAJI_API_KEY")
    secret_key = (
        secret_key or os.getenv("SHIOAJI_SECRET_KEY") or os.getenv("SHIOAJI_API_SECRET")
    )

    if api_key is None:
        raise ValueError("api_key must be provided and not None.")
    if secret_key is None:
        raise ValueError("secret_key must be provided and not None.")
    if not simulation:
        certificate_password = certificate_password or os.getenv(
            "SHIOAJI_CERT_PASSWORD"
        )
        certificate_path = certificate_path or os.getenv("SHIOAJI_CERT_PATH")
        certificate_person_id = certificate_person_id or os.getenv(
            "SHIOAJI_CERT_PERSON_ID"
        )
        if certificate_person_id is None:
            raise ValueError("certificate_person_id must be provided and not None.")
        if certificate_password is None:
            raise ValueError("certificate_password must be provided and not None.")
        if certificate_path is None:
            raise ValueError("certificate_path must be provided and not None.")
        if not os.path.exists(certificate_path):
            raise ValueError(f"certificate_path {certificate_path} does not exist.")

    api = sj.Shioaji(simulation=True) if simulation else sj.Shioaji()
    try:
        accounts = api.login(api_key, secret_key, fetch_contract=False)
    except TypeError:
        accounts = api.login(api_key, secret_key)

    if not simulation:
        api.activate_ca(
            ca_path=certificate_path,
            ca_passwd=certificate_password,
            person_id=certificate_person_id,
        )
    return api, accounts


class SinopacAccount(TWStockAccount, RealtimeProvider):
    required_module = "shioaji"
    module_version = "1.2.5"

    # shioaji < 1.7 only: whether the one-time on-demand contract download ran.
    _contracts_fetched = False

    # 類別預設值：不經 __init__ 建立的帳戶（例如測試）一律視為正式環境
    simulation = False

    def __init__(
        self,
        api_key: str | None = None,
        secret_key: str | None = None,
        certificate_person_id: str | None = None,
        certificate_password: str | None = None,
        certificate_path: str | None = None,
        simulation: bool = False,
    ) -> None:
        """simulation=True 連永豐模擬環境：不讀憑證、不送零股，也查不到現金與交割款"""
        self.simulation = simulation
        self.api, self.accounts = _login(
            api_key,
            secret_key,
            certificate_person_id,
            certificate_password,
            certificate_path,
            simulation,
        )
        self.trades: dict[str, SJTrade] = {}

        self._init_realtime()

    # ── RealtimeProvider implementation ──────────────────────────────

    @staticmethod
    def _parse_callback_time(payload: Any) -> datetime.datetime:
        order_datetime = get_field_value(payload, "order_datetime")
        if isinstance(order_datetime, datetime.datetime):
            return order_datetime

        msg_datetime = get_field_value(payload, "datetime")
        if isinstance(msg_datetime, datetime.datetime):
            return msg_datetime

        ts = to_optional_float(get_field_value(payload, "ts"))
        if ts is not None:
            try:
                if ts >= 10**12:  # milliseconds
                    return datetime.datetime.fromtimestamp(ts / 1000)
                return datetime.datetime.fromtimestamp(ts)
            except (OSError, OverflowError, ValueError):
                pass

        return datetime.datetime.now()

    @staticmethod
    def _map_callback_action(raw_action: Any) -> Action:
        text = str(raw_action).upper()
        if text in ("BUY", "ACTION.BUY", "B"):
            return Action.BUY
        if text in ("SELL", "ACTION.SELL", "S"):
            return Action.SELL
        return Action.SELL

    @staticmethod
    def _map_callback_order_condition(raw_order_condition: Any) -> OrderCondition:
        if raw_order_condition is None:
            return OrderCondition.CASH
        try:
            return map_order_condition(str(raw_order_condition))
        except Exception:
            return OrderCondition.CASH

    def _build_order_update_from_callback(self, payload: Any) -> OrderUpdate:
        order_id = str(
            get_field_value(payload, "id")
            or get_field_value(payload, "ordno")
            or get_field_value(payload, "seqno")
            or ""
        )
        stock_id = str(
            get_field_value(payload, "code") or get_field_value(payload, "symbol") or ""
        )
        quantity = get_first_valid_float(payload, "quantity", "order_quantity") or 0.0
        filled_quantity = (
            get_first_valid_float(payload, "deal_quantity", "filled_qty") or 0.0
        )
        price = (
            get_first_valid_float(payload, "price", "modified_price", "avg_price")
            or 0.0
        )

        status_raw = get_field_value(payload, "status")
        try:
            status = map_trade_status(str(status_raw))
        except Exception:
            status = OrderStatus.NEW

        cancel_quantity = get_first_valid_float(payload, "cancel_quantity") or 0.0
        operation = "new"
        if cancel_quantity > 0:
            operation = "cancel"
        elif get_first_valid_float(payload, "modified_price") not in (None, 0):
            operation = "update_price"

        return OrderUpdate(
            order_id=order_id,
            stock_id=stock_id,
            action=self._map_callback_action(get_field_value(payload, "action")),
            price=price,
            quantity=quantity,
            filled_quantity=filled_quantity,
            status=status,
            order_condition=self._map_callback_order_condition(
                get_field_value(payload, "order_cond")
            ),
            time=self._parse_callback_time(payload),
            operation=operation,
            org_event=payload,
        )

    def _build_fill_from_callback(self, payload: Any) -> Fill:
        order_id = str(
            get_field_value(payload, "seqno")
            or get_field_value(payload, "ordno")
            or get_field_value(payload, "id")
            or ""
        )
        stock_id = str(
            get_field_value(payload, "code") or get_field_value(payload, "symbol") or ""
        )
        return Fill(
            order_id=order_id,
            stock_id=stock_id,
            action=self._map_callback_action(get_field_value(payload, "action")),
            price=get_first_valid_float(payload, "price", "avg_price") or 0.0,
            quantity=get_first_valid_float(payload, "quantity", "deal_quantity") or 0.0,
            time=self._parse_callback_time(payload),
            org_event=payload,
        )

    def _get_realtime_balance(self) -> BalanceUpdate:
        account_id = ""
        if self.api.stock_account is not None:
            account_id = str(
                getattr(self.api.stock_account, "account_id", "")
                or getattr(self.api.stock_account, "account", "")
            )

        cash = to_optional_float(self.get_cash())
        settlement = to_optional_float(self.get_settlement())
        total_balance = to_optional_float(self.get_total_balance())

        return BalanceUpdate(
            account_id=account_id,
            broker=self.__class__.__name__,
            available_balance=cash,
            cash=cash,
            settlement=settlement,
            total_balance=total_balance,
            time=datetime.datetime.now(),
        )

    def connect_realtime(self) -> None:
        if self._realtime_connected:
            return

        @self.api.on_tick_stk_v1()
        def _on_tick(exchange: Any, tick: Any) -> None:
            native_pct_change = get_first_valid_float(
                tick,
                "pct_chg",
                "pct_change",
                "change_percent",
                "change_pct",
            )
            prev_close = get_first_valid_float(
                tick,
                "prev_close",
                "reference",
                "reference_price",
                "yesterday_close",
            )
            self._emit_tick(
                Tick(
                    stock_id=tick.code,
                    price=tick.close,
                    volume=tick.volume,
                    total_volume=tick.total_volume,
                    time=tick.datetime,
                    open=tick.open,
                    high=tick.high,
                    low=tick.low,
                    avg_price=tick.avg_price,
                    tick_type=tick.tick_type,
                    prev_close=prev_close,
                    pct_change=native_pct_change,
                    source="trade",
                )
            )

        @self.api.on_bidask_stk_v1()
        def _on_bidask(exchange: Any, bidask: Any) -> None:
            self._emit_bidask(
                BidAsk(
                    stock_id=bidask.code,
                    bid_prices=list(bidask.bid_price),
                    bid_volumes=list(bidask.bid_volume),
                    ask_prices=list(bidask.ask_price),
                    ask_volumes=list(bidask.ask_volume),
                    time=bidask.datetime,
                )
            )

        def _order_cb(stat: Any, msg: Any) -> None:
            try:
                state_value = str(getattr(stat, "value", stat))
                state_value = state_value.upper()

                if state_value in {
                    SJOrderState.StockDeal.value,
                    SJOrderState.FuturesDeal.value,
                    "SDEAL",
                    "FDEAL",
                }:
                    self._emit_fill(self._build_fill_from_callback(msg))
                    return

                if state_value in {
                    SJOrderState.StockOrder.value,
                    SJOrderState.FuturesOrder.value,
                    "SORDER",
                    "FORDER",
                }:
                    self._emit_order_update(self._build_order_update_from_callback(msg))
                    return

                # Unknown state fallback (older SDK payloads)
                if get_field_value(msg, "deal_quantity") not in (None, 0):
                    self._emit_fill(self._build_fill_from_callback(msg))
                else:
                    self._emit_order_update(self._build_order_update_from_callback(msg))
            except Exception:
                logger.exception("Sinopac order callback parsing error")

        self.api.set_order_callback(_order_cb)

        @self.api.quote.on_event
        def _event_cb(resp_code: int, event_code: int, info: str, event: str) -> None:
            state_map = {
                0: ConnectionState.CONNECTED,
                -1: ConnectionState.DISCONNECTED,
            }
            state = state_map.get(resp_code, ConnectionState.ERROR)
            self._emit_connection(state, str(event))

        self._realtime_connected = True
        self._emit_connection(ConnectionState.CONNECTED)
        logger.info("Sinopac realtime connected")

    def disconnect_realtime(self) -> None:
        if not self._realtime_connected:
            return
        self.unsubscribe_balances()
        self._realtime_connected = False
        self._emit_connection(ConnectionState.DISCONNECTED)
        logger.info("Sinopac realtime disconnected")

    def _get_contract(self, stock_id: str) -> Any:
        """Get a stock contract by code, letting shioaji resolve the exchange."""
        contracts = getattr(self.api, "contracts", None)
        if contracts is not None:
            # shioaji >= 1.7 resolves contracts on demand through this accessor;
            # a miss means the code is unknown, not that a legacy fetch is pending.
            contract = contracts.get(stock_id)
            if contract is None:
                raise KeyError(stock_id)
            return contract
        legacy_contracts = getattr(self.api, "Contracts", None)
        if legacy_contracts is not None:
            with contextlib.suppress(KeyError):
                contract = legacy_contracts.Stocks[stock_id]
                if contract is not None:
                    return contract
        # A miss before the download means contracts were never fetched: on
        # shioaji < 1.7 our login() passes fetch_contract=False. Fetch once on
        # demand (blocking, so the retry below sees the result) and retry;
        # after that a miss means the code is unknown.
        if self._contracts_fetched:
            raise KeyError(stock_id)
        self.api.fetch_contracts(contract_download=True, contracts_timeout=30000)
        self._contracts_fetched = True
        contract = self.api.Contracts.Stocks[stock_id]
        if contract is None:
            raise KeyError(stock_id)
        return contract

    def subscribe_ticks(self, stock_ids: list[str]) -> None:
        for sid in stock_ids:
            self.api.quote.subscribe(
                self._get_contract(sid),
                quote_type=sj.constant.QuoteType.Tick,
            )

    def unsubscribe_ticks(self, stock_ids: list[str]) -> None:
        for sid in stock_ids:
            self.api.quote.unsubscribe(
                self._get_contract(sid),
                quote_type=sj.constant.QuoteType.Tick,
            )

    def subscribe_bidask(self, stock_ids: list[str]) -> None:
        for sid in stock_ids:
            self.api.quote.subscribe(
                self._get_contract(sid),
                quote_type=sj.constant.QuoteType.BidAsk,
            )

    def unsubscribe_bidask(self, stock_ids: list[str]) -> None:
        for sid in stock_ids:
            self.api.quote.unsubscribe(
                self._get_contract(sid),
                quote_type=sj.constant.QuoteType.BidAsk,
            )

    def backfill_ticks(
        self,
        stock_ids: list[str],
        start_time: Any = None,
        end_time: Any = None,
        emit: bool = True,
    ) -> dict[str, list[Tick]]:
        start_filter, end_filter = normalize_backfill_window(start_time, end_time)
        session_date = datetime.datetime.now().date()
        session_date_str = session_date.strftime("%Y-%m-%d")
        backfilled: dict[str, list[Tick]] = {}

        for stock_id in stock_ids:
            ticks: list[Tick] = []
            try:
                contract = self._get_contract(stock_id)
                ticks_data = self.api.ticks(contract, date=session_date_str)
                prices = list(getattr(ticks_data, "close", []) or [])
                volumes = list(getattr(ticks_data, "volume", []) or [])
                timestamps = list(getattr(ticks_data, "ts", []) or [])
                tick_types = list(getattr(ticks_data, "tick_type", []) or [])

                running_total = 0
                for ts_value, price, volume, tick_type in zip(
                    timestamps,
                    prices,
                    volumes,
                    tick_types,
                ):
                    tick_time = to_optional_datetime(
                        ts_value, default_date=session_date
                    )
                    if tick_time is None:
                        continue
                    current_time = tick_time.time()
                    if start_filter is not None and current_time < start_filter:
                        continue
                    if end_filter is not None and current_time > end_filter:
                        continue

                    running_total += int(volume or 0)
                    ticks.append(
                        Tick(
                            stock_id=stock_id,
                            price=float(price or 0.0),
                            volume=int(volume or 0),
                            total_volume=running_total,
                            time=tick_time,
                            tick_type=int(tick_type or 0),
                            source="trade",
                        )
                    )

                ticks = finalize_backfilled_ticks(ticks)

            except Exception:
                logger.exception(
                    "backfill_ticks: unable to backfill intraday ticks for %s", stock_id
                )
                ticks = []

            backfilled[stock_id] = ticks
            if emit:
                for tick in ticks:
                    self._emit_tick(tick)

        return backfilled

    # ── End RealtimeProvider ──────────────────────────────────────

    def __del__(self) -> None:
        with contextlib.suppress(Exception):
            self.api.logout()

    def session_params(self) -> dict[TWSession, Any]:
        return {
            TWSession.COMMON: SJStockOrderLot.Common,
            TWSession.INTRADAY_ODD: SJStockOrderLot.IntradayOdd,
            TWSession.AFTER_HOURS_ODD: SJStockOrderLot.Odd,
            TWSession.FIXING: SJStockOrderLot.Fixing,
        }

    def create_order(
        self,
        action: Action,
        stock_id: str,
        quantity: int,
        price: float | None = None,
        odd_lot: bool = False,
        market_order: bool = False,
        best_price_limit: bool = False,
        order_cond: OrderCondition = OrderCondition.CASH,
    ) -> str:
        if self.simulation and odd_lot:
            logger.warning(
                f"create_order: 永豐模擬環境不支援零股，{stock_id} 的 {quantity} 股不送單"
            )
            return ""

        contract = self._get_contract(stock_id)
        pinfo = self.get_price_info()

        if stock_id not in pinfo:
            # warning
            logging.warning(f"stock {stock_id} not in price info")
            return ""

        if stock_id not in pinfo:
            raise Exception(f"stock {stock_id} not in price info")

        if quantity <= 0:
            raise Exception(f"quantity must be positive, got {quantity}")

        plan = self._plan_order(
            action,
            stock_id,
            price,
            odd_lot=odd_lot,
            market_order=market_order,
            best_price_limit=best_price_limit,
        )
        if plan is None:
            return ""

        price_type = SJStockPriceType.LMT

        if plan.session is TWSession.FIXING:
            price = plan.fixing_price
        elif plan.limit_price is not None:
            price = plan.limit_price

        elif price is None:
            price = self.api.snapshots([contract])[0].close

        if action == Action.BUY:
            action = SJAction.Buy
        elif action == Action.SELL:
            action = SJAction.Sell

        daytrade_short = order_cond == OrderCondition.DAY_TRADING_SHORT
        daytrade_short = bool(daytrade_short)

        order_cond = {
            OrderCondition.CASH: "Cash",
            OrderCondition.MARGIN_TRADING: "MarginTrading",
            OrderCondition.SHORT_SELLING: "ShortSelling",
            OrderCondition.DAY_TRADING_LONG: "Cash",
            OrderCondition.DAY_TRADING_SHORT: "Cash",
        }[order_cond]

        order = self.api.Order(
            price=float(price),
            quantity=quantity,
            action=action,
            price_type=price_type,
            order_type=SJOrderType.ROD,
            order_cond=order_cond,
            daytrade_short=daytrade_short,
            account=self.api.stock_account,
            order_lot=plan.session_param,
            custom_field="FiNlAB",
        )
        trade = self.api.place_order(contract, order)

        self.trades[trade.status.id] = trade
        return trade.status.id

    def get_price_info(self) -> dict[str, dict[str, Any]]:
        ref = data.get("reference_price")
        return ref.set_index("stock_id").to_dict(orient="index")

    def update_trades(self) -> None:
        if self.api.stock_account is not None:
            self.api.update_status(self.api.stock_account)
        else:
            raise ValueError(
                "SinopacAccount: stock_account is None, please login first."
            )

        self.trades: dict[str, SJTrade] = {
            t.status.id: t for t in self.api.list_trades()
        }

    def update_order(
        self,
        order_id: str,
        price: float | None = None,
        quantity: int | None = None,
    ) -> None:
        if price is not None and quantity is not None:
            raise ValueError(
                "update_order: 永豐不能同時改價又減量，原委託沒有更動；請分兩次呼叫"
            )
        order = self.get_orders()[order_id]
        trade: SJTrade = self.trades[order_id]

        try:
            # Odd-lot orders can be reduced but not repriced. shioaji >= 1.7
            # returns OrderResult, not StockOrder, so read the lot directly.
            order_lot = trade.order.order_lot
            if price is not None and order_lot in (
                SJStockOrderLot.IntradayOdd,
                SJStockOrderLot.Odd,
            ):
                # cancel_quantity is cumulative (shares), so earlier reductions
                # must not be re-placed; read it before the SDK updates the trade.
                reduced = trade.status.cancel_quantity or 0
                cancelled = self._cancel(order_id)
                if _cancel_failed(cancelled):
                    logging.warning(
                        f"update_order: Cannot cancel order {order_id}: {cancelled.status.msg}"
                    )
                    return
                shares = self._confirmed_cancel_quantity(order_id, cancelled) - reduced
                if shares > 0:
                    self._replace_cancelled_odd_lot_order(order, shares, price)
            else:
                if price is None and quantity is None:
                    logger.warning(
                        f"update_order: No price or quantity provided for order {order_id}, skipping update."
                    )
                    return

                if price is not None and quantity is None:
                    self.api.update_order(trade, price=float(price))
                elif price is None and quantity is not None:
                    self.api.update_order(trade, qty=int(quantity))

        except ValueError as ve:
            logging.warning(
                f"update_order: Cannot update price of order {order_id}: {ve}"
            )

    def _confirmed_cancel_quantity(self, order_id: str, trade: Any) -> int:
        """刪單後等委託離開市場且成交＋刪除＝委託量（約 10 秒），回傳累計刪除股數；沒確認就報錯"""
        trade = trade or self.trades.get(order_id)
        for attempt in range(10):
            if attempt:
                time.sleep(1)
                try:
                    self.update_trades()
                except Exception as e:
                    logger.warning(f"update_order: 重查委託失敗: {e}")
                    continue
                trade = self.trades.get(order_id)
            if trade is None or trade.status.status not in ("Cancelled", "Filled"):
                continue
            cancelled = int(trade.status.cancel_quantity or 0)
            if cancelled + (trade.status.deal_quantity or 0) == trade.order.quantity:
                return cancelled
        raise RuntimeError(
            f"update_order: 已送出委託 {order_id} 的刪單，但無法確認刪除股數，未重下，"
            "請確認委託狀態後手動補單"
        )

    def _replace_cancelled_odd_lot_order(
        self, order: Order, shares: int, price: float | None
    ) -> None:
        """Re-place the remaining shares of an odd-lot order that was just cancelled.

        Shioaji cannot modify the price of an odd-lot order, so repricing is
        cancel-then-place. Once the cancel went through, any failure here
        leaves no working order, so it is raised instead of logged.
        """
        context = (
            f"odd-lot order {order.order_id} ({order.action.name} {order.stock_id} "
            f"{shares} shares @ {price}) was cancelled for repricing but could not "
            "be re-placed; the original order no longer exists, re-submit it manually"
        )
        try:
            new_order_id = self.create_order(
                action=order.action,
                stock_id=order.stock_id,
                quantity=shares,
                price=price,
                odd_lot=True,
            )
        except Exception as e:
            raise OddLotRepriceError(f"{context}: {e}") from e
        if not new_order_id:
            raise OddLotRepriceError(f"{context}: broker returned no order id")

    def cancel_order(self, order_id: str) -> None:
        cancelled = self._cancel(order_id)
        if _cancel_failed(cancelled):
            # 舊單可能仍有效，報錯讓 executor 不補下一張
            raise RuntimeError(
                f"cancel_order: 永豐刪單 {order_id} 失敗，委託可能仍在市場上，"
                f"請確認委託狀態（{cancelled.status.msg}）"
            )

    def _cancel(self, order_id: str) -> Any:
        self.update_trades()
        return self.api.cancel_order(self.trades[order_id])

    def get_position(self) -> Position:

        if self.api.stock_account is None:
            raise ValueError(
                "SinopacAccount: stock_account is None, please login first."
            )

        position = self.api.list_positions(self.api.stock_account, unit=SJUnit.Share)

        order_conditions = {
            "Cash": OrderCondition.CASH,
            "MarginTrading": OrderCondition.MARGIN_TRADING,
            "ShortSelling": OrderCondition.SHORT_SELLING,
        }

        ret = []

        for p in position:
            if not isinstance(p, SJStockPosition):
                continue

            ret.append(
                {
                    "stock_id": p.code,
                    "quantity": (
                        Decimal(p.quantity) / 1000
                        if p.direction == "Buy"
                        else -Decimal(p.quantity) / 1000
                    ),
                    "order_condition": order_conditions.get(
                        p.cond, OrderCondition.CASH
                    ),
                }
            )
        return Position.from_list(ret)

    def get_orders(self) -> dict[str, Order]:
        self.update_trades()
        return {t.status.id: trade_to_order(t) for name, t in self.trades.items()}

    def get_stocks(self, stock_ids: list[str]) -> dict[str, Stock]:
        contracts = [self._get_contract(s) for s in stock_ids]
        try:
            snapshots = self.api.snapshots(contracts)
        except Exception:
            time.sleep(10)
            contracts = [self._get_contract(s) for s in stock_ids]
            snapshots = self.api.snapshots(contracts)

        return {s.code: snapshot_to_stock(s) for s in snapshots}

    def get_total_balance(self) -> int:
        self._require_production_balance()

        if self.api.stock_account is None:
            raise ValueError(
                "SinopacAccount: stock_account is None, please login first."
            )

        lp = self.api.list_positions(self.api.stock_account, unit=SJUnit.Share)

        ac_pos = pd.DataFrame([p.dict() for p in lp])

        if len(ac_pos) == 0:
            return self.get_settlement() + self.get_cash()

        market_value = ac_pos.last_price * ac_pos.quantity
        long_value = market_value * (1 - 1.425 / 1000) * (1 - 3 / 1000)
        # A short position is worth its collateral and margin minus the cost
        # of buying the shares back.
        short_value = (
            ac_pos.collateral
            + ac_pos.short_sale_margin
            - market_value * (1 + 1.425 / 1000)
        )
        position_value = long_value.mask(ac_pos.direction == SJAction.Sell, short_value)
        return (
            (
                position_value
                - ac_pos.get("margin_purchase_amount", 0)
                - ac_pos.get("interest", 0)
            ).sum()
            + self.get_settlement()
            + self.get_cash()
        )

    def _require_production_balance(self) -> None:
        if self.simulation:
            raise NotImplementedError(
                "永豐模擬環境沒有提供現金與交割款查詢，請自行指定總資金"
                "（例如 Position.from_report(report, fund=1000000)）"
            )

    def get_cash(self) -> int:
        self._require_production_balance()
        balance = self.api.account_balance()
        # 查詢失敗時 SDK 回傳 acc_balance=0 並把原因寫在 errmsg
        if getattr(balance, "errmsg", ""):
            raise RuntimeError(f"get_cash: 查詢銀行餘額失敗: {balance.errmsg}")
        return int(balance.acc_balance)

    def get_settlement(self) -> int:
        self._require_production_balance()

        if self.api.stock_account is None:
            raise ValueError(
                "SinopacAccount: stock_account is None, please login first."
            )

        tw_now = datetime.datetime.utcnow() + datetime.timedelta(hours=8)
        settlements = self.api.settlements(self.api.stock_account)

        # Settlement time is at 3:00 AM
        def settlement_time(date: datetime.date) -> datetime.datetime:
            t = datetime.time(3, 0)
            return datetime.datetime.combine(date, t)

        total = 0
        for settlement in settlements:
            if not isinstance(settlement, SJSettlementV1):
                logger.warning(
                    f"Settlement {settlement} is not an instance of SettlementV1, skipping."
                )
                continue
            if settlement_time(settlement.date) > tw_now:
                total += int(settlement.amount)
        return total

    def sep_odd_lot_order(self) -> bool:
        return True

    def get_market(self) -> TWMarket:
        return TWMarket()


class SinopacUSAccount(Account):
    """永豐複委託美股帳戶（shioaji 1.8.0 起的 IntlAccount）

    數量都是股數；帳上的小數股照實列在部位，下單只送整數股。美股不能改價，改價是刪單後重下。
    帳戶淨值還沒有用真帳號對帳，get_total_balance 先報錯。
    """

    required_module = "shioaji"
    module_version = "1.8.0"

    def __init__(
        self,
        api_key: str | None = None,
        secret_key: str | None = None,
        certificate_person_id: str | None = None,
        certificate_password: str | None = None,
        certificate_path: str | None = None,
        account_id: str | None = None,
        simulation: bool = False,
    ) -> None:
        """account_id：有多個複委託帳戶時指定用哪一個；simulation=True 連永豐模擬環境（不需要憑證）"""
        intl = getattr(getattr(sj, "AccountType", None), "Intl", None)
        if intl is None:
            raise ImportError(
                "永豐複委託美股需要 shioaji 1.8.0 以上：pip install -U shioaji"
            )
        self.api, _ = _login(
            api_key,
            secret_key,
            certificate_person_id,
            certificate_password,
            certificate_path,
            simulation,
        )
        accounts = [
            a
            for a in self.api.list_accounts()
            if a.account_type == intl and account_id in (None, a.account_id)
        ]
        if len(accounts) != 1:
            raise ValueError(
                f"找到 {len(accounts)} 個符合的永豐複委託帳戶（account_id={account_id}）；"
                "沒有就請先開立複委託並簽署 API，有多個請用 account_id 指定"
            )
        self.account = accounts[0]
        if not self.account.signed:
            # 沒簽署時模擬環境下單會回 406，委託卻已送進模擬帳戶
            raise ValueError(
                "永豐複委託帳戶還沒完成 API 簽署與模擬測試（signed=False），完成後才能查帳與下單"
            )

    def __del__(self) -> None:
        with contextlib.suppress(Exception):
            self.api.logout()

    def _contract(self, stock_id: str) -> Any:
        contract = self.api.contracts.get(stock_id, region="US")
        if contract is None:
            raise KeyError(f"永豐查不到美股代號 {stock_id}")
        return contract

    def create_order(
        self,
        action: Action,
        stock_id: str,
        quantity: float,
        price: float | None = None,
        odd_lot: bool = False,
        market_order: bool = False,
        best_price_limit: bool = False,
        order_cond: OrderCondition = OrderCondition.CASH,
    ) -> str:
        """quantity 是股數；只送整數股、現股、當日有效（DAY），不足 1 股不送"""
        if order_cond != OrderCondition.CASH or best_price_limit:
            raise ValueError("永豐複委託美股只能現股買賣，也沒有漲跌停價")
        quantity = Decimal(str(quantity))
        shares = int(quantity)
        if shares != quantity:
            logger.warning(
                f"create_order: 券商只收整數股，{stock_id} 的 {quantity} 股只送 {shares} 股"
            )
        if shares < 1:
            return ""

        if market_order:
            price_type, price = "MKT", 0
        else:
            if price is None:
                price = self.get_price([stock_id])[stock_id]
            # 買進往下、賣出往上取到跳動單位，不比指定的價格差
            direction = "floor" if action == Action.BUY else "ceil"
            price = _round_to_us_tick(float(price), direction)
            price_type, price = "LMT", Decimal(str(price))

        order = sj.StockOrder(
            action="Buy" if action == Action.BUY else "Sell",
            price=price,
            quantity=shares,
            price_type=price_type,
            time_in_force="DAY",
            account=self.account,
        )
        trade = self.api.place_order(self._contract(stock_id), order)
        if trade.status.status == "Failed" or not trade.status.id:
            raise RuntimeError(f"永豐複委託下單失敗：{trade.status.msg}")
        return trade.status.id

    def update_order(
        self,
        order_id: str,
        price: float | None = None,
        quantity: float | None = None,
    ) -> None:
        """美股不能改價：刪單確認後，把刪掉的股數用新價格重下；刪單被拒或沒確認就不重下"""
        if price is None or quantity is not None:
            raise NotImplementedError("永豐複委託美股只支援改價（刪單後重下）")
        trade = self.get_orders()[order_id].org_order
        cancelled = trade.status.cancel_quantity or 0
        try:
            self._cancel(trade)
        except Exception as e:
            logger.warning(f"update_order: {e}，不重下")
            return
        shares = (trade.status.cancel_quantity or 0) - cancelled
        try:
            self.create_order(
                map_action(trade.order.action), trade.contract.code, shares, price
            )
        except Exception as e:
            raise RuntimeError(
                f"update_order: 委託 {order_id} 已刪單，但 {shares} 股用新價格重下失敗，請手動補單：{e}"
            ) from e

    def cancel_order(self, order_id: str) -> None:
        self._cancel(self.get_orders()[order_id].org_order)

    def _cancel(self, trade: Any) -> None:
        """刪單後等券商確認已刪或已全部成交（約 10 秒），否則報錯：被拒（例如剛下單就刪的 -2054）、
        回報 Failed（刪單被拒，委託還在）或沒確認，委託都可能仍在市場上"""
        if _us_maybe_live(trade):
            raise RuntimeError(
                f"永豐複委託 {trade.status.id} 之前的刪改單被拒（{trade.status.msg}），"
                "委託可能仍在市場上，請到永豐確認並處理後再執行"
            )
        self.api.cancel_order(trade)
        for attempt in range(10):
            if attempt:
                time.sleep(1)
                self.api.update_status(trade=trade)
            if trade.status.status in ("Cancelled", "Filled"):
                return
        raise RuntimeError(
            f"永豐複委託刪單 {trade.status.id} 沒有確認，委託可能仍在市場上，"
            f"請確認委託狀態（{trade.status.msg}）"
        )

    def get_orders(self) -> dict[str, Order]:
        """每次都向券商重抓：SDK 的委託快取台北 06:00 換日，重新連線後也不會自己補"""
        acct = self.account
        self.api.update_status(acct)
        mine = (acct.account_type, acct.broker_id, acct.account_id)
        return {
            t.status.id: _us_trade_to_order(t)
            for t in self.api.list_trades()
            if (a := t.order.account) is not None
            and (a.account_type, a.broker_id, a.account_id) == mine
        }

    def get_stocks(self, stock_ids: list[str]) -> dict[str, Stock]:
        """即時報價取 snapshots；庫存的 market_price 是後台參考價，不當即時價"""
        snapshots = self.api.snapshots([self._contract(s) for s in stock_ids])
        return {s.code: snapshot_to_stock(s) for s in snapshots}

    def get_position(self) -> Position:
        """股數保留券商回報的小數，不捨去"""
        return Position.from_list(
            [
                {
                    "stock_id": p.code,
                    "quantity": p.quantity,
                    "order_condition": OrderCondition.CASH,
                }
                for p in self.api.list_positions(self.account)
            ]
        )

    def get_cash(self) -> float:
        """美元現金餘額（balance）：不受委託影響；買單一送出就扣的 buying_power 不算現金"""
        return float(self.api.account_balance(self.account, currency="USD").balance)

    def get_settlement(self) -> float:
        """未交割款（美元，已含費用，正數應收、負數應付）；當日成交隔天才會列入"""
        rows = self.api.settlements(self.account)
        if any(r.currency != "USD" for r in rows):
            raise ValueError("永豐複委託有非美元的未交割款，不能直接加總")
        return float(sum(r.net_amount for r in rows))

    def get_total_balance(self) -> float:
        raise NotImplementedError(
            "永豐複委託的帳戶淨值還沒有用真帳號對帳：文件沒寫現金餘額是否已含未交割款，"
            "當日成交也要隔天才列入未交割，直接加總可能重複或漏算。"
            "請傳入固定的 total_balance，或自行用 get_cash()、get_settlement() 與持股市值計算"
        )

    def sep_odd_lot_order(self) -> bool:
        return False

    def support_best_price_limit(self) -> bool:
        return False

    def get_market(self) -> USMarket:
        return USMarket()


def _us_maybe_live(trade: Any) -> bool:
    """刪改單被拒時委託也會標成 Failed：券商接受過股數又還有剩餘，就可能還在市場上。
    被拒的新單（例如非交易時段的市價單）也有委託書號，但券商接受的股數（order_quantity）是 0"""
    s = trade.status
    left = trade.order.quantity - (s.deal_quantity or 0) - (s.cancel_quantity or 0)
    return s.status == "Failed" and (s.order_quantity or 0) > 0 and left > 0


def _us_trade_to_order(trade: Any) -> Order:
    """美股數量是股數（Decimal，可能有小數）；價格轉成 float，executor 才能和報價比較；
    可能還在市場上的 Failed 當成 NEW，executor 才不會略過它補下新單"""
    status = trade.status.status
    return Order(
        order_id=trade.status.id,
        stock_id=trade.contract.code,
        action=map_action(trade.order.action),
        price=float(trade.order.price),
        quantity=trade.order.quantity,
        filled_quantity=trade.status.deal_quantity or 0,
        status=OrderStatus.NEW if _us_maybe_live(trade) else map_trade_status(status),
        order_condition=OrderCondition.CASH,
        time=trade.status.order_datetime,
        org_order=trade,
    )


def _cancel_failed(trade: Any) -> bool:
    """shioaji 刪單被拒時不一定拋例外，而是回傳狀態為 Failed 的 Trade"""
    status = getattr(trade, "status", None)
    return getattr(status, "status", None) == "Failed"


def map_trade_status(status: str) -> OrderStatus:
    return {
        "PendingSubmit": OrderStatus.NEW,
        "PreSubmitted": OrderStatus.NEW,
        "Submitted": OrderStatus.NEW,
        "Failed": OrderStatus.CANCEL,
        "Cancelled": OrderStatus.CANCEL,
        "Filled": OrderStatus.FILLED,
        "Filling": OrderStatus.PARTIALLY_FILLED,
        "PartFilled": OrderStatus.PARTIALLY_FILLED,
    }[status]


def map_order_condition(order_condition: str) -> OrderCondition:
    return {
        "Cash": OrderCondition.CASH,
        "MarginTrading": OrderCondition.MARGIN_TRADING,
        "ShortSelling": OrderCondition.SHORT_SELLING,
    }[order_condition]


def map_action(action: str) -> Action:
    return {"Buy": Action.BUY, "Sell": Action.SELL}[action]


def trade_to_order(trade: SJTrade) -> Order:
    """將 shioaji package 的委託單轉換成 finlab 格式"""
    action = map_action(trade.order.action)
    status = map_trade_status(trade.status.status)
    order_condition = map_order_condition(trade.order.order_cond)

    # calculate order condition
    if trade.order.daytrade_short and order_condition == OrderCondition.CASH:
        order_condition = OrderCondition.DAY_TRADING_SHORT

    # calculate quantity
    # calculate filled quantity
    quantity = Decimal(trade.order.quantity)
    filled_quantity = Decimal(trade.status.deal_quantity)

    odd_lot = trade.order.order_lot in ("IntradayOdd", "Odd")
    if odd_lot:
        quantity /= 1000
        filled_quantity /= 1000

    return Order(
        order_id=trade.status.id,
        stock_id=trade.contract.code,
        action=action,
        price=(
            trade.order.price
            if trade.status.modified_price == 0
            else trade.status.modified_price
        ),
        quantity=quantity,
        filled_quantity=filled_quantity,
        status=status,
        order_condition=order_condition,
        time=trade.status.order_datetime,
        org_order=trade,
        odd_lot=odd_lot,
    )


def snapshot_to_stock(snapshot: Any) -> Stock:
    """將 shioaji 股價行情轉換成 finlab 格式"""
    d = snapshot
    return Stock(
        stock_id=d.code,
        open=d.open,
        high=d.high,
        low=d.low,
        close=d.close,
        bid_price=d.buy_price,
        ask_price=d.sell_price,
        bid_volume=d.buy_volume,
        ask_volume=d.sell_volume,
        pct_change=to_optional_float(getattr(d, "change_rate", None)),
    )
