from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import duckdb
import httpx

from app.services.market_cache_store import MarketCacheStore
from datetime import datetime

from app.services.us_market_data import US_EASTERN, AlpacaClient, UsMarketData, is_us_symbol, load_config

CONFIG = {"key_id": "k", "secret": "s"}


def bar(day: str, close: float, hour: int = 5) -> dict:
    return {"t": f"{day}T0{hour}:00:00Z", "o": close, "h": close + 1, "l": close - 1, "c": close, "v": 1000,
            "vw": close, "n": 10}


class FakeAlpaca:
    """MockTransport serving /v2/assets and /v2/stocks/bars from dicts."""

    def __init__(self, bars_by_symbol: dict[str, list[dict]], assets: list[dict] | None = None, page_size: int = 0,
                 calendar: list[dict] | None = None):
        self.bars_by_symbol = bars_by_symbol
        self.assets = assets or []
        self.calendar = calendar or []
        self.page_size = page_size
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path.endswith("/assets"):
            return httpx.Response(200, json=self.assets)
        if request.url.path.endswith("/calendar"):
            return httpx.Response(200, json=self.calendar)
        symbols = request.url.params["symbols"].split(",")
        start = request.url.params["start"][:10]
        payload = {symbol: [row for row in self.bars_by_symbol.get(symbol, []) if row["t"][:10] >= start]
                   for symbol in symbols}
        payload = {symbol: rows for symbol, rows in payload.items() if rows}
        if self.page_size and not request.url.params.get("page_token"):
            first = dict(list(payload.items())[: self.page_size])
            return httpx.Response(200, json={"bars": first, "next_page_token": "p2"})
        if self.page_size:
            rest = dict(list(payload.items())[self.page_size:])
            return httpx.Response(200, json={"bars": rest, "next_page_token": None})
        return httpx.Response(200, json={"bars": payload, "next_page_token": None})

    def client(self) -> AlpacaClient:
        return AlpacaClient(CONFIG, client=httpx.Client(transport=httpx.MockTransport(self.handler)),
                            sleep=lambda seconds: None)


