from __future__ import annotations

import os
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from .market_data_provider import MarketDataProvider, ProviderError

SHANGHAI = ZoneInfo("Asia/Shanghai")
BASE_URL = "https://fuyao.aicubes.cn"
RETRYABLE_CODES = {4001, 5001, 5002, 5003, 429}
MAX_RETRIES = 3
BACKOFF_BASE_SECONDS = 1.0
# Empirically measured against the live vendor endpoint (a burst of
# concurrent requests reliably provoked code=429, and a full-size retry
# burst came back completely clean again after as little as a 2s gap) —
# this is a sliding-window/token-bucket limiter that recovers almost
# immediately once the request rate drops, not a fixed penalty box. A
# flat 20s sleep here used to block whatever single request happened to
# trip it (most visibly the quote page's own single-ticker live-price
# fetch on every ticker switch) for far longer than the vendor actually
# requires — a small margin above that measured ~2s is enough for bulk
# constituent loops (concepts: ~390 calls, industries: ~320 calls) too.
RATE_LIMIT_BACKOFF_SECONDS = 3.0
DUMP_TYPES = {"daily-k", "daily-k-10d", "adjustment-factors"}


def _date_to_ms(date_text: str) -> int:
    local_midnight = datetime.strptime(date_text, "%Y-%m-%d").replace(tzinfo=SHANGHAI)
    return int(local_midnight.timestamp() * 1000)


def _ms_to_date(value: int | None) -> str | None:
    if value is None:
        return None
    return datetime.fromtimestamp(int(value) / 1000, tz=SHANGHAI).strftime("%Y-%m-%d")


