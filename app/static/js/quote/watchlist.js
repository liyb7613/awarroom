import { enterRangeShapeDrawingMode } from "./drawing-tools.js";
import { loadAsyncRegion } from "../shared/async-region.js";

// Tracked continuously (not just read once on demand) so it's always
// current the instant a reload finishes -- see restoreHoverAfterReload's
// own comment on why the sidebar needs this at all.
let lastMouseX = -1;
let lastMouseY = -1;
document.addEventListener("mousemove", (event) => {
  lastMouseX = event.clientX;
  lastMouseY = event.clientY;
}, { passive: true });

async function toggleQuoteFavorite(button) {
  const ticker = button.dataset.ticker;
  if (!ticker || button.dataset.toggling === "true") return;
  button.dataset.toggling = "true";
  try {
    const active = encodeURIComponent(currentQuoteTicker() || "");
    const response = await fetch(`/quote/${ticker}/favorite/toggle?active=${active}`, { method: "POST" });
    if (!response.ok) return;
    const { is_favorite: isFavorite, favorites_html: favoritesHtml } = await response.json();
    // Flip the button in place — it lives in the chart panel, and swapping
    // the whole panel just to reflect this would reset the chart's zoom.
    button.classList.toggle("is-active", isFavorite);
    button.setAttribute("aria-pressed", String(isFavorite));
    const label = button.querySelector("[data-quote-favorite-label]");
    if (label) label.textContent = isFavorite ? "已自选" : "加自选";
    const icon = button.querySelector("span[aria-hidden]");
    if (icon) icon.textContent = isFavorite ? "★" : "☆";
    // 自选's own section came bundled in the same response (see
    // quote_favorite_toggle in main.py) -- patching just that one <div>
    // instead of reloading the whole sidebar region.
    if (favoritesHtml) patchQuoteSection("favorites", favoritesHtml);
  } finally {
    button.dataset.toggling = "false";
  }
}

// 加跟踪/个股研究/临时记录 live as hidden real buttons/links (see
// quote_panel.html) and collapse into a LayUI dropdown off the SAME 加自选
// button — the exact split-button idea chart-toolbar.js's 画水平线 group
// uses (one physical element serving as both a normal click target and a
// dropdown trigger), not a separate arrow sibling: LayUI anchors the
// dropdown to the whole bound element's own box, so binding it to a
// narrower icon-only sibling made the panel appear flush with the icon
// instead of flush with "已自选"'s own left edge.
//
// Being the SAME element as 加自选's own toggle button (which already has
// its own document-level delegated click handler, see toggleQuoteFavorite
// below) needs one more step than 画水平线's version did: a capture-phase
// listener stops a label click before it can reach either LayUI's own
// bubble listener OR that document-level delegate, and calls
// toggleQuoteFavorite directly instead; an icon click is deliberately left
// alone in capture so it still reaches LayUI's listener normally (open the
// menu), and a SECOND listener -- added only after layui.dropdown.render so
// it fires after LayUI's own bubble listener already opened the menu --
// stops that same icon click from also continuing on to the document-level
// delegate afterward (which would otherwise ALSO toggle favorite on every
// icon click).
// Module-level, not local to initializeQuoteActionMenu — refreshQuoteAction
// Menu (called from modals.js after 加入当日计划 succeeds) needs to reach
// the same dropdown instance from outside this function's own closure.
let _quoteActionMenuState = null;

// Re-reads the CURRENT [data-quote-action-item] elements (not a snapshot
// from whenever the menu was first bound) so a caller that just swapped one
// of them out for a fresh element (e.g. 加入当日计划 -> 已加入计划, see
// modals.js) gets that change picked up on the next click-forward too, not
// just on the next full page load.
function buildQuoteActionMenuData(wrap) {
  const items = Array.from(wrap.querySelectorAll("[data-quote-action-item]"));
  const menuData = items.map((el, index) => {
    const iconClass = el.dataset.quoteActionIconClass;
    const iconHtml = iconClass ? `<i class="layui-icon ${iconClass}" aria-hidden="true"></i>` : "";
    const label = el.dataset.quoteActionLabel || el.textContent.trim();
    const activeClass = el.classList.contains("is-active") ? " is-active" : "";
    return {
      title: `<span class="quote-action-menu-item${activeClass}">${iconHtml}${label}</span>`,
      id: String(index),
    };
  });
  return { items, menuData };
}

// LayUI's dropdown renders its data ONCE into a detached panel appended to
// <body> — swapping the underlying hidden button (as modals.js does after
// 加入当日计划 succeeds) doesn't make that already-rendered panel show
// anything different on its own. Called after any such swap to rebuild the
// menu's data from the DOM as it stands now and push it back into the same
// panel via LayUI's own reload, same mechanism the 关键价位 dropdown
// elsewhere on this page already uses to reflect its own live state.
export function refreshQuoteActionMenu() {
  if (!_quoteActionMenuState || typeof layui === "undefined") return;
  const { wrap, dropdownId } = _quoteActionMenuState;
  const { items, menuData } = buildQuoteActionMenuData(wrap);
  _quoteActionMenuState.items = items;
  layui.use(function () {
    layui.dropdown.reload(dropdownId, { data: menuData });
  });
}

export function initializeQuoteActionMenu() {
  const wrap = document.querySelector("[data-quote-action-tools]");
  const mainButton = wrap ? wrap.querySelector("[data-quote-favorite-toggle]") : null;
  if (!wrap || !mainButton || wrap.dataset.quoteActionBound || typeof layui === "undefined" || !mainButton.id) return;
  const { items: initialItems, menuData } = buildQuoteActionMenuData(wrap);
  if (!initialItems.length) return;
  wrap.dataset.quoteActionBound = "true";
  const dropdownId = mainButton.id + "-menu";
  _quoteActionMenuState = { wrap, dropdownId, items: initialItems };
  // Hit-testing this by DOM target (event.target.closest(".quote-favorite-
  // arrow-zone")) still missed clicks landing exactly on the button's own
  // 1px top/bottom border -- that sliver sits in the button's border box,
  // just outside the arrow-zone child's own (stretched-but-still-inset)
  // rect, so it resolved to the button itself and fell through to the
  // favorite toggle. Comparing plain X position instead is immune to
  // that: anything at or right of the divider is the arrow zone, at ANY Y
  // within the button, border pixels included.
  const arrowZone = mainButton.querySelector(".quote-favorite-arrow-zone");
  const isArrowZoneClick = (event) => arrowZone && event.clientX >= arrowZone.getBoundingClientRect().left;
  mainButton.addEventListener("click", (event) => {
    if (isArrowZoneClick(event)) return;
    event.stopPropagation();
    toggleQuoteFavorite(mainButton);
  }, { capture: true });
  layui.use(function () {
    layui.dropdown.render({
      elem: "#" + mainButton.id,
      id: dropdownId,
      data: menuData,
      // LayUI HTML-escapes `title` by default (it's meant for plain text) —
      // a `templet` opts a row back OUT of that escaping, which is the only
      // way to get 已跟踪's cyan span + icon to actually render as markup
      // instead of showing up as literal "<span..." text in the menu.
      templet: function (item) { return item.title; },
      click: function (obj) { _quoteActionMenuState.items[Number(obj.id)].click(); },
    });
    mainButton.addEventListener("click", (event) => {
      if (isArrowZoneClick(event)) event.stopPropagation();
    });
  });
}

// Clicking the headline metric (PE(TTM), or whichever came first in the
// fallback chain) reveals the rest as plain sibling segments in the same
// row -- toggling their `hidden` attribute is enough on its own to grow or
// shrink the whole pill, no popover/positioning logic needed. Unlike the
// LayUI dropdowns elsewhere on this page, this never overlaps or covers
// other content -- it's just part of the row getting wider in place -- so
// there's nothing for an outside click to need to dismiss; it only opens
// or closes by clicking the metric itself again.
export function initializeQuoteValuationToggle() {
  const wrap = document.querySelector("[data-quote-valuation]");
  const trigger = wrap ? wrap.querySelector("[data-quote-valuation-toggle]") : null;
  if (!wrap || !trigger || wrap.dataset.quoteValuationBound) return;
  wrap.dataset.quoteValuationBound = "true";
  const extras = Array.from(wrap.querySelectorAll(".quote-valuation-extra"));
  const caret = trigger.querySelector(".quote-valuation-caret");
  trigger.addEventListener("click", () => {
    const open = extras.some((el) => el.hidden);
    extras.forEach((el) => { el.hidden = !open; });
    if (caret) caret.textContent = open ? "‹" : "›";
  });
}

// Switching stocks swaps the chart region's HTML in place (no full page
// navigation), so the browser tab title — set once from the server-rendered
// <title> on first load — never followed along on its own. Read the newly
// swapped-in stock identity straight out of the DOM (not the ticker argument
// alone, since the panel also has the display name) and match the exact
// format the server itself uses for a fresh page load.
function updateQuoteTabTitle(region) {
  const name = region.querySelector(".quote-identity h1")?.textContent?.trim();
  const codeEl = region.querySelector(".quote-identity .quote-code");
  const codeText = codeEl?.textContent?.trim();
  const ticker = codeEl?.dataset.ticker || (codeText ? codeText.split("·")[0].trim() : null);
  if (name && ticker) document.title = `${name} ${ticker} · 专业看盘`;
}

// Clicking through several stocks quickly (very easy to do off a candidate
// list like VCP候选) fires this several times before the first click's
// panel fetch has even resolved. loadAsyncRegion coalesces those at the
// region level (only the LATEST url ever actually loads), but this
// function's OWN follow-up work — tab title, active highlight, its own
// watchlist reload — used to run unconditionally once ITS await resolved,
// even for a click that had already been superseded by a later one. Bumping
// this token on every call and checking it back after each await lets a
// superseded call recognize that and bail instead of clobbering a newer
// switch's state with its own now-stale ticker.
let quoteSwitchToken = 0;

