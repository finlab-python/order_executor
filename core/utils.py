from __future__ import annotations

import math
from collections.abc import Mapping
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

import numpy as np
import pandas as pd


def greedy_allocation(
    weights: Mapping[str, float] | pd.Series,
    latest_prices: Mapping[str, float] | pd.Series,
    total_portfolio_value: float = 10000,
) -> tuple[dict[str, int], float]:
    """
    original source code: PyPortfolioOpt
    https://pypi.org/project/pyportfolioopt/
    """

    weights = pd.Series(weights)

    weights.index = weights.index.to_series().astype(str).str.split(" ").str[0]
    latest_prices = pd.Series(latest_prices)
    latest_prices.index = (
        latest_prices.index.to_series().astype(str).str.split(" ").str[0]
    )

    weights = weights.loc[weights.index.isin(latest_prices.index)]
    weights = weights.loc[
        latest_prices.loc[weights.index].replace([np.inf, -np.inf, 0], np.nan).notna()
    ]
    weights = list(weights.items())

    if len(weights) == 0:
        return {}, total_portfolio_value

    """
    Convert continuous weights into a discrete portfolio allocation
    using a greedy iterative approach.

    :param reinvest: whether or not to reinvest cash gained from shorting
    :type reinvest: bool, defaults to False
    :return: the number of shares of each ticker that should be purchased,
             along with the amount of funds leftover.
    :rtype: (dict, float)
    """
    # Sort in descending order of weight
    weights.sort(key=lambda x: x[1], reverse=True)

    # If portfolio contains shorts
    if weights[-1][1] < 0:
        longs = {t: w for t, w in weights if w > 0}
        shorts = {t: -w for t, w in weights if w < 0}

        # Make them sum to one
        long_total_weight = sum(longs.values())
        short_total_weight = sum(shorts.values())
        longs = {t: w / long_total_weight for t, w in longs.items()}
        shorts = {t: w / short_total_weight for t, w in shorts.items()}

        # Construct long-only discrete allocations for each
        short_val = total_portfolio_value * short_total_weight
        long_val = total_portfolio_value * long_total_weight

        long_alloc, long_leftover = greedy_allocation(longs, latest_prices, long_val)

        short_alloc, short_leftover = greedy_allocation(
            shorts, latest_prices, short_val
        )
        short_alloc = {t: -w for t, w in short_alloc.items()}

        # Combine and return
        allocation = long_alloc.copy()
        allocation.update(short_alloc)
        allocation = {t: w for t, w in allocation.items() if w != 0}

        return allocation, long_leftover + short_leftover

    # Otherwise, portfolio is long only and we proceed with greedy algo
    available_funds = total_portfolio_value
    shares_bought = []
    buy_prices = []

    # First round
    for ticker, weight in weights:
        price = latest_prices[ticker]
        # Attempt to buy the lower integer number of shares, which could be zero.
        n_shares = int(weight * total_portfolio_value / price)
        cost = n_shares * price
        # As weights are all > 0 (long only) we always round down n_shares
        # so the cost is always <= simple weighted share of portfolio value,
        # so we can not run out of funds just here unless the weights sum to > 1.
        if cost > available_funds:
            total_weight = sum(w for _, w in weights)
            raise ValueError(
                f"Insufficient funds: weights sum to {total_weight:.6g}, which exceeds 1. "
                "Scale the weights so that their total is at most 1."
            )
        available_funds -= cost
        shares_bought.append(n_shares)
        buy_prices.append(price)

    # Second round
    while available_funds > 0:
        # Calculate the equivalent continuous weights of the shares that
        # have already been bought
        current_weights = np.array(buy_prices) * np.array(shares_bought)
        wsum = current_weights.sum()
        if wsum != 0:
            current_weights = current_weights / wsum
        ideal_weights = np.array([i[1] for i in weights])
        deficit = ideal_weights - current_weights

        # Attempt to buy the asset whose current weights deviate the most
        idx = np.argmax(deficit)
        ticker, weight = weights[idx]
        price = latest_prices[ticker]

        # If we can't afford this asset, search for the next highest deficit that we
        # can purchase.
        counter = 0
        while price > available_funds:
            deficit[idx] = 0  # we can no longer purchase the asset at idx
            idx = np.argmax(deficit)  # find the next most deviant asset

            # If either of these conditions is met, we break out of both while loops
            # hence the repeated statement below
            if deficit[idx] < 0 or counter == 10:
                break

            ticker, weight = weights[idx]
            price = latest_prices[ticker]
            counter += 1

        if deficit[idx] <= 0 or counter == 10:  # pragma: no cover
            # Dirty solution to break out of both loops
            break

        # Buy one share at a time
        shares_bought[idx] += 1
        available_funds -= price

    allocation = dict(zip([i[0] for i in weights], shares_bought))

    return allocation, available_funds


