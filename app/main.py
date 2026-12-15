from __future__ import annotations

import asyncio
import hmac
import json
import os
import re
import secrets
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, quote, urlencode
from zoneinfo import ZoneInfo

import duckdb
from markupsafe import Markup, escape
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from .services.chart_annotation_store import ChartAnnotationStore
from .services.strategy_backtest import HORIZONS as STRATEGY_BACKTEST_HORIZONS, StrategyBacktest
from .services import vcp_mailer, vcp_plan
from .services import ibkr_sync
from .services.daily_close import DailyCloseRunner
from .services.us_market_data import UsMarketData, is_us_symbol
from .services import us_screening
from .services.database_backup import DatabaseBackupManager
from .services.favorites_store import FavoritesStore, STOCK_COLOR_PALETTE
from .services.market_data import MarketDataService
from .services.pdf_render import render_html_to_image, render_html_to_pdf
from .services.personal_data_manager import PersonalDataManager
from .services.plan_store import DailyPlanStore, FEATURE_ENABLED_KEYS, INTRADAY_ACTION_TONES
from .services.portfolio_store import PortfolioStore
from .services.stock_research_store import StockResearchStore


BASE_DIR = Path(__file__).resolve().parent

class RevalidatingStaticFiles(StaticFiles):
    """Static files sent with Cache-Control: no-cache, so the browser checks
    with the server (a cheap ETag 304 when nothing changed) on every page
    load instead of guessing how long its copy is fresh.

    base.html's ?v= only versions the entry files (app.css, main.js). The ES
    modules main.js imports (market-emotion.js and the rest) are loaded by
    plain URL, and with no cache header at all browsers kept old copies for
    days after a deploy. That is how the 连板晋级率 row stayed frozen on
    date switches in production while the server already had the fix."""

    def file_response(self, *args, **kwargs):
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "no-cache"
        return response


app = FastAPI(title="A 股市场情绪看板")
app.mount("/static", RevalidatingStaticFiles(directory=BASE_DIR / "static"), name="static")
templates = Jinja2Templates(directory=BASE_DIR / "templates")


def _money_filter(value, decimals: int = 2, signed: bool = False) -> str:
    """Comma-grouped thousands for PERSONAL account/ledger amounts (cost,
    market value, P&L, fees) -- the precise-figure convention this app uses
    for "your money", as opposed to the 万/亿 Chinese-unit rounding used for
    large MARKET-WIDE aggregates (封单资金, 龙虎榜净买入, etc — see
    MarketDataService._format_money/_money_text) where exact cents don't
    matter and a huge raw number would be harder to read, not easier.
    `signed` prepends "+" for a positive value (negative already renders its
    own "-" via the format spec) -- the same convention already used by
    hand ("+" if x > 0 else "") at every P&L site before this filter existed."""
    if value is None:
        return "—"
    sign = "+" if signed and value > 0 else ""
    return f"{sign}{value:,.{decimals}f}"


templates.env.filters["money"] = _money_filter

# 纪律与提醒: the hard numbers in a rule (止损 -3%, 9:30-9:35, EMA5,
# ¥8,000-10,000...) are what a glance needs to land on, so they get their own
# emphasis without the user marking anything up when writing the rule.
_RULE_KEY_PATTERN = re.compile(
    r"[+\-−]?\d+(?:\.\d+)?%"                       # -3%, +5%
    r"|\d{1,2}:\d{2}(?:\s*[-~～至]\s*\d{1,2}:\d{2})?"   # 9:30-9:35, 14:45
    r"|(?:EMA|MA)\d+"                                # EMA5, MA20
    r"|¥[\d,]+(?:\s*[-~～]\s*[\d,]+)?"             # ¥8,000-10,000
    r"|\d+\s*分钟"                                   # 20分钟
)


def _highlight_rule_filter(text: str) -> Markup:
    escaped = str(escape(text or ""))
    return Markup(_RULE_KEY_PATTERN.sub(lambda match: f'<em class="rule-key">{match.group(0)}</em>', escaped))


templates.env.filters["highlight_rule"] = _highlight_rule_filter
templates.env.globals["shanghai_tz"] = ZoneInfo("Asia/Shanghai")
templates.env.globals["us_eastern_tz"] = ZoneInfo("America/New_York")
# Multi-instance deployment (one process per household member, see
# feedback_market_cache_writes / project_multiuser_deployment_plan): every
# instance's OWN personal data (portfolio, dossiers, plans) lives under its
# own WARROOM_DATA_DIR; MARKET_CACHE_PATH/MARKET_CACHE_WRITABLE let several
# instances share one copy of the public market-data cache, with exactly one
# of them designated as the writer. Unset, all three default to today's
# single-instance behavior — one shared data/ dir, fully writable.
DATA_DIR = Path(os.environ.get("WARROOM_DATA_DIR", "") or (BASE_DIR.parent / "data"))
_market_cache_path_env = os.environ.get("MARKET_CACHE_PATH", "").strip()
MARKET_CACHE_WRITABLE = os.environ.get("MARKET_CACHE_WRITABLE", "true").strip().lower() != "false"

market_data = MarketDataService(
    DATA_DIR,
    market_cache_path=Path(_market_cache_path_env) if _market_cache_path_env else None,
    market_cache_writable=MARKET_CACHE_WRITABLE,
)
# 美股日线 (Alpaca) — only on an instance whose unit sets ALPACA_ENV_FILE.
us_market = UsMarketData(market_data.market_cache)
plan_store = DailyPlanStore(DATA_DIR / "market-emotion.duckdb")
portfolio_store = PortfolioStore(DATA_DIR / "market-emotion.duckdb")
stock_research_store = StockResearchStore(DATA_DIR / "market-emotion.duckdb")
favorites_store = FavoritesStore(DATA_DIR / "market-emotion.duckdb")
chart_annotation_store = ChartAnnotationStore(DATA_DIR / "market-emotion.duckdb")
database_backup = DatabaseBackupManager(
    DATA_DIR / "market-emotion.duckdb",
    DATA_DIR / "backups",
)
personal_data_manager = PersonalDataManager(
    DATA_DIR / "market-emotion.duckdb",
    DATA_DIR / "backups",
)
daily_close_runner = DailyCloseRunner(market_data, plan_store)
SHANGHAI = ZoneInfo("Asia/Shanghai")
# Used only to default the 补录美股成交 form's date picker -- Shanghai's
# current date (14 hours ahead of ET during standard time, 12 ahead of ET
# in summer) is routinely already "tomorrow" relative to where a US trade
# actually happened, since this app's user base is generally in North
# America when they trade US stocks. The US exchanges' own calendar runs on
# America/New_York, so that -- not Shanghai's wall clock -- is what a US
# backfill's date default should match.
US_EASTERN = ZoneInfo("America/New_York")
WEEKDAYS = "一二三四五六日"
FORM_TOKEN = secrets.token_urlsafe(32)
DAILY_CLOSE_TOKEN = os.environ.get("DAILY_CLOSE_TOKEN", "").strip()


def bootstrap_stock_research() -> None:
    """One-time/idempotent migration of current holdings into the research universe."""
    for position in portfolio_store.get_portfolio()["positions"]:
        stock_research_store.ensure_stock(
            ticker=position["ticker"], stock_name=position["stock_name"],
            thscode=position.get("thscode") or "", followed_date=position.get("opening_date") or None,
            start_reason="由当前持仓自动建立个股档案",
        )


@app.on_event("startup")
def run_startup_migrations() -> None:
    """Run production data migrations only when the web service actually starts."""
    bootstrap_stock_research()
    # 每日观察 and 临时记录 became one 个股记录 type; moves the old 每日观察
    # rows over once (with a database copy first, see the method).
    try:
        moved = stock_research_store.migrate_observations_to_records(DATA_DIR / "backups")
        if moved:
            print(f"[startup] 已把 {moved} 条每日观察合并进个股记录")
    except Exception as exc:
        print(f"[startup] 每日观察合并失败：{exc}")
    # A newer holiday year shipped in cn_market_holidays.py reaches this
    # instance's own table here (see ensure_known_holidays_current).
    try:
        if market_data.ensure_known_holidays_current():
            print(f"[startup] 节假日名单已更新至 {market_data.get_holiday_coverage()['max_known_date']}")
    except Exception as exc:
        print(f"[startup] 节假日名单自动更新失败：{exc}")


def require_daily_close_access(request: Request) -> None:
    """Protect maintenance endpoints without exposing credentials in URLs."""
    if DAILY_CLOSE_TOKEN:
        supplied = request.headers.get("x-daily-close-token", "")
        authorization = request.headers.get("authorization", "")
        if authorization.lower().startswith("bearer "):
            supplied = authorization[7:].strip()
        if not supplied or not hmac.compare_digest(supplied, DAILY_CLOSE_TOKEN):
            raise HTTPException(status_code=401, detail="日终任务凭据无效")
        return
    client_host = request.client.host if request.client else ""
    if client_host not in {"127.0.0.1", "::1", "localhost", "testclient"}:
        raise HTTPException(
            status_code=403,
            detail="未配置 DAILY_CLOSE_TOKEN 时只允许本机直接调用",
        )


DAILY_CLOSE_STEPS = (
    ("snapshot", "收盘定稿", "固化全市场红绿盘与涨跌停口径"),
    ("market_context", "特色数据", "刷新涨停池并保存题材强度"),
    ("market_sync", "行情同步", "增量更新本地日线并核验覆盖日期"),
    ("derived_metrics", "指标计算", "预计算趋势广度供页面直接读取"),
)


def get_daily_close_settings_view(trade_date: str | None = None) -> dict:
    state = daily_close_runner.status(trade_date)
    job = state.get("job")
    running = bool(state.get("running"))
    status = str((job or {}).get("status") or "idle")
    stage = str((job or {}).get("stage") or "prepare")
    status_labels = {
        "idle": "尚未执行",
        "running": "运行中",
        "pending": "等待日线",
        "complete": "结算完成",
        "failed": "执行失败",
        "skipped": "休市跳过",
        "not_ready": "尚未收盘",
    }
    stage_labels = {
        "prepare": "等待执行",
        "guard": "交易时段检查",
        "snapshot": "正在保存收盘定稿",
        "market_context": "正在刷新特色数据",
        "market_sync": "正在同步本地行情",
        "derived_metrics": "正在计算趋势指标",
        "complete": "当日结算已经完成",
    }
    if running and status != "running":
        status = "running"
        stage = "prepare"
    if (job or {}).get("status") == "pending":
        stage_labels[stage] = "等待远端日线发布"
    elif (job or {}).get("status") == "failed":
        stage_labels[stage] = f"{stage_labels.get(stage, '结算任务')}未完成"
    elif (job or {}).get("status") == "skipped":
        stage_labels[stage] = "今天不是交易日，任务已跳过"
    elif (job or {}).get("status") == "not_ready":
        stage_labels[stage] = "当前尚未进入收盘定稿时间"

    stage_notes = {
        "idle": "交易日收盘后可手动执行，也可以交给定时任务自动完成。",
        "running": "任务正在后台按顺序执行，页面会自动更新状态。",
        "pending": "正式快照已经保留；等远端日线发布后重新执行即可。",
        "complete": "快照、行情日线和派生指标已经形成当日正式版本。",
        "failed": "已保留完成的阶段，查看下方原因后可以安全重试。",
        "skipped": "非交易日不会请求快照或写入行情数据。",
        "not_ready": "上海时间 15:10 后才能生成当日正式版本。",
    }
    order = [item[0] for item in DAILY_CLOSE_STEPS]
    current_index = order.index(stage) if stage in order else -1
    steps = []
    for index, (key, label, note) in enumerate(DAILY_CLOSE_STEPS):
        if (job or {}).get("status") == "complete":
            step_state = "done"
        elif index < current_index:
            step_state = "done"
        elif index == current_index:
            step_state = "error" if (job or {}).get("status") == "failed" else "current"
        else:
            step_state = "pending"
        steps.append({"key": key, "label": label, "note": note, "state": step_state})
    return {
        "job": job,
        "running": running,
        "status_label": status_labels.get(status, "状态未知"),
        "stage_label": stage_labels.get(stage, "等待执行"),
        "stage_note": stage_notes.get(status, stage_notes["idle"]),
        "steps": steps,
    }


def get_today_status(now: datetime | None = None) -> dict:
    now = now or datetime.now(SHANGHAI)
    current_time = now.time()
    if not market_data.is_trading_weekday(now.strftime("%Y-%m-%d")):
        phase, phase_code, phase_note = "休市", "REVIEW MODE", "适合复盘与准备下一交易日计划"
    elif current_time < time(8, 30):
        phase, phase_code, phase_note = "夜间复盘", "REVIEW WINDOW", "继续完善上一交易日档案，08:30进入盘前准备"
    elif current_time < time(9, 15):
        phase, phase_code, phase_note = "盘前准备", "PRE-MARKET", "确认市场状态、持仓处理与今日计划"
    elif current_time < time(11, 30):
        phase, phase_code, phase_note = "上午交易", "MORNING SESSION", "只执行计划内操作并记录决策"
    elif current_time < time(13, 0):
        phase, phase_code, phase_note = "午间复核", "MIDDAY REVIEW", "复核上午执行情况，不做冲动决策"
    elif current_time < time(15, 0):
        phase, phase_code, phase_note = "下午交易", "AFTERNOON SESSION", "处理计划内动作并控制新增风险"
    else:
        phase, phase_code, phase_note = "盘后复盘", "POST-MARKET", "记录执行结果并形成下一交易日计划"
    return {
        "date": now.strftime("%Y-%m-%d"),
        "date_cn": now.strftime("%Y年%m月%d日"),
        "weekday": f"星期{WEEKDAYS[now.weekday()]}",
        "phase": phase,
        "phase_code": phase_code,
        "phase_note": phase_note,
    }


def render_dashboard(
    request: Request, date: Optional[str], q: str, board: str, theme: str, refresh: bool
):
    view = market_data.get_dashboard(
        requested_date=date,
        query=q.strip(),
        board_filter=board,
        theme_filter=theme.strip(),
        refresh=refresh,
    )
    if not view.get("fatal_error"):
        dates = list(view.get("available_dates") or [])
        selected_date = view.get("selected_date")
        try:
            index = dates.index(selected_date)
        except ValueError:
            index = 0
        view["date_nav"] = {
            "older_date": dates[index + 1] if index + 1 < len(dates) else None,
            "newer_date": dates[index - 1] if index > 0 else None,
        }
    return templates.TemplateResponse(
        request=request,
        name="partials/dashboard.html",
        context={"view": view},
    )


def get_today_overview_view(refresh: bool = False) -> dict:
    """Return the decision view for Today Overview.

    Before the market opens, today's empty shell is not useful for decision support,
    so the overview compares the latest two completed sessions instead. The detailed
    market-emotion page keeps its current-session behavior.
    """
    view = market_data.get_dashboard(refresh=refresh)
    if not view.get("fatal_error"):
        session = view.get("session", {})
        selected = view.get("emotion", {}).get("selected", {})
        previous = view.get("emotion", {}).get("previous", {})
        if (
            session.get("phase") == "pre_market"
            and not selected.get("available")
            and previous.get("available")
            and previous.get("date")
        ):
            fallback_date = previous["date"]
            # previous["date"] comes from whatever's actually present in the
            # LOCAL 涨停池 cache, not the official trading calendar — a
            # trading day whose snapshot was never captured (no daily-close
            # ran, no manual refresh before the next session opened) is
            # invisible to that lookup and gets silently skipped over
            # entirely, landing here on an even older pair of dates with
            # nothing to say a session is missing. session["previous_trade_date"]
            # IS calendar-derived, so a mismatch here means exactly that gap
            # — surfaced as a warning rather than letting the page quietly
            # look like fallback_date is "the latest".
            expected_previous_date = session.get("previous_trade_date")
            view = market_data.get_dashboard(requested_date=fallback_date)
            if expected_previous_date and fallback_date != expected_previous_date:
                view.setdefault("warnings", []).append(
                    f"{expected_previous_date} 是交易日，但当日数据尚未同步，当前展示的是 {fallback_date} 的对照数据，刷新可尝试补齐"
                )
        # The previous session's 复盘 may have left a note for exactly this
        # session ("给下一交易日的提醒") — it's reference material the review
        # form itself says won't auto-become a plan, so it only ever shows up
        # here if it was actually written; nothing to show is the common case.
        # NOT session["previous_trade_date"]: that's the trading day before
        # session["today"] (the REAL calendar date), which on a non-trading
        # "today" (weekend/holiday) collapses to the same date already being
        # shown as "selected" — off by one session from what this page is
        # actually displaying. emotion.previous.date is anchored to the
        # DISPLAYED date instead, so it stays correct in both cases.
        previous_trade_date = view.get("emotion", {}).get("previous", {}).get("date")
        if previous_trade_date:
            next_day_note = plan_store.get_session_review(previous_trade_date)["next_day_note"]
            if next_day_note:
                view["next_day_reminder"] = {"date": previous_trade_date, "note": next_day_note}
    return view


LIVE_TREND_PHASES = {"morning", "midday", "afternoon", "closing", "post_market"}


def attach_market_structure(view: dict, refresh: bool = False) -> dict:
    """Attach the trend view (live intraday estimate or last settled session) and
    compact mainline summary. refresh mirrors 市场情绪's own 刷新 button —
    bypasses the shared live snapshot cache (see MarketDataService._get_live_snapshot)
    so both pages have the same ability to force fresh data, not just whichever
    one happens to have a refresh button."""
    if view.get("fatal_error"):
        return view
    session = view.get("session") or {}
    selected_date = str(view.get("selected_date") or "")
    is_live_eligible = bool(
        selected_date and selected_date == session.get("today") and session.get("phase") in LIVE_TREND_PHASES
    )
    trend = view.get("trend_breadth") or {}
    if is_live_eligible:
        # Local daily_bars taking over the moment daily-close has actually
        # settled today (not just once the clock passes into post_market,
        # which LIVE_TREND_PHASES alone can't tell apart from "daily-close
        # hasn't finished yet") — the settled figure is the same official,
        # fully-reconciled number every OTHER date on this page already
        # shows, strictly more trustworthy than a snapshot-based estimate,
        # so once it exists there's no reason left to keep recomputing the
        # live approximation just because it's still the same calendar day.
        settled = market_data.get_trend_breadth(selected_date, refresh=refresh)
        if settled.get("available"):
            trend = settled
        elif refresh or not trend.get("is_live") or str(trend.get("date")) != selected_date:
            previous_trade_date = str(session.get("previous_trade_date") or "")
            trend = (
                market_data.get_live_trend_breadth(selected_date, previous_trade_date, refresh=refresh)
                if previous_trade_date else {"available": False}
            )
        is_live_eligible = bool(trend.get("available"))
    if not is_live_eligible:
        selected = view.get("emotion", {}).get("selected", {})
        previous = view.get("emotion", {}).get("previous", {})
        anchor = selected if selected.get("available") else previous
        anchor_date = str(anchor.get("date") or selected_date or "")
        if anchor_date and (refresh or not trend.get("available") or trend.get("is_live") or str(trend.get("date")) != anchor_date):
            trend = market_data.get_trend_breadth(anchor_date, refresh=refresh)
    view["trend_breadth"] = trend or {"available": False}

    trend = view["trend_breadth"]
    strength = view.get("theme_strength") or {"available": False, "themes": []}
    windows = {int(item.get("days") or 0): item for item in trend.get("windows", [])}
    ma_rows = {int(item.get("days") or 0): item for item in trend.get("ma_rows", [])}
    view["structure_summary"] = {
        "available": bool(trend.get("available") or strength.get("available")),
        "date": trend.get("date") or selected_date,
        "trend_is_live": bool(trend.get("is_live")),
        "trend_available": bool(trend.get("available")),
        "trend_label": trend.get("state_label") or "趋势待确认",
        "trend_tone": trend.get("state_tone") or "neutral",
        "high_50": (windows.get(50) or {}).get("high"),
        "low_50": (windows.get(50) or {}).get("low"),
        "ma20_percent": (ma_rows.get(20) or {}).get("percent"),
        "turnover_ratio": trend.get("turnover_ratio"),
        "turnover_text": trend.get("turnover_text"),
        "turnover_change_pct": trend.get("turnover_change_pct"),
        "theme_available": bool(strength.get("available")),
        "theme_label": strength.get("state_label") or "主线待确认",
        "theme_tone": strength.get("state_tone") or "neutral",
        "leading_name": strength.get("leading_name") or "—",
        "active_count": strength.get("active_count"),
        "persistent_count": strength.get("persistent_count"),
        "themes": list(strength.get("themes") or [])[:3],
    }
    return view


def get_mainlines_default_date() -> str:
    """Land on today when it's a trading session, so the page's own identity is
    "today" and any substitution of an earlier session's data can be explained
    on that page, instead of silently becoming a different day with no notice."""
    session, _ = market_data._market_session([])
    if session["is_trading_day"]:
        return session["today"]
    return get_planning_context()["review_date"]


def get_mainlines_view(requested_date: str | None = None, refresh: bool = False) -> dict:
    selected_date = requested_date or get_planning_context()["review_date"]
    view = market_data.get_dashboard(requested_date=selected_date, refresh=refresh)
    attach_market_structure(view, refresh)
    if view.get("fatal_error"):
        return view
    dates = list(view.get("available_dates") or [])
    selected_date = view.get("selected_date")
    try:
        index = dates.index(selected_date)
    except ValueError:
        index = 0
    view["structure_nav"] = {
        "older_date": dates[index + 1] if index + 1 < len(dates) else None,
        "newer_date": dates[index - 1] if index > 0 else None,
        "date_options": dates,
    }
    # Anchored to the same day the theme cards show (they fall back to the
    # last session before today's pool exists), so 热股 counts on a card and
    # the list below always describe one day.
    strength = view.get("theme_strength") or {}
    hot_date = str(strength.get("date") or "") if strength.get("available") else str(selected_date or "")
    view["hot_stocks"] = market_data.get_hot_stock_attention(hot_date, strength)
    return view


def get_today_market_context_view(refresh: bool = False) -> dict:
    """Load live emotion, structure summary anchored to the exact same date
    (今天, whenever today's a trading session and has live/settled data —
    otherwise the last real session) that get_today_overview_view already
    resolved above for 情绪对照. There's no separate 题材主线-specific date
    concept for this embedded homepage card anymore — it used to anchor to
    交易日计划's own "last completed review session" instead (lagging a
    full day behind 情绪对照 for the entire trading session, not just
    pre-market), which also meant an entirely separate get_dashboard()
    fetch for most of the day. attach_market_structure already has its own
    live-vs-settled logic (session phase + selected_date == today), so
    running it directly on `view` gives 题材主线摘要 the same live-during-
    market-hours behavior 情绪对照 has, for free, with no second fetch."""
    view = get_today_overview_view(refresh=refresh)
    if view.get("fatal_error"):
        return view
    attach_market_structure(view, refresh)
    return view


def _weekday_session_after(date_text: str) -> str:
    """Weekend- AND known-holiday-aware "next session", for dates beyond
    what the (backward-only) official trading calendar covers — see
    market_data.next_trading_weekday for why this can't just check the
    calendar directly."""
    return market_data.next_trading_weekday(date_text)


def _weekday_session_before(date_text: str) -> str:
    return market_data.previous_trading_weekday(date_text)


def _is_beyond_known_holiday_coverage(date_text: str) -> bool:
    """True if a date this page is relying on sits past the bundled holiday
    table's known range — the weekend-only fallback is the best available
    guess there, and this flag is what turns that into a visible "请到系统
    设置同步节假日名单" warning instead of a silent wrong guess."""
    max_known_date = market_data.get_holiday_coverage()["max_known_date"]
    return bool(max_known_date and date_text > max_known_date)


def get_planning_context(now: datetime | None = None, selected_date: str | None = None) -> dict:
    """Resolve the completed review session and its next execution session."""
    now = now or datetime.now(SHANGHAI)
    today = now.strftime("%Y-%m-%d")
    calendar_dates, calendar_error = market_data._load_calendar_dates()
    dates = sorted(set(calendar_dates))
    # Same staleness trap MarketDataService._market_session already guards
    # against, but this is a separate call site reading the same cache: it's
    # only refreshed by daily-close, so right after a migration/restart (or
    # if that job's own calendar refresh silently failed) it can lag several
    # days behind. A non-empty-but-incomplete `dates` would otherwise be
    # trusted as if it covered today, silently excluding today (and any
    # other day past the last-refreshed date) from every completed/upcoming
    # session calculation below — active_review_date, active_plan_date,
    # review_date, nearby_dates, and the ?selected_date= validation all read
    # `dates` directly. Only trust it as complete when it actually reaches
    # today; otherwise backfill the missing tail with the same weekday/
    # known-holiday fallback used when there's no calendar data at all.
    if dates and today > dates[-1]:
        cursor = datetime.strptime(dates[-1], "%Y-%m-%d") + timedelta(days=1)
        today_dt = datetime.strptime(today, "%Y-%m-%d")
        while cursor <= today_dt:
            candidate = cursor.strftime("%Y-%m-%d")
            if market_data.is_trading_weekday(candidate):
                dates.append(candidate)
            cursor += timedelta(days=1)
    today_is_session = today in dates if dates else market_data.is_trading_weekday(today)
    # Same "clock is just a fallback" rule as get_archive_context: a completed
    # review advances past today immediately, without waiting for 15:10.
    today_review_completed = plan_store.get_session_activity_index().get(today, {}).get("review_status") == "completed"
    today_completed = today_is_session and (
        now.time().replace(tzinfo=None) >= time(15, 10) or today_review_completed
    )

    completed = [value for value in dates if value < today or (value == today and today_completed)]
    active_review_date = completed[-1] if completed else _weekday_session_before(today)
    upcoming = [value for value in dates if value > active_review_date]
    active_plan_date = upcoming[0] if upcoming else _weekday_session_after(active_review_date)

    if selected_date:
        selected_date = DailyPlanStore.validate_date(selected_date)
        if dates and selected_date not in dates:
            raise ValueError("请选择交易日查看计划")
        if not dates and not market_data.is_trading_weekday(selected_date):
            raise ValueError("请选择交易日查看计划")
    plan_date = selected_date or active_plan_date
    previous_sessions = [value for value in dates if value < plan_date]
    next_sessions = [value for value in dates if value > plan_date]
    review_date = previous_sessions[-1] if previous_sessions else _weekday_session_before(plan_date)
    previous_date = previous_sessions[-1] if previous_sessions else None
    next_date = next_sessions[0] if next_sessions else None

    plan_index = plan_store.get_plan_index()
    nearby_dates: list[str] = []
    if plan_date in dates:
        index = dates.index(plan_date)
        start = max(0, min(index - 3, len(dates) - 7))
        nearby_dates = dates[start : start + 7]
    elif not dates:
        nearby_dates = [plan_date]

    def plan_status(value: str) -> str:
        stored = plan_index.get(value)
        if not stored:
            return "无计划"
        return "已发布" if stored.get("status") == "published" else "草稿"

    date_options = []
    for value in reversed(dates):
        weekday = WEEKDAYS[datetime.strptime(value, "%Y-%m-%d").weekday()]
        suffix = plan_status(value)
        date_options.append({"date": value, "label": f"{value} · 周{weekday} · {suffix}"})

    return {
        "review_date": review_date,
        "plan_date": plan_date,
        "active_review_date": active_review_date,
        "active_plan_date": active_plan_date,
        "previous_date": previous_date,
        "next_date": next_date,
        "is_current_plan": plan_date == active_plan_date,
        "is_historical": plan_date < active_plan_date,
        "is_future": plan_date > active_plan_date,
        "is_editable": plan_date == active_plan_date,
        "selected_weekday": f"星期{WEEKDAYS[datetime.strptime(plan_date, '%Y-%m-%d').weekday()]}",
        "selected_status": "历史计划" if plan_date < active_plan_date and plan_index.get(plan_date) else plan_status(plan_date),
        "nearby_dates": [
            {"date": value, "status": plan_status(value), "selected": value == plan_date}
            for value in nearby_dates
        ],
        "date_options": date_options,
        "today_is_session": today_is_session,
        "calendar_source": "同花顺交易日历" if dates else "工作日降级规则",
        "calendar_error": calendar_error,
        "holiday_coverage_stale": _is_beyond_known_holiday_coverage(active_plan_date),
    }


def get_review_intraday_date(planning: dict, now: datetime | None = None) -> str:
    """Resolve the execution session whose journal belongs in Review & Plan."""
    today = (now or datetime.now(SHANGHAI)).strftime("%Y-%m-%d")
    if planning.get("is_historical"):
        return str(planning["plan_date"])
    if str(planning["plan_date"]) <= today:
        return str(planning["plan_date"])
    return str(planning["review_date"])


def get_archive_context(
    now: datetime | None = None, selected_date: str | None = None, *, advance_on_review_complete: bool = True
) -> dict:
    """Resolve one self-contained trading-day dossier without cross-day ownership."""
    now = now or datetime.now(SHANGHAI)
    today = now.strftime("%Y-%m-%d")
    calendar_dates, calendar_error = market_data._load_calendar_dates()
    dates = sorted(set(calendar_dates))
    # Same staleness backfill as get_planning_context — see its comment for
    # the full reasoning. This function has its own, narrower version of the
    # same idea below (next_calendar_candidate, a single weekday step past
    # dates[-1]), but that only covers being exactly one session behind; a
    # calendar stale by several sessions (the actual production case: stuck
    # on a Friday while today was the following Monday) left last_completed
    # stuck in the past even once archive_date itself had correctly moved
    # forward via active_plan_date/active_plan_published below — so
    # is_review_available (archive_date <= last_completed) came out False
    # for an already-closed, already-reviewable session, silently hiding the
    # review prompt in favor of a "still planning" reminder instead.
    if dates and today > dates[-1]:
        cursor = datetime.strptime(dates[-1], "%Y-%m-%d") + timedelta(days=1)
        today_dt = datetime.strptime(today, "%Y-%m-%d")
        while cursor <= today_dt:
            candidate = cursor.strftime("%Y-%m-%d")
            if market_data.is_trading_weekday(candidate):
                dates.append(candidate)
            cursor += timedelta(days=1)
    next_calendar_candidate = _weekday_session_after(dates[-1]) if dates else today
    today_is_session = (today in dates or today == next_calendar_candidate) if dates else market_data.is_trading_weekday(today)
    plan_index = plan_store.get_plan_index()
    activity_index = plan_store.get_session_activity_index()
    # The clock is only a fallback for when nothing has happened yet — if
    # today's plan is already published or today's review already marked
    # complete, don't make the page wait for 08:30 / 15:10 to catch up.
    today_review_completed = activity_index.get(today, {}).get("review_status") == "completed"
    today_completed = today_is_session and (
        now.time().replace(tzinfo=None) >= time(15, 10) or today_review_completed
    )
    completed_dates = [value for value in dates if value < today or (value == today and today_completed)]
    if today_completed and today not in completed_dates:
        completed_dates.append(today)
    last_completed = completed_dates[-1] if completed_dates else _weekday_session_before(today)
    # A completed review keeps the default view advanced past its session
    # indefinitely — Friday evening, all weekend, right up to Monday — not
    # just for as long as "today" still literally refers to that date. Once
    # the calendar rolls into Saturday, checking today_review_completed alone
    # would look up a weekend date with no review at all and silently forget
    # that Friday's was actually done, dragging the page back to Friday.
    last_completed_review_completed = activity_index.get(last_completed, {}).get("review_status") == "completed"
    upcoming_after_close = [value for value in dates if value > last_completed]
    active_plan_date = upcoming_after_close[0] if upcoming_after_close else _weekday_session_after(last_completed)
    # Same "don't require literal calendar today" fix as the review check
    # above, for the same reason: publishing Monday's plan over the weekend
    # should be visible over the weekend, not only once "today" finally
    # becomes Monday — plan_index.get(today, ...) would look up Saturday's
    # (nonexistent) plan and never see it.
    active_plan_published = plan_index.get(active_plan_date, {}).get("status") == "published"
    # Same-day rollover (today_is_session past 08:30) and cross-day rollover
    # (a future active_plan_date published early, possibly over a weekend)
    # are kept as separate conditions rather than merged into one flag —
    # they resolve to different target dates. Collapsing them and always
    # landing on active_plan_date would, e.g., push a post-close-but-review-
    # pending today straight into tomorrow the moment 08:30 passed, which is
    # exactly the "stays put and opens review" case this must not disturb.
    same_day_rollover = today_is_session and now.time().replace(tzinfo=None) >= time(8, 30)
    rollover_ready = same_day_rollover or active_plan_published
    # Only an explicitly completed review jumps the default view past today —
    # the clock alone (today_completed) crossing 15:10 just opens up review
    # for today in place, same as before; it doesn't auto-advance the page.
    #
    # advance_on_review_complete is False for 今日总览 specifically: that page
    # is "what does today look like right now", and jumping it into a session
    # that hasn't started yet (no plan, hours before its own 08:30) just
    # because the PRIOR session's review is done would show an empty shell for
    # a day that isn't actually happening yet. 交易日档案 (the default) is a
    # dossier/workflow view instead, where moving on to plan the next session
    # right after finishing the last one's review is exactly the point.
    default_date = (
        active_plan_date if (advance_on_review_complete and last_completed_review_completed)
        else today if same_day_rollover
        else active_plan_date if active_plan_published
        else last_completed
    )
    next_calendar_candidate = _weekday_session_after(dates[-1] if dates else last_completed)

    if selected_date:
        selected_date = DailyPlanStore.validate_date(selected_date)
        # A session beyond active_plan_date hasn't opened for planning yet —
        # reject it outright rather than just hiding the UI paths that would
        # otherwise lead there (the › arrow, the date dropdown), so a
        # hand-typed ?date= can't reach it either.
        if selected_date > active_plan_date:
            raise ValueError("该交易日尚未进入计划编制窗口，暂时无法查看")
        if dates and selected_date not in dates and selected_date != active_plan_date:
            raise ValueError("请选择交易日查看档案")
        if not dates and not market_data.is_trading_weekday(selected_date):
            raise ValueError("请选择交易日查看档案")
    archive_date = selected_date or default_date
    prior = [value for value in dates if value < archive_date]
    navigation_dates = sorted(set(dates + [next_calendar_candidate, _weekday_session_after(last_completed)]))
    # Forward navigation (both the › arrow and the "下一交易日：制定 X 计划"
    # prompt) must never go past active_plan_date — anything beyond it is a
    # session that hasn't opened for planning yet, so landing there shows
    # nothing but a read-only "尚未进入该交易日的计划编制窗口" placeholder.
    # Letting the arrow reach it anyway (previously justified as "harmless
    # generic browsing") isn't actually browsing anything — there's no
    # content to view yet, so allowing the click at all was the bug, not
    # just the promotional copy on the plan button.
    following = [value for value in navigation_dates if archive_date < value <= active_plan_date]
    previous_date = prior[-1] if prior else None
    next_date = following[0] if following else None
    next_plan_date = next_date

    def archive_status(value: str) -> str:
        plan = plan_index.get(value)
        review_status = activity_index.get(value, {}).get("review_status", "pending")
        if review_status == "completed":
            return "复盘完成"
        if review_status == "skipped":
            return "已跳过"
        if review_status == "draft":
            return "复盘草稿"
        if plan:
            return "计划已发布" if plan.get("status") == "published" else "计划草稿"
        return "无计划"

    nearby_dates: list[str] = []
    if archive_date in dates:
        index = dates.index(archive_date)
        start = max(0, min(index - 3, len(dates) - 7))
        nearby_dates = dates[start : start + 7]
    else:
        nearby_dates = sorted(set(dates[-6:] + [archive_date]))
    date_options = []
    # Same boundary as the forward-navigation fix above: this dropdown must
    # not offer a session that hasn't opened for planning yet either — only
    # active_plan_date itself (which may not literally be in `dates` yet,
    # e.g. right after today's own session just concluded) gets added on
    # top of the real calendar, not next_calendar_candidate.
    option_dates = sorted(set(dates[-260:] + [active_plan_date]))
    for value in reversed(option_dates):
        weekday = WEEKDAYS[datetime.strptime(value, "%Y-%m-%d").weekday()]
        date_options.append({"date": value, "label": f"{value} · 周{weekday} · {archive_status(value)}"})

    return {
        "archive_date": archive_date,
        "today": today,
        "previous_date": previous_date,
        "next_date": next_date,
        "next_plan_date": next_plan_date,
        "last_completed_date": last_completed,
        "decision_baseline_date": last_completed,
        "active_plan_date": active_plan_date,
        "rollover_time": "08:30",
        "rollover_pending": bool(today_is_session and not rollover_ready),
        "is_current_archive": archive_date == default_date,
        "is_future": archive_date > today,
        "is_historical": archive_date < today,
        "is_plan_editable": archive_date == active_plan_date,
        "is_review_available": archive_date <= last_completed,
        "is_live_session": archive_date == today and today_is_session and not today_completed,
        "selected_weekday": f"星期{WEEKDAYS[datetime.strptime(archive_date, '%Y-%m-%d').weekday()]}",
        "selected_status": archive_status(archive_date),
        "nearby_dates": [
            {"date": value, "status": archive_status(value), "selected": value == archive_date}
            for value in nearby_dates
        ],
        "date_options": date_options,
        "calendar_source": "同花顺交易日历" if dates else "工作日降级规则",
        "calendar_error": calendar_error,
        "holiday_coverage_stale": _is_beyond_known_holiday_coverage(active_plan_date),
    }


