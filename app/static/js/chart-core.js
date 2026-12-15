import { isoWeekMonday } from "./shared/week-key.js";
import {
  renderTrendlines, positionTrendlines,
  exitAnyTrendlineDrawingMode, clearMeasurementVisuals, closeNoteTextEditor,
} from "./quote/drawing-tools.js";
import { computeKeyLevels } from "./quote/key-levels.js";
import {
  buildExecutionFlags, buildExecutionDots, positionExecutionMarkers,
  getExecutionPopover, hideExecutionPopover, showExecutionPopover,
} from "./quote/execution-markers.js";
import {
  positionPlanDayMarkers, getPlanDayPopover, hidePlanDayPopover, showPlanDayPopover,
} from "./quote/plan-day-markers.js";
import {
  positionDragonTigerMarkers, getDragonTigerPopover, hideDragonTigerPopover, showDragonTigerPopover,
} from "./quote/dragon-tiger-markers.js";
import {
  ANOMALY_ICON_PATH, positionAnomalyMarkers, getAnomalyPopover, hideAnomalyPopover, showAnomalyPopover,
} from "./quote/anomaly-markers.js";
import { positionExtremeMarkers } from "./quote/extreme-markers.js";
import { getEmaPeriods, getActiveEmaSlots, setActiveEmaSlots } from "./quote/ema-settings.js";
import { getMacdEnabled, setMacdEnabled } from "./quote/macd-settings.js";
import { getIndicators, updateIndicator, removeIndicator, getPaneFactors, savePaneFactors, getMacdParams, setIndicatorAnchor } from "./quote/indicator-store.js";
import { startAnchorPick, renderAnchorFlags } from "./quote/anchor-picker.js";
import { dateToUnix } from "./quote/indicator-anchors.js";
import { createChipOverlay } from "./quote/chip-overlay.js";
import { getChipsEnabled } from "./quote/chip-settings.js";

// 浮动图例的指标行是展开还是收起（默认收起）。
const LEGEND_EXPANDED_KEY = "warroom.legendExpanded";
function readLegendExpanded() {
  try { return localStorage.getItem(LEGEND_EXPANDED_KEY) === "1"; } catch (_) { return false; }
}
function saveLegendExpanded(expanded) {
  try { localStorage.setItem(LEGEND_EXPANDED_KEY, expanded ? "1" : "0"); } catch (_) {}
}

// 当天开高低收显示在哪：左上角图例（"legend"，默认）或跟随鼠标的浮框（"follow"）。
const QUOTE_INFO_MODE_KEY = "warroom.quoteInfoMode";
function readQuoteInfoFollow() {
  try { return localStorage.getItem(QUOTE_INFO_MODE_KEY) === "follow"; } catch (_) { return false; }
}
function saveQuoteInfoFollow(follow) {
  try { localStorage.setItem(QUOTE_INFO_MODE_KEY, follow ? "follow" : "legend"); } catch (_) {}
}

// 指标画图程序（连带 90KB 的 Quant Terminal 指标库）只有专业看盘页用得到，
// 所以按需加载：首次画图时还没加载完就先画 K 线和成交量，加载完再重画一次。
let indicatorRenderer = null;
let indicatorRendererPromise = null;
function loadIndicatorRenderer() {
  if (!indicatorRendererPromise) {
    indicatorRendererPromise = import("./quote/indicator-renderer.js").then((module) => {
      indicatorRenderer = module;
      return module;
    });
  }
  return indicatorRendererPromise;
}

// 龙虎榜 and 异动 popovers each add a document mousedown/keydown pair on
// every draw; dropping them on redraw/teardown keeps redraws from piling up
// listeners (the 龙虎榜 pair used to be left behind).
function removeDayBadgePopoverHandlers(root) {
  [
    ["_dragonTigerPopoverOutsideHandler", "_dragonTigerPopoverEscapeHandler"],
    ["_anomalyPopoverOutsideHandler", "_anomalyPopoverEscapeHandler"],
  ].forEach(([outsideKey, escapeKey]) => {
    if (root[outsideKey]) document.removeEventListener("mousedown", root[outsideKey]);
    if (root[escapeKey]) document.removeEventListener("keydown", root[escapeKey]);
    root[outsideKey] = null;
    root[escapeKey] = null;
  });
}

// Switching tickers replaces the whole quote panel region's HTML (see
// switchQuoteTicker in quote/watchlist.js) — the OLD [data-stock-chart] root
// this drew into gets discarded that way, never by drawStockChart running
// again on it, so its own EMA/window-toggle teardown further down (which
// only fires when drawStockChart IS called again on the SAME root) never
// gets a chance to run for it. Left alone, every single switch abandons a
// live Lightweight Charts instance AND the two listeners bound on `document`
// near the execution-popover setup below — document itself is what keeps
// those alive forever once bound, and with them everything their closures
// capture (the old canvas, the old candle data, the library's whole
// per-instance internal state) — which is exactly why memory and CPU climb
// the longer a browsing session goes on, one abandoned chart per stock
// looked at. This registry lets initializeStockCharts (see quote/chart-
// toolbar.js) sweep up any root that's no longer actually in the document on
// every call — it reruns after every page-wide async-region reload (not
// just a ticker switch), so this catches every path that can orphan one,
// not just this file's own.
const trackedChartRoots = new Set();

// 关键价位/画线工具/价格范围's flyout-close and Delete-key handlers (bound in
// quote/chart-toolbar.js) are each bound to `document` exactly ONCE per root
// (guarded by a dataset flag on the specific group element, so a same-root
// redraw never re-adds them) — which is exactly why they were never a
// problem for EMA/window/MACD toggling, only for a root getting discarded
// wholesale on a ticker switch. Recording each one here as it's bound lets
// disposeOrphanedCharts remove every one of them generically instead of
// needing its own named property and its own removal line per call site.
export function trackDocListener(root, type, handler) {
  document.addEventListener(type, handler);
  (root._docListeners || (root._docListeners = [])).push({ type, handler });
}

export function disposeOrphanedCharts() {
  trackedChartRoots.forEach((root) => {
    if (document.contains(root)) return;
    if (root._stockChart) {
      try { root._stockChart.remove(); } catch (_) { /* already gone */ }
      root._stockChart = null;
    }
    if (root._stockChartResizeObserver) {
      root._stockChartResizeObserver.disconnect();
      root._stockChartResizeObserver = null;
    }
    if (root._docListeners) {
      root._docListeners.forEach(({ type, handler }) => document.removeEventListener(type, handler));
      root._docListeners = null;
    }
    if (root._executionPopoverOutsideHandler) {
      document.removeEventListener("mousedown", root._executionPopoverOutsideHandler);
      document.removeEventListener("keydown", root._executionPopoverEscapeHandler);
      root._executionPopoverOutsideHandler = null;
      root._executionPopoverEscapeHandler = null;
    }
    if (root._planDayPopoverOutsideHandler) {
      document.removeEventListener("mousedown", root._planDayPopoverOutsideHandler);
      document.removeEventListener("keydown", root._planDayPopoverEscapeHandler);
      root._planDayPopoverOutsideHandler = null;
      root._planDayPopoverEscapeHandler = null;
    }
    removeDayBadgePopoverHandlers(root);
    trackedChartRoots.delete(root);
  });
}

// Redraws just the 关键价位 price lines on the EXISTING candlestick series,
// without touching the chart/pane at all — no chart.remove()+recreate, so
// the current pan/zoom (and everything else about the chart) is physically
// untouched, not just restored-after-the-fact. drawStockChart itself calls
// this too (see the 关键价位 section below) so there's one code path either
// way; the checkbox toggle handler in quote/chart-toolbar.js calls this
// directly instead of the full drawStockChart, since toggling which
// reference lines are visible never needs a full chart rebuild.
export function applyKeyLevelLines(root) {
  const candles = root._candlesSeries;
  const library = window.LightweightCharts;
  if (!candles || !library) return;
  (root._keyLevelLines || []).forEach((line) => {
    try { candles.removePriceLine(line); } catch (_) { /* series already gone */ }
  });
  const activeKeyLevels = (root.dataset.stockKeylevelsCurrent || "").split(",").filter(Boolean);
  root._keyLevelLines = computeKeyLevels(root._allRows || [], activeKeyLevels).map((level) => candles.createPriceLine({
    price: level.price,
    color: level.color,
    lineWidth: 1,
    lineStyle: library.LineStyle.Dotted,
    axisLabelVisible: true,
    title: level.label,
  }));
}

function resampleWeekly(dailyRows) {
  // Bucket by ISO week (Monday start), labeling each weekly bar with its
  // week's last trading day so it still sorts/plots as a valid business date.
  const buckets = new Map();
  dailyRows.forEach((row) => {
    const key = isoWeekMonday(row.trade_date);
    const existing = buckets.get(key);
    if (!existing) {
      buckets.set(key, {
        trade_date: row.trade_date, open: Number(row.open), high: Number(row.high),
        low: Number(row.low), close: Number(row.close),
        amount: Number(row.amount || 0), volume: Number(row.volume || 0),
      });
    } else {
      existing.trade_date = row.trade_date;
      existing.high = Math.max(existing.high, Number(row.high));
      existing.low = Math.min(existing.low, Number(row.low));
      existing.close = Number(row.close);
      existing.amount += Number(row.amount || 0);
      existing.volume += Number(row.volume || 0);
    }
  });
  const weekly = Array.from(buckets.values()).sort((a, b) => a.trade_date.localeCompare(b.trade_date));
  let previousClose = null;
  weekly.forEach((bar) => {
    bar.prev_close = previousClose;
    bar.change_pct = previousClose ? (bar.close / previousClose - 1) * 100 : null;
    previousClose = bar.close;
  });
  return weekly;
}

function nextWeekdayDate(dateStr) {
  const date = new Date(`${dateStr}T00:00:00Z`);
  do { date.setUTCDate(date.getUTCDate() + 1); } while (date.getUTCDay() === 0 || date.getUTCDay() === 6);
  return date.toISOString().slice(0, 10);
}

