from __future__ import annotations

import re
import threading
import uuid
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import duckdb


SHANGHAI = ZoneInfo("Asia/Shanghai")
MARKET_VIEWS = ("未判断", "强势", "偏强", "震荡", "偏弱", "弱势")
PLAN_ACTIONS = ("观察", "低吸等待", "突破确认", "回踩确认", "持有观察", "减仓处理", "回避")
WATCH_STATUSES = ("watching", "triggered", "executed", "abandoned")
PLAN_STATUSES = ("draft", "published")
STATUS_LABELS = {
    "watching": "观察中",
    "triggered": "条件触发",
    "executed": "已执行",
    "abandoned": "已放弃",
}
INTRADAY_EVENT_TYPES = {
    "stock_observation": "股票观察",
    "market_observation": "市场观察",
    "theme_change": "题材变化",
    "operation": "操作记录",
    "idea": "临时想法",
    "risk_alert": "风险提醒",
}
INTRADAY_ACTIONS = ("未标记", "观察", "买入", "卖出", "加仓", "减仓", "放弃", "撤单")
# Optional judgment fields on a 个股记录 (the old 个股研究 每日观察 and the
# 临时记录 are one record type now; these four only get filled when the
# user opens the "补充判断" section). Lives here, not in
# stock_research_store, since the records themselves live in this store's
# intraday_decision_events.
THESIS_CHANGES = ("unchanged", "strengthened", "weakened", "invalidated")
THESIS_CHANGE_LABELS = {
    "unchanged": "逻辑不变", "strengthened": "逻辑加强", "weakened": "逻辑减弱", "invalidated": "逻辑失效",
}
RECORD_CONTENT_LIMIT = 2500


def normalize_record_tags(value: str | None) -> str:
    tags = []
    for item in re.split(r"[、,，]+", str(value or "")):
        item = item.strip()[:20]
        if item and item not in tags:
            tags.append(item)
    return "、".join(tags[:12])
# Only 操作记录 events carry a directional action worth its own color — the
# other 5 event types keep the plain per-type dot/border color from
# INTRADAY_EVENT_TYPES. 观察/未标记 stay unmapped (None) rather than forced
# into one of these three, so the timeline doesn't imply a buy/sell/abandon
# decision was made when none was.
INTRADAY_ACTION_TONES = {
    "买入": "buy", "加仓": "buy",
    "卖出": "sell", "减仓": "sell",
    "放弃": "abandon", "撤单": "abandon",
}
PLAN_SCOPE_LABELS = {"planned": "计划内", "unplanned": "计划外", "general": "市场记录"}
REVIEW_STATUSES = ("draft", "completed", "skipped")
STOCK_REVIEW_STATUSES = ("draft", "completed")
STOCK_REVIEW_GRADES = ("A", "B", "C", "D")
STOCK_PLAN_ADHERENCE = ("planned", "valid_improvisation", "unplanned")
STRATEGY_KEY_TWO_TO_THREE = "two_to_three"
STRATEGY_REVIEW_STATUSES = ("pending", "focus", "conditional", "excluded")
STRATEGY_REVIEW_LABELS = {
    "pending": "未判断",
    "focus": "重点观察",
    "conditional": "条件观察",
    "excluded": "排除",
}
FEATURE_TWO_TO_THREE = "two_to_three_strategy"
FEATURE_VCP = "vcp_strategy"
FEATURE_NEW_HIGH_LOW = "new_high_low_strategy"
FEATURE_VOLUME_SURGE = "volume_surge_strategy"
FEATURE_MA_BULLISH_TURN = "ma_bullish_turn_strategy"
FEATURE_MACD_GOLDEN_CROSS = "macd_golden_cross_strategy"
FEATURE_RELATIVE_STRENGTH = "relative_strength_strategy"
FEATURE_VOLUME_SHRINK_PULLBACK = "volume_shrink_pullback_strategy"
FEATURE_CHIP_BREAKOUT = "chip_breakout_strategy"
FEATURE_US_STOCK = "us_stock_strategy"
SUPPORTED_FEATURES = (
    FEATURE_TWO_TO_THREE, FEATURE_VCP, FEATURE_NEW_HIGH_LOW,
    FEATURE_VOLUME_SURGE, FEATURE_MA_BULLISH_TURN, FEATURE_MACD_GOLDEN_CROSS,
    FEATURE_RELATIVE_STRENGTH, FEATURE_VOLUME_SHRINK_PULLBACK, FEATURE_CHIP_BREAKOUT, FEATURE_US_STOCK,
)
# Each toggleable feature's stable storage key (system_feature_settings.feature_key,
# never renamed once shipped) mapped to the friendly flag name get_feature_settings()
# exposes it under -- also doubles as the <select name="..."> field each settings
# card posts back (see main.py's settings_features route), so adding a future
# toggle only ever means adding one more entry here.
FEATURE_ENABLED_KEYS = {
    FEATURE_TWO_TO_THREE: "two_to_three_enabled",
    FEATURE_VCP: "vcp_enabled",
    FEATURE_NEW_HIGH_LOW: "new_high_low_enabled",
    FEATURE_VOLUME_SURGE: "volume_surge_enabled",
    FEATURE_MA_BULLISH_TURN: "ma_bullish_turn_enabled",
    FEATURE_MACD_GOLDEN_CROSS: "macd_golden_cross_enabled",
    FEATURE_RELATIVE_STRENGTH: "relative_strength_enabled",
    FEATURE_VOLUME_SHRINK_PULLBACK: "volume_shrink_pullback_enabled",
    FEATURE_CHIP_BREAKOUT: "chip_breakout_enabled",
    FEATURE_US_STOCK: "us_stock_enabled",
}


