export function initializeTodayRollover() {
  const root = document.querySelector("[data-today-rollover-at]");
  if (!root) return;
  if (root._todayRolloverTimer) clearTimeout(root._todayRolloverTimer);
  const rolloverAt = Date.parse(root.dataset.todayRolloverAt || "");
  if (!Number.isFinite(rolloverAt)) return;
  const delay = rolloverAt - Date.now();
  if (delay <= 0) {
    window.location.reload();
    return;
  }
  root.dataset.rolloverScheduled = "true";
  root._todayRolloverTimer = setTimeout(() => window.location.reload(), delay + 1000);
}

document.addEventListener("click", (event) => {
  const holdingSellToggle = event.target.closest("[data-holding-sell-toggle]");
  if (!holdingSellToggle) return;
  const item = holdingSellToggle.closest(".today-holding-item");
  const form = item && item.querySelector("[data-holding-sell-form]");
  if (form) {
    const opening = form.hidden;
    form.hidden = !opening;
    holdingSellToggle.setAttribute("aria-expanded", String(opening));
    holdingSellToggle.textContent = opening ? "收起登记" : "登记卖出";
    if (opening) form.querySelector("input, textarea")?.focus({preventScroll: true});
  }
});
