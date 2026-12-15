// 周 K 分组：一周 = 周一到周五（周末也算进同一周）。运行：node --test tests/js
// 以前按北京时间零点解析日期，周一被当成周日，每根周 K 实际是"周二到下周一"。
import test from "node:test";
import assert from "node:assert/strict";
import { isoWeekMonday } from "../../app/static/js/shared/week-key.js";

test("周一到周五都归到同一周，周一就是这一周的开头", () => {
  for (const day of ["2026-10-26", "2026-10-27", "2026-10-28", "2026-10-29", "2026-10-30"]) {
    assert.equal(isoWeekMonday(day), "2026-10-26", day);
  }
});

test("下周一是新的一周（不会被算进上一周）", () => {
  assert.equal(isoWeekMonday("2026-11-02"), "2026-11-02");
  assert.notEqual(isoWeekMonday("2026-11-02"), isoWeekMonday("2026-10-30"));
});

test("周末归到它前面那个周一开始的那一周", () => {
  assert.equal(isoWeekMonday("2026-10-31"), "2026-10-26");
  assert.equal(isoWeekMonday("2026-11-01"), "2026-10-26");
});

test("跨月、跨年也正确", () => {
  assert.equal(isoWeekMonday("2026-10-01"), "2026-09-28");
  assert.equal(isoWeekMonday("2027-01-01"), "2026-12-28");
});

test("不受运行环境时区影响（按日历日期算）", () => {
  const original = process.env.TZ;
  for (const zone of ["Asia/Shanghai", "America/Los_Angeles", "UTC"]) {
    process.env.TZ = zone;
    assert.equal(isoWeekMonday("2026-10-26"), "2026-10-26", zone);
  }
  process.env.TZ = original;
});
