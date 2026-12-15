// 未完成事项 strip (今日总览 / 交易日档案): ‹ › page through the cards a
// screen at a time, with an "n / total" page readout. The strip itself is a
// hidden-scrollbar scroll-snap row (see app.css), so swipes and trackpads
// keep working and this only adds the buttons. The controls stay hidden
// when every card already fits.
function update(carousel) {
  const viewport = carousel.querySelector("[data-backlog-viewport]");
  const nav = carousel.querySelector("[data-backlog-nav]");
  if (!viewport || !nav) return;
  const width = viewport.clientWidth;
  const overflow = width > 0 && viewport.scrollWidth - width > 1;
  nav.hidden = !overflow;
  if (!overflow) return;
  const pages = Math.ceil(viewport.scrollWidth / width - 0.01);
  const atEnd = viewport.scrollLeft + width >= viewport.scrollWidth - 2;
  const page = atEnd ? pages : Math.min(pages, Math.round(viewport.scrollLeft / width) + 1);
  nav.querySelector("[data-backlog-page]").textContent = `${page} / ${pages}`;
  nav.querySelector("[data-backlog-prev]").disabled = viewport.scrollLeft <= 1;
  nav.querySelector("[data-backlog-next]").disabled = atEnd;
}

export function initializeWorkBacklogCarousels() {
  bindDismiss();
  document.querySelectorAll("[data-backlog-carousel]").forEach((carousel) => {
    if (carousel.dataset.backlogBound) {
      update(carousel);
      return;
    }
    carousel.dataset.backlogBound = "true";
    const viewport = carousel.querySelector("[data-backlog-viewport]");
    if (!viewport) return;
    // Steps from the page last asked for, not from scrollLeft: a second
    // click while the first smooth scroll is still moving would otherwise
    // round back onto the page it's leaving. Smooth vs instant comes from
    // the CSS (scroll-behavior, off under reduced motion).
    let target = null;
    const step = (direction) => {
      const width = viewport.clientWidth;
      if (!width) return;
      const lastPage = Math.ceil(viewport.scrollWidth / width - 0.01) - 1;
      const current = target ?? Math.round(viewport.scrollLeft / width);
      target = Math.max(0, Math.min(lastPage, current + direction));
      viewport.scrollTo({ left: target * width });
    };
    let settle = 0;
    viewport.addEventListener("scroll", () => {
      clearTimeout(settle);
      settle = setTimeout(() => { target = null; }, 200);
    }, { passive: true });
    carousel.querySelector("[data-backlog-prev]")?.addEventListener("click", () => step(-1));
    carousel.querySelector("[data-backlog-next]")?.addEventListener("click", () => step(1));
    let frame = 0;
    viewport.addEventListener("scroll", () => {
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(() => update(carousel));
    }, { passive: true });
    if (typeof ResizeObserver !== "undefined") new ResizeObserver(() => update(carousel)).observe(viewport);
    update(carousel);
  });
}

// Closing reminders: × on a card, or 全部忽略 (second click confirms).
// Delegated from document so htmx-swapped strips need no rebinding.
async function dismiss(carousel, keys) {
  const body = new URLSearchParams({ form_token: carousel.dataset.formToken || "", keys: keys.join(",") });
  const response = await fetch("/work-items/dismiss", { method: "POST", body });
  const payload = await response.json().catch(() => ({ ok: false }));
  if (!response.ok || !payload.ok) throw new Error(payload.error || "关闭失败，请重试");
  keys.forEach((key) => carousel.querySelector(`[data-backlog-key="${CSS.escape(key)}"]`)?.remove());
  const left = carousel.querySelectorAll("[data-backlog-key]").length;
  if (!left) {
    carousel.remove();
    return;
  }
  const count = carousel.querySelector("[data-backlog-count]");
  if (count) count.textContent = String(left);
  update(carousel);
}

let dismissBound = false;
function bindDismiss() {
  if (dismissBound) return;
  dismissBound = true;
  document.addEventListener("click", async (event) => {
    const one = event.target.closest("[data-backlog-dismiss]");
    const all = event.target.closest("[data-backlog-dismiss-all]");
    if (!one && !all) return;
    const carousel = event.target.closest("[data-backlog-carousel]");
    if (!carousel) return;
    event.preventDefault();
    if (one) {
      one.disabled = true;
      try {
        await dismiss(carousel, [one.closest("[data-backlog-key]").dataset.backlogKey]);
      } catch (error) {
        one.disabled = false;
        window.alert(error.message);
      }
      return;
    }
    const keys = Array.from(carousel.querySelectorAll("[data-backlog-key]"), (item) => item.dataset.backlogKey);
    if (!all.classList.contains("is-confirming")) {
      all.classList.add("is-confirming");
      all.textContent = `确认忽略 ${keys.length} 项？`;
      clearTimeout(all._resetTimer);
      all._resetTimer = setTimeout(() => {
        all.classList.remove("is-confirming");
        all.textContent = "全部忽略";
      }, 4000);
      return;
    }
    clearTimeout(all._resetTimer);
    all.disabled = true;
    try {
      await dismiss(carousel, keys);
    } catch (error) {
      all.disabled = false;
      all.classList.remove("is-confirming");
      all.textContent = "全部忽略";
      window.alert(error.message);
    }
  });
}
