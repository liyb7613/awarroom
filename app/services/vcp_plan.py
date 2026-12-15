"""VCP 计划：把回测里验证过的一套规则，变成每天收盘后的"明天买什么、卖什么"。

规则（和两年回测模拟一致，改这里之前先重跑模拟）：
  * 信号：backtest_signals 里的 VCP 选股（收盘任务每天写一次）。同一只连续几天入选只算第一天，
    临界点用第一天的。
  * 买入：选出后 10 个交易日内，盘中最高价第一次超过临界点那天买，价格 max(开盘, 临界点)；
    那天一字涨停（全天一个价且高开 4.5% 以上）买不进，这一次就算过去了。
  * 暂停：买入那天之前 20 个交易日里的突破笔数（上面这样算出来的"买得进的突破"）少于 35 笔，就不开新仓。
  * 筛掉弱的：突破前一天收盘价不到一年最高价的 80%，或者 3 个月涨幅排在全市场最后 20%，不买。
  * 卖出：买入当天算第 1 天，第 7 个交易日收盘卖。
  * 每笔金额：默认 5000 元，按 100 股一手向上取整。
  * 保险止损（可选，默认关）：从买入价往下 N%，买入第二天起盘中碰到就卖。

这里只负责算；页面、邮件、定时任务在别处。
"""
from __future__ import annotations

import itertools
import json
import math
import re

from bisect import bisect_left, bisect_right
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

SHANGHAI = ZoneInfo("Asia/Shanghai")
HOLD_DAYS = 7
BREAKOUT_WINDOW = 10
GATE_LOOKBACK = 20
GATE_MIN_BREAKOUTS = 35
MIN_HIGH_RATIO = 0.80
MIN_RS_PCT = 0.20
RS_DAYS = 63
RS_REQUIRE_DAYS = 126
HIGH_LOOKBACK = 250
LOCKED_GAP = 0.045
COST = 0.002  # 回测里每笔扣的成本，只用在"回测同期"那组数字上

SETTINGS_KEY = "vcp_reminder_settings"
SEND_LOG_KEY = "vcp_reminder_send_log"
BASE_URL_KEY = "vcp_reminder_base_url"
DEFAULT_SETTINGS = {"enabled": False, "recipients": "", "trade_amount": 5000, "stop_enabled": False, "stop_pct": 8}
_EMAIL_RE = re.compile(r"^[^@\s,;]+@[^@\s,;]+\.[^@\s,;]+$")


# ---------------------------------------------------------------- 设置

def get_settings(plan_store) -> dict:
    try:
        saved = json.loads(plan_store.get_text_setting(SETTINGS_KEY, "") or "{}")
    except ValueError:
        saved = {}
    settings = {**DEFAULT_SETTINGS, **{k: v for k, v in saved.items() if k in DEFAULT_SETTINGS}}
    settings["recipient_list"] = parse_recipients(settings["recipients"])
    return settings


def parse_recipients(text: str) -> list[str]:
    return [part for part in re.split(r"[\s,;，；]+", text or "") if part]


def save_settings(plan_store, form: dict) -> dict:
    recipients = parse_recipients(form.get("recipients", ""))
    bad = [item for item in recipients if not _EMAIL_RE.match(item)]
    if bad:
        raise ValueError(f"邮箱格式不对：{'、'.join(bad)}")
    if len(recipients) > 5:
        raise ValueError("收件人最多 5 个")
    try:
        amount = int(float(form.get("trade_amount") or 0))
        stop_pct = float(form.get("stop_pct") or 0)
    except ValueError as exc:
        raise ValueError("金额和止损比例要填数字") from exc
    if not 1000 <= amount <= 1_000_000:
        raise ValueError("每笔金额要在 1000 到 1000000 元之间")
    if not 1 <= stop_pct <= 30:
        raise ValueError("保险止损比例要在 1% 到 30% 之间")
    enabled = form.get("enabled") in {"true", "on", "1"}
    if enabled and not recipients:
        raise ValueError("打开每日提醒前，先填收件邮箱")
    settings = {
        "enabled": enabled,
        "recipients": ", ".join(recipients),
        "trade_amount": amount,
        "stop_enabled": form.get("stop_enabled") in {"true", "on", "1"},
        "stop_pct": round(stop_pct, 1),
    }
    plan_store.set_text_setting(SETTINGS_KEY, json.dumps(settings, ensure_ascii=False))
    return get_settings(plan_store)


