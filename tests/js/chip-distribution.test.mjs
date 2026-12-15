// 筹码分布的计算。运行：node --test tests/js
import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { computeChipDistribution, dayAveragePrice } from "../../app/static/js/quote/chip-distribution.js";

const day = (index, low, high, close, volume, amount) => ({
  trade_date: `2026-10-${String(index + 1).padStart(2, "0")}`, open: close, high, low, close, volume,
  amount: amount ?? volume * (low + high) / 2,
});

test("均价在当天区间内就用成交额÷成交量，否则退回(高+低+收)/3", () => {
  assert.equal(dayAveragePrice(day(0, 10, 12, 11, 100, 1100)), 11);
  // 前复权后价格变低，原始成交额算出的均价跑到区间外
  assert.equal(dayAveragePrice(day(0, 5, 6, 5.5, 100, 1100)), (5 + 6 + 5.5) / 3);
});

test("筹码总量归一，统计值在合理范围", () => {
  const rows = Array.from({ length: 60 }, (_, i) => day(i, 9 + (i % 5) * 0.1, 10 + (i % 5) * 0.1, 9.5 + (i % 5) * 0.1, 1_000_000));
  const result = computeChipDistribution(rows, rows.length - 1, 50_000_000);
  const sum = result.weights.reduce((a, b) => a + b, 0);
  assert.ok(Math.abs(sum - 1) < 1e-9);
  assert.ok(result.stats.averageCost > 9 && result.stats.averageCost < 10.4);
  assert.ok(result.stats.range90.low < result.stats.range70.low);
  assert.ok(result.stats.range90.high > result.stats.range70.high);
  assert.ok(result.stats.profitRatio >= 0 && result.stats.profitRatio <= 1);
});

test("换手越高，旧筹码散得越快：高换手后筹码集中到最近的价位", () => {
  const old = Array.from({ length: 30 }, (_, i) => day(i, 9.9, 10.1, 10, 1_000_000));
  const recent = Array.from({ length: 10 }, (_, i) => day(30 + i, 19.9, 20.1, 20, 1_000_000));
  const rows = [...old, ...recent];
  const lowTurnover = computeChipDistribution(rows, rows.length - 1, 1_000_000_000); // 每天 0.1%
  const highTurnover = computeChipDistribution(rows, rows.length - 1, 4_000_000); // 每天 25%
  // 低换手：大部分筹码还在 10 元附近，收盘 20 元，几乎全部获利
  assert.ok(lowTurnover.stats.averageCost < 13, String(lowTurnover.stats.averageCost));
  // 高换手：10 天后旧筹码只剩 0.75^10 ≈ 5.6%，平均成本接近 20 元
  assert.ok(highTurnover.stats.averageCost > 18, String(highTurnover.stats.averageCost));
});

test("获利比例：收盘价以下的筹码占比", () => {
  const rows = [day(0, 9, 11, 10, 1_000_000), day(1, 9, 11, 9, 1_000_000)];
  const result = computeChipDistribution(rows, 1, 2_000_000); // 第二天换手 50%
  // 筹码在 9~11 对称分布，收盘 9 元 → 几乎没有获利盘
  assert.ok(result.stats.profitRatio < 0.05, String(result.stats.profitRatio));
});

test("只算到指定那一天，后面的数据不影响", () => {
  const rows = Array.from({ length: 20 }, (_, i) => day(i, 10 + i, 11 + i, 10.5 + i, 1_000_000));
  const a = computeChipDistribution(rows.slice(0, 10), 9, 10_000_000);
  const b = computeChipDistribution(rows, 9, 10_000_000);
  assert.deepEqual(a.stats, b.stats);
  assert.equal(b.date, rows[9].trade_date);
});

test("和 Python 版共用的核对数据（tests/fixtures/chip_parity.json）没变", () => {
  const fixture = JSON.parse(readFileSync(new URL("../fixtures/chip_parity.json", import.meta.url), "utf8"));
  for (const item of fixture.cases) {
    const { stats } = computeChipDistribution(fixture.rows, item.end, fixture.shares, { bins: item.bins, lookback: item.lookback });
    assert.deepEqual(stats, item.stats, `end=${item.end}`);
  }
});

test("没有股本或没有数据时返回 null", () => {
  assert.equal(computeChipDistribution([], 0, 1e8), null);
  assert.equal(computeChipDistribution([day(0, 9, 10, 9.5, 100)], 0, 0), null);
});
