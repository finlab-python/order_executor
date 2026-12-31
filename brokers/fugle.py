from __future__ import annotations

import copy
import datetime
import logging
import math
import os
import time
from configparser import ConfigParser
from decimal import Decimal
from functools import cached_property
from threading import Thread
from typing import Any, Literal

import numpy as np
import requests
from esun_trade.constant import Action, APCode, PriceFlag, Trade
from esun_trade.constant import Action as fugleAction
from esun_trade.order import OrderObject
from esun_trade.sdk import SDK
from esun_trade.util import set_password, setup_keyring

from finlab import data
from finlab.markets.tw import TWMarket
from ..core.account import Order, Stock, TWSession, TWStockAccount
from ..core.enums import *
from ..core.position import Position
from ..core.realtime_helpers import (
    build_bidask_from_quote,
    build_ticks_from_intraday_trade_rows,
)
from ..core.realtime_models import (
    BidAsk,
    ConnectionState,
    Fill,
    OrderUpdate,
    Tick,
)
from ..core.realtime_normalizers import (
    calculate_tick_pct_change,
    get_first_valid_float,
)
from ..core.realtime_provider import RealtimeProvider

trades: dict[str, dict[str, Order]] = {}
threads: dict[str, Thread] = {}
callbacks: dict[str, Any] = {}


