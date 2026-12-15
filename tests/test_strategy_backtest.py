"""策略回测：统计口径（第二天开盘买、一字涨停买不进、跑赢大盘、连续入选只算第一天）
和收盘时记录当天信号。"""
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

from app.services import strategy_backtest
from app.services.market_cache_store import MarketCacheStore
from app.services.strategy_backtest import StrategyBacktest, record_day

START = date(2026, 1, 5)


def _day(index: int) -> str:
    return (START + timedelta(days=index)).isoformat()


def _bar(code, index, open_, high, low, close):
    return {"thscode": code, "trade_date": _day(index), "open": open_, "high": high, "low": low,
            "close": close, "volume": 1_000_000, "amount": 1_000_000 * close}


class BacktestStatsTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = MarketCacheStore(Path(self._tmp.name) / "market-cache.duckdb")
        bars = []
        for index in range(30):
            # A：第 5 天收盘 10，第 6 天起开 10、收 11 并一直停在 11
            if index <= 5:
                bars.append(_bar("600001.SH", index, 10, 10.2, 9.8, 10))
            elif index == 6:
                bars.append(_bar("600001.SH", index, 10, 11.2, 9.9, 11))
            else:
                bars.append(_bar("600001.SH", index, 11, 11.2, 10.8, 11))
            # B：一直 10 块不动
            bars.append(_bar("600002.SH", index, 10, 10.2, 9.8, 10))
            # C：第 6 天一字涨停（全天 11），之后不动
            if index <= 5:
                bars.append(_bar("600003.SH", index, 10, 10.2, 9.8, 10))
            else:
                bars.append(_bar("600003.SH", index, 11, 11, 11, 11))
        self.store.upsert_daily_bars(bars, source="test")
        self.store.replace_backtest_days([
            ("volume_surge", _day(4), []),
            ("volume_surge", _day(5), [{"thscode": "600001.SH", "score": 3}, {"thscode": "600003.SH", "score": 2}]),
            ("volume_surge", _day(6), [{"thscode": "600001.SH", "score": 3}]),
            ("new_high_low", _day(5), [{"thscode": "600002.SH", "score": 120, "detail": {"signal_side": "low"}}]),
            ("chip_breakout", _day(5), [{"thscode": "600001.SH", "score": 82, "detail": {"concentration_pct": 18}}]),
            # VCP：A 临界点 10.5（第 6 天最高 11.2 突破）、B 临界点 12（一直没突破）、
            # C 临界点 10.5（第 6 天一字涨停，买不进）
            ("vcp", _day(5), [
                {"thscode": "600001.SH", "score": 3, "detail": {"pivot_price": 10.5}},
                {"thscode": "600002.SH", "score": 2, "detail": {"pivot_price": 12}},
                {"thscode": "600003.SH", "score": 2, "detail": {"pivot_price": 10.5}},
            ]),
        ])

    def tearDown(self):
        self._tmp.cleanup()

    def _strategy(self, report, key):
        return next(item for item in report["strategies"] if item["key"] == key)

    def test_next_open_entry_locked_limit_up_and_excess(self):
        report = StrategyBacktest(self.store).report("all")
        surge = self._strategy(report, "volume_surge")
        one_day = surge["summary"][1]
        # 只有 A 算进收益（C 第二天一字涨停买不进），A 拿 1 天 +10% − 0.2% 成本
        self.assertEqual(one_day["n"], 1)
        self.assertEqual(one_day["n_locked"], 1)
        self.assertAlmostEqual(one_day["avg_ret"], 9.8)
        self.assertEqual(one_day["win_rate"], 100.0)
        # 大盘 = 能买进的 A(+10%)、B(0%) 平均 5%，A 跑赢 5%
        self.assertAlmostEqual(one_day["excess"], 5.0)
        self.assertEqual(surge["signals"], 2)
        self.assertEqual(surge["locked"], 1)
        self.assertEqual(surge["scanned_days"], 3)

    def test_consecutive_days_count_once_unless_all_days(self):
        first_only = self._strategy(StrategyBacktest(self.store).report("all"), "volume_surge")
        every_day = self._strategy(StrategyBacktest(self.store).report("all", all_days=True), "volume_surge")
        self.assertEqual(first_only["summary"][1]["n"], 1)
        # A 第 6 天又入选：第 7 天开 11 收 11，毛收益 0
        self.assertEqual(every_day["summary"][1]["n"], 2)
        self.assertAlmostEqual(every_day["summary"][1]["avg_ret"], (9.8 - 0.2) / 2)

    def test_new_high_low_split_and_chip_thresholds(self):
        report = StrategyBacktest(self.store).report("all")
        self.assertEqual(self._strategy(report, "new_low")["signals"], 1)
        self.assertEqual(self._strategy(report, "new_high")["signals"], 0)
        self.assertAlmostEqual(self._strategy(report, "new_low")["summary"][1]["excess"], -5.0)
        # 集中度 18%：算进 ≤20%、≤25%，不算进 ≤15%
        self.assertEqual(self._strategy(report, "chip_breakout@15")["signals"], 0)
        self.assertEqual(self._strategy(report, "chip_breakout@20")["signals"], 1)
        self.assertEqual(self._strategy(report, "chip_breakout@25")["signals"], 1)

    def test_vcp_breakout_buys_on_the_day_price_crosses_the_pivot(self):
        report = StrategyBacktest(self.store).report("all")
        breakout = self._strategy(report, "vcp_breakout")
        one_day = breakout["summary"][1]
        # 只有 A 买进：第 6 天开 10 没到临界点，盘中突破按 10.5 买，当天收 11
        self.assertEqual(one_day["n"], 1)
        self.assertAlmostEqual(one_day["avg_ret"], (11 / 10.5 - 1 - 0.002) * 100, places=2)
        self.assertEqual(breakout["locked"], 1)  # C 一字涨停
        self.assertEqual(breakout["untriggered"], 1)  # B 没突破
        self.assertEqual(breakout["signals"], 3)
        # 大盘：买入前一天（第 5 天）选出、第 6 天开盘买的全市场平均 = (10% + 0%) / 2
        self.assertAlmostEqual(one_day["excess"], (11 / 10.5 - 1 - 0.05) * 100, places=2)
        # 原来的"第二天开盘买"照常：A +10%、B 0%，C 买不进
        self.assertEqual(self._strategy(report, "vcp")["summary"][1]["n"], 2)

    def test_holding_longer_than_available_history_is_left_out(self):
        report = StrategyBacktest(self.store).report("all")
        surge = self._strategy(report, "volume_surge")
        self.assertEqual(surge["summary"][20]["n"], 1)  # 第 5 天 + 20 天还在 30 天以内
        self.assertTrue(report["available"])

    def test_no_data_yet(self):
        with tempfile.TemporaryDirectory() as tmp:
            empty = MarketCacheStore(Path(tmp) / "market-cache.duckdb")
            self.assertFalse(StrategyBacktest(empty).report("1y")["available"])


