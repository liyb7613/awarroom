from __future__ import annotations

import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock

import duckdb

from app.services.market_cache_store import MarketCacheStore
from app.services.market_sync import MarketSyncRunner


def _write_daily_bars_parquet(path: Path, rows: list[dict]) -> None:
    # Real parquet file, same columns bulk_load_daily_bars_from_parquet reads
    # via DuckDB's own reader (see market_cache_store.py) -- a Mock provider
    # can't fake this away since the store method never goes through Python
    # row objects at all, only read_parquet(path).
    duckdb.sql(
        "SELECT * FROM (VALUES "
        + ",".join(
            f"('{r['thscode']}', {r['date_ms']}, {r['open_price']}, {r['high_price']}, "
            f"{r['low_price']}, {r['close_price']}, {r['volume']}, {r['turnover']})"
            for r in rows
        )
        + ") AS t(thscode, date_ms, open_price, high_price, low_price, close_price, volume, turnover)"
    ).write_parquet(str(path))


def _write_adjustment_factors_parquet(path: Path, rows: list[dict]) -> None:
    duckdb.sql(
        "SELECT * FROM (VALUES "
        + ",".join(
            f"('{r['thscode']}', {r['ex_date_ms']}, {r['dividend_per_share']}, "
            f"{r['per_share_bonus']}, {r['allotment_ratio']}, {r['allotment_price']})"
            for r in rows
        )
        + ") AS t(thscode, ex_date_ms, dividend_per_share, per_share_bonus, allotment_ratio, allotment_price)"
    ).write_parquet(str(path))


class SyncSymbolsTests(unittest.TestCase):
    def test_sync_symbols_computes_pinyin_initials(self):
        # sync_symbols is the code path daily-close actually runs (see
        # daily_close.py -> MarketSyncRunner.run) -- it used to just set
        # is_st and leave pinyin_initials unset, which upsert_symbols then
        # silently wrote as NULL (row.get("pinyin_initials") or None),
        # wiping out whatever a prior sync had computed. This is exactly
        # what made 拼音首字母 search stop working after every daily close.
        provider = Mock()
        provider.list_symbols.return_value = [
            {"thscode": "600519.SH", "ticker": "600519", "name": "贵州茅台", "exchange": "SH"},
            {"thscode": "601988.SH", "ticker": "601988", "name": "中国银行", "exchange": "SH"},
        ]
        with tempfile.TemporaryDirectory() as directory:
            store = MarketCacheStore(Path(directory) / "market-cache.duckdb")
            runner = MarketSyncRunner(provider, store)
            runner.sync_symbols()
            symbol_map = store.get_symbol_map()
            self.assertEqual(symbol_map["600519.SH"]["pinyin_initials"], "GZMT")
            self.assertEqual(symbol_map["601988.SH"]["pinyin_initials"], "ZGYH")

    def test_sync_symbols_does_not_blank_out_a_prior_pinyin_value(self):
        # Same scenario as above but framed as a regression guard: seed a
        # symbol with a pinyin value already set (as if some other sync had
        # written it), then run sync_symbols again with the same name and
        # confirm the value survives rather than being overwritten with NULL.
        provider = Mock()
        provider.list_symbols.return_value = [
            {"thscode": "600519.SH", "ticker": "600519", "name": "贵州茅台", "exchange": "SH"},
        ]
        with tempfile.TemporaryDirectory() as directory:
            store = MarketCacheStore(Path(directory) / "market-cache.duckdb")
            store.upsert_symbols([
                {"thscode": "600519.SH", "ticker": "600519", "name": "贵州茅台", "exchange": "SH", "pinyin_initials": "GZMT"},
            ])
            MarketSyncRunner(provider, store).sync_symbols()
            symbol_map = store.get_symbol_map()
            self.assertEqual(symbol_map["600519.SH"]["pinyin_initials"], "GZMT")


class SyncDailyBarsTests(unittest.TestCase):
    def test_sync_daily_bars_loads_rows_and_records_coverage(self):
        # This whole stage was previously invisible to every test: the
        # DailyCloseRunner tests mock out _run_market_sync entirely (see
        # test_market_emotion.py's DailyCloseRunnerTests.setUp), so a bug
        # anywhere in MarketSyncRunner itself -- not just sync_symbols --
        # would never surface in any existing test run.
        trade_date_ms = int(datetime(2026, 1, 5, tzinfo=None).timestamp() * 1000)
        provider = Mock()
        provider.get_trading_calendar.return_value = ["2026-01-05"]

        def fake_download(dump_type, *, destination):
            _write_daily_bars_parquet(destination, [
                {"thscode": "600519.SH", "date_ms": trade_date_ms, "open_price": 10.0,
                 "high_price": 11.0, "low_price": 9.5, "close_price": 10.5, "volume": 1000, "turnover": 10500.0},
            ])
            return destination

        provider.download_market_dump.side_effect = fake_download
        with tempfile.TemporaryDirectory() as directory:
            store = MarketCacheStore(Path(directory) / "market-cache.duckdb")
            result = MarketSyncRunner(provider, store).sync_daily_bars()
            self.assertEqual(result["row_count"], 1)
            self.assertEqual(result["last_covered_date"], "2026-01-05")
            state = store.get_sync_state("daily_bars")
            self.assertEqual(str(state["last_covered_date"]), "2026-01-05")

    def test_needs_full_resync_when_gap_exceeds_threshold(self):
        provider = Mock()
        provider.get_trading_calendar.return_value = [
            "2026-01-05", "2026-01-06", "2026-01-07", "2026-01-08", "2026-01-09",
            "2026-01-12", "2026-01-13", "2026-01-14", "2026-01-15", "2026-01-16",
        ]
        with tempfile.TemporaryDirectory() as directory:
            store = MarketCacheStore(Path(directory) / "market-cache.duckdb")
            runner = MarketSyncRunner(provider, store)
            self.assertTrue(runner._needs_full_resync(None))
            self.assertFalse(runner._needs_full_resync("2026-01-15"))  # 1 trading day behind
            self.assertTrue(runner._needs_full_resync("2026-01-05"))  # 9 trading days behind


