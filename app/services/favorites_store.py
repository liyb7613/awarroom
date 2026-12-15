from __future__ import annotations

import re
import threading
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import duckdb

from .us_market_data import is_us_symbol


SHANGHAI = ZoneInfo("Asia/Shanghai")

# A fixed palette rather than free-form color picking -- deliberately none of
# these are red/green (already meaningfully used everywhere for 涨/跌), and a
# small fixed set stays easy to visually tell apart at a glance across a long
# sidebar list, which an open-ended rainbow of ad-hoc picks would not.
STOCK_COLOR_PALETTE = ["#4f8ff7", "#a855f7", "#ec4899", "#f97316", "#eab308", "#14b8a6", "#4338ca", "#a8785a"]


class FavoritesStore:
    """Zero-friction watchlist for the standalone quote page — just a ticker
    and a name, unlike the tracking pool which requires a reason to add."""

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
                CREATE TABLE IF NOT EXISTS stock_favorites (
                    ticker VARCHAR PRIMARY KEY,
                    stock_name VARCHAR NOT NULL,
                    thscode VARCHAR,
                    added_at TIMESTAMP NOT NULL
                )
                """
            )
            connection.execute("ALTER TABLE stock_favorites ADD COLUMN IF NOT EXISTS group_name VARCHAR DEFAULT ''")
            # 美股自选: its own table, not stock_favorites — that one's tickers
            # are 6-digit A股 codes everywhere downstream (live A股 quotes,
            # groups, batch removal).
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS us_favorites (
                    symbol VARCHAR PRIMARY KEY,
                    name VARCHAR NOT NULL,
                    added_at TIMESTAMP NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS stock_recent_views (
                    ticker VARCHAR PRIMARY KEY,
                    stock_name VARCHAR NOT NULL,
                    thscode VARCHAR,
                    viewed_at TIMESTAMP NOT NULL
                )
                """
            )
            # Independent of both favorites and the tracking pool on purpose
            # (same reasoning as 临时记录 staying independent of 个股跟踪) --
            # a purely visual personal tag keyed on the ticker alone, so any
            # stock showing up anywhere in the quote page's sidebar can carry
            # one, whether or not it's ever been favorited/tracked.
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS stock_colors (
                    ticker VARCHAR PRIMARY KEY,
                    color VARCHAR NOT NULL,
                    updated_at TIMESTAMP NOT NULL
                )
                """
            )

    @staticmethod
    def normalize_ticker(value: str) -> str:
        ticker = re.sub(r"\D", "", str(value or ""))
        if len(ticker) != 6:
            raise ValueError("股票代码必须是 6 位数字")
        return ticker

    @classmethod
    def _color_key(cls, value: str) -> str:
        """标色同时支持 A 股（6 位数字）和美股（字母代码，统一大写）——
        两种代码长得完全不同，存在同一张 stock_colors 表里不会冲突。"""
        if is_us_symbol(value):
            return str(value).strip().upper()
        return cls.normalize_ticker(value)

    def list(self) -> list[dict]:
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                "SELECT ticker, stock_name, thscode, group_name FROM stock_favorites ORDER BY added_at DESC"
            ).fetchall()
        return [
            {"ticker": row[0], "stock_name": row[1], "thscode": row[2], "group_name": row[3] or ""}
            for row in rows
        ]

    def list_group_names(self) -> list[str]:
        """Distinct group names already in use, for populating the group picker."""
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                "SELECT DISTINCT group_name FROM stock_favorites WHERE group_name <> '' ORDER BY group_name"
            ).fetchall()
        return [row[0] for row in rows]

    def set_group(self, ticker: str, group_name: str) -> None:
        ticker = self.normalize_ticker(ticker)
        group_name = re.sub(r"\s+", " ", str(group_name or "")).strip()[:40]
        with self._lock, self._connect() as connection:
            connection.execute(
                "UPDATE stock_favorites SET group_name = ? WHERE ticker = ?", [group_name, ticker]
            )

    def is_favorite(self, ticker: str) -> bool:
        ticker = self.normalize_ticker(ticker)
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT 1 FROM stock_favorites WHERE ticker = ?", [ticker]
            ).fetchone()
        return row is not None

    def toggle(self, ticker: str, stock_name: str, thscode: str) -> bool:
        """Add if absent, remove if present. Returns the new favorite state."""
        ticker = self.normalize_ticker(ticker)
        with self._lock, self._connect() as connection:
            existing = connection.execute(
                "SELECT 1 FROM stock_favorites WHERE ticker = ?", [ticker]
            ).fetchone()
            if existing:
                connection.execute("DELETE FROM stock_favorites WHERE ticker = ?", [ticker])
                return False
            connection.execute(
                "INSERT INTO stock_favorites (ticker, stock_name, thscode, added_at) VALUES (?, ?, ?, ?)",
                [ticker, stock_name, thscode, datetime.now(SHANGHAI)],
            )
            return True

    def remove_many(self, tickers: list[str]) -> int:
        """Batch un-favorite — used by the sidebar's 批量管理 action. Silently
        skips anything not actually a favorite (nothing to undo), unlike
        toggle() which would re-add it."""
        clean = [self.normalize_ticker(item) for item in tickers]
        if not clean:
            return 0
        with self._lock, self._connect() as connection:
            placeholders = ",".join(["?"] * len(clean))
            removed = connection.execute(
                f"SELECT COUNT(*) FROM stock_favorites WHERE ticker IN ({placeholders})", clean
            ).fetchone()[0]
            connection.execute(f"DELETE FROM stock_favorites WHERE ticker IN ({placeholders})", clean)
        return removed

    def record_view(self, ticker: str, stock_name: str, thscode: str) -> None:
        """Passively logged every time a chart is actually opened — distinct
        from favorites, which require the user to explicitly star something."""
        ticker = self.normalize_ticker(ticker)
        with self._lock, self._connect() as connection:
            connection.execute(
                """INSERT INTO stock_recent_views (ticker, stock_name, thscode, viewed_at) VALUES (?, ?, ?, ?)
                   ON CONFLICT (ticker) DO UPDATE SET
                       stock_name = excluded.stock_name, thscode = excluded.thscode, viewed_at = excluded.viewed_at""",
                [ticker, stock_name, thscode, datetime.now(SHANGHAI)],
            )
            connection.execute(
                """DELETE FROM stock_recent_views WHERE ticker NOT IN (
                       SELECT ticker FROM stock_recent_views ORDER BY viewed_at DESC LIMIT 100
                   )"""
            )

    def list_recent(self, *, limit: int = 100) -> list[dict]:
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                "SELECT ticker, stock_name, thscode FROM stock_recent_views ORDER BY viewed_at DESC LIMIT ?",
                [limit],
            ).fetchall()
        return [{"ticker": row[0], "stock_name": row[1], "thscode": row[2]} for row in rows]

    def set_color(self, ticker: str, color: str) -> None:
        ticker = self._color_key(ticker)
        if color not in STOCK_COLOR_PALETTE:
            raise ValueError("颜色不在允许范围内")
        with self._lock, self._connect() as connection:
            connection.execute(
                """INSERT INTO stock_colors (ticker, color, updated_at) VALUES (?, ?, ?)
                   ON CONFLICT (ticker) DO UPDATE SET color = excluded.color, updated_at = excluded.updated_at""",
                [ticker, color, datetime.now(SHANGHAI)],
            )

    def clear_color(self, ticker: str) -> None:
        ticker = self._color_key(ticker)
        with self._lock, self._connect() as connection:
            connection.execute("DELETE FROM stock_colors WHERE ticker = ?", [ticker])

    def get_colors(self) -> dict[str, str]:
        """{ticker: color} for every stock that has one -- merged into each
        sidebar row (see _quote_watchlist_context's with_quote/with_pnl) so
        the same personal tag shows up consistently everywhere that ticker
        appears, not just in whichever single list it was set from."""
        with self._lock, self._connect() as connection:
            rows = connection.execute("SELECT ticker, color FROM stock_colors").fetchall()
        return {row[0]: row[1] for row in rows}

    # ---- 美股自选 ----

    def list_us(self) -> list[dict]:
        with self._lock, self._connect() as connection:
            rows = connection.execute("SELECT symbol, name FROM us_favorites ORDER BY added_at DESC").fetchall()
        return [{"ticker": row[0], "stock_name": row[1]} for row in rows]

    def is_us_favorite(self, symbol: str) -> bool:
        with self._lock, self._connect() as connection:
            return connection.execute("SELECT 1 FROM us_favorites WHERE symbol = ?", [symbol.upper()]).fetchone() is not None

    def toggle_us(self, symbol: str, name: str) -> bool:
        symbol = symbol.upper()
        with self._lock, self._connect() as connection:
            if connection.execute("SELECT 1 FROM us_favorites WHERE symbol = ?", [symbol]).fetchone():
                connection.execute("DELETE FROM us_favorites WHERE symbol = ?", [symbol])
                return False
            connection.execute("INSERT INTO us_favorites VALUES (?, ?, ?)", [symbol, name, datetime.now(SHANGHAI)])
            return True
