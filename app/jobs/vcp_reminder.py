"""VCP 每日提醒的定时入口（systemd timer：交易日 19:30 起每 10 分钟一次，到 21:00）。

每次运行：提醒没打开 / 今天不是交易日 / 今天已经发过 → 直接退出；
收盘数据还没好 → 退出码 2，等下一次；数据好了就发，发失败记下原因，下一次再试。

    python -m app.jobs.vcp_reminder              # 定时任务用
    python -m app.jobs.vcp_reminder --snapshot   # 只把今天的 VCP 计划算出来（主账户实例，刚上线时用）
"""
from __future__ import annotations

import argparse
import json
import os
from datetime import datetime
from pathlib import Path

from app.services import vcp_mailer, vcp_plan
from app.services.market_data import MarketDataService
from app.services.plan_store import DailyPlanStore
from app.services.portfolio_store import PortfolioStore


def _services():
    # 和 app/jobs/daily_close.py、app/main.py 同一套环境变量
    data_dir = Path(os.environ.get("WARROOM_DATA_DIR", "") or (Path(__file__).resolve().parents[2] / "data"))
    market_cache_path_env = os.environ.get("MARKET_CACHE_PATH", "").strip()
    market_cache_writable = os.environ.get("MARKET_CACHE_WRITABLE", "true").strip().lower() != "false"
    market_data = MarketDataService(
        data_dir,
        market_cache_path=Path(market_cache_path_env) if market_cache_path_env else None,
        market_cache_writable=market_cache_writable,
    )
    plan_store = DailyPlanStore(data_dir / "market-emotion.duckdb")
    portfolio_store = PortfolioStore(data_dir / "market-emotion.duckdb")
    return market_data, plan_store, portfolio_store


def _latest_scan_day(market_data) -> str | None:
    rows = market_data.market_cache.run_readonly_sql(
        "SELECT CAST(max(trade_date) AS VARCHAR) d FROM backtest_scan_days WHERE strategy_key='vcp'")
    return rows[0]["d"] if rows else None


def _ensure_snapshot(market_data, today: str) -> bool:
    """今天的快照在不在；不在、而且这个实例能写行情库（主账户），就现算一份。"""
    snap = market_data.market_cache.get_latest_vcp_plan_snapshot()
    if snap and snap["today"] == today:
        return True
    if market_data.market_cache.read_only or _latest_scan_day(market_data) != today:
        return False
    snap = vcp_plan.refresh_market_snapshot(market_data.market_cache)
    return bool(snap and snap["today"] == today)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--snapshot", action="store_true", help="只算今天的 VCP 计划，不发邮件")
    args = parser.parse_args()
    market_data, plan_store, portfolio_store = _services()
    now = datetime.now(vcp_plan.SHANGHAI)
    today = now.strftime("%Y-%m-%d")

    def done(status: str, code: int, **extra) -> int:
        print(json.dumps({"status": status, "trade_date": today, **extra}, ensure_ascii=False, default=str))
        return code

    if args.snapshot:
        if market_data.market_cache.read_only:
            return done("read_only", 1)
        snap = vcp_plan.refresh_market_snapshot(market_data.market_cache)
        return done("snapshot", 0, snapshot_day=snap and snap["today"])

    settings = vcp_plan.get_settings(plan_store)
    if not settings["enabled"]:
        return done("disabled", 0)
    session, _ = market_data._market_session([], now=now)
    if not session["is_trading_day"]:
        return done("not_trading_day", 0)
    last = vcp_plan.get_send_log(plan_store).get("last_success") or {}
    if last.get("trade_date") == today:
        return done("already_sent", 0)
    if not _ensure_snapshot(market_data, today):
        if now.hour >= 21:
            vcp_plan.record_send(plan_store, {"at": now.isoformat(timespec="seconds"), "manual": False,
                                              "trade_date": today, "status": "failed",
                                              "error": "到 21:00 收盘数据还没算好，今天没发"})
        return done("not_ready", 2)
    try:
        result = vcp_mailer.send_plan(vcp_plan.VcpPlanService(market_data, portfolio_store, plan_store), plan_store, manual=False)
    except vcp_mailer.MailError as exc:
        return done("failed", 1, error=str(exc))
    return done("sent", 0, recipients=result["recipients"])

if __name__ == "__main__":
    raise SystemExit(main())
