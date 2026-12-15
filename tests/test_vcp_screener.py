from __future__ import annotations

import unittest
from datetime import date, timedelta
from unittest import mock

from app.services import vcp_screener
from app.services.vcp_screener import analyze_vcp


def _build_rows(price_anchors, volume_anchors, *, count):
    """Build `count` ascending daily bars by linearly interpolating close
    price and volume between (day_index, value) anchor points — lets tests
    describe a price path as a handful of swing points instead of hundreds
    of individual numbers. open/high/low are derived from a small fixed
    spread around each day's close so true-range-based math (unused here,
    but kept realistic) doesn't choke on degenerate bars.
    """
    def interpolate(anchors, index):
        anchors = sorted(anchors)
        if index <= anchors[0][0]:
            return anchors[0][1]
        if index >= anchors[-1][0]:
            return anchors[-1][1]
        for (i0, v0), (i1, v1) in zip(anchors, anchors[1:]):
            if i0 <= index <= i1:
                ratio = (index - i0) / (i1 - i0) if i1 != i0 else 0
                return v0 + (v1 - v0) * ratio
        return anchors[-1][1]

    start = date(2024, 1, 1)
    rows = []
    for i in range(count):
        close = interpolate(price_anchors, i)
        volume = interpolate(volume_anchors, i)
        spread = close * 0.006
        rows.append({
            "trade_date": (start + timedelta(days=i)).isoformat(),
            "open": close - spread / 2,
            "high": close + spread,
            "low": close - spread,
            "close": close,
            "volume": volume,
        })
    return rows


# 成交量每段递减、最后几十天缩量横盘——让下面几个反例只差被测的那一条规则。
SHRINKING_VOLUME = [
    (0, 4_000_000), (89, 4_000_000), (90, 5_000_000), (108, 5_000_000),
    (109, 4_000_000), (124, 4_000_000), (125, 3_000_000), (140, 3_000_000),
    (141, 2_500_000), (154, 2_500_000), (155, 1_500_000), (170, 1_500_000),
    (171, 800_000), (287, 800_000), (288, 500_000), (299, 500_000),
]


def _without(**overrides):
    """Disable one rule to prove a rejection comes from that rule alone."""
    return mock.patch.multiple(vcp_screener, **overrides)


class AnalyzeVcpTests(unittest.TestCase):
    def test_textbook_vcp_pattern_is_detected_with_three_contractions(self):
        price_anchors = [
            (0, 10.0), (90, 25.0), (108, 20.0), (125, 23.5),
            (140, 20.8), (155, 22.5), (170, 21.1), (280, 21.7), (288, 21.85), (299, 21.8),
        ]
        volume_anchors = [
            (0, 4_000_000), (89, 4_000_000), (90, 5_000_000), (108, 5_000_000),
            (109, 4_000_000), (124, 4_000_000), (125, 3_000_000), (140, 3_000_000),
            (141, 3_500_000), (154, 3_500_000), (155, 1_500_000), (170, 1_500_000),
            (171, 800_000), (287, 800_000), (288, 500_000), (299, 500_000),
        ]
        rows = _build_rows(price_anchors, volume_anchors, count=300)
        result = analyze_vcp(rows)
        self.assertIsNotNone(result)
        self.assertGreaterEqual(result["contraction_count"], 3)
        self.assertLess(result["last_depth_pct"], 8)  # the final (tightest) confirmed leg
        self.assertLessEqual(result["tightness_pct"], 10)
        self.assertGreaterEqual(result["distance_to_pivot_pct"], 0)
        self.assertGreaterEqual(len(result["pattern_path"]), result["contraction_count"] * 2)
        self.assertEqual(result["pattern_path"][0]["date"], result["matched_start"])
        self.assertEqual(result["pattern_path"][-1]["date"], result["matched_end"])
        for point in result["pattern_path"]:
            self.assertIn("date", point)
            self.assertIsInstance(point["price"], float)

    def test_straight_uptrend_with_no_pullbacks_is_not_detected(self):
        price_anchors = [(0, 10.0), (219, 25.0)]
        volume_anchors = [(0, 2_000_000), (219, 2_000_000)]
        rows = _build_rows(price_anchors, volume_anchors, count=220)
        self.assertIsNone(analyze_vcp(rows))

    def test_downtrend_is_rejected_by_the_trend_template(self):
        price_anchors = [(0, 25.0), (219, 10.0)]
        volume_anchors = [(0, 2_000_000), (219, 2_000_000)]
        rows = _build_rows(price_anchors, volume_anchors, count=220)
        self.assertIsNone(analyze_vcp(rows))

    def test_random_walk_without_a_shrinking_pattern_is_not_detected(self):
        # Pullbacks of roughly EQUAL (not shrinking) depth, on level volume —
        # real chop, not a VCP.
        price_anchors = [
            (0, 15.0), (40, 20.0), (60, 15.5), (100, 20.0), (120, 15.4),
            (160, 20.0), (180, 15.3), (219, 19.5),
        ]
        volume_anchors = [(0, 2_000_000), (219, 2_000_000)]
        rows = _build_rows(price_anchors, volume_anchors, count=220)
        self.assertIsNone(analyze_vcp(rows))

    def test_insufficient_history_is_skipped_not_an_error(self):
        price_anchors = [(0, 10.0), (59, 15.0)]
        volume_anchors = [(0, 1_000_000), (59, 1_000_000)]
        rows = _build_rows(price_anchors, volume_anchors, count=60)
        self.assertIsNone(analyze_vcp(rows))


    def test_staircase_uptrend_with_rising_highs_is_not_a_base(self):
        # 回撤 20% → 10% → 5.8% 在变浅，但每次反弹的高点都比上次高 10%：
        # 这是上升趋势里的几次回调，不是在一个底部里收缩。
        price_anchors = [
            (0, 8.0), (90, 20.0), (108, 16.0), (125, 22.0),
            (140, 19.8), (155, 24.0), (170, 22.6), (280, 23.3), (288, 23.4), (299, 23.35),
        ]
        rows = _build_rows(price_anchors, SHRINKING_VOLUME, count=300)
        with _without(CEILING_TOLERANCE=1.0):
            self.assertIsNotNone(analyze_vcp(rows))
        self.assertIsNone(analyze_vcp(rows))

    def test_first_pullback_too_shallow_is_not_a_base(self):
        # 7.2% → 5.9%：在变浅，但第一次回撤太浅，算不上一个底部。
        price_anchors = [
            (0, 10.0), (90, 25.0), (108, 23.2), (125, 24.5),
            (140, 23.05), (170, 23.6), (280, 24.3), (288, 24.45), (299, 24.5),
        ]
        rows = _build_rows(price_anchors, SHRINKING_VOLUME, count=300)
        with _without(MIN_FIRST_DEPTH=0.0):
            self.assertIsNotNone(analyze_vcp(rows))
        self.assertIsNone(analyze_vcp(rows))

    def test_last_pullback_still_too_deep_is_not_tight_yet(self):
        # 28% → 14.6%：在变浅，但最后一次回撤还有 14.6%，没收紧。
        price_anchors = [
            (0, 8.0), (90, 25.0), (108, 18.0), (125, 24.0),
            (140, 20.5), (170, 23.0), (280, 23.4), (288, 23.5), (299, 23.45),
        ]
        rows = _build_rows(price_anchors, SHRINKING_VOLUME, count=300)
        with _without(MAX_LAST_DEPTH=1.0):
            self.assertIsNotNone(analyze_vcp(rows))
        self.assertIsNone(analyze_vcp(rows))

    def test_pullbacks_getting_deeper_are_not_contractions(self):
        # 6.2% → 6.4% → 6.8%：一次比一次深，就算每次都不深也不是收缩。
        price_anchors = [
            (0, 10.0), (90, 25.0), (108, 20.0), (125, 23.5),
            (140, 22.04), (155, 23.4), (170, 21.8), (280, 22.6), (288, 22.7), (299, 22.65),
        ]
        rows = _build_rows(price_anchors, SHRINKING_VOLUME, count=300)
        result = analyze_vcp(rows)
        if result is not None:
            self.assertLess(result["contraction_count"], 3)


