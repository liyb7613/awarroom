#!/usr/bin/env python3
"""补算策略回测用的历史信号（backtest_signals 表），一次性在 VPS 后台跑。

每个策略算一天要几秒到二十秒，两年约 490 个交易日，要跑几个小时。为了不和正在运行的
看板抢数据库文件锁，先把 market-cache.duckdb 复制一份快照，所有扫描都在快照上只读进行，
只有写结果时才短暂打开真正的数据库（经 MarketCacheStore）。可以中断后重跑：
已经算过的 (策略, 日期) 会跳过。

用法（在项目目录里）：
    nohup .venv/bin/python3 scripts/backfill_backtest_signals.py --start 2024-12-02 \\
        > data/backtest-backfill.log 2>&1 &
    .venv/bin/python3 scripts/backfill_backtest_signals.py --strategies chip_breakout   # 净资产补齐后单独补筹码突破

筹码突破要用净资产估算股本：还没查到净资产的股票会被跳过，所以等 stock_equity
基本补齐（收盘任务每天补 1000 只）再补它；默认不算筹码突破，要用 --strategies 指定。
"""
from __future__ import annotations

import argparse
import os

import duckdb
import shutil
import sys
import time
from multiprocessing import Pool
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from app.services.market_cache_store import MarketCacheStore  # noqa: E402
from app.services.strategy_backtest import STRATEGY_KEYS, scan_for_backtest  # noqa: E402

WRITE_EVERY_DAYS = 10
_snapshot: MarketCacheStore | None = None


def _target_path() -> Path:
    explicit = os.environ.get("MARKET_CACHE_PATH", "").strip()
    if explicit:
        return Path(explicit)
    data_dir = Path(os.environ.get("WARROOM_DATA_DIR", "") or (REPO_ROOT / "data"))
    return data_dir / "market-cache.duckdb"


def _prepare_snapshot(snapshot_path: Path) -> None:
    """快照是一次性的副本（不是真正的行情缓存，所以这里直接用 duckdb 改它）：
    v_daily_qfq 是每次查询都现算前复权的视图，几百天全市场要算十几秒；
    在快照里先算好存成表、按 (股票, 日期) 排好，每个策略每天的扫描就快得多。"""
    connection = duckdb.connect(str(snapshot_path))
    try:
        exists = connection.execute(
            "SELECT count(*) FROM information_schema.tables WHERE table_name = 'daily_qfq_materialized'").fetchone()[0]
        if not exists:
            print("在快照里预先算好前复权行情 …", flush=True)
            connection.execute(
                "CREATE TABLE daily_qfq_materialized AS SELECT * FROM v_daily_qfq ORDER BY thscode, date")
        connection.execute("CREATE OR REPLACE VIEW v_daily_qfq AS SELECT * FROM daily_qfq_materialized")
        connection.execute("CHECKPOINT")
    finally:
        connection.close()


def _init_worker(snapshot_path: str) -> None:
    global _snapshot
    _snapshot = MarketCacheStore(Path(snapshot_path), read_only=True)