// Synthetic "whitespace" dates appended after the real data so the chart's
// own coordinate mapping (coordinateToTime/timeToCoordinate) stays valid all
// the way to the right edge of the canvas, not just up to the last real bar —
// otherwise every drawing tool (trend line, channel, measure) silently
// refuses to place a point anywhere past the last candle. Approximate —
// weekday-skipping only, no exchange holiday calendar — since these dates
// never hold real data, just reserve valid columns on the time axis.
function buildFutureWhitespaceDates(lastDate, count, period) {
  const dates = [];
  let cursor = lastDate;
  for (let i = 0; i < count; i++) {
    if (period === "week") {
      const date = new Date(`${cursor}T00:00:00Z`);
      date.setUTCDate(date.getUTCDate() + 7);
      cursor = date.toISOString().slice(0, 10);
    } else {
      cursor = nextWeekdayDate(cursor);
    }
    dates.push(cursor);
  }
  return dates;
}

// Same "seed with the first close, no SMA warm-up" convention as the EMA5/13/20/60
// lines above, applied twice (fast/slow EMA -> DIF, then EMA of DIF -> DEA).
// ADR%（平均日波动幅度）：最近 ADR_PERIOD 天每天"最高 ÷ 最低"的平均值减 1，
// 按日期存。只用于日K（左上角行情和跟随鼠标的提示框共用）；凑不满的日子没有值。
const ADR_PERIOD = 20;
function computeAdrByDate(rows) {
  const out = new Map();
  let sum = 0;
  let count = 0;
  const ratio = (row) => {
    const high = Number(row?.high);
    const low = Number(row?.low);
    return Number.isFinite(high) && Number.isFinite(low) && low > 0 ? high / low : NaN;
  };
  for (let i = 0; i < rows.length; i += 1) {
    const value = ratio(rows[i]);
    if (Number.isFinite(value)) { sum += value; count += 1; }
    if (i >= ADR_PERIOD) {
      const dropped = ratio(rows[i - ADR_PERIOD]);
      if (Number.isFinite(dropped)) { sum -= dropped; count -= 1; }
    }
    if (i >= ADR_PERIOD - 1 && count === ADR_PERIOD) out.set(String(rows[i].trade_date), (sum / ADR_PERIOD - 1) * 100);
  }
  return out;
}

function computeMacd(rows, fastPeriod = 12, slowPeriod = 26, signalPeriod = 9) {
  const ema = (values, period) => {
    const alpha = 2 / (period + 1);
    let current = values[0];
    return values.map((value, index) => {
      current = index === 0 ? value : (value * alpha) + (current * (1 - alpha));
      return current;
    });
  };
  const closes = rows.map((row) => Number(row.close));
  const fastEma = ema(closes, fastPeriod);
  const slowEma = ema(closes, slowPeriod);
  const dif = fastEma.map((value, index) => value - slowEma[index]);
  const dea = ema(dif, signalPeriod);
  return rows.map((row, index) => ({
    time: row.trade_date, dif: dif[index], dea: dea[index], histogram: (dif[index] - dea[index]) * 2,
  }));
}

