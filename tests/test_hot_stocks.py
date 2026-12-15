from __future__ import annotations

import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import duckdb

from app.services.hithink_rest_provider import HithinkRestProvider
from app.services.market_cache_store import MarketCacheStore
from app.services.market_data import MarketDataError, MarketDataService

SHANGHAI = ZoneInfo("Asia/Shanghai")


def hot(*codes: str) -> list[dict]:
    return [{"thscode": code, "ticker": code[:6], "name": f"股{code[:6]}", "rank": index} for index, code in enumerate(codes, 1)]


class ProviderTests(unittest.TestCase):
    def test_normalizes_the_vendor_response(self):
        provider = HithinkRestProvider(api_key="test-key")
        vendor = {"code": 0, "data": {"date": "2026-11-19", "date_ms": 1, "item": [
            {"thscode": "002242.SZ", "ticker": "002242", "name": "九阳股份", "rank": 1},
            {"thscode": None, "ticker": "x", "name": "bad", "rank": 2},
        ]}}
        try:
            with patch.object(provider, "_get", return_value=vendor) as get:
                result = provider.get_hot_stock_history("2026-11-19")
        finally:
            provider.close()
        get.assert_called_once_with("/api/a-share/special-data/hot-stock-list-history", {"date": "2026-11-19"})
        self.assertEqual(result, {"date": "2026-11-19", "items": [
            {"thscode": "002242.SZ", "ticker": "002242", "name": "九阳股份", "rank": 1},
        ]})


