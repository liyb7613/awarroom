from __future__ import annotations

import json
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import duckdb

SHANGHAI = ZoneInfo("Asia/Shanghai")
# created_at is a naive TIMESTAMP. New rows store UTC explicitly (_now_utc).
# Older rows were written as an aware Shanghai datetime, which DuckDB turns
# into the *machine's* local wall time: UTC on the VPS (live since
# 2026-08-24 05:49 UTC), but America/Vancouver on the Mac the very first
# drawings were made on before that. Read-time conversion follows the same
# split, so every row shows its true 北京时间 without rewriting stored data.
_VPS_LIVE_SINCE_UTC = datetime(2026, 8, 24, 5, 49)
_PRE_VPS_ZONE = ZoneInfo("America/Vancouver")


def _now_utc() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _created_at_iso(value) -> str | None:
    """Naive stored created_at → ISO string in 北京时间 (e.g. 2026-11-21T01:52:56+08:00)."""
    if value is None:
        return None
    if value.tzinfo is not None:
        aware = value
    elif value < _VPS_LIVE_SINCE_UTC:
        aware = value.replace(tzinfo=_PRE_VPS_ZONE)
    else:
        aware = value.replace(tzinfo=timezone.utc)
    return aware.astimezone(SHANGHAI).isoformat(timespec="seconds")
DEFAULT_COLOR = "#f8b84e"
DEFAULT_WIDTH = 2
DEFAULT_KIND = "trend"
LINE_KINDS = {"trend", "horizontal", "note", "text", "channel", "price-range", "date-range", "date-price-range", "brush"}

UPDATABLE_FIELDS = {
    "point1_date", "point1_price", "point2_date", "point2_price",
    "point3_date", "point3_price", "point4_date", "point4_price", "color", "width", "locked", "text", "font_size",
    "path",
}