# 美股：一年多的上涨之后在高位做了两次收缩（12% → 5.7%），成交量逐段缩小。
US_PRICE = [(0, 10.0), (230, 30.0), (245, 26.4), (258, 29.6), (268, 27.9), (280, 29.0), (299, 29.1)]
US_VOLUME = [
    (0, 4_000_000), (230, 4_000_000), (231, 3_000_000), (245, 3_000_000), (246, 2_500_000), (258, 2_500_000),
    (259, 2_000_000), (268, 2_000_000), (269, 1_200_000), (287, 1_200_000), (288, 800_000), (299, 800_000),
]


class UsTrendTemplateTests(unittest.TestCase):
    def test_us_vcp_after_a_long_uptrend_is_detected(self):
        result = analyze_vcp(_build_rows(US_PRICE, US_VOLUME, count=300), market="us")
        self.assertIsNotNone(result)
        self.assertEqual(result["contraction_count"], 2)

    def test_falling_200_day_line_fails_the_us_template_but_not_the_a_share_one(self):
        # A 股教科书形态：底部横了 200 天，200 日线已经在往下走。
        price_anchors = [
            (0, 10.0), (90, 25.0), (108, 20.0), (125, 23.5),
            (140, 20.8), (155, 22.5), (170, 21.1), (280, 21.7), (288, 21.85), (299, 21.8),
        ]
        rows = _build_rows(price_anchors, SHRINKING_VOLUME, count=300)
        self.assertIsNotNone(analyze_vcp(rows))
        self.assertIsNone(analyze_vcp(rows, market="us"))

    def test_less_than_30_percent_above_the_year_low_is_rejected(self):
        price = [(0, 23.0)] + US_PRICE[1:]
        self.assertIsNone(analyze_vcp(_build_rows(price, US_VOLUME, count=300), market="us"))

    def test_less_than_a_year_of_history_is_rejected(self):
        rows = _build_rows(US_PRICE, US_VOLUME, count=300)[-250:]
        self.assertIsNone(analyze_vcp(rows, market="us"))

    def test_first_pullback_deeper_than_35_percent_is_rejected(self):
        price = [(0, 10.0), (230, 30.0), (245, 18.0), (258, 29.6), (268, 27.9), (280, 29.0), (299, 29.1)]
        rows = _build_rows(price, US_VOLUME, count=300)
        with _without(_passes_us_trend_template=lambda rows: True):
            with _without(US_MAX_FIRST_DEPTH=1.0):
                self.assertIsNotNone(analyze_vcp(rows, market="us"))
            self.assertIsNone(analyze_vcp(rows, market="us"))


if __name__ == "__main__":
    unittest.main()