class StoreTests(unittest.TestCase):
    def test_round_trips_and_replaces_by_date(self):
        with tempfile.TemporaryDirectory() as directory:
            store = MarketCacheStore(Path(directory) / "cache.duckdb")
            store.replace_hot_stocks("2026-11-18", hot("000001.SZ", "000002.SZ"))
            store.replace_hot_stocks("2026-11-18", hot("000003.SZ"))
            stored = store.get_hot_stocks_for_dates(["2026-11-18", "2026-11-17"])
        self.assertEqual(stored, {"2026-11-18": hot("000003.SZ")})

    def test_read_only_instance_before_the_table_exists_reads_as_empty(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cache.duckdb"
            duckdb.connect(str(path)).close()
            reader = MarketCacheStore(path, read_only=True)
            self.assertEqual(reader.get_hot_stocks_for_dates(["2026-11-18"]), {})


class ChangePctTests(unittest.TestCase):
    def test_plain_day_ex_rights_day_and_missing_bars(self):
        with tempfile.TemporaryDirectory() as directory:
            store = MarketCacheStore(Path(directory) / "cache.duckdb")
            bar = lambda code, day, close: {"thscode": code, "trade_date": day, "close": close}
            store.upsert_daily_bars([
                bar("000001.SZ", "2026-11-17", 10.0), bar("000001.SZ", "2026-11-18", 11.0),
                # 10 送 10 plus 1 元 dividend goes ex on 11-18: reference price
                # (20 - 1) / 2 = 9.5, so 9.975 is +5%, not -50%.
                bar("000002.SZ", "2026-11-17", 20.0), bar("000002.SZ", "2026-11-18", 9.975),
                bar("000003.SZ", "2026-11-17", 5.0),  # suspended on 11-18
                bar("000004.SZ", "2026-11-18", 30.0),  # first day listed
            ], source="test")
            store.upsert_adjustment_factors([
                {"thscode": "000002.SZ", "ex_date": "2026-11-18", "dividend_per_share": 1.0, "per_share_bonus": 1.0},
                {"thscode": "000001.SZ", "ex_date": "2026-11-19", "dividend_per_share": 5.0},  # later, ignored
            ])
            changes = store.get_daily_change_pct("2026-11-18", ["000001.SZ", "000002.SZ", "000003.SZ", "000004.SZ"])
        self.assertEqual(set(changes), {"000001.SZ", "000002.SZ"})
        self.assertAlmostEqual(changes["000001.SZ"], 10.0)
        self.assertAlmostEqual(changes["000002.SZ"], 5.0)

    def test_close_is_the_raw_price_while_the_change_uses_the_ex_rights_reference(self):
        with tempfile.TemporaryDirectory() as directory:
            store = MarketCacheStore(Path(directory) / "cache.duckdb")
            store.upsert_daily_bars([
                {"thscode": "000002.SZ", "trade_date": "2026-11-17", "close": 20.0},
                {"thscode": "000002.SZ", "trade_date": "2026-11-18", "close": 9.975},
            ], source="test")
            store.upsert_adjustment_factors([
                {"thscode": "000002.SZ", "ex_date": "2026-11-18", "dividend_per_share": 1.0, "per_share_bonus": 1.0},
            ])
            quotes = store.get_daily_close_and_change("2026-11-18", ["000002.SZ"])
        close, change = quotes["000002.SZ"]
        self.assertEqual(close, 9.975)
        self.assertAlmostEqual(change, 5.0)


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.service = MarketDataService(Path(self.directory.name))
        self.store = self.service.market_cache
        self.provider = self.service._rest_provider = Mock()

    def tearDown(self):
        self.directory.cleanup()

    def test_stores_a_finished_day(self):
        self.provider.get_hot_stock_history.return_value = {"date": "2026-11-18", "items": hot("000001.SZ")}
        self.assertTrue(self.service.compute_hot_stocks("2026-11-18"))
        self.assertFalse(self.service.compute_hot_stocks("2026-11-18"))  # already stored
        self.assertEqual(self.store.get_hot_stocks_for_dates(["2026-11-18"]), {"2026-11-18": hot("000001.SZ")})

    def test_today_is_refused_because_its_list_is_still_moving(self):
        today = datetime.now(SHANGHAI).strftime("%Y-%m-%d")
        with self.assertRaises(MarketDataError):
            self.service.compute_hot_stocks(today)
        self.provider.get_hot_stock_history.assert_not_called()

    def test_a_different_date_in_the_answer_is_not_stored(self):
        self.provider.get_hot_stock_history.return_value = {"date": "2026-11-17", "items": hot("000001.SZ")}
        with self.assertRaises(MarketDataError):
            self.service.compute_hot_stocks("2026-11-18")
        self.assertEqual(self.store.get_hot_stocks_for_dates(["2026-11-17", "2026-11-18"]), {})

    def test_attention_rank_change_streak_limit_up_and_theme_counts(self):
        self.store.upsert_trading_calendar(["2026-11-16", "2026-11-17", "2026-11-18"])
        self.store.replace_hot_stocks("2026-11-16", hot("000001.SZ", "000009.SZ"))
        self.store.replace_hot_stocks("2026-11-17", hot("000002.SZ", "000001.SZ"))
        self.store.replace_hot_stocks("2026-11-18", hot("000001.SZ", "000002.SZ", "000003.SZ", "000004.SZ"))
        self.store.replace_concept_members("885001.TI", "人形机器人", [{"thscode": "000002.SZ"}])
        self.store.replace_concept_members("885002.TI", "芯片概念", [{"thscode": "000002.SZ"}, {"thscode": "000003.SZ"}])
        self.store.replace_industry_members("881001.TI", "银行", 1, [{"thscode": "000004.SZ"}])
        strength = {"available": True, "date": "2026-11-18", "themes": [
            {"name": "半导体/算力", "kind": "theme", "all_members": [{"thscode": "000003.SZ", "board": 2}]},
            {"name": "银行", "kind": "industry", "all_members": []},
            {"name": "其他", "kind": "other", "all_members": [{"thscode": "000001.SZ", "board": 1}]},
        ]}

        view = self.service.get_hot_stock_attention("2026-11-18", strength)

        rows = {row["thscode"]: row for row in view["rows"]}
        self.assertEqual(view["previous_date"], "2026-11-17")
        self.assertEqual(rows["000001.SZ"]["rank_change"], 1)  # 2nd → 1st
        self.assertEqual(rows["000001.SZ"]["streak"], 3)
        self.assertEqual(rows["000002.SZ"]["rank_change"], -1)
        self.assertEqual(rows["000002.SZ"]["streak"], 2)
        self.assertTrue(rows["000003.SZ"]["is_new"])
        self.assertEqual(rows["000003.SZ"]["streak"], 1)
        # A limit-up stock uses its theme card's label; 其他 doesn't count as a theme.
        self.assertEqual(rows["000003.SZ"]["limit_board"], 2)
        self.assertEqual(rows["000003.SZ"]["tags"], [{"name": "半导体/算力", "kind": "theme"}])
        self.assertEqual(rows["000001.SZ"]["limit_board"], 1)
        self.assertEqual(rows["000001.SZ"]["tags"], [])
        # Others: every curated category their concepts hit, else the industry.
        self.assertEqual([tag["name"] for tag in rows["000002.SZ"]["tags"]], ["人工智能/机器人", "半导体/算力"])
        self.assertEqual(rows["000004.SZ"]["tags"], [{"name": "银行", "kind": "industry"}])
        # Card counts follow the visible tags; 其他 gets no count.
        self.assertEqual(view["theme_counts"], {"半导体/算力": 2, "银行": 1})
        self.assertEqual((view["limit_up_count"], view["new_count"]), (2, 2))
        self.assertEqual((view["longest_name"], view["longest_streak"]), ("股000001", 3))

    def test_today_falls_back_to_the_live_snapshot_before_bars_land(self):
        today = datetime.now(SHANGHAI).strftime("%Y-%m-%d")
        self.provider.get_hot_stock_history.return_value = {"date": today, "items": hot("000001.SZ", "000002.SZ")}
        with patch.object(self.service, "_get_live_snapshot", return_value=([
            {"thscode": "000001.SZ", "last_price": 12.34, "price_change_ratio_pct": 3.456},
            {"thscode": "000002.SZ", "last_price": None, "price_change_ratio_pct": None},
        ], None)) as live:
            view = self.service.get_hot_stock_attention(today)
        live.assert_called_once_with(today)
        self.assertEqual([row["change_pct"] for row in view["rows"]], [3.46, None])
        self.assertEqual([row["price"] for row in view["rows"]], [12.34, None])

    def test_a_past_day_never_reads_the_live_snapshot(self):
        self.store.replace_hot_stocks("2026-11-18", hot("000001.SZ"))
        with patch.object(self.service, "_get_live_snapshot") as live:
            view = self.service.get_hot_stock_attention("2026-11-18")
        live.assert_not_called()
        self.assertIsNone(view["rows"][0]["change_pct"])
        self.assertIsNone(view["rows"][0]["price"])

    def test_sidebar_uses_the_last_trading_day_off_session_with_short_hints(self):
        self.store.upsert_trading_calendar(["2026-11-17", "2026-11-18"])
        self.store.replace_hot_stocks("2026-11-17", hot("000001.SZ", "000002.SZ", "000003.SZ"))
        self.store.replace_hot_stocks("2026-11-18", hot("000002.SZ", "000001.SZ", "000004.SZ", "000003.SZ"))
        with patch.object(self.service, "_market_session", return_value=({"is_trading_day": False}, None)):
            date_text, items = self.service.get_sidebar_hot_stocks()
            again = self.service.get_sidebar_hot_stocks()
        self.assertEqual(date_text, "2026-11-18")
        self.assertEqual([(item["ticker"], item["hint"], item["direction"]) for item in items], [
            ("000002", "#1 ↑1", "up"), ("000001", "#2 ↓1", "down"), ("000004", "#3 新", "new"), ("000003", "#4 ↓1", "down"),
        ])
        self.assertIs(again[1], items)  # cached for the watchlist's frequent re-renders

    def test_missing_previous_list_means_no_comparison_rather_than_all_new(self):
        self.store.upsert_trading_calendar(["2026-11-17", "2026-11-18"])
        self.store.replace_hot_stocks("2026-11-18", hot("000001.SZ"))
        view = self.service.get_hot_stock_attention("2026-11-18")
        self.assertIsNone(view["previous_date"])
        self.assertFalse(view["rows"][0]["is_new"])
        self.assertIsNone(view["rows"][0]["rank_change"])

    def test_vendor_failure_degrades_to_unavailable(self):
        self.provider.get_hot_stock_history.side_effect = RuntimeError("boom")
        view = self.service.get_hot_stock_attention("2026-11-18")
        self.assertFalse(view["available"])
        self.assertIn("boom", view["error"])


if __name__ == "__main__":
    unittest.main()