def get_send_log(plan_store) -> dict:
    try:
        return json.loads(plan_store.get_text_setting(SEND_LOG_KEY, "") or "{}")
    except ValueError:
        return {}


def record_send(plan_store, entry: dict) -> None:
    log = get_send_log(plan_store)
    log["last_attempt"] = entry
    if entry.get("status") == "sent":
        log["last_success"] = entry
    plan_store.set_text_setting(SEND_LOG_KEY, json.dumps(log, ensure_ascii=False, default=str))


def shares_for(amount: float, price: float) -> int:
    if not price or price <= 0:
        return 0
    return math.ceil(amount / (price * 100)) * 100


# ---------------------------------------------------------------- 行情部分（只依赖行情库）

def _validated(day: str) -> str:
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day or ""):
        raise ValueError("日期格式无效")
    return day


def _shift(day: str, days: int) -> str:
    return (datetime.strptime(day, "%Y-%m-%d") + timedelta(days=days)).strftime("%Y-%m-%d")


class MarketSide:
    """一次计算的结果：交易日、每次 VCP 入选（episode）的买入情况、强度指标。"""

    def __init__(self, market_cache, *, since: str):
        self.cache = market_cache
        run = market_cache.run_readonly_sql
        latest_bar = run("SELECT CAST(max(date) AS VARCHAR) d FROM v_daily")[0]["d"]
        days = [r["d"] for r in run(
            "SELECT CAST(trade_date AS VARCHAR) d FROM backtest_scan_days WHERE strategy_key='vcp' ORDER BY 1")]
        # 只认行情已经到了的扫描日（行情还没同步完的那天先不算）
        self.days = [d for d in days if latest_bar and d <= latest_bar]
        self.today = self.days[-1] if self.days else None
        self.episodes: list[dict] = []
        self.bars: dict[str, list[dict]] = {}
        self.symbols: dict[str, dict] = {}
        self.strength: dict[tuple[str, str], dict] = {}
        if not self.today:
            return
        since = max(_validated(since), self.days[0])
        start_idx = max(0, bisect_left(self.days, since) - 1)  # 多带前一天，用来判断"连续入选"
        load_from = self.days[start_idx]
        self.symbols = {r["thscode"]: r for r in run("SELECT thscode, ticker, name FROM v_symbol")}
        rows = run(
            "SELECT CAST(trade_date AS VARCHAR) d, thscode, detail_json FROM backtest_signals "
            f"WHERE strategy_key='vcp' AND trade_date >= DATE '{load_from}' AND trade_date <= DATE '{self.today}' "
            "ORDER BY thscode, trade_date")
        day_idx = {d: i for i, d in enumerate(self.days)}
        for code, group in itertools.groupby(rows, key=lambda r: r["thscode"]):
            prev = None
            for r in group:
                i = day_idx.get(r["d"])
                first = prev is None or i is None or prev != i - 1
                prev = i
                detail = json.loads(r["detail_json"] or "{}")
                pivot = detail.get("pivot_price")
                if first and r["d"] >= since and pivot:
                    self.episodes.append({"code": code, "signal_date": r["d"], "pivot": float(pivot),
                                          "contractions": detail.get("contraction_count"),
                                          "last_depth_pct": detail.get("last_depth_pct")})
        self._load_bars({e["code"] for e in self.episodes}, min((e["signal_date"] for e in self.episodes), default=self.today))
        for e in self.episodes:
            self._resolve(e)
        self.breakouts_by_day: dict[str, int] = {}
        for e in self.episodes:
            if e["status"] == "bought":
                self.breakouts_by_day[e["entry_date"]] = self.breakouts_by_day.get(e["entry_date"], 0) + 1
        need = {(e["code"], e["prev_date"]) for e in self.episodes if e.get("prev_date")}
        need |= {(e["code"], self.today) for e in self.episodes if e["status"] == "waiting"}
        self._load_strength(need)

    # -- 行情
    def _load_bars(self, codes: set[str], first_signal: str) -> None:
        codes = sorted(codes)
        start = _shift(first_signal, -10)
        for chunk in range(0, len(codes), 400):
            part = ",".join(f"'{c}'" for c in codes[chunk:chunk + 400])
            rows = self.cache.run_readonly_sql(
                "SELECT thscode, CAST(date AS VARCHAR) d, open o, high h, low l, close c FROM v_daily_qfq "
                f"WHERE thscode IN ({part}) AND date >= DATE '{start}' AND date <= DATE '{self.today}' "
                "ORDER BY thscode, date")
            for code, group in itertools.groupby(rows, key=lambda r: r["thscode"]):
                self.bars[code] = list(group)

    def _resolve(self, e: dict) -> None:
        g = self.bars.get(e["code"]) or []
        dates = [b["d"] for b in g]
        s = bisect_left(dates, e["signal_date"])
        e.update(status="waiting", entry_date=None, entry=None, prev_date=None, bars_after=0)
        if s >= len(g) or g[s]["d"] != e["signal_date"]:
            e["status"] = "no_data"
            return
        e["signal_close"] = g[s]["c"]
        last = min(s + BREAKOUT_WINDOW, len(g) - 1)
        for j in range(s + 1, last + 1):
            b = g[j]
            if b["h"] > e["pivot"]:
                e["prev_date"] = g[j - 1]["d"]
                if b["l"] >= b["h"] and b["o"] > g[j - 1]["c"] * (1 + LOCKED_GAP):
                    e.update(status="locked", entry_date=b["d"])
                    return
                e.update(status="bought", entry_date=b["d"], entry=max(b["o"], e["pivot"]), entry_index=j)
                exit_index = j + HOLD_DAYS - 1
                if exit_index < len(g):
                    e["exit_date"] = g[exit_index]["d"]
                    e["exit_return"] = g[exit_index]["c"] / e["entry"] - 1 - COST
                return
        e["bars_after"] = len(g) - 1 - s
        e["last_close"] = g[-1]["c"]
        if e["bars_after"] >= BREAKOUT_WINDOW:
            e["status"] = "expired"

    def _load_strength(self, need: set[tuple[str, str]]) -> None:
        """突破前一天（或今天，给还没突破的）的两个强度指标：
        离一年最高价多远（收盘 / 近 250 根最高价）、3 个月涨幅在全市场的排名（0 最弱，1 最强）。"""
        if not need:
            return
        dates = sorted({d for _, d in need})
        codes = sorted({c for c, _ in need})
        start = _shift(dates[0], -400)
        date_list = ",".join(f"DATE '{_validated(d)}'" for d in dates)
        code_list = ",".join(f"'{c}'" for c in codes)
        rows = self.cache.run_readonly_sql(f"""
            WITH r AS (
              SELECT thscode, date,
                     close / lag(close, {RS_DAYS}) OVER w - 1 AS ret,
                     lag(close, {RS_REQUIRE_DAYS}) OVER w AS old_close,
                     close / max(high) OVER (PARTITION BY thscode ORDER BY date
                                             ROWS BETWEEN {HIGH_LOOKBACK - 1} PRECEDING AND CURRENT ROW) AS high_ratio
              FROM v_daily_qfq WHERE date >= DATE '{start}' AND date <= DATE '{dates[-1]}'
              WINDOW w AS (PARTITION BY thscode ORDER BY date)
            ), ranked AS (
              SELECT thscode, date, high_ratio, percent_rank() OVER (PARTITION BY date ORDER BY ret) AS rs
              FROM r WHERE old_close IS NOT NULL AND date IN ({date_list})
            )
            SELECT thscode, CAST(date AS VARCHAR) d, high_ratio, rs FROM ranked WHERE thscode IN ({code_list})""")
        for r in rows:
            self.strength[(r["thscode"], r["d"])] = {"high_ratio": r["high_ratio"], "rs": r["rs"]}

    # -- 规则
    def strength_ok(self, code: str, day: str | None) -> tuple[bool, dict, list[str]]:
        s = self.strength.get((code, day)) or {}
        reasons = []
        if s.get("high_ratio") is None or s["high_ratio"] < MIN_HIGH_RATIO:
            reasons.append("离一年最高价太远")
        if s.get("rs") is None or s["rs"] < MIN_RS_PCT:
            reasons.append("3个月涨幅在全市场后20%")
        return not reasons, s, reasons

    def breakouts_before(self, day: str, *, inclusive: bool = False) -> int:
        """day 之前 20 个交易日的突破笔数（inclusive=True 时把 day 本身算进去，给"明天"用）。"""
        i = bisect_right(self.days, day) if inclusive else bisect_left(self.days, day)
        return sum(self.breakouts_by_day.get(d, 0) for d in self.days[max(0, i - GATE_LOOKBACK):i])

    def name_of(self, code: str) -> tuple[str, str]:
        info = self.symbols.get(code) or {}
        return info.get("ticker") or re.sub(r"\D", "", code), info.get("name") or code

    def day_index(self, day: str) -> int | None:
        i = bisect_left(self.days, day)
        return i if i < len(self.days) and self.days[i] == day else None


