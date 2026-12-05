"""永豐複委託美股帳戶 SinopacUSAccount（order_executor#117）；只用假 SDK，不登入、不送單"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace as NS
from typing import Any

import pytest
from finlab_online.core.enums import Action, OrderStatus
from finlab_online.portfolio.broker_history import fetch_history

from .test_sinopac_realtime_unit import _import_sinopac_module_with_fake_sdk

INTL = NS(account_type="H", broker_id="9A95", account_id="0001", signed=True)


def _trade(order_id: str, account: Any = INTL) -> NS:
    return NS(
        contract=NS(code="AAPL"),
        order=NS(action="Buy", price=Decimal("180.25"), quantity=Decimal(10), account=account),
        status=NS(id=order_id, status="Submitted", order_quantity=Decimal(10), deal_quantity=Decimal(3),
                  cancel_quantity=Decimal(0), order_datetime=None, msg=""),
    )  # fmt: skip


class _Api:
    def __init__(self) -> None:
        self.placed: list[Any] = []
        self.trades = [
            _trade("us-1"),
            _trade("tw-1", NS(**{**vars(INTL), "account_type": "S"})),
        ]
        self.contracts = NS(get=lambda code, region: NS(code=code))
        self.cancel_status: str | None = "Cancelled"  # None：券商沒回報
        self.place_status = "PendingSubmit"

    def update_status(self, account: Any = None, trade: Any = None) -> None: ...
    def list_trades(self) -> list[NS]: return self.trades  # fmt: skip

    def list_positions(self, account: Any) -> list[NS]: return [NS(code="AAPL", quantity=Decimal("2.5"))]  # fmt: skip

    def account_balance(self, account: Any, currency: str) -> NS: return NS(balance=100)  # fmt: skip

    def settlements(self, account: Any) -> list[NS]: return [NS(net_amount=Decimal("-9554.64"), currency="USD")]  # fmt: skip

    def place_order(self, contract: Any, order: Any) -> NS:
        self.placed.append(order)
        return NS(status=NS(id="us-new", status=self.place_status, msg="REJECTED"))

    def cancel_order(self, trade: Any) -> None:
        s = trade.status
        s.status = self.cancel_status or s.status
        if s.status == "Cancelled":
            s.cancel_quantity = trade.order.quantity - s.deal_quantity


def _account(monkeypatch: Any) -> Any:
    module = _import_sinopac_module_with_fake_sdk(monkeypatch)
    module.sj.StockOrder = lambda **kw: kw
    account = module.SinopacUSAccount.__new__(module.SinopacUSAccount)
    account.api, account.account = _Api(), INTL
    return account


@pytest.mark.parametrize(
    "action, qty, price, sent",
    [
        (Action.BUY, 2.7, 180.256, (2, "LMT", Decimal("180.25"))),
        (Action.SELL, "3", 0.12345, (3, "LMT", Decimal("0.1235"))),
        (Action.BUY, 0.5, 180.0, None),  # 不足 1 股不送
    ],
)
def test_create_order_sends_whole_shares_on_tick(monkeypatch: Any, action: Action, qty: Any, price: float, sent: Any) -> None:  # fmt: skip
    account = _account(monkeypatch)
    account.create_order(action, "AAPL", qty, price)
    orders = [(o["quantity"], o["price_type"], o["price"]) for o in account.api.placed]
    assert orders == ([sent] if sent else [])
    assert all(
        o["account"] is INTL and o["time_in_force"] == "DAY" for o in account.api.placed
    )


def test_orders_positions_and_balances_only_read_the_intl_account(
    monkeypatch: Any,
) -> None:
    account = _account(monkeypatch)
    orders = account.get_orders()
    assert list(orders) == ["us-1"]
    assert (orders["us-1"].price, orders["us-1"].status) == (180.25, OrderStatus.NEW)
    assert account.get_position().position[0]["quantity"] == Decimal("2.5")
    assert account.get_settlement() == -9554.64
    with pytest.raises(NotImplementedError):
        account.get_total_balance()


def test_reprice_replaces_only_the_cancelled_shares(monkeypatch: Any) -> None:
    account = _account(monkeypatch)
    account.api.place_status = "Failed"  # 重下被拒要報錯，原單已經刪掉了
    with pytest.raises(RuntimeError, match="請手動補單"):
        account.update_order("us-1", price=181)
    [order] = account.api.placed
    assert (order["action"], order["quantity"], order["price"]) == (
        "Buy",
        7,
        Decimal("181.00"),
    )


@pytest.mark.parametrize("cancel_status", ["Failed", None])
def test_rejected_or_unconfirmed_cancel_never_replaces(monkeypatch: Any, cancel_status: Any) -> None:  # fmt: skip
    monkeypatch.setattr("time.sleep", lambda *_: None)
    account = _account(monkeypatch)
    account.api.cancel_status = cancel_status
    with pytest.raises(RuntimeError):
        account.cancel_order("us-1")
    # 刪單被拒的 Failed 可能還在市場上，下一輪 executor 要先刪它，不能略過去補單
    assert account.get_orders()["us-1"].status == OrderStatus.NEW
    account.update_order("us-1", price=181)
    assert account.api.placed == []
    # 券商沒接受的失敗委託才算結束：模擬環境非交易時段的市價單有委託書號，order_quantity 是 0
    account.api.trades[0].status.order_quantity = Decimal(0)
    ended = OrderStatus.CANCEL if cancel_status else OrderStatus.NEW
    assert account.get_orders()["us-1"].status == ended


def _lot(day: str, qty: str, price: int, cost: str, kind: str = "Buy") -> NS:
    return NS(acquired_date=day, quantity=Decimal(qty), price=Decimal(price),
              cost=Decimal(cost), acquisition_type=kind)  # fmt: skip


def test_trade_review_history_comes_from_broker_lots(monkeypatch: Any) -> None:
    monkeypatch.setattr("time.sleep", lambda *_: None)
    api = (account := _account(monkeypatch)).api
    api.list_profit_loss = lambda acct, begin, end: [
        NS(detail_id="opaque", code="AAPL", date="2026-11-20", quantity=Decimal(5),
           price=Decimal(200), cost=Decimal(905), pnl=Decimal(90))
    ]  # fmt: skip
    api.list_profit_loss_detail = lambda acct, detail_id: [_lot("2026-11-02", "5", 180, "905")]  # fmt: skip
    api.list_positions = lambda acct: [NS(id=0, code="AAPL", quantity=Decimal("1.5"))]
    api.list_position_detail = lambda acct, detail_id: [
        _lot("2026-11-03", "1.5", 190, "286"), _lot("2026-11-10", "1", 0, "0", "NonTrade"),
    ]  # fmt: skip
    hist = fetch_history(account, "2026-11-01", "2026-11-30")
    fills = hist.fills[["time", "action", "quantity", "price", "fee"]]
    assert [(str(t), *rest) for t, *rest in fills.itertuples(index=False)] == [
        ("2026-11-02 09:30:00", "buy", 5.0, 180.0, 5.0),
        ("2026-11-20 16:00:00", "sell", 5.0, 200.0, 5.0),  # 1000 − 損益 90 − 成本 905
        ("2026-11-03 09:30:00", "buy", 1.5, 190.0, 1.0),  # 配股的稅批不是成交
    ]
    assert hist.holdings == {"AAPL": 1.5}
