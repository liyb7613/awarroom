// A 股习惯的指标定义，格式和 Quant Terminal 指标库（vendor/quant-terminal/indicators.js）
// 完全一样：{ id, name, overlay, inputs, outputs, calc(bars, params, ta) }，
// 所以同一个通用画图程序（indicator-renderer.js）就能画。
//
// 公式按同花顺/通达信的写法，而不是 TradingView 的：
// - MACD 柱子 = 2×(DIF−DEA)；EMA 从第一根收盘价起算（和看盘页原来的算法一致）。
// - BOLL 用样本标准差（除以 N−1），通达信 STD 就是这样；TradingView 用总体标准差。
// - KDJ 的 K、D 初值取 50（同花顺习惯），平滑用通达信 SMA(X,N,1)。
// - RSI 用通达信 SMA(X,N,1) 平滑，三条线 6/12/24。
// - WR 是 0~100 的正数（通达信习惯），TradingView 的 %R 是 −100~0。

const UP = "#ef5350";
const DOWN = "#26a69a";
const N = NaN;
const isNum = (value) => typeof value === "number" && Number.isFinite(value);

// ---------- 通达信函数 ----------
function emaFromFirst(values, period) {
  const alpha = 2 / (period + 1);
  let current = N;
  return values.map((value) => {
    if (!isNum(value)) return current;
    current = isNum(current) ? (value * alpha) + (current * (1 - alpha)) : value;
    return current;
  });
}

// MA(X,N)：简单移动平均，前 N−1 根没有值。
export function ma(values, period) {
  const out = new Array(values.length).fill(N);
  let sum = 0;
  let count = 0;
  for (let i = 0; i < values.length; i += 1) {
    if (isNum(values[i])) { sum += values[i]; count += 1; }
    if (i >= period && isNum(values[i - period])) { sum -= values[i - period]; count -= 1; }
    if (i >= period - 1 && count === period) out[i] = sum / period;
  }
  return out;
}

// SMA(X,N,M)：Y = (M×X + (N−M)×Y') / N。seed 不给时用第一个有效值起算。
export function tdxSma(values, period, weight = 1, seed = null) {
  let current = N;
  return values.map((value) => {
    if (!isNum(value)) return current;
    if (!isNum(current)) current = seed === null ? value : ((weight * value) + ((period - weight) * seed)) / period;
    else current = ((weight * value) + ((period - weight) * current)) / period;
    return current;
  });
}

// STD(X,N)：样本标准差（除以 N−1）。
export function sampleStd(values, period) {
  const means = ma(values, period);
  return values.map((_, i) => {
    if (!isNum(means[i]) || period < 2) return N;
    let sq = 0;
    for (let k = i - period + 1; k <= i; k += 1) sq += (values[k] - means[i]) ** 2;
    return Math.sqrt(sq / (period - 1));
  });
}

function rollingSum(values, period) {
  const out = new Array(values.length).fill(N);
  let sum = 0;
  let count = 0;
  for (let i = 0; i < values.length; i += 1) {
    if (isNum(values[i])) { sum += values[i]; count += 1; }
    if (i >= period && isNum(values[i - period])) { sum -= values[i - period]; count -= 1; }
    if (i >= period - 1 && count === period) out[i] = sum;
  }
  return out;
}

function highest(values, period) {
  return values.map((_, i) => (i < period - 1 ? N : Math.max(...values.slice(i - period + 1, i + 1))));
}

function lowest(values, period) {
  return values.map((_, i) => (i < period - 1 ? N : Math.min(...values.slice(i - period + 1, i + 1))));
}

function ref(values, shift) {
  return values.map((_, i) => (i - shift >= 0 ? values[i - shift] : N));
}

const field = (bars, key) => bars.map((bar) => bar[key]);
const int = (key, label, value, min = 1) => ({ key, label, type: "int", default: value, min });
const line = (key, label, color, digits = 2) => ({ key, label, kind: "line", color, digits });

