from __future__ import annotations

import tempfile
import unittest
import asyncio
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo
from urllib.parse import urlencode
from unittest.mock import patch

from fastapi import Request

from app import main as app_main
from app.services.plan_store import DailyPlanStore
from app.services.portfolio_store import PortfolioStore
from app.services.stock_research_store import StockResearchStore


SHANGHAI = ZoneInfo("Asia/Shanghai")


class PortfolioStoreTests(unittest.TestCase):
    def make_store(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        return PortfolioStore(Path(directory.name) / "portfolio.duckdb")

    def test_statement_fee_examples_match_to_cent(self):
        store = self.make_store()
        buy = store.calculate_fees(account_id="main", side="buy", ticker="002440", quantity=800, price="13.110")
        self.assertEqual((buy["gross_amount"], buy["total_fee"], buy["cash_effect"]), (10488.0, 0.9, -10488.9))
        sell = store.calculate_fees(account_id="main", side="sell", ticker="603039", quantity=800, price="47.330")
        self.assertEqual((sell["composite_fee"], sell["stamp_duty"], sell["transfer_fee"]), (3.23, 18.93, 0.38))
        self.assertEqual((sell["total_fee"], sell["cash_effect"]), (22.54, 37841.46))

    def test_moving_average_cost_and_realized_profit(self):
        store = self.make_store()
        store.add_opening_position(account_id="main", as_of_date="2026-01-01", ticker="603039", stock_name="泛微网络",
                                   quantity=800, available_quantity=800, unit_cost="40", note="")
        store.add_execution(account_id="main", trade_date="2026-01-02", occurred_time="10:30", side="sell", ticker="603039",
                            stock_name="泛微网络", quantity=800, price="47.330", other_fee=0)
        view = store.get_portfolio()
        self.assertEqual(view["position_count"], 0)
        self.assertEqual(view["realized_pnl"], 5841.46)
        self.assertEqual(view["total_fees"], 22.54)

    def test_reversal_preserves_trade_and_removes_effect(self):
        store = self.make_store()
        execution_id = store.add_execution(account_id="main", trade_date="2026-01-02", occurred_time="10:30", side="buy",
                                           ticker="002440", stock_name="闰土股份", quantity=800, price="13.110", other_fee=0)
        store.reverse_execution(execution_id, "录入错误")
        view = store.get_portfolio()
        self.assertEqual(view["position_count"], 0)
        self.assertEqual(view["trade_count"], 0)
        self.assertEqual(view["trades"][0]["status"], "reversed")
        self.assertEqual(view["trades"][0]["reversal_reason"], "录入错误")

    def test_ledger_date_filter_is_inclusive_without_changing_account_totals(self):
        store = self.make_store()
        store.add_execution(
            account_id="main", trade_date="2026-01-15", occurred_time="10:00",
            side="buy", ticker="002440", stock_name="闰土股份", quantity=100,
            price="10", other_fee=0,
        )
        store.add_execution(
            account_id="main", trade_date="2026-02-01", occurred_time="10:00",
            side="buy", ticker="600001", stock_name="二月样本", quantity=100,
            price="12", other_fee=0,
        )

        view = app_main.filter_portfolio_ledger(
            store.get_portfolio(), "2026-02-01", "2026-02-01",
        )

        self.assertEqual(view["trade_count"], 2)
        self.assertEqual([item["ticker"] for item in view["trades"]], ["600001"])
        self.assertEqual((view["ledger_filter"]["result_count"], view["ledger_filter"]["total_count"]), (1, 2))
        self.assertTrue(view["ledger_filter"]["is_active"])

    def test_ledger_stock_query_matches_ticker_or_name_case_insensitively(self):
        store = self.make_store()
        store.add_execution(
            account_id="main", trade_date="2026-01-15", occurred_time="10:00",
            side="buy", ticker="002440", stock_name="闰土股份", quantity=100,
            price="10", other_fee=0,
        )
        store.add_execution(
            account_id="main", trade_date="2026-02-01", occurred_time="10:00",
            side="buy", ticker="600001", stock_name="二月样本", quantity=100,
            price="12", other_fee=0,
        )

        by_name = app_main.filter_portfolio_ledger(store.get_portfolio(), None, None, "闰土")
        self.assertEqual([item["ticker"] for item in by_name["trades"]], ["002440"])
        self.assertTrue(by_name["ledger_filter"]["is_active"])

        by_ticker_case_insensitive = app_main.filter_portfolio_ledger(store.get_portfolio(), None, None, "60000")
        self.assertEqual([item["ticker"] for item in by_ticker_case_insensitive["trades"]], ["600001"])

        combined_with_date = app_main.filter_portfolio_ledger(
            store.get_portfolio(), "2026-02-01", "2026-02-01", "闰土",
        )
        self.assertEqual(combined_with_date["trades"], [])

    def test_invalid_ledger_date_range_falls_back_to_all_rows_with_error(self):
        store = self.make_store()
        store.add_execution(
            account_id="main", trade_date="2026-01-15", occurred_time="10:00",
            side="buy", ticker="002440", stock_name="闰土股份", quantity=100,
            price="10", other_fee=0,
        )

        view = app_main.filter_portfolio_ledger(
            store.get_portfolio(), "2026-02-01", "2026-01-01",
        )

        self.assertEqual(len(view["trades"]), 1)
        self.assertEqual(view["ledger_filter"]["error"], "开始日期不能晚于结束日期")
        self.assertFalse(view["ledger_filter"]["is_active"])

    def test_traded_tickers_sorts_by_most_recent_buy_not_most_recent_trade(self):
        store = self.make_store()
        # 002440's most recent ACTIVITY is a sell on 02-01, later than
        # 600001's only buy on 01-20 — but 002440's most recent BUY (01-05)
        # is still earlier than 600001's buy, so 600001 should sort first.
        store.add_execution(account_id="main", trade_date="2026-01-05", occurred_time="10:00",
                             side="buy", ticker="002440", stock_name="闰土股份", quantity=200, price="10", other_fee=0)
        store.add_execution(account_id="main", trade_date="2026-01-20", occurred_time="10:00",
                             side="buy", ticker="600001", stock_name="一月样本", quantity=100, price="10", other_fee=0)
        store.add_execution(account_id="main", trade_date="2026-02-01", occurred_time="10:00",
                             side="sell", ticker="002440", stock_name="闰土股份", quantity=100, price="12", other_fee=0)

        items = store.get_traded_tickers()

        self.assertEqual([item["ticker"] for item in items], ["600001", "002440"])
        self.assertEqual(items[0]["last_buy_date"], "2026-01-20")
        self.assertEqual(items[1]["last_buy_date"], "2026-01-05")

    def test_traded_tickers_breaks_same_day_ties_by_actual_time_not_ticker(self):
        # Regression: sorting on last_buy_date (a plain date string) left
        # same-day ties to Python's stable sort, which silently fell back to
        # whatever order the tickers arrived in from get_portfolio (itself
        # sorted alphabetically by ticker) -- i.e. a stock bought at 14:47
        # could still sort BEHIND one bought at 09:42 the same day, purely
        # because its ticker string sorts earlier. Tickers chosen here so
        # alphabetical order is the exact reverse of the real buy order.
        store = self.make_store()
        store.add_execution(account_id="main", trade_date="2026-08-21", occurred_time="09:42",
                             side="buy", ticker="300001", stock_name="早上买的", quantity=100, price="10", other_fee=0)
        store.add_execution(account_id="main", trade_date="2026-08-21", occurred_time="14:12",
                             side="buy", ticker="603618", stock_name="下午买的", quantity=100, price="10", other_fee=0)
        store.add_execution(account_id="main", trade_date="2026-08-21", occurred_time="14:47",
                             side="buy", ticker="688111", stock_name="最后买的", quantity=100, price="10", other_fee=0)

        items = store.get_traded_tickers()

        self.assertEqual([item["ticker"] for item in items], ["688111", "603618", "300001"])

    def test_traded_tickers_uses_the_latest_of_multiple_buys(self):
        store = self.make_store()
        store.add_execution(account_id="main", trade_date="2026-01-05", occurred_time="10:00",
                             side="buy", ticker="002440", stock_name="闰土股份", quantity=200, price="10", other_fee=0)
        store.add_execution(account_id="main", trade_date="2026-02-01", occurred_time="10:00",
                             side="sell", ticker="002440", stock_name="闰土股份", quantity=200, price="12", other_fee=0)
        store.add_execution(account_id="main", trade_date="2026-03-10", occurred_time="10:00",
                             side="buy", ticker="002440", stock_name="闰土股份", quantity=100, price="11", other_fee=0)

        items = store.get_traded_tickers()

        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["last_buy_date"], "2026-03-10")

    def test_traded_tickers_excludes_a_ticker_only_ever_sold_through_the_app(self):
        # Same opening-position-then-sell-only scenario as
        # test_moving_average_cost_and_realized_profit — that ticker was
        # never itself bought THROUGH THE APP (only carried in via an
        # opening-position baseline), so a "曾经买入过" list shouldn't claim
        # it was ever bought.
        store = self.make_store()
        store.add_opening_position(account_id="main", as_of_date="2026-01-01", ticker="603039", stock_name="泛微网络",
                                   quantity=800, available_quantity=800, unit_cost="40", note="")
        store.add_execution(account_id="main", trade_date="2026-01-02", occurred_time="10:30", side="sell", ticker="603039",
                            stock_name="泛微网络", quantity=800, price="47.330", other_fee=0)

        items = store.get_traded_tickers()

        self.assertEqual(items, [])

    def test_replacing_opening_position_rebases_current_quantity(self):
        store = self.make_store()
        store.add_opening_position(account_id="main", as_of_date="2026-01-01", ticker="603988", stock_name="中电电机",
                                   quantity=300, available_quantity=300, unit_cost="20", note="")
        store.add_execution(account_id="main", trade_date="2026-01-02", occurred_time="10:30", side="sell", ticker="603988",
                            stock_name="中电电机", quantity=300, price="23", other_fee=0)
        self.assertEqual(store.get_portfolio()["position_count"], 0)
        store.add_opening_position(account_id="main", as_of_date="2026-01-02", ticker="603988", stock_name="中电电机",
                                   quantity=800, available_quantity=800, unit_cost="22", note="broker reset")
        position = store.get_portfolio()["positions"][0]
        self.assertEqual((position["quantity"], position["available_quantity"]), (800, 800))
        self.assertEqual(store.get_portfolio()["trades"][0]["position_effect"], "superseded_by_opening")

    def test_trade_day_summary_groups_multiple_executions_by_stock(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        database = Path(directory.name) / "shared.duckdb"
        plans = DailyPlanStore(database)
        store = PortfolioStore(database)
        store.add_opening_position(account_id="main", as_of_date="2026-01-01", ticker="603988", stock_name="中电电机",
                                   quantity=800, available_quantity=800, unit_cost="20", note="")
        store.add_execution(account_id="main", trade_date="2026-01-02", occurred_time="10:00", side="sell", ticker="603988",
                            stock_name="中电电机", quantity=300, price="23", other_fee=0)
        store.add_execution(account_id="main", trade_date="2026-01-02", occurred_time="14:00", side="sell", ticker="603988",
                            stock_name="中电电机", quantity=200, price="24", other_fee=0)
        summary = store.get_trade_day_summary("2026-01-02")
        self.assertEqual((summary["execution_count"], summary["stock_count"], summary["sell_count"]), (2, 1, 2))
        self.assertEqual(summary["items"][0]["sell_quantity"], 500)
        self.assertAlmostEqual(summary["items"][0]["sell_vwap"], 23.4)
        self.assertEqual(summary["items"][0]["plan_scope"], "unplanned")

    def test_stock_review_draft_and_completion_validation(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        store = DailyPlanStore(Path(directory.name) / "plans.duckdb")
        store.save_stock_review(trade_date="2026-01-02", ticker="603988", stock_name="中电电机",
                                review_status="draft", tags="早卖，犹豫，早卖")
        draft = store.get_stock_reviews("2026-01-02")["603988"]
        self.assertEqual((draft["status"], draft["tags"]), ("draft", "早卖、犹豫"))
        with self.assertRaisesRegex(ValueError, "操作评级、计划执行和核心教训"):
            store.save_stock_review(trade_date="2026-01-02", ticker="603988", stock_name="中电电机",
                                    review_status="completed")
        store.save_stock_review(trade_date="2026-01-02", ticker="603988", stock_name="中电电机",
                                review_status="completed", process_grade="B", plan_adherence="planned", lesson="卖点偏早")
        self.assertTrue(store.get_stock_reviews("2026-01-02")["603988"]["is_completed"])

    def test_daily_trade_review_partial_renders_stock_form(self):
        template = app_main.templates.get_template("partials/daily_trade_reviews.html")
        item = {
            "ticker": "603988", "stock_name": "中电电机", "market": "沪市", "action_label": "卖出",
            "plan_scope": "unplanned", "plan_scope_label": "计划外", "execution_count": 1,
            "buy_count": 0, "sell_count": 1, "buy_vwap": None, "sell_vwap": 23.76,
            "fees": 4.24, "realized_pnl": 235.16, "realized_pnl_pct": 3.41, "current_position": None,
            "executions": [{"occurred_time": "13:31", "side": "sell", "side_label": "卖出",
                            "quantity": 300, "price": 23.76, "gross_amount": 7128.0, "total_fee": 4.24,
                            "plan_scope": "unplanned", "plan_scope_label": "计划外",
                            "rationale": "按计划退出", "linked_note": ""}],
            "review": {"status": "pending", "status_label": "待复盘", "is_completed": False,
                       "process_grade": "", "plan_adherence": "", "entry_assessment": "",
                       "exit_assessment": "", "risk_assessment": "", "did_well": "",
                       "needs_improvement": "", "lesson": "", "tags": "", "updated_time": None},
        }
        html = template.render(
            trade_review={"trade_date": "2026-08-11", "stock_count": 1, "execution_count": 1,
                          "buy_count": 0, "sell_count": 1, "total_fees": 4.24,
                          "realized_pnl": 235.16, "completed_count": 0, "all_completed": False,
                          "items": [item]},
            archive={"is_future": False, "is_review_available": False}, form_token="token",
            stock_review_message=None, stock_review_error=None, open_ticker="603988",
        )
        self.assertIn("当日成交与个股复盘", html)
        self.assertIn("中电电机", html)
        self.assertIn("收盘后才能完成个股复盘", html)
        self.assertIn("data-privacy-toggle", html)
        self.assertIn("<form", html)

    def test_same_day_buy_cannot_be_sold_under_t_plus_one(self):
        store = self.make_store()
        today = datetime.now(SHANGHAI).strftime("%Y-%m-%d")
        store.add_execution(account_id="main", trade_date=today, occurred_time="10:00", side="buy", ticker="002440",
                            stock_name="闰土股份", quantity=800, price="13.110", other_fee=0)
        with self.assertRaisesRegex(ValueError, "T\+1"):
            store.add_execution(account_id="main", trade_date=today, occurred_time="14:00", side="sell", ticker="002440",
                                stock_name="闰土股份", quantity=800, price="13.500", other_fee=0)

    def test_opening_route_does_not_forward_form_token_to_store(self):
        store = self.make_store()
        research = StockResearchStore(store.path)
        data = {"form_token": "test-token", "account_id": "main", "as_of_date": "2026-08-10",
                "ticker": "002440", "stock_name": "闰土股份", "quantity": "800",
                "available_quantity": "800", "unit_cost": "13.11", "note": "existing"}
        body = urlencode(data).encode()
        delivered = False

        async def receive():
            nonlocal delivered
            if delivered:
                return {"type": "http.request", "body": b"", "more_body": False}
            delivered = True
            return {"type": "http.request", "body": body, "more_body": False}

        request = Request({"type": "http", "http_version": "1.1", "method": "POST", "scheme": "http",
                           "path": "/portfolio/openings", "raw_path": b"/portfolio/openings", "query_string": b"",
                           "root_path": "", "server": ("127.0.0.1", 8765), "client": ("127.0.0.1", 12345),
                           "headers": [(b"content-type", b"application/x-www-form-urlencoded")], "app": app_main.app}, receive)
        with patch.object(app_main, "portfolio_store", store), \
             patch.object(app_main, "stock_research_store", research), \
             patch.object(app_main, "FORM_TOKEN", "test-token"):
            response = asyncio.run(app_main.create_opening_position(request))
        self.assertEqual(response.status_code, 303)
        self.assertEqual(store.get_portfolio()["positions"][0]["ticker"], "002440")

    def test_today_sell_updates_position_and_intraday_record(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        database = Path(directory.name) / "shared.duckdb"
        portfolio = PortfolioStore(database)
        plans = DailyPlanStore(database)
        research = StockResearchStore(database)
        today = datetime.now(SHANGHAI).strftime("%Y-%m-%d")
        portfolio.add_opening_position(account_id="main", as_of_date=today, ticker="603988", stock_name="中电电机",
                                       quantity=300, available_quantity=300, unit_cost="22.962", note="")
        data = {"form_token": "test-token", "trade_date": today, "ticker": "603988", "stock_name": "中电电机",
                "occurred_time": "14:30", "quantity": "100", "price": "23.500", "rationale": "按计划减仓"}
        body = urlencode(data).encode()
        delivered = False

        async def receive():
            nonlocal delivered
            if delivered:
                return {"type": "http.request", "body": b"", "more_body": False}
            delivered = True
            return {"type": "http.request", "body": body, "more_body": False}

        request = Request({"type": "http", "http_version": "1.1", "method": "POST", "scheme": "http",
                           "path": "/today/holdings/sell", "raw_path": b"/today/holdings/sell", "query_string": b"",
                           "root_path": "", "server": ("127.0.0.1", 8765), "client": ("127.0.0.1", 12345),
                           "headers": [(b"content-type", b"application/x-www-form-urlencoded"), (b"hx-request", b"true")],
                           "app": app_main.app}, receive)
        with patch.object(app_main, "portfolio_store", portfolio), patch.object(app_main, "plan_store", plans), \
             patch.object(app_main, "stock_research_store", research), \
             patch.object(app_main, "FORM_TOKEN", "test-token"):
            response = asyncio.run(app_main.register_today_holding_sell(request))
        self.assertEqual(portfolio.get_portfolio()["positions"][0]["quantity"], 200)
        event = plans.get_intraday_view(today)["events"][0]
        self.assertEqual((event["action"], event["price"]), ("卖出", 23.5))
        self.assertEqual(response.headers.get("HX-Trigger"), "intradayChanged")


class UsStockTradeTests(unittest.TestCase):
    def make_store(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        return PortfolioStore(Path(directory.name) / "portfolio.duckdb")

    def test_add_us_stock_trade_tracks_average_cost_including_commission(self):
        store = self.make_store()
        store.add_us_stock_trade(trade_date="2026-09-01", side="buy", ticker="aapl", stock_name="Apple Inc.",
                                 quantity=10, price=220.50, commission=1.50, rationale="首次建仓")
        positions = store.get_us_stock_positions()
        self.assertEqual(len(positions), 1)
        position = positions[0]
        # Ticker uppercased regardless of how it was typed, and average cost
        # folds the buy-side commission in (2205 + 1.5) / 10.
        self.assertEqual(position["ticker"], "AAPL")
        self.assertEqual(position["quantity"], 10)
        self.assertEqual(position["average_cost"], 220.65)
        self.assertEqual(position["cost_amount"], 2206.5)

    def test_sell_more_than_held_is_rejected(self):
        store = self.make_store()
        store.add_us_stock_trade(trade_date="2026-09-01", side="buy", ticker="AAPL", stock_name="Apple Inc.",
                                 quantity=10, price=220, commission=0)
        with self.assertRaises(ValueError):
            store.add_us_stock_trade(trade_date="2026-09-02", side="sell", ticker="AAPL", stock_name="Apple Inc.",
                                     quantity=11, price=230, commission=0)

    def test_reverse_us_stock_trade_removes_effect_but_keeps_row(self):
        store = self.make_store()
        trade_id = store.add_us_stock_trade(trade_date="2026-09-01", side="buy", ticker="AAPL",
                                            stock_name="Apple Inc.", quantity=10, price=220, commission=0)
        store.reverse_us_stock_trade(trade_id, "录入错误")
        self.assertEqual(store.get_us_stock_positions(), [])
        trades = store.get_us_stock_trades()
        self.assertEqual(len(trades), 1)
        self.assertEqual(trades[0]["status"], "reversed")
        self.assertEqual(trades[0]["reversal_reason"], "录入错误")

    def test_episode_pnl_matches_sum_of_each_sells_own_realized_pnl(self):
        # Regression test for a real bug: episode pnl used to be re-derived
        # from episode_buy_cost/episode_buy_qty (which excludes buy-side
        # commission), overstating pnl. It must instead equal the sum of
        # each sell's own precomputed realized_pnl (which nets commission on
        # both sides via the running average-cost replay).
        store = self.make_store()
        store.add_us_stock_trade(trade_date="2026-09-01", side="buy", ticker="AAPL", stock_name="Apple Inc.",
                                 quantity=10, price=150, commission=1)
        store.add_us_stock_trade(trade_date="2026-09-02", side="sell", ticker="AAPL", stock_name="Apple Inc.",
                                 quantity=4, price=160, commission=1)
        store.add_us_stock_trade(trade_date="2026-09-03", side="sell", ticker="AAPL", stock_name="Apple Inc.",
                                 quantity=6, price=170, commission=1)
        trades = store.get_us_stock_trades()
        sell_pnls = [t["realized_pnl"] for t in trades if t["side"] == "sell"]
        expected_total = round(sum(sell_pnls), 2)
        self.assertEqual(expected_total, 157.0)
        episodes = store.get_us_stock_episodes()
        self.assertEqual(episodes["open_count"], 0)
        self.assertEqual(len(episodes["completed"]), 1)
        self.assertEqual(episodes["completed"][0]["pnl"], expected_total)

    def test_day_summary_groups_by_ticker_with_realized_pnl(self):
        store = self.make_store()
        store.add_us_stock_trade(trade_date="2026-09-01", side="buy", ticker="AAPL", stock_name="Apple Inc.",
                                 quantity=10, price=220, commission=1)
        store.add_us_stock_trade(trade_date="2026-09-05", side="sell", ticker="AAPL", stock_name="Apple Inc.",
                                 quantity=10, price=230, commission=1)
        summary = store.get_us_stock_day_summary("2026-09-05")
        self.assertEqual(summary["stock_count"], 1)
        item = summary["items"][0]
        self.assertEqual(item["market"], "US")
        self.assertEqual(item["ticker"], "AAPL")
        self.assertEqual(item["sell_count"], 1)
        self.assertIsNotNone(item["realized_pnl"])
        self.assertEqual(item["executions"][0]["side_label"], "卖出")


class UsStockReviewTests(unittest.TestCase):
    def test_save_stock_review_accepts_us_ticker_without_digit_stripping(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        plans = DailyPlanStore(Path(directory.name) / "shared.duckdb")
        plans.save_stock_review(
            trade_date="2026-09-01", ticker="aapl", stock_name="Apple Inc.", review_status="completed",
            process_grade="a", plan_adherence="planned", lesson="按计划分批止盈", market="US",
        )
        reviews = plans.get_stock_reviews("2026-09-01")
        self.assertIn("AAPL", reviews)
        self.assertEqual(reviews["AAPL"]["status"], "completed")

    def test_save_stock_review_still_rejects_short_cn_ticker(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        plans = DailyPlanStore(Path(directory.name) / "shared.duckdb")
        with self.assertRaises(ValueError):
            plans.save_stock_review(
                trade_date="2026-09-01", ticker="600", stock_name="示例", review_status="draft",
            )

    def test_monthly_pdf_context_builds_us_ticker_card_with_folded_review(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        database = Path(directory.name) / "shared.duckdb"
        portfolio = PortfolioStore(database)
        plans = DailyPlanStore(database)
        plans.update_feature_setting(feature_key="us_stock_strategy", enabled=True)
        portfolio.add_us_stock_trade(trade_date="2026-09-05", side="buy", ticker="AAPL",
                                     stock_name="Apple Inc.", quantity=10, price=220, commission=1,
                                     rationale="首次建仓")
        portfolio.add_us_stock_trade(trade_date="2026-09-10", side="sell", ticker="AAPL",
                                     stock_name="Apple Inc.", quantity=10, price=230, commission=1,
                                     rationale="止盈")
        plans.save_stock_review(
            trade_date="2026-09-10", ticker="AAPL", stock_name="Apple Inc.", review_status="completed",
            process_grade="A", plan_adherence="planned", lesson="按计划止盈", did_well="没有贪心",
            market="US",
        )
        with patch.object(app_main, "portfolio_store", portfolio), patch.object(app_main, "plan_store", plans):
            context = app_main.build_monthly_review_context("2026-09")
        us_by_ticker = context["stats"]["us_stats"]["by_ticker"]
        self.assertEqual(len(us_by_ticker), 1)
        group = us_by_ticker[0]
        self.assertEqual(group["ticker"], "AAPL")
        entries = group["timeline_entries"]
        # Exactly one trade fell on 09-10 (the sell), so its same-day review
        # folds directly onto that trade entry instead of appearing as its
        # own separate row.
        sell_entry = next(e for e in entries if e["date"] == "2026-09-10")
        self.assertEqual(sell_entry["kind"], "trade")
        self.assertIsNotNone(sell_entry["review"])
        self.assertEqual(sell_entry["review"]["content"], "按计划止盈")
        self.assertFalse(any(e["kind"] == "review" for e in entries))
        self.assertEqual(context["lesson_count"], 1)


if __name__ == "__main__":
    unittest.main()
