// 专业看盘底部面板：财务 / 龙虎榜 / 记录与计划。
// - 点标签展开到那一页，再点当前标签收起；右侧 ▴ 也能展开/收起。
// - 拖动面板上边缘调高度。展开状态、标签、高度存在 localStorage，换股票保持。
// - 带 data-jump-date 的行/日期：点一下 K 线跳到那一天。
// - 桌面上顶部「财务」按钮改为打开这里的财务页（手机上仍是原来的弹窗）。
import { loadAsyncRegion } from "../shared/async-region.js";

const STORAGE_KEY = "warroom.quoteBottom";
const TABS = ["financials", "dragon", "journal"];
const MIN_HEIGHT = 140;
const desktop = () => window.matchMedia("(min-width: 901px)").matches;

function readState() {
  try {
    const raw = JSON.parse(localStorage.getItem(STORAGE_KEY) || "{}") || {};
    return {
      open: !!raw.open,
      tab: TABS.includes(raw.tab) ? raw.tab : "financials",
      height: Number.isFinite(Number(raw.height)) && Number(raw.height) >= MIN_HEIGHT ? Number(raw.height) : 280,
    };
  } catch (_) {
    return { open: false, tab: "financials", height: 280 };
  }
}

function writeState(state) {
  try { localStorage.setItem(STORAGE_KEY, JSON.stringify(state)); } catch (_) { /* storage unavailable — state just won't persist */ }
}

function maxHeight() {
  return Math.max(MIN_HEIGHT, Math.round(window.innerHeight * 0.7));
}

function loadFinancials(panel) {
  const region = panel.querySelector("[data-quote-bottom-financials]");
  if (!region || region.dataset.asyncInitialized === "true") return;
  // 标记成已初始化，页面每次重新初始化（initializeAsyncRegions）时不会再自动拉一遍。
  region.dataset.asyncInitialized = "true";
  const url = region.dataset.financialsSrc;
  region.dataset.asyncSrc = url;
  loadAsyncRegion(region, url);
}

function applyState(panel, state) {
  panel.classList.toggle("is-open", state.open);
  panel.style.setProperty("--quote-bottom-h", `${Math.min(state.height, maxHeight())}px`);
  panel.querySelectorAll("[data-quote-bottom-tab]").forEach((button) => {
    const active = state.open && button.dataset.quoteBottomTab === state.tab;
    button.setAttribute("aria-selected", String(active));
    button.classList.toggle("is-active", active);
  });
  panel.querySelectorAll("[data-quote-bottom-pane]").forEach((pane) => {
    pane.hidden = !(state.open && pane.dataset.quoteBottomPane === state.tab);
  });
  const toggle = panel.querySelector("[data-quote-bottom-toggle]");
  if (toggle) toggle.setAttribute("aria-expanded", String(state.open));
  if (state.open && state.tab === "financials") loadFinancials(panel);
}

function setState(patch) {
  const state = { ...readState(), ...patch };
  writeState(state);
  const panel = document.querySelector("[data-quote-bottom]");
  if (panel) applyState(panel, state);
  return state;
}

export function openBottomPanel(tab) {
  if (!document.querySelector("[data-quote-bottom]")) return false;
  setState({ open: true, ...(TABS.includes(tab) ? { tab } : {}) });
  return true;
}

