"""所有券商 adapter 都要通過的共同契約（order_executor#75）

新增券商就在 REAL_BROKERS 加 builder，並補上 QUERIES 與改價案例表；契約本身不為個別券商放寬。
只用 mock，不登入、不送單。
"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime
import importlib
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
from types import SimpleNamespace as NS
from typing import Any

import pandas as pd
import pytest

from finlab_online.core.account import (
    Order,
    Stock,
    TWSession,
    TWStockAccount,
    tw_session,
)
from finlab_online.core.enums import Action, OrderCondition, OrderStatus
from finlab_online.core.executor import OrderExecutor
from finlab_online.core.position import Position

from ..utils.mock_helpers import patch_utc_host_clock
from .test_binance_order_safety_unit import _account as _binance_account
from .test_fubon_order_safety_unit import (
    OK,
    RATE_LIMITED,
    _balance_account,
    _capture_orders,
    _ok,
    _order_result,
)
from .test_fugle_order_safety_unit import _account as _fugle_account
from .test_fugle_order_safety_unit import _import_fugle, _row
from .test_kgi_account_unit import SDK as KGI_SDK
from .test_kgi_account_unit import SNAP, _Order
from .test_masterlink_realtime_unit import (
    _FakeStockTradeApi,
    _new_masterlink_account,
    _record,
)
from .test_pocket_order_unit import _make_account as _pocket_account
from .test_schwab_order_safety_unit import _account as _schwab_account
from .test_schwab_order_safety_unit import _response
from .test_sinopac_us_account_unit import _account as _sinopac_us_account
from .test_sinopac_realtime_unit import (
    _FakeOrderShioaji,
    _import_sinopac_module_with_fake_sdk,
    _make_odd_lot_account,
    _odd_lot_trade,
)
from .test_yuanta_account_unit import ACCOUNT, _fake_sdk, _FakeSpark, _List

CLOSE, LIMIT_UP, LIMIT_DOWN = 580.0, 616.0, 504.0
REFERENCE = "reference"
COMMON, INTRADAY_ODD, AFTER_HOURS_ODD, FIXING = range(4)  # Broker.lots 的索引
FIXING_TIME = (14, 10, 0)


@dataclass
class Broker:
    account: Any
    placed: Callable[[], list[Any]]
    # lot_of、price_of、lots 只有台股契約用得到
    lot_of: Callable[[Any], Any] = lambda _: None
    price_of: Callable[[Any], Any] = lambda _: None
    lots: tuple[Any, Any, Any, Any] = (None,) * 4  # 整股、盤中零股、盤後零股、定盤
    is_market: Callable[[Any], bool] = lambda _: False
    failure: Any = None  # SDK 查詢失敗但不拋例外時的回傳值
    reprice: dict[str, Callable[[], Any]] = field(default_factory=dict)
    order_of: Callable[[Any], Order] | None = None  # 某交易別的委託回報轉成 Order
    target: dict[str, float] = field(default_factory=lambda: {"2330": 1})


def _raise(*_: Any, **__: Any) -> Any:
    raise TimeoutError("sdk timeout")


def _reject(*_: Any, **__: Any) -> Any:
    raise ValueError("broker rejected")


def _order(org_order: Any, order_id: str = "o-1") -> Order:
    return Order(
        order_id, "2330", Action.BUY, 500.0, 2, 0, OrderStatus.NEW, OrderCondition.CASH,
        datetime.datetime(2026, 10, 21, 9, 30), org_order,
    )  # fmt: skip


def _fubon(monkeypatch: Any) -> Broker:
    account = _balance_account(monkeypatch, "Stock", {})
    account.quotes["2330"] = {"symbol": "2330", "closePrice": CLOSE}
    placed = _capture_orders(account)
    stock = account.sdk.stock

    def arm(market_type: str, **sdk: Any) -> str:
        account.get_orders = lambda: {"o-1": _order(NS(market_type=market_type))}
        stock.make_modify_price_obj = stock.make_modify_quantity_obj = lambda *_: "req"
        for name, fn in sdk.items():
            setattr(stock, name, fn)
        return "o-1"

    return Broker(
        account, lambda: placed,
        lambda o: o["market_type"],
        lambda o: REFERENCE if o["price_type"] == "Reference" else float(o["price"]),
        ("Common", "IntradayOdd", "Odd", "Fixing"),
        is_market=lambda o: o["price_type"] == "Market",
        failure=RATE_LIMITED,
        reprice={
            "board_lot": partial(arm, "Common", modify_price=_raise),
            "odd_lot": partial(
                arm, "IntradayOdd",
                modify_quantity=lambda *_: NS(is_success=False, message="rejected"),
            ),
        },
        order_of=lambda lot: account._create_finlab_order(_order_result(market_type=lot)),
    )  # fmt: skip


def _taishin(monkeypatch: Any) -> Broker:
    _, account = _new_masterlink_account(monkeypatch)
    stock = _FakeStockTradeApi()
    stock.get_order_results = lambda _: []
    account.sdk = NS(
        stock=stock,
        accounting=NS(
            skbank_balance=lambda _: NS(available_balance=100.0),
            bank_balance=lambda _: NS(available_balance=100.0),
            history_settlement=lambda *_: NS(settlements=[]),
            today_settlement=lambda _: NS(net_amount="0"),
            inventories=lambda _: NS(position_summaries=[], market_value="0"),
        ),
        marketdata=NS(
            rest_client=NS(
                stock=NS(intraday=NS(quote=lambda symbol: {"symbol": symbol, "closePrice": CLOSE}))
            )
        ),
    )  # fmt: skip

    def arm(market_type: str, **sdk: Any) -> str:
        record = _record(market_type=market_type, org_qty=2000)
        account.get_orders = lambda: {"o-1": account._create_finlab_order(record)}
        for name, fn in sdk.items():
            setattr(stock, name, fn)
        return "o-1"

    return Broker(
        account, lambda: stock.placed_orders,
        lambda o: o.market_type,
        lambda o: REFERENCE if o.price_type == "Reference" else float(o.price),
        ("Common", "IntradayOdd", "Odd", "Fixing"),
        is_market=lambda o: o.price_type == "Market",
        reprice={
            "board_lot": partial(arm, "Common", modify_price=_raise),
            "odd_lot": partial(arm, "IntradayOdd", modify_volume=_raise),
        },
        order_of=lambda lot: account._create_finlab_order(_record(market_type=lot)),
    )  # fmt: skip


def _fugle(monkeypatch: Any) -> Broker:
    module = _import_fugle(monkeypatch)
    placed: list[dict[str, Any]] = []
    results = [_row(ap_code="1")]
    sdk = NS(
        place_order=lambda o: placed.append(o) or {"ord_no": "A1"},
        cancel_order=lambda o: None,
        modify_price=lambda *_: None,
        get_order_results=lambda: results,
        get_inventories=list,
        get_balance=lambda: {"available_balance": 100},
        get_settlements=list,
    )
    account = _fugle_account(module, sdk)
    account.market_api_key = "key"
    quote = {
        "symbol": "2330", "closePrice": CLOSE, "openPrice": CLOSE, "highPrice": CLOSE,
        "lowPrice": CLOSE, "lastTrade": {},
    }  # fmt: skip
    response = NS(json=lambda: quote, raise_for_status=lambda: None)
    monkeypatch.setattr(module.requests, "get", lambda *_, **__: response)

    def arm(row: dict[str, Any], **calls: Any) -> str:
        results[0] = row
        account.get_orders()
        for name, fn in calls.items():
            setattr(sdk, name, fn)
        return "B1"

    return Broker(
        account, lambda: placed,
        lambda o: o["ap_code"],
        lambda o: float(o["price"]),
        ("1", "5", "3", "2"),
        reprice={
            "board_lot": partial(arm, _row(ap_code="1"), modify_price=_reject),
            "odd_lot": partial(arm, _row(), cancel_order=_raise),
        },
        order_of=lambda lot: module.create_finlab_order(_row(ap_code=lot)),
    )  # fmt: skip


def _sinopac(monkeypatch: Any) -> Broker:
    module = _import_sinopac_module_with_fake_sdk(monkeypatch)
    api = _FakeOrderShioaji()
    account = _make_odd_lot_account(module, api)
    account.get_price_info = lambda: {
        "2330": {"漲停價": LIMIT_UP, "跌停價": LIMIT_DOWN}
    }
    api.snapshots = _shioaji_snapshots
    api.list_positions = lambda *_, **__: []
    api.account_balance = lambda: NS(acc_balance=100.0, errmsg="")
    api.settlements = lambda *_: []

    def board_lot() -> str:
        trade = _odd_lot_trade()
        trade.order.order_lot = "Common"
        api.list_trades = lambda: [trade]
        api.update_order = _reject
        return "odd-1"

    def cancel_raises() -> str:
        api.cancel_error = ValueError("order already filled")
        return "odd-1"

    def cancel_reports_failed() -> str:
        api.cancel_order = lambda trade: NS(status=NS(status="Failed", msg="rejected"))
        return "odd-1"

    return Broker(
        account, lambda: api.placed_orders,
        lambda o: o[1].order_lot,
        lambda o: float(o[1].price),
        ("Common", "IntradayOdd", "Odd", "Fixing"),
        is_market=lambda o: o[1].price_type == "MKT",
        reprice={
            "board_lot": board_lot,
            "odd_lot": cancel_raises,
            "odd_lot_failed_status": cancel_reports_failed,
        },
        order_of=partial(_shioaji_order, module),
    )  # fmt: skip


def _shioaji_order(module: Any, lot: str) -> Order:
    trade = _odd_lot_trade()
    trade.order.order_lot = lot
    return module.trade_to_order(trade)


def _shioaji_snapshots(contracts: list[Any]) -> list[NS]:
    return [
        NS(code=c.code, open=CLOSE, high=CLOSE, low=CLOSE, close=CLOSE, buy_price=CLOSE,
           sell_price=CLOSE, buy_volume=1, sell_volume=1, change_rate=0.0)
        for c in contracts
    ]  # fmt: skip


def _pocket(monkeypatch: Any) -> Broker:
    account = _pocket_account(monkeypatch)
    sys.modules["pocketx"].contracts = NS(Contract=lambda **kw: NS(**kw))
    api = account.api
    account.get_price_info = lambda: {
        "2330": {"漲停價": LIMIT_UP, "跌停價": LIMIT_DOWN, "收盤價": CLOSE}
    }
    api.snapshots = _shioaji_snapshots
    api.update_status = lambda *_: None
    api.list_trades = lambda: [NS(order=NS(entid="p-1"))]
    api.list_positions = lambda *_, **__: []
    api.account_balance = lambda: NS(acc_balance=100, errmsg="")
    api.settlements = lambda *_: []

    def board_lot() -> str:
        api.update_order = _reject
        return "p-1"

    return Broker(
        account, lambda: api.placed_orders,
        lambda o: o.order_lot,
        lambda o: float(o.price),
        ("Common", "IntradayOdd", "Odd", "Fixing"),
        is_market=lambda o: o.price_type == "MKT",
        reprice={"board_lot": board_lot},
        order_of=partial(_shioaji_order, sys.modules[type(account).__module__]),
    )  # fmt: skip


def _kgi(monkeypatch: Any) -> Broker:
    monkeypatch.setitem(sys.modules, "kgisuperpy", KGI_SDK)
    sys.modules.pop("finlab_online.brokers.kgi", None)
    module = importlib.import_module("finlab_online.brokers.kgi")
    account = module.KGIAccount.__new__(module.KGIAccount)
    order = _Order()
    account.api = NS(
        Order=order,
        Data=NS(get_snapshots=lambda ids: {i: SNAP for i in ids}),
        Account=NS(
            InventorySum=lambda *_: pd.DataFrame(),
            SettleAmt=lambda *_: pd.DataFrame(),
        ),
    )

    def arm(quantity: int, odd_lot: bool, **calls: Any) -> str:
        order_id = account.create_order(
            Action.BUY, "2330", quantity, price=500, odd_lot=odd_lot
        )
        order.calls.clear()
        for name, fn in calls.items():
            setattr(order, name, fn)
        return order_id

    def order_of(lot: str) -> Order:
        trade = order.create_order(
            action=KGI_SDK.Action.Buy, symbol="2330", price=500, qty=2,
            order_cond=KGI_SDK.OrderCond.CASH, odd_lot=KGI_SDK.OddLot[lot],
        )  # fmt: skip
        return account.get_orders()[trade.order.order_id]

    return Broker(
        account, lambda: order.calls,
        lambda o: o["odd_lot"].name,
        lambda o: float(o["price"]),
        ("Common", "Odd", "Odd_AfterMarket", "Fixing"),
        reprice={
            "board_lot": partial(arm, 2, False, update_order=_reject),
            "odd_lot": partial(arm, 300, True, cancel_order=lambda *_: None),
        },
        order_of=order_of,
    )  # fmt: skip


def _yuanta(monkeypatch: Any) -> Broker:
    sys.modules.pop("finlab_online.brokers.yuanta", None)
    module = importlib.import_module("finlab_online.brokers.yuanta")
    account = module.YuantaAccount.__new__(module.YuantaAccount)
    account.account = ACCOUNT
    account._init_state()
    account._sdk, account._List = _fake_sdk(None), _List
    api = account.api = _FakeSpark(account)

    def arm(quantity: int, odd_lot: bool) -> str:
        order_id = account.create_order(
            Action.BUY, "2330", quantity, price=500, odd_lot=odd_lot
        )
        api.sent.clear()
        api.reject = True
        return order_id

    def order_of(lot: int) -> Order:
        api.reject = False  # arm 會讓之後的委託被拒
        order_id = arm(2, False)
        api.records[order_id].APCode = lot
        return account.get_orders()[order_id]

    return Broker(
        account, lambda: [o for o in api.sent if o.TradeKind == 0],
        lambda o: o.APCode,
        lambda o: float(o.Price),
        (0, 4, 2, 7),
        is_market=lambda o: o.PriceFlag == "M",
        failure=False,
        reprice={"board_lot": partial(arm, 2, False), "odd_lot": partial(arm, 300, True)},
        order_of=order_of,
    )  # fmt: skip


def _binance(monkeypatch: Any) -> Broker:
    account = _binance_account(monkeypatch)
    client = account.simple_client.client

    def cancel_raises() -> str:
        client.order = {
            "side": "BUY",
            "origQty": "1",
            "executedQty": "0",
            "price": "60000",
        }
        client.cancel_order = _raise
        return "BTCUSDT|7"

    return Broker(
        account, lambda: client.created,
        reprice={"cancel": cancel_raises}, target={"BTCUSDT": 0.1},
    )  # fmt: skip


def _schwab(monkeypatch: Any) -> Broker:
    account = _schwab_account(monkeypatch, cancel_status=400)
    return Broker(
        account, lambda: account.client.placed,
        failure=_response(500), reprice={"cancel": lambda: 1}, target={"AAPL": 1},
    )  # fmt: skip


def _sinopac_us(monkeypatch: Any) -> Broker:
    account = _sinopac_us_account(monkeypatch)
    api = account.api

    def cancel_rejected() -> str:
        api.cancel_status = "Failed"
        return "us-1"

    return Broker(
        account, lambda: api.placed, reprice={"cancel": cancel_rejected}, target={"AAPL": 1},
    )  # fmt: skip


class _SdkOnlyAccount(TWStockAccount):
    """只實作 SDK 呼叫的假 adapter：時段與定盤規則全部來自共同層"""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    def session_params(self) -> dict[TWSession, Any]:
        return {session: session.value for session in TWSession}

    def create_order(
        self, action: Action, stock_id: str, quantity: float, price: float | None = None,
        odd_lot: bool = False, market_order: bool = False, best_price_limit: bool = False,
        order_cond: OrderCondition = OrderCondition.CASH,
    ) -> str | None:  # fmt: skip
        plan = self._plan_order(
            action, stock_id, price, odd_lot=odd_lot, market_order=market_order,
            best_price_limit=best_price_limit,
        )  # fmt: skip
        if plan is None:
            return None
        price = plan.fixing_price or plan.limit_price
        self.sent.append({"lot": plan.session_param, "price": price})
        return "sdk-order"

    def get_stocks(self, stock_ids: list[str]) -> dict[str, Stock]:
        return {s: Stock(s, 0, 0, 0, CLOSE, 0, 0, 0, 0) for s in stock_ids}

    def get_price_info(self) -> dict[str, dict[str, Any]]:
        return {"2330": {"漲停價": LIMIT_UP, "跌停價": LIMIT_DOWN}}

    def update_order(self, order_id: str, price: float | None = None, quantity: float | None = None) -> None: ...  # fmt: skip
    def cancel_order(self, order_id: str) -> None: ...
    def get_orders(self) -> dict[str, Order]: return {}  # fmt: skip

    def get_position(self) -> Position: return Position({})  # fmt: skip

    def get_total_balance(self) -> int: return 0  # fmt: skip

    def get_cash(self) -> int: return 0  # fmt: skip

    def get_settlement(self) -> int: return 0  # fmt: skip


def _sdk_only(monkeypatch: Any) -> Broker:
    account = _SdkOnlyAccount()
    return Broker(
        account, lambda: account.sent, lambda o: o["lot"], lambda o: o["price"],
        ("common", "intraday_odd", "after_hours_odd", "fixing"),
    )  # fmt: skip


REAL_BROKERS: dict[str, Callable[[Any], Broker]] = {
    "fubon": _fubon, "taishin": _taishin, "fugle": _fugle, "sinopac": _sinopac,
    "pocket": _pocket, "kgi": _kgi, "yuanta": _yuanta, "binance": _binance, "schwab": _schwab,
    "sinopac_us": _sinopac_us,
}  # fmt: skip
BROKERS = {**REAL_BROKERS, "sdk_only": _sdk_only}
TW_BROKERS = [n for n in BROKERS if n not in ("binance", "schwab", "sinopac_us")]

_FUGLE_Q = {"position": "sdk.get_inventories", "orders": "sdk.get_order_results",
            "cash": "sdk.get_balance", "settlement": "sdk.get_settlements"}  # fmt: skip
_SHIOAJI_Q = {"position": "api.list_positions", "orders": "api.list_trades",
              "cash": "api.account_balance", "settlement": "api.settlements"}  # fmt: skip
_FUBON_Q = {"position": "sdk.accounting.unrealized_gains_and_loses",
            "orders": "sdk.stock.get_order_results", "cash": "sdk.accounting.bank_remain",
            "settlement": "sdk.accounting.query_settlement"}  # fmt: skip
_YUANTA_Q = {"position": "api.GetStoreSummary", "orders": "api.GetOrderTradeReport",
             "cash": "api.GetBankBalance", "settlement": "api.GetStkTransactionOutlay"}  # fmt: skip
_TAISHIN_CASH = ("sdk.accounting.skbank_balance", "sdk.accounting.bank_balance")
_BINANCE_ACCOUNT = "simple_client.client.get_account"
_SCHWAB_ACCOUNT = "client.get_accounts"


def _standard(paths: dict[str, str]) -> dict[str, list[tuple[str, ...]]]:
    return {
        "get_position": [(paths["position"],)],
        "get_orders": [(paths["orders"],)],
        "get_cash": [(paths["cash"],)],
        "get_settlement": [(paths["settlement"],)],
        "get_total_balance": [
            (paths["position"],), (paths["cash"],), (paths["settlement"],),
        ],
    }  # fmt: skip


QUERIES: dict[str, dict[str, list[tuple[str, ...]]]] = {
    "fubon": _standard(_FUBON_Q),
    "fugle": _standard(_FUGLE_Q),
    "sinopac": _standard(_SHIOAJI_Q),
    "pocket": _standard(_SHIOAJI_Q),
    "yuanta": _standard(_YUANTA_Q),
    "taishin": {
        "get_position": [("sdk.accounting.inventories",)],
        "get_orders": [("sdk.stock.get_order_results",)],
        "get_cash": [_TAISHIN_CASH],
        "get_settlement": [
            ("sdk.accounting.history_settlement",),
            ("sdk.accounting.today_settlement",),
        ],
        "get_total_balance": [
            ("sdk.accounting.inventories",),
            _TAISHIN_CASH,
            ("sdk.accounting.today_settlement",),
        ],
    },  # fmt: skip
    "kgi": {
        "get_position": [("api.Account.InventorySum",)],
        "get_orders": [("api.Order.get_trades",)],
        "get_settlement": [("api.Account.SettleAmt",)],
        # 凱基 API 沒有銀行餘額查詢，永遠報錯
        "get_cash": [()],
        "get_total_balance": [()],
    },
    "binance": {
        "get_position": [(_BINANCE_ACCOUNT,)],
        "get_orders": [("simple_client.client.get_open_orders",)],
        "get_cash": [(_BINANCE_ACCOUNT,)],
        "get_total_balance": [
            (_BINANCE_ACCOUNT,),
            ("simple_client.client.get_all_tickers",),
        ],
    },  # 幣安沒有交割款，get_settlement 固定回 0
    "schwab": {
        "get_position": [(_SCHWAB_ACCOUNT,)],
        "get_orders": [("client.get_orders_for_account",)],
        "get_cash": [(_SCHWAB_ACCOUNT,)],
        "get_total_balance": [(_SCHWAB_ACCOUNT,)],
        "get_settlement": [()],  # 嘉信未實作，永遠報錯
    },
    "sinopac_us": {
        "get_position": [("api.list_positions",)],
        "get_orders": [("api.list_trades",)],
        "get_cash": [("api.account_balance",)],
        "get_settlement": [("api.settlements",)],
        "get_total_balance": [()],  # 還沒用真帳號對帳，永遠報錯
    },
}
QUERY_CASES = [
    (name, query, group)
    for name, queries in QUERIES.items()
    for query, groups in queries.items()
    for group in groups
]


@pytest.fixture
def no_sleep(monkeypatch: Any) -> None:
    monkeypatch.setattr("time.sleep", lambda *_: None)


def _freeze(monkeypatch: Any, broker: Broker, taipei: tuple[int, int, int]) -> None:
    hour, minute, second = taipei
    module = sys.modules[type(broker.account).__module__]
    patch_utc_host_clock(monkeypatch, module, (hour - 8, minute, second))


@pytest.fixture(params=TW_BROKERS)
def tw_broker(request: Any, monkeypatch: Any) -> Broker:
    return BROKERS[request.param](monkeypatch)


@pytest.fixture
def fixing_broker(monkeypatch: Any, tw_broker: Broker) -> Broker:
    _freeze(monkeypatch, tw_broker, FIXING_TIME)
    return tw_broker


def _set_path(root: Any, path: str, value: Any) -> None:
    *parents, attr = path.split(".")
    for name in parents:
        root = getattr(root, name)
    setattr(root, attr, value)


@pytest.mark.usefixtures("no_sleep")
@pytest.mark.parametrize("mode", ["raises", "failure_value"])
@pytest.mark.parametrize("name, query, group", QUERY_CASES)
def test_query_failure_raises_instead_of_empty(
    monkeypatch: Any, name: str, query: str, group: tuple[str, ...], mode: str
) -> None:
    broker = BROKERS[name](monkeypatch)
    failing = _raise if mode == "raises" else (lambda *_, **__: broker.failure)
    for path in group:
        _set_path(broker.account, path, failing)
    with pytest.raises(Exception):
        getattr(broker.account, query)()


@pytest.mark.parametrize("name", ["sinopac", "pocket"])
def test_balance_query_reporting_error_raises(monkeypatch: Any, name: str) -> None:
    broker = BROKERS[name](monkeypatch)
    broker.account.api.account_balance = lambda: NS(acc_balance=0, errmsg="timeout")
    with pytest.raises(RuntimeError):
        broker.account.get_cash()


@pytest.mark.parametrize(
    "taipei, odd_lot, lot",
    [
        ((13, 39, 59), True, INTRADAY_ODD),
        ((13, 40, 0), True, AFTER_HOURS_ODD),
        ((14, 29, 59), True, AFTER_HOURS_ODD),
        ((14, 30, 0), True, INTRADAY_ODD),
        ((10, 0, 0), True, INTRADAY_ODD),
        ((13, 59, 59), False, COMMON),
        ((14, 0, 0), False, FIXING),
        ((14, 29, 59), False, FIXING),
        ((14, 30, 0), False, COMMON),
        ((10, 0, 0), False, COMMON),
    ],
)
def test_session_boundaries(
    monkeypatch: Any,
    tw_broker: Broker,
    taipei: tuple[int, int, int],
    odd_lot: bool,
    lot: int,
) -> None:
    _freeze(monkeypatch, tw_broker, taipei)
    tw_broker.account.create_order(Action.BUY, "2330", 1, price=CLOSE, odd_lot=odd_lot)
    assert [tw_broker.lot_of(o) for o in tw_broker.placed()] == [tw_broker.lots[lot]]


@pytest.mark.parametrize(
    "action, kwargs",
    [
        (Action.BUY, {"price": CLOSE, "best_price_limit": True}),
        (Action.SELL, {"price": CLOSE, "best_price_limit": True}),
        (Action.BUY, {"price": CLOSE - 10}),
        (Action.SELL, {"price": CLOSE + 10}),
    ],
)
def test_fixing_skips_orders_not_filled_at_close(
    fixing_broker: Broker, action: Action, kwargs: dict[str, Any]
) -> None:
    assert not fixing_broker.account.create_order(action, "2330", 1, **kwargs)
    assert fixing_broker.placed() == []


@pytest.mark.parametrize(
    "action, kwargs",
    [
        (Action.BUY, {"price": CLOSE}),
        (Action.BUY, {"price": CLOSE + 10}),
        (Action.SELL, {"price": CLOSE - 10}),
        (Action.BUY, {"price": CLOSE, "market_order": True}),
        (Action.SELL, {"price": CLOSE, "market_order": True}),
    ],
)
def test_fixing_sends_at_close_and_never_market(
    fixing_broker: Broker, action: Action, kwargs: dict[str, Any]
) -> None:
    fixing_broker.account.create_order(action, "2330", 1, **kwargs)
    [order] = fixing_broker.placed()
    assert fixing_broker.lot_of(order) == fixing_broker.lots[FIXING]
    assert fixing_broker.price_of(order) in (CLOSE, REFERENCE)
    assert not fixing_broker.is_market(order)


def test_fixing_without_close_price_does_not_send(fixing_broker: Broker) -> None:
    fixing_broker.account.get_stocks = lambda stock_ids: {}
    assert not fixing_broker.account.create_order(Action.BUY, "2330", 1, price=CLOSE)
    assert fixing_broker.placed() == []


@pytest.mark.parametrize("kwargs", [{"market_order": True}, {"best_price_limit": True}])
def test_after_hours_odd_lot_is_never_a_market_order(
    monkeypatch: Any, tw_broker: Broker, kwargs: dict[str, Any]
) -> None:
    _freeze(monkeypatch, tw_broker, (13, 50, 0))
    tw_broker.account.create_order(
        Action.BUY, "2330", 1, price=CLOSE, odd_lot=True, **kwargs
    )
    [order] = tw_broker.placed()
    assert tw_broker.lot_of(order) == tw_broker.lots[AFTER_HOURS_ODD]
    assert not tw_broker.is_market(order)


TODAY, NEXT_DAY = pd.Timestamp("2026-10-21"), pd.Timestamp("2026-10-22")
# 台北時間、券商報價的成交價、reference_price 的列（參考價、漲停、跌停、適用交易日）、那一盤的跌停與漲停
SESSION_CASES = {
    "ex_dividend_before_open": ((8, 45, 0), 100.0, (90.0, 99.0, 81.0, TODAY), (81.0, 99.0)),
    "limit_up_after_close": ((14, 35, 0), 110.0, (100.0, 110.0, 90.0, TODAY), (99.0, 121.0)),
    "otc_switched_evening": ((18, 30, 0), 110.0, (110.0, 121.0, 99.0, NEXT_DAY), (99.0, 121.0)),
}  # fmt: skip


@pytest.mark.usefixtures("no_sleep")
@pytest.mark.parametrize("market_order", [True, False])
@pytest.mark.parametrize("action", [Action.BUY, Action.SELL])
@pytest.mark.parametrize("case", SESSION_CASES)
@pytest.mark.parametrize("name", TW_BROKERS)
def test_limit_orders_use_limits_of_the_session_they_enter(
    monkeypatch: Any, name: str, case: str, action: Action, market_order: bool
) -> None:
    """市價單與芭樂價送委託那一盤的漲跌停；沒從 tw_session_prices 取的券商直接失敗（order_executor#115）"""
    broker = BROKERS[name](monkeypatch)
    taipei, last, (ref, up, dn, applies), (low, high) = SESSION_CASES[case]
    _freeze(monkeypatch, broker, taipei)
    row = {"收盤價": ref, "漲停價": up, "跌停價": dn, "適用交易日": applies}
    broker.account.get_price_info = lambda *_: {"2330": row}
    broker.account.get_stocks = lambda ids: {
        i: Stock(i, *(last,) * 5, 1, last, 1) for i in ids
    }
    kwargs = {"market_order": True} if market_order else {"best_price_limit": True}
    broker.account.create_order(action, "2330", 1, price=last, **kwargs)
    [order] = broker.placed()
    buy_high = market_order == (action == Action.BUY)
    assert broker.price_of(order) == (high if buy_high else low)


