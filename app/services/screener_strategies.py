from __future__ import annotations

import itertools
import re
from datetime import datetime, timedelta
from pathlib import Path

from . import vcp_screener
from .chip_distribution import compute_chip_distribution

SQL_DIR = Path(__file__).resolve().parent.parent / "sql"
# Enough trading days for EMA26/DEA9 to stop reflecting their own seed-with-
# first-close startup bias -- the chart's own computeMacd (see
# chart-core.js) gets this for free by feeding it however much history is
# currently loaded; a batch scan has to pick a number instead, so 300
# calendar days (~200 trading days) is a deliberately generous multiple of
# the 26+9=35 theoretical minimum.
MACD_LOOKBACK_DAYS = 300
MACD_MIN_TRADING_DAYS = 60


def _load_sql(filename: str, trade_date: str) -> str:
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", trade_date):
        raise ValueError("交易日期格式无效")
    return (SQL_DIR / filename).read_text(encoding="utf-8").replace("__TARGET_DATE__", trade_date).strip()


def scan_new_high_low(market_cache, trade_date: str) -> list[dict]:
    """Every stock that closed today strictly outside its own prior 120/250
    trading-day range — same window logic 题材主线's own market-width card
    already computes (see trend_breadth_signals.sql), just the FULL day's
    list instead of that card's top-30/top-20 display cap. 50-day breakouts
    are deliberately excluded here (unlike that card, which still counts
    them toward its own aggregate stats) -- confirmed live that including
    them made this strategy's own candidate list too noisy to actually scan
    (over a thousand merged names across just 10 trading days) to be useful
    as a watchlist rather than a market-breadth statistic. score is the
    longest window a stock qualified on (250 > 120), so a 250-day breakout
    naturally ranks above a 120-day one when this strategy's own candidate
    list is sorted."""
    sql = _load_sql("screener_new_high_low.sql", trade_date)
    rows = market_cache.run_readonly_sql(sql)
    candidates = []
    for row in rows:
        windows = [days for days in (120, 250) if row.get(f"new_high_{days}") or row.get(f"new_low_{days}")]
        if not windows or not row.get("thscode"):
            continue
        candidates.append({
            "thscode": row["thscode"], "ticker": row["ticker"], "name": row["name"],
            "score": max(windows),
            # No close/change_pct here -- the sidebar always shows the LIVE
            # quote for these (see _with_quote in main.py, same as every
            # other list including VCP's own candidates, which never carried
            # a price snapshot of their own either). amount is the one piece
            # of AT-TRIGGER context worth keeping, same role VCP's own
            # detail fields (contraction_count, pivot_price, ...) play --
            # "how significant was this breakout", not a live figure.
            "detail": {"signal_side": row.get("signal_side"), "amount": row.get("amount"), "windows": windows},
        })
    return candidates


def scan_volume_surge(market_cache, trade_date: str) -> list[dict]:
    """Today's turnover at least 2x its own prior 5-day baseline (excluding
    today itself), closing up -- a volume spike on a DOWN day is
    distribution/dumping, not a breakout, so it's excluded rather than
    flagged as the same kind of signal. score is the ratio itself, so a
    5x surge naturally ranks above a 2x one."""
    sql = _load_sql("screener_volume_surge.sql", trade_date)
    rows = market_cache.run_readonly_sql(sql)
    candidates = []
    for row in rows:
        if not row.get("thscode"):
            continue
        candidates.append({
            "thscode": row["thscode"], "ticker": row["ticker"], "name": row["name"],
            "score": row.get("amount_ratio5"),
            "detail": {"amount_ratio5": row.get("amount_ratio5"), "amount": row.get("amount")},
        })
    return candidates


def scan_ma_bullish_turn(market_cache, trade_date: str) -> list[dict]:
    """Stocks whose close>MA5>MA10>MA20 alignment first became true today --
    see screener_ma_bullish_turn.sql for why only the FIRST day counts (a
    stock that's stayed bullish-aligned for weeks isn't a fresh signal).
    No natural ranking value of its own, so score just orders by today's
    own change% -- the strongest mover among today's fresh turns first."""
    sql = _load_sql("screener_ma_bullish_turn.sql", trade_date)
    rows = market_cache.run_readonly_sql(sql)
    candidates = []
    for row in rows:
        if not row.get("thscode"):
            continue
        candidates.append({
            "thscode": row["thscode"], "ticker": row["ticker"], "name": row["name"],
            "score": row.get("change_pct"),
            "detail": {},
        })
    return candidates


