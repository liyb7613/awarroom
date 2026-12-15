"""VCP (波动收缩形态 / Volatility Contraction Pattern) detection.

Pure functions over one stock's ascending daily bars — no I/O, no database.
See market_data.py's compute_vcp_candidates for the batch orchestration that
calls analyze_vcp() once per stock across the whole market during
daily-close (this is deliberately NOT run per-request: the per-stock check
below is several sequential passes, not a single SQL aggregate, and the
pattern itself is only meaningful end-of-day, not an intraday timing tool).

All thresholds below are initial defaults based on standard VCP/trend-
template practice (Minervini), adapted to this app's own existing 50/120/250
trading-day convention (see trend_breadth.html) instead of the US-market
50/150/200 convention. They are expected to need tuning once run against
real data — see the test suite for the synthetic cases these are checked
against.
"""

from __future__ import annotations

MIN_TREND_HISTORY = 130
TREND_MA_FAST = 50
TREND_MA_SLOW = 120
TREND_HIGH_WATER_LOOKBACK = 250
TREND_MAX_PULLBACK_FROM_HIGH = 0.25

ZIGZAG_LOOKBACK_DAYS = 220
ZIGZAG_THRESHOLD = 0.05

MIN_CONTRACTIONS = 2
# 每次回撤都必须比上一次浅（严格变浅）。
# 底部的"天花板"：后面每次反弹的高点，不能比第一次回撤开始的高点高出这么多——
# 否则就是高点一路抬高的台阶式上涨（普通上升趋势里的几次回调），不是在底部里收缩。
CEILING_TOLERANCE = 0.05
MIN_FIRST_DEPTH = 0.10  # 第一次回撤至少这么深，才算一个像样的底部
MAX_LAST_DEPTH = 0.10  # 最后一次回撤不超过这么深，才算收紧了
VOLUME_TOLERANCE = 1.0  # 每段回撤的平均成交量不能比上一段大

TIGHTNESS_WINDOW_DAYS = 12
TIGHTNESS_MAX_RANGE_PCT = 0.10
VOLUME_DRYUP_WINDOW_DAYS = 50
VOLUME_DRYUP_MAX_RATIO = 0.85

# 美股按原版 VCP（Minervini 趋势模板）判断趋势，A 股仍用上面按 A 股习惯改过的 50/120 日线。
US_MA_FAST, US_MA_MID, US_MA_SLOW = 50, 150, 200
US_MA_SLOW_RISING_DAYS = 21  # 200 日线要比一个月前高
US_YEAR_DAYS = 252
US_MIN_ABOVE_YEAR_LOW = 0.30  # 股价至少比一年内最低价高 30%
US_MIN_HISTORY = US_YEAR_DAYS + 1  # 上市不满一年的不选
US_MAX_FIRST_DEPTH = 0.35  # 第一次回撤太深说明伤了元气，不算像样的底部


def _sma_last(values: list[float], period: int) -> float | None:
    if len(values) < period:
        return None
    return sum(values[-period:]) / period


def _passes_trend_template(rows: list[dict]) -> bool:
    """Stage-2-uptrend gate: price above a rising short MA above a longer
    MA, and not too far below its own recent high — without this, "a series
    of shrinking pullbacks" could just as easily describe a stock quietly
    dying, not one building energy for a breakout."""
    if len(rows) < MIN_TREND_HISTORY:
        return False
    closes = [float(row["close"]) for row in rows]
    ma_fast = _sma_last(closes, TREND_MA_FAST)
    ma_slow = _sma_last(closes, TREND_MA_SLOW)
    if ma_fast is None or ma_slow is None:
        return False
    price = closes[-1]
    lookback = rows[-TREND_HIGH_WATER_LOOKBACK:] if len(rows) >= TREND_HIGH_WATER_LOOKBACK else rows
    high_water = max(float(row["high"]) for row in lookback)
    if high_water <= 0:
        return False
    return price > ma_fast > ma_slow and price >= high_water * (1 - TREND_MAX_PULLBACK_FROM_HIGH)


def _passes_us_trend_template(rows: list[dict]) -> bool:
    """原版趋势模板：股价 > 50 日线 > 150 日线 > 200 日线，200 日线比一个月前高，
    股价比一年内最低价高 30% 以上，离一年内最高价不超过 25%。"""
    if len(rows) < max(US_MIN_HISTORY, US_MA_SLOW + US_MA_SLOW_RISING_DAYS):
        return False
    closes = [float(row["close"]) for row in rows]
    ma_fast = _sma_last(closes, US_MA_FAST)
    ma_mid = _sma_last(closes, US_MA_MID)
    ma_slow = _sma_last(closes, US_MA_SLOW)
    ma_slow_before = _sma_last(closes[:-US_MA_SLOW_RISING_DAYS], US_MA_SLOW)
    year = rows[-US_YEAR_DAYS:]
    year_high = max(float(row["high"]) for row in year)
    year_low = min(float(row["low"]) for row in year)
    price = closes[-1]
    if year_high <= 0 or year_low <= 0:
        return False
    return (price > ma_fast > ma_mid > ma_slow and ma_slow > ma_slow_before
            and price >= year_low * (1 + US_MIN_ABOVE_YEAR_LOW)
            and price >= year_high * (1 - TREND_MAX_PULLBACK_FROM_HIGH))


