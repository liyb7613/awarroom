// Same engine as the K-line chart (lightweight-charts), not a hand-rolled
// bars+SVG widget — reusing it gets real anti-aliased rendering, correct
// autoscaling, and properly formatted axis numbers for free, instead of
// re-deriving all of that (badly) by hand. Report periods aren't real
// calendar dates, so each period is given a synthetic ascending integer as
// its "time" (a raw number is a valid UTCTimestamp to the library).
//
// Neither HistogramSeries nor CandlestickSeries exposes a body/gap-ratio
// option — both render a bar at very nearly the full width of its own
// time slot no matter what barSpacing is (confirmed empirically: 10px,
// 16px, 30px slots all looked equally gapless). The only thing that
// reliably produces a real visible gap is a genuinely EMPTY slot between
// bars, so each real period sits at time = index*2, leaving every odd
// time a true whitespace column with no data point at all — TIME_STEP
// below is that 2, kept as one named constant since every place that
// converts between a period's array index and its chart-time value has
// to agree on it.
const TIME_STEP = 2;
const trackedFinancialCharts = new Set();

function disposeOrphanedFinancialCharts() {
  trackedFinancialCharts.forEach((canvas) => {
    if (document.contains(canvas)) return;
    if (canvas._chart) {
      try { canvas._chart.remove(); } catch (_) { /* already gone */ }
      canvas._chart = null;
    }
    if (canvas._chartResizeObserver) {
      canvas._chartResizeObserver.disconnect();
      canvas._chartResizeObserver = null;
    }
    trackedFinancialCharts.delete(canvas);
  });
}

function themeVar(name, fallback) {
  const value = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  return value || fallback;
}

