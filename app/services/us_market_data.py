"""美股日线 via Alpaca's free market-data plan, cached in the market cache.

What the free plan gives (verified live 2026-12-01): consolidated (SIP)
daily bars for every US listing as long as the request ends at least 15
minutes ago, 200 requests/minute, multi-symbol requests (2000 symbols in one
call worked; a whole market day is ~14 requests), and the asset list.

Bars are stored split-adjusted only. A split re-bases a symbol's entire
history, so the daily sync fetches the previous session as well and, for any
symbol whose stored previous close no longer matches Alpaca's, drops that
symbol's history coverage — the next chart open re-fetches it whole.

Configuration is per instance, like the IBKR sync: the service unit sets
ALPACA_ENV_FILE to a file with ALPACA_API_KEY_ID / ALPACA_API_SECRET_KEY.
No file → US quotes are simply unavailable on that instance.
"""
from __future__ import annotations

import os
import re
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

US_EASTERN = ZoneInfo("America/New_York")
SHANGHAI = ZoneInfo("Asia/Shanghai")
DATA_URL = "https://data.alpaca.markets/v2/stocks/bars"
ASSETS_URL = "https://paper-api.alpaca.markets/v2/assets"
CALENDAR_URL = "https://paper-api.alpaca.markets/v2/calendar"
# The free plan refuses consolidated (SIP) data newer than 15 minutes.
SIP_DELAY = timedelta(minutes=16)
# A session's daily bar is only stored once it is final: close + this margin.
FINAL_BAR_MARGIN = timedelta(minutes=20)
LIVE_CACHE_SECONDS = 30
LISTED_EXCHANGES = {"NYSE", "NASDAQ", "ARCA", "AMEX", "BATS"}
BATCH_SIZE = 1000
HISTORY_YEARS = 5
# A previous-close mismatch beyond this means a split re-based the history.
SPLIT_MISMATCH = 0.02
_US_SYMBOL = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")


class UsMarketDataError(RuntimeError):
    pass


_NAME_SUFFIXES = re.compile(
    r"(,?\s+(inc|incorporated|corp|corporation|co|company|ltd|limited|plc|llc|lp|l\.p|n\.v|s\.a|ag|se|sa|"
    r"holdings?|group|trust|the|class\s+[a-z]|common\s+stock|common\s+shares|ordinary\s+shares|"
    r"american\s+depositary\s+shares?|ads|depositary\s+shares?|units?|shares?)\.?)+\s*$",
    re.IGNORECASE,
)


def short_company_name(name: str | None, symbol: str = "") -> str:
    """'ImmunityBio, Inc. Common Stock' → 'ImmunityBio'; 'NVIDIA CORP' →
    'NVIDIA'. Falls back to the ticker when nothing readable is left."""
    text = re.sub(r"\s+", " ", (name or "").strip())
    shouting = text.isupper()
    for _ in range(3):
        trimmed = _NAME_SUFFIXES.sub("", text).strip(" ,.-")
        if trimmed == text:
            break
        text = trimmed
    if shouting and len(text) > 4:  # an all-caps broker description, not a real brand casing
        text = text.title()
    return text or symbol


def is_us_symbol(value: str) -> bool:
    """A US ticker as typed in a URL/search box: letters first, no 6-digit
    A-share code can ever match."""
    return bool(_US_SYMBOL.match((value or "").strip().upper()))


def load_config(env: dict | None = None) -> dict | None:
    env = os.environ if env is None else env
    path_text = (env.get("ALPACA_ENV_FILE") or "").strip()
    if not path_text or not Path(path_text).is_file():
        return None
    values = {}
    for line in Path(path_text).read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.strip().startswith("#"):
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip().strip('"').strip("'")
    key_id, secret = values.get("ALPACA_API_KEY_ID", ""), values.get("ALPACA_API_SECRET_KEY", "")
    return {"key_id": key_id, "secret": secret} if key_id and secret else None