# ---------------------------------------------------------------- 每天收盘算一次的行情快照

def build_market_snapshot(market_cache, *, now: datetime | None = None) -> dict | None:
    """全市场那部分（要扫全市场排名，十几秒）只在收盘任务里算一次，结果存成一行 JSON；
    页面和邮件只读这行，不和看板抢行情库。和个人设置、持仓无关，两个账户共用。"""
    now = now or datetime.now(SHANGHAI)
    since = _shift(f"{now.year}-01-01", -45)  # 往前多带一个半月：年初的持仓可能是去年底入选的
    m = MarketSide(market_cache, since=since)
    if not m.today:
        return None
    today = m.today
    waiting, breakouts, episodes, backtest = [], [], [], {}
    for e in m.episodes:
        ticker, name = m.name_of(e["code"])
        episodes.append([ticker, e["signal_date"]])
        if e["status"] == "waiting" and e["bars_after"] < BREAKOUT_WINDOW:
            ok, strength, reasons = m.strength_ok(e["code"], today)
            waiting.append({"ticker": ticker, "name": name, "pivot": round(e["pivot"], 2),
                            "close": e.get("last_close"), "bars_after": e["bars_after"],
                            "signal_date": e["signal_date"], "contractions": e.get("contractions"),
                            "rs": strength.get("rs"), "high_ratio": strength.get("high_ratio"),
                            "ok": ok, "reasons": reasons})
        if e.get("entry_date") == today and e["status"] in {"bought", "locked"}:
            ok, _, reasons = m.strength_ok(e["code"], e.get("prev_date"))
            if e["status"] == "locked":
                reasons = ["一字涨停买不进"] + reasons
            g = m.bars.get(e["code"]) or []
            breakouts.append({"ticker": ticker, "name": name, "entry": round(e["entry"], 2) if e.get("entry") else None,
                              "close": g[-1]["c"] if g else None, "reasons": reasons})
        if e["status"] == "bought" and "exit_return" in e:
            if m.breakouts_before(e["entry_date"]) >= GATE_MIN_BREAKOUTS and m.strength_ok(e["code"], e["prev_date"])[0]:
                year = backtest.setdefault(e["entry_date"][:4], {"count": 0, "wins": 0, "sum_pct": 0.0})
                year["count"] += 1
                year["wins"] += e["exit_return"] > 0
                year["sum_pct"] += e["exit_return"] * 100
    return {
        "today": today, "computed_at": now.strftime("%Y-%m-%d %H:%M"),
        "days": [d for d in m.days if d >= since],
        "gate_tomorrow": m.breakouts_before(today, inclusive=True),
        "gate_today": m.breakouts_before(today),
        "waiting": waiting, "breakouts": breakouts, "episodes": episodes, "backtest": backtest,
    }


