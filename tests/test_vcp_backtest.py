from __future__ import annotations

import unittest
from datetime import date, timedelta

from app.services.vcp_backtest import (
    build_episodes,
    compute_episode_outcome,
    summarize_by_leg_count,
    summarize_outcomes,
)


def _trading_dates(count: int, start=date(2026, 1, 5)):
    # Weekdays only, a reasonable stand-in for a real trading calendar —
    # nothing here depends on actual A-share holidays.
    dates = []
    cursor = start
    while len(dates) < count:
        if cursor.weekday() < 5:
            dates.append(cursor.isoformat())
        cursor += timedelta(days=1)
    return dates


class BuildEpisodesTests(unittest.TestCase):
    def test_consecutive_rows_form_one_episode(self):
        rows = [
            {"trade_date": "2026-01-05", "trading_day_index": 0, "contraction_count": 2, "pivot_price": 10.0},
            {"trade_date": "2026-01-06", "trading_day_index": 1, "contraction_count": 2, "pivot_price": 10.1},
            {"trade_date": "2026-01-07", "trading_day_index": 2, "contraction_count": 3, "pivot_price": 10.2},
        ]
        episodes = build_episodes(rows)
        self.assertEqual(len(episodes), 1)
        self.assertEqual(episodes[0]["first_seen"], "2026-01-05")
        self.assertEqual(episodes[0]["last_seen"], "2026-01-07")
        self.assertEqual(episodes[0]["hit_count"], 3)
        self.assertEqual(episodes[0]["max_contraction_count"], 3)
        self.assertEqual(episodes[0]["pivot_price"], 10.2)  # most recent scan wins

    def test_a_gap_in_trading_day_index_splits_into_two_episodes(self):
        rows = [
            {"trade_date": "2026-01-05", "trading_day_index": 0, "contraction_count": 2, "pivot_price": 10.0},
            {"trade_date": "2026-01-06", "trading_day_index": 1, "contraction_count": 2, "pivot_price": 10.1},
            # index jumps from 1 to 5 -- the stock dropped out for a few
            # days and came back, a genuinely different setup.
            {"trade_date": "2026-01-12", "trading_day_index": 5, "contraction_count": 2, "pivot_price": 11.0},
            {"trade_date": "2026-01-13", "trading_day_index": 6, "contraction_count": 2, "pivot_price": 11.1},
        ]
        episodes = build_episodes(rows)
        self.assertEqual(len(episodes), 2)
        self.assertEqual(episodes[0]["first_seen"], "2026-01-05")
        self.assertEqual(episodes[0]["last_seen"], "2026-01-06")
        self.assertEqual(episodes[1]["first_seen"], "2026-01-12")
        self.assertEqual(episodes[1]["last_seen"], "2026-01-13")

    def test_empty_input_produces_no_episodes(self):
        self.assertEqual(build_episodes([]), [])


