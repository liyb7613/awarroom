-- Same window logic as trend_breadth_signals.sql (that file stays untouched --
-- 题材主线's own top-10/top-representatives display still reads from it, and this
-- is a separate query for the new_high_low screener strategy, which wants
-- the FULL day's list, not a capped preview). A per-side cap of 200 is a
-- safety valve against a pathological broad-market day, not a display
-- limit -- realistic days are a small fraction of that.
WITH price_window AS (
  SELECT
    q.thscode,
    q.date,
    q.close,
    q.amount,
    LAG(q.close) OVER (PARTITION BY q.thscode ORDER BY q.date) AS prior_close,
    COUNT(q.close) OVER (PARTITION BY q.thscode ORDER BY q.date ROWS BETWEEN 50 PRECEDING AND 1 PRECEDING) AS history_obs_50,
    COUNT(q.close) OVER (PARTITION BY q.thscode ORDER BY q.date ROWS BETWEEN 120 PRECEDING AND 1 PRECEDING) AS history_obs_120,
    COUNT(q.close) OVER (PARTITION BY q.thscode ORDER BY q.date ROWS BETWEEN 250 PRECEDING AND 1 PRECEDING) AS history_obs_250,
    MAX(q.close) OVER (PARTITION BY q.thscode ORDER BY q.date ROWS BETWEEN 50 PRECEDING AND 1 PRECEDING) AS prior_high_50,
    MIN(q.close) OVER (PARTITION BY q.thscode ORDER BY q.date ROWS BETWEEN 50 PRECEDING AND 1 PRECEDING) AS prior_low_50,
    MAX(q.close) OVER (PARTITION BY q.thscode ORDER BY q.date ROWS BETWEEN 120 PRECEDING AND 1 PRECEDING) AS prior_high_120,
    MIN(q.close) OVER (PARTITION BY q.thscode ORDER BY q.date ROWS BETWEEN 120 PRECEDING AND 1 PRECEDING) AS prior_low_120,
    MAX(q.close) OVER (PARTITION BY q.thscode ORDER BY q.date ROWS BETWEEN 250 PRECEDING AND 1 PRECEDING) AS prior_high_250,
    MIN(q.close) OVER (PARTITION BY q.thscode ORDER BY q.date ROWS BETWEEN 250 PRECEDING AND 1 PRECEDING) AS prior_low_250
  FROM v_daily_qfq q
  WHERE q.date BETWEEN DATE '__TARGET_DATE__' - INTERVAL '520 days' AND DATE '__TARGET_DATE__'
), signals AS (
  SELECT
    p.thscode,
    s.ticker,
    s.name,
    p.close AS close_price,
    CASE WHEN p.prior_close > 0 THEN (p.close / p.prior_close - 1) * 100 END AS change_pct,
    p.amount,
    p.history_obs_50 >= 50 AND p.close > p.prior_high_50 AS new_high_50,
    p.history_obs_120 >= 120 AND p.close > p.prior_high_120 AS new_high_120,
    p.history_obs_250 >= 250 AND p.close > p.prior_high_250 AS new_high_250,
    p.history_obs_50 >= 50 AND p.close < p.prior_low_50 AS new_low_50,
    p.history_obs_120 >= 120 AND p.close < p.prior_low_120 AS new_low_120,
    p.history_obs_250 >= 250 AND p.close < p.prior_low_250 AS new_low_250
  FROM price_window p
  LEFT JOIN v_symbol s ON s.thscode = p.thscode
  WHERE p.date = DATE '__TARGET_DATE__' AND COALESCE(p.amount, 0) > 0
), ranked AS (
  SELECT
    *,
    CASE WHEN new_high_50 OR new_high_120 OR new_high_250 THEN 'high' ELSE 'low' END AS signal_side,
    ROW_NUMBER() OVER (
      PARTITION BY CASE WHEN new_high_50 OR new_high_120 OR new_high_250 THEN 'high' ELSE 'low' END
      ORDER BY
        CASE WHEN new_high_250 OR new_low_250 THEN 1 ELSE 0 END DESC,
        CASE WHEN new_high_120 OR new_low_120 THEN 1 ELSE 0 END DESC,
        amount DESC NULLS LAST
    ) AS signal_rank
  FROM signals
  WHERE new_high_50 OR new_high_120 OR new_high_250 OR new_low_50 OR new_low_120 OR new_low_250
)
SELECT
  thscode, ticker, name, signal_side, close_price, change_pct, amount,
  new_high_50, new_high_120, new_high_250,
  new_low_50, new_low_120, new_low_250
FROM ranked
WHERE (signal_side = 'high' AND signal_rank <= 200)
   OR (signal_side = 'low' AND signal_rank <= 200)
ORDER BY signal_side, signal_rank
