"""筹码分布 Python 版与图上 JS 版结果一致（tests/fixtures/chip_parity.json 由 JS 版算出；
JS 那边 tests/js/chip-distribution.test.mjs 也会用同一份数据核对自己没变）。"""
import json
import unittest
from pathlib import Path

from app.services.chip_distribution import compute_chip_distribution, day_average_price

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "chip_parity.json").read_text(encoding="utf-8"))


class ChipParityTests(unittest.TestCase):
    def test_python_matches_javascript(self):
        for case in FIXTURE["cases"]:
            with self.subTest(end=case["end"], bins=case["bins"], lookback=case["lookback"]):
                result = compute_chip_distribution(
                    FIXTURE["rows"], case["end"], FIXTURE["shares"], bins=case["bins"], lookback=case["lookback"],
                )
                expected = case["stats"]
                stats = result["stats"]
                self.assertAlmostEqual(stats["profit_ratio"], expected["profitRatio"], places=9)
                self.assertAlmostEqual(stats["average_cost"], expected["averageCost"], places=9)
                for key in ("range90", "range70"):
                    for field in ("low", "high", "concentration"):
                        self.assertAlmostEqual(stats[key][field], expected[key][field], places=9)

    def test_average_price_falls_back_outside_the_day_range(self):
        self.assertEqual(day_average_price({"high": 12, "low": 10, "close": 11, "volume": 100, "amount": 1100}), 11)
        self.assertAlmostEqual(day_average_price({"high": 6, "low": 5, "close": 5.5, "volume": 100, "amount": 1100}), 5.5)

    def test_no_shares_or_rows_returns_none(self):
        self.assertIsNone(compute_chip_distribution([], 0, 1e8))
        self.assertIsNone(compute_chip_distribution(FIXTURE["rows"], 10, 0))



class _FakeCache:
    """只实现 scan_chip_breakout 用到的几个读取方法。"""

    def __init__(self, bars, prefilter, equity, basis):
        self.bars, self.prefilter, self.equity, self.basis = bars, prefilter, equity, basis

    def run_readonly_sql(self, sql):
        if "v_daily_qfq q" in sql:  # 预筛 SQL
            return self.prefilter
        codes = [code for code in self.bars if f"'{code}'" in sql]
        return [row for code in sorted(codes) for row in self.bars[code]]

    def get_stock_equity(self, thscodes):
        return {code: {"holder_equity": self.equity[code]} for code in thscodes if code in self.equity}

    def get_pb_and_raw_close(self, thscodes, trade_date):
        return {code: self.basis[code] for code in thscodes if code in self.basis}


class ChipBreakoutScanTests(unittest.TestCase):
    def _bars(self, code, base_low, base_high, today):
        from datetime import date, timedelta
        start = date(2026, 1, 1)
        rows = []
        for index in range(200):
            day = (start + timedelta(days=index)).isoformat()
            rows.append({"thscode": code, "trade_date": day, "open": base_low, "high": base_high, "low": base_low,
                         "close": (base_low + base_high) / 2, "volume": 3_000_000,
                         "amount": 3_000_000 * (base_low + base_high) / 2})
        last_day = (start + timedelta(days=200)).isoformat()
        rows.append({"thscode": code, "trade_date": last_day, **today})
        return rows, last_day

    def test_tight_chips_broken_out_is_picked_wide_or_unknown_are_not(self):
        from app.services.screener_strategies import scan_chip_breakout
        breakout = {"open": 10.2, "high": 10.9, "low": 10.2, "close": 10.8, "volume": 9_000_000, "amount": 9_000_000 * 10.6}
        tight, trade_date = self._bars("600001.SH", 9.9, 10.1, breakout)
        wide, _ = self._bars("600002.SH", 6.0, 14.0, {**breakout, "high": 14.5, "close": 14.4, "low": 13.5})
        unknown, _ = self._bars("600003.SH", 9.9, 10.1, breakout)
        prefilter = [{"thscode": code, "ticker": code[:6], "name": code, "amount_ratio5": 3.0, "change_pct": 7.0}
                     for code in ("600001.SH", "600002.SH", "600003.SH")]
        cache = _FakeCache(
            bars={"600001.SH": tight, "600002.SH": wide, "600003.SH": unknown},
            prefilter=prefilter,
            equity={"600001.SH": 1e9, "600002.SH": 1e9},  # 600003 还没补查净资产
            basis={code: {"pb_mrq": 1.0, "close": 10.0} for code in ("600001.SH", "600002.SH", "600003.SH")},
        )
        result = scan_chip_breakout(cache, trade_date)
        self.assertEqual([item["thscode"] for item in result], ["600001.SH"])
        detail = result[0]["detail"]
        self.assertLessEqual(detail["concentration_pct"], 15)
        self.assertLess(detail["breakout_price"], 10.8)


if __name__ == "__main__":
    unittest.main()