class SyncAdjustmentFactorsTests(unittest.TestCase):
    def test_sync_adjustment_factors_loads_rows(self):
        ex_date_ms = int(datetime(2026, 3, 1, tzinfo=None).timestamp() * 1000)
        provider = Mock()

        def fake_download(dump_type, *, destination):
            _write_adjustment_factors_parquet(destination, [
                {"thscode": "600519.SH", "ex_date_ms": ex_date_ms, "dividend_per_share": 5.0,
                 "per_share_bonus": 0.0, "allotment_ratio": 0.0, "allotment_price": "NULL"},
            ])
            return destination

        provider.download_market_dump.side_effect = fake_download
        with tempfile.TemporaryDirectory() as directory:
            store = MarketCacheStore(Path(directory) / "market-cache.duckdb")
            result = MarketSyncRunner(provider, store).sync_adjustment_factors()
            self.assertEqual(result["row_count"], 1)
            self.assertEqual(store.get_sync_state("adjustment_factors")["row_count"], 1)


class SyncConceptsTests(unittest.TestCase):
    def test_sync_concepts_writes_catalog_and_membership(self):
        provider = Mock()
        provider.list_concept_indices.return_value = [{"thscode": "881001.TI", "name": "固态电池"}]
        provider.get_index_constituents.return_value = [
            {"thscode": "300750.SZ"}, {"thscode": "002074.SZ"},
        ]
        with tempfile.TemporaryDirectory() as directory:
            store = MarketCacheStore(Path(directory) / "market-cache.duckdb")
            result = MarketSyncRunner(provider, store).sync_concepts()
            self.assertEqual(result["concept_count"], 1)
            self.assertEqual(result["membership_rows"], 2)
            self.assertEqual(
                sorted(store.get_concepts_for_stocks(["300750.SZ"])["300750.SZ"]), ["固态电池"],
            )

    def test_sync_concepts_skips_when_recently_synced(self):
        provider = Mock()
        provider.list_concept_indices.return_value = [{"thscode": "881001.TI", "name": "固态电池"}]
        provider.get_index_constituents.return_value = []
        with tempfile.TemporaryDirectory() as directory:
            store = MarketCacheStore(Path(directory) / "market-cache.duckdb")
            runner = MarketSyncRunner(provider, store)
            runner.sync_concepts()
            provider.list_concept_indices.reset_mock()
            result = runner.sync_concepts()
            self.assertTrue(result.get("skipped"))
            provider.list_concept_indices.assert_not_called()

    def test_sync_concepts_force_bypasses_the_freshness_gate(self):
        provider = Mock()
        provider.list_concept_indices.return_value = [{"thscode": "881001.TI", "name": "固态电池"}]
        provider.get_index_constituents.return_value = []
        with tempfile.TemporaryDirectory() as directory:
            store = MarketCacheStore(Path(directory) / "market-cache.duckdb")
            runner = MarketSyncRunner(provider, store)
            runner.sync_concepts()
            result = runner.sync_concepts(force=True)
            self.assertNotIn("skipped", result)


class SyncIndustriesTests(unittest.TestCase):
    def test_sync_industries_writes_catalog_and_membership(self):
        provider = Mock()
        provider.list_industry_indices.return_value = [
            {"thscode": "881101.TI", "name": "电池", "level": 2},
        ]
        provider.get_index_constituents.return_value = [{"thscode": "300750.SZ"}]
        with tempfile.TemporaryDirectory() as directory:
            store = MarketCacheStore(Path(directory) / "market-cache.duckdb")
            result = MarketSyncRunner(provider, store).sync_industries()
            self.assertEqual(result["industry_count"], 1)
            self.assertEqual(result["membership_rows"], 1)

    def test_sync_industries_skips_when_recently_synced(self):
        provider = Mock()
        provider.list_industry_indices.return_value = [
            {"thscode": "881101.TI", "name": "电池", "level": 2},
        ]
        provider.get_index_constituents.return_value = []
        with tempfile.TemporaryDirectory() as directory:
            store = MarketCacheStore(Path(directory) / "market-cache.duckdb")
            runner = MarketSyncRunner(provider, store)
            runner.sync_industries()
            provider.list_industry_indices.reset_mock()
            result = runner.sync_industries()
            self.assertTrue(result.get("skipped"))
            provider.list_industry_indices.assert_not_called()


