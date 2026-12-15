from __future__ import annotations

import json
import os
from pathlib import Path

from app.services.hithink_rest_provider import HithinkRestProvider
from app.services.market_cache_store import MarketCacheStore
from app.services.market_sync import MarketSyncRunner


def main() -> int:
    # Same env-var contract as app/main.py (see the comment there). On a
    # read-only instance this correctly becomes a no-op (MarketSyncRunner.run
    # checks store.read_only itself) rather than erroring — but there's
    # normally no reason to run this job at all on those instances.
    data_dir = Path(os.environ.get("WARROOM_DATA_DIR", "") or (Path(__file__).resolve().parents[2] / "data"))
    market_cache_path_env = os.environ.get("MARKET_CACHE_PATH", "").strip()
    market_cache_writable = os.environ.get("MARKET_CACHE_WRITABLE", "true").strip().lower() != "false"
    store = MarketCacheStore(
        Path(market_cache_path_env) if market_cache_path_env else (data_dir / "market-cache.duckdb"),
        read_only=not market_cache_writable,
    )
    with HithinkRestProvider() as provider:
        result = MarketSyncRunner(provider, store).run()
    print(json.dumps(result, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
