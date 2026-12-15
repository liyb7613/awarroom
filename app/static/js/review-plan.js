function setWatchlistEditor(card, open, reset = false) {
  if (!card) return;
  const view = card.querySelector("[data-watchlist-view]");
  const editor = card.querySelector("[data-watchlist-editor]");
  const toggle = card.querySelector("[data-watchlist-edit-toggle]");
  if (!view || !editor || !toggle) return;
  if (reset) editor.reset();
  view.hidden = open;
  editor.hidden = !open;
  toggle.setAttribute("aria-expanded", String(open));
  const label = toggle.querySelector("[data-watchlist-edit-label]");
  if (label) label.textContent = open ? "收起" : "编辑";
  card.classList.toggle("is-editing", open);
  if (open) editor.querySelector("input, select, textarea")?.focus({preventScroll: true});
}

function flash(el) {
  if (!el) return;
  el.classList.add("just-saved");
  el.addEventListener("animationend", () => el.classList.remove("just-saved"), {once: true});
}

document.body.addEventListener("htmx:afterSwap", (event) => {
  if (event.detail.target.matches?.(".stock-review-card")) {
    flash(event.detail.target.querySelector(":scope > summary"));
  }
});
document.body.addEventListener("htmx:oobAfterSwap", (event) => {
  if (event.detail.target.id === "trade-review-progress") flash(event.detail.target);
});
document.body.addEventListener("htmx:beforeRequest", (event) => {
  // Disabling the clicked submit button is only safe once htmx has
  // already captured the form's values for the request -- doing it
  // synchronously inside the button's own click handler can cancel the
  // submission entirely in some browsers, since the element looks
  // "disabled" by the time the browser runs the button's default
  // (submit) action.
  if (!event.target.matches?.(".stock-review-form")) return;
  const btn = document.activeElement;
  if (btn?.matches("button[type=submit]")) {
    btn.disabled = true;
    btn.textContent = btn.value === "completed" ? "提交中…" : "保存中…";
  }
});

document.addEventListener("click", (event) => {
  const lockedWrap = event.target.closest("[data-locked-wrap]");
  if (lockedWrap) {
    const note = lockedWrap.closest(".stock-review-form")?.querySelector("[data-lock-note]");
    if (note) {
      note.classList.remove("is-flashed");
      // restart the CSS animation even if it just played
      void note.offsetWidth;
      note.classList.add("is-flashed");
      note.scrollIntoView({behavior: "smooth", block: "nearest"});
    }
    return;
  }
  const watchlistCancel = event.target.closest("[data-watchlist-edit-cancel]");
  if (watchlistCancel) {
    setWatchlistEditor(watchlistCancel.closest(".watchlist-item"), false, true);
    return;
  }
  const watchlistEditToggle = event.target.closest("[data-watchlist-edit-toggle]");
  if (watchlistEditToggle) {
    const card = watchlistEditToggle.closest(".watchlist-item");
    const opening = card?.querySelector("[data-watchlist-editor]")?.hidden === true;
    document.querySelectorAll(".watchlist-item.is-editing").forEach((item) => {
      if (item !== card) setWatchlistEditor(item, false, true);
    });
    setWatchlistEditor(card, opening, !opening);
  }
});