export function drawStockChart(root) {
  const canvas = root.querySelector("[data-stock-chart-canvas]");
  const tooltip = root.querySelector("[data-stock-chart-tooltip]");
  const dataNode = root.querySelector("[data-stock-chart-data]");
  if (!canvas || !dataNode) return;

  // Loaded rows persist on the element across redraws (EMA/window toggles)
  // so scroll-back "load more history" isn't lost when the chart rebuilds.
  if (!root._allRows) {
    let initial = [];
    try { initial = JSON.parse(dataNode.textContent || "[]"); } catch (_) { initial = []; }
    root._allRows = initial
      .filter((row) => row && row.trade_date && Number.isFinite(Number(row.close)))
      .sort((left, right) => String(left.trade_date).localeCompare(String(right.trade_date)));
  }
  const period = root.dataset.stockPeriodCurrent || "day";
  const rows = period === "week" ? resampleWeekly(root._allRows) : root._allRows;

  // How far past the last real bar every drawing tool can place a point —
  // see buildFutureWhitespaceDates above. Daily list is independent of the
  // current day/week toggle since countTradingDaysBetween always counts by
  // day (it reads root._allRows directly, never the resampled weekly rows).
  const FUTURE_WHITESPACE_COUNT = 80;
  const futureDates = rows.length
    ? buildFutureWhitespaceDates(rows[rows.length - 1].trade_date, FUTURE_WHITESPACE_COUNT, period)
    : [];
  root._futureWhitespaceDates = futureDates;
  root._dailyFutureTradingDates = root._allRows.length
    ? buildFutureWhitespaceDates(root._allRows[root._allRows.length - 1].trade_date, FUTURE_WHITESPACE_COUNT, "day")
    : [];

  const executionsNode = root.querySelector("[data-stock-chart-executions]");
  if (!root._executionFlags) {
    let executions = [];
    try { executions = JSON.parse(executionsNode?.textContent || "[]"); } catch (_) { executions = []; }
    root._executionFlags = buildExecutionFlags(executions);
    root._executionDots = buildExecutionDots(executions);
  }
  const planDaysNode = root.querySelector("[data-stock-chart-plan-days]");
  if (!root._planDayMarkers) {
    let planDays = [];
    try { planDays = JSON.parse(planDaysNode?.textContent || "[]"); } catch (_) { planDays = []; }
    root._planDayMarkers = planDays;
  }
  const dragonTigerNode = root.querySelector("[data-stock-chart-dragon-tiger]");
  if (!root._dragonTigerMarkers) {
    let dragonTigerEvents = [];
    try { dragonTigerEvents = JSON.parse(dragonTigerNode?.textContent || "[]"); } catch (_) { dragonTigerEvents = []; }
    root._dragonTigerMarkers = dragonTigerEvents;
  }
  const anomaliesNode = root.querySelector("[data-stock-chart-anomalies]");
  if (!root._anomalyMarkers) {
    let anomalyEvents = [];
    try { anomalyEvents = JSON.parse(anomaliesNode?.textContent || "[]"); } catch (_) { anomalyEvents = []; }
    root._anomalyMarkers = anomalyEvents;
  }
  const trendlinesNode = root.querySelector("[data-stock-chart-trendlines]");
  if (!root._trendlines) {
    let trendlines = [];
    try { trendlines = JSON.parse(trendlinesNode?.textContent || "[]"); } catch (_) { trendlines = []; }
    root._trendlines = trendlines;
  }
  const vcpNode = root.querySelector("[data-stock-chart-vcp]");
  if (root._vcpMatch === undefined) {
    let vcpMatch = null;
    try { vcpMatch = JSON.parse(vcpNode?.textContent || "null"); } catch (_) { vcpMatch = null; }
    root._vcpMatch = vcpMatch;
  }
  const positionCost = Number(root.dataset.stockCost);
  const positionQuantity = Number(root.dataset.stockPositionQuantity);
  // Overlay/indicator toggles (关键价位, EMA, MACD, ...) all redraw the whole
  // chart rather than mutating it in place, since Lightweight Charts has no
  // cheap way to add/remove a price-line set without touching the series.
  // Without this, every one of those toggles silently snapped the view back
  // to the default window preset, discarding whatever the user had panned
  // or zoomed to — jarring enough that it read as a bug, not a redraw.
  // Callers that genuinely want a fresh view (the window-preset buttons,
  // the day/week toggle) opt back into the reset via root._resetChartView.
  const previousLogicalRange = root._stockChart ? root._stockChart.timeScale().getVisibleLogicalRange() : null;
  if (root._stockChartResizeObserver) {
    root._stockChartResizeObserver.disconnect();
    root._stockChartResizeObserver = null;
  }
  if (root._stockChartPriceAxisDragHandler) {
    canvas.removeEventListener("mousemove", root._stockChartPriceAxisDragHandler);
    root._stockChartPriceAxisDragHandler = null;
  }
  if (root._executionPopoverOutsideHandler) {
    document.removeEventListener("mousedown", root._executionPopoverOutsideHandler);
    document.removeEventListener("keydown", root._executionPopoverEscapeHandler);
    root._executionPopoverOutsideHandler = null;
    root._executionPopoverEscapeHandler = null;
  }
  hideExecutionPopover(root);
  if (root._planDayPopoverOutsideHandler) {
    document.removeEventListener("mousedown", root._planDayPopoverOutsideHandler);
    document.removeEventListener("keydown", root._planDayPopoverEscapeHandler);
    root._planDayPopoverOutsideHandler = null;
    root._planDayPopoverEscapeHandler = null;
  }
  hidePlanDayPopover(root);
  removeDayBadgePopoverHandlers(root);
  hideDragonTigerPopover(root);
  hideAnomalyPopover(root);
  if (root._drawingMode) exitAnyTrendlineDrawingMode(root);
  if (root._anchorPick) root._anchorPick.cancel();
  closeNoteTextEditor(root);
  clearMeasurementVisuals(root);
  if (root._stockChart) {
    root._stockChart.remove();
    root._stockChart = null;
  }
  canvas.replaceChildren();
  const markerLayer = root.querySelector("[data-stock-chart-markers]");
  if (markerLayer) markerLayer.replaceChildren();
  const linesLayer = root.querySelector("[data-stock-chart-lines]");
  if (linesLayer) linesLayer.replaceChildren();

  const library = window.LightweightCharts;
  if (!rows.length || !library?.createChart || !library.CandlestickSeries || !library.HistogramSeries || !library.LineSeries) {
    root.classList.add("library-unavailable");
    const fallback = document.createElement("div");
    fallback.className = "stock-chart-fallback";
    fallback.innerHTML = "<b>图表组件暂未加载</b><small>行情数据仍可在下方的“数据明细”中查看。</small>";
    canvas.appendChild(fallback);
    return;
  }
  root.classList.remove("library-unavailable");

  // Window presets are calibrated in daily-bar counts; scale down for weekly
  // bars (~5 trading days/week) so "6个月" still means roughly 6 months either way.
  const rawWindowSize = Number(root.dataset.stockWindowCurrent || 60);
  const windowSize = period === "week" ? Math.max(8, Math.round(rawWindowSize / 5)) : rawWindowSize;
  const rowByDate = new Map(rows.map((row) => [String(row.trade_date), row]));
  const adrByDate = period === "week" ? null : computeAdrByDate(rows);
  const adrText = (date) => { const adr = adrByDate?.get(String(date)); return Number.isFinite(adr) ? `${adr.toFixed(2)}%` : "—"; };
  // Periods are user-editable per slot (see quote/ema-settings.js and
  // chart-toolbar.js's double-click-to-edit) — colors and the on/off toggle
  // set are keyed by SLOT (1st/2nd/3rd/4th line), never by the period number
  // itself, so changing a slot's period can't orphan its color or toggle
  // state.
  const emaPeriods = getEmaPeriods();
  const activeEmaSlots = new Set(getActiveEmaSlots());
  const emaColorsBySlot = ["#f5b84b", "#3bc6e8", "#a78bfa", "#ec4899"];
  const emaValues = new Map();
  emaPeriods.forEach((period, slot) => {
    const alpha = 2 / (period + 1);
    let current = Number(rows[0].close);
    const series = rows.map((row, index) => {
      const close = Number(row.close);
      current = index === 0 ? close : (close * alpha) + (current * (1 - alpha));
      return { time: row.trade_date, value: current };
    });
    emaValues.set(slot, series);
  });
  const lightTheme = document.body.dataset.theme === "light";
  const upColor = "#ef5350";
  const downColor = "#26a69a";
  const textColor = lightTheme ? "#607087" : "#8ea0b8";
  const gridColor = lightTheme ? "rgba(91,112,137,.12)" : "rgba(126,151,178,.10)";
  const borderColor = lightTheme ? "rgba(91,112,137,.22)" : "rgba(126,151,178,.20)";
  // 个股跟踪's quick-glance chart (stock_market_data.html) opts out of
  // zoom entirely via this attribute -- it's meant as a "look at roughly
  // what happened" reference, not a real analysis tool (that's what 专业
  // 看盘's own chart, sharing this exact same drawStockChart, is for).
  // Panning (handleScroll) stays on either way; only handleScale (wheel
  // zoom, pinch zoom, axis-drag zoom) is affected.
  const zoomLocked = root.hasAttribute("data-stock-chart-lock-zoom");
  // Overridable via data-stock-chart-font-size, same override pattern as
  // data-stock-chart-top-margin below -- the print exports' compact,
  // fixed-height charts read better with a smaller axis label size than
  // Lightweight Charts' own default (12), which 专业看盘/个股跟踪 keep as-is.
  const axisFontSize = Number(root.dataset.stockChartFontSize) || 12;
  // data-stock-chart-hide-logo: same idea, print-only -- the TradingView
  // attribution watermark is just a toggle Lightweight Charts ships (this
  // build is Apache 2.0, no license requirement to keep it on screen),
  // and it eats real space on an already-compact print card. 专业看盘/
  // 个股跟踪 don't set this attribute, so they keep showing it as before.
  const showAttribution = !root.hasAttribute("data-stock-chart-hide-logo");
  // 专业看盘的终端布局：成交量单独一个副图、指标走通用框架、副图可拖动调高度。
  // 其他页面（个股档案、指数、打印报告）共用这个函数，不带这个属性，行为不变。
  const terminal = root.hasAttribute("data-stock-chart-terminal");
  // 成交额单位：A 股是人民币"亿"；美股成交额是美元（成交均价 × 股数），标成"亿美元"，
  // 右侧刻度位置窄，写成"$xx亿"。
  const usd = root.dataset.stockCurrency === "USD";
  const amountUnit = usd ? "亿美元" : "亿";
  const chart = library.createChart(canvas, {
    autoSize: true,
    height: 420,
    layout: {
      background: { type: library.ColorType.Solid, color: "transparent" }, textColor, attributionLogo: showAttribution, fontSize: axisFontSize,
      ...(terminal ? { panes: { separatorColor: borderColor, separatorHoverColor: lightTheme ? "rgba(91,112,137,.45)" : "rgba(126,151,178,.45)", enableResize: true } } : {}),
    },
    grid: { vertLines: { color: gridColor }, horzLines: { color: gridColor } },
    crosshair: { mode: library.CrosshairMode.Normal },
    rightPriceScale: { borderColor },
    timeScale: { borderColor, timeVisible: false, rightOffset: 3, barSpacing: 8, minBarSpacing: 3, lockVisibleTimeRangeOnResize: true },
    handleScroll: { mouseWheel: true, pressedMouseMove: true, horzTouchDrag: true, vertTouchDrag: false },
    handleScale: zoomLocked ? false : { axisPressedMouseMove: true, mouseWheel: true, pinch: true },
    localization: { locale: "zh-CN" },
  });
  const candles = chart.addSeries(library.CandlestickSeries, {
    upColor, downColor, borderUpColor: upColor, borderDownColor: downColor,
    wickUpColor: upColor, wickDownColor: downColor,
    priceFormat: { type: "price", precision: 2, minMove: 0.01 },
  });
  root._candlesSeries = candles;
  // The day/week-resampled rows actually plotted on this series -- distinct
  // from root._allRows (always daily) since a time passed to
  // chart.setCrosshairPosition() must match an actual point on the series,
  // which in week view is a resampled week-ending date, not a daily one.
  root._plottedRows = rows;
  const volume = terminal
    ? chart.addSeries(library.HistogramSeries, {
      priceFormat: { type: "custom", minMove: 1, formatter: (value) => `${usd ? "$" : ""}${(value / 100000000).toFixed(value >= 1e9 ? 0 : 1)}亿` },
      priceLineVisible: false, lastValueVisible: false,
    }, 1)
    : chart.addSeries(library.HistogramSeries, {
      priceFormat: { type: "volume" }, priceScaleId: "volume", priceLineVisible: false, lastValueVisible: false,
    });
  // top was 0.08 -- shrunk to leave less dead space above the highest
  // candle (the 当日计划/龙虎榜 marker row already sits right at the very
  // top of this same margin, so a smaller margin brings both the markers
  // and the candles themselves closer to the pane's top edge together).
  // Overridable via data-stock-chart-top-margin: the print exports' shorter,
  // fixed-height (no pan/zoom) charts need more headroom here than that --
  // a 卖出/当日做T flag sits ~30px above its candle's high (see
  // positionExecutionMarkers), and 5% of a short print chart's height can
  // be less than that, clipping the flag against the shell's overflow:
  // hidden when a candle's high lands near the top of the visible range.
  const topMargin = Number(root.dataset.stockChartTopMargin) || 0.05;
  candles.priceScale().applyOptions({ scaleMargins: { top: topMargin, bottom: terminal ? 0.04 : 0.28 } });
  volume.priceScale().applyOptions({ scaleMargins: terminal ? { top: 0.12, bottom: 0 } : { top: 0.76, bottom: 0 } });
  // 阳线/阴线 is normally decided by the bar's OWN open vs close — that's
  // what makes the candle body's shape mean anything (open below close
  // really did rise intraday, whatever yesterday's close was). The one case
  // that breaks down is a straight-line 涨停/跌停: it gaps straight to the
  // limit and never trades again all session, so open===close exactly —
  // there is no body, no intraday move to color by at all, and defaulting
  // to "up" (Lightweight Charts' own built-in tie-break) renders a 跌停 day
  // red. Only THAT no-body case falls back to comparing against the
  // previous close instead — every ordinary day keeps using its own
  // open/close, same as before. A small tolerance (not exact float
  // equality) covers rounding noise in the forward-adjusted price series.
  const barIsUp = (row) => {
    const open = Number(row.open);
    const close = Number(row.close);
    if (Math.abs(close - open) >= 0.005) return close >= open;
    if (row.change_pct === null || row.change_pct === undefined) return close >= open;
    return Number(row.change_pct) >= 0;
  };
  candles.setData([
    ...rows.map((row) => {
      const up = barIsUp(row);
      const color = up ? upColor : downColor;
      return {
        time: row.trade_date, open: Number(row.open), high: Number(row.high), low: Number(row.low), close: Number(row.close),
        color, borderColor: color, wickColor: color,
      };
    }),
    ...futureDates.map((date) => ({ time: date })),
  ]);
  volume.setData(rows.map((row) => ({
    time: row.trade_date,
    value: Number(row.amount || 0),
    color: barIsUp(row) ? "rgba(239,83,80,.56)" : "rgba(38,166,154,.56)",
  })));
  emaPeriods.forEach((period, slot) => {
    if (!activeEmaSlots.has(slot + 1)) return;
    const emaLine = chart.addSeries(library.LineSeries, {
      color: emaColorsBySlot[slot],
      lineWidth: 1,
      priceLineVisible: false,
      lastValueVisible: false,
      crosshairMarkerVisible: false,
      // Lightweight Charts shows a price-scale title badge whenever `title`
      // is non-empty, independent of lastValueVisible — leave it unset so
      // the EMA toggle buttons above the chart stay the only EMA legend.
    });
    emaLine.setData(emaValues.get(slot));
  });

  let macdRows = null;
  if (getMacdEnabled() && !terminal) {
    macdRows = computeMacd(rows);
    const histogram = chart.addSeries(library.HistogramSeries, {
      priceLineVisible: false, lastValueVisible: false,
    }, 1);
    histogram.setData(macdRows.map((row) => ({
      time: row.time, value: row.histogram, color: row.histogram >= 0 ? upColor : downColor,
    })));
    const dif = chart.addSeries(library.LineSeries, {
      color: "#3bc6e8", lineWidth: 1, priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false,
    }, 1);
    dif.setData(macdRows.map((row) => ({ time: row.time, value: row.dif })));
    const dea = chart.addSeries(library.LineSeries, {
      color: "#f5b84b", lineWidth: 1, priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false,
    }, 1);
    dea.setData(macdRows.map((row) => ({ time: row.time, value: row.dea })));
    const macdPane = chart.panes()[1];
    if (macdPane) macdPane.setHeight(96);
  }

  // 专业看盘：MACD 和用户加的指标都交给通用框架画（indicator-renderer.js），
  // 主图 = 第 0 个 pane，成交量 = 第 1 个，之后每个副图指标各占一个。
  let indicatorDescriptors = [];
  if (terminal) {
    if (indicatorRenderer) {
      const specs = [
        ...(getMacdEnabled() ? [{ uid: "macd", id: "cn_macd", params: getMacdParams(), builtin: "macd" }] : []),
        ...getIndicators(),
      ];
      // 锚定 VWAP 这只股票没选过起点时的默认起点：打开这只股票时屏幕最左边那根 K 线，
      // 算一次就固定（root 跟着股票走，换股票才重算），左右拖图表不跟着变。
      if (!root._defaultAnchorDate && rows.length) {
        const visibleCount = Number.isFinite(windowSize) ? windowSize : rows.length;
        root._defaultAnchorDate = String(rows[Math.max(0, rows.length - visibleCount)].trade_date);
      }
      const result = indicatorRenderer.renderIndicators({
        chart, library, rows, candles, specs, startPane: 2, levelColor: borderColor, futureDates,
        ticker: root.dataset.stockTicker || "", defaultAnchorDate: root._defaultAnchorDate,
      });
      indicatorDescriptors = result.descriptors.map((item) => ({ ...item, builtin: item.spec.builtin || null }));
      if (result.barColors.size) {
        candles.setData([
          ...rows.map((row) => {
            const color = result.barColors.get(row.trade_date) || (barIsUp(row) ? upColor : downColor);
            return {
              time: row.trade_date, open: Number(row.open), high: Number(row.high), low: Number(row.low), close: Number(row.close),
              color, borderColor: color, wickColor: color,
            };
          }),
          ...futureDates.map((date) => ({ time: date })),
        ]);
      }
    } else {
      loadIndicatorRenderer().then(() => { if (root.isConnected) drawStockChart(root); }).catch(() => {});
    }
    const paneKeys = ["main", "volume", ...indicatorDescriptors.filter((item) => item.paneIndex > 0).map((item) => item.uid)];
    root._paneKeys = paneKeys;
    const savedFactors = getPaneFactors();
    const defaultFactors = { main: 1, volume: 0.18 };
    chart.panes().forEach((pane, index) => {
      const key = paneKeys[index];
      const factor = Number(savedFactors[key]);
      pane.setStretchFactor(Number.isFinite(factor) && factor > 0 ? factor : (defaultFactors[key] ?? 0.26));
    });
    // 拖动副图之间的分隔条后记住各副图的高度比例，换股票、刷新页面后保持。
    if (!canvas.dataset.paneFactorsBound) {
      canvas.dataset.paneFactorsBound = "true";
      canvas.addEventListener("pointerup", () => {
        const current = root._stockChart;
        const keys = root._paneKeys;
        if (!current || !keys) return;
        const patch = {};
        current.panes().forEach((pane, index) => { if (keys[index]) patch[keys[index]] = pane.getStretchFactor(); });
        savePaneFactors(patch);
        if (typeof root._positionPaneLegends === "function") root._positionPaneLegends();
      });
      canvas.addEventListener("pointermove", (event) => {
        if (event.buttons === 1 && typeof root._positionPaneLegends === "function") requestAnimationFrame(root._positionPaneLegends);
      });
    }
  }

  // Cost line is always this same neutral gold, never tied to profit/loss —
  // red/green there would collide with the candle's own up/down coloring and
  // read as "today's move" instead of "holding cost". Matches the footnote
  // legend swatch (.marker-cost), which was already gold.
  if (Number.isFinite(positionCost) && positionCost > 0) {
    candles.createPriceLine({
      price: positionCost,
      color: "#eab308",
      lineWidth: 1,
      lineStyle: library.LineStyle.Dashed,
      axisLabelVisible: true,
      title: "",
    });
  }

  // 关键价位: always derived from root._allRows (the raw daily bars), never
  // the possibly-weekly-resampled `rows` above, so these lines don't shift
  // depending on which candle period happens to be selected. Drawn via the
  // same in-place updater the checkbox toggle itself uses (see
  // applyKeyLevelLines below) rather than inline here, so there's exactly
  // one code path for "what key-level lines are currently on the chart".
  applyKeyLevelLines(root);

  // VCP收缩轨迹: a connected line through the swing points the screener
  // matched (see vcp_screener.py's analyze_vcp "pattern_path") — drawn as
  // its own sparse LineSeries so it lands at each pivot's real calendar
  // date regardless of the day/week period toggle, same reasoning as the
  // EMA lines above. Only present at all when this ticker is one of today's
  // VCP candidates (server-side match), so no per-ticker toggle is needed.
  if (root._vcpMatch && Array.isArray(root._vcpMatch.pattern_path) && root._vcpMatch.pattern_path.length > 1) {
    // Greyed out once the match hasn't re-confirmed on the most recent
    // scan(s) (see market_data.py's is_stale) — it already broke one way or
    // the other, so the line stays as a faded historical trace rather than
    // implying the setup is still live. A live price back at/above the pivot
    // (is_breakout) overrides that grey treatment even if it's stale by scan
    // date — this is the successful outcome the whole feature watches for,
    // so it gets the same bullish red the rest of the app already uses for
    // "up", not the neutral gold of a still-forming setup.
    const vcpColor = root._vcpMatch.is_breakout ? upColor : root._vcpMatch.is_stale ? "#8ea0b8" : "#f5b84b";
    const vcpLineStyle = root._vcpMatch.is_breakout
      ? library.LineStyle.Solid
      : root._vcpMatch.is_stale ? library.LineStyle.Dotted : library.LineStyle.Solid;
    const vcpLine = chart.addSeries(library.LineSeries, {
      color: vcpColor,
      lineWidth: 2,
      lineStyle: vcpLineStyle,
      priceLineVisible: false,
      lastValueVisible: false,
      crosshairMarkerVisible: false,
    });
    vcpLine.setData(root._vcpMatch.pattern_path.map((point) => ({ time: point.date, value: point.price })));
    if (Number.isFinite(root._vcpMatch.pivot_price) && root._vcpMatch.pivot_price > 0) {
      const vcpPivotSuffix = root._vcpMatch.is_breakout ? "(已突破)" : root._vcpMatch.is_stale ? "(已失效)" : "";
      candles.createPriceLine({
        price: root._vcpMatch.pivot_price,
        color: vcpColor,
        lineWidth: 1,
        lineStyle: library.LineStyle.Dashed,
        axisLabelVisible: true,
        title: `VCP临界点${vcpPivotSuffix}·${root._vcpMatch.contraction_count}次收缩`,
      });
    }
  }

  const total = rows.length;
  root._plottedBarCount = total;
  const visibleCount = Math.min(windowSize, total);
  if (previousLogicalRange && !root._resetChartView) {
    chart.timeScale().setVisibleLogicalRange(previousLogicalRange);
  } else {
    const rangeFrom = total - visibleCount - 1;
    let rangeTo = total + 1;
    // A freshly-IPO'd stock can have as few as one or two real bars —
    // without a floor here, setVisibleLogicalRange stretches those few bars
    // across the ENTIRE pane width, turning them into a couple of huge,
    // out-of-proportion rectangles instead of normal-looking candles. Pad
    // the far edge out into the future-whitespace bars already present in
    // the series (see FUTURE_WHITESPACE_COUNT above) so there's always at
    // least as much room on screen as whatever window is actually being
    // asked for right now (windowSize — the page's own default, e.g. 6个月
    // on the quote page, or an explicit preset the user clicked) — only
    // kicks in when the stock genuinely doesn't have that much history yet;
    // a stock with a long enough history is untouched either way.
    if (total < windowSize) rangeTo = rangeFrom + windowSize;
    chart.timeScale().setVisibleLogicalRange({ from: rangeFrom, to: rangeTo });
  }
  root._resetChartView = false;
  root._stockChart = chart;
  trackedChartRoots.add(root);

  // Bookmark-shaped B/S/T flags are drawn as absolutely-positioned DOM nodes
  // synced to the chart's own coordinate mapping, not native series markers —
  // Lightweight Charts only ships circle/square/arrow shapes.
  if (markerLayer) {
    // 区间最高/最低: always-on, no toggle — an arrow glued to whichever bar
    // currently holds the highest high / lowest low within the visible pan/
    // zoom window, price trailing to its right (same look as 同花顺/moomoo).
    // Created once here; positionExtremeMarkers (below, on every reposition)
    // recomputes which bar qualifies and moves these two nodes to match.
    const highNode = document.createElement("div");
    highNode.className = "stock-chart-extreme-marker";
    highNode.dataset.markerExtreme = "high";
    highNode.hidden = true;
    markerLayer.appendChild(highNode);
    const lowNode = document.createElement("div");
    lowNode.className = "stock-chart-extreme-marker";
    lowNode.dataset.markerExtreme = "low";
    lowNode.hidden = true;
    markerLayer.appendChild(lowNode);
    root._executionFlags.forEach((flag) => {
      const node = document.createElement("div");
      const above = flag.kind !== "buy";
      node.className = `stock-chart-marker ${above ? "point-down" : "point-up"} marker-${flag.kind}`;
      node.dataset.markerFlag = flag.trade_date;
      node.dataset.markerKind = flag.kind;
      node.textContent = flag.kind === "buy" ? "B" : flag.kind === "sell" ? "S" : "T";
      node.hidden = true;
      // Click shows what the flag is actually summarizing — the marker
      // layer itself is pointer-events:none (so it never blocks drawing
      // tools or chart panning), so each marker opts back in individually.
      node.addEventListener("click", (event) => {
        event.stopPropagation();
        const popover = getExecutionPopover(root);
        if (!popover.hidden && popover.dataset.forDate === flag.trade_date) {
          hideExecutionPopover(root);
          return;
        }
        showExecutionPopover(root, node, flag);
      });
      markerLayer.appendChild(node);
    });
    // The dot marks WHERE within that day's range the trade actually landed
    // (buy red, sell green), a distinct concern from the B/S/T flag above,
    // which only summarizes that a trade happened that day at all.
    (root._executionDots || []).forEach((dot) => {
      const node = document.createElement("div");
      node.className = `stock-chart-dot marker-dot-${dot.side}`;
      node.dataset.markerDot = dot.trade_date;
      node.dataset.dotPrice = String(dot.price);
      const qty = dot.legs.reduce((sum, leg) => sum + Number(leg.quantity), 0);
      const sideLabel = dot.side === "buy" ? "买入" : "卖出";
      node.title = `${dot.trade_date} ${sideLabel} ${qty} 股 · ${dot.price.toFixed(2)}`;
      node.hidden = true;
      markerLayer.appendChild(node);
    });
    root._executionPopoverOutsideHandler = (event) => {
      const popover = root._executionPopover;
      if (!popover || popover.hidden) return;
      if (event.target.closest(".stock-chart-marker") || event.target.closest(".execution-popover")) return;
      hideExecutionPopover(root);
    };
    root._executionPopoverEscapeHandler = (event) => {
      if (event.key === "Escape") hideExecutionPopover(root);
    };
    document.addEventListener("mousedown", root._executionPopoverOutsideHandler);
    document.addEventListener("keydown", root._executionPopoverEscapeHandler);
    // 当日计划 badge row: fixed to the top of the price pane (see
    // plan-day-markers.js's own comment for why not tied to price like the
    // B/S/T flags above), one per day this ticker was ever in 当日计划.
    (root._planDayMarkers || []).forEach((day) => {
      const node = document.createElement("div");
      node.className = "stock-chart-plan-day-marker";
      // Phosphor Icons' "flag-pennant-fill" (MIT licensed), inlined rather
      // than pulling in a whole icon font/CDN for one glyph -- colored via
      // fill="currentColor" so it follows .stock-chart-plan-day-marker's
      // own `color` (see app.css), same theme-aware pattern the rest of
      // this app's colors already use.
      node.innerHTML = '<svg viewBox="0 0 256 256" fill="currentColor" aria-hidden="true"><path d="M248,104a8,8,0,0,1-5.37,7.56L64,173.69V216a8,8,0,0,1-16,0V40a8,8,0,0,1,10.63-7.56l184,64A8,8,0,0,1,248,104Z"/></svg>';
      node.dataset.markerPlanDay = day.date;
      node.title = `${day.date} 当日计划`;
      node.hidden = true;
      node.addEventListener("click", (event) => {
        event.stopPropagation();
        const popover = getPlanDayPopover(root);
        if (!popover.hidden && popover.dataset.forDate === day.date) {
          hidePlanDayPopover(root);
          return;
        }
        showPlanDayPopover(root, node, day);
      });
      markerLayer.appendChild(node);
    });
    // 龙虎榜 badge row: shares 当日计划's own row by default (see app.css) --
    // only a date that has BOTH badges bumps this one down a row (.stacked),
    // so a lone 龙虎榜 day isn't left sitting at an oddly offset row with an
    // empty gap above it. Red/green follow that day's own net buy/sell, not
    // up/down price move.
    const planDayDates = new Set((root._planDayMarkers || []).map((day) => day.date));
    (root._dragonTigerMarkers || []).forEach((event) => {
      const node = document.createElement("div");
      // event.listings is sorted range_days-ascending (see
      // get_dragon_tiger_history) -- the 1-day/most-immediate disclosure
      // colors the marker when a date has more than one listing.
      const primaryListing = (event.listings && event.listings[0]) || {};
      const isBuy = (primaryListing.net_value || 0) >= 0;
      const stacked = planDayDates.has(event.trade_date) ? " stacked" : "";
      node.className = `stock-chart-dragon-tiger-marker ${isBuy ? "buy" : "sell"}${stacked}`;
      // Phosphor Icons' "fire" BOLD weight (MIT licensed) -- 龙虎榜/游资
      // activity is colloquially "热钱"/"很火" in A股 trading vernacular,
      // and bold weight is the one that stays legible at this marker's
      // small size (see the 持仓成本 marker's own comment below for why
      // fill/regular weights were rejected for this exact size class).
      node.innerHTML = '<svg viewBox="0 0 256 256" fill="currentColor" aria-hidden="true"><path d="M177.62,159.6a52,52,0,0,1-34,34,12.2,12.2,0,0,1-3.6.55,12,12,0,0,1-3.6-23.45,28,28,0,0,0,18.32-18.32,12,12,0,0,1,22.9,7.2ZM220,144a92,92,0,0,1-184,0c0-28.81,11.27-58.18,33.48-87.28a12,12,0,0,1,17.9-1.33L107.07,74.5,127,19.89a12,12,0,0,1,18.94-5.12C168.2,33.25,220,82.85,220,144Zm-24,0c0-41.71-30.61-78.39-52.52-99.29l-20.21,55.4a12,12,0,0,1-19.63,4.5L80.71,82.36C67,103.38,60,124.06,60,144a68,68,0,0,0,136,0Z"/></svg>';
      node.dataset.markerDragonTiger = event.trade_date;
      node.title = `${event.trade_date} 龙虎榜`;
      node.hidden = true;
      node.addEventListener("click", (clickEvent) => {
        clickEvent.stopPropagation();
        const popover = getDragonTigerPopover(root);
        if (!popover.hidden && popover.dataset.forDate === event.trade_date) {
          hideDragonTigerPopover(root);
          return;
        }
        showDragonTigerPopover(root, node, event);
      });
      markerLayer.appendChild(node);
    });
    // 异动 badge row: below whichever of 当日计划 / 龙虎榜 the same day
    // already has, so up to three badges stack without overlapping and a
    // lone 异动 day still sits on the top row. Red/green follow the day's
    // tag (a fall wins when a day has both, see get_anomaly_events).
    const dragonTigerDates = new Set((root._dragonTigerMarkers || []).map((event) => event.trade_date));
    (root._anomalyMarkers || []).forEach((event) => {
      const node = document.createElement("div");
      const row = (planDayDates.has(event.trade_date) ? 1 : 0) + (dragonTigerDates.has(event.trade_date) ? 1 : 0);
      const isDown = ((event.items && event.items[0]) || {}).direction === "down";
      node.className = `stock-chart-anomaly-marker ${isDown ? "down" : "up"} row-${row}`;
      node.innerHTML = `<svg viewBox="0 0 256 256" fill="currentColor" aria-hidden="true"><path d="${ANOMALY_ICON_PATH}"/></svg>`;
      node.dataset.markerAnomaly = event.trade_date;
      node.title = `${event.trade_date} 异动：${(event.items || []).map((item) => item.tag_name).join("、")}`;
      node.hidden = true;
      node.addEventListener("click", (clickEvent) => {
        clickEvent.stopPropagation();
        const popover = getAnomalyPopover(root);
        if (!popover.hidden && popover.dataset.forDate === event.trade_date) {
          hideAnomalyPopover(root);
          return;
        }
        showAnomalyPopover(root, node, event);
      });
      markerLayer.appendChild(node);
    });
    // 持仓成本 line terminus marker: the dashed cost line's own axis-label
    // badge (createPriceLine above) is drawn by the charting library
    // directly onto canvas, with no way to slot an icon inside it -- this
    // instead marks the line's own right end, a real DOM element like
    // every other marker on this layer, so it CAN carry an icon. Phosphor
    // Icons' "currency-jpy" BOLD weight (a bare stroke-style ¥, no circle
    // baked in) rather than the filled/circled variant -- a solid filled
    // glyph read as an indistinct blob at this marker's small size, and
    // the REGULAR weight's thinner stroke all but disappeared against the
    // candles; BOLD plus the marker's own CSS circle outline (app.css) is
    // what actually stays legible at 16px: an outlined coin, not a smudge.
    if (Number.isFinite(positionCost) && positionCost > 0) {
      const costMarker = document.createElement("div");
      costMarker.className = "stock-chart-cost-marker";
      costMarker.title = `持仓成本 ${positionCost}`;
      costMarker.innerHTML = '<svg viewBox="0 0 256 256" fill="currentColor" aria-hidden="true"><path d="M209.29,55.6l-56,68.4H176a12,12,0,0,1,0,24H140v16h36a12,12,0,0,1,0,24H140v28a12,12,0,0,1-24,0V188H80a12,12,0,0,1,0-24h36V148H80a12,12,0,0,1,0-24h22.68l-56-68.4A12,12,0,1,1,65.29,40.4L128,117.05,190.71,40.4a12,12,0,1,1,18.58,15.2Z"/></svg>';
      costMarker.hidden = true;
      markerLayer.appendChild(costMarker);
      root._costMarkerEl = costMarker;
    } else {
      root._costMarkerEl = null;
    }
    root._planDayPopoverOutsideHandler = (event) => {
      const popover = root._planDayPopover;
      if (!popover || popover.hidden) return;
      if (event.target.closest(".stock-chart-plan-day-marker") || event.target.closest(".plan-day-popover")) return;
      hidePlanDayPopover(root);
    };
    root._planDayPopoverEscapeHandler = (event) => {
      if (event.key === "Escape") hidePlanDayPopover(root);
    };
    document.addEventListener("mousedown", root._planDayPopoverOutsideHandler);
    document.addEventListener("keydown", root._planDayPopoverEscapeHandler);
    root._dragonTigerPopoverOutsideHandler = (event) => {
      const popover = root._dragonTigerPopover;
      if (!popover || popover.hidden) return;
      if (event.target.closest(".stock-chart-dragon-tiger-marker") || event.target.closest(".dragon-tiger-popover")) return;
      hideDragonTigerPopover(root);
    };
    root._dragonTigerPopoverEscapeHandler = (event) => {
      if (event.key === "Escape") hideDragonTigerPopover(root);
    };
    document.addEventListener("mousedown", root._dragonTigerPopoverOutsideHandler);
    document.addEventListener("keydown", root._dragonTigerPopoverEscapeHandler);
    root._anomalyPopoverOutsideHandler = (event) => {
      const popover = root._anomalyPopover;
      if (!popover || popover.hidden) return;
      if (event.target.closest(".stock-chart-anomaly-marker") || event.target.closest(".anomaly-popover")) return;
      hideAnomalyPopover(root);
    };
    root._anomalyPopoverEscapeHandler = (event) => {
      if (event.key === "Escape") hideAnomalyPopover(root);
    };
    document.addEventListener("mousedown", root._anomalyPopoverOutsideHandler);
    document.addEventListener("keydown", root._anomalyPopoverEscapeHandler);
  }
  if (linesLayer) renderTrendlines(root, chart, candles, linesLayer);
  if (markerLayer || linesLayer) {
    const reposition = () => {
      if (markerLayer) {
        positionExecutionMarkers(root, chart, candles, rowByDate);
        positionExtremeMarkers(root, chart, candles, rows);
        positionPlanDayMarkers(root, chart);
        positionDragonTigerMarkers(root, chart);
        positionAnomalyMarkers(root, chart);
        if (root._costMarkerEl) {
          const marker = root._costMarkerEl;
          const y = candles.priceToCoordinate(positionCost);
          marker.hidden = y === null;
          if (y !== null) {
            // markerLayer (this node's parent) is already CSS-positioned
            // flush against canvas -- every sibling marker in this same
            // layer (plan-day, extreme) places itself with the chart API's
            // RAW pixel coordinate, no canvas.offsetLeft/offsetTop added.
            // Adding it here (an earlier version of this code did) double
            // counts that offset and was the actual reason the marker kept
            // landing on top of the axis gutter no matter how the gap was
            // tuned. canvas.clientWidth also spans the WHOLE chart
            // container including the gutter, so subtract the gutter's own
            // live width (its last <td>'s offsetWidth -- always matches
            // what's actually on screen) to land just to its left.
            const axisCell = canvas.querySelector("table tr td:last-child");
            const axisWidth = axisCell ? axisCell.offsetWidth : 54;
            marker.style.left = `${canvas.clientWidth - axisWidth}px`;
            marker.style.top = `${y}px`;
          }
        }
      }
      if (linesLayer) positionTrendlines(root, chart, candles, linesLayer);
    };
    reposition();
    chart.timeScale().subscribeVisibleLogicalRangeChange(reposition);
    root._stockChartResizeObserver = new ResizeObserver(reposition);
    root._stockChartResizeObserver.observe(canvas);
    // Dragging the DATE axis fires subscribeVisibleLogicalRangeChange above,
    // so lines already track it live — but dragging the PRICE axis to
    // rescale the chart has no equivalent library event at all (it's not a
    // logical-range change, a resize, or a crosshair move over the pane).
    // Without this, every drawn line/label would sit frozen at its old
    // price-axis position while the candles themselves rescaled underneath
    // it, only catching up on the next unrelated click. mousemove with the
    // button held covers a price-axis drag the same brute-force way the
    // library's own internal drag handling does, since both live on this
    // same canvas element.
    root._stockChartPriceAxisDragHandler = (event) => {
      if (event.buttons !== 1) return;
      reposition();
    };
    canvas.addEventListener("mousemove", root._stockChartPriceAxisDragHandler);
  }

  wireLazyHistoryLoad(root, chart);


  // 专业看盘的左上角浮动图例（TradingView 式）：只有模板里放了
  // [data-stock-chart-legend] 的图表才有（目前只有 _quote_chart.html），
  // 其他页面共用 drawStockChart 但不受影响。显示鼠标所在那根 K 线的
  // 开高低收/涨跌幅/成交额和各条 EMA、MACD 的数值；鼠标离开图表时回到最新一根。
  const legendEl = root.querySelector("[data-stock-chart-legend]");
  let renderLegend = null;
  // 跟随鼠标模式：开高低收改由浮框显示，左上角图例只留标题和指标。
  let followMode = false;
  if (legendEl) {
    const legendKey = root.querySelector("[data-stock-chart-key]");
    legendEl.replaceChildren();
    const make = (tag, className, text) => {
      const node = document.createElement(tag);
      if (className) node.className = className;
      if (text !== undefined) node.textContent = text;
      return node;
    };
    const FLAG = '<svg viewBox="0 0 16 16" width="13" height="13" aria-hidden="true"><path d="M4 14V2.5" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/><path d="M4.6 2.8h7.6l-1.9 2.7 1.9 2.7H4.6z" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linejoin="round"/></svg>';
    const CLOSE = '<svg viewBox="0 0 16 16" width="13" height="13" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"><path d="M4 4l8 8M12 4l-8 8"/></svg>';
    const svgIcon = (path) => `<svg viewBox="0 0 16 16" width="13" height="13" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round">${path}</svg>`;
    const EYE = svgIcon('<path d="M1.5 8s2.4-4.5 6.5-4.5S14.5 8 14.5 8s-2.4 4.5-6.5 4.5S1.5 8 1.5 8z"/><circle cx="8" cy="8" r="1.8"/>');
    const EYE_OFF = svgIcon('<path d="M1.5 8s2.4-4.5 6.5-4.5c1.3 0 2.4.4 3.3 1M14.5 8s-2.4 4.5-6.5 4.5c-1.3 0-2.4-.4-3.3-1M2.5 13.5l11-11"/>');
    const GEAR = svgIcon('<circle cx="8" cy="8" r="2"/><path d="M8 1.8v1.6M8 12.6v1.6M1.8 8h1.6M12.6 8h1.6M3.6 3.6l1.1 1.1M11.3 11.3l1.1 1.1M3.6 12.4l1.1-1.1M11.3 4.7l1.1-1.1"/>');
    const panel = root.closest(".stock-history-panel") || root.parentElement;
    const rowIndexByDate = new Map(rows.map((row, index) => [String(row.trade_date), index]));
    const emaByDate = new Map();
    emaPeriods.forEach((emaPeriod, slot) => {
      emaByDate.set(slot, new Map(emaValues.get(slot).map((point) => [String(point.time), point.value])));
    });
    const fmt = (value, digits = 2) => (Number.isFinite(value) ? value.toFixed(digits) : "—");

    const mainRow = make("div", "stock-chart-legend-row stock-chart-legend-main");
    mainRow.append(make("span", "stock-chart-legend-title", `${root.dataset.stockName || ""} · ${period === "week" ? "周K" : "日K"}`));
    // ⓘ 紧跟在固定不变的标题后面：放在数值后面会随数值长短左右挪，
    // 鼠标一停上去就和十字光标互相触发、来回闪。
    if (legendKey) {
      mainRow.append(legendKey);
      if (!legendKey.dataset.hoverBound) {
        legendKey.dataset.hoverBound = "true";
        legendKey.addEventListener("mouseenter", () => { legendKey.open = true; });
        legendKey.addEventListener("mouseleave", () => { legendKey.open = false; });
      }
    }
    // ⓘ 旁边的开关：行情（开高低收…）显示在左上角，还是跟随鼠标的浮框。
    const MODE_CORNER = '<svg viewBox="0 0 16 16" width="12" height="12" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.3"><rect x="1.5" y="2.5" width="13" height="11" rx="1.5"/><rect x="3.5" y="4.5" width="5" height="3" rx=".6" fill="currentColor" stroke="none"/></svg>';
    const MODE_FOLLOW = '<svg viewBox="0 0 16 16" width="12" height="12" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linejoin="round"><path d="M2.5 2.5l4.2 10.5 1.6-4.3 4.3-1.6z"/><rect x="9.5" y="9.5" width="5" height="4" rx=".6" fill="currentColor" stroke="none"/></svg>';
    const modeButton = make("button", "stock-chart-legend-mode");
    modeButton.type = "button";
    const applyMode = (follow) => {
      followMode = follow;
      legendEl.classList.toggle("is-follow-mode", follow);
      modeButton.innerHTML = follow ? MODE_FOLLOW : MODE_CORNER;
      modeButton.title = follow ? "行情跟随鼠标显示（点一下改回左上角）" : "行情显示在左上角（点一下改为跟随鼠标）";
      modeButton.setAttribute("aria-label", modeButton.title);
      modeButton.setAttribute("aria-pressed", String(follow));
      if (!follow && tooltip) tooltip.hidden = true;
    };
    applyMode(readQuoteInfoFollow());
    modeButton.addEventListener("click", () => {
      const follow = !followMode;
      saveQuoteInfoFollow(follow);
      applyMode(follow);
    });
    mainRow.append(modeButton);
    const ohlcEl = make("span", "stock-chart-legend-ohlc");
    mainRow.append(ohlcEl);
    legendEl.append(mainRow);

    const toggleEmaSlot = (slotNumber) => {
      const selected = new Set(getActiveEmaSlots());
      if (selected.has(slotNumber)) selected.delete(slotNumber); else selected.add(slotNumber);
      setActiveEmaSlots([1, 2, 3, 4].filter((candidate) => selected.has(candidate)));
      (panel ? panel.querySelectorAll("[data-stock-ema-slot]") : []).forEach((button) => {
        const active = selected.has(Number(button.dataset.stockEmaSlot));
        button.classList.toggle("active", active);
        button.setAttribute("aria-pressed", String(active));
      });
      drawStockChart(root);
    };
    const emaValueEls = new Map();
    emaPeriods.forEach((emaPeriod, slot) => {
      const active = activeEmaSlots.has(slot + 1);
      const row = make("div", `stock-chart-legend-row stock-chart-legend-indicator${active ? "" : " is-off"}`);
      row.style.setProperty("--legend-color", emaColorsBySlot[slot]);
      row.append(make("span", "stock-chart-legend-name", `EMA${emaPeriod}`));
      const valueEl = make("span", "stock-chart-legend-value");
      row.append(valueEl);
      if (active) emaValueEls.set(slot, valueEl);
      const tools = make("span", "stock-chart-legend-tools");
      const eye = make("button", "stock-chart-legend-tool");
      eye.type = "button";
      eye.title = active ? `隐藏 EMA${emaPeriod}` : `显示 EMA${emaPeriod}`;
      eye.setAttribute("aria-label", eye.title);
      eye.innerHTML = active ? EYE : EYE_OFF;
      eye.addEventListener("click", () => toggleEmaSlot(slot + 1));
      const gear = make("button", "stock-chart-legend-tool");
      gear.type = "button";
      gear.title = `修改 EMA${emaPeriod} 的周期`;
      gear.setAttribute("aria-label", gear.title);
      gear.innerHTML = GEAR;
      gear.addEventListener("click", () => {
        const toolbarButton = panel ? panel.querySelector(`[data-stock-ema-slot="${slot + 1}"]`) : null;
        if (toolbarButton) toolbarButton.dispatchEvent(new MouseEvent("dblclick", { bubbles: true }));
      });
      tools.append(eye, gear);
      row.append(tools);
      legendEl.append(row);
    });

    // 指标行的按钮：👁 隐藏/显示，⚙ 改参数（第 6 阶段的设置窗口），✕ 移除。
    // MACD 是工具栏上那个开关打开的，✕ 等于把开关关掉。
    const setMacd = (enabled) => {
      setMacdEnabled(enabled);
      (panel ? panel.querySelectorAll("[data-stock-macd]") : []).forEach((button) => {
        button.classList.toggle("active", enabled);
        button.setAttribute("aria-pressed", String(enabled));
      });
      drawStockChart(root);
    };
    const toolButton = (title, icon, onClick) => {
      const button = make("button", "stock-chart-legend-tool");
      button.type = "button";
      button.title = title;
      button.setAttribute("aria-label", title);
      button.innerHTML = icon;
      button.addEventListener("click", onClick);
      return button;
    };
    const openSettings = (item) => {
      import("./quote/indicator-menu.js")
        .then((module) => module.openIndicatorSettings({
          spec: { ...item.spec, builtin: item.builtin }, redraw: () => drawStockChart(root),
          ticker: root.dataset.stockTicker || "", pickAnchor: () => root._startAnchorPick?.(item.uid, item.def),
        }))
        .catch(() => {});
    };
    const indicatorTools = (item) => {
      const tools = make("span", "stock-chart-legend-tools");
      if (item.builtin === "macd") {
        tools.append(
          toolButton(`修改 ${item.label} 的参数`, GEAR, () => openSettings(item)),
          toolButton(`关闭 ${item.label}`, CLOSE, () => setMacd(false)),
        );
        return tools;
      }
      tools.append(
        toolButton(item.hidden ? `显示 ${item.label}` : `隐藏 ${item.label}`, item.hidden ? EYE_OFF : EYE, () => {
          updateIndicator(item.uid, { hidden: !item.hidden });
          drawStockChart(root);
        }),
        ...(item.hasAnchors && !item.hidden ? [toolButton(`在 K 线上重新选 ${item.label.split(" ")[0]} 的起点`, FLAG, () => root._startAnchorPick?.(item.uid, item.def))] : []),
        toolButton(`修改 ${item.label} 的参数`, GEAR, () => openSettings(item)),
        toolButton(`移除 ${item.label}`, CLOSE, () => {
          removeIndicator(item.uid);
          drawStockChart(root);
        }),
      );
      return tools;
    };
    // 每个有数值的指标行：名字 + 各条输出的当前值（颜色和线一致）。
    const valueUpdaters = [];
    const indicatorRow = (item) => {
      const row = make("div", `stock-chart-legend-row stock-chart-legend-indicator${item.hidden || item.error ? " is-off" : ""}`);
      if (item.outputs.length === 1) row.style.setProperty("--legend-color", item.outputs[0].color);
      row.append(make("span", "stock-chart-legend-name", item.label));
      if (item.error) {
        row.append(make("span", "stock-chart-legend-error", item.error));
      } else if (!item.hidden) {
        const values = make("span", "stock-chart-legend-outputs");
        row.append(values);
        valueUpdaters.push((index) => {
          values.replaceChildren(...item.outputs.map((out) => {
            const value = out.values[index];
            const histClass = item.builtin === "macd" && out.label === "MACD" ? (value > 0 ? " up" : value < 0 ? " down" : "") : "";
            const span = make("span", `stock-chart-legend-output${histClass}`, item.outputs.length > 1 ? `${out.label} ${fmt(value, out.digits)}` : fmt(value, out.digits));
            if (!histClass) span.style.color = out.color;
            return span;
          }));
        });
      }
      row.append(indicatorTools(item));
      return row;
    };
    // 主图叠加的指标（布林带、均线类……）和隐藏/出错的指标，接在 EMA 行下面。
    const mainPaneItems = indicatorDescriptors.filter((item) => item.paneIndex === 0 || item.paneIndex === null);
    mainPaneItems.forEach((item) => legendEl.append(indicatorRow(item)));

    // 主图的指标行默认收起成一行紧凑摘要（TradingView 的做法），
    // 点 ▾ 展开成逐行显示（带 👁/⚙/✕），展开/收起会记住。
    const summaryUpdaters = [];
    const summaryValues = make("span", "stock-chart-legend-summary-values");
    const summaryItem = (name, color) => {
      const wrap = make("span", "stock-chart-legend-summary-item");
      if (color) wrap.style.setProperty("--legend-color", color);
      const value = make("span", "stock-chart-legend-value");
      wrap.append(make("span", "stock-chart-legend-name", name), value);
      summaryValues.append(wrap);
      return value;
    };
    emaPeriods.forEach((emaPeriod, slot) => {
      if (!activeEmaSlots.has(slot + 1)) return;
      const value = summaryItem(`EMA${emaPeriod}`, emaColorsBySlot[slot]);
      summaryUpdaters.push((index, key) => { value.textContent = fmt(emaByDate.get(slot).get(key)); });
    });
    mainPaneItems.filter((item) => !item.hidden && !item.error).forEach((item) => {
      const value = summaryItem(item.label.split(" ")[0], item.outputs.length === 1 ? item.outputs[0].color : null);
      summaryUpdaters.push((index) => {
        value.replaceChildren(...item.outputs.map((out) => {
          const span = make("span", "", fmt(out.values[index], out.digits));
          span.style.color = out.color;
          return span;
        }));
      });
    });
    const hasCollapsibleRows = legendEl.querySelector(".stock-chart-legend-indicator") !== null;
    let updateEventOffset = () => {};
    if (hasCollapsibleRows) {
      const summaryRow = make("button", "stock-chart-legend-row stock-chart-legend-summary");
      summaryRow.type = "button";
      const caret = make("span", "stock-chart-legend-summary-caret");
      summaryRow.append(caret, summaryValues);
      const applyExpanded = (expanded) => {
        legendEl.classList.toggle("is-expanded", expanded);
        caret.textContent = expanded ? "▴ 收起指标" : "▾";
        summaryRow.title = expanded ? "收起指标" : "展开指标";
        summaryRow.setAttribute("aria-expanded", String(expanded));
      };
      applyExpanded(readLegendExpanded());
      summaryRow.addEventListener("click", () => {
        const expanded = !legendEl.classList.contains("is-expanded");
        saveLegendExpanded(expanded);
        applyExpanded(expanded);
        updateEventOffset();
      });
      mainRow.after(summaryRow);
    }

    // 顶部事件标记（当日计划/龙虎榜/异动）和它们的弹出框放在图例正下方：
    // 量图例实际有多高（开了几个指标、窄屏折了几行、展开还是收起都算进去），
    // 写进 --chart-event-offset，CSS 用它把标记往下让。图例高度一变就重新量。
    if (markerLayer) {
      updateEventOffset = () => {
        if (!legendEl.isConnected) return;
        const legendRect = legendEl.getBoundingClientRect();
        const offset = legendRect.height ? Math.ceil(legendRect.bottom - markerLayer.getBoundingClientRect().top + 6) : 0;
        root.style.setProperty("--chart-event-offset", `${Math.max(0, offset)}px`);
      };
      if (root._legendHeightObserver) root._legendHeightObserver.disconnect();
      root._legendHeightObserver = new ResizeObserver(() => updateEventOffset());
      root._legendHeightObserver.observe(legendEl);
    }

    // 每个副图左上角一个小图例：成交量 + 各副图指标。
    root.querySelectorAll(".stock-chart-legend-pane").forEach((node) => node.remove());
    const paneLegends = [];
    if (terminal) {
      const volumeLegend = make("div", "stock-chart-legend stock-chart-legend-pane");
      const volumeRow = make("div", "stock-chart-legend-row stock-chart-legend-indicator");
      volumeRow.append(make("span", "stock-chart-legend-name", "成交额"));
      const volumeValue = make("span", "stock-chart-legend-outputs");
      volumeRow.append(volumeValue);
      volumeLegend.append(volumeRow);
      paneLegends.push({ el: volumeLegend, paneIndex: 1 });
      valueUpdaters.push((index) => {
        const row = rows[index];
        const change = Number(row?.change_pct);
        volumeValue.replaceChildren(make("span", `stock-chart-legend-output ${change > 0 ? "up" : change < 0 ? "down" : ""}`, `${fmt(Number(row?.amount || 0) / 100000000)}${amountUnit}`));
      });
      indicatorDescriptors.filter((item) => item.paneIndex > 0).forEach((item) => {
        const paneLegend = make("div", "stock-chart-legend stock-chart-legend-pane");
        paneLegend.append(indicatorRow(item));
        paneLegends.push({ el: paneLegend, paneIndex: item.paneIndex });
      });
      let anchorNode = legendEl;
      paneLegends.forEach(({ el }) => { anchorNode.after(el); anchorNode = el; });
    }

    renderLegend = (time) => {
      let index = time !== null && time !== undefined ? rowIndexByDate.get(String(time)) : undefined;
      if (index === undefined) index = rows.length - 1;
      const row = rows[index];
      if (!row) return;
      const key = String(row.trade_date);
      const change = Number(row.change_pct);
      const dir = change > 0 ? "up" : change < 0 ? "down" : "";
      const parts = [];
      const pair = (label, value) => {
        const wrap = make("span", "stock-chart-legend-pair");
        wrap.append(make("i", "", label), make("b", dir, value));
        parts.push(wrap);
      };
      pair("开", fmt(Number(row.open)));
      pair("高", fmt(Number(row.high)));
      pair("低", fmt(Number(row.low)));
      pair("收", fmt(Number(row.close)));
      parts.push(make("b", `stock-chart-legend-change ${dir}`, Number.isFinite(change) ? `${change > 0 ? "+" : ""}${change.toFixed(2)}%` : "—"));
      const amountWrap = make("span", "stock-chart-legend-pair");
      amountWrap.append(make("i", "", "额"), make("b", "", `${fmt(Number(row.amount || 0) / 100000000)}${amountUnit}`));
      parts.push(amountWrap);
      if (adrByDate) {
        const adrWrap = make("span", "stock-chart-legend-pair");
        adrWrap.title = `平均日波动幅度：最近 ${ADR_PERIOD} 天每天"最高 ÷ 最低"的平均值减 1`;
        adrWrap.append(make("i", "", "ADR"), make("b", "", adrText(key)));
        parts.push(adrWrap);
      }
      parts.push(make("span", "stock-chart-legend-date", key));
      ohlcEl.replaceChildren(...parts);
      emaValueEls.forEach((valueEl, slot) => { valueEl.textContent = fmt(emaByDate.get(slot).get(key)); });
      valueUpdaters.forEach((update) => update(index));
      summaryUpdaters.forEach((update) => update(index, key));
    };
    // MACD 副图的图例要贴在副图顶上：主图高度要等图表真正排好版才准，
    // 所以首帧之后再量一次，图表尺寸变化时也重新量。
    const positionPaneLegend = () => {
      const panes = chart.panes();
      paneLegends.forEach(({ el, paneIndex }) => {
        let top = 0;
        for (let index = 0; index < paneIndex && index < panes.length; index += 1) {
          top += (typeof panes[index].getHeight === "function" ? panes[index].getHeight() : 0) + 1;
        }
        el.style.top = `${canvas.offsetTop + top + 4}px`;
      });
    };
    root._positionPaneLegends = positionPaneLegend;
    if (root._legendResizeObserver) root._legendResizeObserver.disconnect();
    root._legendResizeObserver = null;
    if (paneLegends.length) {
      root._legendResizeObserver = new ResizeObserver(() => requestAnimationFrame(positionPaneLegend));
      root._legendResizeObserver.observe(canvas);
      requestAnimationFrame(() => requestAnimationFrame(positionPaneLegend));
    }
    renderLegend(null);
    // 图例画好后马上量一次，等排版稳定后再量一次（ResizeObserver 只管之后的变化）。
    updateEventOffset();
    requestAnimationFrame(() => requestAnimationFrame(updateEventOffset));
  }

  // 锚定 VWAP 的起点：小旗子 + 「在图上选起点」（anchor-picker.js）
  if (terminal) {
    const ticker = root.dataset.stockTicker || "";
    renderAnchorFlags({
      root, chart, canvas, descriptors: indicatorDescriptors,
      onChange: (uid, key, date) => { setIndicatorAnchor(uid, ticker, key, dateToUnix(date)); drawStockChart(root); },
    });
    root._startAnchorPick = (uid, def) => {
      const input = (def?.inputs || []).find((item) => item.type === "time");
      if (!input) return;
      const label = indicatorDescriptors.find((item) => item.uid === uid)?.label.split(" ")[0] || "指标";
      startAnchorPick({
        root, uid, key: input.key, ticker, label,
        exitDrawing: () => { if (root._drawingMode) exitAnyTrendlineDrawingMode(root); },
        onDone: () => drawStockChart(root),
      });
    };
  }

  // 筹码分布（工具栏「筹码」打开；只有 A 股——美股没有估算股本的数据）。
  // 流通股本估算值第一次打开时取一次，存在 root 上，重画图表不重复取。
  root._chipOverlay?.destroy();
  root._chipOverlay = null;
  if (terminal && !usd && getChipsEnabled()) {
    const ticker = root.dataset.stockTicker || "";
    const buildOverlay = () => {
      root._chipOverlay?.destroy();
      root._chipOverlay = createChipOverlay({
        root, chart, candles, chartContainer: canvas, dailyRows: root._allRows, basis: root._chipBasis,
      });
    };
    buildOverlay();
    if (!root._chipBasis && !root._chipBasisLoading && ticker) {
      root._chipBasisLoading = true;
      fetch(`/quote/${ticker}/chip-basis`)
        .then((response) => (response.ok ? response.json() : { ok: false, error: "取不到估算股本" }))
        .catch(() => ({ ok: false, error: "取不到估算股本" }))
        .then((basis) => {
          root._chipBasisLoading = false;
          root._chipBasis = basis;
          if (root._chipOverlay && root.isConnected) buildOverlay();
        });
    }
  }

  const number = (value, digits = 2) => Number(value || 0).toFixed(digits);
  const showTooltipAt = (point, children) => {
    tooltip.replaceChildren(...children);
    tooltip.hidden = false;
    const left = Math.min(Math.max(point.x + 18, 12), Math.max(12, canvas.clientWidth - tooltip.offsetWidth - 12));
    const top = Math.min(Math.max(point.y + 18, 12), Math.max(12, canvas.clientHeight - tooltip.offsetHeight - 12));
    tooltip.style.transform = `translate(${left}px, ${top}px)`;
  };
  // Named (not inline in subscribeCrosshairMove below) and stashed on root so
  // the keyboard ←/→ crosshair-scrub shortcut (keyboard-shortcuts.js) can
  // drive this same tooltip from a synthetic param -- chart.setCrosshairPosition()
  // moves the crosshair line/dot but fires subscribeCrosshairMove with no
  // param.point (there's no real mouse pixel position behind a programmatic
  // move), so without this the tooltip content would never appear for it.
  const updateChartTooltip = (param) => {
    if (renderLegend || root._chipOverlay) {
      const inside = param.point && param.point.x >= 0 && param.point.y >= 0 && param.point.x <= canvas.clientWidth && param.point.y <= canvas.clientHeight;
      renderLegend?.(inside ? param.time : null);
      root._chipOverlay?.update(inside ? param.time : null);
    }
    if (!tooltip || !param.point || param.point.x < 0 || param.point.y < 0 || param.point.x > canvas.clientWidth || param.point.y > canvas.clientHeight) {
      if (tooltip) tooltip.hidden = true;
      return;
    }
    // Hovering near the dashed 持仓成本 price line takes priority over the
    // candle tooltip below -- createPriceLine (see where positionCost is
    // drawn) has no hover/tooltip support of its own, so this is a manual
    // "is the cursor within a few px of that price's y-coordinate" check,
    // same idea as any other custom hit-test against a lightweight-charts
    // price line.
    if (Number.isFinite(positionCost) && positionCost > 0) {
      const costY = candles.priceToCoordinate(positionCost);
      const lastRowClose = Number(rows[rows.length - 1]?.close);
      if (costY !== null && Math.abs(param.point.y - costY) <= 4 && Number.isFinite(lastRowClose)) {
        const pnlPct = (lastRowClose / positionCost - 1) * 100;
        const title = document.createElement("b");
        title.textContent = "持仓成本";
        const costLine = document.createElement("span");
        costLine.textContent = `成本 ${number(positionCost)}  现价 ${number(lastRowClose)}`;
        const pnlLine = document.createElement("span");
        pnlLine.className = pnlPct > 0 ? "up" : pnlPct < 0 ? "down" : "";
        let pnlText = `${pnlPct > 0 ? "+" : ""}${number(pnlPct)}%`;
        if (Number.isFinite(positionQuantity) && positionQuantity > 0) {
          const pnlAmount = (lastRowClose - positionCost) * positionQuantity;
          pnlText += `  ${pnlAmount > 0 ? "+" : ""}${number(pnlAmount)} 元`;
        }
        pnlLine.textContent = `浮动盈亏 ${pnlText}`;
        showTooltipAt(param.point, [title, costLine, pnlLine]);
        return;
      }
    }
    // 有浮动图例时，K 线数据默认常驻在左上角，不弹跟随鼠标的提示框；
    // 图例上切到"跟随鼠标"后才弹（持仓成本线的悬停提示上面已经处理，照常保留）。
    if ((legendEl && !followMode) || !param.time) { tooltip.hidden = true; return; }
    const row = rowByDate.get(String(param.time));
    const candle = param.seriesData.get(candles);
    if (!row || !candle) { tooltip.hidden = true; return; }
    const change = Number(row.change_pct || 0);
    const title = document.createElement("b");
    title.textContent = String(row.trade_date);
    const prices = document.createElement("span");
    prices.textContent = `开 ${number(candle.open)}  高 ${number(candle.high)}  低 ${number(candle.low)}  收 ${number(candle.close)}`;
    const detail = document.createElement("span");
    detail.className = change > 0 ? "up" : change < 0 ? "down" : "";
    detail.textContent = `涨跌 ${change > 0 ? "+" : ""}${number(change)}% · 成交额 ${number(Number(row.amount || 0) / 100000000)} ${amountUnit}`;
    if (adrByDate) detail.textContent += ` · ADR ${adrText(row.trade_date)}`;
    const emaDetail = document.createElement("span");
    emaDetail.className = "ema-values";
    emaDetail.textContent = emaPeriods
      .map((period, slot) => ({ period, slot }))
      .filter(({ slot }) => activeEmaSlots.has(slot + 1))
      .map(({ period, slot }) => {
        const point = emaValues.get(slot).find((item) => String(item.time) === String(param.time));
        return `EMA${period} ${number(point?.value)}`;
      }).join(" · ");
    showTooltipAt(param.point, [title, prices, detail, emaDetail]);
  };
  root._updateChartTooltip = updateChartTooltip;
  chart.subscribeCrosshairMove(updateChartTooltip);
}

