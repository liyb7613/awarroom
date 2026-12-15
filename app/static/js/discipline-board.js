// 今日总览: once the page header has scrolled off the top, a slim bar stays
// pinned there with the time, the phase and 刷新 (plus, during the trading
// phases, the discipline headline and a button opening every rule in a
// dialog). The bar sits in a zero-height sticky anchor, so showing it
// doesn't move the page.
let dialogBound = false;

export function initializeDisciplineBoard() {
  const anchor = document.querySelector("[data-page-sticky]");
  const header = document.querySelector(".today-topbar");
  if (anchor && header && !anchor.dataset.bound && typeof IntersectionObserver !== "undefined") {
    anchor.dataset.bound = "true";
    const bar = anchor.querySelector(".page-sticky-bar");
    new IntersectionObserver(([entry]) => {
      bar.hidden = entry.isIntersecting || entry.boundingClientRect.top > 0;
    }).observe(header);
  }
  if (dialogBound) return;
  dialogBound = true;
  document.addEventListener("click", (event) => {
    const dialog = document.querySelector("[data-discipline-dialog]");
    if (!dialog) return;
    if (event.target.closest("[data-discipline-dialog-open]")) {
      dialog.showModal();
    } else if (event.target.closest("[data-discipline-dialog-close]") || event.target === dialog) {
      dialog.close();
    }
  });
}