function buildTrendChart(canvas, tooltip, periods, metric) {
  if (canvas._chart) {
    canvas._chart.remove();
    canvas._chart = null;
  }
  if (canvas._chartResizeObserver) {
    canvas._chartResizeObserver.disconnect();
    canvas._chartResizeObserver = null;
  }
  canvas.replaceChildren();
  const library = window.LightweightCharts;
  if (!library?.createChart || !library.CandlestickSeries || !library.LineSeries) return;

  const lightTheme = document.body.dataset.theme === "light";
  const textColor = lightTheme ? "#607087" : "#8ea0b8";
  const gridColor = lightTheme ? "rgba(91,112,137,.12)" : "rgba(126,151,178,.10)";
  const borderColor = lightTheme ? "rgba(91,112,137,.22)" : "rgba(126,151,178,.20)";
  const barColor = themeVar("--cyan", "#42d6c7");
  const yoyColor = themeVar("--amber", "#f5b84b");

  const chart = library.createChart(canvas, {
    autoSize: true,
    height: 290,
    // fontSize down from the library default (12) — the axis labels/last-
    // value badges were reading more prominent than the bars' own value
    // labels, when the bars themselves are the actual point of this chart.
    layout: { background: { type: library.ColorType.Solid, color: "transparent" }, textColor, fontSize: 10, attributionLogo: true },
    grid: { vertLines: { color: gridColor }, horzLines: { color: gridColor } },
    // A fixed minimumWidth on both scales (rather than letting each auto-
    // size to its own label text) is what keeps the pane itself — and so
    // the bars' width — identical across every metric tab: "-198.73%" and
    // "17.08%" are different lengths, so without this the axis column (and
    // therefore the whole plot pane) would resize per tab, which is exactly
    // why switching tabs used to visibly reflow the chart (and the table
    // under it) instead of just swapping the data in place.
    // entireTextOnly: the lowest/highest auto-picked gridline value can land
    // essentially ON the pane's own top/bottom edge — without this, that
    // label just renders straddling the border line instead of being
    // skipped, which is what actually looked like "covered by the line
    // below it". This tells the axis to only draw a tick label when it
    // fully fits, dropping the ones that don't rather than crowd them in.
    rightPriceScale: { borderColor, minimumWidth: 80, entireTextOnly: true },
    leftPriceScale: { visible: true, borderColor, minimumWidth: 80, entireTextOnly: true },
    // Native tick labels, not a hand-positioned DOM overlay — a DOM overlay
    // computed via timeToCoordinate is a SEPARATE layer from the actual bar
    // rendering and can drift out of sync with it (subpixel/DPR rounding,
    // async timing); a tick drawn by the library itself is painted in the
    // same pass, on the same canvas, as the bars, so it is structurally
    // impossible for it to disagree with them. The tradeoff: the library's
    // own tick generator skips labels it decides are too close together, so
    // a narrow host (e.g. the /quote modal) won't get one label per single
    // bar — same as any dense bar/candle chart. Odd (whitespace) times
    // always format blank; real bar times map back through TIME_STEP to
    // that period's shortened label ("2018年报" -> "18年报").
    timeScale: {
      borderColor,
      tickMarkFormatter: (time) => {
        if (Number(time) % TIME_STEP !== 0) return "";
        const label = periods[Number(time) / TIME_STEP];
        return label ? label.replace(/^20(\d{2})/, "$1") : "";
      },
    },
    // The built-in crosshair axis labels read straight off the synthetic
    // per-period index (an integer standing in for a real date/price, see
    // this file's own top comment) — neither priceFormat nor
    // tickMarkFormatter reaches those specific labels, so left alone they'd
    // show raw unformatted numbers and a nonsense 1970-something date.
    // subscribeCrosshairMove's own tooltip below already covers this same
    // information properly formatted, so the native labels are just turned
    // off rather than fought.
    crosshair: {
      mode: library.CrosshairMode.Normal,
      horzLine: { labelVisible: false },
      vertLine: { labelVisible: false },
    },
    handleScroll: false, handleScale: false,
    localization: { locale: "zh-CN" },
  });

  // CandlestickSeries, not HistogramSeries — a histogram bar always renders
  // at ~full slot width (there's no body/gap-ratio option on it at all, per
  // HistogramSeries().options()), which is fine for a dense volume strip
  // but turns 9 big categorical bars into a solid touching block. A candle
  // body only ever fills a narrower, visually gapped fraction of its slot
  // BY DESIGN (that's the whole reason K-line charts don't look like solid
  // blocks) — faking each bar as a flat candle from 0 to its value reuses
  // that for free, one flat color throughout since this isn't OHLC price
  // action.
  const bars = chart.addSeries(library.CandlestickSeries, {
    priceScaleId: "right",
    upColor: barColor, downColor: barColor, borderUpColor: barColor, borderDownColor: barColor,
    wickVisible: false,
    // .toFixed(2), not a bare template-literal interpolation of value — the
    // axis's own auto-picked gridline values are computed internally by the
    // library (repeated division/addition), and stringifying one directly
    // exposed raw float error as literal digits (e.g. "0.30000000000000004"),
    // even a stray "e-17" scientific-notation near-zero on stocks with a
    // small EPS range.
    priceFormat: { type: "custom", formatter: (value) => `${value.toFixed(2)}${metric.unit}`, minMove: 0.01 },
  });
  bars.setData(periods.map((_, index) => {
    const value = metric.values[index] ?? 0;
    return { time: index * TIME_STEP, open: 0, close: value, high: Math.max(0, value), low: Math.min(0, value) };
  }));
  // Per-bar value labels — aboveBar/belowBar anchor to that bar's own
  // high/low, so a positive bar's label sits clear above its top and a
  // negative bar's sits clear below its bottom, never over the bar itself.
  // size:0 suppresses the marker's own glyph (a dot/arrow) — only the text
  // is wanted here, not a second shape competing with the bar underneath it.
  if (library.createSeriesMarkers) {
    const valueMarkers = periods
      .map((_, index) => ({ index, value: metric.values[index] }))
      .filter(({ value }) => value !== null && value !== undefined)
      .map(({ index, value }) => ({
        time: index * TIME_STEP,
        position: value >= 0 ? "aboveBar" : "belowBar",
        color: textColor,
        shape: "circle",
        size: 0,
        text: `${value.toFixed(2)}${metric.unit}`,
      }));
    library.createSeriesMarkers(bars, valueMarkers);
  }

  // A YoY% swing off a near-zero prior-year base (common right after a
  // break-even or loss year) can run into the thousands of percent — a real
  // number, but plotting it would stretch this whole axis so hard that
  // every OTHER period's normal, meaningful swing gets squeezed flat next
  // to it. Capped out here (the line just gaps across that one point)
  // rather than clipped/rescaled, since either of those would draw a
  // point at a fabricated position; the real value is still exact in the
  // tooltip and the table below.
  const YOY_PLOT_CAP = 300;
  const yoyRows = periods
    .map((_, index) => ({ time: index * TIME_STEP, value: metric.yoy[index] }))
    .filter((row) => row.value !== null && row.value !== undefined && Math.abs(row.value) <= YOY_PLOT_CAP);
  let line = null;
  if (yoyRows.length >= 2) {
    line = chart.addSeries(library.LineSeries, {
      priceScaleId: "left",
      color: yoyColor,
      lineWidth: 2,
      pointMarkersVisible: true,
      priceFormat: { type: "custom", formatter: (value) => `${value > 0 ? "+" : ""}${value.toFixed(2)}%`, minMove: 0.01 },
    });
    line.setData(yoyRows);
  } else {
    chart.priceScale("left").applyOptions({ visible: false });
  }

  // scaleMargins is applied AFTER both series exist — set on a scale before
  // anything is actually plotted on it doesn't reliably stick, which is why
  // the tallest bar/line point was still touching the pane's own top/bottom
  // edge (and the border line right under it) despite this being set.
  chart.priceScale("right").applyOptions({ scaleMargins: { top: 0.18, bottom: 0.18 } });
  if (line) chart.priceScale("left").applyOptions({ scaleMargins: { top: 0.18, bottom: 0.18 } });

  // setVisibleLogicalRange's "logical index" counts REAL bars only — it
  // ignores the whitespace time slots entirely for range/spacing purposes
  // (confirmed by direct pixel measurement: requesting the totalSpan-sized
  // range, in raw time units, only ever filled about HALF the pane, bars
  // crowded to one side; requesting periods.length instead — the real bar
  // count — filled it edge to edge). The whitespace gaps themselves still
  // render exactly as designed either way, since they come from the actual
  // data (real bars 2 time-units apart), not from the requested range.
  // No artificial padding/cap here — an earlier version capped how wide
  // each bar could get on the (then-narrower) /quote modal, but that same
  // cap silently fights the modal's own native x-axis labels: the library's
  // tick generator only places one label per bar once each bar gets roughly
  // 80px+ of room, and the modal was widened specifically to clear that
  // threshold naturally. Capping barSpacing back down would un-clear it.
  const timeScale = chart.timeScale();
  // 0.15 rather than the library's implicit half-a-bar (0.5) edge margin —
  // that default left a visibly wide gap between the first/last bar and the
  // pane's own boundary lines; this only affects that outer margin, not
  // barSpacing itself, so it doesn't touch bar width or native tick spacing.
  const EDGE_MARGIN = 0.15;
  const fitToWidth = () => {
    const paneWidth = Math.max(0, ...Array.from(canvas.querySelectorAll("canvas")).map((node) => node.clientWidth));
    if (!paneWidth) return;
    timeScale.setVisibleLogicalRange({ from: -EDGE_MARGIN, to: periods.length - 1 + EDGE_MARGIN });
  };
  fitToWidth();
  const resizeObserver = new ResizeObserver(fitToWidth);
  resizeObserver.observe(canvas);
  canvas._chart = chart;
  canvas._chartResizeObserver = resizeObserver;
  trackedFinancialCharts.add(canvas);

  const number = (value, digits = 2) => Number(value ?? 0).toFixed(digits);
  chart.subscribeCrosshairMove((param) => {
    if (!tooltip) return;
    // Hovering exactly over one of the whitespace gap columns (see TIME_STEP
    // above) has no period to show — the tooltip just hides for that sliver,
    // same as hovering completely off the chart.
    if (!param.point || param.time === undefined || Number(param.time) % TIME_STEP !== 0) {
      tooltip.hidden = true;
      return;
    }
    const index = Number(param.time) / TIME_STEP;
    const period = periods[index];
    if (!period) { tooltip.hidden = true; return; }
    const value = metric.values[index];
    const yoy = metric.yoy[index];
    const title = document.createElement("b");
    title.textContent = period;
    const valueLine = document.createElement("span");
    valueLine.textContent = `${metric.label} ${value === null || value === undefined ? "—" : number(value) + metric.unit}`;
    const yoyLine = document.createElement("span");
    if (yoy === null || yoy === undefined) {
      yoyLine.textContent = "同比 —";
    } else {
      yoyLine.className = yoy > 0 ? "up" : yoy < 0 ? "down" : "";
      yoyLine.textContent = `同比 ${yoy > 0 ? "+" : ""}${number(yoy)}%`;
    }
    tooltip.replaceChildren(title, valueLine, yoyLine);
    tooltip.hidden = false;
    const left = Math.min(Math.max(param.point.x + 16, 4), Math.max(4, canvas.clientWidth - tooltip.offsetWidth - 4));
    const top = Math.min(Math.max(param.point.y + 16, 4), Math.max(4, canvas.clientHeight - tooltip.offsetHeight - 4));
    tooltip.style.transform = `translate(${left}px, ${top}px)`;
  });
}