class FugleAccount(TWStockAccount, RealtimeProvider):
    required_module = "esun_trade"

    def __init__(
        self,
        config_path: str = "./config.ini.example",
        market_api_key: str | None = None,
    ) -> None:

        self.check_version()
        self.market = "tw_stock"

        # Support both ESUN_* (new) and FUGLE_* (legacy) environment variables
        if "ESUN_CONFIG_PATH" in os.environ:
            config_path = os.environ["ESUN_CONFIG_PATH"]
        elif "FUGLE_CONFIG_PATH" in os.environ:
            config_path = os.environ["FUGLE_CONFIG_PATH"]

        if "ESUN_MARKET_API_KEY" in os.environ:
            market_api_key = os.environ["ESUN_MARKET_API_KEY"]
        elif "FUGLE_MARKET_API_KEY" in os.environ:
            market_api_key = os.environ["FUGLE_MARKET_API_KEY"]

        self.timestamp_for_get_position = datetime.datetime(2021, 1, 1)

        # 讀取設定檔
        config = ConfigParser()
        config.read(config_path)
        # 將設定檔內容寫至 SDK 中，並確認是否已設定密碼
        if not os.path.isfile(config_path):
            raise Exception("無法找到 config 檔案")

        # Support both ESUN_* (new) and FUGLE_* (legacy) environment variables for passwords
        account_password = os.environ.get("ESUN_ACCOUNT_PASSWORD") or os.environ.get(
            "FUGLE_ACCOUNT_PASSWORD"
        )
        cert_password = os.environ.get("ESUN_CERT_PASSWORD") or os.environ.get(
            "FUGLE_CERT_PASSWORD"
        )

        if account_password and cert_password:
            setup_keyring(config["User"]["Account"])
            set_password(
                "esun_trade_sdk:account", config["User"]["Account"], account_password
            )
            set_password(
                "esun_trade_sdk:cert", config["User"]["Account"], cert_password
            )

        sdk = SDK(config)
        sdk.login()
        self.sdk = sdk
        self._market_config = config
        self.market_api_key = market_api_key
        self.user_account = config["User"]["Account"]

        global trades, threads
        trades[self.user_account] = {}

        self._init_realtime()

        # 註冊接收委託回報的 callback；SDK 一個事件只留一個 callback，realtime 也從這裡送
        @self.sdk.on("order")
        def on_order(order: dict[str, Any]) -> None:

            try:
                order_id = self.get_org_order_id(order)
                global trades, callbacks
                finlab_order = create_finlab_order(order)
                trades[self.user_account][order_id] = finlab_order
                # 中間回報不算結果，回呼留到取消、全部成交或券商回錯誤碼才取出，只執行一次
                if finlab_order.status in (
                    OrderStatus.CANCEL,
                    OrderStatus.FILLED,
                ) or str(order.get("err_code", "")).strip("0"):
                    callback_func = callbacks.pop(self.user_account + order_id, None)
                    if callback_func is not None:
                        callback_func(finlab_order)
            except Exception as e:
                import traceback

                traceback.print_exc()
                logging.warning(f"on_order: Cannot process order {order}: {e}")

            if self._realtime_connected:
                self._realtime_on_order(order)

        if self.user_account not in threads:
            self.thread = Thread(target=self.sdk.connect_websocket)
            self.thread.daemon = True
            self.thread.start()

    # ── RealtimeProvider implementation ──────────────────────────────

    def connect_realtime(self) -> None:
        if self._realtime_connected:
            return

        order_condition_map: dict[str, OrderCondition] = {
            "0": OrderCondition.CASH,
            "3": OrderCondition.MARGIN_TRADING,
            "4": OrderCondition.SHORT_SELLING,
            "9": OrderCondition.DAY_TRADING_LONG,
            "A": OrderCondition.DAY_TRADING_SHORT,
        }

        def _on_order(data: dict[str, Any]) -> None:
            try:
                order_id = self.get_org_order_id(data)
                action = Action.BUY if data["buy_sell"] == "B" else Action.SELL
                status = OrderStatus.NEW
                org_qty = float(data.get("org_qty", 0))
                mat_qty = float(data.get("mat_qty", 0))
                cel_qty = float(data.get("cel_qty", 0))
                if org_qty == mat_qty and mat_qty > 0:
                    status = OrderStatus.FILLED
                elif (
                    round(org_qty - mat_qty - cel_qty, 3) > 0
                    and data.get("celable", "1") == "1"
                ):
                    # 減量過但還有剩餘量可取消，仍是有效委託
                    status = (
                        OrderStatus.PARTIALLY_FILLED if mat_qty > 0 else OrderStatus.NEW
                    )
                elif cel_qty > 0:
                    status = OrderStatus.CANCEL
                elif mat_qty > 0:
                    status = OrderStatus.PARTIALLY_FILLED

                if "ord_date" in data:
                    t = datetime.datetime.strptime(
                        data["ord_date"] + data["ord_time"], "%Y%m%d%H%M%S%f"
                    )
                else:
                    t = datetime.datetime.now()

                self._emit_order_update(
                    OrderUpdate(
                        order_id=order_id,
                        stock_id=data.get("stock_no", ""),
                        action=action,
                        price=float(data.get("od_price", 0)),
                        quantity=org_qty,
                        filled_quantity=mat_qty,
                        status=status,
                        order_condition=order_condition_map.get(
                            data.get("trade", "0"), OrderCondition.CASH
                        ),
                        time=t,
                        org_event=data,
                    )
                )
            except Exception:
                logging.exception("Error in realtime on_order handler")

        # 不另外 sdk.on("order")：會蓋掉 __init__ 的 on_order（零股改價重下靠它）
        self._realtime_on_order = _on_order

        @self.sdk.on("dealt")
        def _on_dealt(data: dict[str, Any]) -> None:
            try:
                if isinstance(data, dict):
                    t = datetime.datetime.strptime(
                        f"{(datetime.datetime.utcnow() + datetime.timedelta(hours=8)).date()!s} {data['mat_time']}",
                        "%Y-%m-%d %H%M%S%f",
                    )
                    self._emit_fill(
                        Fill(
                            order_id=data.get("ord_no", ""),
                            stock_id=data.get("stock_no", ""),
                            action=Action.BUY
                            if data.get("buy_sell") == "B"
                            else Action.SELL,
                            price=float(data.get("mat_price", 0)),
                            quantity=float(data.get("mat_qty", 0)),
                            time=t,
                            org_event=data,
                        )
                    )
            except Exception:
                logging.exception("Error in realtime on_dealt handler")

        self._realtime_connected = True
        self._emit_connection(ConnectionState.CONNECTED)
        logging.info("Fugle realtime connected")

    def disconnect_realtime(self) -> None:
        if not self._realtime_connected:
            return
        self.unsubscribe_balances()
        self._realtime_connected = False
        self._emit_connection(ConnectionState.DISCONNECTED)
        logging.info("Fugle realtime disconnected")

    def subscribe_ticks(self, stock_ids: list[str]) -> None:
        raise NotImplementedError("Fugle/Esun SDK does not support tick streaming")

    def unsubscribe_ticks(self, stock_ids: list[str]) -> None:
        raise NotImplementedError("Fugle/Esun SDK does not support tick streaming")

    def subscribe_bidask(self, stock_ids: list[str]) -> None:
        raise NotImplementedError("Fugle/Esun SDK does not support bidask streaming")

    def unsubscribe_bidask(self, stock_ids: list[str]) -> None:
        raise NotImplementedError("Fugle/Esun SDK does not support bidask streaming")

    @cached_property
    def _market_sdk(self) -> Any:
        from esun_marketdata import EsunMarketdata

        sdk = EsunMarketdata(self._market_config)
        sdk.login()
        return sdk

    def _get_marketdata_json(
        self, endpoint: Literal["quote", "trades"], symbol: str, **params: Any
    ) -> dict[str, Any]:
        if self.market_api_key:
            response = requests.get(
                f"https://api.fugle.tw/marketdata/v1.0/stock/intraday/{endpoint}/{symbol}",
                headers={"X-API-KEY": self.market_api_key},
                params=params or None,
            )
            response.raise_for_status()
            return response.json()

        intraday = self._market_sdk.rest_client.stock.intraday
        fetch = intraday.quote if endpoint == "quote" else intraday.trades
        payload = fetch(symbol=symbol, **params)
        # The SDK returns the JSON error body even for unsuccessful HTTP responses.
        if "statusCode" in payload:
            raise ValueError(f"E.SUN {endpoint} failed ({payload['statusCode']})")
        return payload

    def backfill_ticks(
        self,
        stock_ids: list[str],
        start_time: Any = None,
        end_time: Any = None,
        emit: bool = True,
    ) -> dict[str, list[Tick]]:
        backfilled: dict[str, list[Tick]] = {}
        session_date = datetime.datetime.now().date()

        for stock_id in stock_ids:
            ticks: list[Tick] = []
            try:
                quote = self._get_marketdata_json("quote", stock_id)
                prev_close = get_first_valid_float(
                    quote,
                    "previousClose",
                    "referencePrice",
                    "reference_price",
                )
                pct_change = get_first_valid_float(
                    quote,
                    "changePercent",
                    "pct_change",
                    "pctChange",
                )

                rows: list[dict[str, Any]] = []
                offset = 0
                limit = 500
                seen_pages: set[tuple[int, Any, Any]] = set()
                while True:
                    payload = self._get_marketdata_json(
                        "trades",
                        stock_id,
                        limit=limit,
                        offset=offset,
                    )
                    page_rows = (
                        payload.get("data", []) if isinstance(payload, dict) else []
                    )
                    if not page_rows:
                        break

                    page_marker = (
                        len(page_rows),
                        page_rows[0].get("serial"),
                        page_rows[-1].get("serial"),
                    )
                    if page_marker in seen_pages:
                        break
                    seen_pages.add(page_marker)
                    rows.extend(page_rows)

                    if len(page_rows) < limit:
                        break
                    offset += len(page_rows)

                ticks = build_ticks_from_intraday_trade_rows(
                    stock_id=stock_id,
                    rows=rows,
                    session_date=session_date,
                    prev_close=prev_close,
                    pct_change=pct_change,
                    start_time=start_time,
                    end_time=end_time,
                )

            except Exception:
                logging.exception(
                    "backfill_ticks: unable to backfill intraday ticks for %s", stock_id
                )
                ticks = []

            backfilled[stock_id] = ticks
            if emit:
                for tick in ticks:
                    self._emit_tick(tick)

        return backfilled

    def get_bidask_snapshot(
        self,
        stock_ids: list[str],
        emit: bool = True,
    ) -> dict[str, BidAsk]:
        backfilled: dict[str, BidAsk] = {}
        for stock_id in stock_ids:
            try:
                quote = self._get_marketdata_json("quote", stock_id)
                bidask = build_bidask_from_quote(stock_id, quote)
                backfilled[stock_id] = bidask
                if emit:
                    self._emit_bidask(bidask)
            except Exception:
                logging.exception(
                    "get_bidask_snapshot: unable to fetch top5 snapshot for %s",
                    stock_id,
                )
        return backfilled

    # ── End RealtimeProvider ──────────────────────────────────────

    def session_params(self) -> dict[TWSession, Any]:
        return {
            TWSession.COMMON: APCode.Common,
            TWSession.INTRADAY_ODD: APCode.IntradayOdd,
            TWSession.AFTER_HOURS_ODD: APCode.Odd,
            TWSession.FIXING: APCode.AfterMarket,
        }

    def create_order(
        self,
        action: Action,
        stock_id: str,
        quantity: int,
        price: float | None = None,
        odd_lot: bool = False,
        best_price_limit: bool = False,
        market_order: bool = False,
        order_cond: OrderCondition = OrderCondition.CASH,
    ) -> str | None:

        if quantity <= 0:
            raise ValueError("quantity should be larger than zero")

        plan = self._plan_order(
            action,
            stock_id,
            price,
            odd_lot=odd_lot,
            market_order=market_order,
            best_price_limit=best_price_limit,
        )
        if plan is None:
            return None

        fugle_action = fugleAction.Buy if action == Action.BUY else fugleAction.Sell

        if plan.session is TWSession.FIXING:
            price = plan.fixing_price

        elif plan.limit_price is not None:
            # 漲跌停旗標指的是哪一盤文件沒寫，收盤後的預約單可能用到今天的，改送那一盤的數字
            price = plan.limit_price

        price_flag = PriceFlag.Limit if price else PriceFlag.Flat

        order_cond = {
            OrderCondition.CASH: Trade.Cash,
            OrderCondition.MARGIN_TRADING: Trade.Margin,
            OrderCondition.SHORT_SELLING: Trade.Short,
            # 現股當沖先買後賣：買進端是一般現股單（Trade.DayTrading "9" 僅用於帳務）
            OrderCondition.DAY_TRADING_LONG: Trade.Cash,
            OrderCondition.DAY_TRADING_SHORT: Trade.DayTradingSell,
        }[order_cond]

        params = {
            "buy_sell": fugle_action,
            "stock_no": stock_id,
            "quantity": quantity,
            "ap_code": plan.session_param,
            "price_flag": price_flag,
            "trade": order_cond,
            "price": price,
        }

        order = OrderObject(**params)

        try:
            ret = self.sdk.place_order(order)
        except Exception as e:
            logging.warning(f"create_order: Cannot create order of {params}: {e}")
            return None

        return self.get_org_order_id(ret)

    def update_order(
        self,
        order_id: str,
        price: float | None = None,
    ) -> None:

        global trades, callbacks

        if isinstance(price, int):
            price = float(price)

        if (
            order_id not in trades[self.user_account]
            or trades[self.user_account][order_id].org_order.get("kind", "") == "ACK"
        ):
            self.get_orders()

        if order_id not in trades[self.user_account]:
            logging.warning(
                f"update_order: Order id {order_id} not found, cannot update the price."
            )

        if price is not None:
            try:
                if trades[self.user_account][order_id].org_order["ap_code"] == "5":
                    fugle_order = trades[self.user_account][order_id].org_order
                    action = (
                        Action.BUY if fugle_order["buy_sell"] == "B" else Action.SELL
                    )
                    stock_id = fugle_order["stock_no"]
                    # 零股要用股數算：cel_qty 以張計，100 股會被 int() 算成 0
                    user_cancel_shares = float(fugle_order["cel_qty_share"])

                    def callback(order: Order) -> bool:
                        if order.status == OrderStatus.CANCEL:
                            # 委託回報（ACK）沒有股數欄位，重查委託明細
                            orders = self.get_orders()
                            all_canceled_shares = float(
                                orders[order_id].org_order["cel_qty_share"]
                            )
                            quantity = int(all_canceled_shares - user_cancel_shares)
                            if quantity <= 0:
                                logging.error(
                                    f"update_order: 零股委託 {order_id}（{stock_id}）改價時，"
                                    "委託明細查不到新取消的股數，沒有重下，請確認委託狀態"
                                )
                                return False
                            new_order_id = self.create_order(
                                action=action,
                                stock_id=stock_id,
                                quantity=quantity,
                                price=price,
                                odd_lot=True,
                            )
                            if new_order_id is None:
                                logging.error(
                                    f"update_order: 零股委託 {order_id}（{stock_id} {quantity} 股）"
                                    f"改價時原單已取消，但以新價格 {price} 重下失敗，需手動重下"
                                )
                                return False
                            return True
                        return False

                    # 刪單回報可能在 _cancel 返回前就到，先掛回呼；刪單沒被接受就還原
                    key = self.user_account + order_id
                    previous = callbacks.get(key)
                    callbacks[key] = callback
                    accepted = False
                    try:
                        accepted = self._cancel(order_id)
                    finally:
                        if not accepted and callbacks.get(key) is callback:
                            if previous is None:
                                callbacks.pop(key, None)
                            else:
                                callbacks[key] = previous
                else:
                    self.sdk.modify_price(
                        trades[self.user_account][order_id].org_order, price
                    )
            except ValueError as ve:
                logging.warning(
                    f"update_order: Cannot update price of order {order_id}: {ve}"
                )

    def cancel_order(self, order_id: str) -> None:
        # 使用者要刪單，先前改價還在等的重下就作廢
        callbacks.pop(self.user_account + order_id, None)
        if not self._cancel(order_id):
            # 舊單可能仍有效，報錯讓 executor 不補下一張
            raise RuntimeError(
                f"cancel_order: 刪單 {order_id} 失敗，委託可能仍在市場上，請確認委託狀態"
            )

    def _cancel(self, order_id: str) -> bool:
        """回傳券商是否接受刪單；沒成功就不能當成已刪，改價也不能掛重下的回呼"""
        global trades
        if (
            order_id not in trades[self.user_account]
            or trades[self.user_account][order_id].org_order.get("kind", "") == "ACK"
        ):
            trades[self.user_account] = self.get_orders()

        try:
            self.sdk.cancel_order(trades[self.user_account][order_id].org_order)
        except Exception as e:
            logging.warning(f"cancel_order: Cannot cancel order {order_id}: {e}")
            return False
        return True

    def get_org_order_id(self, org_order: dict[str, Any]) -> str:
        order_id = org_order["ord_no"]
        if order_id == "":
            order_id = org_order["pre_ord_no"]
        return order_id

    def get_orders(self) -> dict[str, Order]:

        global trades
        success = False
        fetch_count = 0

        while not success:
            try:
                orders = self.sdk.get_order_results()
                success = True
            except Exception as e:
                logging.warning("get_orders: Cannot get orders, sleep for 1 minute")
                fetch_count += 1
                time.sleep(60)
                if fetch_count > 5:
                    logging.exception(
                        "get_orders: Cannot get orders, try 5 times, raise error"
                    )
                    raise Exception("Cannot get orders") from e

        ret: dict[str, Order] = {}
        for o in orders:
            order_id = self.get_org_order_id(o)
            ret[order_id] = create_finlab_order(o)
        trades[self.user_account] = ret

        return copy.deepcopy(ret)

    def get_stocks(self, stock_ids: list[str]) -> dict[str, Stock]:
        ret: dict[str, Stock] = {}
        for s in stock_ids:
            try:
                json_response = self._get_marketdata_json("quote", s)
                ret[s] = to_finlab_stock(json_response)

                # 今天還沒成交時用今日參考價（除權息日不等於昨收）；沒有參考價時，下單由參考價表補
                if math.isnan(ret[s].close) and json_response.get("referencePrice"):
                    ret[s].close = json_response["referencePrice"]

            except Exception as e:
                logging.warning(f"Fugle API: cannot get stock {s}")
                logging.warning(e)

        return ret

    def get_position(self) -> Position:
        order_condition: dict[str, OrderCondition] = {
            "0": OrderCondition.CASH,
            "3": OrderCondition.MARGIN_TRADING,
            "4": OrderCondition.SHORT_SELLING,
            "9": OrderCondition.DAY_TRADING_LONG,
            "A": OrderCondition.DAY_TRADING_SHORT,
        }

        now = datetime.datetime.now()

        total_seconds = (now - self.timestamp_for_get_position).total_seconds()

        if total_seconds < 10:
            time.sleep(10)

        inv = self.sdk.get_inventories()
        self.timestamp_for_get_position = now

        ret: list[dict[str, Any]] = []
        for i in inv:
            o = order_condition[i["trade"]]
            qty_l, qty_bm, qty_sm = int(i["qty_l"]), int(i["qty_bm"]), int(i["qty_sm"])

            if o == OrderCondition.SHORT_SELLING:
                # 融券庫存：今賣成交增加、今買回補減少，qty_c（現償）負號為減庫存
                shares = -(qty_l + qty_sm - qty_bm + int(i["qty_c"]))
            else:
                shares = qty_l + qty_bm - qty_sm
            total_qty = Decimal(shares) / 1000

            if total_qty != 0:
                ret.append(
                    {
                        "stock_id": i["stk_no"],
                        "quantity": total_qty,
                        "order_condition": o,
                    }
                )

        return Position.from_list(ret)

    def get_total_balance(self) -> int:
        # get bank balance
        bank_balance = self.get_cash()

        # get settlements
        settlements = self.get_settlement()

        # get position balance
        account_balance = sum(
            int(inv["value_mkt"]) for inv in self.sdk.get_inventories()
        )
        return bank_balance + settlements + account_balance

    def get_cash(self) -> int:
        return self.sdk.get_balance()["available_balance"]

    def get_settlement(self) -> int:
        tw_now = datetime.datetime.utcnow() + datetime.timedelta(hours=8)
        settlements = self.sdk.get_settlements()
        return sum(
            int(settlement["price"])
            for settlement in settlements
            if datetime.datetime.strptime(
                settlement["c_date"] + " 10:00", "%Y%m%d %H:%M"
            )
            > tw_now
        )

    def support_day_trade_condition(self) -> bool:
        return True

    def on_trades(self, func: Any) -> None:

        order_condition: dict[str, OrderCondition] = {
            "0": OrderCondition.CASH,
            "3": OrderCondition.MARGIN_TRADING,
            "4": OrderCondition.SHORT_SELLING,
            "9": OrderCondition.DAY_TRADING_LONG,
            "A": OrderCondition.DAY_TRADING_SHORT,
        }

        @self.sdk.on("dealt")
        def on_dealt(data: dict[str, Any]) -> None:
            if isinstance(data, dict):
                time = (
                    (
                        datetime.datetime.strptime(
                            f"{(datetime.datetime.utcnow() + datetime.timedelta(hours=8)).date()!s} {data['mat_time']}",
                            "%Y-%m-%d %H%M%S%f",
                        )
                        - datetime.timedelta(hours=8)
                    )
                    .replace(tzinfo=datetime.timezone(datetime.timedelta(hours=8)))
                    .isoformat()
                )

                o = Order(
                    order_id=data["ord_no"],
                    stock_id=data["stock_no"],
                    action="BUY" if data["buy_sell"] == "B" else "SELL",
                    price=data["mat_price"],
                    quantity=data["mat_qty"],
                    filled_quantity=data["mat_qty"],
                    status="FILLED",
                    order_condition=order_condition[data["trade"]],
                    time=time,
                    org_order=None,
                )

                func(o)

    def sep_odd_lot_order(self) -> bool:
        return True

    def get_price_info(self) -> dict[str, dict[str, Any]]:
        ref = data.get("reference_price")
        return ref.set_index("stock_id").to_dict(orient="index")

    def get_market(self) -> TWMarket:
        return TWMarket()


