from __future__ import annotations

import tempfile
import unittest
from datetime import date
from pathlib import Path

from app.services.cn_market_holidays import KNOWN_HOLIDAYS, MAX_KNOWN_DATE
from app.services.market_data import MarketDataService


class Bundled2027ScheduleTests(unittest.TestCase):
    """国办发明电〔2026〕10号, the State Council's 2027 schedule."""

    def test_every_2027_closed_day_and_nothing_else(self):
        dates = {entry["date"] for entry in KNOWN_HOLIDAYS if entry["date"].startswith("2027")}
        expected = (
            ["2027-01-01", "2027-01-02", "2027-01-03"]
            + [f"2027-02-{day:02d}" for day in range(5, 14)]
            + ["2027-04-03", "2027-04-04", "2027-04-05"]
            + [f"2027-05-{day:02d}" for day in range(1, 6)]
            + ["2027-06-09", "2027-09-15"]
            + [f"2027-10-{day:02d}" for day in range(1, 8)]
        )
        self.assertEqual(dates, set(expected))
        self.assertEqual(len(dates), 29)
        self.assertEqual(MAX_KNOWN_DATE, "2027-10-07")

    def test_makeup_workdays_are_weekends_and_stay_closed(self):
        # 调休上班 days: the exchanges are shut on weekends anyway, so none of
        # them may turn into a trading day.
        for text in ("2027-01-31", "2027-02-14", "2027-05-08", "2027-09-26", "2027-10-09"):
            self.assertGreaterEqual(date.fromisoformat(text).weekday(), 5, text)

    def test_no_duplicate_dates(self):
        dates = [entry["date"] for entry in KNOWN_HOLIDAYS]
        self.assertEqual(len(dates), len(set(dates)))


class EnsureCurrentTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.service = MarketDataService(Path(self.directory.name))

    def tearDown(self):
        self.directory.cleanup()

    def test_an_empty_table_gets_the_bundled_schedule(self):
        self.assertTrue(self.service.ensure_known_holidays_current())
        coverage = self.service.get_holiday_coverage()
        self.assertEqual(coverage["max_known_date"], "2027-10-07")
        self.assertEqual(self.service.next_trading_weekday("2027-09-30"), "2027-10-08")
        self.assertEqual(self.service.next_trading_weekday("2027-02-04"), "2027-02-15")

    def test_a_table_that_stops_earlier_is_brought_forward(self):
        self.service.import_known_holidays("2026-10-01 国庆节")
        self.assertTrue(self.service.ensure_known_holidays_current())
        self.assertEqual(self.service.get_holiday_coverage()["max_known_date"], "2027-10-07")

    def test_a_table_reaching_further_is_left_alone(self):
        self.service.import_known_holidays("2028-01-03 元旦")
        self.assertFalse(self.service.ensure_known_holidays_current())
        self.assertEqual(self.service.get_holiday_coverage()["max_known_date"], "2028-01-03")
        self.assertEqual(self.service.get_holiday_coverage()["count"], 1)


if __name__ == "__main__":
    unittest.main()
