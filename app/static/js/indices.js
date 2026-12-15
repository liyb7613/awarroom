import { isoWeekMonday } from "./shared/week-key.js";
// Same lightweight-charts engine as the K-line/financials-panel charts, kept
// as its own small self-contained file (not importing from statistics.js or
// financials-panel.js) since neither of those exports its chart helpers —
// same "each chart-driving file is self-contained" precedent chart-core.js/
// statistics.js/financials-panel.js each already follow independently.
const trackedIndexCharts = new Set();

function disposeOrphanedIndexCharts() {
  trackedIndexCharts.forEach((canvas) => {
    if (document.contains(canvas)) return;
    if (canvas._chart) {
      try { canvas._chart.remove(); } catch (_) { /* already gone */ }
      canvas._chart = null;
    }
    if (canvas._chartResizeObserver) {
      canvas._chartResizeObserver.disconnect();
      canvas._chartResizeObserver = null;
    }
    trackedIndexCharts.delete(canvas);
  });
}

function themeVar(name, fallback) {
  const value = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  return value || fallback;
}

function chartTheme() {
  const lightTheme = document.body.dataset.theme === "light";
  return {
    textColor: lightTheme ? "#607087" : "#8ea0b8",
    gridColor: lightTheme ? "rgba(91,112,137,.12)" : "rgba(126,151,178,.10)",
    borderColor: lightTheme ? "rgba(91,112,137,.22)" : "rgba(126,151,178,.20)",
  };
}

// Sizes the canvas to fill the rest of the viewport below it, WITHOUT the
// runaway-growth bug the previous CSS-only attempt had (min-height flex
// chain + autoSize's ResizeObserver feeding back into each other, endlessly
// inflating the page). The fix: compute an explicit height from inputs that
// do NOT depend on the container's own size at all -- window.innerHeight
// (the actual browser viewport, fixed regardless of page/content height)
// and the canvas's current top offset -- and set it as a plain inline style
// once. autoSize's own ResizeObserver still reacts to that (so the chart's
// internal canvas element matches), but nothing here ever reads the
// container's size back INTO the calculation, so there is no loop to run
// away with.
function applyResponsiveHeight(canvas) {
  const minHeight = 420; // never smaller than 专业看盘's own fixed K-line height
  const bottomMargin = 24;
  const top = canvas.getBoundingClientRect().top;
  const available = window.innerHeight - top - bottomMargin;
  canvas.style.height = `${Math.max(minHeight, Math.round(available))}px`;
}

function teardownChart(canvas) {
  if (canvas._chart) {
    canvas._chart.remove();
    canvas._chart = null;
  }
  if (canvas._chartResizeObserver) {
    canvas._chartResizeObserver.disconnect();
    canvas._chartResizeObserver = null;
  }
  canvas.replaceChildren();
}

// The FULL fetched window (see _get_index_history_trend, ~1800 days) is
// always loaded into the chart -- these only control the INITIAL visible
// range on open, via setVisibleRange below, not how much data actually
// exists in the series. Panning/scrolling left past this window reveals
// real earlier bars already sitting in the chart instead of running off
// into a blank area.
const DAY_VISIBLE_BARS = 120; // ~6 个月交易日
const WEEK_VISIBLE_BARS = 78; // ~1.5 年周K

// Buckets daily bars into weekly (ISO week, Monday start) OHLCV bars -- same
// aggregation rule chart-core.js's own resampleWeekly uses for the
// individual-stock K-line's day/week toggle (open = first day in the
// bucket, close = last, high/low = extremes, volume/turnover = summed),
// duplicated here rather than imported since chart-core.js doesn't export
// it.
function resampleWeekly(dailyBars) {
  const buckets = new Map();
  dailyBars.forEach((bar) => {
    const key = isoWeekMonday(bar.date);
    const existing = buckets.get(key);
    if (!existing) {
      buckets.set(key, {
        date: bar.date, open: Number(bar.open), high: Number(bar.high),
        low: Number(bar.low), close: Number(bar.close),
        volume: Number(bar.volume || 0), turnover: Number(bar.turnover || 0),
      });
    } else {
      existing.date = bar.date;
      existing.high = Math.max(existing.high, Number(bar.high));
      existing.low = Math.min(existing.low, Number(bar.low));
      existing.close = Number(bar.close);
      existing.volume += Number(bar.volume || 0);
      existing.turnover += Number(bar.turnover || 0);
    }
  });
  return Array.from(buckets.values()).sort((a, b) => a.date.localeCompare(b.date));
}

