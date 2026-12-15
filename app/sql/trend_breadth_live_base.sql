-- Per-stock historical basis for intraday (live) trend breadth: the same
-- prior-high/low/MA windows used by trend_breadth_signals.sql, but evaluated
-- INCLUSIVE of each stock's latest available row (<= __AS_OF_DATE__, normally
-- the last completed trading day) instead of excluding it. The caller joins
-- this against a live snapshot price to approximate "today" before today's
-- own daily bar exists locally.
WITH price_window AS (
  SELECT
    thscode,
    date,
    close,
    ROW_NUMBER() OVER (PARTITION BY thscode ORDER BY date DESC) AS rn,
    COUNT(close) OVER (PARTITION BY thscode ORDER BY date ROWS BETWEEN 19 PRECEDING AND CURRENT ROW) AS obs_20,
    COUNT(close) OVER (PARTITION BY thscode ORDER BY date ROWS BETWEEN 49 PRECEDING AND CURRENT ROW) AS obs_50,
    COUNT(close) OVER (PARTITION BY thscode ORDER BY date ROWS BETWEEN 119 PRECEDING AND CURRENT ROW) AS obs_120,
    COUNT(close) OVER (PARTITION BY thscode ORDER BY date ROWS BETWEEN 49 PRECEDING AND CURRENT ROW) AS history_obs_50,
    COUNT(close) OVER (PARTITION BY thscode ORDER BY date ROWS BETWEEN 119 PRECEDING AND CURRENT ROW) AS history_obs_120,
    COUNT(close) OVER (PARTITION BY thscode ORDER BY date ROWS BETWEEN 249 PRECEDING AND CURRENT ROW) AS history_obs_250,
    AVG(close) OVER (PARTITION BY thscode ORDER BY date ROWS BETWEEN 19 PRECEDING AND CURRENT ROW) AS ma_20,
    AVG(close) OVER (PARTITION BY thscode ORDER BY date ROWS BETWEEN 49 PRECEDING AND CURRENT ROW) AS ma_50,
    AVG(close) OVER (PARTITION BY thscode ORDER BY date ROWS BETWEEN 119 PRECEDING AND CURRENT ROW) AS ma_120,
    MAX(close) OVER (PARTITION BY thscode ORDER BY date ROWS BETWEEN 49 PRECEDING AND CURRENT ROW) AS prior_high_50,
    MIN(close) OVER (PARTITION BY thscode ORDER BY date ROWS BETWEEN 49 PRECEDING AND CURRENT ROW) AS prior_low_50,
    MAX(close) OVER (PARTITION BY thscode ORDER BY date ROWS BETWEEN 119 PRECEDING AND CURRENT ROW) AS prior_high_120,
    MIN(close) OVER (PARTITION BY thscode ORDER BY date ROWS BETWEEN 119 PRECEDING AND CURRENT ROW) AS prior_low_120,
    MAX(close) OVER (PARTITION BY thscode ORDER BY date ROWS BETWEEN 249 PRECEDING AND CURRENT ROW) AS prior_high_250,
    MIN(close) OVER (PARTITION BY thscode ORDER BY date ROWS BETWEEN 249 PRECEDING AND CURRENT ROW) AS prior_low_250
  FROM v_daily_qfq
  WHERE date <= DATE '__TARGET_DATE__' AND date > DATE '__TARGET_DATE__' - INTERVAL '520 days'
), turnover_daily AS (
  SELECT date, SUM(COALESCE(amount, 0)) AS turnover
  FROM v_daily
  WHERE date <= DATE '__TARGET_DATE__' AND date > DATE '__TARGET_DATE__' - INTERVAL '40 days'
  GROUP BY date
), turnover_window AS (
  SELECT
    date,
    AVG(turnover) OVER (ORDER BY date ROWS BETWEEN 19 PRECEDING AND CURRENT ROW) AS turnover_ma20,
    COUNT(turnover) OVER (ORDER BY date ROWS BETWEEN 19 PRECEDING AND CURRENT ROW) AS turnover_obs20
  FROM turnover_daily
)
SELECT
  p.thscode, s.ticker, s.name,
  p.close AS base_close,
  p.history_obs_50, p.history_obs_120, p.history_obs_250,
  p.obs_20, p.obs_50, p.obs_120,
  p.ma_20, p.ma_50, p.ma_120,
  p.prior_high_50, p.prior_low_50,
  p.prior_high_120, p.prior_low_120,
  p.prior_high_250, p.prior_low_250,
  CASE WHEN t.turnover_obs20 >= 20 THEN t.turnover_ma20 END AS turnover_ma20
FROM price_window p
LEFT JOIN v_symbol s ON s.thscode = p.thscode
LEFT JOIN turnover_window t ON t.date = p.date
WHERE p.rn = 1
