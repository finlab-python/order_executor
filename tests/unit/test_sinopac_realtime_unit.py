from __future__ import annotations

import importlib
import sys
import types

import pandas as pd
import pytest

from finlab_online.core.enums import Action, OrderStatus
from finlab_online.core.realtime_models import ConnectionState

from ..utils.mock_helpers import patch_utc_host_clock


class _FakeQuote:
    def __init__(self) -> None:
        self.event_cb = None
        self.subscriptions: list[tuple[str, str | None]] = []
        self.unsubscriptions: list[tuple[str, str | None]] = []

    def on_event(self, callback: object) -> object:
        self.event_cb = callback
        return callback

    def subscribe(self, contract: object, quote_type: str | None = None) -> None:
        self.subscriptions.append((contract.code, quote_type))

    def unsubscribe(self, contract: object, quote_type: str | None = None) -> None:
        self.unsubscriptions.append((contract.code, quote_type))


class _FakeContracts:
    """Mimics shioaji 1.7 api.contracts with exchange auto-resolution."""

    _exchange_by_code = {"2330": "TSE", "8042": "OTC"}

    def get(self, code: str) -> types.SimpleNamespace | None:
        exchange = self._exchange_by_code.get(code)
        if exchange is None:
            return None
        return types.SimpleNamespace(
            security_type="Stock", code=code, exchange=exchange,
        )


class _FakeShioaji:
    def __init__(self) -> None:
        self.tick_cb = None
        self.bidask_cb = None
        self.order_cb = None
        self.quote = _FakeQuote()
        self.contracts = _FakeContracts()
        self.stock_account = types.SimpleNamespace(account_id="9809789")
        self.snapshot_calls: list[list[tuple[str | None, str | None]]] = []
        self.placed_orders: list[tuple[object, object]] = []

    def snapshots(self, contracts: list[object]) -> list[types.SimpleNamespace]:
        self.snapshot_calls.append([(c.code, c.exchange) for c in contracts])
        return [
            types.SimpleNamespace(
                code=c.code,
                exchange=c.exchange,
                open=100.0,
                high=105.0,
                low=99.0,
                close=102.0,
                buy_price=101.5,
                buy_volume=12,
                sell_price=102.5,
                sell_volume=15,
                change_rate=1.2,
            )
            for c in contracts
        ]

    def Order(self, **kwargs: object) -> types.SimpleNamespace:
        return types.SimpleNamespace(**kwargs)

    def place_order(
        self, contract: object, order: object
    ) -> types.SimpleNamespace:
        self.placed_orders.append((contract, order))
        return types.SimpleNamespace(status=types.SimpleNamespace(id="order-1"))

    def ticks(self, contract: object, date: str | None = None) -> types.SimpleNamespace:
        return types.SimpleNamespace(
            ts=[1_700_000_000_000_000, 1_700_000_001_000_000],
            close=[581.0, 582.0],
            volume=[2, 1],
            tick_type=[1, 2],
        )

    def on_tick_stk_v1(self) -> object:
        def decorator(callback: object) -> object:
            self.tick_cb = callback
            return callback

        return decorator

    def on_bidask_stk_v1(self) -> object:
        def decorator(callback: object) -> object:
            self.bidask_cb = callback
            return callback

        return decorator

    def set_order_callback(self, callback: object) -> None:
        self.order_cb = callback


