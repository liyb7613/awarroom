// Same comma-grouped convention as the |money Jinja filter (main.py) --
// tooltip text here is plain JS-built strings, not templates, so it needs
// its own formatter to match instead of the toFixed(2) it used to use.
function formatMoney(value) {
  const sign = value >= 0 ? "+" : "";
  return `${sign}${value.toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
}

function chartTheme() {
  const lightTheme = document.body.dataset.theme === "light";
  return {
    lightTheme,
    upColor: "#ef5350",
    downColor: "#26a69a",
    textColor: lightTheme ? "#607087" : "#8ea0b8",
    gridColor: lightTheme ? "rgba(91,112,137,.12)" : "rgba(126,151,178,.10)",
    borderColor: lightTheme ? "rgba(91,112,137,.22)" : "rgba(126,151,178,.20)",
  };
}

function baseChartOptions(library, timeScaleOverrides) {
  const theme = chartTheme();
  return {
    autoSize: true,
    height: 220,
    layout: { background: { type: library.ColorType.Solid, color: "transparent" }, textColor: theme.textColor, attributionLogo: true },
    grid: { vertLines: { color: theme.gridColor }, horzLines: { color: theme.gridColor } },
    crosshair: { mode: library.CrosshairMode.Normal },
    rightPriceScale: { borderColor: theme.borderColor },
    timeScale: { borderColor: theme.borderColor, timeVisible: false, rightOffset: 8, ...timeScaleOverrides },
    // Unlike the K-line chart, these two sit in an ordinary scrolling page --
    // mouse-wheel zoom/pan here would hijack the page scroll the moment the
    // cursor crosses the chart, so all scroll/scale interaction is off. The
    // fixed barSpacing above still keeps a handful of bars/points from
    // stretching to fill the width when the filtered range is short; with no
    // pan available, anything beyond what fits is reached by narrowing the
    // date filter instead of scrolling the chart itself.
    handleScroll: false,
    handleScale: false,
    localization: { locale: "zh-CN" },
  };
}

// Same subscribeCrosshairMove + absolutely-positioned tooltip pattern the
// K-line chart uses (chart-core.js) -- lightweight-charts renders into its
// own internal canvas, so a plain mousemove listener on the wrapper (what
// this used to do, back when these were hand-rolled canvas charts) never
// fires; the crosshair subscription is the library's own hook for this.
function wireTooltip(chart, container, tooltip, renderContent) {
  chart.subscribeCrosshairMove((param) => {
    if (!tooltip || !param.time || !param.point || param.point.x < 0 || param.point.y < 0 || param.point.x > container.clientWidth || param.point.y > container.clientHeight) {
      if (tooltip) tooltip.hidden = true;
      return;
    }
    const content = renderContent(param);
    if (!content) { tooltip.hidden = true; return; }
    tooltip.replaceChildren(...content);
    tooltip.hidden = false;
    const left = Math.min(Math.max(param.point.x + 18, 12), Math.max(12, container.clientWidth - tooltip.offsetWidth - 12));
    const top = Math.min(Math.max(param.point.y + 18, 12), Math.max(12, container.clientHeight - tooltip.offsetHeight - 12));
    tooltip.style.transform = `translate(${left}px, ${top}px)`;
  });
}

// lightweight-charts doesn't stretch bars to fill a wide container on its
// own — fitContent() only guarantees every bar is visible at whatever
// barSpacing the chart was given, so a handful of bars at a small fixed
// spacing just leaves the rest of the container blank. Scaling spacing to
// the container's own width (capped so it doesn't go absurd with only one
// or two bars) is what actually fills the row. rightOffset (in bar-widths,
// matching whatever the chart itself was given) has to count toward the
// same budget: it reserves that much empty space to the right of the last
// bar, so leaving it out of the divisor understates the true content width
// needed -- fitContent() then can't fit every bar at the returned spacing
// and silently drops the oldest ones off the left edge instead of
// shrinking to fit. Only visible once count is small enough (e.g. 12
// months) for a couple of bar-widths to be a real fraction of the total;
// harmless to include for the larger day-count charts too.
function fillingBarSpacing(container, count, { min = 14, max = 60, rightOffset = 0 } = {}) {
  if (!count) return min;
  // The right price scale's real rendered width for these charts' currency
  // labels (e.g. "-6636.89") measures ~78px, not the 56px this used to
  // assume -- that gap alone was enough of the "why is there empty space
  // on the right" symptom to matter once rightOffset is also accounted
  // for (see above), on top of it. The chart hasn't been created yet at
  // this point (this is what configures its creation), so there's no
  // real width to read back; 80 is close to that measured value rather
  // than a fresh guess.
  return Math.min(max, Math.max(min, (container.clientWidth - 80) / (count + rightOffset)));
}

function drawMonthlyBarChart(shell) {
  const container = shell.querySelector(".stats-chart-container");
  const tooltip = shell.querySelector("[data-stats-tooltip]");
  const dataTag = shell.querySelector("[data-stats-monthly-data]");
  if (!container || !dataTag) return;
  const months = JSON.parse(dataTag.textContent || "[]");
  const monthByTime = new Map(months.map((month) => [`${month.month}-01`, month]));
  if (shell._chart) { shell._chart.remove(); shell._chart = null; }
  container.replaceChildren();
  const library = window.LightweightCharts;
  if (!months.length || !library?.createChart || !library.HistogramSeries) return;
  const theme = chartTheme();
  const chart = library.createChart(container, baseChartOptions(library, {
    // max defaults to 60 in fillingBarSpacing, sized for the old sparse
    // month lists (as few as 1-2 real bars) -- now that a month is always
    // zero-filled rather than just absent (see build_trading_statistics),
    // a real "this year" view is a reliable 12 bars, and 60px/bar clamps
    // well short of a typical panel's width, leaving unfilled space on one
    // side instead of stretching evenly across the row like every other
    // chart here does.
    // rightOffset dropped to 0 -- fine as a couple of bar-widths on a 30+
    // bar day chart, but for this chart's fixed, small 12-bar year grid
    // even a single reserved bar-width reads as a real unfilled gap on the
    // right (the left edge already carries an unavoidable, symmetric
    // half-bar margin from how a histogram bar centers on its time slot;
    // rightOffset was stacking asymmetric extra space on top of that).
    barSpacing: fillingBarSpacing(container, months.length, { min: 36, max: 100 }), minBarSpacing: 14, rightOffset: 0,
    tickMarkFormatter: (time) => String(time).slice(0, 7),
  }));
  const series = chart.addSeries(library.HistogramSeries, {
    priceFormat: { type: "price", precision: 2, minMove: 0.01 },
  });
  series.setData(months.map((month) => ({
    time: `${month.month}-01`,
    value: month.realized_pnl,
    color: month.realized_pnl >= 0 ? theme.upColor : theme.downColor,
  })));
  // This chart never called fitContent()/setVisibleRange() at all -- it
  // relied purely on the initial barSpacing guess plus lightweight-charts'
  // own default time-scale anchoring, which (confirmed live) is anchored
  // from the right: once the capped/computed barSpacing left any leftover
  // room, that room piled up as a single lopsided gap on the LEFT instead
  // of the content simply starting flush at the first bar. Explicitly
  // setting the visible range to the exact month span -- same fix already
  // used for the equity curve below -- forces it to actually fill the
  // container edge to edge regardless of screen width, instead of trusting
  // barSpacing math to land on the right answer on its own.
  chart.timeScale().setVisibleRange({ from: `${months[0].month}-01`, to: `${months[months.length - 1].month}-01` });
  wireTooltip(chart, container, tooltip, (param) => {
    const month = monthByTime.get(String(param.time));
    if (!month) return null;
    const title = document.createElement("b");
    title.textContent = month.month;
    const detail = document.createElement("span");
    if (month.is_future) {
      detail.textContent = "还没到这个月";
    } else {
      detail.className = month.realized_pnl > 0 ? "up" : month.realized_pnl < 0 ? "down" : "";
      detail.textContent = `已实现盈亏 ${formatMoney(month.realized_pnl)} · ${month.trade_count} 笔`;
    }
    return [title, detail];
  });
  shell._chart = chart;
}

// A custom date range that isn't exactly one calendar month (so no
// calendar grid) but is still short enough for day-level detail to be
// readable — same rendering as the monthly chart, just keyed by day
// instead of month. This is what actually fixes "why does my 10-day range
// show a monthly chart" — before this, any non-month-aligned range fell
// straight through to the month-bucketed chart no matter how short it was.
function drawDailyBarsChart(shell) {
  const container = shell.querySelector(".stats-chart-container");
  const tooltip = shell.querySelector("[data-stats-tooltip]");
  const dataTag = shell.querySelector("[data-stats-daily-bars-data]");
  if (!container || !dataTag) return;
  const days = JSON.parse(dataTag.textContent || "[]");
  const dayByTime = new Map(days.map((day) => [day.date, day]));
  if (shell._chart) { shell._chart.remove(); shell._chart = null; }
  container.replaceChildren();
  const library = window.LightweightCharts;
  if (!days.length || !library?.createChart || !library.HistogramSeries) return;
  const theme = chartTheme();
  const chart = library.createChart(container, baseChartOptions(library, {
    barSpacing: fillingBarSpacing(container, days.length, { rightOffset: 1 }), minBarSpacing: 3, rightOffset: 1,
  }));
  const series = chart.addSeries(library.HistogramSeries, {
    priceFormat: { type: "price", precision: 2, minMove: 0.01 },
  });
  series.setData(days.map((day) => ({
    time: day.date, value: day.realized_pnl,
    color: day.realized_pnl >= 0 ? theme.upColor : theme.downColor,
  })));
  chart.timeScale().fitContent();
  wireTooltip(chart, container, tooltip, (param) => {
    const day = dayByTime.get(String(param.time));
    if (!day) return null;
    const title = document.createElement("b");
    title.textContent = day.date;
    const detail = document.createElement("span");
    detail.className = day.realized_pnl > 0 ? "up" : day.realized_pnl < 0 ? "down" : "";
    detail.textContent = `已实现盈亏 ${formatMoney(day.realized_pnl)} · ${day.trade_count} 笔`;
    return [title, detail];
  });
  shell._chart = chart;
}

// The calendar's own cells only ever show realized P&L (from sells) — this
// is its companion, same day-axis, showing how many buys/sells actually
// happened each day instead of how much money moved. A quiet, all-green
// calendar day could still have been a busy day of small buys, and this is
// what would show that; a neutral cyan (not up/down red-green) since a
// trade count isn't itself a gain or a loss.
function drawActivityChart(shell) {
  const container = shell.querySelector(".stats-chart-container");
  const tooltip = shell.querySelector("[data-stats-tooltip]");
  const dataTag = shell.querySelector("[data-stats-activity-data]");
  if (!container || !dataTag) return;
  const days = JSON.parse(dataTag.textContent || "[]");
  const dayByTime = new Map(days.map((day) => [day.date, day]));
  if (shell._chart) { shell._chart.remove(); shell._chart = null; }
  container.replaceChildren();
  const library = window.LightweightCharts;
  if (!days.length || !library?.createChart || !library.HistogramSeries) return;
  const chart = library.createChart(container, baseChartOptions(library, {
    barSpacing: fillingBarSpacing(container, days.length, { max: 30, rightOffset: 1 }), minBarSpacing: 4, rightOffset: 1,
  }));
  const series = chart.addSeries(library.HistogramSeries, {
    color: "#42d6c7",
    priceFormat: { type: "price", precision: 0, minMove: 1 },
  });
  series.setData(days.map((day) => ({ time: day.date, value: day.buy_count + day.sell_count })));
  chart.timeScale().fitContent();
  // A count of buys/sells can never go negative, but a flat all-zero month
  // (nothing has traded yet) gives lightweight-charts' autoscale no real
  // range to work from, and its fallback pads well below 0 -- verified via
  // priceScale.getVisibleRange() actually returning {from:-5, to:5} for an
  // all-zero series despite this. autoscaleInfoProvider doesn't fix it
  // (the live scale never re-consults it after series creation), so this
  // sets and locks the range directly instead of trying to influence
  // autoscale's own computation.
  const activityMax = Math.max(1, ...days.map((day) => day.buy_count + day.sell_count));
  const rightScale = chart.priceScale("right");
  rightScale.setAutoScale(false);
  rightScale.setVisibleRange({ from: 0, to: activityMax });
  wireTooltip(chart, container, tooltip, (param) => {
    const day = dayByTime.get(String(param.time));
    if (!day) return null;
    const title = document.createElement("b");
    title.textContent = day.date;
    const detail = document.createElement("span");
    detail.textContent = `买入 ${day.buy_count} 笔 · 卖出 ${day.sell_count} 笔`;
    return [title, detail];
  });
  shell._chart = chart;
}

function drawEquityCurve(shell) {
  const container = shell.querySelector(".stats-chart-container");
  const tooltip = shell.querySelector("[data-stats-tooltip]");
  const dataTag = shell.querySelector("[data-stats-equity-data]");
  if (!container || !dataTag) return;
  const points = JSON.parse(dataTag.textContent || "[]");
  const pointByTime = new Map(points.map((point) => [point.date, point]));
  if (shell._chart) { shell._chart.remove(); shell._chart = null; }
  container.replaceChildren();
  const library = window.LightweightCharts;
  // A future day is whitespace data (time only, no cumulative_pnl) -- it
  // reserves its slot on the x-axis without being real data to plot or
  // color off of.
  const realPoints = points.filter((point) => point.cumulative_pnl !== undefined);
  if (!realPoints.length || !library?.createChart || !library.AreaSeries) return;
  const theme = chartTheme();
  const last = realPoints[realPoints.length - 1].cumulative_pnl;
  const lineColor = last >= 0 ? theme.upColor : theme.downColor;
  // Same fillingBarSpacing fix the other three charts already use (see its
  // own comment) -- this one was missed when the equity curve was still
  // just a handful of sparse close-date points close together, but now
  // that it's a full calendar-day series (including future whitespace
  // days), the gap between "content width" and "container width" is much
  // more visible: a fixed spacing left it hugging one side instead of
  // filling the row, worse the more whitespace days padded the count out.
  const chart = library.createChart(container, baseChartOptions(library, {
    barSpacing: fillingBarSpacing(container, points.length, { max: 100, rightOffset: 1 }), minBarSpacing: 3, rightOffset: 1,
  }));
  const series = chart.addSeries(library.AreaSeries, {
    lineColor, topColor: `${lineColor}33`, bottomColor: `${lineColor}03`,
    priceFormat: { type: "price", precision: 2, minMove: 0.01 },
  });
  series.setData(points.map((point) => (
    point.cumulative_pnl === undefined ? { time: point.date } : { time: point.date, value: point.cumulative_pnl }
  )));
  // fitContent() only fits the range that actually has a plotted value --
  // with mostly-whitespace future days, it zoomed in tight on just the
  // handful of real points instead of showing the full month, which is
  // the same "hugs one side" symptom fillingBarSpacing above fixes, just
  // for the visible time RANGE instead of the bar WIDTH. Setting the range
  // explicitly to the whole point list (whitespace included) is what
  // actually keeps every day's slot on the axis.
  chart.timeScale().setVisibleRange({ from: points[0].date, to: points[points.length - 1].date });
  wireTooltip(chart, container, tooltip, (param) => {
    const point = pointByTime.get(String(param.time));
    if (!point) return null;
    const title = document.createElement("b");
    title.textContent = point.date;
    const detail = document.createElement("span");
    if (point.cumulative_pnl === undefined) {
      detail.textContent = "还没到这一天";
    } else {
      detail.className = point.cumulative_pnl > 0 ? "up" : point.cumulative_pnl < 0 ? "down" : "";
      detail.textContent = `累计已实现盈亏 ${formatMoney(point.cumulative_pnl)}`;
    }
    return [title, detail];
  });
  shell._chart = chart;
}

// The calendar heatmap (single-month "时间维度" view) is a plain CSS grid,
// not a lightweight-charts series, so it needs its own hover wiring instead
// of wireTooltip's crosshair-subscription approach — same tooltip element
// and positioning logic, just driven by ordinary mouse events per cell.
function wireCalendarTooltip(shell) {
  const tooltip = shell.querySelector("[data-stats-tooltip]");
  if (!tooltip || shell.dataset.calendarBound) return;
  shell.dataset.calendarBound = "true";
  shell.querySelectorAll("[data-stats-day]").forEach((cell) => {
    cell.addEventListener("mouseenter", () => {
      const pnl = Number(cell.dataset.pnl || 0);
      const count = Number(cell.dataset.count || 0);
      const title = document.createElement("b");
      title.textContent = cell.dataset.date;
      const detail = document.createElement("span");
      if (cell.dataset.isFuture === "true") {
        detail.textContent = "还没到这一天";
      } else if (cell.dataset.isHoliday === "true") {
        detail.textContent = "休市";
      } else if (count) {
        detail.className = pnl > 0 ? "up" : pnl < 0 ? "down" : "";
        detail.textContent = `已实现盈亏 ${formatMoney(pnl)} · ${count} 笔 · ${cell.dataset.tickers}`;
      } else {
        detail.textContent = "当天没有卖出记录";
      }
      tooltip.replaceChildren(title, detail);
      tooltip.hidden = false;
    });
    cell.addEventListener("mousemove", (event) => {
      const shellRect = shell.getBoundingClientRect();
      const left = Math.min(Math.max(event.clientX - shellRect.left + 14, 8), Math.max(8, shellRect.width - tooltip.offsetWidth - 8));
      const top = Math.min(Math.max(event.clientY - shellRect.top + 14, 8), Math.max(8, shellRect.height - tooltip.offsetHeight - 8));
      tooltip.style.transform = `translate(${left}px, ${top}px)`;
    });
    cell.addEventListener("mouseleave", () => { tooltip.hidden = true; });
  });
}

export function initializeTradingStatsCharts() {
  const monthlyShell = document.querySelector("[data-stats-monthly-chart]");
  if (monthlyShell) drawMonthlyBarChart(monthlyShell);
  const dailyBarsShell = document.querySelector("[data-stats-daily-bars-chart]");
  if (dailyBarsShell) drawDailyBarsChart(dailyBarsShell);
  const activityShell = document.querySelector("[data-stats-activity-chart]");
  if (activityShell) drawActivityChart(activityShell);
  const equityShell = document.querySelector("[data-stats-equity-chart]");
  if (equityShell) drawEquityCurve(equityShell);
  const calendarShell = document.querySelector("[data-stats-calendar]");
  if (calendarShell) wireCalendarTooltip(calendarShell);
}
