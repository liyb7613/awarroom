"""美股也能标色：保存接口认美股代码，「已标色」里的美股带上名称和价格。"""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import main as app_main
from app.services.favorites_store import FavoritesStore


class UsColorTagTests(unittest.TestCase):
    def _set_color(self, ticker, color):
        with patch.object(app_main.templates, "TemplateResponse", return_value="ok"), \
             patch.object(app_main, "_quote_colored_section_context", return_value={}):
            return app_main.quote_set_color(ticker, request=None, color=color, active="")

    def test_us_ticker_color_is_saved(self):
        with patch.object(app_main.market_data, "resolve_symbol", return_value=None), \
             patch.object(app_main.us_market, "resolve_symbol", return_value={"ticker": "NVDA", "name": "NVIDIA"}), \
             patch.object(app_main.favorites_store, "set_color") as set_color:
            self.assertEqual(self._set_color("nvda", "#4f8ff7"), "ok")
        set_color.assert_called_once_with("NVDA", "#4f8ff7")

    def test_us_ticker_color_can_be_cleared(self):
        with patch.object(app_main.market_data, "resolve_symbol", return_value=None), \
             patch.object(app_main.us_market, "resolve_symbol", return_value={"ticker": "NVDA", "name": "NVIDIA"}), \
             patch.object(app_main.favorites_store, "clear_color") as clear_color:
            self._set_color("NVDA", "")
        clear_color.assert_called_once_with("NVDA")

    def test_unknown_ticker_is_still_rejected(self):
        with patch.object(app_main.market_data, "resolve_symbol", return_value=None), \
             patch.object(app_main.us_market, "resolve_symbol", return_value=None), \
             patch.object(app_main.favorites_store, "set_color") as set_color:
            with self.assertRaises(app_main.HTTPException) as raised:
                self._set_color("ZZZZ", "#4f8ff7")
        self.assertEqual(raised.exception.status_code, 404)
        set_color.assert_not_called()

    def test_colored_list_gets_us_name_and_last_close(self):
        facts = {"603636": {"name": "南威软件", "close": 7.69, "change_pct": -2.78}}
        colors = {"603636": "#4f8ff7", "NVDA": "#4f8ff7"}
        with patch.object(type(app_main.us_market), "enabled", new=True), \
             patch.object(app_main.us_market, "latest_quotes", return_value={"NVDA": {"close": 151.5, "change_pct": -3.3}}), \
             patch.object(app_main.us_market, "display_names", return_value={"NVDA": "NVIDIA"}):
            merged = app_main._with_us_color_facts(colors, facts)
        groups = app_main._build_colored_groups(colors, merged)
        items = {item["ticker"]: item for item in groups[0]["items"]}
        self.assertEqual(items["NVDA"]["stock_name"], "NVIDIA")
        self.assertEqual(items["NVDA"]["close"], 151.5)
        self.assertEqual(items["603636"]["stock_name"], "南威软件")
        self.assertNotIn("NVDA", facts, "不改动传进来的 A 股行情")


class ColorStoreTests(unittest.TestCase):
    """直接用真实的存储层（临时数据库），不用 Mock——上一版只测了接口，
    漏掉了存储层"代码必须是 6 位数字"的检查，美股在线上还是存不进去。"""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.store = FavoritesStore(Path(self.directory.name) / "market-emotion.duckdb")

    def test_us_and_a_share_colors_live_side_by_side(self):
        self.store.set_color("nvda", "#4f8ff7")
        self.store.set_color("603636", "#a855f7")
        self.assertEqual(self.store.get_colors(), {"NVDA": "#4f8ff7", "603636": "#a855f7"})
        self.store.clear_color("NVDA")
        self.assertEqual(self.store.get_colors(), {"603636": "#a855f7"})

    def test_invalid_codes_and_colors_are_still_rejected(self):
        with self.assertRaises(ValueError):
            self.store.set_color("12345", "#4f8ff7")
        with self.assertRaises(ValueError):
            self.store.set_color("NVDA", "#000000")


if __name__ == "__main__":
    unittest.main()
