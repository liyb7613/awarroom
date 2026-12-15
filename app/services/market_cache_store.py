from __future__ import annotations

import json
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Iterable
from zoneinfo import ZoneInfo

import duckdb


SHANGHAI = ZoneInfo("Asia/Shanghai")


class MarketCacheStore:
    """Self-owned local mirror of A-share symbols, daily bars and adjustment factors.

    Freely rebuildable from upstream REST data; holds no personal records, so it is
    kept in its own DuckDB file separate from the project's personal-data database.
    """

    def __init__(self, path: Path, *, read_only: bool = False):
        """read_only=True is for a multi-instance deployment where several
        processes share one copy of this file: only the one designated
        "writer" instance opens it read-write and runs the sync jobs (see
        MarketSyncRunner.run), every other instance's own app process opens
        it read_only so it can never contend for the write lock or corrupt
        data the others depend on. A read-only instance never creates the
        file/schema itself — it must already exist, written by the writer."""
        self.path = path
        self.read_only = read_only
        self._lock = threading.RLock()
        if not read_only:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._initialize()
            self._initialize_us()

    # DuckDB lets only one process hold this file at a time while a
    # read-write connection is open, and with two instances sharing it a
    # writer query and a reader query can land in the same instant. Both
    # open the file per query and finish in milliseconds, so the loser waits
    # briefly and tries again instead of failing the page. ~2.5s in all: long
    # enough to ride out the other side's query, short enough that a real
    # long holder (a daily-close bulk load) still surfaces as an error.
    LOCK_RETRY_DELAYS = (0.02, 0.05, 0.1, 0.2, 0.3, 0.4, 0.6, 0.8)

    def _connect(self):
        for delay in (*self.LOCK_RETRY_DELAYS, None):
            try:
                return duckdb.connect(str(self.path), read_only=self.read_only)
            except duckdb.IOException as exc:
                if delay is None or "lock" not in str(exc).lower():
                    raise
                time.sleep(delay)

    def run_readonly_sql(self, sql: str) -> list[dict]:
        """Run a read-only SQL string and return rows as dicts, keyed by column name.

        Lets pre-written .sql files (e.g. trend-breadth) run unchanged against this
        store: its v_symbol/v_daily/v_daily_qfq views match the column names those
        files already expect.
        """
        with self._lock, self._connect() as connection:
            cursor = connection.execute(sql)
            columns = [column[0] for column in cursor.description]
            return [dict(zip(columns, row)) for row in cursor.fetchall()]

    def _initialize(self) -> None:
        with self._lock, self._connect() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS symbols (
                    thscode VARCHAR PRIMARY KEY,
                    ticker VARCHAR NOT NULL,
                    name VARCHAR NOT NULL,
                    exchange VARCHAR NOT NULL,
                    is_st BOOLEAN NOT NULL DEFAULT FALSE,
                    pinyin_initials VARCHAR,
                    updated_at TIMESTAMPTZ NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_symbols_ticker ON symbols(ticker);

                -- One row per stock, refreshed on every daily close (see
                -- MarketSyncRunner.sync_valuations) rather than kept as
                -- history: PE/PB/PS/PCF move with today's close even
                -- though the financial figures behind them only change
                -- quarterly, so "yesterday's close" is what's worth
                -- caching here, not a trend. get_valuation_snapshot reads
                -- this table first and only falls back to a live per-
                -- ticker fetch when a thscode has no row here yet (a
                -- brand-new listing, or today's sync hasn't run/failed).
                CREATE TABLE IF NOT EXISTS stock_valuations (
                    thscode VARCHAR PRIMARY KEY,
                    pe_ttm DOUBLE,
                    pe_mrq DOUBLE,
                    pb_mrq DOUBLE,
                    ps_ttm DOUBLE,
                    pcf_ttm DOUBLE,
                    updated_at TIMESTAMPTZ NOT NULL
                );

                -- 筹码分布估算股本用的净资产（最新一期资产负债表的所有者权益合计）。
                -- 同花顺接口没有股本，股本 ≈ 市净率 × 净资产 ÷ 收盘价。净资产只能
                -- 一只一只查报表，所以收盘任务每天补查一批（sync_stock_equity），
                -- 一个季度内不重复查。holder_equity 为空表示查过但报表里没有。
                CREATE TABLE IF NOT EXISTS stock_equity (
                    thscode VARCHAR PRIMARY KEY,
                    holder_equity DOUBLE,
                    period_end DATE,
                    fetched_at TIMESTAMPTZ NOT NULL
                );

                CREATE TABLE IF NOT EXISTS daily_bars (
                    thscode VARCHAR NOT NULL,
                    trade_date DATE NOT NULL,
                    open DOUBLE,
                    high DOUBLE,
                    low DOUBLE,
                    close DOUBLE,
                    volume DOUBLE,
                    amount DOUBLE,
                    source VARCHAR NOT NULL,
                    synced_at TIMESTAMPTZ NOT NULL,
                    PRIMARY KEY (thscode, trade_date)
                );
                CREATE INDEX IF NOT EXISTS idx_daily_bars_date ON daily_bars(trade_date);

                CREATE TABLE IF NOT EXISTS adjustment_factors (
                    thscode VARCHAR NOT NULL,
                    ex_date DATE NOT NULL,
                    dividend_per_share DOUBLE NOT NULL DEFAULT 0,
                    per_share_bonus DOUBLE NOT NULL DEFAULT 0,
                    allotment_ratio DOUBLE NOT NULL DEFAULT 0,
                    allotment_price DOUBLE,
                    synced_at TIMESTAMPTZ NOT NULL,
                    PRIMARY KEY (thscode, ex_date)
                );

                -- Per-ticker-per-day facts daily_close maintains incrementally so
                -- breadth (and eventually VCP screening) never has to reconstruct
                -- forward-adjustment for the whole market from daily_bars +
                -- adjustment_factors on every request. qfq_close for a brand-new
                -- row is just that day's raw close (forward-adjustment anchors to
                -- the latest price, so the newest row is never itself adjusted);
                -- an adjustment event on a ticker rescales that ticker's own
                -- earlier rows (see rescale_breadth_facts_qfq), never the whole
                -- table. trading_day_no lets "is this ticker's first 5 days"
                -- checks stay a cheap comparison instead of a window function.
                CREATE TABLE IF NOT EXISTS daily_stock_breadth_facts (
                    thscode VARCHAR NOT NULL,
                    trade_date DATE NOT NULL,
                    open DOUBLE,
                    high DOUBLE,
                    low DOUBLE,
                    close DOUBLE,
                    qfq_close DOUBLE,
                    qfq_prior_close DOUBLE,
                    reference_price DOUBLE,
                    trading_day_no INTEGER NOT NULL,
                    synced_at TIMESTAMPTZ NOT NULL,
                    PRIMARY KEY (thscode, trade_date)
                );

                CREATE TABLE IF NOT EXISTS sync_state (
                    dataset VARCHAR PRIMARY KEY,
                    last_synced_at TIMESTAMPTZ NOT NULL,
                    last_covered_date DATE,
                    row_count INTEGER,
                    status VARCHAR NOT NULL,
                    note VARCHAR
                );

                CREATE TABLE IF NOT EXISTS limit_up_pool (
                    trade_date DATE NOT NULL,
                    thscode VARCHAR NOT NULL,
                    ticker VARCHAR NOT NULL,
                    name VARCHAR NOT NULL,
                    is_st BOOLEAN NOT NULL DEFAULT FALSE,
                    is_new BOOLEAN NOT NULL DEFAULT FALSE,
                    last_price DOUBLE,
                    price_change_ratio_pct DOUBLE,
                    limit_up_time VARCHAR,
                    limit_up_reason VARCHAR,
                    continue_day_text VARCHAR,
                    continue_day_cnt INTEGER,
                    seal_money DOUBLE,
                    max_seal_money DOUBLE,
                    source_timestamp BIGINT,
                    synced_at TIMESTAMPTZ NOT NULL,
                    PRIMARY KEY (trade_date, thscode)
                );

                CREATE TABLE IF NOT EXISTS limit_down_pool (
                    trade_date DATE NOT NULL,
                    thscode VARCHAR NOT NULL,
                    ticker VARCHAR NOT NULL,
                    name VARCHAR NOT NULL,
                    last_price DOUBLE,
                    price_change_ratio_pct DOUBLE,
                    first_limit_time VARCHAR,
                    last_limit_time VARCHAR,
                    turnover_ratio_pct DOUBLE,
                    source_timestamp BIGINT,
                    synced_at TIMESTAMPTZ NOT NULL,
                    PRIMARY KEY (trade_date, thscode)
                );

                CREATE TABLE IF NOT EXISTS limit_break_pool (
                    trade_date DATE NOT NULL,
                    thscode VARCHAR NOT NULL,
                    ticker VARCHAR NOT NULL,
                    name VARCHAR NOT NULL,
                    last_price DOUBLE,
                    price_change_ratio_pct DOUBLE,
                    open_times INTEGER,
                    turnover_ratio_pct DOUBLE,
                    turnover DOUBLE,
                    source_timestamp BIGINT,
                    synced_at TIMESTAMPTZ NOT NULL,
                    PRIMARY KEY (trade_date, thscode)
                );

                -- 同花顺 official 涨停统计, one row per trading day. Unlike
                -- the pools above the vendor serves any date in the last
                -- year, so history can be backfilled. Counts exclude ST
                -- stocks (vendor's own rule). tier_* columns hold the
                -- one/two/three/four/five_plus tiers; promotion rates are
                -- fractions (0.25 = 25%), NULL where the vendor gives none.
                CREATE TABLE IF NOT EXISTS daily_limit_up_statistics (
                    trade_date DATE PRIMARY KEY,
                    seal_rate DOUBLE,
                    open_count INTEGER,
                    limit_up_count INTEGER,
                    touched_count INTEGER,
                    tier_one_count INTEGER,
                    tier_two_count INTEGER,
                    tier_three_count INTEGER,
                    tier_four_count INTEGER,
                    tier_five_plus_count INTEGER,
                    tier_two_promotion DOUBLE,
                    tier_three_promotion DOUBLE,
                    tier_four_promotion DOUBLE,
                    tier_five_plus_promotion DOUBLE,
                    exact_boards_json VARCHAR,
                    source_timestamp BIGINT,
                    synced_at TIMESTAMPTZ NOT NULL
                );

                -- 同花顺热股榜 (24-hour list), top 30, one set of rows per
                -- trading day. Only finished days are stored: the vendor's
                -- list for today keeps moving until midnight. History
                -- reaches back one year, so it can be backfilled.
                CREATE TABLE IF NOT EXISTS daily_hot_stocks (
                    trade_date DATE NOT NULL,
                    thscode VARCHAR NOT NULL,
                    ticker VARCHAR,
                    name VARCHAR,
                    rank INTEGER NOT NULL,
                    synced_at TIMESTAMPTZ NOT NULL,
                    PRIMARY KEY (trade_date, thscode)
                );

                -- 同花顺当日个股异动原因. The vendor serves today only (it
                -- empties at midnight), so this table IS the history: it
                -- starts the day the feature shipped. One row per stock per
                -- tag; a stock can carry several tags on one day. Fetches
                -- merge into the day (see upsert_anomalies), never replace.
                CREATE TABLE IF NOT EXISTS daily_anomalies (
                    trade_date DATE NOT NULL,
                    thscode VARCHAR NOT NULL,
                    ticker VARCHAR,
                    name VARCHAR,
                    tag_name VARCHAR NOT NULL,
                    analysis_content VARCHAR,
                    keywords_json VARCHAR,
                    synced_at TIMESTAMPTZ NOT NULL,
                    PRIMARY KEY (trade_date, thscode, tag_name)
                );

                -- 龙虎榜 (dragon-tiger list) -- unlike the three pools above,
                -- this vendor endpoint is NOT today-only (window is one
                -- year), so it's fetched lazily on page view rather than
                -- wired into daily-close. A stock can appear more than once
                -- for the same day under different listing criteria (e.g.
                -- both a 1-day and a 3-day cumulative move threshold), each
                -- with its own buy/sell figures -- range_days is what
                -- distinguishes those rows, so it has to be part of the key
                -- rather than just (trade_date, thscode).
                CREATE TABLE IF NOT EXISTS daily_dragon_tiger (
                    trade_date DATE NOT NULL,
                    thscode VARCHAR NOT NULL,
                    ticker VARCHAR NOT NULL,
                    name VARCHAR NOT NULL,
                    change_pct DOUBLE,
                    net_value DOUBLE,
                    net_rate DOUBLE,
                    buy_value DOUBLE,
                    sell_value DOUBLE,
                    org_net_value DOUBLE,
                    hot_money_net_value DOUBLE,
                    hot_rank INTEGER,
                    range_days INTEGER NOT NULL DEFAULT 1,
                    limit_reason VARCHAR,
                    concept_names VARCHAR,
                    -- "+"-joined named 游资 entities active on this stock
                    -- that day (e.g. "宁波桑田路+欢乐海岸") -- comes from a
                    -- SEPARATE board_type="hot_money" fetch, not this row's
                    -- own source call (see MarketDataService._refresh_dragon_tiger).
                    hot_money_names VARCHAR,
                    source_timestamp BIGINT,
                    synced_at TIMESTAMPTZ NOT NULL,
                    PRIMARY KEY (trade_date, thscode, range_days)
                );

                CREATE TABLE IF NOT EXISTS daily_vcp_candidates (
                    trade_date DATE NOT NULL,
                    thscode VARCHAR NOT NULL,
                    ticker VARCHAR NOT NULL,
                    name VARCHAR NOT NULL,
                    contraction_count INTEGER NOT NULL,
                    last_depth_pct DOUBLE,
                    tightness_pct DOUBLE,
                    pivot_price DOUBLE,
                    distance_to_pivot_pct DOUBLE,
                    matched_start DATE,
                    matched_end DATE,
                    pattern_path_json VARCHAR,
                    synced_at TIMESTAMPTZ NOT NULL,
                    PRIMARY KEY (trade_date, thscode)
                );

                -- Shared by every LOCALLY-computed screener strategy added after
                -- VCP (see app/services/screener_strategies.py's registry) —
                -- one generic table instead of a bespoke one per strategy, since
                -- unlike VCP (which predates this and stays as its own table
                -- rather than risk migrating shipped, working code), each new
                -- strategy's own detail shape differs (new_high_low's window
                -- flags vs a future volume-surge strategy's ratio, say) and
                -- doesn't need its own typed columns to be queried by this app
                -- — only ever read back by strategy_key, never joined/filtered
                -- on individual detail fields in SQL. score is a generic
                -- sortable ranking value each strategy defines for itself
                -- (e.g. how many days' history a new-high spans); detail_json
                -- carries whatever else that strategy's own UI wants to show.
                CREATE TABLE IF NOT EXISTS daily_screener_candidates (
                    strategy_key VARCHAR NOT NULL,
                    trade_date DATE NOT NULL,
                    thscode VARCHAR NOT NULL,
                    ticker VARCHAR NOT NULL,
                    name VARCHAR NOT NULL,
                    score DOUBLE,
                    detail_json VARCHAR NOT NULL,
                    synced_at TIMESTAMPTZ NOT NULL,
                    PRIMARY KEY (strategy_key, trade_date, thscode)
                );

                -- 策略回测用的历史信号：每个策略每天选出了哪些股票（含 VCP、筹码突破），
                -- 和侧栏用的 daily_screener_candidates 分开——过去的日子是补算出来的，
                -- 筹码突破存的是放宽到 25% 集中度的结果，都不该出现在侧栏里。
                -- backtest_scan_days 记录哪些 (策略, 日期) 已经算过（当天可能一只都没选出）。
                CREATE TABLE IF NOT EXISTS backtest_signals (
                    strategy_key VARCHAR NOT NULL,
                    trade_date DATE NOT NULL,
                    thscode VARCHAR NOT NULL,
                    score DOUBLE,
                    detail_json VARCHAR NOT NULL,
                    PRIMARY KEY (strategy_key, trade_date, thscode)
                );
                CREATE TABLE IF NOT EXISTS backtest_scan_days (
                    strategy_key VARCHAR NOT NULL,
                    trade_date DATE NOT NULL,
                    signal_count INTEGER NOT NULL,
                    scanned_at TIMESTAMPTZ NOT NULL,
                    PRIMARY KEY (strategy_key, trade_date)
                );

                -- VCP 计划的全市场部分（候选、强度排名、突破笔数），收盘任务每天算一次存这里，
                -- 页面和提醒邮件只读，见 vcp_plan.build_market_snapshot。
                CREATE TABLE IF NOT EXISTS vcp_plan_snapshots (
                    trade_date DATE PRIMARY KEY,
                    payload_json VARCHAR NOT NULL,
                    computed_at TIMESTAMPTZ NOT NULL
                );

                CREATE TABLE IF NOT EXISTS concept_catalog (
                    thscode VARCHAR PRIMARY KEY,
                    name VARCHAR NOT NULL,
                    synced_at TIMESTAMPTZ NOT NULL
                );

                CREATE TABLE IF NOT EXISTS concept_membership (
                    thscode VARCHAR NOT NULL,
                    concept_thscode VARCHAR NOT NULL,
                    concept_name VARCHAR NOT NULL,
                    synced_at TIMESTAMPTZ NOT NULL,
                    PRIMARY KEY (thscode, concept_thscode)
                );
                CREATE INDEX IF NOT EXISTS idx_concept_membership_thscode ON concept_membership(thscode);

                CREATE TABLE IF NOT EXISTS industry_catalog (
                    thscode VARCHAR PRIMARY KEY,
                    name VARCHAR NOT NULL,
                    level INTEGER NOT NULL,
                    synced_at TIMESTAMPTZ NOT NULL
                );

                CREATE TABLE IF NOT EXISTS industry_membership (
                    thscode VARCHAR NOT NULL,
                    industry_thscode VARCHAR NOT NULL,
                    industry_name VARCHAR NOT NULL,
                    level INTEGER NOT NULL,
                    synced_at TIMESTAMPTZ NOT NULL,
                    PRIMARY KEY (thscode, industry_thscode)
                );
                CREATE INDEX IF NOT EXISTS idx_industry_membership_thscode ON industry_membership(thscode);

                -- Market-wide trend breadth (顶背离/新高新低/均线上方家数等), purely
                -- derived from daily_bars via app/sql/trend_breadth_*.sql — same value
                -- for every user, so it belongs here rather than in the personal store.
                -- See MarketDataService.get_trend_breadth for the read-before-compute
                -- caller that owns this table's read_only handling.
                CREATE TABLE IF NOT EXISTS daily_trend_breadth (
                    trade_date DATE PRIMARY KEY,
                    calculated_at TIMESTAMPTZ NOT NULL,
                    source_type VARCHAR NOT NULL,
                    source_last_date DATE NOT NULL,
                    calculation_version VARCHAR NOT NULL,
                    traded_count INTEGER NOT NULL,
                    eligible_50 INTEGER NOT NULL,
                    new_high_50 INTEGER NOT NULL,
                    new_low_50 INTEGER NOT NULL,
                    eligible_120 INTEGER NOT NULL,
                    new_high_120 INTEGER NOT NULL,
                    new_low_120 INTEGER NOT NULL,
                    eligible_250 INTEGER NOT NULL,
                    new_high_250 INTEGER NOT NULL,
                    new_low_250 INTEGER NOT NULL,
                    eligible_ma20 INTEGER NOT NULL,
                    above_ma20 INTEGER NOT NULL,
                    eligible_ma50 INTEGER NOT NULL,
                    above_ma50 INTEGER NOT NULL,
                    eligible_ma120 INTEGER NOT NULL,
                    above_ma120 INTEGER NOT NULL,
                    turnover DOUBLE NOT NULL,
                    turnover_ma20 DOUBLE
                );

                CREATE TABLE IF NOT EXISTS daily_trend_signals (
                    trade_date DATE NOT NULL,
                    thscode VARCHAR NOT NULL,
                    ticker VARCHAR,
                    name VARCHAR,
                    signal_side VARCHAR NOT NULL,
                    close_price DOUBLE,
                    change_pct DOUBLE,
                    amount DOUBLE,
                    new_high_50 BOOLEAN NOT NULL,
                    new_high_120 BOOLEAN NOT NULL,
                    new_high_250 BOOLEAN NOT NULL,
                    new_low_50 BOOLEAN NOT NULL,
                    new_low_120 BOOLEAN NOT NULL,
                    new_low_250 BOOLEAN NOT NULL,
                    PRIMARY KEY (trade_date, thscode, signal_side)
                );

                -- Theme/题材 momentum scoring, purely derived from the limit-up
                -- pool + concept data (both already public above) — same value
                -- for every user, same reasoning as daily_trend_breadth.
                CREATE TABLE IF NOT EXISTS daily_theme_strength (
                    trade_date DATE NOT NULL,
                    theme VARCHAR NOT NULL,
                    calculated_at TIMESTAMPTZ NOT NULL,
                    source_type VARCHAR NOT NULL,
                    calculation_version VARCHAR NOT NULL,
                    previous_trade_date DATE,
                    limit_up_count INTEGER NOT NULL,
                    previous_limit_up_count INTEGER NOT NULL,
                    first_board_count INTEGER NOT NULL,
                    multi_board_count INTEGER NOT NULL,
                    max_board INTEGER NOT NULL,
                    early_count INTEGER NOT NULL,
                    retained_count INTEGER NOT NULL,
                    seal_money DOUBLE NOT NULL,
                    rank_order INTEGER NOT NULL,
                    PRIMARY KEY (trade_date, theme)
                );

                CREATE TABLE IF NOT EXISTS daily_theme_members (
                    trade_date DATE NOT NULL,
                    theme VARCHAR NOT NULL,
                    thscode VARCHAR NOT NULL,
                    ticker VARCHAR,
                    name VARCHAR,
                    board_count INTEGER NOT NULL,
                    limit_up_time VARCHAR,
                    seal_money DOUBLE,
                    limit_up_reason VARCHAR,
                    PRIMARY KEY (trade_date, theme, thscode)
                );

                -- 连板天梯 (limit-up ladder): one row per stock per board-tier
                -- per date. Same shape as daily_theme_members — one category
                -- (board_key, e.g. "two_board") has many member stocks, stored
                -- as flat date-scoped rows, re-grouped into {board_key:
                -- [stocks]} on read (see replace_ladder_for_date/
                -- get_ladder_window). Used to live as a plain JSON file
                -- (data/limit-up-ladder.json) — that file got accidentally
                -- committed to git, so every deploy's `git checkout -f`
                -- silently reverted it to a stale snapshot. Storing it here
                -- instead means: never git-trackable by accident (this whole
                -- file already is), and per-date DELETE+INSERT means a
                -- narrower future API response (missing recent dates) simply
                -- never touches older dates' already-good rows — the
                -- "regressed to stale data" bug class is structurally
                -- impossible here, not just guarded against.
                CREATE TABLE IF NOT EXISTS daily_limit_up_ladder_members (
                    trade_date DATE NOT NULL,
                    board_key VARCHAR NOT NULL,
                    row_order INTEGER NOT NULL,
                    thscode VARCHAR NOT NULL,
                    ticker VARCHAR,
                    name VARCHAR,
                    board_num INTEGER,
                    seal_nextday BOOLEAN,
                    sign_level INTEGER,
                    source_timestamp BIGINT,
                    synced_at TIMESTAMPTZ NOT NULL,
                    PRIMARY KEY (trade_date, board_key, thscode)
                );

                -- 交易日历: a trading day, once confirmed, is a permanent
                -- historical fact that never needs revision or removal — this
                -- table is upsert-only by design (see upsert_trading_calendar),
                -- no replace/delete method exists for it at all. Same
                -- "used to be a plain JSON file, accidentally git-tracked"
                -- history as the ladder table above.
                CREATE TABLE IF NOT EXISTS trading_calendar (
                    trade_date DATE PRIMARY KEY,
                    synced_at TIMESTAMPTZ NOT NULL
                );

                -- Closing snapshot (market-wide breadth: up/down/flat counts,
                -- limit-up/limit-down/broken counts). Unlike everything else in
                -- this store, the "final" row must be captured LIVE at close to
                -- match 同花顺's own official numbers exactly — reconstructing it
                -- afterward from daily_bars (see market_data.py's
                -- historical_reconstruction path) only gets an approximation,
                -- since 同花顺's own internal classification algorithm isn't
                -- known. So only the designated writer instance ever captures
                -- this; every other instance only ever reads it.
                CREATE TABLE IF NOT EXISTS market_snapshot_runs (
                    run_id VARCHAR PRIMARY KEY,
                    trade_date DATE NOT NULL,
                    captured_at TIMESTAMPTZ NOT NULL,
                    source_timestamp BIGINT,
                    market_phase VARCHAR NOT NULL,
                    source_type VARCHAR NOT NULL,
                    is_final BOOLEAN NOT NULL,
                    total_count INTEGER NOT NULL,
                    up_count INTEGER NOT NULL,
                    down_count INTEGER NOT NULL,
                    flat_count INTEGER NOT NULL,
                    invalid_count INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS market_snapshot_items (
                    trade_date DATE NOT NULL,
                    thscode VARCHAR NOT NULL,
                    ticker VARCHAR,
                    captured_at TIMESTAMPTZ NOT NULL,
                    last_price DOUBLE,
                    prev_price DOUBLE,
                    price_change DOUBLE,
                    price_change_ratio_pct DOUBLE,
                    open_price DOUBLE,
                    high_price DOUBLE,
                    low_price DOUBLE,
                    volume DOUBLE,
                    turnover DOUBLE,
                    PRIMARY KEY (trade_date, thscode)
                );

                CREATE UNIQUE INDEX IF NOT EXISTS uq_market_snapshot_run_date_finality
                ON market_snapshot_runs(trade_date, is_final);

                CREATE TABLE IF NOT EXISTS market_breadth_daily (
                    trade_date DATE PRIMARY KEY,
                    captured_at TIMESTAMPTZ NOT NULL,
                    source_type VARCHAR NOT NULL,
                    quality_status VARCHAR NOT NULL,
                    is_final BOOLEAN NOT NULL,
                    total_count INTEGER NOT NULL,
                    tradable_total INTEGER NOT NULL,
                    up_count INTEGER NOT NULL,
                    down_count INTEGER NOT NULL,
                    flat_count INTEGER NOT NULL,
                    invalid_count INTEGER NOT NULL,
                    unknown_first_day_count INTEGER NOT NULL DEFAULT 0,
                    broken_count INTEGER,
                    limit_down_count INTEGER,
                    note VARCHAR
                );

                CREATE OR REPLACE VIEW v_symbol AS
                    SELECT thscode, ticker, name, exchange, is_st FROM symbols;

                CREATE OR REPLACE VIEW v_daily AS
                    SELECT thscode, trade_date AS date, open, high, low, close, volume, amount
                    FROM daily_bars;

                CREATE OR REPLACE VIEW raw_adjustment_events AS
                    SELECT thscode, ex_date, dividend_per_share, per_share_bonus,
                           allotment_ratio AS rights_ratio, allotment_price AS rights_price
                    FROM adjustment_factors;

                -- Forward-adjusted (前复权) OHLC: anchored to the latest raw price, older
                -- prices scaled down by the cumulative effect of every later dividend/bonus/
                -- allotment event, so the series has no artificial jump across an ex-date.
                -- Events with an ex_date still in the future are excluded: dividend plans
                -- sync into adjustment_factors as soon as they're announced, days or weeks
                -- before the exchange actually cuts the price on the ex-date, so adjusting
                -- for one early would discount recent history against a still-unadjusted
                -- live/current price and create a fake gap right at "today".
                CREATE OR REPLACE VIEW v_daily_qfq AS
                    WITH event_factor AS (
                        SELECT af.thscode, af.ex_date,
                               (pc.close - af.dividend_per_share + af.allotment_ratio * COALESCE(af.allotment_price, 0))
                                 / NULLIF(pc.close * (1 + af.per_share_bonus + af.allotment_ratio), 0) AS factor
                        FROM adjustment_factors af
                        JOIN LATERAL (
                            SELECT close FROM daily_bars b
                            WHERE b.thscode = af.thscode AND b.trade_date < af.ex_date
                            ORDER BY b.trade_date DESC LIMIT 1
                        ) pc ON true
                        WHERE pc.close IS NOT NULL AND pc.close > 0
                          AND af.ex_date <= CAST((current_timestamp AT TIME ZONE 'Asia/Shanghai') AS DATE)
                    ),
                    event_cum_factor AS (
                        SELECT thscode, ex_date,
                               EXP(SUM(LN(factor)) OVER (
                                   PARTITION BY thscode ORDER BY ex_date DESC
                                   ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
                               )) AS cum_factor
                        FROM event_factor
                        WHERE factor > 0
                    )
                    SELECT b.thscode, b.trade_date AS date,
                           b.open * COALESCE(nf.cum_factor, 1) AS open,
                           b.high * COALESCE(nf.cum_factor, 1) AS high,
                           b.low * COALESCE(nf.cum_factor, 1) AS low,
                           b.close * COALESCE(nf.cum_factor, 1) AS close,
                           b.volume, b.amount
                    FROM daily_bars b
                    LEFT JOIN LATERAL (
                        SELECT cum_factor FROM event_cum_factor cf
                        WHERE cf.thscode = b.thscode AND cf.ex_date > b.trade_date
                        ORDER BY cf.ex_date ASC LIMIT 1
                    ) nf ON true;
                """
            )
            # daily_vcp_candidates already existed (pre-dating pattern_path_json)
            # on this app's own database before this column was added.
            connection.execute(
                "ALTER TABLE daily_vcp_candidates ADD COLUMN IF NOT EXISTS pattern_path_json VARCHAR"
            )
            # Same story for symbols/pinyin_initials — DuckDB ALTER TABLE ADD
            # COLUMN always appends at the physical end regardless of where
            # it sits in the CREATE TABLE text above, so upsert_symbols below
            # uses an explicit column list rather than positional VALUES (see
            # that same lesson learned the hard way on daily_vcp_candidates).
            connection.execute(
                "ALTER TABLE symbols ADD COLUMN IF NOT EXISTS pinyin_initials VARCHAR"
            )
            # Same story again for daily_dragon_tiger/hot_money_names, added
            # after that table already existed on dev/prod databases from
            # this feature's first cut -- replace_dragon_tiger's INSERT
            # below uses an explicit column list specifically because of
            # this (ALTER TABLE ADD COLUMN always appends physically at the
            # end, wherever this column sits in the CREATE TABLE text above).
            connection.execute(
                "ALTER TABLE daily_dragon_tiger ADD COLUMN IF NOT EXISTS hot_money_names VARCHAR"
            )

    def get_symbol_map(self) -> dict[str, dict]:
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                "SELECT thscode, ticker, name, exchange, is_st, pinyin_initials FROM symbols"
            ).fetchall()
        return {
            thscode: {
                "thscode": thscode, "ticker": ticker, "name": name, "exchange": exchange,
                "is_st": is_st, "pinyin_initials": pinyin_initials or "",
            }
            for thscode, ticker, name, exchange, is_st, pinyin_initials in rows
        }

    def get_sync_state(self, dataset: str) -> dict | None:
        with self._lock, self._connect() as connection:
            row = connection.execute(
                """SELECT dataset, last_synced_at, last_covered_date, row_count, status, note
                   FROM sync_state WHERE dataset = ?""",
                [dataset],
            ).fetchone()
        if not row:
            return None
        keys = ("dataset", "last_synced_at", "last_covered_date", "row_count", "status", "note")
        return dict(zip(keys, row))

    def record_sync(
        self, *, dataset: str, last_covered_date: str | None, row_count: int,
        status: str, note: str = "",
    ) -> None:
        with self._lock, self._connect() as connection:
            connection.execute(
                """INSERT INTO sync_state VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT (dataset) DO UPDATE SET
                       last_synced_at = excluded.last_synced_at,
                       last_covered_date = excluded.last_covered_date,
                       row_count = excluded.row_count,
                       status = excluded.status,
                       note = excluded.note""",
                [dataset, datetime.now(SHANGHAI), last_covered_date, row_count, status, note],
            )

    def upsert_symbols(self, rows: list[dict]) -> int:
        if not rows:
            return 0
        now = datetime.now(SHANGHAI)
        params = [
            [
                row["thscode"], row["ticker"], row["name"], row["exchange"],
                bool(row.get("is_st", False)), row.get("pinyin_initials") or None, now,
            ]
            for row in rows
        ]
        with self._lock, self._connect() as connection:
            # Explicit column list — pinyin_initials was added to this
            # already-existing table via ALTER TABLE ADD COLUMN, which
            # always appends at the physical end regardless of where it
            # sits in the CREATE TABLE text, so a positional VALUES list
            # would silently misalign here (same lesson as
            # daily_vcp_candidates earlier).
            connection.executemany(
                """INSERT INTO symbols (thscode, ticker, name, exchange, is_st, pinyin_initials, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT (thscode) DO UPDATE SET
                       ticker = excluded.ticker, name = excluded.name, exchange = excluded.exchange,
                       is_st = excluded.is_st, pinyin_initials = excluded.pinyin_initials,
                       updated_at = excluded.updated_at""",
                params,
            )
        return len(params)

    def upsert_valuations(self, rows: list[dict]) -> int:
        if not rows:
            return 0
        now = datetime.now(SHANGHAI)
        params = [
            [
                row["thscode"], row.get("pe_ttm"), row.get("pe_mrq"),
                row.get("pb_mrq"), row.get("ps_ttm"), row.get("pcf_ttm"), now,
            ]
            for row in rows
        ]
        with self._lock, self._connect() as connection:
            connection.executemany(
                """INSERT INTO stock_valuations (thscode, pe_ttm, pe_mrq, pb_mrq, ps_ttm, pcf_ttm, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT (thscode) DO UPDATE SET
                       pe_ttm = excluded.pe_ttm, pe_mrq = excluded.pe_mrq, pb_mrq = excluded.pb_mrq,
                       ps_ttm = excluded.ps_ttm, pcf_ttm = excluded.pcf_ttm, updated_at = excluded.updated_at""",
                params,
            )
        return len(params)

    def upsert_stock_equity(self, rows: list[dict]) -> int:
        """rows: {thscode, holder_equity, period_end}（见 stock_equity 表注释）。"""
        if not rows:
            return 0
        now = datetime.now(SHANGHAI)
        params = [[row["thscode"], row.get("holder_equity"), row.get("period_end"), now] for row in rows]
        with self._lock, self._connect() as connection:
            connection.executemany(
                """INSERT INTO stock_equity (thscode, holder_equity, period_end, fetched_at) VALUES (?, ?, ?, ?)
                   ON CONFLICT (thscode) DO UPDATE SET holder_equity = excluded.holder_equity,
                       period_end = excluded.period_end, fetched_at = excluded.fetched_at""",
                params,
            )
        return len(params)

    def get_stock_equity(self, thscodes: list[str] | None = None) -> dict[str, dict]:
        """{thscode: {holder_equity, period_end, fetched_at}}；thscodes 为 None 时返回全部。
        只读实例上表可能还没建，返回空。"""
        sql = "SELECT thscode, holder_equity, period_end, fetched_at FROM stock_equity"
        params: list = []
        if thscodes is not None:
            if not thscodes:
                return {}
            sql += f" WHERE thscode IN ({','.join('?' for _ in thscodes)})"
            params = list(thscodes)
        try:
            with self._lock, self._connect() as connection:
                rows = connection.execute(sql, params).fetchall()
        except duckdb.CatalogException:
            return {}
        return {
            row[0]: {"holder_equity": row[1], "period_end": str(row[2]) if row[2] else None, "fetched_at": row[3]}
            for row in rows
        }

    def get_pb_and_raw_close(self, thscodes: list[str], trade_date: str) -> dict[str, dict]:
        """{thscode: {pb_mrq, close}}：估值表里的市净率 + 当天原始（不复权）收盘价，
        给筹码分布估算股本用。"""
        if not thscodes:
            return {}
        placeholders = ",".join("?" for _ in thscodes)
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                f"""SELECT b.thscode, v.pb_mrq, b.close
                    FROM daily_bars b LEFT JOIN stock_valuations v ON v.thscode = b.thscode
                    WHERE b.trade_date = ? AND b.thscode IN ({placeholders})""",
                [trade_date, *thscodes],
            ).fetchall()
        return {row[0]: {"pb_mrq": row[1], "close": row[2]} for row in rows}

    def get_valuation(self, thscode: str) -> dict | None:
        """Today's-daily-close-synced valuation for one stock (see
        upsert_valuations/MarketSyncRunner.sync_valuations) — None if this
        thscode has never been synced (a brand-new listing, or a sync that
        hasn't run/failed yet), letting the caller fall back to a live
        per-ticker fetch only in that narrower case."""
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT pe_ttm, pe_mrq, pb_mrq, ps_ttm, pcf_ttm FROM stock_valuations WHERE thscode = ?",
                [thscode],
            ).fetchone()
        if row is None:
            return None
        return {"pe_ttm": row[0], "pe_mrq": row[1], "pb_mrq": row[2], "ps_ttm": row[3], "pcf_ttm": row[4]}

    def upsert_daily_bars(self, rows: list[dict], *, source: str) -> int:
        if not rows:
            return 0
        now = datetime.now(SHANGHAI)
        params = [
            [
                row["thscode"], row["trade_date"], row.get("open"), row.get("high"),
                row.get("low"), row.get("close"), row.get("volume"), row.get("amount"), source, now,
            ]
            for row in rows
        ]
        with self._lock, self._connect() as connection:
            connection.executemany(
                """INSERT INTO daily_bars VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT (thscode, trade_date) DO UPDATE SET
                       open = excluded.open, high = excluded.high, low = excluded.low,
                       close = excluded.close, volume = excluded.volume, amount = excluded.amount,
                       source = excluded.source, synced_at = excluded.synced_at""",
                params,
            )
        return len(params)

    def bulk_load_daily_bars_from_parquet(self, path: Path, *, source: str) -> int:
        """Load a market-dump daily-k Parquet file (thscode/date_ms/*_price/volume/turnover) directly via SQL.

        Uses DuckDB's own Parquet reader instead of Python row loops: the full-market
        dump is ~9.4M rows, far too slow to marshal through executemany.
        """
        now = datetime.now(SHANGHAI)
        with self._lock, self._connect() as connection:
            row_count = connection.execute("SELECT COUNT(*) FROM read_parquet(?)", [str(path)]).fetchone()[0]
            connection.execute(
                """
                INSERT INTO daily_bars (thscode, trade_date, open, high, low, close, volume, amount, source, synced_at)
                SELECT thscode,
                       CAST(to_timestamp(date_ms / 1000.0) AT TIME ZONE 'Asia/Shanghai' AS DATE),
                       open_price, high_price, low_price, close_price, volume, turnover, ?, ?
                FROM read_parquet(?)
                ON CONFLICT (thscode, trade_date) DO UPDATE SET
                    open = excluded.open, high = excluded.high, low = excluded.low, close = excluded.close,
                    volume = excluded.volume, amount = excluded.amount,
                    source = excluded.source, synced_at = excluded.synced_at
                """,
                [source, now, str(path)],
            )
        return row_count

    def bulk_load_adjustment_factors_from_parquet(self, path: Path) -> int:
        now = datetime.now(SHANGHAI)
        with self._lock, self._connect() as connection:
            row_count = connection.execute("SELECT COUNT(*) FROM read_parquet(?)", [str(path)]).fetchone()[0]
            connection.execute(
                """
                INSERT INTO adjustment_factors
                    (thscode, ex_date, dividend_per_share, per_share_bonus, allotment_ratio, allotment_price, synced_at)
                SELECT thscode,
                       CAST(to_timestamp(ex_date_ms / 1000.0) AT TIME ZONE 'Asia/Shanghai' AS DATE),
                       dividend_per_share, per_share_bonus, allotment_ratio, allotment_price, ?
                FROM read_parquet(?)
                ON CONFLICT (thscode, ex_date) DO UPDATE SET
                    dividend_per_share = excluded.dividend_per_share, per_share_bonus = excluded.per_share_bonus,
                    allotment_ratio = excluded.allotment_ratio, allotment_price = excluded.allotment_price,
                    synced_at = excluded.synced_at
                """,
                [now, str(path)],
            )
        return row_count

    def get_latest_bar_date(self) -> str | None:
        with self._lock, self._connect() as connection:
            row = connection.execute("SELECT MAX(trade_date) FROM daily_bars").fetchone()
        return str(row[0]) if row and row[0] else None

    def replace_limit_up_pool(self, trade_date: str, rows: list[dict], *, source_timestamp: int | None) -> int:
        """Overwrite one trading day's limit-up pool atomically (delete + insert).

        A plain upsert would leave yesterday's stocks that are no longer
        limit-up today lingering in the table; a full day's pool is always a
        complete replacement, not an incremental patch.
        """
        now = datetime.now(SHANGHAI)
        params = [
            [
                trade_date, row.get("thscode"), row.get("ticker"), row.get("name"),
                bool(row.get("is_st", False)), bool(row.get("is_new", False)),
                row.get("last_price"), row.get("price_change_ratio_pct"),
                row.get("limit_up_time"), row.get("limit_up_reason"), row.get("continue_day_text"),
                row.get("continue_day_cnt"), row.get("seal_money"), row.get("max_seal_money"),
                source_timestamp, now,
            ]
            for row in rows
            if row.get("thscode")
        ]
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN TRANSACTION")
            try:
                connection.execute("DELETE FROM limit_up_pool WHERE trade_date = ?", [trade_date])
                if params:
                    connection.executemany(
                        "INSERT INTO limit_up_pool VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        params,
                    )
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise
        return len(params)

    def has_limit_up_pool(self, trade_date: str) -> bool:
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT 1 FROM limit_up_pool WHERE trade_date = ? LIMIT 1", [trade_date]
            ).fetchone()
        return row is not None

    def get_limit_up_pool(self, trade_date: str) -> tuple[list[dict], int | None]:
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                """SELECT thscode, ticker, name, is_st, is_new, last_price, price_change_ratio_pct,
                          limit_up_time, limit_up_reason, continue_day_text, continue_day_cnt,
                          seal_money, max_seal_money, source_timestamp
                   FROM limit_up_pool WHERE trade_date = ? ORDER BY continue_day_cnt DESC, seal_money DESC""",
                [trade_date],
            )
            columns = [column[0] for column in cursor.description]
            rows = [dict(zip(columns, row)) for row in cursor.fetchall()]
        timestamp = rows[0].pop("source_timestamp") if rows else None
        for row in rows:
            row.pop("source_timestamp", None)
        return rows, timestamp

    def replace_limit_down_pool(self, trade_date: str, rows: list[dict], *, source_timestamp: int | None) -> int:
        """Same full-replace reasoning as replace_limit_up_pool — a stock no
        longer limit-down today must not linger from yesterday's row."""
        now = datetime.now(SHANGHAI)
        params = [
            [
                trade_date, row.get("thscode"), row.get("ticker"), row.get("name"),
                row.get("last_price"), row.get("price_change_ratio_pct"),
                row.get("first_limit_time"), row.get("last_limit_time"),
                row.get("turnover_ratio_pct"), source_timestamp, now,
            ]
            for row in rows
            if row.get("thscode")
        ]
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN TRANSACTION")
            try:
                connection.execute("DELETE FROM limit_down_pool WHERE trade_date = ?", [trade_date])
                if params:
                    connection.executemany(
                        "INSERT INTO limit_down_pool VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        params,
                    )
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise
        return len(params)

    def has_limit_down_pool(self, trade_date: str) -> bool:
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT 1 FROM limit_down_pool WHERE trade_date = ? LIMIT 1", [trade_date]
            ).fetchone()
        return row is not None

    def get_limit_down_pool(self, trade_date: str) -> tuple[list[dict], int | None]:
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                """SELECT thscode, ticker, name, last_price, price_change_ratio_pct,
                          first_limit_time, last_limit_time, turnover_ratio_pct, source_timestamp
                   FROM limit_down_pool WHERE trade_date = ? ORDER BY last_limit_time DESC""",
                [trade_date],
            )
            columns = [column[0] for column in cursor.description]
            rows = [dict(zip(columns, row)) for row in cursor.fetchall()]
        timestamp = rows[0].pop("source_timestamp") if rows else None
        for row in rows:
            row.pop("source_timestamp", None)
        return rows, timestamp

    def replace_limit_break_pool(self, trade_date: str, rows: list[dict], *, source_timestamp: int | None) -> int:
        """Same full-replace reasoning as replace_limit_up_pool."""
        now = datetime.now(SHANGHAI)
        params = [
            [
                trade_date, row.get("thscode"), row.get("ticker"), row.get("name"),
                row.get("last_price"), row.get("price_change_ratio_pct"),
                row.get("open_times"), row.get("turnover_ratio_pct"), row.get("turnover"),
                source_timestamp, now,
            ]
            for row in rows
            if row.get("thscode")
        ]
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN TRANSACTION")
            try:
                connection.execute("DELETE FROM limit_break_pool WHERE trade_date = ?", [trade_date])
                if params:
                    connection.executemany(
                        "INSERT INTO limit_break_pool VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        params,
                    )
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise
        return len(params)

    def has_limit_break_pool(self, trade_date: str) -> bool:
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT 1 FROM limit_break_pool WHERE trade_date = ? LIMIT 1", [trade_date]
            ).fetchone()
        return row is not None

    def get_limit_break_pool(self, trade_date: str) -> tuple[list[dict], int | None]:
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                """SELECT thscode, ticker, name, last_price, price_change_ratio_pct,
                          open_times, turnover_ratio_pct, turnover, source_timestamp
                   FROM limit_break_pool WHERE trade_date = ? ORDER BY open_times DESC, turnover DESC""",
                [trade_date],
            )
            columns = [column[0] for column in cursor.description]
            rows = [dict(zip(columns, row)) for row in cursor.fetchall()]
        timestamp = rows[0].pop("source_timestamp") if rows else None
        for row in rows:
            row.pop("source_timestamp", None)
        return rows, timestamp

    LIMIT_UP_STAT_TIERS = ("one", "two", "three", "four", "five_plus")

    def upsert_limit_up_statistics(self, trade_date: str, stats: dict) -> None:
        """Write one day's official 涨停统计 (the dict shape returned by
        HithinkRestProvider.get_limit_up_statistics), replacing any earlier
        intraday row for the same day."""
        tiers = stats.get("tiers") or {}
        row = [
            trade_date, stats.get("seal_rate"), stats.get("open_count"),
            stats.get("limit_up_count"), stats.get("touched_count"),
            *[(tiers.get(tier) or {}).get("count") for tier in self.LIMIT_UP_STAT_TIERS],
            *[(tiers.get(tier) or {}).get("promotion_rate") for tier in self.LIMIT_UP_STAT_TIERS[1:]],
            json.dumps(stats.get("exact_boards") or [], ensure_ascii=False),
            stats.get("timestamp"), datetime.now(SHANGHAI),
        ]
        with self._lock, self._connect() as connection:
            connection.execute(
                "INSERT OR REPLACE INTO daily_limit_up_statistics VALUES "
                "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                row,
            )

    def get_limit_up_statistics_for_dates(self, dates: list[str]) -> dict[str, dict]:
        """{trade_date: stats} for whichever of `dates` have a stored row.
        A read-only instance can start before the writer has created this
        table (both restart together on deploy); that reads as "nothing
        stored yet" rather than an error."""
        if not dates:
            return {}
        placeholders = ", ".join("?" for _ in dates)
        try:
            with self._lock, self._connect() as connection:
                cursor = connection.execute(
                    f"""SELECT CAST(trade_date AS VARCHAR) AS trade_date, seal_rate, open_count,
                               limit_up_count, touched_count,
                               tier_one_count, tier_two_count, tier_three_count, tier_four_count,
                               tier_five_plus_count, tier_two_promotion, tier_three_promotion,
                               tier_four_promotion, tier_five_plus_promotion, exact_boards_json,
                               source_timestamp
                        FROM daily_limit_up_statistics
                        WHERE CAST(trade_date AS VARCHAR) IN ({placeholders})""",
                    list(dates),
                )
                columns = [column[0] for column in cursor.description]
                rows = [dict(zip(columns, row)) for row in cursor.fetchall()]
        except duckdb.CatalogException:
            return {}
        result = {}
        for row in rows:
            tiers = {
                tier: {
                    "count": row[f"tier_{tier}_count"],
                    "promotion_rate": row.get(f"tier_{tier}_promotion"),
                }
                for tier in self.LIMIT_UP_STAT_TIERS
            }
            result[row["trade_date"]] = {
                "trade_date": row["trade_date"],
                "seal_rate": row["seal_rate"],
                "open_count": row["open_count"],
                "limit_up_count": row["limit_up_count"],
                "touched_count": row["touched_count"],
                "tiers": tiers,
                "exact_boards": json.loads(row["exact_boards_json"] or "[]"),
                "timestamp": row["source_timestamp"],
            }
        return result

    def replace_hot_stocks(self, trade_date: str, items: list[dict]) -> int:
        """Overwrite one day's 热股榜 (delete + insert), same full-replace
        reasoning as replace_limit_up_pool."""
        now = datetime.now(SHANGHAI)
        params = [
            [trade_date, item["thscode"], item.get("ticker"), item.get("name"), int(item["rank"]), now]
            for item in items
        ]
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN TRANSACTION")
            try:
                connection.execute("DELETE FROM daily_hot_stocks WHERE trade_date = ?", [trade_date])
                if params:
                    connection.executemany("INSERT INTO daily_hot_stocks VALUES (?, ?, ?, ?, ?, ?)", params)
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise
        return len(params)

    def get_hot_stocks_for_dates(self, dates: list[str]) -> dict[str, list[dict]]:
        """{trade_date: [{thscode, ticker, name, rank}, ...] by rank} for
        whichever of `dates` are stored. A missing table (a reader started
        before the writer created it) reads as nothing stored."""
        if not dates:
            return {}
        placeholders = ", ".join("?" for _ in dates)
        try:
            with self._lock, self._connect() as connection:
                rows = connection.execute(
                    f"""SELECT CAST(trade_date AS VARCHAR), thscode, ticker, name, rank
                        FROM daily_hot_stocks
                        WHERE CAST(trade_date AS VARCHAR) IN ({placeholders})
                        ORDER BY trade_date, rank""",
                    list(dates),
                ).fetchall()
        except duckdb.CatalogException:
            return {}
        result: dict[str, list[dict]] = {}
        for trade_date, thscode, ticker, name, rank in rows:
            result.setdefault(trade_date, []).append(
                {"thscode": thscode, "ticker": ticker, "name": name, "rank": rank}
            )
        return result

    def upsert_anomalies(self, trade_date: str, items: list[dict]) -> int:
        """Merge one fetch of the day's 异动 list into that day's rows, keyed
        by (stock, tag). Merge rather than replace: it isn't known whether
        the vendor's list keeps every anomaly until midnight or drops ones
        that have passed, and a later, shorter answer must not erase rows an
        earlier fetch already saved."""
        now = datetime.now(SHANGHAI)
        unique: dict[tuple[str, str], list] = {}
        for item in items:
            key = (item["thscode"], item.get("tag_name") or "")
            unique[key] = [
                trade_date, item["thscode"], item.get("ticker"), item.get("name"), key[1],
                item.get("content") or "", json.dumps(item.get("keywords") or [], ensure_ascii=False), now,
            ]
        params = list(unique.values())
        if not params:
            return 0
        with self._lock, self._connect() as connection:
            connection.executemany("INSERT OR REPLACE INTO daily_anomalies VALUES (?, ?, ?, ?, ?, ?, ?, ?)", params)
        return len(params)

    def _anomaly_rows(self, where: str, params: list) -> list[dict]:
        try:
            with self._lock, self._connect() as connection:
                rows = connection.execute(
                    f"""SELECT CAST(trade_date AS VARCHAR), thscode, ticker, name, tag_name,
                               analysis_content, keywords_json
                        FROM daily_anomalies WHERE {where}
                        ORDER BY trade_date, thscode, tag_name""",
                    params,
                ).fetchall()
        except duckdb.CatalogException:
            return []
        return [
            {
                "trade_date": trade_date, "thscode": thscode, "ticker": ticker, "name": name,
                "tag_name": tag_name, "content": content or "", "keywords": json.loads(keywords or "[]"),
            }
            for trade_date, thscode, ticker, name, tag_name, content, keywords in rows
        ]

    def get_anomalies_for_date(self, trade_date: str) -> list[dict]:
        return self._anomaly_rows("CAST(trade_date AS VARCHAR) = ?", [trade_date])

    def get_anomaly_history(self, thscode: str) -> list[dict]:
        return self._anomaly_rows("thscode = ?", [thscode])

    def get_latest_anomaly_date(self) -> str | None:
        try:
            with self._lock, self._connect() as connection:
                row = connection.execute("SELECT CAST(MAX(trade_date) AS VARCHAR) FROM daily_anomalies").fetchone()
        except duckdb.CatalogException:
            return None
        return row[0] if row else None

    def get_daily_change_pct(self, trade_date: str, thscodes: list[str]) -> dict[str, float]:
        """{thscode: 涨跌幅 %}; see get_daily_close_and_change."""
        return {code: pct for code, (_, pct) in self.get_daily_close_and_change(trade_date, thscodes).items()}

    def get_daily_close_and_change(self, trade_date: str, thscodes: list[str]) -> dict[str, tuple[float, float]]:
        """{thscode: (收盘价, 涨跌幅 %)} on trade_date for whichever of `thscodes` have a
        bar that day and one before it. The previous close is turned into the
        ex-rights reference price when a dividend/bonus/allotment goes ex in
        between (same formula as v_daily_qfq), so an ex-date doesn't read as
        a crash. Scoped to the given codes; the full v_daily_qfq view would
        adjust the whole market first."""
        codes = [code for code in dict.fromkeys(thscodes) if code]
        if not codes:
            return {}
        placeholders = ", ".join("?" for _ in codes)
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                f"""
                WITH cur AS (
                    SELECT thscode, close FROM daily_bars
                    WHERE trade_date = CAST(? AS DATE) AND thscode IN ({placeholders})
                ),
                prev AS (
                    SELECT b.thscode, b.close, b.trade_date FROM daily_bars b
                    WHERE b.trade_date < CAST(? AS DATE) AND b.thscode IN (SELECT thscode FROM cur)
                    QUALIFY ROW_NUMBER() OVER (PARTITION BY b.thscode ORDER BY b.trade_date DESC) = 1
                )
                SELECT cur.thscode, cur.close, prev.close, af.dividend_per_share, af.per_share_bonus,
                       af.allotment_ratio, af.allotment_price
                FROM cur
                JOIN prev ON prev.thscode = cur.thscode
                LEFT JOIN adjustment_factors af
                  ON af.thscode = cur.thscode AND af.ex_date > prev.trade_date
                 AND af.ex_date <= CAST(? AS DATE)
                ORDER BY cur.thscode, af.ex_date
                """,
                [trade_date, *codes, trade_date, trade_date],
            ).fetchall()
        reference: dict[str, tuple[float, float]] = {}
        for thscode, close, prev_close, dividend, bonus, allotment, allotment_price in rows:
            if close is None or not prev_close:
                continue
            _, base = reference.get(thscode, (close, prev_close))
            if dividend is not None:
                base = (base - dividend + allotment * (allotment_price or 0)) / (1 + bonus + allotment)
            reference[thscode] = (close, base)
        # The close is the raw traded price; only the change uses the
        # ex-rights reference.
        return {
            thscode: (close, (close / base - 1) * 100)
            for thscode, (close, base) in reference.items() if base and base > 0
        }

    def replace_dragon_tiger(self, trade_date: str, rows: list[dict], *, source_timestamp: int | None) -> int:
        """Same full-replace reasoning as replace_limit_up_pool. `rows` may
        contain more than one entry per thscode (see daily_dragon_tiger's
        table comment) -- range_days is what keeps those distinct."""
        now = datetime.now(SHANGHAI)
        params = [
            [
                trade_date, row.get("thscode"), row.get("ticker"), row.get("name"),
                row.get("change_pct"), row.get("net_value"), row.get("net_rate"),
                row.get("buy_value"), row.get("sell_value"),
                row.get("org_net_value"), row.get("hot_money_net_value"),
                row.get("hot_rank"), row.get("range_days") or 1,
                row.get("limit_reason"), row.get("concept_names"), row.get("hot_money_names"),
                source_timestamp, now,
            ]
            for row in rows
            if row.get("thscode")
        ]
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN TRANSACTION")
            try:
                connection.execute("DELETE FROM daily_dragon_tiger WHERE trade_date = ?", [trade_date])
                if params:
                    # Explicit column list, not positional VALUES -- hot_money_names
                    # was added via ALTER TABLE (see _initialize), which physically
                    # appends it at the end regardless of this table's CREATE TABLE
                    # column order, so a positional INSERT would silently misalign
                    # on any database that went through that ALTER path.
                    connection.executemany(
                        """INSERT INTO daily_dragon_tiger
                               (trade_date, thscode, ticker, name, change_pct, net_value, net_rate,
                                buy_value, sell_value, org_net_value, hot_money_net_value, hot_rank,
                                range_days, limit_reason, concept_names, hot_money_names,
                                source_timestamp, synced_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        params,
                    )
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise
        return len(params)

    def has_dragon_tiger(self, trade_date: str) -> bool:
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT 1 FROM daily_dragon_tiger WHERE trade_date = ? LIMIT 1", [trade_date]
            ).fetchone()
        return row is not None

    def get_dragon_tiger(self, trade_date: str) -> tuple[list[dict], int | None]:
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                """SELECT thscode, ticker, name, change_pct, net_value, net_rate, buy_value, sell_value,
                          org_net_value, hot_money_net_value, hot_rank, range_days, limit_reason,
                          concept_names, hot_money_names, source_timestamp
                   FROM daily_dragon_tiger WHERE trade_date = ? ORDER BY net_value DESC""",
                [trade_date],
            )
            columns = [column[0] for column in cursor.description]
            rows = [dict(zip(columns, row)) for row in cursor.fetchall()]
        timestamp = rows[0].pop("source_timestamp") if rows else None
        for row in rows:
            row.pop("source_timestamp", None)
        return rows, timestamp

    def get_dragon_tiger_history(self, thscode: str) -> list[dict]:
        """Every cached 龙虎榜 appearance for one stock, oldest first — for the
        quote page's chart markers/summary. Only reflects dates someone has
        actually loaded /market-dragon-tiger for (see
        MarketDataService._refresh_dragon_tiger's docstring: this table is
        filled lazily per date-viewed, there is no bulk per-ticker vendor
        endpoint to backfill the rest of the year from), so this is a floor
        on the real count, not a guaranteed-complete history."""
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                # CAST ... AS VARCHAR -- trade_date is a real DATE column, and
                # a bare python date object isn't JSON-serializable (this
                # surfaced as a hard 500 the first time this method's result
                # reached |tojson in quote_panel.html, since get_dragon_tiger's
                # own SELECT never happened to return this column at all).
                """SELECT CAST(trade_date AS VARCHAR) AS trade_date, net_value, net_rate, org_net_value,
                          hot_money_net_value, range_days, limit_reason, hot_money_names
                   FROM daily_dragon_tiger WHERE thscode = ? ORDER BY trade_date ASC""",
                [thscode],
            )
            columns = [column[0] for column in cursor.description]
            return [dict(zip(columns, row)) for row in cursor.fetchall()]

    def replace_vcp_candidates(self, trade_date: str, rows: list[dict]) -> int:
        """Overwrite one trading day's VCP candidate list atomically (delete +
        insert) — same reasoning as replace_limit_up_pool: a day's scan result
        is always a complete replacement, never an incremental patch."""
        now = datetime.now(SHANGHAI)
        params = [
            [
                trade_date, row.get("thscode"), row.get("ticker"), row.get("name"),
                row.get("contraction_count"), row.get("last_depth_pct"), row.get("tightness_pct"),
                row.get("pivot_price"), row.get("distance_to_pivot_pct"),
                row.get("matched_start"), row.get("matched_end"),
                json.dumps(row.get("pattern_path") or []) if row.get("pattern_path") else None,
                now,
            ]
            for row in rows
            if row.get("thscode")
        ]
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN TRANSACTION")
            try:
                connection.execute("DELETE FROM daily_vcp_candidates WHERE trade_date = ?", [trade_date])
                if params:
                    # Explicit column list — this table's on-disk column
                    # order can diverge from the CREATE TABLE text above once
                    # pattern_path_json was added via ALTER TABLE ADD COLUMN
                    # (which always appends at the physical end), so a plain
                    # positional VALUES list would silently misalign here.
                    connection.executemany(
                        """INSERT INTO daily_vcp_candidates
                           (trade_date, thscode, ticker, name, contraction_count, last_depth_pct,
                            tightness_pct, pivot_price, distance_to_pivot_pct, matched_start,
                            matched_end, pattern_path_json, synced_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        params,
                    )
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise
        return len(params)

    def has_vcp_candidates(self, trade_date: str) -> bool:
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT 1 FROM daily_vcp_candidates WHERE trade_date = ? LIMIT 1", [trade_date]
            ).fetchone()
        return row is not None

    def get_vcp_candidates(self, trade_date: str) -> list[dict]:
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                """SELECT thscode, ticker, name, contraction_count, last_depth_pct, tightness_pct,
                          pivot_price, distance_to_pivot_pct, CAST(matched_start AS VARCHAR) matched_start,
                          CAST(matched_end AS VARCHAR) matched_end, pattern_path_json
                   FROM daily_vcp_candidates WHERE trade_date = ?
                   ORDER BY contraction_count DESC, distance_to_pivot_pct ASC""",
                [trade_date],
            )
            columns = [column[0] for column in cursor.description]
            rows = [dict(zip(columns, row)) for row in cursor.fetchall()]
        for row in rows:
            raw_path = row.pop("pattern_path_json", None)
            row["pattern_path"] = json.loads(raw_path) if raw_path else []
        return rows

    def replace_screener_candidates(self, strategy_key: str, trade_date: str, rows: list[dict]) -> int:
        """Overwrite one strategy's one trading day's candidate list atomically
        (delete + insert) — same "always a complete replacement" reasoning as
        replace_vcp_candidates/replace_limit_up_pool. `detail` is whatever
        extra fields that strategy's own scan function wants to carry
        (json-serialized here, parsed back out in get_screener_candidates)."""
        now = datetime.now(SHANGHAI)
        params = [
            [
                strategy_key, trade_date, row.get("thscode"), row.get("ticker"), row.get("name"),
                row.get("score"), json.dumps(row.get("detail") or {}), now,
            ]
            for row in rows
            if row.get("thscode")
        ]
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN TRANSACTION")
            try:
                connection.execute(
                    "DELETE FROM daily_screener_candidates WHERE strategy_key = ? AND trade_date = ?",
                    [strategy_key, trade_date],
                )
                if params:
                    connection.executemany(
                        """INSERT INTO daily_screener_candidates
                           (strategy_key, trade_date, thscode, ticker, name, score, detail_json, synced_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                        params,
                    )
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise
        return len(params)

    def has_screener_candidates(self, strategy_key: str, trade_date: str) -> bool:
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT 1 FROM daily_screener_candidates WHERE strategy_key = ? AND trade_date = ? LIMIT 1",
                [strategy_key, trade_date],
            ).fetchone()
        return row is not None

    def get_screener_candidates(self, strategy_key: str, trade_date: str) -> list[dict]:
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                """SELECT thscode, ticker, name, score, detail_json
                   FROM daily_screener_candidates WHERE strategy_key = ? AND trade_date = ?
                   ORDER BY score DESC NULLS LAST""",
                [strategy_key, trade_date],
            )
            columns = [column[0] for column in cursor.description]
            rows = [dict(zip(columns, row)) for row in cursor.fetchall()]
        for row in rows:
            detail = row.pop("detail_json", None)
            row.update(json.loads(detail) if detail else {})
        return rows

    def replace_backtest_days(self, days: list[tuple[str, str, list[dict]]]) -> int:
        """写入一批 (策略, 日期, 当天信号)：每个 (策略, 日期) 整体替换，并记为已算过。
        补算脚本一次写几十天，收盘任务每天写一次。"""
        now = datetime.now(SHANGHAI)
        written = 0
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN TRANSACTION")
            try:
                for strategy_key, trade_date, rows in days:
                    connection.execute(
                        "DELETE FROM backtest_signals WHERE strategy_key = ? AND trade_date = ?", [strategy_key, trade_date])
                    params = [
                        [strategy_key, trade_date, row["thscode"], row.get("score"), json.dumps(row.get("detail") or {})]
                        for row in rows if row.get("thscode")
                    ]
                    if params:
                        connection.executemany("INSERT INTO backtest_signals VALUES (?, ?, ?, ?, ?)", params)
                    connection.execute(
                        "INSERT OR REPLACE INTO backtest_scan_days VALUES (?, ?, ?, ?)",
                        [strategy_key, trade_date, len(params), now])
                    written += len(params)
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise
        return written

    def replace_vcp_plan_snapshot(self, trade_date: str, payload: dict) -> None:
        with self._lock, self._connect() as connection:
            connection.execute(
                "INSERT OR REPLACE INTO vcp_plan_snapshots VALUES (?, ?, ?)",
                [trade_date, json.dumps(payload, ensure_ascii=False), datetime.now(SHANGHAI)])

    def get_latest_vcp_plan_snapshot(self) -> dict | None:
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT payload_json FROM vcp_plan_snapshots ORDER BY trade_date DESC LIMIT 1").fetchone()
        return json.loads(row[0]) if row else None

    def get_backtest_scanned_days(self) -> set[tuple[str, str]]:
        with self._lock, self._connect() as connection:
            rows = connection.execute("SELECT strategy_key, CAST(trade_date AS VARCHAR) FROM backtest_scan_days").fetchall()
        return {(row[0], row[1]) for row in rows}

    def replace_concept_catalog(self, rows: list[dict]) -> int:
        now = datetime.now(SHANGHAI)
        params = [[row["thscode"], row["name"], now] for row in rows if row.get("thscode")]
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN TRANSACTION")
            try:
                connection.execute("DELETE FROM concept_catalog")
                if params:
                    connection.executemany("INSERT INTO concept_catalog VALUES (?, ?, ?)", params)
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise
        return len(params)

    def replace_concept_members(self, concept_thscode: str, concept_name: str, rows: list[dict]) -> int:
        """Overwrite one concept's full constituent list (index membership is a
        complete snapshot each sync, not an incremental patch)."""
        now = datetime.now(SHANGHAI)
        params = [
            [row["thscode"], concept_thscode, concept_name, now]
            for row in rows if row.get("thscode")
        ]
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN TRANSACTION")
            try:
                connection.execute(
                    "DELETE FROM concept_membership WHERE concept_thscode = ?", [concept_thscode],
                )
                if params:
                    connection.executemany(
                        "INSERT INTO concept_membership VALUES (?, ?, ?, ?)", params,
                    )
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise
        return len(params)

    def get_concepts_for_stocks(self, thscodes: list[str]) -> dict[str, list[str]]:
        """Bulk lookup: one query for every stock's official concept names,
        instead of one query per stock (a limit-up pool can be ~100+ stocks)."""
        if not thscodes:
            return {}
        placeholders = ",".join("?" for _ in thscodes)
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                f"SELECT thscode, concept_name FROM concept_membership WHERE thscode IN ({placeholders})",
                list(thscodes),
            ).fetchall()
        grouped: dict[str, list[str]] = {}
        for thscode, concept_name in rows:
            grouped.setdefault(thscode, []).append(concept_name)
        return grouped

    def replace_industry_catalog(self, rows: list[dict]) -> int:
        now = datetime.now(SHANGHAI)
        params = [[row["thscode"], row["name"], row["level"], now] for row in rows]
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN TRANSACTION")
            try:
                connection.execute("DELETE FROM industry_catalog")
                if params:
                    connection.executemany("INSERT INTO industry_catalog VALUES (?, ?, ?, ?)", params)
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise
        return len(params)

    def replace_industry_members(self, industry_thscode: str, industry_name: str, level: int, rows: list[dict]) -> int:
        """Overwrite one industry index's full constituent list (a complete
        snapshot each sync, not an incremental patch — same convention as
        replace_concept_members)."""
        now = datetime.now(SHANGHAI)
        params = [
            [row["thscode"], industry_thscode, industry_name, level, now]
            for row in rows if row.get("thscode")
        ]
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN TRANSACTION")
            try:
                connection.execute(
                    "DELETE FROM industry_membership WHERE industry_thscode = ?", [industry_thscode],
                )
                if params:
                    connection.executemany(
                        "INSERT INTO industry_membership VALUES (?, ?, ?, ?, ?)", params,
                    )
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise
        return len(params)

    def get_industries_for_stocks(self, thscodes: list[str]) -> dict[str, dict]:
        """Bulk lookup: each stock's level-1 and level-2 official 同花顺行业
        name. Unlike concept boards (a stock can carry many), a stock maps to
        at most one index per level, so this returns a flat {level1, level2}
        dict per stock rather than a list."""
        if not thscodes:
            return {}
        placeholders = ",".join("?" for _ in thscodes)
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                f"SELECT thscode, industry_name, level FROM industry_membership WHERE thscode IN ({placeholders})",
                list(thscodes),
            ).fetchall()
        grouped: dict[str, dict] = {}
        for thscode, industry_name, level in rows:
            key = "level1" if level == 1 else "level2"
            grouped.setdefault(thscode, {})[key] = industry_name
        return grouped

    def get_theme_index_catalog(self) -> list[dict]:
        """Every concept + industry board index this app already tracks the
        catalog for (~390 + ~320, no remote fetch -- both tables are synced
        by market_sync.py for theme classification elsewhere and just read
        here), for 指数行情's 题材热度 ranking. `kind`/`level` let the UI
        show what each row actually is (概念, or 行业·一级/二级)."""
        with self._lock, self._connect() as connection:
            concept_rows = connection.execute(
                "SELECT thscode, name, 'concept' AS kind, NULL AS level FROM concept_catalog",
            ).fetchall()
            industry_rows = connection.execute(
                "SELECT thscode, name, 'industry' AS kind, level FROM industry_catalog",
            ).fetchall()
        return [
            {"thscode": row[0], "name": row[1], "kind": row[2], "level": row[3]}
            for row in [*concept_rows, *industry_rows]
        ]

    def get_theme_index_constituents(self, theme_thscode: str, kind: str) -> list[str]:
        """Stock thscodes belonging to one concept/industry board index --
        the reverse direction of get_concepts_for_stocks/
        get_industries_for_stocks (those go stock -> theme names; this goes
        theme thscode -> member stocks), for 指数行情's 题材热度 "查看成分股".
        Not get_theme_members (a different, date-scoped lookup for the
        涨停归类 curated-category feature — same word, deliberately
        different name to avoid confusion)."""
        column = "concept_thscode" if kind == "concept" else "industry_thscode"
        table = "concept_membership" if kind == "concept" else "industry_membership"
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                f"SELECT thscode FROM {table} WHERE {column} = ?", [theme_thscode],
            ).fetchall()
        return [row[0] for row in rows]

    def save_trend_breadth(
        self,
        summaries: list[dict],
        signals: list[dict],
        *,
        calculated_at: datetime,
        source_last_date: str,
        calculation_version: str,
    ) -> None:
        with self._lock, self._connect() as connection:
            connection.begin()
            try:
                for row in summaries:
                    trade_date = str(row["trade_date"])
                    connection.execute("DELETE FROM daily_trend_breadth WHERE trade_date = ?", [trade_date])
                    connection.execute(
                        """
                        INSERT INTO daily_trend_breadth VALUES (
                            ?, ?, 'hithink_local_daily', ?, ?, ?,
                            ?, ?, ?, ?, ?, ?, ?, ?, ?,
                            ?, ?, ?, ?, ?, ?, ?, ?
                        )
                        """,
                        [
                            trade_date,
                            calculated_at,
                            source_last_date,
                            calculation_version,
                            int(row.get("traded_count") or 0),
                            int(row.get("eligible_50") or 0),
                            int(row.get("new_high_50") or 0),
                            int(row.get("new_low_50") or 0),
                            int(row.get("eligible_120") or 0),
                            int(row.get("new_high_120") or 0),
                            int(row.get("new_low_120") or 0),
                            int(row.get("eligible_250") or 0),
                            int(row.get("new_high_250") or 0),
                            int(row.get("new_low_250") or 0),
                            int(row.get("eligible_ma20") or 0),
                            int(row.get("above_ma20") or 0),
                            int(row.get("eligible_ma50") or 0),
                            int(row.get("above_ma50") or 0),
                            int(row.get("eligible_ma120") or 0),
                            int(row.get("above_ma120") or 0),
                            float(row.get("turnover") or 0),
                            float(row["turnover_ma20"]) if row.get("turnover_ma20") is not None else None,
                        ],
                    )

                if summaries:
                    target_date = str(summaries[0]["trade_date"])
                    connection.execute("DELETE FROM daily_trend_signals WHERE trade_date = ?", [target_date])
                    signal_rows = []
                    for row in signals:
                        signal_rows.append(
                            (
                                target_date,
                                str(row.get("thscode") or ""),
                                row.get("ticker"),
                                row.get("name"),
                                row.get("signal_side"),
                                self._number(row.get("close_price")),
                                self._number(row.get("change_pct")),
                                self._number(row.get("amount")),
                                bool(row.get("new_high_50")),
                                bool(row.get("new_high_120")),
                                bool(row.get("new_high_250")),
                                bool(row.get("new_low_50")),
                                bool(row.get("new_low_120")),
                                bool(row.get("new_low_250")),
                            )
                        )
                    if signal_rows:
                        connection.executemany(
                            "INSERT INTO daily_trend_signals VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            signal_rows,
                        )
                connection.commit()
            except Exception:
                connection.rollback()
                raise

    def get_trend_breadth(self, trade_date: str, calculation_version: str) -> dict | None:
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                """
                SELECT * FROM daily_trend_breadth
                WHERE trade_date = ? AND calculation_version = ?
                """,
                [trade_date, calculation_version],
            )
            row = cursor.fetchone()
            if not row:
                return None
            names = [item[0] for item in cursor.description]
            current = dict(zip(names, row))

            previous_cursor = connection.execute(
                """
                SELECT * FROM daily_trend_breadth
                WHERE trade_date < ? AND calculation_version = ?
                ORDER BY trade_date DESC LIMIT 1
                """,
                [trade_date, calculation_version],
            )
            previous_row = previous_cursor.fetchone()
            previous = None
            if previous_row:
                previous = dict(zip([item[0] for item in previous_cursor.description], previous_row))

            signal_cursor = connection.execute(
                """
                SELECT trade_date, thscode, ticker, name, signal_side, close_price,
                       change_pct, amount, new_high_50, new_high_120, new_high_250,
                       new_low_50, new_low_120, new_low_250
                FROM daily_trend_signals
                WHERE trade_date = ? AND signal_side = 'high'
                ORDER BY new_high_250 DESC, new_high_120 DESC, new_high_50 DESC,
                         amount DESC NULLS LAST
                LIMIT 10
                """,
                [trade_date],
            )
            signal_names = [item[0] for item in signal_cursor.description]
            signals = [dict(zip(signal_names, item)) for item in signal_cursor.fetchall()]
            return {"current": current, "previous": previous, "signals": signals}

    @staticmethod
    def _number(value):
        if value is None or value == "":
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    def save_theme_strength(
        self,
        *,
        trade_date: str,
        previous_trade_date: str | None,
        themes: list[dict],
        calculated_at: datetime,
        calculation_version: str,
    ) -> None:
        with self._lock, self._connect() as connection:
            connection.begin()
            try:
                connection.execute("DELETE FROM daily_theme_members WHERE trade_date = ?", [trade_date])
                connection.execute("DELETE FROM daily_theme_strength WHERE trade_date = ?", [trade_date])
                strength_rows = []
                member_rows = []
                for rank, theme in enumerate(themes, start=1):
                    strength_rows.append(
                        (
                            trade_date,
                            theme["name"],
                            calculated_at,
                            "ths_limit_up_pool",
                            calculation_version,
                            previous_trade_date,
                            int(theme.get("count") or 0),
                            int(theme.get("previous_count") or 0),
                            int(theme.get("first_count") or 0),
                            int(theme.get("multi_count") or 0),
                            int(theme.get("max_board") or 0),
                            int(theme.get("early_count") or 0),
                            int(theme.get("retained_count") or 0),
                            float(theme.get("seal_money") or 0),
                            rank,
                        )
                    )
                    for member in theme.get("all_members", []):
                        member_rows.append(
                            (
                                trade_date,
                                theme["name"],
                                str(member.get("thscode") or ""),
                                member.get("ticker"),
                                member.get("name"),
                                int(member.get("board") or 1),
                                member.get("limit_up_time"),
                                self._number(member.get("seal_money")),
                                member.get("limit_up_reason"),
                            )
                        )
                if strength_rows:
                    connection.executemany(
                        "INSERT INTO daily_theme_strength VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        strength_rows,
                    )
                if member_rows:
                    connection.executemany(
                        "INSERT INTO daily_theme_members VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        member_rows,
                    )
                connection.commit()
            except Exception:
                connection.rollback()
                raise

    def get_theme_strength(self, trade_date: str, calculation_version: str) -> list[dict]:
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                """
                SELECT * FROM daily_theme_strength
                WHERE trade_date = ? AND calculation_version = ?
                ORDER BY rank_order
                """,
                [trade_date, calculation_version],
            )
            names = [item[0] for item in cursor.description]
            return [dict(zip(names, row)) for row in cursor.fetchall()]

    def get_theme_members(self, trade_date: str) -> dict[str, list[dict]]:
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                """
                SELECT theme, thscode, ticker, name, board_count, limit_up_time, seal_money, limit_up_reason
                FROM daily_theme_members WHERE trade_date = ?
                ORDER BY board_count DESC, seal_money DESC
                """,
                [trade_date],
            )
            names = [item[0] for item in cursor.description]
            grouped: dict[str, list[dict]] = {}
            for row in cursor.fetchall():
                record = dict(zip(names, row))
                grouped.setdefault(record.pop("theme"), []).append(record)
            return grouped

    def replace_ladder_for_date(
        self, trade_date: str, boards: dict[str, list[dict]], *, source_timestamp: int | None,
    ) -> int:
        """Overwrite ONE trading day's 连板天梯 atomically (delete + insert) —
        same reasoning as replace_limit_up_pool: a day's ladder membership is
        always a complete replacement, never an incremental patch. Called
        once per date present in a fresh API response — a narrower future
        response (missing dates it used to report) simply never calls this
        for those dates, so their already-good rows are left untouched. This
        is what makes a whole class of "regressed to stale data" bugs
        structurally impossible here: there's no single "whole cache" write
        that a narrower response could ever stomp, only independent
        per-date writes."""
        now = datetime.now(SHANGHAI)
        params = [
            [
                trade_date, board_key, row_order, stock.get("thscode"),
                stock.get("ticker"), stock.get("name"), stock.get("board_num"),
                stock.get("seal_nextday"), stock.get("sign_level"),
                source_timestamp, now,
            ]
            for board_key, stocks in (boards or {}).items()
            for row_order, stock in enumerate(stocks or [])
            if stock.get("thscode")
        ]
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN TRANSACTION")
            try:
                connection.execute(
                    "DELETE FROM daily_limit_up_ladder_members WHERE trade_date = ?", [trade_date]
                )
                if params:
                    connection.executemany(
                        "INSERT INTO daily_limit_up_ladder_members VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        params,
                    )
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise
        return len(params)

    def get_ladder_dates(self, limit: int | None = None) -> list[str]:
        """Distinct trade_dates with ladder data, newest first."""
        sql = "SELECT DISTINCT trade_date FROM daily_limit_up_ladder_members ORDER BY trade_date DESC"
        params: list = []
        if limit:
            sql += " LIMIT ?"
            params.append(limit)
        with self._lock, self._connect() as connection:
            rows = connection.execute(sql, params).fetchall()
        return [str(row[0]) for row in rows]

    def get_ladder_window(self, days: int = 30) -> tuple[list[dict], int | None]:
        """(items, timestamp): items is newest-first
        [{"date": .., "boards": {board_key: [stock, ...]}}, ...] — the same
        shape the old JSON envelope's "item" list had, so callers built
        around that shape (_ladder_for_date, _trend) don't need to change.
        `boards` only contains keys with >=1 stock for that date, matching
        the old API's own behavior. `timestamp` is the max source_timestamp
        across the returned rows, standing in for the old envelope's
        top-level "timestamp"."""
        dates = self.get_ladder_dates(limit=days)
        if not dates:
            return [], None
        placeholders = ",".join("?" * len(dates))
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                f"""SELECT trade_date, board_key, row_order, thscode, ticker, name,
                           board_num, seal_nextday, sign_level, source_timestamp
                    FROM daily_limit_up_ladder_members
                    WHERE trade_date IN ({placeholders})
                    ORDER BY trade_date DESC, board_key, row_order""",
                dates,
            )
            columns = [c[0] for c in cursor.description]
            rows = [dict(zip(columns, r)) for r in cursor.fetchall()]
        by_date: dict[str, dict[str, list[dict]]] = {d: {} for d in dates}
        max_timestamp: int | None = None
        for row in rows:
            trade_date = str(row["trade_date"])
            by_date[trade_date].setdefault(row["board_key"], []).append({
                "thscode": row["thscode"], "ticker": row["ticker"], "name": row["name"],
                "board_num": row["board_num"], "seal_nextday": row["seal_nextday"],
                "sign_level": row["sign_level"],
            })
            if row["source_timestamp"] is not None:
                max_timestamp = max(max_timestamp or 0, row["source_timestamp"])
        items = [{"date": d, "boards": by_date[d]} for d in dates]
        return items, max_timestamp

    def upsert_trading_calendar(self, dates: list[str]) -> int:
        """Pure upsert, never deletes — see trading_calendar's own table
        comment. A narrower future response simply doesn't touch dates it
        doesn't mention, so calendar coverage can only ever grow."""
        if not dates:
            return 0
        now = datetime.now(SHANGHAI)
        params = [[d, now] for d in dates]
        with self._lock, self._connect() as connection:
            connection.executemany(
                """INSERT INTO trading_calendar (trade_date, synced_at) VALUES (?, ?)
                   ON CONFLICT (trade_date) DO UPDATE SET synced_at = excluded.synced_at""",
                params,
            )
        return len(params)

    def has_trading_calendar(self) -> bool:
        with self._lock, self._connect() as connection:
            row = connection.execute("SELECT 1 FROM trading_calendar LIMIT 1").fetchone()
        return row is not None

    def get_trading_calendar_dates(self) -> list[str]:
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                "SELECT trade_date FROM trading_calendar ORDER BY trade_date DESC"
            ).fetchall()
        return [str(row[0]) for row in rows]

    @classmethod
    def summarize_snapshot(cls, rows: Iterable[dict]) -> dict:
        summary = {"up_count": 0, "down_count": 0, "flat_count": 0, "invalid_count": 0}
        total = 0
        for row in rows:
            total += 1
            pct = cls._number(row.get("price_change_ratio_pct"))
            if pct is None:
                summary["invalid_count"] += 1
            elif pct > 0:
                summary["up_count"] += 1
            elif pct < 0:
                summary["down_count"] += 1
            else:
                summary["flat_count"] += 1
        summary["total_count"] = total
        summary["tradable_total"] = summary["up_count"] + summary["down_count"] + summary["flat_count"]
        return summary

    def save_snapshot(
        self,
        *,
        trade_date: str,
        captured_at: datetime,
        rows: list[dict],
        market_phase: str,
        source_timestamp: int | None,
        is_final: bool,
        source_type: str = "ths_snapshot",
        derived_counts: dict | None = None,
    ) -> dict:
        summary = self.summarize_snapshot(rows)
        derived_counts = derived_counts or {}
        broken_count = derived_counts.get("broken_count")
        limit_down_count = derived_counts.get("limit_down_count")
        summary["broken_count"] = broken_count
        summary["limit_down_count"] = limit_down_count
        run_id = uuid.uuid4().hex
        quality = "official_snapshot_final" if is_final else "official_snapshot_live"
        item_rows = []
        for row in rows:
            code = row.get("thscode")
            if not code:
                continue
            item_rows.append(
                (
                    trade_date,
                    str(code),
                    row.get("ticker"),
                    captured_at,
                    self._number(row.get("last_price")),
                    self._number(row.get("prev_price")),
                    self._number(row.get("price_change")),
                    self._number(row.get("price_change_ratio_pct")),
                    self._number(row.get("open_price")),
                    self._number(row.get("high_price")),
                    self._number(row.get("low_price")),
                    self._number(row.get("volume")),
                    self._number(row.get("turnover")),
                )
            )

        with self._lock, self._connect() as connection:
            connection.begin()
            try:
                existing_run = connection.execute(
                    """
                    SELECT run_id FROM market_snapshot_runs
                    WHERE trade_date = ? AND is_final = ?
                    """,
                    [trade_date, is_final],
                ).fetchone()
                if existing_run:
                    connection.rollback()
                    summary["already_saved"] = True
                    summary["run_id"] = str(existing_run[0])
                    return summary
                connection.execute(
                    """
                    INSERT INTO market_snapshot_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        run_id,
                        trade_date,
                        captured_at,
                        source_timestamp,
                        market_phase,
                        source_type,
                        is_final,
                        summary["total_count"],
                        summary["up_count"],
                        summary["down_count"],
                        summary["flat_count"],
                        summary["invalid_count"],
                    ],
                )
                connection.execute("DELETE FROM market_snapshot_items WHERE trade_date = ?", [trade_date])
                if item_rows:
                    connection.executemany(
                        """
                        INSERT INTO market_snapshot_items VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        item_rows,
                    )
                existing = connection.execute(
                    "SELECT is_final, captured_at FROM market_breadth_daily WHERE trade_date = ?",
                    [trade_date],
                ).fetchone()
                should_replace = not existing or is_final or not bool(existing[0])
                if should_replace:
                    connection.execute("DELETE FROM market_breadth_daily WHERE trade_date = ?", [trade_date])
                    connection.execute(
                        """
                        INSERT INTO market_breadth_daily (
                            trade_date, captured_at, source_type, quality_status, is_final,
                            total_count, tradable_total, up_count, down_count, flat_count,
                            invalid_count, unknown_first_day_count, broken_count, limit_down_count, note
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
                        """,
                        [
                            trade_date,
                            captured_at,
                            source_type,
                            quality,
                            is_final,
                            summary["total_count"],
                            summary["tradable_total"],
                            summary["up_count"],
                            summary["down_count"],
                            summary["flat_count"],
                            summary["invalid_count"],
                            broken_count,
                            limit_down_count,
                            derived_counts.get("note")
                            or "红绿平盘直接按同花顺快照 price_change_ratio_pct 统计",
                        ],
                    )
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        return {**summary, "quality_status": quality, "source_type": source_type, "captured_at": captured_at}

    def save_reconstruction(self, trade_date: str, breadth: dict, captured_at: datetime) -> None:
        with self._lock, self._connect() as connection:
            existing = connection.execute(
                "SELECT source_type FROM market_breadth_daily WHERE trade_date = ?", [trade_date]
            ).fetchone()
            if existing and str(existing[0]).startswith("ths_snapshot"):
                return
            connection.execute("DELETE FROM market_breadth_daily WHERE trade_date = ?", [trade_date])
            connection.execute(
                """
                INSERT INTO market_breadth_daily (
                    trade_date, captured_at, source_type, quality_status, is_final,
                    total_count, tradable_total, up_count, down_count, flat_count,
                    invalid_count, unknown_first_day_count, broken_count, limit_down_count, note
                ) VALUES (?, ?, 'historical_reconstruction', 'reconstructed', TRUE, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    trade_date,
                    captured_at,
                    int(breadth.get("total_count") or 0),
                    int(breadth.get("tradable_total") or 0),
                    int(breadth.get("up_count") or 0),
                    int(breadth.get("down_count") or 0),
                    int(breadth.get("flat_count") or 0),
                    int(breadth.get("invalid_count") or 0),
                    int(breadth.get("unknown_first_day_count") or 0),
                    int(breadth.get("broken_count") or 0),
                    int(breadth.get("limit_down_count") or 0),
                    breadth.get("note") or "历史日线、上一交易记录与除权事件重建",
                ],
            )

    def get_latest_breadth_fact(self, thscode: str, before_date: str) -> dict | None:
        """Most recent daily_stock_breadth_facts row for one ticker strictly
        before `before_date` -- the base daily_close's incremental step
        builds the next day's row from (qfq_prior_close = this row's
        qfq_close, reference "yesterday" close = this row's raw close,
        trading_day_no = this row's + 1).

        before_date matters for correctly re-running a date that already
        has a (possibly wrong, e.g. from a bug since fixed) row: without it,
        this could find that same date's own preexisting row and use it as
        its own "prior", compounding whatever was wrong with it instead of
        recomputing cleanly."""
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                """
                SELECT CAST(trade_date AS VARCHAR), close, qfq_close, trading_day_no
                FROM daily_stock_breadth_facts
                WHERE thscode = ? AND trade_date < ?
                ORDER BY trade_date DESC LIMIT 1
                """,
                [thscode, before_date],
            )
            row = cursor.fetchone()
            if not row:
                return None
            return {"trade_date": row[0], "close": row[1], "qfq_close": row[2], "trading_day_no": row[3]}

    def upsert_breadth_facts(self, rows: list[dict]) -> int:
        if not rows:
            return 0
        now = datetime.now(SHANGHAI)
        params = [
            [
                row["thscode"], row["trade_date"], row.get("open"), row.get("high"),
                row.get("low"), row.get("close"), row.get("qfq_close"), row.get("qfq_prior_close"),
                row.get("reference_price"), int(row["trading_day_no"]), now,
            ]
            for row in rows
        ]
        with self._lock, self._connect() as connection:
            connection.executemany(
                """INSERT INTO daily_stock_breadth_facts VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT (thscode, trade_date) DO UPDATE SET
                       open = excluded.open, high = excluded.high, low = excluded.low, close = excluded.close,
                       qfq_close = excluded.qfq_close, qfq_prior_close = excluded.qfq_prior_close,
                       reference_price = excluded.reference_price, trading_day_no = excluded.trading_day_no,
                       synced_at = excluded.synced_at""",
                params,
            )
        return len(rows)

    def rescale_breadth_facts_qfq(self, thscode: str, ex_date: str, factor: float) -> None:
        """A dividend/bonus/rights event on `thscode` effective `ex_date` means
        every earlier stored qfq_close for this ticker is now measured
        against a stale anchor -- multiply them by this event's factor to
        stay consistent with the new latest-price anchor. qfq_prior_close on
        the ex_date row itself also references a pre-event day, so it's
        rescaled too; only this one ticker's rows are touched, never the
        whole table."""
        with self._lock, self._connect() as connection:
            connection.execute(
                """UPDATE daily_stock_breadth_facts SET qfq_close = qfq_close * ?
                   WHERE thscode = ? AND trade_date < ?""",
                [factor, thscode, ex_date],
            )
            connection.execute(
                """UPDATE daily_stock_breadth_facts SET qfq_prior_close = qfq_prior_close * ?
                   WHERE thscode = ? AND trade_date <= ? AND qfq_prior_close IS NOT NULL""",
                [factor, thscode, ex_date],
            )

    def update_derived_counts(self, trade_date: str, *, broken_count: int, limit_down_count: int, note: str) -> None:
        with self._lock, self._connect() as connection:
            connection.execute(
                """
                UPDATE market_breadth_daily
                SET broken_count = ?, limit_down_count = ?, note = ?
                WHERE trade_date = ?
                """,
                [broken_count, limit_down_count, note, trade_date],
            )

    def get_breadth(self, dates: list[str]) -> dict[str, dict]:
        if not dates:
            return {}
        placeholders = ",".join("?" for _ in dates)
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                f"""
                SELECT CAST(trade_date AS VARCHAR), captured_at, source_type, quality_status, is_final,
                       total_count, tradable_total, up_count, down_count, flat_count, invalid_count,
                       unknown_first_day_count, broken_count, limit_down_count, note
                FROM market_breadth_daily
                WHERE trade_date IN ({placeholders})
                """,
                dates,
            )
            names = [item[0] for item in cursor.description]
            return {str(row[0]): dict(zip(names, row)) for row in cursor.fetchall()}

    def latest_capture(self, trade_date: str) -> dict | None:
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                """
                SELECT captured_at, is_final, source_type, quality_status
                FROM market_breadth_daily WHERE trade_date = ?
                """,
                [trade_date],
            )
            row = cursor.fetchone()
            if not row:
                return None
            return {
                "captured_at": row[0],
                "is_final": bool(row[1]),
                "source_type": row[2],
                "quality_status": row[3],
            }

    def delete_non_final_snapshots(self) -> dict[str, int]:
        """Delete persisted intraday snapshots without touching final or reconstructed days."""
        with self._lock, self._connect() as connection:
            connection.begin()
            try:
                item_dates = connection.execute(
                    """
                    SELECT COUNT(DISTINCT i.trade_date)
                    FROM market_snapshot_items i
                    WHERE NOT EXISTS (
                        SELECT 1 FROM market_snapshot_runs r
                        WHERE r.trade_date = i.trade_date AND r.is_final = TRUE
                    )
                    AND (
                        EXISTS (
                            SELECT 1 FROM market_snapshot_runs r
                            WHERE r.trade_date = i.trade_date AND r.is_final = FALSE
                        )
                        OR EXISTS (
                            SELECT 1 FROM market_breadth_daily b
                            WHERE b.trade_date = i.trade_date
                              AND b.source_type LIKE 'ths_snapshot%'
                              AND b.is_final = FALSE
                        )
                    )
                    """
                ).fetchone()[0]
                item_rows = connection.execute(
                    """
                    SELECT COUNT(*)
                    FROM market_snapshot_items i
                    WHERE NOT EXISTS (
                        SELECT 1 FROM market_snapshot_runs r
                        WHERE r.trade_date = i.trade_date AND r.is_final = TRUE
                    )
                    AND (
                        EXISTS (
                            SELECT 1 FROM market_snapshot_runs r
                            WHERE r.trade_date = i.trade_date AND r.is_final = FALSE
                        )
                        OR EXISTS (
                            SELECT 1 FROM market_breadth_daily b
                            WHERE b.trade_date = i.trade_date
                              AND b.source_type LIKE 'ths_snapshot%'
                              AND b.is_final = FALSE
                        )
                    )
                    """
                ).fetchone()[0]
                run_rows = connection.execute(
                    "SELECT COUNT(*) FROM market_snapshot_runs WHERE is_final = FALSE"
                ).fetchone()[0]
                breadth_rows = connection.execute(
                    """
                    SELECT COUNT(*) FROM market_breadth_daily
                    WHERE source_type LIKE 'ths_snapshot%' AND is_final = FALSE
                    """
                ).fetchone()[0]

                connection.execute(
                    """
                    DELETE FROM market_snapshot_items i
                    WHERE NOT EXISTS (
                        SELECT 1 FROM market_snapshot_runs r
                        WHERE r.trade_date = i.trade_date AND r.is_final = TRUE
                    )
                    AND (
                        EXISTS (
                            SELECT 1 FROM market_snapshot_runs r
                            WHERE r.trade_date = i.trade_date AND r.is_final = FALSE
                        )
                        OR EXISTS (
                            SELECT 1 FROM market_breadth_daily b
                            WHERE b.trade_date = i.trade_date
                              AND b.source_type LIKE 'ths_snapshot%'
                              AND b.is_final = FALSE
                        )
                    )
                    """
                )
                connection.execute(
                    """
                    DELETE FROM market_breadth_daily
                    WHERE source_type LIKE 'ths_snapshot%' AND is_final = FALSE
                    """
                )
                connection.execute("DELETE FROM market_snapshot_runs WHERE is_final = FALSE")
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        return {
            "run_rows": int(run_rows),
            "breadth_rows": int(breadth_rows),
            "item_rows": int(item_rows),
            "item_dates": int(item_dates),
        }

    def get_historical_backfill_candidates(self, limit: int = 20) -> list[dict]:
        """Final-snapshot dates that don't have trend/theme derived data yet —
        all three tables live in this store now, so this is a single clean
        query (it used to need emotion_store's own now-stale copies of trend/
        theme data before those moved here too)."""
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                """
                SELECT
                    CAST(b.trade_date AS VARCHAR) AS trade_date,
                    b.quality_status,
                    b.total_count,
                    b.up_count,
                    b.down_count,
                    b.flat_count,
                    EXISTS (
                        SELECT 1 FROM daily_theme_strength t WHERE t.trade_date = b.trade_date
                    ) AS theme_available,
                    EXISTS (
                        SELECT 1 FROM daily_trend_breadth d WHERE d.trade_date = b.trade_date
                    ) AS trend_available
                FROM market_breadth_daily b
                WHERE b.is_final = TRUE
                  AND b.source_type LIKE 'ths_snapshot%'
                  AND NOT EXISTS (
                      SELECT 1 FROM daily_trend_breadth d WHERE d.trade_date = b.trade_date
                  )
                ORDER BY b.trade_date DESC
                LIMIT ?
                """,
                [max(1, min(int(limit), 100))],
            )
            names = [item[0] for item in cursor.description]
            return [dict(zip(names, row)) for row in cursor.fetchall()]

    def upsert_adjustment_factors(self, rows: list[dict]) -> int:
        if not rows:
            return 0
        now = datetime.now(SHANGHAI)
        params = [
            [
                row["thscode"], row["ex_date"], row.get("dividend_per_share", 0),
                row.get("per_share_bonus", 0), row.get("allotment_ratio", 0),
                row.get("allotment_price"), now,
            ]
            for row in rows
        ]
        with self._lock, self._connect() as connection:
            connection.executemany(
                """INSERT INTO adjustment_factors VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT (thscode, ex_date) DO UPDATE SET
                       dividend_per_share = excluded.dividend_per_share,
                       per_share_bonus = excluded.per_share_bonus,
                       allotment_ratio = excluded.allotment_ratio,
                       allotment_price = excluded.allotment_price,
                       synced_at = excluded.synced_at""",
                params,
            )
        return len(params)

    # ---- 美股 (Alpaca 日线; see app/services/us_market_data.py) ----
    # Split-adjusted (not dividend-adjusted) daily bars, the same view most
    # US charting shows by default. A split re-bases a symbol's whole
    # history, which us_market_data detects and handles by re-fetching that
    # symbol; dividends never rewrite stored rows.

    def _initialize_us(self) -> None:
        with self._lock, self._connect() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS us_symbols (
                    symbol VARCHAR PRIMARY KEY,
                    name VARCHAR NOT NULL,
                    exchange VARCHAR,
                    tradable BOOLEAN,
                    updated_at TIMESTAMPTZ NOT NULL
                );
                CREATE TABLE IF NOT EXISTS us_daily_bars (
                    symbol VARCHAR NOT NULL,
                    trade_date DATE NOT NULL,
                    open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE,
                    volume DOUBLE, vwap DOUBLE, trade_count BIGINT,
                    PRIMARY KEY (symbol, trade_date)
                );
                -- How far back a symbol's history has been fetched in full
                -- (on first chart open, or after a split re-base).
                CREATE TABLE IF NOT EXISTS us_history_coverage (
                    symbol VARCHAR PRIMARY KEY,
                    covered_from DATE NOT NULL,
                    fetched_at TIMESTAMPTZ NOT NULL
                );
                -- 美股选股的可选股票池 (rebuilt before every scan from the
                -- chosen price/turnover threshold, see us_screening.py) and
                -- the two views that let the A股 screener SQL/code run on US
                -- data unchanged: same column names as v_daily_qfq/v_symbol.
                CREATE TABLE IF NOT EXISTS us_scan_universe (
                    symbol VARCHAR PRIMARY KEY
                );
                CREATE OR REPLACE VIEW v_us_daily_scan AS
                    SELECT b.symbol AS thscode, b.trade_date AS date, b.open, b.high, b.low, b.close, b.volume,
                           COALESCE(b.vwap, b.close) * b.volume AS amount
                    FROM us_daily_bars b JOIN us_scan_universe u ON u.symbol = b.symbol;
                CREATE OR REPLACE VIEW v_us_symbol_scan AS
                    SELECT s.symbol AS thscode, s.symbol AS ticker, s.name, s.exchange, FALSE AS is_st
                    FROM us_symbols s JOIN us_scan_universe u ON u.symbol = s.symbol;
                """
            )

    _US_BAR_COLUMNS = {
        "symbol": "VARCHAR", "trade_date": "DATE", "open": "DOUBLE", "high": "DOUBLE", "low": "DOUBLE",
        "close": "DOUBLE", "volume": "DOUBLE", "vwap": "DOUBLE", "trade_count": "BIGINT",
    }
    _US_SYMBOL_COLUMNS = {
        "symbol": "VARCHAR", "name": "VARCHAR", "exchange": "VARCHAR", "tradable": "BOOLEAN",
        "updated_at": "TIMESTAMPTZ",
    }

    @staticmethod
    def _bulk_insert(connection, table: str, columns: dict[str, str], rows: list[list], *, replace: bool) -> None:
        """Many rows in one statement via a temporary CSV — DuckDB's
        executemany goes row by row (measured: 20k rows 37s vs 0.13s), which
        a whole-market day (~13k rows) or backfill (millions) can't afford."""
        if not rows:
            return
        import csv
        import os
        import tempfile

        handle = tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False, newline="", encoding="utf-8")
        try:
            with handle:
                csv.writer(handle).writerows(["" if value is None else value for value in row] for row in rows)
            spec = ", ".join(f"'{name}': '{kind}'" for name, kind in columns.items())
            verb = "INSERT OR REPLACE INTO" if replace else "INSERT INTO"
            connection.execute(
                f"{verb} {table} SELECT * FROM read_csv(?, header=false, quote='\"', escape='\"', "
                f"nullstr='', columns={{{spec}}})",
                [handle.name],
            )
        finally:
            os.unlink(handle.name)

    def _us_read(self, sql: str, params: list) -> list[tuple]:
        """Reads tolerate a read-only instance whose writer hasn't created
        the US tables yet."""
        try:
            with self._lock, self._connect() as connection:
                return connection.execute(sql, params).fetchall()
        except duckdb.CatalogException:
            return []

    def replace_us_symbols(self, symbols: list[dict]) -> int:
        now = datetime.now(SHANGHAI)
        rows = [[item["symbol"], item["name"], item.get("exchange"), item.get("tradable"), now] for item in symbols]
        with self._lock, self._connect() as connection:
            connection.execute("DELETE FROM us_symbols")
            self._bulk_insert(connection, "us_symbols", self._US_SYMBOL_COLUMNS, rows, replace=False)
        return len(rows)

    def get_us_symbol(self, symbol: str) -> dict | None:
        rows = self._us_read("SELECT symbol, name, exchange, tradable FROM us_symbols WHERE symbol = ?", [symbol])
        if not rows:
            return None
        return dict(zip(("symbol", "name", "exchange", "tradable"), rows[0]))

    def get_us_symbol_names(self, symbols: list[str]) -> dict[str, str]:
        """{symbol: name} for many symbols in ONE query. The quote sidebar has
        hundreds of 美股筛选 rows; looking each up with get_us_symbol opened
        this (large) database once per row — ~20s on the VPS."""
        symbols = sorted({symbol for symbol in symbols if symbol})
        if not symbols:
            return {}
        placeholders = ",".join("?" for _ in symbols)
        rows = self._us_read(f"SELECT symbol, name FROM us_symbols WHERE symbol IN ({placeholders})", symbols)
        return {symbol: name for symbol, name in rows}

    def search_us_symbols(self, query: str, *, limit: int = 8) -> list[dict]:
        """Ticker-prefix matches first (exact ticker on top), then company
        names containing the query."""
        query = (query or "").strip().upper()
        if not query:
            return []
        rows = self._us_read(
            """
            SELECT symbol, name, exchange FROM us_symbols
            WHERE symbol LIKE ? OR UPPER(name) LIKE ?
            ORDER BY CASE WHEN symbol = ? THEN 0 WHEN symbol LIKE ? THEN 1 ELSE 2 END, LENGTH(symbol), symbol
            LIMIT ?
            """,
            [f"{query}%", f"%{query}%", query, f"{query}%", limit],
        )
        return [dict(zip(("symbol", "name", "exchange"), row)) for row in rows]

    def list_us_symbols(self) -> list[str]:
        return [row[0] for row in self._us_read("SELECT symbol FROM us_symbols ORDER BY symbol", [])]

    def upsert_us_daily_bars(self, bars: list[dict]) -> int:
        rows = [
            [bar["symbol"], bar["trade_date"], bar.get("open"), bar.get("high"), bar.get("low"), bar.get("close"),
             bar.get("volume"), bar.get("vwap"), bar.get("trade_count")]
            for bar in bars
        ]
        if not rows:
            return 0
        with self._lock, self._connect() as connection:
            self._bulk_insert(connection, "us_daily_bars", self._US_BAR_COLUMNS, rows, replace=True)
        return len(rows)

    def replace_us_symbol_history(self, symbol: str, bars: list[dict], covered_from: str) -> int:
        """A symbol's full history in one go (first open, or a split re-base)."""
        with self._lock, self._connect() as connection:
            connection.execute("DELETE FROM us_daily_bars WHERE symbol = ?", [symbol])
            self._bulk_insert(
                connection, "us_daily_bars", self._US_BAR_COLUMNS,
                [[symbol, bar["trade_date"], bar.get("open"), bar.get("high"), bar.get("low"), bar.get("close"),
                  bar.get("volume"), bar.get("vwap"), bar.get("trade_count")] for bar in bars],
                replace=True,
            )
            connection.execute(
                "INSERT OR REPLACE INTO us_history_coverage VALUES (?, ?, ?)",
                [symbol, covered_from, datetime.now(SHANGHAI)],
            )
        return len(bars)

    def forget_us_history_coverage(self, symbols: list[str]) -> None:
        if not symbols:
            return
        with self._lock, self._connect() as connection:
            connection.executemany("DELETE FROM us_history_coverage WHERE symbol = ?", [[s] for s in symbols])

    def get_us_history_coverage(self, symbol: str) -> str | None:
        rows = self._us_read("SELECT covered_from FROM us_history_coverage WHERE symbol = ?", [symbol])
        return str(rows[0][0]) if rows else None

    def get_us_daily_bars(self, symbol: str, *, start: str | None = None, end: str | None = None) -> list[dict]:
        """Ascending by trade_date."""
        rows = self._us_read(
            """
            SELECT trade_date, open, high, low, close, volume, vwap FROM us_daily_bars
            WHERE symbol = ? AND (? IS NULL OR trade_date >= CAST(? AS DATE))
              AND (? IS NULL OR trade_date <= CAST(? AS DATE))
            ORDER BY trade_date
            """,
            [symbol, start, start, end, end],
        )
        keys = ("trade_date", "open", "high", "low", "close", "volume", "vwap")
        return [{**dict(zip(keys, row)), "trade_date": str(row[0])} for row in rows]

    def get_us_closes_on(self, trade_date: str) -> dict[str, float]:
        rows = self._us_read("SELECT symbol, close FROM us_daily_bars WHERE trade_date = CAST(? AS DATE)", [trade_date])
        return {row[0]: row[1] for row in rows}

    def get_us_latest_bars(self, symbols: list[str]) -> dict[str, dict]:
        """Last two bars per symbol → latest close and change % (sidebar rows)."""
        if not symbols:
            return {}
        placeholders = ",".join("?" for _ in symbols)
        rows = self._us_read(
            f"""
            SELECT symbol, trade_date, close FROM (
                SELECT symbol, trade_date, close,
                       ROW_NUMBER() OVER (PARTITION BY symbol ORDER BY trade_date DESC) AS rn
                FROM us_daily_bars WHERE symbol IN ({placeholders})
            ) WHERE rn <= 2 ORDER BY symbol, trade_date DESC
            """,
            list(symbols),
        )
        latest: dict[str, dict] = {}
        for symbol, trade_date, close in rows:
            item = latest.get(symbol)
            if item is None:
                latest[symbol] = {"trade_date": str(trade_date), "close": close, "change_pct": None, "prev_close": None}
            elif item["prev_close"] is None:
                item["prev_close"] = close
                if close:
                    item["change_pct"] = (item["close"] / close - 1) * 100
        return latest

    def get_us_latest_trade_date(self) -> str | None:
        rows = self._us_read("SELECT MAX(trade_date) FROM us_daily_bars", [])
        return str(rows[0][0]) if rows and rows[0][0] else None

    def find_us_similar_patterns(self, ref_symbol: str, start_date: str, end_date: str, *,
                                 universe_symbols: list[str] | None, min_price: float, min_amount: float,
                                 exclude_name_pattern: str, max_ref_len: int = 90, top_n: int = 20) -> dict:
        """美股版的找相似 — same method as MarketData.find_similar_patterns
        (Pearson correlation of closes against the reference window, sliding
        across the most recent ref_len + slack sessions, best offset per
        symbol). Candidates are either the given universe_symbols (自选,
        taken as-is) or the whole market after a liquidity filter: latest
        close ≥ min_price, 20-session average turnover ≥ min_amount, and no
        fund/warrant/preferred name — without it the ~11k US listings are
        dominated by illiquid noise."""
        ref_dates = self._us_read(
            "SELECT COUNT(*) FROM us_daily_bars WHERE symbol = ? AND trade_date BETWEEN CAST(? AS DATE) AND CAST(? AS DATE)",
            [ref_symbol, start_date, end_date],
        )
        ref_len = ref_dates[0][0] if ref_dates else 0
        if ref_len < 3:
            raise ValueError("参考区间太短，至少需要 3 个交易日")
        if ref_len > max_ref_len:
            raise ValueError("参考区间太长，最多支持约 90 个交易日")
        slack = min(15, max(3, round(ref_len * 0.5)))
        window_len = ref_len + slack
        empty = {"ref_len": ref_len, "slack": slack, "results": []}
        if universe_symbols is not None:
            symbols = sorted({str(symbol).upper() for symbol in universe_symbols if symbol})
            if not symbols:
                return empty
            placeholders = ",".join("?" for _ in symbols)
            candidates_sql = f"SELECT symbol FROM us_symbols WHERE symbol IN ({placeholders})"
            candidate_params: list = list(symbols)
        else:
            candidates_sql = """
                SELECT r.symbol FROM (
                    SELECT symbol, trade_date, close, COALESCE(vwap, close) * volume AS amount,
                           ROW_NUMBER() OVER (PARTITION BY symbol ORDER BY trade_date DESC) AS rn
                    FROM us_daily_bars
                    WHERE trade_date > (SELECT MAX(trade_date) FROM us_daily_bars) - INTERVAL 45 DAY
                ) r JOIN us_symbols s ON s.symbol = r.symbol
                WHERE r.rn <= 20
                GROUP BY r.symbol, s.name
                HAVING COUNT(*) >= 20
                   AND MAX(CASE WHEN r.rn = 1 THEN r.close END) >= ?
                   AND AVG(r.amount) >= ?
                   AND NOT regexp_matches(s.name, ?, 'i')
            """
            candidate_params = [min_price, min_amount, exclude_name_pattern]
        sql = f"""
            WITH ref_window AS (
                SELECT trade_date, close, ROW_NUMBER() OVER (ORDER BY trade_date) - 1 AS rank
                FROM us_daily_bars
                WHERE symbol = ? AND trade_date BETWEEN CAST(? AS DATE) AND CAST(? AS DATE)
            ),
            recent_dates AS (
                SELECT trade_date, ROW_NUMBER() OVER (ORDER BY trade_date) - 1 AS date_rank
                FROM (SELECT DISTINCT trade_date FROM us_daily_bars ORDER BY trade_date DESC LIMIT {int(window_len)})
            ),
            candidates AS ({candidates_sql}),
            candidate_window AS (
                SELECT b.symbol, b.trade_date, b.close, d.date_rank AS rank
                FROM us_daily_bars b
                JOIN recent_dates d ON d.trade_date = b.trade_date
                JOIN candidates c ON c.symbol = b.symbol
                WHERE b.symbol != ?
            ),
            offsets AS (SELECT generate_series AS o FROM generate_series(0, {int(slack)})),
            paired AS (
                SELECT c.symbol, o.o AS shift_days, c.close AS candidate_close, r.close AS ref_close, c.trade_date
                FROM candidate_window c
                JOIN offsets o ON c.rank BETWEEN o.o AND o.o + {int(ref_len)} - 1
                JOIN ref_window r ON r.rank = c.rank - o.o
            ),
            scored AS (
                SELECT symbol, shift_days, corr(candidate_close, ref_close) AS score,
                       MIN(trade_date) AS matched_start, MAX(trade_date) AS matched_end, COUNT(*) AS n_paired
                FROM paired GROUP BY symbol, shift_days
            ),
            best AS (
                SELECT *, ROW_NUMBER() OVER (PARTITION BY symbol ORDER BY score DESC) AS rn
                FROM scored WHERE n_paired = {int(ref_len)} AND score > 0
            ),
            latest AS (SELECT symbol, close FROM candidate_window WHERE rank = {int(window_len) - 1}),
            prev AS (SELECT symbol, close FROM candidate_window WHERE rank = {int(window_len) - 2})
            SELECT b.symbol, b.score, CAST(b.matched_start AS VARCHAR), CAST(b.matched_end AS VARCHAR),
                   l.close, p.close
            FROM best b
            LEFT JOIN latest l ON l.symbol = b.symbol
            LEFT JOIN prev p ON p.symbol = b.symbol
            WHERE b.rn = 1
            ORDER BY b.score DESC
            LIMIT {int(max(1, min(top_n, 30)))}
        """
        rows = self._us_read(sql, [ref_symbol, start_date, end_date, *candidate_params, ref_symbol])
        results = [
            dict(zip(("symbol", "score", "matched_start", "matched_end", "close", "prev_close"), row))
            for row in rows
        ]
        return {"ref_len": ref_len, "slack": slack, "results": results}

    def rebuild_us_scan_universe(self, trade_date: str, *, min_price: float, min_amount: float,
                                 exclude_name_pattern: str) -> int:
        """Listed symbols that traded on `trade_date` at or above min_price,
        averaged at least min_amount of turnover over their last 20 sessions,
        and whose name doesn't mark a fund/warrant/preferred/unit."""
        with self._lock, self._connect() as connection:
            connection.execute("DELETE FROM us_scan_universe")
            connection.execute(
                """
                INSERT INTO us_scan_universe
                WITH recent AS (
                    SELECT symbol, trade_date, close, COALESCE(vwap, close) * volume AS amount,
                           ROW_NUMBER() OVER (PARTITION BY symbol ORDER BY trade_date DESC) AS rn
                    FROM us_daily_bars
                    WHERE trade_date <= CAST(? AS DATE) AND trade_date > CAST(? AS DATE) - INTERVAL 45 DAY
                )
                SELECT r.symbol
                FROM recent r JOIN us_symbols s ON s.symbol = r.symbol
                WHERE r.rn <= 20
                GROUP BY r.symbol, s.name
                HAVING COUNT(*) >= 20
                   AND MAX(CASE WHEN r.rn = 1 AND r.trade_date = CAST(? AS DATE) THEN r.close END) >= ?
                   AND AVG(r.amount) >= ?
                   AND NOT regexp_matches(s.name, ?, 'i')
                """,
                [trade_date, trade_date, trade_date, min_price, min_amount, exclude_name_pattern],
            )
            return connection.execute("SELECT COUNT(*) FROM us_scan_universe").fetchone()[0]