async function switchQuoteTicker(ticker) {
  if (!ticker) return;
  leaveTransientCollectionIfUnrelated(ticker);
  const token = ++quoteSwitchToken;
  const chartRegion = document.querySelector("[data-quote-region]");
  if (chartRegion) {
    await loadAsyncRegion(chartRegion, `/quote/${ticker}/panel`, `/quote/${ticker}`);
    if (token !== quoteSwitchToken) return;
    updateQuoteTabTitle(chartRegion);
  }
  if (token !== quoteSwitchToken) return;
  // Move the highlight instantly so the click feels immediate...
  document.querySelectorAll("[data-quote-switch]").forEach((link) => {
    link.classList.toggle("is-active", link.dataset.ticker === ticker);
  });
  // ...then quietly refresh the list itself in the background, but only
  // when 最近浏览 is what's actually showing -- that's the one section
  // whose own ORDER genuinely has to change on every click (the ticker you
  // just viewed jumps to the top), which the "just toggle .is-active"
  // step above can't do on its own. Every other tab (自选/跟踪池/...)
  // doesn't reorder just because you looked at a different stock, so this
  // used to re-fetch and replace the ENTIRE sidebar's innerHTML -- all
  // nine-odd sections, hidden ones included, not just the one you're
  // looking at -- for genuinely no visible benefit there. That full
  // replace is exactly what was destroying and rebuilding whatever row
  // the cursor happened to be sitting on, which is what the hover-restore
  // patch in reloadQuoteWatchlist was trying (and, confirmed live, failing)
  // to paper over -- not doing the replace at all here is the real fix,
  // not a bigger patch on top of a still-unnecessary reload. (相似形态's
  // own skip is separate, see reloadQuoteWatchlist itself. 最近浏览's own
  // bookkeeping isn't lost when this IS skipped: record_view already
  // happened above, in the panel reload itself; only the sidebar's display
  // of it is deferred until a reload that actually needs to run.)
  if (quoteActiveCollection === "recent") {
    reloadQuoteWatchlist(`/quote/watchlist?active=${ticker}`);
  }
  // The panel load above already fetched THIS ticker's own price fresh
  // (that fetch is unconditional -- the chart needs it regardless) --
  // patching its own sidebar row(s) directly from that same response,
  // rather than letting refreshWatchlistPrices below ask the live-quote
  // provider about it AGAIN a moment later, is what keeps the two from
  // ever showing two different prices for the same stock: there is only
  // ever one live fetch for this ticker, its result just gets used in two
  // places. A second earlier version of this tried the opposite order
  // (batch-refresh the whole list first, panel reads that instead of
  // fetching its own) -- technically also only one fetch, but the CHART
  // now had to wait on a ~45-ticker batch fetch instead of its own fast
  // single-ticker one before it could even start rendering, measured at
  // 1-4s instead of ~1s. This keeps the fast path fast and still gets rid
  // of the redundant fetch, just by propagating the single-ticker result
  // forward instead of centralizing on the slower batch one.
  if (chartRegion) patchSidebarRowFromPanel(ticker, chartRegion);
  // Every OTHER row in the currently visible list still needs to stay
  // live too (a switch/refresh is the only trigger that keeps them
  // current at all, see this function's own history) -- fired in the
  // background, not awaited, same as before. Still asks about `ticker`
  // itself too (needed when it's also a 曾经买入过 row -- see
  // refreshWatchlistPrices' own comment on why), just tells the patch step
  // to leave its .quote-watchlist-price alone since that one's already
  // been set authoritatively above.
  refreshWatchlistPrices(ticker);
}

// Patches ticker's own sidebar row(s) using the chart panel's own
// just-rendered price/change -- scraped back out of its rendered HTML
// rather than a second fetch, since the panel always fetches this ticker
// fresh anyway (the chart needs it) and there's nothing this could learn
// from asking again that isn't already sitting right there in the DOM.
function patchSidebarRowFromPanel(ticker, chartRegion) {
  const priceEl = chartRegion.querySelector(".quote-price");
  const b = priceEl ? priceEl.querySelector("b") : null;
  const span = priceEl ? priceEl.querySelector("span") : null;
  if (!b || !span) return; // no local daily data for this stock at all
  const close = parseFloat(b.textContent);
  const changePct = parseFloat(span.textContent);
  if (!Number.isFinite(close)) return;
  document.querySelectorAll(`[data-quote-switch][data-ticker="${ticker}"] .quote-watchlist-price`).forEach((el) => {
    el.classList.toggle("up", changePct > 0);
    el.classList.toggle("down", changePct < 0);
    const priceB = el.querySelector("b");
    const priceSmall = el.querySelector("small");
    if (priceB) priceB.textContent = close.toFixed(2);
    if (priceSmall) priceSmall.textContent = `${changePct > 0 ? "+" : ""}${(changePct || 0).toFixed(2)}%`;
  });
}

