from __future__ import annotations

import json
import os
from pathlib import Path

from app.services.daily_close import DailyCloseRunner
from app.services.market_data import MarketDataService
from app.services.plan_store import DailyPlanStore


def main() -> int:
    # Same env-var contract as app/main.py (see the comment there) — this is
    # the systemd-timer entrypoint, a separate process from the web app, so
    # it needs its own copy of the same per-instance/shared-cache wiring.
    data_dir = Path(os.environ.get("WARROOM_DATA_DIR", "") or (Path(__file__).resolve().parents[2] / "data"))
    market_cache_path_env = os.environ.get("MARKET_CACHE_PATH", "").strip()
    market_cache_writable = os.environ.get("MARKET_CACHE_WRITABLE", "true").strip().lower() != "false"
    market_data = MarketDataService(
        data_dir,
        market_cache_path=Path(market_cache_path_env) if market_cache_path_env else None,
        market_cache_writable=market_cache_writable,
    )
    # Same market-emotion.duckdb file market_data.emotion_store already
    # shares across the web app and this job (see app/main.py's own plan_store
    # construction) -- DailyCloseRunner needs it to check the VCP toggle
    # before deciding whether to run that stage.
    plan_store = DailyPlanStore(data_dir / "market-emotion.duckdb")
    result = DailyCloseRunner(market_data, plan_store).run()
    print(json.dumps(result, ensure_ascii=False, default=str))
    status = result.get("status")
    if status in {"complete", "skipped"}:
        return 0
    if status in {"pending", "not_ready", "already_running"}:
        return 2
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
