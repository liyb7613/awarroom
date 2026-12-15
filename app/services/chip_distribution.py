"""筹码分布（成本分布）的 Python 版，给收盘后的筹码选股用。

和图上用的 app/static/js/quote/chip-distribution.js 是同一套算法、同样的步骤顺序，
tests/test_chip_distribution.py 用同一组数据核对两边结果一致——改一边就要改另一边。

逐日推演：
  1. 之前所有价位上的筹码按当天换手率减少：chips *= (1 - 换手率)；
  2. 当天成交按三角形分布摊到 [最低价, 最高价]，峰在当天均价，总量 = 换手率。
换手率 = 成交量 ÷ 流通股本（股本由 市净率 × 净资产 ÷ 收盘价 估算）。
VPS 上没有 numpy，纯 Python 实现；选股时用较少的格子（100）和较短回看（250 天）。
"""
from __future__ import annotations

import math

DEFAULT_BINS = 160
DEFAULT_LOOKBACK = 400


def day_average_price(row: dict) -> float:
    """当天均价 = 成交额 ÷ 成交量；落在当天（复权后）区间外就退回 (高+低+收)/3。"""
    high, low = float(row["high"]), float(row["low"])
    volume = float(row.get("volume") or 0)
    amount = float(row.get("amount") or 0)
    if volume > 0 and amount > 0:
        raw = amount / volume
        if low <= raw <= high:
            return raw
    return (high + low + float(row["close"])) / 3


def _price_at_fraction(prices, weights, total, step, fraction):
    target = total * fraction
    cumulative = 0.0
    for index, weight in enumerate(weights):
        following = cumulative + weight
        if following >= target and weight > 0:
            within = (target - cumulative) / weight
            return prices[index] - step / 2 + within * step
        cumulative = following
    return prices[-1]


def compute_chip_distribution(rows: list[dict], end_index: int, shares: float, *,
                              bins: int = DEFAULT_BINS, lookback: int = DEFAULT_LOOKBACK) -> dict | None:
    """rows 按日期升序；算到 end_index（含）那天。返回 {prices, weights, step, close, date, stats} 或 None。"""
    if not rows or not shares or shares <= 0:
        return None
    end = min(max(end_index, 0), len(rows) - 1)
    start = max(0, end - lookback + 1)
    window = rows[start:end + 1]
    lows = [float(row["low"]) for row in window if row.get("low") is not None]
    highs = [float(row["high"]) for row in window if row.get("high") is not None]
    if not lows or not highs:
        return None
    min_price, max_price = min(lows), max(highs)
    if max_price <= min_price:
        max_price = min_price + 0.01
    step = (max_price - min_price) / bins
    prices = [min_price + step * (index + 0.5) for index in range(bins)]
    weights = [0.0] * bins

    def bin_of(price: float) -> int:
        # 和 JS 的 Math.floor(a / b) 一致；Python 的 a // b 按精确商取整，在格子边界上会差一格
        return min(bins - 1, max(0, math.floor((price - min_price) / step)))

    for offset, row in enumerate(window):
        low, high = float(row["low"]), float(row["high"])
        volume = float(row.get("volume") or 0)
        if volume <= 0:
            continue
        turnover = 1.0 if offset == 0 else min(1.0, volume / shares)
        keep = 1 - turnover
        weights = [weight * keep for weight in weights]
        first, last = bin_of(low), bin_of(high)
        if first == last:
            weights[first] += turnover
            continue
        average = day_average_price(row)
        shape = []
        for index in range(first, last + 1):
            price = min(max(prices[index], low), high)
            if price <= average:
                value = (price - low) / (average - low) if average > low else 1.0
            else:
                value = (high - price) / (high - average) if high > average else 1.0
            shape.append(max(value, 0.02))
        shape_total = sum(shape)
        for index, value in enumerate(shape):
            weights[first + index] += turnover * value / shape_total

    close = float(rows[end]["close"])
    total = sum(weights)
    if total <= 0:
        return None
    profitable = sum(weight for price, weight in zip(prices, weights) if price <= close)
    weighted_cost = sum(price * weight for price, weight in zip(prices, weights))

    def cost_range(fraction: float) -> dict:
        low_price = _price_at_fraction(prices, weights, total, step, (1 - fraction) / 2)
        high_price = _price_at_fraction(prices, weights, total, step, 1 - (1 - fraction) / 2)
        return {"low": low_price, "high": high_price, "concentration": (high_price - low_price) / (high_price + low_price)}

    return {
        "prices": prices,
        "weights": [weight / total for weight in weights],
        "step": step,
        "close": close,
        "date": str(rows[end]["trade_date"]),
        "stats": {
            "profit_ratio": profitable / total,
            "average_cost": weighted_cost / total,
            "range90": cost_range(0.9),
            "range70": cost_range(0.7),
        },
    }
