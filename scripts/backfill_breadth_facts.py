#!/usr/bin/env python3
"""One-time backfill: populate daily_stock_breadth_facts for a historical
window by running MarketDataService.compute_daily_breadth_facts day by day,
in order -- the exact same incremental logic daily_close uses to extend the
table by one day going forward.

Why day-by-day and not one big query: forward-adjustment (前复权) anchors
to the latest price, so a ticker's stored qfq_close only stays correct if
every adjustment event between "the day it was written" and "today" has
been applied to it. Running the incremental step in chronological order
lets each new day's rescale (see MarketCacheStore.rescale_breadth_facts_qfq)
correctly propagate backward through everything already written, exactly
as it will in production once daily_close starts calling this each day.

trading_day_no needs a real baseline, not "start counting from 1 at
whatever date this script happens to start from" -- a stock listed in 2018
must not look like a brand-new IPO just because the backfill window starts
in 2026. So before the day-by-day loop, every ticker gets one seed row at
the trading day immediately before the window: trading_day_no = its real
historical count of trading days up to that point (a plain COUNT, not a
qfq computation), close/qfq_close = its real raw close that day. The
incremental loop then treats that seed row exactly like any other
previously-written day.

Usage:
    .venv/bin/python3 scripts/backfill_breadth_facts.py --dry-run
    .venv/bin/python3 scripts/backfill_breadth_facts.py
    .venv/bin/python3 scripts/backfill_breadth_facts.py --start 2026-07-15 --end 2026-08-25
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from app.services.market_data import MarketDataService  # noqa: E402


def _default_data_dir() -> Path:
    return Path(os.environ.get("WARROOM_DATA_DIR", "") or (REPO_ROOT / "data"))


def _default_cache_path(data_dir: Path) -> Path:
    market_cache_path = os.environ.get("MARKET_CACHE_PATH", "").strip()
    return Path(market_cache_path) if market_cache_path else data_dir / "market-cache.duckdb"


def seed_trading_day_baselines(service: MarketDataService, window_start: str) -> int:
    """One row per ticker at ITS OWN most recent trading day strictly before
    window_start -- not a single shared seed date. A ticker that happened to
    be gap/suspended on one specific date (e.g. last traded two sessions
    before the window starts) still needs its real prior close and real
    trading_day_no, the same way the old LAG()-based reconstruction found
    it regardless of gaps; seeding off one fixed date silently treated a
    gapped ticker's resumption as a brand-new listing (reference_price/
    qfq_prior_close both NULL) instead of continuing its real history.

    Raw close as both close and qfq_close: this date predates the backfill
    window, so it hasn't been through any of this window's rescales yet --
    it'll pick those up naturally as the day-by-day loop processes each
    event after it."""
    rows = service.market_cache.run_readonly_sql(
        f"""
        WITH last_before AS (
            SELECT thscode, MAX(trade_date) AS seed_date
            FROM daily_bars WHERE trade_date < DATE '{window_start}'
            GROUP BY thscode
        )
        SELECT b.thscode, CAST(lb.seed_date AS VARCHAR) AS seed_date, b.open, b.high, b.low, b.close,
               (SELECT COUNT(*) FROM daily_bars p WHERE p.thscode = b.thscode AND p.trade_date <= lb.seed_date) AS trading_day_no
        FROM last_before lb
        JOIN daily_bars b ON b.thscode = lb.thscode AND b.trade_date = lb.seed_date
        """
    )
    seed_rows = [
        {
            "thscode": row["thscode"], "trade_date": row["seed_date"],
            "open": row["open"], "high": row["high"], "low": row["low"], "close": row["close"],
            "qfq_close": row["close"], "qfq_prior_close": None,
            "reference_price": None, "trading_day_no": int(row["trading_day_no"]),
        }
        for row in rows
    ]
    return service.market_cache.upsert_breadth_facts(seed_rows)


def validate(service: MarketDataService, dates: list[str]) -> None:
    """Only dates whose CURRENT ground truth is 'reconstructed' quality are
    meaningful to compare -- an 'official_snapshot_final' date came from an
    actual captured/imported snapshot, a completely different data source
    that the qfq-reconstruction path was never trying to reproduce, and can
    legitimately disagree with it (e.g. daily_bars getting re-synced later
    with a different ticker count than what the live snapshot saw that
    day). Comparing against those would flag correct behavior as a bug.

    Deliberately reads market_breadth_daily directly and calls
    _breadth_reconstruct_from_history directly, NOT _breadth_for_dates --
    once this script has populated daily_stock_breadth_facts,
    _breadth_for_dates prefers that same fast path for these dates, which
    would make "old" and "new" the same computation and always pass
    trivially. This keeps the check a genuine, independent comparison
    against the original on-demand reconstruction every time this script
    is rerun, not just the first time."""
    cached = service.market_cache.get_breadth(dates)
    # No cache entry at all (e.g. a genuinely fresh install with
    # market_breadth_daily still empty) is just as reconstruction-eligible
    # as an existing 'reconstructed' row -- only a confirmed
    # 'official_snapshot_final' entry should be excluded.
    reconstructed_dates = [d for d in dates if cached.get(d, {}).get("quality_status", "reconstructed") == "reconstructed"]
    old = service._breadth_reconstruct_from_history(reconstructed_dates)
    skipped = [d for d in dates if d not in reconstructed_dates]
    if skipped:
        print(f"skipping {len(skipped)} date(s) not currently 'reconstructed' quality: {skipped}")
    new = service._breadth_facts_aggregate(reconstructed_dates)
    fields = (
        "total_count", "tradable_total", "up_count", "down_count", "flat_count",
        "invalid_count", "unknown_first_day_count", "broken_count", "limit_down_count",
    )
    mismatches = []
    for date_text in reconstructed_dates:
        old_row, new_row = old.get(date_text), new.get(date_text)
        if not old_row or not new_row:
            mismatches.append((date_text, "missing", old_row, new_row))
            continue
        for field in fields:
            if old_row.get(field) != new_row.get(field):
                mismatches.append((date_text, field, old_row.get(field), new_row.get(field)))
    if mismatches:
        print(f"VALIDATION FAILED: {len(mismatches)} mismatch(es)")
        for date_text, field, old_value, new_value in mismatches[:30]:
            print(f"  {date_text} {field}: old={old_value} new={new_value}")
        raise SystemExit(1)
    print(f"validation ok: {len(reconstructed_dates)} reconstructed date(s), {len(fields)} fields each, all match")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    data_dir = _default_data_dir()
    parser.add_argument("--start", type=str, default=None, help="first trading date to backfill (default: 30 sessions back)")
    parser.add_argument("--end", type=str, default=None, help="last trading date to backfill (default: latest settled session)")
    parser.add_argument("--dry-run", action="store_true", help="print the planned date range only, write nothing")
    args = parser.parse_args()

    cache_path = _default_cache_path(data_dir)
    print(f"target: {cache_path}{' (dry run, no writes)' if args.dry_run else ''}")
    service = MarketDataService(data_dir, market_cache_path=cache_path, market_cache_writable=True)

    dashboard = service.get_dashboard()
    if dashboard.get("fatal_error"):
        raise SystemExit(f"could not resolve available dates: {dashboard['fatal_error']}")
    all_dates = sorted(d for d in dashboard.get("available_dates", []) if d)
    date_literals = ", ".join(f"'{d}'" for d in all_dates)
    settled_date_rows = service.market_cache.run_readonly_sql(
        f"SELECT DISTINCT CAST(trade_date AS VARCHAR) AS d FROM daily_bars WHERE trade_date IN ({date_literals})"
    ) if all_dates else []
    settled_date_set = {row["d"] for row in settled_date_rows}
    settled_dates = [d for d in all_dates if d in settled_date_set]
    start = args.start or (settled_dates[0] if settled_dates else None)
    end = args.end or (settled_dates[-1] if settled_dates else None)
    if not start or not end:
        raise SystemExit("no settled trading dates available to backfill")
    window = [d for d in settled_dates if start <= d <= end]
    print(f"backfill window: {window[0]}..{window[-1]} ({len(window)} sessions)")
    if args.dry_run:
        return 0

    seeded = seed_trading_day_baselines(service, window[0])
    print(f"seeded {seeded} tickers' trading_day_no baseline (each ticker's own last trade before {window[0]})")

    for date_text in window:
        count = service.compute_daily_breadth_facts(date_text)
        print(f"  {date_text}: {count} tickers")

    validate(service, window)
    print("done")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
