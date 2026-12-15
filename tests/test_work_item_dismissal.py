from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import duckdb

from app.services.personal_data_manager import PersonalDataManager
from app.services.plan_store import DailyPlanStore


class DismissedWorkItemStoreTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.database = Path(self.directory.name) / "data.duckdb"
        self.plans = DailyPlanStore(self.database)

    def test_dismiss_is_idempotent_validated_and_restorable(self):
        self.assertEqual(self.plans.dismiss_work_items(["review:2026-11-20", "plan:2026-11-23", "review:2026-11-20"]), 2)
        self.plans.dismiss_work_items(["review:2026-11-20"])  # again: no error, no duplicate
        self.assertEqual(self.plans.get_dismissed_work_item_keys(), {"review:2026-11-20", "plan:2026-11-23"})
        for bad in (["bogus:2026-11-20"], ["review:20261120"], [""]):
            with self.assertRaises(ValueError):
                self.plans.dismiss_work_items(bad)
        self.assertEqual(self.plans.restore_dismissed_work_items(), 2)
        self.assertEqual(self.plans.get_dismissed_work_item_keys(), set())

    def test_reset_clears_dismissals_and_an_older_backup_without_the_table_still_restores(self):
        from app.services.chart_annotation_store import ChartAnnotationStore
        from app.services.favorites_store import FavoritesStore
        from app.services.portfolio_store import PortfolioStore
        from app.services.stock_research_store import StockResearchStore
        PortfolioStore(self.database)
        StockResearchStore(self.database)
        FavoritesStore(self.database)
        ChartAnnotationStore(self.database)
        manager = PersonalDataManager(self.database, Path(self.directory.name) / "backups")
        self.plans.dismiss_work_items(["review:2026-11-20"])
        manager.reset("restart")
        self.assertEqual(self.plans.get_dismissed_work_item_keys(), set())
        # A recovery point taken before this table existed.
        recovery = manager._latest_recovery_path()
        with duckdb.connect(str(recovery)) as connection:
            connection.execute("DROP TABLE dismissed_work_items")
        self.plans.dismiss_work_items(["plan:2026-11-23"])
        manager.restore_latest()
        self.assertEqual(self.plans.get_dismissed_work_item_keys(), set())


class OpenWorkItemsTests(unittest.TestCase):
    def test_dismissed_items_drop_out_and_keys_are_attached(self):
        from app import main as app_main
        activity = {
            "2026-11-20": {"review_status": "pending", "event_count": 2},
            "2026-11-19": {"review_status": "pending", "plan_count": 1},
        }
        archive = {"last_completed_date": "2026-11-20"}
        planning = {"active_plan_date": "2026-11-23", "plan_date": "2026-11-23"}
        with patch.object(app_main, "get_archive_context", return_value=archive), \
             patch.object(app_main, "get_planning_context", return_value=planning), \
             patch.object(app_main.plan_store, "get_session_activity_index", return_value=activity), \
             patch.object(app_main.plan_store, "get_plan_index", return_value={}), \
             patch.object(app_main.plan_store, "get_dismissed_work_item_keys", return_value={"review:2026-11-20"}):
            view = app_main.get_open_work_items()
        self.assertEqual([item["key"] for item in view["items"]], ["plan:2026-11-23", "review:2026-11-19"])
        self.assertEqual(view["count"], 2)
        self.assertEqual(view["form_token"], app_main.FORM_TOKEN)


if __name__ == "__main__":
    unittest.main()
