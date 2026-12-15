// 锚定 VWAP 起点：按股票保存、没选过用默认起点、周 K 对应到哪一周。运行：node --test tests/js
import test from "node:test";
import assert from "node:assert/strict";
import { withAnchor, savedAnchor, resolveAnchors, dateToUnix, unixToDate } from "../../app/static/js/quote/indicator-anchors.js";
import { getIndicatorDef, computeIndicator } from "../../app/static/js/quote/indicator-registry.js";

const avwap = getIndicatorDef("avwap");
const dailyRows = ["2026-09-21", "2026-09-22", "2026-09-23", "2026-09-24", "2026-09-25", "2026-09-28"].map((trade_date) => ({ trade_date }));

test("日期和 Unix 秒互转（按 UTC 零点）", () => {
  assert.equal(unixToDate(dateToUnix("2026-09-23")), "2026-09-23");
});

test("起点按股票分别保存，互不影响；传 null 删除", () => {
  let params = withAnchor({ band1: 1 }, "603636", "anchor", dateToUnix("2026-09-23"));
  params = withAnchor(params, "002938", "anchor", dateToUnix("2026-08-01"));
  assert.equal(unixToDate(savedAnchor(params, "603636", "anchor")), "2026-09-23");
  assert.equal(unixToDate(savedAnchor(params, "002938", "anchor")), "2026-08-01");
  assert.equal(savedAnchor(params, "600000", "anchor"), null);
  assert.equal(params.band1, 1, "其他参数不受影响");
  params = withAnchor(params, "603636", "anchor", null);
  assert.equal(savedAnchor(params, "603636", "anchor"), null);
  params = withAnchor(params, "002938", "anchor", null);
  assert.equal(params.anchors, undefined, "所有起点都删掉后不留空对象");
});

test("这只股票选过起点就用它，没选过用默认起点", () => {
  const params = withAnchor({}, "603636", "anchor", dateToUnix("2026-09-23"));
  const picked = resolveAnchors(avwap, params, { ticker: "603636", defaultDate: "2026-09-21", rows: dailyRows });
  assert.deepEqual(picked.anchors, [{ key: "anchor", date: "2026-09-23", isDefault: false }]);
  assert.equal(picked.params.anchor, dateToUnix("2026-09-23"));
  assert.equal(picked.params.anchors, undefined, "传给指标计算的参数里不带 anchors");
  const fallback = resolveAnchors(avwap, params, { ticker: "002938", defaultDate: "2026-09-22", rows: dailyRows });
  assert.deepEqual(fallback.anchors, [{ key: "anchor", date: "2026-09-22", isDefault: true }]);
});

test("周 K：起点落在包含那天的那一周（周 K 的日期是那周最后一个交易日）", () => {
  const weeklyRows = [{ trade_date: "2026-09-18" }, { trade_date: "2026-09-25" }, { trade_date: "2026-09-30" }];
  const params = withAnchor({}, "603636", "anchor", dateToUnix("2026-09-23"));
  const { anchors } = resolveAnchors(avwap, params, { ticker: "603636", rows: weeklyRows });
  assert.equal(anchors[0].date, "2026-09-25");
});

test("锚定 VWAP 从起点那根 K 线开始算，之前没有值", () => {
  const bars = dailyRows.map((row, i) => ({ time: dateToUnix(row.trade_date), open: 10 + i, high: 11 + i, low: 9 + i, close: 10 + i, volume: 1000 }));
  const params = withAnchor({}, "603636", "anchor", dateToUnix("2026-09-23"));
  const { params: calcParams } = resolveAnchors(avwap, params, { ticker: "603636", rows: dailyRows });
  const result = computeIndicator(avwap, bars, calcParams);
  assert.ok(Number.isNaN(result.value[1]), "起点前一天没有值");
  assert.equal(result.value[2], 12, "起点那天 VWAP = 当天 (高+低+收)/3");
});
