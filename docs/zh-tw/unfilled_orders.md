# 下單：沒成交的部分怎麼補

限價單沒成交、或只成交一部分時，帳戶就和策略的目標部位有落差。這一頁帶你用 `finlab-online` 只補還缺的股數、不重複下單，替補單加上價格上限與期限，先用不連券商的模擬帳戶把規則驗證過，最後說明回測能模擬和不能模擬的部分。

這一頁接在[下單：多策略](order_api2.md)之後：你已經用 `PortfolioSyncManager` 每天更新目標、同步帳戶。

## 補單前要知道的三件事

1. **缺口是「目標 − 庫存」。** `OrderExecutor.generate_orders()`（`pm.sync()` 也一樣）用目標部位減掉券商回報的庫存。只成交一部分時，重算就只補剩下的。例如目標 300 股，庫存 100、200、300 股時，缺口分別是 200、100、0 股。
2. **還沒成交的委託不會被扣掉。** 缺口只看庫存，不看掛著的單。帳戶裡還有委託時重算，會再下一次同樣的量；反覆呼叫 `execute_orders(..., cancel_orders=False)` 會一直疊單。`create_orders()` 與 `pm.sync()` 會先撤掉帳戶裡所有未成交的委託再重算，但撤單送出不等於已經撤掉，所以下面的做法把撤單和重算分在兩輪。撤單撤的是整個帳戶的委託，同一個帳戶只能由這支程式下單。
3. **用有效的目標補。** 補單依 `PortfolioSyncManager` 保存的目標：換股、停損停利都已處理，多個策略也已合併。不要用 `report.position` 或幾天前的訊號直接買回。同一個帳戶跑多個策略，要先合成一個目標再補；每個策略各自和帳戶算差額，會把別的策略的持股當成多出來的賣掉。

## 每一輪怎麼補

把下面存成 `top_up_rules.py`：

```python
import datetime

from finlab.online import OrderStatus

OPEN = (OrderStatus.NEW, OrderStatus.PARTIALLY_FILLED)


def refresh_plan(plan, executor, today, max_up=0.03, days=2):
    """目標張數變了，就用現價重記價格上限與期限；已不在目標裡的股票刪掉"""
    goal = {}
    for p in executor.target_position.position:
        goal[p["stock_id"]] = goal.get(p["stock_id"], 0) + float(p["quantity"])
    for sid in [s for s in plan if s not in goal]:
        del plan[sid]
    changed = [s for s, q in goal.items() if plan.get(s, {}).get("target") != q]
    prices = executor.account.get_price(changed) if changed else {}
    until = datetime.date.fromisoformat(today) + datetime.timedelta(days=days)
    for sid in changed:
        plan[sid] = {
            "target": goal[sid],
            "max_price": round(float(prices[sid]) * (1 + max_up), 2),
            "until": until.isoformat(),
        }
    return plan


def top_up(executor, plan, today, **kwargs):
    """有還沒成交的委託就先撤、這一輪不下單；沒有才依目標補缺口"""
    account = executor.account
    if any(o.status in OPEN for o in account.get_orders().values()):
        if not kwargs.get("view_only"):  # 預覽時不撤單
            executor.cancel_orders()
        print("還有沒成交的委託，這一輪不下單")
        return []
    orders = executor.generate_orders()
    buys = [o["stock_id"] for o in orders if o["quantity"] > 0]
    prices = account.get_price(buys) if buys else {}
    keep = []
    for o in orders:
        sid = o["stock_id"]
        if o["quantity"] > 0:  # 賣出不設限，策略要出場就照出
            rule = plan[sid]
            if today > rule["until"]:
                print(f"{sid} 過了補單期限 {rule['until']}，不再補")
                continue
            if prices[sid] > rule["max_price"]:
                print(f"{sid} 現價 {prices[sid]} 高於上限 {rule['max_price']}，這次不補")
                continue
        keep.append(o)
    return executor.execute_orders(keep, cancel_orders=False, **kwargs)
```

`top_up` 每一輪先看帳戶裡有沒有還沒成交的委託：

- **有**：撤掉，這一輪不下單。等到某一輪帳戶裡沒有掛著的委託了才重算，撤單和成交都有時間回報。撤單一直沒生效時，它每一輪只會再撤一次，不會疊單。
- **沒有**：用 `generate_orders()` 重算缺口，只補還缺的股數。