class AlpacaClient:
    def __init__(self, config: dict, *, client: httpx.Client | None = None, sleep=time.sleep):
        self._client = client or httpx.Client(timeout=60)
        self._headers = {"APCA-API-KEY-ID": config["key_id"], "APCA-API-SECRET-KEY": config["secret"]}
        self._sleep = sleep

    def _get(self, url: str, params: dict) -> dict | list:
        for attempt in range(4):
            try:
                response = self._client.get(url, params=params, headers=self._headers)
            except httpx.HTTPError as exc:
                raise UsMarketDataError(f"连接 Alpaca 失败：{exc}") from exc
            if response.status_code == 429 and attempt < 3:
                self._sleep(2 * (attempt + 1))
                continue
            if response.status_code in (401, 403):
                raise UsMarketDataError("Alpaca 密钥无效或没有权限")
            if response.status_code != 200:
                raise UsMarketDataError(f"Alpaca 返回 {response.status_code}：{response.text[:200]}")
            return response.json()
        raise UsMarketDataError("Alpaca 请求过于频繁")

    def list_assets(self) -> list[dict]:
        assets = self._get(ASSETS_URL, {"status": "active", "asset_class": "us_equity"})
        return [
            {"symbol": item["symbol"], "name": item.get("name") or item["symbol"],
             "exchange": item.get("exchange"), "tradable": bool(item.get("tradable"))}
            for item in assets
            if item.get("exchange") in LISTED_EXCHANGES and item.get("symbol")
        ]

    def calendar(self, start: str, end: str) -> list[dict]:
        """Exchange calendar rows: {'date','open','close',...} in US Eastern
        (early closes included, e.g. 13:00 the day after Thanksgiving)."""
        return self._get(CALENDAR_URL, {"start": start, "end": end})

    def daily_bars(self, symbols: list[str], start: str, end: str | None = None) -> list[dict]:
        """Split-adjusted daily bars for many symbols, following pagination.
        `end` defaults to 20 minutes ago (the free plan refuses SIP data
        newer than 15 minutes)."""
        if not symbols:
            return []
        end_value = end or (datetime.now(US_EASTERN) - timedelta(minutes=20)).isoformat()
        bars: list[dict] = []
        for index in range(0, len(symbols), BATCH_SIZE):
            batch = symbols[index:index + BATCH_SIZE]
            token = None
            while True:
                params = {
                    "symbols": ",".join(batch), "timeframe": "1Day", "start": start, "end": end_value,
                    "feed": "sip", "adjustment": "split", "limit": 10000,
                }
                if token:
                    params["page_token"] = token
                payload = self._get(DATA_URL, params)
                for symbol, rows in (payload.get("bars") or {}).items():
                    for row in rows:
                        bars.append({
                            "symbol": symbol,
                            # Daily bars are stamped at US-Eastern midnight
                            # (04:00/05:00Z); the session date is the ET date.
                            "trade_date": datetime.fromisoformat(row["t"].replace("Z", "+00:00"))
                                          .astimezone(US_EASTERN).date().isoformat(),
                            "open": row.get("o"), "high": row.get("h"), "low": row.get("l"), "close": row.get("c"),
                            "volume": row.get("v"), "vwap": row.get("vw"), "trade_count": row.get("n"),
                        })
                token = payload.get("next_page_token")
                if not token:
                    break
        return bars