class DailyPlanStore:
    """Project-owned daily plan and watchlist persistence."""

    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._initialize()

    def _connect(self):
        return duckdb.connect(str(self.path))

    def _initialize(self) -> None:
        with self._lock, self._connect() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS daily_operation_plans (
                    trade_date DATE PRIMARY KEY,
                    market_view VARCHAR NOT NULL,
                    position_limit_pct INTEGER NOT NULL,
                    focus_themes VARCHAR,
                    strategy_note VARCHAR,
                    risk_note VARCHAR,
                    created_at TIMESTAMPTZ NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL
                );

                CREATE TABLE IF NOT EXISTS daily_watchlist_items (
                    item_id VARCHAR PRIMARY KEY,
                    trade_date DATE NOT NULL,
                    item_key VARCHAR NOT NULL,
                    thscode VARCHAR,
                    ticker VARCHAR,
                    name VARCHAR NOT NULL,
                    theme VARCHAR,
                    rationale VARCHAR,
                    trigger_condition VARCHAR,
                    invalidation_condition VARCHAR,
                    planned_action VARCHAR NOT NULL,
                    status VARCHAR NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL,
                    UNIQUE (trade_date, item_key)
                );

                CREATE TABLE IF NOT EXISTS intraday_decision_events (
                    event_id VARCHAR PRIMARY KEY,
                    trade_date DATE NOT NULL,
                    occurred_at TIMESTAMPTZ NOT NULL,
                    event_type VARCHAR NOT NULL,
                    source_type VARCHAR NOT NULL,
                    watchlist_item_id VARCHAR,
                    thscode VARCHAR,
                    ticker VARCHAR,
                    stock_name VARCHAR,
                    action VARCHAR,
                    price DOUBLE,
                    position_pct DOUBLE,
                    content VARCHAR,
                    system_note VARCHAR,
                    status_from VARCHAR,
                    status_to VARCHAR,
                    plan_scope VARCHAR NOT NULL,
                    needs_detail BOOLEAN NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL
                );

                CREATE TABLE IF NOT EXISTS daily_session_reviews (
                    trade_date DATE PRIMARY KEY,
                    status VARCHAR NOT NULL,
                    execution_assessment VARCHAR,
                    did_well VARCHAR,
                    needs_improvement VARCHAR,
                    lesson VARCHAR,
                    next_day_note VARCHAR,
                    skip_reason VARCHAR,
                    created_at TIMESTAMPTZ NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL,
                    completed_at TIMESTAMPTZ,
                    skipped_at TIMESTAMPTZ
                );

                CREATE TABLE IF NOT EXISTS daily_stock_reviews (
                    review_id VARCHAR PRIMARY KEY,
                    account_id VARCHAR NOT NULL,
                    trade_date DATE NOT NULL,
                    ticker VARCHAR NOT NULL,
                    stock_name VARCHAR NOT NULL,
                    status VARCHAR NOT NULL,
                    process_grade VARCHAR,
                    plan_adherence VARCHAR,
                    entry_assessment VARCHAR,
                    exit_assessment VARCHAR,
                    risk_assessment VARCHAR,
                    did_well VARCHAR,
                    needs_improvement VARCHAR,
                    lesson VARCHAR,
                    tags VARCHAR,
                    created_at TIMESTAMPTZ NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL,
                    completed_at TIMESTAMPTZ,
                    UNIQUE(account_id, trade_date, ticker)
                );

                CREATE TABLE IF NOT EXISTS daily_strategy_candidates (
                    candidate_id VARCHAR PRIMARY KEY,
                    strategy_key VARCHAR NOT NULL,
                    source_date DATE NOT NULL,
                    target_date DATE NOT NULL,
                    thscode VARCHAR,
                    ticker VARCHAR NOT NULL,
                    name VARCHAR NOT NULL,
                    is_st BOOLEAN NOT NULL,
                    is_new BOOLEAN NOT NULL,
                    board_count INTEGER NOT NULL,
                    limit_up_time VARCHAR,
                    limit_up_reason VARCHAR,
                    seal_money DOUBLE,
                    max_seal_money DOUBLE,
                    review_status VARCHAR NOT NULL,
                    review_note VARCHAR,
                    plan_item_id VARCHAR,
                    promoted_at TIMESTAMPTZ,
                    created_at TIMESTAMPTZ NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL,
                    UNIQUE(strategy_key, source_date, ticker)
                );

                -- Small non-boolean preferences (e.g. 美股选股门槛档位).
                CREATE TABLE IF NOT EXISTS system_text_settings (
                    setting_key VARCHAR PRIMARY KEY,
                    value VARCHAR NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL
                );
                CREATE TABLE IF NOT EXISTS system_feature_settings (
                    feature_key VARCHAR PRIMARY KEY,
                    enabled BOOLEAN NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL
                );

                INSERT INTO system_feature_settings
                SELECT 'two_to_three_strategy', TRUE, CURRENT_TIMESTAMP
                WHERE NOT EXISTS (
                    SELECT 1 FROM system_feature_settings
                    WHERE feature_key = 'two_to_three_strategy'
                );

                -- Defaults TRUE too, same "existing installs see no change"
                -- rule as two_to_three_strategy above -- VCP has always just
                -- run for everyone, so adding this toggle must not silently
                -- turn it off for anyone already using it. A fresh reset
                -- (see personal_data_manager.py) explicitly seeds this FALSE
                -- instead, for a new user who hasn't opted in yet.
                INSERT INTO system_feature_settings
                SELECT 'vcp_strategy', TRUE, CURRENT_TIMESTAMP
                WHERE NOT EXISTS (
                    SELECT 1 FROM system_feature_settings
                    WHERE feature_key = 'vcp_strategy'
                );

                -- Unlike vcp_strategy/two_to_three_strategy, this one never
                -- ran for anyone before -- there's no "existing behavior" to
                -- preserve, so TRUE here is a plain "ship it on" product
                -- choice, not a compatibility requirement. Still defaults
                -- FALSE on a fresh reset (see personal_data_manager.py),
                -- matching every other strategy's own opt-in convention there.
                INSERT INTO system_feature_settings
                SELECT 'new_high_low_strategy', TRUE, CURRENT_TIMESTAMP
                WHERE NOT EXISTS (
                    SELECT 1 FROM system_feature_settings
                    WHERE feature_key = 'new_high_low_strategy'
                );

                -- Same "never ran before, TRUE is a product choice not a
                -- compatibility requirement" reasoning as new_high_low_strategy
                -- above, for all three of this batch's own strategies.
                INSERT INTO system_feature_settings
                SELECT 'volume_surge_strategy', TRUE, CURRENT_TIMESTAMP
                WHERE NOT EXISTS (
                    SELECT 1 FROM system_feature_settings
                    WHERE feature_key = 'volume_surge_strategy'
                );

                INSERT INTO system_feature_settings
                SELECT 'ma_bullish_turn_strategy', TRUE, CURRENT_TIMESTAMP
                WHERE NOT EXISTS (
                    SELECT 1 FROM system_feature_settings
                    WHERE feature_key = 'ma_bullish_turn_strategy'
                );

                INSERT INTO system_feature_settings
                SELECT 'macd_golden_cross_strategy', TRUE, CURRENT_TIMESTAMP
                WHERE NOT EXISTS (
                    SELECT 1 FROM system_feature_settings
                    WHERE feature_key = 'macd_golden_cross_strategy'
                );

                INSERT INTO system_feature_settings
                SELECT 'relative_strength_strategy', TRUE, CURRENT_TIMESTAMP
                WHERE NOT EXISTS (
                    SELECT 1 FROM system_feature_settings
                    WHERE feature_key = 'relative_strength_strategy'
                );

                INSERT INTO system_feature_settings
                SELECT 'volume_shrink_pullback_strategy', TRUE, CURRENT_TIMESTAMP
                WHERE NOT EXISTS (
                    SELECT 1 FROM system_feature_settings
                    WHERE feature_key = 'volume_shrink_pullback_strategy'
                );

                INSERT INTO system_feature_settings
                SELECT 'chip_breakout_strategy', TRUE, CURRENT_TIMESTAMP
                WHERE NOT EXISTS (
                    SELECT 1 FROM system_feature_settings
                    WHERE feature_key = 'chip_breakout_strategy'
                );

                -- Unlike every strategy toggle above, defaults FALSE even
                -- for existing installs -- this one changes the shape of an
                -- existing, frequently-used form (补录一笔成交 on 持仓与交易
                -- gains a market selector) rather than adding a passive
                -- discovery list, so turning it on for everyone unasked
                -- would surprise people with new UI they never asked for.
                -- Opt-in only, same seed value personal_data_manager.py
                -- already uses for a fresh reset.
                INSERT INTO system_feature_settings
                SELECT 'us_stock_strategy', FALSE, CURRENT_TIMESTAMP
                WHERE NOT EXISTS (
                    SELECT 1 FROM system_feature_settings
                    WHERE feature_key = 'us_stock_strategy'
                );

                -- Singleton row (id always 1) — 系统设置 replaces the whole
                -- thing on every save, same "整份替换" convention as the
                -- holiday calendar import, not a per-rule table.
                CREATE TABLE IF NOT EXISTS dismissed_work_items (
                    item_key VARCHAR PRIMARY KEY,
                    dismissed_at TIMESTAMPTZ NOT NULL
                );
                CREATE TABLE IF NOT EXISTS discipline_reminders (
                    id INTEGER PRIMARY KEY,
                    callout_headline VARCHAR NOT NULL,
                    callout_subtext VARCHAR,
                    rules_text VARCHAR NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL
                );

                INSERT INTO discipline_reminders
                SELECT 1, '没有机会，空仓就是最好的交易', '先确认计划，再登记真实成交',
                       '计划外的股票不操作