def _ema(values: list[float], period: int) -> list[float | None]:
    # Same "seed with the first value, no SMA warm-up" convention as
    # chart-core.js's own computeMacd -- ported here for batch use, not
    # reused directly (the frontend's copy runs in the browser against
    # whatever history that one chart happens to have loaded; this runs
    # server-side across the whole market during daily-close). Two
    # independent implementations of the same fixed, industry-standard
    # formula is fine here -- it's not business logic that's likely to
    # change and need the two kept in sync.
    alpha = 2 / (period + 1)
    result: list[float | None] = []
    current: float | None = None
    for value in values:
        current = value if current is None else (value * alpha) + (current * (1 - alpha))
        result.append(current)
    return result


def scan_macd_golden_cross(market_cache, trade_date: str) -> list[dict]:
    """DIF (EMA12 - EMA26) crossing above DEA (EMA9 of DIF) as of today --
    same 12/26/9 parameters as the chart's own MACD overlay. score is
    today's DIF-DEA spread, so a more decisive cross ranks above a
    razor-thin one."""
    start = (datetime.strptime(trade_date, "%Y-%m-%d") - timedelta(days=MACD_LOOKBACK_DAYS)).strftime("%Y-%m-%d")
    rows = market_cache.run_readonly_sql(
        f"""SELECT thscode, CAST(date AS VARCHAR) trade_date, close
            FROM v_daily_qfq WHERE date >= '{start}' AND date <= '{trade_date}'
            ORDER BY thscode, date"""
    )
    symbol_rows = market_cache.run_readonly_sql("SELECT thscode, ticker, name FROM v_symbol")
    symbol_map = {row["thscode"]: row for row in symbol_rows}

    candidates = []
    for thscode, group in itertools.groupby(rows, key=lambda row: row["thscode"]):
        stock_rows = list(group)
        if len(stock_rows) < MACD_MIN_TRADING_DAYS or stock_rows[-1]["trade_date"] != trade_date:
            continue
        closes = [row["close"] for row in stock_rows]
        dif = [fast - slow for fast, slow in zip(_ema(closes, 12), _ema(closes, 26))]
        dea = _ema(dif, 9)
        if dif[-1] is None or dea[-1] is None or dif[-2] is None or dea[-2] is None:
            continue
        if not (dif[-1] > dea[-1] and dif[-2] <= dea[-2]):
            continue
        info = symbol_map.get(thscode) or {}
        if not info.get("ticker"):
            continue
        candidates.append({
            "thscode": thscode, "ticker": info["ticker"], "name": info.get("name") or thscode,
            "score": dif[-1] - dea[-1],
            "detail": {"dif": round(dif[-1], 4), "dea": round(dea[-1], 4)},
        })
    return candidates


def scan_relative_strength(market_cache, trade_date: str) -> list[dict]:
    """Top 60 stocks by 20-trading-day return minus the market's own median
    20-day return (see screener_relative_strength.sql for why the benchmark
    is the local universe's own median, not a specific index) -- a genuine
    ranking snapshot, not a one-time transition event like the other local
    screeners, so persistent leadership across several days is itself a
    meaningful (not noisy) signal here."""
    sql = _load_sql("screener_relative_strength.sql", trade_date)
    rows = market_cache.run_readonly_sql(sql)
    candidates = []
    for row in rows:
        if not row.get("thscode"):
            continue
        candidates.append({
            "thscode": row["thscode"], "ticker": row["ticker"], "name": row["name"],
            "score": row.get("excess_return_pct"),
            "detail": {"return_pct": row.get("return_pct"), "market_return_pct": row.get("market_return_pct")},
        })
    return candidates


def scan_volume_shrink_pullback(market_cache, trade_date: str) -> list[dict]:
    """Still-uptrending stocks (ma5 > ma10 > ma20, with ma20 itself rising)
    pulling back 3-10% off their own 10-day high but still holding above
    ma20, on volume shrunk below both their own 5-day and 20-day average --
    see screener_volume_shrink_pullback.sql for the full definition and why
    it's the mirror image of VCP's own "quiet base before a breakout" idea,
    applied after a breakout instead. score is how far into the pullback a
    stock is (more negative = deeper pullback), so the deepest (most
    extended) pullbacks sort first."""
    sql = _load_sql("screener_volume_shrink_pullback.sql", trade_date)
    rows = market_cache.run_readonly_sql(sql)
    candidates = []
    for row in rows:
        if not row.get("thscode"):
            continue
        candidates.append({
            "thscode": row["thscode"], "ticker": row["ticker"], "name": row["name"],
            "score": row.get("pullback_pct"),
            "detail": {"pullback_pct": row.get("pullback_pct"), "high_10d": row.get("high_10d")},
        })
    return candidates


