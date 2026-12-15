-- 策略回测：每个策略选出来的股票，第二天开盘买入、拿 1/3/5/10/20 个交易日后按收盘卖出的表现。
-- 由 app/services/strategy_backtest.py 填入占位符：
--   __START__     统计起始日（信号日期 >= 这天）
--   __ALL_DAYS__  TRUE = 每天的信号都算；FALSE = 同一只股票连续几天都被选中时只算第一天
--   __COST__      一买一卖的交易成本（从收益里扣）
--
-- 口径：
--   * 第二天一字涨停（全天一个价且高开 4.5% 以上）买不进，不算收益，单独计数；
--   * 大盘 = 同一天全市场能买进的股票按同样买卖方式的平均收益；
--     跑赢大盘 = 毛收益 − 大盘毛收益（两边都扣同样的成本，所以和成本无关）；
--   * 创新高/新低拆成两个：new_high / new_low；
--   * 筹码突破按集中度阈值拆成 chip_breakout@15 / @20 / @25（补算时放宽到 25% 存下来）；
--   * 评分分组：当天至少 5 只时，按评分从高到低分 5 组（1 = 评分最高）。
--   * VCP 另有一种买法 vcp_breakout：选出后 __BO_WINDOW__ 个交易日内，最高价第一次超过临界点
--     （pivot_price）那天买入，价格 = max(开盘价, 临界点)；拿 N 天 = 持有到买入那天起第 N 天收盘。
--     那天一字涨停（全天一个价且高开 4.5% 以上）算买不进；窗口内没突破的单独计数（n_untriggered）。
--     大盘对照用买入前一天的大盘（同样是"第二天开盘买、拿 N 天"）。
WITH scan_idx AS (
  SELECT strategy_key, trade_date,
         dense_rank() OVER (PARTITION BY strategy_key ORDER BY trade_date) AS idx
  FROM backtest_scan_days
),
raw AS (
  SELECT s.strategy_key, s.trade_date, s.thscode, s.score, s.detail_json, i.idx,
         TRY_CAST(json_extract(s.detail_json, '$.pivot_price') AS DOUBLE) AS pivot_px
  FROM backtest_signals s JOIN scan_idx i USING (strategy_key, trade_date)
),
expanded AS (
  SELECT CASE
           WHEN strategy_key = 'new_high_low' AND json_extract_string(detail_json, '$.signal_side') = 'low' THEN 'new_low'
           WHEN strategy_key = 'new_high_low' THEN 'new_high'
           ELSE strategy_key
         END AS variant,
         trade_date, thscode, score, idx, pivot_px
  FROM raw WHERE strategy_key <> 'chip_breakout'
  UNION ALL
  SELECT 'vcp_breakout', trade_date, thscode, score, idx, pivot_px
  FROM raw WHERE strategy_key = 'vcp' AND pivot_px > 0
  UNION ALL
  SELECT 'chip_breakout@' || CAST(t.threshold AS VARCHAR), trade_date, thscode, score, idx, pivot_px
  FROM raw CROSS JOIN (VALUES (15), (20), (25)) t(threshold)
  WHERE strategy_key = 'chip_breakout'
    AND TRY_CAST(json_extract(detail_json, '$.concentration_pct') AS DOUBLE) <= t.threshold
),
flagged AS (
  SELECT *, lag(idx) OVER (PARTITION BY variant, thscode ORDER BY trade_date) AS prev_idx
  FROM expanded
),
sig AS (
  SELECT variant, trade_date, thscode, score, pivot_px FROM flagged
  WHERE trade_date >= DATE '__START__'
    AND (__ALL_DAYS__ OR prev_idx IS NULL OR prev_idx <> idx - 1)
),
px AS (
  SELECT thscode, date, close,
         lead(open, 1) OVER w AS o1, lead(high, 1) OVER w AS h1, lead(low, 1) OVER w AS l1,
         lead(close, 1) OVER w AS c1, lead(close, 3) OVER w AS c3, lead(close, 5) OVER w AS c5,
         lead(close, 10) OVER w AS c10, lead(close, 20) OVER w AS c20
  FROM v_daily_qfq
  WHERE date >= DATE '__START__' - INTERVAL 7 DAY
  WINDOW w AS (PARTITION BY thscode ORDER BY date)
),
px2 AS (
  SELECT *, (l1 >= h1 AND o1 > close * 1.045) AS locked
  FROM px WHERE o1 > 0 AND close > 0
),
horizons AS (SELECT * FROM (VALUES (1), (3), (5), (10), (20)) h(h)),
bars AS (
  SELECT thscode, date, open, high, low, close,
         lag(close) OVER w AS prev_close, row_number() OVER w AS rn
  FROM v_daily_qfq
  WHERE date >= DATE '__START__' - INTERVAL 7 DAY
  WINDOW w AS (PARTITION BY thscode ORDER BY date)
),
bo_first AS (
  SELECT s.variant, s.trade_date, s.thscode, s.score, s.pivot_px, min(b.rn) AS entry_rn
  FROM sig s
  JOIN bars b0 ON b0.thscode = s.thscode AND b0.date = s.trade_date
  LEFT JOIN bars b ON b.thscode = s.thscode AND b.rn BETWEEN b0.rn + 1 AND b0.rn + __BO_WINDOW__
                  AND b.high > s.pivot_px
  WHERE s.variant = 'vcp_breakout'
  GROUP BY ALL
),
bo_rows AS (
  SELECT f.variant, f.trade_date, f.score,
         (e.low >= e.high AND e.open > e.prev_close * 1.045) AS locked,
         greatest(e.open, f.pivot_px) AS o1,
         x1.close AS c1, x3.close AS c3, x5.close AS c5, x10.close AS c10, x20.close AS c20,
         pd.date AS mkt_date, f.entry_rn IS NULL AS untriggered
  FROM bo_first f
  LEFT JOIN bars e ON e.thscode = f.thscode AND e.rn = f.entry_rn
  LEFT JOIN bars pd ON pd.thscode = f.thscode AND pd.rn = f.entry_rn - 1
  LEFT JOIN bars x1 ON x1.thscode = f.thscode AND x1.rn = f.entry_rn
  LEFT JOIN bars x3 ON x3.thscode = f.thscode AND x3.rn = f.entry_rn + 2
  LEFT JOIN bars x5 ON x5.thscode = f.thscode AND x5.rn = f.entry_rn + 4
  LEFT JOIN bars x10 ON x10.thscode = f.thscode AND x10.rn = f.entry_rn + 9
  LEFT JOIN bars x20 ON x20.thscode = f.thscode AND x20.rn = f.entry_rn + 19
),
signal_days AS (
  SELECT trade_date FROM sig WHERE variant <> 'vcp_breakout'
  UNION SELECT mkt_date FROM bo_rows WHERE mkt_date IS NOT NULL
),
mkt AS (
  SELECT p.date, h.h,
         avg(CASE h.h WHEN 1 THEN c1 WHEN 3 THEN c3 WHEN 5 THEN c5 WHEN 10 THEN c10 ELSE c20 END / o1 - 1) AS m
  FROM px2 p CROSS JOIN horizons h
  WHERE NOT p.locked AND p.date IN (SELECT trade_date FROM signal_days)
  GROUP BY 1, 2
),
entries AS (
  SELECT s.variant, s.trade_date, s.score, p.locked, p.o1, p.c1, p.c3, p.c5, p.c10, p.c20,
         s.trade_date AS mkt_date, FALSE AS untriggered
  FROM sig s JOIN px2 p ON p.thscode = s.thscode AND p.date = s.trade_date
  WHERE s.variant <> 'vcp_breakout'
  UNION ALL
  SELECT * FROM bo_rows
),
joined AS (
  SELECT *,
         count(*) OVER (PARTITION BY variant, trade_date) AS day_n,
         ntile(5) OVER (PARTITION BY variant, trade_date ORDER BY score DESC NULLS LAST) AS q
  FROM entries
),
per AS (
  SELECT j.variant, strftime(j.trade_date, '%Y-%m') AS month,
         CASE WHEN j.day_n >= 5 THEN j.q END AS quintile,
         h.h, j.locked, j.untriggered,
         CASE h.h WHEN 1 THEN c1 WHEN 3 THEN c3 WHEN 5 THEN c5 WHEN 10 THEN c10 ELSE c20 END / j.o1 - 1 AS gross,
         m.m
  FROM joined j CROSS JOIN horizons h
  LEFT JOIN mkt m ON m.date = j.mkt_date AND m.h = h.h
)
SELECT variant, h, month, quintile,
       GROUPING(month) AS g_month, GROUPING(quintile) AS g_quintile,
       count(*) FILTER (WHERE locked) AS n_locked,
       count(*) FILTER (WHERE untriggered) AS n_untriggered,
       count(gross) FILTER (WHERE NOT locked) AS n,
       avg(gross - __COST__) FILTER (WHERE NOT locked) AS avg_ret,
       median(gross - __COST__) FILTER (WHERE NOT locked) AS median_ret,
       avg(CASE WHEN gross - __COST__ > 0 THEN 1.0 ELSE 0.0 END) FILTER (WHERE NOT locked AND gross IS NOT NULL) AS win_rate,
       avg(gross - m) FILTER (WHERE NOT locked) AS excess
FROM per
GROUP BY GROUPING SETS ((variant, h), (variant, h, month), (variant, h, quintile))