def _round_to_tick(price: float, direction: str = "floor") -> float:
    """Round price to Taiwan tick boundary.

    Tick-size tiers: 0.01 (<=10), 0.05 (<=50), 0.1 (<=100),
    0.5 (<=500), 1 (<=1000), 5 (>1000).

    Args:
        price: The price to round.
        direction: "floor" to round down, "ceil" to round up.
    """
    fn = math.floor if direction == "floor" else math.ceil
    if price <= 10:
        return fn(round(price, 3) * 100) / 100
    elif price <= 50:
        return fn(price * 20) / 20
    elif price <= 100:
        return fn(price * 10) / 10
    elif price <= 500:
        return fn(price * 2) / 2
    elif price <= 1000:
        return fn(price)
    else:
        return fn(price / 5) * 5


def _round_to_etf_tick(price: float, direction: str = "floor") -> float:
    """Round price to Taiwan ETF tick boundary.

    Tick sizes: 0.01 (<50), 0.05 (>=50).

    Args:
        price: The price to round.
        direction: "floor" to round down, "ceil" to round up.
    """
    fn = math.floor if direction == "floor" else math.ceil
    scale = 100 if price < 50 else 20
    return fn(round(price * scale, 6)) / scale


def _tw_limit_prices(
    reference: float, pct: float, etf: bool = False
) -> tuple[float, float]:
    """依參考價與漲跌幅算台股漲停、跌停價：漲停往下、跌停往上取到跳動單位"""

    def tick(price: Decimal) -> Decimal:
        tiers = [(50, "0.01")] if etf else [
            (10, "0.01"), (50, "0.05"), (100, "0.1"), (500, "0.5"), (1000, "1"),
        ]  # fmt: skip
        return Decimal(
            next((t for bound, t in tiers if price < bound), "0.05" if etf else "5")
        )

    ref, p = Decimal(str(reference)), Decimal(str(pct))
    up, dn = ref * (1 + p), ref * (1 - p)
    return (
        float((up / tick(up)).to_integral_value(ROUND_FLOOR) * tick(up)),
        float((dn / tick(dn)).to_integral_value(ROUND_CEILING) * tick(dn)),
    )


def _round_to_us_tick(price: float, direction: str = "floor") -> float:
    """Round price to US tick boundary.

    Tick sizes: 0.01 (>=1), 0.0001 (<1).

    Args:
        price: The price to round.
        direction: "floor" to round down, "ceil" to round up.
    """
    fn = math.floor if direction == "floor" else math.ceil
    scale = 100 if price >= 1 else 10000
    return fn(round(price * scale, 6)) / scale


def round_tw_price(price: float) -> float:
    """Round tw price to the nearest tick size. Asserts the price is already
    on a tick boundary (floor == ceil)."""
    result = _round_to_tick(price, "floor")
    result2 = _round_to_tick(price, "ceil")
    assert result == result2
    return result


def estimate_stock_price(cost_per_quantity: float) -> float:

    stock_price_org = cost_per_quantity / (1 + 1.425 / 1000) / 1000
    stock_price_2 = (cost_per_quantity + 1) / (1 + 1.425 / 1000) / 1000

    c1 = round_tw_price(stock_price_org)
    c2 = round_tw_price(stock_price_2)

    if abs(stock_price_org - c1) > abs(stock_price_org - c2):
        return c2
    return c1