買進要先過兩道你自己定的界線，記在 `plan`：

- **價格上限**：第一次看到這個目標時的現價 ×（1 + `max_up`），範例是 3%。現價超過就這一輪不買，等價格回來再補。比的是現價；用正的 `extra_bid_pct` 追價時，委託價會比現價高。
- **期限**：第一次看到目標後的 `days` 個日曆天，範例是 2 天。過了就不再補，沒買到的部分留在現金，直到換股或停損讓目標改變。

目標的張數一變（換股、加減策略），`refresh_plan` 就用當時的現價重記上限與期限。停損或新訊號把股票移出目標時，計畫跟著刪掉，帳戶裡舊的補單會被撤掉，已經買到的部分照目標賣出。賣出不設上限與期限，策略要出場就照出。

`max_up`、`days` 是範例值，請依你的策略決定；`finlab-online` 沒有內建這兩個參數。`top_up` 其他的參數會傳給 `execute_orders`，例如 `top_up(executor, plan, today, extra_bid_pct=-0.01)`；傳 `view_only=True` 只預覽，不撤單也不下單。

## 接上 PortfolioSyncManager

每天的 `pm.update()` 與 `pm.to_local()` 照原本的流程跑。補單的程式只讀 PM 保存的目標，取代原本的 `pm.sync(account)`，可以一天跑好幾輪：

```python
import datetime
import json
import os

import pandas as pd
from finlab.online.sinopac_account import SinopacAccount
from finlab.portfolio import PortfolioSyncManager
from top_up_rules import refresh_plan, top_up

PLAN = "top_up_plan.json"
today = datetime.date.today().isoformat()  # 電腦的時鐘請設成台北時間

pm = PortfolioSyncManager.from_local()
account = SinopacAccount()  # 其他券商的連線方式見「下單：多策略」
# 和 pm.sync(account) 用同一份目標
executor = pm.create_order_executor(account, consider_margin_as_asset=True)

plan = {}
if os.path.exists(PLAN):
    with open(PLAN) as f:
        plan = json.load(f)
refresh_plan(plan, executor, today)
top_up(executor, plan, today)
with open(PLAN, "w") as f:
    json.dump(plan, f, indent=2)

# 留下這一輪每筆委託的狀態，覆盤用
rows = [{k: getattr(v, "name", v) for k, v in vars(o).items() if k != "org_order"}
        for o in account.get_orders().values()]
pd.DataFrame(rows).to_csv(f"orders_{datetime.datetime.now():%Y%m%d_%H%M}.csv", index=False)
```

要補一次至少要跑兩輪：一輪撤單、一輪重下，兩輪之間的間隔就是委託掛著的時間。

## 先用模擬帳戶驗證

不連券商、不送真單：`PaperAccount` 照 `Account` 介面實作一個模擬帳戶，成交和撤單失敗都由你觸發。把它和 `top_up_rules.py` 放在同一個資料夾，執行 `paper_check.py`，把未成交、部分成交、在途委託、過期限、漲過上限、目標撤銷各跑一次：

