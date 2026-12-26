"""台股 SinopacAccount(simulation=True)（order_executor#130）；只用假 SDK，不登入、不送單"""

from __future__ import annotations

from types import SimpleNamespace as NS
from typing import Any

import pytest
from finlab_online.core.account import TWOrderPlan, TWSession
from finlab_online.core.executor import OrderExecutor
from finlab_online.core.position import Position

from .test_sinopac_realtime_unit import (
    _FakeShioaji,
    _import_sinopac_module_with_fake_sdk,
)


class _Api(_FakeShioaji):
    made: list[_Api] = []
    login_error: Exception | None = None

    def __init__(self, simulation: bool = False) -> None:
        super().__init__()
        self.is_simulation, self.ca = simulation, []
        self.made.append(self)

    def login(self, *args: Any, **kwargs: Any) -> list[Any]:
        if self.login_error:
            raise self.login_error
        return [self.stock_account]

    def activate_ca(self, **kwargs: Any) -> None: self.ca.append(kwargs)  # fmt: skip

    def update_status(self, account: Any) -> None: ...
    def list_positions(self, account: Any, unit: Any) -> list[Any]: return []  # fmt: skip

    def list_trades(self) -> list[Any]:
        return [
            NS(contract=contract, order=NS(**{**vars(order), "daytrade_short": False}),
               status=NS(id="order-1", status="Filled", deal_quantity=order.quantity,
                         modified_price=0, order_datetime=None))
            for contract, order in self.placed_orders
        ]  # fmt: skip


@pytest.fixture
def module(monkeypatch: Any, tmp_path: Any) -> Any:
    """本機已經設好正式環境的金鑰與憑證"""
    module = _import_sinopac_module_with_fake_sdk(monkeypatch)
    monkeypatch.setattr(_Api, "made", [])
    monkeypatch.setattr(module.sj, "Shioaji", _Api)
    cert = tmp_path / "prod.pfx"
    cert.touch()
    for key, value in {
        "API_KEY": "k", "SECRET_KEY": "s", "CERT_PERSON_ID": "id",
        "CERT_PASSWORD": "pw", "CERT_PATH": str(cert),
    }.items():  # fmt: skip
        monkeypatch.setenv(f"SHIOAJI_{key}", value)
    cls = module.SinopacAccount
    monkeypatch.setattr(cls, "get_price_info", lambda self: {"2330": {}})
    monkeypatch.setattr(
        cls, "_plan_order", lambda *a, **k: TWOrderPlan(TWSession.COMMON, "Common")
    )
    monkeypatch.setattr(OrderExecutor, "_order_price", lambda self, sid, last, *a: last)
    return module


def test_simulation_never_activates_the_certificate_on_first_run_or_restart(
    module: Any, monkeypatch: Any
) -> None:
    module.SinopacAccount(simulation=True)
    monkeypatch.delenv("SHIOAJI_CERT_PATH")
    module.SinopacAccount("sim-key", "sim-secret", simulation=True)
    assert [(api.is_simulation, api.ca) for api in _Api.made] == [(True, [])] * 2


def test_failed_simulation_login_does_not_fall_back(
    module: Any, monkeypatch: Any
) -> None:
    monkeypatch.setattr(_Api, "login_error", RuntimeError("login failed"))
    with pytest.raises(RuntimeError, match="login failed"):
        module.SinopacAccount(simulation=True)
    assert [api.is_simulation for api in _Api.made] == [True]


def test_production_login_is_unchanged(module: Any, monkeypatch: Any) -> None:
    module.SinopacAccount()
    [api] = _Api.made
    assert not api.is_simulation
    assert [ca["person_id"] for ca in api.ca] == ["id"]
    monkeypatch.delenv("SHIOAJI_CERT_PATH")
    with pytest.raises(ValueError, match="certificate_path"):
        module.SinopacAccount()


@pytest.mark.parametrize("simulation, lots", [(True, [2]), (False, [500, 2])])
def test_executor_sends_only_round_lots_to_simulation(
    module: Any, simulation: bool, lots: list[int]
) -> None:
    account = module.SinopacAccount(simulation=simulation)
    executor = OrderExecutor(Position({"2330": 2.5}), account=account)
    executor.create_orders(view_only=True)
    assert account.api.placed_orders == []
    executor.create_orders()
    # 零股不送、也不進位成整股；委託與查回報都走同一個連線
    assert [order.quantity for _, order in account.api.placed_orders] == lots
    assert account.get_orders()["order-1"].filled_quantity == 2
    assert _Api.made == [account.api]


@pytest.mark.parametrize("query", ["get_cash", "get_settlement", "get_total_balance"])
def test_simulation_has_no_cash_queries(module: Any, query: str) -> None:
    with pytest.raises(NotImplementedError, match="總資金"):
        getattr(module.SinopacAccount(simulation=True), query)()