// lightweight-charts only draws vertical grid lines (and generates
// time-axis tick marks) at times some series actually has a data point for
// -- panning/zooming into the elastic overscroll margin (see
// clampVisibleRangeOverscroll) used to land on a totally blank strip with
// no grid at all, since nothing out there has a real date yet. "Whitespace"
// points (a time with no OHLC/value) give the time axis real dates to tick
// against without rendering any candle/line for them, so the grid extends
// smoothly into the overscroll margin instead of stopping dead at the edge
// of real data. stepDays=1 (daily) skips weekends to keep the same rhythm
// real trading-day bars have; stepDays=7 (weekly) just steps a week at a
// time, matching how the week view's own bars are one point per week.
function buildWhitespacePadding(sortedDates, count, stepDays) {
  // Parsed and re-serialized in UTC (not +08:00) on purpose -- this is pure
  // calendar-date arithmetic (add N days, read back the date string), not a
  // real Shanghai-timezone instant conversion. Parsing at +08:00 midnight
  // but reading back via toISOString() (always UTC) meant "midnight
  // Shanghai" and "midnight UTC" were 8 hours apart, so a +24h step landed
  // on the SAME UTC calendar date as the +08:00 string it started from --
  // the very first future point silently duplicated the last real bar's
  // own date instead of advancing past it, which lightweight-charts choked
  // on (data must be strictly ascending, no duplicate times).
  const toDate = (str) => new Date(`${str}T00:00:00Z`);
  const toKey = (date) => date.toISOString().slice(0, 10);
  const future = [];
  let cursor = toDate(sortedDates[sortedDates.length - 1]);
  while (future.length < count) {
    cursor = new Date(cursor.getTime() + stepDays * 86400000);
    if (stepDays === 1 && (cursor.getUTCDay() === 0 || cursor.getUTCDay() === 6)) continue;
    future.push({ time: toKey(cursor) });
  }
  const past = [];
  cursor = toDate(sortedDates[0]);
  while (past.length < count) {
    cursor = new Date(cursor.getTime() - stepDays * 86400000);
    if (stepDays === 1 && (cursor.getUTCDay() === 0 || cursor.getUTCDay() === 6)) continue;
    past.unshift({ time: toKey(cursor) });
  }
  return { past, future };
}

// Keeps panning from ever running the visible window fully off the real
// data (see git history: dragging used to be able to blank the whole
// chart), while still leaving room to pull the latest bar away from the
// hard right edge toward the middle -- a flat fixLeftEdge/fixRightEdge
// lock (tried first) prevented that entirely, which is its own real
// annoyance when you just want breathing room next to the last candle.
// The compromise: allow empty overscroll on either side up to HALF the
// current visible window's own bar count, no more -- past that, snap back
// to exactly that limit. Wired to subscribeVisibleLogicalRangeChange,
// which is safe to call setVisibleLogicalRange from: the corrective call
// lands exactly on the limit, so the SAME check on the next invocation
// (triggered by that corrective call) finds nothing left to clamp and
// returns without calling it again -- this converges in one extra step,
// not a runaway loop.
function clampVisibleRangeOverscroll(chart, barCount, offset = 0) {
  const range = chart.timeScale().getVisibleLogicalRange();
  if (!range) return;
  const windowSize = range.to - range.from;
  if (windowSize <= 0) return;
  const maxOverscroll = windowSize / 2;
  // offset is how many leading whitespace padding points (see
  // buildWhitespacePadding) sit before the first real bar in the series --
  // logical index 0 is the first PADDING point now, not the first real bar,
  // so every bound here has to be shifted by it to still mean "real bar 0"
  // and "the last real bar".
  const minFrom = offset - maxOverscroll;
  const maxTo = offset + (barCount - 1) + maxOverscroll;
  let { from, to } = range;
  if (from < minFrom) { to += minFrom - from; from = minFrom; }
  if (to > maxTo) { from -= to - maxTo; to = maxTo; }
  // Re-check from after a to-side correction (and vice versa) -- only
  // matters when windowSize itself is larger than the whole allowed span
  // (barCount + 2*maxOverscroll), i.e. zoomed out further than the data
  // plus its overscroll margin can fill; clamps to center on the data.
  if (from < minFrom) from = minFrom;
  if (from !== range.from || to !== range.to) {
    chart.timeScale().setVisibleLogicalRange({ from, to });
  }
}

// Same "区间最高/最低" markers as 专业看盘's K-line chart (see
// quote/extreme-markers.js) -- an arrow glued to whichever bar currently
// holds the highest high / lowest low within the visible pan/zoom window,
// price trailing to its right. Duplicated and adapted here (bar.date
// instead of row.trade_date, bars already period-resampled) rather than
// imported, same "each chart file is self-contained" precedent as
// resampleWeekly above.
function findVisibleIndexExtremes(bars, timeScale, offset = 0) {
  const range = timeScale.getVisibleLogicalRange();
  if (!range || !bars.length) return null;
  const from = Math.max(0, Math.ceil(range.from) - offset);
  const to = Math.min(bars.length - 1, Math.floor(range.to) - offset);
  if (from > to) return null;
  let highBar = bars[from];
  let lowBar = bars[from];
  for (let i = from + 1; i <= to; i++) {
    if (Number(bars[i].high) > Number(highBar.high)) highBar = bars[i];
    if (Number(bars[i].low) < Number(lowBar.low)) lowBar = bars[i];
  }
  return { highBar, lowBar };
}

