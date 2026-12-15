#!/usr/bin/env python3
"""Backfill 同花顺's official 涨停统计 (daily_limit_up_statistics) for every
trading day the vendor still serves, roughly the last year.

Daily-close keeps the table current from the day this ships; this script
fills in the history once. It only fetches days that are missing, so it is
safe to re-run (for example after an interrupted run). Writes go through
MarketDataService.compute_limit_up_statistics, the same path daily-close
uses, so a backfilled row is identical to a live one.

Run it on the writer instance only (the one whose MARKET_CACHE_WRITABLE is
not false). About one request per trading day, paced to stay clear of the
vendor's rate limit: around 2 minutes for a full year.

Usage:
    .venv/bin/python3 scripts/backfill_limit_up_statistics.py --dry-run
    .venv/bin/python3 scripts/backfill_limit_up_statistics.py
    .venv/bin/python3 scripts/backfill_limit_up_statistics.py --days 30
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from app.services.market_data import MarketDataService  # noqa: E402

SHANGHAI = ZoneInfo("Asia/Shanghai")


def dates_to_backfill(calendar_dates: list[str], stored: set[str], today: str, days: int) -> list[str]:
    """Trading days from `days` calendar days ago up to yesterday that have
    no stored row yet, oldest first. Today is left to daily-close, since its
    numbers are still moving until the close."""
    start = (datetime.strptime(today, "%Y-%m-%d") - timedelta(days=days)).strftime("%Y-%m-%d")
    return sorted(d for d in set(calendar_dates) if start <= d < today and d not in stored)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    # The vendor rejects dates more than one year back (code=1003), so stay a
    # day inside that edge.
    parser.add_argument("--days", type=int, default=364, help="how far back to fill, in calendar days (default 364)")
    parser.add_argument("--pause", type=float, default=0.4, help="seconds between requests (default 0.4)")
    parser.add_argument("--dry-run", action="store_true", help="list the dates that would be fetched, fetch nothing")
    args = parser.parse_args()

    data_dir = Path(os.environ.get("WARROOM_DATA_DIR", "") or (REPO_ROOT / "data"))
    cache_path = os.environ.get("MARKET_CACHE_PATH", "").strip()
    writable = os.environ.get("MARKET_CACHE_WRITABLE", "true").strip().lower() not in {"0", "false", "no"}
    if not writable:
        print("MARKET_CACHE_WRITABLE is false: run this on the writer instance instead", file=sys.stderr)
        return 2
    service = MarketDataService(
        data_dir, market_cache_path=Path(cache_path) if cache_path else None, market_cache_writable=True,
    )
    store = service.market_cache

    today = datetime.now(SHANGHAI).strftime("%Y-%m-%d")
    calendar_dates = store.get_trading_calendar_dates()
    if not calendar_dates:
        print("trading calendar is empty: run daily-close or market sync first", file=sys.stderr)
        return 1
    stored = set(store.get_limit_up_statistics_for_dates(calendar_dates))
    todo = dates_to_backfill(calendar_dates, stored, today, args.days)
    print(f"{len(stored)} days already stored, {len(todo)} to fetch"
          + (f" ({todo[0]} .. {todo[-1]})" if todo else ""))
    if args.dry_run or not todo:
        return 0

    written, failed = 0, []
    for index, date_text in enumerate(todo, 1):
        try:
            if service.compute_limit_up_statistics(date_text):
                written += 1
        except Exception as exc:  # one bad day must not stop the rest
            failed.append(date_text)
            print(f"  {date_text}: {exc}", file=sys.stderr)
        if index % 20 == 0:
            print(f"  {index}/{len(todo)} done")
        time.sleep(args.pause)

    print(f"wrote {written} days, {len(failed)} failed" + (f": {', '.join(failed)}" if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