def get_open_work_items(now: datetime | None = None) -> dict:
    """Build a non-blocking backlog from dates that contain actual user activity."""
    now = now or datetime.now(SHANGHAI)
    archive = get_archive_context(now)
    planning = get_planning_context(now)
    activity = plan_store.get_session_activity_index()
    plan_index = plan_store.get_plan_index()
    items = []
    for date_value in sorted(activity, reverse=True):
        row = activity[date_value]
        if date_value > archive["last_completed_date"]:
            continue
        if row.get("review_status", "pending") in {"pending", "draft"} and (
            row.get("plan_count", 0) or row.get("event_count", 0)
        ):
            items.append({
                "kind": "review",
                "trade_date": date_value,
                "title": "盘后复盘待完成" if row.get("review_status") != "draft" else "盘后复盘草稿待完成",
                "detail": f"{row.get('event_count', 0)} 条盘中记录可作为复盘依据",
                "url": f"/review-plan?date={date_value}#session-review-panel",
                "action": "补做复盘",
            })
    active_plan_date = planning.get("active_plan_date") or planning["plan_date"]
    if not plan_index.get(active_plan_date):
        items.insert(0, {
            "kind": "plan",
            "trade_date": active_plan_date,
            "title": "交易计划尚未制定",
            "detail": "不会沿用旧计划，可制定计划或明确空仓",
            "url": f"/review-plan?date={active_plan_date}#daily-plan-panel",
            "action": "制定计划",
        })
    # Every item: the strip pages through them (work-backlog-carousel.js),
    # so the count in its heading and the cards you can reach agree. Ones
    # the user closed stay out (see plan_store.dismiss_work_items).
    dismissed = plan_store.get_dismissed_work_item_keys()
    for item in items:
        item["key"] = f"{item['kind']}:{item['trade_date']}"
    items = [item for item in items if item["key"] not in dismissed]
    return {"items": items, "count": len(items), "has_items": bool(items), "form_token": FORM_TOKEN}


@app.post("/work-items/dismiss")
async def dismiss_work_items(request: Request):
    """× on a 未完成事项 card, or 全部忽略 (keys comma-separated)."""
    form = await read_local_form(request)
    try:
        dismissed = plan_store.dismiss_work_items(form.get("keys", "").split(","))
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    return JSONResponse({"ok": True, "dismissed": dismissed, "remaining": get_open_work_items()["count"]})


def render_dismissed_work_items_settings(request: Request, message: str | None = None):
    return templates.TemplateResponse(
        request=request,
        name="partials/dismissed_work_items_settings.html",
        context={
            "dismissed_work_items_count": len(plan_store.get_dismissed_work_item_keys()),
            "form_token": FORM_TOKEN,
            "dismissed_work_items_message": message,
        },
    )


@app.post("/settings/work-items/restore", response_class=HTMLResponse)
async def settings_restore_work_items(request: Request):
    await read_local_form(request)
    restored = plan_store.restore_dismissed_work_items()
    return render_dismissed_work_items_settings(request, f"已恢复 {restored} 项提醒" if restored else "没有需要恢复的提醒")


def ensure_editable_plan_date(request: Request, trade_date: str) -> None:
    if request.url.path.startswith("/review-plan") and trade_date != get_planning_context()["active_plan_date"]:
        raise ValueError("历史计划为只读状态，不能直接修改")


async def read_local_form(request: Request) -> dict[str, str]:
    content_type = request.headers.get("content-type", "")
    if not content_type.startswith("application/x-www-form-urlencoded"):
        raise HTTPException(status_code=415, detail="仅接受网页表单提交")
    body = await request.body()
    if len(body) > 65_536:
        raise HTTPException(status_code=413, detail="表单内容过大")
    try:
        parsed = parse_qs(body.decode("utf-8"), keep_blank_values=True, max_num_fields=40)
    except (UnicodeDecodeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="表单内容无法解析") from exc
    form = {key: values[-1] if values else "" for key, values in parsed.items()}
    if not hmac.compare_digest(form.get("form_token", ""), FORM_TOKEN):
        raise HTTPException(status_code=403, detail="表单已失效，请刷新页面后重试")
    return form


def render_plan_panel(request: Request, trade_date: str, error: str | None = None):
    daily_plan = get_daily_plan_view(trade_date)
    planning = get_planning_context()
    if not daily_plan["plan_saved"] and trade_date == planning["plan_date"]:
        daily_plan["review_date"] = planning["review_date"]
        next_day_note = plan_store.get_session_review(planning["review_date"])["next_day_note"]
        if next_day_note:
            daily_plan["next_day_reminder"] = next_day_note
    return templates.TemplateResponse(
        request=request,
        name="partials/daily_plan.html",
        context={
            "daily_plan": daily_plan,
            "form_token": FORM_TOKEN,
            "form_error": error,
            "plan_oob": False,
        },
    )


def plan_mutation_response(request: Request, trade_date: str, error: str | None = None):
    if request.headers.get("hx-request", "").lower() == "true":
        response = render_plan_panel(request, trade_date, error)
        if not error and request.url.path.startswith("/review-plan"):
            response.headers["HX-Refresh"] = "true"
        return response
    if error:
        raise HTTPException(status_code=422, detail=error)
    return RedirectResponse(url="/review-plan#daily-plan-panel", status_code=303)


def get_daily_plan_view(trade_date: str) -> dict:
    daily_plan = plan_store.get_daily_plan(trade_date)
    tracked = {
        item["ticker"]: item["tracking_status"]
        for item in stock_research_store.get_pool(status="all")
    }
    for item in daily_plan["items"]:
        item["tracking_status"] = tracked.get(str(item.get("ticker") or ""))
        item["is_long_term_tracked"] = bool(item["tracking_status"] and item["tracking_status"] != "archived")
    return daily_plan


def ensure_research_stock_active(
    *, ticker: str, stock_name: str, thscode: str = "", theme: str = "",
    followed_date: str, start_reason: str,
) -> None:
    """Create, refresh, or reactivate a dossier after an explicit long-lived event."""
    ticker = StockResearchStore.normalize_ticker(ticker)
    dossier = stock_research_store.get_dossier(ticker)
    if dossier and dossier["tracking_status"] == "archived":
        stock_research_store.change_status(
            ticker=ticker, status="tracking", reason=start_reason, change_date=followed_date,
        )
    stock_research_store.ensure_stock(
        ticker=ticker, stock_name=stock_name, thscode=thscode, theme=theme,
        followed_date=followed_date, start_reason=start_reason,
    )


def get_strategy_workspace(archive: dict) -> dict:
    """Load a persisted two-board candidate set, lazily backfilling from the dated pool cache."""
    target_date = archive["archive_date"]
    feature_settings = plan_store.get_feature_settings()
    if not feature_settings["two_to_three_enabled"]:
        return {
            "enabled": False,
            "archived": bool(archive["is_review_available"]),
            "editable": False,
            "target_date": target_date,
            "source_date": archive.get("previous_date"),
            "items": [],
            "count": 0,
        }
    source_date = archive.get("previous_date")
    workspace = plan_store.get_two_to_three_candidates(target_date)
    source_available = bool(workspace["items"])
    # Same source of truth 市场情绪/题材主线 already read (market_cache's
    # local pool cache, kept current by their own 刷新 button) — re-sync on
    # every view instead of a one-time backfill, so this candidate list
    # never drifts out of step with whatever those pages are showing.
    # source_date's own pool can keep gaining newly-qualifying 2-board
    # stocks all session long; sync_two_to_three_candidates only ever
    # inserts tickers that aren't already a candidate here and never
    # touches an existing one's review_status/plan_item_id, so re-running
    # it is always safe, and cheap — a handful of rows read straight from
    # the already-local pool cache, no network call.
    if source_date and market_data.market_cache.has_limit_up_pool(source_date):
        try:
            items, _ = market_data.market_cache.get_limit_up_pool(source_date)
            plan_store.sync_two_to_three_candidates(
                source_date=source_date, target_date=target_date, items=items,
            )
            source_available = True
            workspace = plan_store.get_two_to_three_candidates(target_date)
        except Exception:
            source_available = bool(workspace["items"])
    archived = bool(archive["is_review_available"])
    workspace.update({
        "enabled": True,
        "archived": archived,
        "editable": bool(archive["is_plan_editable"] and not archived),
        "source_available": source_available or bool(workspace["items"]),
        "empty_message": (
            f"{source_date} 没有二连板股票" if source_available
            else "前一交易日涨停池尚未归档，完成日终后会自动生成"
        ),
    })
    return workspace


def _screener_tab_context(strategy_key: str, enabled: bool, *, days: int = 1) -> tuple[list[dict], bool]:
    """Shared "checked first, nothing downstream even runs when off" gate +
    "hasn't scanned that far back yet vs genuinely found nothing" empty-state
    distinction (see market_data.get_recent_screener_candidates/
    screener_scan_is_current) every local screener's own sidebar tab in
    _quote_watchlist_context needs — one place instead of copy-pasting these
    same two lines for every strategy in screener_strategies.SCREENER_STRATEGIES.

    days=1 default (not VCP's own 10, or even new_high_low's tuned-down 3):
    volume_surge/ma_bullish_turn/macd_golden_cross are all "did this happen
    TODAY" transition signals — ma_bullish_turn's own SQL can only ever flag
    a stock on the one day its alignment first turns true at all, so merging
    in older days would just mean re-showing names that already stopped
    being a fresh signal days ago, diluting rather than helping. new_high_low
    is the one exception that actually wants a multi-day window (a breakout a
    couple of days ago that hasn't reversed is still relevant), so it passes
    its own days=3 explicitly rather than taking this default."""
    candidates = market_data.get_recent_screener_candidates(strategy_key, days=days) if enabled else []
    scan_is_current = bool(candidates) or (enabled and market_data.screener_scan_is_current(strategy_key))
    return candidates, scan_is_current


def render_strategy_candidate_panel(
    request: Request, target_date: str, *, error: str | None = None, message: str | None = None,
):
    archive = get_archive_context(selected_date=target_date)
    return templates.TemplateResponse(
        request=request,
        name="partials/strategy_candidates.html",
        context={
            "strategy_workspace": get_strategy_workspace(archive),
            "archive": archive,
            "form_token": FORM_TOKEN,
            "candidate_error": error,
            "candidate_message": message,
        },
    )


def render_execution_panel(request: Request, trade_date: str, error: str | None = None):
    daily_plan = plan_store.get_daily_plan(trade_date)
    return templates.TemplateResponse(
        request=request,
        name="partials/plan_execution.html",
        context={
            "daily_plan": daily_plan,
            "daily_plan_auction": _daily_plan_auction_context(daily_plan["items"]),
            "form_token": FORM_TOKEN,
            "execution_error": error,
        },
    )


def enrich_intraday_events(intraday: dict) -> dict:
    """Shared enrichment for every 今日总览/交易日档案/PDF dossier call site
    that renders 盘中决策记录 (get_intraday_view itself stays a plain read —
    this is the "cross-reference against the real trade ledger" step every
    caller was already duplicating identically):

    1. Attaches each event's own linked formal trade execution (unchanged
       from before this function existed).
    2. A 关注列表状态变更 event (source_type=="watch_status") that got
       linked to a real execution never had its own 动作 tagged by hand —
       it just says "关注中 -> 已执行". Infers 买入/卖出 (and the matching
       red/green tone) from the execution's own side instead of leaving it
       looking untagged next to entries someone typed 买入/卖出 into
       directly.
    3. Folds every OTHER same-day/same-ticker event without its own linked
       execution into the one event that IS the real trade record (has
       formal_execution) -- covers both orders this shows up in: an early
       manual 股票观察 note followed by the 关注列表状态变更 that executed
       it, or (just as common) a manual 操作记录 already logged with its
       own 买入/卖出 tag and execution, followed by a redundant
       关注列表状态变更 "已执行" echo carrying its own reflective note but
       no execution of its own. Either way these were independent DB rows
       for one continuous decision, not separate ones -- only merges when
       the ticker has EXACTLY one linked execution that day, so an actual
       same-day buy-then-sell round trip (two real, distinct trades) isn't
       collapsed into one. Folded notes ride along as
       event["related_notes"] (chronological, may be more than one); the
       standalone entries are dropped from the returned list so they don't
       also render on their own.
    """
    events = intraday["events"]
    event_executions = portfolio_store.get_event_executions([item["event_id"] for item in events])
    for event in events:
        execution = event_executions.get(event["event_id"])
        event["formal_execution"] = execution
        if execution and event["action_tone"] not in ("buy", "sell"):
            event["action"] = execution["side_label"]
            event["action_tone"] = INTRADAY_ACTION_TONES.get(event["action"])

    by_ticker: dict[str, list[dict]] = {}
    for event in events:
        if event.get("ticker"):
            by_ticker.setdefault(event["ticker"], []).append(event)
    consumed_ids = set()
    for ticker_events in by_ticker.values():
        anchors = [item for item in ticker_events if item.get("formal_execution")]
        if len(anchors) != 1:
            continue
        anchor = anchors[0]
        others = sorted(
            (item for item in ticker_events if item is not anchor),
            key=lambda item: item["occurred_iso"],
        )
        if others:
            anchor["related_notes"] = others
            consumed_ids.update(item["event_id"] for item in others)

    intraday["events"] = [event for event in events if event["event_id"] not in consumed_ids]
    intraday["event_count"] = len(intraday["events"])
    return intraday


def render_intraday_panel(
    request: Request,
    trade_date: str,
    *,
    mode: str,
    error: str | None = None,
    message: str | None = None,
):
    trade_date = DailyPlanStore.validate_date(trade_date)
    is_today = mode == "today"
    intraday = enrich_intraday_events(plan_store.get_intraday_view(trade_date))
    return templates.TemplateResponse(
        request=request,
        name="partials/intraday_records.html",
        context={
            "intraday": intraday,
            "intraday_panel_id": "today-intraday-panel" if is_today else "review-intraday-panel",
            "intraday_endpoint": "/today/intraday" if is_today else "/review-plan/intraday",
            "intraday_section_index": "05" if is_today else "02",
            "intraday_error": error,
            "intraday_message": message,
            "intraday_readonly": mode == "review" and get_archive_context(selected_date=trade_date)["is_future"],
            "form_token": FORM_TOKEN,
        },
    )


def get_today_holdings_view(trade_date: str) -> dict:
    portfolio = portfolio_store.get_portfolio()
    today_sells = [item for item in portfolio["trades"] if item["status"] == "active" and item["side"] == "sell" and item["trade_date"] == trade_date]
    # get_traded_tickers() already sorts by full last-buy TIMESTAMP descending
    # (see its own docstring for why same-day ties need the timestamp, not
    # just the date) — filtering it to still-open positions keeps that order,
    # so the most recently bought stock lands on top instead of the
    # alphabetical-by-ticker order get_portfolio()["positions"] uses.
    positions = [item for item in portfolio_store.get_traded_tickers() if item["quantity"] > 0]
    tickers = [item["ticker"] for item in positions]
    facts = (
        market_data.get_stock_research_market(tickers, include_history=False)["facts"]
        if tickers else {}
    )
    positions = [_with_pnl(item, facts) for item in positions]
    # 今日异动 under each holding that had one: one shared, cached
    # whole-market call (see MarketDataService._live_anomalies); falls back
    # to the latest stored day off-session, labeled with its date.
    anomaly_date, anomalies_by_ticker = None, {}
    if tickers:
        try:
            anomaly_date, anomalies_by_ticker = market_data.get_anomalies_by_ticker()
        except Exception:
            anomaly_date, anomalies_by_ticker = None, {}
    for item in positions:
        item["anomalies"] = anomalies_by_ticker.get(item["ticker"], [])
    us_stock_enabled = plan_store.get_feature_settings()["us_stock_enabled"]
    return {
        "trade_date": trade_date,
        "positions": positions,
        "anomaly_date": anomaly_date,
        "anomaly_is_today": anomaly_date == datetime.now(SHANGHAI).strftime("%Y-%m-%d"),
        "position_count": portfolio["position_count"],
        "today_sell_count": len(today_sells),
        "default_time": datetime.now(SHANGHAI).strftime("%H:%M"),
        "registration_enabled": trade_date == datetime.now(SHANGHAI).strftime("%Y-%m-%d"),
        # No inline "登记卖出" here for US positions the way A股 gets --
        # that widget is a same-day live-quote-driven flow (default price
        # hints, T+1 available_quantity), neither of which exists for US.
        # Selling a US position is just another 补录 entry on 持仓与交易.
        "us_stock_enabled": us_stock_enabled,
        "us_positions": portfolio_store.get_us_stock_positions() if us_stock_enabled else [],
    }


def render_today_holdings_panel(request: Request, trade_date: str, *, error: str | None = None, message: str | None = None):
    trade_date = DailyPlanStore.validate_date(trade_date)
    return templates.TemplateResponse(
        request=request,
        name="partials/today_holdings.html",
        context={"today_holdings": get_today_holdings_view(trade_date), "form_token": FORM_TOKEN,
                 "holdings_error": error, "holdings_message": message},
    )


def intraday_mutation_response(
    request: Request,
    trade_date: str,
    *,
    mode: str,
    error: str | None = None,
    message: str | None = None,
):
    if request.headers.get("hx-request", "").lower() == "true":
        response = render_intraday_panel(request, trade_date, mode=mode, error=error, message=message)
        if mode == "review" and not error:
            response.headers["HX-Refresh"] = "true"
        return response
    if error:
        raise HTTPException(status_code=422, detail=error)
    target = "/#today-intraday-panel" if mode == "today" else "/review-plan#review-intraday-panel"
    return RedirectResponse(url=target, status_code=303)


def get_holiday_calendar_view() -> dict:
    coverage = market_data.get_holiday_coverage()
    today = datetime.now(SHANGHAI).strftime("%Y-%m-%d")
    return {
        **coverage,
        "is_covering_ahead": bool(coverage["max_known_date"] and coverage["max_known_date"] >= today),
    }


def render_holiday_calendar_settings(
    request: Request, holiday_message: str | None = None, holiday_error: str | None = None
):
    return templates.TemplateResponse(
        request=request,
        name="partials/holiday_calendar_settings.html",
        context={
            "holiday_calendar": get_holiday_calendar_view(),
            "form_token": FORM_TOKEN,
            "holiday_message": holiday_message,
            "holiday_error": holiday_error,
        },
    )


@app.post("/settings/holiday-calendar/import", response_class=HTMLResponse)
async def settings_import_holiday_calendar(request: Request):
    form = await read_local_form(request)
    try:
        result = market_data.import_known_holidays(form.get("holiday_text", ""))
    except ValueError as exc:
        return render_holiday_calendar_settings(request, holiday_error=str(exc))
    message = f"已导入 {result['just_synced']} 条节假日记录，覆盖至 {result['max_known_date']}"
    return render_holiday_calendar_settings(request, message)


def render_discipline_settings(
    request: Request, discipline_message: str | None = None, discipline_error: str | None = None
):
    return templates.TemplateResponse(
        request=request,
        name="partials/discipline_settings.html",
        context={
            "discipline": plan_store.get_discipline_reminders(),
            "form_token": FORM_TOKEN,
            "discipline_message": discipline_message,
            "discipline_error": discipline_error,
        },
    )


@app.post("/settings/discipline", response_class=HTMLResponse)
async def settings_save_discipline(request: Request):
    form = await read_local_form(request)
    try:
        plan_store.save_discipline_reminders(
            callout_headline=form.get("callout_headline", ""),
            callout_subtext=form.get("callout_subtext", ""),
            rules_text=form.get("rules_text", ""),
        )
    except ValueError as exc:
        return render_discipline_settings(request, discipline_error=str(exc))
    return render_discipline_settings(request, "纪律与提醒已更新")


def render_daily_close_settings(request: Request, action_message: str | None = None):
    today = datetime.now(SHANGHAI).strftime("%Y-%m-%d")
    return templates.TemplateResponse(
        request=request,
        name="partials/daily_close_settings.html",
        context={
            "daily_close": get_daily_close_settings_view(today),
            "form_token": FORM_TOKEN,
            "action_message": action_message,
            "market_cache_writable": not market_data.market_cache.read_only,
        },
    )


def _daily_plan_auction_context(daily_plan_items: list[dict], *, now: datetime | None = None) -> dict[str, dict]:
    """竞价/开盘 hint for each of today's planned stocks — 集合竞价 (real-time)
    from 9:15 until the 9:25 match settles it into the day's actual open,
    then just show that settled open price instead (the auction endpoint
    itself is today-only/live-oriented, not meant for querying after the
    fact). Empty outside a trading day entirely."""
    tickers = [item["ticker"] for item in daily_plan_items if item.get("ticker")]
    if not tickers:
        return {}
    now_time = (now or datetime.now(SHANGHAI)).time().replace(tzinfo=None)
    if time(9, 15) <= now_time < time(9, 25):
        thscodes = [item["thscode"] for item in daily_plan_items if item.get("thscode")]
        snapshot = market_data.get_auction_snapshot(thscodes, stage="live")
        return {
            item["ticker"]: {"label": "竞价", "price": row["auction_price"], "pct": row["auction_pct"]}
            for item in daily_plan_items
            if item.get("thscode") and (row := snapshot.get(item["thscode"]))
            and row.get("auction_price") is not None
        }
    market = market_data.get_stock_research_market(tickers)
    return {
        ticker: {"label": "开盘", "price": fact["open"], "pct": None}
        for ticker, fact in market.get("facts", {}).items()
        if fact.get("open") is not None
    }


@app.get("/", response_class=HTMLResponse)
@app.get("/today", response_class=HTMLResponse)
def today(request: Request):
    today_status = get_today_status()
    planning = get_planning_context()
    archive = get_archive_context(advance_on_review_complete=False)
    intraday = enrich_intraday_events(plan_store.get_intraday_view(archive["archive_date"]))
    daily_plan = plan_store.get_daily_plan(archive["archive_date"])
    return templates.TemplateResponse(
        request=request,
        name="today.html",
        context={
            "today": today_status,
            "daily_plan": daily_plan,
            "daily_plan_auction": _daily_plan_auction_context(daily_plan.get("items", [])),
            "intraday": intraday,
            "session_review": plan_store.get_session_review(archive["archive_date"]),
            "work_items": get_open_work_items(),
            "today_holdings": get_today_holdings_view(archive["archive_date"]),
            "discipline": plan_store.get_discipline_reminders(),
            "holdings_error": request.query_params.get("holdings_error"),
            "holdings_message": "卖出成交已登记" if request.query_params.get("holdings_saved") else None,
            "archive": archive,
            "intraday_panel_id": "today-intraday-panel",
            "intraday_endpoint": "/today/intraday",
            "intraday_section_index": "05",
            "intraday_error": request.query_params.get("trade_error"),
            "intraday_message": "正式成交已写入成交账本" if request.query_params.get("trade_saved") else None,
            "intraday_readonly": False,
            "planning": planning,
            "form_token": FORM_TOKEN,
            "form_error": None,
            "plan_oob": False,
            "active_page": "today",
        },
    )


@app.get("/today/holdings", response_class=HTMLResponse)
def today_holdings_panel(request: Request, date: str = Query(...)):
    return render_today_holdings_panel(request, date)


@app.post("/today/holdings/sell", response_class=HTMLResponse)
async def register_today_holding_sell(request: Request):
    form = await read_local_form(request)
    form.pop("form_token", None)
    trade_date = form.get("trade_date", "")
    event_id = None
    try:
        trade_date = DailyPlanStore.validate_date(trade_date)
        ticker = PortfolioStore.normalize_ticker(form.get("ticker", ""))
        stock_name = str(form.get("stock_name", "")).strip()
        rationale = str(form.get("rationale", "")).strip()
        quantity = int(form.get("quantity", "0"))
        occurred_time = form.get("occurred_time", "")
        price = form.get("price", "")
        event_id = plan_store.add_intraday_event(
            trade_date=trade_date, occurred_time=occurred_time, event_type="operation",
            stock_name=stock_name, ticker=ticker,
            thscode=f"{ticker}.{'SH' if PortfolioStore.infer_market(ticker) == 'SH' else 'SZ'}",
            content=rationale or f"已在同花顺完成卖出并补录 {quantity} 股；卖出理由待盘后补充。",
            action="卖出", price=price, needs_detail=not bool(rationale),
        )
        portfolio_store.add_execution(
            account_id="main", trade_date=trade_date, occurred_time=occurred_time, side="sell",
            ticker=ticker, stock_name=stock_name, quantity=quantity, price=price, other_fee=0,
            rationale=rationale, source_type="intraday", source_event_id=event_id,
        )
        stock_research_store.ensure_stock(
            ticker=ticker, stock_name=stock_name, followed_date=trade_date,
            start_reason="由正式成交自动建立个股档案",
        )
    except (ValueError, TypeError) as exc:
        if event_id:
            try:
                plan_store.delete_intraday_event(trade_date=trade_date, event_id=event_id)
            except ValueError:
                pass
        if request.headers.get("hx-request", "").lower() == "true" and trade_date:
            return render_today_holdings_panel(request, trade_date, error=str(exc))
        return RedirectResponse(url=f"/?holdings_error={urlencode({'e': str(exc)})[2:]}#today-holdings-panel", status_code=303)
    if request.headers.get("hx-request", "").lower() == "true":
        response = render_today_holdings_panel(request, trade_date, message="卖出成交已登记，并已同步到盘中记录。")
        response.headers["HX-Trigger"] = "intradayChanged"
        return response
    return RedirectResponse(url="/?holdings_saved=1#today-holdings-panel", status_code=303)


@app.get("/today/market-context", response_class=HTMLResponse)
def today_market_context(request: Request):
    view = get_today_market_context_view()
    return templates.TemplateResponse(
        request=request,
        name="partials/today_market_context.html",
        context={"view": view},
    )


@app.post("/today/market-context/refresh", response_class=HTMLResponse)
def refresh_today_market_context(request: Request):
    view = get_today_market_context_view(refresh=True)
    return templates.TemplateResponse(
        request=request,
        name="partials/today_market_context.html",
        context={"view": view},
    )


@app.get("/market-mainlines", response_class=HTMLResponse)
def market_mainlines(request: Request, date: Optional[str] = Query(default=None)):
    selected_date = date or get_mainlines_default_date()
    return templates.TemplateResponse(
        request=request,
        name="mainlines.html",
        context={"selected_date": selected_date, "active_page": "mainlines"},
    )


def render_mainlines_content(request: Request, date: Optional[str], refresh: bool) -> HTMLResponse:
    resolved_date = date or get_mainlines_default_date()
    view = get_mainlines_view(requested_date=resolved_date, refresh=refresh)
    return templates.TemplateResponse(
        request=request,
        name="partials/mainlines_content.html",
        # This partial always renders under /market-mainlines/content's own
        # request (the async-region fragment endpoint), never under the real
        # page URL /market-mainlines — so _quote_link.html's "fall back to
        # the current request's path" branch would otherwise build a 返回
        # link back to the fragment endpoint itself (no <head>/stylesheet in
        # its response), landing on an unstyled page. Passing the real page
        # URL explicitly is what trend_breadth.html's stock links use instead.
        context={"view": view, "return_to": f"/market-mainlines?date={resolved_date}"},
    )


@app.get("/market-mainlines/content", response_class=HTMLResponse)
def market_mainlines_content(request: Request, date: Optional[str] = Query(default=None)):
    return render_mainlines_content(request, date, refresh=False)


@app.post("/market-mainlines/refresh", response_class=HTMLResponse)
def refresh_mainlines_content(request: Request, date: Optional[str] = Query(default=None)):
    return render_mainlines_content(request, date, refresh=True)


def get_dragon_tiger_dates() -> list[str]:
    """Newest-first settled trading dates, clipped to ~one trading year --
    the vendor dragon-tiger endpoint's own window (see
    MarketDataService._refresh_dragon_tiger); going further back would just
    404/error against the real API, no point offering it in the picker."""
    return list(reversed(market_data._settled_trading_dates()[-260:]))


def resolve_dragon_tiger_date(requested_date: str | None, dates: list[str]) -> tuple[str, str | None]:
    """(selected_date, fallback_notice) -- shared by the page shell (for its
    header badge) and get_dragon_tiger_view (for the actual data fetch), so
    the two can never disagree about which date "invalid" resolved to.

    Deliberately NOT get_mainlines_default_date() -- that helper exists so
    题材主线 can default to "today" and show a live/estimated in-progress
    reading. 龙虎榜 has no live mode at all (it's purely an end-of-day list),
    so "today" before the close is never a valid answer here --
    _settled_trading_dates() already excludes an unclosed today, so its own
    newest entry IS the right default."""
    default_date = dates[0] if dates else get_planning_context()["review_date"]
    if requested_date and requested_date not in dates:
        # Don't splice the unavailable date into the picker for just this one
        # request -- it would only vanish again on the next navigation (the
        # exact bug this replaced), leaving the dropdown looking unstable.
        # Fall back to the newest real entry and say so instead.
        return default_date, f"{requested_date} 尚未收盘或数据未同步，已显示最近一个已完成交易日"
    return requested_date or default_date, None


def get_dragon_tiger_default_date() -> str:
    selected_date, _ = resolve_dragon_tiger_date(None, get_dragon_tiger_dates())
    return selected_date


