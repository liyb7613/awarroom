from __future__ import annotations

import json
import threading
from datetime import datetime
from pathlib import Path

import duckdb


class EmotionStore:
    """Project-owned persistence for market breadth and full snapshots."""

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

                CREATE TABLE IF NOT EXISTS daily_close_jobs (
                    trade_date DATE PRIMARY KEY,
                    status VARCHAR NOT NULL,
                    stage VARCHAR NOT NULL,
                    started_at TIMESTAMPTZ NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL,
                    finished_at TIMESTAMPTZ,
                    attempt_count INTEGER NOT NULL,
                    sync_decision VARCHAR,
                    source_last_date DATE,
                    error VARCHAR,
                    details_json VARCHAR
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

                CREATE TABLE IF NOT EXISTS known_market_holidays (
                    holiday_date DATE PRIMARY KEY,
                    holiday_name VARCHAR NOT NULL,
                    synced_at TIMESTAMPTZ NOT NULL
                );
                """
            )

    def start_daily_close_job(self, trade_date: str, started_at: datetime) -> dict:
        with self._lock, self._connect() as connection:
            previous = connection.execute(
                "SELECT attempt_count FROM daily_close_jobs WHERE trade_date = ?",
                [trade_date],
            ).fetchone()
            attempt_count = int(previous[0]) + 1 if previous else 1
            connection.execute(
                """
                INSERT OR REPLACE INTO daily_close_jobs (
                    trade_date, status, stage, started_at, updated_at, finished_at,
                    attempt_count, sync_decision, source_last_date, error, details_json
                ) VALUES (?, 'running', 'prepare', ?, ?, NULL, ?, NULL, NULL, NULL, NULL)
                """,
                [trade_date, started_at, started_at, attempt_count],
            )
        return self.get_daily_close_job(trade_date) or {}

    def update_daily_close_job(
        self,
        trade_date: str,
        *,
        status: str,
        stage: str,
        updated_at: datetime,
        finished_at: datetime | None = None,
        sync_decision: str | None = None,
        source_last_date: str | None = None,
        error: str | None = None,
        details: dict | None = None,
    ) -> dict:
        details_json = json.dumps(details, ensure_ascii=False, sort_keys=True) if details else None
        with self._lock, self._connect() as connection:
            connection.execute(
                """
                UPDATE daily_close_jobs
                SET status = ?, stage = ?, updated_at = ?, finished_at = ?,
                    sync_decision = COALESCE(?, sync_decision),
                    source_last_date = COALESCE(?, source_last_date),
                    error = ?, details_json = COALESCE(?, details_json)
                WHERE trade_date = ?
                """,
                [
                    status,
                    stage,
                    updated_at,
                    finished_at,
                    sync_decision,
                    source_last_date,
                    error,
                    details_json,
                    trade_date,
                ],
            )
        return self.get_daily_close_job(trade_date) or {}

    def get_daily_close_job(self, trade_date: str | None = None) -> dict | None:
        with self._lock, self._connect() as connection:
            if trade_date:
                cursor = connection.execute(
                    "SELECT * FROM daily_close_jobs WHERE trade_date = ?",
                    [trade_date],
                )
            else:
                cursor = connection.execute(
                    "SELECT * FROM daily_close_jobs ORDER BY trade_date DESC LIMIT 1"
                )
            row = cursor.fetchone()
            if not row:
                return None
            names = [item[0] for item in cursor.description]
            result = dict(zip(names, row))
            for key in ("trade_date", "started_at", "updated_at", "finished_at", "source_last_date"):
                if result.get(key) is not None:
                    result[key] = str(result[key])
            raw_details = result.pop("details_json", None)
            result["details"] = json.loads(raw_details) if raw_details else {}
            return result

    def sync_known_holidays(self, entries: list[dict], *, synced_at: datetime) -> int:
        """Replace the known-holiday reference table wholesale with a freshly
        bundled schedule — not fetched live, since no upstream endpoint offers
        a forward-looking trading calendar. This applies whatever official
        schedule is currently baked into the app's own code."""
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN TRANSACTION")
            try:
                connection.execute("DELETE FROM known_market_holidays")
                if entries:
                    connection.executemany(
                        "INSERT INTO known_market_holidays VALUES (?, ?, ?)",
                        [[entry["date"], entry["name"], synced_at] for entry in entries],
                    )
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise
        return len(entries)

    def get_known_holidays(self) -> dict:
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                "SELECT CAST(holiday_date AS VARCHAR) AS holiday_date, holiday_name, synced_at "
                "FROM known_market_holidays ORDER BY holiday_date"
            ).fetchall()
        dates = {row[0] for row in rows}
        return {
            "dates": dates,
            "names": {row[0]: row[1] for row in rows},
            "max_known_date": max(dates) if dates else None,
            "synced_at": str(rows[0][2]) if rows else None,
            "count": len(dates),
        }

