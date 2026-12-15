// 日线合并成周线时，判断某个交易日属于哪一周：返回那一周周一的日期（YYYY-MM-DD）。
//
// 交易日期是 "YYYY-MM-DD" 这种不带时区的日历日期，必须按 UTC 零点解析再用 getUTCDay()。
// 以前按 "T00:00:00+08:00"（北京时间零点）解析，换成 UTC 是前一天 16:00，
// 周一就被当成了周日，于是每根周 K 实际是"周二到下周一"。
export function isoWeekMonday(dateStr) {
  const date = new Date(`${dateStr}T00:00:00Z`);
  const isoDay = date.getUTCDay() || 7; // 周一=1 … 周日=7
  date.setUTCDate(date.getUTCDate() - isoDay + 1);
  return date.toISOString().slice(0, 10);
}
