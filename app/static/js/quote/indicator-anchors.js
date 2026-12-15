// 需要"起点日期"的指标（目前是锚定 VWAP；指标库里 type: "time" 的参数都算）。
// 起点按股票分别记：params.anchors = { [ticker]: { [参数 key]: Unix 秒 } }。
// 这只股票没选过起点时，用打开它时屏幕最左边那根 K 线（由调用方传 defaultDate）。
// 纯函数，不碰 DOM，方便测试。

export const dateToUnix = (date) => Math.round(Date.parse(`${date}T00:00:00Z`) / 1000);
export const unixToDate = (seconds) => new Date(seconds * 1000).toISOString().slice(0, 10);

export function timeInputs(def) {
  return (def?.inputs || []).filter((input) => input.type === "time");
}

export function savedAnchor(params, ticker, key) {
  const value = Number(params?.anchors?.[ticker]?.[key]);
  return Number.isFinite(value) && value > 0 ? value : null;
}

// 写入某只股票某个参数的起点，返回新的 params（不改原对象）。seconds 为 null 时删除。
export function withAnchor(params, ticker, key, seconds) {
  const anchors = { ...(params?.anchors || {}) };
  const forTicker = { ...(anchors[ticker] || {}) };
  if (seconds === null || seconds === undefined) delete forTicker[key];
  else forTicker[key] = seconds;
  if (Object.keys(forTicker).length) anchors[ticker] = forTicker; else delete anchors[ticker];
  const next = { ...(params || {}) };
  if (Object.keys(anchors).length) next.anchors = anchors; else delete next.anchors;
  return next;
}

/**
 * 把存的起点换成指标计算要的参数。
 * rows：图上的 K 线（trade_date 升序）。返回
 *   { params: 给 calc 用的参数（去掉 anchors，time 参数填好秒数），
 *     anchors: [{ key, date: 起点所在那根 K 线的日期, isDefault }] }
 */
export function resolveAnchors(def, params, { ticker, defaultDate, rows }) {
  const inputs = timeInputs(def);
  const { anchors: _ignored, ...rest } = params || {};
  const resolved = { ...rest };
  const result = [];
  inputs.forEach((input) => {
    const saved = savedAnchor(params, ticker, input.key);
    const seconds = saved ?? (defaultDate ? dateToUnix(defaultDate) : 0);
    resolved[input.key] = seconds;
    if (!seconds || !rows?.length) return;
    const wanted = unixToDate(seconds);
    // 起点落在哪根 K 线：第一根日期 >= 起点的（周 K 时就是包含那天的那一周）
    const bar = rows.find((row) => String(row.trade_date) >= wanted) || null;
    if (bar) result.push({ key: input.key, date: String(bar.trade_date), isDefault: saved === null });
  });
  return { params: resolved, anchors: result };
}