不因上涨追、不因下跌补
跌破既定止损条件，按计划处理', CURRENT_TIMESTAMP
                WHERE NOT EXISTS (SELECT 1 FROM discipline_reminders WHERE id = 1);

                ALTER TABLE daily_operation_plans ADD COLUMN IF NOT EXISTS review_date DATE;
                ALTER TABLE daily_operation_plans ADD COLUMN IF NOT EXISTS status VARCHAR DEFAULT 'published';
                ALTER TABLE daily_operation_plans ADD COLUMN IF NOT EXISTS published_at TIMESTAMPTZ;
                ALTER TABLE intraday_decision_events ADD COLUMN IF NOT EXISTS thesis_change VARCHAR;
                ALTER TABLE intraday_decision_events ADD COLUMN IF NOT EXISTS next_signal VARCHAR;
                ALTER TABLE intraday_decision_events ADD COLUMN IF NOT EXISTS risk_note VARCHAR;
                ALTER TABLE intraday_decision_events ADD COLUMN IF NOT EXISTS tags VARCHAR;
                UPDATE daily_operation_plans
                SET review_date = COALESCE(review_date, trade_date),
                    status = COALESCE(status, 'published'),
                    published_at = CASE
                        WHEN COALESCE(status, 'published') = 'published'
                        THEN COALESCE(published_at, updated_at)
                        ELSE published_at
                    END;
                """
            )

    @staticmethod
    def validate_date(date_text: str) -> str:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_text or ""):
            raise ValueError("计划日期格式无效")
        datetime.strptime(date_text, "%Y-%m-%d")
        return date_text

    @staticmethod
    def _text(value: str | None, maximum: int) -> str:
        return re.sub(r"\s+", " ", str(value or "").strip())[:maximum]

    @classmethod
    def _themes(cls, value: str | None) -> str:
        result = []
        for item in re.split(r"[、,，+＋]+", str(value or "")):
            item = cls._text(item, 20)
            if item and item not in result:
                result.append(item)
        return "、".join(result[:10])

    def save_plan(
        self,
        *,
        trade_date: str,
        market_view: str,
        position_limit_pct: int,
        focus_themes: str,
        strategy_note: str,
        risk_note: str,
        review_date: str | None = None,
        status: str = "published",
    ) -> None:
        trade_date = self.validate_date(trade_date)
        review_date = self.validate_date(review_date or trade_date)
        if review_date > trade_date:
            raise ValueError("复盘依据日期不能晚于计划执行日期")
        if status not in PLAN_STATUSES:
            raise ValueError("计划状态不在允许范围内")
        if market_view not in MARKET_VIEWS:
            raise ValueError("市场判断不在允许范围内")
        position_limit_pct = int(position_limit_pct)
        if not 0 <= position_limit_pct <= 100:
            raise ValueError("仓位上限必须在 0–100% 之间")
        now = datetime.now(SHANGHAI)
        with self._lock, self._connect() as connection:
            existing = connection.execute(
                "SELECT created_at FROM daily_operation_plans WHERE trade_date = ?", [trade_date]
            ).fetchone()
            created_at = existing[0] if existing else now
            connection.execute("DELETE FROM daily_operation_plans WHERE trade_date = ?", [trade_date])
            connection.execute(
                """
                INSERT INTO daily_operation_plans (
                    trade_date, market_view, position_limit_pct, focus_themes,
                    strategy_note, risk_note, created_at, updated_at,
                    review_date, status, published_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    trade_date,
                    market_view,
                    position_limit_pct,
                    self._themes(focus_themes),
                    self._text(strategy_note, 1000),
                    self._text(risk_note, 1000),
                    created_at,
                    now,
                    review_date,
                    status,
                    now if status == "published" else None,
                ],
            )

    def _insert_watchlist_item(
        self, connection, *, trade_date, item_key, thscode, ticker, name, theme,
        rationale, trigger_condition, invalidation_condition, planned_action, now,
    ) -> str:
        """Raw row insert shared by add_watchlist_item and
        add_strategy_candidate_to_plan — existence checks, duplicate policy
        (hard error vs silently reuse-and-link), and 二进三候选 linking are
        each caller's own job; this just writes the row, so the column list
        and table schema only need to be known in one place."""
        item_id = uuid.uuid4().hex
        connection.execute(
            "INSERT INTO daily_watchlist_items VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                item_id, trade_date, item_key, thscode or None, ticker or None, name,
                self._text(theme, 60), self._text(rationale, 500), self._text(trigger_condition, 500),
                self._text(invalidation_condition, 500), planned_action, "watching", now, now,
            ],
        )
        return item_id

    def add_watchlist_item(
        self,
        *,
        trade_date: str,
        thscode: str,
        ticker: str,
        name: str,
        theme: str,
        rationale: str,
        trigger_condition: str,
        invalidation_condition: str,
        planned_action: str,
    ) -> str:
        trade_date = self.validate_date(trade_date)
        name = self._text(name, 40)
        thscode = self._text(thscode, 20).upper()
        ticker = self._text(ticker, 20).upper()
        if thscode and ticker and thscode.split(".", 1)[0] != ticker:
            thscode = ""
        if not name:
            raise ValueError("股票名称不能为空")
        if planned_action not in PLAN_ACTIONS:
            raise ValueError("计划动作不在允许范围内")
        item_key = (thscode or ticker or name).casefold()
        trigger_condition = self._text(trigger_condition, 500)
        invalidation_condition = self._text(invalidation_condition, 500)
        now = datetime.now(SHANGHAI)
        with self._lock, self._connect() as connection:
            exists = connection.execute(
                "SELECT 1 FROM daily_watchlist_items WHERE trade_date = ? AND item_key = ?",
                [trade_date, item_key],
            ).fetchone()
            if exists:
                raise ValueError("该股票已在当日关注清单中")
            # A stock that's ALSO today's 二进三候选 gets the same discipline
            # (触发/失效条件必填) and the same candidate-list linkage no
            # matter which button added it — added from here instead of the
            # candidate row itself, the candidate list's own "✓已加入" state
            # would otherwise stay stale until someone opened that row and
            # re-submitted it there too.
            candidate_id = None
            if ticker:
                candidate_row = connection.execute(
                    """SELECT candidate_id FROM daily_strategy_candidates
                       WHERE target_date=? AND upper(ticker)=? AND plan_item_id IS NULL""",
                    [trade_date, ticker],
                ).fetchone()
                candidate_id = candidate_row[0] if candidate_row else None
            if candidate_id and (not trigger_condition or not invalidation_condition):
                raise ValueError("这只股票是今天的二进三候选，加入计划前请填写触发条件和失效条件")
            item_id = self._insert_watchlist_item(
                connection, trade_date=trade_date, item_key=item_key, thscode=thscode, ticker=ticker,
                name=name, theme=theme, rationale=rationale, trigger_condition=trigger_condition,
                invalidation_condition=invalidation_condition, planned_action=planned_action, now=now,
            )
            if candidate_id:
                connection.execute(
                    "UPDATE daily_strategy_candidates SET plan_item_id=?, updated_at=? WHERE candidate_id=?",
                    [item_id, now, candidate_id],
                )
        return item_id

    def update_watchlist_item(
        self,
        *,
        trade_date: str,
        item_id: str,
        theme: str,
        rationale: str,
        trigger_condition: str,
        invalidation_condition: str,
        planned_action: str,
    ) -> None:
        trade_date = self.validate_date(trade_date)
        item_id = self._text(item_id, 64)
        if planned_action not in PLAN_ACTIONS:
            raise ValueError("计划动作不在允许范围内")
        now = datetime.now(SHANGHAI)
        with self._lock, self._connect() as connection:
            existing = connection.execute(
                "SELECT 1 FROM daily_watchlist_items WHERE trade_date=? AND item_id=?",
                [trade_date, item_id],
            ).fetchone()
            if not existing:
                raise ValueError("没有找到对应的计划股票")
            connection.execute(
                """
                UPDATE daily_watchlist_items SET
                    theme=?, rationale=?,
                    trigger_condition=?, invalidation_condition=?, planned_action=?, updated_at=?
                WHERE trade_date=? AND item_id=?
                """,
                [
                    self._text(theme, 60), self._text(rationale, 500),
                    self._text(trigger_condition, 500),
                    self._text(invalidation_condition, 500), planned_action, now,
                    trade_date, item_id,
                ],
            )

    def delete_watchlist_item(self, *, trade_date: str, item_id: str) -> None:
        trade_date = self.validate_date(trade_date)
        item_id = self._text(item_id, 64)
        with self._lock, self._connect() as connection:
            existing = connection.execute(
                "SELECT 1 FROM daily_watchlist_items WHERE trade_date=? AND item_id=?",
                [trade_date, item_id],
            ).fetchone()
            if not existing:
                raise ValueError("没有找到对应的计划股票")
            has_audit_event = connection.execute(
                "SELECT 1 FROM intraday_decision_events WHERE watchlist_item_id=? LIMIT 1",
                [item_id],
            ).fetchone()
            if has_audit_event:
                raise ValueError("该股票已有盘中或执行记录，不能删除；可以将执行状态改为“已放弃”")
            connection.execute("BEGIN TRANSACTION")
            try:
                connection.execute(
                    "UPDATE daily_strategy_candidates SET plan_item_id=NULL WHERE plan_item_id=?",
                    [item_id],
                )
                connection.execute(
                    "DELETE FROM daily_watchlist_items WHERE trade_date=? AND item_id=?",
                    [trade_date, item_id],
                )
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise

    def get_feature_settings(self) -> dict:
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                "SELECT feature_key, enabled, updated_at FROM system_feature_settings"
            ).fetchall()
        values = {str(row[0]): bool(row[1]) for row in rows}
        result = {
            enabled_key: values.get(feature_key, True)
            for feature_key, enabled_key in FEATURE_ENABLED_KEYS.items()
        }
        result["features"] = values
        return result

    def get_text_setting(self, key: str, default: str = "") -> str:
        with self._lock, self._connect() as connection:
            row = connection.execute("SELECT value FROM system_text_settings WHERE setting_key = ?", [key]).fetchone()
        return row[0] if row else default

    def set_text_setting(self, key: str, value: str) -> None:
        with self._lock, self._connect() as connection:
            connection.execute(
                """INSERT INTO system_text_settings VALUES (?, ?, ?)
                   ON CONFLICT(setting_key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at""",
                [key, value, datetime.now(SHANGHAI)],
            )

    def update_feature_setting(self, *, feature_key: str, enabled: bool | str) -> None:
        if feature_key not in SUPPORTED_FEATURES:
            raise ValueError("不支持的策略功能")
        if isinstance(enabled, str):
            normalized = enabled.strip().lower()
            if normalized not in {"true", "false", "1", "0", "on", "off"}:
                raise ValueError("策略开关状态无效")
            enabled = normalized in {"true", "1", "on"}
        now = datetime.now(SHANGHAI)
        with self._lock, self._connect() as connection:
            connection.execute(
                """INSERT INTO system_feature_settings VALUES (?, ?, ?)
                   ON CONFLICT(feature_key) DO UPDATE
                   SET enabled=excluded.enabled, updated_at=excluded.updated_at""",
                [feature_key, bool(enabled), now],
            )

    # 未完成事项 the user closed (× on a card, or 全部忽略): keyed by
    # "<kind>:<trade_date>", e.g. "review:2026-11-20", so only that one
    # reminder goes away and later days still get theirs.
    @staticmethod
    def _work_item_key(value: str) -> str:
        kind, _, date_text = str(value or "").strip().partition(":")
        if kind not in ("plan", "review"):
            raise ValueError("提醒类型无效")
        datetime.strptime(date_text, "%Y-%m-%d")
        return f"{kind}:{date_text}"

    def dismiss_work_items(self, keys: list[str]) -> int:
        clean = list(dict.fromkeys(self._work_item_key(key) for key in keys if str(key or "").strip()))
        if not clean:
            raise ValueError("没有要关闭的提醒")
        now = datetime.now(SHANGHAI)
        with self._lock, self._connect() as connection:
            for key in clean:
                connection.execute(
                    "INSERT INTO dismissed_work_items VALUES (?, ?) ON CONFLICT (item_key) DO NOTHING", [key, now]
                )
        return len(clean)

    def get_dismissed_work_item_keys(self) -> set[str]:
        with self._lock, self._connect() as connection:
            return {row[0] for row in connection.execute("SELECT item_key FROM dismissed_work_items").fetchall()}

    def restore_dismissed_work_items(self) -> int:
        with self._lock, self._connect() as connection:
            count = connection.execute("SELECT COUNT(*) FROM dismissed_work_items").fetchone()[0]
            connection.execute("DELETE FROM dismissed_work_items")
        return int(count)

    def get_discipline_reminders(self) -> dict:
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT callout_headline, callout_subtext, rules_text FROM discipline_reminders WHERE id = 1"
            ).fetchone()
        headline, subtext, rules_text = row if row else ("", "", "")
        # A line may start with a topic, "止损与止盈｜止损：…" (｜ or |); lines
        # sharing a topic show as one card on 今日总览, in order of first
        # appearance, numbered by their place in the whole list. Lines with no
        # topic land in a trailing "其他" card.
        rules, groups = [], {}
        for line in (rules_text or "").splitlines():
            line = line.strip()
            if not line:
                continue
            topic, text = "", line
            match = re.match(r"^([^｜|]{1,12})[｜|](.+)$", line)
            if match and match.group(1).strip() and match.group(2).strip():
                topic, text = match.group(1).strip(), match.group(2).strip()
            rules.append(text)
            groups.setdefault(topic, []).append({"index": len(rules), "text": text})
        ordered = [{"name": name, "rules": items} for name, items in groups.items() if name]
        if "" in groups:
            ordered.append({"name": "其他" if ordered else "", "rules": groups[""]})
        return {
            "callout_headline": headline or "",
            "callout_subtext": subtext or "",
            "rules": rules,
            "groups": ordered,
            "rules_text": rules_text or "",
        }

    def save_discipline_reminders(self, *, callout_headline: str, callout_subtext: str, rules_text: str) -> None:
        headline = self._text(callout_headline, 200)
        if not headline:
            raise ValueError("提示标题不能为空")
        subtext = self._text(callout_subtext, 200)
        # NOT _text() — that collapses all whitespace (newlines included)
        # into single spaces, which would merge every rule onto one line.
        # Just drop blank lines and cap overall length instead.
        rules = "\n".join(line.strip() for line in (rules_text or "").splitlines() if line.strip())[:4000]
        now = datetime.now(SHANGHAI)
        with self._lock, self._connect() as connection:
            connection.execute(
                """INSERT INTO discipline_reminders VALUES (1, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE
                   SET callout_headline=excluded.callout_headline,
                       callout_subtext=excluded.callout_subtext,
                       rules_text=excluded.rules_text,
                       updated_at=excluded.updated_at""",
                [headline, subtext, rules, now],
            )

    @staticmethod
    def _candidate_money(value: float | int | None) -> str:
        value = float(value or 0)
        if value >= 100_000_000:
            return f"{value / 100_000_000:.2f}亿"
        if value >= 10_000:
            return f"{value / 10_000:.0f}万"
        return f"{value:.0f}"

    def sync_two_to_three_candidates(
        self, *, source_date: str, target_date: str, items: list[dict]
    ) -> dict:
        """Idempotently persist the source day's two-board stocks for next-session review."""
        source_date = self.validate_date(source_date)
        target_date = self.validate_date(target_date)
        if target_date <= source_date:
            raise ValueError("二进三候选的目标交易日必须晚于来源交易日")
        candidates = []
        for item in items:
            if int(item.get("continue_day_cnt") or 0) != 2:
                continue
            ticker = re.sub(r"\D", "", str(item.get("ticker") or item.get("thscode") or ""))[:6]
            name = self._text(item.get("name"), 40)
            if len(ticker) != 6 or not name:
                continue
            candidates.append((ticker, name, item))

        now = datetime.now(SHANGHAI)
        inserted = 0
        with self._lock, self._connect() as connection:
            for ticker, name, item in candidates:
                existing = connection.execute(
                    """SELECT candidate_id FROM daily_strategy_candidates
                       WHERE strategy_key=? AND source_date=? AND ticker=?""",
                    [STRATEGY_KEY_TWO_TO_THREE, source_date, ticker],
                ).fetchone()
                values = [
                    target_date,
                    self._text(item.get("thscode"), 20).upper() or None,
                    name,
                    bool(item.get("is_st")),
                    bool(item.get("is_new")),
                    int(item.get("continue_day_cnt") or 2),
                    self._text(item.get("limit_up_time"), 12) or None,
                    self._text(item.get("limit_up_reason"), 500),
                    float(item.get("seal_money") or 0),
                    float(item.get("max_seal_money") or 0),
                    now,
                ]
                if existing:
                    connection.execute(
                        """UPDATE daily_strategy_candidates SET
                           target_date=?, thscode=?, name=?, is_st=?, is_new=?, board_count=?,
                           limit_up_time=?, limit_up_reason=?, seal_money=?, max_seal_money=?, updated_at=?
                           WHERE candidate_id=?""",
                        [*values, existing[0]],
                    )
                else:
                    connection.execute(
                        """INSERT INTO daily_strategy_candidates VALUES (
                           ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', '', NULL, NULL, ?, ?
                        )""",
                        [
                            uuid.uuid4().hex,
                            STRATEGY_KEY_TWO_TO_THREE,
                            source_date,
                            target_date,
                            self._text(item.get("thscode"), 20).upper() or None,
                            ticker,
                            name,
                            bool(item.get("is_st")),
                            bool(item.get("is_new")),
                            int(item.get("continue_day_cnt") or 2),
                            self._text(item.get("limit_up_time"), 12) or None,
                            self._text(item.get("limit_up_reason"), 500),
                            float(item.get("seal_money") or 0),
                            float(item.get("max_seal_money") or 0),
                            now,
                            now,
                        ],
                    )
                    inserted += 1
        return {"candidate_count": len(candidates), "inserted_count": inserted}

    def get_two_to_three_candidates(self, target_date: str) -> dict:
        target_date = self.validate_date(target_date)
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                """SELECT candidate_id, CAST(source_date AS VARCHAR) source_date,
                          CAST(target_date AS VARCHAR) target_date, thscode, ticker, name,
                          is_st, is_new, board_count, limit_up_time, limit_up_reason,
                          seal_money, max_seal_money, review_status, review_note,
                          plan_item_id, promoted_at, created_at, updated_at
                   FROM daily_strategy_candidates
                   WHERE strategy_key=? AND target_date=?
                   ORDER BY CASE review_status
                     WHEN 'focus' THEN 1 WHEN 'conditional' THEN 2
                     WHEN 'pending' THEN 3 ELSE 4 END,
                     seal_money DESC NULLS LAST, ticker""",
                [STRATEGY_KEY_TWO_TO_THREE, target_date],
            )
            names = [item[0] for item in cursor.description]
            rows = [dict(zip(names, row)) for row in cursor.fetchall()]
        for row in rows:
            row["review_status_label"] = STRATEGY_REVIEW_LABELS.get(
                row["review_status"], row["review_status"]
            )
            row["seal_money_text"] = self._candidate_money(row.get("seal_money"))
            row["max_seal_money_text"] = self._candidate_money(row.get("max_seal_money"))
            row["is_planned"] = bool(row.get("plan_item_id"))
            row["is_promoted"] = row.get("promoted_at") is not None
        return {
            "strategy_key": STRATEGY_KEY_TWO_TO_THREE,
            "strategy_label": "二板进三板",
            "target_date": target_date,
            "source_date": rows[0]["source_date"] if rows else None,
            "items": rows,
            "count": len(rows),
            "focus_count": sum(1 for row in rows if row["review_status"] == "focus"),
            "conditional_count": sum(1 for row in rows if row["review_status"] == "conditional"),
            "excluded_count": sum(1 for row in rows if row["review_status"] == "excluded"),
            "planned_count": sum(1 for row in rows if row["is_planned"]),
            "promoted_count": sum(1 for row in rows if row["is_promoted"]),
            "review_statuses": [(value, STRATEGY_REVIEW_LABELS[value]) for value in STRATEGY_REVIEW_STATUSES],
        }

    def update_strategy_candidate(
        self, *, target_date: str, candidate_id: str, review_status: str, review_note: str
    ) -> None:
        target_date = self.validate_date(target_date)
        if review_status not in STRATEGY_REVIEW_STATUSES:
            raise ValueError("候选筛选状态不在允许范围内")
        review_note = self._text(review_note, 800)
        if review_status == "excluded" and not review_note:
            raise ValueError("排除候选时请记录原因")
        with self._lock, self._connect() as connection:
            result = connection.execute(
                """UPDATE daily_strategy_candidates
                   SET review_status=?, review_note=?, updated_at=?
                   WHERE candidate_id=? AND target_date=?""",
                [review_status, review_note, datetime.now(SHANGHAI), candidate_id, target_date],
            )
            if result.fetchone()[0] != 1:
                raise ValueError("没有找到对应的二进三候选")

    def add_strategy_candidate_to_plan(
        self, *, target_date: str, candidate_id: str, theme: str, rationale: str,
        trigger_condition: str, invalidation_condition: str, planned_action: str,
    ) -> str:
        target_date = self.validate_date(target_date)
        if planned_action not in PLAN_ACTIONS:
            raise ValueError("计划动作不在允许范围内")
        trigger_condition = self._text(trigger_condition, 500)
        invalidation_condition = self._text(invalidation_condition, 500)
        if not trigger_condition or not invalidation_condition:
            raise ValueError("筛入计划前请填写触发条件和失效条件")
        with self._lock, self._connect() as connection:
            row = connection.execute(
                """SELECT thscode, ticker, name, limit_up_reason, plan_item_id
                   FROM daily_strategy_candidates WHERE candidate_id=? AND target_date=?""",
                [candidate_id, target_date],
            ).fetchone()
            if not row:
                raise ValueError("没有找到对应的二进三候选")
            thscode, ticker, name, limit_reason, existing_plan_id = row
            if existing_plan_id:
                # Silently returning the existing item_id here used to make
                # this look like it succeeded even when it didn't — reachable
                # in practice whenever the same candidate is already in the
                # plan (added from 复盘与计划 or the quote page's own 二进三
                # tab) and a second, stale tab submits new theme/rationale/
                # trigger text for it: that text would just be discarded with
                # no error, no update, and no sign anything went wrong. This
                # candidate is only ever meant to be added to the plan once —
                # further edits belong on 复盘与计划, not through this form.
                raise ValueError("该股票已加入今日计划，请前往复盘与计划页面编辑")
            item_key = (thscode or ticker or name).casefold()
            existing = connection.execute(
                "SELECT item_id FROM daily_watchlist_items WHERE trade_date=? AND item_key=?",
                [target_date, item_key],
            ).fetchone()
            now = datetime.now(SHANGHAI)
            if existing:
                item_id = str(existing[0])
            else:
                candidate_rationale = self._text(rationale, 500) or self._text(
                    f"二进三候选：{limit_reason or '前一交易日二连板'}", 500
                )
                item_id = self._insert_watchlist_item(
                    connection, trade_date=target_date, item_key=item_key, thscode=thscode, ticker=ticker,
                    name=name, theme=theme, rationale=candidate_rationale, trigger_condition=trigger_condition,
                    invalidation_condition=invalidation_condition, planned_action=planned_action, now=now,
                )
            connection.execute(
                "UPDATE daily_strategy_candidates SET plan_item_id=?, updated_at=? WHERE candidate_id=?",
                [item_id, now, candidate_id],
            )
        return item_id

    def get_watchlist_item(self, *, trade_date: str, item_id: str) -> dict:
        trade_date = self.validate_date(trade_date)
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                """SELECT item_id, thscode, ticker, name, theme, rationale
                   FROM daily_watchlist_items WHERE trade_date=? AND item_id=?""",
                [trade_date, item_id],
            )
            row = cursor.fetchone()
            if not row:
                raise ValueError("没有找到对应的计划股票")
            return dict(zip([item[0] for item in cursor.description], row))

    def mark_candidate_promoted(self, *, target_date: str, candidate_id: str) -> None:
        target_date = self.validate_date(target_date)
        now = datetime.now(SHANGHAI)
        with self._lock, self._connect() as connection:
            result = connection.execute(
                """UPDATE daily_strategy_candidates SET promoted_at=COALESCE(promoted_at, ?), updated_at=?
                   WHERE candidate_id=? AND target_date=?""",
                [now, now, candidate_id, target_date],
            )
            if result.fetchone()[0] != 1:
                raise ValueError("没有找到对应的二进三候选")

    def get_strategy_candidate(self, *, target_date: str, candidate_id: str) -> dict:
        target_date = self.validate_date(target_date)
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                """SELECT candidate_id, thscode, ticker, name, limit_up_reason
                   FROM daily_strategy_candidates WHERE candidate_id=? AND target_date=?""",
                [candidate_id, target_date],
            )
            row = cursor.fetchone()
            if not row:
                raise ValueError("没有找到对应的二进三候选")
            return dict(zip([item[0] for item in cursor.description], row))

    def update_watch_status(self, *, trade_date: str, item_id: str, status: str) -> dict:
        trade_date = self.validate_date(trade_date)
        if status not in WATCH_STATUSES:
            raise ValueError("关注状态不在允许范围内")
        with self._lock, self._connect() as connection:
            row = connection.execute(
                """
                SELECT status, thscode, ticker, name, planned_action
                FROM daily_watchlist_items WHERE trade_date = ? AND item_id = ?
                """,
                [trade_date, item_id],
            ).fetchone()
            if not row:
                raise ValueError("没有找到对应的关注股票")
            old_status, thscode, ticker, name, planned_action = row
            if old_status == status:
                return {"changed": False, "event_id": None, "from_status": old_status, "to_status": status}
            now = datetime.now(SHANGHAI)
            event_id = uuid.uuid4().hex
            action = (
                planned_action if status == "executed"
                else "放弃" if status == "abandoned"
                else "观察"
            )
            system_note = f"关注状态：{STATUS_LABELS.get(old_status, old_status)} → {STATUS_LABELS[status]}"
            connection.execute("BEGIN TRANSACTION")
            try:
                connection.execute(
                    "UPDATE daily_watchlist_items SET status = ?, updated_at = ? WHERE trade_date = ? AND item_id = ?",
                    [status, now, trade_date, item_id],
                )
                connection.execute(
                    """
                    INSERT INTO intraday_decision_events (
                        event_id, trade_date, occurred_at, event_type, source_type,
                        watchlist_item_id, thscode, ticker, stock_name, action,
                        price, position_pct, content, system_note, status_from,
                        status_to, plan_scope, needs_detail, created_at, updated_at
                    ) VALUES (?, ?, ?, 'operation', 'watch_status', ?, ?, ?, ?, ?,
                              NULL, NULL, '', ?, ?, ?, 'planned', TRUE, ?, ?)
                    """,
                    [
                        event_id, trade_date, now, item_id, thscode, ticker, name,
                        action, system_note, old_status, status, now, now,
                    ],
                )
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise
        return {"changed": True, "event_id": event_id, "from_status": old_status, "to_status": status}

    @staticmethod
    def _number(value: str | float | int | None, *, minimum: float, maximum: float | None = None) -> float | None:
        if value is None or str(value).strip() == "":
            return None
        try:
            number = float(value)
        except (TypeError, ValueError) as exc:
            raise ValueError("价格或仓位格式无效") from exc
        if number < minimum or (maximum is not None and number > maximum):
            raise ValueError("价格或仓位超出允许范围")
        return number

    @classmethod
    def _occurred_at(cls, trade_date: str, occurred_time: str | None) -> datetime:
        occurred_time = str(occurred_time or "").strip() or datetime.now(SHANGHAI).strftime("%H:%M")
        if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", occurred_time):
            raise ValueError("记录时间格式无效")
        return datetime.strptime(f"{trade_date} {occurred_time}", "%Y-%m-%d %H:%M").replace(tzinfo=SHANGHAI)

    def add_intraday_event(
        self, *, trade_date: str, occurred_time: str, event_type: str,
        stock_name: str, ticker: str, thscode: str, content: str,
        action: str = "未标记", price: str | float | None = None,
        position_pct: str | float | None = None, needs_detail: bool = False,
        thesis_change: str = "", next_signal: str = "", risk_note: str = "", tags: str = "",
    ) -> str:
        trade_date = self.validate_date(trade_date)
        if event_type not in INTRADAY_EVENT_TYPES:
            raise ValueError("记录类型不在允许范围内")
        if action not in INTRADAY_ACTIONS:
            raise ValueError("操作动作不在允许范围内")
        thesis_change = (thesis_change or "").strip()
        if thesis_change and thesis_change not in THESIS_CHANGES:
            raise ValueError("逻辑变化不在允许范围内")
        content = self._text(content, RECORD_CONTENT_LIMIT)
        if not content:
            raise ValueError("请填写盘中观察或操作理由")
        stock_name = self._text(stock_name, 40)
        ticker = self._text(ticker, 20).upper()
        thscode = self._text(thscode, 20).upper()
        occurred_at = self._occurred_at(trade_date, occurred_time)
        event_id = uuid.uuid4().hex
        now = datetime.now(SHANGHAI)
        with self._lock, self._connect() as connection:
            planned = False
            if stock_name or ticker or thscode:
                planned = bool(connection.execute(
                    """
                    SELECT 1 FROM daily_watchlist_items
                    WHERE trade_date = ? AND (
                        (? <> '' AND lower(name) = lower(?)) OR
                        (? <> '' AND upper(ticker) = upper(?)) OR
                        (? <> '' AND upper(thscode) = upper(?))
                    ) LIMIT 1
                    """,
                    [trade_date, stock_name, stock_name, ticker, ticker, thscode, thscode],
                ).fetchone())
            plan_scope = "planned" if planned else "unplanned" if (stock_name or ticker or thscode) else "general"
            connection.execute(
                """
                INSERT INTO intraday_decision_events (
                    event_id, trade_date, occurred_at, event_type, source_type,
                    watchlist_item_id, thscode, ticker, stock_name, action,
                    price, position_pct, content, system_note, status_from,
                    status_to, plan_scope, needs_detail, created_at, updated_at,
                    thesis_change, next_signal, risk_note, tags
                ) VALUES (?, ?, ?, ?, 'manual', NULL, ?, ?, ?, ?, ?, ?, ?, '',
                          NULL, NULL, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    event_id, trade_date, occurred_at, event_type, thscode or None,
                    ticker or None, stock_name or None, action,
                    self._number(price, minimum=0.000001),
                    self._number(position_pct, minimum=0, maximum=100),
                    content, plan_scope, bool(needs_detail), now, now,
                    thesis_change or None, self._text(next_signal, 1500) or None,
                    self._text(risk_note, 1500) or None, normalize_record_tags(tags) or None,
                ],
            )
        return event_id

    def update_intraday_event(
        self, *, trade_date: str, event_id: str, occurred_time: str,
        content: str, action: str, price: str | float | None,
        position_pct: str | float | None,
    ) -> None:
        trade_date = self.validate_date(trade_date)
        if action not in INTRADAY_ACTIONS:
            raise ValueError("操作动作不在允许范围内")
        content = self._text(content, RECORD_CONTENT_LIMIT)
        requested_occurred_at = self._occurred_at(trade_date, occurred_time)
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT source_type, occurred_at FROM intraday_decision_events WHERE trade_date = ? AND event_id = ?",
                [trade_date, event_id],
            ).fetchone()
            if not row:
                raise ValueError("没有找到对应的盘中记录")
            if row[0] == "manual" and not content:
                raise ValueError("手动记录的内容不能为空")
            occurred_at = requested_occurred_at
            existing_occurred_at = row[1]
            if existing_occurred_at.tzinfo is None:
                existing_occurred_at = existing_occurred_at.replace(tzinfo=SHANGHAI)
            else:
                existing_occurred_at = existing_occurred_at.astimezone(SHANGHAI)
            # 状态联动可能是在下一个自然日补录，却仍归属于上一交易日。
            # 编辑时只调整时分，不能把真实的跨日记录悄悄改回交易日当天。
            if row[0] == "watch_status" and existing_occurred_at.date() > datetime.strptime(trade_date, "%Y-%m-%d").date():
                occurred_at = existing_occurred_at.replace(
                    hour=requested_occurred_at.hour, minute=requested_occurred_at.minute,
                    second=0, microsecond=0,
                )
            connection.execute(
                """
                UPDATE intraday_decision_events
                SET occurred_at = ?, content = ?, action = ?, price = ?, position_pct = ?,
                    needs_detail = ?, updated_at = ?
                WHERE trade_date = ? AND event_id = ?
                """,
                [
                    occurred_at, content, action,
                    self._number(price, minimum=0.000001),
                    self._number(position_pct, minimum=0, maximum=100),
                    row[0] == "watch_status" and not bool(content), datetime.now(SHANGHAI),
                    trade_date, event_id,
                ],
            )

    def delete_intraday_event(self, *, trade_date: str, event_id: str) -> None:
        trade_date = self.validate_date(trade_date)
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT source_type FROM intraday_decision_events WHERE trade_date = ? AND event_id = ?",
                [trade_date, event_id],
            ).fetchone()
            if not row:
                raise ValueError("没有找到对应的盘中记录")
            if row[0] != "manual":
                raise ValueError("状态联动记录用于保留决策轨迹，不能删除，可补充说明")
            connection.execute(
                "DELETE FROM intraday_decision_events WHERE trade_date = ? AND event_id = ?",
                [trade_date, event_id],
            )

    def get_tickers_with_manual_notes(self) -> set[str]:
        """Every ticker that's ever had a manual 快速记一条 note written against
        it — cheap existence check for surfacing a "has notes" hint on other
        stock lists (e.g. 专业看盘's 最近浏览), without pulling each ticker's
        full note history just to know whether it has any."""
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                "SELECT DISTINCT ticker FROM intraday_decision_events WHERE source_type = 'manual' AND ticker IS NOT NULL AND ticker != ''"
            ).fetchall()
        return {row[0] for row in rows}

    def get_intraday_events_for_ticker(self, ticker: str, *, limit: int = 60) -> dict:
        """Every decision-journal entry logged against this ticker — your own
        manual 快速记一条 notes AND the automatic 关注状态变更 log (e.g.
        观察中 → 已放弃) — across ALL trading days, not scoped to one day's
        archive like get_intraday_view. Lets a stock that was never added to
        个股跟踪 still have a browsable history of whatever's been jotted down
        (or auto-logged) about it while looking at its chart, instead of
        those notes being findable only by digging back through daily
        archives one at a time.

        manual_count deliberately excludes the auto-logged status entries
        UNLESS you've gone back and filled in their content (see
        update_intraday_event's "补充执行细节" path) — a 关注状态变更 starts
        as a bare system line with empty content, but once you've written
        your own reasoning into it, it's no different from a hand-written
        note and should count as one. It's what the quote page's "临时记录"
        trigger button counts, and that button is specifically the entry
        point for writing NEW manual notes, not a tally of everything
        system-logged about the stock -- a still-empty status entry stays
        excluded."""
        ticker = self._text(ticker, 20).upper()
        if not ticker:
            return {"entries": [], "manual_count": 0}
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                """
                SELECT event_id, CAST(trade_date AS VARCHAR) trade_date, occurred_at, created_at,
                       event_type, source_type, content, system_note,
                       thesis_change, next_signal, risk_note, tags
                FROM intraday_decision_events
                WHERE upper(ticker) = ?
                ORDER BY created_at DESC
                LIMIT ?
                """,
                [ticker, limit],
            )
            columns = [item[0] for item in cursor.description]
            rows = [dict(zip(columns, row)) for row in cursor.fetchall()]
            # Counted over every row, not just the `limit` shown: the 记录
            # button's "· N" is "how much have I written on this stock".
            manual_count = connection.execute(
                """SELECT COUNT(*) FROM intraday_decision_events
                   WHERE upper(ticker) = ? AND (source_type = 'manual' OR COALESCE(content, '') <> '')""",
                [ticker],
            ).fetchone()[0]
        entries = []
        for row in rows:
            is_manual = row["source_type"] == "manual"
            occurred_at = row["occurred_at"]
            created_at = row["created_at"]
            entries.append({
                "event_id": row["event_id"],
                "kind": "note" if is_manual else "status",
                "trade_date": row["trade_date"],
                "occurred_at": occurred_at.isoformat() if occurred_at else "",
                "occurred_time": occurred_at.astimezone(SHANGHAI).strftime("%H:%M") if occurred_at else "",
                # occurred_at is trade_date + occurred_time glued back together
                # (see add_intraday_event/_occurred_at) -- it's deliberately
                # the ATTRIBUTED trading-day moment, not the real one, since a
                # weekend/pre-open note still needs to sort and group under
                # the trading day it's actually about. created_at is the one
                # honest "when did I actually write this" timestamp; the
                # frontend uses it to show "记录于 MM-DD HH:MM" whenever its
                # date differs from trade_date, same as 个股跟踪's timeline.
                "created_at": created_at.astimezone(SHANGHAI).isoformat() if created_at else "",
                "label": INTRADAY_EVENT_TYPES.get(row["event_type"], row["event_type"]) if is_manual else "状态变更",
                "text": row["content"] or row["system_note"],
                "thesis_change": row["thesis_change"] or "",
                "thesis_label": THESIS_CHANGE_LABELS.get(row["thesis_change"] or "", ""),
                "next_signal": row["next_signal"] or "",
                "risk_note": row["risk_note"] or "",
                "tags": row["tags"] or "",
            })
        return {"entries": entries, "manual_count": manual_count}

    def get_plan_history_for_ticker(self, ticker: str) -> list[dict]:
        """Every 当日计划 entry this ticker has ever had, across all trading
        days -- backs the quote page's K-line 当日计划 badge (see
        _quote_panel_context's plan_day_markers). Same structured fields as
        the plan-detail modal (see quote_update_plan_item) so a past day's
        badge popover can reuse that exact read-only field layout instead
        of a differently-shaped summary."""
        ticker = self._text(ticker, 20).upper()
        if not ticker:
            return []
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                """
                SELECT item_id, CAST(trade_date AS VARCHAR) AS trade_date, theme, rationale,
                       trigger_condition, invalidation_condition, planned_action, status
                FROM daily_watchlist_items
                WHERE upper(ticker) = ?
                ORDER BY trade_date DESC
                """,
                [ticker],
            )
            columns = [item[0] for item in cursor.description]
            return [dict(zip(columns, row)) for row in cursor.fetchall()]

    def get_intraday_view(self, trade_date: str) -> dict:
        trade_date = self.validate_date(trade_date)
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                """
                SELECT event_id, CAST(trade_date AS VARCHAR) AS trade_date, occurred_at,
                       event_type, source_type, watchlist_item_id, thscode, ticker,
                       stock_name, action, price, position_pct, content, system_note,
                       status_from, status_to, plan_scope, needs_detail, created_at, updated_at
                FROM intraday_decision_events WHERE trade_date = ?
                ORDER BY updated_at DESC, occurred_at DESC, created_at DESC
                """,
                [trade_date],
            )
            names = [item[0] for item in cursor.description]
            events = [dict(zip(names, row)) for row in cursor.fetchall()]
        trade_day = datetime.strptime(trade_date, "%Y-%m-%d").date()
        for event in events:
            occurred = event["occurred_at"]
            if occurred.tzinfo is None:
                occurred = occurred.replace(tzinfo=SHANGHAI)
            occurred = occurred.astimezone(SHANGHAI)
            updated = event["updated_at"]
            if updated.tzinfo is None:
                updated = updated.replace(tzinfo=SHANGHAI)
            updated = updated.astimezone(SHANGHAI)
            created = event["created_at"]
            if created.tzinfo is None:
                created = created.replace(tzinfo=SHANGHAI)
            created = created.astimezone(SHANGHAI)
            event["occurred_time"] = occurred.strftime("%H:%M")
            event["occurred_iso"] = occurred.isoformat(timespec="minutes")
            event["occurred_after_trade_day"] = occurred.date() > trade_day
            after_market_activity = updated.date() > trade_day or (
                updated.date() == trade_day and (updated.hour, updated.minute) >= (15, 0)
            )
            event["display_time"] = "盘后补充" if after_market_activity else event["occurred_time"]
            event["supplement_time_label"] = ""
            if after_market_activity:
                event["supplement_time_label"] = updated.strftime("%m-%d %H:%M")
            event["event_type_label"] = INTRADAY_EVENT_TYPES.get(event["event_type"], event["event_type"])
            event["action_tone"] = INTRADAY_ACTION_TONES.get(event["action"])
            event["source_label"] = "状态联动" if event["source_type"] == "watch_status" else "手动记录"
            event["plan_scope_label"] = PLAN_SCOPE_LABELS.get(event["plan_scope"], event["plan_scope"])
            event["symbol"] = event.get("ticker") or event.get("thscode") or ""
        return {
            "trade_date": trade_date,
            "events": events,
            "event_count": len(events),
            "manual_count": sum(1 for item in events if item["source_type"] == "manual"),
            "operation_count": sum(1 for item in events if item["event_type"] == "operation"),
            "pending_count": sum(1 for item in events if item["needs_detail"]),
            "event_types": tuple(INTRADAY_EVENT_TYPES.items()),
            "actions": INTRADAY_ACTIONS,
            "default_time": datetime.now(SHANGHAI).strftime("%H:%M"),
        }

    def get_daily_plan(self, trade_date: str) -> dict:
        trade_date = self.validate_date(trade_date)
        with self._lock, self._connect() as connection:
            plan_cursor = connection.execute(
                "SELECT * FROM daily_operation_plans WHERE trade_date = ?", [trade_date]
            )
            plan_row = plan_cursor.fetchone()
            plan = dict(zip([item[0] for item in plan_cursor.description], plan_row)) if plan_row else None
            item_cursor = connection.execute(
                """
                SELECT item_id, CAST(trade_date AS VARCHAR) AS trade_date, thscode, ticker,
                       name, theme, rationale, trigger_condition, invalidation_condition,
                       planned_action, status, created_at, updated_at
                FROM daily_watchlist_items
                WHERE trade_date = ?
                ORDER BY CASE status
                    WHEN 'triggered' THEN 1 WHEN 'watching' THEN 2
                    WHEN 'executed' THEN 3 ELSE 4 END,
                    created_at
                """,
                [trade_date],
            )
            item_names = [item[0] for item in item_cursor.description]
            items = [dict(zip(item_names, row)) for row in item_cursor.fetchall()]

        for item in items:
            item["status_label"] = STATUS_LABELS.get(item["status"], item["status"])
        focus_themes = str((plan or {}).get("focus_themes") or "")
        status = (plan or {}).get("status") or "draft"
        created_at = (plan or {}).get("created_at")
        creation_timing = None
        if created_at:
            local_created = created_at.astimezone(SHANGHAI) if created_at.tzinfo else created_at.replace(tzinfo=SHANGHAI)
            created_date = local_created.strftime("%Y-%m-%d")
            if created_date < trade_date:
                creation_timing = "盘前制定"
            elif created_date > trade_date:
                creation_timing = "历史补录"
            elif local_created.strftime("%H:%M") < "09:30":
                creation_timing = "当日盘前"
            else:
                creation_timing = "盘中补建"
        return {
            "trade_date": trade_date,
            "review_date": str((plan or {}).get("review_date") or trade_date),
            "plan_saved": bool(plan),
            "status": status,
            "status_label": "已发布" if status == "published" else "草稿",
            "is_published": bool(plan) and status == "published",
            "published_at": (plan or {}).get("published_at"),
            "created_at": created_at,
            "creation_timing": creation_timing,
            "market_view": (plan or {}).get("market_view") or "未判断",
            "position_limit_pct": int((plan or {}).get("position_limit_pct") or 0),
            "focus_themes": focus_themes,
            "focus_theme_list": [item for item in focus_themes.split("、") if item],
            "strategy_note": (plan or {}).get("strategy_note") or "",
            "risk_note": (plan or {}).get("risk_note") or "",
            "updated_at": (plan or {}).get("updated_at"),
            "updated_time": (plan or {}).get("updated_at").strftime("%H:%M") if plan else None,
            "items": items,
            "item_count": len(items),
            "triggered_count": sum(1 for item in items if item["status"] == "triggered"),
            "executed_count": sum(1 for item in items if item["status"] == "executed"),
            "market_views": MARKET_VIEWS,
            "plan_actions": PLAN_ACTIONS,
            "watch_statuses": [(value, STATUS_LABELS[value]) for value in WATCH_STATUSES],
        }

    def get_recent_plan_dates(self, limit: int) -> list[str]:
        """The most recent `limit` distinct trade_dates that actually have
        watchlist items — backs the quote-page sidebar's multi-day 当日计划
        grouping (see get_daily_plan_items_batch), so a date with a saved
        plan but zero stocks added yet never shows up as an empty group."""
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                "SELECT DISTINCT CAST(trade_date AS VARCHAR) FROM daily_watchlist_items "
                "ORDER BY trade_date DESC LIMIT ?",
                [limit],
            ).fetchall()
        return [row[0] for row in rows]

    def get_daily_plan_items_batch(self, trade_dates: list[str]) -> dict[str, list[dict]]:
        """Same per-item shape/ordering as get_daily_plan's item query, batched
        across several trade_dates in one query and grouped by date — used to
        build the quote-page sidebar's multi-day 当日计划 groups without one
        round trip per day."""
        if not trade_dates:
            return {}
        with self._lock, self._connect() as connection:
            placeholders = ",".join("?" for _ in trade_dates)
            cursor = connection.execute(
                f"""
                SELECT item_id, CAST(trade_date AS VARCHAR) AS trade_date, thscode, ticker,
                       name, theme, rationale, trigger_condition, invalidation_condition,
                       planned_action, status, created_at, updated_at
                FROM daily_watchlist_items
                WHERE trade_date IN ({placeholders})
                ORDER BY trade_date DESC, CASE status
                    WHEN 'triggered' THEN 1 WHEN 'watching' THEN 2
                    WHEN 'executed' THEN 3 ELSE 4 END,
                    created_at
                """,
                trade_dates,
            )
            names = [item[0] for item in cursor.description]
            items = [dict(zip(names, row)) for row in cursor.fetchall()]
        grouped: dict[str, list[dict]] = {}
        for item in items:
            item["status_label"] = STATUS_LABELS.get(item["status"], item["status"])
            grouped.setdefault(item["trade_date"], []).append(item)
        return grouped

    def save_session_review(
        self,
        *,
        trade_date: str,
        status: str,
        execution_assessment: str,
        did_well: str,
        needs_improvement: str,
        lesson: str,
        next_day_note: str,
    ) -> None:
        trade_date = self.validate_date(trade_date)
        if status not in {"draft", "completed"}:
            raise ValueError("复盘状态不在允许范围内")
        fields = {
            "execution_assessment": self._text(execution_assessment, 1500),
            "did_well": self._text(did_well, 1500),
            "needs_improvement": self._text(needs_improvement, 1500),
            "lesson": self._text(lesson, 1500),
            "next_day_note": self._text(next_day_note, 1500),
        }
        if status == "completed" and (not fields["execution_assessment"] or not fields["lesson"]):
            raise ValueError("完成复盘前，请至少填写执行评价和核心教训")
        now = datetime.now(SHANGHAI)
        with self._lock, self._connect() as connection:
            existing = connection.execute(
                "SELECT created_at FROM daily_session_reviews WHERE trade_date = ?", [trade_date]
            ).fetchone()
            created_at = existing[0] if existing else now
            connection.execute("DELETE FROM daily_session_reviews WHERE trade_date = ?", [trade_date])
            connection.execute(
                """
                INSERT INTO daily_session_reviews (
                    trade_date, status, execution_assessment, did_well,
                    needs_improvement, lesson, next_day_note, skip_reason,
                    created_at, updated_at, completed_at, skipped_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, '', ?, ?, ?, NULL)
                """,
                [
                    trade_date, status, fields["execution_assessment"], fields["did_well"],
                    fields["needs_improvement"], fields["lesson"], fields["next_day_note"],
                    created_at, now, now if status == "completed" else None,
                ],
            )

    def skip_session_review(self, *, trade_date: str, reason: str) -> None:
        trade_date = self.validate_date(trade_date)
        reason = self._text(reason, 500)
        now = datetime.now(SHANGHAI)
        with self._lock, self._connect() as connection:
            existing = connection.execute(
                "SELECT created_at FROM daily_session_reviews WHERE trade_date = ?", [trade_date]
            ).fetchone()
            created_at = existing[0] if existing else now
            connection.execute("DELETE FROM daily_session_reviews WHERE trade_date = ?", [trade_date])
            connection.execute(
                """
                INSERT INTO daily_session_reviews (
                    trade_date, status, execution_assessment, did_well,
                    needs_improvement, lesson, next_day_note, skip_reason,
                    created_at, updated_at, completed_at, skipped_at
                ) VALUES (?, 'skipped', '', '', '', '', '', ?, ?, ?, NULL, ?)
                """,
                [trade_date, reason, created_at, now, now],
            )

    def get_session_review(self, trade_date: str) -> dict:
        trade_date = self.validate_date(trade_date)
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                "SELECT * FROM daily_session_reviews WHERE trade_date = ?", [trade_date]
            )
            row = cursor.fetchone()
            review = dict(zip([item[0] for item in cursor.description], row)) if row else {}
        status = str(review.get("status") or "pending")
        labels = {"pending": "待复盘", "draft": "草稿", "completed": "已完成", "skipped": "已跳过"}
        updated_at = review.get("updated_at")
        completed_at = review.get("completed_at")
        reference_time = completed_at or review.get("skipped_at") or updated_at
        is_backfill = False
        local_updated = None
        if reference_time:
            local_time = reference_time.astimezone(SHANGHAI) if reference_time.tzinfo else reference_time.replace(tzinfo=SHANGHAI)
            is_backfill = local_time.strftime("%Y-%m-%d") > trade_date
        if updated_at:
            local_updated = updated_at.astimezone(SHANGHAI) if updated_at.tzinfo else updated_at.replace(tzinfo=SHANGHAI)
        return {
            "trade_date": trade_date,
            "status": status,
            "status_label": labels[status],
            "saved": bool(review),
            "is_completed": status == "completed",
            "is_skipped": status == "skipped",
            "is_backfill": is_backfill,
            "execution_assessment": review.get("execution_assessment") or "",
            "did_well": review.get("did_well") or "",
            "needs_improvement": review.get("needs_improvement") or "",
            "lesson": review.get("lesson") or "",
            "next_day_note": review.get("next_day_note") or "",
            "skip_reason": review.get("skip_reason") or "",
            "created_at": review.get("created_at"),
            "updated_at": updated_at,
            "updated_time": local_updated.strftime("%Y-%m-%d %H:%M") if local_updated else None,
        }

    @classmethod
    def _review_tags(cls, value: str | None) -> str:
        result = []
        for item in re.split(r"[、,，]+", str(value or "")):
            item = cls._text(item, 20)
            if item and item not in result:
                result.append(item)
        return "、".join(result[:10])

    def save_stock_review(
        self,
        *,
        trade_date: str,
        ticker: str,
        stock_name: str,
        review_status: str,
        process_grade: str = "",
        plan_adherence: str = "",
        entry_assessment: str = "",
        exit_assessment: str = "",
        risk_assessment: str = "",
        did_well: str = "",
        needs_improvement: str = "",
        lesson: str = "",
        tags: str = "",
        account_id: str = "main",
        market: str = "CN",
    ) -> None:
        trade_date = self.validate_date(trade_date)
        is_us = market == "US"
        # US tickers (e.g. "AAPL") have no digits to preserve -- the CN path's
        # digit-stripping would zero them out. No收盘/timing gate for US either
        # (see add_us_stock_trade's own docstring): it's a plain bookkeeping
        # entry, not a same-day order-entry flow bound to a market session.
        ticker = self._text(ticker, 20).upper() if is_us else re.sub(r"\D", "", str(ticker or ""))
        stock_name = self._text(stock_name, 40)
        review_status = str(review_status or "draft")
        process_grade = str(process_grade or "").upper()
        plan_adherence = str(plan_adherence or "")
        if (not ticker) or (not is_us and len(ticker) != 6) or not stock_name:
            raise ValueError("个股复盘缺少有效的股票代码或名称")
        if review_status not in STOCK_REVIEW_STATUSES:
            raise ValueError("个股复盘状态无效")
        if process_grade and process_grade not in STOCK_REVIEW_GRADES:
            raise ValueError("操作评级必须是 A、B、C 或 D")
        if plan_adherence and plan_adherence not in STOCK_PLAN_ADHERENCE:
            raise ValueError("计划执行评价无效")
        cleaned_lesson = self._text(lesson, 1500)
        if review_status == "completed" and (not process_grade or not plan_adherence or not cleaned_lesson):
            raise ValueError("完成个股复盘前，请填写操作评级、计划执行和核心教训")
        now = datetime.now(SHANGHAI)
        with self._lock, self._connect() as connection:
            existing = connection.execute(
                """SELECT review_id, created_at FROM daily_stock_reviews
                   WHERE account_id=? AND trade_date=? AND ticker=?""",
                [account_id, trade_date, ticker],
            ).fetchone()
            review_id, created_at = (existing[0], existing[1]) if existing else (uuid.uuid4().hex, now)
            connection.execute(
                "DELETE FROM daily_stock_reviews WHERE account_id=? AND trade_date=? AND ticker=?",
                [account_id, trade_date, ticker],
            )
            connection.execute(
                """INSERT INTO daily_stock_reviews (
                       review_id, account_id, trade_date, ticker, stock_name, status,
                       process_grade, plan_adherence, entry_assessment, exit_assessment,
                       risk_assessment, did_well, needs_improvement, lesson, tags,
                       created_at, updated_at, completed_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                [review_id, account_id, trade_date, ticker, stock_name, review_status,
                 process_grade, plan_adherence,
                 self._text(entry_assessment, 1500), self._text(exit_assessment, 1500),
                 self._text(risk_assessment, 1500), self._text(did_well, 1500),
                 self._text(needs_improvement, 1500), cleaned_lesson, self._review_tags(tags),
                 created_at, now, now if review_status == "completed" else None],
            )

    def get_stock_reviews(self, trade_date: str, account_id: str = "main") -> dict[str, dict]:
        trade_date = self.validate_date(trade_date)
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                """SELECT * FROM daily_stock_reviews
                   WHERE account_id=? AND trade_date=? ORDER BY ticker""",
                [account_id, trade_date],
            )
            names = [item[0] for item in cursor.description]
            rows = [dict(zip(names, row)) for row in cursor.fetchall()]
        labels = {"pending": "待复盘", "draft": "草稿", "completed": "已完成"}
        result = {}
        for row in rows:
            updated_at = row.get("updated_at")
            local_updated = updated_at.astimezone(SHANGHAI) if updated_at and updated_at.tzinfo else updated_at
            row.update({
                "status_label": labels.get(row.get("status"), "待复盘"),
                "is_completed": row.get("status") == "completed",
                "saved": True,
                "updated_time": local_updated.strftime("%Y-%m-%d %H:%M") if local_updated else None,
            })
            result[str(row["ticker"])] = row
        return result

    def get_stock_reviews_for_ticker(self, ticker: str, from_date: str, to_date: str, account_id: str = "main") -> list[dict]:
        """One ticker's daily_stock_reviews rows over a date range, most
        recent first -- for the monthly PDF's US-ticker 个股复盘 cards
        (build_monthly_review_context), which have no stock_research_store.
        get_timeline() to pull from (that store's own normalize_ticker
        rejects a non-A股 ticker outright, by design -- see
        us_stock_trades' own schema comment on why US bookkeeping stays out
        of the individual-stock-tracking system entirely). ticker is taken
        as-is (already uppercased by the caller for a US ticker), not run
        through the 6-digit A股 normalize_ticker this store's OTHER review
        methods use -- daily_stock_reviews.ticker is free-text VARCHAR."""
        from_date, to_date = self.validate_date(from_date), self.validate_date(to_date)
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                """SELECT * FROM daily_stock_reviews
                   WHERE account_id=? AND ticker=? AND trade_date BETWEEN ? AND ?
                   ORDER BY trade_date DESC""",
                [account_id, ticker, from_date, to_date],
            )
            names = [item[0] for item in cursor.description]
            rows = [dict(zip(names, row)) for row in cursor.fetchall()]
        labels = {"pending": "待复盘", "draft": "草稿", "completed": "已完成"}
        for row in rows:
            row["status_label"] = labels.get(row.get("status"), "待复盘")
        return rows

    def get_stock_review_stats(self, from_date: str, to_date: str, account_id: str = "main") -> dict:
        """Aggregate daily_stock_reviews over [from_date, to_date] for the
        /statistics page and the monthly PDF: 操作评级(A-D) distribution and
        average (A=4..D=1, over graded reviews only), 计划执行 distribution
        (planned/valid_improvisation/unplanned), and how many of this
        period's reviews were actually completed (vs left as a draft) --
        the "process quality" metrics the raw win-rate/PnL numbers above
        never touch."""
        from_date, to_date = self.validate_date(from_date), self.validate_date(to_date)
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                """SELECT status, process_grade, plan_adherence FROM daily_stock_reviews
                   WHERE account_id=? AND trade_date BETWEEN ? AND ?""",
                [account_id, from_date, to_date],
            ).fetchall()
        grade_points = {"A": 4, "B": 3, "C": 2, "D": 1}
        grade_counts = {grade: 0 for grade in STOCK_REVIEW_GRADES}
        adherence_counts = {key: 0 for key in STOCK_PLAN_ADHERENCE}
        completed_count = 0
        graded_points_sum = 0
        graded_count = 0
        for status, process_grade, plan_adherence in rows:
            if status == "completed":
                completed_count += 1
            if process_grade in grade_counts:
                grade_counts[process_grade] += 1
                graded_points_sum += grade_points[process_grade]
                graded_count += 1
            if plan_adherence in adherence_counts:
                adherence_counts[plan_adherence] += 1
        return {
            "total": len(rows),
            "completed_count": completed_count,
            "grade_counts": grade_counts,
            "avg_grade": round(graded_points_sum / graded_count, 2) if graded_count else None,
            "adherence_counts": adherence_counts,
            "adherence_total": sum(adherence_counts.values()),
        }

    def get_session_activity_index(self) -> dict[str, dict]:
        """Return dates that contain user-owned plan, journal or review data."""
        result: dict[str, dict] = {}
        with self._lock, self._connect() as connection:
            for date_value, count in connection.execute(
                "SELECT CAST(trade_date AS VARCHAR), COUNT(*) FROM daily_operation_plans GROUP BY trade_date"
            ).fetchall():
                result.setdefault(str(date_value), {})["plan_count"] = int(count)
            for date_value, count in connection.execute(
                "SELECT CAST(trade_date AS VARCHAR), COUNT(*) FROM intraday_decision_events GROUP BY trade_date"
            ).fetchall():
                result.setdefault(str(date_value), {})["event_count"] = int(count)
            for date_value, status in connection.execute(
                "SELECT CAST(trade_date AS VARCHAR), status FROM daily_session_reviews"
            ).fetchall():
                result.setdefault(str(date_value), {})["review_status"] = str(status)
        for value in result.values():
            value.setdefault("plan_count", 0)
            value.setdefault("event_count", 0)
            value.setdefault("review_status", "pending")
        return result

    def get_plan_index(self) -> dict[str, dict]:
        """Return compact plan metadata for date navigation."""
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                """
                SELECT CAST(p.trade_date AS VARCHAR) AS trade_date,
                       p.status, p.updated_at, COUNT(w.item_id) AS item_count
                FROM daily_operation_plans p
                LEFT JOIN daily_watchlist_items w ON w.trade_date = p.trade_date
                GROUP BY p.trade_date, p.status, p.updated_at
                ORDER BY p.trade_date DESC
                """
            )
            names = [item[0] for item in cursor.description]
            return {
                str(row[0]): dict(zip(names, row))
                for row in cursor.fetchall()
            }