export const CN_INDICATORS = [
  {
    id: "cn_ma",
    name: "均线 MA",
    shortName: "MA",
    group: "A股常用",
    overlay: true,
    inputs: [int("n1", "均线1", 5), int("n2", "均线2", 10), int("n3", "均线3", 20), int("n4", "均线4", 60)],
    outputs: [line("ma1", "MA1", "#f5b84b"), line("ma2", "MA2", "#3bc6e8"), line("ma3", "MA3", "#a78bfa"), line("ma4", "MA4", "#ec4899")],
    labels: (p) => ({ ma1: `MA${p.n1}`, ma2: `MA${p.n2}`, ma3: `MA${p.n3}`, ma4: `MA${p.n4}` }),
    calc: (bars, p) => {
      const close = field(bars, "close");
      return { ma1: ma(close, p.n1), ma2: ma(close, p.n2), ma3: ma(close, p.n3), ma4: ma(close, p.n4) };
    },
  },
  {
    id: "cn_boll",
    name: "布林线 BOLL",
    shortName: "BOLL",
    group: "A股常用",
    overlay: true,
    inputs: [int("n", "周期", 20, 2), { key: "k", label: "宽度（标准差倍数）", type: "float", default: 2, min: 0.1 }],
    outputs: [line("mid", "MID", "#f5b84b"), line("upper", "UPPER", "#ec4899"), line("lower", "LOWER", "#3bc6e8")],
    calc: (bars, p) => {
      const close = field(bars, "close");
      const mid = ma(close, p.n);
      const sd = sampleStd(close, p.n);
      return {
        mid,
        upper: mid.map((value, i) => value + (p.k * sd[i])),
        lower: mid.map((value, i) => value - (p.k * sd[i])),
      };
    },
  },
  {
    id: "cn_macd",
    name: "MACD",
    shortName: "MACD",
    group: "A股常用",
    overlay: false,
    inputs: [int("fast", "快线周期", 12, 2), int("slow", "慢线周期", 26, 2), int("signal", "信号线周期", 9, 2)],
    outputs: [
      { key: "hist", label: "MACD", kind: "histogram", color: UP, digits: 3 },
      line("dif", "DIF", "#3bc6e8", 3),
      line("dea", "DEA", "#f5b84b", 3),
    ],
    calc: (bars, p) => {
      const closes = field(bars, "close");
      const fast = emaFromFirst(closes, p.fast);
      const slow = emaFromFirst(closes, p.slow);
      const dif = fast.map((value, index) => value - slow[index]);
      const dea = emaFromFirst(dif, p.signal);
      const hist = dif.map((value, index) => (value - dea[index]) * 2);
      return { dif, dea, hist, colors: hist.map((value) => (value >= 0 ? UP : DOWN)) };
    },
  },
  {
    id: "cn_kdj",
    name: "随机指标 KDJ",
    shortName: "KDJ",
    group: "A股常用",
    overlay: false,
    inputs: [int("n", "RSV 周期", 9), int("m1", "K 平滑", 3), int("m2", "D 平滑", 3)],
    outputs: [line("k", "K", "#f5b84b"), line("d", "D", "#3bc6e8"), line("j", "J", "#ec4899")],
    levels: [20, 50, 80],
    calc: (bars, p) => {
      const close = field(bars, "close");
      const hh = highest(field(bars, "high"), p.n);
      const ll = lowest(field(bars, "low"), p.n);
      const rsv = close.map((c, i) => {
        if (!isNum(hh[i])) return N;
        const range = hh[i] - ll[i];
        return range === 0 ? 50 : ((c - ll[i]) / range) * 100;
      });
      const k = tdxSma(rsv, p.m1, 1, 50);
      const d = tdxSma(k, p.m2, 1, 50);
      return { k, d, j: k.map((value, i) => (3 * value) - (2 * d[i])) };
    },
  },
  {
    id: "cn_rsi",
    name: "相对强弱 RSI",
    shortName: "RSI",
    group: "A股常用",
    overlay: false,
    inputs: [int("n1", "RSI1", 6, 2), int("n2", "RSI2", 12, 2), int("n3", "RSI3", 24, 2)],
    outputs: [line("r1", "RSI1", "#f5b84b"), line("r2", "RSI2", "#3bc6e8"), line("r3", "RSI3", "#a78bfa")],
    labels: (p) => ({ r1: `RSI${p.n1}`, r2: `RSI${p.n2}`, r3: `RSI${p.n3}` }),
    levels: [20, 50, 80],
    calc: (bars, p) => {
      const close = field(bars, "close");
      const prev = ref(close, 1);
      const up = close.map((c, i) => (isNum(prev[i]) ? Math.max(c - prev[i], 0) : N));
      const abs = close.map((c, i) => (isNum(prev[i]) ? Math.abs(c - prev[i]) : N));
      const rsi = (n) => {
        const a = tdxSma(up, n, 1);
        const b = tdxSma(abs, n, 1);
        return a.map((value, i) => (isNum(value) && b[i] > 0 ? (value / b[i]) * 100 : isNum(value) ? 50 : N));
      };
      return { r1: rsi(p.n1), r2: rsi(p.n2), r3: rsi(p.n3) };
    },
  },
  {
    id: "cn_wr",
    name: "威廉指标 WR",
    shortName: "WR",
    group: "A股常用",
    overlay: false,
    inputs: [int("n1", "WR1", 10), int("n2", "WR2", 6)],
    outputs: [line("w1", "WR1", "#f5b84b"), line("w2", "WR2", "#3bc6e8")],
    labels: (p) => ({ w1: `WR${p.n1}`, w2: `WR${p.n2}` }),
    levels: [20, 50, 80],
    calc: (bars, p) => {
      const close = field(bars, "close");
      const wr = (n) => {
        const hh = highest(field(bars, "high"), n);
        const ll = lowest(field(bars, "low"), n);
        return close.map((c, i) => (isNum(hh[i]) && hh[i] !== ll[i] ? ((hh[i] - c) / (hh[i] - ll[i])) * 100 : N));
      };
      return { w1: wr(p.n1), w2: wr(p.n2) };
    },
  },
  {
    id: "cn_bias",
    name: "乖离率 BIAS",
    shortName: "BIAS",
    group: "A股常用",
    overlay: false,
    inputs: [int("n1", "BIAS1", 6), int("n2", "BIAS2", 12), int("n3", "BIAS3", 24)],
    outputs: [line("b1", "BIAS1", "#f5b84b"), line("b2", "BIAS2", "#3bc6e8"), line("b3", "BIAS3", "#a78bfa")],
    labels: (p) => ({ b1: `BIAS${p.n1}`, b2: `BIAS${p.n2}`, b3: `BIAS${p.n3}` }),
    levels: [0],
    calc: (bars, p) => {
      const close = field(bars, "close");
      const bias = (n) => { const m = ma(close, n); return close.map((c, i) => (isNum(m[i]) ? ((c - m[i]) / m[i]) * 100 : N)); };
      return { b1: bias(p.n1), b2: bias(p.n2), b3: bias(p.n3) };
    },
  },
  {
    id: "cn_vr",
    name: "成交量变异率 VR",
    shortName: "VR",
    group: "A股常用",
    overlay: false,
    inputs: [int("n", "周期", 26, 2), int("m", "均线", 6)],
    outputs: [line("vr", "VR", "#f5b84b"), line("mavr", "MAVR", "#3bc6e8")],
    levels: [100],
    calc: (bars, p) => {
      const close = field(bars, "close");
      const volume = field(bars, "volume");
      const prev = ref(close, 1);
      const th = rollingSum(close.map((c, i) => (isNum(prev[i]) ? (c > prev[i] ? volume[i] : 0) : N)), p.n);
      const tl = rollingSum(close.map((c, i) => (isNum(prev[i]) ? (c < prev[i] ? volume[i] : 0) : N)), p.n);
      const tq = rollingSum(close.map((c, i) => (isNum(prev[i]) ? (c === prev[i] ? volume[i] : 0) : N)), p.n);
      const vr = th.map((value, i) => {
        const denom = (tl[i] * 2) + tq[i];
        return isNum(value) && denom > 0 ? (100 * ((value * 2) + tq[i])) / denom : N;
      });
      return { vr, mavr: ma(vr, p.m) };
    },
  },
  {
    id: "cn_psy",
    name: "心理线 PSY",
    shortName: "PSY",
    group: "A股常用",
    overlay: false,
    inputs: [int("n", "周期", 12), int("m", "均线", 6)],
    outputs: [line("psy", "PSY", "#f5b84b"), line("psyma", "PSYMA", "#3bc6e8")],
    levels: [25, 50, 75],
    calc: (bars, p) => {
      const close = field(bars, "close");
      const prev = ref(close, 1);
      const upDays = rollingSum(close.map((c, i) => (isNum(prev[i]) ? (c > prev[i] ? 1 : 0) : N)), p.n);
      const psy = upDays.map((value) => (isNum(value) ? (value / p.n) * 100 : N));
      return { psy, psyma: ma(psy, p.m) };
    },
  },
  {
    id: "cn_dma",
    name: "平行线差 DMA",
    shortName: "DMA",
    group: "A股常用",
    overlay: false,
    inputs: [int("n1", "短期", 10), int("n2", "长期", 50), int("m", "均线", 10)],
    outputs: [line("dif", "DIF", "#f5b84b", 3), line("difma", "DIFMA", "#3bc6e8", 3)],
    levels: [0],
    calc: (bars, p) => {
      const close = field(bars, "close");
      const short = ma(close, p.n1);
      const long = ma(close, p.n2);
      const dif = short.map((value, i) => value - long[i]);
      return { dif, difma: ma(dif, p.m) };
    },
  },
  {
    id: "cn_brar",
    name: "情绪指标 BRAR",
    shortName: "BRAR",
    group: "A股常用",
    overlay: false,
    inputs: [int("n", "周期", 26, 2)],
    outputs: [line("br", "BR", "#f5b84b"), line("ar", "AR", "#3bc6e8")],
    levels: [100],
    calc: (bars, p) => {
      const high = field(bars, "high");
      const low = field(bars, "low");
      const open = field(bars, "open");
      const prevClose = ref(field(bars, "close"), 1);
      const brUp = rollingSum(high.map((h, i) => (isNum(prevClose[i]) ? Math.max(0, h - prevClose[i]) : N)), p.n);
      const brDown = rollingSum(low.map((l, i) => (isNum(prevClose[i]) ? Math.max(0, prevClose[i] - l) : N)), p.n);
      const arUp = rollingSum(high.map((h, i) => h - open[i]), p.n);
      const arDown = rollingSum(low.map((l, i) => open[i] - l), p.n);
      return {
        br: brUp.map((value, i) => (brDown[i] > 0 ? (value / brDown[i]) * 100 : N)),
        ar: arUp.map((value, i) => (arDown[i] > 0 ? (value / arDown[i]) * 100 : N)),
      };
    },
  },
  {
    id: "cn_cr",
    name: "带状能量线 CR",
    shortName: "CR",
    group: "A股常用",
    overlay: false,
    inputs: [int("n", "周期", 26, 2), int("m1", "均线1", 10), int("m2", "均线2", 20), int("m3", "均线3", 40)],
    outputs: [line("cr", "CR", "#f5b84b"), line("ma1", "MA1", "#3bc6e8"), line("ma2", "MA2", "#a78bfa"), line("ma3", "MA3", "#ec4899")],
    calc: (bars, p) => {
      const high = field(bars, "high");
      const low = field(bars, "low");
      const mid = ref(high.map((h, i) => (h + low[i]) / 2), 1);
      const up = rollingSum(high.map((h, i) => (isNum(mid[i]) ? Math.max(0, h - mid[i]) : N)), p.n);
      const down = rollingSum(low.map((l, i) => (isNum(mid[i]) ? Math.max(0, mid[i] - l) : N)), p.n);
      const cr = up.map((value, i) => (down[i] > 0 ? (value / down[i]) * 100 : N));
      // 通达信：MA1:REF(MA(CR,M1),M1/2.5+1)，均线整体往右平移
      const shifted = (m) => ref(ma(cr, m), Math.floor((m / 2.5) + 1));
      return { cr, ma1: shifted(p.m1), ma2: shifted(p.m2), ma3: shifted(p.m3) };
    },
  },
  {
    id: "cn_asi",
    name: "振动升降 ASI",
    shortName: "ASI",
    group: "A股常用",
    overlay: false,
    inputs: [int("m1", "累计周期", 26, 2), int("m2", "均线", 10)],
    outputs: [line("asi", "ASI", "#f5b84b"), line("asit", "ASIT", "#3bc6e8")],
    calc: (bars, p) => {
      const si = bars.map((bar, i) => {
        if (i === 0) return N;
        const prev = bars[i - 1];
        const lc = prev.close;
        const aa = Math.abs(bar.high - lc);
        const bb = Math.abs(bar.low - lc);
        const cc = Math.abs(bar.high - prev.low);
        const dd = Math.abs(lc - prev.open);
        const r = aa > bb && aa > cc ? aa + (bb / 2) + (dd / 4) : bb > cc && bb > aa ? bb + (aa / 2) + (dd / 4) : cc + (dd / 4);
        const x = (bar.close - lc) + ((bar.close - bar.open) / 2) + (lc - prev.open);
        return r === 0 ? 0 : ((16 * x) / r) * Math.max(aa, bb);
      });
      const asi = rollingSum(si, p.m1);
      return { asi, asit: ma(asi, p.m2) };
    },
  },
];