function buildTrendTable(container, periods, metric) {
  const table = document.createElement("table");
  table.className = "financials-trend-data-table";
  const colgroup = document.createElement("colgroup");
  ["col-period", "col-value", "col-yoy"].forEach((className) => {
    const col = document.createElement("col");
    col.className = className;
    colgroup.appendChild(col);
  });
  table.appendChild(colgroup);
  const thead = document.createElement("thead");
  const headRow = document.createElement("tr");
  ["报告期", "数值", "同比"].forEach((text) => {
    const th = document.createElement("th");
    th.textContent = text;
    headRow.appendChild(th);
  });
  thead.appendChild(headRow);
  const tbody = document.createElement("tbody");
  // Newest period first reads better in a table than the chart's oldest-
  // first left-to-right order.
  for (let index = periods.length - 1; index >= 0; index--) {
    const tr = document.createElement("tr");
    const periodCell = document.createElement("td");
    periodCell.textContent = periods[index];
    const value = metric.values[index];
    const valueCell = document.createElement("td");
    valueCell.textContent = value === null || value === undefined ? "—" : `${value}${metric.unit}`;
    const yoy = metric.yoy[index];
    const yoyCell = document.createElement("td");
    if (yoy === null || yoy === undefined) {
      yoyCell.textContent = "—";
    } else {
      yoyCell.textContent = `${yoy > 0 ? "+" : ""}${yoy}%`;
      yoyCell.className = yoy > 0 ? "up" : yoy < 0 ? "down" : "";
    }
    tr.append(periodCell, valueCell, yoyCell);
    tbody.appendChild(tr);
  }
  table.append(thead, tbody);
  container.replaceChildren(table);
}

