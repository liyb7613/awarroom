// 9类关键价位 — auto-computed, non-interactive reference price lines for the
// K-line chart (see chart-core.js's drawStockChart, which calls
// computeKeyLevels and draws each result via candles.createPriceLine, the
// same primitive the position-cost line already uses). Every category here
// is a pure function of already-loaded daily bars — no backend involved,
// same "指标算在浏览器里" convention this app already uses for EMA/MACD.

const LOOKBACK_DAYS = 250;
const SWING_WINDOW = 5;
const CLUSTER_TOLERANCE = 0.015;

function recentRows(rows) {
  return rows.length > LOOKBACK_DAYS ? rows.slice(rows.length - LOOKBACK_DAYS) : rows;
}

// A bar is a swing high/low when its high/low is the extreme within a
// symmetric ±SWING_WINDOW window — shared by support/resistance, previous
// high/low, and Fibonacci so they all agree on what counts as a "swing".
function findSwingPoints(rows) {
  const highs = [];
  const lows = [];
  for (let i = SWING_WINDOW; i < rows.length - SWING_WINDOW; i += 1) {
    const windowRows = rows.slice(i - SWING_WINDOW, i + SWING_WINDOW + 1);
    const high = Number(rows[i].high);
    const low = Number(rows[i].low);
    if (windowRows.every((row) => Number(row.high) <= high)) highs.push({ index: i, price: high });
    if (windowRows.every((row) => Number(row.low) >= low)) lows.push({ index: i, price: low });
  }
  return { highs, lows };
}

// Groups nearby swing points into one level (repeated touches near the same
// price is what makes a support/resistance level meaningful, not one lone bar).
function clusterLevels(points) {
  const sorted = [...points].sort((a, b) => a.price - b.price);
  const clusters = [];
  sorted.forEach((point) => {
    const last = clusters[clusters.length - 1];
    if (last && Math.abs(point.price - last.price) / last.price <= CLUSTER_TOLERANCE) {
      last.prices.push(point.price);
      last.count += 1;
      last.price = last.prices.reduce((sum, value) => sum + value, 0) / last.prices.length;
    } else {
      clusters.push({ price: point.price, count: 1, prices: [point.price] });
    }
  });
  return clusters;
}

function nearest(items, currentPrice, limit) {
  return [...items]
    .sort((a, b) => Math.abs(a.price - currentPrice) - Math.abs(b.price - currentPrice))
    .slice(0, limit);
}

function emaSeries(values, period) {
  const alpha = 2 / (period + 1);
  let current = values[0];
  return values.map((value, index) => {
    current = index === 0 ? value : value * alpha + current * (1 - alpha);
    return current;
  });
}

function smaSeries(values, period) {
  return values.map((_, index) => {
    if (index < period - 1) return NaN;
    let sum = 0;
    for (let i = index - period + 1; i <= index; i += 1) sum += values[i];
    return sum / period;
  });
}

function trueRanges(rows) {
  return rows.map((row, index) => {
    const high = Number(row.high);
    const low = Number(row.low);
    const prevClose = index > 0 ? Number(rows[index - 1].close) : Number(row.close);
    return Math.max(high - low, Math.abs(high - prevClose), Math.abs(low - prevClose));
  });
}

function atrSeries(rows, period) {
  return smaSeries(trueRanges(rows), period);
}

function supportResistance(rows, currentPrice) {
  const { highs, lows } = findSwingPoints(rows);
  const resistance = clusterLevels(highs).filter((c) => c.price > currentPrice);
  const support = clusterLevels(lows).filter((c) => c.price < currentPrice);
  return [
    ...nearest(resistance, currentPrice, 3).map((c) => ({ price: c.price, label: `压力(${c.count})` })),
    ...nearest(support, currentPrice, 3).map((c) => ({ price: c.price, label: `支撑(${c.count})` })),
  ];
}

