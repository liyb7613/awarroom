from __future__ import annotations

import threading
import re
from datetime import datetime, time, timedelta
from typing import Callable
from zoneinfo import ZoneInfo

from .market_data import MarketDataError, MarketDataService
from .market_sync import MarketSyncRunner
from .plan_store import DailyPlanStore
from .screener_strategies import SCREENER_STRATEGIES, chip_breakout_prefilter
from .strategy_backtest import record_day as record_backtest_day
from .vcp_plan import refresh_market_snapshot as refresh_vcp_plan_snapshot


SHANGHAI = ZoneInfo("Asia/Shanghai")


class DailyCloseRunner:
    """Run the idempotent post-market settlement pipeline.

    MarketSyncRunner owns refreshing the project's own market-cache DuckDB from
    the REST provider. This runner only orchestrates that sync with the
    project-owned final snapshot and derived-data persistence.
    """

    def __init__(
        self,
        market_data: MarketDataService,
        plan_store: DailyPlanStore,
        *,
        now_factory: Callable[[], datetime] | None = None,
    ):
        self.market_data = market_data
        self.plan_store = plan_store
        self.store = market_data.emotion_store
        self.market_cache = market_data.market_cache
        self.now_factory = now_factory or (lambda: datetime.now(SHANGHAI))
        self._execution_lock = threading.Lock()
        self._thread_lock = threading.Lock()
        self._worker: threading.Thread | None = None
        self._active_trade_date: str | None = None

    def _run_market_sync(self) -> dict:
        return MarketSyncRunner(self.market_data._provider(), self.market_data.market_cache).run()

    def _status(self, trade_date: str, **updates) -> dict:
        return self.store.update_daily_close_job(
            trade_date,
            updated_at=self.now_factory(),
            **updates,
        )

    def _target_date(self, trade_date: str | None = None) -> tuple[str, datetime]:
        now = self.now_factory()
        target = trade_date or now.strftime("%Y-%m-%d")
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", target):
            raise ValueError("补算日期格式无效")
        datetime.strptime(target, "%Y-%m-%d")
        if target > now.strftime("%Y-%m-%d"):
            raise ValueError("不能结算未来交易日")
        return target, now

    def run(self, trade_date: str | None = None) -> dict:
        if not self._execution_lock.acquire(blocking=False):
            latest = self.store.get_daily_close_job()
            return {
                "status": "already_running",
                "trade_date": (latest or {}).get("trade_date"),
                "job": latest,
            }

        try:
            trade_date, now = self._target_date(trade_date)
        except ValueError as exc:
            self._execution_lock.release()
            return {"status": "failed", "trade_date": trade_date, "error": str(exc)}
        is_historical = trade_date < now.strftime("%Y-%m-%d")
        current_stage = "prepare"
        try:
            existing = self.store.get_daily_close_job(trade_date)
            if existing and existing.get("status") == "complete":
                return {**existing, "already_complete": True}
            self.store.start_daily_close_job(trade_date, now)
            if is_historical:
                calendar_dates, calendar_error = self.market_data._load_calendar_dates(refresh=True)
                if calendar_dates and trade_date not in calendar_dates:
                    return self._status(
                        trade_date,
                        status="skipped",
                        stage="guard",
                        finished_at=self.now_factory(),
                        details={"reason": "not_trading_day", "calendar_error": calendar_error},
                    )
                session = None
            else:
                session, calendar_error = self.market_data._market_session(
                    [], refresh_calendar=True, now=now
                )
                if not session["is_trading_day"]:
                    return self._status(
                        trade_date,
                        status="skipped",
                        stage="guard",
                        finished_at=self.now_factory(),
                        details={"reason": "not_trading_day", "calendar_error": calendar_error},
                    )
                if now.time().replace(tzinfo=None) < time(15, 10):
                    return self._status(
                        trade_date,
                        status="not_ready",
                        stage="guard",
                        finished_at=self.now_factory(),
                        error="交易日 15:10（上海时间）后才能执行日终结算",
                    )

            current_stage = "snapshot"
            self._status(trade_date, status="running", stage=current_stage)
            snapshot = self.market_cache.latest_capture(trade_date)
            if not is_historical:
                _, snapshot_error = self.market_data._current_snapshot_breadth(session, refresh=True)
                if snapshot_error:
                    raise MarketDataError(f"收盘定稿快照失败：{snapshot_error}")
                snapshot = self.market_cache.latest_capture(trade_date)
            if not snapshot or not snapshot.get("is_final"):
                # A read-only instance (see MarketCacheStore.read_only) can
                # never capture this itself — see _current_snapshot_breadth,
                # which already skipped straight past the attempt above. Wait
                # for the writer instead of failing outright.
                if self.market_cache.read_only:
                    return self._status(
                        trade_date,
                        status="pending",
                        stage="snapshot",
                        finished_at=self.now_factory(),
                        error="收盘定稿快照尚未由主账户同步，请稍后重试",
                    )
                if is_historical:
                    raise MarketDataError(
                        "历史补算缺少当日正式快照，已停止；不会用当前快照冒充历史数据"
                    )
                raise MarketDataError("收盘定稿快照未能持久化")

            current_stage = "market_context"
            self._status(trade_date, status="running", stage=current_stage)
            dashboard = self.market_data.get_dashboard(requested_date=trade_date, refresh=True)
            if dashboard.get("fatal_error"):
                raise MarketDataError(f"当日特色数据刷新失败：{dashboard['fatal_error']}")
            # 二进三候选 is NOT computed here — daily-close should only touch
            # public data (see PROJECT_GUIDE.md §10). get_strategy_workspace()
            # in app/main.py already lazily backfills it into each user's own
            # personal table on demand, straight from the public limit-up
            # pool below, whenever that user actually has the feature on and
            # visits a page that needs it.
            current_stage = "market_sync"
            self._status(trade_date, status="running", stage=current_stage)
            sync_result = self._run_market_sync()
            sync_decision = str(sync_result.get("daily_bars", {}).get("dump_type") or "UNKNOWN")
            source_last_date = sync_result.get("daily_bars", {}).get("last_covered_date")
            if not source_last_date or source_last_date < trade_date:
                return self._status(
                    trade_date,
                    status="pending",
                    stage="market_sync",
                    finished_at=self.now_factory(),
                    sync_decision=sync_decision,
                    source_last_date=source_last_date,
                    error=(
                        f"远端日线尚未发布 {trade_date}，本地目前只到 "
                        f"{source_last_date or '未知日期'}；稍后重试即可"
                    ),
                    details={"snapshot_final": True},
                )

            current_stage = "breadth_facts"
            self._status(trade_date, status="running", stage=current_stage)
            breadth_facts_warning = None
            # Best-effort, like 跌停池/炸板池 below: this feeds a performance
            # shortcut (_breadth_for_dates' fast path), not a source of
            # truth in its own right -- a failure here just means that path
            # falls back to the old full-market reconstruction SQL for this
            # date instead of breaking the whole daily-close run over it.
            # Skipped entirely on a read-only instance, same reasoning as
            # trend/VCP below: only the writer instance ever computes this.
            if not self.market_cache.read_only:
                try:
                    self.market_data.compute_daily_breadth_facts(trade_date)
                except Exception as exc:
                    breadth_facts_warning = f"红绿盘明细表更新失败：{exc}"

            current_stage = "derived_metrics"
            self._status(
                trade_date,
                status="running",
                stage=current_stage,
                sync_decision=sync_decision,
                source_last_date=source_last_date,
            )
            # get_trend_breadth itself treats refresh as a no-op on a
            # read-only instance (see MarketCacheStore.read_only) — it can
            # never compute-and-write this itself, so it just reads whatever
            # the writer instance has already stored, or reports unavailable.
            trend = self.market_data.get_trend_breadth(trade_date, refresh=True)
            if not trend.get("available"):
                if self.market_data.market_cache.read_only:
                    return self._status(
                        trade_date,
                        status="pending",
                        stage="derived_metrics",
                        finished_at=self.now_factory(),
                        sync_decision=sync_decision,
                        source_last_date=source_last_date,
                        error=trend.get("error") or "趋势广度尚未由主账户同步，请稍后重试",
                    )
                raise MarketDataError(trend.get("error") or "趋势广度计算失败")

            current_stage = "vcp_scan"
            self._status(trade_date, status="running", stage=current_stage)
            feature_settings = self.plan_store.get_feature_settings()
            # Skipped entirely while the feature is off -- not run-and-
            # discard, an actual no-op: no full-market Python scan spent on
            # something nobody's using, and (unlike leaving the scan running)
            # a scan that failed today can never fail the WHOLE daily-close
            # run over a feature this account has deliberately turned off.
            # sync_state's own last_covered_date simply stops advancing,
            # same "stops updating, never deletes" contract every other
            # toggleable feature in this app already follows -- flip it back
            # on and the very next daily-close picks up scanning again with
            # no manual backfill needed.
            if feature_settings["vcp_enabled"]:
                # Same read-only contract as get_trend_breadth above: a read-only
                # instance can't compute this itself, only report whether the
                # writer instance's scan for this exact date has landed yet.
                vcp = self.market_data.compute_vcp_candidates(trade_date, refresh=True)
                if not vcp.get("available"):
                    if self.market_data.market_cache.read_only:
                        return self._status(
                            trade_date,
                            status="pending",
                            stage="vcp_scan",
                            finished_at=self.now_factory(),
                            sync_decision=sync_decision,
                            source_last_date=source_last_date,
                            error="VCP选股尚未由主账户同步，请稍后重试",
                        )
                    raise MarketDataError("VCP选股计算失败")
            else:
                vcp = {"available": True, "results": []}

            current_stage = "limit_pools"
            self._status(trade_date, status="running", stage=current_stage)
            # 跌停池/炸板池 are market color alongside limit_up_pool, not
            # something anything downstream depends on — a transient fetch
            # failure here shouldn't fail the whole run the way trend/VCP do;
            # just note it and move on to complete.
            pool_warnings = list(dashboard.get("warnings", []))
            if breadth_facts_warning:
                pool_warnings.append(breadth_facts_warning)
            for label, compute in (
                ("跌停池", self.market_data.compute_limit_down_pool),
                ("炸板池", self.market_data.compute_limit_break_pool),
                ("涨停统计", self.market_data.compute_limit_up_statistics),
            ):
                try:
                    compute(trade_date, refresh=True)
                except Exception as exc:
                    pool_warnings.append(f"{label}刷新失败：{exc}")
            # 热股榜 for days already over (today's list keeps moving until
            # midnight, so it lands on the next day's run).
            try:
                self.market_data.sync_recent_hot_stocks()
            except Exception as exc:
                pool_warnings.append(f"热股榜同步失败：{exc}")
            # 异动原因 is today-only at the vendor: capture it now or never.
            # A re-run for an earlier date just has nothing to fetch.
            if trade_date == datetime.now(SHANGHAI).strftime("%Y-%m-%d"):
                try:
                    self.market_data.compute_anomalies(trade_date)
                except Exception as exc:
                    pool_warnings.append(f"异动原因抓取失败：{exc}")

            current_stage = "local_screeners"
            self._status(trade_date, status="running", stage=current_stage)
            # Every LOCAL screener strategy in SCREENER_STRATEGIES runs here,
            # each gated by its own toggle -- soft-fail like 跌停池/炸板池 above,
            # NOT hard-fail like VCP's own dedicated stage: this registry is
            # meant to grow (see screener_strategies.py), and one strategy's
            # transient failure must never be able to take down every OTHER
            # strategy's scan, let alone the rest of daily-close, over what's
            # explicitly supplementary market-structure color.
            #
            # Naming convention, not a separate mapping table: a registered
            # strategy_key's own toggle always lives at enabled_key
            # f"{strategy_key}_enabled" (see plan_store.FEATURE_ENABLED_KEYS --
            # every current entry already follows this). Skips silently (never
            # runs) if a future strategy is added to the registry without also
            # registering its matching feature toggle there.
            # 筹码突破要估算股本，得先有净资产：先补查今天预筛出来的股票，
            # 再顺带补一批全市场还没查过的（每天最多 1000 只、每只约 0.3 秒，约一周覆盖全市场）。
            if feature_settings.get("chip_breakout_enabled", False):
                try:
                    priority = [row["thscode"] for row in chip_breakout_prefilter(self.market_data.market_cache, trade_date)]
                    equity_result = self.market_data.sync_stock_equity(priority_thscodes=priority)
                    if equity_result.get("failed"):
                        pool_warnings.append(f"净资产补查有 {equity_result['failed']} 只失败，下次收盘会重试")
                except Exception as exc:
                    pool_warnings.append(f"净资产补查失败：{exc}")

            screener_counts = {}
            live_results = {"vcp": vcp.get("results", [])} if feature_settings["vcp_enabled"] else {}
            for strategy_key, strategy in SCREENER_STRATEGIES.items():
                if not feature_settings.get(f"{strategy_key}_enabled", False):
                    continue
                try:
                    result = self.market_data.compute_screener_candidates(strategy_key, trade_date, refresh=True)
                    screener_counts[strategy_key] = len(result.get("results", []))
                    live_results[strategy_key] = result.get("results", [])
                except Exception as exc:
                    pool_warnings.append(f"{strategy['label']}扫描失败：{exc}")

            # 策略回测：把当天每个策略的信号追加进回测表（没开的策略也记，见
            # strategy_backtest.record_day）。只有可写实例做；失败不影响收盘。
            if not self.market_data.market_cache.read_only:
                current_stage = "backtest_signals"
                self._status(trade_date, status="running", stage=current_stage)
                try:
                    backtest = record_backtest_day(self.market_data.market_cache, trade_date, live_results=live_results)
                    for strategy_key, message in backtest["failures"].items():
                        pool_warnings.append(f"回测信号（{strategy_key}）记录失败：{message}")
                except Exception as exc:
                    pool_warnings.append(f"回测信号记录失败：{exc}")
                # VCP 计划的全市场部分（要扫全市场排名）只在这里算一次，页面和提醒邮件只读结果
                current_stage = "vcp_plan"
                self._status(trade_date, status="running", stage=current_stage)
                try:
                    refresh_vcp_plan_snapshot(self.market_data.market_cache)
                except Exception as exc:
                    pool_warnings.append(f"VCP 计划计算失败：{exc}")

            return self._status(
                trade_date,
                status="complete",
                stage="complete",
                finished_at=self.now_factory(),
                sync_decision=sync_decision,
                source_last_date=source_last_date,
                details={
                    "snapshot_final": True,
                    "historical_backfill": is_historical,
                    "trend_available": True,
                    "theme_available": bool(dashboard.get("theme_strength", {}).get("available")),
                    "vcp_candidate_count": len(vcp.get("results", [])),
                    "screener_candidate_counts": screener_counts,
                    "warnings": pool_warnings,
                },
            )
        except Exception as exc:
            return self._status(
                trade_date,
                status="failed",
                stage=current_stage,
                finished_at=self.now_factory(),
                error=str(exc),
            )
        finally:
            self._execution_lock.release()

    def start_background(self, trade_date: str | None = None) -> dict:
        with self._thread_lock:
            if self._worker and self._worker.is_alive():
                latest = self.store.get_daily_close_job()
                return {"accepted": False, "reason": "already_running", "job": latest}
            try:
                target_date, _ = self._target_date(trade_date)
            except ValueError as exc:
                return {"accepted": False, "reason": "invalid_date", "error": str(exc)}
            self._active_trade_date = target_date
            self._worker = threading.Thread(
                target=self.run,
                args=(target_date,),
                name="daily-close-runner",
                daemon=True,
            )
            self._worker.start()
            return {
                "accepted": True,
                "trade_date": target_date,
                "status_url": "/ops/daily-close/status",
            }

    def status(self, trade_date: str | None = None) -> dict:
        running = bool(self._worker and self._worker.is_alive())
        target = trade_date or (self._active_trade_date if running else None)
        job = self.store.get_daily_close_job(target)
        return {
            "job": job,
            "running": running and (trade_date is None or trade_date == self._active_trade_date),
            "active_trade_date": self._active_trade_date if running else None,
        }
