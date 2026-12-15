WITH price_window AS (
  SELECT
    thscode,
    date,
    close,
    amount,
    COUNT(close) OVER (PARTITION BY thscode ORDER BY date ROWS BETWEEN 19 PRECEDING AND CURRENT ROW) AS obs_20,
    COUNT(close) OVER (PARTITION BY thscode ORDER BY date ROWS BETWEEN 49 PRECEDING AND CURRENT ROW) AS obs_50,
    COUNT(close) OVER (PARTITION BY thscode ORDER BY date ROWS BETWEEN 119 PRECEDING AND CURRENT ROW) AS obs_120,
    COUNT(close) OVER (PARTITION BY thscode ORDER BY date ROWS BETWEEN 50 PRECEDING AND 1 PRECEDING) AS history_obs_50,
    COUNT(close) OVER (PARTITION BY thscode ORDER BY date ROWS BETWEEN 120 PRECEDING AND 1 PRECEDING) AS history_obs_120,
    COUNT(close) OVER (PARTITION BY thscode ORDER BY date ROWS BETWEEN 250 PRECEDING AND 1 PRECEDING) AS history_obs_250,
    AVG(close) OVER (PARTITION BY thscode ORDER BY date ROWS BETWEEN 19 PRECEDING AND CURRENT ROW) AS ma_20,
    AVG(close) OVER (PARTITION BY thscode ORDER BY date ROWS BETWEEN 49 PRECEDING AND CURRENT ROW) AS ma_50,
    AVG(close) OVER (PARTITION BY thscode ORDER BY date ROWS BETWEEN 119 PRECEDING AND CURRENT ROW) AS ma_120,
    MAX(close) OVER (PARTITION BY thscode ORDER BY date ROWS BETWEEN 50 PRECEDING AND 1 PRECEDING) AS prior_high_50,
    MIN(close) OVER (PARTITION BY thscode ORDER BY date ROWS BETWEEN 50 PRECEDING AND 1 PRECEDING) AS prior_low_50,
    MAX(close) OVER (PARTITION BY thscode ORDER BY date ROWS BETWEEN 120 PRECEDING AND 1 PRECEDING) AS prior_high_120,
    MIN(close) OVER (PARTITION BY thscode ORDER BY date ROWS BETWEEN 120 PRECEDING AND 1 PRECEDING) AS prior_low_120,
    MAX(close) OVER (PARTITION BY thscode ORDER BY date ROWS BETWEEN 250 PRECEDING AND 1 PRECEDING) AS prior_high_250,
    MIN(close) OVER (PARTITION BY thscode ORDER BY date ROWS BETWEEN 250 PRECEDING AND 1 PRECEDING) AS prior_low_250
  FROM v_daily_qfq
  WHERE date BETWEEN DATE '__TARGET_DATE__' - INTERVAL '520 days' AND DATE '__TARGET_DATE__'
), target_dates AS (
  SELECT date
  FROM (SELECT DISTINCT date FROM price_window WHERE date <= DATE '__TARGET_DATE__')
  ORDER BY date DESC
  LIMIT 2
), daily_turnover AS (
  SELECT date, SUM(COALESCE(amount, 0)) AS turnover
  FROM v_daily
  WHERE date BETWEEN DATE '__TARGET_DATE__' - INTERVAL '80 days' AND DATE '__TARGET_DATE__'
  GROUP BY date
), turnover_window AS (
  SELECT
    date,
    turnover,
    AVG(turnover) OVER (ORDER BY date ROWS BETWEEN 20 PRECEDING AND 1 PRECEDING) AS turnover_ma20,
    COUNT(turnover) OVER (ORDER BY date ROWS BETWEEN 20 PRECEDING AND 1 PRECEDING) AS turnover_obs20
  FROM daily_turnover
)
SELECT
  CAST(p.date AS VARCHAR) AS trade_date,
  COUNT(*) FILTER (WHERE COALESCE(p.amount, 0) > 0) AS traded_count,
  COUNT(*) FILTER (WHERE COALESCE(p.amount, 0) > 0 AND p.history_obs_50 >= 50) AS eligible_50,
  COUNT(*) FILTER (WHERE COALESCE(p.amount, 0) > 0 AND p.history_obs_50 >= 50 AND p.close > p.prior_high_50) AS new_high_50,
  COUNT(*) FILTER (WHERE COALESCE(p.amount, 0) > 0 AND p.history_obs_50 >= 50 AND p.close < p.prior_low_50) AS new_low_50,
  COUNT(*) FILTER (WHERE COALESCE(p.amount, 0) > 0 AND p.history_obs_120 >= 120) AS eligible_120,
  COUNT(*) FILTER (WHERE COALESCE(p.amount, 0) > 0 AND p.history_obs_120 >= 120 AND p.close > p.prior_high_120) AS new_high_120,
  COUNT(*) FILTER (WHERE COALESCE(p.amount, 0) > 0 AND p.history_obs_120 >= 120 AND p.close < p.prior_low_120) AS new_low_120,
  COUNT(*) FILTER (WHERE COALESCE(p.amount, 0) > 0 AND p.history_obs_250 >= 250) AS eligible_250,
  COUNT(*) FILTER (WHERE COALESCE(p.amount, 0) > 0 AND p.history_obs_250 >= 250 AND p.close > p.prior_high_250) AS new_high_250,
  COUNT(*) FILTER (WHERE COALESCE(p.amount, 0) > 0 AND p.history_obs_250 >= 250 AND p.close < p.prior_low_250) AS new_low_250,
  COUNT(*) FILTER (WHERE COALESCE(p.amount, 0) > 0 AND p.obs_20 >= 20) AS eligible_ma20,
  COUNT(*) FILTER (WHERE COALESCE(p.amount, 0) > 0 AND p.obs_20 >= 20 AND p.close > p.ma_20) AS above_ma20,
  COUNT(*) FILTER (WHERE COALESCE(p.amount, 0) > 0 AND p.obs_50 >= 50) AS eligible_ma50,
  COUNT(*) FILTER (WHERE COALESCE(p.amount, 0) > 0 AND p.obs_50 >= 50 AND p.close > p.ma_50) AS above_ma50,
  COUNT(*) FILTER (WHERE COALESCE(p.amount, 0) > 0 AND p.obs_120 >= 120) AS eligible_ma120,
  COUNT(*) FILTER (WHERE COALESCE(p.amount, 0) > 0 AND p.obs_120 >= 120 AND p.close > p.ma_120) AS above_ma120,
  MAX(t.turnover) AS turnover,
  MAX(CASE WHEN t.turnover_obs20 >= 20 THEN t.turnover_ma20 END) AS turnover_ma20
FROM price_window p
JOIN target_dates d ON d.date = p.date
LEFT JOIN turnover_window t ON t.date = p.date
GROUP BY p.date
ORDER BY p.date DESC