function volumeProfile(rows) {
  const highs = rows.map((row) => Number(row.high));
  const lows = rows.map((row) => Number(row.low));
  const maxPrice = Math.max(...highs);
  const minPrice = Math.min(...lows);
  if (!(maxPrice > minPrice)) return [];
  const bucketCount = 45;
  const bucketSize = (maxPrice - minPrice) / bucketCount;
  const buckets = new Array(bucketCount).fill(0);
  rows.forEach((row) => {
    const low = Number(row.low);
    const high = Number(row.high);
    const amount = Number(row.amount || 0);
    if (!(high > low) || !amount) return;
    const startBucket = Math.max(0, Math.floor((low - minPrice) / bucketSize));
    const endBucket = Math.min(bucketCount - 1, Math.floor((high - minPrice) / bucketSize));
    const span = endBucket - startBucket + 1;
    for (let bucket = startBucket; bucket <= endBucket; bucket += 1) buckets[bucket] += amount / span;
  });
  return buckets
    .map((value, index) => ({ value, index }))
    .sort((a, b) => b.value - a.value)
    .slice(0, 2)
    .map(({ index }) => ({ price: minPrice + bucketSize * (index + 0.5), label: "成交密集区" }));
}

function pivotPoints(rows) {
  const last = rows[rows.length - 1];
  const high = Number(last.high);
  const low = Number(last.low);
  const close = Number(last.close);
  const pp = (high + low + close) / 3;
  return [
    { price: pp + (high - low), label: "R2" },
    { price: 2 * pp - low, label: "R1" },
    { price: pp, label: "PP" },
    { price: 2 * pp - high, label: "S1" },
    { price: pp - (high - low), label: "S2" },
  ];
}

function previousHighLow(rows) {
  const { highs, lows } = findSwingPoints(rows);
  const lastHigh = highs[highs.length - 1];
  const lastLow = lows[lows.length - 1];
  const result = [];
  if (lastHigh) result.push({ price: lastHigh.price, label: "前高" });
  if (lastLow) result.push({ price: lastLow.price, label: "前低" });
  return result;
}

function keltnerChannel(rows) {
  if (rows.length < 21) return [];
  const closes = rows.map((row) => Number(row.close));
  const mid = emaSeries(closes, 20).at(-1);
  const band = atrSeries(rows, 20).at(-1) * 2;
  if (!Number.isFinite(mid) || !Number.isFinite(band)) return [];
  return [
    { price: mid + band, label: "Keltner上轨" },
    { price: mid, label: "Keltner中轨" },
    { price: mid - band, label: "Keltner下轨" },
  ];
}

// Same shape as Keltner but centered on a simple (not exponential) moving
// average, so the two categories don't just draw the same three lines twice.
function atrChannel(rows) {
  if (rows.length < 21) return [];
  const closes = rows.map((row) => Number(row.close));
  const mid = smaSeries(closes, 20).at(-1);
  const band = atrSeries(rows, 20).at(-1) * 2;
  if (!Number.isFinite(mid) || !Number.isFinite(band)) return [];
  return [
    { price: mid + band, label: "ATR上轨" },
    { price: mid, label: "ATR中轨" },
    { price: mid - band, label: "ATR下轨" },
  ];
}

function gapLevels(rows) {
  const gaps = [];
  for (let i = 1; i < rows.length; i += 1) {
    const prevHigh = Number(rows[i - 1].high);
    const prevLow = Number(rows[i - 1].low);
    const high = Number(rows[i].high);
    const low = Number(rows[i].low);
    if (low > prevHigh * 1.001) gaps.push({ lower: prevHigh, upper: low, index: i });
    else if (high < prevLow * 0.999) gaps.push({ lower: high, upper: prevLow, index: i });
  }
  const unfilled = gaps.filter((gap) => {
    for (let j = gap.index + 1; j < rows.length; j += 1) {
      const high = Number(rows[j].high);
      const low = Number(rows[j].low);
      if (high >= gap.lower && low <= gap.upper) return false; // a later bar traded back through it
    }
    return true;
  });
  return unfilled.map((gap) => ({ price: (gap.lower + gap.upper) / 2, label: "缺口" }));
}