class HithinkRestProvider(MarketDataProvider):
    """REST implementation of MarketDataProvider against the hithink fuyao API.

    Only this class may know the vendor's endpoint paths, field names and error
    codes; every method translates the response into this project's own field
    names before returning.
    """

    def __init__(self, api_key: str | None = None, *, timeout: float = 20.0):
        api_key = (api_key or self._resolve_api_key()).strip()
        if not api_key:
            raise ProviderError(
                "未找到同花顺统一 API Key（HITHINK_FINANCE_API_KEY 或用户级 credentials.env）"
            )
        # Force IPv4: some hosts advertise a global IPv6 address whose route to the
        # public internet is actually dead, and httpx/httpcore try every getaddrinfo
        # candidate (IPv6 first) before falling back — each dead IPv6 candidate burns
        # a full `timeout` before failing over, multiplied by _get()'s retry loop.
        # Binding the source address to 0.0.0.0 makes socket.create_connection()
        # skip IPv6 candidates immediately (bind() fails fast) instead of hanging.
        self._client = httpx.Client(
            base_url=BASE_URL, headers={"X-api-key": api_key}, timeout=timeout,
            transport=httpx.HTTPTransport(local_address="0.0.0.0"),
        )

    @staticmethod
    def _resolve_api_key() -> str:
        env_key = os.environ.get("HITHINK_FINANCE_API_KEY", "").strip()
        if env_key:
            return env_key
        config_home = os.environ.get("XDG_CONFIG_HOME", "")
        candidates = [
            Path.home() / "Library/Application Support/hithink-finance/credentials.env",
            Path(config_home) / "hithink-finance/credentials.env" if config_home else None,
            Path.home() / ".config/hithink-finance/credentials.env",
        ]
        for path in candidates:
            if path and path.exists():
                for line in path.read_text(encoding="utf-8").splitlines():
                    line = line.strip()
                    if line.startswith("HITHINK_FINANCE_API_KEY="):
                        return line.split("=", 1)[1].strip()
        return ""

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "HithinkRestProvider":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    def _get(self, path: str, params: dict | None = None) -> dict:
        last_error = ""
        for attempt in range(MAX_RETRIES + 1):
            try:
                response = self._client.get(path, params=params)
            except httpx.TransportError as exc:
                last_error = str(exc)
                if attempt < MAX_RETRIES:
                    time.sleep(BACKOFF_BASE_SECONDS * (2 ** attempt))
                    continue
                raise ProviderError(f"{path} 网络错误：{last_error}") from exc
            try:
                envelope = response.json()
            except ValueError as exc:
                raise ProviderError(f"{path} 返回了无法解析的结果：HTTP {response.status_code}") from exc
            code = envelope.get("code")
            if code == 0:
                return envelope
            message = envelope.get("message") or f"code={code}"
            if code in RETRYABLE_CODES and attempt < MAX_RETRIES:
                delay = RATE_LIMIT_BACKOFF_SECONDS if code == 429 else BACKOFF_BASE_SECONDS * (2 ** attempt)
                if code == 429:
                    # This used to be a silent 20s stall with no trace of it
                    # ever happening -- printed (stdout is captured into the
                    # journal for both the uvicorn service and the job
                    # scripts, see this project's existing print-only
                    # convention) so it's actually countable in production
                    # instead of only ever inferred from a slow page load.
                    print(f"[hithink] 触发限流 code=429，{path}，等待 {delay:.1f}s 后重试（第 {attempt + 1} 次）")
                time.sleep(delay)
                continue
            raise ProviderError(
                f"{path} 请求失败：{message}（code={code}, request_id={envelope.get('request_id')}）"
            )
        raise ProviderError(f"{path} 重试 {MAX_RETRIES} 次后仍然失败：{last_error}")

    def search_symbols(self, query: str, *, limit: int = 10) -> list[dict]:
        envelope = self._get("/api/meta/tickers/search", {"q": query, "limit": limit})
        return [
            {
                "thscode": item["thscode"], "ticker": item["ticker"],
                "name": item["name"], "exchange": item.get("exchange"),
            }
            for item in envelope["data"]["item"]
        ]

    def list_symbols(self, *, exchanges: tuple[str, ...] = ("SH", "SZ", "BJ")) -> list[dict]:
        rows: list[dict] = []
        limit, offset = 10000, 0
        while True:
            envelope = self._get(
                "/api/meta/tickers/list",
                {"exchange": ",".join(exchanges), "asset_type": "a-share", "limit": limit, "offset": offset},
            )
            page = envelope["data"]["item"]
            rows.extend(
                {
                    "thscode": item["thscode"], "ticker": item["ticker"],
                    "name": item["name"], "exchange": item.get("exchange"),
                }
                for item in page
            )
            if len(page) < limit:
                break
            offset += limit
        return rows

    def get_trading_calendar(self) -> list[str]:
        envelope = self._get("/api/a-share/calendar/trading-days")
        return [
            datetime.strptime(item["date"], "%Y%m%d").strftime("%Y-%m-%d")
            for item in envelope["data"]["item"]
        ]

    def get_snapshot(
        self, *, thscodes: list[str] | None = None, limit: int = 100, offset: int = 0,
    ) -> dict:
        params = {"thscodes": ",".join(thscodes)} if thscodes else {"limit": limit, "offset": offset}
        envelope = self._get("/api/a-share/prices/snapshot", params)
        data = envelope["data"]
        items = [
            {
                "thscode": item["thscode"], "ticker": item["ticker"],
                "last_price": item.get("last_price"), "prev_price": item.get("prev_price"),
                "open": item.get("open_price"), "high": item.get("high_price"), "low": item.get("low_price"),
                "volume": item.get("volume"), "amount": item.get("turnover"),
                "change_pct": item.get("price_change_ratio_pct"),
            }
            for item in data["item"]
        ]
        return {"total": data.get("total", len(items)), "timestamp": data.get("timestamp"), "items": items}

    def get_daily_bars(
        self, thscode: str, *, start_date: str, end_date: str, adjust: str = "none",
    ) -> list[dict]:
        envelope = self._get(
            "/api/a-share/prices/historical",
            {
                "thscode": thscode, "interval": "1d", "adjust": adjust,
                "start": _date_to_ms(start_date), "end": _date_to_ms(end_date),
            },
        )
        return [
            {
                "trade_date": _ms_to_date(item["date_ms"]),
                "open": item.get("open_price"), "high": item.get("high_price"),
                "low": item.get("low_price"), "close": item.get("close_price"),
                "volume": item.get("volume"), "amount": item.get("turnover"),
            }
            for item in envelope["data"]["item"]
        ]

    def get_adjustment_factors(
        self, thscode: str, *, start_date: str | None = None, end_date: str | None = None,
    ) -> list[dict]:
        params = {"thscode": thscode}
        if start_date:
            params["from"] = start_date
        if end_date:
            params["to"] = end_date
        envelope = self._get("/api/a-share/corporate-actions/adjustment-factors", params)
        return [
            {
                "ex_date": _ms_to_date(item["ex_date_ms"]),
                "dividend_per_share": item.get("dividend_per_share", 0),
                "per_share_bonus": item.get("per_share_bonus", 0),
                "allotment_ratio": 0,
                "allotment_price": None,
            }
            for item in envelope["data"]["item"]
        ]

    def download_market_dump(self, dump_type: str, *, destination: Path) -> Path:
        if dump_type not in DUMP_TYPES:
            raise ProviderError(f"未知的全市场导出类型：{dump_type}，应为 {sorted(DUMP_TYPES)} 之一")
        envelope = self._get(f"/api/dump/market-dumps/{dump_type}/download-url")
        presigned_url = envelope["data"]["presigned_url"]
        destination.parent.mkdir(parents=True, exist_ok=True)
        # The presigned URL points at S3, not the fuyao API: use a bare client so the
        # X-api-key header is never sent to a third-party host.
        with httpx.Client(
            timeout=300.0, transport=httpx.HTTPTransport(local_address="0.0.0.0"),
        ) as bare_client:
            with bare_client.stream("GET", presigned_url) as response:
                if response.status_code != 200:
                    raise ProviderError(f"预签名下载链接请求失败：HTTP {response.status_code}（可能已过期）")
                with destination.open("wb") as handle:
                    for chunk in response.iter_bytes():
                        handle.write(chunk)
        return destination

    def get_limit_up_pool(
        self, trade_date: str, *, page: int = 1, size: int = 50,
        sort_field: str = "last_price", sort_dir: str = "desc",
    ) -> dict:
        envelope = self._get(
            "/api/a-share/special-data/limit-up-pool",
            {
                "date_ms": _date_to_ms(trade_date), "page": page, "size": size,
                "sort_field": sort_field, "sort_dir": sort_dir,
            },
        )
        data = envelope["data"]
        return {
            "total": data.get("pagination", {}).get("total", 0),
            "timestamp": data.get("timestamp"),
            "items": data["item"],
        }

    def get_limit_up_ladder(self) -> dict:
        envelope = self._get("/api/a-share/special-data/limit-up-ladder")
        data = envelope["data"]
        return {"window": data.get("window", {}), "timestamp": data.get("timestamp"), "items": data["item"]}

    def get_limit_down_pool(
        self, trade_date: str, *, page: int = 1, size: int = 50,
        sort_field: str = "last_limit_time", sort_dir: str = "desc",
    ) -> dict:
        envelope = self._get(
            "/api/a-share/special-data/limit-down-pool",
            {
                "date_ms": _date_to_ms(trade_date), "page": page, "size": size,
                "sort_field": sort_field, "sort_dir": sort_dir,
            },
        )
        data = envelope["data"]
        return {
            "total": data.get("pagination", {}).get("total", 0),
            "timestamp": data.get("timestamp"),
            "items": data["item"],
        }

    def get_limit_break_pool(
        self, trade_date: str, *, page: int = 1, size: int = 50,
        sort_field: str = "price_change_ratio_pct", sort_dir: str = "desc",
    ) -> dict:
        """炸板池 — stocks that hit the limit-up seal at some point today and
        then broke it (open_times counts how many times), as opposed to
        limit_up_pool's stocks still sealed at close."""
        envelope = self._get(
            "/api/a-share/special-data/limit-break-pool",
            {
                "date_ms": _date_to_ms(trade_date), "page": page, "size": size,
                "sort_field": sort_field, "sort_dir": sort_dir,
            },
        )
        data = envelope["data"]
        return {
            "total": data.get("pagination", {}).get("total", 0),
            "timestamp": data.get("timestamp"),
            "items": data["item"],
        }

    def get_limit_up_statistics(self, trade_date: str) -> dict:
        """同花顺 official 涨停统计 for one trading day: 封板率, 炸板 (涨停打开)
        count, and per-tier 连板 counts with 晋级率. Unlike the three limit
        pools above this is NOT today-only: `date` reaches back one year.

        The vendor excludes ST stocks from every count here (checked against
        limit_up_pool, whose is_st rows exactly account for the gap), so
        limit_up_count is lower than len(limit_up_pool) on days with ST
        limit-ups.

        Each tier's promotion_rate is today's count in that tier divided by
        yesterday's count one tier lower (two = 一进二, three = 二进三, ...),
        checked against consecutive days' counts. "one" has none.

        For a non-trading date the vendor answers with the nearest session
        instead of an error, so callers must check the returned trade_date."""
        envelope = self._get("/api/a-share/special-data/limit-up-statistics", {"date": trade_date})
        data = envelope["data"]
        return {
            "trade_date": data.get("trade_date"),
            "timestamp": data.get("timestamp"),
            "seal_rate": data.get("seal_rate"),
            "open_count": data.get("open_stock_count"),
            "limit_up_count": data.get("limit_up_stock_count"),
            "touched_count": data.get("touched_limit_up_stock_count"),
            "tiers": {
                item["board_level"]: {
                    "count": item.get("stock_count"),
                    "promotion_rate": item.get("promotion_rate"),
                }
                for item in data.get("page_boards") or []
                if item.get("board_level")
            },
            "exact_boards": [
                {"board_num": item.get("board_num"), "count": item.get("stock_count")}
                for item in data.get("exact_boards") or []
            ],
        }

    def get_hot_stock_history(self, date_text: str) -> dict:
        """同花顺热股榜 (24-hour list) for one calendar day: the top 30 by
        rank, no heat value. Reaches back one year (older → code=1003).

        Asking for today returns the list as it stands right now, still
        moving; a past day returns that day's final list. Weekends and
        holidays have lists too, since the ranking is attention, not
        trading."""
        envelope = self._get("/api/a-share/special-data/hot-stock-list-history", {"date": date_text})
        data = envelope["data"]
        return {
            "date": data.get("date"),
            "items": [
                {
                    "thscode": item.get("thscode"), "ticker": item.get("ticker"),
                    "name": item.get("name"), "rank": item.get("rank"),
                }
                for item in data.get("item") or []
                if item.get("thscode") and item.get("rank") is not None
            ],
        }

    def get_anomaly_list(self) -> dict:
        """当日个股异动原因, whole market. Today only: there is no date
        parameter and the list empties at midnight, so anything worth
        keeping has to be stored the same day. Each stock can appear more
        than once (one row per tag, e.g. 快速反弹 and 涨停)."""
        envelope = self._get("/api/a-share/special-data/anomaly-analysis-list")
        data = envelope["data"]
        return {
            "timestamp": data.get("timestamp"),
            "items": [
                {
                    "thscode": item.get("thscode"),
                    "ticker": str(item.get("thscode") or "").split(".")[0],
                    "name": item.get("stock_name"),
                    "tag_name": item.get("tag_name") or "",
                    "content": item.get("analysis_content") or "",
                    "keywords": [str(word) for word in item.get("keyword_list") or [] if word],
                }
                for item in data.get("item") or []
                if item.get("thscode")
            ],
        }

    def get_dragon_tiger_list(self, trade_date: str) -> dict:
        """龙虎榜 — stock-level net buy/sell for one trading day, with a coarse
        org-vs-hot-money split (org_net_value/hot_money_net_value). Unlike
        the limit pools above this is NOT today-only (window is one year),
        so callers can freely request any past trading date.

        Always requests board_type="all": that mode (and "org") populate
        `stock_items` (this method's `items`) but leave `hot_money_items`
        always empty. Named 游资 seat detail lives in the OTHER mode
        instead -- see get_dragon_tiger_hot_money_seats, board_type=
        "hot_money" -- which is the mirror image (empty stock_items, real
        hot_money_items). These are two genuinely different response
        shapes behind the same endpoint/board_type param, not a redundant
        second call for the same data.

        Plain "date" (a YYYY-MM-DD string), NOT "date_ms" like the limit
        pools above -- this endpoint's own contract takes a bare date
        string (confirmed via `hithink-finance schema special.dragon-
        tiger`), unlike limit-up/down/break-pool's epoch-ms field. Sending
        date_ms here doesn't error, it's just silently unrecognized -- the
        server falls back to the latest session every time, which is
        exactly why every date on /market-dragon-tiger was rendering
        identical data until this was caught."""
        envelope = self._get(
            "/api/a-share/special-data/dragon-tiger-list",
            {"date": trade_date, "board_type": "all"},
        )
        data = envelope["data"]
        return {
            "trade_date": data.get("trade_date"),
            "timestamp": data.get("timestamp"),
            "items": data.get("stock_items", []),
        }

    def get_dragon_tiger_hot_money_seats(self, trade_date: str) -> dict:
        """Named 游资 (hot-money) entities active on the dragon-tiger list
        for one trading day (e.g. "宁波桑田路", a well-known aggressive
        branch/seat nickname) -- see get_dragon_tiger_list's docstring for
        why this needs board_type="hot_money" specifically. Each entity
        carries its OWN per-stock net value/rate (`hot_money_item_net_value`/
        `_net_rate`), distinct from the stock-level `hot_money_net_value` in
        get_dragon_tiger_list, which is the SUM across every hot-money
        entity active on that stock, not any single one of them. Same
        plain-string "date" param as get_dragon_tiger_list -- see its
        docstring."""
        envelope = self._get(
            "/api/a-share/special-data/dragon-tiger-list",
            {"date": trade_date, "board_type": "hot_money"},
        )
        data = envelope["data"]
        return {"timestamp": data.get("timestamp"), "entities": data.get("hot_money_items", [])}

    def get_auction_snapshot(self, thscodes: list[str], *, stage: str = "final") -> list[dict]:
        """集合竞价快照 for specific tickers — stage='live' during the 9:15-9:25
        auction window itself, 'final' for the settled 9:25 auction price
        that becomes the day's open."""
        envelope = self._get(
            "/api/a-share/auction/snapshot",
            {"thscodes": ",".join(thscodes), "stage": stage},
        )
        return envelope["data"]["item"]

    def get_valuation_snapshot(self, thscodes: list[str]) -> list[dict]:
        envelope = self._get(
            "/api/a-share/valuations/snapshot",
            {"thscodes": ",".join(thscodes)},
        )
        return envelope["data"]["item"]

    def get_income_statements(self, thscode: str, *, period: str = "annual", limit: int = 8) -> list[dict]:
        """Newest-first list of income-statement rows (revenue/net profit/EPS
        etc, one row per report period)."""
        envelope = self._get(
            "/api/a-share/financials/income-statements",
            {"thscode": thscode, "period": period, "limit": limit},
        )
        return envelope["data"]["item"]

    def get_balance_sheets(self, thscode: str, *, period: str = "annual", limit: int = 8) -> list[dict]:
        """Newest-first list of balance-sheet rows (assets_total/total_debt/
        holder_equity_total etc, one row per report period)."""
        envelope = self._get(
            "/api/a-share/financials/balance-sheets",
            {"thscode": thscode, "period": period, "limit": limit},
        )
        return envelope["data"]["item"]

    def get_cash_flow_statements(self, thscode: str, *, period: str = "annual", limit: int = 8) -> list[dict]:
        """Newest-first list of cash-flow-statement rows (act_cash_flow_net/
        invest_cash_flow_net/financing_cash_flow_net etc, one row per report
        period)."""
        envelope = self._get(
            "/api/a-share/financials/cash-flow-statements",
            {"thscode": thscode, "period": period, "limit": limit},
        )
        return envelope["data"]["item"]

    def get_financial_indicators(self, thscode: str, report: str) -> dict:
        """Growth/profitability/solvency/operation/cash-flow ratios the vendor
        has already computed for ONE specific report period — 'report' is
        "YYYY-Q" (Q=1..4, cumulative through that quarter, matching how
        income_statements' quarterly rows label fiscal_period)."""
        envelope = self._get(
            "/api/a-share/financials/indicators",
            {"thscode": thscode, "report": report},
        )
        return envelope["data"]

    def list_concept_indices(self) -> list[dict]:
        envelope = self._get("/api/a-share-index/catalog/ths-index-list", {"tag": "cn_concept"})
        return [
            {"thscode": item["thscode"], "name": item["name"]}
            for item in envelope["data"]["item"]
        ]

    def get_index_constituents(self, index_thscode: str) -> list[dict]:
        envelope = self._get(
            "/api/a-share-index/constituents/ths-stock-list", {"thscode": index_thscode},
        )
        return [
            {"thscode": item["thscode"], "ticker": item["ticker"], "name": item["name"]}
            for item in envelope["data"]["item"]
        ]

    def get_index_snapshot(self, thscodes: list[str]) -> list[dict]:
        """Batched real-time snapshot (last_price/price_change/
        price_change_ratio_pct/open/high/low/volume/turnover) for a set of
        index thscodes, one call regardless of how many."""
        envelope = self._get(
            "/api/a-share-index/prices/snapshot", {"thscodes": ",".join(thscodes)},
        )
        return envelope["data"]["item"]

    def get_index_history(self, thscode: str, *, start_ms: int, end_ms: int) -> list[dict]:
        """Daily OHLCV bars (open_price/high_price/low_price/close_price) for
        ONE index over [start_ms, end_ms] -- unlike get_index_snapshot this is
        per-index, no batch mode. interval="1d" isn't in the CLI's own
        documented schema for this endpoint (`hithink-finance schema
        index.history` lists only thscode/start/end), but the raw REST
        endpoint rejects the request without it ("Missing required
        parameter: interval") -- confirmed by running the CLI with --debug
        and seeing "interval":"1d" echoed back in its own response envelope,
        meaning the CLI silently injects this default itself.
        """
        envelope = self._get(
            "/api/a-share-index/prices/historical",
            {"thscode": thscode, "start": start_ms, "end": end_ms, "interval": "1d"},
        )
        return envelope["data"]["item"]

    def list_industry_indices(self) -> list[dict]:
        envelope = self._get("/api/a-share-index/catalog/ths-index-list", {"tag": "industry"})
        result = []
        for item in envelope["data"]["item"]:
            code = item["thscode"]
            level = 1 if code.startswith("881") else 2
            result.append({"thscode": code, "name": item["name"], "level": level})
        return result