export async function loadOlderHistoryPage(root) {
  // Fetches one earlier page of daily bars and prepends it to root._allRows.
  // Returns how many genuinely new rows were added (0 if none/failed), shared
  // by both the scroll-triggered lazy load and the "全部" window preset.
  const ticker = root.dataset.stockTicker;
  if (!ticker || root._noMoreHistory || root._loadingMoreHistory) return 0;
  root._loadingMoreHistory = true;
  try {
    const earliest = root._allRows[0]?.trade_date;
    if (!earliest) return 0;
    const historyUrl = root.dataset.stockHistoryUrl || `/stocks/${ticker}/history`;
    const response = await fetch(`${historyUrl}?before=${earliest}`);
    if (!response.ok) { root._noMoreHistory = true; return 0; }
    const older = await response.json();
    const existing = new Set(root._allRows.map((row) => String(row.trade_date)));
    const fresh = (older || []).filter((row) => row && row.trade_date && !existing.has(String(row.trade_date)));
    if (!fresh.length) { root._noMoreHistory = true; return 0; }
    root._allRows = [...fresh, ...root._allRows].sort((a, b) => String(a.trade_date).localeCompare(String(b.trade_date)));
    return fresh.length;
  } catch (_) {
    root._noMoreHistory = true;
    return 0;
  } finally {
    root._loadingMoreHistory = false;
  }
}

