from __future__ import annotations

import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

from app.services import us_screening
from app.services.market_cache_store import MarketCacheStore
from app.services.plan_store import DailyPlanStore

TRADE_DATE = "2026-11-27"


def weekdays_back(end: str, count: int) -> list[str]:
    days, current = [], date.fromisoformat(end)
    while len(days) < count:
        if current.weekday() < 5:
            days.append(current.isoformat())
        current -= timedelta(days=1)
    return list(reversed(days))


class UsScreeningTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = MarketCacheStore(Path(directory.name) / "cache.duckdb")
        self.plan_store = DailyPlanStore(Path(directory.name) / "personal.duckdb")
        self.store.replace_us_symbols([
            {"symbol": "RISE", "name": "Rising Co. Common Stock", "exchange": "NASDAQ", "tradable": True},
            {"symbol": "FLAT", "name": "Flat Corp", "exchange": "NYSE", "tradable": True},
            {"symbol": "PENNY", "name": "Penny Inc", "exchange": "NASDAQ", "tradable": True},
            {"symbol": "THIN", "name": "Thin Trading Inc", "exchange": "NASDAQ", "tradable": True},
            {"symbol": "SPYX", "name": "Some S&P 500 ETF", "exchange": "ARCA", "tradable": True},
            {"symbol": "REIT", "name": "Vornado Realty Trust", "exchange": "NYSE", "tradable": True},
        ])
        bars = []
        for index, day in enumerate(weekdays_back(TRADE_DATE, 300)):
            for symbol, close, volume in (
                ("RISE", 20 + index * 0.1, 2_000_000),   # steady climb → fresh 250-day high today
                ("FLAT", 30.0, 2_000_000),
                ("PENNY", 1.5, 50_000_000),              # below the $5 price floor
                ("THIN", 40.0, 1_000),                   # far below the turnover floor
                ("SPYX", 20 + index * 0.1, 5_000_000),   # rising too, but an ETF
                ("REIT", 25.0, 2_000_000),               # "Trust" in a common stock's name is fine
            ):
                bars.append({"symbol": symbol, "trade_date": day, "open": close, "high": close, "low": close,
                             "close": close, "volume": volume, "vwap": close})
        self.store.upsert_us_daily_bars(bars)

    def universe(self) -> set[str]:
        return {row["symbol"] for row in self.store.run_readonly_sql("SELECT symbol FROM us_scan_universe")}

    def test_standard_universe_keeps_only_liquid_common_stock(self):
        preset = us_screening.PRESETS["standard"]
        self.store.rebuild_us_scan_universe(TRADE_DATE, min_price=preset["min_price"], min_amount=preset["min_amount"],
                                            exclude_name_pattern=us_screening.EXCLUDE_NAME_PATTERN)
        self.assertEqual(self.universe(), {"RISE", "FLAT", "REIT"})

    def test_loose_preset_lets_the_cheaper_stock_in_but_never_the_etf(self):
        preset = us_screening.PRESETS["loose"]
        self.store.rebuild_us_scan_universe(TRADE_DATE, min_price=1.0, min_amount=preset["min_amount"],
                                            exclude_name_pattern=us_screening.EXCLUDE_NAME_PATTERN)
        self.assertIn("PENNY", self.universe())
        self.assertNotIn("SPYX", self.universe())

    def test_a_share_strategy_runs_unchanged_on_us_data(self):
        result = us_screening.run_us_screens(self.store, self.plan_store, TRADE_DATE)
        self.assertEqual(result["preset"], "standard")
        self.assertEqual(result["universe"], 3)
        highs = self.store.get_screener_candidates("us_new_high_low", TRADE_DATE)
        self.assertEqual([row["ticker"] for row in highs], ["RISE"])
        self.assertEqual(set(result["counts"]), set(us_screening.STRATEGY_TOGGLES))
        state = self.store.get_sync_state("screener_us_new_high_low")
        self.assertEqual(str(state["last_covered_date"]), TRADE_DATE)

    def test_a_disabled_strategy_is_skipped_for_both_markets(self):
        self.plan_store.update_feature_setting(feature_key="new_high_low_strategy", enabled=False)
        result = us_screening.run_us_screens(self.store, self.plan_store, TRADE_DATE)
        self.assertNotIn("new_high_low", result["counts"])
        groups = us_screening.latest_candidates(self.store, self.plan_store)
        self.assertNotIn("us_new_high_low", [group["key"] for group in groups])

    def test_the_chosen_preset_is_remembered(self):
        self.plan_store.set_text_setting(us_screening.SETTING_KEY, "strict")
        self.assertEqual(us_screening.preset_of(self.plan_store), "strict")
        self.plan_store.set_text_setting(us_screening.SETTING_KEY, "bogus")
        self.assertEqual(us_screening.preset_of(self.plan_store), "standard")

    def test_sidebar_groups_carry_the_newest_scan(self):
        us_screening.run_us_screens(self.store, self.plan_store, TRADE_DATE)
        groups = {group["key"]: group for group in us_screening.latest_candidates(self.store, self.plan_store)}
        self.assertEqual(groups["us_new_high_low"]["trade_date"], TRADE_DATE)
        self.assertEqual(groups["us_new_high_low"]["rows"][0]["ticker"], "RISE")


class UsVcpScanTests(unittest.TestCase):
    """原版 VCP 只留相对强度前 30% 的票，强的排前面。"""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = MarketCacheStore(Path(directory.name) / "cache.duckdb")
        self.plan_store = DailyPlanStore(Path(directory.name) / "personal.duckdb")

    def load(self, laggard_gain: float):
        """COIL 一年涨约 1 倍并在高位收缩；另外三只一年涨 laggard_gain（不是 VCP）。"""
        from tests.test_vcp_screener import US_PRICE, US_VOLUME, _build_rows

        days = weekdays_back(TRADE_DATE, 300)
        symbols = [{"symbol": "COIL", "name": "Coil Inc", "exchange": "NYSE", "tradable": True}]
        coil = _build_rows(US_PRICE, US_VOLUME, count=300)
        bars = [{"symbol": "COIL", "trade_date": day, "open": row["open"], "high": row["high"], "low": row["low"],
                 "close": row["close"], "volume": row["volume"], "vwap": row["close"]} for day, row in zip(days, coil)]
        for name in ("AAA", "BBB", "CCC"):
            symbols.append({"symbol": name, "name": f"{name} Corp", "exchange": "NYSE", "tradable": True})
            for index, day in enumerate(days):
                close = 20 * (1 + laggard_gain * index / 299)
                bars.append({"symbol": name, "trade_date": day, "open": close, "high": close, "low": close,
                             "close": close, "volume": 2_000_000, "vwap": close})
        self.store.replace_us_symbols(symbols)
        self.store.upsert_us_daily_bars(bars)

    def scan(self) -> list[dict]:
        us_screening.run_us_screens(self.store, self.plan_store, TRADE_DATE)
        return self.store.get_screener_candidates("us_vcp", TRADE_DATE)

    def test_strongest_stock_with_a_vcp_is_kept_with_its_rs_rank(self):
        self.load(laggard_gain=0.2)
        rows = self.scan()
        self.assertEqual([row["ticker"] for row in rows], ["COIL"])
        self.assertEqual(rows[0]["rs_rank"], 75)

    def test_vcp_is_dropped_when_others_are_stronger(self):
        self.load(laggard_gain=5.0)
        self.assertEqual(self.scan(), [])


if __name__ == "__main__":
    unittest.main()