@pytest.mark.parametrize("name", REAL_BROKERS)
@pytest.mark.parametrize(
    "kwargs",
    [
        {"market_order": True, "best_price_limit": True},
        {"extra_bid_pct": 0.5},
        {"buy_only": True, "sell_only": True},
        {"progress": 2},
        {"progress": 0.5, "progress_precision": None},
    ],
)
def test_invalid_arguments_raise_before_cancelling(
    monkeypatch: Any, name: str, kwargs: dict[str, Any]
) -> None:
    broker = BROKERS[name](monkeypatch)
    cancelled: list[str] = []
    broker.account.get_orders = lambda: {"old": _order(None, "old")}
    broker.account.cancel_order = cancelled.append
    with pytest.raises(ValueError):
        OrderExecutor(Position(broker.target), broker.account).create_orders(**kwargs)
    assert cancelled == []
    assert broker.placed() == []


def test_wrong_quote_currency_raises_before_cancelling(monkeypatch: Any) -> None:
    broker = BROKERS["binance"](monkeypatch)
    cancelled: list[str] = []
    broker.account.get_orders = lambda: {"old": _order(None, "old")}
    broker.account.cancel_order = cancelled.append
    with pytest.raises(ValueError):
        OrderExecutor(Position({"BTC": 1}), broker.account).create_orders()
    assert cancelled == []


