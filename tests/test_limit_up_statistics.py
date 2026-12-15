from __future__ import annotations

import importlib.util
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from app.services.hithink_rest_provider import HithinkRestProvider
from app.services.market_cache_store import MarketCacheStore
from app.services.market_data import MarketDataError, MarketDataService

SHANGHAI = ZoneInfo("Asia/Shanghai")

VENDOR_DATA = {
    "timestamp": 1795104450973,
    "trade_date": "2026-11-18",
    "seal_rate": 0.625,
    "open_stock_count": 24,
    "limit_up_stock_count": 40,
    "touched_limit_up_stock_count": 64,
    "page_boards": [
        {"board_level": "one", "stock_count": 32, "promotion_rate": None},
        {"board_level": "two", "stock_count": 7, "promotion_rate": 0.23},
        {"board_level": "three", "stock_count": 0, "promotion_rate": 0},
        {"board_level": "four", "stock_count": 1, "promotion_rate": 1.0},
        {"board_level": "five_plus", "stock_count": 0, "promotion_rate": 0},
    ],
    "exact_boards": [{"board_num": 4, "stock_count": 1}, {"board_num": 2, "stock_count": 7}],
}

STATS = {
    "trade_date": "2026-11-18", "timestamp": 1795104450973, "seal_rate": 0.625,
    "open_count": 24, "limit_up_count": 40, "touched_count": 64,
    "tiers": {
        "one": {"count": 32, "promotion_rate": None},
        "two": {"count": 7, "promotion_rate": 0.23},
        "three": {"count": 0, "promotion_rate": 0},
        "four": {"count": 1, "promotion_rate": 1.0},
        "five_plus": {"count": 0, "promotion_rate": 0},
    },
    "exact_boards": [{"board_num": 4, "count": 1}, {"board_num": 2, "count": 7}],
}


class ProviderTests(unittest.TestCase):
    def test_normalizes_the_vendor_response(self):
        provider = HithinkRestProvider(api_key="test-key")
        try:
            with patch.object(provider, "_get", return_value={"code": 0, "data": VENDOR_DATA}) as get:
                stats = provider.get_limit_up_statistics("2026-11-18")
        finally:
            provider.close()
        get.assert_called_once_with("/api/a-share/special-data/limit-up-statistics", {"date": "2026-11-18"})
        self.assertEqual(stats, STATS)