function fibonacciLevels(rows) {
  const { highs, lows } = findSwingPoints(rows);
  const lastHigh = highs[highs.length - 1];
  const lastLow = lows[lows.length - 1];
  if (!lastHigh || !lastLow) return [];
  const swingHigh = Math.max(lastHigh.price, lastLow.price);
  const swingLow = Math.min(lastHigh.price, lastLow.price);
  const range = swingHigh - swingLow;
  if (!(range > 0)) return [];
  return [0.236, 0.382, 0.5, 0.618, 0.786].map((ratio) => ({
    price: swingHigh - range * ratio,
    label: `Fib ${(ratio * 100).toFixed(1)}%`,
  }));
}

function roundNumberLevels(currentPrice) {
  if (!(currentPrice > 0)) return [];
  const step = currentPrice < 10 ? 0.5 : currentPrice < 50 ? 1 : currentPrice < 200 ? 5 : 10;
  const base = Math.floor(currentPrice / step) * step;
  const candidates = [base - step, base, base + step, base + step * 2].filter((price) => price > 0);
  return nearest(candidates.map((price) => ({ price })), currentPrice, 3)
    .map(({ price }) => ({ price: Number(price.toFixed(2)), label: "整数关口" }));
}

const CATEGORY_DEFS = {
  support_resistance: { color: "#ef5b69", compute: (rows, price) => supportResistance(rows, price) },
  volume_profile: { color: "#f8b84e", compute: (rows) => volumeProfile(rows) },
  pivot: { color: "#3bc6e8", compute: (rows) => pivotPoints(rows) },
  prev_high_low: { color: "#a78bfa", compute: (rows) => previousHighLow(rows) },
  keltner: { color: "#36b37e", compute: (rows) => keltnerChannel(rows) },
  atr_channel: { color: "#e6a5c4", compute: (rows) => atrChannel(rows) },
  gap: { color: "#8ea0b8", compute: (rows) => gapLevels(rows) },
  fibonacci: { color: "#f5b84b", compute: (rows) => fibonacciLevels(rows) },
  round_number: { color: "#7aa2f7", compute: (rows, price) => roundNumberLevels(price) },
};

export const KEY_LEVEL_CATEGORIES = [
  { key: "support_resistance", label: "压力支撑" },
  { key: "volume_profile", label: "成交密集区" },
  { key: "pivot", label: "枢轴点" },
  { key: "prev_high_low", label: "前高前低" },
  { key: "keltner", label: "Keltner通道" },
  { key: "atr_channel", label: "ATR波动通道" },
  { key: "gap", label: "缺口位" },
  { key: "fibonacci", label: "斐波那契" },
  { key: "round_number", label: "整数关口" },
];

// activeCategories: array of CATEGORY_DEFS keys currently toggled on.
// allRows: root._allRows — always the raw daily bars, independent of the
// day/week period toggle, so key levels don't shift depending on which
// candle period you happen to be looking at.
export function computeKeyLevels(allRows, activeCategories) {
  if (!allRows || !allRows.length || !activeCategories || !activeCategories.length) return [];
  const rows = recentRows(allRows);
  const currentPrice = Number(rows[rows.length - 1].close);
  if (!(currentPrice > 0)) return [];
  const lines = [];
  activeCategories.forEach((key) => {
    const def = CATEGORY_DEFS[key];
    if (!def) return;
    (def.compute(rows, currentPrice) || []).forEach((level) => {
      if (!Number.isFinite(level.price) || level.price <= 0) return;
      lines.push({ price: level.price, label: level.label, color: def.color });
    });
  });
  return lines;
}
