from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlencode
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from fastapi import HTTPException, Request

from app import main as app_main
from app.services.daily_close import DailyCloseRunner
from app.services.emotion_store import EmotionStore
from app.services.hithink_rest_provider import HithinkRestProvider
from app.services.market_cache_store import MarketCacheStore
from app.services.market_data import (
    MarketDataError, MarketDataService, OTHER_THEME_LABEL, THEME_STRENGTH_VERSION, TRACKED_INDICES,
)
from app.services.favorites_store import FavoritesStore, STOCK_COLOR_PALETTE
from app.services.plan_store import DailyPlanStore
from app.services.screener_strategies import SCREENER_STRATEGIES


SHANGHAI = ZoneInfo("Asia/Shanghai")


class SymbolIdentityTests(unittest.TestCase):
    def test_cached_catalog_rejects_ticker_name_mismatch(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            service.market_cache.upsert_symbols([
                {"thscode": "603988.SH", "ticker": "603988", "name": "中电电机", "exchange": "SH"},
                {"thscode": "603998.SH", "ticker": "603998", "name": "方盛制药", "exchange": "SH"},
            ])
            with self.assertRaisesRegex(ValueError, "603988.*603998.*方盛制药"):
                service.validate_cached_stock_identity("603998", "中电电机")
            resolved = service.validate_cached_stock_identity("603988", "中电电机")
            self.assertEqual(resolved["name"], "中电电机")

    def test_current_st_codes_fall_back_to_cached_catalog(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            service.market_cache.upsert_symbols([
                {"thscode": "600001.SH", "ticker": "600001", "name": "普通股票", "exchange": "SH", "is_st": False},
                {"thscode": "600002.SH", "ticker": "600002", "name": "*ST示例", "exchange": "SH", "is_st": True},
                {"thscode": "000003.SZ", "ticker": "000003", "name": "ST样本", "exchange": "SZ", "is_st": True},
            ])

            literals = service._current_st_codes_sql()

            self.assertIn("'600002.SH'", literals)
            self.assertIn("'000003.SZ'", literals)
            self.assertNotIn("600001.SH", literals)

    def test_stale_symbol_map_resync_delegates_to_market_sync_runner(self):
        # _load_symbol_map used to re-implement "fetch, compute
        # is_st/pinyin_initials, upsert" itself instead of calling
        # MarketSyncRunner.sync_symbols() (the same code daily-close runs) —
        # two independent copies of that logic is exactly what let
        # daily-close silently wipe pinyin_initials back to NULL for every
        # symbol. This proves the stale-refresh path now goes through the
        # one real implementation: if _load_symbol_map ever grows its own
        # copy of this logic again, pinyin_initials being correct here
        # wouldn't prove anything about what daily-close actually does, so
        # the meaningful assertion is that it delegates, not just that the
        # end result happens to look right.
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            service._rest_provider = Mock()
            service._rest_provider.list_symbols.return_value = [
                {"thscode": "600519.SH", "ticker": "600519", "name": "贵州茅台", "exchange": "SH"},
            ]
            symbol_map = service._load_symbol_map()
            self.assertEqual(symbol_map["600519.SH"]["pinyin_initials"], "GZMT")
            self.assertIsNotNone(service.market_cache.get_sync_state("symbols"))

    def test_valuation_snapshot_reads_the_daily_synced_table_before_ever_asking_the_provider(self):
        # sync_valuations (MarketSyncRunner) is what actually populates this
        # table in production, daily; upserting it directly here is the
        # equivalent of that sync having already run once today.
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            service._rest_provider = Mock()
            service.market_cache.upsert_valuations([
                {"thscode": "600519.SH", "pe_ttm": 30.0, "pe_mrq": 28.0, "pb_mrq": 8.0, "ps_ttm": 12.0, "pcf_ttm": 15.0},
            ])
            result = service.get_valuation_snapshot("600519.SH")
            self.assertEqual(result["pe_ttm"], 30.0)
            service._rest_provider.get_valuation_snapshot.assert_not_called()

    def test_valuation_snapshot_caches_and_survives_a_later_provider_error(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            service._rest_provider = Mock()
            service._rest_provider.get_valuation_snapshot.return_value = [
                {"thscode": "600519.SH", "ticker": "600519", "name": "贵州茅台",
                 "pe_ttm": 19.5, "pe_mrq": 17.9, "pb_mrq": 6.3, "ps_ttm": 9.2, "pcf_ttm": 13.4},
            ]
            first = service.get_valuation_snapshot("600519.SH")
            self.assertEqual(first["pe_ttm"], 19.5)

            second = service.get_valuation_snapshot("600519.SH")
            self.assertEqual(second["pe_ttm"], 19.5)
            service._rest_provider.get_valuation_snapshot.assert_called_once()

            # A later provider failure (once the cache is stale) should fall
            # back to the last known-good value rather than surfacing an
            # error on the quote page over supplementary context.
            service._valuation_cache["600519.SH"]["fetched_at"] -= timedelta(minutes=11)
            service._rest_provider.get_valuation_snapshot.side_effect = RuntimeError("boom")
            third = service.get_valuation_snapshot("600519.SH")
            self.assertEqual(third["pe_ttm"], 19.5)

    def test_valuation_snapshot_returns_none_when_never_fetched_and_provider_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            service._rest_provider = Mock()
            service._rest_provider.get_valuation_snapshot.side_effect = RuntimeError("boom")
            self.assertIsNone(service.get_valuation_snapshot("600519.SH"))

    def test_limit_pool_counts_computes_broken_rate_from_real_pool_data(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            service.market_cache.replace_limit_up_pool(
                "2026-08-21",
                [{"thscode": "600001.SH", "ticker": "600001", "name": "涨停A"},
                 {"thscode": "600002.SH", "ticker": "600002", "name": "涨停B"},
                 {"thscode": "600003.SH", "ticker": "600003", "name": "涨停C"}],
                source_timestamp=None,
            )
            service.market_cache.replace_limit_down_pool(
                "2026-08-21", [{"thscode": "000001.SZ", "ticker": "000001", "name": "跌停A"}],
                source_timestamp=None,
            )
            service.market_cache.replace_limit_break_pool(
                "2026-08-21", [{"thscode": "300001.SZ", "ticker": "300001", "name": "炸板A"}],
                source_timestamp=None,
            )

            result = service._limit_pool_counts("2026-08-21")

            self.assertEqual(result["limit_up_count"], 3)
            self.assertEqual(result["limit_down_count"], 1)
            self.assertEqual(result["limit_break_count"], 1)
            # 1 broken / (3 limit-up + 1 broken) = 25%
            self.assertEqual(result["broken_rate_pct"], 25.0)

    def test_limit_pool_counts_handles_a_day_with_no_limit_up_or_break_at_all(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            result = service._limit_pool_counts("2026-08-21")
            self.assertEqual(
                (result["limit_up_count"], result["limit_down_count"], result["limit_break_count"]),
                (0, 0, 0),
            )
            self.assertIsNone(result["broken_rate_pct"])

    def test_limit_pool_counts_with_refresh_refetches_before_counting(self):
        # The dashboard's own 刷新 button must actually update this module
        # intraday too, not just silently keep showing whatever daily-close
        # last wrote (see compute_limit_down_pool/compute_limit_break_pool).
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            with patch.object(service, "compute_limit_down_pool") as down_mock, patch.object(
                service, "compute_limit_break_pool"
            ) as break_mock:
                service._limit_pool_counts("2026-08-21", refresh=True)
            down_mock.assert_called_once_with("2026-08-21", refresh=True)
            break_mock.assert_called_once_with("2026-08-21", refresh=True)

    def test_limit_pool_counts_without_refresh_does_not_refetch(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            with patch.object(service, "compute_limit_down_pool") as down_mock, patch.object(
                service, "compute_limit_break_pool"
            ) as break_mock:
                service._limit_pool_counts("2026-08-21")
            down_mock.assert_not_called()
            break_mock.assert_not_called()

    def test_limit_pool_counts_refresh_failure_falls_back_to_cached_data(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            service.market_cache.replace_limit_down_pool(
                "2026-08-21", [{"thscode": "000001.SZ", "ticker": "000001", "name": "跌停A"}],
                source_timestamp=None,
            )
            with patch.object(
                service, "compute_limit_down_pool", side_effect=RuntimeError("boom"),
            ), patch.object(service, "compute_limit_break_pool", side_effect=RuntimeError("boom")):
                result = service._limit_pool_counts("2026-08-21", refresh=True)
            self.assertEqual(result["limit_down_count"], 1)

    def test_limit_pool_counts_returns_none_without_a_date(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            self.assertIsNone(service._limit_pool_counts(None))

    def test_compute_limit_down_pool_skips_refetch_when_already_cached(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            service.market_cache.replace_limit_down_pool(
                "2026-08-21", [{"thscode": "600371.SH", "ticker": "600371", "name": "万向德农"}],
                source_timestamp=None,
            )
            service._rest_provider = Mock()
            service.compute_limit_down_pool("2026-08-21")
            service._rest_provider.get_limit_down_pool.assert_not_called()

    def test_compute_limit_down_pool_is_a_no_op_on_a_read_only_instance(self):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "market-cache.duckdb").touch()
            service = MarketDataService(
                Path(directory), market_cache_path=Path(directory) / "market-cache.duckdb",
                market_cache_writable=False,
            )
            service._rest_provider = Mock()
            service.compute_limit_down_pool("2026-08-21", refresh=True)
            service._rest_provider.get_limit_down_pool.assert_not_called()

    def test_compute_dragon_tiger_skips_refetch_when_already_cached(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            service.market_cache.replace_dragon_tiger(
                "2026-08-21", [{"thscode": "600127.SH", "ticker": "600127", "name": "金健米业"}],
                source_timestamp=None,
            )
            service._rest_provider = Mock()
            service.compute_dragon_tiger("2026-08-21")
            service._rest_provider.get_dragon_tiger_list.assert_not_called()

    def test_compute_dragon_tiger_is_a_no_op_on_a_read_only_instance(self):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "market-cache.duckdb").touch()
            service = MarketDataService(
                Path(directory), market_cache_path=Path(directory) / "market-cache.duckdb",
                market_cache_writable=False,
            )
            service._rest_provider = Mock()
            service.compute_dragon_tiger("2026-08-21", refresh=True)
            service._rest_provider.get_dragon_tiger_list.assert_not_called()

    def test_compute_dragon_tiger_rejects_a_future_date(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            with self.assertRaisesRegex(MarketDataError, "未来交易日"):
                service.compute_dragon_tiger("2099-01-01")

    def test_get_dragon_tiger_fetches_maps_and_caches_provider_rows(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            service._rest_provider = Mock()
            service._rest_provider.get_dragon_tiger_list.return_value = {
                "trade_date": "2026-08-21", "timestamp": 1787241600000,
                "items": [{
                    "thscode": "300413.SZ", "ticker": "300413", "name": "芒果超媒", "change": 0.2,
                    "net_value": 188265081.26, "net_rate": 0.0674, "buy_value": 518539034.36,
                    "sell_value": 330273953.1, "org_net_value": -108342118, "hot_money_net_value": 50157218,
                    "hot_rank": 8, "range_days": 1, "limit_reason": "AIGC长剧+AI应用+微短剧",
                    "concept_list": [{"name": "文化传媒概念"}, {"name": "短剧游戏"}],
                }],
            }
            result = service.get_dragon_tiger("2026-08-21")
            self.assertTrue(result["available"])
            self.assertIsNone(result["error"])
            # Vendor sends a raw ratio (0.2 = +20%, a plausible 创业板 limit-up
            # day) -- must be *100'd once at this mapping boundary, not left
            # as a fraction (this is exactly the bug a real 康盛股份 row
            # surfaced: +5.38% rendering as "+0.05%").
            self.assertEqual(result["items"][0]["change_pct"], 20.0)
            self.assertEqual(result["items"][0]["concept_names"], "文化传媒概念+短剧游戏")
            self.assertEqual(result["updated_at"], "2026-08-21 00:00")
            service._rest_provider.get_dragon_tiger_list.assert_called_once()

            # Second call for the same date must not refetch.
            service.get_dragon_tiger("2026-08-21")
            service._rest_provider.get_dragon_tiger_list.assert_called_once()

    def test_get_dragon_tiger_attaches_named_hot_money_seats_from_the_separate_call(self):
        """board_type=hot_money is a genuinely separate fetch (see
        HithinkRestProvider.get_dragon_tiger_hot_money_seats' docstring) --
        this confirms the two get joined together by thscode into
        hot_money_names on the row the UI actually renders."""
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            service._rest_provider = Mock()
            service._rest_provider.get_dragon_tiger_list.return_value = {
                "trade_date": "2026-08-21", "timestamp": 1787241600000,
                "items": [
                    {"thscode": "300189.SZ", "ticker": "300189", "name": "神农种业", "net_value": 354971076.77},
                    {"thscode": "600127.SH", "ticker": "600127", "name": "金健米业", "net_value": -93264748.11},
                ],
            }
            service._rest_provider.get_dragon_tiger_hot_money_seats.return_value = {
                "timestamp": 1787241600000,
                "entities": [
                    {"name": "宁波桑田路", "buying": 92221987.65, "rows": [
                        {"thscode": "300189.SZ"},
                    ]},
                    {"name": "欢乐海岸", "buying": 64839601, "rows": [
                        {"thscode": "300189.SZ"},
                    ]},
                ],
            }
            result = service.get_dragon_tiger("2026-08-21")
            by_ticker = {row["ticker"]: row for row in result["items"]}
            self.assertEqual(by_ticker["300189"]["hot_money_names"], "宁波桑田路+欢乐海岸")
            self.assertIsNone(by_ticker["600127"]["hot_money_names"])

    def test_get_dragon_tiger_survives_a_broken_hot_money_seats_fetch(self):
        """A failure fetching named 游资 seats is supplementary color, not
        core data -- it must not take down the whole day's refresh."""
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            service._rest_provider = Mock()
            service._rest_provider.get_dragon_tiger_list.return_value = {
                "trade_date": "2026-08-21", "timestamp": 1787241600000,
                "items": [{"thscode": "300189.SZ", "ticker": "300189", "name": "神农种业", "net_value": 1.0}],
            }
            service._rest_provider.get_dragon_tiger_hot_money_seats.side_effect = RuntimeError("boom")
            result = service.get_dragon_tiger("2026-08-21")
            self.assertTrue(result["available"])
            self.assertIsNone(result["items"][0]["hot_money_names"])

    def test_dragon_tiger_provider_sends_a_plain_date_string_not_date_ms(self):
        """Real regression: special.dragon-tiger's own CLI schema declares a
        bare `--date <YYYY-MM-DD>` string param (no query_name override, so
        the wire name is literally "date") -- unlike limit-up/down/break-
        pool, which really do take `date_ms` (epoch milliseconds). Sending
        date_ms here doesn't error; the server just silently ignores the
        unrecognized param and always returns the latest session, which is
        exactly why every date on /market-dragon-tiger rendered identical
        data until this was caught live against the real API."""
        provider = HithinkRestProvider(api_key="test-key")
        with patch.object(provider, "_get", return_value={"data": {"trade_date": "2026-08-10", "stock_items": []}}) as mock_get:
            provider.get_dragon_tiger_list("2026-08-10")
        mock_get.assert_called_once_with(
            "/api/a-share/special-data/dragon-tiger-list", {"date": "2026-08-10", "board_type": "all"},
        )
        with patch.object(provider, "_get", return_value={"data": {"hot_money_items": []}}) as mock_get:
            provider.get_dragon_tiger_hot_money_seats("2026-08-10")
        mock_get.assert_called_once_with(
            "/api/a-share/special-data/dragon-tiger-list", {"date": "2026-08-10", "board_type": "hot_money"},
        )

    def test_get_dragon_tiger_history_keeps_multiple_rows_on_the_same_date_separate(self):
        """A stock can have two rows on the same date (see daily_dragon_
        tiger's own table comment -- e.g. a 1-day AND a 3-day listing
        reason both firing) -- each is its OWN disclosed figure over its
        OWN window, not additive (the 3-day figure already includes the
        earlier days' trading), so these must NOT be summed into one
        number (a real bug this test used to lock in). One event per date,
        each row kept as its own `listings` entry, sorted range_days
        ascending."""
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            service.market_cache.replace_dragon_tiger(
                "2026-08-21",
                [
                    {"thscode": "300413.SZ", "ticker": "300413", "name": "芒果超媒", "net_value": 100.0,
                     "range_days": 1, "org_net_value": -1.0, "hot_money_names": "宁波桑田路"},
                    {"thscode": "300413.SZ", "ticker": "300413", "name": "芒果超媒", "net_value": 50.0,
                     "range_days": 3, "hot_money_net_value": 1.0, "hot_money_names": "宁波桑田路+T王"},
                ],
                source_timestamp=None,
            )
            history = service.get_dragon_tiger_history("300413.SZ")
            self.assertEqual(history["count"], 1)
            event = history["events"][0]
            self.assertEqual(len(event["listings"]), 2)
            first, second = event["listings"]
            self.assertEqual(first["range_days"], 1)
            self.assertEqual(first["net_value"], 100.0)
            self.assertTrue(first["is_org"])
            self.assertFalse(first["is_hot_money"])
            self.assertEqual(first["hot_money_names"], "宁波桑田路")
            self.assertEqual(second["range_days"], 3)
            self.assertEqual(second["net_value"], 50.0)
            self.assertFalse(second["is_org"])
            self.assertTrue(second["is_hot_money"])
            self.assertEqual(second["hot_money_names"], "宁波桑田路+T王")
            self.assertEqual(history["latest"], event)

    def test_get_dragon_tiger_history_is_empty_for_an_unseen_stock(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            history = service.get_dragon_tiger_history("999999.SZ")
            self.assertEqual(history, {"count": 0, "latest": None, "events": []})

    def test_get_dragon_tiger_degrades_gracefully_on_provider_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            service._rest_provider = Mock()
            service._rest_provider.get_dragon_tiger_list.side_effect = RuntimeError("boom")
            result = service.get_dragon_tiger("2026-08-21")
            self.assertFalse(result["available"])
            self.assertEqual(result["items"], [])
            self.assertIn("boom", result["error"])

    def test_get_latest_limit_down_pool_walks_back_to_the_last_day_with_data(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            service.market_cache.replace_limit_down_pool(
                "2026-08-19", [{"thscode": "600371.SH", "ticker": "600371", "name": "万向德农"}],
                source_timestamp=None,
            )
            with patch.object(
                service, "_settled_trading_dates",
                return_value=["2026-08-19", "2026-08-20", "2026-08-21"],
            ):
                items, date_text = service.get_latest_limit_down_pool()
            self.assertEqual(date_text, "2026-08-19")
            self.assertEqual(items[0]["ticker"], "600371")

    def test_get_latest_limit_break_pool_walks_back_to_the_last_day_with_data(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            service.market_cache.replace_limit_break_pool(
                "2026-08-20", [{"thscode": "688185.SH", "ticker": "688185", "name": "康希诺", "open_times": 13}],
                source_timestamp=None,
            )
            with patch.object(
                service, "_settled_trading_dates",
                return_value=["2026-08-19", "2026-08-20", "2026-08-21"],
            ):
                items, date_text = service.get_latest_limit_break_pool()
            self.assertEqual(date_text, "2026-08-20")
            self.assertEqual(items[0]["open_times"], 13)


class WatchlistPanelPerformanceTests(unittest.TestCase):
    """get_recent_vcp_candidates/get_recent_limit_up_pool each merge a
    multi-day window of per-day market_cache reads on every call — expensive
    enough (10 and 5 separate lookups) that both the quote panel and the
    watchlist sidebar pay for it on every single ticker switch, redundantly,
    with no caching. These prove the in-process cache added for that hits on
    a second call and actually invalidates once the underlying data is
    rewritten (not just once the date rolls over — see market_data.py's
    _recent_vcp_cache/_recent_limit_up_pool_cache docstring)."""

    def test_recent_vcp_candidates_is_cached_across_calls(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            service.market_cache.replace_vcp_candidates(
                "2026-08-21",
                [{"thscode": "600519.SH", "ticker": "600519", "name": "贵州茅台",
                  "contraction_count": 3, "distance_to_pivot_pct": 1.2, "pivot_price": 1300.0,
                  "pattern_path": [], "pattern_start_date": "2026-06-01", "pattern_end_date": "2026-08-21"}],
            )
            with patch.object(
                service, "_settled_trading_dates", return_value=["2026-08-21"],
            ), patch.object(
                service.market_cache, "get_vcp_candidates", wraps=service.market_cache.get_vcp_candidates,
            ) as spy:
                first = service.get_recent_vcp_candidates()
                second = service.get_recent_vcp_candidates()
            self.assertEqual(first[0]["ticker"], "600519")
            self.assertEqual(second[0]["ticker"], "600519")
            spy.assert_called_once()

    def test_compute_vcp_candidates_write_invalidates_the_recent_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            # Warm the cache on a seeded pool first — the realistic case is a
            # watchlist load landing between daily-close writing a first
            # (possibly incomplete) result and a later rescan replacing it.
            service.market_cache.replace_vcp_candidates(
                "2026-08-21",
                [{"thscode": "600519.SH", "ticker": "600519", "name": "贵州茅台",
                  "contraction_count": 3, "distance_to_pivot_pct": 1.2, "pivot_price": 1300.0,
                  "pattern_path": [], "pattern_start_date": "2026-06-01", "pattern_end_date": "2026-08-21"}],
            )
            with patch.object(service, "_settled_trading_dates", return_value=["2026-08-21"]):
                warmed = service.get_recent_vcp_candidates()
                self.assertEqual(warmed[0]["ticker"], "600519")
                # No daily_bars data is seeded in this test, so the real scan
                # inside compute_vcp_candidates finds nothing and overwrites
                # the seeded row above with an empty result.
                service.compute_vcp_candidates("2026-08-21", refresh=True)
                after_write = service.get_recent_vcp_candidates()
            # If the cache weren't invalidated on write, this would still
            # show the stale pre-write 600519 row instead of the real,
            # just-rewritten (empty) state.
            self.assertEqual(after_write, [])

    def test_vcp_scan_is_current_when_last_covered_date_matches_latest_settled_day(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            service.market_cache.record_sync(
                dataset="vcp_candidates", last_covered_date="2026-08-21", row_count=0, status="ok",
            )
            with patch.object(service, "_settled_trading_dates", return_value=["2026-08-20", "2026-08-21"]):
                self.assertTrue(service.vcp_scan_is_current())

    def test_vcp_scan_is_not_current_when_the_scan_has_fallen_behind(self):
        """A stale last_covered_date (feature was off for a while, or just
        got re-enabled and daily-close hasn't run since) must read as "not
        current" -- an empty get_recent_vcp_candidates() in that state means
        "hasn't scanned that far back yet", not "found nothing"."""
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            service.market_cache.record_sync(
                dataset="vcp_candidates", last_covered_date="2026-07-01", row_count=0, status="ok",
            )
            with patch.object(service, "_settled_trading_dates", return_value=["2026-08-20", "2026-08-21"]):
                self.assertFalse(service.vcp_scan_is_current())

    def test_vcp_scan_is_not_current_when_never_scanned(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            with patch.object(service, "_settled_trading_dates", return_value=["2026-08-20", "2026-08-21"]):
                self.assertFalse(service.vcp_scan_is_current())

    def test_recent_limit_up_pool_is_cached_across_calls(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            service.market_cache.replace_limit_up_pool(
                "2026-08-21", [{"thscode": "600519.SH", "ticker": "600519", "name": "贵州茅台"}],
                source_timestamp=None,
            )
            with patch.object(
                service, "_settled_trading_dates", return_value=["2026-08-21"],
            ), patch.object(
                service.market_cache, "get_limit_up_pool", wraps=service.market_cache.get_limit_up_pool,
            ) as spy:
                first = service.get_recent_limit_up_pool()
                second = service.get_recent_limit_up_pool()
            self.assertEqual(first[0]["ticker"], "600519")
            self.assertEqual(second[0]["ticker"], "600519")
            spy.assert_called_once()

    def test_refresh_pool_write_invalidates_the_recent_limit_up_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            service._rest_provider = Mock()
            with patch.object(service, "_settled_trading_dates", return_value=["2026-08-21"]):
                before = service.get_recent_limit_up_pool()
                self.assertEqual(before, [])
                service._rest_provider.get_limit_up_pool.return_value = {
                    "items": [{"thscode": "600519.SH", "ticker": "600519", "name": "贵州茅台"}],
                    "timestamp": None,
                }
                service._refresh_pool("2026-08-21")
                after = service.get_recent_limit_up_pool()
            self.assertEqual(after[0]["ticker"], "600519")

    def test_recent_dragon_tiger_merges_and_dedupes_across_the_window(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            service.market_cache.replace_dragon_tiger(
                "2026-08-19", [{"thscode": "600519.SH", "ticker": "600519", "name": "贵州茅台"}],
                source_timestamp=None,
            )
            service.market_cache.replace_dragon_tiger(
                "2026-08-20", [{"thscode": "600127.SH", "ticker": "600127", "name": "金健米业"}],
                source_timestamp=None,
            )
            # 600519 shows up again on the most recent day -- should merge into
            # ONE row (not two), carrying the later date and hit_count=2.
            service.market_cache.replace_dragon_tiger(
                "2026-08-21", [{"thscode": "600519.SH", "ticker": "600519", "name": "贵州茅台"}],
                source_timestamp=None,
            )
            with patch.object(
                service, "_settled_trading_dates",
                return_value=["2026-08-19", "2026-08-20", "2026-08-21"],
            ):
                result = service.get_recent_dragon_tiger(days=3)
            self.assertEqual(len(result), 2)
            by_ticker = {row["ticker"]: row for row in result}
            self.assertEqual(by_ticker["600519"]["hit_count"], 2)
            self.assertEqual(by_ticker["600519"]["last_seen"], "2026-08-21")
            self.assertEqual(by_ticker["600127"]["hit_count"], 1)
            # Most-recently-seen first.
            self.assertEqual(result[0]["ticker"], "600519")

    def test_recent_dragon_tiger_counts_a_same_day_multi_row_stock_once(self):
        # A stock can have more than one row on the SAME date (different
        # range_days listing reasons -- see daily_dragon_tiger's table
        # comment), which must not inflate hit_count past the real number
        # of distinct days it showed up.
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            service.market_cache.replace_dragon_tiger(
                "2026-08-21",
                [
                    {"thscode": "600519.SH", "ticker": "600519", "name": "贵州茅台", "range_days": 1},
                    {"thscode": "600519.SH", "ticker": "600519", "name": "贵州茅台", "range_days": 3},
                ],
                source_timestamp=None,
            )
            with patch.object(
                service, "_settled_trading_dates", return_value=["2026-08-21"],
            ):
                result = service.get_recent_dragon_tiger(days=1)
            self.assertEqual(len(result), 1)
            self.assertEqual(result[0]["hit_count"], 1)

    def test_recent_dragon_tiger_is_cached_across_calls(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            service.market_cache.replace_dragon_tiger(
                "2026-08-21", [{"thscode": "600519.SH", "ticker": "600519", "name": "贵州茅台"}],
                source_timestamp=None,
            )
            with patch.object(
                service, "_settled_trading_dates", return_value=["2026-08-21"],
            ), patch.object(
                service.market_cache, "get_dragon_tiger", wraps=service.market_cache.get_dragon_tiger,
            ) as spy:
                first = service.get_recent_dragon_tiger()
                second = service.get_recent_dragon_tiger()
            self.assertEqual(first[0]["ticker"], "600519")
            self.assertEqual(second[0]["ticker"], "600519")
            spy.assert_called_once()

    def test_refresh_dragon_tiger_write_invalidates_the_recent_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            service._rest_provider = Mock()
            service._rest_provider.get_dragon_tiger_hot_money_seats.return_value = {"entities": []}
            with patch.object(service, "_settled_trading_dates", return_value=["2026-08-21"]):
                before = service.get_recent_dragon_tiger()
                self.assertEqual(before, [])
                service._rest_provider.get_dragon_tiger_list.return_value = {
                    "items": [{"thscode": "600519.SH", "ticker": "600519", "name": "贵州茅台"}],
                    "timestamp": None,
                }
                service._refresh_dragon_tiger("2026-08-21")
                after = service.get_recent_dragon_tiger()
            self.assertEqual(after[0]["ticker"], "600519")

    def test_get_stock_research_market_skips_history_when_not_requested(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            service.market_cache.upsert_symbols([
                {"thscode": "600519.SH", "ticker": "600519", "name": "贵州茅台", "exchange": "SH"},
            ])
            with patch.object(service, "_local_daily_history") as history_mock:
                result = service.get_stock_research_market(
                    ["600519"], history_ticker="600519", include_history=False,
                )
            history_mock.assert_not_called()
            self.assertEqual(result["history"], [])

    def test_get_stock_research_market_still_builds_history_by_default(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            service.market_cache.upsert_symbols([
                {"thscode": "600519.SH", "ticker": "600519", "name": "贵州茅台", "exchange": "SH"},
            ])
            with patch.object(service, "_local_daily_history", return_value=[]) as history_mock:
                service.get_stock_research_market(["600519"], history_ticker="600519")
            history_mock.assert_called_once()

    def test_single_ticker_live_snapshot_failure_falls_back_to_settled_close(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            service.market_cache.upsert_symbols([
                {"thscode": "600519.SH", "ticker": "600519", "name": "贵州茅台", "exchange": "SH"},
            ])
            service.market_cache.upsert_daily_bars([
                {"thscode": "600519.SH", "trade_date": "2026-08-20", "open": 1290, "high": 1295,
                 "low": 1285, "close": 1291.5, "volume": 100, "amount": 1000},
            ], source="test")
            service._rest_provider = Mock()
            service._rest_provider.get_snapshot.side_effect = RuntimeError("upstream boom")
            with patch.object(
                service, "_market_session",
                return_value=({
                    "today": "2026-08-21", "is_trading_day": True, "phase": "morning", "is_live": True,
                }, None),
            ):
                result = service.get_stock_research_market(["600519"], history_ticker="600519")
            self.assertTrue(result["available"])
            fact = result["facts"]["600519"]
            self.assertFalse(fact["is_live"])
            self.assertEqual(fact["close"], 1291.5)


class ForwardAdjustmentTests(unittest.TestCase):
    """A dividend plan syncs into adjustment_factors as soon as it's
    announced, days or weeks before the exchange actually cuts the price
    on the ex-date. Discounting bars for a not-yet-effective event made
    recent history (still trading at its real, undiscounted price) look
    like it gapped down against today's live price -- the "格力电器 K线
    跳空" bug. _local_daily_history must ignore any ex_date that hasn't
    happened yet, and still apply ones that have."""

    def test_not_yet_effective_adjustment_is_ignored(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            service.market_cache.upsert_daily_bars([
                {"thscode": "000651.SZ", "trade_date": "2020-01-02", "open": 20, "high": 20,
                 "low": 20, "close": 20.0, "volume": 100, "amount": 2000},
                {"thscode": "000651.SZ", "trade_date": "2020-01-03", "open": 20, "high": 20,
                 "low": 20, "close": 20.0, "volume": 100, "amount": 2000},
            ], source="test")
            service.market_cache.upsert_adjustment_factors([
                {"thscode": "000651.SZ", "ex_date": "2099-01-01", "dividend_per_share": 2},
            ])
            history = service._local_daily_history("000651.SZ", "2020-01-01", "2020-01-05")
            self.assertEqual([row["close"] for row in history], [20.0, 20.0])

    def test_already_effective_adjustment_still_applies(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            service.market_cache.upsert_daily_bars([
                {"thscode": "000651.SZ", "trade_date": "2020-01-02", "open": 20, "high": 20,
                 "low": 20, "close": 20.0, "volume": 100, "amount": 2000},
                {"thscode": "000651.SZ", "trade_date": "2020-01-05", "open": 18.5, "high": 18.5,
                 "low": 18.5, "close": 18.5, "volume": 100, "amount": 1850},
            ], source="test")
            service.market_cache.upsert_adjustment_factors([
                {"thscode": "000651.SZ", "ex_date": "2020-01-04", "dividend_per_share": 2},
            ])
            history = service._local_daily_history("000651.SZ", "2020-01-01", "2020-01-05")
            self.assertAlmostEqual(history[0]["close"], 18.0)
            self.assertAlmostEqual(history[1]["close"], 18.5)


class SubtractiveForwardAdjustmentTests(unittest.TestCase):
    """K 线图用同花顺默认的加减法前复权（_local_daily_history(method="subtractive")）：
    除权日之前的价格减去分红（送转再除以 1+送转比例），而不是按比例缩小。
    用等比法时，江苏国信 002608 在 2026-07-14 分红 0.13 元后，RSI24 和同花顺差了约 0.1。"""

    def _service_with(self, directory, bars, events):
        service = MarketDataService(Path(directory))
        service.market_cache.upsert_daily_bars([
            {"thscode": "002608.SZ", "trade_date": date, "open": close, "high": close + 0.1,
             "low": close - 0.1, "close": close, "volume": 100, "amount": close * 100}
            for date, close in bars
        ], source="test")
        if events:
            service.market_cache.upsert_adjustment_factors([{"thscode": "002608.SZ", **event} for event in events])
        return service

    def test_cash_dividend_is_subtracted_not_scaled(self):
        with tempfile.TemporaryDirectory() as directory:
            service = self._service_with(directory, [("2026-07-10", 7.50), ("2026-07-13", 7.40), ("2026-07-14", 7.35)],
                                         [{"ex_date": "2026-07-14", "dividend_per_share": 0.13}])
            history = service._local_daily_history("002608.SZ", "2026-07-01", "2026-07-20", method="subtractive")
            self.assertAlmostEqual(history[0]["close"], 7.37)   # 7.50 - 0.13（等比会是 7.50 × 7.27/7.40 ≈ 7.368）
            self.assertAlmostEqual(history[0]["high"], 7.47)
            self.assertAlmostEqual(history[1]["close"], 7.27)
            self.assertAlmostEqual(history[2]["close"], 7.35)   # 除权日当天及以后不动
            # 除权日涨幅 = 对除权参考价（7.40 - 0.13）的涨幅，和官方一致
            self.assertAlmostEqual(history[2]["change_pct"], (7.35 / 7.27 - 1) * 100)

    def test_bonus_shares_divide_after_subtracting_the_dividend(self):
        with tempfile.TemporaryDirectory() as directory:
            service = self._service_with(directory, [("2026-05-08", 21.0), ("2026-05-11", 10.0)],
                                         [{"ex_date": "2026-05-11", "dividend_per_share": 1.0, "per_share_bonus": 1.0}])
            history = service._local_daily_history("002608.SZ", "2026-05-01", "2026-05-31", method="subtractive")
            self.assertAlmostEqual(history[0]["close"], (21.0 - 1.0) / 2)

    def test_multiple_events_apply_in_date_order(self):
        with tempfile.TemporaryDirectory() as directory:
            service = self._service_with(
                directory,
                [("2025-07-10", 10.0), ("2025-07-18", 9.9), ("2026-05-11", 6.0), ("2026-07-14", 6.5)],
                [{"ex_date": "2025-07-18", "dividend_per_share": 0.1},
                 {"ex_date": "2026-05-11", "per_share_bonus": 0.5},
                 {"ex_date": "2026-07-14", "dividend_per_share": 0.13}],
            )
            history = service._local_daily_history("002608.SZ", "2025-01-01", "2026-12-31", method="subtractive")
            # 2025-07-10：先减 0.1，再除以 1.5，再减 0.13
            self.assertAlmostEqual(history[0]["close"], (10.0 - 0.1) / 1.5 - 0.13)
            self.assertAlmostEqual(history[1]["close"], 9.9 / 1.5 - 0.13)
            self.assertAlmostEqual(history[2]["close"], 6.0 - 0.13)
            self.assertAlmostEqual(history[3]["close"], 6.5)

    def test_future_ex_date_is_ignored_and_default_method_stays_proportional(self):
        with tempfile.TemporaryDirectory() as directory:
            service = self._service_with(directory, [("2020-01-02", 20.0), ("2020-01-05", 18.5)],
                                         [{"ex_date": "2099-01-01", "dividend_per_share": 2},
                                          {"ex_date": "2020-01-04", "dividend_per_share": 1}])
            subtractive = service._local_daily_history("002608.SZ", "2020-01-01", "2020-01-10", method="subtractive")
            self.assertAlmostEqual(subtractive[0]["close"], 19.0)
            proportional = service._local_daily_history("002608.SZ", "2020-01-01", "2020-01-10")
            self.assertAlmostEqual(proportional[0]["close"], 20.0 * 19.0 / 20.0)


class FinancialOverviewTests(unittest.TestCase):
    """get_financial_overview's trend now merges in balance-sheet/cash-flow
    rows alongside the income statement (see _FINANCIAL_TREND_FIELDS), keyed
    by (fiscal_year, fiscal_period) — these prove the merge lands on the
    right period and that a balance-sheet/cash-flow fetch failure degrades
    gracefully instead of taking down the whole panel."""

    @staticmethod
    def _income_row(year: int, period: str = "FY", **extra):
        return {
            "thscode": "600519.SH", "fiscal_year": year, "fiscal_period": period,
            "operating_income": 100e8, "parent_holder_net_profit": 50e8,
            "net_profit": 50e8, "basic_eps": 1.5, **extra,
        }

    def test_balance_sheet_and_cash_flow_merge_into_the_trend_by_period(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            service._rest_provider = Mock()
            service._rest_provider.get_income_statements.side_effect = lambda thscode, period, limit: (
                [self._income_row(2025)] if period == "annual" else [self._income_row(2026, "Q2")]
            )
            service._rest_provider.get_balance_sheets.side_effect = lambda thscode, period, limit: (
                [{"fiscal_year": 2025, "fiscal_period": "FY", "assets_total": 300e8,
                  "total_debt": 50e8, "holder_equity_total": 250e8}]
                if period == "annual" else
                [{"fiscal_year": 2026, "fiscal_period": "Q2", "assets_total": 310e8,
                  "total_debt": 47e8, "holder_equity_total": 260e8}]
            )
            service._rest_provider.get_cash_flow_statements.side_effect = lambda thscode, period, limit: (
                [{"fiscal_year": 2025, "fiscal_period": "FY", "act_cash_flow_net": 60e8,
                  "invest_cash_flow_net": -30e8, "financing_cash_flow_net": -70e8}]
                if period == "annual" else
                [{"fiscal_year": 2026, "fiscal_period": "Q2", "act_cash_flow_net": 35e8,
                  "invest_cash_flow_net": -10e8, "financing_cash_flow_net": -20e8}]
            )
            service._rest_provider.get_financial_indicators.return_value = None
            service._rest_provider.get_valuation_snapshot.return_value = []
            overview = service.get_financial_overview("600519.SH")
            self.assertTrue(overview["ok"])
            metrics_by_key = {metric["key"]: metric for metric in overview["trend"]["metrics"]}
            self.assertIn("assets_total", metrics_by_key)
            self.assertIn("act_cash_flow_net", metrics_by_key)
            # Income-statement metrics and balance-sheet/cash-flow metrics
            # are tagged into separate groups (rendered as two tab rows).
            self.assertEqual(metrics_by_key["operating_income"]["group"], "利润表")
            self.assertEqual(metrics_by_key["assets_total"]["group"], "资产负债表 · 现金流量表")
            # periods: [2025 FY, 2026 Q2] -- annual row first, interim second.
            self.assertEqual(metrics_by_key["assets_total"]["values"], [300.0, 310.0])
            self.assertEqual(metrics_by_key["act_cash_flow_net"]["values"], [60.0, 35.0])

    def test_balance_sheet_fetch_failure_degrades_gracefully(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            service._rest_provider = Mock()
            service._rest_provider.get_income_statements.side_effect = lambda thscode, period, limit: (
                [self._income_row(2025)] if period == "annual" else []
            )
            service._rest_provider.get_balance_sheets.side_effect = RuntimeError("vendor down")
            service._rest_provider.get_cash_flow_statements.side_effect = RuntimeError("vendor down")
            service._rest_provider.get_financial_indicators.return_value = None
            service._rest_provider.get_valuation_snapshot.return_value = []
            overview = service.get_financial_overview("600519.SH")
            self.assertTrue(overview["ok"])
            metrics_by_key = {metric["key"]: metric for metric in overview["trend"]["metrics"]}
            # Income-statement metrics still populate...
            self.assertEqual(metrics_by_key["operating_income"]["values"], [100.0])
            # ...but the balance-sheet/cash-flow ones just come back empty.
            self.assertEqual(metrics_by_key["assets_total"]["values"], [None])


class IndexQuotesTests(unittest.TestCase):
    """get_index_quotes drives the 指数行情 page: a batched snapshot call for
    TRACKED_INDICES plus one history call per index, both independently
    cached and both degrading gracefully instead of raising."""

    def test_get_index_quotes_maps_snapshot_and_history_per_tracked_index(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            service._rest_provider = Mock()
            service._rest_provider.get_index_snapshot.return_value = [
                {"thscode": "000300.SH", "last_price": 4553.99, "price_change": -57.45,
                 "price_change_ratio_pct": -1.25, "open_price": 4581.51, "high_price": 4583.27,
                 "low_price": 4534.39, "volume": 100, "turnover": 200},
            ]
            service._rest_provider.get_index_history.return_value = [
                {"date_ms": 1735689600000, "open_price": 4480.0, "high_price": 4510.0,
                 "low_price": 4470.0, "close_price": 4500.0, "volume": 1000},
                {"date_ms": 1735776000000, "open_price": 4500.0, "high_price": 4560.0,
                 "low_price": 4495.0, "close_price": 4553.99, "volume": 1200},
            ]
            view = service.get_index_quotes()
            self.assertTrue(view["ok"])
            self.assertEqual(len(view["indices"]), len(TRACKED_INDICES))
            hs300 = next(item for item in view["indices"] if item["thscode"] == "000300.SH")
            self.assertEqual(hs300["name"], "沪深300")
            self.assertEqual(hs300["last_price"], 4553.99)
            self.assertTrue(hs300["history"]["ok"])
            self.assertEqual([bar["close"] for bar in hs300["history"]["bars"]], [4500.0, 4553.99])
            self.assertEqual(hs300["history"]["bars"][0]["date"], "2025-01-01")
            self.assertEqual(hs300["history"]["bars"][1]["volume"], 1200)
            # An index the snapshot response didn't include (a partial vendor
            # response) still gets a row -- just with null quote fields,
            # not silently dropped from the fixed TRACKED_INDICES list.
            other = next(item for item in view["indices"] if item["thscode"] != "000300.SH")
            self.assertIsNone(other["last_price"])

    def test_get_index_quotes_snapshot_is_cached_across_calls(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            service._rest_provider = Mock()
            service._rest_provider.get_index_snapshot.return_value = []
            service._rest_provider.get_index_history.return_value = []
            service.get_index_quotes()
            service.get_index_quotes()
            service._rest_provider.get_index_snapshot.assert_called_once()

    def test_get_index_quotes_snapshot_failure_degrades_gracefully(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            service._rest_provider = Mock()
            service._rest_provider.get_index_snapshot.side_effect = RuntimeError("vendor down")
            view = service.get_index_quotes()
            self.assertFalse(view["ok"])
            self.assertEqual(view["indices"], [])

    def test_get_index_quotes_per_index_history_failure_only_drops_that_chart(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            service._rest_provider = Mock()
            service._rest_provider.get_index_snapshot.return_value = [
                {"thscode": code, "last_price": 100.0} for code, _name in TRACKED_INDICES
            ]
            service._rest_provider.get_index_history.side_effect = RuntimeError("vendor down")
            view = service.get_index_quotes()
            self.assertTrue(view["ok"])
            for item in view["indices"]:
                self.assertFalse(item["history"]["ok"])
                self.assertEqual(item["history"]["bars"], [])


class ThemeIndexRankingsTests(unittest.TestCase):
    """get_theme_index_rankings powers 指数行情's 题材热度 tab -- the catalog
    itself (concept_catalog/industry_catalog) is a pure local read (already
    synced for theme classification elsewhere), only the snapshot is a
    remote call, batched to stay under the vendor's undocumented ~600-650
    thscode ceiling (see the method's own docstring)."""

    def test_get_theme_index_catalog_combines_concept_and_industry_rows(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            service.market_cache.replace_concept_catalog([{"thscode": "885517.TI", "name": "机器人概念"}])
            service.market_cache.replace_industry_catalog([
                {"thscode": "881101.TI", "name": "种植业与林业", "level": 1},
                {"thscode": "884001.TI", "name": "种子生产", "level": 2},
            ])
            catalog = service.market_cache.get_theme_index_catalog()
            by_code = {row["thscode"]: row for row in catalog}
            self.assertEqual(by_code["885517.TI"], {"thscode": "885517.TI", "name": "机器人概念", "kind": "concept", "level": None})
            self.assertEqual(by_code["881101.TI"]["kind"], "industry")
            self.assertEqual(by_code["881101.TI"]["level"], 1)
            self.assertEqual(by_code["884001.TI"]["level"], 2)

    def test_get_theme_index_rankings_batches_snapshot_calls(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            # 2 codes with CHUNK_SIZE=300 in the real implementation only
            # ever needs one batch -- this just proves the merge/shape is
            # right; the batching-past-one-chunk behavior is covered by the
            # next test instead (mocking 300+ codes here would be noisy).
            service.market_cache.replace_concept_catalog([{"thscode": "885517.TI", "name": "机器人概念"}])
            service.market_cache.replace_industry_catalog([{"thscode": "881101.TI", "name": "种植业与林业", "level": 1}])
            service._rest_provider = Mock()
            service._rest_provider.get_index_snapshot.return_value = [
                {"thscode": "885517.TI", "last_price": 3896.13, "price_change_ratio_pct": -0.17, "turnover": 328078340000},
                {"thscode": "881101.TI", "last_price": 1200.0, "price_change_ratio_pct": 1.5, "turnover": 5000000},
            ]
            view = service.get_theme_index_rankings()
            self.assertTrue(view["ok"])
            self.assertEqual(len(view["rows"]), 2)
            robot = next(item for item in view["rows"] if item["thscode"] == "885517.TI")
            self.assertEqual(robot["kind"], "concept")
            self.assertEqual(robot["turnover"], 328078340000)
            service._rest_provider.get_index_snapshot.assert_called_once()

    def test_get_theme_index_rankings_splits_into_chunks_past_chunk_size(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            codes = [f"{900000 + i}.TI" for i in range(350)]
            service.market_cache.replace_concept_catalog([{"thscode": code, "name": code} for code in codes])
            service._rest_provider = Mock()
            service._rest_provider.get_index_snapshot.side_effect = lambda batch: [
                {"thscode": code, "last_price": 1.0} for code in batch
            ]
            view = service.get_theme_index_rankings()
            self.assertTrue(view["ok"])
            self.assertEqual(len(view["rows"]), 350)
            # 350 codes at CHUNK_SIZE=300 -> two calls (300 + 50), not one.
            self.assertEqual(service._rest_provider.get_index_snapshot.call_count, 2)
            call_sizes = sorted(len(call.args[0]) for call in service._rest_provider.get_index_snapshot.call_args_list)
            self.assertEqual(call_sizes, [50, 300])

    def test_get_theme_index_rankings_one_chunk_failing_only_drops_that_chunk(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            codes = [f"{900000 + i}.TI" for i in range(350)]
            service.market_cache.replace_concept_catalog([{"thscode": code, "name": code} for code in codes])
            service._rest_provider = Mock()

            def flaky_snapshot(batch):
                if len(batch) == 300:
                    raise RuntimeError("vendor down for this chunk")
                return [{"thscode": code, "last_price": 1.0} for code in batch]

            service._rest_provider.get_index_snapshot.side_effect = flaky_snapshot
            view = service.get_theme_index_rankings()
            self.assertTrue(view["ok"])
            self.assertEqual(len(view["rows"]), 50)

    def test_get_theme_index_rankings_snapshot_failure_degrades_gracefully(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            service.market_cache.replace_concept_catalog([{"thscode": "885517.TI", "name": "机器人概念"}])
            service._rest_provider = Mock()
            service._rest_provider.get_index_snapshot.side_effect = RuntimeError("vendor down")
            view = service.get_theme_index_rankings()
            self.assertFalse(view["ok"])
            self.assertEqual(view["rows"], [])

    def test_get_theme_index_rankings_is_cached_across_calls(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            service.market_cache.replace_concept_catalog([{"thscode": "885517.TI", "name": "机器人概念"}])
            service._rest_provider = Mock()
            service._rest_provider.get_index_snapshot.return_value = [{"thscode": "885517.TI", "last_price": 1.0}]
            service.get_theme_index_rankings()
            service.get_theme_index_rankings()
            service._rest_provider.get_index_snapshot.assert_called_once()


class ThemeIndexConstituentsTests(unittest.TestCase):
    """get_theme_index_constituents powers 题材热度's "成分股" list -- the
    reverse of concept/industry membership (theme -> its member stocks),
    with live close/change_pct layered on via the same batched-quote path
    (get_stock_research_market) the rest of the app already uses, not a
    separate index-vendor call."""

    def test_get_theme_index_constituents_returns_named_sorted_by_change(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            service.market_cache.upsert_symbols([
                {"thscode": "600519.SH", "ticker": "600519", "name": "贵州茅台", "exchange": "SH"},
                {"thscode": "000651.SZ", "ticker": "000651", "name": "格力电器", "exchange": "SZ"},
            ])
            service.market_cache.upsert_daily_bars([
                {"thscode": "600519.SH", "trade_date": "2026-08-20", "open": 1290, "high": 1295,
                 "low": 1285, "close": 1291.5, "volume": 100, "amount": 1000},
                {"thscode": "600519.SH", "trade_date": "2026-08-21", "open": 1291, "high": 1300,
                 "low": 1290, "close": 1300.0, "volume": 100, "amount": 1000},
                {"thscode": "000651.SZ", "trade_date": "2026-08-20", "open": 40, "high": 41,
                 "low": 39, "close": 40.0, "volume": 100, "amount": 1000},
                {"thscode": "000651.SZ", "trade_date": "2026-08-21", "open": 40, "high": 40,
                 "low": 38, "close": 38.0, "volume": 100, "amount": 1000},
            ], source="test")
            service.market_cache.replace_concept_members("885517.TI", "机器人概念", [
                {"thscode": "600519.SH"}, {"thscode": "000651.SZ"},
            ])
            # 收盘后、当天日线已入库：实时快照给空的即可（测试不联网）。
            with patch.object(
                service, "_market_session",
                return_value=({"today": "2026-08-21", "is_trading_day": True, "phase": "closed", "is_live": False}, None),
            ), patch.object(service, "_get_live_snapshot", return_value=([], None)):
                result = service.get_theme_index_constituents("885517.TI", "concept")
            self.assertTrue(result["ok"])
            self.assertEqual(len(result["rows"]), 2)
            # 贵州茅台 +0.66% beats 格力电器 -5.0% -- strongest mover first.
            self.assertEqual(result["rows"][0]["ticker"], "600519")
            self.assertEqual(result["rows"][0]["name"], "贵州茅台")
            self.assertEqual(result["rows"][1]["ticker"], "000651")

    def test_get_theme_index_constituents_empty_membership_returns_empty_ok(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            result = service.get_theme_index_constituents("999999.TI", "industry")
            self.assertTrue(result["ok"])
            self.assertEqual(result["rows"], [])

    def test_get_theme_index_constituents_uses_industry_membership_for_industry_kind(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            service.market_cache.upsert_symbols([
                {"thscode": "600519.SH", "ticker": "600519", "name": "贵州茅台", "exchange": "SH"},
            ])
            service.market_cache.upsert_daily_bars([
                {"thscode": "600519.SH", "trade_date": "2026-08-20", "open": 1290, "high": 1295,
                 "low": 1285, "close": 1291.5, "volume": 100, "amount": 1000},
            ], source="test")
            service.market_cache.replace_industry_members("881102.TI", "食品饮料", 1, [{"thscode": "600519.SH"}])
            # A same-thscode concept row under a DIFFERENT theme code must not
            # leak in when asking for the industry membership instead.
            service.market_cache.replace_concept_members("885517.TI", "机器人概念", [{"thscode": "600519.SH"}])
            with patch.object(
                service, "_market_session",
                return_value=({"today": "2026-08-20", "is_trading_day": True, "phase": "closed", "is_live": False}, None),
            ), patch.object(service, "_get_live_snapshot", return_value=([], None)):
                result = service.get_theme_index_constituents("881102.TI", "industry")
            self.assertEqual([row["ticker"] for row in result["rows"]], ["600519"])


class BreadthFactsTests(unittest.TestCase):
    """daily_stock_breadth_facts is the persisted per-ticker-per-day table
    that replaced _breadth_for_dates' old on-demand full-market forward-
    adjustment reconstruction (several seconds every time, even just to
    re-derive dates whose underlying daily_bars/adjustment_factors hadn't
    changed since the last time). compute_daily_breadth_facts is what
    daily_close calls once per settled day to extend it incrementally."""

    def test_first_ever_day_has_no_prior_reference(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            service.market_cache.upsert_daily_bars([
                {"thscode": "600000.SH", "trade_date": "2026-01-05", "open": 10, "high": 10.5,
                 "low": 9.8, "close": 10.2, "volume": 100, "amount": 1000},
            ], source="test")
            count = service.compute_daily_breadth_facts("2026-01-05")
            self.assertEqual(count, 1)
            fact = service.market_cache.get_latest_breadth_fact("600000.SH", "2026-01-06")
            self.assertEqual(fact["trading_day_no"], 1)
            self.assertEqual(fact["qfq_close"], 10.2)

    def test_second_day_references_first_days_stored_close(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            service.market_cache.upsert_daily_bars([
                {"thscode": "600000.SH", "trade_date": "2026-01-05", "open": 10, "high": 10.5,
                 "low": 9.8, "close": 10.2, "volume": 100, "amount": 1000},
                {"thscode": "600000.SH", "trade_date": "2026-01-06", "open": 10.2, "high": 10.8,
                 "low": 10.1, "close": 10.6, "volume": 100, "amount": 1000},
            ], source="test")
            service.compute_daily_breadth_facts("2026-01-05")
            service.compute_daily_breadth_facts("2026-01-06")
            rows = service.market_cache.run_readonly_sql(
                "SELECT trading_day_no, qfq_prior_close, reference_price FROM daily_stock_breadth_facts "
                "WHERE thscode='600000.SH' AND trade_date='2026-01-06'"
            )
            self.assertEqual(rows[0]["trading_day_no"], 2)
            self.assertAlmostEqual(rows[0]["qfq_prior_close"], 10.2)
            self.assertAlmostEqual(rows[0]["reference_price"], 10.2)

    def test_dividend_event_rescales_earlier_stored_qfq_close(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            service.market_cache.upsert_daily_bars([
                {"thscode": "600000.SH", "trade_date": "2026-01-05", "open": 20, "high": 20.5,
                 "low": 19.8, "close": 20.0, "volume": 100, "amount": 2000},
                {"thscode": "600000.SH", "trade_date": "2026-01-06", "open": 18.0, "high": 18.2,
                 "low": 17.9, "close": 18.0, "volume": 100, "amount": 1800},
            ], source="test")
            service.market_cache.upsert_adjustment_factors([
                {"thscode": "600000.SH", "ex_date": "2026-01-06", "dividend_per_share": 2},
            ])
            service.compute_daily_breadth_facts("2026-01-05")
            service.compute_daily_breadth_facts("2026-01-06")
            rows = {
                row["trade_date"]: row
                for row in service.market_cache.run_readonly_sql(
                    "SELECT CAST(trade_date AS VARCHAR) trade_date, qfq_close, reference_price "
                    "FROM daily_stock_breadth_facts WHERE thscode='600000.SH' ORDER BY trade_date"
                )
            }
            # factor = (20 - 2) / 20 = 0.9 -- the 01-05 row (before the
            # ex-date) gets rescaled; reference_price on the ex-date itself
            # is prior_close * factor = 20 * 0.9 = 18.
            self.assertAlmostEqual(rows["2026-01-05"]["qfq_close"], 18.0)
            self.assertAlmostEqual(rows["2026-01-06"]["reference_price"], 18.0)

    def test_aggregate_counts_up_down_flat(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            service.market_cache.upsert_breadth_facts([
                {"thscode": "600001.SH", "trade_date": "2026-01-06", "open": 1, "high": 1, "low": 1,
                 "close": 11.0, "qfq_close": 11.0, "qfq_prior_close": 10.0,
                 "reference_price": 10.0, "trading_day_no": 10},
                {"thscode": "600002.SH", "trade_date": "2026-01-06", "open": 1, "high": 1, "low": 1,
                 "close": 9.0, "qfq_close": 9.0, "qfq_prior_close": 10.0,
                 "reference_price": 10.0, "trading_day_no": 10},
                {"thscode": "600003.SH", "trade_date": "2026-01-06", "open": 1, "high": 1, "low": 1,
                 "close": 10.0, "qfq_close": 10.0, "qfq_prior_close": 10.0,
                 "reference_price": 10.0, "trading_day_no": 10},
            ])
            result = service._breadth_facts_aggregate(["2026-01-06"])
            row = result["2026-01-06"]
            self.assertEqual(row["total_count"], 3)
            self.assertEqual(row["up_count"], 1)
            self.assertEqual(row["down_count"], 1)
            self.assertEqual(row["flat_count"], 1)
            self.assertEqual(row["quality_status"], "reconstructed")

    def test_breadth_for_dates_uses_facts_table_when_present(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            service.market_cache.upsert_daily_bars([
                {"thscode": "600001.SH", "trade_date": "2026-01-06", "open": 1, "high": 1,
                 "low": 1, "close": 11.0, "volume": 1, "amount": 1},
            ], source="test")
            service.market_cache.upsert_breadth_facts([
                {"thscode": "600001.SH", "trade_date": "2026-01-06", "open": 1, "high": 1, "low": 1,
                 "close": 11.0, "qfq_close": 11.0, "qfq_prior_close": 10.0,
                 "reference_price": 10.0, "trading_day_no": 10},
            ])
            result, error = service._breadth_for_dates(["2026-01-06"])
            self.assertIsNone(error)
            self.assertEqual(result["2026-01-06"]["up_count"], 1)
            self.assertEqual(result["2026-01-06"]["total_count"], 1)

    def test_breadth_for_dates_falls_back_when_facts_table_missing_date(self):
        """A date with real daily_bars but no daily_stock_breadth_facts row
        yet (e.g. older history predating the backfill) must still produce
        a correct answer via the old reconstruction path, not an empty one."""
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            service.market_cache.upsert_daily_bars([
                {"thscode": "600001.SH", "trade_date": "2026-01-05", "open": 10, "high": 10,
                 "low": 10, "close": 10.0, "volume": 1, "amount": 1},
                {"thscode": "600001.SH", "trade_date": "2026-01-06", "open": 10, "high": 11,
                 "low": 10, "close": 11.0, "volume": 1, "amount": 1},
            ], source="test")
            result, error = service._breadth_for_dates(["2026-01-06"])
            self.assertIsNone(error)
            self.assertEqual(result["2026-01-06"]["up_count"], 1)

    def test_breadth_for_dates_skips_reconstruction_for_date_with_no_daily_bars(self):
        """A date with no daily_bars rows at all (e.g. "today" before the
        session settles) has nothing to reconstruct -- must not be handed
        to the expensive full-market SQL just to filter down to nothing."""
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            result, error = service._breadth_for_dates(["2026-01-06"])
            self.assertIsNone(error)
            self.assertNotIn("2026-01-06", result)


class EmotionStoreTests(unittest.TestCase):
    def test_snapshot_summary_and_persistence(self):
        # market_cache, not emotion_store — the closing snapshot moved to the
        # shared cache (see PROJECT_GUIDE.md §13): only the designated writer
        # instance ever captures it live, every other instance only reads it.
        with tempfile.TemporaryDirectory() as directory:
            store = MarketCacheStore(Path(directory) / "market-cache.duckdb")
            rows = [
                {"thscode": "000001.SZ", "price_change_ratio_pct": 1.2},
                {"thscode": "000002.SZ", "price_change_ratio_pct": -0.4},
                {"thscode": "000003.SZ", "price_change_ratio_pct": 0},
                {"thscode": "000004.SZ", "price_change_ratio_pct": None},
            ]
            store.save_snapshot(
                trade_date="2026-08-07",
                captured_at=datetime(2026, 8, 7, 15, 10, tzinfo=SHANGHAI),
                rows=rows,
                market_phase="post_market",
                source_timestamp=None,
                is_final=True,
                derived_counts={"broken_count": 7, "limit_down_count": 3, "note": "test"},
            )
            result = store.get_breadth(["2026-08-07"])["2026-08-07"]
            self.assertEqual((result["up_count"], result["down_count"]), (1, 1))
            self.assertEqual((result["flat_count"], result["invalid_count"]), (1, 1))
            self.assertEqual(result["quality_status"], "official_snapshot_final")
            self.assertEqual((result["broken_count"], result["limit_down_count"]), (7, 3))

    def test_final_snapshot_is_idempotent_at_database_level(self):
        with tempfile.TemporaryDirectory() as directory:
            store = MarketCacheStore(Path(directory) / "market-cache.duckdb")
            payload = dict(
                trade_date="2026-08-10",
                captured_at=datetime(2026, 8, 10, 15, 20, tzinfo=SHANGHAI),
                rows=[{"thscode": "600000.SH", "price_change_ratio_pct": 1.0}],
                market_phase="post_market",
                source_timestamp=None,
                is_final=True,
            )
            first = store.save_snapshot(**payload)
            second = store.save_snapshot(**payload)
            with store._connect() as connection:
                run_count = connection.execute(
                    "SELECT COUNT(*) FROM market_snapshot_runs WHERE trade_date = DATE '2026-08-10'"
                ).fetchone()[0]
            self.assertNotIn("already_saved", first)
            self.assertTrue(second["already_saved"])
            self.assertEqual(run_count, 1)

    def test_non_final_cleanup_preserves_final_and_reconstructed_data(self):
        with tempfile.TemporaryDirectory() as directory:
            store = MarketCacheStore(Path(directory) / "market-cache.duckdb")
            row = {"thscode": "000001.SZ", "price_change_ratio_pct": 1.0}
            store.save_snapshot(
                trade_date="2026-08-06",
                captured_at=datetime(2026, 8, 6, 10, 0, tzinfo=SHANGHAI),
                rows=[row],
                market_phase="morning",
                source_timestamp=None,
                is_final=False,
            )
            store.save_snapshot(
                trade_date="2026-08-07",
                captured_at=datetime(2026, 8, 7, 10, 0, tzinfo=SHANGHAI),
                rows=[row],
                market_phase="morning",
                source_timestamp=None,
                is_final=False,
            )
            store.save_snapshot(
                trade_date="2026-08-07",
                captured_at=datetime(2026, 8, 7, 15, 10, tzinfo=SHANGHAI),
                rows=[row],
                market_phase="post_market",
                source_timestamp=None,
                is_final=True,
            )
            store.save_reconstruction(
                "2026-08-05",
                {"total_count": 1, "tradable_total": 1, "up_count": 1},
                datetime(2026, 8, 8, 9, 0, tzinfo=SHANGHAI),
            )

            result = store.delete_non_final_snapshots()

            self.assertEqual(result, {"run_rows": 2, "breadth_rows": 1, "item_rows": 1, "item_dates": 1})
            breadth = store.get_breadth(["2026-08-05", "2026-08-06", "2026-08-07"])
            self.assertNotIn("2026-08-06", breadth)
            self.assertEqual(breadth["2026-08-05"]["source_type"], "historical_reconstruction")
            self.assertEqual(breadth["2026-08-07"]["quality_status"], "official_snapshot_final")
            with store._connect() as connection:
                item_dates = connection.execute(
                    "SELECT DISTINCT CAST(trade_date AS VARCHAR) FROM market_snapshot_items ORDER BY 1"
                ).fetchall()
            self.assertEqual(item_dates, [("2026-08-07",)])

    def test_limit_down_pool_round_trips_and_fully_replaces_by_date(self):
        with tempfile.TemporaryDirectory() as directory:
            store = MarketCacheStore(Path(directory) / "market-cache.duckdb")
            store.replace_limit_down_pool(
                "2026-08-21",
                [{"thscode": "600371.SH", "ticker": "600371", "name": "万向德农", "last_price": 7.74,
                  "price_change_ratio_pct": -10.0, "first_limit_time": "09:31", "last_limit_time": "14:20",
                  "turnover_ratio_pct": 10.14}],
                source_timestamp=1787241600000,
            )
            self.assertTrue(store.has_limit_down_pool("2026-08-21"))
            self.assertFalse(store.has_limit_down_pool("2026-08-20"))
            items, timestamp = store.get_limit_down_pool("2026-08-21")
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["ticker"], "600371")
            self.assertEqual(items[0]["last_limit_time"], "14:20")
            self.assertEqual(timestamp, 1787241600000)

            # A second replace for the SAME date must fully overwrite, not
            # accumulate — a stock no longer limit-down that day must not
            # linger from a stale earlier write.
            store.replace_limit_down_pool(
                "2026-08-21",
                [{"thscode": "000523.SZ", "ticker": "000523", "name": "红棉股份", "last_price": 3.18,
                  "price_change_ratio_pct": -9.9, "first_limit_time": "14:12", "last_limit_time": "14:12",
                  "turnover_ratio_pct": 8.07}],
                source_timestamp=1787241600001,
            )
            items, _ = store.get_limit_down_pool("2026-08-21")
            self.assertEqual([item["ticker"] for item in items], ["000523"])

    def test_limit_break_pool_round_trips_and_fully_replaces_by_date(self):
        with tempfile.TemporaryDirectory() as directory:
            store = MarketCacheStore(Path(directory) / "market-cache.duckdb")
            store.replace_limit_break_pool(
                "2026-08-21",
                [{"thscode": "688185.SH", "ticker": "688185", "name": "康希诺", "last_price": 77.32,
                  "price_change_ratio_pct": 20.0, "open_times": 13, "turnover_ratio_pct": 22.38,
                  "turnover": 1891019100}],
                source_timestamp=1787241600000,
            )
            self.assertTrue(store.has_limit_break_pool("2026-08-21"))
            items, timestamp = store.get_limit_break_pool("2026-08-21")
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["open_times"], 13)
            self.assertEqual(timestamp, 1787241600000)

    def test_dragon_tiger_round_trips_and_allows_multiple_rows_per_stock(self):
        with tempfile.TemporaryDirectory() as directory:
            store = MarketCacheStore(Path(directory) / "market-cache.duckdb")
            store.replace_dragon_tiger(
                "2026-08-21",
                [
                    {"thscode": "300413.SZ", "ticker": "300413", "name": "芒果超媒", "change_pct": 0.2,
                     "net_value": 188265081.26, "net_rate": 0.0674, "buy_value": 518539034.36,
                     "sell_value": 330273953.1, "org_net_value": -108342118, "hot_money_net_value": 50157218,
                     "hot_rank": 8, "range_days": 1, "limit_reason": "AIGC长剧+AI应用+微短剧",
                     "concept_names": "文化传媒概念+短剧游戏", "hot_money_names": "宁波桑田路+欢乐海岸"},
                    # Same stock, a second listing reason on the same day (a
                    # 3-day cumulative threshold alongside the 1-day one
                    # above) -- must NOT collide with the row above.
                    {"thscode": "300413.SZ", "ticker": "300413", "name": "芒果超媒", "change_pct": 0.2,
                     "net_value": 158146429.42, "net_rate": 0.0408, "buy_value": 674243127.1,
                     "sell_value": 516096697.68, "org_net_value": -108342118, "hot_money_net_value": None,
                     "hot_rank": 8, "range_days": 3, "limit_reason": "AIGC长剧+AI应用+微短剧",
                     "concept_names": "文化传媒概念+短剧游戏"},
                ],
                source_timestamp=1787241600000,
            )
            self.assertTrue(store.has_dragon_tiger("2026-08-21"))
            self.assertFalse(store.has_dragon_tiger("2026-08-20"))
            items, timestamp = store.get_dragon_tiger("2026-08-21")
            self.assertEqual(len(items), 2)
            self.assertEqual({item["range_days"] for item in items}, {1, 3})
            self.assertEqual(timestamp, 1787241600000)
            # Sorted by net_value descending.
            self.assertEqual(items[0]["range_days"], 1)
            self.assertIsNone(items[1]["hot_money_net_value"])
            self.assertEqual(items[0]["hot_money_names"], "宁波桑田路+欢乐海岸")
            self.assertIsNone(items[1]["hot_money_names"])

            # A second replace for the SAME date must fully overwrite.
            store.replace_dragon_tiger(
                "2026-08-21",
                [{"thscode": "600127.SH", "ticker": "600127", "name": "金健米业", "net_value": -93264748.11,
                  "range_days": 3, "hot_money_net_value": -84751999.91}],
                source_timestamp=1787241600001,
            )
            items, _ = store.get_dragon_tiger("2026-08-21")
            self.assertEqual([item["ticker"] for item in items], ["600127"])

    def test_dragon_tiger_history_returns_trade_date_as_a_string(self):
        """trade_date is a real DATE column -- a bare python date object
        isn't JSON-serializable, and get_dragon_tiger's own SELECT never
        happens to return this column at all, so this was the first call
        site to actually hit that (a real 500 on the quote page, not a
        theoretical concern)."""
        with tempfile.TemporaryDirectory() as directory:
            store = MarketCacheStore(Path(directory) / "market-cache.duckdb")
            store.replace_dragon_tiger(
                "2026-08-21",
                [{"thscode": "300413.SZ", "ticker": "300413", "name": "芒果超媒", "net_value": 188265081.26,
                  "range_days": 1}],
                source_timestamp=None,
            )
            events = store.get_dragon_tiger_history("300413.SZ")
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["trade_date"], "2026-08-21")
            self.assertIsInstance(events[0]["trade_date"], str)
            json.dumps(events)  # must not raise

    def test_trend_breadth_persists_current_previous_and_ranked_signals(self):
        # market_cache, not emotion_store — trend breadth moved to the shared
        # cache since it's the same for every user (see PROJECT_GUIDE.md §13).
        with tempfile.TemporaryDirectory() as directory:
            store = MarketCacheStore(Path(directory) / "market-cache.duckdb")

            def summary(date_text, high):
                return {
                    "trade_date": date_text,
                    "traded_count": 5500,
                    "eligible_50": 5400, "new_high_50": high, "new_low_50": 4,
                    "eligible_120": 5300, "new_high_120": 20, "new_low_120": 3,
                    "eligible_250": 5100, "new_high_250": 10, "new_low_250": 2,
                    "eligible_ma20": 5450, "above_ma20": 3000,
                    "eligible_ma50": 5400, "above_ma50": 2800,
                    "eligible_ma120": 5300, "above_ma120": 2500,
                    "turnover": 1_800_000_000_000,
                    "turnover_ma20": 1_500_000_000_000,
                }

            store.save_trend_breadth(
                [summary("2026-08-07", 80), summary("2026-08-06", 70)],
                [{
                    "thscode": "600000.SH", "ticker": "600000", "name": "浦发银行",
                    "signal_side": "high", "close_price": 12.3, "change_pct": 2.1,
                    "amount": 2_000_000_000, "new_high_50": True,
                    "new_high_120": False, "new_high_250": False,
                    "new_low_50": False, "new_low_120": False, "new_low_250": False,
                }],
                calculated_at=datetime(2026, 8, 9, 9, 0, tzinfo=SHANGHAI),
                source_last_date="2026-08-07",
                calculation_version="trend_breadth_test",
            )

            result = store.get_trend_breadth("2026-08-07", "trend_breadth_test")
            self.assertEqual(result["current"]["new_high_50"], 80)
            self.assertEqual(str(result["previous"]["trade_date"]), "2026-08-06")
            self.assertEqual(result["signals"][0]["name"], "浦发银行")

    def test_daily_close_job_status_is_upserted_by_trade_date(self):
        with tempfile.TemporaryDirectory() as directory:
            store = EmotionStore(Path(directory) / "emotion.duckdb")
            started = datetime(2026, 8, 10, 16, 30, tzinfo=SHANGHAI)
            store.start_daily_close_job("2026-08-10", started)
            first = store.update_daily_close_job(
                "2026-08-10",
                status="pending",
                stage="market_sync",
                updated_at=started,
                finished_at=started,
                sync_decision="SKIP",
                source_last_date="2026-08-07",
                error="upstream pending",
            )
            store.start_daily_close_job("2026-08-10", started)
            second = store.get_daily_close_job("2026-08-10")

            self.assertEqual(first["source_last_date"], "2026-08-07")
            self.assertEqual(second["attempt_count"], 2)
            self.assertEqual(second["status"], "running")


class LadderCalendarStoreTests(unittest.TestCase):
    """连板天梯/交易日历 used to be plain JSON files (data/limit-up-ladder.json,
    data/trading-calendar.json) that got accidentally git-tracked, so every
    deploy's `git checkout -f` silently reset them to a stale committed
    snapshot. Migrated into market-cache.duckdb, same as everything else
    this store holds. These tests prove the core structural property the
    migration is actually for: per-date writes (ladder) and upsert-only
    writes (calendar) mean a narrower/regressed refresh response can never
    overwrite already-good data with worse data — not because of an added
    guard, but because there's no "whole cache blob" left to regress."""

    TWO_BOARD_STOCK = {
        "thscode": "600519.SH", "ticker": "600519", "name": "贵州茅台",
        "board_num": 2, "seal_nextday": True, "sign_level": 0,
    }

    def test_replace_ladder_for_date_only_touches_that_date(self):
        with tempfile.TemporaryDirectory() as directory:
            store = MarketCacheStore(Path(directory) / "market-cache.duckdb")
            store.replace_ladder_for_date(
                "2026-08-21", {"two_board": [self.TWO_BOARD_STOCK]}, source_timestamp=1,
            )
            store.replace_ladder_for_date(
                "2026-08-24",
                {"two_board": [{**self.TWO_BOARD_STOCK, "thscode": "000001.SZ", "ticker": "000001", "name": "平安银行"}]},
                source_timestamp=2,
            )
            items, _ = store.get_ladder_window(days=30)
            by_date = {item["date"]: item for item in items}
            self.assertEqual(by_date["2026-08-21"]["boards"]["two_board"][0]["ticker"], "600519")
            self.assertEqual(by_date["2026-08-24"]["boards"]["two_board"][0]["ticker"], "000001")

    def test_replace_ladder_for_date_is_a_full_replacement_within_one_date(self):
        with tempfile.TemporaryDirectory() as directory:
            store = MarketCacheStore(Path(directory) / "market-cache.duckdb")
            store.replace_ladder_for_date(
                "2026-08-21",
                {"two_board": [
                    self.TWO_BOARD_STOCK,
                    {**self.TWO_BOARD_STOCK, "thscode": "000001.SZ", "ticker": "000001", "name": "平安银行"},
                ]},
                source_timestamp=1,
            )
            store.replace_ladder_for_date(
                "2026-08-21", {"two_board": [self.TWO_BOARD_STOCK]}, source_timestamp=2,
            )
            items, _ = store.get_ladder_window(days=30)
            self.assertEqual(len(items[0]["boards"]["two_board"]), 1)

    def test_get_ladder_window_preserves_row_order(self):
        with tempfile.TemporaryDirectory() as directory:
            store = MarketCacheStore(Path(directory) / "market-cache.duckdb")
            stocks = [
                {**self.TWO_BOARD_STOCK, "thscode": f"{code}.SZ", "ticker": code, "name": code}
                for code in ("000003", "000001", "000002")
            ]
            store.replace_ladder_for_date("2026-08-21", {"two_board": stocks}, source_timestamp=1)
            items, _ = store.get_ladder_window(days=30)
            self.assertEqual(
                [s["ticker"] for s in items[0]["boards"]["two_board"]],
                ["000003", "000001", "000002"],
            )

    def test_get_ladder_window_shape_and_ordering(self):
        with tempfile.TemporaryDirectory() as directory:
            store = MarketCacheStore(Path(directory) / "market-cache.duckdb")
            for date_text in ("2026-08-19", "2026-08-20", "2026-08-21"):
                store.replace_ladder_for_date(
                    date_text, {"two_board": [self.TWO_BOARD_STOCK]}, source_timestamp=1,
                )
            items, timestamp = store.get_ladder_window(days=30)
            self.assertEqual([item["date"] for item in items], ["2026-08-21", "2026-08-20", "2026-08-19"])
            self.assertEqual(timestamp, 1)
            self.assertEqual(set(items[0]["boards"].keys()), {"two_board"})

    def test_upsert_trading_calendar_never_removes_dates(self):
        with tempfile.TemporaryDirectory() as directory:
            store = MarketCacheStore(Path(directory) / "market-cache.duckdb")
            store.upsert_trading_calendar(["2026-08-19", "2026-08-20", "2026-08-21"])
            # A narrower/regressed refresh response — must not lose earlier dates.
            store.upsert_trading_calendar(["2026-08-20"])
            self.assertEqual(
                sorted(store.get_trading_calendar_dates()),
                ["2026-08-19", "2026-08-20", "2026-08-21"],
            )

    def test_has_trading_calendar_reflects_emptiness(self):
        with tempfile.TemporaryDirectory() as directory:
            store = MarketCacheStore(Path(directory) / "market-cache.duckdb")
            self.assertFalse(store.has_trading_calendar())
            store.upsert_trading_calendar(["2026-08-21"])
            self.assertTrue(store.has_trading_calendar())


class LadderCalendarServiceTests(unittest.TestCase):
    """MarketDataService-level: proves the production incident (a narrower
    live refresh silently losing already-cached recent dates) cannot recur
    under the new per-date/upsert-only DB design, and that the read-only
    multi-instance guard (a new addition — see PROJECT_GUIDE.md §13, the
    multi-instance path is code-ready but not yet actually deployed) works."""

    def _ladder_response(self, dates: list[str]) -> dict:
        return {
            "timestamp": 1,
            "window": {},
            "items": [
                {"date": d, "boards": {"two_board": [
                    {"thscode": "600519.SH", "ticker": "600519", "name": "贵州茅台",
                     "board_num": 2, "seal_nextday": True, "sign_level": 0},
                ]}}
                for d in dates
            ],
        }

    def test_refresh_ladder_narrower_second_response_does_not_lose_older_dates(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            service._rest_provider = Mock()
            service._rest_provider.get_limit_up_ladder.return_value = self._ladder_response(
                ["2026-08-19", "2026-08-20", "2026-08-21"],
            )
            service._refresh_ladder()
            # Simulates the real incident: upstream's own rolling window
            # hadn't caught up yet, so this response only reports the
            # single newest date.
            service._rest_provider.get_limit_up_ladder.return_value = self._ladder_response(["2026-08-21"])
            service._refresh_ladder()
            dates = service.market_cache.get_ladder_dates()
            self.assertEqual(sorted(dates), ["2026-08-19", "2026-08-20", "2026-08-21"])

    def test_refresh_calendar_narrower_second_response_does_not_lose_older_dates(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            service._rest_provider = Mock()
            service._rest_provider.get_trading_calendar.return_value = [
                "2026-08-19", "2026-08-20", "2026-08-21",
            ]
            service._refresh_calendar()
            service._rest_provider.get_trading_calendar.return_value = ["2026-08-21"]
            service._refresh_calendar()
            dates = service.market_cache.get_trading_calendar_dates()
            self.assertEqual(sorted(dates), ["2026-08-19", "2026-08-20", "2026-08-21"])

    def test_refresh_ladder_read_only_instance_is_a_noop(self):
        with tempfile.TemporaryDirectory() as directory:
            cache_path = Path(directory) / "market-cache.duckdb"
            MarketCacheStore(cache_path)  # initializes a real, valid, empty DB
            service = MarketDataService(
                Path(directory), market_cache_path=cache_path, market_cache_writable=False,
            )
            service._rest_provider = Mock()
            service._refresh_ladder()
            service._rest_provider.get_limit_up_ladder.assert_not_called()

    def test_refresh_calendar_read_only_instance_is_a_noop(self):
        with tempfile.TemporaryDirectory() as directory:
            cache_path = Path(directory) / "market-cache.duckdb"
            MarketCacheStore(cache_path)  # initializes a real, valid, empty DB
            service = MarketDataService(
                Path(directory), market_cache_path=cache_path, market_cache_writable=False,
            )
            service._rest_provider = Mock()
            service._refresh_calendar()
            service._rest_provider.get_trading_calendar.assert_not_called()

    def test_load_calendar_dates_first_run_refreshes_even_without_explicit_refresh_flag(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            service._rest_provider = Mock()
            service._rest_provider.get_trading_calendar.return_value = ["2026-08-21"]
            dates, error = service._load_calendar_dates(refresh=False)
            self.assertEqual(dates, ["2026-08-21"])
            self.assertIsNone(error)
            service._rest_provider.get_trading_calendar.assert_called_once()

    def test_load_envelopes_raises_when_ladder_table_is_empty(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            service._rest_provider = Mock()
            service._rest_provider.get_trading_calendar.return_value = ["2026-08-21"]
            with self.assertRaisesRegex(MarketDataError, "没有可用的连板天梯数据"):
                service._load_envelopes(None, False)


class DailyCloseRunnerTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.service = MarketDataService(Path(self.directory.name))
        self.plan_store = DailyPlanStore(Path(self.directory.name) / "market-emotion.duckdb")
        self.now = datetime(2026, 8, 10, 16, 30, tzinfo=SHANGHAI)
        self.runner = DailyCloseRunner(self.service, self.plan_store, now_factory=lambda: self.now)
        self.session = {
            "today": "2026-08-10",
            "now": self.now,
            "is_trading_day": True,
            "phase": "post_market",
            "is_final": True,
            "is_live": False,
        }
        self.service._market_session = Mock(return_value=(self.session, None))

        def finalize(_session, refresh):
            self.service.market_cache.save_snapshot(
                trade_date="2026-08-10",
                captured_at=self.now,
                rows=[{"thscode": "600000.SH", "price_change_ratio_pct": 1.0}],
                market_phase="post_market",
                source_timestamp=None,
                is_final=True,
            )
            return None, None

        self.service._current_snapshot_breadth = Mock(side_effect=finalize)
        self.service.get_dashboard = Mock(
            return_value={
                "fatal_error": None,
                "theme_strength": {"available": True},
                "warnings": [],
            }
        )
        self.service.get_trend_breadth = Mock(return_value={"available": True})

    def tearDown(self):
        self.directory.cleanup()

    def test_complete_daily_close_is_persisted(self):
        self.runner._run_market_sync = Mock(
            return_value={"daily_bars": {"dump_type": "INCREMENTAL", "last_covered_date": "2026-08-10"}}
        )

        result = self.runner.run()

        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["sync_decision"], "INCREMENTAL")
        self.assertEqual(result["source_last_date"], "2026-08-10")
        self.assertTrue(result["details"]["snapshot_final"])
        self.service.get_trend_breadth.assert_called_once_with("2026-08-10", refresh=True)

    def test_daily_close_skips_vcp_scan_when_feature_disabled(self):
        """Disabling VCP must skip the whole-market scan (not just discard
        its result) and must never let a scan failure -- there's nothing
        left to fail, since it's never attempted -- take down the rest of
        daily-close."""
        self.plan_store.update_feature_setting(feature_key="vcp_strategy", enabled=False)
        self.runner._run_market_sync = Mock(
            return_value={"daily_bars": {"dump_type": "INCREMENTAL", "last_covered_date": "2026-08-10"}}
        )
        self.service.compute_vcp_candidates = Mock(side_effect=AssertionError("must not be called"))

        result = self.runner.run()

        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["details"]["vcp_candidate_count"], 0)
        self.service.compute_vcp_candidates.assert_not_called()

    def test_daily_close_runs_every_enabled_local_screener_strategy(self):
        """Every registered strategy defaults enabled (see plan_store's own
        seed rows) -- daily-close must actually compute and persist each one
        without needing a settings trip first."""
        self.runner._run_market_sync = Mock(
            return_value={"daily_bars": {"dump_type": "INCREMENTAL", "last_covered_date": "2026-08-10"}}
        )

        result = self.runner.run()

        self.assertEqual(result["status"], "complete")
        for strategy_key in SCREENER_STRATEGIES:
            self.assertIn(strategy_key, result["details"]["screener_candidate_counts"])
            state = self.service.market_cache.get_sync_state(f"screener_{strategy_key}")
            self.assertEqual(str(state["last_covered_date"]), "2026-08-10")

    def test_daily_close_skips_a_disabled_local_screener_strategy(self):
        # Disable every registered strategy, not just one -- this is asserting
        # "off means never called" in general, not about any one specific key.
        for strategy_key in SCREENER_STRATEGIES:
            self.plan_store.update_feature_setting(feature_key=f"{strategy_key}_strategy", enabled=False)
        self.runner._run_market_sync = Mock(
            return_value={"daily_bars": {"dump_type": "INCREMENTAL", "last_covered_date": "2026-08-10"}}
        )
        self.service.compute_screener_candidates = Mock(side_effect=AssertionError("must not be called"))

        result = self.runner.run()

        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["details"]["screener_candidate_counts"], {})
        self.service.compute_screener_candidates.assert_not_called()

    def test_daily_close_survives_a_local_screener_strategy_raising(self):
        """One strategy's own failure is a warning, not a fatal error -- soft-
        fail like 跌停池/炸板池, deliberately NOT hard-fail like VCP's own
        dedicated stage (see this stage's own comment for why)."""
        self.runner._run_market_sync = Mock(
            return_value={"daily_bars": {"dump_type": "INCREMENTAL", "last_covered_date": "2026-08-10"}}
        )
        self.service.compute_screener_candidates = Mock(side_effect=RuntimeError("boom"))

        result = self.runner.run()

        self.assertEqual(result["status"], "complete")
        self.assertTrue(any("扫描失败" in warning for warning in result["details"]["warnings"]))

    # 二进三候选 syncing moved out of daily-close entirely (see
    # PROJECT_GUIDE.md §10 — daily-close should only touch public data);
    # the equivalent coverage now lives in DailyPlanTests against
    # get_strategy_workspace, the lazy backfill's actual new home.

    def test_daily_close_stays_pending_until_remote_daily_is_published(self):
        self.runner._run_market_sync = Mock(
            return_value={"daily_bars": {"dump_type": "SKIP", "last_covered_date": "2026-08-07"}}
        )

        result = self.runner.run()

        self.assertEqual(result["status"], "pending")
        self.assertEqual(result["source_last_date"], "2026-08-07")
        self.assertIn("稍后重试", result["error"])
        self.service.get_trend_breadth.assert_not_called()

    def test_read_only_daily_close_stays_pending_until_writer_captures_snapshot(self):
        """On a read-only instance (see MarketCacheStore.read_only), daily-close
        can never capture the closing snapshot itself — it should degrade to
        pending and wait for the writer instance, not report a hard failure."""
        self.service.market_cache.read_only = True
        # Exercise the real _current_snapshot_breadth (not the setUp mock)
        # so the read-only guard actually runs.
        self.service._current_snapshot_breadth = MarketDataService._current_snapshot_breadth.__get__(self.service)
        self.service._fetch_full_snapshot = Mock()
        self.runner._run_market_sync = Mock(
            return_value={"daily_bars": {"dump_type": "INCREMENTAL", "last_covered_date": "2026-08-10"}}
        )

        result = self.runner.run()

        self.assertEqual(result["status"], "pending")
        self.assertEqual(result["stage"], "snapshot")
        self.assertIn("主账户同步", result["error"])
        self.service._fetch_full_snapshot.assert_not_called()

    def test_non_trading_day_is_skipped_without_remote_calls(self):
        self.session["is_trading_day"] = False
        self.runner._run_market_sync = Mock()

        result = self.runner.run()

        self.assertEqual(result["status"], "skipped")
        self.service._current_snapshot_breadth.assert_not_called()
        self.runner._run_market_sync.assert_not_called()

    def test_historical_backfill_reuses_existing_snapshot_without_fetching_current_quote(self):
        self.service.market_cache.save_snapshot(
            trade_date="2026-08-07",
            captured_at=self.now,
            rows=[{"thscode": "600000.SH", "price_change_ratio_pct": 1.0}],
            market_phase="post_market",
            source_timestamp=None,
            is_final=True,
        )
        self.service._load_calendar_dates = Mock(return_value=(["2026-08-10", "2026-08-07"], None))
        self.runner._run_market_sync = Mock(
            return_value={"daily_bars": {"dump_type": "INCREMENTAL", "last_covered_date": "2026-08-10"}}
        )

        result = self.runner.run("2026-08-07")

        self.assertEqual(result["status"], "complete")
        self.assertTrue(result["details"]["historical_backfill"])
        self.service._current_snapshot_breadth.assert_not_called()
        self.service.get_dashboard.assert_called_once_with(requested_date="2026-08-07", refresh=True)

    def test_completed_daily_close_is_a_noop_on_later_timer_runs(self):
        self.runner._run_market_sync = Mock(
            return_value={"daily_bars": {"dump_type": "INCREMENTAL", "last_covered_date": "2026-08-10"}}
        )
        first = self.runner.run()
        self.runner._run_market_sync.reset_mock()

        second = self.runner.run()

        self.assertEqual(first["status"], "complete")
        self.assertTrue(second["already_complete"])
        self.assertEqual(second["attempt_count"], 1)
        self.runner._run_market_sync.assert_not_called()


class DailyPlanAuctionContextTests(unittest.TestCase):
    def test_within_auction_window_shows_live_auction_price(self):
        items = [{"ticker": "600519", "thscode": "600519.SH"}]
        with patch.object(
            app_main.market_data, "get_auction_snapshot",
            return_value={"600519.SH": {"thscode": "600519.SH", "auction_price": 1291.5, "auction_pct": 0.66}},
        ) as mocked:
            result = app_main._daily_plan_auction_context(
                items, now=datetime(2026, 8, 24, 9, 20, tzinfo=SHANGHAI),
            )
        mocked.assert_called_once_with(["600519.SH"], stage="live")
        self.assertEqual(result["600519"], {"label": "竞价", "price": 1291.5, "pct": 0.66})

    def test_after_auction_window_shows_settled_open_price_instead(self):
        items = [{"ticker": "600519", "thscode": "600519.SH"}]
        with patch.object(
            app_main.market_data, "get_stock_research_market",
            return_value={"facts": {"600519": {"open": 1291.5}}},
        ) as mocked:
            result = app_main._daily_plan_auction_context(
                items, now=datetime(2026, 8, 24, 9, 26, tzinfo=SHANGHAI),
            )
        mocked.assert_called_once_with(["600519"])
        self.assertEqual(result["600519"], {"label": "开盘", "price": 1291.5, "pct": None})

    def test_ticker_less_items_are_ignored(self):
        self.assertEqual(app_main._daily_plan_auction_context([{"thscode": "600519.SH"}]), {})

    def test_no_planned_items_returns_empty_without_calling_the_provider(self):
        self.assertEqual(app_main._daily_plan_auction_context([]), {})


class MarketSessionTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.service = MarketDataService(Path(self.directory.name))

    def tearDown(self):
        self.directory.cleanup()

    def _calendar(self, dates):
        self.service._load_calendar_dates = lambda refresh=False: (dates, None)

    def test_weekend_uses_closed_phase(self):
        self._calendar(["2026-08-07"])
        session, _ = self.service._market_session(
            ["2026-08-07"], now=datetime(2026, 8, 9, 10, 0, tzinfo=SHANGHAI)
        )
        self.assertFalse(session["is_trading_day"])
        self.assertEqual(session["phase"], "closed")
        self.assertEqual(session["previous_trade_date"], "2026-08-07")

    def test_trading_day_before_open_is_not_fake_live_data(self):
        self._calendar(["2026-08-10", "2026-08-07"])
        session, _ = self.service._market_session(
            ["2026-08-07"], now=datetime(2026, 8, 10, 8, 45, tzinfo=SHANGHAI)
        )
        self.assertTrue(session["is_trading_day"])
        self.assertEqual(session["phase"], "pre_market")
        self.assertFalse(session["is_live"])
        self.assertFalse(session["is_final"])

    def test_trading_day_intraday_and_final_phases(self):
        self._calendar(["2026-08-10", "2026-08-07"])
        live, _ = self.service._market_session(
            [], now=datetime(2026, 8, 10, 10, 15, tzinfo=SHANGHAI)
        )
        final, _ = self.service._market_session(
            [], now=datetime(2026, 8, 10, 15, 12, tzinfo=SHANGHAI)
        )
        self.assertEqual((live["phase"], live["is_live"]), ("morning", True))
        self.assertEqual((final["phase"], final["is_final"]), ("post_market", True))

    def test_official_calendar_beats_weekday_guess(self):
        self._calendar(["2026-09-30", "2026-10-09"])
        session, _ = self.service._market_session(
            [], now=datetime(2026, 10, 1, 10, 0, tzinfo=SHANGHAI)
        )
        self.assertFalse(session["is_trading_day"])
        self.assertEqual(session["phase"], "closed")

    def test_stale_calendar_falls_back_to_weekday_guess(self):
        # The cache is only refreshed by daily-close (once per trading day,
        # after close) — right after a fresh deploy/migration, before that
        # job has run today, the cache can still be a few days behind. Its
        # silent absence of today must not be misread as "today is a
        # holiday": 2026-08-24 is a real Monday trading day, but the cache
        # here only covers up to the previous Friday.
        self._calendar(["2026-08-21", "2026-08-20", "2026-08-19"])
        session, _ = self.service._market_session(
            [], now=datetime(2026, 8, 24, 10, 0, tzinfo=SHANGHAI)
        )
        self.assertTrue(session["is_trading_day"])
        self.assertEqual(session["calendar_source"], "weekday_fallback")
        self.assertEqual(session["phase"], "morning")

    def test_default_dashboard_date_uses_today_on_a_trading_day(self):
        session = {"is_trading_day": True, "today": "2026-08-10"}
        dates = ["2026-08-10", "2026-08-07", "2026-08-06"]
        self.assertEqual(self.service._default_dashboard_date(session, dates), "2026-08-10")

    def test_default_dashboard_date_uses_latest_session_on_a_closed_day(self):
        session = {"is_trading_day": False, "today": "2026-08-09"}
        dates = ["2026-08-07", "2026-08-06"]
        self.assertEqual(self.service._default_dashboard_date(session, dates), "2026-08-07")

    def test_snapshot_limit_counts_use_snapshot_prices_and_exclude_new_listings(self):
        rows = [
            {
                "thscode": "600001.SH", "ticker": "600001", "prev_price": 10,
                "high_price": 11, "last_price": 10.6, "price_change_ratio_pct": 6,
            },
            {
                "thscode": "600002.SH", "ticker": "600002", "prev_price": 10,
                "high_price": 10.5, "last_price": 10.2, "price_change_ratio_pct": 2,
            },
            {
                "thscode": "600003.SH", "ticker": "600003", "prev_price": 10,
                "high_price": 11, "last_price": 10.7, "price_change_ratio_pct": 7,
            },
            {
                "thscode": "000001.SZ", "ticker": "000001", "prev_price": 10,
                "high_price": 10.1, "last_price": 9, "price_change_ratio_pct": -10,
            },
            {
                "thscode": "600004.SH", "ticker": "600004", "prev_price": 10,
                "high_price": 11, "last_price": 10.5, "price_change_ratio_pct": 5,
            },
        ]
        symbols = {
            "600002.SH": {"name": "ST示例"},
            # 目录已预告次日变为 ST，但快照价格证明当日仍执行 10%。
            "600003.SH": {"name": "ST状态切换"},
        }
        day_numbers = {row["thscode"]: 100 for row in rows}
        day_numbers["600004.SH"] = 5
        result = self.service._snapshot_limit_counts(rows, symbols, day_numbers)
        self.assertEqual(result["broken_count"], 3)
        self.assertEqual(result["limit_down_count"], 1)

    def test_intraday_snapshot_is_ephemeral(self):
        rows = [{"thscode": "000001.SZ", "ticker": "000001", "price_change_ratio_pct": 1.2}]
        self.service._fetch_full_snapshot = Mock(return_value=(rows, 123))
        self.service._load_symbol_map = Mock(return_value={})
        self.service._load_trading_day_numbers = Mock(return_value={"000001.SZ": 100})
        session = {
            "is_trading_day": True,
            "phase": "morning",
            "is_live": True,
            "is_final": False,
            "today": "2026-08-10",
            "now": datetime(2026, 8, 10, 10, 0, tzinfo=SHANGHAI),
        }

        breadth, error = self.service._current_snapshot_breadth(session, refresh=True)

        self.assertIsNone(error)
        self.assertEqual(breadth["quality_status"], "official_snapshot_live")
        self.assertEqual(breadth["source_type"], "ths_snapshot_live_ephemeral")
        self.assertIsNone(self.service.market_cache.latest_capture("2026-08-10"))

    def test_intraday_snapshot_reuses_shared_cache_without_a_timer(self):
        """No 60-second expiry any more (see _get_live_snapshot) — a second
        call without refresh must reuse the exact same fetch, indefinitely,
        until someone explicitly asks for refresh=True."""
        rows = [{"thscode": "000001.SZ", "ticker": "000001", "price_change_ratio_pct": 1.2}]
        fetch = Mock(return_value=(rows, 123))
        self.service._fetch_full_snapshot = fetch
        self.service._load_symbol_map = Mock(return_value={})
        self.service._load_trading_day_numbers = Mock(return_value={"000001.SZ": 100})
        session = {
            "is_trading_day": True, "phase": "morning", "is_live": True, "is_final": False,
            "today": "2026-08-10", "now": datetime(2026, 8, 10, 10, 0, tzinfo=SHANGHAI),
        }

        first, _ = self.service._current_snapshot_breadth(session, refresh=False)
        second, _ = self.service._current_snapshot_breadth(session, refresh=False)

        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(first["source_type"], second["source_type"])

        third, _ = self.service._current_snapshot_breadth(session, refresh=True)
        self.assertEqual(fetch.call_count, 2)
        self.assertIsNotNone(third)

    def test_intraday_snapshot_and_live_trend_share_one_fetch(self):
        """情绪广度 (_current_snapshot_breadth) and 趋势广度's intraday
        estimate (_compute_live_trend_stats) must read the same live
        snapshot instead of each independently hitting the API — whichever
        one runs first primes the other."""
        rows = [{
            "thscode": "000001.SZ", "ticker": "000001", "name": "平安银行",
            "price_change_ratio_pct": 1.2, "last_price": 12.0,
        }]
        fetch = Mock(return_value=(rows, 123))
        self.service._fetch_full_snapshot = fetch
        self.service._load_symbol_map = Mock(return_value={})
        self.service._load_trading_day_numbers = Mock(return_value={"000001.SZ": 100})
        self.service._get_live_trend_base_rows = Mock(return_value=[{"thscode": "000001.SZ"}])
        session = {
            "is_trading_day": True, "phase": "morning", "is_live": True, "is_final": False,
            "today": "2026-08-10", "now": datetime(2026, 8, 10, 10, 0, tzinfo=SHANGHAI),
        }

        self.service._current_snapshot_breadth(session, refresh=False)
        self.service._compute_live_trend_stats("2026-08-10", "2026-08-07")

        self.assertEqual(fetch.call_count, 1)

    def test_live_trend_base_rows_cache_tracks_daily_bars_sync_not_a_timer(self):
        run_sql = Mock(return_value=[{"thscode": "000001.SZ"}])
        self.service.market_cache.run_readonly_sql = run_sql
        get_sync_state = Mock(return_value={"last_synced_at": "2026-08-10T09:00:00"})
        self.service.market_cache.get_sync_state = get_sync_state

        first = self.service._get_live_trend_base_rows("2026-08-07")
        second = self.service._get_live_trend_base_rows("2026-08-07")

        self.assertEqual(run_sql.call_count, 1)
        self.assertEqual(first, second)

        get_sync_state.return_value = {"last_synced_at": "2026-08-10T15:20:00"}
        self.service._get_live_trend_base_rows("2026-08-07")
        self.assertEqual(run_sql.call_count, 2)

    def test_post_market_snapshot_is_persisted_once(self):
        rows = [{"thscode": "000001.SZ", "ticker": "000001", "price_change_ratio_pct": 1.2}]
        fetch = Mock(return_value=(rows, 123))
        self.service._fetch_full_snapshot = fetch
        self.service._load_symbol_map = Mock(return_value={})
        self.service._load_trading_day_numbers = Mock(return_value={"000001.SZ": 100})
        session = {
            "is_trading_day": True,
            "phase": "post_market",
            "is_live": False,
            "is_final": True,
            "today": "2026-08-10",
            "now": datetime(2026, 8, 10, 15, 10, tzinfo=SHANGHAI),
        }

        self.service._current_snapshot_breadth(session, refresh=True)
        self.service._current_snapshot_breadth(session, refresh=True)

        latest = self.service.market_cache.latest_capture("2026-08-10")
        self.assertTrue(latest["is_final"])
        self.assertEqual(latest["quality_status"], "official_snapshot_final")
        self.assertEqual(fetch.call_count, 1)

    def test_read_only_instance_never_captures_the_final_snapshot_itself(self):
        """The closing snapshot is the one migrated table where a reader
        genuinely cannot substitute a local computation for the writer's own
        capture (see PROJECT_GUIDE.md §13) — it must never even attempt the
        live fetch, let alone the write."""
        self.service.market_cache.read_only = True
        fetch = Mock(return_value=([{"thscode": "000001.SZ", "price_change_ratio_pct": 1.2}], 123))
        self.service._fetch_full_snapshot = fetch
        session = {
            "is_trading_day": True,
            "phase": "post_market",
            "is_live": False,
            "is_final": True,
            "today": "2026-08-10",
            "now": datetime(2026, 8, 10, 15, 10, tzinfo=SHANGHAI),
        }

        breadth, error = self.service._current_snapshot_breadth(session, refresh=True)

        self.assertIsNone(breadth)
        self.assertIsNone(error)
        fetch.assert_not_called()
        self.assertIsNone(self.service.market_cache.latest_capture("2026-08-10"))

    def test_trend_breadth_formats_and_reuses_persisted_result(self):
        summary = {
            "trade_date": "2026-08-07", "traded_count": 5535,
            "eligible_50": 5500, "new_high_50": 100, "new_low_50": 5,
            "eligible_120": 5450, "new_high_120": 40, "new_low_120": 2,
            "eligible_250": 5380, "new_high_250": 25, "new_low_250": 1,
            "eligible_ma20": 5520, "above_ma20": 3300,
            "eligible_ma50": 5500, "above_ma50": 3100,
            "eligible_ma120": 5450, "above_ma120": 2800,
            "turnover": 2_000_000_000_000, "turnover_ma20": 1_600_000_000_000,
        }
        previous = {**summary, "trade_date": "2026-08-06", "new_high_50": 80}
        signal = {
            "thscode": "600000.SH", "ticker": "600000", "name": "浦发银行",
            "signal_side": "high", "close_price": 12.3, "change_pct": 2.1,
            "amount": 2_000_000_000, "new_high_50": True,
            "new_high_120": False, "new_high_250": False,
            "new_low_50": False, "new_low_120": False, "new_low_250": False,
        }
        run_sql = Mock(side_effect=[[summary, previous], [signal]])
        self.service.market_cache.run_readonly_sql = run_sql

        result = self.service.get_trend_breadth("2026-08-07", refresh=True)
        cached = self.service.get_trend_breadth("2026-08-07")

        self.assertTrue(result["available"])
        self.assertEqual(result["windows"][0]["high_delta"], 20)
        self.assertEqual(result["ma_rows"][1]["percent"], 56.4)
        self.assertEqual(result["turnover_ratio"], 125.0)
        self.assertEqual(result["representatives"][0]["badges"], ["50日"])
        self.assertEqual(cached["windows"], result["windows"])
        self.assertEqual(run_sql.call_count, 2)

    def test_read_only_trend_breadth_computes_without_persisting(self):
        """Same shape as test_trend_breadth_formats_and_reuses_persisted_result,
        but on a read-only instance: the underlying daily_bars read is still
        safe, so it should compute and return a result rather than refusing
        outright (matching get_theme_strength's behavior) — it just must
        never attempt to persist it."""
        summary = {
            "trade_date": "2026-08-07", "traded_count": 5535,
            "eligible_50": 5500, "new_high_50": 100, "new_low_50": 5,
            "eligible_120": 5450, "new_high_120": 40, "new_low_120": 2,
            "eligible_250": 5380, "new_high_250": 25, "new_low_250": 1,
            "eligible_ma20": 5520, "above_ma20": 3300,
            "eligible_ma50": 5500, "above_ma50": 3100,
            "eligible_ma120": 5450, "above_ma120": 2800,
            "turnover": 2_000_000_000_000, "turnover_ma20": 1_600_000_000_000,
        }
        previous = {**summary, "trade_date": "2026-08-06", "new_high_50": 80}
        signal = {
            "thscode": "600000.SH", "ticker": "600000", "name": "浦发银行",
            "signal_side": "high", "close_price": 12.3, "change_pct": 2.1,
            "amount": 2_000_000_000, "new_high_50": True,
            "new_high_120": False, "new_high_250": False,
            "new_low_50": False, "new_low_120": False, "new_low_250": False,
        }
        self.service.market_cache.read_only = True
        run_sql = Mock(side_effect=[[summary, previous], [signal], [summary, previous], [signal]])
        self.service.market_cache.run_readonly_sql = run_sql
        self.service.market_cache.save_trend_breadth = Mock()
        # Cache validity tracks market_cache's own daily_bars sync timestamp
        # (this app only ever updates it via an explicit sync, never a live
        # stream — see PROJECT_GUIDE.md — so there's no reason to also expire
        # on a wall-clock timer): same sync timestamp → reuse; a new one
        # (the writer synced again) → recompute.
        get_sync_state = Mock(return_value={"last_synced_at": "2026-08-07T09:00:00"})
        self.service.market_cache.get_sync_state = get_sync_state

        result = self.service.get_trend_breadth("2026-08-07")
        cached = self.service.get_trend_breadth("2026-08-07")

        self.assertTrue(result["available"])
        self.assertEqual(result["windows"][0]["high_delta"], 20)
        self.assertEqual(result["representatives"][0]["badges"], ["50日"])
        self.service.market_cache.save_trend_breadth.assert_not_called()
        # Same sync timestamp both times — the second call must not rerun
        # the window-function SQL at all: only 2 calls total (summary +
        # signals), not 4, is what proves the cache actually short-circuited.
        self.assertEqual(run_sql.call_count, 2)
        self.assertEqual(cached, result)

        # The writer synced again (new timestamp) — must invalidate and
        # recompute, not keep serving the stale cached result.
        get_sync_state.return_value = {"last_synced_at": "2026-08-07T15:20:00"}
        refreshed = self.service.get_trend_breadth("2026-08-07")
        self.assertEqual(run_sql.call_count, 4)
        self.assertTrue(refreshed["available"])

    def test_trend_breadth_hides_local_database_lock_details(self):
        message = self.service._trend_error_message(
            RuntimeError("Could not set lock on /Users/example/market.duckdb: conflicting lock"),
            "2026-08-10",
        )
        self.assertEqual(message, "本地行情库正在被其他任务占用，请稍后刷新")
        self.assertNotIn("/Users/", message)

    def test_trend_breadth_reports_latest_local_trade_date(self):
        message = self.service._trend_error_message(
            RuntimeError("本地日线只同步至 2026-08-07，尚未覆盖 2026-08-10"),
            "2026-08-10",
        )
        self.assertEqual(message, "本地日线只同步至 2026-08-07，尚未覆盖 2026-08-10")


class TodayOverviewTests(unittest.TestCase):
    def test_settings_page_exposes_daily_close_status(self):
        request = Mock()
        with patch.object(
            app_main.market_data.market_cache,
            "get_historical_backfill_candidates",
            return_value=[{"trade_date": "2026-08-10"}],
        ), patch.object(
            app_main, "get_daily_close_settings_view", return_value={"job": None}
        ) as status, patch.object(app_main.templates, "TemplateResponse", return_value="rendered") as template:
            result = app_main.settings(request)
        self.assertEqual(result, "rendered")
        self.assertEqual(status.call_count, 2)
        self.assertEqual(status.call_args_list[1].args, ("2026-08-10",))
        self.assertEqual(template.call_args.kwargs["context"]["active_page"], "settings")

    def test_daily_close_settings_models_pending_sync_stage(self):
        job = {
            "status": "pending",
            "stage": "market_sync",
            "trade_date": "2026-08-10",
            "source_last_date": "2026-08-07",
        }
        with patch.object(app_main.daily_close_runner, "status", return_value={"job": job, "running": False}):
            view = app_main.get_daily_close_settings_view()
        self.assertEqual(view["status_label"], "等待日线")
        self.assertEqual(view["stage_label"], "等待远端日线发布")
        self.assertEqual([step["state"] for step in view["steps"]], ["done", "done", "current", "pending"])

    def test_settings_daily_close_button_starts_background_job(self):
        request = Mock()
        request.headers = {"content-type": "application/x-www-form-urlencoded"}
        request.body = Mock(return_value=asyncio.sleep(0, result=f"form_token={app_main.FORM_TOKEN}".encode()))
        with patch.object(
            app_main.daily_close_runner, "start_background", return_value={"accepted": True}
        ) as start, patch.object(app_main, "render_daily_close_settings", return_value="partial") as render:
            result = asyncio.run(app_main.settings_daily_close_start(request))
        self.assertEqual(result, "partial")
        start.assert_called_once_with()
        self.assertIn("已启动", render.call_args.args[1])

    def test_daily_close_endpoint_requires_configured_token(self):
        request = Mock()
        request.headers = {"x-daily-close-token": "wrong"}
        request.client.host = "127.0.0.1"
        with patch.object(app_main, "DAILY_CLOSE_TOKEN", "expected"):
            with self.assertRaises(HTTPException) as raised:
                app_main.require_daily_close_access(request)
        self.assertEqual(raised.exception.status_code, 401)

    def test_daily_close_endpoint_accepts_bearer_token(self):
        request = Mock()
        request.headers = {"authorization": "Bearer expected"}
        request.client.host = "203.0.113.5"
        with patch.object(app_main, "DAILY_CLOSE_TOKEN", "expected"):
            app_main.require_daily_close_access(request)

    def test_market_emotion_shell_defers_deep_link_filters(self):
        with patch.object(app_main.market_data, "get_dashboard") as dashboard, patch.object(
            app_main.templates, "TemplateResponse", return_value="rendered"
        ) as template:
            result = app_main.market_emotion(
                Mock(), date="2026-08-07", q=" 创新药 ", board="multi", theme=" 创新药 "
            )
        self.assertEqual(result, "rendered")
        dashboard.assert_not_called()
        dashboard_url = template.call_args.kwargs["context"]["dashboard_url"]
        self.assertIn("date=2026-08-07", dashboard_url)
        self.assertIn("board=multi", dashboard_url)
        self.assertIn("%E5%88%9B%E6%96%B0%E8%8D%AF", dashboard_url)

    def test_dashboard_partial_forwards_deep_link_filters(self):
        request = Mock()
        with patch.object(app_main, "render_dashboard", return_value="rendered") as render:
            result = app_main.dashboard(
                request, date="2026-08-07", q=" 创新药 ", board="multi", theme=" 创新药 "
            )
        self.assertEqual(result, "rendered")
        render.assert_called_once_with(
            request, "2026-08-07", " 创新药 ", "multi", " 创新药 ", refresh=False
        )

    def test_pre_market_uses_latest_completed_session_as_decision_baseline(self):
        pre_market = {
            "fatal_error": None,
            "session": {"phase": "pre_market"},
            "emotion": {
                "selected": {"available": False, "date": "2026-08-10"},
                "previous": {"available": True, "date": "2026-08-07"},
            },
        }
        completed_pair = {"fatal_error": None, "selected_date": "2026-08-07"}
        mocked = Mock(side_effect=[pre_market, completed_pair])
        with patch.object(app_main.market_data, "get_dashboard", mocked), patch.object(
            app_main.market_data, "get_trend_breadth", return_value={"available": True}
        ):
            result = app_main.get_today_overview_view()
        self.assertEqual(result["selected_date"], "2026-08-07")
        self.assertEqual(mocked.call_args_list[1].kwargs, {"requested_date": "2026-08-07"})

    def test_closed_day_keeps_service_default(self):
        closed = {
            "fatal_error": None,
            "session": {"phase": "closed"},
            "emotion": {
                "selected": {"available": True, "date": "2026-08-07"},
                "previous": {"available": True, "date": "2026-08-06"},
            },
        }
        mocked = Mock(return_value=closed)
        with patch.object(app_main.market_data, "get_dashboard", mocked), patch.object(
            app_main.market_data, "get_trend_breadth", return_value={"available": True}
        ):
            result = app_main.get_today_overview_view()
        self.assertIs(result, closed)
        mocked.assert_called_once_with(refresh=False)

    def test_market_structure_summary_reuses_full_page_metrics(self):
        view = {
            "fatal_error": None,
            "selected_date": "2026-08-07",
            "emotion": {
                "selected": {"available": True, "date": "2026-08-07"},
                "previous": {"available": True, "date": "2026-08-06"},
            },
            "trend_breadth": {
                "available": True, "date": "2026-08-07",
                "state_label": "趋势扩散", "state_tone": "up",
                "windows": [{"days": 50, "high": 88, "low": 21}],
                "ma_rows": [{"days": 20, "percent": 62.5}],
                "turnover_ratio": 108.2,
            },
            "theme_strength": {
                "available": True, "state_label": "主线升温", "state_tone": "up",
                "leading_name": "机器人", "active_count": 5, "persistent_count": 3,
                "themes": [{"name": "机器人"}, {"name": "AI算力"}, {"name": "PCB"}, {"name": "创新药"}],
            },
        }
        result = app_main.attach_market_structure(view)
        summary = result["structure_summary"]
        self.assertEqual((summary["high_50"], summary["low_50"], summary["ma20_percent"]), (88, 21, 62.5))
        self.assertEqual([item["name"] for item in summary["themes"]], ["机器人", "AI算力", "PCB"])

    def test_market_structure_prefers_settled_trend_over_live_estimate_same_day(self):
        """Once daily-close has actually settled today's trend_breadth (not
        just once the clock reaches post_market -- LIVE_TREND_PHASES alone
        can't tell those apart), the settled figure must win even while
        still viewing today, on the same calendar day -- it's the same
        fully-reconciled number every other date on this page already
        shows, so there's no reason left to keep recomputing the snapshot-
        based estimate just because daily-close happened to finish during
        market hours' 'post_market' phase rather than after midnight."""
        view = {
            "fatal_error": None, "selected_date": "2026-08-10",
            "session": {"today": "2026-08-10", "phase": "post_market", "previous_trade_date": "2026-08-07"},
            "emotion": {"selected": {"available": False}, "previous": {"available": False}},
            "theme_strength": {"available": False, "themes": []},
        }
        settled = {"available": True, "is_live": False, "date": "2026-08-10", "state_label": "趋势扩散"}
        live = Mock(return_value={"available": True, "is_live": True, "date": "2026-08-10"})
        with patch.object(app_main.market_data, "get_trend_breadth", return_value=settled), \
                patch.object(app_main.market_data, "get_live_trend_breadth", live):
            result = app_main.attach_market_structure(view)
        live.assert_not_called()
        self.assertEqual(result["trend_breadth"], settled)
        self.assertFalse(result["structure_summary"]["trend_is_live"])

    def test_market_structure_refresh_bypasses_live_trend_cache(self):
        """题材主线's own 刷新 button (see /market-mainlines/refresh) must be
        able to force a fresh live snapshot fetch exactly like 市场情绪's —
        both read the same shared cache (MarketDataService._get_live_snapshot),
        so they need the same ability to bypass it, not just whichever page
        happens to have a button."""
        view = {
            "fatal_error": None, "selected_date": "2026-08-10",
            "session": {"today": "2026-08-10", "phase": "morning", "previous_trade_date": "2026-08-07"},
            "emotion": {"selected": {"available": False}, "previous": {"available": False}},
            "theme_strength": {"available": False, "themes": []},
        }
        live = Mock(return_value={"available": True, "is_live": True, "date": "2026-08-10"})
        # Not yet settled locally for today -- otherwise attach_market_structure
        # now prefers that over ever touching the live estimate at all (see
        # its own new settled-first check), which would make this refresh
        # bypass moot to test.
        with patch.object(app_main.market_data, "get_trend_breadth", return_value={"available": False}), \
                patch.object(app_main.market_data, "get_live_trend_breadth", live):
            app_main.attach_market_structure(view, refresh=True)
        live.assert_called_once_with("2026-08-10", "2026-08-07", refresh=True)

    def test_mainlines_view_builds_previous_and_next_session_navigation(self):
        view = {
            "fatal_error": None, "selected_date": "2026-08-07",
            "available_dates": ["2026-08-10", "2026-08-07", "2026-08-06"],
            "emotion": {
                "selected": {"available": True, "date": "2026-08-07"},
                "previous": {"available": True, "date": "2026-08-06"},
            },
            "trend_breadth": {"available": False, "date": "2026-08-07"},
            "theme_strength": {"available": False, "themes": []},
        }
        with patch.object(app_main.market_data, "get_dashboard", return_value=view), patch.object(
            app_main.market_data, "get_trend_breadth", return_value={"available": False, "date": "2026-08-07"}
        ):
            result = app_main.get_mainlines_view("2026-08-07")
        self.assertEqual(result["structure_nav"]["older_date"], "2026-08-06")
        self.assertEqual(result["structure_nav"]["newer_date"], "2026-08-10")

    def test_dragon_tiger_view_builds_navigation_and_relative_flow_bars(self):
        rows = [
            {"thscode": "300413.SZ", "ticker": "300413", "name": "芒果超媒", "change_pct": 0.2,
             "net_value": 188265081.26, "org_net_value": -108342118, "hot_money_net_value": 50157218},
            {"thscode": "600127.SH", "ticker": "600127", "name": "金健米业", "change_pct": 0.1,
             "net_value": -94132540.63, "org_net_value": None, "hot_money_net_value": -84751999.91},
        ]
        with patch.object(
            app_main.market_data, "_settled_trading_dates",
            return_value=["2026-08-06", "2026-08-07", "2026-08-10"],
        ), patch.object(
            app_main.market_data, "get_dragon_tiger",
            return_value={"items": rows, "available": True, "updated_at": "2026-08-07 15:30", "error": None},
        ):
            result = app_main.get_dragon_tiger_view("2026-08-07")
        self.assertEqual(result["date_nav"]["older_date"], "2026-08-06")
        self.assertEqual(result["date_nav"]["newer_date"], "2026-08-10")
        self.assertEqual(result["rows"][0]["flow_direction"], "buy")
        self.assertEqual(result["rows"][0]["flow_width"], 100.0)
        self.assertTrue(result["rows"][0]["is_org"])
        self.assertTrue(result["rows"][0]["is_hot_money"])
        self.assertEqual(result["rows"][1]["flow_direction"], "sell")
        self.assertFalse(result["rows"][1]["is_org"])
        self.assertLess(result["rows"][1]["flow_width"], 100.0)

    def test_dragon_tiger_view_defaults_to_latest_settled_date_not_an_unclosed_today(self):
        """龙虎榜 has no live/estimated mode (unlike 题材主线) -- landing on
        an unclosed "today" would show a page for a session that hasn't even
        finished, since the vendor list is end-of-day only. The settled-dates
        helper already excludes an unclosed today, so the newest entry there
        is the correct default with no extra guard needed here."""
        with patch.object(
            app_main.market_data, "_settled_trading_dates",
            return_value=["2026-08-06", "2026-08-07", "2026-08-10"],
        ), patch.object(
            app_main.market_data, "get_dragon_tiger",
            return_value={"items": [], "available": False, "updated_at": None, "error": None},
        ) as mock_get:
            result = app_main.get_dragon_tiger_view(None)
        self.assertEqual(result["selected_date"], "2026-08-10")
        self.assertIsNone(result["fallback_notice"])
        mock_get.assert_called_once_with("2026-08-10", refresh=False)

    def test_dragon_tiger_view_falls_back_and_notes_it_instead_of_flickering_the_picker(self):
        """A date not in the settled list (e.g. today before the close, or a
        stale bookmark) must fall back to the latest settled date with a
        visible notice -- NOT get spliced into the picker for just this one
        request, which is what previously made the dropdown's newest entry
        disappear again on the very next navigation."""
        with patch.object(
            app_main.market_data, "_settled_trading_dates",
            return_value=["2026-08-06", "2026-08-07", "2026-08-10"],
        ), patch.object(
            app_main.market_data, "get_dragon_tiger",
            return_value={"items": [], "available": False, "updated_at": None, "error": None},
        ) as mock_get:
            result = app_main.get_dragon_tiger_view("2026-08-11")
        self.assertEqual(result["selected_date"], "2026-08-10")
        self.assertIn("2026-08-11", result["fallback_notice"])
        self.assertEqual(result["date_nav"]["date_options"], ["2026-08-10", "2026-08-07", "2026-08-06"])
        mock_get.assert_called_once_with("2026-08-10", refresh=False)

    def test_dragon_tiger_rankings_build_kpis_and_five_top_lists(self):
        # net_rate here is already pre-scaled (6.74 = +6.74%), matching what
        # MarketDataService._refresh_dragon_tiger now stores -- this test
        # exercises _dragon_tiger_rankings directly on "already stored" rows,
        # not the raw-ratio shape the vendor API itself returns.
        rows = [
            {"thscode": "300413.SZ", "ticker": "300413", "name": "芒果超媒", "net_value": 188265081.26,
             "net_rate": 6.74, "org_net_value": -108342118, "hot_money_net_value": 50157218},
            {"thscode": "600127.SH", "ticker": "600127", "name": "金健米业", "net_value": -93264748.11,
             "net_rate": -1.09, "org_net_value": None, "hot_money_net_value": -84751999.91},
            {"thscode": "000560.SZ", "ticker": "000560", "name": "我爱我家", "net_value": -137245894.65,
             "net_rate": -5.04, "org_net_value": -22031799.46, "hot_money_net_value": -109551578},
        ]
        result = app_main._dragon_tiger_rankings(rows)
        self.assertEqual(result["kpis"]["stock_count"], 3)
        self.assertEqual(result["kpis"]["org_count"], 2)
        self.assertEqual(result["kpis"]["hot_money_count"], 3)
        self.assertEqual(result["kpis"]["total_net_text"], "-0.42亿")

        by_label = {ranking["label"]: ranking["rows"] for ranking in result["lists"]}
        self.assertEqual([row["ticker"] for row in by_label["净买入 TOP"]], ["300413", "600127", "000560"])
        self.assertEqual([row["ticker"] for row in by_label["净卖出 TOP"]], ["000560", "600127", "300413"])
        self.assertEqual(by_label["净买入率 TOP"][0]["ticker"], "300413")
        self.assertEqual(by_label["净买入率 TOP"][0]["value_text"], "+6.7%")
        # org_net_value=None (600127) must be excluded from the org list entirely,
        # not just sorted to the bottom.
        self.assertEqual([row["ticker"] for row in by_label["机构净买入 TOP"]], ["000560", "300413"])
        self.assertEqual([row["ticker"] for row in by_label["游资净买入 TOP"]], ["300413", "600127", "000560"])

    def test_dragon_tiger_view_omits_rankings_when_there_is_no_data(self):
        with patch.object(
            app_main.market_data, "_settled_trading_dates", return_value=["2026-08-10"],
        ), patch.object(
            app_main.market_data, "get_dragon_tiger",
            return_value={"items": [], "available": False, "updated_at": None, "error": None},
        ):
            result = app_main.get_dragon_tiger_view("2026-08-10")
        self.assertIsNone(result["kpis"])
        self.assertEqual(result["ranking_lists"], [])

    def test_mainlines_default_uses_latest_completed_session(self):
        view = {
            "fatal_error": None, "selected_date": "2026-08-10",
            "available_dates": ["2026-08-11", "2026-08-10", "2026-08-07"],
            "emotion": {
                "selected": {"available": True, "date": "2026-08-10"},
                "previous": {"available": True, "date": "2026-08-07"},
            },
            "trend_breadth": {"available": False, "date": "2026-08-10"},
            "theme_strength": {"available": False, "themes": []},
        }
        dashboard = Mock(return_value=view)
        with patch.object(app_main, "get_planning_context", return_value={"review_date": "2026-08-10"}), patch.object(
            app_main.market_data, "get_dashboard", dashboard
        ), patch.object(
            app_main.market_data, "get_trend_breadth", return_value={"available": False, "date": "2026-08-10"}
        ):
            result = app_main.get_mainlines_view()
        dashboard.assert_called_once_with(requested_date="2026-08-10", refresh=False)
        self.assertEqual(result["selected_date"], "2026-08-10")

    def test_today_shell_does_not_wait_for_market_api(self):
        planning = {"plan_date": "2026-08-11"}
        with patch.object(app_main, "get_today_status", return_value={"date": "2026-08-11"}), patch.object(
            app_main, "get_planning_context", return_value=planning
        ), patch.object(
            app_main.plan_store, "get_daily_plan", return_value={"plan_saved": False}
        ), patch.object(
            app_main.market_data, "get_dashboard"
        ) as dashboard, patch.object(
            app_main.templates, "TemplateResponse", return_value="rendered"
        ):
            result = app_main.today(Mock())
        self.assertEqual(result, "rendered")
        dashboard.assert_not_called()


class SentimentPulseTests(unittest.TestCase):
    def test_daily_pulse_uses_complete_pool_and_discloses_derived_rates(self):
        items = [
            {
                "thscode": "600001.SH", "ticker": "600001", "name": "六板样本",
                "continue_day_cnt": 6, "limit_up_time": "09:42",
                "seal_money": 100, "max_seal_money": 200,
            },
            {
                "thscode": "000001.SZ", "ticker": "000001", "name": "首板样本",
                "continue_day_cnt": 1, "limit_up_time": "10:35",
                "seal_money": 50, "max_seal_money": 100,
            },
        ]
        day = MarketDataService._pulse_day("2026-08-07", items, {"broken_count": 3})
        self.assertEqual((day["total"], day["multi"], day["max_board"]), (2, 1, 6))
        self.assertEqual((day["early_rate"], day["seal_retention"]), (50.0, 50.0))
        self.assertEqual(day["broken_rate"], 60.0)
        board_counts = {board["key"]: board["count"] for board in day["boards"]}
        self.assertEqual(board_counts["six_plus"], 1)
        self.assertEqual(board_counts["first"], 1)
        six_plus = next(board for board in day["boards"] if board["key"] == "six_plus")
        self.assertEqual(len(six_plus["stocks"]), six_plus["count"])
        self.assertEqual(six_plus["stocks"][0]["board"], 6)

    def test_pulse_history_caches_per_date_limit_up_pool_lookups(self):
        # _pulse_history loops over up to 30 days, calling has_limit_up_pool
        # + get_limit_up_pool per day — the dominant cost on 今日总览/市场情绪/
        # 题材主线 confirmed via live profiling. A second call over the same
        # dates must not re-hit the store at all.
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            service.market_cache.replace_limit_up_pool(
                "2026-08-20", [{"thscode": "600519.SH", "ticker": "600519", "name": "贵州茅台",
                                "continue_day_cnt": 1, "limit_up_time": "09:40",
                                "seal_money": 100, "max_seal_money": 100}],
                source_timestamp=None,
            )
            dates = ["2026-08-21", "2026-08-20", "2026-08-19"]
            with patch.object(
                service.market_cache, "has_limit_up_pool", wraps=service.market_cache.has_limit_up_pool,
            ) as has_spy, patch.object(
                service.market_cache, "get_limit_up_pool", wraps=service.market_cache.get_limit_up_pool,
            ) as get_spy:
                first = service._pulse_history(dates, "2026-08-21", [], {})
                first_has_calls = has_spy.call_count
                first_get_calls = get_spy.call_count
                second = service._pulse_history(dates, "2026-08-21", [], {})
            self.assertEqual(first["coverage"], second["coverage"])
            self.assertGreater(first_has_calls, 0)
            # No new store calls on the second pass over the same dates.
            self.assertEqual(has_spy.call_count, first_has_calls)
            self.assertEqual(get_spy.call_count, first_get_calls)

    def test_refresh_pool_write_invalidates_the_per_date_limit_up_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            service._rest_provider = Mock()
            # Warm the cache on "no data yet" for today, same realistic
            # sequence as the watchlist cache test — a read landing before
            # this session's real pool has been written.
            before = service._cached_limit_up_pool("2026-08-21")
            self.assertIsNone(before)
            service._rest_provider.get_limit_up_pool.return_value = {
                "items": [{"thscode": "600519.SH", "ticker": "600519", "name": "贵州茅台"}],
                "timestamp": None,
            }
            service._refresh_pool("2026-08-21")
            after = service._cached_limit_up_pool("2026-08-21")
            self.assertEqual(after[0]["ticker"], "600519")

    def test_todays_pool_written_by_another_process_is_seen_by_the_web_process(self):
        # Production bug: the web process looked up today's pool before it
        # existed, cached "None", and daily-close (a separate process) later
        # wrote the real pool straight into market_cache. The web process's
        # cache never heard about that write, so the pulse showed the day as
        # missing until a restart. Simulate the other process's write with a
        # direct store write, which skips this service's invalidation hook.
        today = datetime.now(SHANGHAI).strftime("%Y-%m-%d")
        row = {"thscode": "600519.SH", "ticker": "600519", "name": "贵州茅台",
               "continue_day_cnt": 1, "seal_money": 100, "max_seal_money": 100}
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            self.assertIsNone(service._cached_limit_up_pool(today))
            service.market_cache.replace_limit_up_pool(today, [row], source_timestamp=None)
            after = service._cached_limit_up_pool(today)
            self.assertIsNotNone(after)
            self.assertEqual(after[0]["ticker"], "600519")
            # An intraday pool cached earlier must not hide the final one either.
            final = [row, {**row, "thscode": "000001.SZ", "ticker": "000001", "name": "平安银行"}]
            service.market_cache.replace_limit_up_pool(today, final, source_timestamp=None)
            self.assertEqual(len(service._cached_limit_up_pool(today)), 2)

    def test_past_day_pool_lookup_is_still_cached(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            with patch.object(
                service.market_cache, "has_limit_up_pool", wraps=service.market_cache.has_limit_up_pool,
            ) as has_spy:
                service._cached_limit_up_pool("2026-08-20")
                service._cached_limit_up_pool("2026-08-20")
            self.assertEqual(has_spy.call_count, 1)


class ThemeStrengthTests(unittest.TestCase):
    def test_theme_tokens_splits_and_deduplicates_without_normalizing(self):
        tokens = MarketDataService._theme_tokens("机器人+机器人概念+机器人")
        self.assertEqual(tokens, ["机器人"])
        compound = MarketDataService._theme_tokens("AI算力PCB+创新药CDMO")
        self.assertEqual(compound, ["AI算力PCB", "创新药CDMO"])

    def test_major_theme_rolls_up_related_concepts_and_drops_generic_tags(self):
        # 人形机器人/机器人概念 should collapse into one 大类, not compete as two.
        self.assertEqual(
            MarketDataService._major_theme_for_stock("机器人+半年报增长", []),
            "人工智能/机器人",
        )
        self.assertEqual(
            MarketDataService._major_theme_for_stock("人形机器人", []),
            "人工智能/机器人",
        )
        # A tag with no sector meaning (ownership/eligibility/earnings) never
        # becomes its own theme and never blocks a real match either. None
        # (not "其他") is the no-match signal — _group_by_theme is the one
        # that decides between the industry fallback and true 其他.
        self.assertIsNone(MarketDataService._major_theme_for_stock("国企改革+半年报增长", []))

    def test_theme_kind_derives_from_the_label_string_alone(self):
        self.assertEqual(MarketDataService._theme_kind("人工智能/机器人"), "theme")
        self.assertEqual(MarketDataService._theme_kind("其他"), "other")
        self.assertEqual(MarketDataService._theme_kind("计算机应用"), "industry")

    def test_theme_strength_assigns_one_label_per_stock_and_excludes_other(self):
        current = [
            {
                "thscode": "000001.SZ", "ticker": "000001", "name": "甲公司",
                "limit_up_reason": "半年报增长+机器人", "continue_day_cnt": 2,
                "limit_up_time": "09:40", "seal_money": 300,
            },
            {
                "thscode": "000002.SZ", "ticker": "000002", "name": "乙公司",
                "limit_up_reason": "国企改革+人形机器人", "continue_day_cnt": 1,
                "limit_up_time": "10:30", "seal_money": 100,
            },
            {
                "thscode": "000003.SZ", "ticker": "000003", "name": "丙公司",
                "limit_up_reason": "机器人+AI算力", "continue_day_cnt": 3,
                "limit_up_time": "09:50", "seal_money": 500,
            },
            {
                "thscode": "000004.SZ", "ticker": "000004", "name": "丁公司",
                "limit_up_reason": "单股事件公告", "continue_day_cnt": 1,
                "limit_up_time": "11:00", "seal_money": 50,
            },
            # No curated keyword matches "教育培训服务" — these two should fall
            # back to their shared official 一级行业 (seeded below) rather than
            # both silently landing in 其他.
            {
                "thscode": "000005.SZ", "ticker": "000005", "name": "戊公司",
                "limit_up_reason": "教育培训服务", "continue_day_cnt": 1,
                "limit_up_time": "09:35", "seal_money": 80,
            },
            {
                "thscode": "000006.SZ", "ticker": "000006", "name": "己公司",
                "limit_up_reason": "职业教育扩容", "continue_day_cnt": 1,
                "limit_up_time": "09:45", "seal_money": 60,
            },
        ]
        previous = [
            # Two stocks, not one — a lone previous-day stock would itself
            # get merged into 其他 by the same ≥2 rule (see
            # test_group_by_theme_merges_unrelated_singleton_labels_into_other),
            # so it wouldn't actually register as prior 人工智能/机器人 coverage.
            {"thscode": "000001.SZ", "limit_up_reason": "机器人", "continue_day_cnt": 1},
            {"thscode": "000099.SZ", "ticker": "000099", "name": "庚公司", "limit_up_reason": "机器人", "continue_day_cnt": 1},
        ]
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            service.market_cache.replace_industry_members(
                "881172.TI", "教育", 1,
                [{"thscode": "000005.SZ"}, {"thscode": "000006.SZ"}],
            )
            # market_cache, not emotion_store — theme strength moved to the
            # shared cache since it's the same for every user (see
            # PROJECT_GUIDE.md §13); this is what get_theme_strength actually
            # passes in production.
            result = service._theme_strength(
                "2026-08-07", current, "2026-08-06", previous,
                store=service.market_cache, persist=True,
            )

            self.assertTrue(result["available"])
            # 机器人/人形机器人/AI算力(经 机器人 token) 都归入同一个大类，且每只股票
            # 只计入一次——不会因为提到多个板块就被重复计数。教育培训服务/职业教育扩容
            # 没有命中任何精选大类，退回两只股票共同的官方一级行业"教育"。
            self.assertEqual(
                sorted(row["name"] for row in result["themes"]), ["人工智能/机器人", "教育"],
            )
            by_name = {row["name"]: row for row in result["themes"]}
            self.assertEqual(by_name["人工智能/机器人"]["kind"], "theme")
            self.assertEqual(by_name["人工智能/机器人"]["count"], 3)
            self.assertEqual(by_name["人工智能/机器人"]["previous_count"], 2)
            self.assertEqual(by_name["教育"]["kind"], "industry")
            self.assertEqual(by_name["教育"]["count"], 2)
            self.assertNotIn("其他", by_name)
            self.assertNotIn("单股事件公告", by_name)

            stored = service.market_cache.get_theme_strength("2026-08-07", THEME_STRENGTH_VERSION)
            self.assertEqual(sorted(row["theme"] for row in stored), ["人工智能/机器人", "教育"])
            with service.market_cache._connect() as connection:
                member_count = connection.execute(
                    "SELECT COUNT(*) FROM daily_theme_members WHERE trade_date = DATE '2026-08-07'"
                ).fetchone()[0]
            self.assertEqual(member_count, 5)

            # The persisted-read path (_format_stored_theme_strength) derives
            # kind from the stored name string too, not just the live-compute
            # path — both must agree since a page can read either one.
            members_by_theme = service.market_cache.get_theme_members("2026-08-07")
            reloaded = service._format_stored_theme_strength(stored, members_by_theme)
            reloaded_by_name = {row["name"]: row for row in reloaded["themes"]}
            self.assertEqual(reloaded_by_name["教育"]["kind"], "industry")
            self.assertEqual(reloaded_by_name["人工智能/机器人"]["kind"], "theme")

    def test_theme_counts_marks_industry_fallback_and_excludes_true_other(self):
        """_theme_counts backs the market-emotion page's 涨停原因聚合 chips —
        same _group_by_theme, same industry-fallback tier, same kind tagging
        as _theme_strength (the 题材主线 page), so the two views can't drift
        apart on what counts as a theme vs an industry-fallback bucket."""
        items = [
            {"thscode": "000001.SZ", "limit_up_reason": "机器人", "continue_day_cnt": 1},
            {"thscode": "000002.SZ", "limit_up_reason": "人形机器人", "continue_day_cnt": 1},
            {"thscode": "000005.SZ", "limit_up_reason": "教育培训服务", "continue_day_cnt": 1},
            {"thscode": "000006.SZ", "limit_up_reason": "职业教育扩容", "continue_day_cnt": 1},
            {"thscode": "000009.SZ", "limit_up_reason": "单股事件公告", "continue_day_cnt": 1},
        ]
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            service.market_cache.replace_industry_members(
                "881172.TI", "教育", 1,
                [{"thscode": "000005.SZ"}, {"thscode": "000006.SZ"}],
            )
            counts = service._theme_counts(items)
            by_name = {row["name"]: row for row in counts}
            self.assertEqual(by_name["人工智能/机器人"]["kind"], "theme")
            self.assertEqual(by_name["教育"]["kind"], "industry")
            self.assertEqual(by_name["教育"]["count"], 2)
            # 000009.SZ has neither a curated match nor industry coverage in
            # this empty test cache — genuinely 其他, and (being a single
            # stock) excluded from the ranked list entirely, same rule as
            # before this change.
            self.assertNotIn("其他", by_name)

    def test_group_by_theme_merges_unrelated_singleton_labels_into_other(self):
        """Two stocks that each land alone under a DIFFERENT resolved label
        (one curated, one industry) share nothing in common — but rather than
        each silently vanishing as its own invisible one-stock group, both
        get folded into one shared 其他 bucket, which then clears the ≥2
        threshold and actually surfaces."""
        items = [
            {"thscode": "000010.SZ", "limit_up_reason": "房地产", "continue_day_cnt": 1},  # 地产/建筑, alone
            {"thscode": "000011.SZ", "limit_up_reason": "冷门题材词", "continue_day_cnt": 1},  # -> 冷门行业, alone
        ]
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            service.market_cache.replace_industry_members("881999.TI", "冷门行业", 1, [{"thscode": "000011.SZ"}])
            grouped = service._group_by_theme(items)
            self.assertEqual(set(grouped.keys()), {OTHER_THEME_LABEL})
            self.assertEqual(set(grouped[OTHER_THEME_LABEL].keys()), {"000010.SZ", "000011.SZ"})
            # Stamped row label reflects the merge too, not just the
            # returned grouping — the raw pool table's data-themes filter
            # attribute reads straight off this field.
            self.assertEqual(items[0]["theme_label"], OTHER_THEME_LABEL)
            self.assertEqual(items[1]["theme_label"], OTHER_THEME_LABEL)

            counts = service._theme_counts(items)
            self.assertEqual([row["name"] for row in counts], [OTHER_THEME_LABEL])
            self.assertEqual(counts[0]["count"], 2)
            self.assertEqual(counts[0]["kind"], "other")

    def test_theme_counts_and_strength_are_not_capped_to_a_fixed_top_n(self):
        """Both views used to slice to a fixed top-N (8 on the dashboard chip
        list, 6 on the mainlines cards); with the industry fallback adding
        far more distinct labels per day, that silently hid roughly half of a
        real day's stocks (see the conversation this fixed). Every group that
        clears the ≥2-member bar must now show, however many there are."""
        thscodes = [f"{900000 + i}.SZ" for i in range(20)]
        with tempfile.TemporaryDirectory() as directory:
            service = MarketDataService(Path(directory))
            fake_groups = {
                f"分组{i:02d}": {
                    code: {"thscode": code, "name": code, "continue_day_cnt": 1, "limit_up_time": "09:30", "seal_money": 10}
                    for code in thscodes[i * 2 : i * 2 + 2]
                }
                for i in range(10)
            }
            with patch.object(service, "_group_by_theme", return_value=fake_groups):
                counts = service._theme_counts([])
                self.assertEqual(len(counts), 10)
                strength = service._theme_strength("2026-08-25", [], None, [], persist=False)
                self.assertEqual(len(strength["themes"]), 10)


class DailyPlanTests(unittest.TestCase):
    def test_completed_session_uses_collapsed_read_only_strategy_archive(self):
        with tempfile.TemporaryDirectory() as directory:
            store = DailyPlanStore(Path(directory) / "plan.duckdb")
            store.sync_two_to_three_candidates(
                source_date="2026-08-10", target_date="2026-08-11",
                items=[{"ticker": "600001", "name": "样本", "continue_day_cnt": 2}],
            )
            archive = {
                "archive_date": "2026-08-11", "previous_date": "2026-08-10",
                "is_review_available": True, "is_plan_editable": True,
            }
            with patch.object(app_main, "plan_store", store), patch.object(
                app_main.market_data.market_cache, "has_limit_up_pool", return_value=False,
            ):
                workspace = app_main.get_strategy_workspace(archive)

            self.assertTrue(workspace["archived"])
            self.assertFalse(workspace["editable"])
            html = app_main.templates.env.get_template("partials/strategy_candidates.html").render(
                strategy_workspace=workspace, candidate_error=None, candidate_message=None,
                form_token="test-token",
            )
            self.assertIn("strategy-archive-details", html)
            self.assertIn("查看候选档案", html)
            self.assertNotIn("strategy-review-form", html)

    def test_get_strategy_workspace_backfills_candidates_from_public_pool(self):
        """get_strategy_workspace populates a user's own candidate table
        straight from the same public market_cache pool 市场情绪/题材主线
        already read — the first view creates it."""
        with tempfile.TemporaryDirectory() as directory:
            store = DailyPlanStore(Path(directory) / "plan.duckdb")
            archive = {
                "archive_date": "2026-08-11", "previous_date": "2026-08-10",
                "is_review_available": False, "is_plan_editable": True,
            }
            pool_items = [
                {"ticker": "600001", "thscode": "600001.SH", "name": "二板样本", "continue_day_cnt": 2},
                {"ticker": "600002", "thscode": "600002.SH", "name": "首板样本", "continue_day_cnt": 1},
            ]
            with patch.object(app_main, "plan_store", store), patch.object(
                app_main.market_data.market_cache, "has_limit_up_pool", return_value=True,
            ), patch.object(
                app_main.market_data.market_cache, "get_limit_up_pool", return_value=(pool_items, None),
            ):
                workspace = app_main.get_strategy_workspace(archive)

            self.assertEqual(workspace["count"], 1)
            self.assertEqual(workspace["items"][0]["ticker"], "600001")

    def test_get_strategy_workspace_stays_in_sync_as_the_source_pool_gains_candidates(self):
        """source_date's own pool cache — the exact same cache 市场情绪/题材主线
        read, kept current by their own 刷新 button — keeps gaining newly-
        qualifying 2-board stocks all session long. Each view must re-sync
        against whatever the pool currently holds, not freeze at whatever was
        cached the first time this target_date happened to be viewed:
        observed in production, viewing mid-session (8 of an eventual 10
        2-board stocks) then never picking up the other 2 even hours later."""
        with tempfile.TemporaryDirectory() as directory:
            store = DailyPlanStore(Path(directory) / "plan.duckdb")
            archive = {
                "archive_date": "2026-08-18", "previous_date": "2026-08-17",
                "is_review_available": False, "is_plan_editable": True,
            }
            partial_pool = [
                {"ticker": "600001", "thscode": "600001.SH", "name": "二板样本一", "continue_day_cnt": 2},
            ]
            with patch.object(app_main, "plan_store", store), patch.object(
                app_main.market_data.market_cache, "has_limit_up_pool", return_value=True,
            ), patch.object(
                app_main.market_data.market_cache, "get_limit_up_pool", return_value=(partial_pool, None),
            ):
                workspace = app_main.get_strategy_workspace(archive)
            self.assertEqual(workspace["count"], 1)

            # A reviewer marks the first one "focus" before the pool gains a
            # second 2-board stock later in the session.
            store.update_strategy_candidate(
                target_date="2026-08-18", candidate_id=workspace["items"][0]["candidate_id"],
                review_status="focus", review_note="",
            )

            full_pool = [
                *partial_pool,
                {"ticker": "600002", "thscode": "600002.SH", "name": "二板样本二", "continue_day_cnt": 2},
            ]
            with patch.object(app_main, "plan_store", store), patch.object(
                app_main.market_data.market_cache, "has_limit_up_pool", return_value=True,
            ), patch.object(
                app_main.market_data.market_cache, "get_limit_up_pool", return_value=(full_pool, None),
            ):
                workspace = app_main.get_strategy_workspace(archive)

            self.assertEqual(workspace["count"], 2)
            by_ticker = {item["ticker"]: item for item in workspace["items"]}
            self.assertIn("600002", by_ticker)
            # The earlier reviewer decision on 600001 must survive the re-sync.
            self.assertEqual(by_ticker["600001"]["review_status"], "focus")

    def test_get_strategy_workspace_skips_public_pool_when_feature_disabled(self):
        with tempfile.TemporaryDirectory() as directory:
            store = DailyPlanStore(Path(directory) / "plan.duckdb")
            store.update_feature_setting(feature_key="two_to_three_strategy", enabled=False)
            archive = {
                "archive_date": "2026-08-11", "previous_date": "2026-08-10",
                "is_review_available": False, "is_plan_editable": True,
            }
            with patch.object(app_main, "plan_store", store), patch.object(
                app_main.market_data.market_cache, "get_limit_up_pool",
            ) as get_limit_up_pool:
                workspace = app_main.get_strategy_workspace(archive)

            self.assertFalse(workspace["enabled"])
            self.assertEqual(workspace["count"], 0)
            get_limit_up_pool.assert_not_called()

    def test_strategy_feature_can_be_disabled_without_deleting_history(self):
        with tempfile.TemporaryDirectory() as directory:
            store = DailyPlanStore(Path(directory) / "plan.duckdb")
            store.sync_two_to_three_candidates(
                source_date="2026-08-10", target_date="2026-08-11",
                items=[{"ticker": "600001", "name": "样本", "continue_day_cnt": 2}],
            )
            self.assertTrue(store.get_feature_settings()["two_to_three_enabled"])

            store.update_feature_setting(feature_key="two_to_three_strategy", enabled="false")
            self.assertFalse(store.get_feature_settings()["two_to_three_enabled"])
            self.assertEqual(store.get_two_to_three_candidates("2026-08-11")["count"], 1)

            store.update_feature_setting(feature_key="two_to_three_strategy", enabled="true")
            self.assertTrue(store.get_feature_settings()["two_to_three_enabled"])
            self.assertEqual(store.get_two_to_three_candidates("2026-08-11")["count"], 1)

    def test_discipline_reminders_seed_defaults_on_fresh_store(self):
        with tempfile.TemporaryDirectory() as directory:
            store = DailyPlanStore(Path(directory) / "plan.duckdb")
            reminders = store.get_discipline_reminders()
            self.assertEqual(reminders["callout_headline"], "没有机会，空仓就是最好的交易")
            self.assertEqual(len(reminders["rules"]), 3)

    def test_save_discipline_reminders_replaces_whole_set(self):
        with tempfile.TemporaryDirectory() as directory:
            store = DailyPlanStore(Path(directory) / "plan.duckdb")
            store.save_discipline_reminders(
                callout_headline="新的提示",
                callout_subtext="",
                rules_text="第一条\n\n第二条\n",
            )
            reminders = store.get_discipline_reminders()
            self.assertEqual(reminders["callout_headline"], "新的提示")
            self.assertEqual(reminders["callout_subtext"], "")
            # Blank lines in the pasted text are dropped, not kept as empty rules.
            self.assertEqual(reminders["rules"], ["第一条", "第二条"])

    def test_save_discipline_reminders_rejects_empty_headline(self):
        with tempfile.TemporaryDirectory() as directory:
            store = DailyPlanStore(Path(directory) / "plan.duckdb")
            with self.assertRaises(ValueError):
                store.save_discipline_reminders(callout_headline="  ", callout_subtext="", rules_text="一条")

    def test_two_to_three_candidates_are_separate_until_manually_added_to_plan(self):
        with tempfile.TemporaryDirectory() as directory:
            store = DailyPlanStore(Path(directory) / "plan.duckdb")
            items = [
                {"thscode": "600001.SH", "ticker": "600001", "name": "二板样本",
                 "continue_day_cnt": 2, "limit_up_time": "09:35", "limit_up_reason": "机器人+重组",
                 "seal_money": 20_000_000, "max_seal_money": 30_000_000, "is_st": False, "is_new": False},
                {"thscode": "600002.SH", "ticker": "600002", "name": "首板样本",
                 "continue_day_cnt": 1, "limit_up_time": "10:00"},
            ]

            synced = store.sync_two_to_three_candidates(
                source_date="2026-08-10", target_date="2026-08-11", items=items,
            )
            workspace = store.get_two_to_three_candidates("2026-08-11")

            self.assertEqual(synced["candidate_count"], 1)
            self.assertEqual(workspace["count"], 1)
            self.assertEqual(store.get_daily_plan("2026-08-11")["item_count"], 0)
            editable_workspace = {
                **workspace, "enabled": True, "archived": False, "editable": True,
                "source_available": True, "empty_message": "",
            }
            editable_html = app_main.templates.env.get_template(
                "partials/strategy_candidates.html"
            ).render(
                strategy_workspace=editable_workspace, candidate_error=None,
                candidate_message=None, form_token="test-token",
            )
            self.assertIn("strategy-review-tool", editable_html)
            self.assertIn("strategy-review-form", editable_html)
            self.assertIn("density-few", editable_html)
            candidate = workspace["items"][0]
            store.update_strategy_candidate(
                target_date="2026-08-11", candidate_id=candidate["candidate_id"],
                review_status="focus", review_note="板块核心，观察竞价承接",
            )
            with self.assertRaisesRegex(ValueError, "触发条件和失效条件"):
                store.add_strategy_candidate_to_plan(
                    target_date="2026-08-11", candidate_id=candidate["candidate_id"],
                    theme="机器人", rationale="二进三", trigger_condition="", invalidation_condition="",
                    planned_action="突破确认",
                )
            store.add_strategy_candidate_to_plan(
                target_date="2026-08-11", candidate_id=candidate["candidate_id"],
                theme="机器人", rationale="二进三", trigger_condition="竞价符合预期",
                invalidation_condition="板块退潮", planned_action="突破确认",
            )
            result = store.get_two_to_three_candidates("2026-08-11")
            self.assertEqual((result["focus_count"], result["planned_count"]), (1, 1))
            self.assertEqual(store.get_daily_plan("2026-08-11")["item_count"], 1)

    def test_adding_an_already_planned_strategy_candidate_again_is_rejected(self):
        """A stale tab (e.g. the quote page's own 二进三候选 view, opened
        before someone else added the same candidate from 复盘与计划) must
        not be able to silently discard whatever it just submitted — it
        should get a clear error instead of a false success."""
        with tempfile.TemporaryDirectory() as directory:
            store = DailyPlanStore(Path(directory) / "plan.duckdb")
            store.sync_two_to_three_candidates(
                source_date="2026-08-10", target_date="2026-08-11",
                items=[{"ticker": "600001", "name": "样本", "continue_day_cnt": 2}],
            )
            candidate_id = store.get_two_to_three_candidates("2026-08-11")["items"][0]["candidate_id"]
            store.add_strategy_candidate_to_plan(
                target_date="2026-08-11", candidate_id=candidate_id,
                theme="机器人", rationale="首次加入", trigger_condition="竞价符合预期",
                invalidation_condition="板块退潮", planned_action="突破确认",
            )
            item_id_before = store.get_daily_plan("2026-08-11")["items"][0]["item_id"]
            with self.assertRaisesRegex(ValueError, "已加入今日计划"):
                store.add_strategy_candidate_to_plan(
                    target_date="2026-08-11", candidate_id=candidate_id,
                    theme="换个主题", rationale="第二次提交", trigger_condition="不同条件",
                    invalidation_condition="不同条件", planned_action="低吸等待",
                )
            plan = store.get_daily_plan("2026-08-11")
            self.assertEqual(plan["item_count"], 1)
            self.assertEqual(plan["items"][0]["item_id"], item_id_before)
            self.assertEqual(plan["items"][0]["rationale"], "首次加入")

    def test_add_watchlist_item_links_a_matching_strategy_candidate(self):
        """Adding a stock to the plan through the generic path (e.g. the
        quote page's own "加入当日计划" button, not the candidate row's own
        button) must still enforce 二进三候选's stricter 触发/失效条件
        requirement, and must link plan_item_id back so the candidate list's
        own "✓已加入" reflects it immediately — same underlying action,
        just reached from a different entry point."""
        with tempfile.TemporaryDirectory() as directory:
            store = DailyPlanStore(Path(directory) / "plan.duckdb")
            store.sync_two_to_three_candidates(
                source_date="2026-08-10", target_date="2026-08-11",
                items=[{"ticker": "600001", "name": "样本", "continue_day_cnt": 2}],
            )
            with self.assertRaisesRegex(ValueError, "触发条件和失效条件"):
                store.add_watchlist_item(
                    trade_date="2026-08-11", thscode="600001.SH", ticker="600001", name="样本",
                    theme="", rationale="", trigger_condition="", invalidation_condition="",
                    planned_action="观察",
                )
            item_id = store.add_watchlist_item(
                trade_date="2026-08-11", thscode="600001.SH", ticker="600001", name="样本",
                theme="", rationale="盘中随手加的", trigger_condition="竞价符合预期",
                invalidation_condition="板块退潮", planned_action="观察",
            )
            candidate = store.get_two_to_three_candidates("2026-08-11")["items"][0]
            self.assertEqual(candidate["plan_item_id"], item_id)
            self.assertTrue(candidate["is_planned"])

    def test_add_watchlist_item_does_not_require_trigger_fields_for_a_plain_stock(self):
        with tempfile.TemporaryDirectory() as directory:
            store = DailyPlanStore(Path(directory) / "plan.duckdb")
            item_id = store.add_watchlist_item(
                trade_date="2026-08-11", thscode="600519.SH", ticker="600519", name="贵州茅台",
                theme="", rationale="", trigger_condition="", invalidation_condition="",
                planned_action="观察",
            )
            self.assertTrue(item_id)

    def test_excluding_strategy_candidate_requires_a_reason(self):
        with tempfile.TemporaryDirectory() as directory:
            store = DailyPlanStore(Path(directory) / "plan.duckdb")
            store.sync_two_to_three_candidates(
                source_date="2026-08-10", target_date="2026-08-11",
                items=[{"ticker": "600001", "name": "样本", "continue_day_cnt": 2}],
            )
            candidate_id = store.get_two_to_three_candidates("2026-08-11")["items"][0]["candidate_id"]
            with self.assertRaisesRegex(ValueError, "排除候选时请记录原因"):
                store.update_strategy_candidate(
                    target_date="2026-08-11", candidate_id=candidate_id,
                    review_status="excluded", review_note="",
                )

    def test_session_review_can_be_drafted_completed_skipped_and_reopened(self):
        with tempfile.TemporaryDirectory() as directory:
            store = DailyPlanStore(Path(directory) / "plan.duckdb")
            store.save_session_review(
                trade_date="2026-08-10", status="draft",
                execution_assessment="基本按计划", did_well="等待确认",
                needs_improvement="尾盘犹豫", lesson="不要临时改变条件",
                next_day_note="控制仓位",
            )
            self.assertEqual(store.get_session_review("2026-08-10")["status"], "draft")
            store.save_session_review(
                trade_date="2026-08-10", status="completed",
                execution_assessment="基本按计划", did_well="等待确认",
                needs_improvement="尾盘犹豫", lesson="不要临时改变条件",
                next_day_note="控制仓位",
            )
            self.assertTrue(store.get_session_review("2026-08-10")["is_completed"])
            store.skip_session_review(trade_date="2026-08-10", reason="当天未交易")
            skipped = store.get_session_review("2026-08-10")
            self.assertTrue(skipped["is_skipped"])
            self.assertEqual(skipped["skip_reason"], "当天未交易")
            store.save_session_review(
                trade_date="2026-08-10", status="completed",
                execution_assessment="补做完成", did_well="", needs_improvement="",
                lesson="空仓也是计划", next_day_note="",
            )
            self.assertTrue(store.get_session_review("2026-08-10")["is_completed"])

    def test_completed_review_requires_execution_and_lesson(self):
        with tempfile.TemporaryDirectory() as directory:
            store = DailyPlanStore(Path(directory) / "plan.duckdb")
            with self.assertRaisesRegex(ValueError, "执行评价和核心教训"):
                store.save_session_review(
                    trade_date="2026-08-10", status="completed",
                    execution_assessment="", did_well="", needs_improvement="",
                    lesson="", next_day_note="",
                )

    def test_watch_status_transition_creates_one_editable_audit_event(self):
        with tempfile.TemporaryDirectory() as directory:
            store = DailyPlanStore(Path(directory) / "plan.duckdb")
            item_id = store.add_watchlist_item(
                trade_date="2026-08-10", thscode="688005.SH", ticker="688005",
                name="容百科技", theme="固态电池", rationale="观察联动",
                trigger_condition="突破", invalidation_condition="转弱",
                planned_action="突破确认",
            )
            changed = store.update_watch_status(
                trade_date="2026-08-10", item_id=item_id, status="triggered"
            )
            unchanged = store.update_watch_status(
                trade_date="2026-08-10", item_id=item_id, status="triggered"
            )

            view = store.get_intraday_view("2026-08-10")
            self.assertTrue(changed["changed"])
            self.assertFalse(unchanged["changed"])
            self.assertEqual(view["event_count"], 1)
            event = view["events"][0]
            self.assertEqual((event["source_type"], event["plan_scope"]), ("watch_status", "planned"))
            self.assertTrue(event["needs_detail"])
            self.assertIn("观察中 → 条件触发", event["system_note"])

            store.update_intraday_event(
                trade_date="2026-08-10", event_id=event["event_id"],
                occurred_time="10:15", content="板块共振后确认突破",
                action="观察", price="42.50", position_pct="0",
            )
            updated = store.get_intraday_view("2026-08-10")["events"][0]
            self.assertFalse(updated["needs_detail"])
            self.assertEqual((updated["occurred_time"], updated["price"]), ("10:15", 42.5))
            self.assertTrue(updated["occurred_after_trade_day"])
            self.assertEqual(updated["display_time"], "盘后补充")
            self.assertRegex(updated["supplement_time_label"], r"\d{2}-\d{2} \d{2}:\d{2}")
            with self.assertRaisesRegex(ValueError, "不能删除"):
                store.delete_intraday_event(trade_date="2026-08-10", event_id=event["event_id"])

    def test_manual_intraday_record_marks_plan_scope_and_can_be_deleted(self):
        with tempfile.TemporaryDirectory() as directory:
            store = DailyPlanStore(Path(directory) / "plan.duckdb")
            store.add_watchlist_item(
                trade_date="2026-08-10", thscode="", ticker="688005",
                name="容百科技", theme="固态电池", rationale="观察",
                trigger_condition="突破", invalidation_condition="转弱",
                planned_action="观察",
            )
            planned_id = store.add_intraday_event(
                trade_date="2026-08-10", occurred_time="09:45",
                event_type="stock_observation", stock_name="容百科技",
                ticker="688005", thscode="", content="板块强于预期",
            )
            general_id = store.add_intraday_event(
                trade_date="2026-08-10", occurred_time="10:30",
                event_type="market_observation", stock_name="", ticker="",
                thscode="", content="市场缩量震荡",
            )
            events = store.get_intraday_view("2026-08-10")["events"]
            self.assertEqual([item["plan_scope"] for item in events], ["general", "planned"])
            self.assertEqual([item["occurred_time"] for item in events], ["10:30", "09:45"])
            store.delete_intraday_event(trade_date="2026-08-10", event_id=planned_id)
            self.assertEqual(store.get_intraday_view("2026-08-10")["event_count"], 1)
            self.assertEqual(store.get_intraday_view("2026-08-10")["events"][0]["event_id"], general_id)

    def test_intraday_events_for_ticker_span_multiple_days_newest_first(self):
        # This is what powers 专业看盘's own per-stock 临时记录 panel — unlike
        # get_intraday_view (one trading day's own archive), it has to reach
        # across every day's archive for the SAME ticker, since that's the
        # whole point: a stock that was never added to 个股跟踪 still gets a
        # single place to see everything ever jotted down about it.
        with tempfile.TemporaryDirectory() as directory:
            store = DailyPlanStore(Path(directory) / "plan.duckdb")
            store.add_intraday_event(
                trade_date="2026-08-10", occurred_time="09:45", event_type="stock_observation",
                stock_name="贵州茅台", ticker="600519", thscode="600519.SH", content="第一天的想法",
            )
            store.add_intraday_event(
                trade_date="2026-08-12", occurred_time="10:00", event_type="idea",
                stock_name="贵州茅台", ticker="600519", thscode="600519.SH", content="第二天的想法",
            )
            store.add_intraday_event(
                trade_date="2026-08-11", occurred_time="14:00", event_type="stock_observation",
                stock_name="不相关股票", ticker="000001", thscode="000001.SZ", content="别的股票",
            )

            result = store.get_intraday_events_for_ticker("600519")
            notes = result["entries"]

            self.assertEqual([n["trade_date"] for n in notes], ["2026-08-12", "2026-08-10"])
            self.assertEqual(notes[0]["text"], "第二天的想法")
            self.assertEqual(notes[0]["label"], "临时想法")
            self.assertEqual(notes[0]["kind"], "note")
            self.assertEqual(notes[1]["occurred_time"], "09:45")
            self.assertEqual(result["manual_count"], 2)

    def test_intraday_events_for_ticker_with_no_notes_returns_empty(self):
        with tempfile.TemporaryDirectory() as directory:
            store = DailyPlanStore(Path(directory) / "plan.duckdb")
            self.assertEqual(store.get_intraday_events_for_ticker("600519"), {"entries": [], "manual_count": 0})

    def test_intraday_events_for_ticker_includes_status_change_with_system_note_as_text(self):
        # Regression: a watch_status entry's own `content` column is always
        # empty (its text lives in system_note) — the quote page's 临时记录
        # modal used to render these as blank entries because it only ever
        # read `content`. manual_count must also exclude this kind of entry.
        with tempfile.TemporaryDirectory() as directory:
            store = DailyPlanStore(Path(directory) / "plan.duckdb")
            store.add_intraday_event(
                trade_date="2026-08-10", occurred_time="09:45", event_type="stock_observation",
                stock_name="百合花", ticker="603823", thscode="603823.SH", content="手写的笔记",
            )
            item_id = store.add_watchlist_item(
                trade_date="2026-08-10", thscode="603823.SH", ticker="603823", name="百合花",
                theme="", rationale="观察", trigger_condition="满足条件", invalidation_condition="跌破支撑",
                planned_action="观察",
            )
            store.update_watch_status(trade_date="2026-08-10", item_id=item_id, status="abandoned")

            result = store.get_intraday_events_for_ticker("603823")

            self.assertEqual(result["manual_count"], 1)
            statuses = [n for n in result["entries"] if n["kind"] == "status"]
            self.assertEqual(len(statuses), 1)
            self.assertIn("已放弃", statuses[0]["text"])

    def test_intraday_events_for_ticker_counts_status_change_once_annotated(self):
        # A watch_status entry starts as a bare system line with empty
        # content, so it's excluded from manual_count -- but once the user
        # goes back and writes their own reasoning into it (补充执行细节),
        # it's no different from a hand-written note and should count.
        with tempfile.TemporaryDirectory() as directory:
            store = DailyPlanStore(Path(directory) / "plan.duckdb")
            item_id = store.add_watchlist_item(
                trade_date="2026-08-10", thscode="603823.SH", ticker="603823", name="百合花",
                theme="", rationale="观察", trigger_condition="满足条件", invalidation_condition="跌破支撑",
                planned_action="观察",
            )
            store.update_watch_status(trade_date="2026-08-10", item_id=item_id, status="abandoned")
            before = store.get_intraday_events_for_ticker("603823")
            self.assertEqual(before["manual_count"], 0)

            status_event_id = next(n["event_id"] for n in before["entries"] if n["kind"] == "status")
            store.update_intraday_event(
                trade_date="2026-08-10", event_id=status_event_id, occurred_time="09:45",
                content="跌破支撑位，提前放弃", action="放弃", price=None, position_pct=None,
            )

            after = store.get_intraday_events_for_ticker("603823")
            self.assertEqual(after["manual_count"], 1)

    def test_plan_and_watchlist_are_normalized_and_persisted_by_date(self):
        with tempfile.TemporaryDirectory() as directory:
            store = DailyPlanStore(Path(directory) / "plan.duckdb")
            store.save_plan(
                trade_date="2026-08-10",
                market_view="震荡",
                position_limit_pct=35,
                focus_themes="创新药，PCB、创新药",
                strategy_note="只做计划内确认",
                risk_note="不追高",
            )
            item_id = store.add_watchlist_item(
                trade_date="2026-08-10",
                thscode="",
                ticker="688005",
                name="容百科技",
                theme="固态电池",
                rationale="观察板块联动",
                trigger_condition="放量站上关键位",
                invalidation_condition="板块转弱",
                planned_action="突破确认",
            )
            store.update_watch_status(
                trade_date="2026-08-10", item_id=item_id, status="triggered"
            )

            result = store.get_daily_plan("2026-08-10")
            self.assertTrue(result["plan_saved"])
            self.assertTrue(result["is_published"])
            self.assertEqual(result["focus_themes"], "创新药、PCB")
            self.assertEqual((result["item_count"], result["triggered_count"]), (1, 1))
            self.assertEqual(result["items"][0]["status_label"], "条件触发")
            with self.assertRaisesRegex(ValueError, "已在当日关注清单"):
                store.add_watchlist_item(
                    trade_date="2026-08-10", thscode="", ticker="688005",
                    name="容百科技", theme="", rationale="", trigger_condition="",
                    invalidation_condition="", planned_action="观察",
                )

    def test_watchlist_item_can_be_edited_and_deleted_before_execution(self):
        with tempfile.TemporaryDirectory() as directory:
            store = DailyPlanStore(Path(directory) / "plan.duckdb")
            item_id = store.add_watchlist_item(
                trade_date="2026-08-10", thscode="", ticker="688005",
                name="容百科技", theme="固态电池", rationale="初始判断",
                trigger_condition="突破", invalidation_condition="转弱",
                planned_action="观察",
            )
            store.update_watchlist_item(
                trade_date="2026-08-10", item_id=item_id, theme="锂电池",
                rationale="板块转强", trigger_condition="放量突破",
                invalidation_condition="跌破均线", planned_action="突破确认",
            )
            item = store.get_daily_plan("2026-08-10")["items"][0]
            self.assertEqual(
                (item["name"], item["ticker"], item["theme"], item["rationale"], item["planned_action"]),
                ("容百科技", "688005", "锂电池", "板块转强", "突破确认"),
            )
            store.delete_watchlist_item(trade_date="2026-08-10", item_id=item_id)
            self.assertEqual(store.get_daily_plan("2026-08-10")["item_count"], 0)

    def test_watchlist_item_with_audit_event_cannot_be_deleted(self):
        with tempfile.TemporaryDirectory() as directory:
            store = DailyPlanStore(Path(directory) / "plan.duckdb")
            item_id = store.add_watchlist_item(
                trade_date="2026-08-10", thscode="", ticker="688005",
                name="容百科技", theme="", rationale="", trigger_condition="",
                invalidation_condition="", planned_action="观察",
            )
            store.update_watch_status(
                trade_date="2026-08-10", item_id=item_id, status="abandoned"
            )
            with self.assertRaisesRegex(ValueError, "已有盘中或执行记录"):
                store.delete_watchlist_item(trade_date="2026-08-10", item_id=item_id)
            self.assertEqual(store.get_daily_plan("2026-08-10")["item_count"], 1)

    def test_plan_routes_validate_token_and_return_updated_partial(self):
        with tempfile.TemporaryDirectory() as directory:
            store = DailyPlanStore(Path(directory) / "plan.duckdb")
            payload = {
                "form_token": "test-token",
                "trade_date": "2026-08-10",
                "market_view": "偏强",
                "position_limit_pct": "40",
                "focus_themes": "创新药、PCB",
                "strategy_note": "等待确认",
                "risk_note": "不追高",
            }
            def request_for(data):
                body = urlencode(data).encode("utf-8")
                delivered = False

                async def receive():
                    nonlocal delivered
                    if delivered:
                        return {"type": "http.request", "body": b"", "more_body": False}
                    delivered = True
                    return {"type": "http.request", "body": body, "more_body": False}

                return Request(
                    {
                        "type": "http", "http_version": "1.1", "method": "POST",
                        "scheme": "http", "path": "/today/plan", "raw_path": b"/today/plan",
                        "query_string": b"", "root_path": "", "server": ("127.0.0.1", 8765),
                        "client": ("127.0.0.1", 12345),
                        "headers": [
                            (b"content-type", b"application/x-www-form-urlencoded"),
                            (b"hx-request", b"true"),
                        ],
                        "app": app_main.app,
                    },
                    receive,
                )

            with patch.object(app_main, "plan_store", store), patch.object(
                app_main, "FORM_TOKEN", "test-token"
            ), patch.object(app_main, "plan_mutation_response", return_value="updated"):
                response = asyncio.run(app_main.save_today_plan(request_for(payload)))
                with self.assertRaises(HTTPException) as rejected:
                    asyncio.run(app_main.save_today_plan(request_for({**payload, "form_token": "wrong"})))

            self.assertEqual(response, "updated")
            self.assertEqual(store.get_daily_plan("2026-08-10")["position_limit_pct"], 40)
            self.assertEqual(rejected.exception.status_code, 403)

    def test_draft_and_published_plan_keep_review_and_execution_dates_separate(self):
        with tempfile.TemporaryDirectory() as directory:
            store = DailyPlanStore(Path(directory) / "plan.duckdb")
            base = {
                "trade_date": "2026-08-10", "review_date": "2026-08-07",
                "market_view": "震荡", "position_limit_pct": 30,
                "focus_themes": "机器人", "strategy_note": "等待确认", "risk_note": "不追高",
            }
            store.save_plan(**base, status="draft")
            draft = store.get_daily_plan("2026-08-10")
            self.assertEqual(draft["review_date"], "2026-08-07")
            self.assertFalse(draft["is_published"])

            store.save_plan(**base, status="published")
            published = store.get_daily_plan("2026-08-10")
            self.assertTrue(published["is_published"])
            self.assertIsNotNone(published["published_at"])
            index = store.get_plan_index()
            self.assertEqual(index["2026-08-10"]["status"], "published")
            self.assertEqual(index["2026-08-10"]["item_count"], 0)


class PlanningContextTests(unittest.TestCase):
    def test_today_archive_rolls_from_previous_session_at_0830(self):
        dates = ["2026-08-10", "2026-08-11"]
        with patch.object(app_main.market_data, "_load_calendar_dates", return_value=(dates, None)), patch.object(
            app_main.plan_store, "get_plan_index", return_value={}
        ), patch.object(app_main.plan_store, "get_session_activity_index", return_value={}):
            overnight = app_main.get_archive_context(datetime(2026, 8, 12, 0, 20, tzinfo=SHANGHAI))
            premarket = app_main.get_archive_context(datetime(2026, 8, 12, 8, 30, tzinfo=SHANGHAI))
        self.assertEqual(overnight["archive_date"], "2026-08-11")
        self.assertTrue(overnight["rollover_pending"])
        self.assertEqual(premarket["archive_date"], "2026-08-12")
        self.assertEqual(premarket["decision_baseline_date"], "2026-08-11")
        self.assertTrue(premarket["is_live_session"])

    def test_today_archive_rolls_early_when_todays_plan_is_already_published(self):
        dates = ["2026-08-10", "2026-08-11", "2026-08-12"]
        with patch.object(app_main.market_data, "_load_calendar_dates", return_value=(dates, None)), patch.object(
            app_main.plan_store, "get_plan_index", return_value={"2026-08-12": {"status": "published"}}
        ), patch.object(app_main.plan_store, "get_session_activity_index", return_value={}):
            overnight = app_main.get_archive_context(datetime(2026, 8, 12, 0, 20, tzinfo=SHANGHAI))
        self.assertEqual(overnight["archive_date"], "2026-08-12")
        self.assertFalse(overnight["rollover_pending"])

    def test_today_status_uses_overnight_review_window_before_rollover(self):
        overnight = app_main.get_today_status(datetime(2026, 8, 12, 0, 20, tzinfo=SHANGHAI))
        premarket = app_main.get_today_status(datetime(2026, 8, 12, 8, 30, tzinfo=SHANGHAI))
        self.assertEqual((overnight["phase"], overnight["phase_code"]), ("夜间复盘", "REVIEW WINDOW"))
        self.assertEqual((premarket["phase"], premarket["phase_code"]), ("盘前准备", "PRE-MARKET"))

    def test_archive_stays_on_same_session_after_close_and_opens_review(self):
        dates = ["2026-08-10", "2026-08-11", "2026-08-12"]
        with patch.object(app_main.market_data, "_load_calendar_dates", return_value=(dates, None)), patch.object(
            app_main.plan_store, "get_plan_index", return_value={}
        ), patch.object(app_main.plan_store, "get_session_activity_index", return_value={}):
            result = app_main.get_archive_context(datetime(2026, 8, 11, 15, 20, tzinfo=SHANGHAI))
        self.assertEqual(result["archive_date"], "2026-08-11")
        self.assertEqual(result["next_plan_date"], "2026-08-12")
        self.assertTrue(result["is_review_available"])
        self.assertFalse(result["is_plan_editable"])

    def test_archive_advances_early_once_todays_review_is_completed(self):
        dates = ["2026-08-10", "2026-08-11", "2026-08-12"]
        with patch.object(app_main.market_data, "_load_calendar_dates", return_value=(dates, None)), patch.object(
            app_main.plan_store, "get_plan_index", return_value={}
        ), patch.object(
            app_main.plan_store, "get_session_activity_index",
            return_value={"2026-08-11": {"review_status": "completed"}},
        ):
            result = app_main.get_archive_context(datetime(2026, 8, 11, 14, 0, tzinfo=SHANGHAI))
        self.assertEqual(result["archive_date"], "2026-08-12")
        self.assertTrue(result["is_future"])
        self.assertTrue(result["is_plan_editable"])

    def test_archive_uses_same_live_session_for_plan_journal_and_review(self):
        dates = ["2026-08-10", "2026-08-11", "2026-08-12"]
        with patch.object(app_main.market_data, "_load_calendar_dates", return_value=(dates, None)), patch.object(
            app_main.plan_store, "get_plan_index", return_value={}
        ), patch.object(app_main.plan_store, "get_session_activity_index", return_value={}):
            result = app_main.get_archive_context(datetime(2026, 8, 11, 11, 30, tzinfo=SHANGHAI))
        self.assertEqual(result["archive_date"], "2026-08-11")
        self.assertTrue(result["is_plan_editable"])
        self.assertTrue(result["is_live_session"])
        self.assertFalse(result["is_review_available"])

    def test_archive_allows_next_session_plan_when_remote_calendar_stops_today(self):
        dates = ["2026-08-10", "2026-08-11"]
        with patch.object(app_main.market_data, "_load_calendar_dates", return_value=(dates, None)), patch.object(
            app_main.plan_store, "get_plan_index", return_value={}
        ), patch.object(app_main.plan_store, "get_session_activity_index", return_value={}):
            current = app_main.get_archive_context(datetime(2026, 8, 11, 15, 20, tzinfo=SHANGHAI))
            following = app_main.get_archive_context(
                datetime(2026, 8, 11, 15, 20, tzinfo=SHANGHAI), selected_date="2026-08-12"
            )
        self.assertEqual(current["next_plan_date"], "2026-08-12")
        self.assertTrue(following["is_plan_editable"])
        self.assertTrue(following["is_future"])

    def test_stale_calendar_still_offers_review_for_todays_overview(self):
        # Real production bug: calendar stuck at Friday 2026-08-21, "now" is
        # early Tuesday 2026-08-25 (past both Monday 2026-08-24's close and
        # into the next calendar day) — 2026-08-24's plan was published
        # ahead of time (normal workflow) but its review was never marked
        # complete. 今日总览 (advance_on_review_complete=False) must land on
        # 2026-08-24 and correctly offer its review — not silently treat it
        # as still-unopened and point at planning 2026-08-25 instead, which
        # is what get_archive_context's own narrower one-step fallback
        # (next_calendar_candidate) did on its own, without the same
        # backfill get_planning_context already has.
        dates = ["2026-08-19", "2026-08-20", "2026-08-21"]
        with patch.object(app_main.market_data, "_load_calendar_dates", return_value=(dates, None)), patch.object(
            app_main.plan_store, "get_plan_index",
            return_value={"2026-08-24": {"status": "published"}},
        ), patch.object(app_main.plan_store, "get_session_activity_index", return_value={}):
            result = app_main.get_archive_context(
                datetime(2026, 8, 25, 1, 22, tzinfo=SHANGHAI), advance_on_review_complete=False,
            )
        self.assertEqual(result["archive_date"], "2026-08-24")
        self.assertTrue(result["is_review_available"])
        self.assertFalse(result["is_plan_editable"])

    def test_forward_navigation_stops_at_active_plan_date(self):
        # Neither the › pagination arrow (next_date) nor the "下一交易日：
        # 制定 X 计划" prompt (next_plan_date) may go past active_plan_date —
        # a session beyond it hasn't opened for planning, so there's nothing
        # to browse to; it's not harmless "generic browsing", it's a dead
        # end that shows a read-only "尚未进入该交易日的计划编制窗口" page.
        # Viewing today's own page (2026-08-11, mid-session, nothing
        # concluded yet), the next calendar date (08-12) is NOT
        # active_plan_date (still 08-11 itself), so both must be None.
        dates = ["2026-08-10", "2026-08-11"]
        with patch.object(app_main.market_data, "_load_calendar_dates", return_value=(dates, None)), patch.object(
            app_main.plan_store, "get_plan_index", return_value={}
        ), patch.object(app_main.plan_store, "get_session_activity_index", return_value={}):
            result = app_main.get_archive_context(datetime(2026, 8, 11, 10, 0, tzinfo=SHANGHAI))
        self.assertEqual(result["archive_date"], "2026-08-11")
        self.assertEqual(result["active_plan_date"], "2026-08-11")
        self.assertIsNone(result["next_date"])
        self.assertIsNone(result["next_plan_date"])

    def test_selecting_a_date_beyond_active_plan_date_is_rejected(self):
        # Same boundary enforced server-side against a hand-typed ?date=,
        # not just hidden from the arrow/dropdown — 2026-08-12 hasn't opened
        # for planning while viewing 2026-08-11 (active_plan_date is still
        # 08-11 itself, mid-session).
        dates = ["2026-08-10", "2026-08-11"]
        with patch.object(app_main.market_data, "_load_calendar_dates", return_value=(dates, None)), patch.object(
            app_main.plan_store, "get_plan_index", return_value={}
        ), patch.object(app_main.plan_store, "get_session_activity_index", return_value={}):
            with self.assertRaisesRegex(ValueError, "尚未进入计划编制窗口"):
                app_main.get_archive_context(
                    datetime(2026, 8, 11, 10, 0, tzinfo=SHANGHAI), selected_date="2026-08-12",
                )

    def test_next_session_plan_prompt_shown_when_it_points_at_the_active_plan_date(self):
        # Viewing YESTERDAY's already-completed archive, the immediate next
        # session IS the genuinely-active, not-yet-planned day — this is the
        # real intended use of the prompt ("haven't finished today's review
        # yet, but you can jump ahead and plan the next real session"), so it
        # must still show.
        dates = ["2026-08-10", "2026-08-11"]
        with patch.object(app_main.market_data, "_load_calendar_dates", return_value=(dates, None)), patch.object(
            app_main.plan_store, "get_plan_index", return_value={}
        ), patch.object(app_main.plan_store, "get_session_activity_index", return_value={}):
            result = app_main.get_archive_context(
                datetime(2026, 8, 11, 10, 0, tzinfo=SHANGHAI), selected_date="2026-08-10",
            )
        self.assertEqual(result["archive_date"], "2026-08-10")
        self.assertEqual(result["active_plan_date"], "2026-08-11")
        self.assertEqual(result["next_plan_date"], "2026-08-11")

    def test_review_journal_uses_live_execution_date_during_session(self):
        planning = {
            "plan_date": "2026-08-11",
            "review_date": "2026-08-10",
            "is_historical": False,
        }
        result = app_main.get_review_intraday_date(
            planning, datetime(2026, 8, 11, 11, 30, tzinfo=SHANGHAI)
        )
        self.assertEqual(result, "2026-08-11")

    def test_review_journal_uses_completed_session_after_plan_rolls(self):
        planning = {
            "plan_date": "2026-08-12",
            "review_date": "2026-08-11",
            "is_historical": False,
        }
        result = app_main.get_review_intraday_date(
            planning, datetime(2026, 8, 11, 15, 20, tzinfo=SHANGHAI)
        )
        self.assertEqual(result, "2026-08-11")

    def test_review_journal_uses_selected_historical_execution_date(self):
        planning = {
            "plan_date": "2026-08-07",
            "review_date": "2026-08-06",
            "is_historical": True,
        }
        result = app_main.get_review_intraday_date(
            planning, datetime(2026, 8, 11, 11, 30, tzinfo=SHANGHAI)
        )
        self.assertEqual(result, "2026-08-07")

    def test_weekend_targets_next_official_session(self):
        dates = ["2026-08-07", "2026-08-10", "2026-08-11"]
        with patch.object(app_main.market_data, "_load_calendar_dates", return_value=(dates, None)):
            result = app_main.get_planning_context(datetime(2026, 8, 9, 18, tzinfo=SHANGHAI))
        self.assertEqual((result["review_date"], result["plan_date"]), ("2026-08-07", "2026-08-10"))

    def test_post_market_rolls_plan_to_next_session(self):
        dates = ["2026-08-07", "2026-08-10", "2026-08-11"]
        with patch.object(app_main.market_data, "_load_calendar_dates", return_value=(dates, None)):
            result = app_main.get_planning_context(datetime(2026, 8, 10, 15, 20, tzinfo=SHANGHAI))
        self.assertEqual((result["review_date"], result["plan_date"]), ("2026-08-10", "2026-08-11"))

    def test_planning_rolls_plan_early_once_review_is_completed(self):
        dates = ["2026-08-07", "2026-08-10", "2026-08-11"]
        with patch.object(app_main.market_data, "_load_calendar_dates", return_value=(dates, None)), patch.object(
            app_main.plan_store, "get_session_activity_index",
            return_value={"2026-08-10": {"review_status": "completed"}},
        ):
            result = app_main.get_planning_context(datetime(2026, 8, 10, 14, 0, tzinfo=SHANGHAI))
        self.assertEqual((result["review_date"], result["plan_date"]), ("2026-08-10", "2026-08-11"))

    def test_selected_past_session_is_read_only_and_keeps_session_navigation(self):
        dates = ["2026-08-06", "2026-08-07", "2026-08-10"]
        with patch.object(app_main.market_data, "_load_calendar_dates", return_value=(dates, None)), patch.object(
            app_main.plan_store, "get_plan_index", return_value={"2026-08-07": {"status": "published"}}
        ):
            result = app_main.get_planning_context(
                datetime(2026, 8, 9, 18, tzinfo=SHANGHAI), selected_date="2026-08-07"
            )
        self.assertTrue(result["is_historical"])
        self.assertFalse(result["is_editable"])
        self.assertEqual(result["selected_status"], "历史计划")
        self.assertEqual((result["previous_date"], result["next_date"]), ("2026-08-06", "2026-08-10"))

    def test_stale_calendar_still_resolves_review_date_to_todays_completed_session(self):
        # The calendar cache is only refreshed by daily-close — right after a
        # migration/restart (or a silently-failed refresh) it can lag behind,
        # same staleness _market_session already guards against. Here it
        # stops at Friday 2026-08-21; "now" is Monday 2026-08-24 after close.
        # Without the weekday-fallback backfill, review_date would silently
        # stall at 2026-08-21 instead of correctly reaching 2026-08-24 —
        # exactly what caused the wrong 涨停/连板 counts this session.
        dates = ["2026-08-19", "2026-08-20", "2026-08-21"]
        with patch.object(app_main.market_data, "_load_calendar_dates", return_value=(dates, None)), patch.object(
            app_main.plan_store, "get_session_activity_index", return_value={},
        ):
            result = app_main.get_planning_context(datetime(2026, 8, 24, 16, 0, tzinfo=SHANGHAI))
        self.assertEqual(result["review_date"], "2026-08-24")
        self.assertEqual(result["plan_date"], "2026-08-25")

    def test_stale_calendar_intraday_still_treats_today_as_not_yet_completed(self):
        # Same stale calendar, but mid-session on 2026-08-24 (before 15:10) —
        # today must NOT be treated as the completed review session yet, so
        # review_date should still resolve to the prior real session.
        dates = ["2026-08-19", "2026-08-20", "2026-08-21"]
        with patch.object(app_main.market_data, "_load_calendar_dates", return_value=(dates, None)), patch.object(
            app_main.plan_store, "get_session_activity_index", return_value={},
        ):
            result = app_main.get_planning_context(datetime(2026, 8, 24, 10, 0, tzinfo=SHANGHAI))
        self.assertEqual(result["review_date"], "2026-08-21")
        self.assertEqual(result["plan_date"], "2026-08-24")


class TradingStatisticsTests(unittest.TestCase):
    def _trade(self, trade_date, realized_pnl, ticker="600001", stock_name="示例股份", side="sell"):
        return {
            "status": "active", "side": side, "trade_date": trade_date, "realized_pnl": realized_pnl,
            "total_fee": 1.0, "gross_amount": 100.0, "ticker": ticker, "stock_name": stock_name,
        }

    def _episodes(self):
        return {"completed": [], "open_count": 0}

    def test_daily_bucket_covers_every_day_in_a_single_month_view(self):
        # Only 3 of August's days have a sell, but a single-month view
        # should still produce one calendar cell per day of the month (the
        # whole point of the fix — a bar chart with 3 bars used to look like
        # "most of the month didn't happen" instead of "nothing happened").
        trades = [
            self._trade("2026-08-03", 120.0),
            self._trade("2026-08-03", -20.0),
            self._trade("2026-08-15", -50.0),
            self._trade("2026-08-03", None, side="buy"),
        ]
        stats = app_main.build_trading_statistics(
            self._episodes(), trades, "2026-08-01", "2026-08-31", date(2026, 8, 31),
        )
        # monthly (the bucketed chart's own data) is still computed either
        # way -- it's the template that picks daily over monthly when both
        # are present, not build_trading_statistics itself.
        daily = stats["daily"]
        self.assertIsNotNone(daily)
        self.assertEqual(daily["month"], "2026-08")
        self.assertEqual(len(daily["days"]), 31)
        by_date = {day["date"]: day for day in daily["days"]}
        self.assertEqual(by_date["2026-08-03"]["realized_pnl"], 100.0)
        self.assertEqual(by_date["2026-08-03"]["trade_count"], 2)
        self.assertEqual(by_date["2026-08-15"]["realized_pnl"], -50.0)
        self.assertEqual(by_date["2026-08-01"]["trade_count"], 0)
        # The calendar's companion activity chart needs buy/sell counts
        # (distinct from trade_count, which only ever counts sells) --
        # 2026-08-03 had 2 sells and 1 buy.
        self.assertEqual(by_date["2026-08-03"]["sell_count"], 2)
        self.assertEqual(by_date["2026-08-03"]["buy_count"], 1)
        self.assertEqual(by_date["2026-08-01"]["buy_count"], 0)
        self.assertEqual(by_date["2026-08-01"]["sell_count"], 0)
        self.assertEqual(by_date["2026-08-01"]["realized_pnl"], 0.0)
        # 2026-08-01 is a Saturday (weekday index 5) -- the first week row
        # should be padded with 5 leading Nones so it lands under the right
        # weekday column instead of always starting at Monday.
        self.assertEqual(daily["weeks"][0], [None, None, None, None, None, by_date["2026-08-01"], by_date["2026-08-02"]])
        self.assertEqual(daily["weeks"][-1][-1], None)  # trailing pad after Aug 31 (a Monday)

    def test_daily_bars_used_for_a_short_custom_range_that_isnt_a_whole_month(self):
        # The actual bug this was fixing: a hand-picked 10-day range used to
        # fall through to the monthly bucket (a single, near-meaningless
        # bar) just because it wasn't month-aligned. Anything short enough
        # should still get real day-level detail — just as a flat bar list,
        # not a Mon-Sun calendar grid (which only makes sense for a whole
        # month).
        trades = [self._trade("2026-08-06", 40.0), self._trade("2026-08-12", -10.0)]
        stats = app_main.build_trading_statistics(
            self._episodes(), trades, "2026-08-05", "2026-08-15", date(2026, 8, 15),
        )
        self.assertIsNone(stats["daily"])
        self.assertIsNotNone(stats["daily_bars"])
        self.assertEqual(len(stats["daily_bars"]["days"]), 11)
        by_date = {day["date"]: day for day in stats["daily_bars"]["days"]}
        self.assertEqual(by_date["2026-08-06"]["realized_pnl"], 40.0)
        self.assertEqual(by_date["2026-08-12"]["realized_pnl"], -10.0)

    def test_monthly_bucket_used_instead_for_a_genuinely_wide_range(self):
        # This range is exactly "2026 year to date" (from_date is Jan 1,
        # to_date is today, which is still mid-year) -- per
        # _single_year_range, the bucket grid extends through December with
        # the not-yet-happened months flagged is_future, same idea as the
        # calendar extending through a month's real last day. A quiet month
        # already inside the range (Feb) is zero-filled, not just absent.
        trades = [self._trade("2026-01-10", 50.0), self._trade("2026-08-10", -30.0)]
        stats = app_main.build_trading_statistics(
            self._episodes(), trades, "2026-01-01", "2026-08-31", date(2026, 8, 31),
        )
        self.assertIsNone(stats["daily"])
        self.assertIsNone(stats["daily_bars"])
        by_month = {bucket["month"]: bucket for bucket in stats["monthly"]}
        self.assertEqual(list(by_month), [f"2026-{m:02d}" for m in range(1, 13)])
        self.assertEqual(by_month["2026-01"]["realized_pnl"], 50.0)
        self.assertEqual(by_month["2026-08"]["realized_pnl"], -30.0)
        self.assertEqual(by_month["2026-02"]["realized_pnl"], 0.0)
        self.assertFalse(by_month["2026-08"]["is_future"])
        self.assertTrue(by_month["2026-09"]["is_future"])
        self.assertTrue(by_month["2026-12"]["is_future"])

    def test_monthly_bucket_zero_fills_but_does_not_extend_past_to_date_for_a_rolling_range(self):
        # A non-calendar-year range (e.g. 最近半年/最近一年, or any custom
        # span) has no natural "full period" to extend to -- it should only
        # zero-fill the months already inside [from_date, to_date], never
        # add months past to_date the way a real year view does.
        trades = [self._trade("2026-03-10", 40.0)]
        stats = app_main.build_trading_statistics(
            self._episodes(), trades, "2026-02-01", "2026-04-15", date(2026, 4, 15),
        )
        self.assertEqual(
            [bucket["month"] for bucket in stats["monthly"]], ["2026-02", "2026-03", "2026-04"],
        )
        self.assertFalse(any(bucket["is_future"] for bucket in stats["monthly"]))

    def test_daily_bucket_absent_when_current_month_still_in_progress_but_range_matches_today(self):
        # _month_bounds caps to_date at "today" for a still-open month --
        # _single_month_range must recognize that as the same single month,
        # not reject it just because to_date isn't the calendar month-end.
        # The calendar grid itself spans the full month regardless (31 days
        # for August) so it always renders as a real month layout instead of
        # stopping dead on today's cell -- only days past to_date get
        # flagged is_future, since nothing can have traded there yet.
        stats = app_main.build_trading_statistics(
            self._episodes(), [self._trade("2026-08-05", 10.0)], "2026-08-01", "2026-08-18", date(2026, 8, 18),
        )
        self.assertIsNotNone(stats["daily"])
        days = stats["daily"]["days"]
        self.assertEqual(len(days), 31)
        self.assertFalse(days[17]["is_future"])  # 08-18, the last real day
        self.assertTrue(days[18]["is_future"])  # 08-19, hasn't happened yet
        self.assertTrue(days[-1]["is_future"])  # 08-31

    def test_is_holiday_reads_the_known_holiday_table_not_the_exchange_calendar(self):
        # is_holiday must come from is_trading_weekday (backed by the
        # manually-maintained known-holiday table in 系统设置), not
        # trading_dates (the official exchange calendar _holding_days above
        # uses) -- that calendar only ever covers the past and lags a few
        # days behind "today" until the next daily-close sync, so a date
        # right up against today can be missing from it despite being a
        # real trading day. Confirmed live as the actual cause of today (and
        # the day before it) showing up tagged 休 before this fix. The
        # exchange calendar mock below is deliberately stale/wrong to prove
        # is_holiday doesn't consult it either way.
        with patch.object(app_main.market_data, "_load_calendar_dates", return_value=(["2026-08-01"], None)), \
             patch.object(app_main.market_data, "is_trading_weekday",
                          side_effect=lambda d: d != "2026-09-02" and date.fromisoformat(d).weekday() < 5):
            stats = app_main.build_trading_statistics(
                self._episodes(), [], "2026-08-01", "2026-09-02", date(2026, 9, 2),
            )
        by_date = {day["date"]: day for day in stats["daily_bars"]["days"]}
        # A real trading day missing from the (deliberately stale) exchange
        # calendar mock must not be misread as a holiday.
        self.assertFalse(by_date["2026-08-31"]["is_holiday"])
        # A plain weekday the known-holiday table says is closed must still
        # be flagged, even though weekday() alone wouldn't catch it.
        self.assertTrue(by_date["2026-09-02"]["is_holiday"])

    def test_equity_curve_covers_the_full_month_forward_filled_with_a_gap_for_the_future(self):
        # Same day-by-day x-axis as the calendar right above it, not just the
        # dates something actually closed on -- a quiet stretch before the
        # first close (or after the last one) should read as a flat line at
        # the running total, and a day that hasn't happened yet should be a
        # true gap (no cumulative_pnl key at all) rather than a flat line
        # drawn into the future.
        episodes = {"completed": [self._episode("2026-08-01", "2026-08-05", pnl=100.0)], "open_count": 0}
        stats = app_main.build_trading_statistics(
            episodes, [], "2026-08-01", "2026-08-18", date(2026, 8, 18),
        )
        curve = stats["equity_curve"]
        self.assertEqual(len(curve), 31)
        by_date = {point["date"]: point for point in curve}
        self.assertEqual(by_date["2026-08-01"]["cumulative_pnl"], 0.0)
        self.assertEqual(by_date["2026-08-04"]["cumulative_pnl"], 0.0)
        self.assertEqual(by_date["2026-08-05"]["cumulative_pnl"], 100.0)
        self.assertEqual(by_date["2026-08-18"]["cumulative_pnl"], 100.0)  # forward-filled through today
        self.assertNotIn("cumulative_pnl", by_date["2026-08-19"])  # hasn't happened yet
        self.assertNotIn("cumulative_pnl", by_date["2026-08-31"])

    def test_equity_curve_covers_all_12_months_for_a_year_view_forward_filled_with_a_gap_for_the_future(self):
        # Same idea one level up: a real "this year" view's equity curve
        # should have one point per calendar MONTH (matching monthly_list's
        # own grid, including the not-yet-happened months through December),
        # not one point per actual close and not sampled at daily
        # resolution either -- 月 is already this branch's display grain.
        episodes = {"completed": [self._episode("2026-03-01", "2026-03-10", pnl=200.0)], "open_count": 0}
        stats = app_main.build_trading_statistics(
            episodes, [], "2026-01-01", "2026-08-31", date(2026, 8, 31),
        )
        curve = stats["equity_curve"]
        self.assertEqual([point["date"] for point in curve], [f"2026-{m:02d}-01" for m in range(1, 13)])
        by_date = {point["date"]: point for point in curve}
        self.assertEqual(by_date["2026-01-01"]["cumulative_pnl"], 0.0)  # before the close
        self.assertEqual(by_date["2026-02-01"]["cumulative_pnl"], 0.0)
        self.assertEqual(by_date["2026-03-01"]["cumulative_pnl"], 200.0)  # the close landed in March
        self.assertEqual(by_date["2026-08-01"]["cumulative_pnl"], 200.0)  # forward-filled through today's month
        self.assertNotIn("cumulative_pnl", by_date["2026-09-01"])  # hasn't happened yet
        self.assertNotIn("cumulative_pnl", by_date["2026-12-01"])

    def _episode(self, open_date, close_date, pnl=10.0, ticker="600001", stock_name="示例股份", buy_cost=None):
        episode = {"ticker": ticker, "stock_name": stock_name, "open_date": open_date, "close_date": close_date, "pnl": pnl}
        if buy_cost is not None:
            episode["buy_cost"] = buy_cost
        return episode

    def test_holding_days_counts_trading_days_not_calendar_days(self):
        # Bought Friday 08-21, sold Monday 08-24 -- the fastest possible T+1
        # flip for a Friday buy, but (close - open).days would call that "3
        # days held" (the weekend counted in) right next to a Monday-buy/
        # Tuesday-sell trade that's the same trading speed but reads as "1
        # day". Counting trading-calendar dates in (open, close] instead
        # keeps both reading as the same 1-day flip.
        calendar_dates = ["2026-08-21", "2026-08-24", "2026-08-25"]  # 08-22/23 is a weekend, not in the calendar
        episodes = {
            "completed": [
                self._episode("2026-08-21", "2026-08-24"),  # crosses a weekend
                self._episode("2026-08-24", "2026-08-25"),  # adjacent trading days
            ],
            "open_count": 0,
        }
        with patch.object(app_main.market_data, "_load_calendar_dates", return_value=(calendar_dates, None)):
            stats = app_main.build_trading_statistics(
                episodes, [], "2026-08-01", "2026-08-31", date(2026, 8, 31),
            )
        rounds = stats["by_ticker"][0]["episodes"]
        by_close_date = {r["close_date"]: r for r in rounds}
        self.assertEqual(by_close_date["2026-08-24"]["holding_days"], 1)
        self.assertEqual(by_close_date["2026-08-25"]["holding_days"], 1)
        self.assertEqual(stats["avg_holding_days"], 1)

    def test_pct_and_split_holding_day_stats_are_computed_from_known_cost_basis_episodes(self):
        # Two wins (+10% and +20%, buy_cost 1000/2000) and one loss (-10%,
        # buy_cost 500) -- percentages are per-episode return, not scaled by
        # position size, so avg_win_pct is a plain (10+20)/2, not weighted
        # by the 2x difference in buy_cost between the two winners.
        episodes = {
            "completed": [
                self._episode("2026-08-01", "2026-08-03", pnl=100.0, buy_cost=1000.0),
                self._episode("2026-08-05", "2026-08-06", pnl=400.0, buy_cost=2000.0),
                self._episode("2026-08-10", "2026-08-12", pnl=-50.0, buy_cost=500.0),
            ],
            "open_count": 0,
        }
        stats = app_main.build_trading_statistics(
            episodes, [], "2026-08-01", "2026-08-31", date(2026, 8, 31),
        )
        self.assertAlmostEqual(stats["avg_win_pct"], 15.0)  # (10% + 20%) / 2
        self.assertAlmostEqual(stats["avg_loss_pct"], -10.0)
        self.assertAlmostEqual(stats["max_win_pct"], 20.0)
        self.assertAlmostEqual(stats["max_loss_pct"], -10.0)
        # avg_holding_days already covers the blended case (see the test
        # above) -- this just confirms the win/loss split lines up with the
        # same trading-day counting, not calendar days.
        self.assertIsNotNone(stats["avg_holding_days_win"])
        self.assertIsNotNone(stats["avg_holding_days_loss"])

    def test_pct_stats_skip_episodes_with_no_known_cost_basis(self):
        # An episode seeded from an opening position (never bought through
        # this app) has no real buy_cost -- it must not silently count as a
        # "0% return" win/loss, and must not be averaged in as if its % were
        # known. The absolute avg_win (not the pct version) still includes
        # it, since the currency amount IS known even when the cost basis
        # isn't.
        episodes = {
            "completed": [
                self._episode("2026-08-01", "2026-08-03", pnl=100.0, buy_cost=0.0),  # unknown cost basis
                self._episode("2026-08-05", "2026-08-06", pnl=300.0, buy_cost=1000.0),  # +30%
            ],
            "open_count": 0,
        }
        stats = app_main.build_trading_statistics(
            episodes, [], "2026-08-01", "2026-08-31", date(2026, 8, 31),
        )
        self.assertAlmostEqual(stats["avg_win"], 200.0)  # both wins count toward the absolute average
        self.assertAlmostEqual(stats["avg_win_pct"], 30.0)  # only the one with a known cost basis
        self.assertAlmostEqual(stats["max_win_pct"], 30.0)

    def test_pct_and_holding_day_stats_are_none_without_any_losses(self):
        episodes = {
            "completed": [self._episode("2026-08-01", "2026-08-03", pnl=100.0, buy_cost=1000.0)],
            "open_count": 0,
        }
        stats = app_main.build_trading_statistics(
            episodes, [], "2026-08-01", "2026-08-31", date(2026, 8, 31),
        )
        self.assertIsNone(stats["avg_loss_pct"])
        self.assertIsNone(stats["max_loss_pct"])
        self.assertIsNone(stats["avg_holding_days_loss"])
        self.assertIsNotNone(stats["avg_holding_days_win"])


class EquitySvgPointsTests(unittest.TestCase):
    def _curve(self, *pnls):
        return [{"date": f"2026-08-{i+1:02d}", "cumulative_pnl": pnl} for i, pnl in enumerate(pnls)]

    def test_color_follows_the_last_point_not_the_first(self):
        # Started the month up, ended it down -- the whole point is "how did
        # the month end up", so color must key off the LAST point.
        up_then_down = app_main._equity_svg_points(self._curve(500, 800, -200))
        self.assertEqual(up_then_down["color"], "#1f7a4d")  # green = loss, this app's own down convention
        down_then_up = app_main._equity_svg_points(self._curve(-500, -100, 300))
        self.assertEqual(down_then_up["color"], "#b8362f")  # red = gain

    def test_last_value_label_matches_the_actual_last_point(self):
        svg = app_main._equity_svg_points(self._curve(100, -50, 234.5))
        self.assertEqual(svg["last"]["label"], "+234.50")
        self.assertEqual(len(svg["markers"]), 3)

    def test_zero_tick_dropped_when_it_would_overlap_the_max_or_min_label(self):
        # The curve barely pokes above zero relative to a deep drawdown --
        # the zero gridline's own label would land right on top of the max
        # label's few pixels away. Reproduces the real "+254 / 0" overlap
        # seen in an actual monthly report before this was guarded against.
        svg = app_main._equity_svg_points(self._curve(254, -100, -5746))
        labels = [tick["label"] for tick in svg["y_ticks"]]
        self.assertNotIn("0", labels)

    def test_zero_tick_kept_when_it_has_room(self):
        svg = app_main._equity_svg_points(self._curve(1000, -1000))
        labels = [tick["label"] for tick in svg["y_ticks"]]
        self.assertIn("0", labels)

    def test_empty_curve_does_not_raise(self):
        svg = app_main._equity_svg_points([])
        self.assertEqual(svg["points"], "")


class StockReviewStatsTests(unittest.TestCase):
    def test_aggregates_grades_and_adherence_within_range(self):
        with tempfile.TemporaryDirectory() as directory:
            store = DailyPlanStore(Path(directory) / "plan.duckdb")
            store.save_stock_review(
                trade_date="2026-08-05", ticker="600001", stock_name="示例甲", review_status="completed",
                process_grade="A", plan_adherence="planned", lesson="按计划执行，很好",
            )
            store.save_stock_review(
                trade_date="2026-08-10", ticker="600002", stock_name="示例乙", review_status="completed",
                process_grade="C", plan_adherence="unplanned", lesson="临时冲动追高",
            )
            store.save_stock_review(
                trade_date="2026-08-12", ticker="600003", stock_name="示例丙", review_status="draft",
            )
            # Outside the queried range -- must not affect the aggregate.
            store.save_stock_review(
                trade_date="2026-09-01", ticker="600004", stock_name="示例丁", review_status="completed",
                process_grade="D", plan_adherence="unplanned", lesson="九月的事情",
            )
            result = store.get_stock_review_stats("2026-08-01", "2026-08-31")
        self.assertEqual(result["total"], 3)
        self.assertEqual(result["completed_count"], 2)
        self.assertEqual(result["grade_counts"], {"A": 1, "B": 0, "C": 1, "D": 0})
        self.assertAlmostEqual(result["avg_grade"], (4 + 2) / 2)
        self.assertEqual(result["adherence_counts"]["planned"], 1)
        self.assertEqual(result["adherence_counts"]["unplanned"], 1)
        self.assertEqual(result["adherence_total"], 2)  # the draft review has no adherence yet

    def test_empty_range_returns_zeroed_stats_not_an_error(self):
        with tempfile.TemporaryDirectory() as directory:
            store = DailyPlanStore(Path(directory) / "plan.duckdb")
            result = store.get_stock_review_stats("2026-08-01", "2026-08-31")
        self.assertEqual(result["total"], 0)
        self.assertIsNone(result["avg_grade"])
        self.assertEqual(result["adherence_total"], 0)


class StockColorTagTests(unittest.TestCase):
    def test_set_get_and_clear_color_roundtrip(self):
        with tempfile.TemporaryDirectory() as directory:
            store = FavoritesStore(Path(directory) / "favorites.duckdb")
            store.set_color("600519", STOCK_COLOR_PALETTE[0])
            self.assertEqual(store.get_colors(), {"600519": STOCK_COLOR_PALETTE[0]})

            # Re-setting the same ticker updates in place, not a second row.
            store.set_color("600519", STOCK_COLOR_PALETTE[1])
            self.assertEqual(store.get_colors(), {"600519": STOCK_COLOR_PALETTE[1]})

            store.clear_color("600519")
            self.assertEqual(store.get_colors(), {})

    def test_color_must_be_in_the_fixed_palette(self):
        with tempfile.TemporaryDirectory() as directory:
            store = FavoritesStore(Path(directory) / "favorites.duckdb")
            with self.assertRaises(ValueError):
                store.set_color("600519", "#123456")

    def test_untagged_stock_is_simply_absent_not_an_error(self):
        with tempfile.TemporaryDirectory() as directory:
            store = FavoritesStore(Path(directory) / "favorites.duckdb")
            store.clear_color("600519")  # never set -- must not raise
            self.assertEqual(store.get_colors(), {})


if __name__ == "__main__":
    unittest.main()