# 筹码密集后放量突破的参数。回看 250 个交易日（约 400 个自然日），格子数 100
# 比图上的 160 少——选股要算一批股票，VPS 上纯 Python 跑，这样每只约十几毫秒。
CHIP_HISTORY_CALENDAR_DAYS = 400
CHIP_LOOKBACK_TRADING_DAYS = 250
CHIP_MIN_TRADING_DAYS = 120
CHIP_BINS = 100
CHIP_MAX_CONCENTRATION = 0.15  # 前一天 90% 筹码集中度 ≤ 15% 才算"密集"


def chip_breakout_prefilter(market_cache, trade_date: str) -> list[dict]:
    """今天放量 ≥ 1.5 倍且上涨 ≥ 3% 的股票（screener_chip_breakout_prefilter.sql）。
    收盘任务也用它决定先给哪些股票补查净资产（MarketDataService.sync_stock_equity）。"""
    return market_cache.run_readonly_sql(_load_sql("screener_chip_breakout_prefilter.sql", trade_date))


def estimate_float_shares(market_cache, thscodes: list[str], trade_date: str) -> dict[str, float]:
    """{thscode: 估算股本}：市净率 × 净资产 ÷ 原始收盘价（同图上的筹码，见
    MarketDataService.get_float_share_estimate）。缺任何一项的股票不返回。
    trade_date 必须是市净率对应的那天（估值表只存最新一天的市净率）——
    回测算过去的日子时传最新交易日，不能传过去那天。"""
    equity = market_cache.get_stock_equity(thscodes)
    basis = market_cache.get_pb_and_raw_close(thscodes, trade_date)
    shares = {}
    for thscode in thscodes:
        holder_equity = (equity.get(thscode) or {}).get("holder_equity")
        pb = (basis.get(thscode) or {}).get("pb_mrq")
        close = (basis.get(thscode) or {}).get("close")
        if holder_equity and holder_equity > 0 and pb and pb > 0 and close and close > 0:
            shares[thscode] = pb * holder_equity / close
    return shares


def scan_chip_breakout(market_cache, trade_date: str, *, max_concentration: float = CHIP_MAX_CONCENTRATION,
                       share_basis_date: str | None = None) -> list[dict]:
    """筹码密集后放量突破：前一天 90% 筹码挤在一个窄区间里（集中度 ≤ 15%），
    今天收盘价站上前一天 90% 筹码的上沿（几乎所有人的成本之上），同时放量 ≥ 1.5 倍、
    上涨 ≥ 3%。ST 股在预筛时就排除。

    同花顺接口没有股本，用 市净率 × 净资产 ÷ 收盘价 估算；净资产由收盘任务逐只补查
    （stock_equity 表），还没查到的股票当天跳过。价格用等比前复权（v_daily_qfq，
    和其他选股策略一样；图上筹码用的是加减法前复权，只有近期除权过的股票略有差别）。
    score = (1 - 集中度) × 100，越集中越靠前。

    回测补算过去的日子时：max_concentration 放宽（之后再按 detail 里的集中度筛），
    share_basis_date 传最新交易日（估值表的市净率只有最新一天的）。"""
    prefiltered = [row for row in chip_breakout_prefilter(market_cache, trade_date)
                   if row.get("thscode") and re.fullmatch(r"\d{6}\.(?:SH|SZ|BJ)", row["thscode"])]
    if not prefiltered:
        return []
    shares_by_code = estimate_float_shares(market_cache, [row["thscode"] for row in prefiltered],
                                           share_basis_date or trade_date)
    if not shares_by_code:
        return []
    start = (datetime.strptime(trade_date, "%Y-%m-%d") - timedelta(days=CHIP_HISTORY_CALENDAR_DAYS)).strftime("%Y-%m-%d")
    codes_sql = ",".join(f"'{code}'" for code in shares_by_code)
    rows = market_cache.run_readonly_sql(
        f"""SELECT thscode, CAST(date AS VARCHAR) trade_date, open, high, low, close, volume, amount
            FROM v_daily_qfq WHERE date >= '{start}' AND date <= '{trade_date}' AND thscode IN ({codes_sql})
            ORDER BY thscode, date"""
    )
    info_by_code = {row["thscode"]: row for row in prefiltered}
    candidates = []
    for thscode, group in itertools.groupby(rows, key=lambda row: row["thscode"]):
        stock_rows = [row for row in group if row.get("high") is not None and row.get("low") is not None]
        if len(stock_rows) < CHIP_MIN_TRADING_DAYS or stock_rows[-1]["trade_date"] != trade_date:
            continue
        shares = shares_by_code[thscode]
        yesterday = compute_chip_distribution(stock_rows, len(stock_rows) - 2, shares,
                                              bins=CHIP_BINS, lookback=CHIP_LOOKBACK_TRADING_DAYS)
        if not yesterday:
            continue
        range90 = yesterday["stats"]["range90"]
        today_close = float(stock_rows[-1]["close"])
        if range90["concentration"] > max_concentration or today_close <= range90["high"]:
            continue
        today = compute_chip_distribution(stock_rows, len(stock_rows) - 1, shares,
                                          bins=CHIP_BINS, lookback=CHIP_LOOKBACK_TRADING_DAYS)
        info = info_by_code[thscode]
        candidates.append({
            "thscode": thscode, "ticker": info["ticker"], "name": info.get("name") or thscode,
            "score": round((1 - range90["concentration"]) * 100, 2),
            "detail": {
                "concentration_pct": round(range90["concentration"] * 100, 2),
                "breakout_price": round(range90["high"], 2),
                "average_cost": round(yesterday["stats"]["average_cost"], 2),
                "profit_ratio_pct": round(today["stats"]["profit_ratio"] * 100, 1) if today else None,
                "amount_ratio5": info.get("amount_ratio5"),
                "change_pct": info.get("change_pct"),
            },
        })
    return candidates


