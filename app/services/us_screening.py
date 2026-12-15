"""美股策略选股: the A股 local screeners, run on US daily bars.

Nothing here re-implements a strategy. Each A股 scan reads the views
v_daily_qfq / v_symbol; _UsViews hands those same scan functions a market
cache whose queries are pointed at v_us_daily_scan / v_us_symbol_scan
instead — US bars restricted to the 可选股票池 built from the threshold the
user picked in 系统设置. Results land in daily_screener_candidates under a
'us_' prefix (us_vcp, us_volume_shrink_pullback, ...).

二进三 has no US counterpart (no daily price limit), so it is not run.
"""
from __future__ import annotations

import bisect
import itertools
import re

from app.services import vcp_screener
from app.services.screener_strategies import SCREENER_STRATEGIES

SETTING_KEY = "us_screen_universe"
DEFAULT_PRESET = "standard"
PRESETS = {
    "standard": {"label": "标准", "min_price": 5.0, "min_amount": 10_000_000,
                 "description": "股价 ≥ $5 · 20 日平均成交额 ≥ $1000 万"},
    "loose": {"label": "宽松", "min_price": 2.0, "min_amount": 2_000_000,
              "description": "股价 ≥ $2 · 20 日平均成交额 ≥ $200 万"},
    "strict": {"label": "严格", "min_price": 10.0, "min_amount": 50_000_000,
               "description": "股价 ≥ $10 · 20 日平均成交额 ≥ $5000 万"},
}
# Not common stock: funds/ETFs, warrants, rights, units, preferreds, notes.
# (Plain "Trust" is deliberately allowed — plenty of REIT common stocks are
# named "... Realty Trust".)
EXCLUDE_NAME_PATTERN = (
    r"\b(etf|etn|fund|warrants?|rights?|units?|preferred|depositary shares,? each representing|notes due)\b"
)
# Which A股 feature toggle governs each US strategy (same switch for both markets).
STRATEGY_TOGGLES = {
    "vcp": "vcp_enabled",
    "new_high_low": "new_high_low_enabled",
    "volume_surge": "volume_surge_enabled",
    "ma_bullish_turn": "ma_bullish_turn_enabled",
    "macd_golden_cross": "macd_golden_cross_enabled",
    "relative_strength": "relative_strength_enabled",
    "volume_shrink_pullback": "volume_shrink_pullback_enabled",
}
STRATEGY_LABELS = {"vcp": "VCP候选", **{key: value["label"] for key, value in SCREENER_STRATEGIES.items()}}
VCP_TOP = 60
VCP_MIN_RS = 70  # 相对强度排名前 30%


def us_key(strategy: str) -> str:
    return f"us_{strategy}"


def preset_of(plan_store) -> str:
    value = plan_store.get_text_setting(SETTING_KEY, DEFAULT_PRESET)
    return value if value in PRESETS else DEFAULT_PRESET


class _UsViews:
    """A market cache whose read-only SQL sees US data under the A股 view
    names, so the A股 scan functions run on it unchanged."""

    _SWAPS = ((re.compile(r"\bv_daily_qfq\b"), "v_us_daily_scan"), (re.compile(r"\bv_symbol\b"), "v_us_symbol_scan"))

    def __init__(self, market_cache):
        self._market_cache = market_cache

    def run_readonly_sql(self, sql: str) -> list[dict]:
        for pattern, replacement in self._SWAPS:
            sql = pattern.sub(replacement, sql)
        return self._market_cache.run_readonly_sql(sql)


