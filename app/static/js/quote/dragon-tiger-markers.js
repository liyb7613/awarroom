// A day this stock appeared on 龙虎榜, marked at a fixed row (below the
// 当日计划 flag row so the two never collide) -- same "not tied to price"
// reasoning as plan-day-markers.js: this is about which DAY the stock got
// attention, not where price was that day (the candle itself already shows
// that). Only the X position depends on the chart's time scale; Y is const.
export function positionDragonTigerMarkers(root, chart) {
  const layer = root.querySelector("[data-stock-chart-markers]");
  const canvas = root.querySelector("[data-stock-chart-canvas]");
  if (!layer || !canvas) return;
  const width = canvas.clientWidth;
  const timeScale = chart.timeScale();
  const visibleRange = timeScale.getVisibleRange();
  layer.querySelectorAll("[data-marker-dragon-tiger]").forEach((node) => {
    const date = node.dataset.markerDragonTiger;
    // Same clamped-coordinate trap as positionExecutionMarkers/positionPlanDayMarkers.
    const inRange = visibleRange && date >= visibleRange.from && date <= visibleRange.to;
    const x = inRange ? timeScale.timeToCoordinate(date) : null;
    if (x === null || x < -10 || x > width + 10) { node.hidden = true; return; }
    node.hidden = false;
    node.style.left = `${x}px`;
  });
  const popover = root._dragonTigerPopover;
  if (popover && !popover.hidden) {
    const activeNode = layer.querySelector(`[data-marker-dragon-tiger="${popover.dataset.forDate}"]`);
    const event = (root._dragonTigerMarkers || []).find((item) => item.trade_date === popover.dataset.forDate);
    if (!activeNode || activeNode.hidden || !event) hideDragonTigerPopover(root);
    else showDragonTigerPopover(root, activeNode, event);
  }
}

export function getDragonTigerPopover(root) {
  if (root._dragonTigerPopover) return root._dragonTigerPopover;
  const el = document.createElement("div");
  el.className = "plan-day-popover dragon-tiger-popover";
  el.hidden = true;
  root.appendChild(el);
  root._dragonTigerPopover = el;
  return el;
}

export function hideDragonTigerPopover(root) {
  const popover = root._dragonTigerPopover;
  if (popover) { popover.hidden = true; delete popover.dataset.forDate; }
}

function moneyText(value) {
  const amount = Number(value) || 0;
  const text = Math.abs(amount) >= 1e8
    ? `${(amount / 1e8).toFixed(2)}亿`
    : `${(amount / 10000).toFixed(0)}万`;
  return amount >= 0 ? `+${text}` : `-${text.replace("-", "")}`;
}

// Same read-only popover pattern as plan-day-markers.js's showPlanDayPopover.
export function showDragonTigerPopover(root, node, event) {
  const canvas = root.querySelector("[data-stock-chart-canvas]");
  if (!canvas) return;
  const popover = getDragonTigerPopover(root);
  popover.replaceChildren();
  const title = document.createElement("b");
  title.className = "dragon-tiger-popover-title";
  title.textContent = `${event.trade_date} 龙虎榜`;
  popover.appendChild(title);
  // A date can carry more than one disclosure window (e.g. 1-day AND 3-day
  // rules firing the same day) -- each has its OWN net-buy figure over its
  // OWN window, not additive same-day duplicates (see
  // get_dragon_tiger_history's docstring), so every listing gets its own
  // block instead of one merged/summed total.
  const listings = (event.listings && event.listings.length) ? event.listings : [{}];
  listings.forEach((listing, index) => {
    const header = document.createElement("div");
    header.className = "plan-day-popover-head";
    const label = document.createElement("b");
    label.textContent = listing.range_days ? `${listing.range_days}日上榜` : "上榜";
    const action = document.createElement("span");
    action.className = (listing.net_value || 0) >= 0 ? "up" : "down";
    action.textContent = `净买入 ${moneyText(listing.net_value)}`;
    header.append(label, action);
    popover.appendChild(header);
    const seats = [listing.is_org ? "机构" : null, listing.is_hot_money ? "游资" : null].filter(Boolean).join("、");
    [
      ["席位类型", seats || "营业部"],
      ["游资席位", listing.hot_money_names || "—"],
      ["上榜原因", listing.limit_reason || "—"],
    ].forEach(([label2, value]) => {
      const row = document.createElement("p");
      const small = document.createElement("small");
      small.textContent = label2;
      const span = document.createElement("span");
      span.textContent = value;
      row.append(small, span);
      popover.appendChild(row);
    });
    if (index < listings.length - 1) {
      const divider = document.createElement("hr");
      popover.appendChild(divider);
    }
  });
  const link = document.createElement("a");
  link.className = "plan-day-popover-link";
  link.href = `/market-dragon-tiger?date=${event.trade_date}`;
  link.target = "_blank";
  link.rel = "noopener";
  link.textContent = "查看当日完整龙虎榜 →";
  popover.appendChild(link);
  popover.dataset.forDate = event.trade_date;
  // Must be visible before measuring offsetWidth ([hidden] is display:none).
  popover.hidden = false;
  const nodeLeft = parseFloat(node.style.left) || 0;
  const halfWidth = popover.offsetWidth / 2;
  const minCenter = canvas.offsetLeft + halfWidth + 4;
  const maxCenter = canvas.offsetLeft + canvas.clientWidth - halfWidth - 4;
  const clampedCenterX = Math.min(Math.max(canvas.offsetLeft + nodeLeft, minCenter), maxCenter);
  popover.style.left = `${clampedCenterX}px`;
  popover.style.top = `${canvas.offsetTop + 38}px`;
}