function positionIndexExtremeMarkers(markersLayer, canvas, chart, candles, bars, offset = 0) {
  if (!markersLayer) return;
  const highNode = markersLayer.querySelector('[data-marker-extreme="high"]');
  const lowNode = markersLayer.querySelector('[data-marker-extreme="low"]');
  if (!highNode || !lowNode) return;
  const timeScale = chart.timeScale();
  const extremes = findVisibleIndexExtremes(bars, timeScale, offset);
  if (!extremes) { highNode.hidden = true; lowNode.hidden = true; return; }
  const width = canvas.clientWidth;
  const barSpacing = timeScale.options().barSpacing || 8;
  const edgeOffset = barSpacing / 2;
  const place = (node, bar, price) => {
    const x = timeScale.timeToCoordinate(bar.date);
    const y = candles.priceToCoordinate(price);
    if (x === null || y === null) { node.hidden = true; return; }
    node.textContent = Number(price).toFixed(2);
    node.hidden = false;
    node.style.top = `${y}px`;
    node.style.left = `${Math.min(x + edgeOffset, Math.max(0, width - node.offsetWidth - 4))}px`;
  };
  place(highNode, extremes.highBar, extremes.highBar.high);
  place(lowNode, extremes.lowBar, extremes.lowBar.low);
}

function buildIndexAreaChart(canvas, tooltip, index, markersLayer) {
  teardownChart(canvas);
  applyResponsiveHeight(canvas);
  // 区间最高/最低 is a K线-only feature on 专业看盘 too (no equivalent on any
  // line/area chart there) -- cleared here so switching back to 平滑走势
  // doesn't leave a stale marker from the last K线 view floating on top of
  // the area chart.
  if (markersLayer) markersLayer.replaceChildren();
  const library = window.LightweightCharts;
  const bars = (index.history?.ok && index.history.bars) || [];
  if (!library?.createChart || !library.AreaSeries || bars.length < 2) return;

  const theme = chartTheme();
  const upColor = themeVar("--red", "#ef5350");
  const downColor = themeVar("--green", "#26a69a");
  // Same "color the whole line by its net move over the window" convention
  // already used by the 交易统计 equity curve (statistics.js) -- an index
  // chart has no per-point up/down semantics of its own the way a K-line
  // candle does, so one color for the whole line/fill is the natural fit.
  const first = bars.find((bar) => bar.close !== null && bar.close !== undefined);
  const last = [...bars].reverse().find((bar) => bar.close !== null && bar.close !== undefined);
  const lineColor = last && first && last.close >= first.close ? upColor : downColor;

  const chart = library.createChart(canvas, {
    autoSize: true,
    height: 420,
    layout: { background: { type: library.ColorType.Solid, color: "transparent" }, textColor: theme.textColor, attributionLogo: true },
    grid: { vertLines: { color: theme.gridColor }, horzLines: { color: theme.gridColor } },
    rightPriceScale: { borderColor: theme.borderColor },
    timeScale: { borderColor: theme.borderColor, timeVisible: false },
    crosshair: { mode: library.CrosshairMode.Normal },
    // Full ~5-year history is loaded here too (same `bars`, unsliced --
    // see below), same as K线, so panning/zooming to see it is enabled the
    // same way, not just left off because this mode happens to open on a
    // narrower default view.
    handleScroll: { mouseWheel: true, pressedMouseMove: true, horzTouchDrag: true, vertTouchDrag: false },
    handleScale: { axisPressedMouseMove: true, mouseWheel: true, pinch: true },
    localization: { locale: "zh-CN" },
  });
  const series = chart.addSeries(library.AreaSeries, {
    lineColor, topColor: `${lineColor}33`, bottomColor: `${lineColor}03`,
    priceFormat: { type: "price", precision: 2, minMove: 0.01 },
  });
  const closeBars = bars.filter((bar) => bar.close !== null && bar.close !== undefined);
  const { past: pastPad, future: futurePad } = buildWhitespacePadding(
    closeBars.map((bar) => bar.date), Math.ceil(closeBars.length / 2) + 50, 1,
  );
  series.setData([...pastPad, ...closeBars.map((bar) => ({ time: bar.date, value: bar.close })), ...futurePad]);
  // Defaulting the initial view to the same ~1-year stretch 日K opens on
  // (rather than fitContent's "compress all 5 years into one view") keeps
  // this mode's first impression consistent with it instead of looking
  // abruptly zoomed out the moment more history got fetched; panning left
  // from here reveals the rest, same as K线.
  if (closeBars.length > DAY_VISIBLE_BARS) {
    chart.timeScale().setVisibleRange({
      from: closeBars[closeBars.length - DAY_VISIBLE_BARS].date,
      to: closeBars[closeBars.length - 1].date,
    });
  } else {
    // Not fitContent() -- the series now also carries whitespace padding
    // (see buildWhitespacePadding above) past both ends purely so the grid
    // has something to tick against in the overscroll margin; fitContent()
    // would zoom out to include ALL of that padding too, on a thin-history
    // series showing mostly blank space instead of the real bars.
    chart.timeScale().setVisibleRange({ from: closeBars[0].date, to: closeBars[closeBars.length - 1].date });
  }
  canvas._chart = chart;
  trackedIndexCharts.add(canvas);
  chart.timeScale().subscribeVisibleLogicalRangeChange(() => clampVisibleRangeOverscroll(chart, closeBars.length, pastPad.length));

  const number = (value, digits = 2) => Number(value || 0).toFixed(digits);
  chart.subscribeCrosshairMove((param) => {
    if (!tooltip || !param.point || param.point.x < 0 || param.point.y < 0 || param.point.x > canvas.clientWidth || param.point.y > canvas.clientHeight) {
      if (tooltip) tooltip.hidden = true;
      return;
    }
    const barIndex = bars.findIndex((candidate) => candidate.date === String(param.time));
    if (barIndex < 0) { tooltip.hidden = true; return; }
    const bar = bars[barIndex];
    if (bar.close === null || bar.close === undefined) { tooltip.hidden = true; return; }
    const prevClose = barIndex > 0 ? bars[barIndex - 1].close : null;
    const changePct = prevClose ? (bar.close / prevClose - 1) * 100 : null;
    const title = document.createElement("b");
    title.textContent = String(bar.date);
    const priceLine = document.createElement("span");
    priceLine.textContent = `${index.name} ${number(bar.close)}`;
    const detail = document.createElement("span");
    detail.className = changePct === null ? "" : changePct > 0 ? "up" : changePct < 0 ? "down" : "";
    detail.textContent = changePct === null ? "涨跌 —" : `涨跌 ${changePct > 0 ? "+" : ""}${number(changePct)}%`;
    tooltip.replaceChildren(title, priceLine, detail);
    tooltip.hidden = false;
    const left = Math.min(Math.max(param.point.x + 18, 12), Math.max(12, canvas.clientWidth - tooltip.offsetWidth - 12));
    const top = Math.min(Math.max(param.point.y + 18, 12), Math.max(12, canvas.clientHeight - tooltip.offsetHeight - 12));
    tooltip.style.transform = `translate(${left}px, ${top}px)`;
  });
}

