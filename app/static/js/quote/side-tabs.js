// 专业看盘右侧栏的「自选 / 个股」两个标签。只是给 .quote-shell 换 class
// （side-tab-list / side-tab-stock），显示哪块由 app.css 决定；
// 选择记在 localStorage，换股票、刷新页面后保持。
const STORAGE_KEY = "warroom.quoteSideTab";
const TABS = ["list", "stock"];

function readTab() {
  try {
    const value = localStorage.getItem(STORAGE_KEY);
    return TABS.includes(value) ? value : "list";
  } catch (_) {
    return "list";
  }
}

function applyTab(shell, tab) {
  TABS.forEach((name) => shell.classList.toggle(`side-tab-${name}`, name === tab));
  shell.querySelectorAll("[data-quote-side-tab]").forEach((button) => {
    const selected = button.dataset.quoteSideTab === tab;
    button.setAttribute("aria-selected", String(selected));
    button.tabIndex = selected ? 0 : -1;
  });
}

export function initializeQuoteSideTabs() {
  const shell = document.querySelector(".quote-shell.quote-terminal");
  if (!shell || shell.dataset.sideTabsBound) return;
  shell.dataset.sideTabsBound = "true";
  applyTab(shell, readTab());
  shell.addEventListener("click", (event) => {
    const button = event.target.closest("[data-quote-side-tab]");
    if (!button) return;
    const tab = button.dataset.quoteSideTab;
    applyTab(shell, tab);
    try { localStorage.setItem(STORAGE_KEY, tab); } catch (_) { /* storage unavailable — choice just won't persist */ }
  });
}