def _import_sinopac_module_with_fake_sdk(
    monkeypatch: pytest.MonkeyPatch,
) -> types.ModuleType:
    shioaji_module = types.ModuleType("shioaji")
    shioaji_module.Shioaji = object
    shioaji_module.constant = types.SimpleNamespace(
        QuoteType=types.SimpleNamespace(Tick="Tick", BidAsk="BidAsk")
    )

    constant_module = types.ModuleType("shioaji.constant")
    constant_module.StockPriceType = types.SimpleNamespace(LMT="LMT")
    constant_module.StockOrderLot = types.SimpleNamespace(
        Common="Common", IntradayOdd="IntradayOdd", Odd="Odd", Fixing="Fixing"
    )
    constant_module.Action = types.SimpleNamespace(Buy="Buy", Sell="Sell")
    constant_module.OrderType = types.SimpleNamespace(ROD="ROD")
    constant_module.Unit = types.SimpleNamespace(Share="Share")
    constant_module.OrderState = types.SimpleNamespace(
        StockDeal=types.SimpleNamespace(value="SDEAL"),
        FuturesDeal=types.SimpleNamespace(value="FDEAL"),
        StockOrder=types.SimpleNamespace(value="SORDER"),
        FuturesOrder=types.SimpleNamespace(value="FORDER"),
    )

    order_module = types.ModuleType("shioaji.order")
    order_module.Trade = object

    position_module = types.ModuleType("shioaji.position")
    position_module.StockPosition = object
    position_module.SettlementV1 = object

    monkeypatch.setitem(sys.modules, "shioaji", shioaji_module)
    monkeypatch.setitem(sys.modules, "shioaji.constant", constant_module)
    monkeypatch.setitem(sys.modules, "shioaji.order", order_module)
    monkeypatch.setitem(sys.modules, "shioaji.position", position_module)
    sys.modules.pop("finlab_online.brokers.sinopac", None)

    module = importlib.import_module("finlab_online.brokers.sinopac")
    return importlib.reload(module)


def _make_account(
    sinopac_module: types.ModuleType, api: object
) -> object:
    account = sinopac_module.SinopacAccount.__new__(
        sinopac_module.SinopacAccount
    )
    account.api = api
    return account


def _forbid_fetch(api: object) -> None:
    api.fetch_contracts = lambda **kwargs: pytest.fail(
        "fetch_contracts must not be called on the shioaji >= 1.7 path"
    )


def test_sinopac_realtime_callbacks_cover_tick_book_order_fill_and_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sinopac_module = _import_sinopac_module_with_fake_sdk(monkeypatch)
    SinopacAccount = sinopac_module.SinopacAccount

    account = SinopacAccount.__new__(SinopacAccount)
    account.api = _FakeShioaji()
    account._init_realtime()

    ticks = []
    bidasks = []
    updates = []
    fills = []
    connections = []
    account.on_tick(ticks.append)
    account.on_bidask(bidasks.append)
    account.on_order_update(updates.append)
    account.on_fill(fills.append)
    account.on_connection(
        lambda state, message="": connections.append((state, message))
    )

    account.connect_realtime()

    account.api.tick_cb(
        "TSE",
        types.SimpleNamespace(
            code="2330",
            close=581.0,
            volume=2,
            total_volume=100,
            datetime=types.SimpleNamespace(),
            open=579.0,
            high=582.0,
            low=578.0,
            avg_price=580.0,
            tick_type=1,
            reference=572.0,
        ),
    )
    account.api.bidask_cb(
        "TSE",
        types.SimpleNamespace(
            code="2330",
            bid_price=[580.0],
            bid_volume=[100],
            ask_price=[581.0],
            ask_volume=[150],
            datetime=types.SimpleNamespace(),
        ),
    )
    account.api.order_cb(
        types.SimpleNamespace(value="SORDER"),
        types.SimpleNamespace(
            id="o-1",
            code="2330",
            action="Buy",
            price=581.0,
            quantity=1.0,
            deal_quantity=0.5,
            status="PartFilled",
            order_cond="Cash",
            order_datetime=types.SimpleNamespace(),
        ),
    )
    account.api.order_cb(
        types.SimpleNamespace(value="SDEAL"),
        types.SimpleNamespace(
            seqno="o-1",
            code="2330",
            action="Sell",
            price=582.0,
            quantity=0.5,
            ts=1_700_000_000_000,
        ),
    )
    account.api.quote.event_cb(0, 0, "ok", "connected")

    assert len(ticks) == 1
    assert ticks[0].stock_id == "2330"
    assert len(bidasks) == 1
    assert bidasks[0].bid_prices[0] == 580.0

    assert len(updates) == 1
    assert updates[0].action == Action.BUY
    assert updates[0].status == OrderStatus.PARTIALLY_FILLED

    assert len(fills) == 1
    assert fills[0].action == Action.SELL
    assert fills[0].quantity == 0.5

    assert connections[0][0] == ConnectionState.CONNECTED
    assert connections[-1][0] == ConnectionState.CONNECTED