function buildIndexCandleChart(canvas, tooltip, index, period, markersLayer) {
  teardownChart(canvas);
  applyResponsiveHeight(canvas);
  if (markersLayer) markersLayer.replaceChildren();
  const library = window.LightweightCharts;
  const dailyBars = (index.history?.ok && index.history.bars) || [];
  if (!library?.createChart || !library.CandlestickSeries || !library.HistogramSeries || dailyBars.length < 2) return;
  const bars = period === "week" ? resampleWeekly(dailyBars) : dailyBars;

  // Same exact palette/options as the individual-stock K-line chart
  // (chart-core.js's drawStockChart) -- this page is meant to feel like the
  // same product as 专业看盘, not a separate, differently-tuned widget.
  const theme = chartTheme();
  const upColor = "#ef5350";
  const downColor = "#26a69a";
  const chart = library.createChart(canvas, {
    autoSize: true,
    height: 420,
    layout: { background: { type: library.ColorType.Solid, color: "transparent" }, textColor: theme.textColor, attributionLogo: true },
    grid: { vertLines: { color: theme.gridColor }, horzLines: { color: theme.gridColor } },
    crosshair: { mode: library.CrosshairMode.Normal },
    rightPriceScale: { borderColor: theme.borderColor },
    timeScale: { borderColor: theme.borderColor, timeVisible: false, rightOffset: 3, barSpacing: 8, minBarSpacing: 3 },
    handleScroll: { mouseWheel: true, pressedMouseMove: true, horzTouchDrag: true, vertTouchDrag: false },
    handleScale: { axisPressedMouseMove: true, mouseWheel: true, pinch: true },
    localization: { locale: "zh-CN" },
  });
  const candles = chart.addSeries(library.CandlestickSeries, {
    upColor, downColor, borderUpColor: upColor, borderDownColor: downColor,
    wickUpColor: upColor, wickDownColor: downColor,
    priceFormat: { type: "price", precision: 2, minMove: 0.01 },
  });
  const volume = chart.addSeries(library.HistogramSeries, {
    priceFormat: { type: "volume" }, priceScaleId: "volume", priceLineVisible: false, lastValueVisible: false,
  });
  candles.priceScale().applyOptions({ scaleMargins: { top: 0.05, bottom: 0.28 } });
  volume.priceScale().applyOptions({ scaleMargins: { top: 0.76, bottom: 0 } });
  const { past: pastPad, future: futurePad } = buildWhitespacePadding(
    bars.map((bar) => bar.date), Math.ceil(bars.length / 2) + 50, period === "week" ? 7 : 1,
  );
  candles.setData([...pastPad, ...bars.map((bar) => {
    const up = bar.close >= bar.open;
    const color = up ? upColor : downColor;
    return { time: bar.date, open: bar.open, high: bar.high, low: bar.low, close: bar.close, color, borderColor: color, wickColor: color };
  }), ...futurePad]);
  // Same convention as chart-core.js's own volume pane: plots turnover
  // (成交额, yuan) rather than raw share/unit volume -- more legible for an
  // index (whose own "volume" figure is a less meaningful unit) and
  // consistent with what 专业看盘 already shows.
  volume.setData(bars.map((bar) => ({
    time: bar.date, value: bar.turnover,
    color: bar.close >= bar.open ? "rgba(239,83,80,.56)" : "rgba(38,166,154,.56)",
  })));
  // The FULL fetched window is in the series (see dailyBars above, no
  // slicing) -- only the INITIAL visible range is narrowed, so scrolling
  // left reveals real earlier bars instead of running into a blank area.
  const visibleCount = period === "week" ? WEEK_VISIBLE_BARS : DAY_VISIBLE_BARS;
  if (bars.length > visibleCount) {
    chart.timeScale().setVisibleRange({
      from: bars[bars.length - visibleCount].date,
      to: bars[bars.length - 1].date,
    });
  } else {
    // Not fitContent() -- see the identical note in buildIndexAreaChart:
    // the series also carries whitespace padding past both ends now, which
    // fitContent() would zoom out to include.
    chart.timeScale().setVisibleRange({ from: bars[0].date, to: bars[bars.length - 1].date });
  }
  canvas._chart = chart;
  trackedIndexCharts.add(canvas);
  chart.timeScale().subscribeVisibleLogicalRangeChange(() => clampVisibleRangeOverscroll(chart, bars.length, pastPad.length));

  if (markersLayer) {
    const highNode = document.createElement("div");
    highNode.className = "stock-chart-extreme-marker";
    highNode.dataset.markerExtreme = "high";
    highNode.hidden = true;
    markersLayer.appendChild(highNode);
    const lowNode = document.createElement("div");
    lowNode.className = "stock-chart-extreme-marker";
    lowNode.dataset.markerExtreme = "low";
    lowNode.hidden = true;
    markersLayer.appendChild(lowNode);
    const reposition = () => positionIndexExtremeMarkers(markersLayer, canvas, chart, candles, bars, pastPad.length);
    reposition();
    chart.timeScale().subscribeVisibleLogicalRangeChange(reposition);
    const resizeObserver = new ResizeObserver(reposition);
    resizeObserver.observe(canvas);
    canvas._chartResizeObserver = resizeObserver;
  }

  const number = (value, digits = 2) => Number(value || 0).toFixed(digits);
  chart.subscribeCrosshairMove((param) => {
    if (!tooltip || !param.point || param.point.x < 0 || param.point.y < 0 || param.point.x > canvas.clientWidth || param.point.y > canvas.clientHeight) {
      if (tooltip) tooltip.hidden = true;
      return;
    }
    const barIndex = bars.findIndex((candidate) => candidate.date === String(param.time));
    if (barIndex < 0) { tooltip.hidden = true; return; }
    const bar = bars[barIndex];
    const prevClose = barIndex > 0 ? bars[barIndex - 1].close : null;
    const changePct = prevClose ? (bar.close / prevClose - 1) * 100 : null;
    const title = document.createElement("b");
    title.textContent = String(bar.date);
    const prices = document.createElement("span");
    prices.textContent = `开 ${number(bar.open)}  高 ${number(bar.high)}  低 ${number(bar.low)}  收 ${number(bar.close)}`;
    const detail = document.createElement("span");
    detail.className = changePct === null ? "" : changePct > 0 ? "up" : changePct < 0 ? "down" : "";
    const changeText = changePct === null ? "—" : `${changePct > 0 ? "+" : ""}${number(changePct)}%`;
    detail.textContent = `涨跌 ${changeText} · 成交额 ${number(bar.turnover / 1e8)} 亿`;
    tooltip.replaceChildren(title, prices, detail);
    tooltip.hidden = false;
    const left = Math.min(Math.max(param.point.x + 18, 12), Math.max(12, canvas.clientWidth - tooltip.offsetWidth - 12));
    const top = Math.min(Math.max(param.point.y + 18, 12), Math.max(12, canvas.clientHeight - tooltip.offsetHeight - 12));
    tooltip.style.transform = `translate(${left}px, ${top}px)`;
  });
}