class UsMarketData:
    """US symbol lookup, chart history and the daily sync, over the shared
    market cache. Every write goes through MarketCacheStore."""

    def __init__(self, market_cache, *, config: dict | None = None, client: AlpacaClient | None = None):
        self.market_cache = market_cache
        self.config = config if config is not None else load_config()
        self._client = client

    @property
    def enabled(self) -> bool:
        return self.config is not None or self._client is not None

    def _alpaca(self) -> AlpacaClient:
        if self._client is None:
            if not self.config:
                raise UsMarketDataError("Alpaca 尚未配置")
            self._client = AlpacaClient(self.config)
        return self._client

    # ---- 交易时段 (the one place that knows the US session times) ----
    # Read from Alpaca's exchange calendar, never hard-coded, so early closes
    # and any future change to trading hours (e.g. the planned near-24-hour
    # trading) only ever need checking here. Daily bars and change % stay
    # keyed to the regular session's official close.

    def session(self, now: datetime | None = None) -> dict:
        """Today's US session (US Eastern date): is_trading_day, open, close."""
        now = (now or datetime.now(US_EASTERN)).astimezone(US_EASTERN)
        today = now.date().isoformat()
        cached = getattr(self, "_session_cache", None)
        if cached and cached["date"] == today:
            return cached
        try:
            rows = self._alpaca().calendar(today, today)
            row = next((item for item in rows if item.get("date") == today), None)
        except UsMarketDataError:
            row = {"date": today, "open": "09:30", "close": "16:00"} if now.weekday() < 5 else None
        if row:
            def at(clock: str) -> datetime:
                hour, minute = (int(part) for part in clock.split(":")[:2])
                return now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            result = {"date": today, "is_trading_day": True, "open": at(row["open"]), "close": at(row["close"])}
        else:
            result = {"date": today, "is_trading_day": False, "open": None, "close": None}
        self._session_cache = result
        return result

    def storage_end(self, now: datetime | None = None) -> str:
        """Latest moment whose daily bars are final enough to store: before
        today's close (+margin) that is the end of yesterday, so a half-day
        bar never lands in us_daily_bars looking like a close."""
        now = (now or datetime.now(US_EASTERN)).astimezone(US_EASTERN)
        session = self.session(now)
        if session["is_trading_day"] and now < session["close"] + FINAL_BAR_MARGIN:
            start_of_today = now.replace(hour=0, minute=0, second=0, microsecond=0)
            return (start_of_today - timedelta(minutes=1)).isoformat()
        return (now - SIP_DELAY).isoformat()

    def live_today(self, symbols: list[str], *, now: datetime | None = None) -> dict:
        """Today's bar so far for `symbols`, at the newest moment the free
        plan allows (≈15 minutes ago), NOT stored. Returns
        {"bars": {symbol: row}, "as_of": datetime (US Eastern), "is_close": bool}
        or {} outside a session / before the first data is available."""
        if not self.enabled or not symbols:
            return {}
        now = (now or datetime.now(US_EASTERN)).astimezone(US_EASTERN)
        session = self.session(now)
        if not session["is_trading_day"] or now - SIP_DELAY <= session["open"]:
            return {}
        as_of = min(now - SIP_DELAY, session["close"])
        key = tuple(sorted(symbol.upper() for symbol in symbols))
        cache = getattr(self, "_live_cache", {})
        hit = cache.get(key)
        if hit and (now - hit["fetched_at"]).total_seconds() < LIVE_CACHE_SECONDS:
            return hit["result"]
        try:
            bars = self._alpaca().daily_bars(list(key), session["date"], as_of.isoformat())
        except UsMarketDataError:
            return {}
        result = {
            "bars": {bar["symbol"]: bar for bar in bars if bar["trade_date"] == session["date"]},
            "as_of": as_of,
            "is_close": as_of >= session["close"],
        }
        cache[key] = {"fetched_at": now, "result": result}
        self._live_cache = cache
        return result

    @staticmethod
    def as_of_label(live: dict) -> str:
        """Short label next to a price: '12-01 收盘' or '截至 13:15 · 延迟约 15 分钟'
        (times are US Eastern)."""
        if not live:
            return ""
        if live["is_close"]:
            return f"{live['as_of']:%m-%d} 收盘"
        return f"截至 {live['as_of']:%H:%M} · 延迟约 15 分钟"

    def display_name(self, symbol: str, fallback: str = "") -> str:
        row = self.market_cache.get_us_symbol(symbol)
        return short_company_name(row["name"] if row else fallback, symbol)

    def display_names(self, fallbacks: dict[str, str]) -> dict[str, str]:
        """display_name for many symbols at once ({symbol: fallback name} in,
        {symbol: short name} out) — one database read instead of one per
        symbol. Same result as calling display_name on each."""
        names = self.market_cache.get_us_symbol_names(list(fallbacks))
        return {symbol: short_company_name(names.get(symbol) or fallback or "", symbol)
                for symbol, fallback in fallbacks.items()}

    # ---- lookup ----

    def resolve_symbol(self, value: str) -> dict | None:
        """Quote-page identity for a US ticker, shaped like the A股 symbol
        dicts (ticker/name/thscode) plus market='US'."""
        if not self.enabled or not is_us_symbol(value):
            return None
        symbol = value.strip().upper()
        row = self.market_cache.get_us_symbol(symbol)
        if not row:
            return None
        return {"ticker": symbol, "name": short_company_name(row["name"], symbol), "full_name": row["name"],
                "thscode": f"{symbol}.US", "exchange": row["exchange"], "market": "US"}

    def search(self, query: str, *, limit: int = 6) -> list[dict]:
        if not self.enabled:
            return []
        return [
            {"ticker": row["symbol"], "name": f"{row['symbol']} · {short_company_name(row['name'], row['symbol'])}",
             "thscode": f"{row['symbol']}.US", "market": "US", "exchange": row["exchange"]}
            for row in self.market_cache.search_us_symbols(query, limit=limit)
        ]

    # ---- chart history ----

    def ensure_history(self, symbol: str) -> None:
        """First open of a symbol (or after a split re-base): fetch its full
        HISTORY_YEARS of bars. A failure leaves whatever is stored."""
        if self.market_cache.read_only or not self.enabled:
            return
        if self.market_cache.get_us_history_coverage(symbol):
            return
        start = (date.today() - timedelta(days=365 * HISTORY_YEARS)).isoformat()
        try:
            bars = self._alpaca().daily_bars([symbol], start, self.storage_end())
        except UsMarketDataError:
            return
        self.market_cache.replace_us_symbol_history(symbol, bars, covered_from=start)

    def get_chart_history(self, symbol: str, *, limit: int = 250) -> list[dict]:
        """Most recent `limit` bars, newest first, in the same row shape the
        A股 chart consumes (trade_date/open/high/low/close/volume/amount +
        prev_close/change_pct)."""
        self.ensure_history(symbol)
        rows = self._with_changes(self.market_cache.get_us_daily_bars(symbol))
        return list(reversed(rows[-limit:]))

    def get_history_before(self, symbol: str, before_date: str, *, days: int = 260) -> list[dict]:
        try:
            end = (datetime.strptime(before_date, "%Y-%m-%d") - timedelta(days=1)).date().isoformat()
        except ValueError:
            return []
        rows = self._with_changes(self.market_cache.get_us_daily_bars(symbol, end=end))
        return rows[-days:]

    @staticmethod
    def _with_changes(rows: list[dict]) -> list[dict]:
        previous = None
        output = []
        for row in rows:
            close = row.get("close")
            output.append({
                **row,
                "amount": (row.get("vwap") or close or 0) * (row.get("volume") or 0),
                "prev_close": previous,
                "change_pct": ((close / previous - 1) * 100) if close is not None and previous else None,
            })
            previous = close
        return output

    def find_similar_patterns(self, symbol: str, start_date: str, end_date: str, *,
                              universe_symbols: list[str] | None = None, top_n: int = 20) -> dict:
        """美股找相似: stocks whose most recent price action looks like the
        reference window on `symbol`. Returns the same shape as the A股
        MarketData.find_similar_patterns so the sidebar template is shared.
        The whole-market scope uses the 美股选股「标准」liquidity preset."""
        from app.services.us_screening import DEFAULT_PRESET, EXCLUDE_NAME_PATTERN, PRESETS

        symbol = (symbol or "").strip().upper()
        if not is_us_symbol(symbol):
            raise ValueError(f"没有找到股票 {symbol}")
        try:
            start = datetime.strptime(start_date, "%Y-%m-%d")
            end = datetime.strptime(end_date, "%Y-%m-%d")
        except ValueError:
            raise ValueError("日期格式不正确")
        if start > end:
            start_date, end_date = end_date, start_date
        preset = PRESETS[DEFAULT_PRESET]
        found = self.market_cache.find_us_similar_patterns(
            symbol, start_date, end_date, universe_symbols=universe_symbols,
            min_price=preset["min_price"], min_amount=preset["min_amount"],
            exclude_name_pattern=EXCLUDE_NAME_PATTERN, top_n=top_n,
        )
        names = self.display_names({row["symbol"]: "" for row in found["results"]})
        results = []
        for row in found["results"]:
            close, prev_close = row.get("close"), row.get("prev_close")
            results.append({
                "ticker": row["symbol"],
                "stock_name": names.get(row["symbol"]) or row["symbol"],
                "close": close,
                "change_pct": ((close / prev_close - 1) * 100) if close is not None and prev_close else None,
                "similarity_pct": round((row.get("score") or 0) * 100),
                "matched_start": row.get("matched_start"),
                "matched_end": row.get("matched_end"),
            })
        return {"ref_thscode": f"{symbol}.US", "ref_len": found["ref_len"], "slack": found["slack"],
                "start_date": start_date, "end_date": end_date, "results": results}

    def latest_quotes(self, symbols: list[str]) -> dict[str, dict]:
        return self.market_cache.get_us_latest_bars([s.upper() for s in symbols])

    # ---- daily sync (writer instance only) ----

    def sync_symbols(self) -> int:
        return self.market_cache.replace_us_symbols(self._alpaca().list_assets())

    def sync_recent_sessions(self, *, days_back: int = 6) -> dict:
        """Every listed symbol's bars for the last few calendar days (covers
        a missed run), plus split detection on the overlap with what was
        already stored."""
        symbols = self.market_cache.list_us_symbols()
        if not symbols:
            raise UsMarketDataError("美股代码表为空，先同步代码表")
        start = (date.today() - timedelta(days=days_back)).isoformat()
        bars = self._alpaca().daily_bars(symbols, start, self.storage_end())
        rebased = self._detect_rebased(bars)
        if rebased:
            self.market_cache.forget_us_history_coverage(sorted(rebased))
        fresh = [bar for bar in bars if bar["symbol"] not in rebased]
        written = self.market_cache.upsert_us_daily_bars(fresh)
        latest = max((bar["trade_date"] for bar in bars), default=None)
        return {"bars": written, "symbols": len({bar["symbol"] for bar in fresh}), "rebased": sorted(rebased),
                "latest_trade_date": latest}

    def _detect_rebased(self, bars: list[dict]) -> set[str]:
        by_date: dict[str, dict[str, float]] = {}
        for bar in bars:
            by_date.setdefault(bar["trade_date"], {})[bar["symbol"]] = bar["close"]
        rebased: set[str] = set()
        for trade_date, closes in by_date.items():
            stored = self.market_cache.get_us_closes_on(trade_date)
            for symbol, close in closes.items():
                old = stored.get(symbol)
                if old and close and abs(close / old - 1) > SPLIT_MISMATCH:
                    rebased.add(symbol)
        return rebased

    def backfill_market(self, *, days: int) -> dict:
        """One-off: every listed symbol's last `days` calendar days."""
        symbols = self.market_cache.list_us_symbols()
        start = (date.today() - timedelta(days=days)).isoformat()
        written = 0
        # One request batch at a time, written as it arrives: a whole year of
        # the whole market is millions of bars, never held in memory at once.
        for index in range(0, len(symbols), BATCH_SIZE):
            bars = self._alpaca().daily_bars(symbols[index:index + BATCH_SIZE], start, self.storage_end())
            written += self.market_cache.upsert_us_daily_bars(bars)
        return {"bars": written, "symbols": len(symbols)}
