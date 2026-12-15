// 专业看盘 A 股指标的计算测试。运行：node --test tests/js
// 用能手算出结果的小数据检查公式（同花顺/通达信写法），再用随机数据把整个指标目录跑一遍。
import test from "node:test";
import assert from "node:assert/strict";
import { CN_INDICATORS, ma, tdxSma, sampleStd } from "../../app/static/js/quote/indicators-cn.js";
import { listIndicatorsForMenu, getIndicatorDef, computeIndicator } from "../../app/static/js/quote/indicator-registry.js";

const def = (id) => CN_INDICATORS.find((item) => item.id === id);
const run = (id, bars, params = {}) => computeIndicator(def(id), bars, params);
const close = (values) => values.map((c, i) => ({ time: i * 86400, open: c, high: c, low: c, close: c, volume: 1000 }));
const near = (actual, expected, eps = 1e-6) => assert.ok(Math.abs(actual - expected) < eps, `${actual} ≈ ${expected}`);

function randomBars(count, seed = 7) {
  let x = seed;
  const rand = () => { x = (x * 16807) % 2147483647; return x / 2147483647; };
  let price = 10;
  return Array.from({ length: count }, (_, i) => {
    const open = price;
    price = Math.max(1, price * (1 + (rand() - 0.5) * 0.08));
    const high = Math.max(open, price) * (1 + rand() * 0.02);
    const low = Math.min(open, price) * (1 - rand() * 0.02);
    return { time: i * 86400, open, high, low, close: price, volume: 1e6 * (0.5 + rand()) };
  });
}

test("MA / SMA(X,N,M) / 样本标准差 这几个通达信函数", () => {
  const values = Array.from({ length: 20 }, (_, i) => i + 1);
  near(ma(values, 20)[19], 10.5);
  assert.ok(Number.isNaN(ma(values, 20)[18]));
  near(sampleStd(values, 20)[19], Math.sqrt(35)); // 1..20 的样本方差 = 35
  // SMA(X,3,1) 以 50 起算：(1×100 + 2×50)/3
  near(tdxSma([100], 3, 1, 50)[0], 200 / 3);
});

test("MACD 和看盘页原来的算法完全一致（柱子 = 2×(DIF−DEA)）", () => {
  const bars = randomBars(150);
  const closes = bars.map((bar) => bar.close);
  const ema = (values, n) => { const a = 2 / (n + 1); let c = values[0]; return values.map((v, i) => (c = i === 0 ? v : v * a + c * (1 - a))); };
  const fast = ema(closes, 12);
  const slow = ema(closes, 26);
  const dif = fast.map((v, i) => v - slow[i]);
  const dea = ema(dif, 9);
  const result = run("cn_macd", bars);
  for (let i = 0; i < bars.length; i += 1) {
    near(result.dif[i], dif[i], 1e-9);
    near(result.dea[i], dea[i], 1e-9);
    near(result.hist[i], (dif[i] - dea[i]) * 2, 1e-9);
  }
});

test("BOLL 用样本标准差", () => {
  const bars = close(Array.from({ length: 20 }, (_, i) => i + 1));
  const result = run("cn_boll", bars);
  near(result.mid[19], 10.5);
  near(result.upper[19], 10.5 + 2 * Math.sqrt(35));
  near(result.lower[19], 10.5 - 2 * Math.sqrt(35));
});

test("KDJ：K、D 初值 50，收在最高价时 RSV=100", () => {
  // 9 根价格递增、每根都收在最高 → 第 9 根 RSV = 100
  const bars = Array.from({ length: 9 }, (_, i) => ({ time: i, open: 10 + i, high: 11 + i, low: 9 + i, close: 11 + i, volume: 1 }));
  const result = run("cn_kdj", bars);
  near(result.k[8], (2 * 50 + 100) / 3);
  near(result.d[8], (2 * 50 + result.k[8]) / 3);
  near(result.j[8], 3 * result.k[8] - 2 * result.d[8]);
  assert.ok(Number.isNaN(result.k[7]));
});

test("RSI：一路上涨 = 100，一涨一跌等幅 ≈ 50", () => {
  const rising = run("cn_rsi", close(Array.from({ length: 40 }, (_, i) => 10 + i)));
  near(rising.r1[39], 100);
  const zigzag = run("cn_rsi", close(Array.from({ length: 200 }, (_, i) => (i % 2 ? 11 : 10))));
  assert.ok(Math.abs(zigzag.r3[199] - 50) < 2, `RSI24=${zigzag.r3[199]}`);
});

test("WR：收在 N 日最高 = 0，收在最低 = 100（通达信正数写法）", () => {
  const bars = Array.from({ length: 10 }, (_, i) => ({ time: i, open: 10, high: 12, low: 8, close: i === 9 ? 12 : 10, volume: 1 }));
  near(run("cn_wr", bars).w1[9], 0);
  bars[9].close = 8;
  near(run("cn_wr", bars).w1[9], 100);
});

test("BIAS / PSY / DMA 基本性质", () => {
  const flat = close(new Array(60).fill(10));
  near(run("cn_bias", flat).b3[59], 0);
  near(run("cn_dma", flat).dif[59], 0);
  near(run("cn_psy", close(Array.from({ length: 30 }, (_, i) => 10 + i))).psy[29], 100);
});

test("VR：涨日成交量是跌日两倍时 VR = 200", () => {
  // 交替涨跌，涨日量 2000、跌日量 1000，没有平盘
  const bars = Array.from({ length: 60 }, (_, i) => ({ time: i, open: 10, high: 11, low: 9, close: i % 2 ? 11 : 10, volume: i % 2 ? 2000 : 1000 }));
  const vr = run("cn_vr", bars, { n: 26 }).vr[59];
  near(vr, 200);
});

test("CR 的均线按通达信规则往右平移", () => {
  const bars = randomBars(120);
  const result = run("cn_cr", bars);
  const plain = ma(result.cr, 10);
  near(result.ma1[100], plain[100 - 5], 1e-9); // M1=10 → REF(…, 10/2.5+1 = 5)
});

test("指标菜单里每个指标都能算、每根 K 线都有对应的输出位置", () => {
  const bars = randomBars(260);
  const menu = listIndicatorsForMenu();
  assert.ok(menu.length > 80);
  for (const item of menu) {
    const indicator = getIndicatorDef(item.id);
    const result = computeIndicator(indicator, bars, {});
    for (const out of indicator.outputs || []) {
      if (!Array.isArray(result[out.key])) continue;
      // 一目均衡表的先行带会往未来多推几根，所以是"至少"和 K 线一样长
      assert.ok(result[out.key].length >= bars.length, `${item.id}.${out.key}`);
    }
  }
});
