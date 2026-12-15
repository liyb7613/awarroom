from __future__ import annotations

import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import duckdb

from app.services.market_data import MarketDataService
from app.services.plan_store import DailyPlanStore
from app.services.portfolio_store import PortfolioStore
from app.services.stock_research_store import StockResearchStore


class StockResearchStoreTests(unittest.TestCase):
    def make_store(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        database = Path(directory.name) / "research.duckdb"
        DailyPlanStore(database)
        PortfolioStore(database)
        return StockResearchStore(database)

    def test_tracking_cycle_archive_and_restart_preserves_history(self):
        store = self.make_store()
        store.add_stock(ticker="688005", stock_name="容百科技", thscode="688005.SH", theme="固态电池",
                        followed_date="2026-01-02", initial_thesis="关注放量突破", start_reason="产业催化")
        store.change_status(ticker="688005", status="archived", reason="逻辑未兑现", change_date="2026-02-01")
        store.add_stock(ticker="688005", stock_name="容百科技", thscode="688005.SH", theme="固态电池",
                        followed_date="2026-03-01", initial_thesis="重新评估", start_reason="业绩改善")
        dossier = store.get_dossier("688005")
        self.assertEqual(dossier["tracking_status"], "tracking")
        self.assertEqual(dossier["cycle_count"], 2)
        self.assertEqual(dossier["cycles"][1]["end_reason"], "逻辑未兑现")

    def test_reorder_pool_persists_drag_and_drop_order(self):
        store = self.make_store()
        for ticker, name in [("688005", "容百科技"), ("600519", "贵州茅台"), ("600821", "金开新能")]:
            store.add_stock(ticker=ticker, stock_name=name, thscode=f"{ticker}.SH", theme="",
                            followed_date="2026-01-02", initial_thesis="", start_reason="观察")
        # Newest-tracked-first is the default (see ensure_stock's sort_order),
        # so before any reorder the pool reads 600821, 600519, 688005.
        self.assertEqual([item["ticker"] for item in store.get_pool()], ["600821", "600519", "688005"])
        store.reorder_pool(["688005", "600821", "600519"])
        self.assertEqual([item["ticker"] for item in store.get_pool()], ["688005", "600821", "600519"])

    def test_reorder_pool_puts_newly_tracked_stocks_on_top(self):
        store = self.make_store()
        store.add_stock(ticker="688005", stock_name="容百科技", thscode="688005.SH", theme="",
                        followed_date="2026-01-02", initial_thesis="", start_reason="观察")
        store.add_stock(ticker="600519", stock_name="贵州茅台", thscode="600519.SH", theme="",
                        followed_date="2026-01-03", initial_thesis="", start_reason="观察")
        store.reorder_pool(["688005", "600519"])
        store.add_stock(ticker="600821", stock_name="金开新能", thscode="600821.SH", theme="",
                        followed_date="2026-01-04", initial_thesis="", start_reason="观察")
        # A freshly tracked stock shows up at the top, not lost at the
        # bottom of whatever order was already dragged into place.
        self.assertEqual([item["ticker"] for item in store.get_pool()], ["600821", "688005", "600519"])

    def test_records_carry_optional_judgment_into_pool_dossier_and_timeline(self):
        store = self.make_store()
        plans = DailyPlanStore(store.path)
        store.add_stock(ticker="688005", stock_name="容百科技", thscode="688005.SH", theme="固态电池",
                        followed_date="2026-01-02", initial_thesis="观察", start_reason="观察")
        plans.add_intraday_event(trade_date="2026-01-05", occurred_time="10:30", event_type="stock_observation",
                                 stock_name="容百科技", ticker="688005", thscode="688005.SH", content="缩量整理")
        plans.add_intraday_event(trade_date="2026-01-05", occurred_time="14:50", event_type="stock_observation",
                                 stock_name="容百科技", ticker="688005", thscode="688005.SH", content="尾盘放量",
                                 thesis_change="strengthened", next_signal="突破确认", risk_note="跌破平台",
                                 tags="放量，放量、承接")
        # Two records on one day are two records now (no more one-per-day upsert).
        dossier = store.get_dossier("688005")
        self.assertEqual(dossier["observation_count"], 2)
        self.assertEqual(dossier["latest_observation"]["observation_text"], "尾盘放量")
        pool = store.get_pool()[0]
        self.assertEqual((pool["observation_count"], pool["thesis_change_label"]), (2, "逻辑加强"))
        judged = next(item for item in store.get_timeline("688005") if item.get("content") == "尾盘放量")
        self.assertEqual((judged["kind_label"], judged["title"]), ("记录", "逻辑加强"))
        self.assertEqual((judged["detail"], judged["risk"], judged["tags"]), ("突破确认", "跌破平台", "放量、承接"))
        notes = plans.get_intraday_events_for_ticker("688005")
        self.assertEqual(notes["manual_count"], 2)
        self.assertEqual(notes["entries"][0]["thesis_label"], "逻辑加强")
        with self.assertRaises(ValueError):
            plans.add_intraday_event(trade_date="2026-01-05", occurred_time="15:00", event_type="stock_observation",
                                     stock_name="容百科技", ticker="688005", thscode="", content="x", thesis_change="bogus")

    def test_old_daily_observations_move_into_records_once(self):
        store = self.make_store()
        plans = DailyPlanStore(store.path)
        store.add_stock(ticker="688005", stock_name="容百科技", thscode="688005.SH", theme="",
                        followed_date="2026-01-02", initial_thesis="", start_reason="观察")
        plans.add_watchlist_item(trade_date="2026-01-05", thscode="688005.SH", ticker="688005", name="容百科技",
                                 theme="", rationale="", trigger_condition="", invalidation_condition="",
                                 planned_action="观察")
        with duckdb.connect(str(store.path)) as connection:
            connection.execute(
                """INSERT INTO stock_daily_observations VALUES
                   ('a1', '688005', '2026-01-05', 'weakened', '量能不足', '等回踩', '跌破20日线', '缩量',
                    TIMESTAMPTZ '2026-01-05 20:00:00+08', TIMESTAMPTZ '2026-01-05 20:05:00+08')"""
            )
        backups = store.path.parent / "backups"
        self.assertEqual(store.migrate_observations_to_records(backups), 1)
        self.assertEqual(len(list(backups.glob("pre-records-merge-*.duckdb"))), 1)
        record = plans.get_intraday_events_for_ticker("688005")["entries"][0]
        self.assertEqual((record["trade_date"], record["occurred_time"], record["text"]), ("2026-01-05", "15:00", "量能不足"))
        self.assertEqual((record["thesis_label"], record["next_signal"], record["risk_note"], record["tags"]),
                         ("逻辑减弱", "等回踩", "跌破20日线", "缩量"))
        with duckdb.connect(str(store.path)) as connection:
            self.assertEqual(connection.execute(
                "SELECT plan_scope, CAST(created_at AT TIME ZONE 'Asia/Shanghai' AS VARCHAR) FROM intraday_decision_events"
            ).fetchone(), ("planned", "2026-01-05 20:00:00"))
            # Deleting a migrated record later must not bring it back.
            connection.execute("DELETE FROM intraday_decision_events")
        self.assertEqual(store.migrate_observations_to_records(backups), 0)
        self.assertEqual(plans.get_intraday_events_for_ticker("688005")["entries"], [])

    def test_timeline_combines_plan_intraday_trade_and_review_sources(self):
        store = self.make_store()
        plans = DailyPlanStore(store.path)
        portfolio = PortfolioStore(store.path)
        store.add_stock(ticker="688005", stock_name="容百科技", thscode="688005.SH", theme="固态电池",
                        followed_date="2026-01-02", initial_thesis="观察", start_reason="观察")
        plans.add_watchlist_item(trade_date="2026-01-05", thscode="688005.SH", ticker="688005", name="容百科技",
                                 theme="固态电池", rationale="趋势转强", trigger_condition="放量突破",
                                 invalidation_condition="跌破平台", planned_action="突破确认")
        plans.add_intraday_event(trade_date="2026-01-05", occurred_time="10:30", event_type="stock_observation",
                                 stock_name="容百科技", ticker="688005", thscode="688005.SH", content="承接良好")
        portfolio.add_execution(account_id="main", trade_date="2026-01-05", occurred_time="10:40", side="buy",
                                ticker="688005", stock_name="容百科技", quantity=100, price="20", other_fee=0)
        timeline = store.get_timeline("688005")
        kinds = {item["kind"] for item in timeline}
        self.assertTrue({"cycle", "plan", "intraday", "trade"}.issubset(kinds))


class StockResearchMarketTests(unittest.TestCase):
    def test_local_market_facts_calculate_change_volume_and_ma_state(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        service = MarketDataService(Path(directory.name))
        latest = {"ticker": "688005", "thscode": "688005.SH", "name": "容百科技", "trade_date": "2026-01-05",
                  "open": 19.5, "high": 21.0, "low": 19.4, "close": 20.5, "prev_close": 20.0,
                  "volume": 1000, "amount": 2000, "ma5": 20.0, "ma10": 19.5, "ma20": 19.0,
                  "ma50": 18.0, "amount_ma5": 1000}
        # K 线历史用加减法前复权：先查原始日线（升序，不带 prev_close/change_pct，由服务自己算），
        # 再查除权记录（这里为空，价格不变）。
        bars = [
            {"trade_date": "2026-01-04", "open": 19.0, "high": 20.0, "low": 18.9, "close": 20.0, "volume": 900, "amount": 1800},
            {"trade_date": "2026-01-05", "open": 19.5, "high": 21.0, "low": 19.4, "close": 20.5, "volume": 1000, "amount": 2000},
        ]
        closed_session = {"is_live": False, "today": "2026-01-06", "is_trading_day": False}
        with patch.object(service.market_cache, "run_readonly_sql", side_effect=[[latest], bars, []]) as run_sql, \
             patch.object(service, "_market_session", return_value=(closed_session, None)):
            result = service.get_stock_research_market(["688005"], history_ticker="688005")
        fact = result["facts"]["688005"]
        self.assertEqual(fact["ma_state"], "多头排列")
        self.assertAlmostEqual(fact["change_pct"], 2.5)
        self.assertEqual(fact["amount_ratio5"], 2.0)
        self.assertEqual(run_sql.call_count, 3)
        self.assertIn("688005.SH", run_sql.call_args_list[1].args[0])
        self.assertIn("adjustment_factors", run_sql.call_args_list[2].args[0])
        # history comes back most-recent-first, with prev_close/change_pct computed locally.
        self.assertEqual(result["history"][0]["trade_date"], "2026-01-05")
        self.assertAlmostEqual(result["history"][0]["change_pct"], 2.5)
        self.assertIsNone(result["history"][1]["change_pct"])

    def test_facts_still_use_the_live_snapshot_after_close_if_daily_close_has_not_landed_yet(self):
        """The live-vs-settled switch must key off whether v_daily actually
        has today's row, not the clock: session["is_live"] flips False right
        at 15:10 regardless of whether the daily-close batch job that writes
        that row has actually finished by then. Gating purely on the clock
        meant a stuck/failed daily-close run silently fell back to showing
        yesterday's settled close as current, with no live overlay and no
        sign anything was wrong."""
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        service = MarketDataService(Path(directory.name))
        # v_daily's latest row is still yesterday's — today's settlement
        # never landed.
        stale_row = {"ticker": "688005", "thscode": "688005.SH", "name": "容百科技", "trade_date": "2026-01-05",
                     "open": 19.5, "high": 21.0, "low": 19.4, "close": 20.5, "prev_close": 20.0,
                     "volume": 1000, "amount": 2000, "ma5": 20.0, "ma10": 19.5, "ma20": 19.0,
                     "ma50": 18.0, "amount_ma5": 1000}
        post_market_but_unsettled_session = {
            "is_live": False, "today": "2026-01-06", "is_trading_day": True, "phase": "post_market",
        }
        live_snapshot = [{"thscode": "688005.SH", "last_price": 21.4, "prev_price": 20.5,
                           "open_price": 20.6, "high_price": 21.6, "low_price": 20.4,
                           "volume": 1500, "amount": 3200}]
        with patch.object(service.market_cache, "run_readonly_sql", return_value=[stale_row]), \
             patch.object(service, "_market_session", return_value=(post_market_but_unsettled_session, None)), \
             patch.object(service, "_get_live_snapshot", return_value=(live_snapshot, 1767657600000)) as get_live:
            result = service.get_stock_research_market(["688005"])
        get_live.assert_called_once()
        fact = result["facts"]["688005"]
        self.assertTrue(fact["is_live"])
        self.assertEqual(fact["trade_date"], "2026-01-06")
        self.assertEqual(fact["close"], 21.4)
        self.assertEqual(fact["prev_close"], 20.5)  # yesterday's real close, not v_daily's own stale prev_close

    def test_single_stock_quote_page_fetches_only_that_symbol_not_the_whole_market(self):
        """history_ticker set, and no other ticker in the same call — the
        individual quote page's own request shape — must go through the
        targeted single-symbol fetch instead of the shared full-market
        snapshot, so opening/switching/手动刷新 a stock's page never waits
        on (or shares staleness with) the whole market's own snapshot."""
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        service = MarketDataService(Path(directory.name))
        row = {"ticker": "688005", "thscode": "688005.SH", "name": "容百科技", "trade_date": "2026-01-05",
               "open": 19.5, "high": 21.0, "low": 19.4, "close": 20.5, "prev_close": 20.0,
               "volume": 1000, "amount": 2000, "ma5": 20.0, "ma10": 19.5, "ma20": 19.0,
               "ma50": 18.0, "amount_ma5": 1000}
        live_session = {"is_live": True, "today": "2026-01-06", "is_trading_day": True, "phase": "morning"}
        single_snapshot = [{"thscode": "688005.SH", "last_price": 21.4, "prev_price": 20.5,
                             "open_price": 20.6, "high_price": 21.6, "low_price": 20.4,
                             "volume": 1500, "amount": 3200}]
        with patch.object(service.market_cache, "run_readonly_sql", return_value=[row]), \
             patch.object(service, "_market_session", return_value=(live_session, None)), \
             patch.object(service, "_fetch_snapshot_for", return_value=(single_snapshot, 1767657600000)) as fetch_one, \
             patch.object(service, "_get_live_snapshot") as fetch_all:
            result = service.get_stock_research_market(["688005"], history_ticker="688005")
        fetch_one.assert_called_once_with(["688005.SH"])
        fetch_all.assert_not_called()
        fact = result["facts"]["688005"]
        self.assertTrue(fact["is_live"])
        self.assertEqual(fact["close"], 21.4)

    def test_multi_ticker_call_still_uses_the_shared_full_market_snapshot(self):
        """A facts-only call for several tickers at once (e.g. the research
        pool list) has no single stock to target — it must keep using the
        shared full-market snapshot cache, not fall back to fetching each
        ticker one at a time."""
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        service = MarketDataService(Path(directory.name))
        rows = [
            {"ticker": "688005", "thscode": "688005.SH", "name": "容百科技", "trade_date": "2026-01-05",
             "open": 19.5, "high": 21.0, "low": 19.4, "close": 20.5, "prev_close": 20.0,
             "volume": 1000, "amount": 2000, "ma5": 20.0, "ma10": 19.5, "ma20": 19.0, "ma50": 18.0, "amount_ma5": 1000},
            {"ticker": "600519", "thscode": "600519.SH", "name": "贵州茅台", "trade_date": "2026-01-05",
             "open": 1400.0, "high": 1420.0, "low": 1390.0, "close": 1410.0, "prev_close": 1400.0,
             "volume": 500, "amount": 700000, "ma5": 1400.0, "ma10": 1390.0, "ma20": 1380.0, "ma50": 1370.0, "amount_ma5": 700000},
        ]
        live_session = {"is_live": True, "today": "2026-01-06", "is_trading_day": True, "phase": "morning"}
        with patch.object(service.market_cache, "run_readonly_sql", return_value=rows), \
             patch.object(service, "_market_session", return_value=(live_session, None)), \
             patch.object(service, "_fetch_snapshot_for") as fetch_one, \
             patch.object(service, "_get_live_snapshot", return_value=([], None)) as fetch_all:
            service.get_stock_research_market(["688005", "600519"])
        fetch_one.assert_not_called()
        fetch_all.assert_called_once()

    def test_active_ticker_in_a_batch_call_does_not_trigger_its_own_second_fetch(self):
        """The watchlist sidebar calls this with history_ticker=active_ticker
        alongside a whole batch of other tickers. It must NOT do its own
        separate live fetch for that one ticker — that used to exist, but
        firing a second, independent live call for a stock that (in the
        real flow) was just fetched a moment ago on a DIFFERENT request
        (the quote page's own single-symbol path, which switchQuoteTicker
        always awaits first) meant the two requests could each catch the
        market at a slightly different tick and show two different prices
        for the very same instant — the header and the sidebar visibly
        disagreeing right after a refresh. The active ticker instead just
        reads the shared snapshot like everything else in the batch; it
        ends up fresh because that earlier request already merged its
        result into the shared cache (see the merge test below), not
        because this call does any fetching of its own."""
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        service = MarketDataService(Path(directory.name))
        rows = [
            {"ticker": "688005", "thscode": "688005.SH", "name": "容百科技", "trade_date": "2026-01-05",
             "open": 19.5, "high": 21.0, "low": 19.4, "close": 20.5, "prev_close": 20.0,
             "volume": 1000, "amount": 2000, "ma5": 20.0, "ma10": 19.5, "ma20": 19.0, "ma50": 18.0, "amount_ma5": 1000},
            {"ticker": "600519", "thscode": "600519.SH", "name": "贵州茅台", "trade_date": "2026-01-05",
             "open": 1400.0, "high": 1420.0, "low": 1390.0, "close": 1410.0, "prev_close": 1400.0,
             "volume": 500, "amount": 700000, "ma5": 1400.0, "ma10": 1390.0, "ma20": 1380.0, "ma50": 1370.0, "amount_ma5": 700000},
        ]
        live_session = {"is_live": True, "today": "2026-01-06", "is_trading_day": True, "phase": "morning"}
        batch_snapshot = [
            {"thscode": "688005.SH", "last_price": 21.0, "prev_price": 20.5,
             "open_price": 20.6, "high_price": 21.2, "low_price": 20.4, "volume": 900, "amount": 1900},
            {"thscode": "600519.SH", "last_price": 1405.0, "prev_price": 1400.0,
             "open_price": 1401.0, "high_price": 1410.0, "low_price": 1399.0, "volume": 400, "amount": 560000},
        ]
        with patch.object(service.market_cache, "run_readonly_sql", return_value=rows), \
             patch.object(service, "_market_session", return_value=(live_session, None)), \
             patch.object(service, "_get_live_snapshot", return_value=(batch_snapshot, 1767657600000)), \
             patch.object(service, "_fetch_snapshot_for") as fetch_one:
            result = service.get_stock_research_market(["688005", "600519"], history_ticker="600519")
        fetch_one.assert_not_called()
        self.assertEqual(result["facts"]["600519"]["close"], 1405.0)  # straight from the shared snapshot
        self.assertEqual(result["facts"]["688005"]["close"], 21.0)

    def test_a_freshened_ticker_does_not_revert_when_a_different_ticker_becomes_active(self):
        """Once a ticker has been individually freshened — its own quote
        page, or as the watchlist sidebar's active ticker — that freshness
        must persist in the shared cache, not just for that one render.
        Otherwise the moment a DIFFERENT ticker becomes active, the
        previously-active one's row falls back to whatever the shared
        batch snapshot last had, visibly reverting to a stale price the
        instant you stop looking straight at it — exactly what happened
        clicking 金开新能, then switching to another stock, and watching
        金开新能's price jump back."""
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        service = MarketDataService(Path(directory.name))
        all_rows = {
            "688005": {"ticker": "688005", "thscode": "688005.SH", "name": "容百科技", "trade_date": "2026-01-05",
                       "open": 19.5, "high": 21.0, "low": 19.4, "close": 20.5, "prev_close": 20.0,
                       "volume": 1000, "amount": 2000, "ma5": 20.0, "ma10": 19.5, "ma20": 19.0, "ma50": 18.0, "amount_ma5": 1000},
            "600519": {"ticker": "600519", "thscode": "600519.SH", "name": "贵州茅台", "trade_date": "2026-01-05",
                       "open": 1400.0, "high": 1420.0, "low": 1390.0, "close": 1410.0, "prev_close": 1400.0,
                       "volume": 500, "amount": 700000, "ma5": 1400.0, "ma10": 1390.0, "ma20": 1380.0, "ma50": 1370.0, "amount_ma5": 700000},
        }
        live_session = {"is_live": True, "today": "2026-01-06", "is_trading_day": True, "phase": "morning"}
        stale_batch_snapshot = [
            {"thscode": "688005.SH", "last_price": 20.9, "prev_price": 20.5,
             "open_price": 20.6, "high_price": 21.2, "low_price": 20.4, "volume": 900, "amount": 1900},
            {"thscode": "600519.SH", "last_price": 1403.0, "prev_price": 1400.0,
             "open_price": 1401.0, "high_price": 1410.0, "low_price": 1399.0, "volume": 400, "amount": 560000},
        ]
        fresh_688005 = [{"thscode": "688005.SH", "last_price": 21.9, "prev_price": 20.5,
                          "open_price": 20.6, "high_price": 22.0, "low_price": 20.4, "volume": 1100, "amount": 2400}]
        fresh_600519 = [{"thscode": "600519.SH", "last_price": 1415.0, "prev_price": 1400.0,
                          "open_price": 1401.0, "high_price": 1416.0, "low_price": 1399.0,
                          "volume": 520, "amount": 730000}]
        fresh_by_thscode = {"688005.SH": (fresh_688005, 111), "600519.SH": (fresh_600519, 222)}

        # A fresh (deep-copied, correctly ticker-filtered) row set per call,
        # matching what the real SQL's WHERE s.ticker IN (...) actually
        # does — the earlier version of this test returned every row
        # regardless of which tickers were actually requested, and shared
        # one mutable rows list across both get_stock_research_market()
        # calls, so step 1's own writes back into that same object were
        # masking the real behavior this test is meant to catch. The
        # chart-history query (a different SQL, no "amount_ma5" column) has
        # nothing to do with these rows — an empty result there is fine,
        # get_stock_research_market already swallows that into history=[].
        def sql_rows_for(sql, *args, **kwargs):
            if "amount_ma5" not in sql:
                return []
            return copy.deepcopy([row for ticker, row in all_rows.items() if f"'{ticker}'" in sql])

        with patch.object(service.market_cache, "run_readonly_sql", side_effect=sql_rows_for), \
             patch.object(service, "_market_session", return_value=(live_session, None)), \
             patch.object(service, "_fetch_full_snapshot", return_value=(copy.deepcopy(stale_batch_snapshot), 1767657600000)), \
             patch.object(service, "_fetch_snapshot_for", side_effect=lambda thscodes: fresh_by_thscode[thscodes[0]]):
            # Step 1: opening 688005's own quote page — pure single-stock path.
            result_a = service.get_stock_research_market(["688005"], history_ticker="688005")
            self.assertEqual(result_a["facts"]["688005"]["close"], 21.9)

            # Step 2: switching to 600519 — switchQuoteTicker always awaits
            # THIS (600519's own quote page, single-stock path) before
            # firing the watchlist sidebar's batch reload, so its freshness
            # is merged into the shared cache first too.
            result_switch = service.get_stock_research_market(["600519"], history_ticker="600519")
            self.assertEqual(result_switch["facts"]["600519"]["close"], 1415.0)

            # Step 3: the watchlist sidebar's own batch call, now with
            # 600519 as the active ticker. Neither ticker should fall back
            # to the stale batch snapshot (20.9 / 1403.0) — both should
            # still carry the freshness merged in above.
            result_b = service.get_stock_research_market(["688005", "600519"], history_ticker="600519")
        self.assertEqual(result_b["facts"]["600519"]["close"], 1415.0)
        self.assertEqual(result_b["facts"]["688005"]["close"], 21.9)  # NOT 20.9


def _seed_similar_pattern_data(service):
    """15 synthetic trading days. Reference (000001) has its shape over the
    last 5 days (day11..day15). 000002 matches that shape exactly (scaled
    2x, over the same calendar days) — Pearson correlation is invariant to
    positive affine scaling, so this should score ~100%. 000003 is
    monotonically decreasing (near-opposite shape). 000004 is a byte-for-byte
    copy of 000002's series but flagged ST. 000005 only has 4 days of
    history, short of the 8-day (ref_len 5 + slack 3) window candidates need."""
    dates = ["2026-01-05", "2026-01-06", "2026-01-07", "2026-01-08", "2026-01-09",
             "2026-01-12", "2026-01-13", "2026-01-14", "2026-01-15", "2026-01-16",
             "2026-01-19", "2026-01-20", "2026-01-21", "2026-01-22", "2026-01-23"]
    service.market_cache.upsert_symbols([
        {"thscode": "000001.SZ", "ticker": "000001", "name": "参考股份", "exchange": "SZ", "is_st": False},
        {"thscode": "000002.SZ", "ticker": "000002", "name": "相似股份", "exchange": "SZ", "is_st": False},
        {"thscode": "000003.SZ", "ticker": "000003", "name": "无关股份", "exchange": "SZ", "is_st": False},
        {"thscode": "000004.SZ", "ticker": "000004", "name": "ST排除", "exchange": "SZ", "is_st": True},
        {"thscode": "000005.SZ", "ticker": "000005", "name": "数据不足", "exchange": "SZ", "is_st": False},
    ])
    rows = []
    ref_closes = [10, 10.5, 11, 10.8, 11.5]
    rows += [{"thscode": "000001.SZ", "trade_date": d, "close": c} for d, c in zip(dates[10:15], ref_closes)]
    similar_closes = [25, 24, 23, 20, 21, 22, 21.6, 23]  # last 5 = ref_closes * 2
    rows += [{"thscode": "000002.SZ", "trade_date": d, "close": c} for d, c in zip(dates[7:15], similar_closes)]
    unrelated_closes = [30, 28, 26, 24, 22, 20, 18, 16]
    rows += [{"thscode": "000003.SZ", "trade_date": d, "close": c} for d, c in zip(dates[7:15], unrelated_closes)]
    rows += [{"thscode": "000004.SZ", "trade_date": d, "close": c} for d, c in zip(dates[7:15], similar_closes)]
    rows += [{"thscode": "000005.SZ", "trade_date": d, "close": c} for d, c in zip(dates[11:15], [20, 21, 22, 23])]
    service.market_cache.upsert_daily_bars(rows, source="test")


class FindSimilarPatternsTests(unittest.TestCase):
    def make_service(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        service = MarketDataService(Path(directory.name))
        _seed_similar_pattern_data(service)
        return service

    def test_ranks_the_matching_shape_first_with_near_100_percent_similarity(self):
        service = self.make_service()
        result = service.find_similar_patterns("000001", "2026-01-19", "2026-01-23")
        self.assertEqual(result["ref_len"], 5)
        tickers = [item["ticker"] for item in result["results"]]
        self.assertEqual(tickers[0], "000002")
        self.assertGreaterEqual(result["results"][0]["similarity_pct"], 95)

    def test_excludes_st_stocks_even_with_a_perfect_match(self):
        service = self.make_service()
        result = service.find_similar_patterns("000001", "2026-01-19", "2026-01-23")
        self.assertNotIn("000004", [item["ticker"] for item in result["results"]])

    def test_skips_candidates_with_insufficient_history(self):
        service = self.make_service()
        result = service.find_similar_patterns("000001", "2026-01-19", "2026-01-23")
        self.assertNotIn("000005", [item["ticker"] for item in result["results"]])

    def test_universe_restricts_the_search_to_given_thscodes(self):
        service = self.make_service()
        # Restricting to the unrelated (negatively-correlated) stock alone
        # should come back empty — not fall through to the best global match.
        result = service.find_similar_patterns(
            "000001", "2026-01-19", "2026-01-23", universe_thscodes=["000003.SZ"],
        )
        self.assertEqual(result["results"], [])

    def test_reference_window_too_short_raises(self):
        service = self.make_service()
        with self.assertRaises(ValueError):
            service.find_similar_patterns("000001", "2026-01-22", "2026-01-23")

    def test_reference_window_too_long_raises(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        service = MarketDataService(Path(directory.name))
        service.market_cache.upsert_symbols([
            {"thscode": "000009.SZ", "ticker": "000009", "name": "长区间", "exchange": "SZ", "is_st": False},
        ])
        from datetime import date, timedelta
        start = date(2025, 1, 1)
        rows = [
            {"thscode": "000009.SZ", "trade_date": (start + timedelta(days=i)).isoformat(), "close": 10 + i * 0.1}
            for i in range(95)
        ]
        service.market_cache.upsert_daily_bars(rows, source="test")
        with self.assertRaises(ValueError):
            service.find_similar_patterns("000009", rows[0]["trade_date"], rows[-1]["trade_date"])


if __name__ == "__main__":
    unittest.main()


class RecordsMergeRouteTests(unittest.TestCase):
    """专业看盘's 停止跟踪 endpoint and the day-grouped timeline helpers."""

    @staticmethod
    def form_request(body: str):
        import asyncio
        from unittest.mock import Mock

        from app import main as app_main
        request = Mock()
        request.headers = {"content-type": "application/x-www-form-urlencoded"}
        request.body = Mock(return_value=asyncio.sleep(0, result=f"form_token={app_main.FORM_TOKEN}&{body}".encode()))
        return request

    def test_untrack_archives_with_the_reason_and_reports_errors(self):
        import asyncio
        import json

        from app import main as app_main
        with patch.object(app_main.stock_research_store, "change_status") as change:
            ok = asyncio.run(app_main.quote_untrack_stock("688005", self.form_request("reason=%E8%B5%B0%E5%8A%BF%E8%BD%AC%E5%BC%B1")))
        self.assertEqual(json.loads(ok.body), {"ok": True})
        self.assertEqual(change.call_args.kwargs["status"], "archived")
        self.assertEqual(change.call_args.kwargs["reason"], "走势转弱")
        with patch.object(app_main.stock_research_store, "change_status", side_effect=ValueError("归档时请填写停止跟踪的原因")):
            failed = asyncio.run(app_main.quote_untrack_stock("688005", self.form_request("reason=")))
        self.assertEqual(failed.status_code, 400)
        self.assertIn("原因", json.loads(failed.body)["error"])

    def test_days_read_plan_records_trade_review_and_bare_status_echoes_drop(self):
        from app import main as app_main
        entries = [
            {"date": "2026-01-05", "kind": "review", "time_label": "2026-01-06 20:00"},
            {"date": "2026-01-05", "kind": "trade", "time_label": "2026-01-05 10:40"},
            {"date": "2026-01-05", "kind": "intraday", "time_label": "2026-01-05 14:00", "source_type": "manual", "has_own_content": True},
            {"date": "2026-01-05", "kind": "intraday", "time_label": "2026-01-05 09:40", "source_type": "manual", "has_own_content": True},
            {"date": "2026-01-05", "kind": "intraday", "time_label": "2026-01-05 11:00", "source_type": "watch_status", "has_own_content": False},
            {"date": "2026-01-05", "kind": "intraday", "time_label": "2026-01-05 10:41", "source_type": "watch_status", "has_own_content": False,
             "formal_execution": {"side_label": "买入"}},
            {"date": "2026-01-05", "kind": "plan", "time_label": "2026-01-04 21:00"},
            {"date": "2026-01-06", "kind": "intraday", "time_label": "2026-01-06 10:00", "source_type": "manual", "has_own_content": True},
        ]
        days = app_main.group_timeline_by_day(app_main.drop_empty_status_entries(entries), newest_first=True)
        self.assertEqual([day["date"] for day in days], ["2026-01-06", "2026-01-05"])
        self.assertEqual(
            [(item["kind"], item["time_label"][11:]) for item in days[1]["items"]],
            [("plan", "21:00"), ("intraday", "09:40"), ("intraday", "10:41"), ("intraday", "14:00"),
             ("trade", "10:40"), ("review", "20:00")],
        )


class TimelineLabelTests(unittest.TestCase):
    def test_plan_status_is_chinese_and_trade_and_review_carry_no_raw_codes(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        database = Path(directory.name) / "research.duckdb"
        plans = DailyPlanStore(database)
        portfolio = PortfolioStore(database)
        store = StockResearchStore(database)
        store.add_stock(ticker="688005", stock_name="容百科技", thscode="688005.SH", theme="",
                        followed_date="2026-01-02", initial_thesis="", start_reason="观察")
        item_id = plans.add_watchlist_item(trade_date="2026-01-05", thscode="688005.SH", ticker="688005", name="容百科技",
                                           theme="", rationale="", trigger_condition="", invalidation_condition="",
                                           planned_action="观察")
        plans.update_watch_status(trade_date="2026-01-05", item_id=item_id, status="abandoned")
        portfolio.add_execution(account_id="main", trade_date="2026-01-05", occurred_time="10:40", side="buy",
                                ticker="688005", stock_name="容百科技", quantity=100, price="20", other_fee=0)
        timeline = store.get_timeline("688005")
        plan = next(item for item in timeline if item["kind"] == "plan")
        trade = next(item for item in timeline if item["kind"] == "trade")
        self.assertEqual(plan["title"], "计划观察 · 已放弃")
        self.assertEqual(trade["detail"], "")
