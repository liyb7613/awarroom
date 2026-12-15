function updateClock() {
  const node = document.getElementById("clock");
  const dateNode = document.getElementById("clock-date");
  // [data-clock-time]: extra copies of the time, e.g. 今日总览's scroll bar.
  const copies = document.querySelectorAll("[data-clock-time]");
  if (!node && !dateNode && !copies.length) return;
  const now = new Date();
  const timeText = new Intl.DateTimeFormat("zh-CN", {
    timeZone: "Asia/Shanghai",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  }).format(now);
  if (node) node.textContent = timeText;
  copies.forEach((copy) => { copy.textContent = timeText; });
  if (dateNode) {
    // Built from formatToParts (not a locale date string directly) so the
    // separator is always "-" regardless of locale quirks (zh-CN's own
    // built-in date formatting uses "/"), matching the YYYY-MM-DD style
    // used everywhere else in this app.
    const parts = new Intl.DateTimeFormat("zh-CN", {
      timeZone: "Asia/Shanghai", year: "numeric", month: "2-digit", day: "2-digit", weekday: "short",
    }).formatToParts(now);
    const part = (type) => parts.find((entry) => entry.type === type)?.value || "";
    dateNode.textContent = `${part("year")}-${part("month")}-${part("day")} ${part("weekday")}`;
  }
}

updateClock();
setInterval(updateClock, 1000);