export function initializeFinancialsPanels() {
  disposeOrphanedFinancialCharts();
  document.querySelectorAll("[data-financials-panel]").forEach((panel) => {
    if (panel.dataset.financialsBound) return;
    panel.dataset.financialsBound = "true";
    const dataNode = panel.querySelector("[data-financials-data]");
    let trend = null;
    try { trend = JSON.parse(dataNode?.textContent || "null"); } catch (_) { trend = null; }
    if (!trend || !Array.isArray(trend.metrics) || !trend.metrics.length) return;
    const canvas = panel.querySelector("[data-financials-chart-canvas]");
    const tooltip = panel.querySelector("[data-financials-chart-tooltip]");
    const tableContainer = panel.querySelector("[data-financials-trend-table]");
    const tabs = panel.querySelectorAll("[data-financials-metric]");
    const render = (key) => {
      const metric = trend.metrics.find((candidate) => candidate.key === key) || trend.metrics[0];
      if (canvas) buildTrendChart(canvas, tooltip, trend.periods, metric);
      if (tableContainer) buildTrendTable(tableContainer, trend.periods, metric);
      tabs.forEach((tab) => {
        const active = tab.dataset.financialsMetric === metric.key;
        tab.classList.toggle("active", active);
        tab.setAttribute("aria-pressed", String(active));
      });
    };
    tabs.forEach((tab) => {
      tab.addEventListener("click", () => render(tab.dataset.financialsMetric));
    });
    render(trend.metrics[0].key);
  });
}
