"""systemd-timer entrypoint for the IBKR → 美股账本 sync.

    python -m app.jobs.ibkr_sync trades_today
    python -m app.jobs.ibkr_sync activity positions

Same per-instance env contract as app/main.py (WARROOM_DATA_DIR), plus
IBKR_FLEX_ENV_FILE (see app/services/ibkr_sync.py). With no config this
prints a not_configured result and exits 0 — an unconfigured instance's
timer is harmless.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

from app.services.ibkr_sync import QUERY_KEYS, run_sync
from app.services.portfolio_store import PortfolioStore


def main(argv: list[str]) -> int:
    kinds = argv or ["trades_today"]
    unknown = [kind for kind in kinds if kind not in QUERY_KEYS]
    if unknown:
        print(json.dumps({"status": "error", "message": f"未知的同步类型：{unknown}"}, ensure_ascii=False))
        return 2
    data_dir = Path(os.environ.get("WARROOM_DATA_DIR", "") or (Path(__file__).resolve().parents[2] / "data"))
    store = PortfolioStore(data_dir / "market-emotion.duckdb")
    failed = False
    for index, kind in enumerate(kinds):
        if index:
            time.sleep(2)  # stay well inside IBKR's 1 request/second limit
        result = run_sync(store, kind)
        print(json.dumps(result, ensure_ascii=False, default=str))
        failed = failed or result["status"] == "error"
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
