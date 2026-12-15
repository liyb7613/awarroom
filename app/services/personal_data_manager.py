from __future__ import annotations

import shutil
import threading
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import duckdb


SHANGHAI = ZoneInfo("Asia/Shanghai")

# Explicit allowlist: never infer reset targets from table names or prefixes.
PERSONAL_DATA_GROUPS = (
    ("plans", "计划与候选", ("daily_operation_plans", "daily_watchlist_items", "daily_strategy_candidates")),
    ("journals", "记录与复盘", ("intraday_decision_events", "daily_session_reviews", "daily_stock_reviews")),
    ("portfolio", "持仓与成交", ("opening_positions", "trade_executions")),
    ("research", "个股跟踪", ("stock_dossiers", "stock_tracking_cycles", "stock_daily_observations")),
    ("watchlist", "自选与浏览记录", ("stock_favorites", "stock_recent_views")),
    ("annotations", "图表标注", ("chart_trendlines",)),
)
PERSONAL_RECORD_TABLES = tuple(
    table for _, _, tables in PERSONAL_DATA_GROUPS for table in tables
)
PERSONAL_SETTINGS_TABLES = (
    "system_feature_settings", "trading_fee_profiles", "trading_accounts", "discipline_reminders",
    "dismissed_work_items",
)
# Added after some recovery points were already taken: a backup without
# these still restores (the table just comes back empty).
OPTIONAL_BACKUP_TABLES = {"dismissed_work_items"}
PERSONAL_TABLES = PERSONAL_RECORD_TABLES + PERSONAL_SETTINGS_TABLES
RESET_MODES = {"restart", "transfer"}

# Same text plan_store.py seeds a brand-new discipline_reminders row with —
# kept in sync by hand since a reset should land on the same defaults a
# fresh install would, not on whatever the departing user last edited them to.
_DEFAULT_DISCIPLINE_HEADLINE = "没有机会，空仓就是最好的交易"
_DEFAULT_DISCIPLINE_SUBTEXT = "先确认计划，再登记真实成交"
_DEFAULT_DISCIPLINE_RULES = "计划外的股票不操作\n不因上涨追、不因下跌补\n跌破既定止损条件，按计划处理"


