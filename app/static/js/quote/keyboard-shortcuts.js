// 专业看盘 page-level keyboard shortcuts, matching the moomoo/同花顺
// "just start typing to search" convention: a small, fixed set of
// non-alphanumeric keys are reserved for navigation, and every other
// letter/digit falls straight through into the search box instead of
// doing nothing (or worse, silently doing something else). This is why
// there are no bare-letter shortcuts here (no N for 临时记录, no F for
// 加自选, etc.) -- any of those would collide with typing a ticker.
//
// Reserved keys:
//   ArrowUp / ArrowDown  -- previous/next stock in the CURRENTLY VISIBLE
//                           watchlist tab (see getVisibleTickerLinks)
//   ArrowLeft / ArrowRight -- move the chart's crosshair one candle back/
//                           forward (读OHLC细节), independent of the list above
//   [ / ]                -- previous/next watchlist tab (当日计划/个股跟踪/
//                           自选/... , same <select> the visible dropdown uses)
//   any other single letter/digit -- focus the search box and let the
//                           keystroke fall through into it, same physical
//                           key event, no re-dispatch needed
//
// All of the above are skipped while focus is already in a form control,
// or while any of the quote page's modals is open -- both cases where the
// keystroke belongs to whatever's already being typed into, not to page
// navigation.

const MODAL_SELECTORS = [
  "[data-quote-plan-modal]", "[data-quote-track-modal]", "[data-quote-untrack-modal]",
  "[data-quote-notes-modal]", "[data-quote-daily-plan-modal]", "[data-quote-financials-modal]",
  "[data-quote-plan-detail-modal]",
];

function isTypingTarget(el) {
  if (!el) return false;
  const tag = el.tagName;
  return tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || el.isContentEditable;
}

function isAnyModalOpen() {
  return MODAL_SELECTORS.some((selector) => {
    const el = document.querySelector(selector);
    return el && !el.hidden;
  });
}

function getVisibleTickerLinks() {
  const collection = document.querySelector("[data-quote-collection]:not([hidden])");
  if (!collection) return [];
  // offsetParent is null for anything inside a closed <details> month/day
  // group (曾经买入过/当日计划的历史分组) -- ↑/↓ should only step through
  // rows you can actually see, not silently jump into a collapsed group.
  return Array.from(collection.querySelectorAll("[data-quote-switch]")).filter((link) => link.offsetParent !== null);
}

function switchToAdjacentTicker(direction) {
  const links = getVisibleTickerLinks();
  if (!links.length) return;
  const activeIndex = links.findIndex((link) => link.classList.contains("is-active"));
  const nextIndex = activeIndex === -1 ? 0 : (activeIndex + direction + links.length) % links.length;
  const target = links[nextIndex];
  if (!target) return;
  target.click();
  target.scrollIntoView({ block: "nearest" });
}

function cycleWatchlistCollection(direction) {
  const select = document.querySelector("[data-quote-collection-select]");
  if (!select || !select.options.length) return;
  const options = Array.from(select.options);
  const currentIndex = options.findIndex((option) => option.value === select.value);
  const nextIndex = currentIndex === -1 ? 0 : (currentIndex + direction + options.length) % options.length;
  select.value = options[nextIndex].value;
  select.dispatchEvent(new Event("change", { bubbles: true }));
}

// Pans the chart the minimum amount needed to keep `index` on screen,
// without changing the current zoom level -- same idea as scrolling a
// text cursor into view rather than re-centering the whole viewport.
function ensureIndexVisible(chart, index) {
  const timeScale = chart.timeScale();
  const range = timeScale.getVisibleLogicalRange();
  if (!range) return;
  if (index < range.from) {
    const shift = range.from - index;
    timeScale.setVisibleLogicalRange({ from: range.from - shift, to: range.to - shift });
  } else if (index > range.to) {
    const shift = index - range.to;
    timeScale.setVisibleLogicalRange({ from: range.from + shift, to: range.to + shift });
  }
}

function scrubChartCrosshair(direction) {
  const root = document.querySelector("[data-stock-chart]");
  const chart = root && root._stockChart;
  const candles = root && root._candlesSeries;
  const rows = root && root._plottedRows;
  if (!chart || !candles || !rows || !rows.length) return;
  let index = root._scrubIndex;
  if (!Number.isInteger(index) || index < 0 || index >= rows.length) index = rows.length - 1;
  index = Math.min(rows.length - 1, Math.max(0, index + direction));
  root._scrubIndex = index;
  ensureIndexVisible(chart, index);
  const row = rows[index];
  chart.setCrosshairPosition(Number(row.close), row.trade_date, candles);
  // setCrosshairPosition only moves the crosshair line/dot -- it fires
  // subscribeCrosshairMove with no param.point (there's no real mouse pixel
  // position behind a programmatic move), so the tooltip itself never shows
  // unless driven directly with a synthetic param built from this row's own
  // chart coordinates.
  if (typeof root._updateChartTooltip === "function") {
    const x = chart.timeScale().timeToCoordinate(row.trade_date);
    const y = candles.priceToCoordinate(Number(row.close));
    if (x !== null && y !== null) {
      root._updateChartTooltip({
        point: { x, y },
        time: row.trade_date,
        seriesData: new Map([[candles, { open: Number(row.open), high: Number(row.high), low: Number(row.low), close: Number(row.close) }]]),
      });
    }
  }
}

document.addEventListener("keydown", (event) => {
  if (event.metaKey || event.ctrlKey || event.altKey) return;
  if (isTypingTarget(document.activeElement)) return;
  if (isAnyModalOpen()) return;

  switch (event.key) {
    case "ArrowUp":
      event.preventDefault();
      switchToAdjacentTicker(-1);
      return;
    case "ArrowDown":
      event.preventDefault();
      switchToAdjacentTicker(1);
      return;
    case "ArrowLeft":
      event.preventDefault();
      scrubChartCrosshair(-1);
      return;
    case "ArrowRight":
      event.preventDefault();
      scrubChartCrosshair(1);
      return;
    case "[":
      event.preventDefault();
      cycleWatchlistCollection(-1);
      return;
    case "]":
      event.preventDefault();
      cycleWatchlistCollection(1);
      return;
  }

  // Anything else that's a single printable letter/digit falls through to
  // the search box, THS-style -- focus it and clear any leftover text from
  // a previous search first, but deliberately don't preventDefault() or
  // re-type the character ourselves: leaving the native keydown alone lets
  // the browser insert it into the now-focused input on its own.
  if (event.key.length === 1 && /[a-zA-Z0-9]/.test(event.key)) {
    const input = document.querySelector("[data-quote-search-input]");
    if (input && document.activeElement !== input) {
      input.value = "";
      input.focus();
    }
  }
});