def _dragon_tiger_top_list(rows: list[dict], field: str, *, ascending: bool, limit: int = 8) -> list[dict]:
    """Top N rows by `field`, each with its own bar width relative to the
    LIST'S OWN max (not the full table's) -- a "机构净买入 TOP" list where
    every entry happens to be a mid-size number should still show a full
    spread of bar lengths, not all look identically short next to a
    completely different list's much larger max."""
    candidates = [row for row in rows if row.get(field) is not None]
    ordered = sorted(candidates, key=lambda row: row[field], reverse=not ascending)[:limit]
    max_abs = max((abs(row[field]) for row in ordered), default=0)
    out = []
    for row in ordered:
        value = row[field]
        out.append({
            "ticker": row["ticker"], "name": row["name"], "thscode": row["thscode"],
            # net_rate is already a pre-scaled percentage by the time it
            # reaches here (see MarketDataService._refresh_dragon_tiger's
            # mapping comment) -- no further *100 here.
            "value_text": f"{value / 10000:+.0f}万" if field != "net_rate" else f"{value:+.1f}%",
            "width": round(abs(value) / max_abs * 100, 1) if max_abs else 0,
            "direction": "buy" if value >= 0 else "sell",
        })
    return out


def _dragon_tiger_rankings(rows: list[dict]) -> dict:
    """KPI strip + five TOP-8 comparison lists, all derived from the SAME
    day's rows already fetched for the full table below -- no extra API
    calls. See the 2026-09 design discussion: a single 68-row table sorted
    net-buy-to-net-sell technically already contains all of this, but
    nobody scrolls to the bottom to find the sell side, and net_rate/
    org-vs-hot-money were sitting in the data unused."""
    unique_stocks = {row["thscode"] for row in rows}
    org_stocks = {row["thscode"] for row in rows if row.get("org_net_value") is not None}
    hot_money_stocks = {row["thscode"] for row in rows if row.get("hot_money_net_value") is not None}
    total_net = sum(row.get("net_value") or 0 for row in rows)
    kpis = {
        "stock_count": len(unique_stocks),
        "total_net_text": f"{total_net / 1e8:+.2f}亿",
        "org_count": len(org_stocks),
        "hot_money_count": len(hot_money_stocks),
    }
    # "items" (not "rows") would shadow dict.items() again under Jinja's
    # attribute-style `ranking.items` lookup -- same trap as view["rows"]
    # above, just one level deeper this time.
    lists = [
        {"label": "净买入 TOP", "rows": _dragon_tiger_top_list(rows, "net_value", ascending=False)},
        {"label": "净卖出 TOP", "rows": _dragon_tiger_top_list(rows, "net_value", ascending=True)},
        {"label": "净买入率 TOP", "rows": _dragon_tiger_top_list(rows, "net_rate", ascending=False)},
        {"label": "机构净买入 TOP", "rows": _dragon_tiger_top_list(rows, "org_net_value", ascending=False)},
        {"label": "游资净买入 TOP", "rows": _dragon_tiger_top_list(rows, "hot_money_net_value", ascending=False)},
    ]
    return {"kpis": kpis, "lists": lists}


def get_dragon_tiger_view(requested_date: str | None = None, refresh: bool = False) -> dict:
    dates = get_dragon_tiger_dates()
    selected_date, fallback_notice = resolve_dragon_tiger_date(requested_date, dates)
    result = market_data.get_dragon_tiger(selected_date, refresh=refresh)
    try:
        index = dates.index(selected_date)
    except ValueError:
        index = 0
    rows = list(result["items"])
    # Bar width relative to this day's largest net flow (same "% of the max
    # in this list" convention as the 涨停原因聚合 theme bars in dashboard.html),
    # not an absolute-yuan scale -- a quiet day and a wild day should both
    # still show a readable spread of bar lengths.
    max_net = max((abs(row["net_value"]) for row in rows if row.get("net_value") is not None), default=0)
    for row in rows:
        net_value = row.get("net_value") or 0
        row["flow_direction"] = "buy" if net_value >= 0 else "sell"
        row["flow_width"] = round(abs(net_value) / max_net * 100, 1) if max_net else 0
        row["is_org"] = row.get("org_net_value") is not None
        row["is_hot_money"] = row.get("hot_money_net_value") is not None
    rankings = _dragon_tiger_rankings(rows) if rows else {"kpis": None, "lists": []}
    return {
        "selected_date": selected_date,
        # Not "items" -- a dict key by that name shadows dict.items() itself
        # under Jinja's attribute-style `view.items` lookup (same trap noted
        # in MarketDataService.get_financial_overview).
        "rows": rows,
        "kpis": rankings["kpis"],
        "ranking_lists": rankings["lists"],
        "available": result["available"],
        "updated_at": result["updated_at"],
        "error": result["error"],
        "fallback_notice": fallback_notice,
        "date_nav": {
            "older_date": dates[index + 1] if index + 1 < len(dates) else None,
            "newer_date": dates[index - 1] if index > 0 else None,
            "date_options": dates,
        },
    }


@app.get("/market-dragon-tiger", response_class=HTMLResponse)
def market_dragon_tiger(request: Request, date: Optional[str] = Query(default=None)):
    # Resolved through the same clamp as the async content region loads
    # (resolve_dragon_tiger_date), so this shell's header badge can never
    # show a raw invalid/unclosed date that the content area below it then
    # visibly disagrees with.
    selected_date, _ = resolve_dragon_tiger_date(date, get_dragon_tiger_dates())
    return templates.TemplateResponse(
        request=request,
        name="dragon_tiger.html",
        context={"selected_date": selected_date, "active_page": "dragon-tiger"},
    )


def render_dragon_tiger_content(request: Request, date: Optional[str], refresh: bool) -> HTMLResponse:
    view = get_dragon_tiger_view(requested_date=date, refresh=refresh)
    return templates.TemplateResponse(
        request=request,
        name="partials/dragon_tiger_content.html",
        # Same reasoning as render_mainlines_content: this partial always
        # renders under the fragment endpoint's own request, never the real
        # page URL, so _quote_link.html needs the real page URL passed
        # explicitly or its K线 links would return_to the headless fragment.
        context={"view": view, "return_to": f"/market-dragon-tiger?date={view['selected_date']}"},
    )


@app.get("/market-dragon-tiger/content", response_class=HTMLResponse)
def market_dragon_tiger_content(request: Request, date: Optional[str] = Query(default=None)):
    return render_dragon_tiger_content(request, date, refresh=False)


@app.post("/market-dragon-tiger/refresh", response_class=HTMLResponse)
def refresh_dragon_tiger_content(request: Request, date: Optional[str] = Query(default=None)):
    return render_dragon_tiger_content(request, date, refresh=True)


strategy_backtest = StrategyBacktest(market_data.market_cache)


@app.get("/strategy-backtest", response_class=HTMLResponse)
def strategy_backtest_page(request: Request, period: str = Query(default="1y"), horizon: int = Query(default=5),
                           all_days: bool = Query(default=False)):
    query = f"period={period}&horizon={horizon}&all_days={'true' if all_days else 'false'}"
    return templates.TemplateResponse(
        request=request,
        name="strategy_backtest.html",
        context={"active_page": "backtest", "content_url": f"/strategy-backtest/content?{query}"},
    )


@app.get("/strategy-backtest/content", response_class=HTMLResponse)
def strategy_backtest_content(request: Request, period: str = Query(default="1y"), horizon: int = Query(default=5),
                              all_days: bool = Query(default=False)):
    try:
        report = strategy_backtest.report(period, all_days=all_days)
        error = None
    except Exception as exc:  # noqa: BLE001 - 页面上显示原因
        report, error = None, str(exc)
    if horizon not in STRATEGY_BACKTEST_HORIZONS:
        horizon = 5
    return templates.TemplateResponse(
        request=request,
        name="partials/strategy_backtest_content.html",
        context={"report": report, "error": error, "horizon": horizon},
    )


vcp_plan_service = vcp_plan.VcpPlanService(market_data, portfolio_store, plan_store)


def _vcp_reminder_view() -> dict:
    return {"settings": vcp_plan.get_settings(plan_store), "log": vcp_plan.get_send_log(plan_store),
            "smtp": vcp_mailer.smtp_status()}


def _remember_vcp_base_url(request: Request) -> None:
    """邮件里"打开看板"的链接用你最近一次访问看板的网址（每个账户的域名不同）。"""
    base = str(request.base_url).rstrip("/")
    if base.startswith(("http://127.0.0.1", "http://localhost", "http://testserver")):
        return
    if plan_store.get_text_setting(vcp_plan.BASE_URL_KEY, "") != base:
        plan_store.set_text_setting(vcp_plan.BASE_URL_KEY, base)


def _send_vcp_plan_now() -> tuple[str | None, str | None]:
    try:
        result = vcp_mailer.send_plan(vcp_plan_service, plan_store, manual=True)
    except vcp_mailer.MailError as exc:
        return None, str(exc)
    except Exception as exc:  # noqa: BLE001 - 页面上显示原因
        return None, f"发送失败：{exc}"
    return f"已发到 {'、'.join(result['recipients'])}", None


@app.get("/vcp-plan", response_class=HTMLResponse)
def vcp_plan_page(request: Request):
    _remember_vcp_base_url(request)
    return templates.TemplateResponse(
        request=request, name="vcp_plan.html",
        context={"active_page": "vcp-plan", "vcp_reminder": _vcp_reminder_view(), "form_token": FORM_TOKEN},
    )


@app.get("/vcp-plan/content", response_class=HTMLResponse)
def vcp_plan_content(request: Request):
    try:
        plan = vcp_plan_service.build()
        body = vcp_mailer.render_html(plan, embedded=True)
    except Exception as exc:  # noqa: BLE001 - 页面上显示原因
        return HTMLResponse(f'<div class="feedback-message error" role="alert">VCP 计划读取失败：{escape(str(exc))}</div>')
    # 和邮件同一份排版，放进 iframe 里，免得看板自己的样式把它挤乱；高度由 vcp-plan.js 跟着内容调
    return HTMLResponse(
        f'<iframe class="vcp-plan-frame" title="VCP 计划" srcdoc="{escape(body)}" '
        'sandbox="allow-same-origin allow-popups allow-popups-to-escape-sandbox allow-top-navigation-by-user-activation"></iframe>')


@app.post("/vcp-plan/send", response_class=HTMLResponse)
async def vcp_plan_send(request: Request):
    await read_local_form(request)
    message, error = _send_vcp_plan_now()
    return templates.TemplateResponse(
        request=request, name="partials/vcp_plan_toolbar.html",
        context={"vcp_reminder": _vcp_reminder_view(), "form_token": FORM_TOKEN,
                 "vcp_send_message": message, "vcp_send_error": error},
    )


def render_vcp_reminder_settings(request: Request, message: str | None = None, error: str | None = None):
    return templates.TemplateResponse(
        request=request, name="partials/vcp_reminder_settings.html",
        context={"vcp_reminder": _vcp_reminder_view(), "form_token": FORM_TOKEN,
                 "vcp_reminder_message": message, "vcp_reminder_error": error},
    )


@app.post("/settings/vcp-reminder", response_class=HTMLResponse)
async def settings_save_vcp_reminder(request: Request):
    form = await read_local_form(request)
    try:
        vcp_plan.save_settings(plan_store, form)
    except ValueError as exc:
        return render_vcp_reminder_settings(request, error=str(exc))
    _remember_vcp_base_url(request)
    return render_vcp_reminder_settings(request, "提醒设置已保存")


@app.post("/settings/vcp-reminder/send", response_class=HTMLResponse)
async def settings_send_vcp_reminder(request: Request):
    await read_local_form(request)
    message, error = _send_vcp_plan_now()
    return render_vcp_reminder_settings(request, message, error)


@app.get("/market-indices", response_class=HTMLResponse)
def market_indices(request: Request):
    return templates.TemplateResponse(
        request=request, name="indices.html", context={"active_page": "indices"},
    )


def render_indices_content(request: Request, refresh: bool) -> HTMLResponse:
    view = market_data.get_index_quotes(refresh=refresh)
    theme_rankings = market_data.get_theme_index_rankings(refresh=refresh)
    return templates.TemplateResponse(
        request=request, name="partials/indices_content.html",
        context={"view": view, "theme_rankings": theme_rankings},
    )


@app.get("/market-indices/content", response_class=HTMLResponse)
def market_indices_content(request: Request):
    return render_indices_content(request, refresh=False)


@app.post("/market-indices/refresh", response_class=HTMLResponse)
def refresh_indices_content(request: Request):
    return render_indices_content(request, refresh=True)


@app.get("/market-indices/theme-history")
def market_indices_theme_history(thscode: str = Query(...)):
    """On-demand per-theme K线 history for 题材热度's click-to-chart -- the
    ~710 theme indices only ever get today's snapshot upfront (see
    get_theme_index_rankings' own docstring for why), so clicking one to
    view its actual trend fetches just that one instrument's history here
    instead."""
    return JSONResponse(market_data.get_index_history_trend(thscode))


@app.get("/market-indices/theme-constituents")
def market_indices_theme_constituents(thscode: str = Query(...), kind: str = Query(...)):
    """成分股 list for one concept/industry board index, fetched on demand
    the same way as theme-history above (only when a theme is actually
    selected, never for all ~710 upfront)."""
    result = market_data.get_theme_index_constituents(thscode, kind)
    colors = favorites_store.get_colors()
    for row in result["rows"]:
        row["color"] = colors.get(row["ticker"])
    return JSONResponse(result)


def _research_runtime(
    rows: list[dict], *, include_history: str | None = None, fetch_market: bool = True,
) -> dict:
    portfolio = portfolio_store.get_portfolio()
    positions = {item["ticker"]: item for item in portfolio["positions"]}
    planning = get_planning_context()
    daily_plan = plan_store.get_daily_plan(planning["plan_date"])
    planned = {item.get("ticker"): item for item in daily_plan["items"] if item.get("ticker")}
    market = (
        market_data.get_stock_research_market([item["ticker"] for item in rows], history_ticker=include_history)
        if fetch_market else {"available": False, "facts": {}, "history": [], "error": None}
    )
    for item in rows:
        ticker = item["ticker"]
        item["position"] = positions.get(ticker)
        item["daily_plan_item"] = planned.get(ticker)
        item["market_fact"] = market["facts"].get(ticker)
        if item["position"]:
            item["runtime_stage"], item["runtime_stage_label"] = "holding", "当前持仓"
        elif item["daily_plan_item"]:
            item["runtime_stage"], item["runtime_stage_label"] = "planned", "今日计划"
        else:
            item["runtime_stage"], item["runtime_stage_label"] = item["tracking_status"], item["status_label"]
    return {"rows": rows, "market": market, "portfolio": portfolio, "planning": planning, "daily_plan": daily_plan}


def _research_redirect(ticker: str | None = None, *, message: str | None = None, error: str | None = None):
    base = f"/stocks/{ticker}" if ticker else "/stocks"
    query = urlencode({key: value for key, value in {"message": message, "error": error}.items() if value})
    return RedirectResponse(url=f"{base}{('?' + query) if query else ''}", status_code=303)


@app.get("/stocks", response_class=HTMLResponse)
def stock_tracking_pool(
    request: Request, status: str = Query(default="active"), q: str = Query(default=""),
    message: Optional[str] = Query(default=None), error: Optional[str] = Query(default=None),
):
    all_rows = stock_research_store.get_pool(status="all")
    all_runtime = _research_runtime(all_rows, fetch_market=False)
    metrics = {
        "active": sum(1 for item in all_rows if item["tracking_status"] != "archived"),
        "focused": sum(1 for item in all_rows if item["tracking_status"] == "focused"),
        "planned": sum(1 for item in all_rows if item.get("daily_plan_item")),
        "holding": sum(1 for item in all_rows if item.get("position")),
        "archived": sum(1 for item in all_rows if item["tracking_status"] == "archived"),
    }
    return templates.TemplateResponse(
        request=request, name="stocks.html",
        context={"metrics": metrics,
                 "status_filter": status, "query": q, "status_options": stock_research_store.status_options,
                 "today_date": datetime.now(SHANGHAI).strftime("%Y-%m-%d"), "form_token": FORM_TOKEN,
                 "stock_message": message, "stock_error": error, "active_page": "stocks"},
    )


@app.get("/stocks/content", response_class=HTMLResponse)
def stock_tracking_pool_content(
    request: Request, status: str = Query(default="active"), q: str = Query(default=""),
):
    rows = stock_research_store.get_pool(status=status, query=q)
    runtime = _research_runtime(rows)
    return templates.TemplateResponse(
        request=request, name="partials/stock_pool_content.html",
        context={"stocks": runtime["rows"], "market": runtime["market"], "status_filter": status,
                 "query": q, "status_options": stock_research_store.status_options},
    )


@app.post("/stocks")
async def add_tracked_stock(request: Request):
    form = await read_local_form(request)
    try:
        market_data.validate_cached_stock_identity(form.get("ticker", ""), form.get("stock_name", ""))
        stock_research_store.add_stock(
            ticker=form.get("ticker", ""), stock_name=form.get("stock_name", ""),
            thscode=form.get("thscode", ""), theme=form.get("theme", ""),
            followed_date=form.get("followed_date", ""), initial_thesis=form.get("initial_thesis", ""),
            start_reason=form.get("start_reason", ""),
        )
    except (ValueError, TypeError) as exc:
        return _research_redirect(error=str(exc))
    return _research_redirect(form.get("ticker", ""), message="已加入跟踪池并建立首个跟踪周期")


@app.get("/stocks/{ticker}", response_class=HTMLResponse)
def stock_dossier(
    ticker: str, request: Request, message: Optional[str] = Query(default=None),
    error: Optional[str] = Query(default=None),
):
    try:
        dossier = stock_research_store.get_dossier(ticker)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if not dossier:
        raise HTTPException(status_code=404, detail="没有找到对应的个股档案")
    runtime = _research_runtime([dossier], fetch_market=False)
    dossier = runtime["rows"][0]
    return templates.TemplateResponse(
        request=request, name="stock_detail.html",
        context={"stock": dossier,
                 "timeline_days": group_timeline_by_day(
                     drop_empty_status_entries(merge_ticker_timeline_intraday(
                         stock_research_store.get_timeline(dossier["ticker"])
                     )),
                     newest_first=True,
                 ),
                 "market": runtime["market"], "status_options": stock_research_store.status_options,
                 "thesis_change_options": stock_research_store.thesis_change_options,
                 "planning": runtime["planning"], "daily_plan": runtime["daily_plan"],
                 "today_date": datetime.now(SHANGHAI).strftime("%Y-%m-%d"), "form_token": FORM_TOKEN,
                 "stock_message": message, "stock_error": error, "active_page": "stocks"},
    )


@app.get("/stocks/{ticker}/market", response_class=HTMLResponse)
def stock_dossier_market(ticker: str, request: Request):
    dossier = stock_research_store.get_dossier(ticker)
    if not dossier:
        raise HTTPException(status_code=404, detail="没有找到对应的个股档案")
    market = market_data.get_stock_research_market([dossier["ticker"]], history_ticker=dossier["ticker"])
    dossier["market_fact"] = market["facts"].get(dossier["ticker"])
    chart_markers = portfolio_store.get_ticker_chart_markers(dossier["ticker"])
    market["executions"] = chart_markers["executions"]
    market["position_cost"] = chart_markers["average_cost"]
    market["position_quantity"] = chart_markers["quantity"]
    return templates.TemplateResponse(
        request=request, name="partials/stock_market_data.html", context={"stock": dossier, "market": market},
    )


@app.get("/stocks/{ticker}/financials", response_class=HTMLResponse)
def stock_dossier_financials(request: Request, ticker: str):
    dossier = stock_research_store.get_dossier(ticker)
    if not dossier:
        raise HTTPException(status_code=404, detail="没有找到对应的个股档案")
    overview = market_data.get_financial_overview(dossier["thscode"])
    return templates.TemplateResponse(
        request=request, name="partials/financials_overview.html", context={"overview": overview},
    )


@app.get("/stocks/{ticker}/history")
def stock_dossier_history_page(ticker: str, before: str = Query(...)):
    """Older daily bars strictly before `before`, for the K-line chart to lazily
    load as the user scrolls/zooms back instead of stopping at a fixed window."""
    if not stock_research_store.get_dossier(ticker):
        raise HTTPException(status_code=404, detail="没有找到对应的个股档案")
    rows = market_data.get_stock_history_before(ticker, before)
    return JSONResponse(rows)


def _safe_return_to(value: Optional[str]) -> Optional[str]:
    """Only accept same-origin relative paths, to avoid the return_to param
    being used as an open-redirect vector."""
    if not value or not value.startswith("/") or value.startswith("//"):
        return None
    return value[:500]


def _ticker_timeline(ticker: str) -> dict:
    """The quote page's 临时记录 modal history: manual notes and the
    auto-logged 关注状态变更 (both from plan_store) merged with this ticker's
    own buy/sell executions (portfolio_store) into one chronological list —
    so it reads as "what I was thinking" right alongside "what I actually
    did", not just the notes half of that story. manual_count only counts
    the hand-written notes (see get_intraday_events_for_ticker) — trades and
    status changes are history here, not something this modal's form adds."""
    notes = plan_store.get_intraday_events_for_ticker(ticker)
    executions = portfolio_store.get_ticker_chart_markers(ticker)["executions"]
    # A decision-journal "操作记录" entry that later got confirmed into a real
    # trade shares its event_id as the trade's own source_event_id (see
    # register_today_holding_sell and its buy-side counterpart) — the two rows
    # are the same real-world action split across two tables. Merge each such
    # pair into one card instead of showing the decision and its execution as
    # two separate, confusingly-identical-looking entries.
    notes_by_event_id = {item["event_id"]: item for item in notes["entries"] if item.get("event_id")}
    linked_note_ids = set()
    trade_entries = []
    for item in executions:
        side_label = "买入" if item["side"] == "buy" else "卖出"
        amount = f"{item['amount']:,.2f}"
        text = f"{side_label} {int(item['quantity'])} 股 · 均价 {item['price']:.2f} · 金额 ¥{amount}"
        linked_note = notes_by_event_id.get(item["source_event_id"])
        if linked_note is not None:
            linked_note_ids.add(linked_note["event_id"])
            if linked_note["text"]:
                text = f"{text}\n{linked_note['text']}"
        trade_entries.append({
            "kind": "trade", "side": item["side"], "trade_date": item["trade_date"],
            "occurred_at": item["occurred_at"], "occurred_time": item["occurred_time"],
            # A trade registered well after it actually happened is the same
            # "attributed date lags the real one" situation a backdated note
            # has -- carrying the genuine created_at through lets the
            # frontend's mismatch disclosure (and the sort below) treat it
            # the same way, instead of only notes/status entries getting it.
            "created_at": item["created_at"],
            "label": side_label, "text": text,
        })
    remaining_notes = [item for item in notes["entries"] if item["event_id"] not in linked_note_ids]
    # Sorted by created_at -- the real moment each entry was actually
    # written -- not occurred_at/trade_date, which is deliberately allowed
    # to lag behind for a backdated note or a late-registered trade (see
    # get_intraday_events_for_ticker). This is a "what did I just do/write"
    # activity feed: something recorded moments ago belongs at the top even
    # if it's attributed to an earlier trading day, not buried under older
    # entries that merely happened during a later trading session.
    entries = sorted(remaining_notes + trade_entries, key=lambda item: item["created_at"], reverse=True)
    return {"entries": entries, "manual_count": notes["manual_count"]}


def _us_watchlist_context() -> dict:
    """侧栏的 美股持仓 / 美股自选 sections, priced from the last settled
    daily bar (there is no live US quote)."""
    if not us_market.enabled:
        return {"us_enabled": False, "us_holdings": [], "us_favorites": [], "us_as_of_label": "", "us_screens": []}
    positions = portfolio_store.get_us_stock_positions()
    us_favorites = favorites_store.list_us()
    screens = us_screening.latest_candidates(market_data.market_cache, plan_store)
    # 公司简称一次查完（几百行筛选结果逐个查，每行都要打开一次行情缓存，线上要 20 秒）。
    name_fallbacks = {row["ticker"]: row.get("name") or "" for group in screens for row in group["rows"]}
    name_fallbacks.update({item["ticker"]: item["stock_name"] for item in positions + us_favorites})
    names = us_market.display_names(name_fallbacks)
    holdings = [
        {"ticker": item["ticker"], "name": names[item["ticker"]],
         "quantity": item["quantity"], "average_cost": item["average_cost"]}
        for item in positions
    ]
    favorites = [
        {"ticker": item["ticker"], "name": names[item["ticker"]]}
        for item in us_favorites
    ]
    colors = favorites_store.get_colors()
    for item in holdings + favorites:
        item["color"] = colors.get(item["ticker"])
    tickers = [item["ticker"] for item in holdings + favorites]
    quotes = us_market.latest_quotes(tickers)
    # Same as the panel: during/after today's session, overlay today's bar
    # so far (one request for all rows), labelled with its as-of time.
    live = us_market.live_today(tickers) if tickers else {}
    live_bars = (live or {}).get("bars") or {}
    for item in holdings + favorites:
        quote = quotes.get(item["ticker"]) or {}
        item["close"], item["change_pct"] = quote.get("close"), quote.get("change_pct")
        bar = live_bars.get(item["ticker"])
        if bar and quote.get("trade_date", "") <= bar["trade_date"] and bar.get("close") is not None:
            previous = quote.get("prev_close") if quote.get("trade_date") == bar["trade_date"] else quote.get("close")
            item["close"] = bar["close"]
            item["change_pct"] = (bar["close"] / previous - 1) * 100 if previous else None
    if live_bars:
        as_of_label = us_market.as_of_label(live)
    else:
        latest_date = max((quote["trade_date"] for quote in quotes.values()), default="")
        as_of_label = f"{latest_date[5:]} 收盘" if latest_date else ""
    # 所有筛选组的最近收盘价也合在一起查一次。
    screen_quotes = us_market.latest_quotes(sorted({row["ticker"] for group in screens for row in group["rows"]}))
    for group in screens:
        group["rows"] = [
            {**row, "name": names[row["ticker"]], "color": colors.get(row["ticker"]),
             "close": (screen_quotes.get(row["ticker"]) or {}).get("close"),
             "change_pct": (screen_quotes.get(row["ticker"]) or {}).get("change_pct")}
            for row in group["rows"]
        ]
    return {"us_enabled": True, "us_holdings": holdings, "us_favorites": favorites,
            "us_as_of_label": as_of_label, "us_screens": screens}


def _resolve_quote_symbol(ticker: str) -> Optional[dict]:
    """A股 first (6-digit codes), then 美股 (Latin tickers, when this
    instance has Alpaca configured)."""
    return market_data.resolve_symbol(ticker) or us_market.resolve_symbol(ticker)


def _us_ledger_chart_markers(ticker: str) -> dict:
    """美股账本 (IBKR-synced) trades for one symbol, in the same marker shape
    the K-line's execution layer reads for A股 trades."""
    trades = [
        trade for trade in portfolio_store.get_us_stock_trades()
        if trade["ticker"] == ticker and trade["status"] == "active"
    ]
    executions = []
    for trade in sorted(trades, key=lambda item: item["occurred_at"]):
        occurred = trade["occurred_at"].astimezone(ZoneInfo("America/New_York"))
        executions.append({
            "trade_date": trade["trade_date"], "side": trade["side"], "quantity": float(trade["quantity"]),
            "price": trade["price"], "amount": trade["gross_amount"],
            "occurred_at": occurred.isoformat(), "occurred_time": occurred.strftime("%H:%M"),
            "created_at": trade["created_at"].astimezone(SHANGHAI).isoformat(), "source_event_id": None,
        })
    position = next((item for item in portfolio_store.get_us_stock_positions() if item["ticker"] == ticker), None)
    return {"executions": executions, "position": position}


def _us_quote_panel_context(symbol: dict) -> dict:
    ticker = symbol["ticker"]
    history = us_market.get_chart_history(ticker)
    # 盘中 (or after the close, before the evening sync stores it): today's
    # bar so far at the newest moment the free data allows, shown with its
    # own as-of time and never stored.
    live = us_market.live_today([ticker])
    live_bar = (live.get("bars") or {}).get(ticker) if live else None
    as_of_label = ""
    if live_bar and (not history or history[0]["trade_date"] <= live_bar["trade_date"]):
        # A stored row for the same day (an earlier partial, or the evening
        # sync's final bar) is replaced by the fresher read.
        if history and history[0]["trade_date"] == live_bar["trade_date"]:
            history = history[1:]
        previous_close = history[0]["close"] if history else None
        close = live_bar.get("close")
        history = [{
            **live_bar,
            "amount": (live_bar.get("vwap") or close or 0) * (live_bar.get("volume") or 0),
            "prev_close": previous_close,
            "change_pct": ((close / previous_close - 1) * 100) if close is not None and previous_close else None,
        }, *history]
        as_of_label = us_market.as_of_label(live)
    latest = history[0] if history else None
    markers = _us_ledger_chart_markers(ticker)
    position = markers["position"]
    market = {
        "history": history,
        "executions": markers["executions"],
        "position_cost": position["average_cost"] if position else None,
        "position_quantity": float(position["quantity"]) if position else None,
        "trendlines": chart_annotation_store.list_for_ticker(ticker),
        "vcp_match": None,
        "error": None if history else "暂时取不到这只股票的日线",
    }
    return {
        "stock": symbol,
        "market": market,
        "fact": {"close": latest["close"], "change_pct": latest["change_pct"], "trade_date": latest["trade_date"],
                 "as_of_label": as_of_label}
        if latest else None,
        "us_position": position,
        "is_favorite": favorites_store.is_us_favorite(ticker),
        "amount_currency": "USD",  # 成交额是美元，图表标成"亿美元"
        "dragon_tiger": {"events": []},
        "anomalies": [],
        "plan_day_markers": [],
    }


def _quote_panel_context(ticker: str) -> Optional[dict]:
    symbol = market_data.resolve_symbol(ticker)
    if not symbol:
        return None
    favorites_store.record_view(symbol["ticker"], symbol["name"], symbol["thscode"])
    # market and valuation each cost a separate outbound REST round-trip
    # (~1s apiece on a cold cache) and don't depend on each other's result —
    # running them concurrently instead of one after the other roughly
    # halves that wait for a cold page open.
    with ThreadPoolExecutor(max_workers=2) as executor:
        market_future = executor.submit(
            market_data.get_stock_research_market, [symbol["ticker"]], history_ticker=symbol["ticker"],
        )
        valuation_future = executor.submit(market_data.get_valuation_snapshot, symbol["thscode"])
        market = market_future.result()
        valuation = valuation_future.result()
    chart_markers = portfolio_store.get_ticker_chart_markers(symbol["ticker"])
    market["executions"] = chart_markers["executions"]
    market["position_cost"] = chart_markers["average_cost"]
    market["position_quantity"] = chart_markers["quantity"]
    market["trendlines"] = chart_annotation_store.list_for_ticker(symbol["ticker"])
    # Same "checked first, nothing downstream even runs when off" gate
    # get_strategy_workspace uses for 二进三 -- daily-close itself already
    # skips the scan entirely when this is off (see DailyCloseRunner), so
    # this is mostly a fast no-op read against an empty/frozen table, but
    # gating here too means a stale scan from before the feature was
    # disabled can never resurface on the chart.
    vcp_match = market_data.get_vcp_match_for_ticker(symbol["ticker"]) if plan_store.get_feature_settings()["vcp_enabled"] else None
    if vcp_match:
        vcp_close = (market["facts"].get(symbol["ticker"]) or {}).get("close")
        vcp_match = {**vcp_match, "is_breakout": bool(
            vcp_close is not None and vcp_match.get("pivot_price") and vcp_close >= vcp_match["pivot_price"]
        )}
    market["vcp_match"] = vcp_match
    dossier = stock_research_store.get_dossier(symbol["ticker"])
    # Same "which trading day's plan is next up right now" resolution the
    # rest of the app already uses for plan edits — before close (or before
    # today's review is marked done) that's still today; after, it's already
    # the next session, exactly matching how ensure_editable_plan_date and
    # the 个股档案/二进三候选 promotion flows decide this.
    plan_target_date = get_planning_context()["active_plan_date"]
    plan_view = plan_store.get_daily_plan(plan_target_date)
    # The full item (not just whether one exists) so 已加入计划 can open a
    # detail view of it -- same read-then-编辑 pattern 今日计划's own
    # watchlist cards already use (see daily_plan.html), not a separate
    # inert "done" state with no way back into what was actually written.
    plan_item = next((item for item in plan_view["items"] if item.get("ticker") == symbol["ticker"]), None)
    # plan_store rows carry a real date/datetime object for trade_date/
    # created_at/updated_at (fine for every other consumer, which reads
    # fields directly) -- but the plan-detail modal below sends the whole
    # item to the browser as JSON via |tojson, which json.dumps can't
    # serialize a date through. Only the fields the modal actually reads.
    plan_item_json = (
        {
            "item_id": plan_item["item_id"],
            "ticker": plan_item["ticker"],
            "trade_date": str(plan_item["trade_date"]),
            "theme": plan_item.get("theme", ""),
            "rationale": plan_item.get("rationale", ""),
            "trigger_condition": plan_item.get("trigger_condition", ""),
            "invalidation_condition": plan_item.get("invalidation_condition", ""),
            "planned_action": plan_item.get("planned_action", ""),
        }
        if plan_item else None
    )
    ticker_timeline = _ticker_timeline(symbol["ticker"])
    # K线上的"当日计划"徽标 (see plan-day-markers.js): every trading day this
    # ticker was ever added to 当日计划, with that same day's 临时记录/执行
    # attached so the badge's popover reads as "what was the plan, what
    # actually happened" without a second round trip on click -- reusing
    # ticker_timeline's already-JSON-safe entries (dates/timestamps already
    # cast to plain strings, see _ticker_timeline) rather than a fresh
    # get_timeline() call, since that's the exact same 临时记录/执行 data
    # this page already loaded once for the 临时记录 modal above.
    plan_history = plan_store.get_plan_history_for_ticker(symbol["ticker"])
    notes_by_plan_date: dict[str, list[dict]] = {}
    for entry in ticker_timeline["entries"]:
        notes_by_plan_date.setdefault(entry["trade_date"], []).append(entry)
    plan_day_markers = [
        {
            "date": item["trade_date"],
            "theme": item.get("theme") or "",
            "rationale": item.get("rationale") or "",
            "trigger_condition": item.get("trigger_condition") or "",
            "invalidation_condition": item.get("invalidation_condition") or "",
            "planned_action": item.get("planned_action") or "",
            "status": item.get("status") or "",
            "notes": notes_by_plan_date.get(item["trade_date"], []),
        }
        for item in plan_history
    ]
    # K线上的"龙虎榜"徽标/标记 (see dragon-tiger-markers.js): purely a read
    # against whatever's already cached (see MarketDataService.
    # get_dragon_tiger_history's docstring) -- no extra API call on a quote
    # page view.
    dragon_tiger = market_data.get_dragon_tiger_history(symbol["thscode"])
    # K线上的"异动"标记 (see anomaly-markers.js): stored days plus today's
    # live list, which is one shared, cached whole-market call.
    try:
        anomalies = market_data.get_anomaly_events(symbol["thscode"])
    except Exception:
        anomalies = []
    return {
        "stock": symbol,
        "market": market,
        "dragon_tiger": dragon_tiger,
        "anomalies": anomalies,
        "fact": market["facts"].get(symbol["ticker"]),
        "industry": market_data.get_industry_label(symbol["thscode"]),
        "concepts": market_data.get_stock_concepts(symbol["thscode"]),
        "valuation": valuation,
        "is_favorite": favorites_store.is_favorite(symbol["ticker"]),
        "is_tracked": stock_research_store.is_tracking(symbol["ticker"]),
        "has_dossier": dossier is not None,
        "thesis_change_options": stock_research_store.thesis_change_options,
        "ticker_notes": ticker_timeline,
        "plan_target_date": plan_target_date,
        "is_in_plan": plan_item is not None,
        "plan_item": plan_item_json,
        "plan_actions": plan_view["plan_actions"],
        "plan_day_markers": plan_day_markers,
    }


