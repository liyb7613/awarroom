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


def row(code: str, tag: str, content: str = "原因", day: str = "2026-11-18") -> dict:
    return {
        "trade_date": day, "thscode": code, "ticker": code[:6], "name": f"股{code[:6]}",
        "tag_name": tag, "content": content, "keywords": ["关键词"],
    }


class ProviderTests(unittest.TestCase):
    def test_normalizes_the_vendor_response(self):
        provider = HithinkRestProvider(api_key="test-key")
        vendor = {"code": 0, "data": {"timestamp": 1, "item": [
            {"stock_name": "九阳股份", "analysis_content": "厨电需求回暖", "keyword_list": ["厨电", ""],
             "thscode": "002242.SZ", "tag_name": "大幅上涨"},
            {"stock_name": "坏数据", "thscode": None, "tag_name": "涨停"},
        ]}}
        try:
            with patch.object(provider, "_get", return_value=vendor) as get:
                result = provider.get_anomaly_list()
        finally:
            provider.close()
        get.assert_called_once_with("/api/a-share/special-data/anomaly-analysis-list")
        self.assertEqual(result["items"], [{
            "thscode": "002242.SZ", "ticker": "002242", "name": "九阳股份",
            "tag_name": "大幅上涨", "content": "厨电需求回暖", "keywords": ["厨电"],
        }])


class StoreTests(unittest.TestCase):
    def test_a_later_shorter_answer_never_erases_earlier_rows(self):
        with tempfile.TemporaryDirectory() as directory:
            store = MarketCacheStore(Path(directory) / "cache.duckdb")
            store.upsert_anomalies("2026-11-18", [row("000001.SZ", "快速反弹", "早盘"), row("000002.SZ", "大幅下跌")])
            store.upsert_anomalies("2026-11-18", [row("000001.SZ", "快速反弹", "午后更新"), row("000001.SZ", "涨停")])
            day = store.get_anomalies_for_date("2026-11-18")
            history = store.get_anomaly_history("000001.SZ")
            latest = store.get_latest_anomaly_date()
        self.assertEqual({(r["thscode"], r["tag_name"]) for r in day},
                         {("000001.SZ", "快速反弹"), ("000001.SZ", "涨停"), ("000002.SZ", "大幅下跌")})
        self.assertEqual([r["content"] for r in history if r["tag_name"] == "快速反弹"], ["午后更新"])
        self.assertEqual(history[0]["keywords"], ["关键词"])
        self.assertEqual(latest, "2026-11-18")

    def test_read_only_instance_before_the_table_exists_reads_as_empty(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cache.duckdb"
            duckdb.connect(str(path)).close()
            reader = MarketCacheStore(path, read_only=True)
            self.assertEqual(reader.get_anomalies_for_date("2026-11-18"), [])
            self.assertIsNone(reader.get_latest_anomaly_date())


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.service = MarketDataService(Path(self.directory.name))
        self.store = self.service.market_cache
        self.provider = self.service._rest_provider = Mock()

    def tearDown(self):
        self.directory.cleanup()

    def test_direction_from_tag(self):
        for tag in ("跌停", "大幅下跌", "快速下跌", "SHARP_FALL", "某某下挫"):
            self.assertEqual(MarketDataService.anomaly_direction(tag), "down", tag)
        for tag in ("涨停", "大幅上涨", "快速反弹", "RAPID_RALLY"):
            self.assertEqual(MarketDataService.anomaly_direction(tag), "up", tag)

    def test_only_today_can_be_captured(self):
        with self.assertRaises(MarketDataError):
            self.service.compute_anomalies("2020-01-02")
        self.provider.get_anomaly_list.assert_not_called()

    def test_no_live_call_outside_a_session(self):
        with patch.object(self.service, "_market_session", return_value=({"is_trading_day": False}, None)):
            self.assertIsNone(self.service._live_anomalies())
        self.provider.get_anomaly_list.assert_not_called()

    def test_live_fetch_is_stored_and_cached(self):
        self.provider.get_anomaly_list.return_value = {"items": [row("000001.SZ", "大幅上涨")]}
        late = datetime.now(SHANGHAI).replace(hour=15, minute=30)
        with patch.object(self.service, "_market_session", return_value=({"is_trading_day": True}, None)), \
             patch("app.services.market_data.datetime") as clock:
            clock.now.return_value = late
            clock.strptime = datetime.strptime
            first = self.service._live_anomalies()
            second = self.service._live_anomalies()
        self.assertEqual(first, second)
        self.provider.get_anomaly_list.assert_called_once()
        self.assertEqual(first[0]["trade_date"], late.strftime("%Y-%m-%d"))
        self.assertEqual(len(self.store.get_anomalies_for_date(late.strftime("%Y-%m-%d"))), 1)

    def test_latest_falls_back_to_the_newest_stored_day(self):
        self.store.upsert_anomalies("2026-11-17", [row("000009.SZ", "跌停", day="2026-11-17")])
        self.store.upsert_anomalies("2026-11-18", [row("000001.SZ", "大幅上涨")])
        with patch.object(self.service, "_live_anomalies", return_value=None):
            date_text, rows = self.service.get_latest_anomalies()
        self.assertEqual(date_text, "2026-11-18")
        self.assertEqual([r["thscode"] for r in rows], ["000001.SZ"])

    def test_chart_events_merge_stored_and_live_with_a_fall_first(self):
        self.store.upsert_anomalies("2026-11-17", [row("000001.SZ", "快速反弹", day="2026-11-17")])
        live = [row("000001.SZ", "快速反弹", day="2026-11-18"), row("000001.SZ", "快速下跌", day="2026-11-18"),
                row("000002.SZ", "涨停", day="2026-11-18")]
        with patch.object(self.service, "_live_anomalies", return_value=live):
            events = self.service.get_anomaly_events("000001.SZ")
        self.assertEqual([event["trade_date"] for event in events], ["2026-11-17", "2026-11-18"])
        self.assertEqual([item["tag_name"] for item in events[1]["items"]], ["快速下跌", "快速反弹"])
        self.assertEqual(events[1]["items"][0]["direction"], "down")

    def test_sidebar_list_leaves_out_limit_up_only_stocks(self):
        live = [
            row("000001.SZ", "涨停"),                              # limit-up only → own list
            row("000002.SZ", "快速反弹"), row("000002.SZ", "涨停"),  # keeps its other tag
            row("000003.SZ", "大幅下跌"),
        ]
        with patch.object(self.service, "_live_anomalies", return_value=live):
            date_text, items = self.service.get_recent_anomaly_stocks()
        self.assertEqual(date_text, "2026-11-18")
        self.assertEqual([(item["ticker"], item["tag_text"], item["direction"]) for item in items],
                         [("000002", "快速反弹", "up"), ("000003", "大幅下跌", "down")])

    def test_holdings_lookup_by_ticker(self):
        with patch.object(self.service, "_live_anomalies", return_value=[row("000001.SZ", "大幅上涨"), row("000001.SZ", "跌停")]):
            date_text, by_ticker = self.service.get_anomalies_by_ticker()
        self.assertEqual(date_text, "2026-11-18")
        self.assertEqual([entry["tag_name"] for entry in by_ticker["000001"]], ["跌停", "大幅上涨"])


if __name__ == "__main__":
    unittest.main()
