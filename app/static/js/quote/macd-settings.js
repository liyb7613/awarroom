// MACD visibility is a personal preference like the EMA settings in
// ema-settings.js — global across every ticker, not something that should
// reset back off just because you looked at a different stock.
const STORAGE_KEY = "warroom.macdEnabled";

export function getMacdEnabled() {
  try {
    return localStorage.getItem(STORAGE_KEY) === "1";
  } catch (_) {
    return false;
  }
}

export function setMacdEnabled(enabled) {
  try { localStorage.setItem(STORAGE_KEY, enabled ? "1" : "0"); } catch (_) { /* storage unavailable — toggle just won't persist */ }
}
