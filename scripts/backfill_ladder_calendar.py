#!/usr/bin/env python3
"""One-time backfill: import the old data/limit-up-ladder.json and
data/trading-calendar.json files into market-cache.duckdb's
daily_limit_up_ladder_members / trading_calendar tables.

These two datasets used to live as plain JSON files — that's the whole
reason they were vulnerable to being accidentally git-tracked and silently
reset by every deploy's `git checkout -f` (see the commit that added these
tables for the full incident writeup). Once the app code that reads/writes
them is migrated to the new tables, this script exists purely to carry
forward whatever the JSON files already had (30ish days of ladder history,
however many years of calendar history) instead of starting the new tables
empty and losing that continuity.

Writes go through MarketCacheStore.replace_ladder_for_date/
upsert_trading_calendar — the SAME methods the live app uses — not raw SQL,
so the backfilled rows are shaped identically to whatever a normal refresh
would have written.

This is a one-off maintenance script, not startup migration logic: run it
once, by hand, after deploying the code that adds the new tables. The app
itself works fine even before this runs (empty tables just mean "no cached
data yet, refresh to populate" — the same message a brand-new deploy would
show anyway).

Usage:
    .venv/bin/python3 scripts/backfill_ladder_calendar.py --dry-run
    .venv/bin/python3 scripts/backfill_ladder_calendar.py
    .venv/bin/python3 scripts/backfill_ladder_calendar.py \\
        --path /opt/market-emotion-dashboard/data/market-cache.duckdb \\
        --ladder-json /opt/market-emotion-dashboard/data/limit-up-ladder.json \\
        --calendar-json /opt/market-emotion-dashboard/data/trading-calendar.json
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from app.services.market_cache_store import MarketCacheStore  # noqa: E402


def _default_data_dir() -> Path:
    return Path(os.environ.get("WARROOM_DATA_DIR", "") or (REPO_ROOT / "data"))


def _default_cache_path(data_dir: Path) -> Path:
    market_cache_path = os.environ.get("MARKET_CACHE_PATH", "").strip()
    return Path(market_cache_path) if market_cache_path else data_dir / "market-cache.duckdb"


def backfill_ladder(store: MarketCacheStore, source: Path, *, dry_run: bool) -> None:
    if not source.exists():
        print(f"ladder: no source file at {source}, skipping")
        return
    envelope = json.loads(source.read_text(encoding="utf-8"))
    items = envelope.get("data", {}).get("item", []) or []
    timestamp = envelope.get("data", {}).get("timestamp")
    source_dates = sorted({item["date"] for item in items if item.get("date")})
    print(f"ladder source: {len(items)} dates, range {source_dates[0]}..{source_dates[-1]}" if source_dates else "ladder source: empty")
    if dry_run:
        return
    for item in items:
        date_text = item.get("date")
        if date_text:
            store.replace_ladder_for_date(date_text, item.get("boards", {}) or {}, source_timestamp=timestamp)
    db_dates = sorted(store.get_ladder_dates())
    if db_dates != source_dates:
        raise RuntimeError(
            f"ladder backfill verification failed: source had {source_dates}, DB now has {db_dates}"
        )
    print(f"ladder: wrote {len(db_dates)} dates, verified DB matches source exactly")


def backfill_calendar(store: MarketCacheStore, source: Path, *, dry_run: bool) -> None:
    if not source.exists():
        print(f"calendar: no source file at {source}, skipping")
        return
    envelope = json.loads(source.read_text(encoding="utf-8"))
    dates = envelope.get("data", {}).get("item", []) or []
    source_dates = sorted(set(dates))
    print(f"calendar source: {len(source_dates)} dates, range {source_dates[0]}..{source_dates[-1]}" if source_dates else "calendar source: empty")
    if dry_run:
        return
    store.upsert_trading_calendar(dates)
    db_dates = set(store.get_trading_calendar_dates())
    missing = set(source_dates) - db_dates
    if missing:
        raise RuntimeError(f"calendar backfill verification failed: {len(missing)} source dates missing from DB, e.g. {sorted(missing)[:5]}")
    print(f"calendar: DB now has {len(db_dates)} dates total, all {len(source_dates)} source dates confirmed present")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    data_dir = _default_data_dir()
    parser.add_argument("--path", type=Path, default=None, help="market-cache.duckdb path (defaults to WARROOM_DATA_DIR/MARKET_CACHE_PATH resolution)")
    parser.add_argument("--ladder-json", type=Path, default=data_dir / "limit-up-ladder.json")
    parser.add_argument("--calendar-json", type=Path, default=data_dir / "trading-calendar.json")
    parser.add_argument("--dry-run", action="store_true", help="parse and print counts only, write nothing")
    args = parser.parse_args()

    cache_path = args.path or _default_cache_path(data_dir)
    print(f"target: {cache_path}{' (dry run, no writes)' if args.dry_run else ''}")
    store = MarketCacheStore(cache_path, read_only=False)

    backfill_ladder(store, args.ladder_json, dry_run=args.dry_run)
    backfill_calendar(store, args.calendar_json, dry_run=args.dry_run)

    print("dry run complete, nothing written" if args.dry_run else "done")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