def refresh_market_snapshot(market_cache, *, now: datetime | None = None) -> dict | None:
    snapshot = build_market_snapshot(market_cache, now=now)
    if snapshot:
        market_cache.replace_vcp_plan_snapshot(snapshot["today"], snapshot)
    return snapshot


# ---------------------------------------------------------------- 组装（读快照 + 个人设置 + 持仓）

class _Days:
    def __init__(self, days: list[str]):
        self.days = days

    def index(self, day: str | None) -> int | None:
        if not day:
            return None
        i = bisect_left(self.days, day)
        return i if i < len(self.days) and self.days[i] == day else None


class VcpPlanService:
    def __init__(self, market_data, portfolio_store, plan_store):
        self.market_data = market_data
        self.portfolio_store = portfolio_store
        self.plan_store = plan_store

    def future_trading_days(self, after: str, count: int) -> list[str]:
        """after 之后的 count 个交易日。官方日历只覆盖到最近，不够的用"工作日去掉已知节假日"补。"""
        if count <= 0:
            return []
        known = sorted(d for d in self.market_data.market_cache.get_trading_calendar_dates() if d > after)
        holidays = set((self.market_data._cached_known_holidays() or {}).get("dates") or ())
        out = known[:count]
        cursor = datetime.strptime(out[-1] if out else after, "%Y-%m-%d").date()
        while len(out) < count:
            cursor += timedelta(days=1)
            text = cursor.isoformat()
            if cursor.weekday() < 5 and text not in holidays:
                out.append(text)
        return out

    def _nth_trading_day(self, days: _Days, start: str, n: int) -> str:
        """start 算第 1 天，第 n 个交易日是哪天。"""
        i = days.index(start)
        if i is None:
            return self.future_trading_days(start, n - 1)[-1] if n > 1 else start
        if i + n - 1 < len(days.days):
            return days.days[i + n - 1]
        return self.future_trading_days(days.days[-1], i + n - 1 - (len(days.days) - 1))[-1]

    def build(self, *, now: datetime | None = None, settings: dict | None = None) -> dict:
        now = now or datetime.now(SHANGHAI)
        settings = settings or get_settings(self.plan_store)
        snap = self.market_data.market_cache.get_latest_vcp_plan_snapshot()
        if not snap:
            return {"available": False, "settings": settings,
                    "reason": "还没有算过 VCP 计划。每天收盘任务跑完会自动算；刚上线的话等今天收盘后再看。"}
        days = _Days(snap["days"])
        amount = settings["trade_amount"]
        stop = settings["stop_pct"] / 100 if settings["stop_enabled"] else None
        today = snap["today"]
        tomorrow = self.future_trading_days(today, 1)[0]
        gate_open = snap["gate_tomorrow"] >= GATE_MIN_BREAKOUTS

        candidates, filtered_out = [], []
        for w in snap["waiting"]:
            shares = shares_for(amount, w["pivot"])
            left = BREAKOUT_WINDOW - w["bars_after"]
            item = {**w, "distance_pct": (w["pivot"] / w["close"] - 1) * 100 if w.get("close") else None,
                    "shares": shares, "amount": round(shares * w["pivot"]),
                    "stop_price": round(w["pivot"] * (1 - stop), 2) if stop else None,
                    "days_left": left, "last_buy_day": self.future_trading_days(today, left)[-1]}
            (candidates if w["ok"] else filtered_out).append(item)
        order = lambda x: (x["distance_pct"] is None, x["distance_pct"] or 0)  # noqa: E731
        candidates.sort(key=order)
        filtered_out.sort(key=order)

        sell_day = self._nth_trading_day(days, today, HOLD_DAYS)
        breakouts = []
        for b in snap["breakouts"]:
            reasons = (["当天暂停开新仓"] if snap["gate_today"] < GATE_MIN_BREAKOUTS else []) + b["reasons"]
            breakouts.append({**b, "ok": not reasons, "reasons": reasons, "sell_day": sell_day,
                              "return_pct": (b["close"] / b["entry"] - 1) * 100 if b.get("close") and b.get("entry") else None})
        breakouts.sort(key=lambda x: (not x["ok"], -(x["return_pct"] or 0)))

        matcher = _Matcher(snap["episodes"], days)
        holdings = self._holdings(matcher, days, today, tomorrow, stop)
        return {
            "available": True, "today": today, "tomorrow": tomorrow, "computed_at": snap.get("computed_at"),
            "generated_at": now.strftime("%Y-%m-%d %H:%M"), "settings": settings,
            "rules": {"hold_days": HOLD_DAYS, "gate_min": GATE_MIN_BREAKOUTS, "gate_lookback": GATE_LOOKBACK,
                      "window": BREAKOUT_WINDOW},
            "gate": {"count": snap["gate_tomorrow"], "open": gate_open, "min": GATE_MIN_BREAKOUTS},
            "candidates": candidates if gate_open else [],
            "paused_candidates": [] if gate_open else candidates,
            "filtered_out": filtered_out,
            "breakouts": breakouts,
            **holdings,
            "track": self._track(matcher, snap, now),
        }

    def _holdings(self, matcher: "_Matcher", days: _Days, today: str, tomorrow: str, stop: float | None) -> dict:
        portfolio = self.portfolio_store.get_portfolio()
        positions = [p for p in portfolio["positions"] if p["quantity"] > 0]
        tickers = [p["ticker"] for p in positions]
        facts = self.market_data.get_stock_research_market(tickers, include_history=False)["facts"] if tickers else {}
        open_dates = _episode_open_dates(portfolio, self.portfolio_store.get_opening_positions())
        rows, sell_tomorrow = [], []
        total_value = total_cost = day_pnl = 0.0
        missing = 0
        for p in positions:
            fact = facts.get(p["ticker"]) or {}
            close = fact.get("close")
            opened = open_dates.get(p["ticker"])
            is_vcp = matcher.match(p["ticker"], opened)
            day_no = sell_day = None
            if is_vcp:
                day_no = days.index(today) - days.index(opened) + 1
                sell_day = self._nth_trading_day(days, opened, HOLD_DAYS)
            value = close * p["quantity"] if close is not None else None
            pnl = (close - p["average_cost"]) * p["quantity"] if close is not None else None
            change = fact.get("change_pct")
            if value is None:
                missing += 1
            else:
                total_value += value
                total_cost += p["average_cost"] * p["quantity"]
                if opened == today:
                    day_pnl += pnl or 0
                elif change is not None:
                    day_pnl += value - value / (1 + change / 100)
            row = {
                "ticker": p["ticker"], "name": p["stock_name"], "quantity": p["quantity"], "cost": p["average_cost"],
                "close": close, "value": value, "pnl": pnl,
                "pnl_pct": (close / p["average_cost"] - 1) * 100 if close and p["average_cost"] else None,
                "change_pct": change, "opened": opened, "is_vcp": is_vcp, "day_no": day_no, "sell_day": sell_day,
                "stop_price": round(p["average_cost"] * (1 - stop), 2) if stop and is_vcp else None,
                "sell_note": None,
            }
            if is_vcp and sell_day and sell_day <= tomorrow:
                row["sell_note"] = "明天收盘卖" if sell_day == tomorrow else f"第 7 天是 {sell_day[5:]}，已过，明天卖"
                sell_tomorrow.append(row)
            rows.append(row)
        rows.sort(key=lambda r: (not r["is_vcp"], r["sell_day"] or "9999", r["ticker"]))
        year, month = today[:4], today[:7]
        active = [t for t in portfolio["trades"] if t["status"] == "active" and t.get("realized_pnl") is not None]
        return {
            "holdings": rows, "sell_tomorrow": sell_tomorrow,
            "account": {"value": total_value, "pnl": total_value - total_cost, "day_pnl": day_pnl,
                        "pnl_pct": (total_value / total_cost - 1) * 100 if total_cost else None,
                        "realized_month": sum(t["realized_pnl"] for t in active if t["trade_date"][:7] == month),
                        "realized_year": sum(t["realized_pnl"] for t in active if t["trade_date"][:4] == year),
                        "count": len(rows), "missing_price": missing},
        }

    def _track(self, matcher: "_Matcher", snap: dict, now: datetime) -> dict:
        """今年按 VCP 做完的几笔（实盘）对比回测同期（同一套规则、拿满 7 天）。"""
        year = snap["today"][:4]
        real = []
        for ep in self.portfolio_store.get_trade_episodes()["completed"]:
            if str(ep.get("close_date") or "").startswith(year) and matcher.match(ep["ticker"], ep.get("open_date")):
                real.append({**ep, "pnl_pct": ep["pnl"] / ep["buy_cost"] * 100 if ep.get("buy_cost") else None})
        pcts = [r["pnl_pct"] for r in real if r["pnl_pct"] is not None]
        back = snap["backtest"].get(year) or {"count": 0, "wins": 0, "sum_pct": 0.0}
        return {
            "year": year,
            "real": {"count": len(real), "wins": sum(1 for r in real if r["pnl"] > 0),
                     "pnl": sum(r["pnl"] for r in real), "avg_pct": sum(pcts) / len(pcts) if pcts else None},
            "backtest": {"count": back["count"], "wins": back["wins"],
                         "avg_pct": back["sum_pct"] / back["count"] if back["count"] else None},
        }


