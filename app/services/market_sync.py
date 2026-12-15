from __future__ import annotations

import tempfile
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from .market_cache_store import MarketCacheStore
from .market_data import _pinyin_initials
from .market_data_provider import MarketDataProvider

SHANGHAI = ZoneInfo("Asia/Shanghai")
FULL_RESYNC_TRADING_DAY_GAP = 7
CONCEPT_RESYNC_DAYS = 7
# Industry board membership (一级/二级行业) is a formal classification that's
# rebalanced far less often than concept boards (which shift with news/theme
# rotation), so it's gated much less frequently to avoid ~320 constituent
# calls on every daily close.
INDUSTRY_RESYNC_DAYS = 30
# The provider's own valuations/snapshot endpoint hard-rejects a request
# over 100 thscodes (confirmed live: "thscodes count must not exceed 100",
# code=1003) -- not a URL-length guess, an actual documented-by-error API
# limit.
VALUATION_BATCH_SIZE = 100


class MarketSyncRunner:
    """Idempotent full/incremental sync from a MarketDataProvider into MarketCacheStore.

    Safe to run repeatedly (e.g. on a schedule): every write is an upsert keyed on
    the same primary keys as the store's own tables, so re-running never duplicates
    rows, only refreshes them.
    """

    def __init__(self, provider: MarketDataProvider, store: MarketCacheStore):
        self.provider = provider
        self.store = store

    def sync_symbols(self) -> dict:
        rows = self.provider.list_symbols()
        for row in rows:
            row["is_st"] = "ST" in str(row.get("name") or "").upper()
            row["pinyin_initials"] = _pinyin_initials(str(row.get("name") or ""))
        count = self.store.upsert_symbols(rows)
        self.store.record_sync(dataset="symbols", last_covered_date=None, row_count=count, status="ok")
        return {"row_count": count}

    def sync_adjustment_factors(self) -> dict:
        with tempfile.TemporaryDirectory() as tmp_dir:
            path = self.provider.download_market_dump(
                "adjustment-factors", destination=Path(tmp_dir) / "adjustment-factors.parquet",
            )
            count = self.store.bulk_load_adjustment_factors_from_parquet(path)
        self.store.record_sync(dataset="adjustment_factors", last_covered_date=None, row_count=count, status="ok")
        return {"row_count": count}

    def _needs_full_resync(self, last_covered_date) -> bool:
        if last_covered_date is None:
            return True
        today = datetime.now(SHANGHAI).strftime("%Y-%m-%d")
        covered = str(last_covered_date)
        calendar = self.provider.get_trading_calendar()
        gap_trading_days = sum(1 for d in calendar if covered < d <= today)
        return gap_trading_days > FULL_RESYNC_TRADING_DAY_GAP

    def sync_daily_bars(self) -> dict:
        state = self.store.get_sync_state("daily_bars")
        last_covered_date = state.get("last_covered_date") if state else None
        dump_type = "daily-k" if self._needs_full_resync(last_covered_date) else "daily-k-10d"
        with tempfile.TemporaryDirectory() as tmp_dir:
            path = self.provider.download_market_dump(dump_type, destination=Path(tmp_dir) / f"{dump_type}.parquet")
            count = self.store.bulk_load_daily_bars_from_parquet(path, source=f"dump-{dump_type}")
        new_last_covered_date = self.store.get_latest_bar_date()
        self.store.record_sync(
            dataset="daily_bars", last_covered_date=new_last_covered_date,
            row_count=count, status="ok", note=f"used {dump_type}",
        )
        return {"dump_type": dump_type, "row_count": count, "last_covered_date": new_last_covered_date}

    def sync_concepts(self, *, force: bool = False) -> dict:
        """Official 同花顺概念/board membership: ~390 concepts, one constituent-list
        request each. Membership barely changes day to day, so this is gated by
        age rather than run every time like daily_bars."""
        state = self.store.get_sync_state("concepts")
        if not force and state and state.get("last_synced_at"):
            age_days = (datetime.now(SHANGHAI) - state["last_synced_at"]).days
            if age_days < CONCEPT_RESYNC_DAYS:
                return {"skipped": True, "reason": f"synced {age_days} day(s) ago"}
        concepts = self.provider.list_concept_indices()
        self.store.replace_concept_catalog(concepts)
        total_members = 0
        for concept in concepts:
            members = self.provider.get_index_constituents(concept["thscode"])
            total_members += self.store.replace_concept_members(concept["thscode"], concept["name"], members)
        self.store.record_sync(
            dataset="concepts", last_covered_date=None, row_count=total_members,
            status="ok", note=f"{len(concepts)} concepts",
        )
        return {"concept_count": len(concepts), "membership_rows": total_members}

    def sync_industries(self, *, force: bool = False) -> dict:
        """Official 同花顺行业 board membership (一级+二级, ~320 indices total,
        90 一级 + 230 二级). See INDUSTRY_RESYNC_DAYS for why this is gated far
        less often than sync_concepts."""
        state = self.store.get_sync_state("industries")
        if not force and state and state.get("last_synced_at"):
            age_days = (datetime.now(SHANGHAI) - state["last_synced_at"]).days
            if age_days < INDUSTRY_RESYNC_DAYS:
                return {"skipped": True, "reason": f"synced {age_days} day(s) ago"}
        catalog = self.provider.list_industry_indices()
        self.store.replace_industry_catalog(catalog)
        total_members = 0
        for item in catalog:
            members = self.provider.get_index_constituents(item["thscode"])
            total_members += self.store.replace_industry_members(item["thscode"], item["name"], item["level"], members)
        self.store.record_sync(
            dataset="industries", last_covered_date=None, row_count=total_members,
            status="ok", note=f"{len(catalog)} industries",
        )
        return {"industry_count": len(catalog), "membership_rows": total_members}

    def sync_valuations(self) -> dict:
        """PE(TTM)/PE(MRQ)/PB(MRQ)/PS(TTM)/PCF(TTM) for every synced symbol
        (see stock_valuations' own table comment in market_cache_store.py
        for why this needs to re-run daily, not just when a new financial
        report lands): get_valuation_snapshot reads this table first,
        falling back to a live per-ticker fetch only for a thscode this
        hasn't covered yet -- which used to be EVERY ticker, on EVERY quote
        page open, regardless of trading hours, since that per-ticker path
        has no session-phase gating of its own (unlike the live price
        overlay) and could take anywhere from under a second to the
        provider's own documented ~20s rate-limit backoff.

        Supplementary, like that per-ticker fetch's own philosophy: a
        failed or partial batch here must never fail daily-close's own far
        more critical steps (settling OHLC, realized P&L, ...) -- a batch
        that errors is just skipped, and whatever DID succeed still gets
        upserted, rather than losing everything to one bad chunk."""
        thscodes = [row["thscode"] for row in self.store.run_readonly_sql("SELECT thscode FROM symbols")]
        all_rows: list[dict] = []
        failed_batches = 0
        for start in range(0, len(thscodes), VALUATION_BATCH_SIZE):
            batch = thscodes[start:start + VALUATION_BATCH_SIZE]
            try:
                all_rows.extend(self.provider.get_valuation_snapshot(batch))
            except Exception:
                failed_batches += 1
        count = self.store.upsert_valuations(all_rows)
        self.store.record_sync(
            dataset="valuations", last_covered_date=None, row_count=count,
            status="ok" if not failed_batches else "partial",
            note=f"{failed_batches} of {(len(thscodes) + VALUATION_BATCH_SIZE - 1) // VALUATION_BATCH_SIZE} batches failed" if failed_batches else "",
        )
        return {"row_count": count, "failed_batches": failed_batches}

    def _status_only(self) -> dict:
        """A read-only instance (see MarketCacheStore.read_only) never syncs
        this file itself — it relies on the one designated writer instance
        having already synced it. Reports the file's CURRENT state in the
        same shape run() returns, so callers like DailyCloseRunner (which
        only reads daily_bars.dump_type/last_covered_date from the result,
        to decide whether today's bars have actually landed yet) keep
        working unchanged: a reader running daily-close before the writer
        has synced still correctly falls into the existing "远端日线尚未发布"
        pending-retry path, it just never attempts a write of its own."""
        return {
            "symbols": {"skipped": True, "reason": "read_only"},
            "adjustment_factors": {"skipped": True, "reason": "read_only"},
            "daily_bars": {"dump_type": "skipped-read-only", "row_count": 0, "last_covered_date": self.store.get_latest_bar_date()},
            "concepts": {"skipped": True, "reason": "read_only"},
            "industries": {"skipped": True, "reason": "read_only"},
            "valuations": {"skipped": True, "reason": "read_only"},
        }

    def run(self) -> dict:
        if self.store.read_only:
            return self._status_only()
        return {
            "symbols": self.sync_symbols(),
            "adjustment_factors": self.sync_adjustment_factors(),
            "daily_bars": self.sync_daily_bars(),
            "concepts": self.sync_concepts(),
            "industries": self.sync_industries(),
            "valuations": self.sync_valuations(),
        }
