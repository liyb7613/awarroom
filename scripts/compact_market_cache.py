#!/usr/bin/env python3
"""Physically re-sort daily_bars by (thscode, trade_date) inside market-cache.duckdb.

Every day's sync appends that day's rows for the whole market in one batch,
so a ticker's own history ends up scattered across many unrelated row groups
instead of sitting together. That defeats DuckDB's row-group pruning: a query
filtered to a handful of tickers still has to sequentially scan the entire
table, since none of it can be skipped. Rewriting the table sorted by
(thscode, trade_date) lets DuckDB skip straight to the row groups that
actually contain the tickers being asked for.

This needs re-running periodically (monthly/quarterly is plenty — NOT daily,
a full rewrite of a multi-million-row table takes minutes) since each day's
new append is unsorted again, even though the bulk of history stays sorted.
The performance cost of that drift is small and gradual, unlike the original
problem across the *entire* table, so there's no urgency to automate this
into the daily pipeline itself.

Requires exclusive write access — refuses to run (with retries) while
another process (e.g. the running dev/prod server, or a sync job) holds the
file open for writing.

Usage:
    .venv/bin/python3 scripts/compact_market_cache.py
    .venv/bin/python3 scripts/compact_market_cache.py --path /opt/market-emotion-dashboard/data/market-cache.duckdb
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

import duckdb

REPO_ROOT = Path(__file__).resolve().parent.parent

_LOCK_RETRY_ATTEMPTS = 15
_LOCK_RETRY_DELAY_SECONDS = 8


def _default_path() -> Path:
    data_dir = Path(os.environ.get("WARROOM_DATA_DIR", "") or (REPO_ROOT / "data"))
    market_cache_path = os.environ.get("MARKET_CACHE_PATH", "").strip()
    return Path(market_cache_path) if market_cache_path else data_dir / "market-cache.duckdb"


def _connect_with_retry(path: Path) -> duckdb.DuckDBPyConnection:
    for attempt in range(1, _LOCK_RETRY_ATTEMPTS + 1):
        try:
            return duckdb.connect(str(path), read_only=False)
        except duckdb.IOException:
            if attempt == _LOCK_RETRY_ATTEMPTS:
                raise
            print(f"  file is locked (another process has it open) — retry {attempt}/{_LOCK_RETRY_ATTEMPTS} "
                  f"in {_LOCK_RETRY_DELAY_SECONDS}s (stop the running server first if this keeps happening)")
            time.sleep(_LOCK_RETRY_DELAY_SECONDS)
    raise RuntimeError("unreachable")


def compact_daily_bars(con: duckdb.DuckDBPyConnection) -> None:
    before = con.execute("SELECT COUNT(*) FROM daily_bars").fetchone()[0]
    print(f"daily_bars: {before:,} rows before")
    if before == 0:
        print("  empty table, nothing to do")
        return

    t0 = time.time()
    con.execute("""
        CREATE TABLE daily_bars_sorted (
            thscode VARCHAR NOT NULL,
            trade_date DATE NOT NULL,
            open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE,
            volume DOUBLE, amount DOUBLE,
            source VARCHAR NOT NULL,
            synced_at TIMESTAMPTZ NOT NULL,
            PRIMARY KEY (thscode, trade_date)
        )
    """)
    con.execute("INSERT INTO daily_bars_sorted SELECT * FROM daily_bars ORDER BY thscode, trade_date")
    print(f"  rewrite took {time.time() - t0:.1f}s")

    after = con.execute("SELECT COUNT(*) FROM daily_bars_sorted").fetchone()[0]
    if before != after:
        con.execute("DROP TABLE daily_bars_sorted")
        raise RuntimeError(f"row count mismatch ({before} -> {after}) — aborted, original table untouched")

    # Spot-check a handful of real tickers row-for-row, not just the count,
    # before trusting the rewrite enough to drop the original.
    sample = [row[0] for row in con.execute(
        "SELECT DISTINCT thscode FROM daily_bars ORDER BY random() LIMIT 20"
    ).fetchall()]
    for thscode in sample:
        old_rows = con.execute(
            "SELECT * FROM daily_bars WHERE thscode = ? ORDER BY trade_date", [thscode]
        ).fetchall()
        new_rows = con.execute(
            "SELECT * FROM daily_bars_sorted WHERE thscode = ? ORDER BY trade_date", [thscode]
        ).fetchall()
        if old_rows != new_rows:
            con.execute("DROP TABLE daily_bars_sorted")
            raise RuntimeError(f"data mismatch for {thscode} — aborted, original table untouched")
    print(f"  spot-checked {len(sample)} tickers row-for-row — identical")

    con.execute("DROP TABLE daily_bars")
    con.execute("ALTER TABLE daily_bars_sorted RENAME TO daily_bars")
    con.execute("CREATE INDEX IF NOT EXISTS idx_daily_bars_date ON daily_bars(trade_date)")
    print(f"daily_bars: {after:,} rows after — sorted by (thscode, trade_date)")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--path", type=Path, default=None, help="market-cache.duckdb path (defaults to the usual WARROOM_DATA_DIR/MARKET_CACHE_PATH resolution)")
    args = parser.parse_args()

    path = args.path or _default_path()
    if not path.exists():
        print(f"no such file: {path}", file=sys.stderr)
        return 1

    print(f"compacting {path} ...")
    con = _connect_with_retry(path)
    try:
        compact_daily_bars(con)
    finally:
        con.close()
    print("done")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