```python
import datetime
import logging

from finlab.online import (
    Account,
    Action,
    Order,
    OrderCondition,
    OrderExecutor,
    OrderStatus,
    Position,
    Stock,
)
from top_up_rules import OPEN, refresh_plan, top_up

logging.getLogger("finlab_online").setLevel(logging.ERROR)  # 模擬帳戶沒有漲跌停價，不印這個提醒


class PaperAccount(Account):
    """不連券商的模擬帳戶：成交與撤單失敗都由你觸發。對 executor 的數量單位是張"""

    def __init__(self, prices):
        self.prices = dict(prices)
        self.shares = {}  # 庫存股數
        self.orders = {}
        self.cancel_works = True  # 設成 False：模擬撤單一直沒生效

    def create_order(self, action, stock_id, quantity, price=None, odd_lot=False,
                     market_order=False, best_price_limit=False,
                     order_cond=OrderCondition.CASH):
        oid = str(len(self.orders) + 1)
        self.orders[oid] = Order(oid, stock_id, action, price, round(quantity * 1000), 0,
                                 OrderStatus.NEW, order_cond, datetime.datetime.now())
        return oid

    def fill(self, oid, shares):
        """模擬券商回報成交 shares 股"""
        o = self.orders[oid]
        o.filled_quantity += shares
        sign = 1 if o.action == Action.BUY else -1
        self.shares[o.stock_id] = self.shares.get(o.stock_id, 0) + sign * shares
        done = o.filled_quantity == o.quantity
        o.status = OrderStatus.FILLED if done else OrderStatus.PARTIALLY_FILLED

    def cancel_order(self, order_id):
        if self.cancel_works and self.orders[order_id].status in OPEN:
            self.orders[order_id].status = OrderStatus.CANCEL

    def update_order(self, order_id, price=None, quantity=None):
        raise NotImplementedError

    def get_orders(self):
        return {
            oid: Order(o.order_id, o.stock_id, o.action, o.price, o.quantity / 1000,
                       o.filled_quantity / 1000, o.status, o.order_condition, o.time)
            for oid, o in self.orders.items()
        }

    def get_stocks(self, stock_ids):
        return {s: Stock(s, *[self.prices[s]] * 5, 0, self.prices[s], 0) for s in stock_ids}

    def get_position(self):
        return Position({s: n / 1000 for s, n in self.shares.items() if n})

    def get_total_balance(self):
        return 0

    def get_cash(self):
        return 0

    def get_settlement(self):
        return 0

    def sep_odd_lot_order(self):
        return False  # 整股零股不拆成兩筆，方便看結果


def show(acc):
    pending = {}
    for o in acc.orders.values():
        if o.status in OPEN:
            pending[o.stock_id] = pending.get(o.stock_id, 0) + o.quantity - o.filled_quantity
    print(f"  庫存 {acc.shares}，在途 {pending}")


def start(title, held=0):
    """目標 2330 共 300 股，現價 1000 元；12/1 第一輪下單"""
    print(f"\n== {title}")
    acc = PaperAccount({"2330": 1000.0})
    if held:
        acc.shares["2330"] = held
    executor = OrderExecutor(Position({"2330": 0.3}), acc)
    plan = refresh_plan({}, executor, "2026-12-01")
    top_up(executor, plan, "2026-12-01")
    show(acc)
    return acc, executor, plan


def next_rounds(acc, executor, plan, today):
    """下一輪撤掉舊單，再下一輪重算補單"""
    for _ in range(2):
        refresh_plan(plan, executor, today)
        top_up(executor, plan, today)
    show(acc)


for held in (100, 200, 300):
    start(f"已有 {held} 股", held)

acc, executor, plan = start("沒成交：撤掉後重下 300 股，不疊單")
next_rounds(acc, executor, plan, "2026-12-01")

acc, executor, plan = start("成交 100 股：只補 200 股")
acc.fill("1", 100)
next_rounds(acc, executor, plan, "2026-12-01")

acc, executor, plan = start("撤單沒生效：不下新單")
acc.cancel_works = False
next_rounds(acc, executor, plan, "2026-12-01")

acc, executor, plan = start("過了期限：不再補")
next_rounds(acc, executor, plan, "2026-12-04")

acc, executor, plan = start("漲過上限：這次不補")
acc.prices["2330"] = 1040.0
next_rounds(acc, executor, plan, "2026-12-01")

acc, executor, plan = start("成交 100 股後停損：撤掉補單、賣出已買的")
acc.fill("1", 100)
executor = OrderExecutor(Position({}), acc)
next_rounds(acc, executor, plan, "2026-12-01")
print(f"  補單計畫 {plan}")
```

輸出（finlab 2.3.17、finlab-online 1.2.0）：