class _Matcher:
    """买入日在某次 VCP 入选后的 1～10 个交易日以内，就当它是按 VCP 买的。"""

    def __init__(self, episodes: list, days: _Days):
        self.days = days
        self.by_ticker: dict[str, list[int]] = {}
        for ticker, signal_date in episodes:
            i = days.index(signal_date)
            if i is not None:
                self.by_ticker.setdefault(ticker, []).append(i)

    def match(self, ticker: str, opened: str | None) -> bool:
        oi = self.days.index(opened)
        if oi is None:
            return False
        return any(1 <= oi - si <= BREAKOUT_WINDOW for si in self.by_ticker.get(ticker, ()))


def _episode_open_dates(portfolio: dict, openings: list[dict]) -> dict[str, str]:
    """每只还拿着的票，这一轮是哪天开始买的（从 0 股变成有仓的那天）。期初持仓从期初那天算起。"""
    trades = sorted((t for t in portfolio["trades"] if t["status"] == "active"
                     and t.get("position_effect") != "superseded_by_opening"),
                    key=lambda t: (t["occurred_at"], t["execution_id"]))
    qty: dict[str, int] = {}
    opened: dict[str, str] = {}
    for o in openings:
        if int(o.get("quantity") or 0) > 0:
            opened[o["ticker"]] = str(o["as_of_date"])
            qty[o["ticker"]] = int(o["quantity"])
    for t in trades:
        q = qty.get(t["ticker"], 0)
        if t["side"] == "buy":
            if q <= 0:
                opened[t["ticker"]] = t["trade_date"]
            qty[t["ticker"]] = q + t["quantity"]
        else:
            qty[t["ticker"]] = q - t["quantity"]
    return opened
