from __future__ import annotations

import datetime
import logging
import math
import os
import sys
import time
import traceback
from collections.abc import Callable
from decimal import Decimal
from typing import Any

import cachetools.func
import pandas as pd
from binance import client
from binance.enums import ORDER_TYPE_LIMIT, ORDER_TYPE_MARKET, SIDE_BUY, SIDE_SELL

from ..core.account import (
    Account,
    Action,
    Order,
    OrderCondition,
    OrderStatus,
    Stock,
)
from ..core.position import Position
from ..core.realtime_normalizers import to_optional_float

logger = logging.getLogger(__name__)


def round_step_size(
    quantity: float | Decimal, step_size: float | Decimal, round_up: bool = False
) -> Decimal:
    """Rounds a given quantity to a specific step size, either rounding up or down.

    :param quantity: required
    :param step_size: required
    :param round_up: If True, round up; if False, round down.

    :return: decimal
    """
    quantity = Decimal(str(quantity))
    step_size = Decimal(str(step_size))

    if round_up:
        rounded_quantity = math.ceil(quantity / step_size) * step_size
    else:
        rounded_quantity = math.floor(quantity / step_size) * step_size

    return rounded_quantity.normalize()


def retry(f: Callable[..., Any], n_retry: int, *args: Any, **argvs: Any) -> Any:
    for i in range(1, n_retry + 1):
        try:
            return f(*args, **argvs)
        except Exception:
            _exc_type, _exc_obj, exc_tb = sys.exc_info()
            os.path.split(exc_tb.tb_frame.f_code.co_filename)
            print(traceback.format_exc())
            print(args, argvs)

            if i != n_retry:
                time.sleep(30)
    return None


class BinanceHelper:
    @staticmethod
    def get_spot_balance(client: Any) -> float:

        spot_account_balance = (
            pd.DataFrame(retry(client.get_account, 3)["balances"])
            .set_index("asset")
            .astype(float)
        )
        spot_account_balance = spot_account_balance.sum(axis=1)[
            spot_account_balance.sum(axis=1) != 0
        ]
        spot_account_balance.index = spot_account_balance.index + "USDT"

        spot_tickers = BinanceHelper.get_spot_asset_price(client)
        spot_tickers["USDTUSDT"] = 1
        spot_tickers = pd.Series(spot_tickers)
        return (
            spot_tickers.loc[
                spot_account_balance.index.intersection(spot_tickers.index)
            ].astype(float)
            * spot_account_balance
        ).sum()

    @staticmethod
    def get_futures_balance(client: Any) -> float:

        def list_select(
            list: list[dict[str, Any]], key: str, value: str
        ) -> dict[str, Any] | None:
            ret = [l for l in list if l[key] == value]
            if len(ret) == 0:
                return None
            return ret[0]

        # calculate futures balance
        futures_position_information = retry(client.futures_position_information, 3)
        future_account_balance = retry(client.futures_account_balance, 3)
        futures_position_information = pd.DataFrame(
            futures_position_information
        ).astype(
            {"entryPrice": "float", "positionAmt": "float", "unRealizedProfit": "float"}
        )
        return (
            futures_position_information.unRealizedProfit.sum()
            + float(list_select(future_account_balance, "asset", "USDT")["balance"])
            + float(list_select(future_account_balance, "asset", "BNB")["balance"])
            * BinanceHelper.get_futures_asset_price(client)["BNBUSDT"]
        )

    @staticmethod
    @cachetools.func.ttl_cache(ttl=60)
    def get_spot_asset_price(client: Any) -> dict[str, Decimal]:
        all_tickers = retry(client.get_all_tickers, 3)
        return {d["symbol"]: Decimal(d["price"]) for d in all_tickers}

    @staticmethod
    @cachetools.func.ttl_cache(ttl=60)
    def get_futures_asset_price(client: Any) -> dict[str, Decimal]:
        all_tickers = retry(client.futures_mark_price, 3)
        return {m["symbol"]: Decimal(m["markPrice"]) for m in all_tickers}

    @staticmethod
    def get_spot_position(client: Any) -> dict[str, Decimal]:
        account = retry(client.get_account, 3)["balances"]
        # 掛單中鎖住的幣（locked）也是持有
        spot_balance = {
            obj["asset"]: Decimal(obj["free"]) + Decimal(obj["locked"])
            for obj in account
        }
        return {k: v for k, v in spot_balance.items() if v != 0}

    @staticmethod
    def get_futures_position(client: Any) -> dict[str, float]:

        futures_balance = client.futures_position_information()
        futures_balance = pd.DataFrame(futures_balance).astype(
            {"entryPrice": "float", "positionAmt": "float", "unRealizedProfit": "float"}
        )

        futures_balance = futures_balance.loc[futures_balance.symbol.str[-4:] == "USDT"]
        futures_balance.index = futures_balance.symbol.str[:-4]
        futures_balance = futures_balance.positionAmt.to_dict()
        return {k: v for k, v in futures_balance.items() if v != 0}


