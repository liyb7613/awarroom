// A day this stock had a 同花顺 异动 (涨停/跌停/大幅上涨/快速反弹/...),
// marked at a fixed row above the candles like the 龙虎榜 fire: it's about
// which DAY something happened, so only X follows the time scale. Its row
// sits below whichever of 当日计划/龙虎榜 the same day already has (see
// chart-core.js), so the three never land on top of each other.
//
// Phosphor Icons' "lightning-fill" (MIT licensed), from the same icon set as
// the 龙虎榜 fire and the 当日计划 flag. A solid bolt keeps its shape at this
// size, unlike the rounder glyphs that blur into blobs when filled.
export const ANOMALY_ICON_PATH = "M215.79,118.17a8,8,0,0,0-5-5.66L153.18,90.9l14.66-73.33a8,8,0,0,0-13.69-7l-112,120a8,8,0,0,0,3,13l57.63,21.61L88.16,238.43a8,8,0,0,0,13.69,7l112-120A8,8,0,0,0,215.79,118.17Z";

export function positionAnomalyMarkers(root, chart) {
  const layer = root.querySelector("[data-stock-chart-markers]");
  const canvas = root.querySelector("[data-stock-chart-canvas]");
  if (!layer || !canvas) return;
  const width = canvas.clientWidth;
  const timeScale = chart.timeScale();
  const visibleRange = timeScale.getVisibleRange();
  layer.querySelectorAll("[data-marker-anomaly]").forEach((node) => {
    const date = node.dataset.markerAnomaly;
    // Same clamped-coordinate trap as positionDragonTigerMarkers.
    const inRange = visibleRange && date >= visibleRange.from && date <= visibleRange.to;
    const x = inRange ? timeScale.timeToCoordinate(date) : null;
    if (x === null || x < -10 || x > width + 10) { node.hidden = true; return; }
    node.hidden = false;
    node.style.left = `${x}px`;
  });
  const popover = root._anomalyPopover;
  if (popover && !popover.hidden) {
    const activeNode = layer.querySelector(`[data-marker-anomaly="${popover.dataset.forDate}"]`);
    const event = (root._anomalyMarkers || []).find((item) => item.trade_date === popover.dataset.forDate);
    if (!activeNode || activeNode.hidden || !event) hideAnomalyPopover(root);
    else showAnomalyPopover(root, activeNode, event);
  }
}

export function getAnomalyPopover(root) {
  if (root._anomalyPopover) return root._anomalyPopover;
  const el = document.createElement("div");
  el.className = "plan-day-popover anomaly-popover";
  el.hidden = true;
  root.appendChild(el);
  root._anomalyPopover = el;
  return el;
}

export function hideAnomalyPopover(root) {
  const popover = root._anomalyPopover;
  if (popover) { popover.hidden = true; delete popover.dataset.forDate; }
}

// Same read-only popover pattern as showDragonTigerPopover. A day can carry
// more than one tag (e.g. 快速反弹 then 涨停); each gets its own block.
export function showAnomalyPopover(root, node, event) {
  const canvas = root.querySelector("[data-stock-chart-canvas]");
  if (!canvas) return;
  const popover = getAnomalyPopover(root);
  popover.replaceChildren();
  const title = document.createElement("b");
  title.className = "dragon-tiger-popover-title";
  title.textContent = `${event.trade_date} 异动`;
  popover.appendChild(title);
  const items = (event.items && event.items.length) ? event.items : [{}];
  items.forEach((item, index) => {
    const header = document.createElement("div");
    header.className = "plan-day-popover-head";
    const label = document.createElement("span");
    label.className = item.direction === "down" ? "down" : "up";
    label.textContent = item.tag_name || "异动";
    header.append(label);
    popover.appendChild(header);
    const rows = [["异动原因", item.content || "—"]];
    if (item.keywords && item.keywords.length) rows.push(["关键词", item.keywords.join("、")]);
    rows.forEach(([labelText, value]) => {
      const row = document.createElement("p");
      const small = document.createElement("small");
      small.textContent = labelText;
      const span = document.createElement("span");
      span.textContent = value;
      row.append(small, span);
      popover.appendChild(row);
    });
    if (index < items.length - 1) popover.appendChild(document.createElement("hr"));
  });
  popover.dataset.forDate = event.trade_date;
  popover.hidden = false;
  const nodeLeft = parseFloat(node.style.left) || 0;
  const halfWidth = popover.offsetWidth / 2;
  const minCenter = canvas.offsetLeft + halfWidth + 4;
  const maxCenter = canvas.offsetLeft + canvas.clientWidth - halfWidth - 4;
  const clampedCenterX = Math.min(Math.max(canvas.offsetLeft + nodeLeft, minCenter), maxCenter);
  popover.style.left = `${clampedCenterX}px`;
  popover.style.top = `${canvas.offsetTop + 56}px`;
}
