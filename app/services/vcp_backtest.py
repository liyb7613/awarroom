"""VCP backtest: reconstructs historical daily_vcp_candidates rows into
per-stock episodes (one continuous streak of consecutive-trading-day
candidacy, not one row per day — the same stock often stays flagged for
many days running, and counting each of those as an independent sample
would vastly overstate how many distinct setups actually happened) and
measures what the price genuinely did afterward. Pure functions over
already-fetched data — no I/O — mirroring vcp_screener.py's own design, so
this can be unit tested the same way and reused by market_data.py's own
orchestration (which owns the SQL/HTTP side).

Two entry points are measured for every episode, since they answer two
different practical questions:
  - "flagged": bought the day the pattern first got flagged (still forming,
    not yet broken out) — measures "what if I front-ran every setup".
  - "breakout": bought the first day price actually closed at/above the
    pivot (a real breakout, if one ever happened within the lookahead
    window) — measures the more realistic "wait for confirmation" entry.
"""

from __future__ import annotations

HORIZONS = (5, 10, 20, 30)
BREAKOUT_LOOKAHEAD_DAYS = 30
# Anchored to the pivot (the technical level), not the entry price — a
# breakout bought a little above or below the exact pivot should still be
# cut when the SETUP itself fails, not at some fixed % from wherever the
# fill happened to land. This is how VCP is actually meant to be traded
# (cut fast, let winners run), unlike the fixed-horizon "returns" above
# which holds every episode to the bitter end regardless of how badly a
# failed breakout is bleeding — see "returns_stopped" below.
STOP_LOSS_BELOW_PIVOT_PCT = 3.0


def build_episodes(rows: list[dict]) -> list[dict]:
    """rows: one stock's own daily_vcp_candidates rows, ascending by
    trade_date, each already carrying a "trading_day_index" (that scan
    date's position in the global ascending trading-day list) — comparing
    INDICES rather than raw dates is what keeps ordinary weekend/holiday
    gaps from wrongly splitting one continuous streak into two episodes.

    Returns one dict per episode: first_seen, last_seen, hit_count,
    max_contraction_count, pivot_price (the most recent scan's — the
    tightness window it was measured over shifts a little day to day, so
    the latest is the best estimate of where this episode's actual trigger
    level ended up)."""
    episodes: list[dict] = []
    current: dict | None = None
    for row in rows:
        if current is not None and row["trading_day_index"] == current["_last_index"] + 1:
            current["last_seen"] = row["trade_date"]
            current["hit_count"] += 1
            current["max_contraction_count"] = max(current["max_contraction_count"], row["contraction_count"])
            current["pivot_price"] = row["pivot_price"]
            current["_last_index"] = row["trading_day_index"]
        else:
            if current is not None:
                del current["_last_index"]
                episodes.append(current)
            current = {
                "first_seen": row["trade_date"],
                "last_seen": row["trade_date"],
                "hit_count": 1,
                "max_contraction_count": row["contraction_count"],
                "pivot_price": row["pivot_price"],
                "_last_index": row["trading_day_index"],
            }
    if current is not None:
        del current["_last_index"]
        episodes.append(current)
    return episodes