class UsMarketDataTests(unittest.TestCase):
    def make_store(self) -> MarketCacheStore:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        return MarketCacheStore(Path(directory.name) / "cache.duckdb")

    def test_us_symbol_shape_never_matches_an_a_share_code(self):
        self.assertTrue(is_us_symbol("NVDA"))
        self.assertTrue(is_us_symbol("brk.b"))
        self.assertFalse(is_us_symbol("002579"))
        self.assertFalse(is_us_symbol(""))

    def test_assets_keep_only_listed_exchanges(self):
        fake = FakeAlpaca({}, assets=[
            {"symbol": "NVDA", "name": "NVIDIA Corp", "exchange": "NASDAQ", "tradable": True},
            {"symbol": "XXXXF", "name": "OTC thing", "exchange": "OTC", "tradable": True},
        ])
        self.assertEqual([item["symbol"] for item in fake.client().list_assets()], ["NVDA"])

    def test_bars_use_the_us_eastern_session_date_and_follow_pagination(self):
        fake = FakeAlpaca({"AAA": [bar("2026-11-27", 10)], "BBB": [bar("2026-11-27", 20)]}, page_size=1)
        bars = fake.client().daily_bars(["AAA", "BBB"], "2026-11-01")
        self.assertEqual(sorted(item["symbol"] for item in bars), ["AAA", "BBB"])
        self.assertEqual(bars[0]["trade_date"], "2026-11-27")  # 05:00Z = 00:00 ET
        self.assertEqual(fake.requests[0].url.params["adjustment"], "split")
        self.assertEqual(fake.requests[0].url.params["feed"], "sip")

    def test_first_open_backfills_and_chart_rows_match_the_a_share_shape(self):
        store = self.make_store()
        store.replace_us_symbols([{"symbol": "NVDA", "name": "NVIDIA Corp", "exchange": "NASDAQ", "tradable": True}])
        fake = FakeAlpaca({"NVDA": [bar("2026-11-26", 100), bar("2026-11-27", 110)]})
        us = UsMarketData(store, config=CONFIG, client=fake.client())
        self.assertEqual(us.resolve_symbol("nvda")["thscode"], "NVDA.US")
        history = us.get_chart_history("NVDA")
        self.assertEqual([row["trade_date"] for row in history], ["2026-11-27", "2026-11-26"])  # newest first
        self.assertAlmostEqual(history[0]["change_pct"], 10.0)
        self.assertIsNotNone(store.get_us_history_coverage("NVDA"))
        us.get_chart_history("NVDA")
        bar_requests = [r for r in fake.requests if r.url.path.endswith("/bars")]
        self.assertEqual(len(bar_requests), 1)  # covered → no second fetch

    def test_daily_sync_detects_a_split_and_drops_that_symbols_history(self):
        store = self.make_store()
        store.replace_us_symbols([
            {"symbol": "AAA", "name": "A", "exchange": "NYSE", "tradable": True},
            {"symbol": "BBB", "name": "B", "exchange": "NYSE", "tradable": True},
        ])
        store.replace_us_symbol_history("AAA", [{"trade_date": "2026-11-26", "close": 1000}], covered_from="2021-01-01")
        store.replace_us_symbol_history("BBB", [{"trade_date": "2026-11-26", "close": 50}], covered_from="2021-01-01")
        from datetime import date
        recent = (date.today()).isoformat()
        fake = FakeAlpaca({
            "AAA": [bar("2026-11-26", 100), bar(recent, 101)],  # 1:10 split re-based the old close
            "BBB": [bar("2026-11-26", 50), bar(recent, 51)],
        })
        us = UsMarketData(store, config=CONFIG, client=fake.client())
        # The overlap day is inside the sync window when the window reaches it.
        result = us.sync_recent_sessions(days_back=(date.today() - date(2026, 11, 26)).days)
        self.assertEqual(result["rebased"], ["AAA"])
        self.assertIsNone(store.get_us_history_coverage("AAA"))
        self.assertIsNotNone(store.get_us_history_coverage("BBB"))
        self.assertEqual(store.get_us_latest_bars(["BBB"])["BBB"]["close"], 51)

    def test_bulk_writes_keep_commas_quotes_and_nulls(self):
        store = self.make_store()
        store.replace_us_symbols([{"symbol": "BRK.B", "name": 'Berkshire Hathaway, Inc. "B"', "exchange": "NYSE",
                                   "tradable": True}])
        self.assertEqual(store.get_us_symbol("BRK.B")["name"], 'Berkshire Hathaway, Inc. "B"')
        store.upsert_us_daily_bars([{"symbol": "BRK.B", "trade_date": "2026-11-27", "close": 500.5, "open": None}])
        store.upsert_us_daily_bars([{"symbol": "BRK.B", "trade_date": "2026-11-27", "close": 501.0}])
        rows = store.get_us_daily_bars("BRK.B")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["close"], 501.0)
        self.assertIsNone(rows[0]["open"])

    def test_search_puts_exact_ticker_first(self):
        store = self.make_store()
        store.replace_us_symbols([
            {"symbol": "NVDL", "name": "GraniteShares 2x Long NVDA", "exchange": "NASDAQ", "tradable": True},
            {"symbol": "NVDA", "name": "NVIDIA Corp", "exchange": "NASDAQ", "tradable": True},
        ])
        us = UsMarketData(store, config=CONFIG, client=FakeAlpaca({}).client())
        self.assertEqual([item["ticker"] for item in us.search("nvda")], ["NVDA", "NVDL"])

    def test_display_names_in_one_read_match_one_by_one(self):
        # 侧栏几百行美股筛选结果的公司简称一次查完；结果必须和逐个查完全一样，
        # 包括查不到的代码退回用传进来的名字。
        store = self.make_store()
        store.replace_us_symbols([
            {"symbol": "NVDA", "name": "NVIDIA Corp", "exchange": "NASDAQ", "tradable": True},
            {"symbol": "AAPL", "name": "Apple Inc. Common Stock", "exchange": "NASDAQ", "tradable": True},
        ])
        us = UsMarketData(store, config=CONFIG, client=FakeAlpaca({}).client())
        fallbacks = {"NVDA": "", "AAPL": "apple", "ZZZZ": "Mystery Holdings Inc", "QQQQ": ""}
        batch = us.display_names(fallbacks)
        self.assertEqual(batch, {symbol: us.display_name(symbol, fallback) for symbol, fallback in fallbacks.items()})
        self.assertEqual(store.get_us_symbol_names([]), {})

    def test_unconfigured_instance_has_no_us_quotes(self):
        store = self.make_store()
        us = UsMarketData(store, config=None)
        self.assertFalse(us.enabled)
        self.assertIsNone(us.resolve_symbol("NVDA"))
        self.assertEqual(us.search("NVDA"), [])
        self.assertIsNone(load_config({}))

    def test_read_only_instance_without_us_tables_reads_as_empty(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "cache.duckdb"
        duckdb.connect(str(path)).close()
        store = MarketCacheStore(path, read_only=True)
        self.assertIsNone(store.get_us_symbol("NVDA"))
        self.assertEqual(store.get_us_daily_bars("NVDA"), [])


class UsSessionTests(unittest.TestCase):
    """Session times come from the exchange calendar; a half-day bar is never
    stored; during the session the newest allowed data is shown with its time."""

    DAY = "2026-12-01"
    CALENDAR = [{"date": DAY, "open": "09:30", "close": "16:00"}]

    def make(self, bars=None, calendar=None):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        store = MarketCacheStore(Path(directory.name) / "cache.duckdb")
        fake = FakeAlpaca(bars or {}, calendar=self.CALENDAR if calendar is None else calendar)
        return UsMarketData(store, config=CONFIG, client=fake.client()), fake

    @staticmethod
    def et(hour, minute=0):
        return datetime(2026, 12, 1, hour, minute, tzinfo=US_EASTERN)

    def test_storage_stops_at_yesterday_until_the_close_is_final(self):
        us, _ = self.make()
        self.assertTrue(us.storage_end(self.et(13, 5)).startswith("2026-11-30T23:59"))
        self.assertTrue(us.storage_end(self.et(16, 10)).startswith("2026-11-30T23:59"))
        self.assertTrue(us.storage_end(self.et(16, 30)).startswith("2026-12-01T16:14"))

    def test_early_close_comes_from_the_calendar(self):
        us, _ = self.make(calendar=[{"date": self.DAY, "open": "09:30", "close": "13:00"}])
        self.assertTrue(us.storage_end(self.et(13, 30)).startswith("2026-12-01T13:14"))

    def test_non_trading_day_has_no_live_bar(self):
        us, _ = self.make(calendar=[])
        self.assertEqual(us.live_today(["NVDA"], now=self.et(13, 0)), {})

    def test_live_today_uses_the_newest_allowed_moment_and_labels_it(self):
        us, fake = self.make({"NVDA": [bar(self.DAY, 157.0)]})
        self.assertEqual(us.live_today(["NVDA"], now=self.et(9, 40)), {})  # first data not out yet
        live = us.live_today(["NVDA"], now=self.et(13, 21))
        self.assertEqual(live["bars"]["NVDA"]["close"], 157.0)
        self.assertEqual(f"{live['as_of']:%H:%M}", "13:05")
        self.assertFalse(live["is_close"])
        self.assertEqual(us.as_of_label(live), "截至 13:05 · 延迟约 15 分钟")
        bar_requests = [r for r in fake.requests if r.url.path.endswith("/bars")]
        us.live_today(["NVDA"], now=self.et(13, 21).replace(second=20))  # within the cache window
        self.assertEqual(len([r for r in fake.requests if r.url.path.endswith("/bars")]), len(bar_requests))

    def test_after_the_close_it_is_labelled_as_todays_close(self):
        us, _ = self.make({"NVDA": [bar(self.DAY, 158.0)]})
        live = us.live_today(["NVDA"], now=self.et(17, 0))
        self.assertTrue(live["is_close"])
        self.assertEqual(us.as_of_label(live), "12-01 收盘")

    def test_calendar_failure_falls_back_to_regular_hours(self):
        us, fake = self.make()
        fake.calendar = None

        def broken(request):
            if request.url.path.endswith("/calendar"):
                return httpx.Response(500, text="down")
            return httpx.Response(200, json={"bars": {}})

        us._client = AlpacaClient(CONFIG, client=httpx.Client(transport=httpx.MockTransport(broken)),
                                  sleep=lambda seconds: None)
        session = us.session(self.et(12, 0))
        self.assertTrue(session["is_trading_day"])
        self.assertEqual(f"{session['close']:%H:%M}", "16:00")


class UsSimilarPatternTests(unittest.TestCase):
    """美股找相似: same correlation search as A股, liquidity-filtered universe."""

    def setUp(self):
        import math
        from datetime import date as _date, timedelta as _td

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = MarketCacheStore(Path(directory.name) / "cache.duckdb")
        days, current = [], _date(2026, 9, 1)
        while len(days) < 60:
            if current.weekday() < 5:
                days.append(current.isoformat())
            current += _td(days=1)
        self.days = days
        shape = [10 + i * 0.5 + 3 * math.sin(i / 2) for i in range(20)]

        def series(recent):  # flat history, then `recent` over the last len(recent) days
            flat = [recent[0]] * (len(days) - len(recent))
            return flat + recent

        ref = [20.0] * 5 + [value + 20 for value in shape] + [40.0] * 35
        closes = {
            "REF": (ref, 1e7),
            "TWIN": (series([3 * value + 50 for value in shape]), 1e7),
            "INVERSE": (series([100 - 2 * value for value in shape]), 1e7),
            "PENNY": (series([0.05 * value + 0.5 for value in shape]), 1e5),
            "FUNDX": (series([value + 30 for value in shape]), 1e7),
        }
        bars = []
        for symbol, (values, volume) in closes.items():
            for day, close in zip(days, values):
                bars.append({"symbol": symbol, "trade_date": day, "open": close, "high": close, "low": close,
                             "close": close, "volume": volume, "vwap": close, "trade_count": 1})
        self.store.upsert_us_daily_bars(bars)
        self.store.replace_us_symbols([
            {"symbol": "REF", "name": "Reference Inc", "exchange": "NASDAQ", "tradable": True},
            {"symbol": "TWIN", "name": "Twin Corp", "exchange": "NYSE", "tradable": True},
            {"symbol": "INVERSE", "name": "Inverse Corp", "exchange": "NYSE", "tradable": True},
            {"symbol": "PENNY", "name": "Penny Corp", "exchange": "NASDAQ", "tradable": True},
            {"symbol": "FUNDX", "name": "Some Growth ETF", "exchange": "ARCA", "tradable": True},
        ])
        self.us = UsMarketData(self.store, config=CONFIG)

    def test_whole_market_finds_the_twin_and_skips_illiquid_funds_and_inverse(self):
        result = self.us.find_similar_patterns("ref", self.days[5], self.days[24])
        self.assertEqual(result["ref_len"], 20)
        tickers = [item["ticker"] for item in result["results"]]
        self.assertEqual(tickers, ["TWIN"])
        twin = result["results"][0]
        self.assertGreaterEqual(twin["similarity_pct"], 99)
        self.assertEqual(twin["matched_end"], self.days[-1])
        self.assertEqual(twin["stock_name"], "Twin")

    def test_favorites_scope_skips_the_liquidity_filter(self):
        result = self.us.find_similar_patterns("REF", self.days[5], self.days[24], universe_symbols=["PENNY", "INVERSE"])
        self.assertEqual([item["ticker"] for item in result["results"]], ["PENNY"])

    def test_too_short_reference_window_is_rejected(self):
        with self.assertRaises(ValueError):
            self.us.find_similar_patterns("REF", self.days[5], self.days[6])


if __name__ == "__main__":
    unittest.main()
