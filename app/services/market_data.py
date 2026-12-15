from __future__ import annotations

import bisect
import itertools
import re
import threading
from time import monotonic
from datetime import datetime, time, timedelta
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from zoneinfo import ZoneInfo

from pypinyin import Style, lazy_pinyin

from . import vcp_backtest, vcp_screener
from .cn_market_holidays import KNOWN_HOLIDAYS, MAX_KNOWN_DATE, parse_holiday_text
from .emotion_store import EmotionStore
from .hithink_rest_provider import HithinkRestProvider
from .market_cache_store import MarketCacheStore
from .market_data_provider import MarketDataProvider
from .screener_strategies import SCREENER_STRATEGIES, scan_vcp


SHANGHAI = ZoneInfo("Asia/Shanghai")
# 长/重 are common company-name LEADING characters (长江/长城/长安's "长久,
# 伟大" cháng; 重庆-abbreviated names like 重药/重百's chóng) where that
# reading is essentially always right for a real A-share listing — checked
# by hand against every current symbol containing either character.
# pypinyin's context-free default, when it doesn't recognize a strong
# enough phrase match, falls back to the OTHER reading (zhǎng "grow", zhòng
# "heavy") instead — which never actually applies to a company name's own
# leading character in this app's real catalog. Only the leading position
# is overridden here; a trailing/mid-name occurrence is far more ambiguous
# (重工/重机 as a SUFFIX genuinely does mean "heavy") and is left to
# pypinyin's own judgment.
_PINYIN_LEADING_OVERRIDES = {"长": "C", "重": "C"}


def _pinyin_initials(name: str) -> str:
    """拼音首字母 for a stock name, e.g. "贵州茅台" -> "GZMT" — used to let
    quote-page search match on initials the way most A-share terminals do.
    Computed once per symbol at sync time (see _load_symbol_map) and stored
    in market-cache.duckdb, not recomputed per search keystroke."""
    initials = list(lazy_pinyin(name, style=Style.FIRST_LETTER))
    if name and initials and name[0] in _PINYIN_LEADING_OVERRIDES:
        initials[0] = _PINYIN_LEADING_OVERRIDES[name[0]]
    return "".join(initials).upper()
TREND_BREADTH_VERSION = "trend_breadth_v2"
THEME_STRENGTH_VERSION = "theme_strength_v4"
BREADTH_ST_CATALOG_MARKER = "ST 名称由完整标的目录补全"
BOARD_KEYS = (
    ("seven_over", "7板+", 7),
    ("six_board", "6板", 6),
    ("five_board", "5板", 5),
    ("four_board", "4板", 4),
    ("three_board", "3板", 3),
    ("two_board", "2板", 2),
)

# daily_limit_up_ladder_members keeps every date it's ever seen (per-date
# writes never prune older rows — see its table comment), so this caps what
# get_ladder_window() surfaces to match the old JSON cache's effective
# window size, keeping the trend chart/date dropdown's behavior unchanged.
LADDER_WINDOW_DAYS = 30

OTHER_THEME_LABEL = "其他"

# (field, display label, scale divisor, unit) for the 财务 popup's trend
# chart/table — restricted to fields the three statement endpoints
# (income/balance-sheet/cash-flow) return directly, one multi-year fetch
# each (see get_financial_overview's merge-by-report-period logic), rather
# than a raw line item requiring its own per-period call; anything the
# vendor only exposes per-single-period (ROE, margins, growth ratios,
# solvency ratios — see _FINANCIAL_INDICATOR_LABELS below) is shown as a
# latest-only snapshot instead, not trended, to avoid an 8-call loop just
# to open the popup.
# Grouped into two tab rows in the 财务 popup, not one flat row -- 利润表
# (is the business profitable) and 资产负债表/现金流量表 (is it financially
# healthy) answer genuinely different questions, so treating all ten as
# equally-ranked siblings in one row blurred that distinction (user
# feedback). (field, display label, scale divisor, unit, group label).
_FINANCIAL_TREND_FIELDS = (
    ("operating_income", "营业总收入", 1e8, "亿", "利润表"),
    ("parent_holder_net_profit", "归母净利润", 1e8, "亿", "利润表"),
    ("net_profit", "净利润", 1e8, "亿", "利润表"),
    ("basic_eps", "每股收益", 1, "元", "利润表"),
    ("assets_total", "总资产", 1e8, "亿", "资产负债表 · 现金流量表"),
    ("total_debt", "负债合计", 1e8, "亿", "资产负债表 · 现金流量表"),
    ("holder_equity_total", "股东权益合计", 1e8, "亿", "资产负债表 · 现金流量表"),
    ("act_cash_flow_net", "经营活动现金流净额", 1e8, "亿", "资产负债表 · 现金流量表"),
    ("invest_cash_flow_net", "投资活动现金流净额", 1e8, "亿", "资产负债表 · 现金流量表"),
    ("financing_cash_flow_net", "筹资活动现金流净额", 1e8, "亿", "资产负债表 · 现金流量表"),
)

# Fixed set of major benchmark indices for the 指数行情 page (thscode, display
# name) -- a curated list, not the full index.catalog (thousands of concept/
# industry indices, already used elsewhere for theme classification via
# list_concept_indices/list_industry_indices — a different purpose from
# "which broad-market benchmarks does a trader actually watch").
TRACKED_INDICES = (
    ("000001.SH", "上证指数"),
    ("399001.SZ", "深证成指"),
    ("000300.SH", "沪深300"),
    ("000905.SH", "中证500"),
    ("399006.SZ", "创业板指"),
    ("000688.SH", "科创50"),
)

_FINANCIAL_ABILITY_TITLES = {
    "growth": "成长能力",
    "profitability": "盈利能力",
    "solvency": "偿债能力",
    "operation": "营运能力",
    "cash-flow": "现金流质量",
}

# index_id -> (label, unit), for financials.indicators' per-period ratios.
_FINANCIAL_INDICATOR_LABELS = {
    "calculate_operating_income_yoy_growth_ratio": ("营业收入同比增长率", "%"),
    "calculate_operating_profit_yoy_growth_ratio": ("营业利润同比增长率", "%"),
    "calculate_parent_holder_net_profit_yoy_growth_ratio": ("归母净利润同比增长率", "%"),
    "total_assets_growth_ratio": ("总资产增长率", "%"),
    "fixed_asset_invest_expansion_ratio": ("固定资产投资扩张率", "%"),
    "total_assets_net_ratio": ("总资产净利率(ROA)", "%"),
    "index_deduct_weighted_avg_roe": ("加权ROE(扣非)", "%"),
    "sale_gross_margin": ("销售毛利率", "%"),
    "sale_net_interest_ratio": ("销售净利率", "%"),
    "index_weighted_avg_roe": ("加权ROE", "%"),
    "current_ratio": ("流动比率", "倍"),
    "cash_ratio": ("现金比率", "%"),
    "quick_ratio": ("速动比率", "倍"),
    "earned_interest_multiple": ("已获利息倍数", "倍"),
    "assets_debt_ratio": ("资产负债率", "%"),
    "total_assets_turnover_ratio": ("总资产周转率", "次"),
    "inventory_turnover_ratio": ("存货周转率", "次"),
    "long_term_debt_equity_ratio": ("长期负债权益比", "%"),
    "current_assets_turnover_ratio": ("流动资产周转率", "次"),
    "receive_account_turnover_ratio": ("应收账款周转率", "次"),
    "net_profit_cash_content": ("净利润现金含量", "%"),
    "cash_operating_index": ("现金营运指数", "倍"),
    "operating_cash_flow_net_divide_income": ("经营现金流/净利润", "%"),
    "cash_meet_invest_ratio": ("现金满足投资比率", "倍"),
}

_REPORT_QUARTER_LABELS = {1: "一季报", 2: "中报", 3: "三季报"}


def _report_period_label(fiscal_year: int, quarter: int) -> str:
    if quarter >= 4:
        return f"{fiscal_year}年报"
    return f"{fiscal_year}年{_REPORT_QUARTER_LABELS.get(quarter, f'第{quarter}季')}"

# Curated rollup so closely-related official 同花顺概念 (e.g. 机器人概念 / 人形机器人)
# surface as one 主线大类 instead of splintering into every distinct concept name.
# Not an exhaustive taxonomy — anything that matches nothing falls into 其他
# (see _major_theme_for_stock) rather than being force-fit or silently dropped.
# Order matters as a tie-break when a stock's candidates hit more than one row.
MAJOR_THEME_CATEGORIES = (
    ("人工智能/机器人", ("机器人", "人工智能", "AI应用", "智能驾驶", "具身智能", "大模型")),
    ("半导体/算力", (
        "半导体", "芯片", "存储器", "算力", "服务器", "液冷", "光模块", "CPO",
        "先进封装", "光通信", "PCB", "覆铜板", "HBM",
    )),
    ("创新药/医药", ("创新药", "医药", "生物医药", "CXO", "CRO", "CDMO", "疫苗", "医疗器械", "减肥药")),
    ("新能源/储能", ("新能源", "锂电池", "光伏", "储能", "充电桩", "固态电池", "钠电池", "氢能源")),
    ("军工/航天", ("军工", "航天", "卫星", "国防军工", "无人机", "低空经济")),
    ("有色/贵金属", ("黄金", "白银", "稀土", "有色金属", "小金属", "锂矿", "铜业", "钴", "镍")),
    ("大消费", ("消费", "食品饮料", "白酒", "旅游", "餐饮", "家电", "宠物经济", "美容护理")),
    ("并购重组", ("并购重组", "资产重组", "资产注入", "借壳上市", "股权转让")),
    ("地产/建筑", ("房地产", "建筑", "基建", "水泥", "建材")),
    ("金融", ("券商", "银行", "保险", "多元金融", "金融科技")),
)

# Every curated category name, for classifying a resolved theme_label as
# "theme" vs "industry" (see _theme_kind) purely from the string itself —
# no separate column/schema needed since a curated category's name can never
# collide with an official 同花顺一级行业 name.
_MAJOR_THEME_CATEGORY_NAMES = frozenset(name for name, _ in MAJOR_THEME_CATEGORIES)

# Ownership/eligibility/earnings-catalyst attributes describing a company trait
# rather than a sector narrative — excluded from theme classification entirely
# instead of competing with real sector themes (or blocking a real match, since
# a stock can carry one of these alongside an unrelated genuine theme).
GENERIC_THEME_TAGS = {
    "融资融券", "沪股通", "深股通", "证金持股", "专精特新",
    "新股与次新股", "注册制次新股", "科创次新股", "高股息精选",
    "国企改革", "央企国企改革", "股权激励",
}
GENERIC_THEME_SUBSTRINGS = ("预增", "预盈", "扭亏", "年报增长", "中报增长")

PULSE_BOARD_BUCKETS = (
    ("six_plus", "6板+", 6),
    ("five", "5板", 5),
    ("four", "4板", 4),
    ("three", "3板", 3),
    ("two", "2板", 2),
    ("first", "首板", 1),
)

# 同花顺 涨停统计's tier promotion rates, labelled by the move each one
# measures: tier "two" is today's 2-board count over yesterday's 首板
# count, i.e. 一进二. "five_plus" merges every tier from 5 boards up.
PULSE_PROMOTION_TIERS = (
    ("two", "一进二"),
    ("three", "二进三"),
    ("four", "三进四"),
    ("five_plus", "四进五+"),
)

# 热股榜: daily-close re-checks this many calendar days back for finished
# days not yet stored; on-list streaks look back this many trading days.
HOT_STOCK_SYNC_DAYS = 10
HOT_STOCK_STREAK_WINDOW = 60

# 异动 tags whose stock fell; everything else counts as a rise. The vendor's
# documented tag codes are listed too in case it answers with codes rather
# than names; any unseen Chinese name with 跌/下 in it also reads as a fall.
ANOMALY_DOWN_TAGS = frozenset({"跌停", "大幅下跌", "快速下跌", "LIMIT_DOWN", "SHARP_FALL", "RAPID_DECLINE"})
ANOMALY_LIMIT_UP_TAGS = frozenset({"涨停", "LIMIT_UP"})


class MarketDataError(RuntimeError):
    pass


