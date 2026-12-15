"""systemd-timer entrypoint for the 美股日线 sync (Alpaca).

    python -m app.jobs.us_market_sync                 # daily: symbols + recent sessions
    python -m app.jobs.us_market_sync --backfill 400  # one-off: whole market, last 400 days

Writer instance only: needs a writable market cache (MARKET_CACHE_PATH /
WARROOM_DATA_DIR, same contract as app/main.py) and ALPACA_ENV_FILE. Without
Alpaca config it prints not_configured and exits 0.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from app.services.market_cache_store import MarketCacheStore
from app.services.plan_store import DailyPlanStore
from app.services.us_market_data import UsMarketData, UsMarketDataError, load_config
from app.services.us_screening import run_us_screens


def main(argv: list[str]) -> int:
    config = load_config()
    if not config:
        print(json.dumps({"status": "not_configured"}))
        return 0
    data_dir = Path(os.environ.get("WARROOM_DATA_DIR", "") or (Path(__file__).resolve().parents[2] / "data"))
    cache_path_env = os.environ.get("MARKET_CACHE_PATH", "").strip()
    writable = os.environ.get("MARKET_CACHE_WRITABLE", "true").strip().lower() != "false"
    if not writable:
        print(json.dumps({"status": "skipped", "message": "read-only market cache"}))
        return 0
    store = MarketCacheStore(Path(cache_path_env) if cache_path_env else data_dir / "market-cache.duckdb")
    us = UsMarketData(store, config=config)
    try:
        symbols = us.sync_symbols()
        if "--backfill" in argv:
            days = int(argv[argv.index("--backfill") + 1])
            result = {"status": "ok", "symbols": symbols, **us.backfill_market(days=days)}
        else:
            result = {"status": "ok", "symbols": symbols, **us.sync_recent_sessions()}
            # 美股策略选股 on the newest stored (complete) session.
            latest = store.get_us_latest_trade_date()
            if latest:
                plan_store = DailyPlanStore(data_dir / "market-emotion.duckdb")
                result["screens"] = run_us_screens(store, plan_store, latest)
    except UsMarketDataError as exc:
        print(json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False))
        return 1
    print(json.dumps(result, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