function wireLazyHistoryLoad(root, chart) {
  if (!root.dataset.stockTicker || root._noMoreHistory) return;
  const timeScale = chart.timeScale();
  const handler = async (range) => {
    if (!range || root._loadingMoreHistory || root._noMoreHistory || range.from > 12) return;
    const previousRange = timeScale.getVisibleLogicalRange();
    const previousBarCount = root._plottedBarCount || 0;
    const addedCount = await loadOlderHistoryPage(root);
    if (!addedCount) return;
    timeScale.unsubscribeVisibleLogicalRangeChange(handler);
    drawStockChart(root);
    // Shift by however many *plotted* bars were actually added, not raw daily
    // rows added — those differ once weekly resampling is in play.
    const shift = (root._plottedBarCount || 0) - previousBarCount;
    if (previousRange && root._stockChart && shift) {
      root._stockChart.timeScale().setVisibleLogicalRange({
        from: previousRange.from + shift, to: previousRange.to + shift,
      });
    }
  };
  // A freshly created chart (autoSize:true) fires one spurious range-change
  // event as its ResizeObserver does its first real layout pass, often with
  // a wildly out-of-bounds "from" that would otherwise look like a user
  // scrolled to the left edge and falsely trigger a fetch. Subscribe one
  // tick later so that transient settles first; genuine scroll/zoom events
  // happen well after that.
  setTimeout(() => {
    if (root._stockChart !== chart) return;
    timeScale.subscribeVisibleLogicalRangeChange(handler);
  }, 60);
}