def _with_quote(item: dict, facts: dict, held_tickers: frozenset = frozenset()) -> dict:
    fact = facts.get(item["ticker"])
    return {
        **item,
        "close": fact.get("close") if fact else None,
        "change_pct": fact.get("change_pct") if fact else None,
        # Same red "当前持仓" marker 曾经买入过's own rows already show off
        # their own quantity field -- every OTHER list's items don't carry
        # a quantity at all, so this is resolved from a shared held-tickers
        # set instead (see _quote_watchlist_context, which is the only
        # caller that actually has a non-empty one).
        "is_held": item["ticker"] in held_tickers,
    }


def _with_pnl(item: dict, facts: dict) -> dict:
    """Live close + unrealized/total P&L on top of a portfolio_store position
    dict (needs its average_cost/quantity/realized_pnl fields) — shared by
    the quote-page sidebar's 曾经买入过 list and 今日总览's 当前持仓与处置
    module so the same stock's P&L can never read differently in the two
    places from two independently-maintained copies of this formula.

    unrealized_pnl is just this holding's own mark-to-market gain on the
    shares still held (close vs average_cost — unaffected by any earlier
    partial sells, since average_cost is already the weighted cost of what
    remains). total_pnl additionally folds in realized_pnl, which accumulates
    across this ticker's entire trade history and never resets even after a
    full buy/sell/rebuy cycle — appropriate for 曾经买入过's all-time track
    record, but NOT what 当前持仓与处置 wants to show as "this holding's P&L"."""
    quoted = _with_quote(item, facts)
    close = quoted["close"]
    unrealized = (close - item["average_cost"]) * item["quantity"] if close is not None and item["quantity"] > 0 else 0.0
    quoted["unrealized_pnl"] = round(unrealized, 2)
    quoted["total_pnl"] = round(item["realized_pnl"] + unrealized, 2)
    quoted["cost_return_pct"] = (
        round((close - item["average_cost"]) / item["average_cost"] * 100, 2)
        if close is not None and item["average_cost"] else None
    )
    quoted["market_value"] = round(close * item["quantity"], 2) if close is not None else None
    return quoted


def _build_favorite_groups(
    favorites: list[dict], colors: dict[str, str], facts: dict, held_tickers: frozenset = frozenset(),
) -> list[dict]:
    """Pure grouping logic, no DB/cache calls of its own — shared by
    _quote_watchlist_context (which already has a big `facts` covering
    every list at once) and _quote_favorites_section_context (which fetches
    a much smaller `facts` scoped to just 自选's own tickers), so toggling a
    favorite or its group never has to recompute anything for the OTHER
    unrelated lists in _quote_watchlist_context just to get this."""
    def with_quote(item: dict) -> dict:
        return {**_with_quote(item, facts, held_tickers), "color": colors.get(item["ticker"])}
    favorites_by_group: dict[str, list[dict]] = {}
    for item in favorites:
        favorites_by_group.setdefault(item["group_name"] or "未分组", []).append(with_quote(item))
    favorite_groups = [{"name": name, "items": items} for name, items in favorites_by_group.items()]
    favorite_groups.sort(key=lambda group: group["name"] == "未分组")
    return favorite_groups


def _with_us_color_facts(colors: dict[str, str], facts: dict) -> dict:
    """已标色 can hold 美股 too (Latin tickers). The A股 facts never cover
    them, so add each one's short company name and last settled close /
    change — the same numbers the 美股自选 rows show."""
    us_tickers = [ticker for ticker in colors if is_us_symbol(ticker) and ticker not in facts]
    if not us_tickers or not us_market.enabled:
        return facts
    quotes = us_market.latest_quotes(us_tickers)
    names = us_market.display_names({ticker: ticker for ticker in us_tickers})
    merged = dict(facts)
    for ticker in us_tickers:
        quote = quotes.get(ticker) or {}
        merged[ticker] = {"name": names[ticker],
                          "close": quote.get("close"), "change_pct": quote.get("change_pct")}
    return merged


def _build_colored_groups(
    colors: dict[str, str], facts: dict, held_tickers: frozenset = frozenset(),
) -> list[dict]:
    """Pure grouping logic, no DB/cache calls of its own — see
    _build_favorite_groups' own docstring for why this is split out from
    _quote_watchlist_context this way. STOCK_COLOR_PALETTE's own order (not
    insertion order into `colors`) keeps this stable across reloads instead
    of shuffling every time the colors dict happens to iterate differently."""
    colored_by_hex: dict[str, list[dict]] = {}
    for ticker, color in colors.items():
        stock_name = (facts.get(ticker) or {}).get("name") or ticker
        item = _with_quote({"ticker": ticker, "stock_name": stock_name}, facts, held_tickers)
        item["color"] = color
        colored_by_hex.setdefault(color, []).append(item)
    return [{"color": color, "items": colored_by_hex[color]} for color in STOCK_COLOR_PALETTE if color in colored_by_hex]


def _quote_favorites_section_context(active_ticker: Optional[str]) -> dict:
    """Just what 自选's own template fragment needs — used by the
    favorite/toggle and favorite/group routes so adding a favorite or
    moving it between groups doesn't have to pay for
    _quote_watchlist_context's much bigger union of every other list
    (跟踪池/涨停池/VCP候选/当日计划/...), none of which this action touches."""
    favorites = favorites_store.list()
    colors = favorites_store.get_colors()
    tickers = {item["ticker"] for item in favorites}
    facts = (
        market_data.get_stock_research_market(list(tickers), history_ticker=active_ticker, include_history=False)["facts"]
        if tickers else {}
    )
    held_tickers = frozenset(
        item["ticker"] for item in portfolio_store.get_traded_tickers() if item["quantity"] > 0
    )
    return {
        "active_ticker": active_ticker or None,
        "favorite_groups": _build_favorite_groups(favorites, colors, facts, held_tickers),
        "favorites_count": len(favorites),
        "favorite_group_names": favorites_store.list_group_names(),
    }


def _quote_colored_section_context(active_ticker: Optional[str]) -> dict:
    """Just what 已标色's own template fragment needs — see
    _quote_favorites_section_context's own docstring for why this exists
    separately from _quote_watchlist_context."""
    colors = favorites_store.get_colors()
    tickers = [ticker for ticker in colors if not is_us_symbol(ticker)]
    facts = (
        market_data.get_stock_research_market(tickers, history_ticker=active_ticker, include_history=False)["facts"]
        if tickers else {}
    )
    facts = _with_us_color_facts(colors, facts)
    held_tickers = frozenset(
        item["ticker"] for item in portfolio_store.get_traded_tickers() if item["quantity"] > 0
    )
    return {
        "active_ticker": active_ticker or None,
        "colored_groups": _build_colored_groups(colors, facts, held_tickers),
        "colored_count": len(colors),
    }


def _quote_watchlist_context(active_ticker: Optional[str]) -> dict:
    """Shared by the standalone watchlist async region for both the landing
    page and any loaded ticker — independent of whether a chart is showing."""
    favorites = favorites_store.list()
    tracking_pool = stock_research_store.get_pool(status="active")
    traded_tickers = portfolio_store.get_traded_tickers()
    # Every list in this sidebar wants to flag a currently-held position the
    # same way 曾经买入过's own rows already do off their own quantity field
    # — the other lists' items don't carry one, so this is resolved once
    # here and threaded through _with_quote instead.
    held_tickers = frozenset(item["ticker"] for item in traded_tickers if item["quantity"] > 0)
    # Include the active ticker itself — it was just recorded as viewed, so
    # it belongs at the top of "最近浏览" immediately, not only after leaving it.
    recent_views = favorites_store.list_recent(limit=100)
    feature_settings = plan_store.get_feature_settings()
    two_to_three_enabled = feature_settings["two_to_three_enabled"]
    vcp_enabled = feature_settings["vcp_enabled"]
    new_high_low_enabled = feature_settings["new_high_low_enabled"]
    volume_surge_enabled = feature_settings["volume_surge_enabled"]
    ma_bullish_turn_enabled = feature_settings["ma_bullish_turn_enabled"]
    macd_golden_cross_enabled = feature_settings["macd_golden_cross_enabled"]
    relative_strength_enabled = feature_settings["relative_strength_enabled"]
    volume_shrink_pullback_enabled = feature_settings["volume_shrink_pullback_enabled"]
    chip_breakout_enabled = feature_settings["chip_breakout_enabled"]
    # The quote page always wants the LIVE "what should I be watching right now"
    # candidate set, i.e. the session actively being planned for — not whatever
    # archive_date the 交易日档案 page happens to be sitting on (that stays on
    # today until today's review is marked complete, well after a new
    # candidate batch already exists for the next session post-close).
    strategy_workspace = (
        get_strategy_workspace(get_archive_context(selected_date=get_planning_context()["active_plan_date"]))
        if two_to_three_enabled else None
    )
    strategy_items = strategy_workspace["items"] if strategy_workspace else []
    limit_up_pool, limit_up_pool_date = market_data.get_latest_limit_up_pool()
    recent_limit_up_pool = market_data.get_recent_limit_up_pool()
    recent_dragon_tiger = market_data.get_recent_dragon_tiger()
    try:
        recent_anomaly_date, recent_anomalies = market_data.get_recent_anomaly_stocks()
    except Exception:
        recent_anomaly_date, recent_anomalies = None, []
    try:
        hot_stock_date, hot_stocks = market_data.get_sidebar_hot_stocks()
    except Exception:
        hot_stock_date, hot_stocks = None, []
    # Same "checked first, nothing downstream even runs when off" gate as
    # two_to_three_enabled above.
    vcp_candidates = market_data.get_recent_vcp_candidates() if vcp_enabled else []
    # An empty vcp_candidates right after the feature's been freshly
    # (re)enabled doesn't mean "scanned the whole window, found nothing" --
    # daily-close hasn't caught back up yet, so the sidebar's own empty-state
    # copy needs to tell those two apart (see vcp_scan_is_current's own
    # docstring). Only matters while the list is actually empty; skip the
    # extra query otherwise.
    vcp_scan_is_current = bool(vcp_candidates) or (vcp_enabled and market_data.vcp_scan_is_current())
    # Only a 3-day merge window (_screener_tab_context's own default is 1,
    # VCP's own get_recent_vcp_candidates default is 10) -- confirmed live
    # that a 10-day window produced well over a thousand merged names for
    # this strategy specifically (new-high/low is a much looser condition
    # than VCP's own pattern match); a breakout from a couple of days ago
    # that hasn't reversed is still relevant, so it's not a plain "today
    # only" signal like the other local screeners either -- see
    # _screener_tab_context's own docstring for that reasoning.
    new_high_low_candidates, new_high_low_scan_is_current = _screener_tab_context(
        "new_high_low", new_high_low_enabled, days=3,
    )
    # Split for display (see quote_watchlist.html's own subfilter pair,
    # same "one outer tab, two related sub-lists" pattern 涨停's own
    # 二进三候选/全部涨停池 subfilter already uses) -- 创新高 and 创新低 read as
    # two different questions (opportunity vs. risk), not one combined list.
    new_high_candidates = [item for item in new_high_low_candidates if item.get("signal_side") == "high"]
    new_low_candidates = [item for item in new_high_low_candidates if item.get("signal_side") == "low"]
    # Today-only (_screener_tab_context's own default days=1) -- all three
    # of these are "did this happen TODAY" transition signals, see that
    # function's own docstring for why merging in older days would dilute
    # rather than help.
    volume_surge_candidates, volume_surge_scan_is_current = _screener_tab_context(
        "volume_surge", volume_surge_enabled,
    )
    ma_bullish_turn_candidates, ma_bullish_turn_scan_is_current = _screener_tab_context(
        "ma_bullish_turn", ma_bullish_turn_enabled,
    )
    macd_golden_cross_candidates, macd_golden_cross_scan_is_current = _screener_tab_context(
        "macd_golden_cross", macd_golden_cross_enabled,
    )
    # A genuine ranking, not a one-time transition event -- a 3-day window
    # (matching new_high_low's own reasoning) so persistent leadership shows
    # up as a real hit_count instead of resetting to a single day's snapshot.
    relative_strength_candidates, relative_strength_scan_is_current = _screener_tab_context(
        "relative_strength", relative_strength_enabled, days=3,
    )
    volume_shrink_pullback_candidates, volume_shrink_pullback_scan_is_current = _screener_tab_context(
        "volume_shrink_pullback", volume_shrink_pullback_enabled,
    )
    chip_breakout_candidates, chip_breakout_scan_is_current = _screener_tab_context(
        "chip_breakout", chip_breakout_enabled,
    )
    # 当日计划 uses the SAME "what day is 'today' right now" resolution as
    # 今日总览 (advance_on_review_complete=False) — deliberately NOT the
    # active_plan_date used just above for 二进三候选. That one wants
    # tomorrow's forward-looking candidates as soon as today's review is
    # done; this one is "the plan I'm supposed to be executing right now",
    # which stays on today all evening until a new calendar day actually
    # starts, exactly like the 今日总览 page the user is already used to.
    daily_plan_date = get_archive_context(advance_on_review_complete=False)["archive_date"]
    # 当日计划 keeps the last 5 trading days' plan stocks visible, same idea
    # as 曾经买入过's month grouping below — today's own group is guaranteed a
    # slot (even with zero items, matching the old single-day empty state)
    # and always stays expanded; the other (older) days start collapsed and
    # are capped at 5 dates total including today.
    recent_plan_dates = plan_store.get_recent_plan_dates(limit=5)
    if daily_plan_date not in recent_plan_dates:
        recent_plan_dates = [daily_plan_date] + recent_plan_dates[:4]
    recent_plan_items_by_date = plan_store.get_daily_plan_items_batch(recent_plan_dates)
    recent_plan_items_by_date.setdefault(daily_plan_date, [])
    # A ticker-less item (allowed pre-stock-picker, when 股票代码 wasn't
    # required on the 添加计划股票 form) has no quote page to link to or
    # price to show, so it's not something this sidebar can display.
    recent_plan_items_by_date = {
        date: [item for item in items if item.get("ticker")]
        for date, items in recent_plan_items_by_date.items()
    }
    daily_plan_items = recent_plan_items_by_date[daily_plan_date]
    # Read before all_tickers below (not just before with_quote, where every
    # other section already needed it) so a stock colored while browsing
    # somewhere this sidebar has no other record of it at all (相似形态,
    # say) still gets its own live price resolved for 已标色 — otherwise
    # it would show up in that section with no name/price at all.
    colors = favorites_store.get_colors()
    all_tickers = (
        {item["ticker"] for item in favorites}
        | {item["ticker"] for item in tracking_pool}
        | {item["ticker"] for item in traded_tickers}
        | {item["ticker"] for item in recent_views}
        | {item["ticker"] for item in strategy_items}
        | {item["ticker"] for item in limit_up_pool}
        | {item["ticker"] for item in recent_limit_up_pool}
        | {item["ticker"] for item in recent_dragon_tiger}
        | {item["ticker"] for item in recent_anomalies}
        | {item["ticker"] for item in hot_stocks}
        | {item["ticker"] for item in vcp_candidates}
        | {item["ticker"] for item in new_high_low_candidates}
        | {item["ticker"] for item in volume_surge_candidates}
        | {item["ticker"] for item in ma_bullish_turn_candidates}
        | {item["ticker"] for item in macd_golden_cross_candidates}
        | {item["ticker"] for item in relative_strength_candidates}
        | {item["ticker"] for item in volume_shrink_pullback_candidates}
        | {item["ticker"] for item in chip_breakout_candidates}
        | {item["ticker"] for items in recent_plan_items_by_date.values() for item in items}
        | {ticker for ticker in colors if not is_us_symbol(ticker)}
    )
    # active_ticker also goes in as history_ticker here — it's not asking for
    # chart history (this call never reads that), just telling
    # get_stock_research_market which one ticker, if any, to freshen with
    # its own targeted fetch on top of the shared batch snapshot. Without
    # this, the sidebar card for whichever stock's quote page is currently
    # open would silently lag behind that same page's own live price.
    facts = (
        market_data.get_stock_research_market(
            list(all_tickers), history_ticker=active_ticker, include_history=False,
        )["facts"]
        if all_tickers else {}
    )

    def with_quote(item: dict) -> dict:
        return {**_with_quote(item, facts, held_tickers), "color": colors.get(item["ticker"])}

    noted_tickers = plan_store.get_tickers_with_manual_notes()

    def with_notes_flag(item: dict) -> dict:
        return {**with_quote(item), "has_notes": item["ticker"] in noted_tickers}

    def with_pnl(item: dict) -> dict:
        return {**_with_pnl(item, facts), "color": colors.get(item["ticker"])}

    def with_vcp_status(item: dict) -> dict:
        # A confirmed match's own gates stop holding the moment price moves
        # (see get_recent_vcp_candidates' is_stale), but "stale" alone can't
        # tell a genuine breakout apart from one that just broke down and
        # failed — both simply stop re-matching. Comparing today's live price
        # against the pivot price recorded at match time recovers that: at
        # or above pivot is the successful outcome this whole feature exists
        # to flag, so it overrides the generic "已失效" styling even if the
        # stock hasn't re-matched (freshly-computed) in a day or two.
        quoted = with_quote(item)
        close = quoted["close"]
        pivot_price = item.get("pivot_price")
        quoted["is_breakout"] = bool(close is not None and pivot_price and close >= pivot_price)
        return quoted

    favorite_groups = _build_favorite_groups(favorites, colors, facts, held_tickers)

    # 曾经买入过 groups by the calendar month of each ticker's own last_buy_date
    # (already the list's sort key, so items land in each month bucket in the
    # same most-recent-buy-first order). Only the group matching the actual
    # current month starts expanded — a quiet month (nothing bought yet) means
    # every group starts collapsed, not "whichever is newest" as a fallback.
    traded_with_pnl = [with_pnl(item) for item in traded_tickers]
    current_month = datetime.now(SHANGHAI).strftime("%Y-%m")
    traded_by_month: dict[str, list[dict]] = {}
    for item in traded_with_pnl:
        traded_by_month.setdefault(item["last_buy_date"][:7], []).append(item)
    traded_month_groups = [
        {"month": month, "items": items, "is_current": month == current_month}
        for month, items in sorted(traded_by_month.items(), reverse=True)
    ]

    # Today's group is never collapsible (the template renders it outside the
    # <details> list entirely, see quote_watchlist.html) — only the other,
    # older days need an is_current-equivalent flag, which they never get.
    daily_plan_date_groups = [
        {"date": date, "items": [with_quote(item) for item in items]}
        for date, items in sorted(recent_plan_items_by_date.items(), reverse=True)
        if date != daily_plan_date
    ]

    # 已标色 — every ticker carrying a personal color tag, wherever it came
    # from (自选/跟踪池/相似形态 search/...), grouped by that color rather
    # than by whatever list originally surfaced it.
    colored_groups = _build_colored_groups(colors, _with_us_color_facts(colors, facts), held_tickers)

    return {
        "active_ticker": active_ticker or None,
        "favorite_groups": favorite_groups,
        "favorites_count": len(favorites),
        "favorite_group_names": favorites_store.list_group_names(),
        "tracking_pool": [with_quote(item) for item in tracking_pool],
        "traded_tickers": traded_with_pnl,
        "traded_month_groups": traded_month_groups,
        "recent_views": [with_notes_flag(item) for item in recent_views],
        "two_to_three_enabled": two_to_three_enabled,
        "strategy_target_date": strategy_workspace["target_date"] if strategy_workspace else None,
        "strategy_empty_message": strategy_workspace["empty_message"] if strategy_workspace else None,
        "strategy_candidates": [with_quote(item) for item in strategy_items],
        "limit_up_pool": [with_quote(item) for item in limit_up_pool],
        "limit_up_pool_date": limit_up_pool_date,
        "recent_limit_up_pool": [with_quote(item) for item in recent_limit_up_pool],
        "recent_dragon_tiger": [with_quote(item) for item in recent_dragon_tiger],
        "recent_anomalies": [with_quote(item) for item in recent_anomalies],
        "recent_anomaly_date": recent_anomaly_date,
        "hot_stocks": [with_quote(item) for item in hot_stocks],
        "hot_stock_date": hot_stock_date,
        "daily_plan_items": [with_quote(item) for item in daily_plan_items],
        "daily_plan_date": daily_plan_date,
        "daily_plan_date_groups": daily_plan_date_groups,
        "vcp_enabled": vcp_enabled,
        "vcp_scan_is_current": vcp_scan_is_current,
        "vcp_candidates": [with_vcp_status(item) for item in vcp_candidates],
        "new_high_low_enabled": new_high_low_enabled,
        "new_high_low_scan_is_current": new_high_low_scan_is_current,
        "new_high_candidates": [with_quote(item) for item in new_high_candidates],
        "new_low_candidates": [with_quote(item) for item in new_low_candidates],
        "volume_surge_enabled": volume_surge_enabled,
        "volume_surge_scan_is_current": volume_surge_scan_is_current,
        "volume_surge_candidates": [with_quote(item) for item in volume_surge_candidates],
        "ma_bullish_turn_enabled": ma_bullish_turn_enabled,
        "ma_bullish_turn_scan_is_current": ma_bullish_turn_scan_is_current,
        "ma_bullish_turn_candidates": [with_quote(item) for item in ma_bullish_turn_candidates],
        "macd_golden_cross_enabled": macd_golden_cross_enabled,
        "macd_golden_cross_scan_is_current": macd_golden_cross_scan_is_current,
        "macd_golden_cross_candidates": [with_quote(item) for item in macd_golden_cross_candidates],
        "relative_strength_enabled": relative_strength_enabled,
        "relative_strength_scan_is_current": relative_strength_scan_is_current,
        "relative_strength_candidates": [with_quote(item) for item in relative_strength_candidates],
        "volume_shrink_pullback_enabled": volume_shrink_pullback_enabled,
        "volume_shrink_pullback_scan_is_current": volume_shrink_pullback_scan_is_current,
        "volume_shrink_pullback_candidates": [with_quote(item) for item in volume_shrink_pullback_candidates],
        "chip_breakout_enabled": chip_breakout_enabled,
        "chip_breakout_scan_is_current": chip_breakout_scan_is_current,
        "chip_breakout_candidates": [with_quote(item) for item in chip_breakout_candidates],
        **_us_watchlist_context(),
        "stock_color_palette": STOCK_COLOR_PALETTE,
        "colored_groups": colored_groups,
        "colored_count": len(colors),
    }


@app.get("/quote", response_class=HTMLResponse)
def quote_landing(request: Request):
    tracking_pool = stock_research_store.get_pool(status="active")
    if tracking_pool:
        return RedirectResponse(url=f"/quote/{tracking_pool[0]['ticker']}")
    return templates.TemplateResponse(
        request=request, name="quote.html",
        context={"stock": None, "active_page": "quote", "form_token": FORM_TOKEN},
    )


@app.get("/quote/search")
def quote_search(q: str = Query(default="")):
    results = market_data.search_local_symbols(q)
    # 美股 matches after the A股 ones (a Latin-letter query is usually a US
    # ticker; a digit or Chinese query never matches any US row).
    return JSONResponse(results + us_market.search(q, limit=max(3, 8 - len(results))))


@app.get("/quote/watchlist", response_class=HTMLResponse)
def quote_watchlist(request: Request, active: Optional[str] = Query(default=None)):
    context = _quote_watchlist_context(active)
    return templates.TemplateResponse(request=request, name="partials/quote_watchlist.html", context=context)


@app.get("/quote/watchlist/prices")
def quote_watchlist_prices(tickers: str = Query(...)):
    """Price-only refresh for whichever rows the sidebar already has on
    screen -- deliberately NOT the same full-HTML reload quote_watchlist
    above does. That reload replaces every row's own DOM node (all ~9
    sections, hidden ones included) just to pick up new prices, which was
    confirmed to be what destroyed and rebuilt the row a user's cursor
    happened to be sitting on, wiping out its hover state (see
    switchQuoteTicker's own comment for the history). This only ever
    returns numbers for the JS side to patch into EXISTING elements in
    place, so no row is ever rebuilt just because the market moved.

    refresh=True (not the default passive shared-cache read): this route
    only ever fires on an explicit user action (switching stocks, or the
    chart's own 刷新 button -- see switchQuoteTicker), never a background
    poll, so paying for one targeted live fetch of exactly these tickers
    each time is the actual point, not something to cache around.

    Whichever of these tickers is also a 曾经买入过 position gets its
    total_pnl included too, computed via the exact same _with_pnl formula
    the full sidebar render already uses -- that row shows a derived P&L
    figure, not a plain price/change%, so this route's own price patch was
    never touching it (see initializeQuoteInitialPanelLoad's sibling,
    watchlist.js's refreshWatchlistPrices, which only ever looked for
    .quote-watchlist-price): 曾经买入过's own numbers just sat frozen at
    whatever they were on the last full sidebar render until now."""
    # Only 6-digit A股 codes have a live A股 quote; 美股 rows show the last
    # settled daily bar and are left as rendered.
    ticker_list = [t for t in tickers.split(",") if t.isdigit() and len(t) == 6]
    facts = (
        market_data.get_stock_research_market(ticker_list, include_history=False, refresh=True)["facts"]
        if ticker_list else {}
    )
    traded_by_ticker = {item["ticker"]: item for item in portfolio_store.get_traded_tickers()}
    result = {}
    for ticker, fact in facts.items():
        entry = {"close": fact.get("close"), "change_pct": fact.get("change_pct")}
        position = traded_by_ticker.get(ticker)
        if position:
            entry["total_pnl"] = _with_pnl(position, facts)["total_pnl"]
        result[ticker] = entry
    return JSONResponse(result)


@app.get("/quote/{ticker}", response_class=HTMLResponse)
def quote_page(
    ticker: str, request: Request,
    return_to: Optional[str] = Query(default=None), return_label: Optional[str] = Query(default=None),
):
    symbol = _resolve_quote_symbol(ticker)
    if not symbol:
        raise HTTPException(status_code=404, detail="没有找到这只股票")
    return templates.TemplateResponse(
        request=request, name="quote.html",
        context={
            "stock": symbol, "active_page": "quote", "form_token": FORM_TOKEN,
            "return_to": _safe_return_to(return_to), "return_label": (return_label or "")[:40],
        },
    )


@app.get("/quote/{ticker}/panel", response_class=HTMLResponse)
def quote_panel(ticker: str, request: Request):
    us_symbol = None if market_data.resolve_symbol(ticker) else us_market.resolve_symbol(ticker)
    if us_symbol:
        return templates.TemplateResponse(
            request=request, name="partials/quote_panel_us.html", context=_us_quote_panel_context(us_symbol),
        )
    context = _quote_panel_context(ticker)
    if not context:
        raise HTTPException(status_code=404, detail="没有找到这只股票")
    return templates.TemplateResponse(request=request, name="partials/quote_panel.html", context=context)


@app.post("/quote/{ticker}/us-favorite/toggle")
def quote_us_favorite_toggle(ticker: str):
    symbol = us_market.resolve_symbol(ticker)
    if not symbol:
        raise HTTPException(status_code=404, detail="没有找到这只美股")
    return JSONResponse({"is_favorite": favorites_store.toggle_us(symbol["ticker"], symbol["name"])})


@app.post("/quote/{ticker}/favorite/toggle")
def quote_favorite_toggle(ticker: str, active: str = Query(default="")):
    symbol = market_data.resolve_symbol(ticker)
    if not symbol:
        raise HTTPException(status_code=404, detail="没有找到这只股票")
    is_favorite = favorites_store.toggle(symbol["ticker"], symbol["name"], symbol["thscode"])
    # Bundles 自选's own re-rendered section into this same response (rather
    # than making the frontend do a second round trip, or — worse — reload
    # the WHOLE sidebar just to reflect one row's favorite state) — see
    # _quote_favorites_section_context's own docstring for why this is a
    # dedicated lightweight builder instead of _quote_watchlist_context.
    context = _quote_favorites_section_context(active or None)
    favorites_html = templates.env.get_template("partials/quote_favorites_section.html").render(context)
    return JSONResponse({"is_favorite": is_favorite, "favorites_html": favorites_html})


@app.post("/quote/{ticker}/favorite/group", response_class=HTMLResponse)
def quote_favorite_group(ticker: str, request: Request, group: str = Query(default=""), active: str = Query(default="")):
    symbol = market_data.resolve_symbol(ticker)
    if not symbol:
        raise HTTPException(status_code=404, detail="没有找到这只股票")
    favorites_store.set_group(symbol["ticker"], group)
    context = _quote_favorites_section_context(active or None)
    return templates.TemplateResponse(request=request, name="partials/quote_favorites_section.html", context=context)


@app.post("/quote/{ticker}/color", response_class=HTMLResponse)
def quote_set_color(ticker: str, request: Request, color: str = Query(default=""), active: str = Query(default="")):
    """A purely personal visual tag, independent of favorites/tracking (see
    STOCK_COLOR_PALETTE's own docstring) -- set from a click on any stock
    row's ribbon in the quote page's sidebar. Re-renders only 已标色's own
    section (not the whole sidebar, see _quote_colored_section_context) --
    every OTHER list's own ribbon for this ticker is patched locally by the
    frontend instead (see applyColor in watchlist.js), which is cheaper and
    doesn't need a render round-trip at all for those."""
    # 美股也能标色：A 股代码是 6 位数字、美股是字母，存在同一张表里不会冲突。
    symbol = market_data.resolve_symbol(ticker) or us_market.resolve_symbol(ticker)
    if not symbol:
        raise HTTPException(status_code=404, detail="没有找到这只股票")
    try:
        if color:
            favorites_store.set_color(symbol["ticker"], color)
        else:
            favorites_store.clear_color(symbol["ticker"])
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    context = _quote_colored_section_context(active or None)
    return templates.TemplateResponse(request=request, name="partials/quote_colored_section.html", context=context)


@app.post("/quote/favorites/batch-remove", response_class=HTMLResponse)
def quote_favorites_batch_remove(
    request: Request, tickers: list[str] = Query(default=[]), active: str = Query(default=""),
):
    """批量取消自选 — the sidebar's own 批量管理 action. Re-renders 自选's own
    section same as quote_favorite_group above, so the removed rows
    disappear immediately without touching the rest of the sidebar."""
    favorites_store.remove_many(tickers)
    context = _quote_favorites_section_context(active or None)
    return templates.TemplateResponse(request=request, name="partials/quote_favorites_section.html", context=context)


@app.post("/quote/tracking/reorder")
def quote_tracking_reorder(tickers: list[str] = Query(default=[])):
    """Persists a drag-and-dropped 个股跟踪 order. The sidebar has already
    moved the rows itself for instant feedback — this just needs to save
    it, not re-render anything back."""
    stock_research_store.reorder_pool(tickers)
    return JSONResponse({"ok": True})