def compute_episode_outcome(
    episode: dict, price_rows: list[dict], trading_dates: list[str], date_index: dict[str, int],
) -> dict | None:
    """price_rows: this ONE stock's own forward-adjusted daily bars
    (ascending, each with trade_date/close/low), covering from
    episode["first_seen"] onward — however much of that window has actually
    happened yet; a very recent episode legitimately won't have enough
    forward history for the longer horizons, which show up as None rather
    than an error. trading_dates/date_index: the full ascending trading-day
    list this whole backtest run is using, and a date->index lookup for it,
    shared across every episode instead of rebuilt per call.

    Returns None only if first_seen itself has no price bar (shouldn't
    normally happen — the scan that flagged it necessarily ran on that
    exact date's own data — but a defensive check costs nothing)."""
    price_by_date = {str(row["trade_date"]): row for row in price_rows}
    start_index = date_index.get(episode["first_seen"])
    flagged_bar = price_by_date.get(episode["first_seen"])
    if start_index is None or not flagged_bar or flagged_bar.get("close") is None:
        return None
    flagged_price = float(flagged_bar["close"])

    breakout_date = None
    breakout_price = None
    pivot_price = episode.get("pivot_price")
    if pivot_price:
        for offset in range(0, BREAKOUT_LOOKAHEAD_DAYS + 1):
            idx = start_index + offset
            if idx >= len(trading_dates):
                break
            bar = price_by_date.get(trading_dates[idx])
            if bar and bar.get("close") is not None and float(bar["close"]) >= float(pivot_price):
                breakout_date = trading_dates[idx]
                breakout_price = float(bar["close"])
                break

    stop_price = float(pivot_price) * (1 - STOP_LOSS_BELOW_PIVOT_PCT / 100) if pivot_price else None

    def find_stop_index(entry_index: int) -> int | None:
        """First trading day (by index) after entry whose LOW touches
        stop_price — a real stop order triggers intraday, so LOW is the
        right column to check, same reasoning as the max-drawdown calc
        below. Only scanned out to the longest horizon we report on;
        a stop past that point wouldn't change any of the numbers we show."""
        if stop_price is None:
            return None
        for offset in range(1, max(HORIZONS) + 1):
            idx = entry_index + offset
            if idx >= len(trading_dates):
                break
            bar = price_by_date.get(trading_dates[idx])
            if bar and bar.get("low") is not None and float(bar["low"]) <= stop_price:
                return idx
        return None

    def measure_from(entry_index: int, entry_price: float) -> dict:
        returns: dict[int, float | None] = {}
        for horizon in HORIZONS:
            target_idx = entry_index + horizon
            bar = price_by_date.get(trading_dates[target_idx]) if target_idx < len(trading_dates) else None
            returns[horizon] = round((float(bar["close"]) / entry_price - 1) * 100, 2) if bar and bar.get("close") is not None else None

        # "returns_stopped": same horizons, but once the simulated stop
        # triggers, every horizon at or past that day is locked to the
        # stop-loss return instead of whatever the price wandered to by
        # the fixed horizon — this is the "traded with discipline" version
        # of the same episode, not a different sample.
        stop_index = find_stop_index(entry_index)
        returns_stopped = dict(returns)
        if stop_index is not None:
            stop_return_pct = round((stop_price / entry_price - 1) * 100, 2)
            for horizon in HORIZONS:
                if entry_index + horizon >= stop_index:
                    returns_stopped[horizon] = stop_return_pct

        # Max drawdown over whatever of the longest horizon's window has
        # actually happened so far, not just the fully-realized portion —
        # a still-ongoing episode's worst dip so far is still useful signal.
        window_end = min(entry_index + max(HORIZONS), len(trading_dates) - 1)
        lows = [
            float(price_by_date[trading_dates[i]]["low"])
            for i in range(entry_index, window_end + 1)
            if trading_dates[i] in price_by_date and price_by_date[trading_dates[i]].get("low") is not None
        ]
        max_drawdown_pct = round((min(lows) / entry_price - 1) * 100, 2) if lows else None
        return {
            "returns": returns,
            "returns_stopped": returns_stopped,
            "stopped_out": stop_index is not None,
            "max_drawdown_pct": max_drawdown_pct,
        }

    return {
        "breakout_date": breakout_date,
        "flagged_entry_price": round(flagged_price, 2),
        "breakout_entry_price": round(breakout_price, 2) if breakout_price is not None else None,
        "flagged": measure_from(start_index, flagged_price),
        "breakout": measure_from(date_index[breakout_date], breakout_price) if breakout_date else None,
    }


def summarize_outcomes(episodes: list[dict], *, returns_field: str = "returns") -> dict:
    """Aggregate win-rate/average/median return per (entry type, horizon)
    across every episode that has a real (non-None) outcome for that
    specific combination — episodes still too recent for a given horizon
    are simply excluded from THAT horizon's stats, not treated as a loss.

    returns_field picks which of an outcome's two return series to
    aggregate: "returns" (default, hold to the fixed horizon regardless of
    drawdown) or "returns_stopped" (same episodes, but cut at the simulated
    stop-loss — see compute_episode_outcome)."""

    def stats_for(entry_key: str, horizon: int) -> dict | None:
        values = []
        for episode in episodes:
            outcome = episode.get(entry_key)
            if not outcome:
                continue
            value = outcome.get(returns_field, {}).get(horizon)
            if value is not None:
                values.append(value)
        if not values:
            return None
        values.sort()
        wins = sum(1 for v in values if v > 0)
        mid = len(values) // 2
        median = values[mid] if len(values) % 2 else (values[mid - 1] + values[mid]) / 2
        return {
            "sample_count": len(values),
            "win_rate_pct": round(wins / len(values) * 100, 1),
            "avg_return_pct": round(sum(values) / len(values), 2),
            "median_return_pct": round(median, 2),
        }

    return {
        entry_key: {horizon: stats_for(entry_key, horizon) for horizon in HORIZONS}
        for entry_key in ("flagged", "breakout")
    }


def summarize_by_leg_count(episodes: list[dict], *, entry_key: str = "breakout", returns_field: str = "returns_stopped") -> dict:
    """Splits episodes into 2-leg vs 3-leg-or-more contraction patterns and
    runs the same aggregation on each subset independently. VCP theory
    expects more contractions to mean a tighter, more reliable base —
    lumping every qualifying pattern into one pool (as summarize_outcomes
    does) hides whether that actually shows up in the data. Defaults to the
    breakout entry with the stop-loss-adjusted returns, since that's the
    closest match to how a leg-count-aware trader would actually act on
    this signal."""
    two_leg = [episode for episode in episodes if episode.get("max_contraction_count") == 2]
    three_plus_leg = [episode for episode in episodes if (episode.get("max_contraction_count") or 0) >= 3]
    return {
        "2_legs": summarize_outcomes(two_leg, returns_field=returns_field)[entry_key],
        "3plus_legs": summarize_outcomes(three_plus_leg, returns_field=returns_field)[entry_key],
    }
