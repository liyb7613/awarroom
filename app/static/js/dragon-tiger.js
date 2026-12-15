// 龙虎榜 (dragon-tiger list) full-detail table's 机构/游资 filter -- purely
// client-side (the rows/org+hot-money flags are already in the DOM from
// the server render), so no re-fetch needed to switch views.
export function initializeDragonTigerFilters() {
  document.querySelectorAll("[data-dt-panel]").forEach((panel) => {
    if (panel.dataset.filterReady === "true") return;
    panel.dataset.filterReady = "true";

    const buttons = Array.from(panel.querySelectorAll("[data-dt-filter]"));
    const rows = Array.from(panel.querySelectorAll("[data-dt-row]"));
    const emptyRow = panel.querySelector("[data-dt-empty]");
    if (!buttons.length || !rows.length) return;

    const applyFilter = (filter) => {
      let visible = 0;
      rows.forEach((row) => {
        const show = filter === "all"
          || (filter === "org" && row.dataset.org === "true")
          || (filter === "hot_money" && row.dataset.hotMoney === "true");
        row.hidden = !show;
        if (show) visible += 1;
      });
      if (emptyRow) emptyRow.hidden = visible !== 0;
      buttons.forEach((button) => {
        const active = button.dataset.dtFilter === filter;
        button.classList.toggle("active", active);
        button.setAttribute("aria-pressed", String(active));
      });
    };

    buttons.forEach((button) => {
      button.addEventListener("click", () => applyFilter(button.dataset.dtFilter));
    });
  });
}