// K 线跳到某一天：把那根 K 线放到可见区域中间，十字光标停在上面，左上角图例显示那天的数据。
function jumpChartToDate(date) {
  const root = document.querySelector("[data-stock-chart]");
  const chart = root && root._stockChart;
  const rows = root && root._plottedRows;
  const candles = root && root._candlesSeries;
  if (!chart || !rows || !rows.length || !candles) return;
  let index = rows.findIndex((row) => String(row.trade_date) >= date);
  if (index === -1) index = rows.length - 1;
  const timeScale = chart.timeScale();
  const range = timeScale.getVisibleLogicalRange();
  const width = range ? Math.max(20, range.to - range.from) : 120;
  timeScale.setVisibleLogicalRange({ from: index - width / 2, to: index + width / 2 });
  const row = rows[index];
  root._scrubIndex = index;
  requestAnimationFrame(() => {
    chart.setCrosshairPosition(Number(row.close), row.trade_date, candles);
    const x = timeScale.timeToCoordinate(row.trade_date);
    const y = candles.priceToCoordinate(Number(row.close));
    if (x !== null && y !== null && typeof root._updateChartTooltip === "function") {
      root._updateChartTooltip({ point: { x, y }, time: row.trade_date, seriesData: new Map() });
    }
  });
}

let documentBound = false;

function bindDocument() {
  if (documentBound) return;
  documentBound = true;
  document.addEventListener("click", (event) => {
    const openButton = event.target.closest("[data-quote-bottom-open]");
    if (openButton && openBottomPanel(openButton.dataset.quoteBottomOpen)) {
      event.preventDefault();
      return;
    }
    const jump = event.target.closest("[data-jump-date]");
    if (jump && jump.closest("[data-quote-bottom]")) jumpChartToDate(jump.dataset.jumpDate);
  });
  document.addEventListener("keydown", (event) => {
    if (event.key !== "Enter") return;
    const jump = event.target.closest && event.target.closest("tr[data-jump-date]");
    if (jump && jump.closest("[data-quote-bottom]")) jumpChartToDate(jump.dataset.jumpDate);
  });
  // 桌面上「财务」按钮改开底部面板：捕获阶段先拦下，原来的弹窗处理（modals.js，冒泡阶段）就不会触发。
  document.addEventListener("click", (event) => {
    const financials = event.target.closest("[data-quote-financials-open]");
    if (!financials || !desktop()) return;
    if (!openBottomPanel("financials")) return;
    event.preventDefault();
    event.stopPropagation();
  }, true);
  window.addEventListener("resize", () => {
    const panel = document.querySelector("[data-quote-bottom]");
    if (panel) applyState(panel, readState());
  });
}

export function initializeQuoteBottomPanel() {
  const panel = document.querySelector("[data-quote-bottom]");
  if (!panel) return;
  bindDocument();
  if (panel.dataset.bottomBound) return;
  panel.dataset.bottomBound = "true";
  applyState(panel, readState());

  panel.addEventListener("click", (event) => {
    const tabButton = event.target.closest("[data-quote-bottom-tab]");
    if (tabButton) {
      const state = readState();
      const tab = tabButton.dataset.quoteBottomTab;
      setState(state.open && state.tab === tab ? { open: false } : { open: true, tab });
      return;
    }
    if (event.target.closest("[data-quote-bottom-toggle]")) setState({ open: !readState().open });
  });

  const handle = panel.querySelector("[data-quote-bottom-resize]");
  if (handle) {
    handle.addEventListener("pointerdown", (event) => {
      if (!panel.classList.contains("is-open")) return;
      event.preventDefault();
      const startY = event.clientY;
      const startHeight = panel.getBoundingClientRect().height;
      let height = startHeight;
      handle.setPointerCapture(event.pointerId);
      panel.classList.add("is-resizing");
      const move = (moveEvent) => {
        height = Math.min(maxHeight(), Math.max(MIN_HEIGHT, startHeight + (startY - moveEvent.clientY)));
        panel.style.setProperty("--quote-bottom-h", `${Math.round(height)}px`);
      };
      const up = () => {
        handle.removeEventListener("pointermove", move);
        handle.removeEventListener("pointerup", up);
        handle.removeEventListener("pointercancel", up);
        panel.classList.remove("is-resizing");
        setState({ height: Math.round(height) });
      };
      handle.addEventListener("pointermove", move);
      handle.addEventListener("pointerup", up);
      handle.addEventListener("pointercancel", up);
    });
  }
}