class BinanceSimpleClient:
    def __init__(self, client: Any) -> None:
        self.client = client

        futures_exchange_info = retry(client.futures_exchange_info, 3)
        exchange_info = retry(client.get_exchange_info, 3)

        if futures_exchange_info is None:
            raise Exception("Cannot connect to binance client.futures_exchange_info")

        if exchange_info is None:
            raise Exception("Cannot connect to binance client.exchange_info")

        self.market_info = {
            "FUTURES": pd.DataFrame(futures_exchange_info["symbols"]).set_index(
                "symbol"
            ),
            "SPOT": pd.DataFrame(exchange_info["symbols"]).set_index("symbol"),
        }

    def round_price(
        self,
        symbol: str,
        price: float | Decimal,
        round_up: bool = False,
        market_type: str = "SPOT",
    ) -> Decimal:
        info = self.market_info[market_type]
        ticksize = Decimal(
            self.list_select(info.loc[symbol].filters, "filterType", "PRICE_FILTER")[
                "tickSize"
            ]
        )
        # 先去掉浮點誤差（例如 59400.00000000001），已對齊的價格才不會多跳一檔
        price = round(Decimal(str(price)) / ticksize, 6) * ticksize
        return round_step_size(price, ticksize, round_up=round_up)

    def round_quantity(
        self,
        symbol: str,
        quantity: float | Decimal,
        round_up: bool = False,
        market_type: str = "SPOT",
    ) -> Decimal | int:

        info = self.market_info[market_type]
        symbol_info = self.list_select(
            info.loc[symbol].filters, "filterType", "LOT_SIZE"
        )
        step_size = Decimal(symbol_info["stepSize"])
        min_qty = Decimal(symbol_info["minQty"])

        sign = (quantity < 0) * -2 + 1
        ret = sign * round_step_size(abs(quantity), step_size, round_up=round_up)

        if abs(ret) < min_qty:
            ret = 0

        return ret

    @staticmethod
    def list_select(
        list: list[dict[str, Any]], key: str, value: str
    ) -> dict[str, Any] | None:
        ret = [l for l in list if l[key] == value]
        if len(ret) == 0:
            return None
        return ret[0]

    def pass_min_notional(
        self,
        symbol: str,
        quantity: float | Decimal,
        market_type: str,
        price: float | Decimal | None = None,
    ) -> bool:
        info = self.market_info[market_type]
        notional = self.list_select(info.loc[symbol].filters, "filterType", "NOTIONAL")
        min_notional = Decimal(notional.get("minNotional", notional.get("notional", 0)))

        present_price = price
        if present_price is None:
            if market_type == "SPOT":
                present_price = BinanceHelper.get_spot_asset_price(self.client)[symbol]
            elif market_type == "FUTURES":
                present_price = BinanceHelper.get_futures_asset_price(self.client)[
                    symbol
                ]

        return not abs(quantity) * present_price < min_notional

    def create_order(
        self,
        symbol: str,
        quantity: float | Decimal,
        market_type: str,
        price: float | Decimal | None = None,
        stop_price: float | Decimal | None = None,
    ) -> dict[str, Any] | None:

        if symbol == "NBTUSDT":
            return None

        side = SIDE_BUY if quantity > 0 else SIDE_SELL

        if stop_price is not None:
            assert price is not None

        ORDER_TYPE_STOP = "STOP"

        order_type = (
            ORDER_TYPE_STOP
            if stop_price is not None
            else ORDER_TYPE_LIMIT
            if price is not None
            else ORDER_TYPE_MARKET
        )

        if price is not None:
            # 買進往下、賣出往上取到跳動單位，不比指定的價格差
            price = self.round_price(
                symbol, price, round_up=side == SIDE_SELL, market_type=market_type
            )

        if stop_price is not None:
            stop_price = self.round_price(
                symbol, stop_price, round_up=False, market_type=market_type
            )

        # recalculate amount according to step size
        quantity = self.round_quantity(
            symbol, quantity, round_up=False, market_type=market_type
        )
        icebergQty = self.round_quantity(
            symbol, quantity / Decimal("9.5"), round_up=False, market_type=market_type
        )

        # check min invest value (notional)

        pass_notional = self.pass_min_notional(
            symbol, quantity, market_type=market_type, price=price
        )

        min_notional_iceberg = 0.05 if symbol[-3:] == "BTC" else 1000

        # 冰山單只適用限價單；市價單沒有價格可算名目金額
        use_iceberg = (
            price is not None
            and abs(quantity) * abs(price) > min_notional_iceberg
            and abs(icebergQty) * 10 > abs(quantity)
        )

        params = {
            "side": side,
            "type": order_type,
            "symbol": symbol,
            "quantity": format(abs(quantity), "f")
            if isinstance(quantity, Decimal)
            else abs(quantity),
        }

        if use_iceberg and market_type == "SPOT" and icebergQty != 0:
            params["icebergQty"] = (
                format(abs(icebergQty), "f")
                if isinstance(icebergQty, Decimal)
                else abs(icebergQty)
            )

        if market_type == "FUTURES" and side == SIDE_BUY:
            params["reduceOnly"] = "true"

        if price is not None:
            precision = 8
            price_str = "{:0.0{}f}".format(price, precision)
            params["price"] = price_str
            params["timeInForce"] = (
                "GTC"  # if order_type != ORDER_TYPE_LIMIT else 'GTX'
            )

        if stop_price is not None:
            params["stopPrice"] = stop_price

        if market_type == "SPOT":
            order_func = self.client.create_order
        elif market_type == "FUTURES":
            order_func = self.client.futures_create_order
        else:
            raise Exception('market_type not in ["SPOT", "FUTURES"]')

        if (not pass_notional or quantity == 0) and "reduceOnly" not in params:
            return None

        return retry(order_func, 1, **params)