@pytest.mark.usefixtures("no_sleep")
@pytest.mark.parametrize(
    "name, case",
    [
        (name, case)
        for name, cases in {
            "fubon": ("board_lot", "odd_lot"),
            "taishin": ("board_lot", "odd_lot"),
            "fugle": ("board_lot", "odd_lot"),
            "sinopac": ("board_lot", "odd_lot", "odd_lot_failed_status"),
            "pocket": ("board_lot",),
            "kgi": ("board_lot", "odd_lot"),
            "yuanta": ("board_lot", "odd_lot"),
            "binance": ("cancel",),
            "schwab": ("cancel",),
            "sinopac_us": ("cancel",),
        }.items()
        for case in cases
    ],
)
def test_failed_reprice_does_not_place_a_new_order(
    monkeypatch: Any, name: str, case: str
) -> None:
    broker = BROKERS[name](monkeypatch)
    if name in TW_BROKERS:
        _freeze(monkeypatch, broker, (10, 0, 0))
    order_id = broker.reprice[case]()
    with contextlib.suppress(Exception):
        broker.account.update_order(order_id, price=CLOSE + 1)
    assert broker.placed() == []


def _arm_reprice(broker: Broker, name: str, outcome: str) -> str:
    """備好 10 份、先前已成交 4 份的委託（台股零股 500 股、先減量 200、成交 100）。
    outcome：刪單途中 none 沒有新成交、partial 又成交一部分、filled 全部成交、unconfirmed 查不到最終狀態"""
    account = broker.account
    if name == "sinopac":
        api = account.api
        api.trade = _odd_lot_trade(quantity=500, deal_quantity=100, cancel_quantity=200)
        api.fill_on_cancel = {"partial": 50, "filled": 200}.get(outcome, 0)
        if outcome == "unconfirmed":
            api.cancel_order = lambda trade: trade
        return "odd-1"
    if name == "fubon":
        record = _order_result(
            market_type="IntradayOdd", quantity=500, after_qty=300, filled_qty=100
        )
        filled = {"partial": 150, "filled": 300}.get(outcome, 100)
        final = {"status": 50 if outcome == "filled" else 40, "filled_qty": filled, "after_qty": filled}  # fmt: skip
        stock = account.sdk.stock
        stock.get_order_results = lambda _: _ok([record])
        stock.make_modify_quantity_obj = lambda *_: "req"

        def cancel(*_: Any) -> Any:
            if outcome != "unconfirmed":
                record.__dict__.update(final)
            return OK

        stock.modify_quantity = cancel
        return "S1"
    filled = {"partial": 0.6, "filled": 1}.get(outcome, 0.4)
    status = {"filled": "FILLED", "unconfirmed": "PENDING_CANCEL"}.get(outcome, "CANCELED")
    if name == "schwab":
        account.client.cancel_status = 200
        account.client.after_cancel = {"status": status, "filledQuantity": filled * 10}
        return 1
    client = account.simple_client.client
    client.order = {"side": "BUY", "origQty": "1", "executedQty": "0.4", "price": "60000"}
    client.after_cancel = {"status": status, "executedQty": str(filled)}
    return "BTCUSDT|7"


