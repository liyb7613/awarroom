export function buildExecutionFlags(executions) {
  // Same-day buy + sell is a 做T round trip — flag it as one T instead of a
  // separate B and S so the chart reads as "what happened that day", not a
  // literal transaction log. The individual legs (quantity/price/amount)
  // are kept on the flag itself, though — collapsing to one marker per day
  // is purely a "what happened" summary; clicking the marker still needs
  // the real transaction detail underneath it.
  const byDate = new Map();
  executions.forEach((item) => {
    const key = String(item.trade_date);
    const bucket = byDate.get(key) || { buy: false, sell: false, legs: [] };
    if (item.side === "buy") bucket.buy = true; else bucket.sell = true;
    bucket.legs.push(item);
    byDate.set(key, bucket);
  });
  const flags = [];
  byDate.forEach((bucket, trade_date) => {
    const kind = bucket.buy && bucket.sell ? "t" : bucket.buy ? "buy" : "sell";
    flags.push({ trade_date, kind, legs: bucket.legs });
  });
  return flags;
}

// A separate concern from the B/S/T flag above (which only summarizes "what
// happened this day"): one small dot per side per day, sitting exactly at
// that side's own volume-weighted execution price — so a 做T day still shows
// where the buy landed AND where the sell landed, even though they collapse
// into a single flag.
export function buildExecutionDots(executions) {
  const byKey = new Map();
  executions.forEach((item) => {
    const key = `${item.trade_date}|${item.side}`;
    const bucket = byKey.get(key) || { trade_date: String(item.trade_date), side: item.side, legs: [] };
    bucket.legs.push(item);
    byKey.set(key, bucket);
  });
  const dots = [];
  byKey.forEach((bucket) => {
    const totalQty = bucket.legs.reduce((sum, leg) => sum + Number(leg.quantity), 0);
    if (!totalQty) return;
    const price = bucket.legs.reduce((sum, leg) => sum + Number(leg.price) * Number(leg.quantity), 0) / totalQty;
    dots.push({ trade_date: bucket.trade_date, side: bucket.side, price, legs: bucket.legs });
  });
  return dots;
}

// The PDF export loads this exact module graph too (see pdf_render.py), but
// through a file:// page rather than the live app's http(s) origin -- the
// only reliable, zero-plumbing way to tell "am I being rendered for print"
// apart from "am I the live web page" from inside this shared file.
const IS_PRINT_EXPORT = typeof location !== "undefined" && location.protocol === "file:";

export function positionExecutionMarkers(root, chart, candles, rowByDate) {
  const layer = root.querySelector("[data-stock-chart-markers]");
  if (!layer) return;
  const canvas = root.querySelector("[data-stock-chart-canvas]");
  const width = canvas ? canvas.clientWidth : 0;
  const height = canvas ? canvas.clientHeight : 0;
  if (canvas) {
    // The layer shares the canvas's positioned ancestor, so aligning its box
    // to the canvas's own offset lets chart coordinates (relative to the
    // canvas) be used directly as the layer's local left/top with no
    // separate offset math to keep in sync with the shell's CSS padding.
    layer.style.left = `${canvas.offsetLeft}px`;
    layer.style.top = `${canvas.offsetTop}px`;
    layer.style.width = `${canvas.clientWidth}px`;
    layer.style.height = `${canvas.clientHeight}px`;
  }
  const timeScale = chart.timeScale();
  const visibleRange = timeScale.getVisibleRange();
  layer.querySelectorAll("[data-marker-flag]").forEach((node) => {
    const trade_date = node.dataset.markerFlag;
    const kind = node.dataset.markerKind;
    const row = rowByDate.get(trade_date);
    // timeToCoordinate clamps to the canvas edge instead of returning null for
    // a date scrolled out of view, so a plain pixel-bounds check isn't enough —
    // confirm the date itself is inside the currently visible range first.
    const inRange = visibleRange && trade_date >= visibleRange.from && trade_date <= visibleRange.to;
    // Print-only: snapped to the half-pixel grid Lightweight Charts itself
    // draws the candle's thin wick/body lines on (round(x) + 0.5, the
    // standard canvas "crisp 1px stroke" convention) -- confirmed
    // pixel-exact against an actual exported PDF's rendered wick position.
    // The live web page never needed this (its own on-screen compositor
    // was already centering these correctly) and applying it there shifted
    // markers up to ~1px right of where they belong, so it's gated to the
    // print export only. The dot loop below mirrors this same gate.
    const rawX = inRange ? timeScale.timeToCoordinate(trade_date) : null;
    const x = rawX === null ? null : (IS_PRINT_EXPORT ? Math.round(rawX) + 0.5 : rawX);
    if (!row || x === null) { node.hidden = true; return; }
    const above = kind !== "buy";
    const anchorPrice = above ? Number(row.high) : Number(row.low);
    const y = candles.priceToCoordinate(anchorPrice);
    if (y === null || x < -20 || x > width + 20) { node.hidden = true; return; }
    node.hidden = false;
    // A candle's high (or low) can land close enough to the price scale's
    // own edge that the flag's usual offset would push it above/below the
    // canvas entirely -- the shell clips overflow, so an unclamped flag
    // there renders visibly cut in half rather than just "a bit tight".
    // The chart's own top scale margin (data-stock-chart-top-margin) is
    // sized to make this rare, but it's a percentage of a price range that
    // varies per stock/window, so it can't guarantee the exact pixel gap
    // this fixed-size flag needs -- clamp here as the real guarantee.
    const FLAG_HEIGHT = 16;
    const top = above ? Math.max(y - 8 - 22, 2) : Math.min(y + 8, height - FLAG_HEIGHT - 2);
    node.style.left = `${x}px`;
    node.style.top = `${top}px`;
  });
  layer.querySelectorAll("[data-marker-dot]").forEach((node) => {
    const trade_date = node.dataset.markerDot;
    const price = Number(node.dataset.dotPrice);
    const inRange = visibleRange && trade_date >= visibleRange.from && trade_date <= visibleRange.to;
    // Print-only, same half-pixel snap as the flag loop above -- the PDF
    // print CSS draws this dot with clip-path circles instead of
    // border-radius+border (see .stock-chart-dot in the print templates):
    // a synthetic sweep confirmed the print engine snaps a border-radius
    // circle's sub-pixel position to a coarse, discontinuous grid (flat
    // across most of each 1px bucket, hard jump at the boundary), while a
    // clip-path circle responds smoothly/linearly like the flag's clip-path
    // polygon does. The live web page's own compositor already centers the
    // original border-radius dot correctly, so this snap is gated to print
    // only -- applying it unconditionally shifted the live dot visibly
    // right.
    const rawX = inRange ? timeScale.timeToCoordinate(trade_date) : null;
    const x = rawX === null ? null : (IS_PRINT_EXPORT ? Math.round(rawX) + 0.5 : rawX);
    const y = x === null ? null : candles.priceToCoordinate(price);
    if (x === null || y === null || x < -10 || x > width + 10) { node.hidden = true; return; }
    node.hidden = false;
    node.style.left = `${x}px`;
    node.style.top = `${y}px`;
  });
  // An open popover is anchored to a specific marker's on-screen position —
  // keep it riding along through pan/zoom/resize same as the marker itself,
  // or close it once that marker scrolls off-screen entirely.
  const popover = root._executionPopover;
  if (popover && !popover.hidden) {
    const activeNode = layer.querySelector(`[data-marker-flag="${popover.dataset.forDate}"]`);
    const flag = (root._executionFlags || []).find((item) => item.trade_date === popover.dataset.forDate);
    if (!activeNode || activeNode.hidden || !flag) hideExecutionPopover(root);
    else showExecutionPopover(root, activeNode, flag);
  }
}

