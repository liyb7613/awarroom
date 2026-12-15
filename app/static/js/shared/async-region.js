import { initializeDashboard } from "../main.js";

function asyncLoaderMarkup(title = "正在读取数据") {
  return `<div class="async-region-loader" role="status">
    <span class="loader-spinner" aria-hidden="true"></span>
    <b>${title}</b>
    <small>页面已经可以使用，数据完成后会自动显示</small>
  </div>`;
}

function waitForRegionSelectBlur(region) {
  return new Promise((resolve) => {
    const active = document.activeElement;
    if (!(active && active.tagName === "SELECT" && region.contains(active))) {
      resolve();
      return;
    }
    let done = false;
    const finish = () => {
      if (done) return;
      done = true;
      active.removeEventListener("blur", finish);
      resolve();
    };
    active.addEventListener("blur", finish, { once: true });
    setTimeout(finish, 4000); // safety net in case blur never fires
  });
}

// Same problem as waitForRegionSelectBlur, for the quote page's LayUI
// dropdowns (关键价位/画趋势线/价格范围 in the chart region, the sidebar's
// collection switcher in the watchlist region) — those aren't a native
// <select>, so the check above never catches them, and a silent reload
// landing while one is open used to yank its trigger out from under the
// panel: the panel is left open but orphaned (its trigger, and the <select>
// it was mirroring for the collection switcher, are gone), so picking
// anything from it after that silently does nothing. LayUI appends the
// open panel as a direct child of <body> (not near its trigger), so this
// doesn't need to know which region or which of the 4 triggers it belongs
// to — just that one exists somewhere — and it's a no-op on every other
// page, since LayUI is never loaded there and .layui-dropdown can't exist.
function waitForOpenLayuiDropdown() {
  return new Promise((resolve) => {
    if (!document.querySelector(".layui-dropdown")) {
      resolve();
      return;
    }
    let done = false;
    const finish = () => {
      if (done) return;
      done = true;
      observer.disconnect();
      resolve();
    };
    const observer = new MutationObserver(() => {
      if (!document.querySelector(".layui-dropdown")) finish();
    });
    observer.observe(document.body, { childList: true });
    setTimeout(finish, 4000); // safety net in case it's never closed
  });
}

export async function loadAsyncRegion(region, url, publicUrl = null, method = "GET", { silent = false } = {}) {
  if (!region) return;
  if (region.dataset.asyncLoading === "true") {
    // Don't just drop this call — a region can legitimately get asked to
    // reload twice in quick succession from two different triggers (e.g.
    // the watchlist sidebar's own page-load fetch still in flight when a
    // stock's own 刷新 button fires a reload for that same region a moment
    // later). Silently dropping the newer one used to mean the region
    // could end up stuck showing whatever the OLDER, now out-of-date
    // request returns — the exact "I refreshed this stock but its sidebar
    // card never updated" bug. Remember only the LATEST request and rerun
    // it the instant the in-flight one settles, so the region always ends
    // up reflecting the most recent thing it was actually asked to show.
    //
    // A caller that AWAITS this needs its promise to resolve only once
    // that actually happened (or once it's been superseded by a still-newer
    // request) — resolving immediately here used to let e.g.
    // switchQuoteTicker's own follow-up code (tab title, active highlight,
    // its own watchlist reload) run against a region that still shows the
    // PREVIOUS ticker, because "queued" doesn't mean "applied". Chaining a
    // promise through the eventual real call — or through whichever later
    // request bumps this one out of the queue — fixes that without
    // changing anything for the many fire-and-forget callers elsewhere
    // that never look at the return value at all.
    return new Promise((resolve) => {
      const superseded = region._asyncPendingReload;
      region._asyncPendingReload = { url, publicUrl, method, silent, resolve };
      if (superseded) superseded.resolve();
      // Whatever fetch is currently in flight for this region is now
      // guaranteed stale — the finally block below starts THIS (newer)
      // request the moment the in-flight one settles regardless — so there
      // is no reason to let a slow request (e.g. one stuck behind the
      // upstream quote provider's rate-limit backoff, which can run up to
      // 20s) keep running in the background for however long it has left.
      // Aborting makes the in-flight call fail (and settle) immediately
      // instead, so the region converges on the real, current answer right
      // away rather than however many seconds from now the abandoned
      // request happened to be scheduled to finish.
      if (region._asyncAbortController) region._asyncAbortController.abort();
    });
  }
  region.dataset.asyncLoading = "true";
  const abortController = new AbortController();
  region._asyncAbortController = abortController;
  // silent: refresh the region's content in the background with no loading
  // overlay/dimming — for updates so minor (a highlight, a price tick) that
  // interrupting the view for them would be more distracting than useful.
  if (!silent) {
    region.classList.add("is-loading");
    region.setAttribute("aria-busy", "true");
    if (!region.querySelector(".async-region-loader")) {
      region.insertAdjacentHTML("beforeend", asyncLoaderMarkup("正在更新数据"));
    }
  }
  try {
    const response = await fetch(url, {
      method,
      headers: {"X-Requested-With": "fetch"},
      signal: abortController.signal,
    });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const html = await response.text();
    // A silent reload is invisible by design — nothing dims or shows a
    // spinner — so if it lands its innerHTML replace while a native
    // <select> inside this region is mid-interaction (open dropdown,
    // about to be picked from), the browser yanks that element out from
    // under the open popup: it flashes shut, and the click has to be
    // repeated. Waiting for that control to actually lose focus first
    // costs nothing when nothing's focused (resolves immediately), and
    // costs at most one extra pick when something is.
    if (silent) {
      await waitForRegionSelectBlur(region);
      await waitForOpenLayuiDropdown();
    }
    // While we were fetching, a newer request for this SAME region may have
    // already queued itself (see the in-flight branch above) — meaning our
    // own result is stale before it's even applied. Painting it anyway used
    // to cause a visible flash: this (old) content lands, then the queued
    // (newer) reload immediately kicks off and replaces it again a moment
    // later — indistinguishable from "it refreshed twice" to whoever's
    // watching, and doubly confusing if THAT one is also slow. Stepping
    // aside here instead means the DOM only ever gets painted with whatever
    // was actually requested most recently, never an intermediate value.
    if (!region._asyncPendingReload) {
      region.innerHTML = html;
      if (method === "GET") region.dataset.asyncSrc = url;
      if (publicUrl) history.pushState({asyncRegion: region.id}, "", publicUrl);
      initializeDashboard();
    }
  } catch (_) {
    // Same reasoning as the success path above — a newer request already
    // queued means this failure is about to be superseded anyway, so don't
    // flash an error state for it.
    if (!silent && !region._asyncPendingReload) {
      region.innerHTML = `<section class="panel module-empty async-load-error">
        <b>数据加载没有完成</b>
        <span>请检查本地数据服务后重试，页面其他功能不受影响。</span>
        <button type="button" data-async-retry>重新加载</button>
      </section>`;
    }
  } finally {
    region.dataset.asyncLoading = "false";
    region.classList.remove("is-loading");
    region.removeAttribute("aria-busy");
    if (region._asyncAbortController === abortController) region._asyncAbortController = null;
    const pending = region._asyncPendingReload;
    if (pending) {
      region._asyncPendingReload = null;
      loadAsyncRegion(region, pending.url, pending.publicUrl, pending.method, { silent: pending.silent })
        .then(pending.resolve);
    }
  }
}

