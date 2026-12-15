-- 均线多头排列(转折): flags only the FIRST day close>MA5>MA10>MA20 becomes
-- true, not every day it's still true -- a stock that's been bullish-aligned
-- for two months isn't a fresh signal, and showing it every single day would
-- just be noise repeated for weeks.
--
-- Three extra conditions on top of the raw alignment (confirmed live that
-- the plain version alone flagged 500+ names on an ordinary trading day --
-- true multi-day bullish alignment is common across a big chunk of the
-- market on any broad up day, so the raw condition alone isn't selective
-- enough to be a watchlist):
--   1. ma20 itself must be trending up (vs. 5 sessions ago) -- the raw
--      condition only looks at today's ORDER of the three averages, not
--      whether MA20 is actually rising; a bounce inside a still-flat/down
--      longer trend can satisfy the order without being a real trend start.
--   2. today must close up -- the alignment can technically complete on a
--      flat/down day as the averages converge, which shouldn't read as
--      today's own price strength.
--   3. "first day" now means "wasn't bullish-aligned on ANY of the prior 5
--      sessions", not just yesterday -- a stock oscillating right at the
--      MA20 boundary would otherwise re-trigger every time it flickered
--      back across, which is boundary noise, not a fresh signal.
--
-- is_bullish computed in its own CTE (flags) before being windowed again in
-- the next (flagged) -- DuckDB can't reference one window function's alias
-- from another window function in the same SELECT list, hence the split.
WITH price_window AS (
  SELECT
    q.thscode,
    q.date,
    q.close,
    LAG(q.close) OVER (PARTITION BY q.thscode ORDER BY q.date) AS prior_close,
    AVG(q.close) OVER (PARTITION BY q.thscode ORDER BY q.date ROWS BETWEEN 4 PRECEDING AND CURRENT ROW) AS ma5,
    AVG(q.close) OVER (PARTITION BY q.thscode ORDER BY q.date ROWS BETWEEN 9 PRECEDING AND CURRENT ROW) AS ma10,
    AVG(q.close) OVER (PARTITION BY q.thscode ORDER BY q.date ROWS BETWEEN 19 PRECEDING AND CURRENT ROW) AS ma20,
    COUNT(q.close) OVER (PARTITION BY q.thscode ORDER BY q.date ROWS BETWEEN 19 PRECEDING AND CURRENT ROW) AS obs20
  FROM v_daily_qfq q
  WHERE q.date BETWEEN DATE '__TARGET_DATE__' - INTERVAL '60 days' AND DATE '__TARGET_DATE__'
), flags AS (
  SELECT
    *,
    (obs20 >= 20 AND close > ma5 AND ma5 > ma10 AND ma10 > ma20) AS is_bullish,
    LAG(ma20, 5) OVER (PARTITION BY thscode ORDER BY date) AS ma20_5d_ago
  FROM price_window
), flagged AS (
  SELECT
    *,
    MAX(CASE WHEN is_bullish THEN 1 ELSE 0 END) OVER (
      PARTITION BY thscode ORDER BY date ROWS BETWEEN 5 PRECEDING AND 1 PRECEDING
    ) AS was_bullish_recently
  FROM flags
)
SELECT
  f.thscode, s.ticker, s.name, f.close AS close_price,
  CASE WHEN f.prior_close > 0 THEN (f.close / f.prior_close - 1) * 100 END AS change_pct
FROM flagged f
LEFT JOIN v_symbol s ON s.thscode = f.thscode
WHERE f.date = DATE '__TARGET_DATE__'
  AND f.is_bullish
  AND COALESCE(f.was_bullish_recently, 0) = 0
  AND f.ma20_5d_ago IS NOT NULL AND f.ma20 > f.ma20_5d_ago
  AND f.prior_close > 0 AND f.close > f.prior_close
ORDER BY change_pct DESC NULLS LAST
