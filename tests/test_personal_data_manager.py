from __future__ import annotations

import tempfile
import unittest
import asyncio
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo
from urllib.parse import urlencode
from unittest.mock import Mock, patch

import duckdb
from fastapi import Request

from app import main as app_main
from app.services.chart_annotation_store import ChartAnnotationStore
from app.services.emotion_store import EmotionStore
from app.services.favorites_store import FavoritesStore
from app.services.personal_data_manager import PersonalDataManager
from app.services.plan_store import DailyPlanStore
from app.services.portfolio_store import PortfolioStore
from app.services.stock_research_store import StockResearchStore


SHANGHAI = ZoneInfo("Asia/Shanghai")


class PersonalDataManagerTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.database = self.root / "data.duckdb"
        self.backups = self.root / "backups"
        self.emotion = EmotionStore(self.database)
        self.plans = DailyPlanStore(self.database)
        self.portfolio = PortfolioStore(self.database)
        self.research = StockResearchStore(self.database)
        self.favorites = FavoritesStore(self.database)
        self.trendlines = ChartAnnotationStore(self.database)
        self.manager = PersonalDataManager(self.database, self.backups)
        self._seed()

    def _seed(self):
        # known_market_holidays stands in for "non-personal data that still
        # lives in this same file" (the closing snapshot used to be the
        # example here, until it moved to the shared market-cache — see
        # PROJECT_GUIDE.md §13 — so it's no longer in market-emotion.duckdb
        # at all, and reset() never had it in its allowlist to begin with).
        self.emotion.sync_known_holidays(
            [{"date": "2026-10-01", "name": "国庆节"}],
            synced_at=datetime(2026, 8, 11, 15, 20, tzinfo=SHANGHAI),
        )
        self.plans.save_plan(
            trade_date="2026-08-12", review_date="2026-08-11", market_view="震荡",
            position_limit_pct=30, focus_themes="机器人", strategy_note="等待确认",
            risk_note="控制仓位", status="published",
        )
        self.plans.add_watchlist_item(
            trade_date="2026-08-12", thscode="002440.SZ", ticker="002440", name="闰土股份",
            theme="化工", rationale="观察", trigger_condition="放量",
            invalidation_condition="跌破支撑", planned_action="观察",
        )
        self.portfolio.add_opening_position(
            account_id="main", as_of_date="2026-08-11", ticker="002440",
            stock_name="闰土股份", quantity=300, available_quantity=300,
            unit_cost="10", note="test",
        )
        self.research.ensure_stock(
            ticker="002440", stock_name="闰土股份", followed_date="2026-08-11",
            start_reason="test",
        )
        # A pre-merge 每日观察 row: the table stays in the 个股跟踪 reset group.
        with duckdb.connect(str(self.database)) as connection:
            connection.execute(
                """INSERT INTO stock_daily_observations VALUES
                   ('o1', '002440', '2026-08-11', 'unchanged', '继续观察', '放量', '回落', '化工', now(), now())"""
            )
        self.favorites.toggle("002440", "闰土股份", "002440.SZ")
        self.favorites.record_view("002440", "闰土股份", "002440.SZ")
        self.trendlines.add("002440", "2026-08-11", 10.0, "2026-08-12", 11.0, kind="trend")

    def _known_holiday_count(self):
        with duckdb.connect(str(self.database), read_only=True) as connection:
            return connection.execute("SELECT COUNT(*) FROM known_market_holidays").fetchone()[0]

    def _table_count(self, table):
        with duckdb.connect(str(self.database), read_only=True) as connection:
            return connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]

    def test_recoverable_reset_preserves_market_data_and_can_restore_personal_data(self):
        before = self.manager.status()
        self.assertGreater(before["record_count"], 0)
        self.assertTrue(self.favorites.is_favorite("002440"))

        result = self.manager.reset("restart")

        self.assertGreater(result["cleared_records"], 0)
        self.assertTrue((self.backups / result["recovery_filename"]).exists())
        self.assertEqual(self._known_holiday_count(), 1)
        self.assertEqual(self.manager.status()["record_count"], 0)
        self.assertEqual(PortfolioStore(self.database).get_settings()["broker_name"], "待配置")
        self.assertEqual(PortfolioStore(self.database).get_portfolio()["position_count"], 0)
        self.assertFalse(DailyPlanStore(self.database).get_feature_settings()["two_to_three_enabled"])
        self.assertFalse(DailyPlanStore(self.database).get_feature_settings()["vcp_enabled"])
        self.assertFalse(DailyPlanStore(self.database).get_feature_settings()["new_high_low_enabled"])
        self.assertFalse(DailyPlanStore(self.database).get_feature_settings()["volume_surge_enabled"])
        self.assertFalse(DailyPlanStore(self.database).get_feature_settings()["ma_bullish_turn_enabled"])
        self.assertFalse(DailyPlanStore(self.database).get_feature_settings()["macd_golden_cross_enabled"])
        self.assertFalse(DailyPlanStore(self.database).get_feature_settings()["relative_strength_enabled"])
        self.assertFalse(DailyPlanStore(self.database).get_feature_settings()["volume_shrink_pullback_enabled"])
        self.assertFalse(DailyPlanStore(self.database).get_feature_settings()["us_stock_enabled"])
        self.assertFalse(self.favorites.is_favorite("002440"))
        self.assertEqual(self.favorites.list_recent(), [])
        self.assertEqual(self.trendlines.list_for_ticker("002440"), [])
        reminders = DailyPlanStore(self.database).get_discipline_reminders()
        self.assertEqual(reminders["callout_headline"], "没有机会，空仓就是最好的交易")
        with self.assertRaisesRegex(ValueError, "请先在系统设置"):
            PortfolioStore(self.database).calculate_fees(
                account_id="main", side="buy", ticker="002440", quantity=100, price="10",
            )

        DailyPlanStore(self.database).save_plan(
            trade_date="2026-08-13", review_date="2026-08-12", market_view="震荡",
            position_limit_pct=10, focus_themes="", strategy_note="new", risk_note="",
            status="draft",
        )
        restored = self.manager.restore_latest()

        self.assertGreater(restored["restored_records"], 0)
        self.assertTrue(DailyPlanStore(self.database).get_daily_plan("2026-08-12")["plan_saved"])
        self.assertFalse(DailyPlanStore(self.database).get_daily_plan("2026-08-13")["plan_saved"])
        self.assertEqual(PortfolioStore(self.database).get_portfolio()["position_count"], 1)
        self.assertEqual(self._known_holiday_count(), 1)
        self.assertTrue(self.favorites.is_favorite("002440"))
        self.assertEqual(len(self.trendlines.list_for_ticker("002440")), 1)

    def test_transfer_reset_removes_database_backups_but_preserves_market_data(self):
        self.manager._checkpoint_and_copy()
        extra = self.backups / "manual-test-baseline.duckdb"
        with duckdb.connect(str(extra)) as connection:
            connection.execute("CREATE TABLE marker(value INTEGER)")

        result = self.manager.reset("transfer")

        self.assertGreaterEqual(result["removed_backups"], 2)
        self.assertEqual(list(self.backups.glob("*.duckdb")), [])
        self.assertEqual(self.manager.status()["record_count"], 0)
        self.assertEqual(self._known_holiday_count(), 1)
        self.assertFalse(self.favorites.is_favorite("002440"))
        self.assertEqual(self.favorites.list_recent(), [])
        self.assertEqual(self.trendlines.list_for_ticker("002440"), [])

    def test_reset_route_rejects_incorrect_confirmation_phrase(self):
        data = {
            "form_token": "test-token", "reset_mode": "restart",
            "confirm_reset": "yes", "confirmation_phrase": "确认",
        }
        body = urlencode(data).encode()
        delivered = False

        async def receive():
            nonlocal delivered
            if delivered:
                return {"type": "http.request", "body": b"", "more_body": False}
            delivered = True
            return {"type": "http.request", "body": body, "more_body": False}

        request = Request({
            "type": "http", "http_version": "1.1", "method": "POST", "scheme": "http",
            "path": "/settings/personal-data/reset", "raw_path": b"/settings/personal-data/reset",
            "query_string": b"", "root_path": "", "server": ("127.0.0.1", 8765),
            "client": ("127.0.0.1", 12345),
            "headers": [(b"content-type", b"application/x-www-form-urlencoded")],
            "app": app_main.app,
        }, receive)
        manager = Mock()
        with patch.object(app_main, "personal_data_manager", manager), patch.object(
            app_main, "FORM_TOKEN", "test-token",
        ):
            response = asyncio.run(app_main.settings_reset_personal_data(request))

        manager.reset.assert_not_called()
        self.assertEqual(response.status_code, 303)
        self.assertIn("personal_data_error", response.headers["location"])


if __name__ == "__main__":
    unittest.main()