export function initializeAsyncRegions() {
  document.querySelectorAll("[data-async-src]").forEach((region) => {
    if (region.dataset.asyncInitialized === "true") return;
    region.dataset.asyncInitialized = "true";
    loadAsyncRegion(region, region.dataset.asyncSrc);
  });
}

document.addEventListener("click", (event) => {
  const retry = event.target.closest("[data-async-retry]");
  if (retry) {
    const region = retry.closest("[data-async-src]");
    if (region) loadAsyncRegion(region, region.dataset.asyncSrc);
    return;
  }
  const refresh = event.target.closest("[data-async-refresh]");
  if (refresh) {
    // data-async-target lets a refresh button live OUTSIDE the region it
    // refreshes (e.g. a page-level banner button for a region further down
    // the page) — falls back to the usual "nearest ancestor region" lookup
    // when the button is nested inside its region, same as before.
    const region = refresh.dataset.asyncTarget
      ? document.querySelector(refresh.dataset.asyncTarget)
      : refresh.closest("[data-async-src]");
    if (region) loadAsyncRegion(region, refresh.dataset.asyncUrl, null, "POST");
    return;
  }
  const link = event.target.closest("[data-async-nav]");
  if (!link) return;
  const region = link.closest("[data-async-src]");
  if (!region) return;
  event.preventDefault();
  loadAsyncRegion(region, link.dataset.asyncUrl, link.href);
});

document.addEventListener("submit", (event) => {
  const form = event.target.closest("[data-async-form]");
  if (!form) return;
  const region = form.closest("[data-async-src]");
  if (!region) return;
  event.preventDefault();
  const params = new URLSearchParams(new FormData(form));
  const dataUrl = `${form.dataset.asyncAction}?${params.toString()}`;
  const publicUrl = `${form.action}?${params.toString()}`;
  loadAsyncRegion(region, dataUrl, publicUrl);
});

// Selects marked data-submit-on-change jump on their own, so the form's
// "查看" button is only a no-JS fallback; this class lets CSS hide it.
document.documentElement.classList.add("js-submit-on-change");

document.addEventListener("change", (event) => {
  const select = event.target.closest("[data-submit-on-change]");
  if (select && select.form) select.form.requestSubmit();
});

window.addEventListener("popstate", () => {
  const mainlines = document.querySelector("#mainlines-content[data-async-src]");
  if (mainlines) {
    loadAsyncRegion(mainlines, `/market-mainlines/content${window.location.search}`);
    return;
  }
  const emotion = document.querySelector("#dashboard-body[data-async-src]");
  if (emotion) loadAsyncRegion(emotion, `/dashboard${window.location.search}`);
});