@app.get("/quote/{ticker}/history")
def quote_history(ticker: str, before: str = Query(...)):
    us_symbol = None if market_data.resolve_symbol(ticker) else us_market.resolve_symbol(ticker)
    if us_symbol:
        return JSONResponse(us_market.get_history_before(us_symbol["ticker"], before))
    if not market_data.resolve_symbol(ticker):
        raise HTTPException(status_code=404, detail="没有找到这只股票")
    return JSONResponse(market_data.get_stock_history_before(ticker, before))


@app.get("/quote/{ticker}/financials", response_class=HTMLResponse)
def quote_financials(request: Request, ticker: str):
    symbol = market_data.resolve_symbol(ticker)
    if not symbol:
        raise HTTPException(status_code=404, detail="没有找到这只股票")
    overview = market_data.get_financial_overview(symbol["thscode"])
    return templates.TemplateResponse(
        request=request, name="partials/financials_overview.html", context={"overview": overview},
    )


@app.get("/quote/{ticker}/chip-basis")
def quote_chip_basis(ticker: str):
    """筹码分布的计算依据：估算的流通股本（见 get_float_share_estimate）。
    只在图表上打开「筹码」时才请求。"""
    symbol = market_data.resolve_symbol(ticker)
    if not symbol:
        raise HTTPException(status_code=404, detail="没有找到这只股票")
    return JSONResponse(market_data.get_float_share_estimate(symbol["thscode"]))


@app.get("/quote/{ticker}/similar-patterns", response_class=HTMLResponse)
def quote_similar_patterns(
    request: Request, ticker: str,
    start_date: str = Query(...), end_date: str = Query(...),
    scope: str = Query(default="all", pattern="^(all|tracking|favorites)$"),
):
    symbol = market_data.resolve_symbol(ticker)
    if not symbol:
        us_symbol = us_market.resolve_symbol(ticker)
        if not us_symbol:
            raise HTTPException(status_code=404, detail="没有找到这只股票")
        return _us_similar_patterns_response(request, us_symbol, start_date, end_date, scope)
    universe_thscodes = None
    if scope == "tracking":
        universe_thscodes = [item["thscode"] for item in stock_research_store.get_pool(status="active")]
    elif scope == "favorites":
        universe_thscodes = [item["thscode"] for item in favorites_store.list()]
    error_message = None
    try:
        result = market_data.find_similar_patterns(ticker, start_date, end_date, universe_thscodes=universe_thscodes)
    except ValueError as exc:
        result = {"ref_len": None, "start_date": start_date, "end_date": end_date, "results": []}
        error_message = str(exc)
    colors = favorites_store.get_colors()
    for item in result["results"]:
        item["color"] = colors.get(item["ticker"])
    context = {
        "ref_ticker": symbol["ticker"], "scope": scope,
        "start_date": result["start_date"], "end_date": result["end_date"],
        "ref_len": result["ref_len"], "results": result["results"], "error_message": error_message,
    }
    return templates.TemplateResponse(request=request, name="partials/quote_similar_panel.html", context=context)


def _us_similar_patterns_response(request: Request, us_symbol: dict, start_date: str, end_date: str, scope: str):
    """美股找相似: 全市场 (liquidity-filtered) or 美股自选. 跟踪池 is A股-only,
    so a stale 'tracking' scope (e.g. restored from an A股 search) falls back
    to 全市场."""
    if scope == "tracking":
        scope = "all"
    universe_symbols = [item["ticker"] for item in favorites_store.list_us()] if scope == "favorites" else None
    error_message = None
    try:
        result = us_market.find_similar_patterns(
            us_symbol["ticker"], start_date, end_date, universe_symbols=universe_symbols,
        )
    except ValueError as exc:
        result = {"ref_len": None, "start_date": start_date, "end_date": end_date, "results": []}
        error_message = str(exc)
    context = {
        "ref_ticker": us_symbol["ticker"], "scope": scope, "is_us": True,
        "start_date": result["start_date"], "end_date": result["end_date"],
        "ref_len": result["ref_len"], "results": result["results"], "error_message": error_message,
    }
    return templates.TemplateResponse(request=request, name="partials/quote_similar_panel.html", context=context)


def _validate_trendline_color(color: Optional[str]) -> None:
    if color is not None and not re.fullmatch(r"#[0-9a-fA-F]{6}", color):
        raise HTTPException(status_code=422, detail="颜色格式不正确，应为 #rrggbb")


def _validate_trendline_path(path: Optional[str]) -> Optional[list]:
    """画笔工具的自由路径——一串 [date, price, fraction] 采样点，序列化成 JSON
    字符串走 query 参数（跟这个接口其它字段的传参方式一致）。fraction 是这个点
    在自己所在那根K线柱子里的横向偏移（-0.5~0.5，0 是柱子正中间）——因为图表
    的时间轴一天只有一个刻度，光靠 date 还原不出同一根柱子内部的横向细节，
    fraction 就是补回这段精度的（见前端 pixelToBrushPoint 的注释）；旧格式的
    两元素点也认，fraction 缺省当 0。前端已经把单次画笔限制在 300 个点以内，
    这里的 500 上限只是后端兜底，不是正常路径会触达的边界。"""
    if path is None:
        return None
    try:
        parsed = json.loads(path)
    except (json.JSONDecodeError, TypeError):
        raise HTTPException(status_code=422, detail="画笔路径格式不正确") from None
    if not isinstance(parsed, list) or not (2 <= len(parsed) <= 500):
        raise HTTPException(status_code=422, detail="画笔路径格式不正确")
    for point in parsed:
        if (
            not isinstance(point, list) or len(point) not in (2, 3)
            or not isinstance(point[0], str)
            or not isinstance(point[1], (int, float)) or isinstance(point[1], bool)
            or (len(point) == 3 and (not isinstance(point[2], (int, float)) or isinstance(point[2], bool)))
        ):
            raise HTTPException(status_code=422, detail="画笔路径格式不正确")
    return parsed


@app.post("/quote/{ticker}/trendlines")
def quote_trendlines_add(
    ticker: str,
    point1_date: str = Query(...), point1_price: float = Query(...),
    point2_date: str = Query(...), point2_price: float = Query(...),
    color: str = Query(default="#f8b84e"), width: int = Query(default=2, ge=1, le=6),
    kind: str = Query(default="trend", pattern="^(trend|horizontal|note|text|channel|price-range|date-range|date-price-range|brush)$"),
    text: str = Query(default="", max_length=120),
    point3_date: Optional[str] = Query(default=None), point3_price: Optional[float] = Query(default=None),
    point4_date: Optional[str] = Query(default=None), point4_price: Optional[float] = Query(default=None),
    font_size: Optional[int] = Query(default=None, ge=8, le=40),
    path: Optional[str] = Query(default=None),
):
    symbol = _resolve_quote_symbol(ticker)
    if not symbol:
        raise HTTPException(status_code=404, detail="没有找到这只股票")
    _validate_trendline_color(color)
    parsed_path = _validate_trendline_path(path)
    line = chart_annotation_store.add(
        symbol["ticker"], point1_date, point1_price, point2_date, point2_price,
        color=color, width=width, kind=kind, text=text,
        point3_date=point3_date, point3_price=point3_price,
        point4_date=point4_date, point4_price=point4_price,
        font_size=font_size, path=parsed_path,
    )
    return JSONResponse(line)


@app.patch("/quote/{ticker}/trendlines/{line_id}")
def quote_trendlines_update(
    ticker: str, line_id: str,
    point1_date: Optional[str] = Query(default=None), point1_price: Optional[float] = Query(default=None),
    point2_date: Optional[str] = Query(default=None), point2_price: Optional[float] = Query(default=None),
    color: Optional[str] = Query(default=None), width: Optional[int] = Query(default=None, ge=1, le=6),
    locked: Optional[bool] = Query(default=None), text: Optional[str] = Query(default=None, max_length=120),
    point3_date: Optional[str] = Query(default=None), point3_price: Optional[float] = Query(default=None),
    point4_date: Optional[str] = Query(default=None), point4_price: Optional[float] = Query(default=None),
    font_size: Optional[int] = Query(default=None, ge=8, le=40),
    path: Optional[str] = Query(default=None),
):
    symbol = _resolve_quote_symbol(ticker)
    if not symbol:
        raise HTTPException(status_code=404, detail="没有找到这只股票")
    _validate_trendline_color(color)
    parsed_path = _validate_trendline_path(path)
    fields = {
        "point1_date": point1_date, "point1_price": point1_price,
        "point2_date": point2_date, "point2_price": point2_price,
        "color": color, "width": width, "locked": locked, "text": text,
        "point3_date": point3_date, "point3_price": point3_price,
        "point4_date": point4_date, "point4_price": point4_price,
        "font_size": font_size, "path": parsed_path,
    }
    fields = {key: value for key, value in fields.items() if value is not None}
    line = chart_annotation_store.update(symbol["ticker"], line_id, **fields)
    if line is None:
        raise HTTPException(status_code=404, detail="没有找到这条画线")
    return JSONResponse(line)


@app.delete("/quote/{ticker}/trendlines/{line_id}")
def quote_trendlines_delete(ticker: str, line_id: str):
    symbol = _resolve_quote_symbol(ticker)
    if not symbol:
        raise HTTPException(status_code=404, detail="没有找到这只股票")
    chart_annotation_store.delete(symbol["ticker"], line_id)
    return JSONResponse({"ok": True})


@app.post("/quote/strategy-candidates/{candidate_id}/plan")
async def quote_plan_strategy_candidate(candidate_id: str, request: Request):
    """Same underlying action as 交易日档案's "筛入次日计划", reachable from
    the quote page's 二进三候选 tab — a plain JSON contract instead of the
    HTML-fragment response that endpoint returns, since there's no matching
    DOM here to swap it into."""
    form = await read_local_form(request)
    target_date = form.get("target_date", "")
    try:
        if target_date != get_planning_context()["active_plan_date"]:
            raise ValueError("历史计划为只读状态，不能直接修改")
        plan_store.add_strategy_candidate_to_plan(
            target_date=target_date,
            candidate_id=candidate_id,
            theme=form.get("theme", ""),
            rationale=form.get("rationale", ""),
            trigger_condition=form.get("trigger_condition", ""),
            invalidation_condition=form.get("invalidation_condition", ""),
            planned_action=form.get("planned_action", "突破确认"),
        )
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    return JSONResponse({"ok": True})


@app.post("/quote/{ticker}/track")
async def quote_track_stock(ticker: str, request: Request):
    """Same underlying action as 个股跟踪's "加入跟踪池", reachable from the
    quote page's favorite-star area — a plain JSON contract instead of the
    redirect that endpoint returns, since the quote page never does full
    page navigations for its own actions."""
    form = await read_local_form(request)
    try:
        symbol = market_data.resolve_symbol(ticker)
        if not symbol:
            raise ValueError("未找到该股票")
        market_data.validate_cached_stock_identity(symbol["ticker"], symbol["name"])
        stock_research_store.add_stock(
            ticker=symbol["ticker"], stock_name=symbol["name"], thscode=symbol["thscode"],
            theme=form.get("theme", ""), followed_date=datetime.now(SHANGHAI).strftime("%Y-%m-%d"),
            initial_thesis="", start_reason=form.get("start_reason", ""),
        )
    except (ValueError, TypeError) as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    return JSONResponse({"ok": True})


@app.post("/quote/{ticker}/untrack")
async def quote_untrack_stock(ticker: str, request: Request):
    """停止跟踪 from 专业看盘 (the action dropdown or a 个股跟踪 sidebar row):
    same change_status(archived) as 个股档案's own 跟踪状态 form, so the
    current 跟踪周期 closes with this reason and every record stays."""
    form = await read_local_form(request)
    try:
        stock_research_store.change_status(
            ticker=ticker, status="archived", reason=form.get("reason", ""),
            change_date=datetime.now(SHANGHAI).strftime("%Y-%m-%d"),
        )
    except (ValueError, TypeError) as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    return JSONResponse({"ok": True})


@app.post("/quote/{ticker}/notes")
async def quote_save_ticker_note(ticker: str, request: Request):
    """临时记录 modal on the quote page — same underlying 快速记一条 action
    and table as 交易日档案's own quick-record form (add_intraday_event),
    just a plain JSON contract instead of an htmx panel re-render, and the
    stock is already known from the page itself rather than typed/searched."""
    symbol = market_data.resolve_symbol(ticker)
    if not symbol:
        return JSONResponse({"ok": False, "error": "没有找到这只股票"}, status_code=404)
    form = await read_local_form(request)
    try:
        plan_store.add_intraday_event(
            # Same "which trading day is this actually" resolution 今日总览
            # uses — not the literal calendar date, which after midnight (or
            # over a weekend) can land on a date that's neither today's nor
            # tomorrow's default view, orphaning the note nowhere reachable.
            trade_date=get_archive_context(advance_on_review_complete=False)["archive_date"],
            occurred_time=datetime.now(SHANGHAI).strftime("%H:%M"),
            event_type="stock_observation",
            stock_name=symbol["name"], ticker=symbol["ticker"], thscode=symbol["thscode"],
            content=form.get("content", ""),
            thesis_change=form.get("thesis_change", ""), next_signal=form.get("next_signal", ""),
            risk_note=form.get("risk_note", ""), tags=form.get("tags", ""),
        )
    except (ValueError, TypeError) as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    return JSONResponse({"ok": True, "notes": _ticker_timeline(symbol["ticker"])})


@app.post("/quote/{ticker}/plan")
async def quote_add_to_plan(ticker: str, request: Request):
    """加入当日计划 button on the quote page — same underlying add_watchlist_item
    action as 交易日档案's own "添加计划股票" form (and, when this ticker
    happens to also be today's 二进三候选, the same one that button uses too
    — see add_watchlist_item's own candidate-linking), just a plain JSON
    contract, and trade_date resolved server-side rather than trusting a
    hidden field the page could have gone stale on."""
    symbol = market_data.resolve_symbol(ticker)
    if not symbol:
        return JSONResponse({"ok": False, "error": "没有找到这只股票"}, status_code=404)
    target_date = get_planning_context()["active_plan_date"]
    form = await read_local_form(request)
    fields = {
        "theme": form.get("theme", ""), "rationale": form.get("rationale", ""),
        "trigger_condition": form.get("trigger_condition", ""),
        "invalidation_condition": form.get("invalidation_condition", ""),
        "planned_action": form.get("planned_action", "观察"),
    }
    try:
        item_id = plan_store.add_watchlist_item(
            trade_date=target_date, thscode=symbol["thscode"], ticker=symbol["ticker"],
            name=symbol["name"], **fields,
        )
    except (ValueError, TypeError) as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    return JSONResponse({"ok": True, "target_date": target_date, "item_id": item_id, "item": fields})


@app.post("/quote/{ticker}/plan/{item_id}")
async def quote_update_plan_item(ticker: str, item_id: str, request: Request):
    """编辑 an already-added 已加入计划 item from the quote page's own detail
    modal — same underlying update_watchlist_item action as 今日计划's inline
    editor (see edit_plan_watchlist_item), just a plain JSON contract and
    trade_date resolved server-side, matching quote_add_to_plan right above.
    ticker is unused beyond routing/readability -- item_id is what actually
    identifies the row, same as the 今日计划 editor."""
    target_date = get_planning_context()["active_plan_date"]
    form = await read_local_form(request)
    fields = {
        "theme": form.get("theme", ""), "rationale": form.get("rationale", ""),
        "trigger_condition": form.get("trigger_condition", ""),
        "invalidation_condition": form.get("invalidation_condition", ""),
        "planned_action": form.get("planned_action", ""),
    }
    try:
        plan_store.update_watchlist_item(trade_date=target_date, item_id=item_id, **fields)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    return JSONResponse({"ok": True, "item": fields})


@app.post("/stocks/{ticker}/plan")
async def promote_stock_to_plan(ticker: str, request: Request):
    form = await read_local_form(request)
    try:
        dossier = stock_research_store.get_dossier(ticker)
        if not dossier:
            raise ValueError("没有找到对应的个股档案")
        if dossier["tracking_status"] == "archived":
            raise ValueError("已归档股票需要先重新开启跟踪周期")
        trade_date = form.get("trade_date", "")
        if trade_date != get_planning_context()["plan_date"]:
            raise ValueError("只能从个股档案加入当前待执行交易计划")
        plan_store.add_watchlist_item(
            trade_date=trade_date, thscode=dossier.get("thscode") or "", ticker=dossier["ticker"],
            name=dossier["stock_name"], theme=form.get("theme", ""), rationale=form.get("rationale", ""),
            trigger_condition=form.get("trigger_condition", ""),
            invalidation_condition=form.get("invalidation_condition", ""),
            planned_action=form.get("planned_action", ""),
        )
        if dossier["tracking_status"] == "tracking":
            stock_research_store.change_status(
                ticker=ticker, status="focused", reason="升级为当前交易计划重点关注",
                change_date=datetime.now(SHANGHAI).strftime("%Y-%m-%d"),
            )
    except (ValueError, TypeError) as exc:
        return _research_redirect(ticker, error=str(exc))
    return _research_redirect(ticker, message=f"已加入 {trade_date} 交易计划，并升级为重点关注")


@app.post("/stocks/{ticker}/profile")
async def update_stock_profile(ticker: str, request: Request):
    form = await read_local_form(request)
    try:
        stock_research_store.save_profile(
            ticker=ticker, stock_name=form.get("stock_name", ""), thscode=form.get("thscode", ""),
            theme=form.get("theme", ""), initial_thesis=form.get("initial_thesis", ""),
            catalysts=form.get("catalysts", ""), risk_factors=form.get("risk_factors", ""),
            invalidation_condition=form.get("invalidation_condition", ""),
        )
    except (ValueError, TypeError) as exc:
        return _research_redirect(ticker, error=str(exc))
    return _research_redirect(ticker, message="个股研究框架已保存")


@app.post("/stocks/{ticker}/status")
async def update_stock_tracking_status(ticker: str, request: Request):
    form = await read_local_form(request)
    try:
        stock_research_store.change_status(
            ticker=ticker, status=form.get("status", ""), reason=form.get("reason", ""),
            change_date=form.get("change_date", ""),
        )
    except (ValueError, TypeError) as exc:
        return _research_redirect(ticker, error=str(exc))
    return _research_redirect(ticker, message="跟踪状态已更新，历史周期保持不变")


@app.post("/stocks/{ticker}/observations")
async def save_stock_observation(ticker: str, request: Request):
    """个股档案's 记录 form: adds one 个股记录, the same kind 专业看盘's 记录
    modal writes. A back-dated record lands at 15:00 of its chosen day."""
    form = await read_local_form(request)
    try:
        dossier = stock_research_store.get_dossier(ticker)
        if not dossier:
            raise ValueError("没有找到对应的个股档案")
        trade_date = form.get("trade_date", "")
        now = datetime.now(SHANGHAI)
        plan_store.add_intraday_event(
            trade_date=trade_date,
            occurred_time=now.strftime("%H:%M") if trade_date == now.strftime("%Y-%m-%d") else "15:00",
            event_type="stock_observation", stock_name=dossier["stock_name"], ticker=dossier["ticker"],
            thscode=dossier.get("thscode") or "", content=form.get("observation_text", ""),
            thesis_change=form.get("thesis_change", ""), next_signal=form.get("next_signal", ""),
            risk_note=form.get("risk_note", ""), tags=form.get("tags", ""),
        )
    except (ValueError, TypeError) as exc:
        return _research_redirect(ticker, error=str(exc))
    return _research_redirect(ticker, message="记录已保存")


@app.get("/review-plan", response_class=HTMLResponse)
def review_plan(request: Request, date: Optional[str] = Query(default=None)):
    try:
        archive = get_archive_context(selected_date=date)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    daily_plan = get_daily_plan_view(archive["archive_date"])
    if not daily_plan["plan_saved"]:
        daily_plan["review_date"] = archive["previous_date"] or archive["archive_date"]
        next_day_note = plan_store.get_session_review(daily_plan["review_date"])["next_day_note"]
        if next_day_note:
            daily_plan["next_day_reminder"] = next_day_note
    intraday = enrich_intraday_events(plan_store.get_intraday_view(archive["archive_date"]))
    trade_review = enrich_trade_review_items(
        get_daily_trade_review_view(archive["archive_date"]), archive["archive_date"]
    )
    return templates.TemplateResponse(
        request=request,
        name="review_plan.html",
        context={
            "planning": get_planning_context(),
            "archive": archive,
            "daily_plan": daily_plan,
            "strategy_workspace": get_strategy_workspace(archive),
            "intraday": intraday,
            "session_review": plan_store.get_session_review(archive["archive_date"]),
            "trade_review": trade_review,
            "holdings": get_holdings_snapshot(archive["archive_date"]),
            "work_items": get_open_work_items(),
            "intraday_panel_id": "review-intraday-panel",
            "intraday_endpoint": "/review-plan/intraday",
            "intraday_section_index": "02",
            "intraday_error": request.query_params.get("trade_error"),
            "intraday_message": "正式成交已写入成交账本" if request.query_params.get("trade_saved") else None,
            "intraday_readonly": archive["is_future"],
            "form_token": FORM_TOKEN,
            "form_error": None,
            "plan_oob": False,
            "active_page": "plan",
        },
    )


@app.get("/review-plan/export.pdf")
def review_plan_export_pdf(date: Optional[str] = Query(default=None)):
    try:
        target_date = date or get_archive_context()["archive_date"]
        context = build_dossier_context(target_date)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    html = templates.get_template("print/daily_dossier.html").render(**context)
    pdf_bytes = render_html_to_pdf(html)
    filename = f"交易日记-{context['archive']['archive_date']}.pdf"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f"attachment; filename=dossier.pdf; filename*=UTF-8''{quote(filename)}"},
    )


@app.get("/review-plan/export.png")
def review_plan_export_png(date: Optional[str] = Query(default=None)):
    try:
        target_date = date or get_archive_context()["archive_date"]
        context = build_dossier_context(target_date)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    html = templates.get_template("print/daily_dossier.html").render(**context)
    image_bytes = render_html_to_image(html)
    filename = f"交易日记-{context['archive']['archive_date']}.png"
    return Response(
        content=image_bytes,
        media_type="image/png",
        headers={"Content-Disposition": f"attachment; filename=dossier.png; filename*=UTF-8''{quote(filename)}"},
    )


def get_daily_trade_review_view(trade_date: str) -> dict:
    summary = portfolio_store.get_trade_day_summary(trade_date)
    us_stock_enabled = plan_store.get_feature_settings()["us_stock_enabled"]
    us_summary = portfolio_store.get_us_stock_day_summary(trade_date) if us_stock_enabled else None
    summary["us_stock_enabled"] = us_stock_enabled
    # Counts (execution/stock/buy/sell) are currency-agnostic, so they fold
    # into one workflow-completion picture -- but money (fees/realized_pnl)
    # stays untouched here and is only ever shown again in its own $ block
    # (us_summary), never summed with these ¥ totals. Cards for both markets
    # render in the same list below; US ones sort after the A股 ones since
    # first_time isn't a comparable value across the two (a wall-clock time
    # vs a bare date).
    if us_summary and us_summary["items"]:
        summary["items"] = summary["items"] + us_summary["items"]
        summary["execution_count"] += us_summary["execution_count"]
        summary["stock_count"] += us_summary["stock_count"]
        summary["buy_count"] += us_summary["buy_count"]
        summary["sell_count"] += us_summary["sell_count"]
    summary["us_summary"] = us_summary
    saved_reviews = plan_store.get_stock_reviews(trade_date)
    empty_review = {
        "status": "pending", "status_label": "待复盘", "is_completed": False, "saved": False,
        "process_grade": "", "plan_adherence": "", "entry_assessment": "", "exit_assessment": "",
        "risk_assessment": "", "did_well": "", "needs_improvement": "", "lesson": "", "tags": "",
        "updated_time": None,
    }
    for item in summary["items"]:
        item["review"] = {**empty_review, **saved_reviews.get(item["ticker"], {})}
    summary["completed_count"] = sum(1 for item in summary["items"] if item["review"]["is_completed"])
    summary["pending_count"] = summary["stock_count"] - summary["completed_count"]
    summary["all_completed"] = summary["stock_count"] > 0 and summary["pending_count"] == 0
    return summary


