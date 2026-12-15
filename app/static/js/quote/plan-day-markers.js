// A day this ticker was in 当日计划, marked at a fixed row along the very
// top of the price pane -- deliberately NOT tied to that day's price/high
// like the B/S/T execution flags (see execution-markers.js), so it never
// competes for space with the candles/EMA lines and stays at the same row
// regardless of MACD being toggled on or the price scale rescaling. Only
// the X position depends on the chart's time scale; Y is a constant.
export function positionPlanDayMarkers(root, chart) {
  const layer = root.querySelector("[data-stock-chart-markers]");
  const canvas = root.querySelector("[data-stock-chart-canvas]");
  if (!layer || !canvas) return;
  const width = canvas.clientWidth;
  const timeScale = chart.timeScale();
  const visibleRange = timeScale.getVisibleRange();
  layer.querySelectorAll("[data-marker-plan-day]").forEach((node) => {
    const date = node.dataset.markerPlanDay;
    // Same clamped-coordinate trap as positionExecutionMarkers: timeToCoordinate
    // returns an edge pixel instead of null for a date scrolled out of view, so
    // the visible-range check has to come first.
    const inRange = visibleRange && date >= visibleRange.from && date <= visibleRange.to;
    const x = inRange ? timeScale.timeToCoordinate(date) : null;
    if (x === null || x < -10 || x > width + 10) { node.hidden = true; return; }
    node.hidden = false;
    node.style.left = `${x}px`;
  });
  const popover = root._planDayPopover;
  if (popover && !popover.hidden) {
    const activeNode = layer.querySelector(`[data-marker-plan-day="${popover.dataset.forDate}"]`);
    const day = (root._planDayMarkers || []).find((item) => item.date === popover.dataset.forDate);
    if (!activeNode || activeNode.hidden || !day) hidePlanDayPopover(root);
    else showPlanDayPopover(root, activeNode, day);
  }
}

export function getPlanDayPopover(root) {
  if (root._planDayPopover) return root._planDayPopover;
  const el = document.createElement("div");
  el.className = "plan-day-popover";
  el.hidden = true;
  root.appendChild(el);
  root._planDayPopover = el;
  return el;
}

export function hidePlanDayPopover(root) {
  const popover = root._planDayPopover;
  if (popover) { popover.hidden = true; delete popover.dataset.forDate; }
}

function fallback(value) {
  return value && String(value).trim() ? value : "尚未填写";
}

// Same read-only field layout as the quote-page 计划详情 modal
// (quotePlanDetailFallback/renderQuotePlanDetailView in modals.js) -- this
// is that same view for a PAST day instead of the active plan date, so it
// reads as the same "已加入计划" experience wherever you find it.
export function showPlanDayPopover(root, node, day) {
  const canvas = root.querySelector("[data-stock-chart-canvas]");
  if (!canvas) return;
  const popover = getPlanDayPopover(root);
  popover.replaceChildren();
  const header = document.createElement("div");
  header.className = "plan-day-popover-head";
  const title = document.createElement("b");
  title.textContent = `${day.date} 计划`;
  const action = document.createElement("span");
  action.textContent = fallback(day.planned_action);
  header.append(title, action);
  popover.appendChild(header);
  [
    ["关注理由", day.rationale], ["触发条件", day.trigger_condition], ["失效条件", day.invalidation_condition],
  ].forEach(([label, value]) => {
    const row = document.createElement("p");
    const small = document.createElement("small");
    small.textContent = label;
    const span = document.createElement("span");
    span.textContent = fallback(value);
    row.append(small, span);
    popover.appendChild(row);
  });
  if (day.notes.length) {
    const notesLabel = document.createElement("small");
    notesLabel.className = "plan-day-popover-notes-label";
    notesLabel.textContent = "当天记录 / 执行";
    popover.appendChild(notesLabel);
    day.notes.forEach((entry) => {
      const row = document.createElement("div");
      row.className = `plan-day-popover-note ${entry.kind}`;
      const time = document.createElement("small");
      time.textContent = entry.occurred_time || "";
      const text = document.createElement("span");
      text.textContent = `${entry.label ? entry.label + " · " : ""}${entry.text || ""}`;
      row.append(time, text);
      popover.appendChild(row);
    });
  }
  const link = document.createElement("a");
  link.className = "plan-day-popover-link";
  link.href = `/review-plan?date=${day.date}`;
  link.target = "_blank";
  link.rel = "noopener";
  link.textContent = "查看完整交易日档案 →";
  popover.appendChild(link);
  popover.dataset.forDate = day.date;
  // Must be visible before measuring offsetWidth ([hidden] is display:none).
  popover.hidden = false;
  const nodeLeft = parseFloat(node.style.left) || 0;
  const halfWidth = popover.offsetWidth / 2;
  const minCenter = canvas.offsetLeft + halfWidth + 4;
  const maxCenter = canvas.offsetLeft + canvas.clientWidth - halfWidth - 4;
  const clampedCenterX = Math.min(Math.max(canvas.offsetLeft + nodeLeft, minCenter), maxCenter);
  popover.style.left = `${clampedCenterX}px`;
  popover.style.top = `${canvas.offsetTop + 22}px`;
}