@pytest.mark.usefixtures("no_sleep")
@pytest.mark.parametrize("outcome", ["none", "partial", "filled", "unconfirmed"])
@pytest.mark.parametrize(
    "name, quantity_of, remaining",
    [
        ("sinopac", lambda o: o[1].quantity, {"none": 200, "partial": 150}),
        ("fubon", lambda o: o["quantity"], {"none": 200, "partial": 150}),
        ("schwab", lambda o: o["orderLegCollection"][0]["quantity"], {"none": 6, "partial": 4}),
        ("binance", lambda o: float(o["quantity"]), {"none": 0.6, "partial": 0.4}),
    ],
)  # fmt: skip
def test_reprice_replaces_only_what_the_cancel_removed(
    monkeypatch: Any, name: str, quantity_of: Any, remaining: dict[str, float], outcome: str
) -> None:
    """讀完委託到刪單確認之間又成交，照舊量重掛會超過原委託（order_executor#134）"""
    broker = BROKERS[name](monkeypatch)
    if name in TW_BROKERS:
        _freeze(monkeypatch, broker, (10, 0, 0))
    order_id = _arm_reprice(broker, name, outcome)
    unconfirmed = pytest.raises((RuntimeError, ValueError), match="無法確認")
    with unconfirmed if outcome == "unconfirmed" else contextlib.nullcontext():
        broker.account.update_order(order_id, price=CLOSE + 1)
    sent = [quantity_of(o) for o in broker.placed()]
    assert sent == ([remaining[outcome]] if outcome in remaining else [])


