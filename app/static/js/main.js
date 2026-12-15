import "./shared/clock.js";
import "./quote/keyboard-shortcuts.js";
import "./review-plan.js";
import "./settings.js";
import "./strategy-backtest.js";
import "./vcp-plan.js";
import { initializeTheme } from "./shared/theme.js";
import { initializeAsyncRegions } from "./shared/async-region.js";
import { initializeFinancialPrivacy } from "./shared/privacy.js";
import { initializeExportMenu } from "./shared/export-menu.js";
import { initializeStockPickers } from "./shared/stock-picker.js";
import { initializePulsePanels, initializePoolFilters } from "./market-emotion.js";
import { initializeDragonTigerFilters } from "./dragon-tiger.js";
import { initializeTradingStatsCharts } from "./statistics.js";
import { initializeStockCharts } from "./quote/chart-toolbar.js";
import { initializeFinancialsPanels } from "./quote/financials-panel.js";
import { initializeIndexQuotesPanel } from "./indices.js";
import {
  initializeQuoteSearch, initializeQuoteWatchlistState, initializeQuoteCollectionSwitch,
  initializeQuoteSubfilter, initializeQuoteFavoriteGroups, initializeQuoteFavoritesBatch,
  initializeQuoteWatchlistGroupState, initializeQuoteActionMenu, initializeQuoteValuationToggle,
  initializeQuoteThemeConstituents, initializeQuoteSimilarRestore, initializeQuoteColorMenu,
  initializeQuoteInitialPanelLoad,
} from "./quote/watchlist.js";
import {
  initializeQuotePlanModal, initializeQuoteTrackModal, initializeQuoteUntrackModal, initializeQuoteNotesModal,
  initializeQuoteDailyPlanModal, initializeQuotePlanDetailModal,
} from "./quote/modals.js";
import { initializeQuoteSideTabs } from "./quote/side-tabs.js";
import { initializeQuoteBottomPanel } from "./quote/bottom-panel.js";
import { initializeTodayRollover } from "./dashboard.js";
import { initializeHoldingAnomalyTips } from "./holding-anomaly-tips.js";
import { initializeWorkBacklogCarousels } from "./work-backlog-carousel.js";
import { initializeDisciplineBoard } from "./discipline-board.js";

// The one entry point every page-load/async-refresh path funnels through —
// re-run on every DOMContentLoaded, every htmx swap anywhere on the page,
// every custom loadAsyncRegion completion (see shared/async-region.js), a
// theme change, and a debounced window resize. Every callee here guards
// itself (a dataset.xxxBound flag, or just "no matching element on this
// page") so calling all of them unconditionally on every one of those
// triggers is safe — this is exactly the original app.js's own design,
// just split across files now instead of one.
export function initializeDashboard() {
  initializePulsePanels();
  initializePoolFilters();
  initializeDragonTigerFilters();
  initializeStockCharts();
  initializeFinancialsPanels();
  initializeIndexQuotesPanel();
  initializeStockPickers();
  initializeQuoteSearch();
  initializeQuoteSideTabs();
  initializeQuoteBottomPanel();
  initializeQuoteWatchlistState();
  initializeQuoteCollectionSwitch();
  initializeQuoteInitialPanelLoad();
  initializeQuoteThemeConstituents();
  initializeQuoteSimilarRestore();
  initializeQuoteWatchlistGroupState();
  initializeQuoteActionMenu();
  initializeQuoteValuationToggle();
  initializeQuoteSubfilter();
  initializeQuoteFavoriteGroups();
  initializeQuoteFavoritesBatch();
  initializeQuoteColorMenu();
  initializeQuotePlanModal();
  initializeQuoteTrackModal();
  initializeQuoteUntrackModal();
  initializeQuoteNotesModal();
  initializeQuoteDailyPlanModal();
  initializeQuotePlanDetailModal();
  initializeTodayRollover();
  initializeHoldingAnomalyTips();
  initializeWorkBacklogCarousels();
  initializeDisciplineBoard();
  initializeTradingStatsCharts();
  initializeExportMenu();
}

document.addEventListener("DOMContentLoaded", initializeDashboard);
document.addEventListener("DOMContentLoaded", initializeTheme);
document.addEventListener("DOMContentLoaded", initializeAsyncRegions);
document.addEventListener("DOMContentLoaded", initializeFinancialPrivacy);
document.body.addEventListener("htmx:afterSwap", initializeDashboard);
document.body.addEventListener("htmx:beforeRequest", (event) => {
  const target = event.detail && event.detail.target;
  if (!target || target.id !== "dashboard-body") return;
  target.setAttribute("aria-busy", "true");
  target.setAttribute("inert", "");
});
function releaseDashboardLoading(event) {
  const target = event.detail && event.detail.target;
  if (!target || target.id !== "dashboard-body") return;
  target.removeAttribute("aria-busy");
  target.removeAttribute("inert");
}
document.body.addEventListener("htmx:afterRequest", releaseDashboardLoading);
document.body.addEventListener("htmx:responseError", releaseDashboardLoading);

let resizeTimer;
window.addEventListener("resize", () => {
  clearTimeout(resizeTimer);
  resizeTimer = setTimeout(initializeDashboard, 120);
});