class PersonalDataManager:
    """Reset only user-owned records while preserving all market-derived tables."""

    def __init__(self, database_path: Path, backup_dir: Path):
        self.database_path = database_path
        self.backup_dir = backup_dir
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()

    def _connect(self, *, read_only: bool = False):
        return duckdb.connect(str(self.database_path), read_only=read_only)

    @staticmethod
    def _quote_identifier(value: str) -> str:
        return '"' + value.replace('"', '""') + '"'

    @staticmethod
    def _sql_path(path: Path) -> str:
        return str(path.resolve()).replace("'", "''")

    def _existing_tables(self, connection) -> set[str]:
        return {str(row[0]) for row in connection.execute("SHOW TABLES").fetchall()}

    def _validate_schema(self, connection, *, backup: bool = False) -> None:
        required = set(PERSONAL_TABLES) - (OPTIONAL_BACKUP_TABLES if backup else set())
        missing = sorted(required - self._existing_tables(connection))
        if missing:
            raise ValueError(f"个人数据结构不完整，已停止初始化：{', '.join(missing)}")

    def _latest_recovery_path(self) -> Path | None:
        paths = sorted(self.backup_dir.glob("personal-reset-*.duckdb"), key=lambda item: item.stat().st_mtime)
        return paths[-1] if paths else None

    def _recovery_view(self) -> dict:
        path = self._latest_recovery_path()
        if not path:
            return {"available": False, "filename": None, "saved_at": None, "size_mb": 0.0}
        modified = datetime.fromtimestamp(path.stat().st_mtime, tz=SHANGHAI)
        return {
            "available": True,
            "filename": path.name,
            "saved_at": modified.strftime("%Y-%m-%d %H:%M:%S"),
            "size_mb": round(path.stat().st_size / 1024 / 1024, 2),
        }

    def status(self) -> dict:
        with self._lock, self._connect(read_only=True) as connection:
            self._validate_schema(connection)
            groups = []
            for key, label, tables in PERSONAL_DATA_GROUPS:
                counts = {
                    table: int(connection.execute(
                        f"SELECT COUNT(*) FROM {self._quote_identifier(table)}"
                    ).fetchone()[0])
                    for table in tables
                }
                groups.append({"key": key, "label": label, "count": sum(counts.values()), "tables": counts})
            account = connection.execute(
                "SELECT account_name, broker_name FROM trading_accounts WHERE account_id='main'"
            ).fetchone()
        backup_files = list(self.backup_dir.glob("*.duckdb"))
        return {
            "groups": groups,
            "record_count": sum(group["count"] for group in groups),
            "backup_count": len(backup_files),
            "recovery": self._recovery_view(),
            "needs_account_setup": not account or str(account[1]) == "待配置",
        }

    def _checkpoint_and_copy(self) -> Path:
        with self._connect() as connection:
            self._validate_schema(connection)
            connection.execute("CHECKPOINT")
        timestamp = datetime.now(SHANGHAI).strftime("%Y%m%d-%H%M%S-%f")
        destination = self.backup_dir / f"personal-reset-{timestamp}.duckdb"
        temporary = self.backup_dir / f".{destination.name}.tmp"
        shutil.copy2(self.database_path, temporary)
        with duckdb.connect(str(temporary), read_only=True) as connection:
            self._validate_schema(connection)
        temporary.replace(destination)
        return destination

    @staticmethod
    def _insert_clean_defaults(connection) -> None:
        now = datetime.now(SHANGHAI)
        connection.execute(
            "INSERT INTO trading_accounts VALUES ('main', '主账户', '待配置', true, true, ?, ?)",
            [now, now],
        )
        connection.execute(
            "INSERT INTO trading_fee_profiles VALUES ('main', 0, 0, 5, 0.1, 0, ?, ?)",
            [now, now],
        )
        connection.execute(
            "INSERT INTO system_feature_settings VALUES ('two_to_three_strategy', false, ?)",
            [now],
        )
        connection.execute(
            "INSERT INTO system_feature_settings VALUES ('vcp_strategy', false, ?)",
            [now],
        )
        connection.execute(
            "INSERT INTO system_feature_settings VALUES ('new_high_low_strategy', false, ?)",
            [now],
        )
        connection.execute(
            "INSERT INTO system_feature_settings VALUES ('volume_surge_strategy', false, ?)",
            [now],
        )
        connection.execute(
            "INSERT INTO system_feature_settings VALUES ('ma_bullish_turn_strategy', false, ?)",
            [now],
        )
        connection.execute(
            "INSERT INTO system_feature_settings VALUES ('macd_golden_cross_strategy', false, ?)",
            [now],
        )
        connection.execute(
            "INSERT INTO system_feature_settings VALUES ('relative_strength_strategy', false, ?)",
            [now],
        )
        connection.execute(
            "INSERT INTO system_feature_settings VALUES ('volume_shrink_pullback_strategy', false, ?)",
            [now],
        )
        connection.execute(
            "INSERT INTO system_feature_settings VALUES ('chip_breakout_strategy', false, ?)",
            [now],
        )
        connection.execute(
            "INSERT INTO system_feature_settings VALUES ('us_stock_strategy', false, ?)",
            [now],
        )
        connection.execute(
            "INSERT INTO discipline_reminders VALUES (1, ?, ?, ?, ?)",
            [_DEFAULT_DISCIPLINE_HEADLINE, _DEFAULT_DISCIPLINE_SUBTEXT, _DEFAULT_DISCIPLINE_RULES, now],
        )

    def reset(self, mode: str) -> dict:
        if mode not in RESET_MODES:
            raise ValueError("个人数据初始化模式无效")
        with self._lock:
            before = self.status()
            recovery_path = self._checkpoint_and_copy() if mode == "restart" else None
            with self._connect() as connection:
                self._validate_schema(connection)
                connection.execute("BEGIN TRANSACTION")
                try:
                    for table in PERSONAL_TABLES:
                        connection.execute(f"DELETE FROM {self._quote_identifier(table)}")
                    self._insert_clean_defaults(connection)
                    connection.execute("COMMIT")
                    connection.execute("CHECKPOINT")
                except Exception:
                    connection.execute("ROLLBACK")
                    if recovery_path and recovery_path.exists():
                        recovery_path.unlink()
                    raise
            removed_backups = 0
            if mode == "transfer":
                for path in list(self.backup_dir.glob("*.duckdb")):
                    path.unlink()
                    removed_backups += 1
            return {
                "mode": mode,
                "cleared_records": before["record_count"],
                "recovery_filename": recovery_path.name if recovery_path else None,
                "removed_backups": removed_backups,
            }

    def restore_latest(self) -> dict:
        with self._lock:
            recovery_path = self._latest_recovery_path()
            if not recovery_path:
                raise ValueError("没有可用的个人数据恢复点")
            with duckdb.connect(str(recovery_path), read_only=True) as backup:
                self._validate_schema(backup, backup=True)
                backup_tables = self._existing_tables(backup)
            with self._connect() as connection:
                self._validate_schema(connection)
                alias = "personal_recovery"
                connection.execute(
                    f"ATTACH '{self._sql_path(recovery_path)}' AS {alias} (READ_ONLY)"
                )
                connection.execute("BEGIN TRANSACTION")
                try:
                    for table in PERSONAL_TABLES:
                        quoted = self._quote_identifier(table)
                        connection.execute(f"DELETE FROM {quoted}")
                        if table not in backup_tables:
                            continue
                        connection.execute(
                            f"INSERT INTO {quoted} BY NAME SELECT * FROM {alias}.{quoted}"
                        )
                    connection.execute("COMMIT")
                    connection.execute("CHECKPOINT")
                except Exception:
                    connection.execute("ROLLBACK")
                    raise
                finally:
                    connection.execute(f"DETACH {alias}")
            return {"filename": recovery_path.name, "restored_records": self.status()["record_count"]}
