-- 缩量回踩确认: the mirror image of VCP's own "base building before a
-- breakout" idea, for AFTER a breakout instead -- a stock in a genuine
-- uptrend, pulling back a moderate amount off its own 10-day high, but
-- still holding above ma20 support, on volume shrunk below BOTH its own
-- 5-day and 20-day average -- weak selling pressure during the pullback,
-- not a breakdown. Flags only the FIRST day this becomes true, same
-- "don't repeat the same signal every day it's still technically valid"
-- reasoning as screener_ma_bullish_turn.
--
-- Confirmed live that the first version of this condition (just ma5>ma20,
-- any pullback depth below 3%, no ma20-trend check) flagged 150-270
-- names/day -- three of the same tightening moves already applied to
-- screener_ma_bullish_turn, applied here too:
--   1. ma5 > ma10 > ma20 (the full order, not just the two-point ma5>ma20
--      check) -- a cleaner, more genuine uptrend structure.
--   2. ma20 itself must be trending up (vs. 5 sessions ago) -- same
--      "today's snapshot order isn't the same as an actual rising trend"
--      reasoning.
--   3. the pullback itself is now bounded on BOTH sides: at least 3% off
--      the 10-day high (still meaningfully retracing) but no more than
--      10% off it -- deeper than that reads as an already-broken move,
--      not a healthy shallow pullback.
WITH price_window AS (
  SELECT
    q.thscode,
    q.date,
    q.close,
    q.amount,
    LAG(q.close) OVER (PARTITION BY q.thscode ORDER BY q.date) AS prior_close,
    MAX(q.close) OVER (PARTITION BY q.thscode ORDER BY q.date ROWS BETWEEN 10 PRECEDING AND 1 PRECEDING) AS high_10d,
    AVG(q.close) OVER (PARTITION BY q.thscode ORDER BY q.date ROWS BETWEEN 4 PRECEDING AND CURRENT ROW) AS ma5,
    AVG(q.close) OVER (PARTITION BY q.thscode ORDER BY q.date ROWS BETWEEN 9 PRECEDING AND CURRENT ROW) AS ma10,
    AVG(q.close) OVER (PARTITION BY q.thscode ORDER BY q.date ROWS BETWEEN 19 PRECEDING AND CURRENT ROW) AS ma20,
    AVG(q.amount) OVER (PARTITION BY q.thscode ORDER BY q.date ROWS BETWEEN 4 PRECEDING AND CURRENT ROW) AS amount_ma5,
    AVG(q.amount) OVER (PARTITION BY q.thscode ORDER BY q.date ROWS BETWEEN 19 PRECEDING AND CURRENT ROW) AS amount_ma20,
    COUNT(q.close) OVER (PARTITION BY q.thscode ORDER BY q.date ROWS BETWEEN 19 PRECEDING AND CURRENT ROW) AS obs20
  FROM v_daily_qfq q
  WHERE q.date BETWEEN DATE '__TARGET_DATE__' - INTERVAL '45 days' AND DATE '__TARGET_DATE__'
), flags AS (
  SELECT
    *,
    (
      obs20 >= 20
      AND ma5 > ma10 AND ma10 > ma20
      AND close > ma20
      AND high_10d IS NOT NULL
      AND close < high_10d * 0.97
      AND close > high_10d * 0.90
      AND amount < amount_ma5
      AND amount < amount_ma20
    ) AS is_pullback,
    LAG(ma20, 5) OVER (PARTITION BY thscode ORDER BY date) AS ma20_5d_ago
  FROM price_window
), flagged AS (
  SELECT
    *,
    LAG(is_pullback) OVER (PARTITION BY thscode ORDER BY date) AS was_pullback_yesterday
  FROM flags
)
SELECT
  f.thscode, s.ticker, s.name, f.close AS close_price,
  CASE WHEN f.prior_close > 0 THEN (f.close / f.prior_close - 1) * 100 END AS change_pct,
  f.high_10d,
  CASE WHEN f.high_10d > 0 THEN (f.close / f.high_10d - 1) * 100 END AS pullback_pct
FROM flagged f
JOIN v_symbol s ON s.thscode = f.thscode
WHERE f.date = DATE '__TARGET_DATE__'
  AND f.is_pullback
  AND NOT COALESCE(f.was_pullback_yesterday, FALSE)
  AND f.ma20_5d_ago IS NOT NULL AND f.ma20 > f.ma20_5d_ago
  AND NOT s.is_st
ORDER BY pullback_pct ASC