class ComputeEpisodeOutcomeTests(unittest.TestCase):
    def setUp(self):
        self.trading_dates = _trading_dates(40)
        self.date_index = {d: i for i, d in enumerate(self.trading_dates)}

    def _prices(self, closes, lows=None):
        lows = lows or closes
        return [
            {"trade_date": self.trading_dates[i], "close": closes[i], "low": lows[i]}
            for i in range(len(closes))
        ]

    def test_breakout_detected_and_measured_from_breakout_day(self):
        # Flat at 10 for a few days (the flagged/coiled state), then a clean
        # breakout above the 10.5 pivot on day 3, then a steady climb.
        closes = [10.0, 10.0, 10.1, 10.6, 10.8, 11.0, 11.2, 11.4] + [11.4] * 32
        episode = {"first_seen": self.trading_dates[0], "pivot_price": 10.5}
        outcome = compute_episode_outcome(episode, self._prices(closes), self.trading_dates, self.date_index)
        self.assertIsNotNone(outcome)
        self.assertEqual(outcome["breakout_date"], self.trading_dates[3])
        self.assertEqual(outcome["breakout_entry_price"], 10.6)
        self.assertEqual(outcome["flagged_entry_price"], 10.0)
        # 5 trading days after the breakout (index 3+5=8): close is 11.4
        self.assertAlmostEqual(outcome["breakout"]["returns"][5], round((11.4 / 10.6 - 1) * 100, 2))
        # 5 trading days after being flagged (index 0+5=5): close is 11.0
        self.assertAlmostEqual(outcome["flagged"]["returns"][5], round((11.0 / 10.0 - 1) * 100, 2))

    def test_no_breakout_within_lookahead_leaves_breakout_fields_none(self):
        closes = [10.0] * 40  # never reaches the pivot
        episode = {"first_seen": self.trading_dates[0], "pivot_price": 12.0}
        outcome = compute_episode_outcome(episode, self._prices(closes), self.trading_dates, self.date_index)
        self.assertIsNotNone(outcome)
        self.assertIsNone(outcome["breakout_date"])
        self.assertIsNone(outcome["breakout_entry_price"])
        self.assertIsNone(outcome["breakout"])
        # flagged-entry outcome should still be populated even with no breakout
        self.assertIsNotNone(outcome["flagged"])

    def test_horizon_beyond_available_history_is_none_not_an_error(self):
        # Only 10 days of price history after the flag -- the 20/30-day
        # horizons haven't happened yet.
        closes = [10.0] * 10
        episode = {"first_seen": self.trading_dates[0], "pivot_price": 999.0}
        outcome = compute_episode_outcome(
            episode, self._prices(closes), self.trading_dates[:10], {d: i for i, d in enumerate(self.trading_dates[:10])},
        )
        self.assertIsNotNone(outcome)
        self.assertIsNotNone(outcome["flagged"]["returns"][5])
        self.assertIsNone(outcome["flagged"]["returns"][20])
        self.assertIsNone(outcome["flagged"]["returns"][30])

    def test_max_drawdown_reflects_the_worst_low_in_the_window(self):
        closes = [10.0, 9.0, 9.5, 10.0, 10.0] + [10.0] * 35
        lows = [10.0, 8.0, 9.0, 9.8, 10.0] + [10.0] * 35  # a dip to 8.0 on day 1
        episode = {"first_seen": self.trading_dates[0], "pivot_price": 999.0}  # never breaks out
        outcome = compute_episode_outcome(episode, self._prices(closes, lows), self.trading_dates, self.date_index)
        self.assertAlmostEqual(outcome["flagged"]["max_drawdown_pct"], round((8.0 / 10.0 - 1) * 100, 2))

    def test_missing_price_bar_on_first_seen_returns_none(self):
        episode = {"first_seen": self.trading_dates[0], "pivot_price": 10.0}
        outcome = compute_episode_outcome(episode, [], self.trading_dates, self.date_index)
        self.assertIsNone(outcome)

    def test_stop_loss_locks_in_the_stop_return_from_the_trigger_day_onward(self):
        # Entry at 10.0, pivot 10.0 -> stop at 9.7 (3% below pivot). The low
        # touches 9.6 two days after entry, well before any of the reported
        # horizons -- every horizon's "returns_stopped" should be locked to
        # the stop-loss return even though the price goes on to rally to
        # 12.0 (which the un-stopped "returns" series should still show).
        closes = [10.0, 10.0, 10.0, 9.8] + [12.0] * 36
        lows = [10.0, 9.9, 9.6, 9.8] + [11.5] * 36
        episode = {"first_seen": self.trading_dates[0], "pivot_price": 10.0}
        outcome = compute_episode_outcome(episode, self._prices(closes, lows), self.trading_dates, self.date_index)
        expected_stop_return = round((9.7 / 10.0 - 1) * 100, 2)
        self.assertTrue(outcome["flagged"]["stopped_out"])
        for horizon in (5, 10, 20, 30):
            self.assertEqual(outcome["flagged"]["returns_stopped"][horizon], expected_stop_return)
        # the un-stopped series is untouched -- it should show the rally
        self.assertEqual(outcome["flagged"]["returns"][5], round((12.0 / 10.0 - 1) * 100, 2))

    def test_no_stop_trigger_leaves_returns_stopped_identical_to_returns(self):
        closes = [10.0] * 40
        lows = [9.9] * 40  # never gets within 3% of the 10.0 pivot
        episode = {"first_seen": self.trading_dates[0], "pivot_price": 10.0}
        outcome = compute_episode_outcome(episode, self._prices(closes, lows), self.trading_dates, self.date_index)
        self.assertFalse(outcome["flagged"]["stopped_out"])
        self.assertEqual(outcome["flagged"]["returns_stopped"], outcome["flagged"]["returns"])


