import { initializeDashboard } from "../main.js";

function applyTheme(theme) {
  const themes = {
    light: { label: "白天模式", icon: "☀" },
    soft: { label: "偏暗模式", icon: "◐" },
    dark: { label: "经典深色", icon: "☾" },
  };
  const resolved = themes[theme] ? theme : "light";
  document.body.dataset.theme = resolved;
  const icon = document.querySelector("[data-theme-icon]");
  const select = document.querySelector("[data-theme-select]");
  if (icon) icon.textContent = themes[resolved].icon;
  if (select) select.value = resolved;
}

export function initializeTheme() {
  let savedTheme = "light";
  try {
    savedTheme = localStorage.getItem("a-share-desk-theme-v2") || "light";
  } catch (_) {
    savedTheme = "light";
  }
  applyTheme(savedTheme);
  initializeDashboard();
  const select = document.querySelector("[data-theme-select]");
  if (!select) return;
  select.addEventListener("change", () => {
    applyTheme(select.value);
    try { localStorage.setItem("a-share-desk-theme-v2", select.value); } catch (_) {}
    initializeDashboard();
  });
}