@pytest.mark.parametrize("name", [n for n in TW_BROKERS if n in REAL_BROKERS])
def test_orders_mark_odd_lots_by_lot_type(monkeypatch: Any, name: str) -> None:
    """零股看委託的交易別（盤中、盤後零股），整股與定盤不是零股（order_executor#122）"""
    broker = BROKERS[name](monkeypatch)
    _freeze(monkeypatch, broker, (10, 0, 0))
    assert [broker.order_of(lot).odd_lot for lot in broker.lots] == [False, True, True, False]


def _arm_pocket_trade(
    account: Any, cancelled_status: str | None, status: str = "Submitted"
) -> None:
    """口袋當日有一張 status 的委託；刪單把狀態改成 cancelled_status（None 表示不變）"""
    trade = _odd_lot_trade()
    trade.order.entid = "p-1"
    trade.status.status = status

    def cancel(t: Any) -> Any:
        t.status.status = cancelled_status or t.status.status
        return t

    account.api.list_trades = lambda: [trade]
    account.api.cancel_order = cancel


def _arm_cancel(broker: Broker, name: str, accepted: bool) -> None:
    """備好一張原生的有效委託；accepted=False 時券商明確拒絕刪單"""
    account = broker.account
    if name == "schwab":
        account.client.cancel_status = 200 if accepted else 400
    elif name == "binance":
        client = account.simple_client.client
        client.open_orders = [{"symbol": "BTCUSDT", "orderId": 7, "side": "BUY", "origQty": "1",
                               "executedQty": "0", "price": "60000", "status": "NEW", "time": 0}]  # fmt: skip
        if not accepted:
            client.cancel_order = _raise
    elif name == "fubon":
        record = _order_result(can_cancel=accepted)  # 富邦把不可取消的有效單也標成 NEW
        account.sdk.stock.get_order_results = lambda _: _ok([record])
        account.sdk.stock.cancel_order = lambda *_: OK
        # 不留庫存，只看補單
        account.sdk.accounting.unrealized_gains_and_loses = lambda _: OK
    elif name == "pocket":
        # 口袋刪單被拒時不拋錯，回傳狀態沒變的原委託
        _arm_pocket_trade(account, "Cancelled" if accepted else None)
    elif name == "taishin":
        stock = account.sdk.stock
        stock.get_order_results = lambda _: [_record(org_qty=1000)]
        if not accepted:
            # taishin_sdk 的 modify_volume 只回委託時間，刪單失敗只會拋錯
            stock.modify_volume = _reject
    elif name == "kgi":
        broker.reprice["board_lot"]()  # 只有改價被拒
        if not accepted:
            account.api.Order.cancel_order = lambda *_: None  # 刪單沒有回確認
    elif name == "yuanta":
        api = account.api
        broker.reprice["board_lot"]()
        api.reject = not accepted
        stores = NS(StkStoreList=_List([]))  # 不留庫存，只看補單
        api.GetStoreSummary = lambda _: api._reply("GetStoreSummary", stores)
    elif name == "sinopac_us":
        account.api.cancel_status = "Cancelled" if accepted else "Failed"
    elif name == "sinopac":
        if not accepted:
            broker.reprice["odd_lot_failed_status"]()
    elif name == "fugle":
        if not accepted:
            broker.reprice["odd_lot"]()
    else:
        pytest.fail(f"{name} 還沒有刪單成功／被拒的備法，請補在 _arm_cancel")


