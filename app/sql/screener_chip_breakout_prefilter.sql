-- 筹码密集后放量突破 的预筛（见 screener_strategies.scan_chip_breakout）：
-- 先用便宜的条件挑出今天放量（≥ 前 5 日均额 1.5 倍）且上涨 ≥ 3% 的股票，
-- 只对这些股票算筹码分布，不然全市场每只都要推演 250 天筹码。
-- 写法同 screener_volume_surge.sql（前 5 日均额不含今天），另外排除 ST 股。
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
    -- 排除 ST 股（同 screener_relative_strength.sql / screener_volume_shrink_pullback.sql）
    AND NOT COALESCE(s.is_st, FALSE)
)
SELECT thscode, ticker, name, close_price, change_pct, amount, amount_ratio5
FROM signals
WHERE amount_ratio5 >= 1.5 AND change_pct >= 3
ORDER BY amount_ratio5 DESC