class MarketDataService:
    def __init__(
        self, data_dir: Path, *,
        market_cache_path: Path | None = None,
        market_cache_writable: bool = True,
    ):
        """market_cache_path/market_cache_writable exist for a multi-instance
        deployment (one process per household member) sharing a single copy
        of the public market-data cache: point every instance's
        market_cache_path at the same shared file, and set
        market_cache_writable=True on exactly one designated instance — see
        MarketCacheStore's own docstring for what read-only means there.
        data_dir (personal data: portfolio, dossiers, plans) always stays
        per-instance regardless, so it's unaffected by these two."""
        self.data_dir = data_dir
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.emotion_store = EmotionStore(self.data_dir / "market-emotion.duckdb")
        self.market_cache = MarketCacheStore(
            market_cache_path or (self.data_dir / "market-cache.duckdb"),
            read_only=not market_cache_writable,
        )
        self._rest_provider: MarketDataProvider | None = None
        self._breadth_cache: dict[str, dict] = {}
        # Shared raw live full-market snapshot — used by both 情绪广度
        # (_current_snapshot_breadth) and 趋势广度's intraday estimate
        # (_compute_live_trend_stats), so visiting either page primes the
        # other instead of each independently hitting the live API. No time
        # limit: there's no "did the source change" signal to check the way
        # DB-backed data has sync_state, since the live market is always
        # moving during trading hours — so the only thing that invalidates
        # this is someone explicitly asking for fresh data (refresh=True,
        # currently only reachable via 市场情绪's 刷新 button).
        self._live_snapshot_raw_cache: dict[str, dict] = {}
        # The historical-window half of the intraday trend estimate (as of
        # the last completed session) — expensive but static until
        # market_cache's daily_bars gets re-synced, so this is keyed on that
        # sync signal instead, same as _trend_breadth_cache below.
        self._live_trend_base_cache: dict[str, dict] = {}
        # get_trend_breadth's fallback when nothing's persisted for
        # trade_date yet — a read-only instance that can never persist its
        # own copy, OR (just as often) the writable instance asked about
        # TODAY before daily_bars has synced through today. Both used to
        # re-run the same expensive window-function SQL on every single
        # call just to rediscover the identical outcome (a live estimate, or
        # "not covered yet") and throw the work away — keyed on daily_bars'
        # own sync signal (not wall-clock time) so it doesn't need a TTL:
        # it's exactly as stale as the data actually is, and clears itself
        # the moment daily_bars catches up.
        self._trend_breadth_cache: dict[str, dict] = {}
        self._snapshot_lock = threading.RLock()
        self._calendar_retry_after: datetime | None = None
        # known_market_holidays only ever changes through an explicit
        # Settings sync/import (see sync_known_holidays/import_known_holidays
        # below, which clear this) — everything else just reads it, often
        # several times in a single request (e.g. walking forward day-by-day
        # to find the next trading session). No reason to hit the database
        # for the same unchanging table repeatedly within a process's
        # lifetime; cache indefinitely until a write invalidates it.
        self._known_holidays_cache: dict | None = None
        # PE/PB/PS/PCF for whichever ticker the quote page currently has
        # open — a live per-request REST call, but valuation ratios only
        # really move once a day (price moves faster, but the trailing
        # earnings/book-value side doesn't), so a short TTL avoids hitting
        # the API on every single page view of the same stock in quick
        # succession without risking showing genuinely stale numbers.
        self._valuation_cache: dict[str, dict] = {}
        self._VALUATION_CACHE_TTL = timedelta(minutes=10)
        # Financial statements only change once a quarter, so a much longer
        # TTL than valuation's is fine — this just saves a repeat round trip
        # if the popup gets opened/closed a few times in one sitting.
        self._financials_cache: dict[str, dict] = {}
        self._FINANCIALS_CACHE_TTL = timedelta(hours=1)
        # 筹码分布要用的净资产（最新一期资产负债表），一季度才变一次；
        # 只放内存，打开某只股票的筹码时才查，避免为全市场批量拉报表。
        self._equity_cache: dict[str, dict] = {}
        self._EQUITY_CACHE_TTL = timedelta(days=7)
        # 指数行情 page -- snapshot wants to track live price movement during
        # the session (short TTL, same as valuation), history is daily bars
        # that don't need to be that fresh (long TTL, same as financials).
        self._index_snapshot_cache: dict | None = None
        self._INDEX_SNAPSHOT_CACHE_TTL = timedelta(minutes=5)
        self._index_history_cache: dict[str, dict] = {}
        self._INDEX_HISTORY_CACHE_TTL = timedelta(hours=1)
        # 题材热度 ranking (all concept/industry board indices, not just the
        # 6 tracked benchmarks) -- same short TTL as the benchmark snapshot.
        self._theme_index_rankings_cache: dict | None = None
        self._THEME_INDEX_RANKINGS_CACHE_TTL = timedelta(minutes=5)
        # Today's 热股榜 is never stored (it keeps moving until midnight), so
        # it's a live call; a short TTL keeps page views off the API.
        self._live_hot_stocks_cache: dict[str, dict] = {}
        self._LIVE_HOT_STOCKS_CACHE_TTL = timedelta(minutes=10)
        # 专业看盘 sidebar's 热股榜: the watchlist re-renders on every ticker
        # switch, so its hot list is kept for the same 10 minutes.
        self._sidebar_hot_stocks_cache: dict | None = None
        # Today's 异动 list: one whole-market call shared by the quote page
        # (chart markers, sidebar) and 今日总览 holdings, kept briefly.
        self._live_anomaly_cache: dict | None = None
        self._LIVE_ANOMALY_CACHE_TTL = timedelta(minutes=5)
        # get_recent_vcp_candidates/get_recent_limit_up_pool each merge a
        # multi-day window of per-day market_cache reads (10 and 5 separate
        # lookups respectively) — expensive and, unlike a live snapshot,
        # doesn't change until the underlying per-day data itself is
        # rewritten. Cached by the window's newest date (same date in ->
        # same merged result out); the writers that actually rewrite that
        # day's data (compute_vcp_candidates, _refresh_pool) clear these on
        # a successful write instead of relying on the date key to roll
        # over, since both can rewrite the SAME trade_date mid-session
        # (e.g. an empty pre-close read gets cached, then daily-close
        # writes the real rows under that same date).
        self._recent_vcp_cache: dict[str, list[dict]] = {}
        # Same reasoning as _recent_vcp_cache above, generalized across every
        # registered local screener strategy -- keyed by (strategy_key, ...)
        # so a write to one strategy only ever invalidates that strategy's
        # own cached entries (see compute_screener_candidates).
        self._recent_screener_cache: dict[tuple, list[dict]] = {}
        self._recent_limit_up_pool_cache: dict[str, list[dict]] = {}
        # _pulse_history looks up up to 30 individual days' limit-up pools
        # (has_limit_up_pool + get_limit_up_pool per day) on every single
        # get_dashboard() call — the dominant cost on 今日总览/市场情绪/题材主线,
        # confirmed via live py-spy profiling. None means "no pool for this
        # date" (a real, cacheable answer, not "not yet looked up" — that
        # distinction is why lookups use `in` against this dict rather than
        # truthiness). Same invalidation site as _recent_limit_up_pool_cache.
        self._limit_up_pool_by_date_cache: dict[str, list[dict] | None] = {}
        self._recent_dragon_tiger_cache: dict[tuple, list[dict]] = {}

    def _provider(self) -> MarketDataProvider:
        """Lazily construct the REST provider so importing/testing this service
        never requires an API key; only paths that actually need live data do."""
        if self._rest_provider is None:
            self._rest_provider = HithinkRestProvider()
        return self._rest_provider

    def get_industry_label(self, thscode: str) -> dict | None:
        """This stock's official 一级/二级 同花顺行业分类 ({"level1": ..,
        "level2": ..}), or None if the industry board sync hasn't covered it
        yet (e.g. a very recently listed stock, or the local cache predates
        the first industry sync)."""
        return self.market_cache.get_industries_for_stocks([thscode]).get(thscode)

    def get_stock_concepts(self, thscode: str) -> list[str]:
        """This stock's official 同花顺概念 tags, minus generic identity/
        eligibility tags (融资融券、沪股通、国企改革 etc. — see
        _is_generic_theme_tag) that describe a company trait rather than a
        real thematic narrative. Unlike get_industry_label, a stock can carry
        several of these at once."""
        concepts = self.market_cache.get_concepts_for_stocks([thscode]).get(thscode, [])
        return [name for name in concepts if not self._is_generic_theme_tag(name)]

    def get_stock_research_market(
        self, tickers: list[str], *,
        history_ticker: str | None = None, include_history: bool = True, refresh: bool = False,
    ) -> dict:
        """Read compact end-of-day facts for tracked stocks from the local
        market cache, with today's still-forming price layered on top from
        the live snapshot while the market is open — same live→final
        transition _live_today_bar already gives the chart, applied here too
        so a portfolio's unrealized P&L doesn't quietly read off yesterday's
        settled close all session long (only the daily-close batch job
        writes today's real row into v_daily).

        refresh=True fetches every ticker in this batch fresh (not the
        passive shared snapshot cache), the same as the existing single-
        ticker history_ticker path already does, just for however many
        tickers are actually in this call -- for an explicit "the user
        asked for this list's prices right now" request (see the quote
        sidebar's own price-only refresh), not a background poll: this
        stays opt-in and every other caller's behavior is unchanged.

        include_history=False skips building history_ticker's chart history
        (still resolves it for the live-facts overlay above) — callers that
        only ever read ["facts"] (e.g. the watchlist sidebar's batch price
        lookup) would otherwise pay for a forward-adjustment SQL pass whose
        result they immediately discard."""
        clean = sorted({value for value in (re.sub(r"\D", "", str(item)) for item in tickers) if len(value) == 6})
        if not clean:
            return {"available": False, "facts": {}, "history": [], "error": None}
        literals = ",".join(f"'{item}'" for item in clean)
        sql = f"""
WITH recent AS (
  SELECT s.ticker, s.thscode, s.name, q.date, q.open, q.high, q.low, q.close, q.volume, q.amount
  FROM v_daily q JOIN v_symbol s ON s.thscode=q.thscode
  WHERE s.ticker IN ({literals})
  QUALIFY ROW_NUMBER() OVER (PARTITION BY s.ticker ORDER BY q.date DESC) <= 50
),
windowed AS (
  SELECT ticker, thscode, name, date, open, high, low, close,
         LAG(close) OVER (PARTITION BY ticker ORDER BY date) computed_prev_close,
         volume, amount,
         AVG(close) OVER (PARTITION BY ticker ORDER BY date ROWS BETWEEN 4 PRECEDING AND CURRENT ROW) ma5,
         AVG(close) OVER (PARTITION BY ticker ORDER BY date ROWS BETWEEN 9 PRECEDING AND CURRENT ROW) ma10,
         AVG(close) OVER (PARTITION BY ticker ORDER BY date ROWS BETWEEN 19 PRECEDING AND CURRENT ROW) ma20,
         AVG(close) OVER (PARTITION BY ticker ORDER BY date ROWS BETWEEN 49 PRECEDING AND CURRENT ROW) ma50,
         AVG(amount) OVER (PARTITION BY ticker ORDER BY date ROWS BETWEEN 4 PRECEDING AND CURRENT ROW) amount_ma5,
         ROW_NUMBER() OVER (PARTITION BY ticker ORDER BY date DESC) rn
  FROM recent
)
SELECT ticker, thscode, name, CAST(date AS VARCHAR) trade_date, open, high, low, close,
       computed_prev_close AS prev_close,
       volume, amount, ma5, ma10, ma20, ma50, amount_ma5
FROM windowed WHERE rn=1 ORDER BY ticker
""".strip()
        try:
            rows = self.market_cache.run_readonly_sql(sql)
        except Exception as exc:
            return {"available": False, "facts": {}, "history": [], "error": str(exc)}

        # Resolved once, up front, so both the live overlay below and the
        # chart-history block further down share the same thscode instead
        # of each re-deriving it.
        history_ticker_clean = re.sub(r"\D", "", str(history_ticker or ""))
        history_thscode = None
        if len(history_ticker_clean) == 6:
            history_thscode = next(
                (row["thscode"] for row in rows if row.get("ticker") == history_ticker_clean),
                self._infer_thscode(history_ticker_clean),
            )

        session, _ = self._market_session([])
        live_by_thscode: dict[str, dict] = {}
        # Whether to overlay the live snapshot is decided by whether v_daily
        # actually has today's settled row yet (checked per-ticker below),
        # not by the clock. session["is_live"] flips to False the moment
        # 15:10 passes regardless of whether the daily-close batch job that
        # writes today's real row into v_daily actually succeeded by then —
        # gating purely on the clock meant a stuck/failed daily-close run
        # would silently make the whole app fall back to showing yesterday's
        # settled close as if it were current, with no live overlay and no
        # sign anything was wrong. Only actually skip trying this on a
        # non-trading day or before today's first live snapshot could even
        # exist (pre-market, before 9:15) — every other phase, including
        # post-market, still tries the live snapshot whenever today's
        # settled row isn't there yet.
        if session["is_trading_day"] and session["phase"] != "pre_market":
            # A single-stock view — history_ticker set, and no OTHER ticker
            # in this call also needs live data — fetches just that one
            # symbol instead of the whole market's snapshot, and always
            # fresh (never the shared cache): that's the whole point of an
            # individual quote page calling this with history_ticker in the
            # first place, every open/switch/手动刷新 should show this one
            # stock's actual current price, not whatever 市场情绪/题材主线
            # last happened to refresh. Any OTHER tickers in the list (the
            # multi-ticker facts-only callers, e.g. the research pool list
            # or plan-execution cards) still go through the shared
            # full-market snapshot cache, unchanged.
            # The price on screen is only as fresh as the last time someone
            # (anyone, anywhere in the app) actually refreshed the snapshot —
            # this app doesn't poll — so the quote header needs to show when
            # that snapshot was captured, not just claim it's a closing price.
            def _to_quote_time(ts: int | None) -> str | None:
                return datetime.fromtimestamp(ts / 1000, SHANGHAI).strftime("%H:%M") if ts else None

            other_tickers = [row for row in rows if row.get("ticker") != history_ticker_clean]
            # Once daily-close has actually written today's settled row for
            # THIS ticker into v_daily, a fresh live snapshot has nothing
            # left to add — the merge loop below would immediately discard
            # it via the trade_date==today check anyway — so skip the
            # (slow, rate-limited, external) single-ticker fetch entirely
            # rather than pay for a network round-trip whose result gets
            # thrown away. The batch branch below already reads from its
            # own in-memory cache (_get_live_snapshot), so it doesn't need
            # this same guard — it isn't making a fresh network call anyway.
            history_row = next((row for row in rows if row.get("thscode") == history_thscode), None)
            history_already_settled = bool(history_row and history_row.get("trade_date") == session["today"])
            if history_thscode and not other_tickers and history_already_settled:
                pass
            elif history_thscode and not other_tickers:
                # Supplementary, like get_valuation_snapshot/get_auction_snapshot
                # elsewhere in this file: a slow or degraded upstream here must
                # never block or fail the whole quote page — on failure, just
                # skip the live overlay (live_by_thscode stays {}, quote_time
                # stays unset) and fall back to the settled close below.
                try:
                    snapshot_rows, source_timestamp = self._fetch_snapshot_for([history_thscode])
                except Exception:
                    snapshot_rows, source_timestamp = [], None
                live_by_thscode = {row.get("thscode"): row for row in snapshot_rows if row.get("thscode")}
                quote_time = _to_quote_time(source_timestamp)
                if snapshot_rows:
                    self._merge_live_snapshot_row(session["today"], snapshot_rows[0])
            elif refresh:
                # Explicit "refresh this whole list's prices right now" call
                # (see the quote sidebar's own price-only endpoint) — one
                # targeted request for exactly these tickers' own codes, not
                # the whole market's snapshot, the same way the single-ticker
                # branch above already avoids over-fetching. Merged forward
                # the same way too, so this freshness isn't a dead end for
                # any OTHER reader of the shared cache either (see
                # _merge_live_snapshot_row's own docstring).
                all_thscodes = [row.get("thscode") for row in rows if row.get("thscode")]
                try:
                    snapshot_rows, source_timestamp = self._fetch_snapshot_for(all_thscodes)
                except Exception:
                    snapshot_rows, source_timestamp = [], None
                live_by_thscode = {row.get("thscode"): row for row in snapshot_rows if row.get("thscode")}
                quote_time = _to_quote_time(source_timestamp)
                for snap_row in snapshot_rows:
                    self._merge_live_snapshot_row(session["today"], snap_row)
            else:
                # Deliberately NOT a second, independent fetch for
                # history_thscode here (a batch call — e.g. the watchlist
                # sidebar, called with history_ticker=active_ticker) — just
                # reads the shared cache like every other ticker in the
                # batch. It still ends up showing the freshest price for the
                # active ticker specifically, because switchQuoteTicker
                # always awaits the individual quote page's own single-stock
                # fetch (the branch above, on a DIFFERENT request) before
                # firing this one — the merge from that request has already
                # landed in the shared cache by the time this one reads it.
                # An independent second live call here — fetching the same
                # stock via two separate round-trips a few hundred ms apart —
                # sounds more "real-time" but is actually worse: two
                # different in-flight requests can each catch the market at
                # a slightly different tick, so the header and the sidebar
                # would show two DIFFERENT prices for the same instant
                # instead of the one they just agreed on together.
                snapshot_rows, source_timestamp = self._get_live_snapshot(session["today"])
                live_by_thscode = {row.get("thscode"): row for row in snapshot_rows if row.get("thscode")}
                quote_time = _to_quote_time(source_timestamp)
            for row in rows:
                if row.get("trade_date") == session["today"]:
                    continue  # v_daily already has today's settled row somehow — leave it alone
                live = live_by_thscode.get(row.get("thscode"))
                if not live or live.get("last_price") is None:
                    continue
                row["prev_close"] = row.get("close")
                row["trade_date"] = session["today"]
                row["open"], row["high"], row["low"] = self._live_ohlc(live)
                row["close"] = live["last_price"]
                row["volume"] = live.get("volume")
                row["amount"] = live.get("amount")
                row["is_live"] = True
                row["quote_time"] = quote_time

        facts = {}
        symbol_map = self._cached_symbol_map()
        for row in rows:
            row.setdefault("is_live", False)
            row.setdefault("quote_time", None)
            row["name"] = row.get("name") or symbol_map.get(str(row.get("thscode")), {}).get("name")
            close, previous = row.get("close"), row.get("prev_close")
            amount, amount_ma5 = row.get("amount"), row.get("amount_ma5")
            row["change_pct"] = ((close / previous - 1) * 100) if close is not None and previous else None
            row["amount_ratio5"] = (amount / amount_ma5) if amount is not None and amount_ma5 else None
            row["ma_state"] = self._stock_ma_state(row)
            facts[str(row.get("ticker"))] = row

        history = []
        if include_history and history_thscode:
            try:
                now = datetime.now(SHANGHAI)
                raw_history = self._local_daily_history(
                    history_thscode,
                    start_date=(now - timedelta(days=400)).strftime("%Y-%m-%d"),
                    end_date=now.strftime("%Y-%m-%d"),
                    method="subtractive",
                )
                # Same fix as the facts overlay above: don't gate on the
                # clock (session["is_live"]) — gate on whether today's real
                # bar has actually landed yet, so a stuck/failed daily-close
                # run doesn't just silently make today's candle vanish.
                if (
                    session["is_trading_day"] and session["phase"] != "pre_market"
                    and (not raw_history or raw_history[-1]["trade_date"] != session["today"])
                ):
                    live = live_by_thscode.get(history_thscode)
                    live_bar = self._live_today_bar(live, session["today"], raw_history[-1] if raw_history else None)
                    if live_bar:
                        raw_history.append(live_bar)
                history = list(reversed(raw_history))[:250]
            except Exception:
                history = []
        return {"available": bool(facts), "facts": facts, "history": history, "error": None}

    def _local_daily_history(
        self, thscode: str, start_date: str, end_date: str, *, method: str = "proportional",
    ) -> list[dict]:
        """Forward-adjusted daily bars from the local market cache, with
        prev_close/change_pct filled in, ascending by trade_date. Shared by
        the initial chart load and the scroll-back "load older bars"
        endpoint so both compute changes the same way. Local coverage is
        complete back to 2016, so this never needs a live API call — the
        only piece local data can't have is today's still-forming bar
        before daily-close runs, which callers append separately via
        _live_today_bar when relevant.

        Deliberately not just "SELECT ... FROM v_daily_qfq WHERE thscode=..."
        — DuckDB doesn't push a single-ticker filter down through that view's
        LATERAL joins, so it recomputes forward-adjustment across the whole
        market (~10M rows) before filtering, taking seconds. Pre-filtering
        daily_bars/adjustment_factors to this one ticker before the LATERAL
        join (same adjustment math as v_daily_qfq, just scoped) keeps this
        down to single-digit milliseconds.

        stock_events excludes ex_dates still in the future: dividend plans
        get synced into adjustment_factors as soon as they're announced,
        days or weeks before the actual ex-date, and the exchange doesn't
        mechanically apply the ex-dividend price cut until that date
        arrives. Adjusting bars for a not-yet-effective event discounted
        today's still-unadjusted live price against an already-discounted
        recent history, which is exactly the fake multi-percent gap this
        comment is here to prevent.

        method="subtractive" is 同花顺's default 前复权 (加减法): every bar
        before an ex-date becomes (price - dividend + allotment_ratio *
        allotment_price) / (1 + per_share_bonus + allotment_ratio), applied
        once per later event. K-line charts use it so prices, indicator
        values (RSI/MACD/KDJ...) and 涨幅 line up exactly with what 同花顺
        shows; checked against 江苏国信 002608 around its 2026-07-14 dividend,
        where proportional adjustment was off by ~0.1 on RSI24. Return-based
        statistics (VCP backtest etc.) keep the default proportional method,
        which preserves each day's percentage change."""
        today = datetime.now(SHANGHAI).strftime("%Y-%m-%d")
        if method == "subtractive":
            return self._with_prev_close(self._subtractive_daily_history(thscode, start_date, end_date, today))
        sql = f"""
            WITH stock_bars AS (
                SELECT trade_date, open, high, low, close, volume, amount
                FROM daily_bars WHERE thscode = '{thscode}'
            ),
            stock_events AS (
                SELECT ex_date, dividend_per_share, per_share_bonus, allotment_ratio, allotment_price
                FROM adjustment_factors WHERE thscode = '{thscode}' AND ex_date <= '{today}'
            ),
            event_factor AS (
                SELECT e.ex_date,
                       (pc.close - e.dividend_per_share + e.allotment_ratio * COALESCE(e.allotment_price, 0))
                         / NULLIF(pc.close * (1 + e.per_share_bonus + e.allotment_ratio), 0) AS factor
                FROM stock_events e
                JOIN LATERAL (
                    SELECT close FROM stock_bars b WHERE b.trade_date < e.ex_date
                    ORDER BY b.trade_date DESC LIMIT 1
                ) pc ON true
                WHERE pc.close IS NOT NULL AND pc.close > 0
            ),
            event_cum_factor AS (
                SELECT ex_date,
                       EXP(SUM(LN(factor)) OVER (
                           ORDER BY ex_date DESC
                           ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
                       )) AS cum_factor
                FROM event_factor
                WHERE factor > 0
            )
            SELECT CAST(b.trade_date AS VARCHAR) trade_date,
                   b.open * COALESCE(nf.cum_factor, 1) AS open,
                   b.high * COALESCE(nf.cum_factor, 1) AS high,
                   b.low * COALESCE(nf.cum_factor, 1) AS low,
                   b.close * COALESCE(nf.cum_factor, 1) AS close,
                   b.volume, b.amount
            FROM stock_bars b
            LEFT JOIN LATERAL (
                SELECT cum_factor FROM event_cum_factor cf
                WHERE cf.ex_date > b.trade_date
                ORDER BY cf.ex_date ASC LIMIT 1
            ) nf ON true
            WHERE b.trade_date >= '{start_date}' AND b.trade_date <= '{end_date}'
            ORDER BY b.trade_date
        """
        return self._with_prev_close(self.market_cache.run_readonly_sql(sql))

    @staticmethod
    def _with_prev_close(rows: list[dict]) -> list[dict]:
        previous_close = None
        for row in rows:
            row["prev_close"] = previous_close
            row["change_pct"] = (
                (row["close"] / previous_close - 1) * 100
                if row.get("close") is not None and previous_close
                else None
            )
            previous_close = row.get("close")
        return rows

    def _subtractive_daily_history(self, thscode: str, start_date: str, end_date: str, today: str) -> list[dict]:
        """加减法前复权（同花顺默认）。每次除权是一个线性变换 P -> s*P + o，
        某根 K 线要套用它之后发生的所有除权（从早到晚），所以先从最后一次
        往前累乘出"之后全部除权合起来"的 (A, B)，每根 K 线二分找到自己那一段。"""
        bars = self.market_cache.run_readonly_sql(f"""
            SELECT CAST(trade_date AS VARCHAR) trade_date, open, high, low, close, volume, amount
            FROM daily_bars
            WHERE thscode = '{thscode}' AND trade_date >= '{start_date}' AND trade_date <= '{end_date}'
            ORDER BY trade_date
        """)
        events = self.market_cache.run_readonly_sql(f"""
            SELECT CAST(ex_date AS VARCHAR) ex_date, dividend_per_share, per_share_bonus,
                   allotment_ratio, allotment_price
            FROM adjustment_factors
            WHERE thscode = '{thscode}' AND ex_date <= '{today}' AND ex_date > '{start_date}'
            ORDER BY ex_date
        """)
        transforms: list[tuple[float, float]] = []
        for event in events:
            dividend = float(event.get("dividend_per_share") or 0)
            bonus = float(event.get("per_share_bonus") or 0)
            ratio = float(event.get("allotment_ratio") or 0)
            price = float(event.get("allotment_price") or 0)
            denominator = 1 + bonus + ratio
            if denominator <= 0:
                transforms.append((1.0, 0.0))
                continue
            transforms.append((1 / denominator, (ratio * price - dividend) / denominator))
        # suffix[k] = 第 k 次及之后所有除权合起来的变换；suffix[len] = 不变
        suffix: list[tuple[float, float]] = [(1.0, 0.0)] * (len(transforms) + 1)
        for k in range(len(transforms) - 1, -1, -1):
            scale, offset = transforms[k]
            later_scale, later_offset = suffix[k + 1]
            suffix[k] = (later_scale * scale, later_scale * offset + later_offset)
        ex_dates = [event["ex_date"] for event in events]
        for bar in bars:
            index = bisect.bisect_right(ex_dates, bar["trade_date"])
            scale, offset = suffix[index]
            if (scale, offset) == (1.0, 0.0):
                continue
            for field in ("open", "high", "low", "close"):
                if bar.get(field) is not None:
                    bar[field] = bar[field] * scale + offset
        return bars

    @staticmethod
    def _live_ohlc(live: dict) -> tuple[float | None, float | None, float | None]:
        """A live snapshot row's open/high/low, falling back to today's last
        price for whichever of the three come back null. During the call
        auction (before matching finishes around 9:25) the provider
        legitimately reports open/high/low as null — there's no real
        intraday range yet — and passing that null straight through made
        every consumer render a candle diving to price zero instead of the
        flat little doji at the auction price every real trading terminal
        shows at this point."""
        last_price = live.get("last_price")
        open_price = live.get("open_price")
        high_price = live.get("high_price")
        low_price = live.get("low_price")
        return (
            open_price if open_price is not None else last_price,
            high_price if high_price is not None else last_price,
            low_price if low_price is not None else last_price,
        )

    def _live_today_bar(self, live: dict | None, trade_date: str, prev_bar: dict | None) -> dict | None:
        """Today's still-forming candle from a live snapshot row (see
        get_stock_research_market, which fetches it once and passes it in
        here — not fetched again on its own, since the caller already has
        this exact stock's row from its own facts overlay a few lines up) —
        an estimate that gets replaced by the real bar from local daily_bars
        once daily-close has run for trade_date, the same live→final
        transition the trend-breadth intraday estimate uses."""
        if not live or live.get("last_price") is None:
            return None
        prev_close = prev_bar["close"] if prev_bar else live.get("prev_price")
        close = live["last_price"]
        open_price, high_price, low_price = self._live_ohlc(live)
        return {
            "trade_date": trade_date,
            "open": open_price, "high": high_price, "low": low_price, "close": close,
            "volume": live.get("volume"), "amount": live.get("amount"),
            "prev_close": prev_close,
            "change_pct": ((close / prev_close - 1) * 100) if close is not None and prev_close else None,
        }

    def get_valuation_snapshot(self, thscode: str) -> dict | None:
        """PE(TTM/MRQ)/PB(MRQ)/PS(TTM)/PCF(TTM) for one stock, for the quote
        page header. Reads MarketSyncRunner.sync_valuations' own daily-
        synced table first (see stock_valuations' own comment in
        market_cache_store.py for why this is refreshed daily rather than
        only when a new financial report lands) — a local read, same cost
        as any other quote-page field. Only a thscode that table has never
        covered (a brand-new listing, or a sync that hasn't run/failed
        yet) falls through to the live per-ticker fetch below, which used
        to run unconditionally for every ticker on every quote page open,
        with no session-phase gating of its own and the provider's own
        documented ~20s rate-limit backoff as its worst case. Returns None
        (never raises) on any failure — this is supplementary context on
        the quote page, not something that should ever break it."""
        local = self.market_cache.get_valuation(thscode)
        if local is not None:
            return local
        cached = self._valuation_cache.get(thscode)
        if cached and datetime.now(SHANGHAI) - cached["fetched_at"] < self._VALUATION_CACHE_TTL:
            return cached["result"]
        try:
            items = self._provider().get_valuation_snapshot([thscode])
        except Exception:
            return cached["result"] if cached else None
        result = items[0] if items else None
        self._valuation_cache[thscode] = {"result": result, "fetched_at": datetime.now(SHANGHAI)}
        return result

    def get_float_share_estimate(self, thscode: str) -> dict:
        """筹码分布用的"流通股本"估算值（股）。

        同花顺接口拿不到股本和换手率，这里用 总股本 ≈ 市净率 × 净资产 ÷ 收盘价
        估算，并直接当作流通股本用：
        - 市净率：每日收盘同步的估值表（按当天收盘价算）；
        - 净资产：最新一期资产负债表的所有者权益合计（季度更新，内存缓存 7 天）；
        - 收盘价：本地日线最新一根的原始收盘价（和市净率同一天）。
        次新股、限售股多的股票，真实流通股本比总股本少，换手率会因此偏低。
        不抛异常：拿不到时返回 {"ok": False, "error": ...}。"""
        if not re.fullmatch(r"\d{6}\.(SH|SZ|BJ)", thscode or ""):
            return {"ok": False, "error": "股票代码格式不对"}
        valuation = self.get_valuation_snapshot(thscode) or {}
        pb = valuation.get("pb_mrq")
        latest = self.market_cache.run_readonly_sql(
            f"SELECT trade_date, close FROM daily_bars WHERE thscode = '{thscode}' ORDER BY trade_date DESC LIMIT 1"
        )
        close = latest[0]["close"] if latest else None
        # 先用收盘任务补查好的净资产表（选股也用它），没有或过期才临时查。
        stored = self.market_cache.get_stock_equity([thscode]).get(thscode)
        cached = self._equity_cache.get(thscode)
        if stored and stored["fetched_at"] and datetime.now(SHANGHAI) - stored["fetched_at"] < self.EQUITY_STALE_AFTER:
            equity, report_date = stored["holder_equity"], stored["period_end"]
        elif cached and datetime.now(SHANGHAI) - cached["fetched_at"] < self._EQUITY_CACHE_TTL:
            equity, report_date = cached["equity"], cached["report_date"]
        else:
            try:
                fetched = self._fetch_stock_equity(thscode)
            except Exception as exc:
                return {"ok": False, "error": f"取不到资产负债表：{exc}"}
            equity, report_date = fetched["holder_equity"], fetched["period_end"]
            self._equity_cache[thscode] = {"equity": equity, "report_date": report_date, "fetched_at": datetime.now(SHANGHAI)}
            if not self.market_cache.read_only:
                self.market_cache.upsert_stock_equity([fetched])
        if not (pb and pb > 0 and equity and equity > 0 and close and close > 0):
            return {"ok": False, "error": "市净率或净资产不可用（亏损到净资产为负、或数据还没同步），无法估算股本"}
        return {
            "ok": True,
            "shares": pb * equity / close,
            "pb": pb, "equity": equity, "close": close,
            "close_date": str(latest[0]["trade_date"]), "report_date": report_date,
        }

    # 净资产一个季度才变一次，查过的 100 天内不再查。
    EQUITY_STALE_AFTER = timedelta(days=100)

    def _fetch_stock_equity(self, thscode: str) -> dict:
        rows = self._provider().get_balance_sheets(thscode, period="quarterly", limit=1)
        row = rows[0] if rows else {}
        period_ms = row.get("period_end_ms") or row.get("report_date_ms")
        return {
            "thscode": thscode,
            "holder_equity": row.get("holder_equity_total"),
            "period_end": datetime.fromtimestamp(period_ms / 1000, SHANGHAI).strftime("%Y-%m-%d") if period_ms else None,
        }

    def sync_stock_equity(
        self, *, priority_thscodes: list[str] | tuple = (), limit: int = 1000, time_budget_seconds: float = 900,
    ) -> dict:
        """收盘任务里补查一批股票的净资产（筹码选股估算股本用，见 stock_equity 表）。

        先查 priority_thscodes（当天筹码选股要算的股票）里没有/过期的，再补全市场
        其余没有/过期的。每次最多 limit 只、最多 time_budget_seconds 秒；连续 5 次
        出错（比如接口限流）就停，下次收盘接着补。只在可写实例上运行。"""
        if self.market_cache.read_only:
            return {"fetched": 0, "failed": 0, "remaining": None}
        now = datetime.now(SHANGHAI)
        existing = self.market_cache.get_stock_equity()

        def needs(thscode: str) -> bool:
            row = existing.get(thscode)
            return not row or not row["fetched_at"] or now - row["fetched_at"] >= self.EQUITY_STALE_AFTER

        universe = [row["thscode"] for row in self.market_cache.run_readonly_sql("SELECT thscode FROM v_symbol ORDER BY thscode")]
        queue = list(dict.fromkeys([code for code in priority_thscodes if needs(code)] + [code for code in universe if needs(code)]))
        started = monotonic()
        batch: list[dict] = []
        saved = failed = consecutive_failures = 0
        for thscode in queue[:limit]:
            if monotonic() - started > time_budget_seconds or consecutive_failures >= 5:
                break
            try:
                batch.append(self._fetch_stock_equity(thscode))
                consecutive_failures = 0
            except Exception:
                failed += 1
                consecutive_failures += 1
            if len(batch) >= 50:  # 分批写，中途停下也不丢已经查到的
                saved += self.market_cache.upsert_stock_equity(batch)
                batch = []
        saved += self.market_cache.upsert_stock_equity(batch)
        return {"fetched": saved, "failed": failed, "remaining": max(0, len(queue) - saved)}

    def get_financial_overview(self, thscode: str) -> dict:
        """Revenue/profit/EPS/balance-sheet/cash-flow trend (up to 8 annual
        periods, plus the latest interim period if newer than the last
        annual one) with YoY growth computed here, plus the vendor's own
        growth/profitability/solvency/operation/cash-flow ratios for the
        single latest report period only
        — see _FINANCIAL_TREND_FIELDS' comment for why those aren't trended
        too. Returns {"ok": False, "error": ...} instead of raising, since
        this only ever backs a popup/panel that should degrade gracefully."""
        cached = self._financials_cache.get(thscode)
        if cached and datetime.now(SHANGHAI) - cached["fetched_at"] < self._FINANCIALS_CACHE_TTL:
            return cached["result"]
        try:
            # One extra annual period beyond what's actually displayed (9,
            # not 8) purely as a reference so the OLDEST displayed year
            # still gets a real YoY instead of a bare "—"; trimmed back off
            # after it's done that job. Similarly, quarterly limit=8 (not
            # just the single latest row) so the latest interim period's
            # own YoY can be computed against the SAME quarter a year
            # earlier — found among these same rows, not a second call.
            annual_rows = self._provider().get_income_statements(thscode, period="annual", limit=9)
            latest_rows = self._provider().get_income_statements(thscode, period="quarterly", limit=8)
        except Exception as exc:
            return {"ok": False, "error": f"获取财务报表失败：{exc}"}
        if not annual_rows:
            return {"ok": False, "error": "暂无该股票的财务报表数据"}

        # Balance-sheet/cash-flow rows are additive to the income-statement
        # trend above (see _FINANCIAL_TREND_FIELDS) -- merged in by
        # (fiscal_year, fiscal_period), which all three statement types key
        # identically ("FY" for annual, "Q2" etc for quarterly, confirmed
        # against live vendor data). Best-effort/independent try blocks: a
        # vendor hiccup on either shouldn't take down the whole panel over
        # data the income statement alone doesn't need.
        def _by_period(rows: list[dict]) -> dict[tuple, dict]:
            return {(row.get("fiscal_year"), row.get("fiscal_period")): row for row in rows}

        balance_by_period: dict[tuple, dict] = {}
        try:
            balance_by_period = _by_period(
                self._provider().get_balance_sheets(thscode, period="annual", limit=9)
                + self._provider().get_balance_sheets(thscode, period="quarterly", limit=8)
            )
        except Exception:
            pass
        cash_flow_by_period: dict[tuple, dict] = {}
        try:
            cash_flow_by_period = _by_period(
                self._provider().get_cash_flow_statements(thscode, period="annual", limit=9)
                + self._provider().get_cash_flow_statements(thscode, period="quarterly", limit=8)
            )
        except Exception:
            pass
        # Merged in up front, onto every fetched row (not just the ones that
        # end up in trend_rows) -- interim_prior_year_row below is picked out
        # of latest_rows AFTER this point specifically so it carries these
        # fields too, needed for the latest interim period's own YoY.
        for row in annual_rows + latest_rows:
            period_key = (row.get("fiscal_year"), row.get("fiscal_period"))
            row.update(balance_by_period.get(period_key) or {})
            row.update(cash_flow_by_period.get(period_key) or {})

        annual_sorted = sorted(annual_rows, key=lambda row: row["fiscal_year"])
        for row in annual_sorted:
            row["_quarter"] = 4
        has_extra_reference_year = len(annual_sorted) > 8
        trend_rows = list(annual_sorted)

        latest = latest_rows[0] if latest_rows else None
        latest_quarter = 4
        interim_prior_year_row = None
        if latest:
            raw_period = str(latest.get("fiscal_period") or "")
            if raw_period.startswith("Q") and raw_period[1:].isdigit():
                latest_quarter = int(raw_period[1:])
            # A Q4-cumulative quarterly row is the same figures as the annual
            # row for that year (just from the other endpoint) — appending it
            # too would show a near-duplicate final bar in the trend chart.
            if latest_quarter < 4:
                latest["_quarter"] = latest_quarter
                trend_rows.append(latest)
                # H1-vs-H1 (not H1-vs-the-prior-FULL-year) is the only valid
                # comparison for an interim period — look for the matching
                # quarter one fiscal year back among the same batch already
                # fetched above.
                interim_prior_year_row = next(
                    (
                        row for row in latest_rows
                        if row.get("fiscal_year") == latest["fiscal_year"] - 1
                        and row.get("fiscal_period") == latest.get("fiscal_period")
                    ),
                    None,
                )

        periods = []
        metric_series = {
            key: {"values": [], "yoy": []} for key, _label, _scale, _unit, _group in _FINANCIAL_TREND_FIELDS
        }
        for index, row in enumerate(trend_rows):
            periods.append(_report_period_label(row["fiscal_year"], row["_quarter"]))
            prior = trend_rows[index - 1] if index > 0 else None
            if row is latest and row["_quarter"] < 4:
                comparable_prior = interim_prior_year_row
            elif prior and row["_quarter"] == 4 and prior["_quarter"] == 4:
                comparable_prior = prior
            else:
                comparable_prior = None
            for key, _label, scale, _unit, _group in _FINANCIAL_TREND_FIELDS:
                raw = row.get(key)
                metric_series[key]["values"].append(round(raw / scale, 2) if raw is not None else None)
                prior_raw = comparable_prior.get(key) if comparable_prior else None
                # Divide by abs(prior), not prior — this only matters when
                # the prior period itself was a loss (prior_raw < 0), which
                # (current/prior - 1) gets backwards: a swing from a loss to
                # a profit divides a positive current by a negative prior and
                # comes out negative, even though it's an improvement. THS's
                # own terminal reports +259.95% for exactly this situation
                # (688005's 2026 H1 归母净利润, loss in 2025 H1), confirmed
                # against the real vendor data — dividing by abs(prior_raw)
                # instead reproduces that sign. When prior_raw > 0 (the usual
                # case) this is identical to the plain (current/prior - 1)
                # formula, since abs(prior_raw) == prior_raw then.
                yoy = round((raw - prior_raw) / abs(prior_raw) * 100, 2) if raw is not None and prior_raw else None
                metric_series[key]["yoy"].append(yoy)

        if has_extra_reference_year:
            periods = periods[1:]
            for series in metric_series.values():
                series["values"] = series["values"][1:]
                series["yoy"] = series["yoy"][1:]

        indicator_groups = []
        try:
            indicators = self._provider().get_financial_indicators(
                thscode, f"{latest['fiscal_year']}-{latest_quarter}",
            ) if latest else None
        except Exception:
            indicators = None
        if indicators:
            for ability in indicators.get("abilities", []):
                title = _FINANCIAL_ABILITY_TITLES.get(ability.get("ability"), ability.get("ability"))
                # Not "items" — a dict key by that name shadows dict.items()
                # itself under Jinja's attribute-style `group.items` lookup.
                rows = []
                for entry in ability.get("indicators", []):
                    label, unit = _FINANCIAL_INDICATOR_LABELS.get(
                        entry.get("index_id"), (entry.get("index_id"), ""),
                    )
                    raw_value = entry.get("value")
                    try:
                        value = round(float(raw_value), 2) if raw_value is not None else None
                    except (TypeError, ValueError):
                        value = None
                    rows.append({"label": label, "value": value, "unit": unit})
                indicator_groups.append({"title": title, "rows": rows})

        # Rounds the indicator-group count out to 6 (an even grid, unlike the
        # vendor's own 5 ability groups) with something genuinely useful on
        # the /stocks dossier page, which otherwise shows no valuation data
        # anywhere — reuses get_valuation_snapshot's own cache, so this is
        # never a second live request for a stock whose /quote header was
        # already just loaded.
        valuation = self.get_valuation_snapshot(thscode)
        if valuation:
            valuation_rows = [
                {"label": "市盈率(TTM)", "value": valuation.get("pe_ttm"), "unit": ""},
                {"label": "市盈率(MRQ)", "value": valuation.get("pe_mrq"), "unit": ""},
                {"label": "市净率", "value": valuation.get("pb_mrq"), "unit": ""},
                {"label": "市销率", "value": valuation.get("ps_ttm"), "unit": ""},
                {"label": "市现率", "value": valuation.get("pcf_ttm"), "unit": ""},
            ]
            if any(row["value"] is not None for row in valuation_rows):
                indicator_groups.append({"title": "估值水平", "rows": valuation_rows})

        result = {
            "ok": True,
            "latest_report_label": _report_period_label(latest["fiscal_year"], latest_quarter) if latest else None,
            "trend": {
                "periods": periods,
                "metrics": [
                    {"key": key, "label": label, "unit": unit, "group": group, **metric_series[key]}
                    for key, label, _scale, unit, group in _FINANCIAL_TREND_FIELDS
                ],
            },
            "indicator_groups": indicator_groups,
        }
        self._financials_cache[thscode] = {"result": result, "fetched_at": datetime.now(SHANGHAI)}
        return result

    def get_index_history_trend(self, thscode: str, *, refresh: bool = False) -> dict:
        """~1800 days (a hair under 5 years) of daily OHLCV bars for ONE
        index, cached independently of the snapshot below (its own long
        TTL) since a snapshot refresh every 10 minutes shouldn't force this
        much daily history to be refetched that often too. Full OHLCV (not
        just close) so the front end can render both the default smooth
        close-price line AND a day/week candlestick+volume view from this
        same fetch.

        1800, not the vendor's own declared "ten-years" window capability --
        empirically the real (end - start) span this endpoint honors caps
        out hard at 1827 days: 1827 returns data, 1828 silently returns an
        EMPTY item list (no error, no truncation notice), confirmed via a
        clean binary search against the live API. 1800 leaves a safety
        margin under that undocumented cliff.

        The full window is genuinely all loaded into the chart (not trimmed
        further server-side) -- indices.js only narrows the INITIAL visible
        range (~6 months for 日K, ~1.5 years for 周K, see its own
        DAY_VISIBLE_BARS/WEEK_VISIBLE_BARS), so panning left reveals real,
        already-loaded earlier data instead of running off the edge into a
        blank area."""
        cached = self._index_history_cache.get(thscode)
        if not refresh and cached and datetime.now(SHANGHAI) - cached["fetched_at"] < self._INDEX_HISTORY_CACHE_TTL:
            return cached["result"]
        end = datetime.now(SHANGHAI)
        start = end - timedelta(days=1800)
        try:
            rows = self._provider().get_index_history(
                thscode, start_ms=int(start.timestamp() * 1000), end_ms=int(end.timestamp() * 1000),
            )
        except Exception as exc:
            return {"ok": False, "error": str(exc), "bars": []}
        rows_sorted = sorted(rows, key=lambda row: row["date_ms"])
        result = {
            "ok": True,
            "error": None,
            "bars": [
                {
                    "date": datetime.fromtimestamp(row["date_ms"] / 1000, SHANGHAI).strftime("%Y-%m-%d"),
                    "open": row.get("open_price"),
                    "high": row.get("high_price"),
                    "low": row.get("low_price"),
                    "close": row.get("close_price"),
                    "volume": row.get("volume"),
                    "turnover": row.get("turnover"),
                }
                for row in rows_sorted
            ],
        }
        self._index_history_cache[thscode] = {"result": result, "fetched_at": datetime.now(SHANGHAI)}
        return result

    def get_index_quotes(self, *, refresh: bool = False) -> dict:
        """指数行情 page: real-time snapshot + ~1-year daily close trend for
        the fixed set of major benchmark indices in TRACKED_INDICES. Never
        raises on the snapshot call failing outright -- degrades to
        available=False with `error` set so the page can show a retry
        button instead of a hard failure, same convention as
        get_dragon_tiger/get_financial_overview. A per-index history fetch
        failure is more forgiving still: that one index's card just shows
        no chart rather than taking down the whole page (see
        get_index_history_trend's own ok/error)."""
        if not refresh and self._index_snapshot_cache:
            age = datetime.now(SHANGHAI) - self._index_snapshot_cache["fetched_at"]
            if age < self._INDEX_SNAPSHOT_CACHE_TTL:
                return self._index_snapshot_cache["result"]
        thscodes = [code for code, _name in TRACKED_INDICES]
        try:
            snapshot_rows = self._provider().get_index_snapshot(thscodes)
        except Exception as exc:
            return {"ok": False, "error": f"获取指数快照失败：{exc}", "updated_at": None, "indices": []}
        snapshot_by_code = {row["thscode"]: row for row in snapshot_rows if row.get("thscode")}
        indices = []
        for code, name in TRACKED_INDICES:
            snap = snapshot_by_code.get(code) or {}
            indices.append({
                "thscode": code,
                "name": name,
                "last_price": snap.get("last_price"),
                "price_change": snap.get("price_change"),
                "price_change_ratio_pct": snap.get("price_change_ratio_pct"),
                "open_price": snap.get("open_price"),
                "high_price": snap.get("high_price"),
                "low_price": snap.get("low_price"),
                "volume": snap.get("volume"),
                "turnover": snap.get("turnover"),
                "history": self.get_index_history_trend(code, refresh=refresh),
            })
        result = {
            "ok": True,
            "error": None,
            "updated_at": datetime.now(SHANGHAI).strftime("%Y-%m-%d %H:%M"),
            "indices": indices,
        }
        self._index_snapshot_cache = {"result": result, "fetched_at": datetime.now(SHANGHAI)}
        return result

    def get_theme_index_rankings(self, *, refresh: bool = False) -> dict:
        """指数行情's 题材热度 tab: today's snapshot (no history -- ~700 rows
        of daily bars each would be far too heavy to load upfront, see
        indices.js's on-demand per-theme history fetch instead) for every
        concept/industry board index this app already has a local catalog
        for (get_theme_index_catalog, ~710 rows, no remote fetch needed for
        the catalog itself).

        Batched in chunks, not one call for all ~710 thscodes -- confirmed
        empirically (binary search against the live API) that a single
        index.snapshot request silently fails past somewhere between 600
        and 650 thscodes ("UPSTREAM_INVALID_RESPONSE", not a documented
        limit anywhere). CHUNK_SIZE stays comfortably under that cliff.
        A single chunk failing only drops that chunk's rows (best-effort,
        matching this file's usual degrade-gracefully convention) rather
        than failing the whole ranking -- only an empty result across every
        chunk counts as a hard failure."""
        if not refresh and self._theme_index_rankings_cache:
            age = datetime.now(SHANGHAI) - self._theme_index_rankings_cache["fetched_at"]
            if age < self._THEME_INDEX_RANKINGS_CACHE_TTL:
                return self._theme_index_rankings_cache["result"]
        catalog = self.market_cache.get_theme_index_catalog()
        if not catalog:
            return {"ok": False, "error": "本地题材/行业指数目录为空", "updated_at": None, "rows": []}
        catalog_by_code = {row["thscode"]: row for row in catalog}
        CHUNK_SIZE = 300
        codes = list(catalog_by_code.keys())
        snapshot_by_code: dict[str, dict] = {}
        last_error = None
        for start in range(0, len(codes), CHUNK_SIZE):
            chunk = codes[start:start + CHUNK_SIZE]
            try:
                rows = self._provider().get_index_snapshot(chunk)
            except Exception as exc:
                last_error = str(exc)
                continue
            for row in rows:
                if row.get("thscode"):
                    snapshot_by_code[row["thscode"]] = row
        if not snapshot_by_code:
            return {"ok": False, "error": f"获取题材指数快照失败：{last_error}", "updated_at": None, "rows": []}
        items = []
        for code, catalog_row in catalog_by_code.items():
            snap = snapshot_by_code.get(code)
            if not snap:
                continue
            items.append({
                "thscode": code,
                "name": catalog_row["name"],
                "kind": catalog_row["kind"],
                "level": catalog_row["level"],
                "last_price": snap.get("last_price"),
                "price_change": snap.get("price_change"),
                "price_change_ratio_pct": snap.get("price_change_ratio_pct"),
                "turnover": snap.get("turnover"),
                "volume": snap.get("volume"),
            })
        result = {
            "ok": True,
            "error": None,
            "updated_at": datetime.now(SHANGHAI).strftime("%Y-%m-%d %H:%M"),
            # "rows", not "items" -- a dict key named "items" shadows Python's
            # own dict.items() method under Jinja's attribute-style
            # `theme_rankings.items` lookup (crashed |tojson with "Object of
            # type builtin_function_or_method is not JSON serializable" the
            # first time this template was rendered) -- same established
            # trap as get_dragon_tiger_view's own "rows" rename.
            "rows": items,
        }
        self._theme_index_rankings_cache = {"result": result, "fetched_at": datetime.now(SHANGHAI)}
        return result

    def get_theme_index_constituents(self, theme_thscode: str, kind: str) -> dict:
        """Member stocks of one concept/industry board index (指数行情's
        题材热度 "查看成分股"), with today's live close/change_pct layered
        on via the same batched-quote path the watchlist sidebar/portfolio
        already use (get_stock_research_market) -- no separate index-vendor
        call needed, this is ordinary per-stock daily-bar data. Sorted by
        change_pct descending (today's strongest movers in this theme
        first) since that's what "which stock is actually driving this
        theme today" wants to surface. Never raises: degrades to
        ok=False/rows=[] so the UI can show an empty state instead of
        breaking the chart above it."""
        stock_thscodes = self.market_cache.get_theme_index_constituents(theme_thscode, kind)
        if not stock_thscodes:
            return {"ok": True, "error": None, "rows": []}
        symbol_map = self._cached_symbol_map()
        ticker_by_ticker_thscode: dict[str, str] = {}
        for code in stock_thscodes:
            info = symbol_map.get(code)
            ticker = info.get("ticker") if info else None
            if ticker:
                ticker_by_ticker_thscode[ticker] = code
        if not ticker_by_ticker_thscode:
            return {"ok": True, "error": None, "rows": []}
        try:
            facts = self.get_stock_research_market(
                list(ticker_by_ticker_thscode.keys()), include_history=False,
            )["facts"]
        except Exception as exc:
            return {"ok": False, "error": str(exc), "rows": []}
        rows = [
            {
                "ticker": ticker,
                "thscode": code,
                "name": (facts.get(ticker) or {}).get("name") or symbol_map.get(code, {}).get("name"),
                "close": (facts.get(ticker) or {}).get("close"),
                "change_pct": (facts.get(ticker) or {}).get("change_pct"),
            }
            for ticker, code in ticker_by_ticker_thscode.items()
        ]
        rows.sort(key=lambda row: (row["change_pct"] is None, -(row["change_pct"] or 0)))
        return {"ok": True, "error": None, "rows": rows}

    def get_auction_snapshot(self, thscodes: list[str], *, stage: str = "live") -> dict[str, dict]:
        """集合竞价快照 for a batch of tickers, keyed by thscode — for 今日总览's
        pre-market view of today's planned stocks. Never raises: an empty
        dict on any failure just means the calling page shows nothing extra,
        same reasoning as get_valuation_snapshot."""
        if not thscodes:
            return {}
        try:
            items = self._provider().get_auction_snapshot(thscodes, stage=stage)
        except Exception:
            return {}
        return {item["thscode"]: item for item in items if item.get("thscode")}

    def get_stock_history_before(
        self, ticker: str, before_date: str, *, days: int = 260, overlay_live_today: bool = False,
    ) -> list[dict]:
        """One earlier page of daily bars strictly before before_date, for the
        K-line chart's scroll-back lazy loading. Ascending by trade_date.
        Strictly historical by default, no live-snapshot augmentation -- a
        chart reviewing a genuinely past day, or paging further back in
        time, should never show anything that wasn't already settled by
        then.

        overlay_live_today=True asks for one exception: when before_date's
        cutoff is exactly today+1 (the caller wants bars up through today
        itself, e.g. a monthly/daily PDF exported for the still-in-progress
        current period) and today's real settled bar hasn't landed in
        daily_bars yet (daily-close hasn't run, or hasn't finished),
        append an estimate from today's live snapshot instead of silently
        stopping at yesterday -- same live->final transition
        get_stock_research_market's own history overlay already gives the
        live pages, reusing that exact same shared, fetched-at-most-once
        snapshot cache (_get_live_snapshot) so this never triggers its own
        network fetch beyond whatever the process already has cached for
        today. Supplementary like every other live overlay in this file --
        a failed/slow fetch here just means the estimate is skipped, never
        a broken chart or a failed export."""
        clean_ticker = re.sub(r"\D", "", str(ticker or ""))
        if len(clean_ticker) != 6:
            return []
        try:
            end = datetime.strptime(before_date, "%Y-%m-%d") - timedelta(days=1)
        except ValueError:
            return []
        symbol_map = self._cached_symbol_map()
        thscode = next(
            (code for code, item in symbol_map.items() if str(item.get("ticker")) == clean_ticker),
            self._infer_thscode(clean_ticker),
        )
        start = end - timedelta(days=int(days * 1.6) + 10)
        try:
            raw_history = self._local_daily_history(
                thscode, start.strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d"), method="subtractive",
            )
        except Exception:
            return []
        history = raw_history[-days:]
        if overlay_live_today and end.strftime("%Y-%m-%d") == datetime.now(SHANGHAI).strftime("%Y-%m-%d"):
            try:
                session, _ = self._market_session([])
                today = session["today"]
                if (
                    session["is_trading_day"] and session["phase"] != "pre_market"
                    and (not history or history[-1]["trade_date"] != today)
                ):
                    live_rows, _ = self._get_live_snapshot(today)
                    live = next((row for row in live_rows if row.get("thscode") == thscode), None)
                    live_bar = self._live_today_bar(live, today, history[-1] if history else None)
                    if live_bar:
                        history = history + [live_bar]
            except Exception:
                pass
        return history

    def find_similar_patterns(
        self, ticker: str, start_date: str, end_date: str, *,
        universe_thscodes: list[str] | None = None, top_n: int = 20,
    ) -> dict:
        """Rank stocks by how closely their most recent price action matches a
        hand-picked reference window on another stock's chart — a "find me
        more like this" discovery tool for 复盘, not a precise
        pattern-recognition engine.

        Uses raw (non-adjusted) closes: Pearson correlation is invariant to
        any positive affine transform, so correlating raw prices is exactly
        equivalent to first normalizing each window to a "% return from its
        own first day" shape curve — no separate normalization step needed.
        Staying on raw v_daily/daily_bars also sidesteps v_daily_qfq's
        LATERAL-join cost (see _local_daily_history's docstring), which would
        matter here since this necessarily scans the whole market rather than
        one ticker; the accepted trade-off is that a stock with a
        dividend/split ex-date inside the (short, few-week) comparison window
        gets a small artificial jump baked into its raw series — rare enough
        at this timescale to not be worth the cost.

        Candidates are compared against a slightly wider trailing window
        (ref_len + slack trading days, ending on the most recent synced date,
        NOT the reference window's own dates — the point is to surface
        patterns happening right now) so a real match a few days out of phase
        with the reference still gets found, by sliding a ref_len-wide
        sub-window across it and keeping the best-scoring offset per stock.
        """
        symbol = self.resolve_symbol(ticker)
        if not symbol:
            raise ValueError(f"没有找到股票 {ticker}")
        ref_thscode = symbol["thscode"]
        try:
            start = datetime.strptime(start_date, "%Y-%m-%d")
            end = datetime.strptime(end_date, "%Y-%m-%d")
        except ValueError:
            raise ValueError("日期格式不正确")
        if start > end:
            start_date, end_date = end_date, start_date

        ref_rows = self.market_cache.run_readonly_sql(
            f"SELECT date FROM v_daily WHERE thscode = '{ref_thscode}' "
            f"AND date BETWEEN '{start_date}' AND '{end_date}'"
        )
        ref_len = len(ref_rows)
        if ref_len < 3:
            raise ValueError("参考区间太短，至少需要 3 个交易日")
        if ref_len > 90:
            raise ValueError("参考区间太长，最多支持约 90 个交易日")

        slack = min(15, max(3, round(ref_len * 0.5)))
        window_len = ref_len + slack
        top_n = max(1, min(top_n, 30))

        universe_clause = ""
        if universe_thscodes is not None:
            codes = sorted({
                str(code) for code in universe_thscodes
                if re.fullmatch(r"\d{6}\.(?:SH|SZ|BJ)", str(code))
            })
            if not codes:
                return {
                    "ref_thscode": ref_thscode, "ref_len": ref_len, "slack": slack,
                    "start_date": start_date, "end_date": end_date, "results": [],
                }
            literals = ", ".join("'{}'".format(code) for code in codes)
            universe_clause = f"AND b.thscode IN ({literals})"

        st_codes = self._current_st_codes_sql()
        sql = f"""
            WITH ref_window AS (
                SELECT date, close, ROW_NUMBER() OVER (ORDER BY date) - 1 AS rank
                FROM v_daily
                WHERE thscode = '{ref_thscode}' AND date BETWEEN '{start_date}' AND '{end_date}'
            ),
            recent_dates AS (
                SELECT date, ROW_NUMBER() OVER (ORDER BY date) - 1 AS date_rank
                FROM (SELECT DISTINCT date FROM v_daily ORDER BY date DESC LIMIT {window_len})
            ),
            candidate_window AS (
                SELECT b.thscode, b.date, b.close, d.date_rank AS rank
                FROM v_daily b
                JOIN recent_dates d ON d.date = b.date
                WHERE b.thscode != '{ref_thscode}'
                  AND b.thscode NOT IN ({st_codes})
                  {universe_clause}
            ),
            offsets AS (
                SELECT generate_series AS o FROM generate_series(0, {slack})
            ),
            paired AS (
                SELECT c.thscode, o.o AS shift_days, c.close AS candidate_close, r.close AS ref_close, c.date
                FROM candidate_window c
                JOIN offsets o ON c.rank BETWEEN o.o AND o.o + {ref_len} - 1
                JOIN ref_window r ON r.rank = c.rank - o.o
            ),
            scored AS (
                SELECT thscode, shift_days, corr(candidate_close, ref_close) AS score,
                       MIN(date) AS matched_start, MAX(date) AS matched_end, COUNT(*) AS n_paired
                FROM paired
                GROUP BY thscode, shift_days
            ),
            best AS (
                SELECT *, ROW_NUMBER() OVER (PARTITION BY thscode ORDER BY score DESC) AS rn
                FROM scored
                -- score <= 0 means "uncorrelated or literally inverse" — not a
                -- useful "similar" suggestion, so it's excluded outright rather
                -- than surfaced with a 0%/negative badge.
                WHERE n_paired = {ref_len} AND score > 0
            ),
            latest AS (
                SELECT thscode, close FROM candidate_window WHERE rank = {window_len - 1}
            ),
            prev AS (
                SELECT thscode, close FROM candidate_window WHERE rank = {window_len - 2}
            )
            SELECT b.thscode, b.score, CAST(b.matched_start AS VARCHAR) matched_start,
                   CAST(b.matched_end AS VARCHAR) matched_end, l.close AS close, p.close AS prev_close
            FROM best b
            LEFT JOIN latest l ON l.thscode = b.thscode
            LEFT JOIN prev p ON p.thscode = b.thscode
            WHERE b.rn = 1
            ORDER BY b.score DESC
            LIMIT {top_n}
        """
        rows = self.market_cache.run_readonly_sql(sql)
        symbol_map = self._cached_symbol_map()
        results = []
        for row in rows:
            info = symbol_map.get(row["thscode"], {})
            close, prev_close = row.get("close"), row.get("prev_close")
            change_pct = ((close / prev_close - 1) * 100) if close is not None and prev_close else None
            results.append({
                "ticker": info.get("ticker") or re.sub(r"\D", "", str(row["thscode"])),
                "stock_name": info.get("name") or row["thscode"],
                "close": close,
                "change_pct": change_pct,
                "similarity_pct": round((row.get("score") or 0) * 100),
                "matched_start": row.get("matched_start"),
                "matched_end": row.get("matched_end"),
            })
        return {
            "ref_thscode": ref_thscode, "ref_len": ref_len, "slack": slack,
            "start_date": start_date, "end_date": end_date, "results": results,
        }

    def _settled_trading_dates(self) -> list[str]:
        """Trading dates whose limit-up pool is done changing for the day —
        excludes today unless the market has actually closed (15:10, the
        same "收盘定稿" boundary used elsewhere in this app). The pool cache
        itself gets lazily written the moment anyone loads today's dashboard
        after 9:15, so without this, "涨停"/"历史涨停池" could surface a
        still-live, mid-session name list instead of a settled one — these
        features exist to plan tomorrow off a finished day, not to track
        today's still-moving limit-up action."""
        dates, _ = self._load_calendar_dates()
        now = datetime.now(SHANGHAI)
        today = now.strftime("%Y-%m-%d")
        today_settled = now.time().replace(tzinfo=None) >= time(15, 10)
        return sorted(d for d in set(dates) if d < today or (d == today and today_settled))

    def get_latest_limit_up_pool(self) -> tuple[list[dict], str | None]:
        """The most recently completed trading day's full limit-up pool, for
        the quote page's "全部涨停池" reference — not a recommendation list,
        just the raw closing snapshot."""
        completed = self._settled_trading_dates()
        for date_text in reversed(completed):
            try:
                items, _ = self.market_cache.get_limit_up_pool(date_text)
            except Exception:
                continue
            if items:
                return items, date_text
        return [], None

    def get_recent_limit_up_pool(self, *, days: int = 5) -> list[dict]:
        """Merge the last N completed trading days' limit-up pools into one
        deduped list — a stock hit more than once in the window appears once,
        with how many times and when it was last seen, most-recent first."""
        window = self._settled_trading_dates()[-days:]
        cache_key = (window[-1], days) if window else None
        if cache_key and cache_key in self._recent_limit_up_pool_cache:
            return self._recent_limit_up_pool_cache[cache_key]
        merged: dict[str, dict] = {}
        for date_text in window:
            try:
                items, _ = self.market_cache.get_limit_up_pool(date_text)
            except Exception:
                continue
            for item in items:
                ticker = item.get("ticker")
                if not ticker:
                    continue
                existing = merged.get(ticker)
                # window is walked oldest -> newest, so a later sighting must
                # overwrite the board-count/reason/etc. from an earlier one —
                # otherwise a stock that broke its streak and started a fresh
                # one keeps showing the earlier streak's now-stale board count
                # next to the (correctly updated) most-recent date.
                hit_count = existing["hit_count"] + 1 if existing else 1
                merged[ticker] = {**item, "hit_count": hit_count, "last_seen": date_text}
        result = sorted(merged.values(), key=lambda row: (row["last_seen"], row["hit_count"]), reverse=True)
        if cache_key:
            self._recent_limit_up_pool_cache[cache_key] = result
        return result

    def get_recent_dragon_tiger(self, *, days: int = 3) -> list[dict]:
        """Merge the last N completed trading days' 龙虎榜 lists into one
        deduped list, same shape/merge rule as get_recent_limit_up_pool
        (最近命中日期 + 命中次数, most-recent first) — the quote page's
        sidebar wants "which stocks were on 龙虎榜 recently", not a
        per-day breakdown, per the same design call already made for the
        vastly larger recent-limit-up-pool list.

        Unlike get_recent_limit_up_pool (a pure cache read — the pools are
        always already populated by daily-close), 龙虎榜 is fetched lazily
        per date (see get_dragon_tiger's docstring), so this calls that
        instead of reading market_cache directly — a read-only instance
        gets whatever's already cached (compute_dragon_tiger no-ops), a
        writer instance fetches on demand for any of the 3 days that
        aren't cached yet."""
        window = self._settled_trading_dates()[-days:]
        cache_key = (window[-1], days) if window else None
        if cache_key and cache_key in self._recent_dragon_tiger_cache:
            return self._recent_dragon_tiger_cache[cache_key]
        merged: dict[str, dict] = {}
        for date_text in window:
            items = self.get_dragon_tiger(date_text)["items"]
            # A stock can have more than one row on the SAME date (see
            # daily_dragon_tiger's table comment — different range_days
            # listing reasons, e.g. both a 1-day and 3-day cumulative-move
            # threshold) -- seen_today guards against counting that stock
            # twice for one day, which would inflate hit_count past the
            # actual number of distinct days it showed up.
            seen_today: set[str] = set()
            for item in items:
                ticker = item.get("ticker")
                if not ticker or ticker in seen_today:
                    continue
                seen_today.add(ticker)
                existing = merged.get(ticker)
                hit_count = existing["hit_count"] + 1 if existing else 1
                merged[ticker] = {**item, "hit_count": hit_count, "last_seen": date_text}
        result = sorted(merged.values(), key=lambda row: (row["last_seen"], row["hit_count"]), reverse=True)
        if cache_key:
            self._recent_dragon_tiger_cache[cache_key] = result
        return result

    def get_latest_limit_down_pool(self) -> tuple[list[dict], str | None]:
        """The most recently completed trading day's full limit-down pool —
        市场情绪 counterpart to get_latest_limit_up_pool, for the quote
        page's 跌停 sidebar category."""
        completed = self._settled_trading_dates()
        for date_text in reversed(completed):
            try:
                items, _ = self.market_cache.get_limit_down_pool(date_text)
            except Exception:
                continue
            if items:
                return items, date_text
        return [], None

    def get_latest_limit_break_pool(self) -> tuple[list[dict], str | None]:
        """The most recently completed trading day's full 炸板 pool (hit the
        limit-up seal at some point, then broke it before close) — a
        weakening-sentiment signal distinct from limit_up_pool's still-sealed
        stocks."""
        completed = self._settled_trading_dates()
        for date_text in reversed(completed):
            try:
                items, _ = self.market_cache.get_limit_break_pool(date_text)
            except Exception:
                continue
            if items:
                return items, date_text
        return [], None

    def _refresh_limit_down_pool(self, date_text: str) -> None:
        # Same today-only / pre-market guard as _refresh_pool (limit_up_pool)
        # — asking for a not-yet-open session's pool would silently attach
        # the last completed session's real rows under the wrong date.
        now = datetime.now(SHANGHAI)
        today = now.strftime("%Y-%m-%d")
        if date_text > today:
            raise MarketDataError(f"{date_text} 是未来交易日，跌停池尚不存在，拒绝写入")
        if date_text == today and now.time().replace(tzinfo=None) < time(9, 15):
            raise MarketDataError(f"{date_text} 尚未开盘（9:15 前无跌停数据），拒绝写入跌停池缓存")
        result = self._provider().get_limit_down_pool(date_text, size=200)
        self.market_cache.replace_limit_down_pool(
            date_text, result.get("items", []), source_timestamp=result.get("timestamp"),
        )

    def compute_limit_down_pool(self, trade_date: str, *, refresh: bool = False) -> None:
        if self.market_cache.read_only:
            return
        if not refresh and self.market_cache.has_limit_down_pool(trade_date):
            return
        self._refresh_limit_down_pool(trade_date)

    def _refresh_limit_break_pool(self, date_text: str) -> None:
        now = datetime.now(SHANGHAI)
        today = now.strftime("%Y-%m-%d")
        if date_text > today:
            raise MarketDataError(f"{date_text} 是未来交易日，炸板池尚不存在，拒绝写入")
        if date_text == today and now.time().replace(tzinfo=None) < time(9, 15):
            raise MarketDataError(f"{date_text} 尚未开盘（9:15 前无炸板数据），拒绝写入炸板池缓存")
        result = self._provider().get_limit_break_pool(date_text, size=200)
        self.market_cache.replace_limit_break_pool(
            date_text, result.get("items", []), source_timestamp=result.get("timestamp"),
        )

    def compute_limit_break_pool(self, trade_date: str, *, refresh: bool = False) -> None:
        if self.market_cache.read_only:
            return
        if not refresh and self.market_cache.has_limit_break_pool(trade_date):
            return
        self._refresh_limit_break_pool(trade_date)

    def compute_limit_up_statistics(self, trade_date: str, *, refresh: bool = False) -> bool:
        """Fetch and store 同花顺's official 涨停统计 for one day (writer
        instance only). Returns True when a row was written.

        Unlike the pools, past dates are fine (the vendor keeps a year), so
        the only guards are "not in the future" and "today only after 9:15".
        For a non-trading date the vendor quietly answers with another
        session's numbers, so a mismatched trade_date is never stored."""
        if self.market_cache.read_only:
            return False
        now = datetime.now(SHANGHAI)
        today = now.strftime("%Y-%m-%d")
        if trade_date > today:
            raise MarketDataError(f"{trade_date} 是未来交易日，涨停统计尚不存在，拒绝写入")
        if trade_date == today and now.time().replace(tzinfo=None) < time(9, 15):
            raise MarketDataError(f"{trade_date} 尚未开盘（9:15 前无涨停统计），拒绝写入")
        if not refresh and self.market_cache.get_limit_up_statistics_for_dates([trade_date]):
            return False
        stats = self._provider().get_limit_up_statistics(trade_date)
        if stats.get("trade_date") != trade_date:
            raise MarketDataError(
                f"涨停统计返回的交易日 {stats.get('trade_date')} 与请求的 {trade_date} 不一致，未写入"
            )
        self.market_cache.upsert_limit_up_statistics(trade_date, stats)
        return True

    def compute_hot_stocks(self, trade_date: str, *, refresh: bool = False) -> bool:
        """Fetch and store one finished day's 热股榜 (writer instance only).
        Returns True when rows were written. Today is refused: the vendor's
        list for today keeps changing until midnight, so only days that are
        over get stored."""
        if self.market_cache.read_only:
            return False
        today = datetime.now(SHANGHAI).strftime("%Y-%m-%d")
        if trade_date >= today:
            raise MarketDataError(f"{trade_date} 的热股榜要到当天结束后才定稿，拒绝写入")
        if not refresh and self.market_cache.get_hot_stocks_for_dates([trade_date]):
            return False
        result = self._provider().get_hot_stock_history(trade_date)
        if result.get("date") != trade_date:
            raise MarketDataError(f"热股榜返回的日期 {result.get('date')} 与请求的 {trade_date} 不一致，未写入")
        if not result["items"]:
            raise MarketDataError(f"{trade_date} 热股榜返回为空，未写入")
        self.market_cache.replace_hot_stocks(trade_date, result["items"])
        return True

    def sync_recent_hot_stocks(self, *, days: int = HOT_STOCK_SYNC_DAYS) -> list[str]:
        """Store any finished trading day of the last `days` calendar days
        that has no 热股榜 yet. Daily-close calls this, so each day lands the
        afternoon after it ends; the lookback also heals a missed run.
        Returns the dates written."""
        if self.market_cache.read_only:
            return []
        today = datetime.now(SHANGHAI).strftime("%Y-%m-%d")
        start = (datetime.now(SHANGHAI) - timedelta(days=days)).strftime("%Y-%m-%d")
        candidates = [d for d in self.market_cache.get_trading_calendar_dates() if start <= d < today]
        stored = self.market_cache.get_hot_stocks_for_dates(candidates)
        written = []
        for date_text in sorted(set(candidates) - set(stored)):
            if self.compute_hot_stocks(date_text):
                written.append(date_text)
        return written

    def _hot_stock_list(self, trade_date: str) -> list[dict] | None:
        """One day's 热股榜: stored rows when the day is finished and synced,
        otherwise a live (cached) vendor call. A finished day fetched this
        way is stored too when this is the writer instance."""
        today = datetime.now(SHANGHAI).strftime("%Y-%m-%d")
        if trade_date > today:
            return None
        stored = self.market_cache.get_hot_stocks_for_dates([trade_date]).get(trade_date)
        if stored:
            return stored
        cached = self._live_hot_stocks_cache.get(trade_date)
        if cached and datetime.now(SHANGHAI) - cached["fetched_at"] < self._LIVE_HOT_STOCKS_CACHE_TTL:
            return cached["items"]
        items = self._provider().get_hot_stock_history(trade_date)["items"]
        if trade_date < today and items and not self.market_cache.read_only:
            self.market_cache.replace_hot_stocks(trade_date, items)
        self._live_hot_stocks_cache[trade_date] = {"items": items, "fetched_at": datetime.now(SHANGHAI)}
        return items

    @classmethod
    def _hot_stock_categories(cls, concepts: list[str]) -> list[str]:
        """Curated 主线大类 a stock's own official concepts fall under, in
        MAJOR_THEME_CATEGORIES order. Unlike a limit-up stock there is no
        reason text to pick one, so a hot stock can sit in several."""
        names = [name for name in concepts if not cls._is_generic_theme_tag(name)]
        return [
            category for category, keywords in MAJOR_THEME_CATEGORIES
            if any(keyword.casefold() in name.casefold() for name in names for keyword in keywords)
        ]

    @staticmethod
    def anomaly_direction(tag_name: str) -> str:
        name = (tag_name or "").strip()
        if name.upper() in ANOMALY_DOWN_TAGS or name in ANOMALY_DOWN_TAGS or "跌" in name or "下" in name:
            return "down"
        return "up"

    def _live_anomalies(self, *, refresh: bool = False) -> list[dict] | None:
        """Today's whole-market 异动 list, cached for a few minutes. None when
        today has no session to speak of yet (not a trading day, or before
        9:15). The writer instance merges every fetch into daily_anomalies,
        so whatever it saw survives the vendor emptying the list at midnight
        even if daily-close never runs."""
        now = datetime.now(SHANGHAI)
        today = now.strftime("%Y-%m-%d")
        session, _ = self._market_session([], now=now)
        if not session["is_trading_day"] or now.time().replace(tzinfo=None) < time(9, 15):
            return None
        cached = self._live_anomaly_cache
        if (
            not refresh and cached and cached["date"] == today
            and now - cached["fetched_at"] < self._LIVE_ANOMALY_CACHE_TTL
        ):
            return cached["items"]
        items = [{**item, "trade_date": today} for item in self._provider().get_anomaly_list()["items"]]
        if items and not self.market_cache.read_only:
            self.market_cache.upsert_anomalies(today, items)
        self._live_anomaly_cache = {"date": today, "items": items, "fetched_at": now}
        return items

    def compute_anomalies(self, trade_date: str, *, refresh: bool = True) -> int:
        """Daily-close's capture of today's 异动 list (writer only). The
        vendor has no history, so only today can be fetched. Returns the
        number of rows merged in."""
        if self.market_cache.read_only:
            return 0
        today = datetime.now(SHANGHAI).strftime("%Y-%m-%d")
        if trade_date != today:
            raise MarketDataError(f"异动原因只能抓取当天（{today}），{trade_date} 已无法补抓")
        items = self._live_anomalies(refresh=refresh)
        return len(items or [])

    def get_latest_anomalies(self) -> tuple[str | None, list[dict]]:
        """The most recent day with 异动 data: today's live list once it has
        anything, otherwise the newest stored day (weekends, pre-market, or
        a vendor hiccup)."""
        try:
            live = self._live_anomalies()
        except Exception:
            live = None
        if live:
            return live[0]["trade_date"], live
        latest = self.market_cache.get_latest_anomaly_date()
        return (latest, self.market_cache.get_anomalies_for_date(latest)) if latest else (None, [])

    @classmethod
    def _anomaly_entry(cls, row: dict) -> dict:
        return {
            "tag_name": row.get("tag_name") or "异动",
            "direction": cls.anomaly_direction(row.get("tag_name") or ""),
            "content": row.get("content") or "",
            "keywords": list(row.get("keywords") or []),
        }

    def get_anomaly_events(self, thscode: str) -> list[dict]:
        """One stock's 异动 days for the quote chart's markers, oldest first:
        everything stored, plus today's live entries when this instance
        hasn't stored them (a reader, or a fetch not yet merged)."""
        rows = list(self.market_cache.get_anomaly_history(thscode))
        try:
            live = self._live_anomalies() or []
        except Exception:
            live = []
        seen = {(row["trade_date"], row["tag_name"]) for row in rows}
        rows += [row for row in live if row["thscode"] == thscode and (row["trade_date"], row["tag_name"]) not in seen]
        by_date: dict[str, dict] = {}
        for row in rows:
            event = by_date.setdefault(row["trade_date"], {"trade_date": row["trade_date"], "items": []})
            event["items"].append(self._anomaly_entry(row))
        events = sorted(by_date.values(), key=lambda event: event["trade_date"])
        for event in events:
            # The marker takes its color from the first entry; a fall first
            # when a day has both, since that's the one worth noticing.
            event["items"].sort(key=lambda item: item["direction"] != "down")
        return events

    def get_recent_anomaly_stocks(self) -> tuple[str | None, list[dict]]:
        """专业看盘 sidebar's 异动 list: the latest day's anomalies, one entry
        per stock with all its tags, leaving out 涨停 (that has its own
        sidebar list; a stock that also had another tag still shows)."""
        date_text, rows = self.get_latest_anomalies()
        merged: dict[str, dict] = {}
        for row in rows:
            tag = (row.get("tag_name") or "").strip()
            if tag in ANOMALY_LIMIT_UP_TAGS or tag.upper() in ANOMALY_LIMIT_UP_TAGS:
                continue
            ticker = row.get("ticker") or row["thscode"].split(".")[0]
            entry = merged.setdefault(ticker, {
                "ticker": ticker, "thscode": row["thscode"], "name": row.get("name") or ticker,
                "last_seen": date_text, "tags": [],
            })
            if tag and tag not in entry["tags"]:
                entry["tags"].append(tag)
        items = list(merged.values())
        for item in items:
            item["tag_text"] = "、".join(item["tags"]) or "异动"
            item["direction"] = "down" if any(self.anomaly_direction(tag) == "down" for tag in item["tags"]) else "up"
        return date_text, items

    def get_anomalies_by_ticker(self) -> tuple[str | None, dict[str, list[dict]]]:
        """{ticker: [entries]} for the latest 异动 day, for 今日总览's holdings."""
        date_text, rows = self.get_latest_anomalies()
        grouped: dict[str, list[dict]] = {}
        for row in rows:
            ticker = row.get("ticker") or row["thscode"].split(".")[0]
            grouped.setdefault(ticker, []).append(self._anomaly_entry(row))
        for entries in grouped.values():
            entries.sort(key=lambda item: item["direction"] != "down")
        return date_text, grouped

    def _hot_stock_quotes(self, trade_date: str, codes: list[str]) -> dict[str, tuple[float | None, float | None]]:
        """{thscode: (price, 涨跌幅)} for the hot list, both from one source
        per stock: the local daily bars once that day is synced (raw close,
        ex-rights adjusted change, see get_daily_close_and_change), and for
        today before daily-close lands, the shared live snapshot other pages
        already use, so this adds no API request of its own."""
        quotes: dict[str, tuple[float | None, float | None]] = dict(
            self.market_cache.get_daily_close_and_change(trade_date, codes)
        )
        missing = set(codes) - set(quotes)
        if missing and trade_date == datetime.now(SHANGHAI).strftime("%Y-%m-%d"):
            try:
                live_rows, _ = self._get_live_snapshot(trade_date)
            except Exception:
                return quotes
            for row in live_rows:
                if row.get("thscode") not in missing:
                    continue
                price, value = row.get("last_price"), row.get("price_change_ratio_pct")
                if price is None and value is None:
                    continue
                quotes[row["thscode"]] = (
                    float(price) if price is not None else None,
                    float(value) if value is not None else None,
                )
        return quotes

    def get_sidebar_hot_stocks(self) -> tuple[str | None, list[dict]]:
        """专业看盘 sidebar's 热股榜: the same day 题材主线 lands on (today once
        the session is open, else the last trading day), in rank order, each
        with a short hint like "#1 ↑3" / "#4 新". Price and change come from
        the sidebar's own quote lookup."""
        now = datetime.now(SHANGHAI)
        today = now.strftime("%Y-%m-%d")
        cached = self._sidebar_hot_stocks_cache
        if cached and now - cached["fetched_at"] < self._LIVE_HOT_STOCKS_CACHE_TTL:
            return cached["date"], cached["items"]
        session, _ = self._market_session([], now=now)
        if session["is_trading_day"] and now.time().replace(tzinfo=None) >= time(9, 15):
            date_text = today
        else:
            date_text = next((d for d in self.market_cache.get_trading_calendar_dates() if d < today), None)
        if not date_text:
            return None, []
        view = self.get_hot_stock_attention(date_text)
        items = []
        for row in view.get("rows") or []:
            change = row.get("rank_change")
            if change:
                hint, direction = (f"#{row['rank']} ↑{change}", "up") if change > 0 else (f"#{row['rank']} ↓{-change}", "down")
            elif row.get("is_new"):
                hint, direction = f"#{row['rank']} 新", "new"
            else:
                hint, direction = f"#{row['rank']}", ""
            items.append({
                "ticker": row["ticker"], "thscode": row["thscode"], "name": row["name"],
                "rank": row["rank"], "hint": hint, "direction": direction,
            })
        if view.get("available"):
            self._sidebar_hot_stocks_cache = {"date": date_text, "items": items, "fetched_at": now}
        return date_text, items

    def get_hot_stock_attention(self, trade_date: str, theme_strength: dict | None = None) -> dict:
        """市场关注度 for 题材主线: that day's 热股榜 top 30 with rank change
        and on-list streak (both against previous trading days' stored
        lists), whether each stock hit limit-up, and which theme it belongs
        to. Also counts, per theme card in `theme_strength`, how many hot
        stocks belong to it. Display only: nothing here feeds a score."""
        today = datetime.now(SHANGHAI).strftime("%Y-%m-%d")
        try:
            items = self._hot_stock_list(trade_date)
        except Exception as exc:
            return {"available": False, "date": trade_date, "error": f"热股榜读取失败：{exc}"}
        if not items:
            return {"available": False, "date": trade_date, "error": f"{trade_date} 暂无热股榜数据"}

        previous_dates = [d for d in self.market_cache.get_trading_calendar_dates() if d < trade_date][:HOT_STOCK_STREAK_WINDOW]
        history = self.market_cache.get_hot_stocks_for_dates(previous_dates)
        previous_date = previous_dates[0] if previous_dates and previous_dates[0] in history else None
        previous_ranks = {row["thscode"]: row["rank"] for row in history.get(previous_date, [])} if previous_date else {}
        history_sets = {date_text: {row["thscode"] for row in rows} for date_text, rows in history.items()}

        limit_up: dict[str, dict] = {}
        themes = []
        if theme_strength and theme_strength.get("available") and theme_strength.get("date") == trade_date:
            themes = [theme for theme in theme_strength.get("themes") or [] if theme.get("kind") != "other"]
            for theme in theme_strength.get("themes") or []:
                for member in theme.get("all_members") or []:
                    if member.get("thscode"):
                        limit_up[member["thscode"]] = {"theme": theme["name"], "kind": theme.get("kind"), "board": member.get("board") or 1}

        codes = [row["thscode"] for row in items]
        concepts = self.market_cache.get_concepts_for_stocks(codes)
        industries = self.market_cache.get_industries_for_stocks(codes)
        quotes = self._hot_stock_quotes(trade_date, codes)

        rows = []
        for item in sorted(items, key=lambda row: row["rank"]):
            code = item["thscode"]
            streak = 1
            for date_text in previous_dates:
                if code not in history_sets.get(date_text, ()):
                    break
                streak += 1
            categories = self._hot_stock_categories(concepts.get(code, []))
            level1 = (industries.get(code) or {}).get("level1")
            hit = limit_up.get(code)
            if hit and hit["kind"] != "other":
                tags = [{"name": hit["theme"], "kind": hit["kind"]}]
            elif categories:
                tags = [{"name": name, "kind": "theme"} for name in categories]
            elif level1:
                tags = [{"name": level1, "kind": "industry"}]
            else:
                tags = []
            previous_rank = previous_ranks.get(code)
            rows.append({
                "rank": item["rank"], "thscode": code,
                "ticker": item.get("ticker") or code.split(".")[0], "name": item.get("name") or "—",
                "price": quotes.get(code, (None, None))[0],
                "change_pct": round(quotes[code][1], 2) if quotes.get(code, (None, None))[1] is not None else None,
                "rank_change": (previous_rank - item["rank"]) if previous_rank is not None else None,
                "is_new": bool(previous_date) and previous_rank is None,
                "streak": streak,
                "limit_board": int(hit["board"]) if hit else None,
                "tags": tags,
            })

        # Counted from the very tags each row shows, so a card's number can
        # always be checked against the list.
        theme_counts = {
            theme["name"]: sum(1 for row in rows if any(tag["name"] == theme["name"] for tag in row["tags"]))
            for theme in themes
        }
        category_counts: dict[str, int] = {}
        for row in rows:
            for tag in row["tags"]:
                if tag["kind"] == "theme":
                    category_counts[tag["name"]] = category_counts.get(tag["name"], 0) + 1
        focus = max(category_counts.items(), key=lambda pair: pair[1], default=None)
        longest = max(rows, key=lambda row: (row["streak"], -row["rank"]))
        return {
            "available": True,
            "date": trade_date,
            "is_live": trade_date >= today,
            "previous_date": previous_date,
            "rows": rows,
            "theme_counts": theme_counts,
            "limit_up_count": sum(1 for row in rows if row["limit_board"]),
            "new_count": sum(1 for row in rows if row["is_new"]),
            "focus_name": focus[0] if focus else None,
            "focus_count": focus[1] if focus else 0,
            "longest_name": longest["name"],
            "longest_streak": longest["streak"],
            "streak_capped": longest["streak"] > HOT_STOCK_STREAK_WINDOW,
        }

    def _refresh_dragon_tiger(self, date_text: str) -> None:
        # Unlike the three pools above, no 9:15/today-only guard here -- the
        # vendor endpoint accepts any date within the last year, so the only
        # thing that's actually invalid is asking for a day that hasn't
        # happened yet.
        now = datetime.now(SHANGHAI)
        today = now.strftime("%Y-%m-%d")
        if date_text > today:
            raise MarketDataError(f"{date_text} 是未来交易日，龙虎榜尚不存在，拒绝写入")
        result = self._provider().get_dragon_tiger_list(date_text)
        # Best-effort, separate fetch (see get_dragon_tiger_hot_money_seats'
        # docstring for why this needs its own board_type="hot_money" call,
        # not something already in `result` above) -- named 游资 seats are
        # supplementary color on top of the real net-value numbers, so a
        # failure here shouldn't fail the whole day's refresh over it.
        names_by_thscode: dict[str, list[str]] = {}
        try:
            hot_money = self._provider().get_dragon_tiger_hot_money_seats(date_text)
            for entity in hot_money.get("entities", []):
                entity_name = entity.get("name")
                if not entity_name:
                    continue
                for seat_row in entity.get("rows", []):
                    thscode = seat_row.get("thscode")
                    if thscode:
                        names_by_thscode.setdefault(thscode, []).append(entity_name)
        except Exception:
            pass
        rows = []
        for item in result.get("items", []):
            concepts = [entry.get("name") for entry in (item.get("concept_list") or []) if entry.get("name")]
            names = names_by_thscode.get(item.get("thscode")) or []
            # The vendor's "change"/"net_rate" are raw ratios (0.053803 for a
            # +5.38% day, confirmed against a live 康盛股份 row that really
            # was +5.38% and had been rendering as "+0.05%") -- *100 here,
            # once, at the mapping boundary, so every column named *_pct
            # downstream (this table, the ranking lists, any future caller)
            # can just format a number without each one having to remember
            # to re-scale it itself.
            change_pct = item.get("change")
            net_rate = item.get("net_rate")
            rows.append({
                "thscode": item.get("thscode"), "ticker": item.get("ticker"), "name": item.get("name"),
                "change_pct": change_pct * 100 if change_pct is not None else None,
                "net_value": item.get("net_value"),
                "net_rate": net_rate * 100 if net_rate is not None else None, "buy_value": item.get("buy_value"),
                "sell_value": item.get("sell_value"), "org_net_value": item.get("org_net_value"),
                "hot_money_net_value": item.get("hot_money_net_value"), "hot_rank": item.get("hot_rank"),
                "range_days": item.get("range_days") or 1, "limit_reason": item.get("limit_reason"),
                # "+"-joined to match limit_up_pool's own limit_up_reason format,
                # so any future reason/theme aggregation can treat both the same way.
                "concept_names": "+".join(concepts) if concepts else None,
                "hot_money_names": "+".join(names) if names else None,
            })
        self.market_cache.replace_dragon_tiger(date_text, rows, source_timestamp=result.get("timestamp"))
        self._recent_dragon_tiger_cache.clear()

    def compute_dragon_tiger(self, trade_date: str, *, refresh: bool = False) -> None:
        if self.market_cache.read_only:
            return
        if not refresh and self.market_cache.has_dragon_tiger(trade_date):
            return
        self._refresh_dragon_tiger(trade_date)

    def get_dragon_tiger(self, trade_date: str, *, refresh: bool = False) -> dict:
        """龙虎榜 for one trading day, fetched-and-cached lazily on page view —
        unlike the limit pools this is NOT wired into daily-close at all (see
        _refresh_dragon_tiger: no today-only window to race against), so a
        user can browse any past date and it's fetched the first time
        someone actually asks for it. Never raises: degrades to
        available=False with `error` set so the page can show a retry
        button instead of a hard failure."""
        try:
            self.compute_dragon_tiger(trade_date, refresh=refresh)
            error = None
        except Exception as exc:
            error = str(exc)
        items, timestamp = self.market_cache.get_dragon_tiger(trade_date)
        updated_at = (
            datetime.fromtimestamp(timestamp / 1000, SHANGHAI).strftime("%Y-%m-%d %H:%M")
            if timestamp else None
        )
        return {
            "available": bool(items),
            "items": items,
            "updated_at": updated_at,
            "error": error if not items else None,
        }

    def get_dragon_tiger_history(self, thscode: str) -> dict:
        """龙虎榜 history for one stock, for the quote page's chart markers.
        Purely a read against whatever's already cached (see
        MarketCacheStore.get_dragon_tiger_history's docstring for why this
        is a floor, not a guaranteed-complete count) — never triggers a
        fetch itself, so opening a quote page never costs an extra API
        call over what daily-close/market-dragon-tiger browsing already
        populated.

        A stock can have more than one row on the same date (see
        daily_dragon_tiger's table comment — e.g. the 1-day price-deviation
        rule and a 3-day cumulative-deviation rule both firing at once):
        each is its OWN vendor-disclosed figure over its OWN window, not an
        additive same-day duplicate — the 3-day net-buy already includes
        whatever happened on the earlier two days, so summing it with the
        1-day figure double-counts overlapping trading and produces a
        number that matches neither disclosure (this function used to do
        exactly that). Kept as separate `listings` per date instead, sorted
        by range_days ascending (the 1-day/most-immediate figure first) —
        same convention /market-dragon-tiger's own list page already uses
        (one row per disclosure window), so a stock's quote-page marker and
        its 龙虎榜 list-page rows always agree."""
        rows = self.market_cache.get_dragon_tiger_history(thscode)
        by_date: dict[str, dict] = {}
        for row in rows:
            date = row["trade_date"]
            event = by_date.setdefault(date, {"trade_date": date, "listings": []})
            event["listings"].append({
                "net_value": row.get("net_value") or 0,
                "range_days": row.get("range_days"),
                "is_org": row.get("org_net_value") is not None,
                "is_hot_money": row.get("hot_money_net_value") is not None,
                "hot_money_names": row.get("hot_money_names") or None,
                "limit_reason": row.get("limit_reason") or None,
            })
        events = sorted(by_date.values(), key=lambda event: event["trade_date"])
        for event in events:
            event["listings"].sort(key=lambda listing: listing.get("range_days") or 0)
        return {
            "count": len(events),
            "latest": events[-1] if events else None,
            "events": events,
        }

    def compute_vcp_candidates(self, trade_date: str, *, refresh: bool = False) -> dict:
        """VCP (波动收缩形态) candidates for one trading day — see
        vcp_screener.analyze_vcp for the per-stock detection algorithm.

        Same read-only contract as _load_pool_for_date, not get_trend_breadth:
        the per-stock scan here is a real Python loop across the whole market
        (swing detection + contraction/volume checks per stock), not a cheap
        SQL aggregate — unlike trend breadth/theme strength it's not worth
        silently recomputing in memory on every page view, so a read-only
        instance only ever reads what the writer instance already persisted.

        A day can legitimately have ZERO matches (this is a specific,
        strict pattern — most days most stocks won't qualify), so "no rows
        in daily_vcp_candidates" alone can't distinguish "already scanned,
        found nothing" from "not scanned yet". sync_state's own
        last_covered_date (the same tracker daily_bars sync uses) is the
        real completion marker; the table itself is just the result cache.
        """
        state = self.market_cache.get_sync_state("vcp_candidates")
        already_scanned = bool(state and state.get("last_covered_date") == trade_date)
        if self.market_cache.read_only:
            return {"available": already_scanned, "results": self.market_cache.get_vcp_candidates(trade_date)}
        if not refresh and already_scanned:
            return {"available": True, "results": self.market_cache.get_vcp_candidates(trade_date)}
        top = scan_vcp(self.market_cache, trade_date)
        self.market_cache.replace_vcp_candidates(trade_date, top)
        self.market_cache.record_sync(dataset="vcp_candidates", last_covered_date=trade_date, row_count=len(top), status="ok")
        self._recent_vcp_cache.clear()
        return {"available": True, "results": self.market_cache.get_vcp_candidates(trade_date)}

    def get_recent_vcp_candidates(self, *, days: int = 10) -> list[dict]:
        """Merge the last N completed trading days' VCP scans into one
        deduped list — a stock hitting the pattern once doesn't necessarily
        break out the same day, so a same-day-only list would miss names
        that matched a few sessions ago and are only now approaching their
        pivot; same "hit_count/last_seen" merge shape as
        get_recent_limit_up_pool. hit_count also doubles as a persistence
        signal — a base that's re-qualified on several consecutive scans is
        more tested than one that only matched once."""
        window = self._settled_trading_dates()[-days:]
        cache_key = (window[-1], days) if window else None
        if cache_key and cache_key in self._recent_vcp_cache:
            return self._recent_vcp_cache[cache_key]
        merged: dict[str, dict] = {}
        for date_text in window:
            try:
                items = self.market_cache.get_vcp_candidates(date_text)
            except Exception:
                continue
            for item in items:
                ticker = item.get("ticker")
                if not ticker:
                    continue
                existing = merged.get(ticker)
                hit_count = existing["hit_count"] + 1 if existing else 1
                first_seen = existing["first_seen"] if existing else date_text
                merged[ticker] = {**item, "hit_count": hit_count, "first_seen": first_seen, "last_seen": date_text}
        # A match's own gates (tight range + dried-up volume) stop holding the
        # moment price actually moves — a breakout widens that day's range
        # past the tightness ceiling, and a breakdown fails the trend
        # template — so a stock absent from the most recent scan(s) isn't
        # "still forming", it has already resolved one way or the other.
        # "is_stale" flags that for display; a one-day grace period (the two
        # most recent scanned dates, not just the very latest) avoids every
        # row flickering stale for a few hours right at each day's rollover.
        recent_dates = set(window[-2:])
        for row in merged.values():
            row["is_stale"] = row["last_seen"] not in recent_dates
        result = sorted(merged.values(), key=lambda row: (row["last_seen"], row["hit_count"]), reverse=True)
        if cache_key:
            self._recent_vcp_cache[cache_key] = result
        return result

    def get_vcp_match_for_ticker(self, ticker: str) -> dict | None:
        """One stock's own entry (contraction_count/pivot_price/pattern_path/
        etc.) from the recent VCP candidate window, for the chart overlay on
        its own quote page — None if it hasn't qualified in that window."""
        candidates = self.get_recent_vcp_candidates()
        return next((item for item in candidates if item["ticker"] == ticker), None)

    @staticmethod
    def _sync_state_is_current(state: dict | None, latest_settled_date: str) -> bool:
        # last_covered_date comes back as a real date object (DATE column),
        # not the plain "YYYY-MM-DD" string _settled_trading_dates() deals
        # in -- str() first so this comparison actually matches instead of
        # silently always being False.
        return bool(state and state.get("last_covered_date") and str(state["last_covered_date"]) == latest_settled_date)

    def vcp_scan_is_current(self) -> bool:
        """Whether the VCP scan has actually run through the most recently
        completed trading day — False right after the feature's been freshly
        (re)enabled and daily-close hasn't caught up yet (or the writer
        instance has never run it at all), in which case an empty
        get_recent_vcp_candidates() result means "hasn't scanned that far
        back yet", not "scanned every day in the window and found nothing".
        Callers use this to pick between those two different empty-state
        messages — it doesn't gate anything itself."""
        latest_settled = self._settled_trading_dates()
        if not latest_settled:
            return False
        return self._sync_state_is_current(self.market_cache.get_sync_state("vcp_candidates"), latest_settled[-1])

    def compute_screener_candidates(self, strategy_key: str, trade_date: str, *, refresh: bool = False) -> dict:
        """Generic scan-and-persist for any registered LOCAL screener strategy
        (see screener_strategies.SCREENER_STRATEGIES) — same read-only/
        already-scanned contract as compute_vcp_candidates, just parameterized
        by strategy_key instead of being VCP's own dedicated method. A day can
        legitimately have zero matches, so sync_state's own last_covered_date
        (not an empty result) is what actually marks a day as scanned."""
        dataset = f"screener_{strategy_key}"
        state = self.market_cache.get_sync_state(dataset)
        already_scanned = self._sync_state_is_current(state, trade_date)
        if self.market_cache.read_only:
            return {"available": already_scanned, "results": self.market_cache.get_screener_candidates(strategy_key, trade_date)}
        if not refresh and already_scanned:
            return {"available": True, "results": self.market_cache.get_screener_candidates(strategy_key, trade_date)}
        strategy = SCREENER_STRATEGIES[strategy_key]
        candidates = strategy["scan"](self.market_cache, trade_date)
        self.market_cache.replace_screener_candidates(strategy_key, trade_date, candidates)
        self.market_cache.record_sync(
            dataset=dataset, last_covered_date=trade_date, row_count=len(candidates), status="ok",
        )
        self._recent_screener_cache = {
            key: value for key, value in self._recent_screener_cache.items() if key[0] != strategy_key
        }
        return {"available": True, "results": self.market_cache.get_screener_candidates(strategy_key, trade_date)}

    def get_recent_screener_candidates(self, strategy_key: str, *, days: int = 10) -> list[dict]:
        """Generic version of get_recent_vcp_candidates' own "merge the last N
        settled days, dedupe by ticker, track hit_count/last_seen/is_stale"
        logic — shared by every strategy in SCREENER_STRATEGIES so a future
        fix to this merge rule only ever needs to happen once."""
        window = self._settled_trading_dates()[-days:]
        cache_key = (strategy_key, window[-1], days) if window else None
        if cache_key and cache_key in self._recent_screener_cache:
            return self._recent_screener_cache[cache_key]
        merged: dict[str, dict] = {}
        for date_text in window:
            try:
                items = self.market_cache.get_screener_candidates(strategy_key, date_text)
            except Exception:
                continue
            for item in items:
                ticker = item.get("ticker")
                if not ticker:
                    continue
                existing = merged.get(ticker)
                hit_count = existing["hit_count"] + 1 if existing else 1
                first_seen = existing["first_seen"] if existing else date_text
                merged[ticker] = {**item, "hit_count": hit_count, "first_seen": first_seen, "last_seen": date_text}
        recent_dates = set(window[-2:])
        for row in merged.values():
            row["is_stale"] = row["last_seen"] not in recent_dates
        result = sorted(merged.values(), key=lambda row: (row["last_seen"], row["hit_count"]), reverse=True)
        if cache_key:
            self._recent_screener_cache[cache_key] = result
        return result

    def screener_scan_is_current(self, strategy_key: str) -> bool:
        """Same "hasn't scanned that far back yet vs genuinely found nothing"
        distinction as vcp_scan_is_current, generalized across every
        registered local screener strategy."""
        latest_settled = self._settled_trading_dates()
        if not latest_settled:
            return False
        return self._sync_state_is_current(self.market_cache.get_sync_state(f"screener_{strategy_key}"), latest_settled[-1])

    def compute_vcp_backtest_report(self, *, lookback_days: int = 250) -> dict:
        """Reconstructs every daily_vcp_candidates row over the last
        lookback_days trading days into per-stock episodes (see
        vcp_backtest.build_episodes) and measures what price actually did
        afterward for each one (vcp_backtest.compute_episode_outcome).

        A plain read-and-compute, on demand — nothing here is persisted.
        This is a research question ("did this pattern actually work
        historically"), not a daily-close metric or something the app reads
        on every page load, so it doesn't need a table or a background job:
        the answer is a pure function of daily_vcp_candidates + daily_bars,
        both already sitting in the shared cache, and recomputing the whole
        thing takes under a minute. Meant to be called from
        scripts/vcp_backtest_report.py, not from the web app. Requires the
        daily_vcp_candidates history to already cover the requested window —
        it does NOT itself backfill missing scan days."""
        trading_dates = self._settled_trading_dates()[-lookback_days:]
        if not trading_dates:
            empty_summary = vcp_backtest.summarize_outcomes([])
            return {
                "episodes": [], "summary": empty_summary, "summary_stopped": empty_summary,
                "summary_by_legs": vcp_backtest.summarize_by_leg_count([]),
                "stock_count": 0, "trading_dates": [],
            }
        date_index = {d: i for i, d in enumerate(trading_dates)}

        by_stock: dict[str, list[dict]] = {}
        for trade_date in trading_dates:
            for row in self.market_cache.get_vcp_candidates(trade_date):
                row["trade_date"] = trade_date
                by_stock.setdefault(row["thscode"], []).append(row)

        end_date = datetime.now(SHANGHAI).strftime("%Y-%m-%d")
        episodes_out: list[dict] = []
        for thscode, rows in by_stock.items():
            rows.sort(key=lambda r: r["trade_date"])
            for row in rows:
                row["trading_day_index"] = date_index.get(row["trade_date"])
            rows = [row for row in rows if row["trading_day_index"] is not None]
            if not rows:
                continue
            episodes = vcp_backtest.build_episodes(rows)
            if not episodes:
                continue
            price_rows = self._local_daily_history(thscode, start_date=episodes[0]["first_seen"], end_date=end_date)
            ticker, name = rows[-1]["ticker"], rows[-1]["name"]
            for episode in episodes:
                outcome = vcp_backtest.compute_episode_outcome(episode, price_rows, trading_dates, date_index)
                if outcome is None:
                    continue
                episodes_out.append({"thscode": thscode, "ticker": ticker, "name": name, **episode, **outcome})

        episodes_out.sort(key=lambda episode: episode["first_seen"], reverse=True)
        return {
            "episodes": episodes_out,
            "summary": vcp_backtest.summarize_outcomes(episodes_out),
            "summary_stopped": vcp_backtest.summarize_outcomes(episodes_out, returns_field="returns_stopped"),
            "summary_by_legs": vcp_backtest.summarize_by_leg_count(episodes_out),
            "stock_count": len(by_stock),
            "trading_dates": trading_dates,
        }

    @staticmethod
    def _infer_thscode(ticker: str) -> str:
        if ticker.startswith(("6", "68")):
            return f"{ticker}.SH"
        if ticker.startswith(("0", "3")):
            return f"{ticker}.SZ"
        return f"{ticker}.BJ"

    @staticmethod
    def _stock_ma_state(row: dict) -> str:
        close = row.get("close")
        ma5, ma10, ma20, ma50 = (row.get("ma5"), row.get("ma10"), row.get("ma20"), row.get("ma50"))
        if close is None:
            return "数据不足"
        if all(value is not None for value in (ma5, ma10, ma20)) and close > ma5 > ma10 > ma20:
            return "多头排列"
        if all(value is not None for value in (ma5, ma10, ma20)) and close < ma5 < ma10 < ma20:
            return "空头排列"
        if ma20 is not None and close >= ma20:
            return "20日线上"
        if ma20 is not None:
            return "20日线下"
        return "数据不足"

    def _refresh_ladder(self) -> dict:
        """Fetch the live 连板天梯 and write each date it covers into
        daily_limit_up_ladder_members (see MarketCacheStore.
        replace_ladder_for_date — per-date DELETE+INSERT, so a narrower
        response than what's already stored simply never touches the dates
        it doesn't mention). A read-only instance never calls the provider
        at all — same "only the designated writer syncs shared data" rule
        every other market_cache-backed dataset already follows (see
        _load_pool_for_date)."""
        if not self.market_cache.read_only:
            result = self._provider().get_limit_up_ladder()
            source_timestamp = result.get("timestamp")
            for item in result.get("items", []) or []:
                date_text = item.get("date")
                if date_text:
                    self.market_cache.replace_ladder_for_date(
                        date_text, item.get("boards", {}) or {}, source_timestamp=source_timestamp,
                    )
        items, timestamp = self.market_cache.get_ladder_window(days=LADDER_WINDOW_DAYS)
        return {"data": {"timestamp": timestamp, "item": items}}

    def _refresh_calendar(self) -> list[str]:
        """Same read-only guard as _refresh_ladder. upsert_trading_calendar
        never deletes a row (see trading_calendar's table comment), so a
        narrower response can only ever add dates, never lose ones already
        confirmed."""
        if not self.market_cache.read_only:
            dates = self._provider().get_trading_calendar()
            self.market_cache.upsert_trading_calendar(dates)
        return self.market_cache.get_trading_calendar_dates()

    def _load_calendar_dates(self, refresh: bool = False) -> tuple[list[str], str | None]:
        now = datetime.now(SHANGHAI)
        can_retry = not self._calendar_retry_after or now >= self._calendar_retry_after
        if (refresh or not self.market_cache.has_trading_calendar()) and can_retry:
            try:
                dates = self._refresh_calendar()
                self._calendar_retry_after = None
                return dates, None
            except Exception as exc:
                self._calendar_retry_after = now.replace(microsecond=0) + timedelta(minutes=15)
                return self.market_cache.get_trading_calendar_dates(), str(exc)
        return self.market_cache.get_trading_calendar_dates(), None

    def _cached_known_holidays(self) -> dict:
        if self._known_holidays_cache is None:
            self._known_holidays_cache = self.emotion_store.get_known_holidays()
        return self._known_holidays_cache

    def sync_known_holidays(self) -> dict:
        """Apply the bundled holiday reference schedule into the project DB.

        Not a live fetch — see cn_market_holidays.py's docstring for why no
        upstream endpoint can supply this. This just (re-)applies whatever
        schedule currently ships with the app; triggered from Settings."""
        now = datetime.now(SHANGHAI)
        count = self.emotion_store.sync_known_holidays(KNOWN_HOLIDAYS, synced_at=now)
        self._known_holidays_cache = None
        return self._cached_known_holidays() | {"just_synced": count}

    def ensure_known_holidays_current(self) -> bool:
        """Apply the bundled schedule when this instance's own holiday table
        is empty or stops before the bundled one does (run at startup), so a
        new year shipped in cn_market_holidays.py reaches every instance with
        the deploy instead of waiting for someone to paste it into Settings.
        A table that already reaches as far or further, e.g. a newer year
        imported by hand, is left alone. Returns True when it applied."""
        current = self.emotion_store.get_known_holidays().get("max_known_date")
        if current and current >= MAX_KNOWN_DATE:
            return False
        self.sync_known_holidays()
        return True

    def import_known_holidays(self, text: str) -> dict:
        """Replace the known-holiday table with a manually pasted list —
        the escape hatch for whenever the bundled schedule hasn't been
        updated yet. See cn_market_holidays.parse_holiday_text for format."""
        entries = parse_holiday_text(text)
        now = datetime.now(SHANGHAI)
        count = self.emotion_store.sync_known_holidays(entries, synced_at=now)
        self._known_holidays_cache = None
        return self._cached_known_holidays() | {"just_synced": count}

    def get_holiday_coverage(self) -> dict:
        return self._cached_known_holidays()

    def next_trading_weekday(self, date_text: str) -> str:
        """Weekend- and known-holiday-aware "day after", for computing the
        next trading session beyond what the (backward-only) official
        calendar covers. Falls back to a weekend-only guess past whatever
        the known-holiday table currently covers — see get_holiday_coverage
        for whether that's actually the case for a given date."""
        holidays = self._cached_known_holidays()["dates"]
        candidate = datetime.strptime(date_text, "%Y-%m-%d").date() + timedelta(days=1)
        while candidate.weekday() >= 5 or candidate.isoformat() in holidays:
            candidate += timedelta(days=1)
        return candidate.isoformat()

    def previous_trading_weekday(self, date_text: str) -> str:
        holidays = self._cached_known_holidays()["dates"]
        candidate = datetime.strptime(date_text, "%Y-%m-%d").date() - timedelta(days=1)
        while candidate.weekday() >= 5 or candidate.isoformat() in holidays:
            candidate -= timedelta(days=1)
        return candidate.isoformat()

    def is_trading_weekday(self, date_text: str) -> bool:
        """Weekend- and known-holiday-aware single-date check, for the same
        beyond-the-official-calendar fallback situations as the two above."""
        candidate = datetime.strptime(date_text, "%Y-%m-%d").date()
        if candidate.weekday() >= 5:
            return False
        return date_text not in self._cached_known_holidays()["dates"]

    def _market_session(
        self,
        known_dates: list[str],
        refresh_calendar: bool = False,
        now: datetime | None = None,
    ) -> tuple[dict, str | None]:
        now = now or datetime.now(SHANGHAI)
        today = now.strftime("%Y-%m-%d")
        calendar_dates, calendar_error = self._load_calendar_dates(refresh=refresh_calendar)
        # The cache is only ever refreshed by daily-close (see DailyCloseRunner)
        # or an explicit refresh — if today is past the newest date the cache
        # actually covers, the cache simply hasn't caught up yet (a fresh
        # deploy/migration before today's first daily-close run is the common
        # case), and "today not in calendar_dates" would otherwise be misread
        # as "today is a holiday" instead of "we don't know yet". Only trust
        # the official list's absence of today when the cache actually extends
        # to or past today; otherwise use the same weekday/known-holiday
        # fallback already used when there's no calendar data at all.
        if calendar_dates and today <= max(calendar_dates):
            is_trading_day = today in calendar_dates
            calendar_source = "official"
        else:
            is_trading_day = today in known_dates or self.is_trading_weekday(today)
            calendar_source = "weekday_fallback"

        current = now.time().replace(tzinfo=None)
        if not is_trading_day:
            phase, label, live, final = "closed", "休市日", False, True
        elif current < time(9, 15):
            phase, label, live, final = "pre_market", "盘前待开盘", False, False
        elif current < time(9, 30):
            phase, label, live, final = "auction", "集合竞价", True, False
        elif current < time(11, 30):
            phase, label, live, final = "morning", "上午盘中", True, False
        elif current < time(13, 0):
            phase, label, live, final = "midday", "午间休市", True, False
        elif current < time(15, 0):
            phase, label, live, final = "afternoon", "下午盘中", True, False
        elif current < time(15, 10):
            phase, label, live, final = "closing", "收盘整理", True, False
        else:
            phase, label, live, final = "post_market", "收盘定稿", False, True

        completed = sorted({d for d in [*calendar_dates, *known_dates] if d < today}, reverse=True)
        return {
            "now": now,
            "today": today,
            "is_trading_day": is_trading_day,
            "calendar_source": calendar_source,
            "phase": phase,
            "label": label,
            "is_live": live,
            "is_final": final,
            "previous_trade_date": completed[0] if completed else (known_dates[0] if known_dates else None),
        }, calendar_error

    @staticmethod
    def _default_dashboard_date(session: dict, available_dates: list[str]) -> str | None:
        if session.get("is_trading_day") and session.get("today") in available_dates:
            return str(session["today"])
        return available_dates[0] if available_dates else None

    def _pool_envelope(self, date_text: str) -> dict:
        items, timestamp = self.market_cache.get_limit_up_pool(date_text)
        return {"data": {"item": items, "timestamp": timestamp}}

    def _refresh_pool(self, date_text: str) -> dict:
        # get_limit_up_pool is a today-only capability: asked for a date whose
        # session hasn't opened yet, it falls back to the last completed
        # session's pool instead of an empty result — silently trusting that
        # and writing it under date_text would mislabel yesterday's pool as
        # today's (observed in practice: a pre-market request for tomorrow's
        # date came back with today's real 09:xx limit-up rows attached).
        now = datetime.now(SHANGHAI)
        today = now.strftime("%Y-%m-%d")
        if date_text > today:
            raise MarketDataError(f"{date_text} 是未来交易日，涨停池尚不存在，拒绝写入")
        if date_text == today and now.time().replace(tzinfo=None) < time(9, 15):
            raise MarketDataError(f"{date_text} 尚未开盘（9:15 前无涨停数据），拒绝写入涨停池缓存")
        result = self._provider().get_limit_up_pool(
            date_text, size=200, sort_field="continue_day_cnt", sort_dir="desc",
        )
        self.market_cache.replace_limit_up_pool(
            date_text, result.get("items", []), source_timestamp=result.get("timestamp"),
        )
        self._recent_limit_up_pool_cache.clear()
        self._limit_up_pool_by_date_cache.pop(date_text, None)
        return self._pool_envelope(date_text)

    def _load_pool_for_date(self, date_text: str, refresh: bool = False) -> dict:
        # Same read-only rule as _load_symbol_map: a read-only instance never
        # calls _refresh_pool (it writes market_cache) — the dashboard's own
        # "刷新" button and daily-close's get_dashboard(refresh=True) both
        # funnel through here, so this is the one place that has to hold the
        # line for both of them. Whatever the writer instance last synced is
        # used as-is, even if empty/stale.
        if self.market_cache.read_only:
            return self._pool_envelope(date_text)
        if not refresh and self.market_cache.has_limit_up_pool(date_text):
            return self._pool_envelope(date_text)
        pool = self._refresh_pool(date_text)
        # 涨停统计 (连板晋级率, official 炸板率) belongs to the same day's
        # pool: whenever the pool itself is (re)fetched — the first intraday
        # visit as much as 刷新 — fetch it too, or that day's pulse shows a
        # pool with no 晋级率 until daily-close catches up.
        try:
            self.compute_limit_up_statistics(date_text, refresh=True)
        except Exception:
            pass  # supplementary — the pool is still good without it
        return pool

    @staticmethod
    def _empty_pool(date_text: str) -> dict:
        return {"ok": True, "data": {"item": [], "timestamp": None, "trade_date": date_text}}

    def _load_envelopes(self, requested_date: str | None, refresh: bool):
        errors: list[str] = []
        source = "本地真实数据缓存"

        ladder = None
        if refresh:
            try:
                ladder = self._refresh_ladder()
                source = "同花顺金融数据 API（实时刷新）"
            except Exception as exc:  # keep the last valid view usable
                errors.append(str(exc))
        if ladder is None:
            items, timestamp = self.market_cache.get_ladder_window(days=LADDER_WINDOW_DAYS)
            ladder = {"data": {"timestamp": timestamp, "item": items}}
        if not ladder["data"]["item"]:
            raise MarketDataError("没有可用的连板天梯数据，请先点击刷新数据")

        ladder_items = ladder["data"]["item"]
        ladder_dates = [item.get("date") for item in ladder_items if item.get("date")]
        session, calendar_error = self._market_session(ladder_dates, refresh_calendar=refresh)
        if calendar_error:
            errors.append(f"交易日历：{calendar_error}；当前按工作日规则降级判断")

        available_dates = list(dict.fromkeys(ladder_dates))
        if session["is_trading_day"] and session["today"] not in available_dates:
            available_dates.insert(0, session["today"])
        default_date = self._default_dashboard_date(session, available_dates)
        selected_date = requested_date if requested_date in available_dates else default_date
        if not selected_date:
            raise MarketDataError("连板天梯没有返回有效交易日期")

        pool = None
        is_current_session = selected_date == session["today"] and session["is_trading_day"]
        pre_market_without_pool = (
            is_current_session and session["phase"] == "pre_market"
            and not self.market_cache.has_limit_up_pool(selected_date)
        )
        if pre_market_without_pool:
            pool = self._empty_pool(selected_date)
        try:
            if pool is None:
                should_refresh = refresh or (is_current_session and not self.market_cache.has_limit_up_pool(selected_date))
                pool = self._load_pool_for_date(selected_date, refresh=should_refresh)
            if refresh and pool.get("data", {}).get("item"):
                source = "同花顺金融数据 API（实时刷新）"
        except Exception as exc:
            errors.append(str(exc))
            if self.market_cache.has_limit_up_pool(selected_date):
                pool = self._pool_envelope(selected_date)
            elif is_current_session:
                pool = self._empty_pool(selected_date)
        if pool is None:
            raise MarketDataError("没有可用的涨停池数据，请先点击刷新数据")

        return pool, ladder, selected_date, available_dates, source, errors, session

    @staticmethod
    def _normalize_snapshot_item(item: dict) -> dict:
        return {
            "thscode": item.get("thscode"), "ticker": item.get("ticker"),
            "last_price": item.get("last_price"), "prev_price": item.get("prev_price"),
            "open_price": item.get("open"), "high_price": item.get("high"), "low_price": item.get("low"),
            "volume": item.get("volume"), "amount": item.get("amount"),
            "price_change_ratio_pct": item.get("change_pct"),
        }

    def _fetch_full_snapshot(self) -> tuple[list[dict], int | None]:
        rows: list[dict] = []
        source_timestamp = None
        # The whole market is ~5,561 tickers as of 2026-08 -- one page at this
        # size covers it in a single request instead of ~6 sequential ones
        # (measured ~4x faster end to end). Comfortably above today's count
        # with room for new listings; if the market ever grows past this,
        # the loop below still pages automatically, just slower that day.
        limit = 6800
        offset = 0
        expected_total = None
        while True:
            page_result = self._provider().get_snapshot(limit=limit, offset=offset)
            page = page_result.get("items", []) or []
            if source_timestamp is None:
                source_timestamp = page_result.get("timestamp")
                expected_total = int(page_result.get("total") or 0) or None
            rows.extend(self._normalize_snapshot_item(item) for item in page)
            offset += len(page)
            if not page or len(page) < limit or (expected_total is not None and offset >= expected_total):
                break
            if offset > 20_000:
                raise MarketDataError("全市场快照分页数量异常，已停止采集")
        if expected_total is not None and len(rows) != expected_total:
            raise MarketDataError(f"全市场快照不完整：期望 {expected_total} 条，实际 {len(rows)} 条")
        return rows, source_timestamp

    def _fetch_snapshot_for(self, thscodes: list[str]) -> tuple[list[dict], int | None]:
        """Same normalized row shape as _fetch_full_snapshot, but a single
        targeted request for just the given symbols — used for an
        individual stock's own quote page (see get_stock_research_market's
        history_ticker path), where pulling the whole market's snapshot
        along with it would be pure waste. No pagination: this is always a
        short, explicit list of codes, never "give me everything"."""
        page_result = self._provider().get_snapshot(thscodes=thscodes)
        items = page_result.get("items", []) or []
        rows = [self._normalize_snapshot_item(item) for item in items]
        return rows, page_result.get("timestamp")

    def _load_symbol_map(self) -> dict[str, dict]:
        # A read-only instance (see MarketCacheStore.read_only) relies
        # entirely on the designated writer instance for this — it must
        # never attempt the refetch-and-write below itself, no matter how
        # stale the local state looks, since that write would fail against
        # a read-only connection (and, if it somehow succeeded, would be a
        # second writer contending with the real one).
        if not self.market_cache.read_only:
            state = self.market_cache.get_sync_state("symbols")
            stale = (
                state is None
                or state["last_synced_at"].astimezone(SHANGHAI).date() < datetime.now(SHANGHAI).date()
            )
            if stale:
                # Delegates to MarketSyncRunner.sync_symbols() — the exact
                # code daily-close itself runs — instead of re-implementing
                # "fetch, compute is_st/pinyin_initials, upsert" a second
                # time here. Two independent copies of that logic is exactly
                # what let daily-close silently wipe pinyin_initials back to
                # NULL for every symbol: this function's own copy computed
                # it correctly, the other one (added later, never updated to
                # match) didn't, and whichever ran last each day won. Local
                # import: market_sync.py imports _pinyin_initials from this
                # module, so a module-level import here would be circular.
                from .market_sync import MarketSyncRunner
                MarketSyncRunner(self._provider(), self.market_cache).sync_symbols()
        return self.market_cache.get_symbol_map()

    def _cached_symbol_map(self) -> dict[str, dict]:
        """Read the last complete catalog without triggering a remote refresh."""
        try:
            return self.market_cache.get_symbol_map()
        except Exception:
            return {}

    def _current_st_codes_sql(self) -> str:
        """Return SQL literals for current ST names when the market DB omits symbol names."""
        codes = sorted(
            code
            for code, item in self._cached_symbol_map().items()
            if item.get("is_st") and re.fullmatch(r"\d{6}\.(?:SH|SZ|BJ)", code)
        )
        return ", ".join(f"'{code}'" for code in codes) or "NULL"

    def validate_cached_stock_identity(self, ticker: str, stock_name: str) -> dict | None:
        """Reject a known ticker/name mismatch using the last complete local catalog."""
        ticker = re.sub(r"\D", "", str(ticker or ""))
        entered_name = re.sub(r"\s+", "", str(stock_name or ""))
        symbols = list(self._cached_symbol_map().values())
        by_ticker = next((item for item in symbols if str(item.get("ticker") or "") == ticker), None)
        if not by_ticker:
            return None
        canonical_name = re.sub(r"\s+", "", str(by_ticker.get("name") or ""))
        if entered_name == canonical_name:
            return by_ticker
        by_name = next(
            (item for item in symbols if re.sub(r"\s+", "", str(item.get("name") or "")) == entered_name),
            None,
        )
        if by_name:
            raise ValueError(
                f"股票代码与名称不一致：{stock_name} 的代码是 {by_name.get('ticker')}，"
                f"{ticker} 对应 {by_ticker.get('name')}"
            )
        raise ValueError(f"股票代码与名称不一致：{ticker} 当前对应 {by_ticker.get('name')}")

    def resolve_symbol(self, ticker: str) -> dict | None:
        """Look up any A-share ticker in the full local catalog, independent of
        whether it's in the user's tracking pool — powers the standalone quote page."""
        clean = re.sub(r"\D", "", str(ticker or ""))
        if len(clean) != 6:
            return None
        return next(
            (item for item in self._cached_symbol_map().values() if str(item.get("ticker") or "") == clean),
            None,
        )

    def search_local_symbols(self, query: str, *, limit: int = 8) -> list[dict]:
        """Fast local typeahead over the full market catalog: ticker-prefix
        matches first, then name substring matches, then 拼音首字母 (pinyin
        initials — "gzmt" -> 贵州茅台) prefix matches. Most A-share terminals
        support initials search and it's often faster to type than the
        actual characters, so skipping it would be a real gap. pinyin_initials
        is precomputed once per symbol at sync time (see _load_symbol_map),
        not recomputed here — this whole function is a handful of in-memory
        scans, no remote call in any of the three passes."""
        needle = re.sub(r"\s+", "", str(query or "")).upper()
        if not needle:
            return []
        symbols = list(self._cached_symbol_map().values())
        matched_codes: set[str] = set()

        def take(predicate) -> list[dict]:
            matches = []
            for item in symbols:
                code = str(item.get("thscode") or "")
                if code in matched_codes or not predicate(item):
                    continue
                matched_codes.add(code)
                matches.append(item)
            return matches

        by_ticker_prefix = take(lambda item: str(item.get("ticker") or "").startswith(needle))
        by_name = take(lambda item: needle in re.sub(r"\s+", "", str(item.get("name") or "")).upper())
        by_pinyin = take(lambda item: str(item.get("pinyin_initials") or "").startswith(needle))
        results = (by_ticker_prefix + by_name + by_pinyin)[:limit]
        return [
            {"ticker": item.get("ticker"), "name": item.get("name"), "thscode": item.get("thscode")}
            for item in results
        ]

    def _load_trading_day_numbers(self, trade_date: str) -> dict[str, int]:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", trade_date):
            raise MarketDataError("交易日期格式无效")
        rows = self.market_cache.run_readonly_sql(f"""
SELECT thscode, COUNT(*) AS day_count, CAST(MAX(date) AS VARCHAR) AS last_date
FROM v_daily
WHERE date <= DATE '{trade_date}'
GROUP BY thscode
""".strip())
        result: dict[str, int] = {}
        for row in rows:
            code = row.get("thscode")
            if not code:
                continue
            count = int(row.get("day_count") or 0)
            if row.get("last_date") and str(row["last_date"]) < trade_date:
                count += 1
            result[str(code)] = count
        return result

    @staticmethod
    def _snapshot_limit_counts(
        rows: list[dict], symbol_map: dict[str, dict], trading_day_numbers: dict[str, int]
    ) -> dict:
        cent = Decimal("0.01")
        tolerance = Decimal("0.08")

        def price(value) -> Decimal | None:
            if value is None or value == "":
                return None
            try:
                return Decimal(str(value)).quantize(cent, rounding=ROUND_HALF_UP)
            except Exception:
                return None

        broken_count = 0
        limit_down_count = 0
        for row in rows:
            code = str(row.get("thscode") or "")
            ticker = str(row.get("ticker") or code.split(".", 1)[0])
            if not code or trading_day_numbers.get(code, 0) <= 5:
                continue
            previous = price(row.get("prev_price"))
            last = price(row.get("last_price"))
            high = price(row.get("high_price"))
            if previous is None or previous <= 0 or last is None:
                continue
            name = str(symbol_map.get(code, {}).get("name") or "")
            if code.endswith(".BJ"):
                limit = Decimal("0.30")
            elif ticker.startswith(("300", "301", "688")):
                limit = Decimal("0.20")
            elif "ST" in name.upper():
                limit = Decimal("0.05")
            else:
                limit = Decimal("0.10")

            official_pct = row.get("price_change_ratio_pct")
            official_pct = Decimal(str(official_pct)) if official_pct is not None else None
            high_pct = (high / previous - 1) * 100 if high is not None else None

            # 名称状态在收盘后可能已预告次日变更；若官方价格明确走出 10%，
            # 用快照当日的实际涨跌停幅度覆盖当前目录中的 ST 名称。
            if limit == Decimal("0.05"):
                ten_upper = (previous * Decimal("1.10")).quantize(cent, rounding=ROUND_HALF_UP)
                ten_lower = (previous * Decimal("0.90")).quantize(cent, rounding=ROUND_HALF_UP)
                touched_ten = (
                    high == ten_upper
                    and high_pct is not None
                    and abs(high_pct - Decimal("10")) <= tolerance
                )
                closed_ten_down = (
                    last == ten_lower
                    and official_pct is not None
                    and abs(official_pct + Decimal("10")) <= tolerance
                )
                if touched_ten or closed_ten_down:
                    limit = Decimal("0.10")

            upper = (previous * (1 + limit)).quantize(cent, rounding=ROUND_HALF_UP)
            lower = (previous * (1 - limit)).quantize(cent, rounding=ROUND_HALF_UP)
            expected_pct = limit * 100
            if (
                high == upper
                and high_pct is not None
                and abs(high_pct - expected_pct) <= tolerance
                and last < upper
            ):
                broken_count += 1
            if (
                last == lower
                and official_pct is not None
                and abs(official_pct + expected_pct) <= tolerance
            ):
                limit_down_count += 1
        return {
            "broken_count": broken_count,
            "limit_down_count": limit_down_count,
            "note": (
                "红绿平盘来自同花顺全市场快照；触板未封（OHLC 估算）和跌停按同一快照的昨收、最高、"
                "现价、官方涨跌幅及当日标的状态计算并固化"
            ),
        }

    def _current_snapshot_breadth(self, session: dict, refresh: bool) -> tuple[dict | None, str | None]:
        if not session["is_trading_day"] or session["phase"] == "pre_market":
            return None, None
        trade_date = session["today"]
        now = session["now"]

        # 盘中数据只用于当前页面展示，不进入正式历史库。The live snapshot rows
        # themselves come from the shared cache (see _get_live_snapshot) —
        # this function's own contribution is just the aggregation on top,
        # which is cheap enough to redo every call rather than caching its
        # own copy of the result.
        if not session["is_final"]:
            try:
                rows, _ = self._get_live_snapshot(trade_date, refresh=refresh)
                symbol_map = self._load_symbol_map()
                trading_day_numbers = self._load_trading_day_numbers(trade_date)
                derived_counts = self._snapshot_limit_counts(rows, symbol_map, trading_day_numbers)
                breadth = self.market_cache.summarize_snapshot(rows)
                breadth.update(
                    {
                        "captured_at": now,
                        "source_type": "ths_snapshot_live_ephemeral",
                        "quality_status": "official_snapshot_live",
                        "is_final": False,
                        "unknown_first_day_count": 0,
                        "broken_count": derived_counts["broken_count"],
                        "limit_down_count": derived_counts["limit_down_count"],
                        "note": "盘中临时快照，仅用于当前页面展示，不写入 DuckDB",
                    }
                )
                return breadth, None
            except Exception as exc:
                return None, str(exc)

        # 收盘后只允许生成一次正式定稿；并发刷新和重复刷新都不会重复写入。
        with self._snapshot_lock:
            latest = self.market_cache.latest_capture(trade_date)
            if (
                latest
                and latest["is_final"]
                and str(latest.get("source_type") or "").startswith("ths_snapshot")
            ):
                return None, None
            if self.market_cache.read_only:
                # A read-only instance (see MarketCacheStore.read_only) can
                # never capture this itself — the writer instance is the only
                # one that ever calls the live snapshot API for this purpose,
                # so there's nothing to try here. Not an error: the regular
                # breadth read path picks up the writer's own capture once it
                # exists, same as the "already captured" branch above.
                return None, None
            try:
                rows, source_timestamp = self._fetch_full_snapshot()
                symbol_map = self._load_symbol_map()
                trading_day_numbers = self._load_trading_day_numbers(trade_date)
                derived_counts = self._snapshot_limit_counts(rows, symbol_map, trading_day_numbers)
                self.market_cache.save_snapshot(
                    trade_date=trade_date,
                    captured_at=now,
                    rows=rows,
                    market_phase=session["phase"],
                    source_timestamp=source_timestamp,
                    is_final=True,
                    derived_counts=derived_counts,
                )
                self._breadth_cache.clear()
                self._live_snapshot_raw_cache.pop(trade_date, None)
                return None, None
            except Exception as exc:
                return None, str(exc)

    def compute_daily_breadth_facts(self, trade_date: str) -> int:
        """Called once by daily_close for each newly-settled trading day:
        extend daily_stock_breadth_facts by exactly one day per ticker,
        using only that ticker's own most recent stored row plus today's raw
        bar and any adjustment event landing on this exact date -- never a
        full-market/full-history rebuild. See the table's own comment in
        market_cache_store._initialize for why this replaces the old
        per-request forward-adjustment reconstruction in _breadth_for_dates.

        Same math as the old reconstruction SQL, just incremental:
        - qfq_close for the new row is always today's raw close (forward
          adjustment anchors to the latest price -- the newest row is never
          itself adjusted).
        - reference_price/the qfq rescale factor both come from the same
          (prior_close, dividend, bonus, rights) terms the old SQL used;
          reference_price = prior_close * factor by construction.
        - A ticker with no prior row (new listing, or a gap) falls back to
          a single-ticker lookup instead of the bulk "yesterday" map, since
          the bulk map assumes every actively-listed ticker got a row the
          immediately preceding trading day.
        """
        bars = self.market_cache.run_readonly_sql(
            f"""
            SELECT thscode, open, high, low, close
            FROM daily_bars WHERE trade_date = DATE '{trade_date}'
            """
        )
        if not bars:
            return 0
        events = self.market_cache.run_readonly_sql(
            f"""
            SELECT thscode,
                   SUM(COALESCE(dividend_per_share, 0)) AS dividend,
                   SUM(COALESCE(per_share_bonus, 0)) AS bonus,
                   SUM(COALESCE(allotment_ratio, 0)) AS rights_ratio,
                   SUM(COALESCE(allotment_ratio, 0) * COALESCE(allotment_price, 0)) AS rights_money
            FROM adjustment_factors WHERE ex_date = DATE '{trade_date}'
            GROUP BY thscode
            """
        )
        events_by_ticker = {row["thscode"]: row for row in events}
        prior_rows = self.market_cache.run_readonly_sql(
            f"""
            SELECT thscode, close, qfq_close, trading_day_no
            FROM daily_stock_breadth_facts
            WHERE trade_date = (
                SELECT MAX(trade_date) FROM daily_stock_breadth_facts WHERE trade_date < DATE '{trade_date}'
            )
            """
        )
        prior_by_ticker = {row["thscode"]: row for row in prior_rows}

        rows_to_upsert = []
        for bar in bars:
            thscode = bar["thscode"]
            prior = prior_by_ticker.get(thscode)
            if prior is None:
                prior = self.market_cache.get_latest_breadth_fact(thscode, trade_date)
            prior_close = prior["close"] if prior else None
            prior_qfq_close = prior["qfq_close"] if prior else None
            trading_day_no = (prior["trading_day_no"] + 1) if prior else 1

            event = events_by_ticker.get(thscode)
            if event and prior_close is not None:
                dividend = event["dividend"] or 0
                bonus = event["bonus"] or 0
                rights_ratio = event["rights_ratio"] or 0
                rights_money = event["rights_money"] or 0
                denom = 1 + bonus + rights_ratio
                if denom:
                    reference_price = round((prior_close - dividend + rights_money) / denom, 2)
                    factor = (prior_close - dividend + rights_money) / (prior_close * denom) if prior_close else None
                    if factor and factor > 0:
                        self.market_cache.rescale_breadth_facts_qfq(thscode, trade_date, factor)
                        if prior_qfq_close is not None:
                            prior_qfq_close = prior_qfq_close * factor
                else:
                    reference_price = None
            else:
                reference_price = round(prior_close, 2) if prior_close is not None else None

            rows_to_upsert.append({
                "thscode": thscode, "trade_date": trade_date,
                "open": bar["open"], "high": bar["high"], "low": bar["low"], "close": bar["close"],
                "qfq_close": bar["close"], "qfq_prior_close": prior_qfq_close,
                "reference_price": reference_price, "trading_day_no": trading_day_no,
            })
        return self.market_cache.upsert_breadth_facts(rows_to_upsert)

    def _breadth_facts_aggregate(self, dates: list[str]) -> dict[str, dict]:
        """Group daily_stock_breadth_facts by date into the same shape the
        old full-market reconstruction SQL produced -- a plain filter +
        GROUP BY over already-computed per-ticker rows, not a window
        function over the whole market's whole history. limit_pct/ST status
        is still resolved at read time (not stored per row) so a stock's
        current ST status is applied the same way the old SQL always did,
        rather than freezing whatever its status happened to be the day the
        row was written."""
        if not dates:
            return {}
        date_literals = ", ".join(f"DATE '{value}'" for value in dates)
        current_st_codes = self._current_st_codes_sql()
        sql = f"""
WITH facts AS (
  SELECT f.*,
    CASE
      WHEN UPPER(COALESCE(s.name, '')) LIKE '%ST%' OR f.thscode IN ({current_st_codes}) THEN 5.0
      WHEN f.thscode LIKE '300%' OR f.thscode LIKE '301%' OR f.thscode LIKE '688%' THEN 20.0
      WHEN f.thscode LIKE '4%' OR f.thscode LIKE '8%' OR f.thscode LIKE '9%' THEN 30.0
      ELSE 10.0
    END AS limit_pct
  FROM daily_stock_breadth_facts f
  LEFT JOIN v_symbol s ON s.thscode = f.thscode
  WHERE f.trade_date IN ({date_literals})
)
SELECT
  CAST(trade_date AS VARCHAR) AS date,
  COUNT(*) AS total_count,
  SUM(CASE WHEN reference_price IS NOT NULL AND reference_price > 0 THEN 1 ELSE 0 END) AS tradable_total,
  SUM(CASE WHEN reference_price IS NOT NULL AND (
      (qfq_prior_close IS NOT NULL AND qfq_close > qfq_prior_close)
      OR (qfq_prior_close IS NULL AND close > reference_price)
    ) THEN 1 ELSE 0 END) AS up_count,
  SUM(CASE WHEN reference_price IS NOT NULL AND (
      (qfq_prior_close IS NOT NULL AND qfq_close < qfq_prior_close)
      OR (qfq_prior_close IS NULL AND close < reference_price)
    ) THEN 1 ELSE 0 END) AS down_count,
  SUM(CASE WHEN reference_price IS NOT NULL AND (
      (qfq_prior_close IS NOT NULL AND qfq_close = qfq_prior_close)
      OR (qfq_prior_close IS NULL AND close = reference_price)
    ) THEN 1 ELSE 0 END) AS flat_count,
  SUM(CASE WHEN reference_price IS NULL OR reference_price <= 0 THEN 1 ELSE 0 END) AS invalid_count,
  SUM(CASE WHEN trading_day_no = 1 AND reference_price IS NULL THEN 1 ELSE 0 END) AS unknown_first_day_count,
  SUM(CASE
    WHEN trading_day_no > 5 AND reference_price > 0
      AND ROUND(high, 2) = ROUND(reference_price * (1 + limit_pct / 100), 2)
      AND ABS((high / reference_price - 1) * 100 - limit_pct) <= 0.08
      AND close < ROUND(reference_price * (1 + limit_pct / 100), 2)
    THEN 1 ELSE 0 END) AS broken_count,
  SUM(CASE
    WHEN trading_day_no > 5 AND reference_price > 0
      AND close = ROUND(reference_price * (1 - limit_pct / 100), 2)
      AND ABS((close / reference_price - 1) * 100 + limit_pct) <= 0.08
    THEN 1 ELSE 0 END) AS limit_down_count
FROM facts
GROUP BY trade_date
ORDER BY trade_date
""".strip()
        rows = self.market_cache.run_readonly_sql(sql)
        result = {}
        for row in rows:
            date_text = str(row.get("date") or "")
            if not date_text:
                continue
            result[date_text] = {
                key: int(row.get(key) or 0)
                for key in (
                    "total_count", "tradable_total", "up_count", "down_count", "flat_count",
                    "invalid_count", "unknown_first_day_count", "broken_count", "limit_down_count",
                )
            }
            result[date_text].update({
                "source_type": "historical_reconstruction",
                "quality_status": "reconstructed",
                "is_final": True,
                "note": f"红绿平盘按前复权高精度序列重建；触板未封（OHLC 估算）和跌停按原始日线、参考价及除权事件重建；{BREADTH_ST_CATALOG_MARKER}",
            })
        return result

    def _breadth_reconstruct_from_history(self, dates: list[str]) -> dict[str, dict]:
        """The original on-demand path: forward-adjust the whole market's
        whole history via window functions over daily_bars/v_daily_qfq, then
        filter down to `dates` -- several seconds of work regardless of how
        many dates end up in that final filter (see the comment on
        _breadth_for_dates' fast-path check for why). _breadth_for_dates
        only calls this for dates daily_stock_breadth_facts doesn't cover
        yet; kept as its own method (rather than inlined) so it stays
        callable on its own -- in particular, so a backfill's own
        validation step can compare _breadth_facts_aggregate's output
        against this SAME independent computation, not against
        _breadth_for_dates' current preference for one path or the other."""
        if not dates:
            return {}
        end = max(dates)
        date_literals = ", ".join(f"DATE '{value}'" for value in dates)
        current_st_codes = self._current_st_codes_sql()
        sql = f"""
WITH daily_window AS (
  SELECT
    thscode,
    date,
    open,
    high,
    low,
    close,
    ROW_NUMBER() OVER (PARTITION BY thscode ORDER BY date) AS trading_day_no,
    LAG(close) OVER (PARTITION BY thscode ORDER BY date) AS prior_close
  FROM v_daily
  WHERE date <= DATE '{end}'
), qfq_window AS (
  SELECT
    thscode,
    date,
    close AS qfq_close,
    LAG(close) OVER (PARTITION BY thscode ORDER BY date) AS qfq_prior_close
  FROM v_daily_qfq
  WHERE date <= DATE '{end}'
), event_rollup AS (
  SELECT
    thscode,
    ex_date,
    SUM(COALESCE(dividend_per_share, 0)) AS dividend,
    SUM(COALESCE(per_share_bonus, 0)) AS bonus,
    SUM(COALESCE(rights_ratio, 0)) AS rights_ratio,
    SUM(COALESCE(rights_ratio, 0) * COALESCE(rights_price, 0)) AS rights_money,
    COUNT(*) AS event_count
  FROM raw_adjustment_events
  WHERE ex_date IN ({date_literals})
  GROUP BY thscode, ex_date
), referenced AS (
  SELECT
    d.thscode,
    d.date,
    d.open,
    d.high,
    d.low,
    ROUND(d.close, 2) AS close,
    q.qfq_close,
    q.qfq_prior_close,
    d.trading_day_no,
    CASE
      WHEN e.event_count > 0 AND d.prior_close IS NOT NULL
      THEN ROUND((d.prior_close - e.dividend + e.rights_money) / NULLIF(1 + e.bonus + e.rights_ratio, 0), 2)
      ELSE ROUND(d.prior_close, 2)
    END AS reference_price,
    CASE
      WHEN UPPER(COALESCE(s.name, '')) LIKE '%ST%'
        OR d.thscode IN ({current_st_codes}) THEN 5.0
      WHEN d.thscode LIKE '300%' OR d.thscode LIKE '301%' OR d.thscode LIKE '688%' THEN 20.0
      WHEN d.thscode LIKE '4%' OR d.thscode LIKE '8%' OR d.thscode LIKE '9%' THEN 30.0
      ELSE 10.0
    END AS limit_pct
  FROM daily_window d
  LEFT JOIN qfq_window q ON q.thscode = d.thscode AND q.date = d.date
  LEFT JOIN event_rollup e ON e.thscode = d.thscode AND e.ex_date = d.date
  LEFT JOIN v_symbol s ON s.thscode = d.thscode
  WHERE d.date IN ({date_literals})
)
SELECT
  CAST(date AS VARCHAR) AS date,
  COUNT(*) AS total_count,
  SUM(CASE WHEN reference_price IS NOT NULL AND reference_price > 0 THEN 1 ELSE 0 END) AS tradable_total,
  SUM(CASE WHEN reference_price IS NOT NULL AND (
      (qfq_prior_close IS NOT NULL AND qfq_close > qfq_prior_close)
      OR (qfq_prior_close IS NULL AND close > reference_price)
    ) THEN 1 ELSE 0 END) AS up_count,
  SUM(CASE WHEN reference_price IS NOT NULL AND (
      (qfq_prior_close IS NOT NULL AND qfq_close < qfq_prior_close)
      OR (qfq_prior_close IS NULL AND close < reference_price)
    ) THEN 1 ELSE 0 END) AS down_count,
  SUM(CASE WHEN reference_price IS NOT NULL AND (
      (qfq_prior_close IS NOT NULL AND qfq_close = qfq_prior_close)
      OR (qfq_prior_close IS NULL AND close = reference_price)
    ) THEN 1 ELSE 0 END) AS flat_count,
  SUM(CASE WHEN reference_price IS NULL OR reference_price <= 0 THEN 1 ELSE 0 END) AS invalid_count,
  SUM(CASE WHEN trading_day_no = 1 AND reference_price IS NULL THEN 1 ELSE 0 END) AS unknown_first_day_count,
  SUM(CASE
    WHEN trading_day_no > 5 AND reference_price > 0
      AND ROUND(high, 2) = ROUND(reference_price * (1 + limit_pct / 100), 2)
      AND ABS((high / reference_price - 1) * 100 - limit_pct) <= 0.08
      AND close < ROUND(reference_price * (1 + limit_pct / 100), 2)
    THEN 1 ELSE 0 END) AS broken_count,
  SUM(CASE
    WHEN trading_day_no > 5 AND reference_price > 0
      AND close = ROUND(reference_price * (1 - limit_pct / 100), 2)
      AND ABS((close / reference_price - 1) * 100 + limit_pct) <= 0.08
    THEN 1 ELSE 0 END) AS limit_down_count
FROM referenced
GROUP BY date
ORDER BY date
""".strip()
        rows = self.market_cache.run_readonly_sql(sql)
        result: dict[str, dict] = {}
        for row in rows:
            date_text = str(row.get("date") or "")
            if not date_text:
                continue
            reconstructed = {
                key: int(row.get(key) or 0)
                for key in (
                    "total_count",
                    "tradable_total",
                    "up_count",
                    "down_count",
                    "flat_count",
                    "invalid_count",
                    "unknown_first_day_count",
                    "broken_count",
                    "limit_down_count",
                )
            }
            reconstructed.update(
                {
                    "source_type": "historical_reconstruction",
                    "quality_status": "reconstructed",
                    "is_final": True,
                    "note": f"红绿平盘按前复权高精度序列重建；触板未封（OHLC 估算）和跌停按原始日线、参考价及除权事件重建；{BREADTH_ST_CATALOG_MARKER}",
                }
            )
            result[date_text] = reconstructed
        return result

    def _breadth_for_dates(
        self,
        dates: list[str],
        refresh: bool = False,
        overrides: dict[str, dict] | None = None,
    ) -> tuple[dict[str, dict], str | None]:
        if not dates:
            return {}, None
        cache_key = f"{min(dates)}:{max(dates)}"
        if cache_key in self._breadth_cache and not refresh and not overrides:
            return self._breadth_cache[cache_key], None

        stored = self.market_cache.get_breadth(dates)
        if overrides:
            stored.update(overrides)
        # A "reconstructed" row (derived from historical OHLC + adjustment
        # events, not a live/official snapshot capture) is settled the same
        # way an official snapshot is: the underlying daily_bars/
        # adjustment_factors it was built from doesn't change after the
        # fact, so re-deriving it again on a later refresh produces the
        # identical result -- at the cost of the full-market forward-
        # adjustment reconstruction (measured several seconds) every single
        # time, for dates that had nothing to do with whatever the refresh
        # was actually meant to update (today's live price). Only the
        # BREADTH_ST_CATALOG_MARKER check below still forces a redo -- that
        # one means the stored row predates a real change in the
        # reconstruction logic itself, not just "the user clicked refresh".
        missing_dates = [
            date_text
            for date_text in dates
            if date_text not in stored
            or stored[date_text].get("broken_count") is None
            or stored[date_text].get("limit_down_count") is None
            or (
                stored[date_text].get("quality_status") == "reconstructed"
                and BREADTH_ST_CATALOG_MARKER not in str(stored[date_text].get("note") or "")
            )
        ]
        if not missing_dates:
            if not overrides:
                self._breadth_cache[cache_key] = stored
            return stored, None
        valid_dates = [d for d in missing_dates if re.fullmatch(r"\d{4}-\d{2}-\d{2}", d)]
        if not valid_dates:
            return stored, None

        # Fast path first: daily_close incrementally maintains
        # daily_stock_breadth_facts for every settled date going forward
        # (plus the backfilled window), so most callers never reach the old
        # full-market reconstruction SQL below at all. Only dates outside
        # that table's coverage (older history predating the backfill,
        # or a gap) fall through to it.
        try:
            fast_reconstructed = self._breadth_facts_aggregate(valid_dates)
        except Exception:
            fast_reconstructed = {}
        remaining_dates = [d for d in valid_dates if d not in fast_reconstructed]
        reconstructed_by_date: dict[str, dict] = dict(fast_reconstructed)

        # A date with no daily_bars rows at all (e.g. "today" before the
        # session settles -- pre-market, or intraday before daily_close has
        # run) has nothing to reconstruct: the expensive SQL below would
        # still pay its full-market-history scan just to filter down to
        # zero rows at the end. A plain filter (no window functions) is
        # enough to tell "genuinely no data yet" apart from "has data, just
        # not in the facts table yet" before committing to that cost.
        if remaining_dates:
            remaining_literals = ", ".join(f"'{value}'" for value in remaining_dates)
            has_data = {
                row["d"]
                for row in self.market_cache.run_readonly_sql(
                    f"SELECT DISTINCT CAST(trade_date AS VARCHAR) AS d FROM daily_bars WHERE trade_date IN ({remaining_literals})"
                )
            }
            remaining_dates = [d for d in remaining_dates if d in has_data]

        if remaining_dates:
            try:
                reconstructed_by_date.update(self._breadth_reconstruct_from_history(remaining_dates))
            except Exception as exc:
                return stored, str(exc)

        result: dict[str, dict] = dict(stored)
        for date_text, reconstructed in reconstructed_by_date.items():
            existing = result.get(date_text)
            # A read-only instance still computes this (pure SQL read against
            # market_cache, safe regardless) so the current response is
            # correct either way — it just never persists it, relying on the
            # writer instance to do that; a small recompute cost each time
            # until the writer independently fills it in, not a correctness
            # issue.
            if existing and str(existing.get("source_type", "")).startswith("ths_snapshot"):
                existing["broken_count"] = reconstructed["broken_count"]
                existing["limit_down_count"] = reconstructed["limit_down_count"]
                existing["note"] = (
                    "红绿平盘来自同花顺快照；跌停与触板未封（OHLC 估算）由日线和除权参考价补充计算"
                )
                if not self.market_cache.read_only:
                    self.market_cache.update_derived_counts(
                        date_text,
                        broken_count=reconstructed["broken_count"],
                        limit_down_count=reconstructed["limit_down_count"],
                        note=existing["note"],
                    )
            else:
                result[date_text] = reconstructed
                if not self.market_cache.read_only:
                    self.market_cache.save_reconstruction(date_text, reconstructed, datetime.now(SHANGHAI))
        if overrides:
            result.update(overrides)
        else:
            self._breadth_cache[cache_key] = result
        return result, None

    @staticmethod
    def _format_money(value: float | int | None) -> str:
        value = float(value or 0)
        if value >= 100_000_000:
            return f"{value / 100_000_000:.2f}亿"
        if value >= 10_000:
            return f"{value / 10_000:.0f}万"
        return f"{value:.0f}"

    @staticmethod
    def _format_turnover(value: float | int | None) -> str:
        value = float(value or 0)
        if value >= 1_000_000_000_000:
            return f"{value / 1_000_000_000_000:.2f}万亿"
        if value >= 100_000_000:
            return f"{value / 100_000_000:.0f}亿"
        return f"{value / 10_000:.0f}万"

    def _trend_sql(self, filename: str, trade_date: str) -> str:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", trade_date):
            raise MarketDataError("趋势广度交易日期格式无效")
        path = Path(__file__).resolve().parent.parent / "sql" / filename
        return path.read_text(encoding="utf-8").replace("__TARGET_DATE__", trade_date).strip()

    @staticmethod
    def _trend_error_message(exc: Exception, trade_date: str) -> str:
        """Keep infrastructure details and local paths out of the dashboard."""
        message = str(exc).strip()
        safe_prefixes = (
            "本地日线尚未覆盖",
            "本地日线只同步至",
            "趋势广度交易日期格式无效",
            "趋势广度计算结果未能持久化",
            "趋势广度尚未由主账户同步",
        )
        if message.startswith(safe_prefixes):
            return message
        if "lock" in message.casefold() or "conflict" in message.casefold():
            return "本地行情库正在被其他任务占用，请稍后刷新"
        return f"{trade_date} 的趋势数据暂时无法读取，请稍后刷新"

    def get_trend_breadth(self, trade_date: str, refresh: bool = False) -> dict:
        # A read-only instance can never actually produce a fresh value
        # itself, so refresh here would otherwise skip straight past
        # whatever the writer instance has already stored (even if it's
        # perfectly good) and fall into the "not synced yet" branch below
        # for no reason — treat refresh as always False when read-only.
        effective_refresh = refresh and not self.market_cache.read_only
        stored = None if effective_refresh else self.market_cache.get_trend_breadth(
            trade_date, TREND_BREADTH_VERSION
        )
        if stored is not None:
            return self._format_trend_breadth(stored["current"], stored.get("previous"), stored.get("signals", []))

        # Nothing persisted for trade_date yet — either a read-only instance
        # (can't persist its own copy at all), or the writable instance
        # asked about TODAY before daily_bars has synced through today
        # (routine for the whole trading day, not an edge case). See
        # _trend_breadth_cache's own comment in __init__: keyed on
        # daily_bars' sync signal instead of wall-clock time.
        daily_bars_state = self.market_cache.get_sync_state("daily_bars")
        data_version = daily_bars_state.get("last_synced_at") if daily_bars_state else None
        cache_key = f"{trade_date}:{TREND_BREADTH_VERSION}"
        cached = None if effective_refresh else self._trend_breadth_cache.get(cache_key)
        if cached and cached["data_version"] == data_version:
            return cached["result"]

        try:
            # The underlying data (daily_bars etc.) is public and safe to
            # read on a read-only instance too — only the persistence step
            # below is writer-only, so run the same queries either way
            # rather than refusing outright.
            summaries = self.market_cache.run_readonly_sql(
                self._trend_sql("trend_breadth_summary.sql", trade_date)
            )
            latest_local_date = str(summaries[0].get("trade_date")) if summaries else None
            if latest_local_date != trade_date:
                if latest_local_date:
                    raise MarketDataError(
                        f"本地日线只同步至 {latest_local_date}，尚未覆盖 {trade_date}"
                    )
                raise MarketDataError(f"本地日线尚未覆盖 {trade_date}")
            signals = self.market_cache.run_readonly_sql(
                self._trend_sql("trend_breadth_signals.sql", trade_date)
            )
            symbol_map = self._cached_symbol_map()
            for row in signals:
                if not row.get("name"):
                    row["name"] = symbol_map.get(str(row.get("thscode")), {}).get("name")
            if self.market_cache.read_only:
                # Same reasoning as get_theme_strength/_theme_strength:
                # compute a same-shaped result on the fly instead of
                # refusing outright. The writer instance persists its own
                # copy independently the next time it computes this.
                high_signals = [row for row in signals if row.get("signal_side") == "high"][:10]
                previous = summaries[1] if len(summaries) > 1 else None
                result = self._format_trend_breadth(summaries[0], previous, high_signals)
            else:
                self.market_cache.save_trend_breadth(
                    summaries,
                    signals,
                    calculated_at=datetime.now(SHANGHAI),
                    source_last_date=trade_date,
                    calculation_version=TREND_BREADTH_VERSION,
                )
                stored = self.market_cache.get_trend_breadth(trade_date, TREND_BREADTH_VERSION)
                if not stored:
                    raise MarketDataError("趋势广度计算结果未能持久化")
                result = self._format_trend_breadth(stored["current"], stored.get("previous"), stored.get("signals", []))
        except Exception as exc:
            result = {
                "available": False,
                "date": trade_date,
                "error": self._trend_error_message(exc, trade_date),
            }

        # Cache both outcomes (a computed result, or "not covered yet") —
        # the writable instance's success case is redundant with the DB
        # persist above (the next call finds `stored` first and never
        # reaches here), but caching it too is harmless.
        self._trend_breadth_cache[cache_key] = {"data_version": data_version, "result": result}
        return result

    def _format_trend_breadth(self, current: dict, previous: dict | None, signals: list[dict]) -> dict:
        windows = []
        for days in (50, 120, 250):
            high = int(current.get(f"new_high_{days}") or 0)
            low = int(current.get(f"new_low_{days}") or 0)
            eligible = int(current.get(f"eligible_{days}") or 0)
            total_signals = high + low
            windows.append(
                {
                    "days": days,
                    "label": "半年" if days == 120 else ("一年" if days == 250 else "中期"),
                    "high": high,
                    "low": low,
                    "eligible": eligible,
                    "net": high - low,
                    "high_share": round(high / total_signals * 100, 1) if total_signals else 50.0,
                    "high_delta": (
                        high - int(previous.get(f"new_high_{days}") or 0) if previous else None
                    ),
                    "low_delta": (
                        low - int(previous.get(f"new_low_{days}") or 0) if previous else None
                    ),
                }
            )

        ma_rows = []
        for days in (20, 50, 120):
            above = int(current.get(f"above_ma{days}") or 0)
            eligible = int(current.get(f"eligible_ma{days}") or 0)
            ma_rows.append(
                {
                    "days": days,
                    "above": above,
                    "eligible": eligible,
                    "percent": round(above / eligible * 100, 1) if eligible else 0,
                }
            )

        ma50 = next(item for item in ma_rows if item["days"] == 50)["percent"]
        net120 = next(item for item in windows if item["days"] == 120)["net"]
        if ma50 >= 55 and net120 > 0:
            state_label, state_tone = "趋势扩散", "up"
        elif ma50 <= 45 and net120 < 0:
            state_label, state_tone = "趋势收缩", "down"
        else:
            state_label, state_tone = "趋势分化", "neutral"

        turnover = float(current.get("turnover") or 0)
        turnover_ma20 = float(current.get("turnover_ma20") or 0)
        turnover_ratio = turnover / turnover_ma20 * 100 if turnover_ma20 else None
        turnover_prev = float(previous["turnover"]) if previous and previous.get("turnover") else None
        turnover_change_pct = (
            round((turnover - turnover_prev) / turnover_prev * 100, 1) if turnover_prev else None
        )
        symbol_map = self._cached_symbol_map()
        representatives = []
        for row in signals:
            badges = [
                f"{days}日"
                for days in (250, 120, 50)
                if row.get(f"new_high_{days}")
            ]
            representatives.append(
                {
                    **row,
                    "name": row.get("name") or symbol_map.get(str(row.get("thscode")), {}).get("name"),
                    "badges": badges,
                    "change_text": (
                        f"{float(row['change_pct']):+.2f}%" if row.get("change_pct") is not None else "—"
                    ),
                    "amount_text": self._format_money(row.get("amount")),
                }
            )

        return {
            "available": True,
            "date": str(current["trade_date"]),
            "previous_date": str(previous["trade_date"]) if previous else None,
            "state_label": state_label,
            "state_tone": state_tone,
            "windows": windows,
            "ma_rows": ma_rows,
            "turnover_text": self._format_turnover(turnover),
            "turnover_ma20_text": self._format_turnover(turnover_ma20),
            "turnover_ratio": round(turnover_ratio, 1) if turnover_ratio is not None else None,
            "turnover_change_pct": turnover_change_pct,
            "traded_count": int(current.get("traded_count") or 0),
            "representatives": representatives,
            "source_type": current.get("source_type"),
            "calculation_version": current.get("calculation_version"),
            "calculated_at": current.get("calculated_at"),
        }

    def _get_live_snapshot(self, trade_date: str, *, refresh: bool = False) -> tuple[list[dict], int | None]:
        """Shared live full-market snapshot — see the docstring on
        self._live_snapshot_raw_cache in __init__ for why there's no time
        limit here."""
        cached = self._live_snapshot_raw_cache.get(trade_date)
        if cached and not refresh:
            return cached["rows"], cached["source_timestamp"]
        rows, source_timestamp = self._fetch_full_snapshot()
        self._live_snapshot_raw_cache[trade_date] = {"rows": rows, "source_timestamp": source_timestamp}
        return rows, source_timestamp

    def _merge_live_snapshot_row(self, trade_date: str, row: dict) -> None:
        """Splice a freshly, individually fetched row (see
        _fetch_snapshot_for) into the SHARED full-market cache for
        trade_date, replacing whatever that one thscode already had there.

        Without this, a single-stock fetch was a dead end: it made one
        render fresher (a quote page, or one row of the watchlist sidebar)
        but never reached the shared cache itself, so the next time that
        exact same stock was read as part of a BATCH (e.g. the watchlist
        sidebar reacting to some OTHER ticker becoming active) it fell
        straight back to whatever old value the shared cache still had —
        a stock's price visibly "reverting" the moment you stopped looking
        directly at it. Merging forward means once a stock has been
        freshened once, that freshness sticks around for every other
        reader of the shared cache too, until the whole batch gets its own
        refresh (which naturally overwrites with equally-or-newer data
        anyway)."""
        thscode = row.get("thscode")
        if not thscode:
            return
        with self._snapshot_lock:
            cached = self._live_snapshot_raw_cache.get(trade_date)
            if not cached:
                self._live_snapshot_raw_cache[trade_date] = {"rows": [row], "source_timestamp": None}
                return
            replaced = False
            for index, existing in enumerate(cached["rows"]):
                if existing.get("thscode") == thscode:
                    cached["rows"][index] = row
                    replaced = True
                    break
            if not replaced:
                cached["rows"].append(row)

    def _get_live_trend_base_rows(self, as_of_date: str) -> list[dict]:
        """See the docstring on self._live_trend_base_cache in __init__."""
        daily_bars_state = self.market_cache.get_sync_state("daily_bars")
        data_version = daily_bars_state.get("last_synced_at") if daily_bars_state else None
        cached = self._live_trend_base_cache.get(as_of_date)
        if cached and cached["data_version"] == data_version:
            return cached["rows"]
        rows = self.market_cache.run_readonly_sql(
            self._trend_sql("trend_breadth_live_base.sql", as_of_date)
        )
        self._live_trend_base_cache[as_of_date] = {"data_version": data_version, "rows": rows}
        return rows

    def _compute_live_trend_stats(
        self, today_date: str, as_of_date: str, *, refresh: bool = False,
    ) -> tuple[dict, list[dict]]:
        """Approximate today's trend breadth from live snapshot prices + each
        stock's historical windows as of the last completed session. Not a
        substitute for the settled end-of-day computation. The historical
        half is cached against daily_bars' own sync state (see
        _get_live_trend_base_rows) and the live-price half against the
        shared live snapshot (see _get_live_snapshot, also used by 情绪广度
        — refresh=True here bypasses that shared cache exactly the same way
        the market-emotion page's own 刷新 button does) — this function
        itself has no cache of its own, since both of its inputs are already
        cheap once warm and the comparison loop over them is pure Python."""
        base_rows = self._get_live_trend_base_rows(as_of_date)
        if not base_rows:
            raise MarketDataError(f"本地日线尚未覆盖 {as_of_date}，无法估算盘中趋势广度")
        snapshot_rows, _ = self._get_live_snapshot(today_date, refresh=refresh)
        live_by_code = {row["thscode"]: row for row in snapshot_rows if row.get("thscode")}

        turnover_ma20 = 0.0
        for row in base_rows:
            if row.get("turnover_ma20") is not None:
                turnover_ma20 = float(row["turnover_ma20"])
                break

        counts = {key: 0 for days in (50, 120, 250) for key in (f"eligible_{days}", f"new_high_{days}", f"new_low_{days}")}
        counts.update({key: 0 for days in (20, 50, 120) for key in (f"eligible_ma{days}", f"above_ma{days}")})
        traded_count = 0
        today_turnover = 0.0
        signals: list[dict] = []

        for row in base_rows:
            live = live_by_code.get(row.get("thscode"))
            if not live or live.get("last_price") is None:
                continue
            try:
                last_price = float(live["last_price"])
            except (TypeError, ValueError):
                continue
            amount = live.get("amount")
            try:
                amount = float(amount) if amount is not None else 0.0
            except (TypeError, ValueError):
                amount = 0.0
            today_turnover += amount
            if amount <= 0:
                continue
            traded_count += 1

            flags = {}
            for days in (50, 120, 250):
                eligible = int(row.get(f"history_obs_{days}") or 0) >= days
                if eligible:
                    counts[f"eligible_{days}"] += 1
                high, low = row.get(f"prior_high_{days}"), row.get(f"prior_low_{days}")
                is_high = eligible and high is not None and last_price > float(high)
                is_low = eligible and low is not None and last_price < float(low)
                flags[f"new_high_{days}"] = is_high
                flags[f"new_low_{days}"] = is_low
                if is_high:
                    counts[f"new_high_{days}"] += 1
                if is_low:
                    counts[f"new_low_{days}"] += 1
            for days in (20, 50, 120):
                eligible = int(row.get(f"obs_{days}") or 0) >= days
                if not eligible:
                    continue
                counts[f"eligible_ma{days}"] += 1
                ma = row.get(f"ma_{days}")
                if ma is not None and last_price > float(ma):
                    counts[f"above_ma{days}"] += 1

            if any(flags.values()):
                base_close = row.get("base_close")
                change_pct = (
                    (last_price / float(base_close) - 1) * 100
                    if base_close not in (None, 0) else None
                )
                signals.append({
                    "thscode": row.get("thscode"), "ticker": row.get("ticker"), "name": row.get("name"),
                    "signal_side": "high" if (flags["new_high_50"] or flags["new_high_120"] or flags["new_high_250"]) else "low",
                    "close_price": last_price, "change_pct": change_pct, "amount": amount,
                    **flags,
                })

        def sort_key(item: dict) -> tuple:
            return (
                0 if (item["new_high_250"] or item["new_low_250"]) else 1,
                0 if (item["new_high_120"] or item["new_low_120"]) else 1,
                -(item.get("amount") or 0),
            )

        high_signals = sorted((s for s in signals if s["signal_side"] == "high"), key=sort_key)[:30]
        low_signals = sorted((s for s in signals if s["signal_side"] == "low"), key=sort_key)[:20]

        current = {
            "trade_date": today_date,
            "traded_count": traded_count,
            "turnover": today_turnover,
            "turnover_ma20": turnover_ma20,
            "source_type": "live_snapshot_intraday",
            "calculation_version": TREND_BREADTH_VERSION,
            "calculated_at": datetime.now(SHANGHAI),
            **counts,
        }
        return current, high_signals + low_signals

    def get_live_trend_breadth(self, today_date: str, as_of_date: str, *, refresh: bool = False) -> dict:
        """Ephemeral, non-persisted approximation of today's trend breadth
        using the live snapshot. No cache of its own — both of its inputs
        are already cached at the right granularity underneath (see
        _compute_live_trend_stats), so this is cheap to just recompute every
        call. Deltas compare against as_of_date's own settled numbers."""
        try:
            with self._snapshot_lock:
                current, signals = self._compute_live_trend_stats(today_date, as_of_date, refresh=refresh)
            stored_final = self.market_cache.get_trend_breadth(as_of_date, TREND_BREADTH_VERSION)
            previous = (stored_final or {}).get("current")
            formatted = self._format_trend_breadth(current, previous, signals)
            formatted["is_live"] = True
            return formatted
        except Exception as exc:
            return {
                "available": False,
                "date": today_date,
                "error": self._trend_error_message(exc, today_date),
            }

    @staticmethod
    def _theme_tokens(reason: str | None) -> list[str]:
        """Split a raw limit-up reason string into candidate phrases. Purely
        mechanical (punctuation splitting) — canonicalization against official
        concepts and major-category rollup happen in _major_theme_for_stock."""
        tokens = []
        for raw in re.split(r"[+＋、/｜|，,；;]+", reason or ""):
            token = raw.strip().removesuffix("概念")
            if len(token) < 2 or token in tokens:
                continue
            tokens.append(token)
        return tokens

    @staticmethod
    def _concept_core(name: str) -> str:
        value = str(name or "").strip()
        for suffix in ("概念股", "概念", "指数"):
            if value.endswith(suffix) and len(value) > len(suffix):
                return value[: -len(suffix)]
        return value

    @classmethod
    def _match_concept(cls, token: str, concepts: list[str]) -> str | None:
        """Find the stock's own official concept that best matches one ad-hoc
        keyword token, so stocks phrasing the same concept differently still
        land under one canonical (official) label."""
        token_norm = token.strip()
        if len(token_norm) < 2:
            return None
        best, best_len = None, 0
        for concept in concepts:
            core = cls._concept_core(concept)
            if len(core) < 2:
                continue
            if (token_norm == core or token_norm in core or core in token_norm) and len(core) > best_len:
                best, best_len = concept, len(core)
        return best

    @staticmethod
    def _is_generic_theme_tag(name: str) -> bool:
        """Ownership/eligibility/earnings-catalyst attributes that describe a
        company trait, not a sector narrative — a stock can carry one of these
        alongside an unrelated real theme, so letting them compete as their own
        theme (or block a real match) misrepresents what's actually forming."""
        value = str(name or "").strip()
        if not value:
            return True
        if value in GENERIC_THEME_TAGS:
            return True
        return any(fragment in value for fragment in GENERIC_THEME_SUBSTRINGS)

    @classmethod
    def _major_theme_for_stock(cls, reason: str | None, concepts: list[str]) -> str | None:
        """One 主线大类 per stock (not a list): prefer each reason-text token's
        matching official 同花顺概念, then roll it up onto a curated major
        category (see MAJOR_THEME_CATEGORIES) so closely-related official
        concepts — e.g. 机器人概念 / 人形机器人 — surface as one theme instead
        of splintering. Generic identity/earnings tags never qualify. Returns
        None (not OTHER_THEME_LABEL) when nothing matches — the caller decides
        between the industry fallback and true 其他, see _group_by_theme."""
        candidates = []
        for token in cls._theme_tokens(reason):
            if cls._is_generic_theme_tag(token):
                continue
            name = cls._match_concept(token, concepts) or token
            if not cls._is_generic_theme_tag(name):
                candidates.append(name)
        for category, keywords in MAJOR_THEME_CATEGORIES:
            for name in candidates:
                if any(keyword.casefold() in name.casefold() for keyword in keywords):
                    return category
        return None

    @staticmethod
    def _theme_kind(name: str) -> str:
        """Which tier a resolved theme_label came from, derived purely from the
        string itself (no separate column needed): one of the 10 curated
        category names is "theme", 其他 is "other", anything else appearing as
        a label can only be an official 一级行业 name from the industry
        fallback (see _group_by_theme) — the two namespaces never collide."""
        if name == OTHER_THEME_LABEL:
            return "other"
        if name in _MAJOR_THEME_CATEGORY_NAMES:
            return "theme"
        return "industry"

    def _group_by_theme(self, rows: list[dict], *, reason_field: str = "limit_up_reason") -> dict[str, dict[str, dict]]:
        """Groups limit-up stocks by 主线大类 — exactly one label per stock (see
        _major_theme_for_stock), so a stock citing multiple concepts in its
        reason text is never double-counted across competing theme groups.
        Shared by every theme view (quick filter list, mainline strength,
        click-to-filter) so they can never silently diverge on what counts as
        one theme.

        A stock whose reason text doesn't match any curated category falls
        back to its own official 同花顺一级行业 (e.g. "计算机应用") rather than
        going straight to 其他 — a real sector still says more than an opaque
        catch-all, even when it's not a hyped narrative. Only a stock with
        neither a curated match nor industry coverage (very recent listing,
        or the industry sync hasn't reached it yet) lands in true 其他. See
        _theme_kind for how a view tells the two tiers apart for display.

        A resolved label — curated or industry — that only ONE stock ends up
        under that day is folded into 其他 too (relabeling those rows), not
        left as its own invisible one-stock group: a lone stock sharing
        nothing with any other doesn't represent sector formation regardless
        of which tier its label came from, and every consumer of this method
        already excludes both true 其他 and any <2-member group from its
        ranked output — leaving them unmerged just meant those stocks
        silently vanished from every aggregate view instead of being
        honestly counted as "didn't cluster with anything today".

        `reason_field` defaults to the limit-up pool's own column name;
        _dragon_tiger_theme_aggregation passes "limit_reason" to reuse this
        exact same classification/folding logic against 龙虎榜 rows instead
        of re-deriving it."""
        thscodes = [str(row.get("thscode") or "") for row in rows if row.get("thscode")]
        concepts_by_stock = self.market_cache.get_concepts_for_stocks(thscodes)
        industries_by_stock = self.market_cache.get_industries_for_stocks(thscodes)
        grouped: dict[str, dict[str, dict]] = {}
        for row in rows:
            code = str(row.get("thscode") or "")
            if not code:
                continue
            label = self._major_theme_for_stock(row.get(reason_field), concepts_by_stock.get(code, []))
            if label is None:
                label = industries_by_stock.get(code, {}).get("level1") or OTHER_THEME_LABEL
            # Stamped onto the row so templates/JS filtering reuse the exact
            # same label instead of re-deriving it from raw reason text.
            row["theme_label"] = label
            grouped.setdefault(label, {})[code] = row
        for label in [name for name, members in grouped.items() if name != OTHER_THEME_LABEL and len(members) < 2]:
            for code, row in grouped.pop(label).items():
                row["theme_label"] = OTHER_THEME_LABEL
                grouped.setdefault(OTHER_THEME_LABEL, {})[code] = row
        return grouped

    @staticmethod
    def _theme_momentum(previous_count: int, count_delta: int, retained_count: int) -> tuple[str, str]:
        if previous_count == 0:
            return "新聚集", "new"
        if count_delta >= 3:
            return "明显升温", "up"
        if count_delta > 0:
            return "升温", "up"
        if count_delta <= -3:
            return "明显降温", "down"
        if count_delta < 0:
            return "降温", "down"
        return ("延续" if retained_count else "持平"), "neutral"

    @staticmethod
    def _theme_market_state(leading_count: int, leading_delta: int, active_count: int) -> tuple[str, str]:
        if leading_count >= 10 and leading_delta >= 3:
            return "主线升温", "up"
        if active_count >= 8:
            return "多线轮动", "neutral"
        if active_count >= 4:
            return "局部活跃", "neutral"
        return "题材稀疏", "down"

    @staticmethod
    def _theme_metrics(members: list[dict]) -> dict:
        return {
            "count": len(members),
            "multi_count": sum(1 for row in members if int(row.get("continue_day_cnt") or 1) >= 2),
            "max_board": max((int(row.get("continue_day_cnt") or 1) for row in members), default=0),
            "early_count": sum(1 for row in members if (row.get("limit_up_time") or "99:99") <= "10:00"),
            "seal_money": sum(float(row.get("seal_money") or 0) for row in members),
        }

    def _theme_counts(self, items: list[dict]) -> list[dict]:
        """Click-to-filter tag list on the market-emotion page — every
        qualifying group is shown, not just a top-N slice, so the visible
        counts actually add up to the pool total (see _group_by_theme for how
        singleton groups get folded into 其他 first, rather than each just
        silently disappearing on its own). Shares the exact membership filter
        and rank key with _theme_strength (the market-mainlines module) so the
        two pages never show a different leading theme for the same pool.
        其他 (if anything landed there) is always last regardless of its
        count — it's a leftover bucket, not a competing narrative, so it
        never gets to look like "the leading theme" just because scattered
        singles added up to a big number."""
        ranked = []
        other_metrics = None
        for name, member_map in self._group_by_theme(items).items():
            if len(member_map) < 2:
                continue
            metrics = self._theme_metrics(list(member_map.values()))
            if name == OTHER_THEME_LABEL:
                other_metrics = metrics
                continue
            ranked.append((name, metrics))
        ranked.sort(
            key=lambda row: (
                row[1]["count"], row[1]["multi_count"], row[1]["max_board"],
                row[1]["early_count"], row[1]["seal_money"],
            ),
            reverse=True,
        )
        maximum = ranked[0][1]["count"] if ranked else (other_metrics["count"] if other_metrics else 1)
        result = [
            {
                "name": name, "count": metrics["count"],
                "width": round(metrics["count"] / maximum * 100),
                "kind": self._theme_kind(name),
            }
            for name, metrics in ranked
        ]
        if other_metrics:
            result.append({
                "name": OTHER_THEME_LABEL, "count": other_metrics["count"],
                "width": round(other_metrics["count"] / maximum * 100),
                "kind": "other",
            })
        return result

    @staticmethod
    def _money_text(value: float) -> str:
        return f"+{value / 1e8:.2f}亿" if value >= 1e8 else f"+{value / 10000:.0f}万"

    def _dragon_tiger_theme_aggregation(self, rows: list[dict]) -> list[dict]:
        """龙虎榜资金聚合 — same classification/singleton-fold as _theme_counts
        (curated category → industry fallback → 其他, via _group_by_theme
        with reason_field="limit_reason" since 龙虎榜 rows use a different
        column name than the limit-up pool), but sums NET BUY money per
        theme instead of counting stocks: answers "where is the money
        actually going" as a companion to 涨停原因聚合's "how many names are
        limit-up" view — the two can legitimately point at different themes
        on the same day. Only positive net_value rows count; a theme whose
        members were net SOLD isn't money flowing in, it's the opposite
        story and doesn't belong in the same ranked list."""
        buying_rows = [row for row in rows if (row.get("net_value") or 0) > 0]
        grouped = self._group_by_theme(buying_rows, reason_field="limit_reason")
        ranked = []
        other_metrics = None
        for name, member_map in grouped.items():
            if len(member_map) < 2:
                continue
            metrics = {
                "count": len(member_map),
                "net_value": sum(row.get("net_value") or 0 for row in member_map.values()),
            }
            if name == OTHER_THEME_LABEL:
                other_metrics = metrics
                continue
            ranked.append((name, metrics))
        ranked.sort(key=lambda entry: entry[1]["net_value"], reverse=True)
        maximum = ranked[0][1]["net_value"] if ranked else (other_metrics["net_value"] if other_metrics else 1)
        result = [
            {
                "name": name, "count": metrics["count"], "net_value": metrics["net_value"],
                "net_value_text": self._money_text(metrics["net_value"]),
                "width": round(metrics["net_value"] / maximum * 100) if maximum else 0,
                "kind": self._theme_kind(name),
            }
            for name, metrics in ranked
        ]
        if other_metrics:
            result.append({
                "name": OTHER_THEME_LABEL, "count": other_metrics["count"], "net_value": other_metrics["net_value"],
                "net_value_text": self._money_text(other_metrics["net_value"]),
                "width": round(other_metrics["net_value"] / maximum * 100) if maximum else 0,
                "kind": "other",
            })
        return result

    def get_dragon_tiger_theme_aggregation(self, trade_date: str, *, refresh: bool = False) -> dict:
        """Public entry point for get_dashboard — lazy-fetches/caches 龙虎榜
        for trade_date exactly like get_dragon_tiger (same read-only/error
        contract), then classifies. Never raises: a failure here degrades
        to an empty themes list with `error` set, so it can't take down the
        rest of the dashboard render."""
        result = self.get_dragon_tiger(trade_date, refresh=refresh)
        if not result.get("items"):
            return {"available": False, "themes": [], "error": result.get("error")}
        themes = self._dragon_tiger_theme_aggregation(result["items"])
        return {"available": bool(themes), "themes": themes, "error": None}

    def _theme_strength(
        self,
        trade_date: str,
        items: list[dict],
        previous_date: str | None,
        previous_items: list[dict],
        *,
        store: MarketCacheStore | None = None,
        persist: bool = False,
    ) -> dict:
        current = self._group_by_theme(items)
        previous = self._group_by_theme(previous_items)
        themes = []
        other_theme = None
        for name, member_map in current.items():
            # A lone stock never represents sector formation — but rather
            # than just excluding it, _group_by_theme has already folded it
            # into 其他 alongside every other unclustered stock that day, so
            # this <2 check is just a safety net now, not the main gate.
            if len(member_map) < 2:
                continue
            members = list(member_map.values())
            previous_map = previous.get(name, {})
            members.sort(
                key=lambda row: (
                    int(row.get("continue_day_cnt") or 1),
                    float(row.get("seal_money") or 0),
                ),
                reverse=True,
            )
            metrics = self._theme_metrics(members)
            count = metrics["count"]
            previous_count = len(previous_map)
            count_delta = count - previous_count
            retained_count = len(set(member_map) & set(previous_map))
            multi_count = metrics["multi_count"]
            early_count = metrics["early_count"]
            max_board = metrics["max_board"]
            seal_money = metrics["seal_money"]
            momentum_label, momentum_tone = self._theme_momentum(previous_count, count_delta, retained_count)
            all_members = [
                {
                    "thscode": row.get("thscode"),
                    "ticker": row.get("ticker") or str(row.get("thscode") or "").split(".")[0],
                    "name": row.get("name") or "—",
                    "board": int(row.get("continue_day_cnt") or 1),
                    "limit_up_time": row.get("limit_up_time"),
                    "seal_money": row.get("seal_money"),
                    "limit_up_reason": row.get("limit_up_reason"),
                }
                for row in members
            ]
            entry = {
                "name": name,
                "kind": self._theme_kind(name),
                "count": count,
                "previous_count": previous_count,
                "count_delta": count_delta,
                "first_count": count - multi_count,
                "multi_count": multi_count,
                "max_board": max_board,
                "early_count": early_count,
                "early_rate": round(early_count / count * 100, 1),
                "retained_count": retained_count,
                "seal_money": seal_money,
                "seal_money_text": self._format_money(seal_money),
                "momentum_label": momentum_label,
                "momentum_tone": momentum_tone,
                "all_members": all_members,
                "members": all_members[:4],
            }
            if name == OTHER_THEME_LABEL:
                other_theme = entry
            else:
                themes.append(entry)
        themes.sort(
            key=lambda row: (
                row["count"], row["multi_count"], row["max_board"], row["early_count"], row["seal_money"]
            ),
            reverse=True,
        )
        # Real-theme count/leading/summary stats are all computed on `themes`
        # BEFORE 其他 is appended below — it's a leftover bucket, not a
        # competing narrative, so a big pile of unrelated single-stock
        # reasons can never become "the leading theme" (or count toward
        # active/persistent/multi-board stats) just because its raw count is
        # large. A day with real themes but no reason ever forming a cluster
        # at all still reports unavailable, exactly as before this change,
        # even if 其他 itself has plenty of members that day.
        real_theme_count = len(themes)
        if real_theme_count == 0:
            return {
                "available": False,
                "date": trade_date,
                "error": "涨停原因中没有形成至少两只股票共同覆盖的题材",
            }
        maximum = themes[0]["count"]
        leading = themes[0]
        active_count = real_theme_count
        persistent_count = sum(1 for row in themes if row["previous_count"] > 0)
        multi_theme_count = sum(1 for row in themes if row["multi_count"] > 0)
        state_label, state_tone = self._theme_market_state(leading["count"], leading["count_delta"], active_count)

        if other_theme:
            themes.append(other_theme)
        for rank, theme in enumerate(themes, start=1):
            theme["rank"] = rank
            theme["width"] = round(theme["count"] / maximum * 100, 1)

        persistence_error = None
        # Same read-only rule as get_trend_breadth: a read-only instance never
        # attempts this write, no matter what persist asks for — it relies
        # entirely on the writer instance having already computed it.
        if persist and store and not self.market_cache.read_only:
            try:
                store.save_theme_strength(
                    trade_date=trade_date,
                    previous_trade_date=previous_date,
                    themes=themes,
                    calculated_at=datetime.now(SHANGHAI),
                    calculation_version=THEME_STRENGTH_VERSION,
                )
            except Exception as exc:
                persistence_error = str(exc)

        return {
            "available": True,
            "date": trade_date,
            "previous_date": previous_date,
            "state_label": state_label,
            "state_tone": state_tone,
            "active_count": active_count,
            "persistent_count": persistent_count,
            "multi_theme_count": multi_theme_count,
            "leading_name": leading["name"],
            "leading_count": leading["count"],
            "themes": themes,
            "calculation_version": THEME_STRENGTH_VERSION,
            "persistence_error": persistence_error,
        }

    def _format_stored_theme_strength(self, rows: list[dict], members_by_theme: dict[str, list[dict]]) -> dict:
        themes = []
        for row in rows:
            count = int(row.get("limit_up_count") or 0)
            previous_count = int(row.get("previous_limit_up_count") or 0)
            count_delta = count - previous_count
            retained_count = int(row.get("retained_count") or 0)
            momentum_label, momentum_tone = self._theme_momentum(previous_count, count_delta, retained_count)
            all_members = [
                {
                    "thscode": member.get("thscode"), "ticker": member.get("ticker"),
                    "name": member.get("name") or "—", "board": int(member.get("board_count") or 1),
                    "limit_up_time": member.get("limit_up_time"), "seal_money": member.get("seal_money"),
                    "limit_up_reason": member.get("limit_up_reason"),
                }
                for member in members_by_theme.get(row["theme"], [])
            ]
            seal_money = float(row.get("seal_money") or 0)
            themes.append({
                "name": row["theme"], "kind": self._theme_kind(row["theme"]),
                "count": count, "previous_count": previous_count,
                "count_delta": count_delta,
                "first_count": int(row.get("first_board_count") or 0),
                "multi_count": int(row.get("multi_board_count") or 0),
                "max_board": int(row.get("max_board") or 0),
                "early_count": int(row.get("early_count") or 0),
                "early_rate": round(int(row.get("early_count") or 0) / count * 100, 1) if count else 0,
                "retained_count": retained_count,
                "seal_money": seal_money, "seal_money_text": self._format_money(seal_money),
                "momentum_label": momentum_label, "momentum_tone": momentum_tone,
                "all_members": all_members, "members": all_members[:4],
                "rank": int(row.get("rank_order") or 0),
            })
        # Stored rows are already ordered by rank_order, which _theme_strength
        # assigned with 其他 (if any) last — real_themes/leading/active_count
        # below match that live-compute path exactly: 其他 is rendered (in
        # `themes`) but never counted as a real cluster.
        real_themes = [theme for theme in themes if theme["kind"] != "other"]
        maximum = real_themes[0]["count"] if real_themes else (themes[0]["count"] if themes else 1)
        for theme in themes:
            theme["width"] = round(theme["count"] / maximum * 100, 1)
        leading = real_themes[0]
        active_count = len(real_themes)
        state_label, state_tone = self._theme_market_state(leading["count"], leading["count_delta"], active_count)
        first = rows[0]
        return {
            "available": True,
            "date": str(first.get("trade_date")),
            "previous_date": str(first["previous_trade_date"]) if first.get("previous_trade_date") else None,
            "state_label": state_label,
            "state_tone": state_tone,
            "active_count": active_count,
            "persistent_count": sum(1 for row in real_themes if row["previous_count"] > 0),
            "multi_theme_count": sum(1 for row in real_themes if row["multi_count"] > 0),
            "leading_name": leading["name"],
            "leading_count": leading["count"],
            "themes": themes,
            "calculation_version": first.get("calculation_version"),
            "persistence_error": None,
        }

    def get_theme_strength(
        self, trade_date: str, items: list[dict], previous_date: str | None, previous_items: list[dict],
        *, persist: bool, refresh: bool = False,
    ) -> dict:
        """Read the persisted theme strength for trade_date first (same
        read-before-compute pattern as get_trend_breadth); only recompute from
        the raw pool when refreshing or nothing has been saved for this date."""
        # A read-only instance can never compute-and-write a fresh value —
        # always prefer whatever the writer instance already stored, same as
        # get_trend_breadth's effective_refresh handling.
        effective_refresh = refresh and not self.market_cache.read_only
        if not effective_refresh:
            rows = self.market_cache.get_theme_strength(trade_date, THEME_STRENGTH_VERSION)
            if rows:
                members_by_theme = self.market_cache.get_theme_members(trade_date)
                return self._format_stored_theme_strength(rows, members_by_theme)
        return self._theme_strength(
            trade_date, items, previous_date, previous_items,
            store=self.market_cache, persist=persist,
        )

    @staticmethod
    def _ladder_for_date(ladder_items: list[dict], selected_date: str) -> list[dict]:
        row = next((item for item in ladder_items if item.get("date") == selected_date), None)
        boards = (row or {}).get("boards", {})
        result = []
        for key, label, number in BOARD_KEYS:
            stocks = boards.get(key, []) or []
            if stocks:
                result.append({"key": key, "label": label, "number": number, "stocks": stocks})
        return result

    @staticmethod
    def _trend(ladder_items: list[dict]) -> list[dict]:
        trend = []
        for row in reversed(ladder_items):
            boards = row.get("boards", {})
            stocks = [stock for key, _, _ in BOARD_KEYS for stock in (boards.get(key, []) or [])]
            trend.append(
                {
                    "date": row.get("date", "")[-5:],
                    "count": len(stocks),
                    "height": max((int(stock.get("board_num") or 0) for stock in stocks), default=0),
                }
            )
        return trend

    @classmethod
    def _pulse_day(
        cls, date_text: str, items: list[dict], breadth: dict | None = None, stats: dict | None = None,
    ) -> dict:
        """Build one comparable daily observation from the complete limit-up pool.

        `stats` is that day's official 同花顺 涨停统计 when stored. With it,
        炸板率 is the vendor's own 1 - 封板率 (ST excluded, matching its
        炸板 count) and 晋级率 is filled in; without it, 炸板率 falls back to
        the OHLC 触板未封 estimate and is flagged broken_estimated."""
        total = len(items)
        total_seal = sum(float(item.get("seal_money") or 0) for item in items)
        total_max_seal = sum(float(item.get("max_seal_money") or 0) for item in items)
        early = sum(1 for item in items if (item.get("limit_up_time") or "99:99") <= "10:00")
        broken = int((breadth or {}).get("broken_count") or 0)
        if stats and stats.get("open_count") is not None:
            broken = int(stats["open_count"])
        seal_rate = (stats or {}).get("seal_rate")
        if seal_rate is not None:
            broken_rate = round((1 - float(seal_rate)) * 100, 1)
            broken_estimated = False
        else:
            broken_rate = round(broken / (total + broken) * 100, 1) if total + broken else 0
            broken_estimated = True
        tiers = (stats or {}).get("tiers") or {}
        # Always every tier, rate None ("—") when that day has no 涨停统计:
        # the row keeps its height, so switching days never shifts the ladder.
        promotion = [
            {"key": key, "label": label, "rate": (
                round(float(tiers[key]["promotion_rate"]) * 100, 1)
                if (tiers.get(key) or {}).get("promotion_rate") is not None else None
            )}
            for key, label in PULSE_PROMOTION_TIERS
        ]
        boards = []
        for key, label, board_num in PULSE_BOARD_BUCKETS:
            if board_num == 6:
                members = [item for item in items if int(item.get("continue_day_cnt") or 1) >= 6]
            else:
                members = [item for item in items if int(item.get("continue_day_cnt") or 1) == board_num]
            members = sorted(members, key=lambda item: float(item.get("seal_money") or 0), reverse=True)
            boards.append(
                {
                    "key": key,
                    "label": label,
                    "number": board_num,
                    "count": len(members),
                    "stocks": [
                        {
                            "name": item.get("name") or "—",
                            "ticker": item.get("ticker") or str(item.get("thscode") or "").split(".")[0],
                            "thscode": item.get("thscode") or "",
                            "board": int(item.get("continue_day_cnt") or 1),
                            "seal_money_text": cls._format_money(item.get("seal_money")),
                        }
                        for item in members
                    ],
                }
            )
        return {
            "date": date_text,
            "date_short": date_text[5:],
            "available": True,
            "total": total,
            "multi": sum(1 for item in items if int(item.get("continue_day_cnt") or 1) >= 2),
            "max_board": max((int(item.get("continue_day_cnt") or 1) for item in items), default=0),
            "early": early,
            "early_rate": round(early / total * 100, 1) if total else 0,
            "seal_retention": round(total_seal / total_max_seal * 100, 1) if total_max_seal else 0,
            "total_seal_text": cls._format_money(total_seal),
            "broken": broken,
            "broken_rate": broken_rate,
            "broken_estimated": broken_estimated,
            "promotion": promotion,
            "boards": boards,
        }

    def _cached_limit_up_pool(self, date_text: str) -> list[dict] | None:
        """has_limit_up_pool + get_limit_up_pool for one date, cached — see
        _limit_up_pool_by_date_cache in __init__. None means "no pool for
        this date", a real cached answer distinct from "not looked up yet".

        Only dates before today (Shanghai) are cached. Today's pool is still
        changing: daily-close runs in its own process and writes the final
        pool straight into market_cache, which this process's cache never
        hears about. Caching today's answer (an empty "None" before the pool
        exists, or a partial intraday pool) would freeze it for the life of
        the web process. Production hit this: the pulse lost 10-20, 10-21 and
        11-13 until the service restarted. Once a day is over its pool can't
        change (the pool API only serves the current session), so past dates
        stay cacheable."""
        if date_text >= datetime.now(SHANGHAI).strftime("%Y-%m-%d"):
            try:
                if self.market_cache.has_limit_up_pool(date_text):
                    return self.market_cache.get_limit_up_pool(date_text)[0]
            except Exception:
                pass
            return None
        if date_text not in self._limit_up_pool_by_date_cache:
            items = None
            try:
                if self.market_cache.has_limit_up_pool(date_text):
                    items, _ = self.market_cache.get_limit_up_pool(date_text)
            except Exception:
                items = None
            self._limit_up_pool_by_date_cache[date_text] = items
        return self._limit_up_pool_by_date_cache[date_text]

    def _pulse_history(
        self,
        dates: list[str],
        selected_date: str,
        selected_items: list[dict],
        breadth_by_date: dict[str, dict],
        limit_up_stats: dict[str, dict] | None = None,
    ) -> dict:
        limit_up_stats = limit_up_stats or {}
        days = []
        pulse_dates = list(dates)
        while pulse_dates:
            leading = pulse_dates[0]
            leading_has_data = (
                self._cached_limit_up_pool(leading) is not None
                or (leading == selected_date and bool(selected_items))
            )
            if leading_has_data:
                break
            pulse_dates.pop(0)
        for date_text in reversed(pulse_dates[:30]):
            items = selected_items if date_text == selected_date else self._cached_limit_up_pool(date_text)
            if items is None:
                days.append(
                    {
                        "date": date_text,
                        "date_short": date_text[5:],
                        "available": False,
                        "boards": [
                            {"key": key, "label": label, "number": number, "count": None, "stocks": []}
                            for key, label, number in PULSE_BOARD_BUCKETS
                        ],
                    }
                )
            else:
                days.append(self._pulse_day(
                    date_text, items, breadth_by_date.get(date_text), limit_up_stats.get(date_text),
                ))

        maximum = max(
            (board["count"] or 0 for day in days for board in day["boards"]),
            default=1,
        ) or 1
        for day in days:
            for board in day["boards"]:
                count = board["count"]
                board["intensity"] = 0 if not count else max(1, min(5, round(count / maximum * 5)))

        selected = next((day for day in days if day["date"] == selected_date), None)
        if selected is None or not selected.get("available"):
            selected = next((day for day in reversed(days) if day.get("available")), None)
        return {
            "days": days,
            "coverage": sum(1 for day in days if day.get("available")),
            "window": len(days),
            "selected": selected,
            "selected_date": (selected or {}).get("date"),
            "board_rows": [dict(zip(("key", "label", "number"), bucket)) for bucket in PULSE_BOARD_BUCKETS],
        }

    @classmethod
    def _pool_metrics(cls, items: list[dict]) -> dict:
        total = len(items)
        multi = sum(1 for item in items if int(item.get("continue_day_cnt") or 0) >= 2)
        highest = max((int(item.get("continue_day_cnt") or 0) for item in items), default=0)
        total_seal = sum(float(item.get("seal_money") or 0) for item in items)
        max_seal = max((float(item.get("seal_money") or 0) for item in items), default=0)
        early = sum(1 for item in items if (item.get("limit_up_time") or "99:99") <= "10:00")
        return {
            "total": total,
            "first": total - multi,
            "multi": multi,
            "highest": highest,
            "higher_board": sum(1 for item in items if int(item.get("continue_day_cnt") or 0) >= 4),
            "early": early,
            "early_rate": round(early / total * 100, 1) if total else 0,
            "total_seal": cls._format_money(total_seal),
            "max_seal": cls._format_money(max_seal),
        }

    @staticmethod
    def _rating_label(value: float | None) -> str:
        if value is None:
            return "待计算"
        if value <= 1.5:
            return "冰点"
        if value <= 2.5:
            return "偏弱"
        if value <= 3.5:
            return "中性"
        if value <= 4.5:
            return "强势"
        return "高热"

    @classmethod
    def _emotion_snapshot(
        cls,
        date_text: str | None,
        items: list[dict],
        breadth: dict | None,
        status: str,
        empty_message: str = "该日情绪数据尚未归档",
        trend: dict | None = None,
    ) -> dict:
        pool_metrics = cls._pool_metrics(items)
        if not date_text or not breadth:
            return {
                "date": date_text or "—",
                "status": status,
                "available": False,
                "rating": None,
                "rating_text": "—",
                "rating_label": "待计算",
                "money_effect": None,
                "money_effect_text": "—",
                "empty_message": empty_message,
                "quality_status": "unavailable",
                "quality_label": status,
                **pool_metrics,
            }

        up_count = int(breadth.get("up_count") or 0)
        down_count = int(breadth.get("down_count") or 0)
        tradable_total = int(breadth.get("tradable_total") or 0)
        broken_count = int(breadth.get("broken_count") or 0)
        money_effect = up_count / (up_count + down_count) if up_count + down_count else None
        limit_rate = pool_metrics["total"] / tradable_total if tradable_total else 0

        if limit_rate < 0.009:
            rating = 1.0
        elif limit_rate < 0.014:
            rating = 2.0
        elif limit_rate < 0.021:
            rating = 3.0
        elif limit_rate < 0.03:
            rating = 4.0
        else:
            rating = 5.0
        if money_effect is not None:
            rating += 0.5 if money_effect >= 0.6 else (-0.5 if money_effect <= 0.4 else 0)
        rating += 0.5 if pool_metrics["higher_board"] >= 3 else (-0.5 if pool_metrics["higher_board"] == 0 else 0)
        if pool_metrics["total"] and broken_count / pool_metrics["total"] > 0.3:
            rating -= 0.5
        rating = max(1.0, min(5.0, rating))

        quality_status = str(breadth.get("quality_status") or "reconstructed")
        quality_labels = {
            "official_snapshot_final": "快照定稿",
            "official_snapshot_live": "实时快照",
            "reconstructed": "历史重建",
        }

        return {
            "date": date_text,
            "status": status,
            "available": True,
            "rating": rating,
            "rating_text": f"{rating:.1f}",
            "rating_label": cls._rating_label(rating),
            "money_effect": money_effect,
            "money_effect_text": f"{money_effect * 100:.1f}%" if money_effect is not None else "—",
            "up_count": up_count,
            "down_count": down_count,
            "flat_count": int(breadth.get("flat_count") or 0),
            "tradable_total": tradable_total,
            "invalid_count": int(breadth.get("invalid_count") or 0),
            "unknown_first_day_count": int(breadth.get("unknown_first_day_count") or 0),
            "broken_count": broken_count,
            # "official" = 同花顺 涨停统计's 炸板 count; "estimate" = OHLC
            # 触板未封 reconstruction (dates the vendor statistics don't cover).
            "broken_source": breadth.get("broken_source") or "estimate",
            "limit_down_count": int(breadth.get("limit_down_count") or 0),
            "quality_status": quality_status,
            "quality_label": quality_labels.get(quality_status, status),
            "quality_note": breadth.get("note"),
            # 两市成交总额 — a separate pipeline (daily_trend_breadth, see
            # get_trend_breadth) from everything else in this snapshot, so it
            # can be unavailable independently of breadth/pool data; None
            # here just means the template shows "—" for this one figure,
            # not that the whole day card is unavailable.
            "turnover_text": (trend or {}).get("turnover_text"),
            "turnover_ratio": (trend or {}).get("turnover_ratio"),
            "turnover_change_pct": (trend or {}).get("turnover_change_pct"),
            **pool_metrics,
        }

    @staticmethod
    def _comparison(previous: dict, selected: dict) -> dict:
        if not previous.get("available") or not selected.get("available"):
            return {"label": "等待完整数据", "tone": "neutral", "rating_delta": None, "effect_delta": None}
        rating_delta = round(float(selected["rating"]) - float(previous["rating"]), 1)
        effect_delta = round((float(selected["money_effect"]) - float(previous["money_effect"])) * 100, 1)
        if rating_delta >= 0.5 or effect_delta >= 8:
            label, tone = "情绪升温", "up"
        elif rating_delta <= -0.5 or effect_delta <= -8:
            label, tone = "情绪降温", "down"
        else:
            label, tone = "情绪震荡", "neutral"
        return {"label": label, "tone": tone, "rating_delta": rating_delta, "effect_delta": effect_delta}

    def _limit_pool_counts(self, trade_date: str | None, *, refresh: bool = False) -> dict | None:
        """跌停/炸板概况 for one trading day — a pure aggregate (counts + 炸板率),
        deliberately not a stock-by-stock list like limit_up_pool's own panel:
        市场情绪's job here is "how many, not which ones". 炸板率 (broken_count
        / (limit_up_count + broken_count)) reads as "of everything that tried
        to seal limit-up today, how much of it failed to hold" — a genuine
        sentiment signal distinct from the plain up/down breadth above it.

        refresh=True (the dashboard's own 刷新 button) re-fetches from the
        REST API first, same as limit_up_pool's own intraday refresh — without
        this, 刷新 during the trading day would silently leave this module
        showing whatever was last written by daily-close (i.e. yesterday's
        numbers) while everything else on the page genuinely updates."""
        if not trade_date:
            return None
        if refresh:
            for compute in (
                self.compute_limit_down_pool, self.compute_limit_break_pool, self.compute_limit_up_statistics,
            ):
                try:
                    compute(trade_date, refresh=True)
                except Exception:
                    pass  # supplementary data — fall back to whatever's cached rather than break the page
        up_items, _ = self.market_cache.get_limit_up_pool(trade_date)
        down_items, _ = self.market_cache.get_limit_down_pool(trade_date)
        break_items, _ = self.market_cache.get_limit_break_pool(trade_date)
        limit_up_count, limit_down_count, limit_break_count = len(up_items), len(down_items), len(break_items)
        attempted = limit_up_count + limit_break_count
        broken_rate_pct = round(limit_break_count / attempted * 100, 1) if attempted else None
        # Same 炸板率 as 涨停情绪脉冲 shows for this day: 同花顺's own
        # 1 - 封板率 (ST excluded) when stored, the pool ratio otherwise.
        stats = self.market_cache.get_limit_up_statistics_for_dates([trade_date]).get(trade_date)
        if stats and stats.get("seal_rate") is not None:
            broken_rate_pct = round((1 - float(stats["seal_rate"])) * 100, 1)
        return {
            "date": trade_date,
            "limit_up_count": limit_up_count,
            "limit_down_count": limit_down_count,
            "limit_break_count": limit_break_count,
            "broken_rate_pct": broken_rate_pct,
            "broken_rate_official": bool(stats and stats.get("seal_rate") is not None),
        }

    def get_dashboard(
        self,
        requested_date: str | None = None,
        query: str = "",
        board_filter: str = "all",
        theme_filter: str = "",
        refresh: bool = False,
    ) -> dict:
        try:
            pool, ladder, selected_date, dates, source, errors, session = self._load_envelopes(requested_date, refresh)
        except MarketDataError as exc:
            return {"fatal_error": str(exc), "selected_date": requested_date or "—"}

        items = pool.get("data", {}).get("item", []) or []
        ladder_items = ladder.get("data", {}).get("item", []) or []
        metrics = self._pool_metrics(items)

        try:
            selected_index = dates.index(selected_date)
        except ValueError:
            selected_index = 0
        previous_date = dates[selected_index + 1] if selected_index + 1 < len(dates) else None
        previous_pool = None
        if previous_date:
            try:
                previous_pool = self._load_pool_for_date(previous_date, refresh=False)
            except Exception as exc:
                errors.append(f"前一交易日涨停池：{exc}")

        snapshot_overrides: dict[str, dict] = {}
        if selected_date == session["today"]:
            current_breadth, snapshot_error = self._current_snapshot_breadth(session, refresh=refresh)
            if snapshot_error:
                errors.append(f"全市场快照：{snapshot_error}")
            if current_breadth:
                snapshot_overrides[selected_date] = current_breadth

        breadth_by_date, breadth_error = self._breadth_for_dates(
            dates,
            refresh=refresh,
            overrides=snapshot_overrides,
        )
        if breadth_error:
            errors.append(f"市场宽度：{breadth_error}")
        # Official 炸板 count replaces the OHLC 触板未封 estimate wherever
        # 同花顺's 涨停统计 has the day; the estimate stays as the fallback
        # (and is labelled as one). Copies, so nothing stored is touched.
        # Read straight from the store each time rather than cached in this
        # process: daily-close writes it from another process. All of
        # `dates`, not just the first 30: the pulse window skips a leading
        # day with no pool yet (today before the open), so it can reach past
        # dates[29]. The list is only a few dozen days.
        limit_up_stats = self.market_cache.get_limit_up_statistics_for_dates(dates)
        breadth_by_date = {
            date_text: (
                {**breadth, "broken_count": limit_up_stats[date_text]["open_count"], "broken_source": "official"}
                if breadth and date_text in limit_up_stats and limit_up_stats[date_text].get("open_count") is not None
                else ({**breadth, "broken_source": "estimate"} if breadth else breadth)
            )
            for date_text, breadth in breadth_by_date.items()
        }
        today_cn = session["today"]
        is_current_session = selected_date == today_cn and session["is_trading_day"]
        is_live = is_current_session and session["is_live"]
        if is_current_session and session["phase"] == "pre_market":
            selected_status = "盘前待开盘"
            selected_empty_message = "今日尚未开盘，先以前一交易日收盘数据作为基准"
        elif is_current_session:
            selected_status = session["label"]
            selected_empty_message = "今日快照尚未取得，刷新后将显示盘中市场情绪"
        else:
            selected_status = "历史重建"
            selected_empty_message = "该日情绪数据尚未归档"
        # Each card gets its own get_trend_breadth lookup rather than sharing
        # one value — 情绪对照's two dates don't always match structure_summary's
        # own anchor date (see get_today_market_context_view's comment on why
        # 情绪对照 and 题材主线's structure summary can legitimately disagree on
        # "today" before 15:10), so reusing either side's turnover figure for
        # the other would silently show the wrong day's number. A cheap,
        # cached read either way (get_trend_breadth never recomputes unless
        # asked to).
        selected_trend = self.get_trend_breadth(selected_date) if selected_date else None
        selected_emotion = self._emotion_snapshot(
            selected_date,
            items,
            breadth_by_date.get(selected_date),
            selected_status,
            selected_empty_message,
            trend=selected_trend,
        )
        previous_items = (previous_pool or {}).get("data", {}).get("item", []) or []
        previous_trend = self.get_trend_breadth(previous_date) if previous_date else None
        previous_emotion = self._emotion_snapshot(
            previous_date,
            previous_items,
            breadth_by_date.get(previous_date) if previous_date else None,
            "前一交易日收盘",
            trend=previous_trend,
        )
        pulse = self._pulse_history(dates, selected_date, items, breadth_by_date, limit_up_stats)
        # Stamp row["theme_label"] up front regardless of whether theme_strength
        # itself ends up served from the persisted cache below (which never
        # touches these row dicts) — the filter and template both depend on it.
        self._group_by_theme(items)
        theme_strength = self.get_theme_strength(
            selected_date,
            items,
            previous_date,
            previous_items,
            persist=bool(selected_emotion.get("available")) and not is_live,
            refresh=refresh,
        )
        if theme_strength.get("persistence_error"):
            errors.append(f"题材强度持久化：{theme_strength['persistence_error']}")

        filtered = items
        if theme_filter:
            filtered = [item for item in filtered if item.get("theme_label") == theme_filter]
        if board_filter == "first":
            filtered = [item for item in filtered if int(item.get("continue_day_cnt") or 0) <= 1]
        elif board_filter == "multi":
            filtered = [item for item in filtered if int(item.get("continue_day_cnt") or 0) >= 2]
        elif board_filter.isdigit():
            target = int(board_filter)
            filtered = [item for item in filtered if int(item.get("continue_day_cnt") or 0) == target]
        if query:
            needle = query.casefold()
            filtered = [
                item
                for item in filtered
                if needle in " ".join(
                    str(item.get(key) or "")
                    for key in ("name", "ticker", "thscode", "limit_up_reason", "continue_day_text")
                ).casefold()
            ]

        for item in filtered:
            item["seal_money_text"] = self._format_money(item.get("seal_money"))
            item["max_seal_money_text"] = self._format_money(item.get("max_seal_money"))

        timestamp = pool.get("data", {}).get("timestamp") or ladder.get("data", {}).get("timestamp")
        updated_at = (
            datetime.fromtimestamp(timestamp / 1000, SHANGHAI).strftime("%Y-%m-%d %H:%M:%S")
            if timestamp
            else "未知"
        )
        result = {
            "fatal_error": None,
            "selected_date": selected_date,
            "available_dates": dates,
            "is_latest_complete_day": selected_date == (dates[0] if dates else selected_date),
            "is_non_current_day": selected_date != today_cn,
            "session": session,
            "updated_at": updated_at,
            "source": source,
            "warnings": errors,
            "query": query,
            "board_filter": board_filter,
            "theme_filter": theme_filter,
            "metrics": metrics,
            "emotion": {
                "previous": previous_emotion,
                "selected": selected_emotion,
                "change": self._comparison(previous_emotion, selected_emotion),
                "is_live": is_live,
            },
            "limit_pool_summary": {
                "selected": self._limit_pool_counts(selected_date, refresh=refresh),
                "previous": self._limit_pool_counts(previous_date),
            },
            "themes": self._theme_counts(items),
            "overview_themes": self._theme_counts(items if selected_emotion.get("available") else previous_items),
            "dragon_tiger_theme": self.get_dragon_tiger_theme_aggregation(selected_date, refresh=refresh),
            "theme_strength": theme_strength,
            "ladder": self._ladder_for_date(ladder_items, selected_date),
            "trend": self._trend(ladder_items),
            "pulse": pulse,
            "pool": filtered,
            "pool_count": len(filtered),
        }
        return result
