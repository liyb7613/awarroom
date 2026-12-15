from __future__ import annotations

import re
import shutil
import threading
import uuid
from datetime import datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

import duckdb

from .plan_store import INTRADAY_EVENT_TYPES, STATUS_LABELS, THESIS_CHANGE_LABELS, THESIS_CHANGES


SHANGHAI = ZoneInfo("Asia/Shanghai")
OBSERVATION_MIGRATION = "observations_into_records_v1"
# What counts as a 个股记录 for ticker d.ticker: anything the user wrote,
# i.e. a manual entry, or an auto 关注状态变更 they later filled in.
RECORD_FILTER = "upper(o.ticker) = d.ticker AND (o.source_type = 'manual' OR COALESCE(o.content, '') <> '')"
TRACKING_STATUSES = ("tracking", "focused", "paused", "archived")
TRACKING_STATUS_LABELS = {
    "tracking": "普通跟踪", "focused": "重点关注", "paused": "暂停观察", "archived": "已归档",
}


class StockResearchStore:
    """Long-lived stock dossiers, tracking cycles and daily observations."""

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
                CREATE TABLE IF NOT EXISTS stock_dossiers (
                    ticker VARCHAR PRIMARY KEY,
                    thscode VARCHAR,
                    stock_name VARCHAR NOT NULL,
                    market VARCHAR NOT NULL,
                    theme VARCHAR,
                    tracking_status VARCHAR NOT NULL,
                    initial_thesis VARCHAR,
                    catalysts VARCHAR,
                    risk_factors VARCHAR,
                    invalidation_condition VARCHAR,
                    first_followed_date DATE NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL,
                    archived_at TIMESTAMPTZ
                );

                CREATE TABLE IF NOT EXISTS stock_tracking_cycles (
                    cycle_id VARCHAR PRIMARY KEY,
                    ticker VARCHAR NOT NULL,
                    started_date DATE NOT NULL,
                    ended_date DATE,
                    start_reason VARCHAR,
                    end_reason VARCHAR,
                    status VARCHAR NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL
                );

                CREATE TABLE IF NOT EXISTS stock_daily_observations (
                    observation_id VARCHAR PRIMARY KEY,
                    ticker VARCHAR NOT NULL,
                    trade_date DATE NOT NULL,
                    thesis_change VARCHAR NOT NULL,
                    observation_text VARCHAR NOT NULL,
                    next_signal VARCHAR,
                    risk_note VARCHAR,
                    tags VARCHAR,
                    created_at TIMESTAMPTZ NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL,
                    UNIQUE(ticker, trade_date)
                );
                """
            )
            connection.execute("ALTER TABLE stock_dossiers ADD COLUMN IF NOT EXISTS sort_order INTEGER")
            # One-time backfill for rows that predate sort_order (or any new
            # row inserted without one, defensively) — seeds it from
            # whatever get_pool's own default ordering already was, so
            # dragging to reorder starts from the list the user already
            # knows, not some arbitrary fresh ordering.
            connection.execute(
                """
                UPDATE stock_dossiers SET sort_order = sub.rn FROM (
                    SELECT ticker, ROW_NUMBER() OVER (
                        ORDER BY CASE tracking_status WHEN 'focused' THEN 1 WHEN 'tracking' THEN 2 WHEN 'paused' THEN 3 ELSE 4 END,
                                 updated_at DESC
                    ) AS rn
                    FROM stock_dossiers
                ) AS sub
                WHERE stock_dossiers.ticker = sub.ticker AND stock_dossiers.sort_order IS NULL
                """
            )

    @staticmethod
    def _text(value: str | None, maximum: int) -> str:
        return re.sub(r"\s+", " ", str(value or "").strip())[:maximum]

    @staticmethod
    def _date(value: str) -> str:
        datetime.strptime(str(value), "%Y-%m-%d")
        return str(value)

    @staticmethod
    def normalize_ticker(value: str) -> str:
        ticker = re.sub(r"\D", "", str(value or ""))
        if len(ticker) != 6:
            raise ValueError("股票代码必须是 6 位数字")
        return ticker

    @staticmethod
    def infer_market(ticker: str) -> str:
        if ticker.startswith(("6", "68")):
            return "SH"
        if ticker.startswith(("0", "3")):
            return "SZ"
        return "BJ"

    @classmethod
    def normalize_tags(cls, value: str | None) -> str:
        tags = []
        for item in re.split(r"[、,，]+", str(value or "")):
            item = cls._text(item, 20)
            if item and item not in tags:
                tags.append(item)
        return "、".join(tags[:12])

    def ensure_stock(
        self, *, ticker: str, stock_name: str, thscode: str = "", theme: str = "",
        followed_date: str | None = None, start_reason: str = "由现有业务记录自动建立",
    ) -> bool:
        ticker = self.normalize_ticker(ticker)
        stock_name = self._text(stock_name, 40)
        if not stock_name:
            raise ValueError("股票名称不能为空")
        followed_date = self._date(followed_date or datetime.now(SHANGHAI).strftime("%Y-%m-%d"))
        market = self.infer_market(ticker)
        thscode = self._text(thscode, 20).upper() or f"{ticker}.{market}"
        now = datetime.now(SHANGHAI)
        with self._lock, self._connect() as connection:
            existing = connection.execute(
                "SELECT tracking_status FROM stock_dossiers WHERE ticker = ?", [ticker]
            ).fetchone()
            if existing:
                connection.execute(
                    """UPDATE stock_dossiers SET stock_name=?, thscode=?, market=?,
                       theme=CASE WHEN ? <> '' THEN ? ELSE theme END, updated_at=? WHERE ticker=?""",
                    [stock_name, thscode, market, self._text(theme, 80), self._text(theme, 80), now, ticker],
                )
                return False
            connection.execute(
                """INSERT INTO stock_dossiers VALUES (?, ?, ?, ?, ?, 'tracking', '', '', '', '', ?, ?, ?, NULL,
                   (SELECT COALESCE(MIN(sort_order), 0) - 1 FROM stock_dossiers))""",
                [ticker, thscode, stock_name, market, self._text(theme, 80), followed_date, now, now],
            )
            connection.execute(
                """INSERT INTO stock_tracking_cycles VALUES (?, ?, ?, NULL, ?, '', 'active', ?, ?)""",
                [uuid.uuid4().hex, ticker, followed_date, self._text(start_reason, 600), now, now],
            )
        return True

    def add_stock(
        self, *, ticker: str, stock_name: str, thscode: str, theme: str,
        followed_date: str, initial_thesis: str, start_reason: str,
    ) -> None:
        ticker = self.normalize_ticker(ticker)
        followed_date = self._date(followed_date)
        stock_name = self._text(stock_name, 40)
        if not stock_name:
            raise ValueError("股票名称不能为空")
        if not self._text(start_reason or initial_thesis, 1000):
            raise ValueError("请填写为什么开始关注")
        with self._lock, self._connect() as connection:
            row = connection.execute("SELECT tracking_status FROM stock_dossiers WHERE ticker=?", [ticker]).fetchone()
        if row and row[0] != "archived":
            raise ValueError("该股票已经在跟踪池中")
        if not row:
            self.ensure_stock(
                ticker=ticker, stock_name=stock_name, thscode=thscode, theme=theme,
                followed_date=followed_date, start_reason=start_reason or initial_thesis,
            )
        else:
            self.change_status(ticker=ticker, status="tracking", reason=start_reason or initial_thesis, change_date=followed_date)
        self.save_profile(
            ticker=ticker, stock_name=stock_name, thscode=thscode, theme=theme,
            initial_thesis=initial_thesis, catalysts="", risk_factors="", invalidation_condition="",
        )

    def save_profile(
        self, *, ticker: str, stock_name: str, thscode: str, theme: str,
        initial_thesis: str, catalysts: str, risk_factors: str, invalidation_condition: str,
    ) -> None:
        ticker = self.normalize_ticker(ticker)
        stock_name = self._text(stock_name, 40)
        if not stock_name:
            raise ValueError("股票名称不能为空")
        market = self.infer_market(ticker)
        thscode = self._text(thscode, 20).upper() or f"{ticker}.{market}"
        with self._lock, self._connect() as connection:
            if not connection.execute("SELECT 1 FROM stock_dossiers WHERE ticker=?", [ticker]).fetchone():
                raise ValueError("没有找到对应的个股档案")
            connection.execute(
                """UPDATE stock_dossiers SET thscode=?, stock_name=?, market=?, theme=?, initial_thesis=?,
                   catalysts=?, risk_factors=?, invalidation_condition=?, updated_at=? WHERE ticker=?""",
                [thscode, stock_name, market, self._text(theme, 80), self._text(initial_thesis, 2000),
                 self._text(catalysts, 1500), self._text(risk_factors, 1500),
                 self._text(invalidation_condition, 1500), datetime.now(SHANGHAI), ticker],
            )

    def change_status(self, *, ticker: str, status: str, reason: str, change_date: str) -> None:
        ticker = self.normalize_ticker(ticker)
        change_date = self._date(change_date)
        if status not in TRACKING_STATUSES:
            raise ValueError("跟踪状态不在允许范围内")
        reason = self._text(reason, 600)
        if status == "archived" and not reason:
            raise ValueError("归档时请填写停止跟踪的原因")
        now = datetime.now(SHANGHAI)
        with self._lock, self._connect() as connection:
            row = connection.execute("SELECT tracking_status FROM stock_dossiers WHERE ticker=?", [ticker]).fetchone()
            if not row:
                raise ValueError("没有找到对应的个股档案")
            old_status = row[0]
            if old_status == status:
                return
            connection.execute("BEGIN TRANSACTION")
            try:
                if status == "archived":
                    connection.execute(
                        """UPDATE stock_tracking_cycles SET ended_date=?, end_reason=?, status='closed', updated_at=?
                           WHERE ticker=? AND status='active'""",
                        [change_date, reason, now, ticker],
                    )
                elif old_status == "archived":
                    connection.execute(
                        """INSERT INTO stock_tracking_cycles VALUES (?, ?, ?, NULL, ?, '', 'active', ?, ?)""",
                        [uuid.uuid4().hex, ticker, change_date, reason or "重新加入跟踪", now, now],
                    )
                connection.execute(
                    "UPDATE stock_dossiers SET tracking_status=?, archived_at=?, updated_at=? WHERE ticker=?",
                    [status, now if status == "archived" else None, now, ticker],
                )
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise

    def migrate_observations_to_records(self, backup_dir: Path | None = None) -> int:
        """One-time move of the old 每日观察 (stock_daily_observations) into
        the unified 个股记录 table (intraday_decision_events), keeping their
        judgment fields. Each one becomes a manual stock_observation record
        at 15:00 of its own trade_date, with its original created/updated
        times. The old rows are left in place, untouched and no longer read;
        a marker row makes this run once, so deleting a migrated record
        later doesn't bring it back. Takes a full database copy first when
        there's anything to move. Needs plan_store's tables to exist."""
        with self._lock, self._connect() as connection:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS app_migrations (name VARCHAR PRIMARY KEY, applied_at TIMESTAMPTZ NOT NULL)"
            )
            if connection.execute("SELECT 1 FROM app_migrations WHERE name = ?", [OBSERVATION_MIGRATION]).fetchone():
                return 0
            rows = connection.execute(
                """SELECT o.observation_id, o.ticker, o.trade_date, o.thesis_change, o.observation_text,
                          o.next_signal, o.risk_note, o.tags, o.created_at, o.updated_at,
                          d.stock_name, d.thscode,
                          EXISTS (SELECT 1 FROM daily_watchlist_items w
                                  WHERE w.trade_date = o.trade_date AND upper(w.ticker) = o.ticker) planned
                   FROM stock_daily_observations o LEFT JOIN stock_dossiers d ON d.ticker = o.ticker"""
            ).fetchall()
            if rows and backup_dir is not None:
                connection.execute("CHECKPOINT")
        if rows and backup_dir is not None:
            backup_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(SHANGHAI).strftime("%Y%m%d-%H%M%S")
            shutil.copy2(self.path, backup_dir / f"pre-records-merge-{stamp}.duckdb")
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN TRANSACTION")
            try:
                for (observation_id, ticker, trade_date, thesis_change, text, next_signal, risk_note, tags,
                     created_at, updated_at, stock_name, thscode, planned) in rows:
                    connection.execute(
                        """INSERT INTO intraday_decision_events (
                               event_id, trade_date, occurred_at, event_type, source_type,
                               watchlist_item_id, thscode, ticker, stock_name, action,
                               price, position_pct, content, system_note, status_from,
                               status_to, plan_scope, needs_detail, created_at, updated_at,
                               thesis_change, next_signal, risk_note, tags
                           )
                           SELECT ?, ?, ?, 'stock_observation', 'manual', NULL, ?, ?, ?, '未标记',
                                  NULL, NULL, ?, '', NULL, NULL, ?, FALSE, ?, ?, ?, ?, ?, ?
                           WHERE NOT EXISTS (SELECT 1 FROM intraday_decision_events WHERE event_id = ?)""",
                        [f"obs_{observation_id}", trade_date,
                         datetime.combine(trade_date, time(15, 0), tzinfo=SHANGHAI),
                         thscode or None, ticker, stock_name or None, text,
                         "planned" if planned else "unplanned", created_at, updated_at,
                         thesis_change or None, next_signal or None, risk_note or None, tags or None,
                         f"obs_{observation_id}"],
                    )
                connection.execute(
                    "INSERT INTO app_migrations VALUES (?, ?)", [OBSERVATION_MIGRATION, datetime.now(SHANGHAI)]
                )
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise
        return len(rows)

    def is_tracking(self, ticker: str) -> bool:
        """True if the ticker is anywhere in the active pool — same "still in
        the pool" definition as get_pool(status="active"): any non-archived
        stage ('tracking', 'focused' or 'paused'), not literally the
        'tracking' stage specifically."""
        ticker = self.normalize_ticker(ticker)
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT tracking_status FROM stock_dossiers WHERE ticker=?", [ticker]
            ).fetchone()
        return bool(row) and row[0] != "archived"

    def get_pool(self, *, status: str = "active", query: str = "") -> list[dict]:
        query = self._text(query, 40)
        where = []
        params = []
        if status == "active":
            where.append("d.tracking_status <> 'archived'")
        elif status in TRACKING_STATUSES:
            where.append("d.tracking_status = ?")
            params.append(status)
        if query:
            where.append("(d.ticker LIKE ? OR lower(d.stock_name) LIKE lower(?) OR lower(COALESCE(d.theme,'')) LIKE lower(?))")
            params.extend([f"%{query}%", f"%{query}%", f"%{query}%"])
        clause = "WHERE " + " AND ".join(where) if where else ""
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                f"""SELECT d.*,
                    (SELECT CAST(MAX(trade_date) AS VARCHAR) FROM intraday_decision_events o WHERE {RECORD_FILTER}) latest_observation_date,
                    (SELECT content FROM intraday_decision_events o WHERE {RECORD_FILTER} ORDER BY trade_date DESC, created_at DESC LIMIT 1) latest_observation,
                    (SELECT thesis_change FROM intraday_decision_events o WHERE {RECORD_FILTER} AND o.thesis_change IS NOT NULL ORDER BY trade_date DESC, created_at DESC LIMIT 1) latest_thesis_change,
                    (SELECT COUNT(*) FROM intraday_decision_events o WHERE {RECORD_FILTER}) observation_count,
                    (SELECT COUNT(*) FROM stock_tracking_cycles c WHERE c.ticker=d.ticker) cycle_count
                    FROM stock_dossiers d {clause}
                    ORDER BY d.sort_order ASC NULLS LAST, d.updated_at DESC""",
                params,
            )
            names = [item[0] for item in cursor.description]
            rows = [dict(zip(names, row)) for row in cursor.fetchall()]
        for row in rows:
            row["status_label"] = TRACKING_STATUS_LABELS.get(row["tracking_status"], row["tracking_status"])
            row["thesis_change_label"] = THESIS_CHANGE_LABELS.get(row.get("latest_thesis_change"), "尚无判断")
        return rows

    def reorder_pool(self, tickers: list[str]) -> None:
        """Persist a drag-and-dropped order for 个股跟踪 — tickers listed top
        to bottom get consecutive sort_order values. Anything not present
        (shouldn't happen from the UI, which always submits its own full
        list) just keeps whatever order it already had."""
        clean = [self.normalize_ticker(item) for item in tickers]
        with self._lock, self._connect() as connection:
            for index, ticker in enumerate(clean):
                connection.execute("UPDATE stock_dossiers SET sort_order = ? WHERE ticker = ?", [index, ticker])

    def get_dossier(self, ticker: str) -> dict | None:
        ticker = self.normalize_ticker(ticker)
        with self._lock, self._connect() as connection:
            cursor = connection.execute("SELECT * FROM stock_dossiers WHERE ticker=?", [ticker])
            row = cursor.fetchone()
            if not row:
                return None
            dossier = dict(zip([item[0] for item in cursor.description], row))
            obs_cursor = connection.execute(
                f"""SELECT event_id, CAST(trade_date AS VARCHAR) trade_date, thesis_change,
                   content observation_text, next_signal, risk_note, tags, created_at, updated_at
                   FROM intraday_decision_events o WHERE {RECORD_FILTER.replace("d.ticker", "?")}
                   ORDER BY trade_date DESC, created_at DESC""", [ticker]
            )
            obs_names = [item[0] for item in obs_cursor.description]
            observations = [dict(zip(obs_names, row)) for row in obs_cursor.fetchall()]
            cycle_cursor = connection.execute(
                """SELECT cycle_id, CAST(started_date AS VARCHAR) started_date,
                   CAST(ended_date AS VARCHAR) ended_date, start_reason, end_reason, status
                   FROM stock_tracking_cycles WHERE ticker=? ORDER BY started_date DESC, created_at DESC""", [ticker]
            )
            cycle_names = [item[0] for item in cycle_cursor.description]
            cycles = [dict(zip(cycle_names, row)) for row in cycle_cursor.fetchall()]
        dossier["status_label"] = TRACKING_STATUS_LABELS.get(dossier["tracking_status"], dossier["tracking_status"])
        dossier["first_followed_date"] = str(dossier["first_followed_date"])
        dossier["observations"] = observations
        dossier["cycles"] = cycles
        dossier["observation_count"] = len(observations)
        dossier["cycle_count"] = len(cycles)
        dossier["latest_observation"] = observations[0] if observations else None
        return dossier

    @staticmethod
    def _local_datetime(value) -> str:
        if not value:
            return ""
        if isinstance(value, str):
            return value
        local = value.astimezone(SHANGHAI) if value.tzinfo else value.replace(tzinfo=SHANGHAI)
        return local.strftime("%Y-%m-%d %H:%M")

    def get_timeline(self, ticker: str) -> list[dict]:
        ticker = self.normalize_ticker(ticker)
        timeline = []
        with self._lock, self._connect() as connection:
            for row in connection.execute(
                """SELECT CAST(started_date AS VARCHAR), CAST(ended_date AS VARCHAR), start_reason,
                          end_reason, status, created_at, updated_at FROM stock_tracking_cycles WHERE ticker=?""", [ticker]
            ).fetchall():
                timeline.append({"date": row[0], "sort_at": row[5], "kind": "cycle", "kind_label": "跟踪周期",
                                 "title": "开始跟踪", "content": row[2], "detail": "", "risk": "", "tags": ""})
                if row[1]:
                    timeline.append({"date": row[1], "sort_at": row[6], "kind": "archive", "kind_label": "跟踪周期",
                                     "title": "结束跟踪", "content": row[3], "detail": "", "risk": "", "tags": ""})
            for row in connection.execute(
                """SELECT CAST(trade_date AS VARCHAR), name, rationale, trigger_condition,
                          invalidation_condition, planned_action, status, updated_at
                   FROM daily_watchlist_items WHERE ticker=?""", [ticker]
            ).fetchall():
                timeline.append({"date": row[0], "sort_at": row[7], "kind": "plan", "kind_label": "交易计划",
                                 "title": f"计划{row[5]} · {STATUS_LABELS.get(row[6], row[6])}", "content": row[2], "detail": row[3],
                                 "risk": row[4], "tags": ""})
            for row in connection.execute(
                """SELECT event_id, CAST(trade_date AS VARCHAR), created_at, event_type, action, content,
                          system_note, plan_scope, price, position_pct, source_type, thesis_change,
                          next_signal, risk_note, tags
                   FROM intraday_decision_events WHERE upper(ticker)=?""", [ticker]
            ).fetchall():
                # sort_at/time_label deliberately come from created_at, not
                # occurred_at -- occurred_at is trade_date + occurred_time
                # glued back together (see add_intraday_event), so its date
                # part is BY CONSTRUCTION always trade_date and could never
                # actually reveal a backdated entry (a weekend/pre-open note
                # attributed to the last real trading day) or sort it to the
                # top where "I just wrote this" activity belongs.
                # "未标记" is a genuine action value (see INTRADAY_ACTIONS) for
                # the 盘中记录 quick-record form, where the user COULD have
                # picked 买入/卖出/观察/... and just left it at the default --
                # but 临时记录 (event_type=stock_observation, added from the
                # quote page) never exposes an action picker at all, so
                # showing "未标记" there reads as "you forgot to tag this"
                # when there was never anything to tag. Falling back to the
                # event type's own label (same one plan_store's own "label"
                # field already uses for these rows) instead of the literal
                # placeholder is what actually describes what this is.
                # A record's own 逻辑变化 (filled in its "补充判断" section,
                # or carried over from an old 每日观察) is the most specific
                # title it has; next_signal/risk_note show as its 后续/风险
                # lines, same slots the old 每日观察 entries used.
                action = row[4]
                title = action if action and action != "未标记" else INTRADAY_EVENT_TYPES.get(row[3], row[3])
                if row[11] and (not action or action == "未标记"):
                    title = THESIS_CHANGE_LABELS.get(row[11], title)
                timeline.append({"date": row[1], "sort_at": row[2], "kind": "intraday", "kind_label": "记录",
                                 "title": title, "content": row[5] or row[6], "detail": row[12] or "",
                                 "risk": row[13] or "", "tags": row[14] or "", "price": row[8],
                                 "position_pct": row[9], "event_id": row[0], "source_type": row[10],
                                 "has_own_content": bool(row[5])})
            for row in connection.execute(
                """SELECT CAST(trade_date AS VARCHAR), created_at, side, quantity, price, total_fee,
                          NULL AS realized_pnl, rationale, source_type FROM trade_executions
                   WHERE ticker=? AND status='active'""", [ticker]
            ).fetchall():
                # Same reasoning as intraday above -- a trade registered well
                # after it actually happened should still surface (and sort)
                # by when it was really logged, not by trade_date/occurred_at.
                timeline.append({"date": row[0], "sort_at": row[1], "kind": "trade", "kind_label": "成交账本",
                                 "title": "买入成交" if row[2] == "buy" else "卖出成交", "content": row[7],
                                 # (source_type, row[8], is bookkeeping, not a 后续/依据 line)
                                 "detail": "", "risk": "", "tags": "", "side": row[2], "quantity": row[3],
                                 "price": row[4], "fee": row[5], "realized_pnl": row[6]})
            for row in connection.execute(
                """SELECT CAST(trade_date AS VARCHAR), status, process_grade, plan_adherence, lesson,
                          did_well, needs_improvement, updated_at, entry_assessment, exit_assessment,
                          risk_assessment
                   FROM daily_stock_reviews WHERE ticker=?""", [ticker]
            ).fetchall():
                # entry_assessment/exit_assessment/risk_assessment (买点/卖点/
                # 仓位与风险评价) are their own named fields, not folded into
                # the generic detail/risk this timeline reuses across kinds
                # (did_well/needs_improvement keep those, for
                # stock_detail.html's existing generic "后续／依据"/"风险／
                # 改进" rendering) -- a review has its own distinct field
                # set worth its own labels wherever it's fully rendered (see
                # monthly_review.html's review_fields macro).
                # Same short labels the (now-removed) episode-table pill
                # used to show -- plan_adherence only ever has a real value
                # on a completed review (see add/update_stock_review's own
                # validation), so an incomplete draft's title naturally
                # skips this segment without needing its own check here.
                adherence_label = {"planned": "计划内", "valid_improvisation": "临场发挥", "unplanned": "计划外"}.get(row[3], "")
                title = f"{row[2] + '级 · ' if row[2] else ''}{'已完成' if row[1] == 'completed' else '草稿'}"
                if adherence_label:
                    title = f"{title} · {adherence_label}"
                timeline.append({"date": row[0], "sort_at": row[7], "kind": "review", "kind_label": "操作复盘",
                                 "title": title,
                                 # plan_adherence is already spelled out in the title
                                 # (计划内/临场发挥/计划外); not repeated as a raw tag.
                                 "content": row[4], "detail": row[5], "risk": row[6], "tags": "",
                                 "entry_assessment": row[8], "exit_assessment": row[9], "risk_assessment": row[10]})
        timeline.sort(key=lambda item: self._local_datetime(item.get("sort_at")) or item["date"], reverse=True)
        for item in timeline:
            item["time_label"] = self._local_datetime(item.get("sort_at"))
        return timeline

    @property
    def status_options(self):
        return [(key, TRACKING_STATUS_LABELS[key]) for key in TRACKING_STATUSES]

    @property
    def thesis_change_options(self):
        return [(key, THESIS_CHANGE_LABELS[key]) for key in THESIS_CHANGES]