class ChartAnnotationStore:
    """User-drawn trendlines on the quote page's K-line chart — personal
    annotations, not market data, so they live in market-emotion.duckdb
    alongside the other per-user stores rather than the shared market cache."""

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
                CREATE TABLE IF NOT EXISTS chart_trendlines (
                    id VARCHAR PRIMARY KEY,
                    ticker VARCHAR NOT NULL,
                    point1_date VARCHAR NOT NULL,
                    point1_price DOUBLE NOT NULL,
                    point2_date VARCHAR NOT NULL,
                    point2_price DOUBLE NOT NULL,
                    created_at TIMESTAMP NOT NULL
                )
                """
            )
            connection.execute(f"ALTER TABLE chart_trendlines ADD COLUMN IF NOT EXISTS color VARCHAR DEFAULT '{DEFAULT_COLOR}'")
            connection.execute(f"ALTER TABLE chart_trendlines ADD COLUMN IF NOT EXISTS width INTEGER DEFAULT {DEFAULT_WIDTH}")
            connection.execute("ALTER TABLE chart_trendlines ADD COLUMN IF NOT EXISTS locked BOOLEAN DEFAULT false")
            connection.execute(f"ALTER TABLE chart_trendlines ADD COLUMN IF NOT EXISTS kind VARCHAR DEFAULT '{DEFAULT_KIND}'")
            connection.execute("ALTER TABLE chart_trendlines ADD COLUMN IF NOT EXISTS text VARCHAR DEFAULT ''")
            connection.execute("ALTER TABLE chart_trendlines ADD COLUMN IF NOT EXISTS point3_date VARCHAR")
            connection.execute("ALTER TABLE chart_trendlines ADD COLUMN IF NOT EXISTS point3_price DOUBLE")
            connection.execute("ALTER TABLE chart_trendlines ADD COLUMN IF NOT EXISTS point4_date VARCHAR")
            connection.execute("ALTER TABLE chart_trendlines ADD COLUMN IF NOT EXISTS point4_price DOUBLE")
            # A note's font size -- nullable, since null means "the implicit
            # size every note had before this field existed" (11px, matched
            # by the frontend's TRENDLINE_DEFAULT_FONT_SIZE), not an actual
            # unset-vs-default distinction worth its own DEFAULT clause.
            connection.execute("ALTER TABLE chart_trendlines ADD COLUMN IF NOT EXISTS font_size INTEGER")
            # A brush stroke's freehand path -- a JSON-encoded array of
            # [date, price] sample points. Nullable: every non-brush kind
            # (and every row created before this existed) simply has none.
            connection.execute("ALTER TABLE chart_trendlines ADD COLUMN IF NOT EXISTS path VARCHAR")

    @staticmethod
    def _row_to_dict(row: tuple) -> dict:
        return {
            "id": row[0],
            "point1_date": row[1], "point1_price": row[2],
            "point2_date": row[3], "point2_price": row[4],
            "color": row[5] or DEFAULT_COLOR, "width": row[6] or DEFAULT_WIDTH, "locked": bool(row[7]),
            "kind": row[8] or DEFAULT_KIND, "text": row[9] or "",
            "point3_date": row[10], "point3_price": row[11],
            "point4_date": row[12], "point4_price": row[13],
            "font_size": row[14],
            "path": json.loads(row[15]) if row[15] else None,
            "created_at": _created_at_iso(row[16]) if len(row) > 16 else None,
        }

    def list_for_ticker(self, ticker: str) -> list[dict]:
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                """
                SELECT id, point1_date, point1_price, point2_date, point2_price, color, width, locked, kind, text,
                       point3_date, point3_price, point4_date, point4_price, font_size, path, created_at
                FROM chart_trendlines WHERE ticker = ? ORDER BY created_at
                """,
                [ticker],
            ).fetchall()
        return [self._row_to_dict(row) for row in rows]

    def add(
        self, ticker: str, point1_date: str, point1_price: float, point2_date: str, point2_price: float,
        *, color: str = DEFAULT_COLOR, width: int = DEFAULT_WIDTH, kind: str = DEFAULT_KIND, text: str = "",
        point3_date: str | None = None, point3_price: float | None = None,
        point4_date: str | None = None, point4_price: float | None = None,
        font_size: int | None = None, path: list | None = None,
    ) -> dict:
        if kind not in LINE_KINDS:
            raise ValueError(f"不支持的画线类型：{kind}")
        line_id = uuid.uuid4().hex[:12]
        path_json = json.dumps(path) if path is not None else None
        created_at = _now_utc()
        with self._lock, self._connect() as connection:
            connection.execute(
                """
                INSERT INTO chart_trendlines
                    (id, ticker, point1_date, point1_price, point2_date, point2_price, color, width, locked, kind,
                     text, point3_date, point3_price, point4_date, point4_price, font_size, path, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, false, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [line_id, ticker, point1_date, point1_price, point2_date, point2_price, color, width, kind, text,
                 point3_date, point3_price, point4_date, point4_price, font_size, path_json, created_at],
            )
        return {
            "id": line_id,
            "point1_date": point1_date, "point1_price": point1_price,
            "point2_date": point2_date, "point2_price": point2_price,
            "color": color, "width": width, "locked": False, "kind": kind, "text": text,
            "point3_date": point3_date, "point3_price": point3_price,
            "point4_date": point4_date, "point4_price": point4_price,
            "font_size": font_size, "path": path,
            "created_at": _created_at_iso(created_at),
        }

    def update(self, ticker: str, line_id: str, **fields) -> dict | None:
        """Partial update — pass only the fields that changed (a dragged
        endpoint, a new color/width, or a lock toggle)."""
        unknown = set(fields) - UPDATABLE_FIELDS
        if unknown:
            raise ValueError(f"不支持更新这些字段：{sorted(unknown)}")
        if not fields:
            return self.get(ticker, line_id)
        # "path" is the only field that isn't already wire-ready for SQL —
        # every other field is a plain string/number/bool the caller already
        # parsed, but path arrives as a Python list (main.py's
        # _validate_trendline_path already parsed the JSON string for
        # validation) and this column stores it as JSON text, same as add().
        if "path" in fields and fields["path"] is not None:
            fields = {**fields, "path": json.dumps(fields["path"])}
        assignments = ", ".join(f"{name} = ?" for name in fields)
        with self._lock, self._connect() as connection:
            connection.execute(
                f"UPDATE chart_trendlines SET {assignments} WHERE ticker = ? AND id = ?",
                [*fields.values(), ticker, line_id],
            )
        return self.get(ticker, line_id)

    def get(self, ticker: str, line_id: str) -> dict | None:
        with self._lock, self._connect() as connection:
            row = connection.execute(
                """
                SELECT id, point1_date, point1_price, point2_date, point2_price, color, width, locked, kind, text,
                       point3_date, point3_price, point4_date, point4_price, font_size, path, created_at
                FROM chart_trendlines WHERE ticker = ? AND id = ?
                """,
                [ticker, line_id],
            ).fetchone()
        return self._row_to_dict(row) if row else None

    def delete(self, ticker: str, line_id: str) -> None:
        with self._lock, self._connect() as connection:
            connection.execute(
                "DELETE FROM chart_trendlines WHERE ticker = ? AND id = ?", [ticker, line_id]
            )
