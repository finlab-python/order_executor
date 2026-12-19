from __future__ import annotations

import importlib
import sys
import types
from typing import Any


def _import_fugle_module_with_fake_sdk(monkeypatch: Any) -> types.ModuleType:
    sdk_module = types.ModuleType("esun_trade.sdk")
    sdk_module.SDK = object

    order_module = types.ModuleType("esun_trade.order")
    order_module.OrderObject = types.SimpleNamespace

    constant_module = types.ModuleType("esun_trade.constant")
    constant_module.Action = types.SimpleNamespace(Buy="B", Sell="S")
    ap_codes = ("Common", "IntradayOdd", "Odd", "AfterMarket")
    constant_module.APCode = types.SimpleNamespace(**{c: c for c in ap_codes})
    trades = ("Cash", "Margin", "Short", "DayTradingSell")
    constant_module.Trade = types.SimpleNamespace(**{t: t for t in trades})
    constant_module.PriceFlag = types.SimpleNamespace(Limit="L")
    constant_module.BSFlag = types.SimpleNamespace()

    util_module = types.ModuleType("esun_trade.util")
    util_module.setup_keyring = lambda *args, **kwargs: None
    util_module.set_password = lambda *args, **kwargs: None

    package_module = types.ModuleType("esun_trade")
    package_module.sdk = sdk_module
    package_module.order = order_module
    package_module.constant = constant_module
    package_module.util = util_module

    monkeypatch.setitem(sys.modules, "esun_trade", package_module)
    monkeypatch.setitem(sys.modules, "esun_trade.sdk", sdk_module)
    monkeypatch.setitem(sys.modules, "esun_trade.order", order_module)
    monkeypatch.setitem(sys.modules, "esun_trade.constant", constant_module)
    monkeypatch.setitem(sys.modules, "esun_trade.util", util_module)
    sys.modules.pop("finlab_online.brokers.fugle", None)

    module = importlib.import_module("finlab_online.brokers.fugle")
    return importlib.reload(module)


class _FakeResponse:
    def __init__(self, payload: Any) -> None:
        self.payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> Any:
        return self.payload


def test_fugle_backfill_ticks_uses_marketdata_http_api(monkeypatch: Any) -> None:
    fugle_module = _import_fugle_module_with_fake_sdk(monkeypatch)
    FugleAccount = fugle_module.FugleAccount

    def fake_get(
        url: str, headers: dict | None = None, params: dict | None = None
    ) -> _FakeResponse:
        assert headers == {"X-API-KEY": "demo-key"}
        if url.endswith("/stock/intraday/quote/2330"):
            return _FakeResponse(
                {
                    "symbol": "2330",
                    "previousClose": 100.0,
                    "changePercent": 1.0,
                    "bids": [
                        {"price": 100.0, "size": 10},
                        {"price": 99.5, "size": 9},
                    ],
                    "asks": [
                        {"price": 100.5, "size": 11},
                        {"price": 101.0, "size": 12},
                    ],
                    "time": "09:00:00.000000",
                }
            )
        if url.endswith("/stock/intraday/trades/2330"):
            offset = (params or {}).get("offset", 0)
            return _FakeResponse(
                {
                    "data": (
                        [
                            {
                                "serial": 2,
                                "price": 101.0,
                                "size": 1,
                                "time": "09:00:02.000000",
                            },
                            {
                                "serial": 1,
                                "price": 100.5,
                                "size": 2,
                                "volume": 2,
                                "time": "09:00:01.000000",
                            },
                        ]
                        if offset == 0
                        else []
                    )
                }
            )
        raise AssertionError(f"unexpected URL {url}")

    monkeypatch.setattr(fugle_module.requests, "get", fake_get)

    account = FugleAccount.__new__(FugleAccount)
    account.market_api_key = "demo-key"
    account._init_realtime()

    ticks = []
    account.on_tick(ticks.append)

    backfilled = account.backfill_ticks(["2330"], emit=True)

    assert len(backfilled["2330"]) == 2
    assert [tick.price for tick in backfilled["2330"]] == [100.5, 101.0]
    assert [tick.total_volume for tick in backfilled["2330"]] == [2, 3]
    assert all(tick.prev_close == 100.0 for tick in backfilled["2330"])
    assert all(tick.pct_change == 1.0 for tick in backfilled["2330"])
    assert [tick.price for tick in ticks] == [100.5, 101.0]


