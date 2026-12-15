// Split-button "导出图片 / 导出 PDF" dropdown shared by review_plan.html and
// statistics.html. Same technique as initializeQuoteActionMenu's split
// button (quote/watchlist.js) -- one physical element carries both the
// default action (the label) and the dropdown trigger (an arrow zone
// stretched across its own right edge) -- but simpler here: the main
// element is a real <a href> whose default click IS the default export
// (PNG), so there is no competing JS action handler to stopPropagation
// against on a label click. Arrow-zone clicks only need preventDefault to
// stop that same navigation before LayUI's own click listener (attached
// during dropdown.render, later in this same capture/bubble cycle) opens
// the menu instead.
//
// Dropdown items are real hidden <a href> elements (one per format) --
// picking one from the LayUI menu just calls that element's own native
// .click(), which the browser resolves as a normal navigation/download,
// identical to the existing plain-link behavior these replaced.
export function initializeExportMenu() {
  const wraps = document.querySelectorAll("[data-export-menu-tools]");
  wraps.forEach((wrap) => {
    const mainButton = wrap.querySelector("[data-export-menu-main]");
    if (!mainButton || wrap.dataset.exportMenuBound || typeof layui === "undefined" || !mainButton.id) return;
    const items = Array.from(wrap.querySelectorAll("[data-export-menu-item]"));
    if (!items.length) return;
    wrap.dataset.exportMenuBound = "true";
    const menuData = items.map((el, index) => {
      const label = el.dataset.exportMenuLabel || el.textContent.trim();
      const hint = el.dataset.exportMenuHint;
      const hintHtml = hint ? `<small class="export-menu-item-hint">${hint}</small>` : "";
      return { title: `<span class="export-menu-item">${label}${hintHtml}</span>`, id: String(index) };
    });
    const dropdownId = mainButton.id + "-menu";
    const arrowZone = mainButton.querySelector(".export-menu-arrow-zone");
    // Plain X-position compare (not element.closest()), same reason as
    // initializeQuoteActionMenu -- a click on the button's own border
    // pixels sits outside the arrow-zone child's own rect but is still
    // meant to open the dropdown, not trigger the default export.
    const isArrowZoneClick = (event) => arrowZone && event.clientX >= arrowZone.getBoundingClientRect().left;
    // LayUI's own click listener (attached below, during dropdown.render)
    // fires on ANY click anywhere on mainButton, not just the arrow zone --
    // for a label click, that listener still runs and blocks the anchor's
    // own default navigation before this capture-phase code below ever
    // gets a say. stopPropagation() on a label click keeps LayUI's
    // listener from firing at all, so the browser's normal <a href> action
    // proceeds untouched; an arrow-zone click instead needs its own
    // default (the same navigation) suppressed, while still letting the
    // event reach LayUI's listener so the dropdown actually opens.
    mainButton.addEventListener("click", (event) => {
      if (isArrowZoneClick(event)) {
        event.preventDefault();
        return;
      }
      event.stopPropagation();
    }, { capture: true });
    layui.use(function () {
      layui.dropdown.render({
        elem: "#" + mainButton.id,
        id: dropdownId,
        data: menuData,
        // LayUI HTML-escapes `title` by default -- opt this row back out
        // so the hint's <small> actually renders as markup.
        templet: function (item) { return item.title; },
        click: function (obj) { items[Number(obj.id)].click(); },
      });
    });
  });
}