function numberText(value, digits = 2) {
  return Number(value || 0).toFixed(digits);
}

// Builds/refreshes the 题材热度 table body from the full theme item list,
// filtered by name substring and sorted by whichever column is active.
// Cheap enough to just re-render the whole tbody on every search keystroke
// or sort click (a few hundred rows, plain text cells) rather than diffing.
function renderThemeTable(tbody, themeItems, { search, sort, activeThscode, onPick, onOpenConstituents }) {
  if (!tbody) return;
  const needle = search.trim().toLowerCase();
  const filtered = needle ? themeItems.filter((item) => item.name.toLowerCase().includes(needle)) : themeItems;
  const sorted = [...filtered].sort((a, b) => {
    if (sort === "change") return (b.price_change_ratio_pct || 0) - (a.price_change_ratio_pct || 0);
    return (b.turnover || 0) - (a.turnover || 0);
  });
  // createElement/textContent, not innerHTML -- item.name comes from the
  // vendor's own concept/industry catalog, not user input, but this avoids
  // treating any external data as markup regardless.
  tbody.replaceChildren(...sorted.map((item) => {
    const tr = document.createElement("tr");
    tr.className = item.thscode === activeThscode ? "active" : "";
    tr.dataset.indexThemeRow = item.thscode;
    const change = item.price_change_ratio_pct;
    const changeClass = change > 0 ? "up" : change < 0 ? "down" : "";
    const nameCell = document.createElement("td");
    nameCell.textContent = item.name;
    const kindCell = document.createElement("td");
    kindCell.className = "kind";
    kindCell.textContent = item.kind === "concept" ? "概念" : item.level === 1 ? "行业·一级" : "行业·二级";
    const priceCell = document.createElement("td");
    priceCell.textContent = item.last_price === null || item.last_price === undefined ? "—" : numberText(item.last_price);
    const changeCell = document.createElement("td");
    changeCell.className = changeClass;
    changeCell.textContent = change === null || change === undefined ? "—" : `${change > 0 ? "+" : ""}${numberText(change)}%`;
    const turnoverCell = document.createElement("td");
    turnoverCell.textContent = item.turnover ? `${numberText(item.turnover / 1e8)} 亿` : "—";
    const constituentsCell = document.createElement("td");
    constituentsCell.className = "constituents-cell";
    const constituentsButton = document.createElement("button");
    constituentsButton.type = "button";
    constituentsButton.className = "index-theme-constituents-open";
    constituentsButton.textContent = "成分股";
    constituentsButton.addEventListener("click", (event) => {
      event.stopPropagation(); // don't also trigger the row's own onPick
      onOpenConstituents(item);
    });
    constituentsCell.appendChild(constituentsButton);
    tr.append(nameCell, kindCell, priceCell, changeCell, turnoverCell, constituentsCell);
    tr.addEventListener("click", () => onPick(item));
    return tr;
  }));
}

