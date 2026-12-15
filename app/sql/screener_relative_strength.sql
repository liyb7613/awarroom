-- 相对强度排名: ranks stocks by 20-trading-day return MINUS the market's own
-- median 20-day return over that same window -- an "excess return vs the
-- broad market" score, not vs one specific cap-weighted index. Deliberately
-- NOT benchmarked against 沪深300/上证指数 or similar: this app doesn't sync
-- any index's own daily bars locally today (get_index_history_trend is a
-- live, TTL-cached remote fetch, not a persisted table -- see its own
-- docstring), and adding a live provider dependency to this one screener
-- alone, inside a daily-close batch step, would be exactly the kind of
-- per-request remote call this whole toggleable-strategy project started by
-- REMOVING (see get_valuation_snapshot's own history). The market's own
-- median return across the whole local universe is a defensible stand-in
-- benchmark that needs nothing beyond what's already synced.
WITH price_window AS (
  SELECT
    q.thscode,
    q.date,
    q.close,
    LAG(q.close, 20) OVER (PARTITION BY q.thscode ORDER BY q.date) AS close_20d_ago,
    COUNT(q.close) OVER (PARTITION BY q.thscode ORDER BY q.date ROWS BETWEEN 20 PRECEDING AND CURRENT ROW) AS obs20
  FROM v_daily_qfq q
  WHERE q.date BETWEEN DATE '__TARGET_DATE__' - INTERVAL '40 days' AND DATE '__TARGET_DATE__'
), returns AS (
  SELECT
    thscode,
    close,
    CASE WHEN close_20d_ago > 0 THEN (close / close_20d_ago - 1) * 100 END AS return_pct
  FROM price_window
  WHERE date = DATE '__TARGET_DATE__' AND obs20 >= 20 AND close_20d_ago > 0
), benchmark AS (
  SELECT MEDIAN(return_pct) AS market_return_pct FROM returns
)
SELECT
  r.thscode, s.ticker, s.name, r.close AS close_price,
  r.return_pct, b.market_return_pct,
  r.return_pct - b.market_return_pct AS excess_return_pct
FROM returns r
CROSS JOIN benchmark b
JOIN v_symbol s ON s.thscode = r.thscode
-- ST names swing on reorg/delisting speculation, not the technical
-- momentum this ranking is meant to surface -- excluded the same way
-- compute_vcp_candidates already excludes them (see
-- MarketDataService._current_st_codes_sql), just via v_symbol's own
-- is_st column directly instead of a Python-built literal list, since
-- this scan function only ever gets a bare market_cache, not the service.
WHERE NOT s.is_st
ORDER BY excess_return_pct DESC
LIMIT 60