class BinanceAccount(Account):
    def __init__(self, base_currency: str = "USDT") -> None:

        if "BINANCE_API_KEY" in os.environ:
            key = os.environ["BINANCE_API_KEY"]
            secret = os.environ["BINANCE_API_SECRET"]
            self.simple_client = BinanceSimpleClient(client.Client(key, secret))
        else:
            self.simple_client = BinanceSimpleClient(client.Client())

        self.base_currency = base_currency

    def create_order(
        self,
        action: Action,
        stock_id: str,
        quantity: float,
        price: float | None = None,
        odd_lot: bool = False,
        best_price_limit: bool = False,
        market_order: bool = False,
        order_cond: OrderCondition = OrderCondition.CASH,
        extra_bid_pct: float = 0,
    ) -> str:

        if quantity <= 0:
            raise ValueError("quantity should be larger than zero")

        if best_price_limit:
            raise ValueError(
                "幣安沒有漲跌停價，不支援 best_price_limit；請用 price 指定限價，或 market_order=True 下市價單"
            )

        if not market_order:
            assert price is not None

        if action == Action.SELL:
            quantity = -abs(quantity)

        # create_order(self, symbol, quantity, market_type, price=None, stop_price=None):

        args = {
            "symbol": stock_id + self.base_currency,
            "quantity": quantity,
            "market_type": "SPOT",
        }

        if not market_order:
            args["price"] = price

        order = self.simple_client.create_order(**args)

        if not order or "orderId" not in order:
            print("client order not success")
            return ""

        # 和 get_orders 的鍵相同，可以直接交給 update_order、cancel_order
        return args["symbol"] + "|" + str(order["orderId"])

    def update_order(
        self,
        order_id: str,
        price: float | Decimal | None = None,
        quantity: float | None = None,
    ) -> None:
        """改價或改量：取消後用剩餘量重下。quantity 是新的待成交量。

        停損、OCO 等重下後會走樣的委託，或剩餘量低於幣安下限時，只記警告並保留原單。
        """
        if quantity is not None and not Decimal(str(quantity)) > 0:
            raise ValueError(
                f"update_order: quantity 必須大於 0，得到 {quantity}；要取消請用 cancel_order"
            )
        symbol, broker_id = order_id.split("|")
        api = self.simple_client.client
        order = api.get_order(symbol=symbol, orderId=broker_id)

        # 重下的一定是單獨的 GTC 限價單，保留不了的條件就不動原單
        if (
            order.get("type", ORDER_TYPE_LIMIT) != ORDER_TYPE_LIMIT
            or order.get("timeInForce", "GTC") != "GTC"
            or order.get("orderListId", -1) != -1
        ):
            logger.warning(
                f"update_order: {order_id} 不是單獨的 GTC 限價單（{order.get('type')}），"
                "改價會失去原本的條件，保留原單"
            )
            return

        executed = Decimal(order["executedQty"])
        # 沒給 quantity 就用原單剩餘量（幣安回傳的數量是字串）
        wanted = (
            Decimal(str(quantity))
            if quantity is not None
            else Decimal(order["origQty"]) - executed
        )
        # 只改量時沿用原單限價，不重下成市價單
        price = self.simple_client.round_price(
            symbol,
            Decimal(order["price"]) if price is None else price,
            round_up=order["side"] == SIDE_SELL,
        )
        lots = self.simple_client.round_quantity(symbol, wanted)
        if not lots or not self.simple_client.pass_min_notional(
            symbol, lots, "SPOT", price
        ):
            logger.warning(
                f"update_order: {order_id} 的 {wanted} 低於幣安最小委託量或金額，"
                "取消後無法重下，保留原單"
            )
            return

        final = self._cancel_and_confirm(symbol, broker_id)
        if final["status"] == "FILLED":
            return
        # 取消途中又成交的量算在新數量裡，不重下
        wanted -= Decimal(final["executedQty"]) - executed
        if wanted <= 0:
            return
        placed = self.simple_client.create_order(
            symbol=symbol,
            quantity=-wanted if order["side"] == SIDE_SELL else wanted,
            price=price,
            market_type="SPOT",
        )
        if not placed or "orderId" not in placed:
            raise RuntimeError(
                f"update_order: 委託 {order_id} 已取消，但 {wanted} 以 {price} 重下失敗，請先確認委託與成交，再手動補單"
            )

    def _cancel_and_confirm(self, symbol: str, broker_id: str) -> dict[str, Any]:
        """取消委託，回傳已取消或全部成交的最終委託；沒取消或無法確認時報錯，避免重複下單"""
        api = self.simple_client.client
        try:
            final = api.cancel_order(symbol=symbol, orderId=broker_id)
            error, done = None, ("CANCELED", "FILLED")
        except Exception as e:
            # 取消前已全部成交時幣安也會拒絕取消，重查確認
            final, error, done = None, e, ("FILLED",)
        if not final or "executedQty" not in final or "status" not in final:
            final = api.get_order(symbol=symbol, orderId=broker_id)
        if final.get("status") not in done or "executedQty" not in final:
            raise RuntimeError(
                f"update_order: 無法確認委託 {symbol}|{broker_id} 已取消，未重下，"
                f"請確認委託狀態（{error or final.get('status')}）"
            ) from error
        return final

    def cancel_order(self, order_id: str) -> None:
        stock_id, order_id = order_id.split("|")

        try:
            self.simple_client.client.cancel_order(symbol=stock_id, orderId=order_id)
        except Exception as e:
            # 舊單可能仍有效，報錯讓 executor 不補下一張
            raise RuntimeError(
                f"cancel_order: Cannot cancel order {order_id}, it may still be open: {e}"
            ) from e

    def get_orders(self) -> dict[str, Order]:

        orders = self.simple_client.client.get_open_orders()
        ret = {}
        for o in orders:
            # 幣安回傳的數量、價格是字串
            quantity = Decimal(o["origQty"])
            filled_quantity = Decimal(o["executedQty"])
            if filled_quantity == 0:
                status = OrderStatus.NEW
            elif quantity != filled_quantity:
                status = OrderStatus.PARTIALLY_FILLED
            else:
                status = OrderStatus.FILLED

            if o["status"] == "CANCELED":
                status = OrderStatus.CANCEL

            ret[str(o["symbol"]) + "|" + str(o["orderId"])] = Order(
                order_id=o["orderId"],
                action=Action.BUY if o["side"] == SIDE_BUY else Action.SELL,
                price=Decimal(o["price"]),
                quantity=quantity,
                filled_quantity=filled_quantity,
                status=status,
                time=datetime.datetime.fromtimestamp(int(o["time"]) / 1000),
                stock_id=o["symbol"].removesuffix(self.base_currency),
                order_condition=OrderCondition.CASH,
                org_order=o,
            )
        return ret

    def get_stocks(self, stock_ids: list[str]) -> dict[str, Stock]:

        if not stock_ids:
            return {}

        ret = {}

        all_symbols = {t["symbol"] for t in self.simple_client.client.get_all_tickers()}

        symbols = (
            '["'
            + '","'.join(
                [
                    s + self.base_currency
                    for s in stock_ids
                    if s + self.base_currency in all_symbols
                ]
            )
            + '"]'
        )
        tickers = self.simple_client.client.get_ticker(symbols=symbols)

        for t in tickers:
            asset = t["symbol"].replace(self.base_currency, "")
            ret[asset] = Stock(
                stock_id=asset,
                open=Decimal(t["openPrice"]),
                high=Decimal(t["highPrice"]),
                low=Decimal(t["lowPrice"]),
                close=Decimal(t["lastPrice"]),
                bid_price=Decimal(t["bidPrice"]),
                bid_volume=Decimal(t["bidQty"]),
                ask_price=Decimal(t["askPrice"]),
                ask_volume=Decimal(t["askQty"]),
                pct_change=to_optional_float(t.get("priceChangePercent")),
            )

        return ret

    def get_position(self) -> Position:
        ret = BinanceHelper.get_spot_position(self.simple_client.client)
        return Position.from_list(
            [
                {
                    "stock_id": sym,
                    "quantity": amount,
                    "order_condition": OrderCondition.CASH,
                }
                for sym, amount in ret.items()
            ]
        )

    def get_total_balance(self) -> float:

        return BinanceHelper.get_spot_balance(self.simple_client.client)

    def support_day_trade_condition(self) -> bool:
        return True

    def support_best_price_limit(self) -> bool:
        return False

    def on_trades(self, func: Callable[..., Any]) -> None:
        pass

    def sep_odd_lot_order(self) -> bool:
        return False

    def get_cash(self) -> float:

        position = self.get_position()
        for p in position.position:
            if p["stock_id"] == self.base_currency:
                return float(p["quantity"])
        return 0

    def get_settlement(self) -> int:
        return 0