export function initializeIndexQuotesPanel() {
  disposeOrphanedIndexCharts();
  // The async partial's own [data-index-quotes-header] (DATA SOURCE/更新
  // 时间/刷新按钮) gets physically moved up into the page shell's topbar,
  // ahead of the clock -- see indices.html's [data-index-freshness-slot]
  // comment for why this is a DOM move done here rather than rendered
  // there directly. appendChild REPARENTS the existing node (no clone, no
  // data loss); runs on every call (each async refresh replaces the whole
  // partial, including a brand new header node to move again).
  const freshnessSlot = document.querySelector("[data-index-freshness-slot]");
  const freshnessHeader = document.querySelector("[data-index-quotes-header]");
  if (freshnessSlot && freshnessHeader) freshnessSlot.appendChild(freshnessHeader);

  document.querySelectorAll("[data-index-quotes-panel]").forEach((panel) => {
    if (panel.dataset.indexQuotesBound) return;
    panel.dataset.indexQuotesBound = "true";
    const dataNode = panel.querySelector("[data-index-quotes-data]");
    let indices = null;
    try { indices = JSON.parse(dataNode?.textContent || "null"); } catch (_) { indices = null; }
    if (!Array.isArray(indices) || !indices.length) return;
    const themeDataNode = panel.querySelector("[data-index-theme-data]");
    let themeItems = [];
    try { themeItems = JSON.parse(themeDataNode?.textContent || "[]"); } catch (_) { themeItems = []; }

    const canvas = panel.querySelector("[data-index-quote-chart-canvas]");
    const tooltip = panel.querySelector("[data-index-quote-chart-tooltip]");
    const markersLayer = panel.querySelector("[data-index-quote-chart-markers]");
    const chartLoading = panel.querySelector("[data-index-quote-chart-loading]");
    const cards = panel.querySelectorAll("[data-index-quote-card]");
    const modeButtons = panel.querySelectorAll("[data-index-chart-mode]");
    const periodGroup = panel.querySelector("[data-index-chart-period-group]");
    const periodButtons = panel.querySelectorAll("[data-index-chart-period]");
    const sourceButtons = panel.querySelectorAll("[data-index-source]");
    const sourcePanels = panel.querySelectorAll("[data-index-source-panel]");
    const themeSearchInput = panel.querySelector("[data-index-theme-search]");
    const themeSortButtons = panel.querySelectorAll("[data-index-theme-sort]");
    const themeTbody = panel.querySelector("[data-index-theme-tbody]");

    // 成分股 modal -- lives as a sibling of .index-quotes-panel (not inside
    // it), see indices_content.html, but queried from `panel`'s parent so
    // this still works regardless of exactly where the async swap put it.
    const constituentsModal = document.querySelector("[data-index-theme-constituents-modal]");
    const constituentsModalTitle = document.querySelector("[data-index-theme-constituents-modal-title]");
    const constituentsCount = document.querySelector("[data-index-theme-constituents-count]");
    const constituentsList = document.querySelector("[data-index-theme-constituents-list]");
    const constituentsModalClose = document.querySelector("[data-index-theme-constituents-modal-close]");

    let source = "benchmark"; // or "theme"
    let benchmarkThscode = indices[0].thscode;
    let themeThscode = themeItems[0]?.thscode || null;
    let mode = "smooth";
    let period = "day";
    let themeSort = "turnover";
    let themeSearch = "";
    // 题材's history is fetched on demand (see market_indices_theme_history
    // in main.py) -- cached per thscode so switching mode/period on the
    // SAME theme, or clicking back to one already viewed, doesn't refetch.
    // fetchToken guards against a slow response for an earlier click
    // landing after a newer click already moved on, same pattern
    // loadAsyncRegion uses for its own superseded-request case.
    const themeHistoryCache = new Map();
    let themeFetchToken = 0;
    // Same on-demand-fetch/cache/supersede pattern as history above, its
    // own independent token/cache -- this one is only ever triggered by
    // the 成分股 button, never automatically alongside the chart, so it's
    // unrelated to themeFetchToken above.
    const themeConstituentsCache = new Map();
    let themeConstituentsFetchToken = 0;

    const buildChart = (indexLike) => {
      if (!canvas) return;
      if (mode === "candles") buildIndexCandleChart(canvas, tooltip, indexLike, period, markersLayer);
      else buildIndexAreaChart(canvas, tooltip, indexLike, markersLayer);
    };

    const closeConstituentsModal = () => { if (constituentsModal) constituentsModal.hidden = true; };

    const paintConstituents = (item, result) => {
      if (!constituentsList) return;
      const rows = (result?.ok && result.rows) || [];
      if (constituentsCount) constituentsCount.textContent = rows.length ? `${rows.length} 只` : (result?.error || "暂无成分股数据");
      constituentsList.replaceChildren(...rows.map((row) => {
        const li = document.createElement("li");
        const a = document.createElement("a");
        const themeParams = new URLSearchParams({
          theme_thscode: item.thscode, theme_kind: item.kind, theme_name: item.name,
        });
        a.href = `/quote/${row.ticker}?${themeParams.toString()}`;
        a.target = "_blank";
        a.rel = "noopener";
        const nameSpan = document.createElement("span");
        nameSpan.textContent = row.name || row.ticker;
        const changeEm = document.createElement("em");
        const change = row.change_pct;
        changeEm.className = change > 0 ? "up" : change < 0 ? "down" : "";
        changeEm.textContent = change === null || change === undefined ? "—" : `${change > 0 ? "+" : ""}${numberText(change)}%`;
        a.append(nameSpan, changeEm);
        li.appendChild(a);
        return li;
      }));
    };

    const openConstituentsModal = (item) => {
      if (!constituentsModal) return;
      constituentsModal.hidden = false;
      if (constituentsModalTitle) constituentsModalTitle.textContent = `成分股 · ${item.name}`;
      const cached = themeConstituentsCache.get(item.thscode);
      if (cached) { paintConstituents(item, cached); return; }
      if (constituentsCount) constituentsCount.textContent = "加载中…";
      if (constituentsList) constituentsList.replaceChildren();
      const token = ++themeConstituentsFetchToken;
      fetch(`/market-indices/theme-constituents?thscode=${encodeURIComponent(item.thscode)}&kind=${encodeURIComponent(item.kind)}`)
        .then((response) => response.json())
        .then((result) => {
          if (token !== themeConstituentsFetchToken) return; // superseded by a newer pick
          themeConstituentsCache.set(item.thscode, result);
          paintConstituents(item, result);
        })
        .catch(() => {
          if (token !== themeConstituentsFetchToken) return;
          if (constituentsCount) constituentsCount.textContent = "加载失败";
        });
    };

    const renderTable = () => {
      renderThemeTable(themeTbody, themeItems, {
        search: themeSearch, sort: themeSort, activeThscode: themeThscode,
        onPick: (picked) => { themeThscode = picked.thscode; render(); },
        onOpenConstituents: openConstituentsModal,
      });
    };

    const renderTheme = () => {
      const item = themeItems.find((candidate) => candidate.thscode === themeThscode);
      if (!item) return;
      renderTable();
      const cached = themeHistoryCache.get(themeThscode);
      if (cached) { buildChart({ name: item.name, history: cached }); return; }
      teardownChart(canvas);
      if (markersLayer) markersLayer.replaceChildren();
      // Fetching a theme's ~5-year history over the network can take a
      // visible moment (unlike the benchmark charts, whose history is
      // already embedded in the page) — without this, teardownChart above
      // leaves the canvas blank for that whole stretch, which reads as
      // broken rather than loading.
      if (chartLoading) chartLoading.hidden = false;
      const token = ++themeFetchToken;
      fetch(`/market-indices/theme-history?thscode=${encodeURIComponent(themeThscode)}`)
        .then((response) => response.json())
        .then((history) => {
          if (token !== themeFetchToken) return; // superseded by a newer pick
          themeHistoryCache.set(themeThscode, history);
          buildChart({ name: item.name, history });
        })
        .catch(() => {})
        .finally(() => {
          // Only clear it if nothing newer superseded this request — a
          // superseded request's own finally must not hide the mask a later,
          // still-in-flight pick just showed.
          if (token === themeFetchToken && chartLoading) chartLoading.hidden = true;
        });
    };

    const render = () => {
      if (source === "theme") { renderTheme(); return; }
      const index = indices.find((candidate) => candidate.thscode === benchmarkThscode) || indices[0];
      buildChart(index);
      cards.forEach((card) => {
        const active = card.dataset.indexQuoteCard === index.thscode;
        card.classList.toggle("active", active);
        card.setAttribute("aria-pressed", String(active));
      });
    };

    cards.forEach((card) => {
      card.addEventListener("click", () => { benchmarkThscode = card.dataset.indexQuoteCard; render(); });
    });
    sourceButtons.forEach((button) => {
      button.addEventListener("click", () => {
        source = button.dataset.indexSource;
        sourceButtons.forEach((candidate) => {
          const active = candidate === button;
          candidate.classList.toggle("active", active);
          candidate.setAttribute("aria-pressed", String(active));
        });
        sourcePanels.forEach((sourcePanel) => {
          sourcePanel.hidden = sourcePanel.dataset.indexSourcePanel !== source;
        });
        render();
      });
    });
    themeSearchInput?.addEventListener("input", () => {
      themeSearch = themeSearchInput.value;
      renderTable();
    });
    themeSortButtons.forEach((button) => {
      button.addEventListener("click", () => {
        themeSort = button.dataset.indexThemeSort;
        themeSortButtons.forEach((candidate) => {
          const active = candidate === button;
          candidate.classList.toggle("active", active);
          candidate.setAttribute("aria-pressed", String(active));
        });
        renderTable();
      });
    });
    constituentsModalClose?.addEventListener("click", closeConstituentsModal);
    constituentsModal?.addEventListener("click", (event) => {
      if (event.target === constituentsModal) closeConstituentsModal();
    });
    // Same "never explicitly removed" tradeoff as the resize listener
    // further down -- a refresh replaces the whole partial (a new modal
    // node each time), so this accumulates one extra harmless listener per
    // refresh rather than being cleaned up, each just no-op-ing against
    // whichever modal reference it closed over once that one's detached.
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && constituentsModal && !constituentsModal.hidden) closeConstituentsModal();
    });
    modeButtons.forEach((button) => {
      button.addEventListener("click", () => {
        mode = button.dataset.indexChartMode;
        modeButtons.forEach((candidate) => {
          const active = candidate === button;
          candidate.classList.toggle("active", active);
          candidate.setAttribute("aria-pressed", String(active));
        });
        if (periodGroup) periodGroup.hidden = mode !== "candles";
        render();
      });
    });
    periodButtons.forEach((button) => {
      button.addEventListener("click", () => {
        period = button.dataset.indexChartPeriod;
        periodButtons.forEach((candidate) => {
          const active = candidate === button;
          candidate.classList.toggle("active", active);
          candidate.setAttribute("aria-pressed", String(active));
        });
        render();
      });
    });
    // Keeps the chart filling the viewport as the window is resized, not
    // just on first render. Debounced (window resize fires continuously
    // while dragging), and checks the canvas is still attached so this
    // doesn't keep rebuilding a chart that belongs to a panel a page
    // refresh already replaced (see loadAsyncRegion) -- the listener itself
    // is never explicitly removed, but becomes a harmless no-op once that
    // happens instead of leaking work.
    let resizeTimer = null;
    window.addEventListener("resize", () => {
      if (!document.contains(canvas)) return;
      clearTimeout(resizeTimer);
      resizeTimer = setTimeout(render, 150);
    });
    render();
  });
}