def _zigzag(rows: list[dict], threshold: float) -> list[dict]:
    """Chronological alternating swing points from closing prices. A new
    pivot only confirms once price has reversed by at least `threshold`
    (fractional) from the running extreme — a percentage zigzag, not raw
    per-bar local extrema, so ordinary day-to-day noise doesn't get counted
    as its own "contraction" the way a fractal/local-max detector would."""
    if not rows:
        return []
    pivots: list[dict] = []
    trend: str | None = None
    # While direction is still undetermined, both a running high AND a
    # running low have to be tracked at once — using only one "extreme" that
    # chases whichever way price is currently moving means it never falls
    # (or rises) far enough behind price to ever trip the threshold, so
    # direction would never confirm at all on a smooth trending move.
    high_index = low_index = 0
    high_price = low_price = float(rows[0]["close"])
    for index in range(1, len(rows)):
        price = float(rows[index]["close"])
        if trend is None:
            if price > high_price:
                high_index, high_price = index, price
            if price < low_price:
                low_index, low_price = index, price
            if price <= high_price * (1 - threshold):
                pivots.append({
                    "index": high_index, "price": high_price,
                    "kind": "high", "date": rows[high_index]["trade_date"],
                })
                trend = "down"
                low_index, low_price = index, price
            elif price >= low_price * (1 + threshold):
                pivots.append({
                    "index": low_index, "price": low_price,
                    "kind": "low", "date": rows[low_index]["trade_date"],
                })
                trend = "up"
                high_index, high_price = index, price
            continue
        if trend == "up":
            if price >= high_price:
                high_index, high_price = index, price
            elif price <= high_price * (1 - threshold):
                pivots.append({
                    "index": high_index, "price": high_price,
                    "kind": "high", "date": rows[high_index]["trade_date"],
                })
                trend = "down"
                low_index, low_price = index, price
        else:
            if price <= low_price:
                low_index, low_price = index, price
            elif price >= low_price * (1 + threshold):
                pivots.append({
                    "index": low_index, "price": low_price,
                    "kind": "low", "date": rows[low_index]["trade_date"],
                })
                trend = "up"
                high_index, high_price = index, price
    if trend == "up":
        pivots.append({"index": high_index, "price": high_price, "kind": "high", "date": rows[high_index]["trade_date"]})
    elif trend == "down":
        pivots.append({"index": low_index, "price": low_price, "kind": "low", "date": rows[low_index]["trade_date"]})
    return pivots


def _pullback_legs(rows: list[dict], pivots: list[dict]) -> list[dict]:
    """Each (swing high -> swing low) pair from the alternating pivot
    sequence is one pullback leg, with its depth and the average volume
    traded while it played out."""
    legs = []
    for i in range(len(pivots) - 1):
        a, b = pivots[i], pivots[i + 1]
        if a["kind"] != "high" or b["kind"] != "low" or a["price"] <= 0:
            continue
        depth = (a["price"] - b["price"]) / a["price"]
        span = rows[a["index"]:b["index"] + 1]
        avg_volume = sum(float(row.get("volume") or 0) for row in span) / max(len(span), 1)
        legs.append({"start": a, "end": b, "depth": depth, "avg_volume": avg_volume})
    return legs


def _contracting_tail(legs: list[dict]) -> list[dict]:
    """Walk backward from the most recent leg, keeping only the run of legs
    that forms one base: each earlier leg must be strictly deeper than the
    one after it, and no later leg's swing high may sit more than
    CEILING_TOLERANCE above that earlier leg's own high (the base's
    "ceiling" — highs stepping steadily higher is just pullbacks inside an
    ordinary uptrend, not a contraction). The tail run IS the VCP; anything
    before it is discarded."""
    if not legs:
        return []
    tail = [legs[-1]]
    for leg in reversed(legs[:-1]):
        later_high = max(item["start"]["price"] for item in tail)
        if leg["depth"] > tail[0]["depth"] and later_high <= leg["start"]["price"] * (1 + CEILING_TOLERANCE):
            tail.insert(0, leg)
        else:
            break
    return tail


def _depths_fit(legs: list[dict]) -> bool:
    """First pullback deep enough to be a real base, last one tight enough."""
    return legs[0]["depth"] >= MIN_FIRST_DEPTH and legs[-1]["depth"] <= MAX_LAST_DEPTH