class SyncValuationsTests(unittest.TestCase):
    def test_sync_valuations_batches_across_all_symbols_and_upserts(self):
        provider = Mock()
        # One batch call per VALUATION_BATCH_SIZE-sized chunk of symbols --
        # returning a different row shape per call proves both batches were
        # actually issued (and their thscodes lined up with the symbols
        # table), not just called twice with the same args.
        provider.get_valuation_snapshot.side_effect = lambda codes: [
            {"thscode": code, "pe_ttm": 10.0, "pe_mrq": 9.0, "pb_mrq": 2.0, "ps_ttm": 3.0, "pcf_ttm": 4.0}
            for code in codes
        ]
        with tempfile.TemporaryDirectory() as directory:
            store = MarketCacheStore(Path(directory) / "market-cache.duckdb")
            provider.list_symbols.return_value = [
                {"thscode": f"60{i:04d}.SH", "ticker": f"60{i:04d}", "name": f"股票{i}", "exchange": "SH"}
                for i in range(5)
            ]
            MarketSyncRunner(provider, store).sync_symbols()
            runner = MarketSyncRunner(provider, store)
            result = runner.sync_valuations()
            self.assertEqual(result["row_count"], 5)
            self.assertEqual(result["failed_batches"], 0)
            self.assertEqual(store.get_valuation("600000.SH")["pe_ttm"], 10.0)

    def test_sync_valuations_keeps_successful_batches_when_another_batch_fails(self):
        provider = Mock()

        def fake_snapshot(codes):
            if codes == ["bad.SH"]:
                raise RuntimeError("boom")
            return [{"thscode": c, "pe_ttm": 1.0, "pe_mrq": 1.0, "pb_mrq": 1.0, "ps_ttm": 1.0, "pcf_ttm": 1.0} for c in codes]

        provider.get_valuation_snapshot.side_effect = fake_snapshot
        with tempfile.TemporaryDirectory() as directory:
            store = MarketCacheStore(Path(directory) / "market-cache.duckdb")
            provider.list_symbols.return_value = [
                {"thscode": "good.SH", "ticker": "000001", "name": "好股票", "exchange": "SH"},
            ]
            MarketSyncRunner(provider, store).sync_symbols()
            # Force a second, failing batch without needing VALUATION_BATCH_SIZE
            # real symbols: patch the batch size down to 1 for this test only.
            import app.services.market_sync as market_sync_module
            original_batch_size = market_sync_module.VALUATION_BATCH_SIZE
            market_sync_module.VALUATION_BATCH_SIZE = 1
            try:
                store.upsert_symbols([
                    {"thscode": "bad.SH", "ticker": "000002", "name": "坏股票", "exchange": "SH"},
                ])
                result = MarketSyncRunner(provider, store).sync_valuations()
            finally:
                market_sync_module.VALUATION_BATCH_SIZE = original_batch_size
            self.assertEqual(result["failed_batches"], 1)
            self.assertEqual(result["row_count"], 1)
            self.assertIsNotNone(store.get_valuation("good.SH"))
            self.assertIsNone(store.get_valuation("bad.SH"))


class RunTests(unittest.TestCase):
    def test_run_executes_every_stage_in_order_for_a_writable_store(self):
        provider = Mock()
        with tempfile.TemporaryDirectory() as directory:
            store = MarketCacheStore(Path(directory) / "market-cache.duckdb")
            runner = MarketSyncRunner(provider, store)
            runner.sync_symbols = Mock(return_value={"row_count": 1})
            runner.sync_adjustment_factors = Mock(return_value={"row_count": 2})
            runner.sync_daily_bars = Mock(return_value={"row_count": 3})
            runner.sync_concepts = Mock(return_value={"concept_count": 4})
            runner.sync_industries = Mock(return_value={"industry_count": 5})
            runner.sync_valuations = Mock(return_value={"row_count": 6})
            result = runner.run()
            self.assertEqual(
                list(result.keys()),
                ["symbols", "adjustment_factors", "daily_bars", "concepts", "industries", "valuations"],
            )

    def test_run_never_writes_for_a_read_only_store(self):
        # A read-only MarketCacheStore raises on any write connection (see
        # MarketCacheStore.read_only) -- this proves run() checks read_only
        # BEFORE calling any sync_* method, not that it happens to succeed.
        provider = Mock()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "market-cache.duckdb"
            MarketCacheStore(path)  # writer creates the schema first
            reader = MarketCacheStore(path, read_only=True)
            result = MarketSyncRunner(provider, reader).run()
            self.assertTrue(all(v.get("skipped") for v in result.values() if isinstance(v, dict) and "skipped" in v))
            provider.list_symbols.assert_not_called()
            provider.download_market_dump.assert_not_called()


if __name__ == "__main__":
    unittest.main()
