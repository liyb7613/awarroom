// EMA periods are a personal analysis preference, not a per-stock setting —
// same 4 periods across every ticker you look at, so this is one global
// localStorage entry rather than something threaded through each page's
// server-rendered data. Slot order is fixed (1st/2nd/3rd/4th line); only the
// period NUMBER each slot uses is editable (see chart-toolbar.js's
// double-click-to-edit), so colors can stay keyed by slot in chart-core.js
// without breaking when a period changes.
const STORAGE_KEY = "warroom.emaPeriods";
const DEFAULT_PERIODS = [5, 13, 20, 60];
export const EMA_PERIOD_MIN = 2;
export const EMA_PERIOD_MAX = 250;

export function getEmaPeriods() {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    if (!raw) return [...DEFAULT_PERIODS];
    const parsed = JSON.parse(raw);
    if (!Array.isArray(parsed) || parsed.length !== DEFAULT_PERIODS.length) return [...DEFAULT_PERIODS];
    return parsed.map((value, index) => {
      const period = Math.round(Number(value));
      return Number.isFinite(period) && period >= EMA_PERIOD_MIN && period <= EMA_PERIOD_MAX
        ? period
        : DEFAULT_PERIODS[index];
    });
  } catch (_) {
    return [...DEFAULT_PERIODS];
  }
}

export function setEmaPeriod(slotIndex, period) {
  const periods = getEmaPeriods();
  periods[slotIndex] = period;
  try { localStorage.setItem(STORAGE_KEY, JSON.stringify(periods)); } catch (_) { /* storage unavailable/full — edit just won't persist */ }
  return periods;
}

// Which of the 4 slots are currently shown is the same kind of personal,
// cross-ticker preference as the periods above — previously this lived only
// on the chart root's dataset, which is thrown away and re-rendered from the
// template's hardcoded default on every ticker switch, so a toggle silently
// reverted the moment you looked at a different stock.
const ACTIVE_STORAGE_KEY = "warroom.emaActiveSlots";
const DEFAULT_ACTIVE_SLOTS = [1, 2, 3];

export function getActiveEmaSlots() {
  try {
    const raw = localStorage.getItem(ACTIVE_STORAGE_KEY);
    // Distinguish "never saved" (use the default) from "saved as everything
    // off" ([], a deliberate choice) — an emptiness check here would wrongly
    // snap the latter back to the default every time.
    if (raw === null) return [...DEFAULT_ACTIVE_SLOTS];
    const parsed = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [...DEFAULT_ACTIVE_SLOTS];
    return parsed.map(Number).filter((slot) => Number.isInteger(slot) && slot >= 1 && slot <= 4);
  } catch (_) {
    return [...DEFAULT_ACTIVE_SLOTS];
  }
}

export function setActiveEmaSlots(slots) {
  try { localStorage.setItem(ACTIVE_STORAGE_KEY, JSON.stringify(slots)); } catch (_) { /* storage unavailable/full — toggle just won't persist */ }
}