// Matches _money_filter's own format exactly ("+"/"-"/nothing, comma
// thousands, 2 decimals) -- the same convention 曾经买入过's own total_pnl
// already renders in on a full sidebar render, so a live-patched figure
// looks identical to a freshly-rendered one.
function formatSignedMoney(value) {
  const sign = value > 0 ? "+" : "";
  return `${sign}${value.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
}

async function refreshWatchlistPrices(skipPriceTicker) {
  const watchlistRegion = document.querySelector("[data-quote-watchlist]");
  if (!watchlistRegion) return;
  // Only the currently visible tab's own rows -- the other ~8 sections
  // (all still in the DOM, just hidden -- see applyQuoteCollection) can
  // easily add up to several hundred tickers combined, most of which
  // nobody's actually looking at right now.
  const visibleSection = watchlistRegion.querySelector("[data-quote-collection]:not([hidden])");
  if (!visibleSection) return;
  const links = Array.from(visibleSection.querySelectorAll("[data-quote-switch][data-ticker]"));
  const tickers = [...new Set(links.map((link) => link.dataset.ticker))];
  if (!tickers.length) return;
  let facts;
  try {
    const response = await fetch(`/quote/watchlist/prices?tickers=${tickers.join(",")}`);
    if (!response.ok) return;
    facts = await response.json();
  } catch (_) {
    return;
  }
  for (const link of links) {
    const fact = facts[link.dataset.ticker];
    if (!fact) continue;
    // skipPriceTicker's own .quote-watchlist-price was already set
    // authoritatively by patchSidebarRowFromPanel, straight from the chart
    // panel's own fetch for that same ticker -- painting it again here
    // from this SECOND, independent fetch of the same instant is exactly
    // the kind of redundant ask that used to show two different prices
    // for the same stock (see switchQuoteTicker's own history).
    if (link.dataset.ticker !== skipPriceTicker && fact.close != null) {
      const priceEl = link.querySelector(".quote-watchlist-price");
      if (priceEl) {
        const changePct = fact.change_pct;
        priceEl.classList.toggle("up", changePct != null && changePct > 0);
        priceEl.classList.toggle("down", changePct != null && changePct < 0);
        const b = priceEl.querySelector("b");
        const small = priceEl.querySelector("small");
        if (b) b.textContent = fact.close.toFixed(2);
        if (small) small.textContent = `${changePct != null && changePct > 0 ? "+" : ""}${(changePct || 0).toFixed(2)}%`;
      }
    }
    // 曾经买入过's own rows show a derived total_pnl (cost/quantity/
    // realized_pnl folded in) instead of a plain price -- always patched,
    // even for skipPriceTicker, since this figure only ever comes from
    // this one endpoint (see quote_watchlist_prices' own docstring): there
    // is no "the chart panel already has it" shortcut for a portfolio P&L
    // number the chart itself never displays.
    if (fact.total_pnl != null) {
      const pnlEl = link.querySelector(".quote-watchlist-pnl");
      if (pnlEl) {
        // total_pnl and today's change_pct color independently (see this
        // block's own CSS comment) -- an overall-profitable position can
        // still be down today or vice versa, so each line's class comes
        // from its own sign, not one shared toggle on the wrapper.
        const b = pnlEl.querySelector("b");
        if (b) {
          b.classList.toggle("up", fact.total_pnl > 0);
          b.classList.toggle("down", fact.total_pnl < 0);
          b.textContent = formatSignedMoney(fact.total_pnl);
        }
        const small = pnlEl.querySelector("small");
        if (small && fact.change_pct != null) {
          const changePct = fact.change_pct;
          small.classList.toggle("up", changePct > 0);
          small.classList.toggle("down", changePct < 0);
          small.textContent = `${changePct > 0 ? "+" : ""}${changePct.toFixed(2)}%`;
        }
      }
    }
  }
}

// The quote page's initial load fires the sidebar's own async region and
// the chart panel's own async region in parallel (see quote.html's two
// data-async-src attributes) -- each independent, so there's no guarantee
// which lands first. Once BOTH have (the panel showing a real price, the
// initial ticker's own row existing in whatever collection loaded), patch
// that row from the panel's own fetched price -- same helper switchQuoteTicker
// uses, just triggered by "both regions are ready" instead of "the panel's
// own load just finished", since here neither one can be assumed to run
// after the other. initializeDashboard() reruns this on every async region
// completion anywhere on the page (see loadAsyncRegion's own success path),
// so this just keeps checking "are both sides ready yet" and applies the
// patch the moment they are, whichever order they actually land in -- no
// separate event wiring needed. A no-op forever if the initial ticker
// isn't part of whatever collection ends up visible (nothing to patch).
export function initializeQuoteInitialPanelLoad() {
  const chartRegion = document.querySelector("[data-quote-region]");
  if (!chartRegion || chartRegion.dataset.quoteInitialPatchDone) return;
  const initialTicker = chartRegion.dataset.quoteInitialTicker;
  if (!initialTicker) return; // empty-state page (no stock picked yet)
  if (!chartRegion.querySelector(".quote-price b")) return; // panel hasn't landed yet
  if (!document.querySelector(`[data-quote-switch][data-ticker="${initialTicker}"] .quote-watchlist-price`)) return;
  chartRegion.dataset.quoteInitialPatchDone = "true";
  patchSidebarRowFromPanel(initialTicker, chartRegion);
}

// Collapsible sidebar groups (曾经买入过's month buckets, 当日计划's per-day
// history buckets) live inside [data-quote-watchlist], which gets its whole
// innerHTML replaced by every reloadQuoteWatchlist call — including the one
// switchQuoteTicker fires after EVERY stock click, not just ones that touch
// the sidebar itself. A freshly rendered <details> only starts open when the
// server has its own reason to (曾经买入过's current month; nothing for
// 当日计划's history groups) — without this, expanding a group and then
// clicking a stock inside it collapsed that same group right back, because
// the click's own reload re-rendered it from that same always-closed
// default. Keyed by each group's own date/month label (data-group-key),
// which stays stable across reloads as long as the same group still exists;
// only ever ADDS an override to what the server rendered, never forces a
// group closed, so a group that already defaults open for its own reason
// isn't fought over.
const openWatchlistGroups = new Set();

export function initializeQuoteWatchlistGroupState() {
  document.querySelectorAll("[data-quote-watchlist] .quote-watchlist-month-group[data-group-key]").forEach((details) => {
    const key = details.dataset.groupKey;
    if (openWatchlistGroups.has(key)) details.open = true;
    if (details.dataset.groupStateBound) return;
    details.dataset.groupStateBound = "true";
    details.addEventListener("toggle", () => {
      if (details.open) openWatchlistGroups.add(key);
      else openWatchlistGroups.delete(key);
    });
  });
}

export function initializeQuoteWatchlistState() {
  const shell = document.querySelector(".quote-shell");
  if (!shell || shell.dataset.watchlistStateBound) return;
  shell.dataset.watchlistStateBound = "true";
  let collapsed = false;
  try { collapsed = localStorage.getItem("a-share-quote-watchlist-collapsed") === "1"; } catch (_) {}
  shell.classList.toggle("watchlist-collapsed", collapsed);
}

function applyQuoteCollection(value) {
  document.querySelectorAll("[data-quote-collection]").forEach((section) => {
    section.hidden = section.dataset.quoteCollection !== value;
  });
}

// Tracks the collection actually showing for the current page session (i.e.
// this /quote/{ticker} load, before any full navigation). The <select> itself
// gets torn down and recreated on every watchlist refresh (favoriting,
// switching stocks, ...), so this is what survives across those refreshes —
// without it, a background refresh would silently reset the tab back to
// whatever the initial default was, discarding whatever the user picked.
let quoteActiveCollection = null;

// Bumped every time a 相似形态 search (or scope-tag re-search) is kicked
// off, and again the instant the user manually switches to a different
// collection while one might still be in flight. openSimilarSearchPanel
// captures the value at request time and checks it again once the fetch
// resolves — a response whose token no longer matches the current one is
// stale (superseded by a newer search, or the user already moved on) and
// gets thrown away instead of splicing itself back in after the fact.
let similarSearchToken = 0;

// The {ticker, startDate, endDate, scope} behind the currently active 相似
// 形态 search, plus the set of tickers it returned — mirrors
// activeThemeContext further down. null whenever "similar" isn't active.
let activeSimilarContext = null;

const THEME_CONTEXT_STORAGE_KEY = "a-share-quote-theme-context";
const SIMILAR_CONTEXT_STORAGE_KEY = "a-share-quote-similar-context";

// Collections that only ever exist as client-side state spliced into the
// sidebar — 相似形态 (openSimilarSearchPanel) and 题材成分股
// (loadThemeConstituentsCollection, triggered by a ?theme_thscode= link from
// 指数行情's 成分股弹窗). Neither has any representation in the
// server-rendered watchlist context, so both need the same two protections
// below: a background reload must not blow them away mid-browse, and
// switching to a different collection must delete them outright rather than
// just hide them (nothing server-rendered will ever bring them back).
const TRANSIENT_COLLECTIONS = new Set(["similar", "theme"]);

// sessionStorage survives every same-tab navigation, not just a reload of
// THIS page — so restoring 相似形态/题材成分股 from it unconditionally on
// every /quote/{ticker} load also resurrects it after leaving 专业看盘
// entirely (today/other pages) and coming back later, which reads as "why
// is this still here, I left" rather than the intended "don't lose it
// while I click between stocks it surfaced." The two are the same
// mechanism (a normal <a href> full page load) with no reload-vs-navigate
// signal of their own to tell them apart -- checking that the referrer was
// itself a /quote/ page is what actually distinguishes "still browsing
// inside 专业看盘" from "came back from somewhere else."
function cameFromQuotePage() {
  if (!document.referrer) return false;
  try {
    const referrer = new URL(document.referrer);
    return referrer.origin === window.location.origin && referrer.pathname.startsWith("/quote");
  } catch (_) {
    return false;
  }
}

function clearThemeCollection() {
  document.querySelector('[data-quote-collection="theme"]')?.remove();
  document.querySelector('[data-quote-collection-select] option[value="theme"]')?.remove();
  activeThemeContext = null;
  try { sessionStorage.removeItem(THEME_CONTEXT_STORAGE_KEY); } catch (_) {}
}

function clearSimilarCollection() {
  document.querySelector('[data-quote-collection="similar"]')?.remove();
  document.querySelector('[data-quote-collection-select] option[value="similar"]')?.remove();
  activeSimilarContext = null;
  similarSearchToken++;
  try { sessionStorage.removeItem(SIMILAR_CONTEXT_STORAGE_KEY); } catch (_) {}
}

// Called at the top of switchQuoteTicker for every stock jump, no matter
// where the click came from (this collection's own list, the search box,
// another collection entirely). A transient collection staying open only
// makes sense while what's on screen is still one of ITS OWN stocks — the
// instant you jump to something outside that set, the list is showing a
// theme/search that no longer has anything to do with the chart underneath
// it. Drop it and land on 最近浏览 instead — switchQuoteTicker's own
// reloadQuoteWatchlist call, right after this runs, populates it with the
// newly active ticker (no separate reload needed here).
function leaveTransientCollectionIfUnrelated(ticker) {
  const leaving =
    quoteActiveCollection === "theme" && activeThemeContext && !activeThemeContext.tickers.has(ticker) ? "theme" :
    quoteActiveCollection === "similar" && activeSimilarContext && !activeSimilarContext.tickers.has(ticker) ? "similar" :
    null;
  if (!leaving) return;
  if (leaving === "theme") clearThemeCollection(); else clearSimilarCollection();
  quoteActiveCollection = "recent";
  try { localStorage.setItem("a-share-quote-collection", "recent"); } catch (_) {}
}

// Every action that touches the sidebar (favoriting, tracking, saving a
// research note, switching stocks, ...) reloads it afterward to reflect the
// change — and every one of those trigger buttons lives in the always-visible
// top header, reachable no matter which sidebar collection tab is showing.
// Routing every such reload through here — instead of each call site
// remembering the check itself — is what makes the TRANSIENT_COLLECTIONS
// protection hold everywhere, not just at the one or two spots a bug report
// happens to surface.
export function reloadQuoteWatchlist(url, method = "GET", { silent = true } = {}) {
  const watchlistRegion = document.querySelector("[data-quote-watchlist]");
  if (!watchlistRegion) return Promise.resolve();
  if (TRANSIENT_COLLECTIONS.has(quoteActiveCollection)) {
    // The full-region reload this function normally does would replace the
    // sidebar's whole innerHTML with a fresh server render that has no idea
    // 相似形态/题材成分股 exist, wiping them out — so that part still has
    // to be skipped. But a non-GET url here is the actual state-changing
    // action itself (saving a color, toggling a favorite, ...), not just a
    // read -- skipping the fetch entirely (as this used to) silently drops
    // that action on the floor: the color/favorite never actually saves
    // server-side, even though the UI (via a local DOM patch at the call
    // site, e.g. the color menu's own click handler) can look like it did.
    // Firing it and discarding the rendered-HTML response is what actually
    // avoids that while still not touching the sidebar's own innerHTML here.
    if (method !== "GET") fetch(url, { method }).catch(() => {});
    // 题材成分股 unlike 相似形态 has a real, cheap, re-fetchable backend
    // endpoint behind it though (not a one-off search result), so instead
    // of leaving its own data stale, refresh it in place: otherwise every
    // trigger of this function (favoriting, and notably the header's own
    // 刷新 button — see switchQuoteTicker) would leave the list showing
    // whatever price it happened to load once, forever, with no visible
    // way to catch it back up.
    if (quoteActiveCollection === "theme" && activeThemeContext) {
      const { thscode, kind, name } = activeThemeContext;
      loadThemeConstituentsCollection(thscode, kind, name, currentQuoteTicker(), { silent: true });
    }
    return Promise.resolve();
  }
  // A reload proceeding here means something other than browsing 相似形态 is
  // happening right now — including the narrow window where a search was
  // just kicked off but hasn't landed yet (quoteActiveCollection only flips
  // to "similar" once it does). Bumping the token even in that case is what
  // stops a search you've already moved past from still taking over once it
  // finally resolves.
  similarSearchToken++;
  return loadAsyncRegion(watchlistRegion, url, null, method, { silent }).then(() => {
    restoreHoverAfterReload(watchlistRegion);
  });
}

// Lightweight counterpart to reloadQuoteWatchlist's full-region swap, for
// actions that only ever change ONE collection's own data (标色/自选分组/
// 加自选/批量取消自选) -- backed by a dedicated backend route that renders
// just that section (see _quote_colored_section_context/
// _quote_favorites_section_context in main.py) instead of
// _quote_watchlist_context's much bigger union of every other list, none
// of which these actions touch. Swaps just that one <div
// data-quote-collection>'s content, its <option>'s count text, and
// re-syncs the visible collection-switch trigger -- never replaces
// anything else in the sidebar, so whatever collection you're actually
// looking at right now is completely undisturbed.
function patchQuoteSection(collectionKey, html) {
  const fresh = new DOMParser().parseFromString(html, "text/html");
  const freshSection = fresh.querySelector(`[data-quote-collection="${collectionKey}"]`);
  const currentSection = document.querySelector(`[data-quote-watchlist] [data-quote-collection="${collectionKey}"]`);
  if (freshSection && currentSection) currentSection.innerHTML = freshSection.innerHTML;
  // This fragment doesn't carry its own <option> (that lives in
  // quote_watchlist.html's <select>, outside what these lightweight routes
  // render) -- its root div's own data-count is the only thing that changed
  // about that option's label, so just swap the trailing number rather than
  // needing to know/duplicate the Chinese label text here too.
  const count = freshSection ? freshSection.dataset.count : null;
  const currentOption = document.querySelector(`option[value="${collectionKey}"]`);
  if (count != null && currentOption) currentOption.textContent = currentOption.textContent.replace(/\d+\s*$/, count);
  const select = document.querySelector("[data-quote-collection-select]");
  if (select) syncCollectionTrigger(select);
  initializeQuoteSubfilter();
  initializeQuoteFavoriteGroups();
  initializeQuoteFavoritesBatch();
}

// This reload replaces the sidebar's whole innerHTML -- the row the mouse
// happens to be sitting on (most often the one just clicked, since
// switchQuoteTicker fires this same reload right after) gets destroyed and
// rebuilt as a brand new element at the same screen position, cursor never
// having moved. Confirmed live (not reproducible through Playwright's own
// synthetic hover, which tracks :hover through a DOM replacement more
// eagerly than at least one real browser does) that the freshly-rebuilt
// row doesn't reliably pick up :hover on its own until the next real
// mousemove -- the uncoloured ribbon it carries only ever renders on
// :hover (see .quote-color-ribbon's own opacity:0 base rule), so it
// visibly disappears then reappears once a real mousemove finally lands.
// Checking where the cursor already is via elementFromPoint and forcing
// the same "show the ribbon" look manually sidesteps needing the browser
// to notice on its own.
function restoreHoverAfterReload(region) {
  requestAnimationFrame(() => {
    const el = document.elementFromPoint(lastMouseX, lastMouseY);
    const link = el ? el.closest("[data-quote-switch]") : null;
    if (!link || !region.contains(link)) return;
    link.classList.add("is-hover-restored");
    // Hands back off to the browser's own real :hover the moment the mouse
    // actually leaves -- never left stuck forced-on past that point.
    link.addEventListener("mouseleave", () => link.classList.remove("is-hover-restored"), { once: true });
  });
}

// The visible trigger for [data-quote-collection-select] is a LayUI dropdown
// button (see quote_watchlist.html) — the real <select> stays the source of
// truth (hidden, not removed) so every existing consumer of it (this file's
// own change handler below, plus ensureSimilarCollectionOption/
// openSimilarSearchPanel further down) keeps working completely unchanged.
// These two helpers are the only new surface: build the menu from whatever
// <optgroup>/<option>s currently exist on the select (so a dynamically
// inserted/removed 相似形态 option is picked up for free, no separate
// tracking needed), and keep the button's own label + the menu's checkmark
// in sync with select.value.
function buildCollectionMenuData(select) {
  const activeValue = select.value;
  const data = [];
  Array.from(select.children).forEach((node) => {
    if (node.tagName === "OPTGROUP") {
      data.push({ title: node.label, disabled: true });
      Array.from(node.children).forEach((option) => {
        data.push({
          title: (option.value === activeValue ? "✓ " : "　　") + option.textContent,
          id: option.value,
        });
      });
    } else if (node.tagName === "OPTION") {
      data.push({
        title: (node.value === activeValue ? "✓ " : "　　") + node.textContent,
        id: node.value,
      });
    }
  });
  return data;
}

function syncCollectionTrigger(select) {
  const button = document.querySelector("[data-quote-collection-trigger]");
  if (!button) return;
  const label = button.querySelector("[data-quote-collection-trigger-label]");
  const selected = select.querySelector(`option[value="${select.value}"]`);
  if (label) label.textContent = selected ? selected.textContent : "";
  if (typeof layui !== "undefined" && button.dataset.layuiDropdownId) {
    layui.use(function () {
      layui.dropdown.reload(button.dataset.layuiDropdownId, { data: buildCollectionMenuData(select) });
    });
  }
}

export function initializeQuoteCollectionSwitch() {
  const select = document.querySelector("[data-quote-collection-select]");
  if (!select || select.dataset.collectionBound) return;
  select.dataset.collectionBound = "true";
  if (quoteActiveCollection === null) {
    // First time this page has shown the panel — arriving via a "← 返回"
    // link means you came to look at this one stock, not to browse your
    // tracking pool/favorites, so default to "最近浏览" for just this
    // landing. Otherwise fall back to whatever you last had selected.
    const arrivedFromElsewhere = !!document.querySelector(".quote-return-to");
    let saved = "tracking";
    try { saved = localStorage.getItem("a-share-quote-collection") || "tracking"; } catch (_) {}
    quoteActiveCollection = arrivedFromElsewhere ? "recent" : saved;
  }
  // A TRANSIENT_COLLECTIONS entry never survives a fresh sidebar render —
  // if that's still what's marked active from before this reload,
  // fall back instead of applying a value nothing here matches, which would
  // leave every real section hidden and the sidebar looking empty.
  if (!select.querySelector(`option[value="${quoteActiveCollection}"]`)) {
    quoteActiveCollection = "tracking";
  }
  select.value = quoteActiveCollection;
  applyQuoteCollection(quoteActiveCollection);
  syncCollectionTrigger(select);
  select.addEventListener("change", () => {
    const leaving = TRANSIENT_COLLECTIONS.has(quoteActiveCollection) && select.value !== quoteActiveCollection
      ? quoteActiveCollection : null;
    quoteActiveCollection = select.value;
    // A transient collection only ever exists because you're actively
    // looking at it — the moment you pick a different collection, it's not
    // "hidden for now", it's gone (see clearThemeCollection/
    // clearSimilarCollection): no reload is going to bring it back (nothing
    // server-rendered knows about it), so leaving the element, its <option>,
    // and its sessionStorage entry sitting around is exactly what let a
    // still-in-flight request (相似形态's search) reanimate it later, or a
    // future reload wrongly resurrect it after you'd deliberately left.
    if (leaving === "similar") clearSimilarCollection();
    if (leaving === "theme") clearThemeCollection();
    applyQuoteCollection(select.value);
    syncCollectionTrigger(select);
    try { localStorage.setItem("a-share-quote-collection", select.value); } catch (_) {}
  });
  const button = document.querySelector("[data-quote-collection-trigger]");
  if (button && typeof layui !== "undefined" && button.id) {
    const dropdownId = button.id + "-menu";
    button.dataset.layuiDropdownId = dropdownId;
    layui.use(function () {
      layui.dropdown.render({
        elem: "#" + button.id,
        id: dropdownId,
        data: buildCollectionMenuData(select),
        click: function (obj) {
          if (obj.id === select.value) return;
          select.value = obj.id;
          select.dispatchEvent(new Event("change", { bubbles: true }));
        },
      });
    });
    // Without an explicit width, LayUI sizes the panel to fit its own content
    // instead of matching the trigger -- the trigger here is a full-width
    // sidebar box (unlike the toolbar's inline buttons), so that made the
    // open menu visibly narrower than the closed button. A one-time
    // JS-measured width (the previous approach here) can't just be set once,
    // though: LayUI attaches its own ResizeObserver to the trigger (see this
    // panel's own lay-dropdown-resizeobserver-key attribute) and re-applies
    // ITS OWN notion of the width off the back of that whenever the trigger
    // resizes -- including mid-transition readings while the sidebar is
    // animating open/closed (data-quote-watchlist-toggle), and INCLUDING
    // a backlog of stale queued resize entries from BEFORE a reload that
    // recreated this panel (e.g. switching stocks via the ↑/↓ shortcut
    // while the sidebar happens to be collapsed) -- there's no reliable
    // fixed delay after which "LayUI is done adjusting it" is guaranteed
    // true, so a JS width fix applied at any single moment can always lose
    // that race. A `!important` CSS rule keyed off a live-updated custom
    // property sidesteps the race entirely: it always wins over whatever
    // inline width LayUI's own JS sets, no matter when that runs, as long
    // as the property itself stays current -- which this ResizeObserver
    // (a plain, ordinary one, not fighting anything) keeps true well before
    // a human can actually click the trigger to open the panel.
    const widthSync = new ResizeObserver(() => {
      if (!button.isConnected) { widthSync.disconnect(); return; }
      // Read the border-box rect directly rather than trusting entries[0]'s
      // own contentRect (excludes padding/border, and doesn't match what
      // width:...px on the panel actually needs to equal).
      const width = button.getBoundingClientRect().width;
      if (width) document.documentElement.style.setProperty("--quote-collection-trigger-width", `${width}px`);
    });
    widthSync.observe(button);
  }
}

// "找相似" — fetches a ranked list of stocks whose recent price action looks
// like the dragged reference window and splices it into the sidebar as a
// throwaway "相似形态" collection (see quote_similar_panel.html). It's never
// baked into the server-rendered watchlist context — nothing reload-driven
// ever recreates it — so its whole lifetime is owned by this function and
// the collection-select's change handler (see similarSearchToken above):
// it exists from the moment a search lands until the moment you switch to
// a different collection, and nothing else deletes or recreates it.
export async function openSimilarSearchPanel(ticker, startDate, endDate, scope) {
  const watchlistRegion = document.querySelector("[data-quote-watchlist]");
  if (!watchlistRegion || !ticker || !startDate || !endDate) return;
  // This fetch runs outside loadAsyncRegion's own in-flight tracking (it's
  // not reloading a whole region, just this one collection), so nothing
  // stops the user from re-running it from a scope tag, or leaving 相似形态
  // entirely, before it resolves. myToken no longer matching means exactly
  // that happened — without checking, a slow or abandoned request could
  // land its result and yank the sidebar back to 相似形态 well after the
  // user already moved on.
  const myToken = ++similarSearchToken;
  const params = new URLSearchParams({ start_date: startDate, end_date: endDate, scope });
  watchlistRegion.classList.add("is-loading");
  try {
    const response = await fetch(`/quote/${ticker}/similar-patterns?${params.toString()}`);
    if (!response.ok) return;
    const html = await response.text();
    if (myToken !== similarSearchToken) return;
    const existing = watchlistRegion.querySelector('[data-quote-collection="similar"]');
    if (existing) existing.outerHTML = html;
    else watchlistRegion.insertAdjacentHTML("beforeend", html);
    const section = watchlistRegion.querySelector('[data-quote-collection="similar"]');
    const tickers = new Set(
      Array.from(section?.querySelectorAll(".quote-watchlist-list a[data-ticker]") || []).map((el) => el.dataset.ticker),
    );
    ensureSimilarCollectionOption(watchlistRegion, tickers.size);
    const select = watchlistRegion.querySelector("[data-quote-collection-select]");
    if (select) {
      select.value = "similar";
      quoteActiveCollection = "similar";
      applyQuoteCollection("similar");
      syncCollectionTrigger(select);
    }
    activeSimilarContext = { ticker, startDate, endDate, scope, tickers };
    // Only one transient collection can be active at a time — a fresh
    // similar search takes priority over whatever 题材成分股 this same tab
    // might still have active, the same as manually picking a different
    // collection from the dropdown would (see initializeQuoteCollectionSwitch's
    // own "leaving" cleanup) -- a full clear, not just forgetting it across
    // a future reload, so its section and dropdown option actually
    // disappear right now too.
    clearThemeCollection();
    try {
      sessionStorage.setItem(SIMILAR_CONTEXT_STORAGE_KEY, JSON.stringify({ ticker, startDate, endDate, scope }));
    } catch (_) {}
  } finally {
    watchlistRegion.classList.remove("is-loading");
  }
}

let similarRestoreRequested = false;

// Mirrors initializeQuoteThemeConstituents' sessionStorage restore — a plain
// page reload while 相似形态 was active re-runs the exact same search
// (same reference ticker/date range/scope) instead of just losing it. This
// redoes the full-market correlation scan (find_similar_patterns), not a
// cheap cache read like 题材成分股's restore — accepted cost, since it only
// fires on an actual reload while this collection happens to be open, not
// on every sidebar action.
export function initializeQuoteSimilarRestore() {
  if (similarRestoreRequested) return;
  const select = document.querySelector("[data-quote-collection-select]");
  if (!select) return;
  similarRestoreRequested = true;
  let stored = null;
  try { stored = JSON.parse(sessionStorage.getItem(SIMILAR_CONTEXT_STORAGE_KEY) || "null"); } catch (_) { stored = null; }
  if (!stored || !stored.ticker || !stored.startDate || !stored.endDate) return;
  if (!cameFromQuotePage()) {
    // Arrived here from outside 专业看盘 (今日总览, another page, a fresh
    // tab/bookmark, ...) -- this stored search belongs to a visit that's
    // already over, not this new one. Drop it instead of resurrecting it,
    // the same as actually switching away from 相似形态 would have.
    try { sessionStorage.removeItem(SIMILAR_CONTEXT_STORAGE_KEY); } catch (_) {}
    return;
  }
  openSimilarSearchPanel(stored.ticker, stored.startDate, stored.endDate, stored.scope || "all");
}

function ensureSimilarCollectionOption(watchlistRegion, count) {
  const select = watchlistRegion.querySelector("[data-quote-collection-select]");
  if (!select) return;
  let option = select.querySelector('option[value="similar"]');
  if (!option) {
    option = document.createElement("option");
    option.value = "similar";
    const optgroup = select.querySelector("optgroup") || select;
    optgroup.insertBefore(option, optgroup.firstChild);
  }
  option.textContent = `相似形态 · ${count}`;
}

// 题材成分股 — arriving at /quote/{ticker} via a link from 指数行情's
// 成分股弹窗 (which tags the link with ?theme_thscode=&theme_kind=&theme_name=)
// splices the theme's other member stocks into the sidebar as a throwaway
// "theme" collection, the same way 相似形态 does. Reuses the existing
// /market-indices/theme-constituents endpoint (already built for that modal)
// — no new backend surface. See TRANSIENT_COLLECTIONS above for the shared
// lifecycle rules (never survives a fresh reload, deleted outright the
// moment you switch to a different collection).
let themeCollectionRequested = false;
let themeConstituentsToken = 0;

// The {thscode, kind, name} behind whatever theme collection is currently
// active, so a later background refresh (see reloadQuoteWatchlist above)
// can re-fetch the SAME theme's data again without having to re-derive it
// from a URL that's already been cleaned up. null whenever "theme" isn't
// the active collection — cleared the moment you leave it, alongside the
// DOM/option cleanup in the collection-select's change handler.
let activeThemeContext = null;

// Read straight from the URL path (/quote/{ticker}), not from
// [data-quote-favorite-toggle] — that element lives in [data-quote-region],
// a SEPARATE async region from the sidebar, with no guarantee it's loaded
// by the time this is called.
function currentQuoteTicker() {
  return window.location.pathname.split("/").filter(Boolean)[1] || null;
}

export function initializeQuoteThemeConstituents() {
  if (themeCollectionRequested) return;
  // [data-quote-watchlist] itself is on the page immediately, but its
  // content (including this <select>) loads asynchronously — on the very
  // first initializeDashboard pass (DOMContentLoaded, before that async
  // region has resolved) it won't exist yet. Don't consume the URL param or
  // set themeCollectionRequested until it's actually there to act on;
  // loadAsyncRegion re-runs initializeDashboard itself once that region
  // finishes loading, so this simply gets tried again then.
  const select = document.querySelector("[data-quote-collection-select]");
  if (!select) return;

  const params = new URLSearchParams(window.location.search);
  const urlThscode = params.get("theme_thscode");
  let themeThscode = urlThscode;
  let themeKind = params.get("theme_kind") || "concept";
  let themeName = params.get("theme_name") || "题材成分股";

  if (urlThscode) {
    // Fresh entry point (from 指数行情's 成分股弹窗) — strip the query
    // params immediately (not after the fetch resolves) so a plain reload,
    // or another initializeDashboard pass firing before the fetch lands,
    // can't re-trigger this from the same URL. A later reload instead
    // restores from sessionStorage (see the else branch), which
    // loadThemeConstituentsCollection populates on success below.
    const url = new URL(window.location.href);
    url.searchParams.delete("theme_thscode");
    url.searchParams.delete("theme_kind");
    url.searchParams.delete("theme_name");
    window.history.replaceState({}, "", url.pathname + url.search + url.hash);
    // Only one transient collection can be active at a time — a fresh
    // theme link takes priority over whatever 相似形态 search this same
    // tab might still have active, the same as manually picking a
    // different collection from the dropdown would (see
    // initializeQuoteCollectionSwitch's own "leaving" cleanup) -- a full
    // clear, not just forgetting it across a future reload, so its section
    // and dropdown option actually disappear right now too.
    clearSimilarCollection();
  } else {
    // No URL param — either a plain reload/new tab, or one that landed
    // while 题材成分股 was already active. sessionStorage is the only
    // thing that remembers that across an actual page reload (cleared by
    // clearThemeCollection the moment you deliberately leave it).
    let stored = null;
    try { stored = JSON.parse(sessionStorage.getItem(THEME_CONTEXT_STORAGE_KEY) || "null"); } catch (_) { stored = null; }
    if (!stored || !stored.thscode) { themeCollectionRequested = true; return; }
    if (!cameFromQuotePage()) {
      // Arrived here from outside 专业看盘 -- this stored theme belongs to
      // a visit that's already over (see cameFromQuotePage's own comment on
      // 相似形态's identical restore check). Drop it instead of
      // resurrecting it.
      try { sessionStorage.removeItem(THEME_CONTEXT_STORAGE_KEY); } catch (_) {}
      themeCollectionRequested = true;
      return;
    }
    themeThscode = stored.thscode;
    themeKind = stored.kind || "concept";
    themeName = stored.name || "题材成分股";
  }

  themeCollectionRequested = true;
  loadThemeConstituentsCollection(themeThscode, themeKind, themeName, currentQuoteTicker());
}

async function loadThemeConstituentsCollection(themeThscode, themeKind, themeName, currentTicker, { silent = false } = {}) {
  const watchlistRegion = document.querySelector("[data-quote-watchlist]");
  const select = document.querySelector("[data-quote-collection-select]");
  if (!watchlistRegion || !select) return;
  const myToken = ++themeConstituentsToken;
  if (!silent) watchlistRegion.classList.add("is-loading");
  try {
    const params = new URLSearchParams({ thscode: themeThscode, kind: themeKind });
    const response = await fetch(`/market-indices/theme-constituents?${params.toString()}`);
    if (!response.ok) return;
    const result = await response.json();
    if (myToken !== themeConstituentsToken) return;
    const rows = (result?.ok && result.rows) || [];
    renderThemeConstituentsCollection(watchlistRegion, select, themeName, rows, currentTicker);
    activeThemeContext = { thscode: themeThscode, kind: themeKind, name: themeName, tickers: new Set(rows.map((row) => row.ticker)) };
    try {
      sessionStorage.setItem(THEME_CONTEXT_STORAGE_KEY, JSON.stringify({ thscode: themeThscode, kind: themeKind, name: themeName }));
    } catch (_) {}
  } catch (_) {
    // Silent — the sidebar just won't gain/refresh the theme collection.
  } finally {
    if (!silent) watchlistRegion.classList.remove("is-loading");
  }
}

function renderThemeConstituentsCollection(watchlistRegion, select, themeName, rows, currentTicker) {
  watchlistRegion.querySelector('[data-quote-collection="theme"]')?.remove();

  const section = document.createElement("div");
  section.className = "quote-watchlist-collection";
  section.dataset.quoteCollection = "theme";
  section.hidden = true;

  const header = document.createElement("div");
  header.className = "quote-watchlist-list-header";
  const count = document.createElement("small");
  count.textContent = `${themeName} · ${rows.length} 只`;
  header.appendChild(count);
  section.appendChild(header);

  if (rows.length) {
    const list = document.createElement("ul");
    list.className = "quote-watchlist-list";
    rows.forEach((row) => {
      const li = document.createElement("li");
      const a = document.createElement("a");
      a.href = `/quote/${row.ticker}`;
      a.dataset.quoteSwitch = "";
      a.dataset.ticker = row.ticker;
      if (row.ticker === currentTicker) a.classList.add("is-active");
      const ribbon = document.createElement("i");
      ribbon.className = "quote-color-ribbon";
      ribbon.dataset.color = row.color || "";
      if (row.color) ribbon.style.background = row.color;
      ribbon.setAttribute("aria-hidden", "true");
      a.appendChild(ribbon);
      const nameSpan = document.createElement("span");
      nameSpan.className = "quote-watchlist-name";
      const b = document.createElement("b");
      b.textContent = row.name || row.ticker;
      const small = document.createElement("small");
      small.textContent = row.ticker;
      nameSpan.append(b, small);
      a.appendChild(nameSpan);
      if (row.close !== null && row.close !== undefined) {
        const priceSpan = document.createElement("span");
        const changePct = row.change_pct;
        priceSpan.className = `quote-watchlist-price ${changePct > 0 ? "up" : changePct < 0 ? "down" : ""}`;
        const priceB = document.createElement("b");
        priceB.textContent = Number(row.close).toFixed(2);
        const changeSmall = document.createElement("small");
        changeSmall.textContent = `${changePct > 0 ? "+" : ""}${Number(changePct || 0).toFixed(2)}%`;
        priceSpan.append(priceB, changeSmall);
        a.appendChild(priceSpan);
      }
      li.appendChild(a);
      list.appendChild(li);
    });
    section.appendChild(list);
  } else {
    const empty = document.createElement("p");
    empty.className = "quote-watchlist-empty";
    empty.textContent = "没有找到其它成分股";
    section.appendChild(empty);
  }

  watchlistRegion.appendChild(section);

  let option = select.querySelector('option[value="theme"]');
  if (!option) {
    option = document.createElement("option");
    option.value = "theme";
    const optgroup = select.querySelector("optgroup") || select;
    optgroup.insertBefore(option, optgroup.firstChild);
  }
  option.textContent = `${themeName} · ${rows.length}`;

  select.value = "theme";
  quoteActiveCollection = "theme";
  applyQuoteCollection("theme");
  syncCollectionTrigger(select);
}

// Shared by 自选's group tags and 涨停's 二进三候选/全部涨停池 tags — a small
// tag row (plus an optional overflow <select> for when there are more
// options than fit) that shows exactly one matching panel within the same
// collection at a time. "__all__" is a magic value meaning "show every
// panel" — only meaningful if some tag actually uses it (自选's "全部").
//
// Keyed by the collection's own data-quote-collection value (e.g.
// "upboard", "favorites") — every reloadQuoteWatchlist call (which fires
// after EVERY stock click, not just ones that touch a subfilter) replaces
// this bar's whole DOM subtree with a fresh server render that always
// defaults back to whichever tag the template itself marks active. Without
// this, clicking a stock while looking at 全部涨停池 (or any 自选 group
// other than 全部) silently snapped the tab back to 二进三候选/全部 on
// every single click.
const subfilterState = new Map();

export function initializeQuoteSubfilter() {
  document.querySelectorAll("[data-subfilter-bar]").forEach((bar) => {
    const collection = bar.closest("[data-quote-collection]");
    const collectionKey = collection?.dataset.quoteCollection;
    const more = bar.querySelector("[data-subfilter-more]");
    const tags = () => bar.querySelectorAll("[data-subfilter]");
    const applyFilter = (value) => {
      tags().forEach((tag) => tag.classList.toggle("active", tag.dataset.subfilter === value));
      const matchesTag = Array.from(tags()).some((tag) => tag.dataset.subfilter === value);
      if (more) more.classList.toggle("active", value !== "__all__" && !matchesTag);
      if (matchesTag && more) more.value = "";
      else if (!matchesTag && more && more.querySelector(`option[value="${value}"]`)) more.value = value;
      if (collectionKey) subfilterState.set(collectionKey, value);
      if (!collection) return;
      collection.querySelectorAll("[data-subfilter-panel]").forEach((panel) => {
        panel.hidden = value !== "__all__" && panel.dataset.subfilterPanel !== value;
      });
    };
    const saved = collectionKey ? subfilterState.get(collectionKey) : null;
    if (saved && (Array.from(tags()).some((tag) => tag.dataset.subfilter === saved) || (more && more.querySelector(`option[value="${saved}"]`)))) {
      applyFilter(saved);
    }
    if (bar.dataset.subfilterBound) return;
    bar.dataset.subfilterBound = "true";
    tags().forEach((tag) => {
      tag.addEventListener("click", () => applyFilter(tag.dataset.subfilter));
    });
    if (more) more.addEventListener("change", () => applyFilter(more.value || "__all__"));
  });
}

export function initializeQuoteFavoriteGroups() {
  document.querySelectorAll("[data-favorite-group-select]").forEach((select) => {
    if (select.dataset.favoriteGroupBound) return;
    select.dataset.favoriteGroupBound = "true";
    select.dataset.previousValue = select.value;
    select.addEventListener("change", async () => {
      const ticker = select.dataset.ticker;
      let group = select.value;
      if (group === "__new__") {
        const name = (window.prompt("新分组名称？") || "").trim();
        if (!name) { select.value = select.dataset.previousValue; return; }
        group = name;
      }
      const active = encodeURIComponent(currentQuoteTicker() || "");
      try {
        const response = await fetch(`/quote/${ticker}/favorite/group?group=${encodeURIComponent(group)}&active=${active}`, { method: "POST" });
        if (response.ok) patchQuoteSection("favorites", await response.text());
      } catch (_) { /* ignore -- the select just keeps its new value */ }
    });
  });
}

// 批量管理: a toggle reveals a checkbox next to every 自选 row plus a small
// action bar (全选 / 取消自选 / 取消) — off by default so the list reads
// exactly as before until someone actually wants to bulk-remove several
// at once.
export function initializeQuoteFavoritesBatch() {
  document.querySelectorAll('[data-quote-collection="favorites"]').forEach((collection) => {
    const toggleBtn = collection.querySelector("[data-favorites-manage-toggle]");
    const batchBar = collection.querySelector("[data-favorites-batch-bar]");
    if (!toggleBtn || !batchBar || toggleBtn.dataset.batchBound) return;
    toggleBtn.dataset.batchBound = "true";
    const cancelBtn = collection.querySelector("[data-favorites-manage-cancel]");
    const removeBtn = collection.querySelector("[data-favorites-batch-remove]");
    const copyBtn = collection.querySelector("[data-favorites-batch-copy]");
    const selectAll = collection.querySelector("[data-favorites-select-all]");
    const countEl = collection.querySelector("[data-favorites-selected-count]");
    const countElCopy = collection.querySelector("[data-favorites-selected-count-copy]");

    const updateCount = () => {
      const checked = collection.querySelectorAll("[data-favorite-select]:checked").length;
      if (countEl) countEl.textContent = String(checked);
      if (countElCopy) countElCopy.textContent = String(checked);
      if (removeBtn) removeBtn.disabled = checked === 0;
      if (copyBtn) copyBtn.disabled = checked === 0;
    };
    const setManaging = (on) => {
      collection.classList.toggle("is-managing", on);
      batchBar.hidden = !on;
      if (!on) {
        collection.querySelectorAll("[data-favorite-select]").forEach((box) => { box.checked = false; });
        if (selectAll) selectAll.checked = false;
      }
      updateCount();
    };

    toggleBtn.addEventListener("click", () => setManaging(!collection.classList.contains("is-managing")));
    if (cancelBtn) cancelBtn.addEventListener("click", () => setManaging(false));
    collection.addEventListener("change", (event) => {
      if (event.target.matches("[data-favorite-select]")) updateCount();
    });
    if (selectAll) {
      selectAll.addEventListener("change", () => {
        // Only the currently visible group tab(s) — "全选" while looking at
        // one 分组 shouldn't silently also select every OTHER group's rows
        // that aren't even on screen right now.
        const panels = collection.querySelectorAll("[data-subfilter-panel]:not([hidden])");
        const boxes = panels.length
          ? Array.from(panels).flatMap((panel) => Array.from(panel.querySelectorAll("[data-favorite-select]")))
          : Array.from(collection.querySelectorAll("[data-favorite-select]"));
        boxes.forEach((box) => { box.checked = selectAll.checked; });
        updateCount();
      });
    }
    if (copyBtn) {
      copyBtn.addEventListener("click", async () => {
        const tickers = [...new Set(
          Array.from(collection.querySelectorAll("[data-favorite-select]:checked")).map((box) => box.value)
        )];
        if (!tickers.length) return;
        try {
          await navigator.clipboard.writeText(tickers.join(","));
        } catch (error) {
          return;
        }
        const original = copyBtn.textContent;
        copyBtn.textContent = `已复制 ${tickers.length} 只`;
        window.clearTimeout(copyBtn._copyResetTimer);
        copyBtn._copyResetTimer = window.setTimeout(() => { copyBtn.textContent = original; }, 1500);
      });
    }
    if (removeBtn) {
      removeBtn.addEventListener("click", async () => {
        const tickers = Array.from(collection.querySelectorAll("[data-favorite-select]:checked")).map((box) => box.value);
        if (!tickers.length) return;
        if (!window.confirm(`确定取消这 ${tickers.length} 只股票的自选吗？`)) return;
        const params = new URLSearchParams();
        tickers.forEach((ticker) => params.append("tickers", ticker));
        const activeLink = document.querySelector("[data-quote-switch].is-active");
        if (activeLink) params.set("active", activeLink.dataset.ticker);
        try {
          const response = await fetch(`/quote/favorites/batch-remove?${params.toString()}`, { method: "POST" });
          if (response.ok) patchQuoteSection("favorites", await response.text());
        } catch (_) { /* ignore -- rows just stay checked, nothing removed */ }
      });
    }
  });
}

// One handler covers every "复制代码" button across every watchlist
// section (自选分组/当日计划每日/曾经买入过每月/涨停各标签/...) — every
// stock row everywhere already carries data-ticker on its data-quote-switch
// link (used for chart switching), so this needs no per-section wiring:
// just walk up to whatever [data-ticker-scope] boundary the button sits in
// and read tickers straight out of the DOM already on screen. Plain event
// delegation (no initializeXxx()/bound-flag needed) since it never has to
// survive an htmx swap in any special way — the boundary elements always
// re-render with the same data-ticker-scope marker.
document.addEventListener("click", async (event) => {
  const button = event.target.closest("[data-copy-tickers]");
  if (!button) return;
  // Several placements sit inside a <summary> (曾经买入过/当日计划的历史
  // 分组) — without this, the click would also toggle that <details> open
  // or closed as an unwanted side effect of just copying.
  event.preventDefault();
  const scope = button.closest("[data-ticker-scope]");
  if (!scope) return;
  const tickers = [...new Set(
    Array.from(scope.querySelectorAll("[data-quote-switch]")).map((link) => link.dataset.ticker).filter(Boolean)
  )];
  if (!tickers.length) return;
  try {
    await navigator.clipboard.writeText(tickers.join(","));
  } catch (error) {
    return;
  }
  const original = button.dataset.copyLabel || button.title;
  button.dataset.copyLabel = original;
  button.classList.add("is-copied");
  button.title = `已复制 ${tickers.length} 只`;
  window.clearTimeout(button._copyResetTimer);
  button._copyResetTimer = window.setTimeout(() => {
    button.classList.remove("is-copied");
    button.title = original;
  }, 1500);
});


export function initializeQuoteSearch() {
  const input = document.querySelector("[data-quote-search-input]");
  const results = document.querySelector("[data-quote-search-results]");
  if (!input || !results || input.dataset.quoteSearchBound) return;
  input.dataset.quoteSearchBound = "true";
  const region = document.querySelector("[data-quote-region]");
  let currentItems = [];
  let activeIndex = -1;
  let debounceTimer;

  const render = (items) => {
    currentItems = items;
    activeIndex = -1;
    const query = input.value.trim();
    if (!items.length) {
      results.innerHTML = query ? '<div class="quote-search-empty">没有找到匹配的股票</div>' : "";
      results.hidden = !query;
      return;
    }
    results.innerHTML = items.map((item, index) =>
      `<a href="/quote/${item.ticker}" data-quote-search-item data-index="${index}"><b>${item.name}</b><span>${item.ticker}</span></a>`
    ).join("");
    results.hidden = false;
  };

  const select = (item) => {
    if (!item) return;
    input.value = "";
    results.hidden = true;
    results.innerHTML = "";
    input.blur();
    if (region) switchQuoteTicker(item.ticker);
    else window.location.href = `/quote/${item.ticker}`;
  };

  input.addEventListener("input", () => {
    clearTimeout(debounceTimer);
    const query = input.value.trim();
    if (!query) { render([]); return; }
    debounceTimer = setTimeout(async () => {
      try {
        const response = await fetch(`/quote/search?q=${encodeURIComponent(query)}`);
        render(response.ok ? await response.json() : []);
      } catch (_) {
        render([]);
      }
    }, 150);
  });

  input.addEventListener("keydown", (event) => {
    if (results.hidden || !currentItems.length) return;
    if (event.key === "ArrowDown") {
      event.preventDefault();
      activeIndex = Math.min(activeIndex + 1, currentItems.length - 1);
    } else if (event.key === "ArrowUp") {
      event.preventDefault();
      activeIndex = Math.max(activeIndex - 1, 0);
    } else if (event.key === "Enter") {
      event.preventDefault();
      select(currentItems[activeIndex] ?? currentItems[0]);
      return;
    } else if (event.key === "Escape") {
      results.hidden = true;
      return;
    } else {
      return;
    }
    results.querySelectorAll("a").forEach((node, index) => node.classList.toggle("is-active", index === activeIndex));
  });

  results.addEventListener("click", (event) => {
    const link = event.target.closest("[data-quote-search-item]");
    if (!link) return;
    event.preventDefault();
    select(currentItems[Number(link.dataset.index)]);
  });

  document.addEventListener("click", (event) => {
    if (!event.target.closest("[data-quote-search]")) results.hidden = true;
  });
}


document.addEventListener("click", (event) => {
  const favoriteToggle = event.target.closest("[data-quote-favorite-toggle]");
  if (favoriteToggle) {
    toggleQuoteFavorite(favoriteToggle);
    return;
  }
  // 美股自选: its own list, so its own endpoint; the sidebar is re-rendered
  // so the 美股自选 section's count and rows follow.
  const usFavorite = event.target.closest("[data-quote-us-favorite]");
  if (usFavorite) {
    const ticker = usFavorite.dataset.ticker;
    fetch(`/quote/${encodeURIComponent(ticker)}/us-favorite/toggle`, { method: "POST" })
      .then((response) => (response.ok ? response.json() : Promise.reject(new Error(`${response.status}`))))
      .then(({ is_favorite: isFavorite }) => {
        usFavorite.classList.toggle("is-active", isFavorite);
        usFavorite.setAttribute("aria-pressed", isFavorite ? "true" : "false");
        usFavorite.innerHTML = `<span aria-hidden="true">${isFavorite ? "★" : "☆"}</span><span>${isFavorite ? "已自选" : "加自选"}</span>`;
        reloadQuoteWatchlist(`/quote/watchlist?active=${encodeURIComponent(ticker)}`);
      })
      .catch(() => {});
    return;
  }
  const quoteRefresh = event.target.closest("[data-quote-refresh]");
  if (quoteRefresh) {
    // Reuses the exact same reload switchQuoteTicker already does for
    // switching stocks — reloading the SAME ticker's panel is enough on
    // its own, since get_stock_research_market now fetches this one
    // stock's live price fresh on every panel load whenever history_ticker
    // is set, instead of reading whatever the shared full-market snapshot
    // cache last happened to have.
    quoteRefresh.classList.add("is-refreshing");
    switchQuoteTicker(quoteRefresh.dataset.ticker).finally(() => {
      quoteRefresh.classList.remove("is-refreshing");
    });
    return;
  }
  const similarOpen = event.target.closest("[data-quote-similar-open]");
  if (similarOpen) {
    const root = document.querySelector("[data-stock-chart]");
    if (root) {
      root._pendingSimilarSearch = true;
      enterRangeShapeDrawingMode(root, "date-range");
    }
    return;
  }
  const similarScope = event.target.closest("[data-similar-scope]");
  if (similarScope) {
    const collection = similarScope.closest("[data-quote-collection]");
    if (collection) {
      openSimilarSearchPanel(
        collection.dataset.similarTicker, collection.dataset.similarStart,
        collection.dataset.similarEnd, similarScope.dataset.similarScope,
      );
    }
    return;
  }
  const watchlistToggle = event.target.closest("[data-quote-watchlist-toggle]");
  if (watchlistToggle) {
    const shell = document.querySelector(".quote-shell");
    if (shell) {
      const collapsed = shell.classList.toggle("watchlist-collapsed");
      try { localStorage.setItem("a-share-quote-watchlist-collapsed", collapsed ? "1" : "0"); } catch (_) {}
    }
    return;
  }
  const quoteSwitch = event.target.closest("[data-quote-switch]");
  if (quoteSwitch) {
    event.preventDefault();
    switchQuoteTicker(quoteSwitch.dataset.ticker);
  }
});

// 个股跟踪 drag-to-reorder — delegated on document rather than bound per
// <li>, since the whole list gets replaced wholesale on every watchlist
// reload (ticker switch, refresh, favorite toggle, etc.); a listener on
// document never needs re-binding no matter how many times that happens.
let quoteTrackingDragTicker = null;

document.addEventListener("dragstart", (event) => {
  const li = event.target.closest("[data-tracking-drag-list] li[data-drag-ticker]");
  if (!li) return;
  quoteTrackingDragTicker = li.dataset.dragTicker;
  li.classList.add("is-dragging");
  if (event.dataTransfer) {
    event.dataTransfer.effectAllowed = "move";
    // Firefox refuses to start a drag at all unless something is set here,
    // even though the actual reorder never reads this back out.
    event.dataTransfer.setData("text/plain", quoteTrackingDragTicker);
  }
});

document.addEventListener("dragover", (event) => {
  if (!quoteTrackingDragTicker) return;
  const li = event.target.closest("[data-tracking-drag-list] li[data-drag-ticker]");
  if (!li) return;
  event.preventDefault();
  const list = li.parentElement;
  const dragging = list.querySelector(".is-dragging");
  if (!dragging || dragging === li) return;
  const rect = li.getBoundingClientRect();
  const before = event.clientY - rect.top < rect.height / 2;
  list.insertBefore(dragging, before ? li : li.nextSibling);
});

document.addEventListener("drop", (event) => {
  if (!event.target.closest("[data-tracking-drag-list]")) return;
  event.preventDefault();
});

document.addEventListener("dragend", (event) => {
  const li = event.target.closest("[data-tracking-drag-list] li[data-drag-ticker]");
  if (!li) { quoteTrackingDragTicker = null; return; }
  li.classList.remove("is-dragging");
  const list = li.closest("[data-tracking-drag-list]");
  if (list && quoteTrackingDragTicker) {
    const tickers = Array.from(list.querySelectorAll("li[data-drag-ticker]")).map((item) => item.dataset.dragTicker);
    const params = new URLSearchParams();
    tickers.forEach((ticker) => params.append("tickers", ticker));
    fetch(`/quote/tracking/reorder?${params.toString()}`, { method: "POST" }).catch(() => {
      // The drag itself already moved the row on screen; a failed save just
      // means it reverts to the old order next time this list reloads —
      // nothing else to recover here.
    });
  }
  quoteTrackingDragTicker = null;
});

// Right-click a stock name anywhere in the sidebar -> a row of color
// swatches to tag it with (see stock_colors / STOCK_COLOR_PALETTE). LayUI's
// dropdown needs a real, single, persistently-bound DOM element to open
// from -- there's no per-row instance to bind one to (rows come and go on
// every reload, and there can be dozens across the various lists at once).
// Instead this binds ONE dropdown to a small invisible anchor button that
// gets moved under the cursor and clicked programmatically on every
// right-click, turning LayUI's own click-triggered dropdown into a generic
// context menu without fighting its API.
export function initializeQuoteColorMenu() {
  if (document.body.dataset.colorMenuBound || typeof layui === "undefined") return;
  document.body.dataset.colorMenuBound = "true";

  const anchor = document.createElement("button");
  anchor.type = "button";
  anchor.id = "quote-color-menu-anchor";
  anchor.setAttribute("aria-hidden", "true");
  anchor.tabIndex = -1;
  anchor.style.cssText = "position:fixed;width:0;height:0;padding:0;border:0;opacity:0;pointer-events:none;";
  document.body.appendChild(anchor);

  let contextTicker = null;
  let contextColor = "";

  // Patched locally, not just left to reloadQuoteWatchlist's own region
  // reload -- that reload is a no-op while browsing 相似形态 (see
  // TRANSIENT_COLLECTIONS in reloadQuoteWatchlist: no cheap re-fetchable
  // endpoint behind a one-off similarity search), so without this the
  // ribbon there would never visibly update even though the color really
  // did save. Doing it unconditionally (every ribbon for this ticker, in
  // whichever section happens to have one) keeps every list's ribbon in
  // sync immediately, same collection or not, rather than only the one
  // reloadQuoteWatchlist would have refreshed anyway.
  function paintRibbons(ticker, color) {
    document.querySelectorAll(`[data-quote-switch][data-ticker="${ticker}"] .quote-color-ribbon`).forEach((ribbon) => {
      ribbon.dataset.color = color;
      ribbon.style.background = color || "";
    });
  }

  function applyColor(ticker, color) {
    const ribbon = document.querySelector(`[data-quote-switch][data-ticker="${ticker}"] .quote-color-ribbon`);
    const previousColor = ribbon?.dataset.color || "";
    paintRibbons(ticker, color);
    // The backend route renders ONLY 已标色's own section now (see
    // _quote_colored_section_context in main.py), not the whole sidebar --
    // every OTHER list's own ribbon for this ticker is already patched
    // locally above, so there's nothing left for a bigger response to add.
    // Fetching this small section and swapping it in never disturbs
    // whatever collection is actually on screen right now (patchQuoteSection
    // touches only its own hidden <div>), so this is exactly as safe to run
    // while 已标色 itself is the visible tab as while it isn't.
    const url = `/quote/${ticker}/color?color=${encodeURIComponent(color)}&active=${encodeURIComponent(currentQuoteTicker() || "")}`;
    // 保存失败（以前美股就是这样被拒的）时，把颜色条恢复原样并提示；
    // 绝不能把出错时返回的内容当成「已标色」列表塞进去。
    const fail = () => {
      paintRibbons(ticker, previousColor);
      if (typeof layui !== "undefined") layui.dropdown.close("quote-color-menu");
      const message = "标色没保存成功，请稍后再试";
      if (typeof layui !== "undefined" && layui.layer?.msg) layui.layer.msg(message);
      else window.alert(message);
    };
    fetch(url, { method: "POST" })
      .then((response) => {
        if (!response.ok) throw new Error(String(response.status));
        return response.text();
      })
      .then((html) => patchQuoteSection("colored", html))
      .catch(fail);
  }

  layui.use(function () {
    layui.dropdown.render({
      elem: "#quote-color-menu-anchor",
      id: "quote-color-menu",
      data: [],
      templet: function (item) { return item.title; },
      click: function (obj) {
        if (!contextTicker) return;
        // Always just sets the clicked swatch -- no "click the active one
        // again to clear" shortcut here. This menu only ever opens right
        // after an uncoloured ribbon auto-assigns the palette's first color
        // (see the mousedown handler below; an already-coloured ribbon
        // toggles off directly and never opens this menu at all), so the
        // active swatch showing here IS that just-applied default -- a user
        // clicking it is confirming "keep this, close the picker," not
        // asking to clear it. Clearing still has its own explicit ✕ swatch
        // (id "") a few lines down in openColorMenu.
        contextColor = obj.id;
        applyColor(contextTicker, obj.id);
      },
    });
  });

  function readColorPalette() {
    try {
      return JSON.parse(document.querySelector("[data-quote-color-palette]")?.textContent || "[]");
    } catch (_) { return []; }
  }

  function openColorMenu(ticker, currentColor, anchorX, anchorY) {
    const palette = readColorPalette();
    if (!palette.length) return;
    contextTicker = ticker;
    contextColor = currentColor;
    const data = palette.map((color) => ({
      title: `<span class="quote-color-swatch${color === currentColor ? " is-active" : ""}" style="background:${color};color:${color}"></span>`,
      id: color,
    }));
    data.push({ title: '<span class="quote-color-swatch quote-color-clear" title="清除颜色">✕</span>', id: "" });
    layui.dropdown.reload("quote-color-menu", { data });
    anchor.style.left = `${anchorX}px`;
    anchor.style.top = `${anchorY}px`;
    anchor.click();
  }

  // TradingView's own bookmark palette closes itself once the cursor leaves
  // both the ribbon dot that opened it and the palette itself -- so picking
  // a color, then just moving on to the next stock, doesn't leave a stray
  // menu floating over the sidebar. Scoped to the ribbon itself, not the
  // whole row it sits in: drifting onto the stock name or price next to it
  // still counts as "left the bookmark" and starts the close countdown. A
  // short grace period (not an instant close on the first mouseout) is what
  // lets the cursor actually travel from the ribbon down into the menu
  // without the gap between them closing it first; entering either one
  // along the way cancels the pending close. Scoped to contextTicker's own
  // ribbon specifically (not "any ribbon in the sidebar") so gliding over a
  // neighboring stock's ribbon on the way out doesn't also keep this one's
  // menu alive.
  let menuCloseTimer = null;
  function openMenuElement() {
    return document.querySelector('.layui-dropdown[lay-dropdown-id="quote-color-menu"]');
  }
  function insideMenuOrItsRibbon(el) {
    if (!el || !el.closest) return false;
    if (el.closest('.layui-dropdown[lay-dropdown-id="quote-color-menu"]')) return true;
    const ribbon = el.closest(".quote-color-ribbon");
    if (!ribbon) return false;
    const row = ribbon.closest("[data-quote-switch]");
    return !!(row && row.dataset.ticker === contextTicker);
  }
  document.addEventListener("mouseover", (event) => {
    if (!openMenuElement()) return;
    if (insideMenuOrItsRibbon(event.target)) clearTimeout(menuCloseTimer);
  });
  document.addEventListener("mouseout", (event) => {
    if (!openMenuElement()) return;
    if (!insideMenuOrItsRibbon(event.target) || insideMenuOrItsRibbon(event.relatedTarget)) return;
    clearTimeout(menuCloseTimer);
    menuCloseTimer = setTimeout(() => {
      if (typeof layui !== "undefined") layui.dropdown.close("quote-color-menu");
    }, 200);
  });

  // Primary trigger: click the ribbon itself.
  //
  // Matches TradingView's own bookmark interaction rather than requiring a
  // menu pick just to get ANY color at all: an uncoloured ribbon only ever
  // rendered while hovering that row (see .quote-color-ribbon's own
  // opacity:0 base rule) -- the instant the menu popup pulls the cursor
  // away to actually pick a color, the row stops being hovered and that
  // "unselected" ribbon visually vanishes mid-pick, which reads as broken.
  // Applying the palette's first color immediately (before the menu even
  // opens) sidesteps that entirely: the ribbon is now a real, always-
  // visible color the moment you click, and the menu that follows is only
  // there to change which one, not to grant a color in the first place --
  // clicking away without picking anything just keeps this default. A
  // ribbon that already has a color instead toggles straight off, no menu
  // needed, the same as picking that ribbon's own (already-active) swatch
  // from the menu would have done.
  //
  // Runs on mousedown, not click -- confirmed live (real Safari/Chrome, not
  // reproducible through Playwright's synthetic clicks) that the very next
  // click on an already-open menu's own trigger ribbon just closes the
  // menu and stops there, never toggling the color off: LayUI's own
  // "click outside closes the menu" handling and this handler were both
  // listening for the same `click`, and something about real click/focus
  // timing let LayUI's own handling consume that click first. mousedown
  // fires strictly earlier in the sequence (mousedown -> mouseup -> click)
  // than whatever reacts to `click`, so doing the actual toggle here wins
  // that race outright instead of depending on listener registration
  // order. The later `click` on this same ribbon is neutralized separately
  // below (just preventDefault/stopPropagation, no logic) so it can't
  // still navigate the row's own link or double-fire this toggle.
  document.addEventListener("mousedown", (event) => {
    // button !== 0 excludes the right button -- a right-click's own
    // mousedown fires before its contextmenu event, and preventDefault
    // here turned out to suppress that contextmenu entirely (confirmed
    // live), breaking the secondary right-click trigger below. Only the
    // left button (0) is this primary left-click toggle's own gesture.
    if (event.button !== 0) return;
    const ribbon = event.target.closest(".quote-color-ribbon");
    if (!ribbon) return;
    event.preventDefault();
    event.stopPropagation();
    const link = ribbon.closest("[data-quote-switch]");
    if (!link) return;
    const ticker = link.dataset.ticker;
    const currentColor = ribbon.dataset.color || "";
    if (currentColor) {
      applyColor(ticker, "");
      // Moving the toggle to mousedown (see this listener's own comment)
      // also moved it earlier than LayUI's own "click outside closes the
      // menu" handling on `click` -- which the very next line's click
      // listener now stops from ever running at all, for this same
      // ribbon. Without an explicit close here, a still-open menu (from
      // this same ribbon's own default-assigning first click) would be
      // left on screen after toggling the color back off, instead of
      // disappearing the way it used to when `click` itself dismissed it.
      if (typeof layui !== "undefined") layui.dropdown.close("quote-color-menu");
      return;
    }
    const palette = readColorPalette();
    if (!palette.length) return;
    const defaultColor = palette[0];
    applyColor(ticker, defaultColor);
    const rect = ribbon.getBoundingClientRect();
    openColorMenu(ticker, defaultColor, rect.left, rect.bottom + 4);
  }, { capture: true });
  // stopPropagation keeps this from also following the row's own link
  // (switching to that stock) -- the actual toggle already happened above.
  document.addEventListener("click", (event) => {
    const ribbon = event.target.closest(".quote-color-ribbon");
    if (!ribbon) return;
    event.preventDefault();
    event.stopPropagation();
  }, { capture: true });
}
