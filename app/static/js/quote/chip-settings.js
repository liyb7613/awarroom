// 筹码分布开关（工具栏「筹码」），记在本机浏览器。
const KEY = "warroom.chipsEnabled";

export function getChipsEnabled() {
  try { return localStorage.getItem(KEY) === "1"; } catch (_) { return false; }
}

export function setChipsEnabled(enabled) {
  try { localStorage.setItem(KEY, enabled ? "1" : "0"); } catch (_) {}
}