class RecordDayTests(unittest.TestCase):
    def test_reuses_live_results_and_rescans_the_rest(self):
        cache = mock.Mock()
        cache.replace_backtest_days.return_value = 3
        live = {
            "vcp": [{"thscode": "600001.SH", "ticker": "600001", "name": "甲", "contraction_count": 3,
                     "pivot_price": 12.5, "pattern_path": [[1, 2]]}],
            "volume_surge": [{"thscode": "600002.SH", "ticker": "600002", "name": "乙", "score": 2.5,
                              "amount_ratio5": 2.5}],
            "chip_breakout": [{"thscode": "600003.SH", "score": 90}],
        }
        scanned = []

        def fake_scan(market_cache, strategy_key, trade_date, *, share_basis_date):
            scanned.append(strategy_key)
            if strategy_key == "macd_golden_cross":
                raise RuntimeError("boom")
            return []

        with mock.patch.object(strategy_backtest, "scan_for_backtest", side_effect=fake_scan):
            result = record_day(cache, "2026-12-01", live_results=live)
        self.assertNotIn("vcp", scanned)
        self.assertNotIn("volume_surge", scanned)
        self.assertIn("chip_breakout", scanned)  # 回测口径放宽到 25%，和侧栏不同，总要重算
        self.assertIn("relative_strength", scanned)  # 侧栏没开的策略也记
        self.assertEqual(result["failures"].keys(), {"macd_golden_cross"})
        days = {key: rows for key, _, rows in cache.replace_backtest_days.call_args.args[0]}
        self.assertNotIn("macd_golden_cross", days)
        self.assertEqual(days["vcp"][0]["score"], 3)
        self.assertNotIn("pattern_path", days["vcp"][0]["detail"])
        self.assertEqual(days["volume_surge"][0]["score"], 2.5)


if __name__ == "__main__":
    unittest.main()
