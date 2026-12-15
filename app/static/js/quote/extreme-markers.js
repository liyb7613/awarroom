// Finds which bar carries the visible window's highest high / lowest low.
// getVisibleLogicalRange returns fractional bar indices (mid-scroll it can
// even dip slightly outside [0, rows.length-1]) — clamp before slicing so a
// partially-scrolled edge bar doesn't get missed or throw on an out-of-range
// index.
function findVisibleExtremes(rows, timeScale) {
  const range = timeScale.getVisibleLogicalRange();
  if (!range || !rows.length) return null;
  const from = Math.max(0, Math.ceil(range.from));
  const to = Math.min(rows.length - 1, Math.floor(range.to));
  if (from > to) return null;
  let highBar = rows[from];
  let lowBar = rows[from];
  for (let i = from + 1; i <= to; i++) {
    if (Number(rows[i].high) > Number(highBar.high)) highBar = rows[i];
    if (Number(rows[i].low) < Number(lowBar.low)) lowBar = rows[i];
  }
  return { highBar, lowBar };
}

// Repositions the two always-on "区间最高/最低" markers (an arrowhead glued to
// the exact high/low point, price text trailing to its right — same visual
// as 同花顺/moomoo) to track whatever's currently visible, same trigger set
// as positionExecutionMarkers: initial draw, pan/zoom, and resize. The arrow
// itself is a CSS ::before triangle (see app.css) — this only sets the price
// text.
export function positionExtremeMarkers(root, chart, candles, rows) {
  const layer = root.querySelector("[data-stock-chart-markers]");
  if (!layer) return;
  const canvas = root.querySelector("[data-stock-chart-canvas]");
  const width = canvas ? canvas.clientWidth : 0;
  const highNode = layer.querySelector('[data-marker-extreme="high"]');
  const lowNode = layer.querySelector('[data-marker-extreme="low"]');
  if (!highNode || !lowNode) return;
  const timeScale = chart.timeScale();
  const extremes = findVisibleExtremes(rows, timeScale);
  if (!extremes) { highNode.hidden = true; lowNode.hidden = true; return; }
  // timeToCoordinate lands exactly on the bar's own center — the same x the
  // wick is drawn at — so anchoring the arrow there puts it right on top of
  // the candle. Nudge it out by exactly the candle's own half-width so the
  // arrow's tip just grazes the bar's right edge, rather than sitting on top
  // of it (offset 0) or drifting onto the next bar (too large an offset).
  const barSpacing = timeScale.options().barSpacing || 8;
  const edgeOffset = barSpacing / 2;
  const place = (node, bar, price) => {
    const x = timeScale.timeToCoordinate(bar.trade_date);
    const y = candles.priceToCoordinate(price);
    if (x === null || y === null) { node.hidden = true; return; }
    node.textContent = Number(price).toFixed(2);
    node.hidden = false;
    node.style.top = `${y}px`;
    // Anchored just past the candle's edge by default — only pulled back
    // when that would push the label past the canvas's right edge, e.g. the
    // extreme sits on the most recent bar.
    node.style.left = `${Math.min(x + edgeOffset, Math.max(0, width - node.offsetWidth - 4))}px`;
  };
  place(highNode, extremes.highBar, extremes.highBar.high);
  place(lowNode, extremes.lowBar, extremes.lowBar.low);
}
