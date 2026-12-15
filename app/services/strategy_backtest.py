"""策略回测：把各个选股策略在过去每个交易日选出来的股票存下来（backtest_signals 表），
再统计"第二天开盘买入、拿 N 天"的表现，看哪个策略真的有用。

信号怎么来：
  * 过去的日子：scripts/backfill_backtest_signals.py 在 VPS 后台一次性补算；
  * 以后每天：收盘任务（DailyCloseRunner）选完股后调用 record_day 追加当天的。
统计口径见 app/sql/strategy_backtest.sql。

已知的局限（页面上也写了）：ST 标记只有今天的；筹码突破的股本用今天的估算值；
统计的是过去的规律，不代表以后。
"""
from __future__ import annotations

import re
import threading
from datetime import datetime, timedelta
from pathlib import Path

from .screener_strategies import SCREENER_STRATEGIES, scan_chip_breakout, scan_vcp

SQL_PATH = Path(__file__).resolve().parent.parent / "sql" / "strategy_backtest.sql"

ROUND_TRIP_COST = 0.002
HORIZONS = (1, 3, 5, 10, 20)
# 补算时筹码突破放宽到 25%，页面上再按 15/20/25 分别统计。
CHIP_BACKTEST_MAX_CONCENTRATION = 0.25
CHIP_THRESHOLDS = (15, 20, 25)
LIVE_CHIP_THRESHOLD = 15
# VCP「突破临界点才买」：选出后这么多个交易日内突破才买，过了就不算。
VCP_BREAKOUT_WINDOW = 10

PERIODS = {
    "3m": ("近 3 个月", 92),
    "1y": ("近 1 年", 365),
    "all": ("全部", None),
}

# 回测里的策略顺序和名字。new_high_low 拆成创新高/创新低两行，筹码突破按阈值拆行。
STRATEGY_KEYS = ("vcp", *SCREENER_STRATEGIES.keys())
VARIANT_LABELS = {
    "vcp": "VCP",
    "vcp_breakout": "VCP（突破才买）",
    "new_high": "创新高",
    "new_low": "创新低",
    **{key: value["label"] for key, value in SCREENER_STRATEGIES.items() if key != "new_high_low"},
    **{f"chip_breakout@{threshold}": f"筹码突破（集中度≤{threshold}%）" for threshold in CHIP_THRESHOLDS},
}
VARIANT_ORDER = [
    "vcp", "vcp_breakout", "new_high", "new_low",
    *[key for key in SCREENER_STRATEGIES if key not in ("new_high_low", "chip_breakout")],
    *[f"chip_breakout@{threshold}" for threshold in CHIP_THRESHOLDS],
]


def _normalize(rows: list[dict], *, score_key: str | None = None) -> list[dict]:
    """统一成 {thscode, score, detail}。VCP 的结果是平铺的字段，收进 detail。"""
    normalized = []
    for row in rows:
        if not row.get("thscode"):
            continue
        if "detail" in row:
            normalized.append({"thscode": row["thscode"], "score": row.get("score"), "detail": row.get("detail") or {}})
            continue
        detail = {key: value for key, value in row.items()
                  if key not in ("thscode", "ticker", "name") and isinstance(value, (int, float, str, bool, type(None)))}
        normalized.append({"thscode": row["thscode"], "score": row.get(score_key) if score_key else None, "detail": detail})
    return normalized


def scan_for_backtest(market_cache, strategy_key: str, trade_date: str, *, share_basis_date: str) -> list[dict]:
    """算某个策略某一天的信号（回测口径）。share_basis_date 是估值表市净率对应的那天（最新交易日）。"""
    if strategy_key == "vcp":
        return _normalize(scan_vcp(market_cache, trade_date), score_key="contraction_count")
    if strategy_key == "chip_breakout":
        return _normalize(scan_chip_breakout(
            market_cache, trade_date,
            max_concentration=CHIP_BACKTEST_MAX_CONCENTRATION, share_basis_date=share_basis_date,
        ))
    return _normalize(SCREENER_STRATEGIES[strategy_key]["scan"](market_cache, trade_date))


def record_day(market_cache, trade_date: str, *, live_results: dict[str, list[dict]] | None = None) -> dict:
    """收盘任务调用：把当天每个策略的信号写进回测表。

    live_results 是收盘任务刚算好的侧栏结果（策略 → 列表），能直接用的就不再重算；
    筹码突破的回测口径（放宽到 25%）和侧栏不同，总是重算。不管侧栏里开没开这个策略，
    回测都记，这样关掉的策略也能看到它的成绩。单个策略失败不影响其他的。"""
    live_results = live_results or {}
    days, failures = [], {}
    for strategy_key in STRATEGY_KEYS:
        try:
            if strategy_key in live_results and strategy_key != "chip_breakout":
                # 侧栏结果是读回来的行：detail 已经摊平到行里，score 是单独一列
                rows = _normalize(live_results[strategy_key],
                                  score_key="contraction_count" if strategy_key == "vcp" else "score")
            else:
                rows = scan_for_backtest(market_cache, strategy_key, trade_date, share_basis_date=trade_date)
            days.append((strategy_key, trade_date, rows))
        except Exception as exc:  # noqa: BLE001 - 单个策略失败只记下来
            failures[strategy_key] = str(exc)
    written = market_cache.replace_backtest_days(days) if days else 0
    return {"strategies": len(days), "signals": written, "failures": failures}