def enrich_trade_review_items(trade_review: dict, trade_date: str, *, chart_days: int = 120) -> dict:
    """Shared enrichment for every surface that renders 当日成交与个股复盘
    cards (交易日档案's own page, its single-card htmx swap, and the PDF
    dossier -- previously only the PDF did this, duplicated inline):

    1. Cross-references each traded stock back to its original 当日计划
       entry (plan -> execution -> review as one linked story instead of
       three disconnected sections/pages), same as build_dossier_context
       used to do on its own.
    2. Attaches a same-day K-line chart (chart_days daily bars ending on
       trade_date + that day's 买卖点) so reviewing a trade doesn't
       require jumping to 专业看盘 just to see what the chart looked like
       at the time. Strictly historical (get_stock_history_before, cutoff
       exclusive so trade_date+1 day includes trade_date's own bar) and
       executions filtered to <= trade_date -- a review showing price
       action or trades from AFTER the day being reviewed would quietly
       bake hindsight into what's supposed to be an honest record.
       overlay_live_today=True is the one exception: when trade_date is
       today and today's own bar hasn't settled into daily_bars yet
       (reviewing/exporting the current session before daily-close has
       run), the chart would otherwise just stop at yesterday with no
       candle -- and no sell marker, since a marker needs a same-date bar
       to anchor to -- for a stock traded today. Defaults to 120 to match
       专业看盘's own default window; the PDF export passes 60 explicitly
       to stay compact on a print card.
    """
    daily_plan_items = plan_store.get_daily_plan(trade_date)["items"]
    plan_by_ticker = {item["ticker"]: item for item in daily_plan_items if item.get("ticker")}
    chart_cutoff = (datetime.strptime(trade_date, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
    for item in trade_review["items"]:
        item["plan"] = plan_by_ticker.get(item["ticker"])
        item["chart_history"] = market_data.get_stock_history_before(
            item["ticker"], chart_cutoff, days=chart_days, overlay_live_today=True
        )
        # get_ticker_chart_markers normalizes through the 6-digit A股 ticker
        # format and would raise for a US ticker -- chart_history above
        # already comes back empty for US on its own, so the card's chart
        # block never renders for it anyway; just skip straight to [].
        if item.get("market") == "US":
            item["chart_executions"] = []
        else:
            chart_markers = portfolio_store.get_ticker_chart_markers(item["ticker"])
            item["chart_executions"] = [
                execution for execution in chart_markers["executions"] if execution["trade_date"] <= trade_date
            ]
    return trade_review


def render_stock_review_card(
    request: Request,
    trade_date: str,
    ticker: str,
    *,
    error: str | None = None,
    message: str | None = None,
):
    """Re-render just the one submitted card (plus an out-of-band update for
    the shared "N/M 个股已复盘" counter) instead of the whole multi-card
    panel. Swapping the entire panel on every single-card submit was
    destroying and recreating every OTHER card's DOM too, which is what was
    causing the browser's scroll position to jump around on every submit --
    scoping the swap down to this one <details> card removes that whole
    class of side effect, not just the symptom."""
    archive = get_archive_context(selected_date=trade_date)
    trade_review = enrich_trade_review_items(get_daily_trade_review_view(trade_date), trade_date)
    item = next((entry for entry in trade_review["items"] if entry["ticker"] == ticker), None)
    if item is None:
        raise HTTPException(status_code=404, detail="未找到该股票的当日成交复盘")
    return templates.TemplateResponse(
        request=request,
        name="partials/_stock_review_card_response.html",
        context={
            "archive": archive,
            "trade_review": trade_review,
            "item": item,
            "card_error": error,
            "card_message": message,
            "form_token": FORM_TOKEN,
        },
    )


def get_holdings_snapshot(trade_date: str) -> list[dict]:
    """Positions as they stood at this session's close, marked to that day's
    own closing price — not "current" holdings, so it works for any past
    archive date, not just today.

    For TODAY specifically, before daily-close has actually written the
    settled row, "that day's own closing price" doesn't exist in daily_bars
    yet — get_stock_history_before (strictly historical, by design) would
    silently hand back YESTERDAY's close instead, understating/overstating
    every unrealized P&L by however much the stock has moved intraday.
    Falls back to the live snapshot for exactly that case, same live-vs-
    settled distinction get_stock_research_market already makes for the
    quote page and portfolio facts."""
    positions = portfolio_store.get_portfolio(as_of_date=trade_date)["positions"]
    session, _ = market_data._market_session([])
    live_facts: dict | None = None
    if trade_date == session["today"] and session["is_trading_day"] and session["phase"] != "pre_market":
        live_facts = market_data.get_stock_research_market([item["ticker"] for item in positions])["facts"]
    next_day = (datetime.strptime(trade_date, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
    for item in positions:
        close = None
        live_fact = live_facts.get(item["ticker"]) if live_facts else None
        if live_fact and live_fact.get("trade_date") == trade_date:
            close = live_fact.get("close")
        if close is None:
            bars = market_data.get_stock_history_before(item["ticker"], next_day, days=1)
            close = bars[-1]["close"] if bars else None
        item["close_price"] = close
        if close is not None and item["average_cost"]:
            item["market_value"] = round(close * item["quantity"], 2)
            item["unrealized_pnl"] = round((close - item["average_cost"]) * item["quantity"], 2)
            item["unrealized_pnl_pct"] = round((close / item["average_cost"] - 1) * 100, 2)
        else:
            item["market_value"] = None
            item["unrealized_pnl"] = None
            item["unrealized_pnl_pct"] = None
    return positions


def build_dossier_context(trade_date: str) -> dict:
    """Assemble one trading day's full plan/execution/review record for export."""
    archive = get_archive_context(selected_date=trade_date)
    trade_date = archive["archive_date"]
    daily_plan = get_daily_plan_view(trade_date)
    if not daily_plan["plan_saved"]:
        daily_plan["review_date"] = archive["previous_date"] or archive["archive_date"]
    intraday = enrich_intraday_events(plan_store.get_intraday_view(trade_date))
    trade_review = enrich_trade_review_items(get_daily_trade_review_view(trade_date), trade_date, chart_days=60)
    # Best-to-worst by realized P&L (a stock with no sell yet has none to
    # compare, so it sinks to the bottom) -- same convention build_trading_
    # statistics already sorts stats["by_ticker"] by for the monthly PDF,
    # applied here only for THIS one-off PDF context so the web page's own
    # 交易日档案 card order (a separate enrich_trade_review_items call)
    # stays exactly as it was. Sorted within each market SEPARATELY, then
    # concatenated CN-block-then-US-block -- sorting the combined list in
    # one pass would interleave a US card in among the A股 ones purely by
    # how its pnl happened to rank, splitting apart the "all A股 content
    # together, all US content together" grouping the rest of this PDF
    # (and every other US surface) deliberately keeps.
    def _by_pnl_desc(item: dict) -> float:
        return item["realized_pnl"] if item["realized_pnl"] is not None else float("-inf")
    cn_items = sorted((item for item in trade_review["items"] if item["market"] != "US"), key=_by_pnl_desc, reverse=True)
    us_items = sorted((item for item in trade_review["items"] if item["market"] == "US"), key=_by_pnl_desc, reverse=True)
    trade_review["items"] = cn_items + us_items
    session_review = plan_store.get_session_review(trade_date)

    pipeline = [
        {"label": "当日计划", "done": daily_plan["is_published"]},
        {"label": "盘中记录", "done": bool(intraday["event_count"]) and not intraday["pending_count"]},
        {"label": "成交复盘", "done": trade_review["all_completed"] or not trade_review["stock_count"]},
        {"label": "盘后复盘", "done": session_review["is_completed"]},
    ]

    dashboard = market_data.get_dashboard(requested_date=trade_date)
    emotion = None if dashboard.get("fatal_error") else dashboard.get("emotion")
    holdings = get_holdings_snapshot(trade_date)
    us_stock_enabled = trade_review["us_stock_enabled"]
    us_holdings = portfolio_store.get_us_stock_positions(as_of_date=trade_date) if us_stock_enabled else []

    return {
        "archive": archive,
        "daily_plan": daily_plan,
        "intraday": intraday,
        "trade_review": trade_review,
        "session_review": session_review,
        "pipeline": pipeline,
        "emotion": emotion,
        "holdings": holdings,
        "us_stock_enabled": us_stock_enabled,
        "us_holdings": us_holdings,
        "generated_at": datetime.now(SHANGHAI).strftime("%Y-%m-%d %H:%M"),
    }


@app.post("/review-plan/stock-review", response_class=HTMLResponse)
async def save_daily_stock_review(request: Request):
    form = await read_local_form(request)
    trade_date = form.get("trade_date", "")
    # Ticker isn't normalized up front like the A股-only routes do -- it may
    # be a US ticker (e.g. "AAPL"), which normalize_ticker would reject. The
    # combined trade_review["items"] list (see get_daily_trade_review_view)
    # already carries each item under its authoritative ticker form (6-digit
    # for A股, uppercase for US), and the card's hidden form field always
    # echoes that exact value back, so a direct match is enough.
    ticker = form.get("ticker", "").strip()
    try:
        archive = get_archive_context(selected_date=trade_date)
        if archive["is_future"]:
            raise ValueError("未来交易日不能填写个股操作复盘")
        trade_review = get_daily_trade_review_view(trade_date)
        stock = next((item for item in trade_review["items"] if item["ticker"] == ticker), None)
        if not stock:
            raise ValueError("该交易日没有这只股票的有效成交")
        is_us = stock.get("market") == "US"
        # No收盘 timing gate for US -- it's manual bookkeeping, not a same-day
        # order-entry flow tied to a market session (see add_us_stock_trade).
        if not is_us and form.get("review_status") == "completed" and not archive["is_review_available"]:
            raise ValueError("收盘后才能完成个股复盘；盘中可以先保存草稿")
        plan_store.save_stock_review(
            trade_date=trade_date,
            ticker=ticker,
            stock_name=stock["stock_name"],
            review_status=form.get("review_status", "draft"),
            process_grade=form.get("process_grade", ""),
            plan_adherence=form.get("plan_adherence", ""),
            entry_assessment=form.get("entry_assessment", ""),
            exit_assessment=form.get("exit_assessment", ""),
            risk_assessment=form.get("risk_assessment", ""),
            did_well=form.get("did_well", ""),
            needs_improvement=form.get("needs_improvement", ""),
            lesson=form.get("lesson", ""),
            tags=form.get("tags", ""),
            market="US" if is_us else "CN",
        )
    except (TypeError, ValueError) as exc:
        return render_stock_review_card(request, trade_date, ticker, error=str(exc))
    message = "个股操作复盘已完成" if form.get("review_status") == "completed" else "个股操作复盘草稿已保存"
    response = render_stock_review_card(request, trade_date, ticker, message=message)
    response.headers["HX-Trigger"] = "stockReviewChanged"
    return response


def render_session_review_panel(
    request: Request,
    trade_date: str,
    *,
    error: str | None = None,
    message: str | None = None,
):
    archive = get_archive_context(selected_date=trade_date)
    return templates.TemplateResponse(
        request=request,
        name="partials/session_review.html",
        context={
            "archive": archive,
            "session_review": plan_store.get_session_review(trade_date),
            "form_token": FORM_TOKEN,
            "review_error": error,
            "review_message": message,
        },
    )


def review_mutation_response(
    request: Request,
    trade_date: str,
    *,
    error: str | None = None,
    message: str | None = None,
):
    if request.headers.get("hx-request", "").lower() == "true":
        response = render_session_review_panel(request, trade_date, error=error, message=message)
        if not error:
            response.headers["HX-Refresh"] = "true"
        return response
    if error:
        raise HTTPException(status_code=422, detail=error)
    return RedirectResponse(url=f"/review-plan?date={trade_date}#session-review-panel", status_code=303)


@app.get("/settings", response_class=HTMLResponse)
def settings(request: Request):
    today = datetime.now(SHANGHAI).strftime("%Y-%m-%d")
    backfill_candidates = market_data.market_cache.get_historical_backfill_candidates()
    selected_backfill_date = backfill_candidates[0]["trade_date"] if backfill_candidates else None
    return templates.TemplateResponse(
        request=request,
        name="settings.html",
        context={
            "daily_close": get_daily_close_settings_view(today),
            "holiday_calendar": get_holiday_calendar_view(),
            "holiday_message": None,
            "holiday_error": None,
            "dismissed_work_items_count": len(plan_store.get_dismissed_work_item_keys()),
            "dismissed_work_items_message": None,
            "backfill": get_daily_close_settings_view(selected_backfill_date) if selected_backfill_date else None,
            "backfill_candidates": backfill_candidates,
            "selected_backfill_date": selected_backfill_date,
            "selected_is_candidate": bool(selected_backfill_date),
            "form_token": FORM_TOKEN,
            "action_message": None,
            "market_cache_writable": not market_data.market_cache.read_only,
            "token_configured": bool(DAILY_CLOSE_TOKEN),
            "portfolio_settings": portfolio_store.get_settings(),
            "feature_settings": plan_store.get_feature_settings(),
            "us_screen_enabled": us_market.enabled and not market_data.market_cache.read_only,
            "us_screen_presets": us_screening.PRESETS,
            "us_screen_preset": us_screening.preset_of(plan_store),
            "feature_settings_error": None,
            "feature_settings_message": None,
            "discipline": plan_store.get_discipline_reminders(),
            "discipline_error": None,
            "discipline_message": None,
            "vcp_reminder": _vcp_reminder_view(),
            "vcp_reminder_message": None,
            "vcp_reminder_error": None,
            "portfolio_settings_error": None,
            "portfolio_settings_message": None,
            "opening_positions": portfolio_store.get_opening_positions(),
            "opening_message": request.query_params.get("opening_message"),
            "opening_error": request.query_params.get("opening_error"),
            "test_backup": database_backup.status(),
            "backup_message": request.query_params.get("backup_message"),
            "backup_error": request.query_params.get("backup_error"),
            "personal_data": personal_data_manager.status(),
            "personal_data_message": request.query_params.get("personal_data_message"),
            "personal_data_error": request.query_params.get("personal_data_error"),
            "today_date": datetime.now(SHANGHAI).strftime("%Y-%m-%d"),
            "active_page": "settings",
        },
    )


def personal_data_redirect(*, message: str | None = None, error: str | None = None):
    query = urlencode({
        key: value for key, value in {
            "personal_data_message": message, "personal_data_error": error,
        }.items() if value
    })
    return RedirectResponse(
        url=f"/settings{('?' + query) if query else ''}#personal-data-reset",
        status_code=303,
    )


def reinitialize_personal_stores() -> None:
    plan_store._initialize()
    portfolio_store._initialize()
    stock_research_store._initialize()


@app.post("/settings/personal-data/reset")
async def settings_reset_personal_data(request: Request):
    form = await read_local_form(request)
    mode = form.get("reset_mode", "")
    expected_phrase = "重新开始" if mode == "restart" else "彻底清空" if mode == "transfer" else ""
    try:
        if daily_close_runner.status().get("running"):
            raise ValueError("日终任务正在运行，请等待任务结束后再初始化个人数据")
        if form.get("confirm_reset") != "yes":
            raise ValueError("请先勾选确认个人数据初始化")
        if not expected_phrase or form.get("confirmation_phrase", "").strip() != expected_phrase:
            raise ValueError(f"请输入“{expected_phrase or '正确的确认文字'}”后再执行")
        if mode == "transfer" and form.get("confirm_backup_purge") != "yes":
            raise ValueError("彻底清空前必须确认删除所有本地个人数据备份")
        result = personal_data_manager.reset(mode)
        reinitialize_personal_stores()
    except (OSError, ValueError, duckdb.Error) as exc:
        return personal_data_redirect(error=str(exc))
    if mode == "restart":
        message = (
            f"个人数据已初始化，共清理 {result['cleared_records']} 条记录；"
            f"恢复点为 {result['recovery_filename']}。请重新配置账户与费率。"
        )
    else:
        message = (
            f"新用户初始化完成，共清理 {result['cleared_records']} 条记录并删除 "
            f"{result['removed_backups']} 份本地备份。请由新用户配置账户与费率。"
        )
    return personal_data_redirect(message=message)


@app.post("/settings/personal-data/restore")
async def settings_restore_personal_data(request: Request):
    form = await read_local_form(request)
    try:
        if form.get("confirm_restore_personal") != "yes":
            raise ValueError("请先确认恢复个人数据")
        if form.get("confirmation_phrase", "").strip() != "恢复个人数据":
            raise ValueError("请输入“恢复个人数据”后再执行")
        result = personal_data_manager.restore_latest()
        reinitialize_personal_stores()
    except (OSError, ValueError, duckdb.Error) as exc:
        return personal_data_redirect(error=str(exc))
    return personal_data_redirect(
        message=f"已从 {result['filename']} 恢复 {result['restored_records']} 条个人记录。"
    )


def render_feature_settings(
    request: Request, *, error: str | None = None, message: str | None = None,
):
    return templates.TemplateResponse(
        request=request,
        name="partials/feature_settings.html",
        context={
            "feature_settings": plan_store.get_feature_settings(),
            "feature_settings_error": error,
            "feature_settings_message": message,
            "form_token": FORM_TOKEN,
            "us_screen_enabled": us_market.enabled and not market_data.market_cache.read_only,
            "us_screen_presets": us_screening.PRESETS,
            "us_screen_preset": us_screening.preset_of(plan_store),
        },
    )


# Each toggle's own on/off copy for the settings page's saved-message
# banner, keyed the same way FEATURE_ENABLED_KEYS is (the friendly flag
# name posted back by that feature's own <select>, not its storage key) --
# kept here rather than in plan_store since it's user-facing copy, not
# storage structure. Adding a future toggle means adding one more entry
# here (and one more card in feature_settings.html), not touching this
# route's own save logic at all.
FEATURE_TOGGLE_MESSAGES = {
    "two_to_three_enabled": (
        "二进三策略已启用；交易日档案将显示候选，日终会自动生成。",
        "二进三策略已停用；页面已隐藏且日终不再生成，历史记录仍保留。",
    ),
    "vcp_enabled": (
        "VCP候选策略已启用；专业看盘将显示VCP候选与图表标记，日终会继续扫描。",
        "VCP候选策略已停用；相关页面已隐藏且日终不再扫描，历史候选记录仍保留。",
    ),
    "new_high_low_enabled": (
        "创新高/新低策略已启用；专业看盘将显示完整候选列表，日终会继续扫描。",
        "创新高/新低策略已停用；相关页面已隐藏且日终不再扫描，历史候选记录仍保留。",
    ),
    "volume_surge_enabled": (
        "放量突破策略已启用；专业看盘将显示候选列表，日终会继续扫描。",
        "放量突破策略已停用；相关页面已隐藏且日终不再扫描，历史候选记录仍保留。",
    ),
    "ma_bullish_turn_enabled": (
        "均线多头排列策略已启用；专业看盘将显示候选列表，日终会继续扫描。",
        "均线多头排列策略已停用；相关页面已隐藏且日终不再扫描，历史候选记录仍保留。",
    ),
    "macd_golden_cross_enabled": (
        "MACD金叉策略已启用；专业看盘将显示候选列表，日终会继续扫描。",
        "MACD金叉策略已停用；相关页面已隐藏且日终不再扫描，历史候选记录仍保留。",
    ),
    "relative_strength_enabled": (
        "相对强度策略已启用；专业看盘将显示候选列表，日终会继续扫描。",
        "相对强度策略已停用；相关页面已隐藏且日终不再扫描，历史候选记录仍保留。",
    ),
    "volume_shrink_pullback_enabled": (
        "缩量回踩策略已启用；专业看盘将显示候选列表，日终会继续扫描。",
        "缩量回踩策略已停用；相关页面已隐藏且日终不再扫描，历史候选记录仍保留。",
    ),
    "chip_breakout_enabled": (
        "筹码突破策略已启用；专业看盘将显示候选列表，日终会补查净资产并继续扫描。",
        "筹码突破策略已停用；相关页面已隐藏且日终不再扫描，历史候选记录仍保留。",
    ),
    "us_stock_enabled": (
        "美股手动记账已启用；持仓与交易可以录入美股成交，今日总览/交易日档案/交易统计/月度PDF会同步显示。",
        "美股手动记账已停用；相关内容已隐藏，历史录入的美股成交记录仍保留。",
    ),
}


async def _save_us_screen_setting(request: Request, form: dict):
    """美股选股门槛档位; with rescan, re-run every US screen on the newest
    complete session right away instead of waiting for the evening sync."""
    preset = form.get(us_screening.SETTING_KEY, "")
    if preset not in us_screening.PRESETS:
        return render_feature_settings(request, error="选股门槛档位无效")
    plan_store.set_text_setting(us_screening.SETTING_KEY, preset)
    label = us_screening.PRESETS[preset]["label"]
    if not form.get("rescan"):
        return render_feature_settings(request, message=f"美股选股门槛已改为「{label}」，下次收盘后的扫描起生效。")
    latest = market_data.market_cache.get_us_latest_trade_date()
    if not latest:
        return render_feature_settings(request, error="还没有美股日线数据，无法重新筛选")
    result = await asyncio.to_thread(us_screening.run_us_screens, market_data.market_cache, plan_store, latest)
    summary = "，".join(f"{us_screening.STRATEGY_LABELS[key]} {count}" for key, count in result["counts"].items())
    return render_feature_settings(
        request, message=f"已按「{label}」门槛重新筛选 {latest}：可选股票池 {result['universe']} 只；{summary}。",
    )


@app.post("/settings/features", response_class=HTMLResponse)
async def settings_features(request: Request):
    # Each settings card posts its OWN form (see feature_settings.html) --
    # only ever one enabled_key present per submit -- but looping over every
    # known toggle here means a future card added there needs no new code
    # in this route, just one more FEATURE_ENABLED_KEYS/FEATURE_TOGGLE_MESSAGES entry.
    form = await read_local_form(request)
    if us_screening.SETTING_KEY in form:
        return await _save_us_screen_setting(request, form)
    changed_enabled_key = next((key for key in FEATURE_ENABLED_KEYS.values() if key in form), None)
    try:
        for feature_key, enabled_key in FEATURE_ENABLED_KEYS.items():
            if enabled_key in form:
                plan_store.update_feature_setting(feature_key=feature_key, enabled=form[enabled_key])
    except ValueError as exc:
        return render_feature_settings(request, error=str(exc))
    message = None
    if changed_enabled_key:
        enabled = plan_store.get_feature_settings()[changed_enabled_key]
        on_message, off_message = FEATURE_TOGGLE_MESSAGES.get(changed_enabled_key, (None, None))
        message = on_message if enabled else off_message
    return render_feature_settings(request, message=message)


@app.post("/settings/test-backup/create")
async def settings_create_test_backup(request: Request):
    await read_local_form(request)
    try:
        status = database_backup.create_baseline()
        message = f"测试基线已保存：{status['saved_at']}"
        return RedirectResponse(url=f"/settings?{urlencode({'backup_message': message})}#test-data-backup", status_code=303)
    except (OSError, ValueError, duckdb.Error) as exc:
        return RedirectResponse(url=f"/settings?{urlencode({'backup_error': str(exc)})}#test-data-backup", status_code=303)


@app.post("/settings/test-backup/restore")
async def settings_restore_test_backup(request: Request):
    form = await read_local_form(request)
    if form.get("confirm_restore") != "yes":
        message = "请先勾选确认，再恢复测试基线"
        return RedirectResponse(url=f"/settings?{urlencode({'backup_error': message})}#test-data-backup", status_code=303)
    try:
        recovery_path = database_backup.restore_baseline()
        plan_store._initialize()
        portfolio_store._initialize()
        stock_research_store._initialize()
        market_data.emotion_store._initialize()
        message = f"测试基线已恢复；恢复前状态已保存为 {recovery_path.name}"
        return RedirectResponse(url=f"/settings?{urlencode({'backup_message': message})}#test-data-backup", status_code=303)
    except (OSError, ValueError, duckdb.Error) as exc:
        return RedirectResponse(url=f"/settings?{urlencode({'backup_error': str(exc)})}#test-data-backup", status_code=303)


def render_portfolio_settings(request: Request, *, error: str | None = None, message: str | None = None):
    return templates.TemplateResponse(
        request=request,
        name="partials/portfolio_settings.html",
        context={"portfolio_settings": portfolio_store.get_settings(), "form_token": FORM_TOKEN,
                 "portfolio_settings_error": error, "portfolio_settings_message": message},
    )


@app.post("/settings/portfolio", response_class=HTMLResponse)
async def settings_portfolio(request: Request):
    form = await read_local_form(request)
    try:
        portfolio_store.update_settings(**form)
    except (ValueError, TypeError) as exc:
        return render_portfolio_settings(request, error=str(exc))
    return render_portfolio_settings(request, message="账户与费用口径已保存；历史成交仍使用各自的费率快照。")


def filter_portfolio_ledger(view: dict, from_date: str | None, to_date: str | None, stock_query: str | None = None) -> dict:
    """Filter the read-only ledger without changing account-wide position calculations."""
    from_date = (from_date or "").strip()
    to_date = (to_date or "").strip()
    stock_query = (stock_query or "").strip()
    filter_error = None
    try:
        if from_date:
            from_date = DailyPlanStore.validate_date(from_date)
        if to_date:
            to_date = DailyPlanStore.validate_date(to_date)
        if from_date and to_date and from_date > to_date:
            raise ValueError("开始日期不能晚于结束日期")
    except ValueError as exc:
        filter_error = str(exc)

    all_trades = list(view.get("trades", []))
    if filter_error:
        filtered = all_trades
        from_date = ""
        to_date = ""
    else:
        query = stock_query.lower()
        filtered = [
            item for item in all_trades
            if (not from_date or item["trade_date"] >= from_date)
            and (not to_date or item["trade_date"] <= to_date)
            and (not query or query in item["ticker"].lower() or query in item["stock_name"].lower())
        ]
    active = [item for item in filtered if item["status"] == "active"]
    view["trades"] = filtered
    view["ledger_filter"] = {
        "from_date": from_date,
        "to_date": to_date,
        "stock_query": stock_query,
        "is_active": bool(from_date or to_date or stock_query),
        "error": filter_error,
        "result_count": len(filtered),
        "active_count": len(active),
        "total_count": len(all_trades),
        "fees": sum(float(item.get("total_fee") or 0) for item in active),
        "realized_pnl": sum(float(item.get("realized_pnl") or 0) for item in active),
    }
    return view


@app.get("/portfolio", response_class=HTMLResponse)
def portfolio(
    request: Request,
    message: Optional[str] = Query(default=None),
    error: Optional[str] = Query(default=None),
    from_date: Optional[str] = Query(default=None),
    to_date: Optional[str] = Query(default=None),
    stock_query: Optional[str] = Query(default=None),
):
    # No date params at all (a plain first visit, not even an empty
    # ?from_date=&to_date= from the "查看全部流水" link) -- default the
    # ledger to the current month so it doesn't keep growing unbounded on
    # this page forever; explicit params (including explicitly empty ones)
    # always win over this default.
    default_range = from_date is None and to_date is None
    if default_range:
        today = datetime.now(SHANGHAI).date()
        from_date, to_date = _month_bounds(today, today)
    portfolio_view = filter_portfolio_ledger(
        portfolio_store.get_portfolio(), from_date, to_date, stock_query,
    )
    portfolio_view["ledger_filter"]["default_range"] = default_range
    # Same _with_pnl live-quote overlay used by 今日总览's 当前持仓与处置 and the
    # quote page's 曾经买入过 list -- current price/floating P&L shouldn't be
    # computed a third, independently-drifting way here.
    tickers = [item["ticker"] for item in portfolio_view["positions"]]
    facts = market_data.get_stock_research_market(tickers, include_history=False)["facts"] if tickers else {}
    portfolio_view["positions"] = [_with_pnl(item, facts) for item in portfolio_view["positions"]]
    # Aggregate cards for the top metrics row -- both already exist per-row
    # (market_value/unrealized_pnl, see _with_pnl) and just needed summing.
    # market_value is None (not 0) on a row with no live price today, so it
    # has to be excluded rather than treated as a real zero -- unrealized_pnl
    # already defaults to 0.0 for that same row (see _with_pnl), so summing
    # it directly is safe and doesn't need the same filter.
    priced_positions = [item for item in portfolio_view["positions"] if item["market_value"] is not None]
    portfolio_view["holding_market_value"] = round(sum(item["market_value"] for item in priced_positions), 2)
    portfolio_view["holding_market_value_missing"] = len(portfolio_view["positions"]) - len(priced_positions)
    portfolio_view["holding_unrealized_pnl"] = round(
        sum(item["unrealized_pnl"] for item in portfolio_view["positions"]), 2
    )
    us_stock_enabled = plan_store.get_feature_settings()["us_stock_enabled"]
    return templates.TemplateResponse(
        request=request,
        name="portfolio.html",
        context={"portfolio": portfolio_view, "form_token": FORM_TOKEN,
                 "portfolio_message": message, "portfolio_error": error, "active_page": "portfolio",
                 "today_date": datetime.now(SHANGHAI).strftime("%Y-%m-%d"),
                 "now_time": datetime.now(SHANGHAI).strftime("%H:%M"),
                 "us_today_date": datetime.now(US_EASTERN).strftime("%Y-%m-%d"),
                 "us_stock_enabled": us_stock_enabled,
                 "us_stock": _us_stock_portfolio_context() if us_stock_enabled else None},
    )


def _us_stock_portfolio_context() -> dict:
    """Own small context builder, parallel to the A股 assembly right above
    -- kept separate rather than folded into that one so the two currencies'
    numbers are never even reachable from the same dict key by accident.
    No live quote overlay (_with_pnl) here at all: there is no US quote
    source in this app, so positions only ever carry cost basis, never a
    market value or unrealized P&L (see get_us_stock_positions)."""
    positions = portfolio_store.get_us_stock_positions()
    trades = portfolio_store.get_us_stock_trades()
    # Lifetime realized P&L needs every position ever held (including fully
    # closed-out ones), not just the still-open ones get_us_stock_positions
    # returns -- summed from the ledger's own per-sell realized_pnl instead
    # of a second position replay.
    lifetime_realized_pnl = round(sum(t["realized_pnl"] for t in trades if t["realized_pnl"] is not None), 2)
    total_commission = round(sum(t["commission"] for t in trades if t["status"] == "active"), 2)
    holding_cost = round(sum(item["cost_amount"] for item in positions), 2)
    ibkr_runs = portfolio_store.get_latest_ibkr_sync_runs()
    ibkr = {
        "configured": ibkr_sync.load_config() is not None,
        "runs": [
            {**ibkr_runs[kind], "label": ibkr_sync.KIND_LABELS[kind]}
            for kind in ("trades_today", "activity", "positions") if kind in ibkr_runs
        ],
        "reconciliation": portfolio_store.get_ibkr_reconciliation(),
    }
    return {
        "ibkr": ibkr,
        "positions": positions, "trades": trades,
        "position_count": len(positions), "holding_cost": holding_cost,
        "realized_pnl": lifetime_realized_pnl, "total_commission": total_commission,
        "trade_count": sum(1 for t in trades if t["status"] == "active"),
    }


def _months_ago_first_day(today: date, months_back: int) -> str:
    """First day of the month `months_back` months before today's -- e.g.
    months_back=5 gives "this month plus the 5 before it" (6 months
    inclusive), used for the 最近半年/最近一年 quick-range presets."""
    year, month = today.year, today.month - months_back
    while month <= 0:
        month += 12
        year -= 1
    return date(year, month, 1).isoformat()


def _shift_month(year: int, month: int, delta: int) -> tuple[int, int]:
    index = (year * 12 + (month - 1)) + delta
    return index // 12, index % 12 + 1


def _month_bounds(anchor: date, today: date) -> tuple[str, str]:
    """First day of anchor's month through either that month's last day or
    today, whichever is earlier -- a still-in-progress current month
    shouldn't extend into dates that haven't happened yet."""
    month_start = anchor.replace(day=1)
    next_year, next_month = _shift_month(month_start.year, month_start.month, 1)
    month_end = date(next_year, next_month, 1) - timedelta(days=1)
    return month_start.isoformat(), min(month_end, today).isoformat()


def _year_bounds(year: int, today: date) -> tuple[str, str]:
    """Same idea as _month_bounds, one level up -- Jan 1 through Dec 31 of
    the year, or today if that year is still in progress."""
    return f"{year:04d}-01-01", min(date(year, 12, 31), today).isoformat()


def _single_month_range(from_date: str, to_date: str, today: date) -> str | None:
    """The YYYY-MM this [from_date, to_date] range represents if it's
    exactly one calendar month per _month_bounds's own semantics (from_date
    the 1st, to_date that month's last day or today if still in progress),
    else None. Used to decide whether the statistics page's "时间维度"
    section can show a real day-by-day calendar (only meaningful for a
    single month) instead of the month-bucketed chart (half year/year/any
    custom range spanning more than one month)."""
    from_d = date.fromisoformat(from_date)
    if from_d.day != 1:
        return None
    expected_from, expected_to = _month_bounds(from_d, today)
    return from_date[:7] if expected_from == from_date and expected_to == to_date else None


def _single_year_range(from_date: str, to_date: str, today: date) -> int | None:
    """Same idea as _single_month_range, one level up -- the year this
    [from_date, to_date] range represents if it's exactly one calendar year
    per _year_bounds's own semantics, else None. Used to decide whether the
    monthly-bucketed chart/equity-curve can extend through December (with
    the not-yet-happened months flagged is_future) instead of stopping dead
    at to_date -- meaningful only for a real "this year" view, not an
    arbitrary multi-month range like 最近半年/最近一年."""
    if from_date[5:] != "01-01":
        return None
    year = int(from_date[:4])
    expected_from, expected_to = _year_bounds(year, today)
    return year if expected_from == from_date and expected_to == to_date else None


def build_trading_statistics(
    episodes: dict, trades: list[dict], from_date: str, to_date: str, today: date,
) -> dict:
    """Aggregate completed round-trip episodes and raw sell executions into
    the /statistics page's numbers, both scoped to [from_date, to_date].

    Two different groupings on purpose: the monthly table/chart books each
    sell EXECUTION's realized_pnl to the month it actually happened in (a
    partial sell locks in real money that month, even if the position isn't
    fully closed yet) -- the same "attribute a gain to when it was locked
    in" logic the trade-ledger's own from/to filter already uses. Win rate,
    profit factor, streaks and the per-ticker table instead group by
    completed EPISODE (see get_trade_episodes), scoped by each episode's
    CLOSE date -- "how did the trades I closed in this window turn out,"
    which only makes sense per finished round trip, not per execution."""
    completed = [e for e in episodes["completed"] if from_date <= e["close_date"] <= to_date]
    wins = [e for e in completed if e["pnl"] > 0]
    losses = [e for e in completed if e["pnl"] < 0]
    breakevens = [e for e in completed if e["pnl"] == 0]

    def _avg(values: list[float]) -> float | None:
        return sum(values) / len(values) if values else None

    # Trading days, not calendar days -- A-share trading is T+1, so a Friday
    # buy sold at the very next opportunity (Monday) is already the fastest
    # possible flip, but a naive (close_date - open_date).days would call
    # that "3 days held" next to a Monday-buy/Tuesday-sell "1 day held" --
    # the same trading speed reading as sluggish just because a weekend fell
    # in between. Counts trading-calendar dates in (open_date, close_date],
    # i.e. how many session boundaries were actually crossed while holding.
    trading_dates, _calendar_error = market_data._load_calendar_dates()
    trading_dates = set(trading_dates)
    # Same staleness trap get_planning_context/get_archive_context already
    # guard against -- this cache is only refreshed by the daily-close job,
    # so a date right up against today (today itself, or the last day or
    # two before it) can be missing even though it's a perfectly ordinary
    # trading day. Left unpatched, that misreads as a closed market to both
    # _holding_days below and the calendar's own is_holiday flag further
    # down -- confirmed the actual cause of 8/31 and 9/1 (today) showing up
    # tagged "休" despite being real trading days. Backfill the missing tail
    # the same way those two call sites do.
    if trading_dates:
        max_known = max(trading_dates)
        if today.isoformat() > max_known:
            cursor = date.fromisoformat(max_known) + timedelta(days=1)
            while cursor <= today:
                candidate = cursor.isoformat()
                if market_data.is_trading_weekday(candidate):
                    trading_dates.add(candidate)
                cursor += timedelta(days=1)

    def _holding_days(episode: dict) -> int:
        return sum(1 for d in trading_dates if episode["open_date"] < d <= episode["close_date"])

    avg_win = _avg([e["pnl"] for e in wins])
    avg_loss = _avg([e["pnl"] for e in losses])

    # Percentage-return counterparts to avg_win/avg_loss/max_win/max_loss
    # above -- those are absolute currency amounts, which don't say whether
    # a win was a genuinely strong trade or just a large position sized
    # normally. None (not 0%) for any episode whose cost basis isn't known
    # at all -- an opening-position-seeded episode (never bought through
    # this app) leaves buy_cost at 0 -- same convention already used for
    # by_ticker's own per-group pnl_pct, just applied once more here across
    # the whole filtered window instead of per ticker.
    def _pct(episode: dict) -> float | None:
        buy_cost = episode.get("buy_cost") or 0.0
        return (episode["pnl"] / buy_cost * 100) if buy_cost else None

    win_pcts = [pct for pct in (_pct(e) for e in wins) if pct is not None]
    loss_pcts = [pct for pct in (_pct(e) for e in losses) if pct is not None]
    avg_win_pct = _avg(win_pcts)
    avg_loss_pct = _avg(loss_pcts)
    max_win_pct = max(win_pcts, default=None)
    max_loss_pct = min(loss_pcts, default=None)

    # avg_holding_days further down lumps wins and losses together -- split
    # out here since a strategy that exits losers quickly but lets winners
    # run (or the reverse, a real problem worth surfacing) is invisible in
    # a single blended average.
    avg_holding_days_win = _avg([_holding_days(e) for e in wins])
    avg_holding_days_loss = _avg([_holding_days(e) for e in losses])

    longest_win_streak = longest_loss_streak = current_win = current_loss = 0
    for episode in completed:
        if episode["pnl"] > 0:
            current_win += 1
            current_loss = 0
        elif episode["pnl"] < 0:
            current_loss += 1
            current_win = 0
        else:
            current_win = current_loss = 0
        longest_win_streak = max(longest_win_streak, current_win)
        longest_loss_streak = max(longest_loss_streak, current_loss)

    by_ticker: dict[str, dict] = {}
    for episode in completed:
        group = by_ticker.setdefault(episode["ticker"], {
            "ticker": episode["ticker"], "stock_name": episode["stock_name"],
            "completed_count": 0, "win_count": 0, "total_pnl": 0.0, "total_buy_cost": 0.0,
            "total_holding_days": 0, "episodes": [],
        })
        group["completed_count"] += 1
        group["win_count"] += 1 if episode["pnl"] > 0 else 0
        group["total_pnl"] += episode["pnl"]
        group["total_buy_cost"] += episode.get("buy_cost") or 0.0
        buy_cost = episode.get("buy_cost") or 0.0
        holding_days = _holding_days(episode)
        group["total_holding_days"] += holding_days
        group["episodes"].append({
            "open_date": episode["open_date"], "close_date": episode["close_date"],
            "holding_days": holding_days, "pnl": episode["pnl"],
            "buy_vwap": episode.get("buy_vwap"), "sell_vwap": episode.get("sell_vwap"),
            "buy_amount": episode.get("buy_cost"),
            "pnl_pct": (episode["pnl"] / buy_cost * 100) if buy_cost else None,
        })
    by_ticker_list = sorted(by_ticker.values(), key=lambda group: group["total_pnl"], reverse=True)
    for group in by_ticker_list:
        group["win_rate"] = group["win_count"] / group["completed_count"] * 100
        group["avg_pnl"] = group["total_pnl"] / group["completed_count"]
        group["avg_holding_days"] = group["total_holding_days"] / group["completed_count"]
        # None (not 0%) when the cost basis isn't known at all -- an
        # opening-position-seeded episode (never bought through this app)
        # leaves total_buy_cost at 0, and "0% return" would misreport that
        # as "broke even" instead of "can't tell".
        group["pnl_pct"] = (group["total_pnl"] / group["total_buy_cost"] * 100) if group["total_buy_cost"] else None
        group["episodes"].sort(key=lambda episode: episode["close_date"])

    in_range_sells = [
        t for t in trades
        if t["status"] == "active" and t["side"] == "sell" and from_date <= t["trade_date"] <= to_date
    ]
    in_range_active = [t for t in trades if t["status"] == "active" and from_date <= t["trade_date"] <= to_date]
    monthly_by_key: dict[str, dict] = {}
    for trade in in_range_sells:
        month = trade["trade_date"][:7]
        bucket = monthly_by_key.setdefault(month, {"realized_pnl": 0.0, "trade_count": 0, "fees": 0.0})
        bucket["realized_pnl"] += trade["realized_pnl"] or 0
        bucket["trade_count"] += 1
        bucket["fees"] += trade["total_fee"] or 0
    # Same "zero-fill the whole grid, don't just plot the months something
    # happened to sell in" fix as the day-level calendar/activity chart --
    # a quiet month used to be entirely absent from the bar chart instead of
    # a real zero bar. A genuine "this year" view (see _single_year_range)
    # additionally extends the grid through December with is_future flagged,
    # same idea as the calendar extending through the month's real last day
    # instead of stopping dead at to_date; any other multi-month range
    # (最近半年/最近一年/a custom span) has no such natural full period to
    # extend to, so it only fills within [from_date, to_date] itself.
    single_year = _single_year_range(from_date, to_date, today)
    if single_year:
        grid_month_end_year, grid_month_end_month = single_year, 12
    else:
        grid_month_end_year, grid_month_end_month = int(to_date[:4]), int(to_date[5:7])
    monthly_list = []
    cursor_year, cursor_month = int(from_date[:4]), int(from_date[5:7])
    while (cursor_year, cursor_month) <= (grid_month_end_year, grid_month_end_month):
        key = f"{cursor_year:04d}-{cursor_month:02d}"
        bucket = monthly_by_key.get(key, {"realized_pnl": 0.0, "trade_count": 0, "fees": 0.0})
        monthly_list.append({
            "month": key, "realized_pnl": bucket["realized_pnl"], "trade_count": bucket["trade_count"],
            "fees": bucket["fees"], "is_future": key > to_date[:7],
        })
        cursor_year, cursor_month = _shift_month(cursor_year, cursor_month, 1)

    # "时间维度"'s granularity depends on how wide the filtered range is, not
    # just whether it's a "month" preset — a hand-picked 10-day range used to
    # fall back to the monthly chart too (a single, near-meaningless bar),
    # which is exactly the bug this branches around:
    #   - exactly one calendar month -> daily (a real Mon-Sun calendar grid)
    #   - any other range up to ~2 months -> daily_bars (a flat day-by-day
    #     bar chart — still real day-level detail, just not worth a full
    #     calendar grid since it won't be month-aligned)
    #   - wider than that -> monthly (the original bucketed chart), since a
    #     half-year/year of daily bars would be too dense to read
    single_month = _single_month_range(from_date, to_date, today)
    day_span = (date.fromisoformat(to_date) - date.fromisoformat(from_date)).days + 1
    daily = None
    daily_bars = None
    days = None
    if single_month or day_span <= 62:
        pnl_by_day: dict[str, dict] = {}
        for trade in in_range_sells:
            bucket = pnl_by_day.setdefault(
                trade["trade_date"], {"realized_pnl": 0.0, "trade_count": 0, "tickers": set()},
            )
            bucket["realized_pnl"] += trade["realized_pnl"] or 0
            bucket["trade_count"] += 1
            bucket["tickers"].add(trade["stock_name"] or trade["ticker"])
        # Buy/sell activity counts per day — the calendar's own cells only
        # ever show realized P&L (from sells), so this is what backs the
        # companion chart next to it: a distinct, non-redundant look at how
        # many buys/sells happened each day, same day-axis as the calendar.
        activity_by_day: dict[str, dict] = {}
        for trade in in_range_active:
            bucket = activity_by_day.setdefault(trade["trade_date"], {"buy_count": 0, "sell_count": 0})
            bucket[f"{trade['side']}_count"] += 1
        # The calendar grid (single_month case) always spans the FULL month,
        # not just through to_date -- to_date is clamped to today for a
        # still-in-progress month (see _month_bounds) so the *stats* don't
        # count days that haven't happened yet, but that same clamp used as
        # the grid's own end date left the calendar showing only "the 1st"
        # on the 1st of a new month instead of a real 30-cell month layout.
        # A day past to_date has no trades to look up either way (the
        # future hasn't happened), so extending the loop is free -- it just
        # needs its own is_future flag so the template can grey those cells
        # out instead of presenting them as ordinary quiet trading days.
        if single_month:
            month_start = date.fromisoformat(from_date)
            next_year, next_month = _shift_month(month_start.year, month_start.month, 1)
            grid_end = date(next_year, next_month, 1) - timedelta(days=1)
        else:
            grid_end = date.fromisoformat(to_date)
        cursor, end = date.fromisoformat(from_date), grid_end
        days = []
        while cursor <= end:
            iso = cursor.isoformat()
            pnl_bucket = pnl_by_day.get(iso)
            activity = activity_by_day.get(iso)
            is_future_day = iso > to_date
            days.append({
                "date": iso, "day": cursor.day, "weekday": cursor.weekday(),
                "realized_pnl": round(pnl_bucket["realized_pnl"], 2) if pnl_bucket else 0.0,
                "trade_count": pnl_bucket["trade_count"] if pnl_bucket else 0,
                "tickers": sorted(pnl_bucket["tickers"]) if pnl_bucket else [],
                "buy_count": activity["buy_count"] if activity else 0,
                "sell_count": activity["sell_count"] if activity else 0,
                "is_future": is_future_day,
                # A weekday with the market genuinely closed (national
                # holiday/调休), not just a quiet day nobody traded --
                # otherwise it's visually identical to "chose not to trade"
                # on the calendar, which is a real ambiguity a weekend cell
                # doesn't have (its column position already says "weekend").
                # is_trading_weekday reads the manually-maintained known-
                # holiday table from 系统设置 (see holiday_calendar_settings)
                # -- NOT trading_dates (the official exchange calendar used
                # for _holding_days above), which only ever covers the past
                # and lags a few days behind "today" until the next daily-
                # close sync, and so isn't the right source for this.
                # Skipped for future days: is_future already carries its own
                # styling.
                "is_holiday": (not is_future_day) and cursor.weekday() < 5 and not market_data.is_trading_weekday(iso),
            })
            cursor += timedelta(days=1)
        max_abs_pnl = max((abs(day["realized_pnl"]) for day in days), default=0.0)
        for day in days:
            # Precomputed (not left as a template-side division) so the
            # template just reads a ready 0..1 float straight into a CSS
            # custom property for the heatmap's color intensity.
            day["intensity"] = round(abs(day["realized_pnl"]) / max_abs_pnl, 3) if max_abs_pnl else 0
        if single_month:
            # Padded into full Mon-Sun weeks for a proper calendar grid —
            # leading/trailing None cells are just blank boxes in the
            # template, not days.
            weeks, week = [], [None] * days[0]["weekday"]
            for day in days:
                week.append(day)
                if len(week) == 7:
                    weeks.append(week)
                    week = []
            if week:
                weeks.append(week + [None] * (7 - len(week)))
            daily = {"month": single_month, "days": days, "weeks": weeks, "max_abs_pnl": max_abs_pnl}
        else:
            daily_bars = {"days": days}

    running = 0.0
    peak = 0.0
    max_drawdown = 0.0
    # One point per calendar date, not per episode: lightweight-charts (the
    # equity curve's renderer) requires strictly increasing, unique time
    # values, and two episodes for different tickers closing the same day
    # would otherwise produce two points at the same date and make the whole
    # series fail to render. Keyed by date so a later episode the same day
    # overwrites with that day's final running total, which is also the
    # more meaningful number to plot anyway (intra-day ordering between
    # unrelated tickers isn't otherwise meaningful).
    equity_by_date: dict[str, float] = {}
    for episode in completed:
        running += episode["pnl"]
        peak = max(peak, running)
        max_drawdown = max(max_drawdown, peak - running)
        equity_by_date[episode["close_date"]] = round(running, 2)
    if days is not None:
        # Same full-month, one-point-per-calendar-day x-axis as the calendar/
        # daily-bars chart right above (including weekends -- a real day-by-
        # day timeline, not just the days something happened to close on),
        # so the two charts read as the same timeline instead of one being
        # dense and the other sparse. Forward-filled: a day with no close
        # keeps yesterday's running total (flat line), not a gap -- the
        # "no completed round trip yet" and "quiet day between two closes"
        # cases both draw as flat, exactly what actually happened. A day
        # past to_date gets no value at all (lightweight-charts whitespace
        # data) so it still reserves its slot on the axis but the line
        # genuinely stops at today instead of drawing into the future.
        equity_curve = []
        carry = 0.0
        for day in days:
            if day["is_future"]:
                equity_curve.append({"date": day["date"]})
                continue
            carry = equity_by_date.get(day["date"], carry)
            equity_curve.append({"date": day["date"], "cumulative_pnl": carry})
    else:
        # Same idea as the daily case above, one level up: one point per
        # calendar MONTH -- the same grid monthly_list just built (all the
        # way through December for a real "this year" view, only through
        # to_date's month otherwise) -- not one point per actual close,
        # since 月 is already the display grain this branch's own bar chart
        # uses. Forward-filled from the latest real close at or before each
        # month's end (clamped to to_date for the in-progress month); a
        # month past to_date is a true gap (whitespace data), same as a
        # future day in the daily case.
        sorted_closes = sorted(equity_by_date.items())
        close_idx = 0
        carry = 0.0
        equity_curve = []
        cursor_year, cursor_month = int(from_date[:4]), int(from_date[5:7])
        while (cursor_year, cursor_month) <= (grid_month_end_year, grid_month_end_month):
            month_key = f"{cursor_year:04d}-{cursor_month:02d}"
            if month_key > to_date[:7]:
                equity_curve.append({"date": f"{month_key}-01"})
            else:
                next_year, next_month = _shift_month(cursor_year, cursor_month, 1)
                month_end = min(date(next_year, next_month, 1) - timedelta(days=1), date.fromisoformat(to_date))
                month_end_iso = month_end.isoformat()
                while close_idx < len(sorted_closes) and sorted_closes[close_idx][0] <= month_end_iso:
                    carry = sorted_closes[close_idx][1]
                    close_idx += 1
                equity_curve.append({"date": f"{month_key}-01", "cumulative_pnl": carry})
            cursor_year, cursor_month = _shift_month(cursor_year, cursor_month, 1)
    total_pnl = sum(e["pnl"] for e in completed)

    total_fees = sum(t["total_fee"] or 0 for t in in_range_active)
    total_turnover = sum(t["gross_amount"] or 0 for t in in_range_active)

    return {
        "from_date": from_date, "to_date": to_date,
        "completed_count": len(completed), "open_count": episodes["open_count"],
        "total_pnl": round(total_pnl, 2),
        "win_count": len(wins), "loss_count": len(losses), "breakeven_count": len(breakevens),
        "win_rate": (len(wins) / (len(wins) + len(losses)) * 100) if (wins or losses) else None,
        "expectancy": (total_pnl / len(completed)) if completed else None,
        "max_drawdown": round(max_drawdown, 2),
        "avg_win": avg_win, "avg_loss": avg_loss,
        "avg_win_pct": avg_win_pct, "avg_loss_pct": avg_loss_pct,
        "profit_factor": (avg_win / abs(avg_loss)) if avg_win is not None and avg_loss else None,
        "max_win": max((e["pnl"] for e in wins), default=None),
        "max_loss": min((e["pnl"] for e in losses), default=None),
        "max_win_pct": max_win_pct, "max_loss_pct": max_loss_pct,
        "avg_holding_days": _avg([_holding_days(e) for e in completed]),
        "avg_holding_days_win": avg_holding_days_win, "avg_holding_days_loss": avg_holding_days_loss,
        "longest_win_streak": longest_win_streak, "longest_loss_streak": longest_loss_streak,
        "distinct_tickers": len(by_ticker_list),
        "by_ticker": by_ticker_list,
        "monthly": monthly_list,
        "daily": daily,
        "daily_bars": daily_bars,
        "equity_curve": equity_curve,
        "total_fees": round(total_fees, 2), "total_turnover": round(total_turnover, 2),
        "fee_rate_pct": (total_fees / total_turnover * 100) if total_turnover else None,
    }


def build_us_trading_statistics(episodes: dict, trades: list[dict], from_date: str, to_date: str) -> dict:
    """USD counterpart to build_trading_statistics, over us_stock_episodes/
    us_stock_trades instead of the A股 tables -- same core numbers (win
    rate, avg/max win-loss in $ and %, holding-days split, by-ticker
    breakdown), always in its own dict, never summed into the ¥ stats
    dict above. Deliberately skips the calendar heatmap / monthly bar
    chart / equity-curve SVG that function also builds and skips the
    monthly PDF's per-ticker chart+timeline deep-dive card (get_timeline,
    stock_dossiers/tracking cycles) -- both are keyed to A股-only market
    data and the individual-stock-tracking system this feature was
    explicitly scoped to leave untouched (see us_stock_trades' own schema
    comment); this is a plain bookkeeping ledger, not a market-data-driven
    one. Holding days is a plain calendar-day count (close - open), not a
    trading-day count, since there's no US trading calendar in this app."""
    completed = [e for e in episodes["completed"] if from_date <= e["close_date"] <= to_date]
    wins = [e for e in completed if e["pnl"] > 0]
    losses = [e for e in completed if e["pnl"] < 0]
    breakevens = [e for e in completed if e["pnl"] == 0]

    def _avg(values: list[float]) -> float | None:
        return sum(values) / len(values) if values else None

    def _holding_days(episode: dict) -> int:
        return (date.fromisoformat(episode["close_date"]) - date.fromisoformat(episode["open_date"])).days

    def _pct(episode: dict) -> float | None:
        buy_cost = episode.get("buy_cost") or 0.0
        return (episode["pnl"] / buy_cost * 100) if buy_cost else None

    avg_win = _avg([e["pnl"] for e in wins])
    avg_loss = _avg([e["pnl"] for e in losses])
    win_pcts = [pct for pct in (_pct(e) for e in wins) if pct is not None]
    loss_pcts = [pct for pct in (_pct(e) for e in losses) if pct is not None]
    avg_win_pct = _avg(win_pcts)
    avg_loss_pct = _avg(loss_pcts)
    max_win_pct = max(win_pcts, default=None)
    max_loss_pct = min(loss_pcts, default=None)
    avg_holding_days_win = _avg([_holding_days(e) for e in wins])
    avg_holding_days_loss = _avg([_holding_days(e) for e in losses])

    longest_win_streak = longest_loss_streak = current_win = current_loss = 0
    for episode in completed:
        if episode["pnl"] > 0:
            current_win += 1
            current_loss = 0
        elif episode["pnl"] < 0:
            current_loss += 1
            current_win = 0
        else:
            current_win = current_loss = 0
        longest_win_streak = max(longest_win_streak, current_win)
        longest_loss_streak = max(longest_loss_streak, current_loss)

    by_ticker: dict[str, dict] = {}
    for episode in completed:
        group = by_ticker.setdefault(episode["ticker"], {
            "ticker": episode["ticker"], "stock_name": episode["stock_name"],
            "completed_count": 0, "win_count": 0, "total_pnl": 0.0, "total_buy_cost": 0.0,
            "total_holding_days": 0, "episodes": [],
        })
        group["completed_count"] += 1
        group["win_count"] += 1 if episode["pnl"] > 0 else 0
        group["total_pnl"] += episode["pnl"]
        group["total_buy_cost"] += episode.get("buy_cost") or 0.0
        buy_cost = episode.get("buy_cost") or 0.0
        holding_days = _holding_days(episode)
        group["total_holding_days"] += holding_days
        group["episodes"].append({
            "open_date": episode["open_date"], "close_date": episode["close_date"],
            "holding_days": holding_days, "pnl": episode["pnl"],
            "buy_vwap": episode.get("buy_vwap"), "sell_vwap": episode.get("sell_vwap"),
            "buy_amount": episode.get("buy_cost"),
            "pnl_pct": (episode["pnl"] / buy_cost * 100) if buy_cost else None,
        })
    by_ticker_list = sorted(by_ticker.values(), key=lambda group: group["total_pnl"], reverse=True)
    for group in by_ticker_list:
        group["win_rate"] = group["win_count"] / group["completed_count"] * 100
        group["avg_pnl"] = group["total_pnl"] / group["completed_count"]
        group["avg_holding_days"] = group["total_holding_days"] / group["completed_count"]
        group["pnl_pct"] = (group["total_pnl"] / group["total_buy_cost"] * 100) if group["total_buy_cost"] else None
        group["episodes"].sort(key=lambda episode: episode["close_date"])

    in_range_active = [t for t in trades if t["status"] == "active" and from_date <= t["trade_date"] <= to_date]
    total_pnl = sum(e["pnl"] for e in completed)
    total_fees = sum(t["commission"] or 0 for t in in_range_active)
    total_turnover = sum(t["gross_amount"] or 0 for t in in_range_active)

    return {
        "from_date": from_date, "to_date": to_date,
        "completed_count": len(completed), "open_count": episodes["open_count"],
        "total_pnl": round(total_pnl, 2),
        "win_count": len(wins), "loss_count": len(losses), "breakeven_count": len(breakevens),
        "win_rate": (len(wins) / (len(wins) + len(losses)) * 100) if (wins or losses) else None,
        "expectancy": (total_pnl / len(completed)) if completed else None,
        "avg_win": avg_win, "avg_loss": avg_loss,
        "avg_win_pct": avg_win_pct, "avg_loss_pct": avg_loss_pct,
        "profit_factor": (avg_win / abs(avg_loss)) if avg_win is not None and avg_loss else None,
        "max_win": max((e["pnl"] for e in wins), default=None),
        "max_loss": min((e["pnl"] for e in losses), default=None),
        "max_win_pct": max_win_pct, "max_loss_pct": max_loss_pct,
        "avg_holding_days": _avg([_holding_days(e) for e in completed]),
        "avg_holding_days_win": avg_holding_days_win, "avg_holding_days_loss": avg_holding_days_loss,
        "longest_win_streak": longest_win_streak, "longest_loss_streak": longest_loss_streak,
        "distinct_tickers": len(by_ticker_list),
        "by_ticker": by_ticker_list,
        "total_fees": round(total_fees, 2), "total_turnover": round(total_turnover, 2),
        "fee_rate_pct": (total_fees / total_turnover * 100) if total_turnover else None,
    }


def _equity_svg_points(
    equity_curve: list[dict], plot_width: float = 620, plot_height: float = 130,
    margin_left: float = 54, margin_right: float = 10, margin_top: float = 16, margin_bottom: float = 18,
) -> dict:
    """Everything the monthly PDF's static (no-JS) equity-curve SVG needs —
    the page's own lightweight-charts rendering only works in a live
    browser tab, not the print template Playwright renders to PDF, so this
    hand-computes the same reference points a real chart library would give
    for free: a value axis (max/zero/min, 0 always included so the zero
    line is a real visible reference even when every point is on one side
    of it), a date axis, a per-point marker, and a final-value callout —
    without those, the polyline alone doesn't say whether the month ended
    up or down, which was the actual complaint. Line/fill color follows
    this app's own red-gain/green-loss convention, keyed off the LAST
    point (where the month actually ended up), not the first."""
    width = margin_left + plot_width + margin_right
    height = margin_top + plot_height + margin_bottom
    # equity_curve now includes whitespace entries (date only, no
    # cumulative_pnl) for days past to_date -- the live chart needs those to
    # reserve their slot on a time axis it draws once and leaves on screen,
    # but this is a static snapshot with no "today" marker to reserve space
    # ahead of, so it only ever had a real value to plot for real points.
    equity_curve = [point for point in equity_curve if "cumulative_pnl" in point]
    if not equity_curve:
        return {"points": "", "zero_y": None, "width": width, "height": height}
    values = [point["cumulative_pnl"] for point in equity_curve]
    dates = [point["date"] for point in equity_curve]
    min_v, max_v = min(values + [0.0]), max(values + [0.0])
    span = (max_v - min_v) or 1.0
    step = plot_width / (len(values) - 1) if len(values) > 1 else 0.0
    is_up = values[-1] >= 0

    def _x(index: int) -> float:
        return round(margin_left + index * step, 1)

    def _y(value: float) -> float:
        return round(margin_top + plot_height - ((value - min_v) / span * plot_height), 1)

    markers = [{"x": _x(i), "y": _y(v), "value": v} for i, v in enumerate(values)]
    points = " ".join(f"{m['x']},{m['y']}" for m in markers)
    baseline_y = margin_top + plot_height
    area_points = f"{markers[0]['x']},{baseline_y} " + points + f" {markers[-1]['x']},{baseline_y}"

    # Up to 5 evenly spread date labels (first, last, and a few between) —
    # more than that just overlaps at this width.
    tick_count = min(5, len(dates))
    tick_indices = sorted({round(i * (len(dates) - 1) / max(tick_count - 1, 1)) for i in range(tick_count)})
    x_ticks = [{"x": _x(i), "label": dates[i][5:]} for i in tick_indices]

    y_ticks = [{"y": _y(max_v), "label": f"{max_v:+,.0f}"}]
    # Skipped when the curve barely pokes above (or below) zero -- the zero
    # tick would then land within a few px of the max/min tick and the two
    # labels would print on top of each other.
    zero_y = _y(0.0)
    label_collision_px = 11
    if min_v < 0 < max_v and abs(zero_y - y_ticks[0]["y"]) > label_collision_px and abs(zero_y - _y(min_v)) > label_collision_px:
        y_ticks.append({"y": zero_y, "label": "0"})
    y_ticks.append({"y": _y(min_v), "label": f"{min_v:+,.0f}"})

    return {
        "width": width, "height": height,
        "plot_left": margin_left, "plot_right": width - margin_right,
        "points": points, "area_points": area_points, "markers": markers,
        "zero_y": _y(0.0), "x_ticks": x_ticks, "y_ticks": y_ticks,
        "color": "#b8362f" if is_up else "#1f7a4d",
        "fill": "rgba(184,54,47,.12)" if is_up else "rgba(31,122,77,.12)",
        "last": {
            "x": markers[-1]["x"], "y": markers[-1]["y"], "label": f"{values[-1]:+,.2f}",
            # Clamped so the callout text never renders above the plot's own
            # top edge when the last point happens to sit right at the peak.
            "label_y": max(markers[-1]["y"] - 8, margin_top + 8),
        },
    }


def merge_ticker_timeline_intraday(entries: list[dict]) -> list[dict]:
    """get_timeline()'s "intraday" entries are raw, one row per
    intraday_decision_events record -- unlike get_intraday_view (see
    enrich_intraday_events above), they never get cross-referenced against
    the real trade ledger, so the same redundant 关注状态变更 echoes that
    function folds away show up here too: a stock that got its watch
    status flipped back and forth, or had a manual note followed by the
    "已执行" status-change echo of the same real trade, ends up with
    several near-duplicate 盘中记录 rows on the same day.

    Same rule as enrich_intraday_events, just grouped by day instead of
    working within a single trade_date's events: within one calendar day,
    if exactly one of that day's intraday entries has a linked formal
    execution, every other intraday entry from that same day folds into
    it as entry["related_notes"] and is dropped from the returned list.
    A day with zero or more than one linked execution is left untouched
    (no anchor to fold into, or genuinely more than one real trade that
    day) -- a reversed execution doesn't count as a real one here since
    get_event_executions only returns 'active' rows, so a same-day mistake
    that got corrected doesn't block the merge or masquerade as the day's
    real trade. Only intraday-kind entries participate -- plan/review/
    observation entries are a different story each and never merge.

    Used by both build_monthly_review_context (每只本月交易过的股票, date
    range clipped to the month) and stock_dossier's /stocks/{ticker} page
    (一只股票的完整历史 timeline, no date filtering) -- same raw
    get_timeline() read, same duplication problem either way."""
    intraday_items = [item for item in entries if item["kind"] == "intraday"]
    event_executions = portfolio_store.get_event_executions([item["event_id"] for item in intraday_items])
    for item in intraday_items:
        execution = event_executions.get(item["event_id"])
        item["formal_execution"] = execution
        # An auto-logged 关注状态变更 event's title just parrots whatever the
        # watchlist plan's own planned_action text was (e.g. "观察") at the
        # moment it executes -- see update_watch_status -- which goes stale
        # the instant the REAL action doesn't match the plan (planned to
        # just watch, actually bought). A linked formal execution is more
        # authoritative than that inherited label; same override
        # enrich_intraday_events already applies for 今日总览/交易日档案's
        # own view of this exact scenario, just missing here before.
        if execution and INTRADAY_ACTION_TONES.get(item["title"]) not in ("buy", "sell"):
            item["title"] = execution["side_label"]

    by_date: dict[str, list[dict]] = {}
    for item in intraday_items:
        by_date.setdefault(item["date"], []).append(item)

    consumed_ids = set()
    for day_items in by_date.values():
        anchors = [item for item in day_items if item["formal_execution"]]
        if len(anchors) != 1:
            continue
        anchor = anchors[0]
        others = sorted((item for item in day_items if item is not anchor), key=lambda item: item["sort_at"])
        if others:
            anchor["related_notes"] = others
            consumed_ids.update(item["event_id"] for item in others)

    return [item for item in entries if item.get("event_id") not in consumed_ids]


# Fixed reading order inside one day of a stock's timeline: why it was being
# watched, what the plan was, what was written and done during the day, then
# the reflection. Within a kind, oldest real write first.
TIMELINE_KIND_ORDER = {"cycle": 0, "plan": 1, "intraday": 2, "trade": 3, "review": 4, "archive": 5}


def drop_empty_status_entries(entries: list[dict]) -> list[dict]:
    """An auto-logged 关注状态变更 the user never wrote anything into is just
    a system echo (e.g. 观察中 → 已放弃); it stays out of the timeline unless
    it's carrying something: a linked real trade, notes folded into it, or a
    same-day review (see merge_ticker_timeline_intraday and the monthly
    PDF's review fold)."""
    return [
        item for item in entries
        if not (
            item["kind"] == "intraday" and item.get("source_type") not in (None, "manual")
            and not item.get("has_own_content") and not item.get("formal_execution")
            and not item.get("related_notes") and not item.get("review")
        )
    ]


def group_timeline_by_day(entries: list[dict], *, newest_first: bool) -> list[dict]:
    """[{date, items}] with each day's items in TIMELINE_KIND_ORDER."""
    by_date: dict[str, list[dict]] = {}
    for item in entries:
        by_date.setdefault(item["date"], []).append(item)
    return [
        {
            "date": day,
            "items": sorted(
                by_date[day],
                key=lambda item: (TIMELINE_KIND_ORDER.get(item["kind"], 9), item.get("time_label") or ""),
            ),
        }
        for day in sorted(by_date, reverse=newest_first)
    ]


def build_monthly_review_context(month: str) -> dict:
    """Everything the monthly PDF ("月度复盘报告") renders: this month's
    core stats (build_trading_statistics, same function /statistics uses),
    the 操作评级/计划执行 aggregate, and — for every ticker traded this
    month — its full get_timeline() filtered down to that round's own full
    open-to-close lifecycle (not just whatever falls inside this calendar
    month -- see the earliest_open lower bound below), attached as
    group["timeline_entries"] right onto that ticker's own
    stats["by_ticker"] entry. get_timeline already unifies 个股跟踪
    observations, plans, intraday events (incl. 临时想法) and stock reviews
    (incl. 核心教训) per ticker, so this is the one place the merged "个股
    复盘" section (chart + episode table + timeline, one card per ticker)
    pulls from -- no separate range queries needed."""
    year_text, month_text = month.split("-")
    today = datetime.now(SHANGHAI).date()
    from_date, to_date = _month_bounds(date(int(year_text), int(month_text), 1), today)

    episodes = portfolio_store.get_trade_episodes()
    trades = portfolio_store.get_portfolio()["trades"]
    stats = build_trading_statistics(episodes, trades, from_date, to_date, today)
    stats["review_stats"] = plan_store.get_stock_review_stats(from_date, to_date)
    us_stock_enabled = plan_store.get_feature_settings()["us_stock_enabled"]
    stats["us_stock_enabled"] = us_stock_enabled
    if us_stock_enabled:
        us_episodes = portfolio_store.get_us_stock_episodes()
        us_trades = portfolio_store.get_us_stock_trades()
        stats["us_stats"] = build_us_trading_statistics(us_episodes, us_trades, from_date, to_date)
    else:
        stats["us_stats"] = None

    # A 操作复盘 entry (daily_stock_reviews) is one row per stock per DAY,
    # not per execution -- it doesn't carry its own buy/sell direction, so
    # the timeline used to just show "A级 · 已完成" with no hint of what
    # was actually done that day. Cross-referencing the same day's real
    # executions for that ticker (side, buy/sell) is what actually answers
    # that, without needing a new query -- trades is already loaded above.
    trade_sides_by_ticker_date: dict[tuple[str, str], set[str]] = {}
    for trade in trades:
        if trade["status"] == "active":
            trade_sides_by_ticker_date.setdefault((trade["ticker"], trade["trade_date"]), set()).add(trade["side"])

    for group in stats["by_ticker"]:
        # One chart per ticker (not per episode) covering every episode this
        # month, same "no hindsight" rule as the daily dossier's charts --
        # to_date is already clamped to today for an in-progress month (see
        # _month_bounds), so this can't show price action or 买卖点 from
        # after the report's own window either. overlay_live_today=True
        # covers exporting the current, still-in-progress month itself: when
        # to_date is today and today's bar hasn't settled yet, a stock sold
        # today would otherwise show no candle (and no sell marker, which
        # needs a same-date bar to anchor to) for the one day that's the
        # whole reason someone's exporting mid-month.
        earliest_open = min(episode["open_date"] for episode in group["episodes"])
        # Stashed on the group (not just a local var here) -- the timeline
        # entries filter below needs this exact same lower bound, so a
        # round that opened months before it closed this month still gets
        # its full open-to-close lifecycle of notes/reviews shown, not just
        # whatever fell inside the calendar month being exported.
        group["earliest_open"] = earliest_open
        span_days = (date.fromisoformat(to_date) - date.fromisoformat(earliest_open)).days
        chart_cutoff = (date.fromisoformat(to_date) + timedelta(days=1)).isoformat()
        group["chart_history"] = market_data.get_stock_history_before(
            group["ticker"], chart_cutoff, days=max(60, span_days + 20), overlay_live_today=True
        )
        # The chart's own "window" size needs to match how many bars actually
        # came back (not just whatever was asked for) -- chart-core.js reads
        # a windowSize far past the real bar count as "this is a freshly-
        # IPO'd stock with too little history yet", and stretches the visible
        # range out to pad it proportionally, which is the opposite of what's
        # wanted here (show exactly what was fetched, no stretching).
        group["chart_window"] = len(group["chart_history"])
        chart_markers = portfolio_store.get_ticker_chart_markers(group["ticker"])
        group["chart_executions"] = [
            execution for execution in chart_markers["executions"] if execution["trade_date"] <= to_date
        ]
    lesson_count = 0
    for group in stats["by_ticker"]:
        # "trade" entries (raw buy/sell executions) are excluded here -- the
        # same card's own episode table (above, already attached to group)
        # shows every episode's open/close dates and P&L, so repeating each
        # execution here would just duplicate that in a noisier,
        # unaggregated form. A "review"
        # entry's own content IS its lesson (get_timeline maps
        # daily_stock_reviews.lesson straight into content) -- there used to
        # be a whole separate 核心教训汇总 section re-grouping these same
        # reviews by the same tickers into a second set of near-identical
        # cards; the template now just highlights a review entry in place
        # here instead of duplicating it into its own section.
        # Lower bound is the ticker's own earliest_open (see the chart setup
        # above), NOT the reporting month's own from_date -- a round bought
        # months before it closed this month still needs its full open-to-
        # close lifecycle of notes/reviews shown together, not just
        # whichever slice happens to fall inside the calendar month being
        # exported (which would silently drop the entry-side review/notes
        # entirely off both this and every intervening month's report).
        # Upper bound stays to_date, same "no future peeking" rule as the
        # chart's own cutoff.
        entries = [
            item for item in stock_research_store.get_timeline(group["ticker"])
            if item["kind"] != "trade" and group["earliest_open"] <= item["date"] <= to_date
        ]
        entries = merge_ticker_timeline_intraday(entries)
        for item in entries:
            if item["kind"] == "review":
                sides = trade_sides_by_ticker_date.get((group["ticker"], item["date"]), set())
                # Same "buy"/"sell"/"mixed" pill convention as
                # daily_dossier.html's .action-pill, for a reader who's seen
                # that report already.
                if sides == {"buy"}:
                    item["action_label"], item["action_class"] = "买入", "buy"
                elif sides == {"sell"}:
                    item["action_label"], item["action_class"] = "卖出", "sell"
                elif sides:
                    item["action_label"], item["action_class"] = "买卖", "mixed"
                item["dot_tone"] = item.get("action_class")
            elif item["kind"] == "intraday":
                # item["title"] is usually one of INTRADAY_ACTIONS (买入/卖出/
                # 加仓/减仓/放弃/撤单), but a watch_status-sourced anchor's
                # title can instead be its plan's own freeform
                # planned_action text (e.g. "减仓处理", "突破确认" -- see
                # DailyPlanStore.update_watchlist_status) that isn't in that
                # enum, so INTRADAY_ACTION_TONES.get() misses it even though
                # merge_ticker_timeline_intraday already proved it's the
                # day's one real trade -- fall back to the linked
                # execution's own side in that case, same as
                # enrich_intraday_events does for the live page.
                tone = INTRADAY_ACTION_TONES.get(item["title"])
                if not tone and item.get("formal_execution"):
                    tone = INTRADAY_ACTION_TONES.get(item["formal_execution"]["side_label"])
                item["dot_tone"] = tone

        # Fold a same-day 操作复盘 into its 盘中记录 anchor -- both are about
        # the exact same real action (one written in the moment, one written
        # reflectively, often the next day), so two separate "卖出" rows on
        # the same date just repeat each other. Only merges when that date's
        # intraday side has exactly one identifiable anchor (a
        # formal_execution-linked entry, same definition as
        # merge_ticker_timeline_intraday's own anchor) -- a date with no
        # clear anchor (or, in principle, more than one) leaves the review
        # as its own row rather than guessing which trade it belongs to.
        # daily_stock_reviews is one row per ticker per day, so there's
        # never more than one review to consider per date.
        anchors_by_date: dict[str, list[dict]] = {}
        reviews_by_date: dict[str, dict] = {}
        for item in entries:
            if item["kind"] == "intraday" and item.get("formal_execution"):
                anchors_by_date.setdefault(item["date"], []).append(item)
            elif item["kind"] == "review":
                reviews_by_date[item["date"]] = item
        consumed_review_ids = set()
        for review_date, review_item in reviews_by_date.items():
            anchors = anchors_by_date.get(review_date, [])
            if len(anchors) == 1:
                anchors[0]["review"] = review_item
                consumed_review_ids.add(id(review_item))
        entries = drop_empty_status_entries([item for item in entries if id(item) not in consumed_review_ids])

        # Sorted ascending by (attributed date, real time-of-writing) —
        # grouping by attributed date is what lets a reader match each
        # entry to the right day's K-line, but same-day entries need their
        # own explicit secondary key too: relying on this being "whatever
        # order they arrived in" (from get_timeline's own separate,
        # differently-purposed descending sort) is exactly the kind of
        # accidental ordering that made a same-day fold's notes and a
        # same-day non-folded entry's notes inconsistent with each other
        # before this — time_label (already computed by get_timeline) gives
        # every entry, of every kind, the same real-time tiebreak that
        # merge_ticker_timeline_intraday's own related_notes fold already
        # uses (oldest real write first, i.e. read top-to-bottom as it was
        # actually written), instead of leaving it to chance.
        days = group_timeline_by_day(entries, newest_first=False)
        entries = [item for day in days for item in day["items"]]
        group["timeline_days"] = days
        lesson_count += sum(
            1 for item in entries
            if (item["kind"] == "review" and item["content"]) or (item.get("review") and item["review"]["content"])
        )
        # Attached directly onto the SAME group dict 04's own chart/episode
        # data already lives on (rather than built up into a separate
        # ticker_notes list keyed by ticker) -- the two used to render as
        # two separate per-stock card sets (04 逐笔交易明细 / 05 个股跟踪与
        # 临时想法), forcing a reader to flip between a stock's trade
        # facts and what they were actually thinking at the time. One
        # merged "个股复盘" card per ticker needs both halves on the one
        # dict the template already loops over.
        group["timeline_entries"] = entries

    # US per-ticker cards, parallel to the A股 loop above but built without
    # stock_research_store.get_timeline() -- that store's normalize_ticker
    # rejects a non-A股 ticker outright (see us_stock_trades' own schema
    # comment: individual-stock-tracking stays out of scope for US
    # entirely), so there's no 个股跟踪/计划/盘中记录 to pull in anyway.
    # The two sources that DO carry real detail for a US ticker -- its own
    # us_stock_trades rows (rationale, side, price, qty) and any
    # daily_stock_reviews saved against it (already ticker-agnostic, see
    # save_stock_review's market="US" branch) -- are assembled directly
    # here instead.
    if us_stock_enabled and stats["us_stats"]["by_ticker"]:
        us_trades_by_ticker: dict[str, list[dict]] = {}
        for trade in us_trades:
            if trade["status"] == "active":
                us_trades_by_ticker.setdefault(trade["ticker"], []).append(trade)
        for group in stats["us_stats"]["by_ticker"]:
            earliest_open = min(episode["open_date"] for episode in group["episodes"])
            group["earliest_open"] = earliest_open
            # No chart ever for US -- there is no market data source to draw
            # one from (unlike the A股 loop's get_stock_history_before call,
            # which self-degrades to [] for a non-A股 ticker on its own,
            # this card never even attempts the call).
            group["chart_history"] = []
            group["chart_executions"] = []
            group["chart_window"] = 0
            # "trade" entries are KEPT here (unlike the A股 loop, which
            # excludes them since its episode table + intraday records
            # already cover per-execution facts elsewhere) -- US has no
            # 盘中记录 workflow at all, so a trade's own rationale/price/qty
            # only ever lives on the trade row itself.
            entries = []
            for trade in us_trades_by_ticker.get(group["ticker"], []):
                if earliest_open <= trade["trade_date"] <= to_date:
                    side_label = "买入" if trade["side"] == "buy" else "卖出"
                    entries.append({
                        "date": trade["trade_date"], "time_label": trade["trade_date"],
                        "kind": "trade", "kind_label": "成交账本", "title": side_label,
                        "action_label": side_label, "action_class": trade["side"], "dot_tone": trade["side"],
                        "content": trade.get("rationale") or "",
                    })
            reviews = plan_store.get_stock_reviews_for_ticker(group["ticker"], earliest_open, to_date)
            trades_by_date: dict[str, list[dict]] = {}
            for entry in entries:
                trades_by_date.setdefault(entry["date"], []).append(entry)
            for review in reviews:
                adherence_label = {"planned": "计划内", "valid_improvisation": "临场发挥", "unplanned": "计划外"}.get(review.get("plan_adherence"), "")
                title = f"{review['process_grade'] + '级 · ' if review.get('process_grade') else ''}{'已完成' if review['status'] == 'completed' else '草稿'}"
                if adherence_label:
                    title = f"{title} · {adherence_label}"
                review_date = str(review["trade_date"])
                review_entry = {
                    "title": title, "content": review.get("lesson") or "",
                    "detail": review.get("did_well") or "", "risk": review.get("needs_improvement") or "",
                    "entry_assessment": review.get("entry_assessment") or "",
                    "exit_assessment": review.get("exit_assessment") or "",
                    "risk_assessment": review.get("risk_assessment") or "",
                }
                # Same "one real action, one row" idea as
                # merge_ticker_timeline_intraday's anchor fold for A股,
                # simplified since there's no separate 盘中记录/正式成交
                # split to reconcile here -- the trade entry IS the atomic
                # action. Only folds when exactly one trade matches that
                # date; an ambiguous multi-trade day keeps the review as
                # its own row rather than guessing which trade it's about.
                same_day_trades = trades_by_date.get(review_date, [])
                if len(same_day_trades) == 1:
                    same_day_trades[0]["review"] = review_entry
                else:
                    entries.append({
                        "date": review_date, "time_label": review_date,
                        "kind": "review", "kind_label": "操作复盘", **review_entry,
                    })
            group["timeline_days"] = group_timeline_by_day(entries, newest_first=False)
            entries = [item for day in group["timeline_days"] for item in day["items"]]
            group["timeline_entries"] = entries
            lesson_count += sum(
                1 for item in entries
                if (item["kind"] == "review" and item["content"]) or (item.get("review") and item["review"]["content"])
            )

    return {
        "month": month, "from_date": from_date, "to_date": to_date,
        "stats": stats, "equity_svg": _equity_svg_points(stats["equity_curve"]),
        "lesson_count": lesson_count,
        "generated_at": datetime.now(SHANGHAI).strftime("%Y-%m-%d %H:%M"),
    }


@app.get("/statistics", response_class=HTMLResponse)
def statistics(
    request: Request,
    from_date: Optional[str] = Query(default=None),
    to_date: Optional[str] = Query(default=None),
    month: Optional[str] = Query(default=None),
    year: Optional[int] = Query(default=None),
    year_pick: Optional[int] = Query(default=None),
    month_pick: Optional[int] = Query(default=None),
):
    today = datetime.now(SHANGHAI).date()
    # The year/month quick-picker is two plain <select>s (see statistics.html)
    # rather than one combined value, since a native form can't merge two
    # selects into one "YYYY-MM" field without JS -- combining them here
    # keeps the whole feature server-rendered, no client script needed.
    if year_pick and month_pick and not month:
        month = f"{year_pick:04d}-{month_pick:02d}"
    if month:
        year_text, month_text = month.split("-")
        from_date, to_date = _month_bounds(date(int(year_text), int(month_text), 1), today)
    elif year:
        from_date, to_date = _year_bounds(year, today)
    elif from_date or to_date:
        from_date = from_date or _months_ago_first_day(today, 11)
        to_date = to_date or today.isoformat()
    else:
        from_date, to_date = _month_bounds(today, today)
    if from_date > to_date:
        from_date, to_date = to_date, from_date

    # Prev/next month nav is anchored to from_date's own calendar month,
    # whatever produced this range -- an explicit ?month=, the current-month
    # default, or even a manual/preset range -- so the buttons always step
    # by one calendar month relative to wherever the view currently starts.
    anchor_year, anchor_month = int(from_date[:4]), int(from_date[5:7])
    prev_year, prev_month = _shift_month(anchor_year, anchor_month, -1)
    next_year, next_month = _shift_month(anchor_year, anchor_month, 1)
    # Same idea, one level up -- always steps by a full calendar year
    # relative to from_date's own year, regardless of whether the current
    # view is a single month, a custom range, or already a full year.
    prev_calendar_year, next_calendar_year = anchor_year - 1, anchor_year + 1

    episodes = portfolio_store.get_trade_episodes()
    trades = portfolio_store.get_portfolio()["trades"]
    stats = build_trading_statistics(episodes, trades, from_date, to_date, today)
    stats["review_stats"] = plan_store.get_stock_review_stats(from_date, to_date)
    us_stock_enabled = plan_store.get_feature_settings()["us_stock_enabled"]
    stats["us_stock_enabled"] = us_stock_enabled
    if us_stock_enabled:
        us_episodes = portfolio_store.get_us_stock_episodes()
        us_trades = portfolio_store.get_us_stock_trades()
        stats["us_stats"] = build_us_trading_statistics(us_episodes, us_trades, from_date, to_date)
    else:
        stats["us_stats"] = None
    # Earliest traded year bounds the year picker so it never lists years
    # with no data to jump to -- trades is already loaded in full above, so
    # this is a plain min() over it rather than a second query.
    earliest_year = int(min((t["trade_date"] for t in trades), default=today.isoformat())[:4])
    stats["month_nav"] = {
        "prev_month": f"{prev_year:04d}-{prev_month:02d}",
        "next_month": f"{next_year:04d}-{next_month:02d}",
        "next_disabled": (next_year, next_month) > (today.year, today.month),
        "half_year_from": _months_ago_first_day(today, 5),
        "one_year_from": _months_ago_first_day(today, 11),
        # Calendar-year paging -- always steps a full year relative to
        # from_date's own year (see prev_calendar_year/next_calendar_year
        # above), the same "wherever the view currently starts" anchoring
        # as the month prev/next buttons right next to it.
        "prev_year": prev_calendar_year,
        "next_year": next_calendar_year,
        "next_year_disabled": next_calendar_year > today.year,
        "this_year": today.year,
        "today": today.isoformat(),
        "years": list(range(today.year, earliest_year - 1, -1)),
        "months": list(range(1, 13)),
        "current_year": anchor_year,
        "current_month": anchor_month,
    }
    return templates.TemplateResponse(
        request=request, name="statistics.html",
        context={"stats": stats, "active_page": "statistics"},
    )


@app.get("/statistics/export.pdf")
def statistics_export_pdf(month: Optional[str] = Query(default=None)):
    today = datetime.now(SHANGHAI).date()
    target_month = month or f"{today.year:04d}-{today.month:02d}"
    try:
        context = build_monthly_review_context(target_month)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    html = templates.get_template("print/monthly_review.html").render(**context)
    pdf_bytes = render_html_to_pdf(html)
    filename = f"月度复盘-{target_month}.pdf"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f"attachment; filename=monthly-review.pdf; filename*=UTF-8''{quote(filename)}"},
    )


@app.get("/statistics/export.png")
def statistics_export_png(month: Optional[str] = Query(default=None)):
    today = datetime.now(SHANGHAI).date()
    target_month = month or f"{today.year:04d}-{today.month:02d}"
    try:
        context = build_monthly_review_context(target_month)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    html = templates.get_template("print/monthly_review.html").render(**context)
    image_bytes = render_html_to_image(html)
    filename = f"月度复盘-{target_month}.png"
    return Response(
        content=image_bytes,
        media_type="image/png",
        headers={"Content-Disposition": f"attachment; filename=monthly-review.png; filename*=UTF-8''{quote(filename)}"},
    )


def portfolio_redirect(*, message: str | None = None, error: str | None = None, anchor: str = "trade-ledger"):
    query = urlencode({key: value for key, value in {"message": message, "error": error}.items() if value})
    return RedirectResponse(url=f"/portfolio{('?' + query) if query else ''}#{anchor}", status_code=303)


@app.post("/portfolio/openings")
async def create_opening_position(request: Request):
    form = await read_local_form(request)
    form.pop("form_token", None)
    return_to = form.pop("return_to", "")
    try:
        market_data.validate_cached_stock_identity(form.get("ticker", ""), form.get("stock_name", ""))
        portfolio_store.add_opening_position(**form)
        ensure_research_stock_active(
            ticker=form.get("ticker", ""), stock_name=form.get("stock_name", ""),
            thscode=form.get("thscode", ""), followed_date=form.get("as_of_date", ""),
            start_reason="由期初持仓自动建立个股档案",
        )
    except (ValueError, TypeError) as exc:
        if return_to == "settings":
            return RedirectResponse(url=f"/settings?opening_error={urlencode({'e': str(exc)})[2:]}#opening-position-settings", status_code=303)
        return portfolio_redirect(error=str(exc), anchor="opening-position")
    if return_to == "settings":
        return RedirectResponse(url=f"/settings?{urlencode({'opening_message': '期初持仓已保存'})}#opening-position-settings", status_code=303)
    return portfolio_redirect(message="初始持仓已保存，后续成交将从这份成本与数量继续滚动。", anchor="current-positions")


@app.post("/portfolio/trades")
async def create_portfolio_trade(request: Request):
    form = await read_local_form(request)
    form.pop("form_token", None)
    return_to = form.pop("return_to", "")
    try:
        market_data.validate_cached_stock_identity(form.get("ticker", ""), form.get("stock_name", ""))
        portfolio_store.add_execution(**form)
        ensure_research_stock_active(
            ticker=form.get("ticker", ""), stock_name=form.get("stock_name", ""),
            thscode=form.get("thscode", ""), followed_date=form.get("trade_date", ""),
            start_reason="由正式成交自动建立个股档案",
        )
    except (ValueError, TypeError) as exc:
        if return_to.startswith("/") and not return_to.startswith("//"):
            base, separator, fragment = return_to.partition("#")
            target = f"{base}{'&' if '?' in base else '?'}trade_error={urlencode({'e': str(exc)})[2:]}"
            return RedirectResponse(url=f"{target}{separator}{fragment}", status_code=303)
        return portfolio_redirect(error=str(exc), anchor="manual-trade")
    if return_to.startswith("/") and not return_to.startswith("//"):
        base, separator, fragment = return_to.partition("#")
        target = f"{base}{'&' if '?' in base else '?'}trade_saved=1"
        return RedirectResponse(url=f"{target}{separator}{fragment}", status_code=303)
    return portfolio_redirect(message="成交已登记，费用、现金影响和持仓成本已自动计算。")


@app.post("/portfolio/trades/{execution_id}/reverse")
async def reverse_portfolio_trade(execution_id: str, request: Request):
    form = await read_local_form(request)
    try:
        portfolio_store.reverse_execution(execution_id, form.get("reversal_reason", ""))
    except ValueError as exc:
        return portfolio_redirect(error=str(exc))
    return portfolio_redirect(message="成交已标记撤销，原始记录及撤销原因均已保留。")


@app.post("/portfolio/us-trades")
async def create_us_stock_trade(request: Request):
    # No market-data validation counterpart to validate_cached_stock_identity
    # above -- there is no local symbol catalog for US tickers to check
    # against (see us_stock_trades' own schema comment for why this whole
    # feature is a plain flat ledger, not layered onto the A股 pipeline).
    form = await read_local_form(request)
    form.pop("form_token", None)
    try:
        portfolio_store.add_us_stock_trade(**form)
    except (ValueError, TypeError) as exc:
        return portfolio_redirect(error=str(exc), anchor="manual-us-trade")
    return portfolio_redirect(message="美股成交已登记。", anchor="us-trade-ledger")


@app.post("/portfolio/us-sync")
async def sync_us_stock_from_ibkr(request: Request):
    """立即同步: today's executions, the year backstop, then IBKR's positions
    — the same three runs the timers do, in one click."""
    await read_local_form(request)
    config = ibkr_sync.load_config()
    if not config:
        return portfolio_redirect(error="IBKR 同步尚未配置", anchor="us-trade-ledger")
    results = []
    for index, kind in enumerate(("trades_today", "activity", "positions")):
        if index:
            await asyncio.sleep(2)  # IBKR allows 1 request/second per token
        results.append(await asyncio.to_thread(ibkr_sync.run_sync, portfolio_store, kind, config=config))
    errors = [f"{ibkr_sync.KIND_LABELS[item['kind']]}：{item['message']}" for item in results if item["status"] == "error"]
    if errors:
        return portfolio_redirect(error="；".join(errors), anchor="us-trade-ledger")
    imported = sum(item.get("new_executions") or 0 for item in results)
    return portfolio_redirect(message=f"IBKR 同步完成，新导入 {imported} 笔成交。", anchor="us-trade-ledger")


@app.post("/portfolio/us-trades/{trade_id}/reverse")
async def reverse_us_stock_trade_route(trade_id: str, request: Request):
    form = await read_local_form(request)
    try:
        portfolio_store.reverse_us_stock_trade(trade_id, form.get("reversal_reason", ""))
    except ValueError as exc:
        return portfolio_redirect(error=str(exc), anchor="us-trade-ledger")
    return portfolio_redirect(message="美股成交已标记撤销，原始记录及撤销原因均已保留。", anchor="us-trade-ledger")


@app.get("/settings/daily-close/status", response_class=HTMLResponse)
def settings_daily_close_status(request: Request):
    return render_daily_close_settings(request)


@app.post("/settings/daily-close", response_class=HTMLResponse)
async def settings_daily_close_start(request: Request):
    await read_local_form(request)
    result = daily_close_runner.start_background()
    if result.get("accepted"):
        message = "日终结算任务已启动，状态会自动更新。"
    else:
        message = "已有日终结算任务正在运行，请等待当前任务完成。"
    return render_daily_close_settings(request, message)


def render_historical_backfill_settings(
    request: Request,
    selected_date: str | None = None,
    action_message: str | None = None,
):
    candidates = market_data.market_cache.get_historical_backfill_candidates()
    available_dates = {str(item["trade_date"]) for item in candidates}
    if not selected_date and candidates:
        selected_date = str(candidates[0]["trade_date"])
    return templates.TemplateResponse(
        request=request,
        name="partials/historical_backfill_settings.html",
        context={
            "backfill": get_daily_close_settings_view(selected_date) if selected_date else None,
            "backfill_candidates": candidates,
            "selected_backfill_date": selected_date,
            "selected_is_candidate": bool(selected_date and selected_date in available_dates),
            "form_token": FORM_TOKEN,
            "action_message": action_message,
            "market_cache_writable": not market_data.market_cache.read_only,
        },
    )


@app.get("/settings/backfill/status", response_class=HTMLResponse)
def settings_backfill_status(request: Request, date: Optional[str] = Query(default=None)):
    if date:
        try:
            date = DailyPlanStore.validate_date(date)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    return render_historical_backfill_settings(request, date)


@app.post("/settings/backfill", response_class=HTMLResponse)
async def settings_backfill_start(request: Request):
    form = await read_local_form(request)
    try:
        trade_date = DailyPlanStore.validate_date(form.get("trade_date", ""))
    except ValueError as exc:
        return render_historical_backfill_settings(request, None, str(exc))
    candidates = market_data.market_cache.get_historical_backfill_candidates()
    allowed_dates = {str(item["trade_date"]) for item in candidates}
    if trade_date not in allowed_dates:
        return render_historical_backfill_settings(
            request,
            trade_date,
            "该日期没有可安全补算的正式快照，或趋势数据已经完成。",
        )
    result = daily_close_runner.start_background(trade_date)
    message = (
        f"已开始补算 {trade_date}，只会复用该日正式快照。"
        if result.get("accepted")
        else result.get("error") or "已有结算任务正在运行，请稍后重试。"
    )
    return render_historical_backfill_settings(request, trade_date, message)


@app.post("/today/plan", response_class=HTMLResponse)
@app.post("/review-plan/plan", response_class=HTMLResponse)
async def save_today_plan(request: Request):
    form = await read_local_form(request)
    trade_date = form.get("trade_date", "")
    try:
        ensure_editable_plan_date(request, trade_date)
        plan_store.save_plan(
            trade_date=trade_date,
            market_view=form.get("market_view", ""),
            position_limit_pct=int(form.get("position_limit_pct") or 0),
            focus_themes=form.get("focus_themes", ""),
            strategy_note=form.get("strategy_note", ""),
            risk_note=form.get("risk_note", ""),
            review_date=form.get("review_date") or trade_date,
            status=form.get("plan_status", "published"),
        )
    except (TypeError, ValueError) as exc:
        return plan_mutation_response(request, trade_date, str(exc))
    return plan_mutation_response(request, trade_date)


@app.post("/review-plan/session-review", response_class=HTMLResponse)
async def save_session_review(request: Request):
    form = await read_local_form(request)
    trade_date = form.get("trade_date", "")
    status = form.get("review_status", "draft")
    try:
        archive = get_archive_context(selected_date=trade_date)
        if status == "completed" and not archive["is_review_available"]:
            raise ValueError("交易日尚未收盘，可以保存草稿，收盘后再完成复盘")
        plan_store.save_session_review(
            trade_date=trade_date,
            status=status,
            execution_assessment=form.get("execution_assessment", ""),
            did_well=form.get("did_well", ""),
            needs_improvement=form.get("needs_improvement", ""),
            lesson=form.get("lesson", ""),
            next_day_note=form.get("next_day_note", ""),
        )
    except ValueError as exc:
        return review_mutation_response(request, trade_date, error=str(exc))
    message = "盘后复盘已完成" if status == "completed" else "复盘草稿已保存"
    return review_mutation_response(request, trade_date, message=message)


@app.post("/review-plan/session-review/skip", response_class=HTMLResponse)
async def skip_session_review(request: Request):
    form = await read_local_form(request)
    trade_date = form.get("trade_date", "")
    try:
        archive = get_archive_context(selected_date=trade_date)
        if not archive["is_review_available"]:
            raise ValueError("交易日尚未结束，不能提前跳过盘后复盘")
        plan_store.skip_session_review(
            trade_date=trade_date,
            reason=form.get("skip_reason", ""),
        )
    except ValueError as exc:
        return review_mutation_response(request, trade_date, error=str(exc))
    return review_mutation_response(request, trade_date, message="该交易日已标记为跳过，可随时重新补做")


@app.post("/today/watchlist", response_class=HTMLResponse)
@app.post("/review-plan/watchlist", response_class=HTMLResponse)
async def add_today_watchlist(request: Request):
    form = await read_local_form(request)
    trade_date = form.get("trade_date", "")
    try:
        ensure_editable_plan_date(request, trade_date)
        plan_store.add_watchlist_item(
            trade_date=trade_date,
            thscode=form.get("thscode", ""),
            ticker=form.get("ticker", ""),
            name=form.get("name", ""),
            theme=form.get("theme", ""),
            rationale=form.get("rationale", ""),
            trigger_condition=form.get("trigger_condition", ""),
            invalidation_condition=form.get("invalidation_condition", ""),
            planned_action=form.get("planned_action", ""),
        )
    except ValueError as exc:
        return plan_mutation_response(request, trade_date, str(exc))
    return plan_mutation_response(request, trade_date)


@app.post("/review-plan/watchlist/{item_id}/edit", response_class=HTMLResponse)
async def edit_plan_watchlist_item(item_id: str, request: Request):
    form = await read_local_form(request)
    trade_date = form.get("trade_date", "")
    try:
        ensure_editable_plan_date(request, trade_date)
        plan_store.update_watchlist_item(
            trade_date=trade_date,
            item_id=item_id,
            theme=form.get("theme", ""),
            rationale=form.get("rationale", ""),
            trigger_condition=form.get("trigger_condition", ""),
            invalidation_condition=form.get("invalidation_condition", ""),
            planned_action=form.get("planned_action", ""),
        )
    except ValueError as exc:
        return plan_mutation_response(request, trade_date, str(exc))
    return plan_mutation_response(request, trade_date)


@app.post("/review-plan/watchlist/{item_id}/delete", response_class=HTMLResponse)
async def delete_plan_watchlist_item(item_id: str, request: Request):
    form = await read_local_form(request)
    trade_date = form.get("trade_date", "")
    try:
        ensure_editable_plan_date(request, trade_date)
        plan_store.delete_watchlist_item(trade_date=trade_date, item_id=item_id)
    except ValueError as exc:
        return plan_mutation_response(request, trade_date, str(exc))
    return plan_mutation_response(request, trade_date)


@app.post("/review-plan/strategy-candidates/{candidate_id}/review", response_class=HTMLResponse)
async def review_strategy_candidate(candidate_id: str, request: Request):
    form = await read_local_form(request)
    target_date = form.get("target_date", "")
    try:
        ensure_editable_plan_date(request, target_date)
        plan_store.update_strategy_candidate(
            target_date=target_date,
            candidate_id=candidate_id,
            review_status=form.get("review_status", ""),
            review_note=form.get("review_note", ""),
        )
    except ValueError as exc:
        return render_strategy_candidate_panel(request, target_date, error=str(exc))
    return render_strategy_candidate_panel(request, target_date, message="筛选结论已保存")


@app.post("/review-plan/strategy-candidates/{candidate_id}/plan", response_class=HTMLResponse)
async def plan_strategy_candidate(candidate_id: str, request: Request):
    form = await read_local_form(request)
    target_date = form.get("target_date", "")
    try:
        ensure_editable_plan_date(request, target_date)
        plan_store.add_strategy_candidate_to_plan(
            target_date=target_date,
            candidate_id=candidate_id,
            theme=form.get("theme", ""),
            rationale=form.get("rationale", ""),
            trigger_condition=form.get("trigger_condition", ""),
            invalidation_condition=form.get("invalidation_condition", ""),
            planned_action=form.get("planned_action", "突破确认"),
        )
    except ValueError as exc:
        return render_strategy_candidate_panel(request, target_date, error=str(exc))
    response = render_strategy_candidate_panel(request, target_date, message="已筛入次日交易计划")
    response.headers["HX-Refresh"] = "true"
    return response


@app.post("/review-plan/strategy-candidates/{candidate_id}/promote", response_class=HTMLResponse)
async def promote_strategy_candidate(candidate_id: str, request: Request):
    form = await read_local_form(request)
    target_date = form.get("target_date", "")
    try:
        ensure_editable_plan_date(request, target_date)
        item = plan_store.get_strategy_candidate(target_date=target_date, candidate_id=candidate_id)
        ensure_research_stock_active(
            ticker=item["ticker"], stock_name=item["name"], thscode=item.get("thscode") or "",
            followed_date=target_date,
            start_reason=form.get("start_reason", "") or "由二进三候选主动升级为长期跟踪",
        )
        plan_store.mark_candidate_promoted(target_date=target_date, candidate_id=candidate_id)
    except ValueError as exc:
        return render_strategy_candidate_panel(request, target_date, error=str(exc))
    return render_strategy_candidate_panel(request, target_date, message="已加入长期个股跟踪")


@app.post("/review-plan/watchlist/{item_id}/promote", response_class=HTMLResponse)
async def promote_plan_watchlist_item(item_id: str, request: Request):
    form = await read_local_form(request)
    trade_date = form.get("trade_date", "")
    try:
        ensure_editable_plan_date(request, trade_date)
        item = plan_store.get_watchlist_item(trade_date=trade_date, item_id=item_id)
        ensure_research_stock_active(
            ticker=item.get("ticker") or "", stock_name=item["name"],
            thscode=item.get("thscode") or "", theme=item.get("theme") or "",
            followed_date=trade_date,
            start_reason=form.get("start_reason", "") or "由交易计划主动升级为长期跟踪",
        )
    except ValueError as exc:
        return plan_mutation_response(request, trade_date, str(exc))
    response = plan_mutation_response(request, trade_date)
    response.headers["HX-Refresh"] = "true"
    return response


@app.post("/review-plan/watchlist/{item_id}/status", response_class=HTMLResponse)
async def update_plan_watch_status(item_id: str, request: Request):
    form = await read_local_form(request)
    trade_date = form.get("trade_date", "")
    try:
        ensure_editable_plan_date(request, trade_date)
        result = plan_store.update_watch_status(
            trade_date=trade_date,
            item_id=item_id,
            status=form.get("status", ""),
        )
    except ValueError as exc:
        return plan_mutation_response(request, trade_date, str(exc))
    response = plan_mutation_response(request, trade_date)
    if result["changed"]:
        response.headers["HX-Trigger"] = "intradayChanged"
    return response


@app.post("/today/watchlist/{item_id}/status", response_class=HTMLResponse)
async def update_today_watch_status(item_id: str, request: Request):
    form = await read_local_form(request)
    trade_date = form.get("trade_date", "")
    try:
        result = plan_store.update_watch_status(
            trade_date=trade_date,
            item_id=item_id,
            status=form.get("status", ""),
        )
    except ValueError as exc:
        if request.headers.get("hx-request", "").lower() == "true":
            return render_execution_panel(request, trade_date, str(exc))
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if request.headers.get("hx-request", "").lower() == "true":
        response = render_execution_panel(request, trade_date)
        if result["changed"]:
            response.headers["HX-Trigger"] = "intradayChanged"
        return response
    return RedirectResponse(url="/#plan-execution-panel", status_code=303)


@app.get("/today/intraday", response_class=HTMLResponse)
def today_intraday_panel(request: Request, date: str = Query(...)):
    return render_intraday_panel(request, date, mode="today")


@app.get("/review-plan/intraday", response_class=HTMLResponse)
def review_intraday_panel(request: Request, date: str = Query(...)):
    return render_intraday_panel(request, date, mode="review")


async def create_intraday_record(request: Request, *, mode: str):
    form = await read_local_form(request)
    trade_date = form.get("trade_date", "")
    try:
        if trade_date > datetime.now(SHANGHAI).strftime("%Y-%m-%d"):
            raise ValueError("不能为尚未发生的交易日添加盘中记录")
        plan_store.add_intraday_event(
            trade_date=trade_date,
            occurred_time=form.get("occurred_time", ""),
            event_type=form.get("event_type", ""),
            stock_name=form.get("stock_name", ""),
            ticker=form.get("ticker", ""),
            thscode=form.get("thscode", ""),
            content=form.get("content", ""),
            action=form.get("action", "未标记"),
            price=form.get("price", ""),
            position_pct=form.get("position_pct", ""),
        )
    except ValueError as exc:
        return intraday_mutation_response(request, trade_date, mode=mode, error=str(exc))
    return intraday_mutation_response(request, trade_date, mode=mode, message="盘中记录已保存")


@app.post("/today/intraday", response_class=HTMLResponse)
async def create_today_intraday(request: Request):
    return await create_intraday_record(request, mode="today")


@app.post("/review-plan/intraday", response_class=HTMLResponse)
async def create_review_intraday(request: Request):
    return await create_intraday_record(request, mode="review")


async def edit_intraday_record(event_id: str, request: Request, *, mode: str):
    form = await read_local_form(request)
    trade_date = form.get("trade_date", "")
    try:
        plan_store.update_intraday_event(
            trade_date=trade_date,
            event_id=event_id,
            occurred_time=form.get("occurred_time", ""),
            content=form.get("content", ""),
            action=form.get("action", "未标记"),
            price=form.get("price", ""),
            position_pct=form.get("position_pct", ""),
        )
    except ValueError as exc:
        return intraday_mutation_response(request, trade_date, mode=mode, error=str(exc))
    return intraday_mutation_response(request, trade_date, mode=mode, message="记录细节已更新")


@app.post("/today/intraday/{event_id}", response_class=HTMLResponse)
async def edit_today_intraday(event_id: str, request: Request):
    return await edit_intraday_record(event_id, request, mode="today")


@app.post("/review-plan/intraday/{event_id}", response_class=HTMLResponse)
async def edit_review_intraday(event_id: str, request: Request):
    return await edit_intraday_record(event_id, request, mode="review")


async def remove_intraday_record(event_id: str, request: Request, *, mode: str):
    form = await read_local_form(request)
    trade_date = form.get("trade_date", "")
    try:
        plan_store.delete_intraday_event(trade_date=trade_date, event_id=event_id)
    except ValueError as exc:
        return intraday_mutation_response(request, trade_date, mode=mode, error=str(exc))
    return intraday_mutation_response(request, trade_date, mode=mode, message="手动记录已删除")


@app.post("/today/intraday/{event_id}/delete", response_class=HTMLResponse)
async def delete_today_intraday(event_id: str, request: Request):
    return await remove_intraday_record(event_id, request, mode="today")


@app.post("/review-plan/intraday/{event_id}/delete", response_class=HTMLResponse)
async def delete_review_intraday(event_id: str, request: Request):
    return await remove_intraday_record(event_id, request, mode="review")


@app.get("/market-emotion", response_class=HTMLResponse)
def market_emotion(
    request: Request,
    date: Optional[str] = Query(default=None),
    q: str = Query(default="", max_length=40),
    board: str = Query(default="all"),
    theme: str = Query(default="", max_length=40),
):
    params = {
        key: value
        for key, value in {
            "date": date,
            "q": q.strip() or None,
            "board": board if board != "all" else None,
            "theme": theme.strip() or None,
        }.items()
        if value is not None
    }
    dashboard_url = "/dashboard" + (f"?{urlencode(params)}" if params else "")
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={"dashboard_url": dashboard_url, "active_page": "emotion"},
    )


@app.get("/dashboard", response_class=HTMLResponse)
def dashboard(
    request: Request,
    date: Optional[str] = Query(default=None),
    q: str = Query(default="", max_length=40),
    board: str = Query(default="all"),
    theme: str = Query(default="", max_length=40),
):
    return render_dashboard(request, date, q, board, theme, refresh=False)


@app.post("/dashboard/refresh", response_class=HTMLResponse)
def refresh_dashboard(
    request: Request,
    date: Optional[str] = Query(default=None),
    q: str = Query(default="", max_length=40),
    board: str = Query(default="all"),
    theme: str = Query(default="", max_length=40),
):
    return render_dashboard(request, date, q, board, theme, refresh=True)


@app.post("/ops/daily-close", status_code=202)
def start_daily_close(request: Request):
    require_daily_close_access(request)
    result = daily_close_runner.start_background()
    status_code = 202 if result.get("accepted") else 409
    return JSONResponse(result, status_code=status_code)


@app.get("/ops/daily-close/status")
def daily_close_status(request: Request, date: Optional[str] = Query(default=None)):
    require_daily_close_access(request)
    if date:
        try:
            date = DailyPlanStore.validate_date(date)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    return daily_close_runner.status(date)


@app.get("/health")
def health():
    return {"status": "ok"}
