#!/usr/bin/env python3
"""Manual, on-demand VCP backtest report.

This is deliberately NOT a web page or a persisted table: the backtest
answers a research question ("did this pattern actually work historically"),
not something checked daily like positions or the day's watchlist. Everything
it needs (daily_vcp_candidates, daily_bars) is already sitting in the shared
market-cache.duckdb, so recomputing on demand takes under a minute and there's
nothing worth keeping around between runs.

Usage:
    .venv/bin/python3 scripts/vcp_backtest_report.py
    .venv/bin/python3 scripts/vcp_backtest_report.py --pdf ~/Desktop/vcp-backtest.pdf
    .venv/bin/python3 scripts/vcp_backtest_report.py --lookback-days 120 --top 50
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import duckdb

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from app.services.market_data import MarketDataService  # noqa: E402

# This script opens dozens of short-lived read-only connections to the same
# market-cache.duckdb your running dev server also reads/writes. DuckDB's
# lock is per-connection-attempt, not per-script, so a collision with the
# server's own write connection can abort a run moments before it finishes.
# In practice a single held connection there (e.g. a background refresh) can
# run for tens of seconds, so this budgets a couple of minutes of retrying
# rather than giving up after the first few short waits.
_LOCK_RETRY_ATTEMPTS = 15
_LOCK_RETRY_DELAY_SECONDS = 8

SHANGHAI = ZoneInfo("Asia/Shanghai")

HORIZON_LABELS = ("5日", "10日", "20日", "30日")
ENTRY_SECTIONS = (
    ("flagged", "入选当天买入", "形态刚成形、还没突破就买入 —— 更早，但可能买在假形态上"),
    ("breakout", "突破当天买入", "等价格真正收盘站上临界点才买入 —— 更保守"),
)


def _build_market_data() -> MarketDataService:
    data_dir = Path(os.environ.get("WARROOM_DATA_DIR", "") or (REPO_ROOT / "data"))
    market_cache_path = os.environ.get("MARKET_CACHE_PATH", "").strip()
    return MarketDataService(
        data_dir,
        market_cache_path=Path(market_cache_path) if market_cache_path else None,
        market_cache_writable=False,  # this script only ever reads
    )


def _print_summary_table(label: str, hint: str, summary_for_entry: dict) -> None:
    print(f"\n  {label}  ({hint})" if hint else f"\n  {label}")
    print(f"  {'持有天数':<8}{'样本数':>8}{'胜率':>10}{'平均收益':>12}{'中位数收益':>12}")
    for horizon, horizon_label in zip((5, 10, 20, 30), HORIZON_LABELS):
        stats = summary_for_entry.get(horizon)
        if not stats:
            print(f"  {horizon_label:<8}{'样本不足':>42}")
            continue
        avg = f"{stats['avg_return_pct']:+.2f}%"
        median = f"{stats['median_return_pct']:+.2f}%"
        print(f"  {horizon_label:<8}{stats['sample_count']:>8}{stats['win_rate_pct']:>9.1f}%{avg:>12}{median:>12}")


def _print_terminal_report(report: dict, *, top: int) -> None:
    episodes = report["episodes"]
    trading_dates = report["trading_dates"]
    print("=" * 60)
    print("VCP 形态回测报告")
    print("=" * 60)
    print(f"曾入选个股：{report['stock_count']} 只 | 独立形态：{len(episodes)} 段")
    if trading_dates:
        print(f"覆盖区间：{trading_dates[0]} 至 {trading_dates[-1]}（{len(trading_dates)} 个交易日）")

    print("\n统计摘要（不止损 · 硬扛到期）")
    for entry_key, entry_label, entry_hint in ENTRY_SECTIONS:
        _print_summary_table(entry_label, entry_hint, report["summary"][entry_key])

    print("\n统计摘要（模拟止损 · 跌破临界点下方 3% 视为止损离场）")
    for entry_key, entry_label, entry_hint in ENTRY_SECTIONS:
        _print_summary_table(entry_label, entry_hint, report["summary_stopped"][entry_key])

    by_legs = report["summary_by_legs"]
    print("\n按收缩腿数拆分（突破买入 + 止损，最接近实盘操作）")
    _print_summary_table("2 腿收缩", "", by_legs["2_legs"])
    _print_summary_table("3 腿及以上收缩", "", by_legs["3plus_legs"])

    if not episodes:
        print("\n没有符合条件的历史形态。")
        return

    print(f"\n形态明细（按最近出现排序，显示最近 {min(top, len(episodes))} / 共 {len(episodes)} 段）")
    print(f"  {'股票':<12}{'代码':<8}{'首次出现':<12}{'腿数':>4}  {'临界点/突破':<20}{'5日':>8}{'10日':>8}{'20日':>8}{'30日':>8}")
    for episode in episodes[:top]:
        pivot = f"¥{episode['pivot_price']:.2f}" if episode.get("pivot_price") else "—"
        breakout = f"{episode['breakout_date']} 突破" if episode.get("breakout_date") else "未突破"
        returns = (episode.get("flagged") or {}).get("returns", {})
        cells = "".join(
            f"{(f'{returns[h]:+.1f}%' if returns.get(h) is not None else '—'):>8}"
            for h in (5, 10, 20, 30)
        )
        print(f"  {episode['name']:<12}{episode['ticker']:<8}{episode['first_seen']:<12}{episode['max_contraction_count']:>4}  {pivot + ' ' + breakout:<20}{cells}")


def _write_pdf(report: dict, *, pdf_path: Path, top: int) -> None:
    from jinja2 import Environment, FileSystemLoader

    from app.services.pdf_render import render_html_to_pdf

    trading_dates = report["trading_dates"]
    env = Environment(loader=FileSystemLoader(str(REPO_ROOT / "app" / "templates")))
    html = env.get_template("print/vcp_backtest_report.html").render(
        generated_at=datetime.now(SHANGHAI).strftime("%Y-%m-%d %H:%M"),
        stock_count=report["stock_count"],
        episodes=report["episodes"],
        summary=report["summary"],
        summary_stopped=report["summary_stopped"],
        summary_by_legs=report["summary_by_legs"],
        episode_limit=top,
        coverage_start=trading_dates[0] if trading_dates else None,
        coverage_end=trading_dates[-1] if trading_dates else None,
        trading_dates_covered=len(trading_dates),
    )
    pdf_bytes = render_html_to_pdf(html)
    pdf_path.write_bytes(pdf_bytes)
    print(f"\nPDF 已生成：{pdf_path}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--lookback-days", type=int, default=250, help="回测覆盖的交易日窗口（默认 250）")
    parser.add_argument("--top", type=int, default=30, help="终端 / PDF 里展示的形态明细条数上限（默认 30）")
    parser.add_argument("--pdf", type=Path, default=None, help="额外生成一份 PDF 报告到指定路径")
    args = parser.parse_args()

    market_data = _build_market_data()
    print("正在计算……（全市场历史扫描，可能需要几十秒到一分钟）")
    report = None
    for attempt in range(1, _LOCK_RETRY_ATTEMPTS + 1):
        try:
            report = market_data.compute_vcp_backtest_report(lookback_days=args.lookback_days)
            break
        except duckdb.IOException as exc:
            if attempt == _LOCK_RETRY_ATTEMPTS:
                raise
            print(f"数据库暂时被占用（{exc.__class__.__name__}），{_LOCK_RETRY_DELAY_SECONDS}秒后重试（第 {attempt}/{_LOCK_RETRY_ATTEMPTS} 次）……")
            time.sleep(_LOCK_RETRY_DELAY_SECONDS)

    _print_terminal_report(report, top=args.top)
    if args.pdf:
        _write_pdf(report, pdf_path=args.pdf.expanduser(), top=args.top)


if __name__ == "__main__":
    main()