```text
== 已有 100 股
BUY         2330       X 0.2        @ 1000.0       CASH
  庫存 {'2330': 100}，在途 {'2330': 200}

== 已有 200 股
BUY         2330       X 0.1        @ 1000.0       CASH
  庫存 {'2330': 200}，在途 {'2330': 100}

== 已有 300 股
  庫存 {'2330': 300}，在途 {}

== 沒成交：撤掉後重下 300 股，不疊單
BUY         2330       X 0.3        @ 1000.0       CASH
  庫存 {}，在途 {'2330': 300}
還有沒成交的委託，這一輪不下單
BUY         2330       X 0.3        @ 1000.0       CASH
  庫存 {}，在途 {'2330': 300}

== 成交 100 股：只補 200 股
BUY         2330       X 0.3        @ 1000.0       CASH
  庫存 {}，在途 {'2330': 300}
還有沒成交的委託，這一輪不下單
BUY         2330       X 0.2        @ 1000.0       CASH
  庫存 {'2330': 100}，在途 {'2330': 200}

== 撤單沒生效：不下新單
BUY         2330       X 0.3        @ 1000.0       CASH
  庫存 {}，在途 {'2330': 300}
還有沒成交的委託，這一輪不下單
還有沒成交的委託，這一輪不下單
  庫存 {}，在途 {'2330': 300}

== 過了期限：不再補
BUY         2330       X 0.3        @ 1000.0       CASH
  庫存 {}，在途 {'2330': 300}
還有沒成交的委託，這一輪不下單
2330 過了補單期限 2026-12-03，不再補
  庫存 {}，在途 {}

== 漲過上限：這次不補
BUY         2330       X 0.3        @ 1000.0       CASH
  庫存 {}，在途 {'2330': 300}
還有沒成交的委託，這一輪不下單
2330 現價 1040.0 高於上限 1030.0，這次不補
  庫存 {}，在途 {}

== 成交 100 股後停損：撤掉補單、賣出已買的
BUY         2330       X 0.3        @ 1000.0       CASH
  庫存 {}，在途 {'2330': 300}
還有沒成交的委託，這一輪不下單
SELL        2330       X 0.1        @ 1000.0       CASH
  庫存 {'2330': 100}，在途 {'2330': 100}
  補單計畫 {}
```

每個情境的第一行都是 12 月 1 日第一輪下的 300 股。改了自己的規則（上限、期限、只補整張）就再跑一次，確認每種情況都是你要的結果，再接上真的帳戶。接上後，先用券商的模擬帳戶或 `view_only=True` 跑幾天。

## 保存成交，覆盤補單的效果

上面的腳本每一輪存一份 `orders_*.csv`：每筆委託的價格、張數、已成交張數與狀態。要看實際持股和目標差多少、補單後的真實報酬，收盤後用 `TradeReview.from_account()` 從券商抓成交，再和目標比（`account`、`pm` 沿用上一段的腳本）：

```python
import datetime

import pandas as pd
from finlab.portfolio import TradeReview

today = datetime.date.today().isoformat()
review = TradeReview.from_account(account, start="2026-12-01")
# 台股的張數乘 1000 換成股數
target = pd.DataFrame(
    {p["stock_id"]: [float(p["quantity"]) * 1000] for p in pm.get_position().position},
    index=[today],
)
review.compare(target)  # diff 是實際減目標，負數就是還沒補上的股數
```

`compare` 與其他覆盤結果的用法見[實盤覆盤：從券商帳戶抓成交](trade_review.md)。

## 回測能模擬和不能模擬的

| 你想做的 | 可以用 | 界線 |
|---|---|---|
| 實盤只補缺口 | 這一頁的 `top_up`（`generate_orders()` 算目標減庫存） | 撤單確認、價格上限、期限是你程式裡的規則，不是 `finlab-online` 的參數 |
| 回測裡有單沒成交 | `sim(..., limit_up_down=True)`：整天鎖漲停買不到、鎖跌停延後賣出 | 不模擬一般限價單沒成交、部分成交或零股排隊，也不會隔天自動補買。日線的最高、最低價碰到你的限價，不代表零股委託會成交 |
| 看成交價變差的影響 | 調高 `fee_ratio`（例如 `0.001425 + 0.003`，買賣各多算 0.3%），或改 `trade_at_price='open'` 重跑 | 只讓成本變高或換成交價，每筆仍全數成交，算不出沒成交、留現金的結果 |
| 驗證補單規則 | 上面的模擬帳戶；上線後用 `TradeReview` 比實際和目標 | 回測不能重建歷史的零股排隊成交，也不保證補單後的績效貼合原本的回測 |

`limit_up_down` 怎麼判斷鎖板，見 FinLab 文件的[歷史回測](https://studio.finlab.finance/docs/details/backtest)。

## 下一步

- [下單：多策略](order_api2.md) `PortfolioSyncManager` 的更新、保存與同步。
- [實盤覆盤：從券商帳戶抓成交](trade_review.md) 用真實成交重建持股與淨值，和目標比對。
- [finlab.online API](online.md) `OrderExecutor`、`Account`、`Order` 的完整參數。