class SummarizeOutcomesTests(unittest.TestCase):
    def test_win_rate_and_averages_across_episodes(self):
        episodes = [
            {"flagged": {"returns": {5: 10.0, 10: 20.0}}, "breakout": {"returns": {5: 5.0, 10: None}}},
            {"flagged": {"returns": {5: -4.0, 10: 6.0}}, "breakout": {"returns": {5: -2.0, 10: None}}},
            {"flagged": {"returns": {5: 2.0, 10: None}}, "breakout": None},
        ]
        summary = summarize_outcomes(episodes)
        flagged_5 = summary["flagged"][5]
        self.assertEqual(flagged_5["sample_count"], 3)
        self.assertEqual(flagged_5["win_rate_pct"], round(2 / 3 * 100, 1))
        self.assertAlmostEqual(flagged_5["avg_return_pct"], round((10.0 - 4.0 + 2.0) / 3, 2))
        breakout_5 = summary["breakout"][5]
        self.assertEqual(breakout_5["sample_count"], 2)
        # breakout horizon-10 has zero real samples (both None) -> whole entry is None
        self.assertIsNone(summary["breakout"][10])

    def test_empty_episode_list_gives_all_none(self):
        summary = summarize_outcomes([])
        for entry_key in ("flagged", "breakout"):
            for horizon in (5, 10, 20, 30):
                self.assertIsNone(summary[entry_key][horizon])

    def test_returns_field_selects_the_stop_loss_adjusted_series(self):
        episodes = [
            {"flagged": {"returns": {5: 10.0}, "returns_stopped": {5: -3.0}}},
            {"flagged": {"returns": {5: 4.0}, "returns_stopped": {5: -3.0}}},
        ]
        plain = summarize_outcomes(episodes)
        stopped = summarize_outcomes(episodes, returns_field="returns_stopped")
        self.assertAlmostEqual(plain["flagged"][5]["avg_return_pct"], 7.0)
        self.assertAlmostEqual(stopped["flagged"][5]["avg_return_pct"], -3.0)
        self.assertEqual(stopped["flagged"][5]["win_rate_pct"], 0.0)


class SummarizeByLegCountTests(unittest.TestCase):
    def test_splits_two_leg_from_three_plus_leg_episodes(self):
        episodes = [
            {"max_contraction_count": 2, "breakout": {"returns_stopped": {5: 1.0}}},
            {"max_contraction_count": 2, "breakout": {"returns_stopped": {5: -1.0}}},
            {"max_contraction_count": 3, "breakout": {"returns_stopped": {5: 8.0}}},
            {"max_contraction_count": 4, "breakout": {"returns_stopped": {5: 6.0}}},
        ]
        by_legs = summarize_by_leg_count(episodes)
        self.assertEqual(by_legs["2_legs"][5]["sample_count"], 2)
        self.assertAlmostEqual(by_legs["2_legs"][5]["avg_return_pct"], 0.0)
        self.assertEqual(by_legs["3plus_legs"][5]["sample_count"], 2)
        self.assertAlmostEqual(by_legs["3plus_legs"][5]["avg_return_pct"], 7.0)

    def test_empty_subset_gives_none_not_an_error(self):
        episodes = [{"max_contraction_count": 2, "breakout": {"returns_stopped": {5: 1.0}}}]
        by_legs = summarize_by_leg_count(episodes)
        self.assertIsNone(by_legs["3plus_legs"][5])


if __name__ == "__main__":
    unittest.main()