def _volume_contracts(legs: list[dict]) -> bool:
    return all(
        legs[i + 1]["avg_volume"] <= legs[i]["avg_volume"] * VOLUME_TOLERANCE
        for i in range(len(legs) - 1)
    )


def _final_tightness(rows: list[dict]) -> dict | None:
    """The last stage of a real VCP: price coiled into a narrow range on
    volume that's dried up well below its recent average — the setup right
    before a breakout attempt, not just "some pullbacks happened once"."""
    if len(rows) < TIGHTNESS_WINDOW_DAYS:
        return None
    tail = rows[-TIGHTNESS_WINDOW_DAYS:]
    current_price = float(rows[-1]["close"])
    if current_price <= 0:
        return None
    tail_high = max(float(row["high"]) for row in tail)
    tail_low = min(float(row["low"]) for row in tail)
    tightness_pct = (tail_high - tail_low) / current_price
    if tightness_pct > TIGHTNESS_MAX_RANGE_PCT:
        return None
    baseline_window = rows[-VOLUME_DRYUP_WINDOW_DAYS:] if len(rows) >= VOLUME_DRYUP_WINDOW_DAYS else rows
    baseline_avg_volume = sum(float(row.get("volume") or 0) for row in baseline_window) / max(len(baseline_window), 1)
    recent_avg_volume = sum(float(row.get("volume") or 0) for row in tail) / len(tail)
    if baseline_avg_volume <= 0 or recent_avg_volume > baseline_avg_volume * VOLUME_DRYUP_MAX_RATIO:
        return None
    return {"tightness_pct": tightness_pct, "pivot_price": tail_high, "current_price": current_price}


def analyze_vcp(rows: list[dict], *, market: str = "cn") -> dict | None:
    """rows: one stock's ascending daily bars (trade_date/open/high/low/close/
    volume — forward-adjusted). Returns a match summary, or None if it
    doesn't qualify at any stage (trend template, contraction count, volume
    contraction, or final tightness) — nothing here is a soft/partial score,
    a stock either clears every gate or it isn't reported at all.

    The contraction gates: at least MIN_CONTRACTIONS pullbacks, each strictly
    shallower than the last, all under one ceiling (CEILING_TOLERANCE), the
    first at least MIN_FIRST_DEPTH deep and the last at most MAX_LAST_DEPTH,
    with each leg's volume no higher than the one before.

    market="us" swaps in the original trend template (_passes_us_trend_template)
    and caps the first pullback at US_MAX_FIRST_DEPTH; the A股 path is unchanged."""
    passes_trend = _passes_us_trend_template if market == "us" else _passes_trend_template
    if not passes_trend(rows):
        return None
    window = rows[-ZIGZAG_LOOKBACK_DAYS:] if len(rows) > ZIGZAG_LOOKBACK_DAYS else rows
    pivots = _zigzag(window, ZIGZAG_THRESHOLD)
    legs = _pullback_legs(window, pivots)
    if len(legs) < MIN_CONTRACTIONS:
        return None
    contracting = _contracting_tail(legs)
    if (len(contracting) < MIN_CONTRACTIONS or not _volume_contracts(contracting)
            or not _depths_fit(contracting)):
        return None
    if market == "us" and contracting[0]["depth"] > US_MAX_FIRST_DEPTH:
        return None
    tightness = _final_tightness(window)
    if tightness is None:
        return None
    current_price = tightness["current_price"]
    pivot_price = tightness["pivot_price"]
    # The chart overlay draws this as a connected line — the confirmed swing
    # points making up the contracting legs (including the recovery bounces
    # between them, still present in `pivots`), plus one trailing point at
    # today's close so the line visibly reaches all the way to "now" even
    # though the final tightening range hasn't confirmed a new zigzag pivot.
    start_index = contracting[0]["start"]["index"]
    path = [point for point in pivots if point["index"] >= start_index]
    last_bar = window[-1]
    if not path or path[-1]["index"] != len(window) - 1:
        path.append({"index": len(window) - 1, "price": float(last_bar["close"]), "date": last_bar["trade_date"]})
    return {
        "contraction_count": len(contracting),
        "last_depth_pct": round(contracting[-1]["depth"] * 100, 1),
        "tightness_pct": round(tightness["tightness_pct"] * 100, 1),
        "pivot_price": round(pivot_price, 2),
        "distance_to_pivot_pct": round(((pivot_price - current_price) / current_price) * 100, 1),
        "matched_start": str(contracting[0]["start"]["date"]),
        "matched_end": str(window[-1]["trade_date"]),
        "pattern_path": [{"date": str(point["date"]), "price": round(point["price"], 2)} for point in path],
    }