def test_sinopac_subscribe_ticks_and_bidask(monkeypatch: pytest.MonkeyPatch) -> None:
    sinopac_module = _import_sinopac_module_with_fake_sdk(monkeypatch)

    account = _make_account(sinopac_module, _FakeShioaji())
    account._init_realtime()

    account.subscribe_ticks(["2330"])
    account.subscribe_bidask(["2330"])
    account.unsubscribe_ticks(["2330"])
    account.unsubscribe_bidask(["2330"])

    assert ("2330", "Tick") in account.api.quote.subscriptions
    assert ("2330", "BidAsk") in account.api.quote.subscriptions
    assert ("2330", "Tick") in account.api.quote.unsubscriptions
    assert ("2330", "BidAsk") in account.api.quote.unsubscriptions


def test_sinopac_resolves_otc_exchange_for_stocks_and_orders(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sinopac_module = _import_sinopac_module_with_fake_sdk(monkeypatch)

    account = _make_account(sinopac_module, _FakeShioaji())
    account.trades = {}

    stocks = account.get_stocks(["2330", "8042"])

    assert sorted(stocks) == ["2330", "8042"]
    assert ("8042", "OTC") in account.api.snapshot_calls[-1]

    account.get_price_info = lambda: {"8042": {"漲停價": 110, "跌停價": 90}}
    order_id = account.create_order(
        sinopac_module.Action.BUY,
        stock_id="8042",
        quantity=1,
        price=100,
    )

    assert order_id == "order-1"
    assert account.api.placed_orders[0][0].code == "8042"
    assert account.api.placed_orders[0][0].exchange == "OTC"


class _FakeLegacyShioaji:
    """Mimics shioaji < 1.7: no lowercase ``contracts`` accessor.

    ``Contracts.Stocks`` is a plain dict, matching the legacy SDK's
    indexable, KeyError-on-miss lookup.
    """

    def __init__(
        self,
        contracts: dict[str, object] | None = None,
        fetch_result: dict[str, object] | None = None,
        initialize_contracts: bool = True,
    ) -> None:
        if initialize_contracts:
            self.Contracts = types.SimpleNamespace(Stocks=dict(contracts or {}))
        self._fetch_result = dict(fetch_result or {})
        self.fetch_calls: list[tuple[object, object]] = []

    def fetch_contracts(
        self, contract_download: object = False, contracts_timeout: object = 0
    ) -> None:
        self.fetch_calls.append((contract_download, contracts_timeout))
        # Like the real SDK, contracts_timeout=0 means a non-blocking fetch:
        # contracts are not available by the time this call returns.
        if contract_download and contracts_timeout:
            if not hasattr(self, "Contracts"):
                self.Contracts = types.SimpleNamespace(Stocks={})
            self.Contracts.Stocks.update(self._fetch_result)


def test_sinopac_get_contract_returns_present_contract_without_fetch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sinopac_module = _import_sinopac_module_with_fake_sdk(monkeypatch)
    contract = types.SimpleNamespace(code="2330")
    api = _FakeLegacyShioaji(contracts={"2330": contract})
    account = _make_account(sinopac_module, api)

    assert account._get_contract("2330") is contract
    assert api.fetch_calls == []


@pytest.mark.parametrize("initialize_contracts", [True, False])
def test_sinopac_get_contract_fetches_once_when_legacy_contract_missing(
    monkeypatch: pytest.MonkeyPatch,
    initialize_contracts: bool,
) -> None:
    sinopac_module = _import_sinopac_module_with_fake_sdk(monkeypatch)
    contract = types.SimpleNamespace(code="8421")
    api = _FakeLegacyShioaji(
        fetch_result={"8421": contract}, initialize_contracts=initialize_contracts,
    )
    account = _make_account(sinopac_module, api)

    assert hasattr(api, "Contracts") is initialize_contracts
    assert account._get_contract("8421") is contract
    assert account._get_contract("8421") is contract
    [(contract_download, contracts_timeout)] = api.fetch_calls
    assert contract_download is True
    assert contracts_timeout > 0


def test_sinopac_get_contract_modern_contracts_path_never_fetches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sinopac_module = _import_sinopac_module_with_fake_sdk(monkeypatch)
    api = _FakeShioaji()
    _forbid_fetch(api)
    account = _make_account(sinopac_module, api)

    assert account._get_contract("2330").code == "2330"


def test_sinopac_get_contract_modern_miss_raises_without_fetch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sinopac_module = _import_sinopac_module_with_fake_sdk(monkeypatch)
    api = _FakeShioaji()
    _forbid_fetch(api)
    account = _make_account(sinopac_module, api)

    with pytest.raises(KeyError):
        account._get_contract("9999")


@pytest.mark.parametrize("initialize_contracts", [True, False])
def test_sinopac_get_contract_raises_when_still_missing_after_fetch(
    monkeypatch: pytest.MonkeyPatch,
    initialize_contracts: bool,
) -> None:
    sinopac_module = _import_sinopac_module_with_fake_sdk(monkeypatch)
    api = _FakeLegacyShioaji(initialize_contracts=initialize_contracts)
    account = _make_account(sinopac_module, api)

    with pytest.raises(KeyError):
        account._get_contract("9999")
    # The one-time download must not be re-run on a later miss.
    with pytest.raises(KeyError):
        account._get_contract("9999")
    assert len(api.fetch_calls) == 1


@pytest.mark.parametrize("error", [RuntimeError("download failed"), AttributeError("Contracts")])
def test_sinopac_get_contract_propagates_legacy_download_error(
    monkeypatch: pytest.MonkeyPatch, error: Exception,
) -> None:
    sinopac_module = _import_sinopac_module_with_fake_sdk(monkeypatch)
    api = _FakeLegacyShioaji(initialize_contracts=False)
    account = _make_account(sinopac_module, api)

    def fail_download(**kwargs: object) -> None:
        raise error

    api.fetch_contracts = fail_download
    with pytest.raises(type(error), match=str(error)):
        account._get_contract("2330")
    assert account._contracts_fetched is False


def test_sinopac_backfill_ticks_uses_historical_tick_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sinopac_module = _import_sinopac_module_with_fake_sdk(monkeypatch)

    account = _make_account(sinopac_module, _FakeShioaji())
    account._init_realtime()

    ticks = []
    account.on_tick(ticks.append)

    backfilled = account.backfill_ticks(["2330"], emit=True)

    assert len(backfilled["2330"]) == 2
    assert [tick.price for tick in backfilled["2330"]] == [581.0, 582.0]
    assert [tick.total_volume for tick in backfilled["2330"]] == [2, 3]
    assert [tick.tick_type for tick in backfilled["2330"]] == [1, 2]
    assert [tick.price for tick in ticks] == [581.0, 582.0]


_ODD_LOT_ORDER_ID = "odd-1"
_ODD_LOT_PRICE_INFO = {"2330": {"漲停價": 638.0, "跌停價": 522.0}}


def _odd_lot_trade(
    order_id: str = _ODD_LOT_ORDER_ID,
    quantity: int = 300,
    deal_quantity: int = 0,
    cancel_quantity: int = 0,
) -> types.SimpleNamespace:
    """A working intraday odd-lot buy of 2330, 300 shares by default."""
    return types.SimpleNamespace(
        contract=types.SimpleNamespace(code="2330", exchange="TSE"),
        order=types.SimpleNamespace(
            action="Buy",
            order_cond="Cash",
            daytrade_short=False,
            quantity=quantity,
            price=580.0,
            order_lot="IntradayOdd",
        ),
        status=types.SimpleNamespace(
            id=order_id,
            status="Submitted",
            deal_quantity=deal_quantity,
            cancel_quantity=cancel_quantity,
            modified_price=0,
            order_datetime=None,
        ),
    )


class _FakeOrderShioaji(_FakeShioaji):
    """Shioaji fake holding one odd-lot order, with injectable failures."""

    def __init__(
        self,
        cancel_error: Exception | None = None,
        place_error: Exception | None = None,
        **trade_fields: int,
    ) -> None:
        super().__init__()
        self.cancel_error = cancel_error
        self.place_error = place_error
        self.trade = _odd_lot_trade(**trade_fields)
        self.fill_on_cancel = 0  # 刪單途中又成交的股數
        self.cancelled: list[str] = []
        self.updated: list[tuple[str, float | None, int | None]] = []

    def update_status(self, account: object) -> None:
        pass

    def list_trades(self) -> list[types.SimpleNamespace]:
        return [self.trade]

    def update_order(
        self, trade: types.SimpleNamespace, price: float | None = None, qty: int | None = None
    ) -> None:
        self.updated.append((trade.status.id, price, qty))

    def cancel_order(self, trade: types.SimpleNamespace) -> types.SimpleNamespace:
        """Like the real SDK: updates the trade in place; cancel_quantity is cumulative."""
        if self.cancel_error is not None:
            raise self.cancel_error
        self.cancelled.append(trade.status.id)
        status = trade.status
        status.deal_quantity += self.fill_on_cancel
        status.cancel_quantity = trade.order.quantity - status.deal_quantity
        status.status = "Cancelled" if status.cancel_quantity else "Filled"
        return trade

    def place_order(
        self, contract: object, order: object
    ) -> types.SimpleNamespace:
        if self.place_error is not None:
            raise self.place_error
        return super().place_order(contract, order)


def _make_odd_lot_account(
    sinopac_module: types.ModuleType, api: _FakeOrderShioaji
) -> object:
    account = _make_account(sinopac_module, api)
    account.trades = {}
    account.get_price_info = lambda: _ODD_LOT_PRICE_INFO
    return account


@pytest.mark.parametrize(
    "trade_fields, remaining_shares",
    [
        ({}, 300),
        ({"quantity": 500, "deal_quantity": 100, "cancel_quantity": 200}, 200),
    ],
)
def test_sinopac_update_odd_lot_order_cancels_and_replaces_remaining_shares(
    monkeypatch: pytest.MonkeyPatch, trade_fields: dict, remaining_shares: int
) -> None:
    sinopac_module = _import_sinopac_module_with_fake_sdk(monkeypatch)
    api = _FakeOrderShioaji(**trade_fields)
    account = _make_odd_lot_account(sinopac_module, api)

    account.update_order(_ODD_LOT_ORDER_ID, price=585.0)

    assert api.cancelled == [_ODD_LOT_ORDER_ID]
    [(contract, order)] = api.placed_orders
    assert contract.code == "2330"
    # shioaji's Order only accepts int quantities.
    assert type(order.quantity) is int
    assert order.quantity == remaining_shares
    assert order.price == 585.0


def test_sinopac_update_order_rejects_price_with_quantity_before_cancelling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sinopac_module = _import_sinopac_module_with_fake_sdk(monkeypatch)
    api = _FakeOrderShioaji()
    account = _make_odd_lot_account(sinopac_module, api)
    with pytest.raises(ValueError, match="同時"):
        account.update_order(_ODD_LOT_ORDER_ID, price=585.0, quantity=50)
    assert (api.cancelled, api.updated, api.placed_orders) == ([], [], [])


def test_sinopac_update_odd_lot_order_reduces_quantity_in_place(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sinopac_module = _import_sinopac_module_with_fake_sdk(monkeypatch)
    api = _FakeOrderShioaji()
    account = _make_odd_lot_account(sinopac_module, api)

    account.update_order(_ODD_LOT_ORDER_ID, quantity=100)

    assert api.updated == [(_ODD_LOT_ORDER_ID, None, 100)]
    assert api.cancelled == []
    assert api.placed_orders == []


def test_sinopac_update_odd_lot_order_raises_when_replace_fails_after_cancel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sinopac_module = _import_sinopac_module_with_fake_sdk(monkeypatch)
    broker_error = ValueError("broker rejected order: price out of range")
    api = _FakeOrderShioaji(place_error=broker_error)
    account = _make_odd_lot_account(sinopac_module, api)

    with pytest.raises(sinopac_module.OddLotRepriceError) as excinfo:
        account.update_order(_ODD_LOT_ORDER_ID, price=585.0)

    message = str(excinfo.value)
    assert _ODD_LOT_ORDER_ID in message
    assert "2330" in message
    assert "300" in message
    assert "585.0" in message
    assert str(broker_error) in message
    assert excinfo.value.__cause__ is broker_error
    assert api.cancelled == [_ODD_LOT_ORDER_ID]


def test_sinopac_update_odd_lot_order_raises_when_replace_returns_no_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sinopac_module = _import_sinopac_module_with_fake_sdk(monkeypatch)
    api = _FakeOrderShioaji()
    account = _make_odd_lot_account(sinopac_module, api)
    # create_order returns "" when the stock is missing from price info.
    account.get_price_info = dict

    with pytest.raises(sinopac_module.OddLotRepriceError, match="no order id"):
        account.update_order(_ODD_LOT_ORDER_ID, price=585.0)

    assert api.placed_orders == []


def test_sinopac_update_odd_lot_order_keeps_original_when_cancel_fails(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    sinopac_module = _import_sinopac_module_with_fake_sdk(monkeypatch)
    api = _FakeOrderShioaji(cancel_error=ValueError("order already filled"))
    account = _make_odd_lot_account(sinopac_module, api)

    account.update_order(_ODD_LOT_ORDER_ID, price=585.0)

    assert api.placed_orders == []
    assert list(account.get_orders()) == [_ODD_LOT_ORDER_ID]
    assert "order already filled" in caplog.text


@pytest.mark.parametrize(
    "last_price, short_value", [(500.0, 449_287.5), (600.0, 349_145.0)]
)
@pytest.mark.parametrize(
    "code, long_value", [("2330", 99_557.9275), ("0050", 99_757.6425), ("00679B", 99_857.5)]
)
def test_sinopac_total_balance_values_short_position_at_buyback_cost(
    monkeypatch: pytest.MonkeyPatch, last_price: float, short_value: float,
    code: str, long_value: float,
) -> None:
    sinopac_module = _import_sinopac_module_with_fake_sdk(monkeypatch)
    long = {"code": code, "direction": "Buy", "quantity": 1000, "last_price": 100.0,
            "collateral": 0, "short_sale_margin": 0,
            "margin_purchase_amount": 0, "interest": 0}
    # Sold short 1000 shares at 500: 500,000 collateral, 450,000 margin.
    short = {**long, "direction": "Sell", "last_price": last_price,
             "collateral": 500_000, "short_sale_margin": 450_000}
    api = types.SimpleNamespace(
        stock_account=object(),
        list_positions=lambda account, unit: [
            types.SimpleNamespace(dict=lambda p=p: p) for p in (long, short)
        ],
        account_balance=lambda: types.SimpleNamespace(acc_balance=1_000_000),
        settlements=lambda account: [],
    )
    account = _make_account(sinopac_module, api)

    assert account.get_total_balance() == pytest.approx(
        1_000_000 + long_value + short_value, abs=1e-6
    )


@pytest.mark.parametrize(
    "taipei, session_date, limits",
    [
        # 收盤後 reference_price 還是今天：預約單用今天收盤 102 推的明天漲跌停
        ((15, 30, 0), "2026-10-21", (112.0, 91.8)),
        # 18:09 換成明天、或盤中：照 reference_price
        ((18, 30, 0), "2026-10-22", (110.0, 90.0)),
        ((10, 0, 0), "2026-10-21", (110.0, 90.0)),
    ],
)
def test_sinopac_limit_orders_use_limits_of_the_session_they_enter(
    monkeypatch: pytest.MonkeyPatch,
    taipei: tuple[int, int, int],
    session_date: str,
    limits: tuple[float, float],
) -> None:
    sinopac_module = _import_sinopac_module_with_fake_sdk(monkeypatch)
    hour, minute, second = taipei
    patch_utc_host_clock(monkeypatch, sinopac_module, (hour - 8, minute, second))
    account = _make_account(sinopac_module, _FakeShioaji())
    account.trades = {}
    account.get_price_info = lambda: {"2330": {
        "收盤價": 100.0, "漲停價": 110.0, "跌停價": 90.0,
        "適用交易日": pd.Timestamp(session_date),
    }}  # fmt: skip

    for action in (Action.BUY, Action.SELL):
        account.create_order(action, "2330", 1, market_order=True)
        account.create_order(action, "2330", 1, best_price_limit=True)

    up, dn = limits
    sent = [order.price for _, order in account.api.placed_orders]
    assert sent == [up, dn, dn, up]