def create_finlab_order(order: dict[str, Any]) -> Order:
    """將 esun_trade package 的委託單轉換成 finlab 格式"""

    # deepcopy order
    org_order = order
    order = copy.deepcopy(order)

    order["org_qty"] = float(order["org_qty"])
    order["mat_qty"] = float(order["mat_qty"])
    order["cel_qty"] = float(order["cel_qty"])

    remaining_qty = round(order["org_qty"] - order["mat_qty"] - order["cel_qty"], 3)

    status = OrderStatus.NEW
    if order["org_qty"] == order["mat_qty"]:
        status = OrderStatus.FILLED
    elif remaining_qty > 0 and order.get("celable", "1") == "1":
        # 減量過（cel_qty > 0）但還有剩餘量可取消，仍是有效委託
        status = (
            OrderStatus.PARTIALLY_FILLED if order["mat_qty"] > 0 else OrderStatus.NEW
        )
    elif (
        order["cel_qty"] > 0
        or order["err_code"] != "00000000"
        or order["celable"] == "2"
    ):
        status = OrderStatus.CANCEL

    order_condition = {
        "0": OrderCondition.CASH,
        "3": OrderCondition.MARGIN_TRADING,
        "4": OrderCondition.SHORT_SELLING,
        "9": OrderCondition.DAY_TRADING_LONG,
        "A": OrderCondition.DAY_TRADING_SHORT,
    }[order["trade"]]

    filled_quantity = order["mat_qty"]

    order_id = order["ord_no"]
    if order_id == "":
        order_id = order["pre_ord_no"]

    if "ord_date" in order:
        order_time = datetime.datetime.strptime(
            order["ord_date"] + order["ord_time"], "%Y%m%d%H%M%S%f"
        )
    else:
        order_time = datetime.datetime.strptime(
            order["ret_date"] + order["ret_time"], "%Y%m%d%H%M%S%f"
        )

    return Order(
        order_id=order_id,
        stock_id=order["stock_no"],
        action=Action.BUY if order["buy_sell"] == "B" else Action.SELL,
        price=order.get("od_price", 0),
        quantity=order["org_qty"] - order["cel_qty"],
        filled_quantity=filled_quantity,
        status=status,
        order_condition=order_condition,
        time=order_time,
        org_order=org_order,
        odd_lot=order.get("ap_code") in (APCode.Odd, APCode.IntradayOdd),
    )


def to_finlab_stock(json_response: dict[str, Any]) -> Stock:
    """將 fugle 股價行情轉換成 finlab 格式"""
    r = json_response

    if "statusCode" in r:
        raise Exception("Cannot parse fugle quote data" + str(r))

    if "bids" in r:
        bids = r["bids"]
        asks = r["asks"]
    else:
        bids = []
        asks = []

    has_volume = "lastTrade" in r
    pct = r.get("changePercent")
    if pct is None:
        pct = calculate_tick_pct_change(r.get("closePrice"), r.get("previousClose"))
    return Stock(
        stock_id=r["symbol"],
        high=r["highPrice"] if has_volume else np.nan,
        low=r["lowPrice"] if has_volume else np.nan,
        close=r["closePrice"] if has_volume else np.nan,
        open=r["openPrice"] if has_volume else np.nan,
        bid_price=bids[0]["price"] if bids else np.nan,
        ask_price=asks[0]["price"] if asks else np.nan,
        bid_volume=bids[0]["size"] if bids else 0,
        ask_volume=asks[0]["size"] if asks else 0,
        pct_change=pct,
    )