export function getExecutionPopover(root) {
  if (root._executionPopover) return root._executionPopover;
  const el = document.createElement("div");
  el.className = "execution-popover";
  el.hidden = true;
  root.appendChild(el);
  root._executionPopover = el;
  return el;
}

export function hideExecutionPopover(root) {
  const popover = root._executionPopover;
  if (popover) { popover.hidden = true; delete popover.dataset.forDate; }
}

// A B/S/T flag is a "what happened that day" summary, not the real ledger —
// clicking it shows the actual leg(s) underneath: quantity, price, and
// gross amount for each execution, side by side for a same-day 做T pair.
export function showExecutionPopover(root, node, flag) {
  const canvas = root.querySelector("[data-stock-chart-canvas]");
  if (!canvas) return;
  const popover = getExecutionPopover(root);
  popover.replaceChildren();
  const title = document.createElement("b");
  title.textContent = flag.trade_date;
  popover.appendChild(title);
  flag.legs.forEach((leg) => {
    const row = document.createElement("span");
    row.className = leg.side === "buy" ? "up" : "down";
    const sideLabel = leg.side === "buy" ? "买入" : "卖出";
    const amount = Number(leg.amount || 0).toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    row.textContent = `${sideLabel} ${Number(leg.quantity)} 股 · 均价 ${Number(leg.price).toFixed(2)} · 金额 ¥${amount}`;
    popover.appendChild(row);
  });
  const above = flag.kind !== "buy";
  const gap = 8, markerHeight = 18;
  const nodeLeft = parseFloat(node.style.left) || 0;
  const nodeTop = parseFloat(node.style.top) || 0;
  popover.classList.toggle("above", above);
  popover.classList.toggle("below", !above);
  popover.dataset.forDate = flag.trade_date;
  // Must be visible before measuring offsetWidth ([hidden] is display:none).
  popover.hidden = false;
  // A marker near either edge of the chart would otherwise center the
  // popover right off the side of the canvas (or the viewport) — clamp its
  // centered position to stay fully inside the plot area, same idea as the
  // crosshair tooltip already does with its own fixed corner placement.
  const halfWidth = popover.offsetWidth / 2;
  const centerX = canvas.offsetLeft + nodeLeft;
  const minCenter = canvas.offsetLeft + halfWidth + 4;
  const maxCenter = canvas.offsetLeft + canvas.clientWidth - halfWidth - 4;
  const clampedCenterX = Math.min(Math.max(centerX, minCenter), maxCenter);
  popover.style.left = `${clampedCenterX}px`;
  popover.style.top = `${canvas.offsetTop + (above ? nodeTop - gap : nodeTop + markerHeight + gap)}px`;
}