def _period_start(market_cache, period: str) -> tuple[str | None, str | None]:
    rows = market_cache.run_readonly_sql(
        "SELECT CAST(min(trade_date) AS VARCHAR) first_date, CAST(max(trade_date) AS VARCHAR) last_date FROM backtest_scan_days")
    first_date, last_date = (rows[0]["first_date"], rows[0]["last_date"]) if rows else (None, None)
    if not last_date:
        return None, None
    days = PERIODS[period][1]
    if days is None:
        return first_date, last_date
    start = (datetime.strptime(last_date, "%Y-%m-%d") - timedelta(days=days)).strftime("%Y-%m-%d")
    return max(start, first_date), last_date


def _coverage(market_cache, start: str) -> dict[str, int]:
    rows = market_cache.run_readonly_sql(
        f"SELECT strategy_key, count(*) AS day_count FROM backtest_scan_days WHERE trade_date >= DATE '{start}' GROUP BY 1")
    return {row["strategy_key"]: row["day_count"] for row in rows}


def _pct(value) -> float | None:
    return None if value is None else round(float(value) * 100, 2)


def _metric(row: dict) -> dict:
    return {
        "n": int(row["n"] or 0),
        "n_locked": int(row["n_locked"] or 0),
        "n_untriggered": int(row.get("n_untriggered") or 0),
        "avg_ret": _pct(row["avg_ret"]),
        "median_ret": _pct(row["median_ret"]),
        "win_rate": _pct(row["win_rate"]),
        "excess": _pct(row["excess"]),
    }


class StrategyBacktest:
    """页面用的统计结果，按 (区间, 是否每天都算, 最新算到哪天) 缓存在内存里——
    一次统计要扫两年全市场行情，几秒钟，每天收盘后才会变。"""

    def __init__(self, market_cache):
        self.market_cache = market_cache
        self._cache: dict[tuple, dict] = {}
        self._lock = threading.Lock()

    def report(self, period: str = "1y", *, all_days: bool = False) -> dict:
        if period not in PERIODS:
            period = "1y"
        start, last_date = _period_start(self.market_cache, period)
        base = {"period": period, "periods": {key: value[0] for key, value in PERIODS.items()},
                "all_days": all_days, "horizons": HORIZONS, "cost_pct": ROUND_TRIP_COST * 100,
                "chip_thresholds": CHIP_THRESHOLDS, "live_chip_variant": f"chip_breakout@{LIVE_CHIP_THRESHOLD}",
                "vcp_breakout_window": VCP_BREAKOUT_WINDOW}
        if not start:
            return {**base, "available": False}
        cache_key = (period, all_days, start, last_date)
        with self._lock:
            if cache_key in self._cache:
                return self._cache[cache_key]
        result = {**base, "available": True, "start": start, "last_date": last_date,
                  **self._compute(start, all_days)}
        with self._lock:
            self._cache = {cache_key: result, **{k: v for k, v in self._cache.items() if k[2:] == cache_key[2:]}}
        return result

    def _compute(self, start: str, all_days: bool) -> dict:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", start):
            raise ValueError("日期格式无效")
        sql = (SQL_PATH.read_text(encoding="utf-8")
               .replace("__START__", start)
               .replace("__ALL_DAYS__", "TRUE" if all_days else "FALSE")
               .replace("__COST__", repr(ROUND_TRIP_COST))
               .replace("__BO_WINDOW__", str(VCP_BREAKOUT_WINDOW)))
        rows = self.market_cache.run_readonly_sql(sql)
        coverage = _coverage(self.market_cache, start)
        variants: dict[str, dict] = {}
        for row in rows:
            entry = variants.setdefault(row["variant"], {"summary": {}, "months": {}, "quintiles": {}})
            horizon = int(row["h"])
            if row["g_month"] and row["g_quintile"]:
                entry["summary"][horizon] = _metric(row)
            elif not row["g_month"]:
                entry["months"].setdefault(row["month"], {})[horizon] = _metric(row)
            elif row["quintile"] is not None:
                entry["quintiles"].setdefault(int(row["quintile"]), {})[horizon] = _metric(row)
        strategies = []
        for variant in VARIANT_ORDER:
            if variant in ("new_high", "new_low"):
                base_key = "new_high_low"
            elif variant == "vcp_breakout":
                base_key = "vcp"
            else:
                base_key = variant.split("@")[0]
            entry = variants.get(variant, {"summary": {}, "months": {}, "quintiles": {}})
            first = entry["summary"].get(1) or {}
            strategies.append({
                "key": variant,
                "label": VARIANT_LABELS.get(variant, variant),
                "scanned_days": coverage.get(base_key, 0),
                "signals": first.get("n", 0) + first.get("n_locked", 0) + first.get("n_untriggered", 0),
                "locked": first.get("n_locked", 0),
                "untriggered": first.get("n_untriggered", 0),
                "summary": entry["summary"],
                "months": dict(sorted(entry["months"].items(), reverse=True)),
                "quintiles": dict(sorted(entry["quintiles"].items())),
            })
        return {"strategies": strategies}