VCP_TOP_N = 60


def scan_vcp(market_cache, trade_date: str) -> list[dict]:
    """VCP（波动收缩形态）全市场扫描，按收缩次数多、离临界点近排序，取前 60 只。
    逐只的判断在 vcp_screener.analyze_vcp；收盘任务（MarketDataService.compute_vcp_candidates）
    和策略回测共用这里。不含 ST 股（按股票列表里今天的 ST 标记）。"""
    start = (datetime.strptime(_load_sql_date(trade_date), "%Y-%m-%d") - timedelta(days=400)).strftime("%Y-%m-%d")
    symbol_map = {row["thscode"]: row for row in market_cache.run_readonly_sql(
        "SELECT thscode, ticker, name, is_st FROM v_symbol")}
    rows = market_cache.run_readonly_sql(
        f"""SELECT q.thscode, CAST(q.date AS VARCHAR) trade_date, q.open, q.high, q.low, q.close, q.volume
            FROM v_daily_qfq q
            WHERE q.date >= '{start}' AND q.date <= '{trade_date}'
              AND q.thscode NOT IN (SELECT thscode FROM v_symbol WHERE is_st)
            ORDER BY q.thscode, q.date"""
    )
    candidates = []
    for thscode, group in itertools.groupby(rows, key=lambda row: row["thscode"]):
        stock_rows = list(group)
        if len(stock_rows) < vcp_screener.MIN_TREND_HISTORY:
            continue
        match = vcp_screener.analyze_vcp(stock_rows)
        if not match:
            continue
        info = symbol_map.get(thscode, {})
        candidates.append({
            "thscode": thscode,
            "ticker": info.get("ticker") or re.sub(r"\D", "", thscode),
            "name": info.get("name") or thscode,
            **match,
        })
    candidates.sort(key=lambda item: (-item["contraction_count"], item["distance_to_pivot_pct"]))
    return candidates[:VCP_TOP_N]


def _load_sql_date(trade_date: str) -> str:
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", trade_date):
        raise ValueError("交易日期格式无效")
    return trade_date


# Every locally-computed screener strategy after VCP registers here instead
# of getting its own bespoke compute_xxx_candidates/get_recent_xxx_candidates
# pair (see MarketDataService.compute_screener_candidates/
# get_recent_screener_candidates) -- VCP itself predates this and stays on
# its own dedicated table/methods rather than risk migrating shipped, working
# code for no functional gain.
SCREENER_STRATEGIES: dict[str, dict] = {
    "new_high_low": {"label": "创新高/新低", "scan": scan_new_high_low},
    "volume_surge": {"label": "放量突破", "scan": scan_volume_surge},
    "ma_bullish_turn": {"label": "均线多头排列", "scan": scan_ma_bullish_turn},
    "macd_golden_cross": {"label": "MACD金叉", "scan": scan_macd_golden_cross},
    "relative_strength": {"label": "相对强度", "scan": scan_relative_strength},
    "volume_shrink_pullback": {"label": "缩量回踩", "scan": scan_volume_shrink_pullback},
    "chip_breakout": {"label": "筹码突破", "scan": scan_chip_breakout},
}