class StoreTests(unittest.TestCase):
    def test_round_trips_and_replaces_by_date(self):
        with tempfile.TemporaryDirectory() as directory:
            store = MarketCacheStore(Path(directory) / "cache.duckdb")
            store.upsert_limit_up_statistics("2026-11-18", {**STATS, "open_count": 20})
            store.upsert_limit_up_statistics("2026-11-18", STATS)
            stored = store.get_limit_up_statistics_for_dates(["2026-11-18", "2026-11-17"])
        self.assertEqual(list(stored), ["2026-11-18"])
        self.assertEqual(stored["2026-11-18"], STATS)

    def test_read_only_instance_before_the_table_exists_reads_as_empty(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cache.duckdb"
            import duckdb
            duckdb.connect(str(path)).close()  # file exists, schema doesn't
            reader = MarketCacheStore(path, read_only=True)
            self.assertEqual(reader.get_limit_up_statistics_for_dates(["2026-11-18"]), {})


class ComputeTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.service = MarketDataService(Path(self.directory.name))
        self.service._rest_provider = Mock()

    def tearDown(self):
        self.directory.cleanup()

    def test_stores_a_past_day(self):
        self.service._rest_provider.get_limit_up_statistics.return_value = STATS
        self.assertTrue(self.service.compute_limit_up_statistics("2026-11-18"))
        stored = self.service.market_cache.get_limit_up_statistics_for_dates(["2026-11-18"])
        self.assertEqual(stored["2026-11-18"]["open_count"], 24)
        # Already stored and no refresh asked: no second request.
        self.assertFalse(self.service.compute_limit_up_statistics("2026-11-18"))
        self.assertEqual(self.service._rest_provider.get_limit_up_statistics.call_count, 1)

    def test_a_different_trade_date_in_the_answer_is_not_stored(self):
        # The vendor answers a non-trading date with another session's data.
        self.service._rest_provider.get_limit_up_statistics.return_value = {**STATS, "trade_date": "2026-11-13"}
        with self.assertRaises(MarketDataError):
            self.service.compute_limit_up_statistics("2026-11-15")
        self.assertEqual(self.service.market_cache.get_limit_up_statistics_for_dates(["2026-11-15", "2026-11-13"]), {})

    def test_future_date_is_refused(self):
        with self.assertRaises(MarketDataError):
            self.service.compute_limit_up_statistics("2099-01-01")
        self.service._rest_provider.get_limit_up_statistics.assert_not_called()


class DisplayTests(unittest.TestCase):
    ITEMS = [
        {"thscode": f"60000{i}.SH", "ticker": f"60000{i}", "name": f"S{i}", "continue_day_cnt": 1,
         "seal_money": 1, "max_seal_money": 1, "limit_up_time": "09:40"}
        for i in range(4)
    ]

    def test_pulse_day_uses_official_break_rate_and_promotion(self):
        day = MarketDataService._pulse_day("2026-11-18", self.ITEMS, {"broken_count": 9}, STATS)
        self.assertEqual(day["broken"], 24)
        self.assertEqual(day["broken_rate"], 37.5)  # 1 - 0.625
        self.assertFalse(day["broken_estimated"])
        self.assertEqual(
            [(tier["label"], tier["rate"]) for tier in day["promotion"]],
            [("一进二", 23.0), ("二进三", 0.0), ("三进四", 100.0), ("四进五+", 0.0)],
        )

    def test_pulse_day_falls_back_to_the_estimate_without_stats(self):
        day = MarketDataService._pulse_day("2026-11-18", self.ITEMS, {"broken_count": 4})
        self.assertEqual(day["broken_rate"], 50.0)  # 4 / (4 + 4)
        self.assertTrue(day["broken_estimated"])
        # The row stays, every tier shown as "—", so the panel height is stable.
        self.assertEqual(
            [(tier["label"], tier["rate"]) for tier in day["promotion"]],
            [("一进二", None), ("二进三", None), ("三进四", None), ("四进五+", None)],
        )

    def test_break_rate_card_matches_the_official_rate(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            service.market_cache.replace_limit_up_pool("2026-11-18", self.ITEMS, source_timestamp=None)
            without = service._limit_pool_counts("2026-11-18")
            service.market_cache.upsert_limit_up_statistics("2026-11-18", STATS)
            with_stats = service._limit_pool_counts("2026-11-18")
        self.assertFalse(without["broken_rate_official"])
        self.assertTrue(with_stats["broken_rate_official"])
        self.assertEqual(with_stats["broken_rate_pct"], 37.5)


class BackfillScriptTests(unittest.TestCase):
    def setUp(self):
        path = Path(__file__).resolve().parent.parent / "scripts" / "backfill_limit_up_statistics.py"
        spec = importlib.util.spec_from_file_location("backfill_limit_up_statistics", path)
        self.script = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.script)

    def test_picks_missing_past_trading_days_and_leaves_today_to_daily_close(self):
        calendar = ["2026-11-19", "2026-11-18", "2026-11-17", "2026-11-16", "2025-11-01"]
        todo = self.script.dates_to_backfill(calendar, {"2026-11-17"}, "2026-11-19", 365)
        self.assertEqual(todo, ["2026-11-16", "2026-11-18"])


class PoolFetchAlsoFetchesStatisticsTests(unittest.TestCase):
    """Fetching a day's pool (first intraday visit or 刷新) fetches its 涨停统计
    too, so the newest day's 连板晋级率 isn't missing until daily-close."""

    def make_service(self, *, cached: bool):
        from unittest.mock import Mock
        service = MarketDataService.__new__(MarketDataService)
        service.market_cache = Mock(read_only=False)
        service.market_cache.has_limit_up_pool.return_value = cached
        service._refresh_pool = Mock(return_value={"ok": True, "data": {"item": []}})
        service._pool_envelope = Mock(return_value={"ok": True, "cached": True})
        service.compute_limit_up_statistics = Mock(return_value=True)
        return service

    def test_fetching_the_pool_fetches_statistics(self):
        service = self.make_service(cached=False)
        service._load_pool_for_date("2026-11-26")
        service.compute_limit_up_statistics.assert_called_once_with("2026-11-26", refresh=True)

    def test_statistics_failure_does_not_break_the_pool(self):
        service = self.make_service(cached=False)
        service.compute_limit_up_statistics.side_effect = RuntimeError("vendor down")
        self.assertEqual(service._load_pool_for_date("2026-11-26"), {"ok": True, "data": {"item": []}})

    def test_cached_pool_does_not_refetch_statistics(self):
        service = self.make_service(cached=True)
        service._load_pool_for_date("2026-11-26")
        service.compute_limit_up_statistics.assert_not_called()


if __name__ == "__main__":
    unittest.main()