def _scan_date(job: tuple[str, list[str], str]) -> tuple[str, list[tuple[str, str, list[dict]]], dict[str, str], float]:
    trade_date, strategy_keys, share_basis_date = job
    started = time.monotonic()
    days, failures = [], {}
    for strategy_key in strategy_keys:
        try:
            rows = scan_for_backtest(_snapshot, strategy_key, trade_date, share_basis_date=share_basis_date)
            days.append((strategy_key, trade_date, rows))
        except Exception as exc:  # noqa: BLE001
            failures[strategy_key] = repr(exc)
    return trade_date, days, failures, time.monotonic() - started


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--start", default="2024-12-02", help="从哪天开始补（含）")
    parser.add_argument("--end", default=None, help="补到哪天（含），默认快照里最新的交易日")
    parser.add_argument("--strategies", default=None,
                        help=f"逗号分隔，默认除筹码突破外全部：{','.join(STRATEGY_KEYS)}")
    parser.add_argument("--workers", type=int, default=1, help="并行进程数（每个峰值约 1.7GB 内存）")
    parser.add_argument("--snapshot", default=None, help="快照文件路径，默认 data 目录下 backtest-snapshot.duckdb")
    parser.add_argument("--keep-snapshot", action="store_true", help="跑完不删快照")
    parser.add_argument("--redo", action="store_true",
                        help="判定规则改过之后用：已经算过的日子也重算（逐天整体替换，页面上不会出现空档）；"
                             "必须配合 --strategies 指定策略")
    args = parser.parse_args()

    strategy_keys = (args.strategies.split(",") if args.strategies
                     else [key for key in STRATEGY_KEYS if key != "chip_breakout"])
    unknown = [key for key in strategy_keys if key not in STRATEGY_KEYS]
    if unknown:
        parser.error(f"不认识的策略：{unknown}")
    if args.redo and not args.strategies:
        parser.error("--redo 必须配合 --strategies 指定要重算的策略")

    target_path = _target_path()
    snapshot_path = Path(args.snapshot) if args.snapshot else target_path.with_name("backtest-snapshot.duckdb")
    if not snapshot_path.exists():
        print(f"复制快照 {target_path} → {snapshot_path} …", flush=True)
        shutil.copy2(target_path, snapshot_path)
    _prepare_snapshot(snapshot_path)
    snapshot = MarketCacheStore(snapshot_path, read_only=True)
    target = MarketCacheStore(target_path)  # 可写：建表（已存在则跳过）+ 写结果

    end = args.end or snapshot.run_readonly_sql("SELECT CAST(max(date) AS VARCHAR) d FROM v_daily_qfq")[0]["d"]
    share_basis_date = snapshot.run_readonly_sql("SELECT CAST(max(trade_date) AS VARCHAR) d FROM daily_bars")[0]["d"]
    dates = [row["d"] for row in snapshot.run_readonly_sql(
        f"SELECT DISTINCT CAST(date AS VARCHAR) d FROM v_daily_qfq "
        f"WHERE date >= DATE '{args.start}' AND date <= DATE '{end}' ORDER BY 1")]
    done = set() if args.redo else target.get_backtest_scanned_days()
    jobs = []
    for trade_date in dates:
        todo = [key for key in strategy_keys if (key, trade_date) not in done]
        if todo:
            jobs.append((trade_date, todo, share_basis_date))
    print(f"{args.start}～{end} 共 {len(dates)} 个交易日，要补 {len(jobs)} 天，策略：{','.join(strategy_keys)}，"
          f"并行 {args.workers}", flush=True)

    started = time.monotonic()
    pending: list[tuple[str, str, list[dict]]] = []
    finished = signals = 0
    all_failures: dict[str, int] = {}
    with Pool(args.workers, initializer=_init_worker, initargs=(str(snapshot_path),)) as pool:
        for trade_date, days, failures, seconds in pool.imap_unordered(_scan_date, jobs):
            finished += 1
            pending.extend(days)
            for key, message in failures.items():
                all_failures[key] = all_failures.get(key, 0) + 1
                print(f"  ! {trade_date} {key} 失败：{message}", flush=True)
            if len(pending) >= WRITE_EVERY_DAYS * len(strategy_keys) or finished == len(jobs):
                signals += target.replace_backtest_days(pending)
                pending = []
            elapsed = time.monotonic() - started
            remaining = elapsed / finished * (len(jobs) - finished)
            print(f"[{finished}/{len(jobs)}] {trade_date} 用时 {seconds:.0f}s，已写 {signals} 条，"
                  f"预计还要 {remaining / 60:.0f} 分钟", flush=True)
    if pending:
        signals += target.replace_backtest_days(pending)

    if not args.keep_snapshot and not args.snapshot:
        snapshot_path.unlink(missing_ok=True)
    print(f"完成：{finished} 天，{signals} 条信号，用时 {(time.monotonic() - started) / 60:.0f} 分钟，"
          f"失败：{all_failures or '无'}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
