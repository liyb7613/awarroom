from __future__ import annotations

import unittest

from app.services.screener_strategies import SCREENER_STRATEGIES, _ema


class EmaTests(unittest.TestCase):
    def test_seeds_with_the_first_value_no_sma_warm_up(self):
        # Same convention as chart-core.js's own computeMacd -- the very
        # first EMA point is just the first close, not an average of a
        # warm-up window.
        result = _ema([10.0, 10.0, 10.0], 5)
        self.assertEqual(result[0], 10.0)

    def test_matches_the_standard_recursive_formula(self):
        # alpha = 2/(period+1) = 2/3 for period=2
        values = [10.0, 13.0, 7.0]
        result = _ema(values, 2)
        self.assertAlmostEqual(result[0], 10.0)
        self.assertAlmostEqual(result[1], 13.0 * (2 / 3) + 10.0 * (1 / 3))
        self.assertAlmostEqual(result[2], 7.0 * (2 / 3) + result[1] * (1 / 3))

    def test_a_flat_series_converges_to_that_flat_value(self):
        result = _ema([5.0] * 20, 5)
        self.assertAlmostEqual(result[-1], 5.0)


class ScreenerRegistryTests(unittest.TestCase):
    def test_every_registered_strategy_has_a_label_and_a_callable_scan(self):
        for strategy_key, strategy in SCREENER_STRATEGIES.items():
            self.assertTrue(strategy.get("label"), strategy_key)
            self.assertTrue(callable(strategy.get("scan")), strategy_key)


if __name__ == "__main__":
    unittest.main()
