// 筹码分布（成本分布），和同花顺/通达信同一套思路：
//
// 从窗口第一天开始逐日推演：
//   1. 之前所有价位上的筹码按当天换手率减少：chips *= (1 - 换手率)；
//   2. 当天成交按三角形分布摊到 [最低价, 最高价]，越靠近当天均价分得越多，
//      总量 = 换手率（以流通股本为 1）。
// 换手率 = 成交量 ÷ 流通股本。同花顺接口拿不到股本，流通股本由后端用
// 市净率 × 净资产 ÷ 收盘价 估算（/quote/{ticker}/chip-basis）。
//
// 纯计算，不碰 DOM，方便用 node --test 测（tests/js/chip-distribution.test.mjs）。

const DEFAULT_BINS = 160;
const DEFAULT_LOOKBACK = 400;

// 当天均价：成交额 ÷ 成交量。K 线用的是前复权价格，成交额却是原始金额，
// 除权以前的日子算出来的均价会落在当天复权后的价格区间外面——这时退回用
// (高+低+收)/3，保证分布的峰在当天区间里。
export function dayAveragePrice(row) {
  const high = Number(row.high);
  const low = Number(row.low);
  const volume = Number(row.volume);
  const amount = Number(row.amount);
  const raw = volume > 0 && amount > 0 ? amount / volume : NaN;
  if (Number.isFinite(raw) && raw >= low && raw <= high) return raw;
  return (high + low + Number(row.close)) / 3;
}

// 把累计比例 fraction（0~1）换算成价格：在落进去的那个价位格子里线性插值。
function priceAtFraction(prices, weights, total, step, fraction) {
  const target = total * fraction;
  let cumulative = 0;
  for (let index = 0; index < prices.length; index += 1) {
    const next = cumulative + weights[index];
    if (next >= target && weights[index] > 0) {
      const within = (target - cumulative) / weights[index];
      return prices[index] - step / 2 + within * step;
    }
    cumulative = next;
  }
  return prices[prices.length - 1];
}

/**
 * rows：按日期升序的日线（trade_date/open/high/low/close/volume/amount）。
 * endIndex：算到哪一天（含）。shares：流通股本（股）。
 * 返回 { prices, weights, step, close, date, stats } 或 null（数据不够）。
 */
export function computeChipDistribution(rows, endIndex, shares, { bins = DEFAULT_BINS, lookback = DEFAULT_LOOKBACK } = {}) {
  if (!Array.isArray(rows) || !rows.length || !(shares > 0)) return null;
  const end = Math.min(Math.max(endIndex, 0), rows.length - 1);
  const start = Math.max(0, end - lookback + 1);
  let minPrice = Infinity;
  let maxPrice = -Infinity;
  for (let index = start; index <= end; index += 1) {
    const low = Number(rows[index].low);
    const high = Number(rows[index].high);
    if (Number.isFinite(low) && low < minPrice) minPrice = low;
    if (Number.isFinite(high) && high > maxPrice) maxPrice = high;
  }
  if (!Number.isFinite(minPrice) || !Number.isFinite(maxPrice)) return null;
  if (maxPrice <= minPrice) maxPrice = minPrice + 0.01;
  const step = (maxPrice - minPrice) / bins;
  const prices = Array.from({ length: bins }, (_, index) => minPrice + step * (index + 0.5));
  const weights = new Float64Array(bins);
  const binOf = (price) => Math.min(bins - 1, Math.max(0, Math.floor((price - minPrice) / step)));

  for (let index = start; index <= end; index += 1) {
    const row = rows[index];
    const low = Number(row.low);
    const high = Number(row.high);
    const volume = Number(row.volume);
    if (!Number.isFinite(low) || !Number.isFinite(high) || !(volume > 0)) continue;
    // 第一天没有更早的筹码，当作全部筹码都在这一天换手。
    const turnover = index === start ? 1 : Math.min(1, volume / shares);
    for (let bin = 0; bin < bins; bin += 1) weights[bin] *= 1 - turnover;

    const from = binOf(low);
    const to = binOf(high);
    if (from === to) { weights[from] += turnover; continue; }
    const average = dayAveragePrice(row);
    const shape = [];
    let shapeTotal = 0;
    for (let bin = from; bin <= to; bin += 1) {
      const price = Math.min(Math.max(prices[bin], low), high);
      let value;
      if (price <= average) value = average > low ? (price - low) / (average - low) : 1;
      else value = high > average ? (high - price) / (high - average) : 1;
      value = Math.max(value, 0.02); // 区间两头也留一点，避免整天成交只落在一个格子
      shape.push(value);
      shapeTotal += value;
    }
    shape.forEach((value, offset) => { weights[from + offset] += turnover * value / shapeTotal; });
  }

  let total = 0;
  let profitable = 0;
  let weightedCost = 0;
  const close = Number(rows[end].close);
  for (let bin = 0; bin < bins; bin += 1) {
    total += weights[bin];
    weightedCost += weights[bin] * prices[bin];
    if (prices[bin] <= close) profitable += weights[bin];
  }
  if (!(total > 0)) return null;
  const range = (fraction) => {
    const lowPrice = priceAtFraction(prices, weights, total, step, (1 - fraction) / 2);
    const highPrice = priceAtFraction(prices, weights, total, step, 1 - (1 - fraction) / 2);
    return { low: lowPrice, high: highPrice, concentration: (highPrice - lowPrice) / (highPrice + lowPrice) };
  };
  return {
    prices,
    weights: Array.from(weights, (value) => value / total),
    step,
    close,
    date: String(rows[end].trade_date),
    stats: {
      profitRatio: profitable / total,
      averageCost: weightedCost / total,
      range90: range(0.9),
      range70: range(0.7),
    },
  };
}