@pytest.mark.usefixtures("no_sleep")
@pytest.mark.parametrize("accepted", [True, False])
@pytest.mark.parametrize("status", [OrderStatus.NEW, OrderStatus.PARTIALLY_FILLED])
@pytest.mark.parametrize("action", [Action.BUY, Action.SELL])
@pytest.mark.parametrize("name", REAL_BROKERS)
def test_rejected_cancel_stops_sync_before_placing(
    monkeypatch: Any, name: str, action: Action, status: OrderStatus, accepted: bool
) -> None:
    """舊單刪不掉還有效時，再補單會重複委託（order_executor#79）"""
    broker = BROKERS[name](monkeypatch)
    account = broker.account
    if name in TW_BROKERS:
        _freeze(monkeypatch, broker, (10, 0, 0))
    _arm_cancel(broker, name, accepted)
    native = account.get_orders
    account.get_orders = lambda: {
        oid: dataclasses.replace(o, action=action, status=status) for oid, o in native().items()
    }  # fmt: skip
    sent: list[dict[str, Any]] = []
    account.create_order = lambda **kw: sent.append(kw) or "new"
    account.get_stocks = lambda ids: {
        i: Stock(i, *(CLOSE,) * 5, 1, CLOSE, 1) for i in ids
    }
    account.get_price_info = lambda *_: {}
    rejected = pytest.raises((RuntimeError, ValueError))
    with contextlib.nullcontext() if accepted else rejected:
        OrderExecutor(Position(broker.target), account).create_orders()
    assert len(sent) == accepted


