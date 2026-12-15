from __future__ import annotations

import abc
from pathlib import Path


class ProviderError(RuntimeError):
    pass


class MarketDataProvider(abc.ABC):
    """Vendor-agnostic contract for fetching A-share market data.

    An implementation owns one upstream vendor's request shape, auth and error
    codes; it must translate the vendor's raw fields into this project's own
    field names (matching market_cache_store.py's columns) before returning.
    Nothing outside a provider implementation may know a vendor's own schema
    or table/column names.
    """

    @abc.abstractmethod
    def search_symbols(self, query: str, *, limit: int = 10) -> list[dict]:
        """Disambiguate a name/ticker/thscode fragment.

        Each item: thscode, ticker, name, exchange.
        """

    @abc.abstractmethod
    def list_symbols(self, *, exchanges: tuple[str, ...] = ("SH", "SZ", "BJ")) -> list[dict]:
        """Full A-share code table for the given exchanges. Same item shape as search_symbols."""

    @abc.abstractmethod
    def get_trading_calendar(self) -> list[str]:
        """Trading days as 'YYYY-MM-DD' strings, ascending."""

    @abc.abstractmethod
    def get_snapshot(
        self, *, thscodes: list[str] | None = None, limit: int = 100, offset: int = 0,
    ) -> dict:
        """Latest price snapshot: explicit `thscodes` batch, or full-market `limit`/`offset` paging.

        Returns {"total": int, "timestamp": int | None, "items": list[dict]}; item: thscode,
        ticker, last_price, prev_price, open, high, low, volume, amount, change_pct.
        `timestamp` is the vendor's data-ready time in epoch milliseconds (null when
        querying explicit `thscodes` rather than paging the full market).
        """

    @abc.abstractmethod
    def get_daily_bars(
        self, thscode: str, *, start_date: str, end_date: str, adjust: str = "none",
    ) -> list[dict]:
        """Single-ticker OHLCV bars for one thscode.

        Each item: trade_date, open, high, low, close, volume, amount.
        """

    @abc.abstractmethod
    def get_adjustment_factors(
        self, thscode: str, *, start_date: str | None = None, end_date: str | None = None,
    ) -> list[dict]:
        """Corporate-action events for one thscode.

        Each item: ex_date, dividend_per_share, per_share_bonus, allotment_ratio, allotment_price.
        """

    @abc.abstractmethod
    def download_market_dump(self, dump_type: str, *, destination: Path) -> Path:
        """Bulk full-market dataset: 'daily-k' | 'daily-k-10d' | 'adjustment-factors'.

        Downloads the Parquet file to `destination` and returns its path.
        """

    @abc.abstractmethod
    def get_limit_up_pool(
        self, trade_date: str, *, page: int = 1, size: int = 50,
        sort_field: str = "last_price", sort_dir: str = "desc",
    ) -> dict:
        """涨停股票池 for one trading day.

        Returns {"total": int, "timestamp": int | None, "items": list[dict]}.
        """

    @abc.abstractmethod
    def get_limit_up_ladder(self) -> dict:
        """近 30 个交易日连板矩阵，无参数。

        Returns {"window": dict, "timestamp": int | None, "items": list[dict]}.
        """

    @abc.abstractmethod
    def list_concept_indices(self) -> list[dict]:
        """Full catalog of official 同花顺概念 indices (~390, category 'cn_concept').

        Each item: thscode, name.
        """

    @abc.abstractmethod
    def get_index_constituents(self, index_thscode: str) -> list[dict]:
        """Current constituent stocks of one index/concept thscode.

        Each item: thscode, ticker, name.
        """

    @abc.abstractmethod
    def list_industry_indices(self) -> list[dict]:
        """Full catalog of official 同花顺行业 indices (~320: 90 一级 + 230 二级,
        category 'industry'). A stock maps to at most one index per level —
        unlike concept boards, this is a real single-sector classification.

        Each item: thscode, name, level (1 or 2).
        """
