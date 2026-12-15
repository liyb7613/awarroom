-- 放量突破: today's turnover far above its own recent baseline, closing up
-- (excludes a volume spike on a down day -- that's distribution/dumping,
-- not a breakout). amount_ma5 deliberately excludes today itself (5
-- PRECEDING..1 PRECEDING) so today's own surge isn't diluting the baseline
-- it's being compared against -- a cleaner "vs prior normal" ratio than
-- get_stock_research_market's own amount_ratio5 (which includes today),
-- appropriate for a threshold check even though the two numbers will read
-- slightly differently for the same stock/day.
WITH price_window AS (
  SELECT
    q.thscode,
    q.date,
    q.close,
    q.amount,
    LAG(q.close) OVER (PARTITION BY q.thscode ORDER BY q.date) AS prior_close,
    AVG(q.amount) OVER (PARTITION BY q.thscode ORDER BY q.date ROWS BETWEEN 5 PRECEDING AND 1 PRECEDING) AS amount_ma5,
    COUNT(q.amount) OVER (PARTITION BY q.thscode ORDER BY q.date ROWS BETWEEN 5 PRECEDING AND 1 PRECEDING) AS amount_obs5
  FROM v_daily_qfq q
  WHERE q.date BETWEEN DATE '__TARGET_DATE__' - INTERVAL '30 days' AND DATE '__TARGET_DATE__'
), signals AS (
  SELECT
    p.thscode,
    s.ticker,
    s.name,
    p.close AS close_price,
    p.amount,
    CASE WHEN p.prior_close > 0 THEN (p.close / p.prior_close - 1) * 100 END AS change_pct,
    CASE WHEN p.amount_ma5 > 0 THEN p.amount / p.amount_ma5 END AS amount_ratio5
  FROM price_window p
  LEFT JOIN v_symbol s ON s.thscode = p.thscode
  WHERE p.date = DATE '__TARGET_DATE__'
    AND p.amount_obs5 >= 5
    AND COALESCE(p.amount, 0) > 0
)
SELECT thscode, ticker, name, close_price, change_pct, amount, amount_ratio5
FROM signals
WHERE amount_ratio5 >= 2.0 AND change_pct > 0
ORDER BY amount_ratio5 DESC