def test_fubon_uncancellable_order_that_left_market_is_skipped(
    monkeypatch: Any,
) -> None:
    broker = BROKERS["fubon"](monkeypatch)
    record = _order_result(can_cancel=False, status=50, filled_qty=1000)
    broker.account.sdk.stock.get_order_results = lambda _: _ok([record])
    broker.account.cancel_order("S1")


@pytest.mark.parametrize(
    "status, still_active",
    [("Submitted", True), ("Filling", True), ("PartFilled", True), ("Filled", False)],
)
def test_pocket_rate_limited_cancel_raises_only_while_order_is_active(
    monkeypatch: Any, status: str, still_active: bool
) -> None:
    """口袋刪單超過流量限制時回傳 None；重查後委託仍有效才報錯"""
    account = BROKERS["pocket"](monkeypatch).account
    _arm_pocket_trade(account, None, status)
    account.api.cancel_order = lambda _: None
    with pytest.raises(RuntimeError) if still_active else contextlib.nullcontext():
        account.cancel_order("p-1")


def test_fugle_failed_odd_lot_cancel_leaves_no_reorder_callback(
    monkeypatch: Any,
) -> None:
    broker = BROKERS["fugle"](monkeypatch)
    module = sys.modules[type(broker.account).__module__]
    module.callbacks.clear()
    order_id = broker.reprice["odd_lot"]()
    broker.account.update_order(order_id, price=CLOSE + 1)
    assert module.callbacks == {}


def test_tw_session_requires_timezone_and_converts_to_taipei() -> None:
    with pytest.raises(ValueError):
        tw_session(True, datetime.datetime(2026, 10, 21, 13, 40))
    utc_host = datetime.datetime(2026, 10, 21, 5, 40, tzinfo=datetime.timezone.utc)
    assert tw_session(True, utc_host) is TWSession.AFTER_HOURS_ODD
