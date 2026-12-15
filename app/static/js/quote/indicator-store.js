// 专业看盘里用户加到图上的指标（RSI、布林带……）和各副图的高度比例。
// 和 ema-settings.js / macd-settings.js 一样存在浏览器 localStorage：
// 是个人看盘偏好，对所有股票通用，换一只股票不应该重置。
import { withAnchor } from "./indicator-anchors.js";

const INDICATORS_KEY = "warroom.indicators";
const PANE_FACTORS_KEY = "warroom.paneFactors";

function read(key, fallback) {
  try {
    const raw = localStorage.getItem(key);
    if (raw === null) return fallback;
    const parsed = JSON.parse(raw);
    return parsed ?? fallback;
  } catch (_) {
    return fallback;
  }
}

function write(key, value) {
  try { localStorage.setItem(key, JSON.stringify(value)); } catch (_) { /* storage unavailable/full — change just won't persist */ }
}

// [{ uid, id, params, hidden }]
export function getIndicators() {
  const list = read(INDICATORS_KEY, []);
  if (!Array.isArray(list)) return [];
  return list.filter((item) => item && typeof item.uid === "string" && typeof item.id === "string")
    .map((item) => ({ uid: item.uid, id: item.id, params: item.params && typeof item.params === "object" ? item.params : {}, hidden: !!item.hidden }));
}

export function setIndicators(list) {
  write(INDICATORS_KEY, list);
}

export function addIndicator(id, params = {}) {
  const uid = `${id}-${Date.now().toString(36)}${Math.random().toString(36).slice(2, 5)}`;
  setIndicators([...getIndicators(), { uid, id, params, hidden: false }]);
  return uid;
}

export function updateIndicator(uid, patch) {
  setIndicators(getIndicators().map((item) => (item.uid === uid ? { ...item, ...patch } : item)));
}

export function removeIndicator(uid) {
  setIndicators(getIndicators().filter((item) => item.uid !== uid));
}

// { paneKey: stretchFactor } — paneKey is "main", "volume", "macd" or an indicator uid.
export function getPaneFactors() {
  const factors = read(PANE_FACTORS_KEY, {});
  return factors && typeof factors === "object" && !Array.isArray(factors) ? factors : {};
}

export function savePaneFactors(patch) {
  write(PANE_FACTORS_KEY, { ...getPaneFactors(), ...patch });
}

// 锚定类指标（锚定 VWAP）在某只股票上的起点。seconds 为 null 时删除，回到默认起点。
export function setIndicatorAnchor(uid, ticker, key, seconds) {
  setIndicators(getIndicators().map((item) => (item.uid === uid ? { ...item, params: withAnchor(item.params, ticker, key, seconds) } : item)));
}

// 指标菜单的收藏和最近使用（存指标 id）。
const FAVORITES_KEY = "warroom.indicatorFavorites";
const RECENT_KEY = "warroom.indicatorRecent";

export function getFavoriteIndicators() {
  const list = read(FAVORITES_KEY, []);
  return Array.isArray(list) ? list.filter((id) => typeof id === "string") : [];
}

export function toggleFavoriteIndicator(id) {
  const list = getFavoriteIndicators();
  const next = list.includes(id) ? list.filter((item) => item !== id) : [...list, id];
  write(FAVORITES_KEY, next);
  return next.includes(id);
}

export function getRecentIndicators() {
  const list = read(RECENT_KEY, []);
  return Array.isArray(list) ? list.filter((id) => typeof id === "string") : [];
}

export function pushRecentIndicator(id) {
  write(RECENT_KEY, [id, ...getRecentIndicators().filter((item) => item !== id)].slice(0, 8));
}

// 工具栏 MACD 开关那个 MACD 的参数（默认 12/26/9）。
const MACD_PARAMS_KEY = "warroom.macdParams";

export function getMacdParams() {
  const params = read(MACD_PARAMS_KEY, {});
  return params && typeof params === "object" && !Array.isArray(params) ? params : {};
}

export function setMacdParams(params) {
  write(MACD_PARAMS_KEY, params);
}