def _scan_vcp(views: _UsViews, trade_date: str) -> list[dict]:
    """原版 VCP（Minervini）over the US universe: the original trend template
    (vcp_screener market="us") plus relative strength — the stock's one-year
    return must rank in the top 30% of the universe that day (RS ≥ 70).
    Strongest first, top 60."""
    from datetime import datetime, timedelta

    start = (datetime.strptime(trade_date, "%Y-%m-%d") - timedelta(days=420)).strftime("%Y-%m-%d")
    rows = views.run_readonly_sql(
        f"""SELECT thscode, CAST(date AS VARCHAR) trade_date, open, high, low, close, volume
            FROM v_daily_qfq WHERE date >= '{start}' AND date <= '{trade_date}' ORDER BY thscode, date"""
    )
    names = {row["thscode"]: row["name"] for row in views.run_readonly_sql("SELECT thscode, name FROM v_symbol")}
    stocks = {}
    for symbol, group in itertools.groupby(rows, key=lambda row: row["thscode"]):
        stock_rows = list(group)
        if len(stock_rows) >= vcp_screener.US_MIN_HISTORY and stock_rows[-1]["trade_date"] == trade_date:
            stocks[symbol] = stock_rows
    ranks = relative_strength_ranks(stocks)
    candidates = []
    for symbol, stock_rows in stocks.items():
        if ranks.get(symbol, 0) < VCP_MIN_RS:
            continue
        match = vcp_screener.analyze_vcp(stock_rows, market="us")
        if not match:
            continue
        candidates.append({"thscode": symbol, "ticker": symbol, "name": names.get(symbol) or symbol,
                           "score": ranks[symbol], "detail": {**match, "rs_rank": ranks[symbol]}})
    candidates.sort(key=lambda item: (-item["score"], item["detail"]["distance_to_pivot_pct"]))
    return candidates[:VCP_TOP]


def relative_strength_ranks(stocks: dict[str, list[dict]]) -> dict[str, int]:
    """相对强度 0～99：一年（252 个交易日）涨幅在这批股票里超过了百分之多少。"""
    days = vcp_screener.US_YEAR_DAYS
    returns = {
        symbol: float(rows[-1]["close"]) / float(rows[-1 - days]["close"]) - 1
        for symbol, rows in stocks.items()
        if len(rows) > days and float(rows[-1 - days]["close"]) > 0
    }
    ordered = sorted(returns.values())
    return {symbol: int(bisect.bisect_left(ordered, value) / len(ordered) * 100) for symbol, value in returns.items()}


def run_us_screens(market_cache, plan_store, trade_date: str) -> dict:
    """Rebuild the universe for `trade_date` with the chosen preset, then run
    every enabled strategy and store its results. Returns counts per strategy."""
    preset_key = preset_of(plan_store)
    preset = PRESETS[preset_key]
    universe = market_cache.rebuild_us_scan_universe(
        trade_date, min_price=preset["min_price"], min_amount=preset["min_amount"],
        exclude_name_pattern=EXCLUDE_NAME_PATTERN,
    )
    features = plan_store.get_feature_settings()
    views = _UsViews(market_cache)
    counts: dict[str, int] = {}
    for strategy, toggle in STRATEGY_TOGGLES.items():
        if not features.get(toggle, True):
            continue
        if strategy == "vcp":
            candidates = _scan_vcp(views, trade_date)
        else:
            candidates = SCREENER_STRATEGIES[strategy]["scan"](views, trade_date)
        stored = market_cache.replace_screener_candidates(us_key(strategy), trade_date, candidates)
        market_cache.record_sync(dataset=f"screener_{us_key(strategy)}", last_covered_date=trade_date,
                                 row_count=stored, status="ok", note=preset_key)
        counts[strategy] = stored
    return {"trade_date": trade_date, "preset": preset_key, "universe": universe, "counts": counts}


def latest_candidates(market_cache, plan_store) -> list[dict]:
    """侧栏的美股策略分组: each enabled strategy's newest scan, newest day only."""
    features = plan_store.get_feature_settings()
    groups = []
    for strategy, toggle in STRATEGY_TOGGLES.items():
        if not features.get(toggle, True):
            continue
        state = market_cache.get_sync_state(f"screener_{us_key(strategy)}") or {}
        trade_date = state.get("last_covered_date")
        rows = market_cache.get_screener_candidates(us_key(strategy), str(trade_date)) if trade_date else []
        groups.append({"key": us_key(strategy), "strategy": strategy, "label": STRATEGY_LABELS[strategy],
                       "trade_date": str(trade_date) if trade_date else None, "rows": rows})
    return groups