def test_fugle_get_bidask_snapshot_uses_marketdata_http_api(monkeypatch: Any) -> None:
    fugle_module = _import_fugle_module_with_fake_sdk(monkeypatch)
    FugleAccount = fugle_module.FugleAccount

    def fake_get(
        url: str, headers: dict | None = None, params: dict | None = None
    ) -> _FakeResponse:
        assert headers == {"X-API-KEY": "demo-key"}
        if url.endswith("/stock/intraday/quote/2330"):
            return _FakeResponse(
                {
                    "symbol": "2330",
                    "bids": [
                        {"price": 100.0, "size": 10},
                        {"price": 99.5, "size": 9},
                    ],
                    "asks": [
                        {"price": 100.5, "size": 11},
                        {"price": 101.0, "size": 12},
                    ],
                    "time": "09:00:00.000000",
                }
            )
        raise AssertionError(f"unexpected URL {url}")

    monkeypatch.setattr(fugle_module.requests, "get", fake_get)

    account = FugleAccount.__new__(FugleAccount)
    account.market_api_key = "demo-key"
    account._init_realtime()

    bidasks = []
    account.on_bidask(bidasks.append)

    snapshots = account.get_bidask_snapshot(["2330"], emit=True)

    assert list(snapshots) == ["2330"]
    assert snapshots["2330"].bid_prices[:2] == [100.0, 99.5]
    assert snapshots["2330"].ask_prices[:2] == [100.5, 101.0]
    assert len(bidasks) == 1
    assert bidasks[0].bid_volumes[:2] == [10, 9]


def test_esun_config_marketdata(monkeypatch: Any, tmp_path: Any) -> None:
    from unittest.mock import Mock, call

    fugle = _import_fugle_module_with_fake_sdk(monkeypatch)
    monkeypatch.delitem(sys.modules, "finlab_online.brokers.esun", raising=False)
    esun = importlib.import_module("finlab_online.brokers.esun")
    config = tmp_path / "config.ini"
    config.write_text("[User]\nAccount = demo\n")
    monkeypatch.setenv("ESUN_CONFIG_PATH", str(config))
    for name in ("ESUN_MARKET_API_KEY", "FUGLE_MARKET_API_KEY"):
        monkeypatch.delenv(name, raising=False)

    trade, market = Mock(), Mock()
    monkeypatch.setattr(fugle, "SDK", trade)
    monkeypatch.setattr(esun.EsunAccount, "check_version", Mock())
    monkeypatch.setattr(fugle.requests, "get", Mock(side_effect=AssertionError))
    monkeypatch.setitem(
        sys.modules, "esun_marketdata", types.SimpleNamespace(EsunMarketdata=market)
    )
    intraday = market.return_value.rest_client.stock.intraday
    intraday.quote.return_value = {
        "symbol": "2330",
        "referencePrice": 90,
        "bids": [{"price": 89, "size": 2}],
        "asks": [{"price": 91, "size": 1}],
    }
    row = {"price": 91, "time": "09:00:00.000000", "size": 1}
    intraday.trades.side_effect = [
        {"data": [dict(row, serial=i) for i in range(500)]},
        {"data": []},
    ]

    account = esun.EsunAccount()
    market.assert_not_called()
    assert account.get_stocks(["2330"])["2330"].close == 90
    assert account.get_bidask_snapshot(["2330"])["2330"].bid_prices == [89]
    assert len(account.backfill_ticks(["2330"])["2330"]) == 500
    market.assert_called_once_with(trade.call_args.args[0])
    market.return_value.login.assert_called_once_with()
    assert intraday.quote.call_args_list == [call(symbol="2330")] * 3
    assert intraday.trades.call_args_list == [
        call(symbol="2330", limit=500, offset=0),
        call(symbol="2330", limit=500, offset=500),
    ]
    fugle.requests.get.assert_not_called()
