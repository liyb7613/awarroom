import { reloadQuoteWatchlist, refreshQuoteActionMenu } from "./watchlist.js";
import { loadAsyncRegion } from "../shared/async-region.js";

function openQuotePlanModal(button) {
  const modal = document.querySelector("[data-quote-plan-modal]");
  if (!modal) return;
  modal.dataset.candidateId = button.dataset.candidateId || "";
  const form = modal.querySelector("[data-quote-plan-modal-form]");
  form.querySelector("[data-quote-plan-modal-target-date]").value = button.dataset.targetDate || "";
  const stockLabel = modal.querySelector("[data-quote-plan-modal-stock]");
  if (stockLabel) stockLabel.textContent = `· ${button.dataset.stockName || ""} ${button.dataset.stockTicker || ""}`;
  form.querySelector('[name="rationale"]').value = button.dataset.defaultRationale || "";
  form.querySelector('[name="theme"]').value = "";
  form.querySelector('[name="trigger_condition"]').value = "";
  form.querySelector('[name="invalidation_condition"]').value = "";
  form.querySelector('[name="planned_action"]').selectedIndex = 0;
  const errorBox = modal.querySelector("[data-quote-plan-modal-error]");
  errorBox.hidden = true;
  errorBox.textContent = "";
  modal.hidden = false;
  form.querySelector('[name="trigger_condition"]')?.focus();
}

function closeQuotePlanModal() {
  const modal = document.querySelector("[data-quote-plan-modal]");
  if (!modal) return;
  modal.hidden = true;
  modal.dataset.candidateId = "";
}

export function initializeQuotePlanModal() {
  const modal = document.querySelector("[data-quote-plan-modal]");
  if (!modal || modal.dataset.modalBound) return;
  modal.dataset.modalBound = "true";
  const form = modal.querySelector("[data-quote-plan-modal-form]");
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const candidateId = modal.dataset.candidateId;
    if (!candidateId) return;
    const submitButton = form.querySelector('button[type="submit"]');
    const errorBox = modal.querySelector("[data-quote-plan-modal-error]");
    errorBox.hidden = true;
    submitButton.disabled = true;
    try {
      const body = new URLSearchParams(new FormData(form));
      const response = await fetch(`/quote/strategy-candidates/${candidateId}/plan`, { method: "POST", body });
      const payload = await response.json().catch(() => ({ ok: false }));
      if (!response.ok || !payload.ok) {
        errorBox.textContent = payload.error || "保存失败，请重试";
        errorBox.hidden = false;
        return;
      }
      closeQuotePlanModal();
      const chartRoot = document.querySelector("[data-stock-chart]");
      const activeTicker = chartRoot ? chartRoot.dataset.stockTicker : "";
      reloadQuoteWatchlist(`/quote/watchlist${activeTicker ? `?active=${activeTicker}` : ""}`);
    } catch (_) {
      errorBox.textContent = "网络异常，请重试";
      errorBox.hidden = false;
    } finally {
      submitButton.disabled = false;
    }
  });
}

function openQuoteTrackModal(button) {
  const modal = document.querySelector("[data-quote-track-modal]");
  if (!modal) return;
  modal.dataset.ticker = button.dataset.ticker || "";
  modal.dataset.stockName = button.dataset.stockName || "";
  const form = modal.querySelector("[data-quote-track-modal-form]");
  const stockLabel = modal.querySelector("[data-quote-track-modal-stock]");
  if (stockLabel) stockLabel.textContent = `· ${button.dataset.stockName || ""} ${button.dataset.ticker || ""}`;
  form.querySelector('[name="theme"]').value = "";
  form.querySelector('[name="start_reason"]').value = "";
  const errorBox = modal.querySelector("[data-quote-track-modal-error]");
  errorBox.hidden = true;
  errorBox.textContent = "";
  modal.hidden = false;
  form.querySelector('[name="start_reason"]')?.focus();
}

function closeQuoteTrackModal() {
  const modal = document.querySelector("[data-quote-track-modal]");
  if (!modal) return;
  modal.hidden = true;
  modal.dataset.ticker = "";
}

export function initializeQuoteTrackModal() {
  const modal = document.querySelector("[data-quote-track-modal]");
  if (!modal || modal.dataset.modalBound) return;
  modal.dataset.modalBound = "true";
  const form = modal.querySelector("[data-quote-track-modal-form]");
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const ticker = modal.dataset.ticker;
    if (!ticker) return;
    const submitButton = form.querySelector('button[type="submit"]');
    const errorBox = modal.querySelector("[data-quote-track-modal-error]");
    errorBox.hidden = true;
    submitButton.disabled = true;
    try {
      const body = new URLSearchParams(new FormData(form));
      const response = await fetch(`/quote/${ticker}/track`, { method: "POST", body });
      const payload = await response.json().catch(() => ({ ok: false }));
      if (!response.ok || !payload.ok) {
        errorBox.textContent = payload.error || "保存失败，请重试";
        errorBox.hidden = false;
        return;
      }
      closeQuoteTrackModal();
      setQuoteTrackButton(ticker, true);
      refreshQuoteStockDetails(ticker);
      reloadQuoteWatchlist(`/quote/watchlist?active=${ticker}`);
    } catch (_) {
      errorBox.textContent = "网络异常，请重试";
      errorBox.hidden = false;
    } finally {
      submitButton.disabled = false;
    }
  });
}

function openQuoteDailyPlanModal(button) {
  const modal = document.querySelector("[data-quote-daily-plan-modal]");
  if (!modal) return;
  modal.dataset.ticker = button.dataset.ticker || "";
  const form = modal.querySelector("[data-quote-daily-plan-modal-form]");
  const stockLabel = modal.querySelector("[data-quote-daily-plan-modal-stock]");
  if (stockLabel) stockLabel.textContent = `· ${button.dataset.stockName || ""} ${button.dataset.ticker || ""}`;
  const dateLabel = modal.querySelector("[data-quote-daily-plan-modal-date]");
  if (dateLabel) dateLabel.textContent = button.dataset.targetDate || "";
  form.querySelector('[name="theme"]').value = "";
  form.querySelector('[name="rationale"]').value = "";
  form.querySelector('[name="trigger_condition"]').value = "";
  form.querySelector('[name="invalidation_condition"]').value = "";
  form.querySelector('[name="planned_action"]').selectedIndex = 0;
  const errorBox = modal.querySelector("[data-quote-daily-plan-modal-error]");
  errorBox.hidden = true;
  errorBox.textContent = "";
  modal.hidden = false;
  form.querySelector('[name="theme"]')?.focus();
}

function closeQuoteDailyPlanModal() {
  const modal = document.querySelector("[data-quote-daily-plan-modal]");
  if (!modal) return;
  modal.hidden = true;
  modal.dataset.ticker = "";
}

// No form here (this modal is read-only), so unlike its siblings above it
// has no initializeQuoteXModal — nothing needs binding once at page load,
// only the open/close chrome wired into the delegated listeners below.
function openQuoteFinancialsModal(button) {
  const modal = document.querySelector("[data-quote-financials-modal]");
  const content = modal ? modal.querySelector("[data-quote-financials-content]") : null;
  if (!modal || !content) return;
  const ticker = button.dataset.ticker || "";
  const stockLabel = modal.querySelector("[data-quote-financials-modal-stock]");
  if (stockLabel) stockLabel.textContent = `· ${button.dataset.stockName || ""} ${ticker}`;
  modal.hidden = false;
  if (!ticker) return;
  // Reusing the same async-region loader as every other fetched panel on
  // this page — for free, it gets the loading spinner, the abort-stale-
  // request handling if the modal is reopened for a different ticker before
  // the first fetch lands, and a retry button on failure. Setting
  // dataset.asyncSrc up front (loadAsyncRegion itself only sets it AFTER a
  // successful load) is what makes that retry button work even if this very
  // first fetch is the one that fails.
  const url = `/quote/${ticker}/financials`;
  content.dataset.asyncSrc = url;
  loadAsyncRegion(content, url);
}

function closeQuoteFinancialsModal() {
  const modal = document.querySelector("[data-quote-financials-modal]");
  if (!modal) return;
  modal.hidden = true;
}

export function initializeQuoteDailyPlanModal() {
  const modal = document.querySelector("[data-quote-daily-plan-modal]");
  if (!modal || modal.dataset.modalBound) return;
  modal.dataset.modalBound = "true";
  const form = modal.querySelector("[data-quote-daily-plan-modal-form]");
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const ticker = modal.dataset.ticker;
    if (!ticker) return;
    const submitButton = form.querySelector('button[type="submit"]');
    const errorBox = modal.querySelector("[data-quote-daily-plan-modal-error]");
    errorBox.hidden = true;
    submitButton.disabled = true;
    try {
      const body = new URLSearchParams(new FormData(form));
      const response = await fetch(`/quote/${ticker}/plan`, { method: "POST", body });
      const payload = await response.json().catch(() => ({ ok: false }));
      if (!response.ok || !payload.ok) {
        errorBox.textContent = payload.error || "保存失败，请重试";
        errorBox.hidden = false;
        return;
      }
      closeQuoteDailyPlanModal();
      // Same reasoning as the track-modal's own plain DOM swap: reloading the
      // whole chart panel just to reflect this would reset its zoom/state,
      // and this only ever turns on from here (no "remove from plan" toggle
      // path on the quote page to keep in sync with).
      // 只找「加自选▾」下拉里的那个按钮：「个股」标签里也有同样 data 属性的按钮，排在前面，
      // 不限定范围会被 querySelector 先找到。「个股」标签由下面的 refreshQuoteStockDetails 整块刷新。
      const planButton = document.querySelector(`[data-quote-action-tools] [data-quote-daily-plan-open][data-ticker="${ticker}"]`);
      if (planButton) {
        // A real button now (not an inert span) so this newly-added item can
        // be opened straight into the plan-detail modal like a page-load
        // already-in-plan item can — same data-quote-plan-detail-open wiring
        // read by openQuotePlanDetailModal below, plus the JSON data tag it
        // reads the item fields from.
        const item = { item_id: payload.item_id, ticker, trade_date: payload.target_date, ...payload.item };
        const done = document.createElement("button");
        done.type = "button";
        done.className = "quote-track-toggle is-active";
        done.title = `查看 ${payload.target_date} 计划详情`;
        done.setAttribute("data-quote-plan-detail-open", "");
        done.setAttribute("data-ticker", ticker);
        done.setAttribute("data-stock-name", planButton.dataset.stockName || "");
        // Same data-quote-action-* attributes the server renders on this
        // exact element for an already-in-plan page load (see quote_panel.html)
        // — this element is what the collapsed action-menu dropdown reads
        // to build its own displayed rows (see buildQuoteActionMenuData in
        // watchlist.js), so without these the dropdown has no way to know
        // this swap happened at all and keeps showing the stale "当日计划"
        // entry until the next full page load.
        done.setAttribute("data-quote-action-item", "");
        done.setAttribute("data-quote-action-label", "已加入计划");
        done.setAttribute("data-quote-action-icon-class", "layui-icon-ok");
        done.innerHTML = `<span aria-hidden="true">✓</span><span>已加入计划</span>`;
        planButton.replaceWith(done);
        let dataTag = document.querySelector("[data-quote-plan-item]");
        if (!dataTag) {
          dataTag = document.createElement("script");
          dataTag.type = "application/json";
          dataTag.setAttribute("data-quote-plan-item", "");
          done.insertAdjacentElement("afterend", dataTag);
        }
        dataTag.textContent = JSON.stringify(item);
        refreshQuoteActionMenu();
      }
      refreshQuoteStockDetails(ticker);
      reloadQuoteWatchlist(`/quote/watchlist?active=${ticker}`);
    } catch (_) {
      errorBox.textContent = "网络异常，请重试";
      errorBox.hidden = false;
    } finally {
      submitButton.disabled = false;
    }
  });
}

function quotePlanDetailFallback(value) {
  return value && String(value).trim() ? value : "尚未填写";
}

function renderQuotePlanDetailView(modal, item) {
  modal.querySelector("[data-quote-plan-detail-theme]").textContent = quotePlanDetailFallback(item.theme);
  modal.querySelector("[data-quote-plan-detail-action]").textContent = quotePlanDetailFallback(item.planned_action);
  modal.querySelector("[data-quote-plan-detail-rationale]").textContent = quotePlanDetailFallback(item.rationale);
  modal.querySelector("[data-quote-plan-detail-trigger]").textContent = quotePlanDetailFallback(item.trigger_condition);
  modal.querySelector("[data-quote-plan-detail-invalidation]").textContent =
    quotePlanDetailFallback(item.invalidation_condition);
}

function openQuotePlanDetailModal(button) {
  const modal = document.querySelector("[data-quote-plan-detail-modal]");
  if (!modal) return;
  const ticker = button.dataset.ticker || "";
  modal.dataset.ticker = ticker;
  const dataTag = document.querySelector("[data-quote-plan-item]");
  let item = {};
  try {
    item = dataTag ? JSON.parse(dataTag.textContent) || {} : {};
  } catch (_) {
    item = {};
  }
  modal.dataset.item = JSON.stringify(item);
  const dateLabel = modal.querySelector("[data-quote-plan-detail-modal-date]");
  if (dateLabel) dateLabel.textContent = item.trade_date || "";
  const stockLabel = modal.querySelector("[data-quote-plan-detail-modal-stock]");
  if (stockLabel) stockLabel.textContent = `· ${button.dataset.stockName || ""} ${ticker}`;
  renderQuotePlanDetailView(modal, item);
  modal.querySelector("[data-quote-plan-detail-view]").hidden = false;
  modal.querySelector("[data-quote-plan-detail-form]").hidden = true;
  const errorBox = modal.querySelector("[data-quote-plan-detail-modal-error]");
  errorBox.hidden = true;
  errorBox.textContent = "";
  modal.hidden = false;
}

function closeQuotePlanDetailModal() {
  const modal = document.querySelector("[data-quote-plan-detail-modal]");
  if (!modal) return;
  modal.hidden = true;
  modal.dataset.ticker = "";
  modal.dataset.item = "";
}

function readQuotePlanDetailItem(modal) {
  try {
    return JSON.parse(modal.dataset.item || "{}") || {};
  } catch (_) {
    return {};
  }
}

function openQuotePlanDetailEditor(modal) {
  const item = readQuotePlanDetailItem(modal);
  const form = modal.querySelector("[data-quote-plan-detail-form]");
  form.querySelector('[name="theme"]').value = item.theme || "";
  form.querySelector('[name="rationale"]').value = item.rationale || "";
  form.querySelector('[name="trigger_condition"]').value = item.trigger_condition || "";
  form.querySelector('[name="invalidation_condition"]').value = item.invalidation_condition || "";
  const actionSelect = form.querySelector('[name="planned_action"]');
  actionSelect.value = item.planned_action || "";
  if (actionSelect.selectedIndex < 0) actionSelect.selectedIndex = 0;
  modal.querySelector("[data-quote-plan-detail-view]").hidden = true;
  form.hidden = false;
  form.querySelector('[name="theme"]')?.focus();
}

function closeQuotePlanDetailEditor(modal) {
  modal.querySelector("[data-quote-plan-detail-form]").hidden = true;
  modal.querySelector("[data-quote-plan-detail-view]").hidden = false;
}

export function initializeQuotePlanDetailModal() {
  const modal = document.querySelector("[data-quote-plan-detail-modal]");
  if (!modal || modal.dataset.modalBound) return;
  modal.dataset.modalBound = "true";
  const form = modal.querySelector("[data-quote-plan-detail-form]");
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const ticker = modal.dataset.ticker;
    const item = readQuotePlanDetailItem(modal);
    const itemId = item.item_id;
    if (!ticker || !itemId) return;
    const submitButton = form.querySelector('button[type="submit"]');
    const errorBox = modal.querySelector("[data-quote-plan-detail-modal-error]");
    errorBox.hidden = true;
    submitButton.disabled = true;
    try {
      const body = new URLSearchParams(new FormData(form));
      const response = await fetch(`/quote/${ticker}/plan/${itemId}`, { method: "POST", body });
      const payload = await response.json().catch(() => ({ ok: false }));
      if (!response.ok || !payload.ok) {
        errorBox.textContent = payload.error || "保存失败，请重试";
        errorBox.hidden = false;
        return;
      }
      const updatedItem = { ...item, ...payload.item };
      modal.dataset.item = JSON.stringify(updatedItem);
      // Keep the swapped-in page state in sync so reopening the modal later
      // (without a page reload) still shows what was just saved.
      const dataTag = document.querySelector("[data-quote-plan-item]");
      if (dataTag) dataTag.textContent = JSON.stringify(updatedItem);
      renderQuotePlanDetailView(modal, updatedItem);
      closeQuotePlanDetailEditor(modal);
      refreshQuoteStockDetails(ticker);
    } catch (_) {
      errorBox.textContent = "网络异常，请重试";
      errorBox.hidden = false;
    } finally {
      submitButton.disabled = false;
    }
  });
}

const QUOTE_THESIS_CHANGE_LABELS = {
  unchanged: "逻辑不变", strengthened: "逻辑加强", weakened: "逻辑减弱", invalidated: "逻辑失效",
};

function renderQuoteNotesHistory(notes) {
  const container = document.querySelector("[data-quote-notes-history]");
  if (!container) return;
  container.replaceChildren();
  if (!notes.length) {
    const empty = document.createElement("p");
    empty.className = "quote-research-history-empty";
    empty.textContent = "还没有关于这只股票的记录，写下第一条吧";
    container.appendChild(empty);
    return;
  }
  notes.forEach((item) => {
    const entry = document.createElement("article");
    // kind is "note" (手动记录), "status" (关注状态变更自动日志), or "trade"
    // (买入/卖出成交) — each gets its own badge color so a merged timeline of
    // all three still scans at a glance.
    entry.className = `quote-research-entry kind-${item.kind}${item.kind === "trade" ? ` side-${item.side}` : ""}`;
    const head = document.createElement("header");
    const time = document.createElement("time");
    // trade_date is which TRADING DAY this is attributed to, deliberately
    // allowed to lag behind the real calendar date (a weekend/pre-open note
    // still needs to file under the session it's actually about) --
    // created_at is the one honest "when did I actually write this"
    // timestamp. Gluing occurred_time straight onto trade_date whenever
    // they diverge would show a moment that never really happened (e.g.
    // "09-04 14:30" for a note actually written Saturday afternoon), same
    // bug already fixed for 个股跟踪's own timeline (stock_detail.html).
    const createdDate = item.created_at ? item.created_at.slice(0, 10) : "";
    if (createdDate && createdDate !== item.trade_date) {
      time.textContent = item.trade_date;
      const small = document.createElement("small");
      small.textContent = `记录于 ${item.created_at.slice(5, 16).replace("T", " ")}`;
      time.appendChild(small);
    } else {
      time.textContent = `${item.trade_date} ${item.occurred_time}`;
    }
    head.appendChild(time);
    const badge = document.createElement("span");
    badge.textContent = item.label;
    head.appendChild(badge);
    if (item.thesis_label) {
      const thesis = document.createElement("b");
      thesis.className = `quote-record-thesis thesis-${item.thesis_change}`;
      thesis.textContent = item.thesis_label;
      head.appendChild(thesis);
    }
    if (item.tags) {
      const tags = document.createElement("em");
      tags.className = "quote-record-tags";
      tags.textContent = item.tags;
      head.appendChild(tags);
    }
    entry.appendChild(head);
    const text = document.createElement("p");
    text.textContent = item.text;
    entry.appendChild(text);
    // The optional 补充判断 fields (and anything carried over from the old
    // 每日观察) read as two labelled lines under the text.
    [["下一步信号", item.next_signal, ""], ["风险", item.risk_note, " is-risk"]].forEach(([label, value, extra]) => {
      if (!value) return;
      const line = document.createElement("small");
      line.className = `quote-record-extra${extra}`;
      line.textContent = `${label}：${value}`;
      entry.appendChild(line);
    });
    container.appendChild(entry);
  });
}

function updateQuoteNotesButtonCount(button, count) {
  if (!button) return;
  const text = count > 0 ? `记录 · ${count}` : "记录";
  const label = button.querySelector("span");
  if (label) label.textContent = text;
  // This button lives inside the collapsed "更多操作" dropdown (see
  // quote_panel.html), so its own <span> is never what the user actually
  // sees -- buildQuoteActionMenuData (watchlist.js) builds the visible menu
  // row from data-quote-action-label instead, read fresh only when the
  // dropdown's data gets reloaded. Updating the span alone (as this used to
  // do) left the dropdown showing the stale pre-save count until a full
  // page reload; the caller still has to call refreshQuoteActionMenu()
  // after this for the fix to actually reach the screen.
  button.setAttribute("data-quote-action-label", text);
}


function openQuoteNotesModal(button) {
  const modal = document.querySelector("[data-quote-notes-modal]");
  if (!modal) return;
  const ticker = button.dataset.ticker || "";
  modal.dataset.ticker = ticker;
  const form = modal.querySelector("[data-quote-notes-modal-form]");
  const stockLabel = modal.querySelector("[data-quote-notes-modal-stock]");
  if (stockLabel) stockLabel.textContent = `· ${button.dataset.stockName || ""} ${ticker}`;
  form.reset();
  const judgment = form.querySelector("[data-quote-record-judgment]");
  if (judgment) judgment.open = false;
  const errorBox = modal.querySelector("[data-quote-notes-modal-error]");
  errorBox.hidden = true;
  errorBox.textContent = "";
  let notes = [];
  try {
    notes = JSON.parse(document.querySelector("[data-quote-ticker-notes]")?.textContent || "[]");
  } catch (_) { notes = []; }
  renderQuoteNotesHistory(notes);
  modal.hidden = false;
  form.querySelector('[name="content"]')?.focus();
}

function closeQuoteNotesModal() {
  const modal = document.querySelector("[data-quote-notes-modal]");
  if (!modal) return;
  modal.hidden = true;
  modal.dataset.ticker = "";
}

export function initializeQuoteNotesModal() {
  const modal = document.querySelector("[data-quote-notes-modal]");
  if (!modal || modal.dataset.modalBound) return;
  modal.dataset.modalBound = "true";
  const form = modal.querySelector("[data-quote-notes-modal-form]");
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const ticker = modal.dataset.ticker;
    if (!ticker) return;
    const submitButton = form.querySelector('button[type="submit"]');
    const errorBox = modal.querySelector("[data-quote-notes-modal-error]");
    errorBox.hidden = true;
    submitButton.disabled = true;
    try {
      const body = new URLSearchParams(new FormData(form));
      const response = await fetch(`/quote/${ticker}/notes`, { method: "POST", body });
      const payload = await response.json().catch(() => ({ ok: false }));
      if (!response.ok || !payload.ok) {
        errorBox.textContent = payload.error || "保存失败，请重试";
        errorBox.hidden = false;
        return;
      }
      // The server already returns the freshly persisted full timeline, so
      // the embedded data island (and the trigger button's own count) can
      // just be replaced outright instead of guessing how to merge the new
      // row in client-side. manual_count (not entries.length) drives the
      // button, since that count is specifically "notes you wrote", not
      // trades or status changes mixed into the same timeline.
      const dataNode = document.querySelector("[data-quote-ticker-notes]");
      if (dataNode) dataNode.textContent = JSON.stringify(payload.notes?.entries || []);
      const triggerButton = document.querySelector(`[data-quote-action-tools] [data-quote-notes-open][data-ticker="${ticker}"]`);
      updateQuoteNotesButtonCount(triggerButton, payload.notes?.manual_count || 0);
      refreshQuoteActionMenu();
      closeQuoteNotesModal();
      refreshQuoteStockDetails(ticker);
    } catch (_) {
      errorBox.textContent = "网络异常，请重试";
      errorBox.hidden = false;
    } finally {
      submitButton.disabled = false;
    }
  });
}


// 「个股」标签（持仓/跟踪/计划/最近记录）和底部「记录与计划」是服务器渲染的；
// 加跟踪、停止跟踪、加计划、改计划、写记录保存成功后，重新取一次这只股票的面板，
// 只换这两块（和「记录与计划」标签上的条数），K 线图不动，缩放和画线都保持。
async function refreshQuoteStockDetails(ticker) {
  if (!ticker) return;
  try {
    const response = await fetch(`/quote/${ticker}/panel`, { headers: { "X-Requested-With": "fetch" } });
    if (!response.ok) return;
    const html = await response.text();
    // 请求回来之前已经换了别的股票：什么都不动
    if (document.querySelector("[data-stock-chart]")?.dataset.stockTicker !== ticker) return;
    const fresh = new DOMParser().parseFromString(html, "text/html");
    const details = document.querySelector("[data-quote-stock-details]");
    const freshDetails = fresh.querySelector("[data-quote-stock-details]");
    if (details && freshDetails) details.replaceWith(freshDetails);
    const journal = document.querySelector('[data-quote-bottom-pane="journal"]');
    const freshJournal = fresh.querySelector('[data-quote-bottom-pane="journal"]');
    if (journal && freshJournal) {
      freshJournal.hidden = journal.hidden; // 展开/收起由 bottom-panel.js 管，保持原样
      journal.replaceWith(freshJournal);
    }
    const journalTab = document.querySelector('[data-quote-bottom-tab="journal"]');
    const freshJournalTab = fresh.querySelector('[data-quote-bottom-tab="journal"]');
    if (journalTab && freshJournalTab) journalTab.innerHTML = freshJournalTab.innerHTML;
  } catch (_) {
    // 刷新失败不影响已经保存的数据，换股票或刷新页面后照样显示正确
  }
}

// 加入跟踪 / 停止跟踪 is one hidden menu button that flips between the two
// (see quote_panel.html); flipped in place after either succeeds rather
// than reloading the chart panel, which would reset its zoom.
function setQuoteTrackButton(ticker, tracked) {
  const button = document.querySelector(
    `[data-quote-action-tools] [data-ticker="${ticker}"][data-quote-track-open], [data-quote-action-tools] [data-ticker="${ticker}"][data-quote-untrack-open]`,
  );
  if (!button) return;
  const label = tracked ? "停止跟踪" : "加入跟踪";
  button.toggleAttribute("data-quote-track-open", !tracked);
  button.toggleAttribute("data-quote-untrack-open", tracked);
  button.setAttribute("data-quote-action-label", label);
  button.setAttribute("data-quote-action-icon-class", tracked ? "layui-icon-close" : "layui-icon-add-1");
  const span = button.querySelector("span");
  if (span) span.textContent = label;
  refreshQuoteActionMenu();
}

function openQuoteUntrackModal(button) {
  const modal = document.querySelector("[data-quote-untrack-modal]");
  if (!modal) return;
  const ticker = button.dataset.ticker || "";
  modal.dataset.ticker = ticker;
  const form = modal.querySelector("[data-quote-untrack-modal-form]");
  form.reset();
  modal.querySelectorAll("[data-untrack-reason]").forEach((chip) => chip.classList.remove("is-active"));
  const stockLabel = modal.querySelector("[data-quote-untrack-modal-stock]");
  if (stockLabel) stockLabel.textContent = `· ${button.dataset.stockName || ""} ${ticker}`;
  const errorBox = modal.querySelector("[data-quote-untrack-modal-error]");
  errorBox.hidden = true;
  errorBox.textContent = "";
  modal.hidden = false;
  form.querySelector('[name="reason"]')?.focus();
}

function closeQuoteUntrackModal() {
  const modal = document.querySelector("[data-quote-untrack-modal]");
  if (!modal) return;
  modal.hidden = true;
  modal.dataset.ticker = "";
}

export function initializeQuoteUntrackModal() {
  const modal = document.querySelector("[data-quote-untrack-modal]");
  if (!modal || modal.dataset.modalBound) return;
  modal.dataset.modalBound = "true";
  const form = modal.querySelector("[data-quote-untrack-modal-form]");
  const reasonField = form.querySelector('[name="reason"]');
  // A chip fills the reason with its text (replacing whatever another chip
  // put there); anything typed after it is kept as the user wrote it.
  modal.querySelectorAll("[data-untrack-reason]").forEach((chip) => {
    chip.addEventListener("click", () => {
      modal.querySelectorAll("[data-untrack-reason]").forEach((other) => other.classList.toggle("is-active", other === chip));
      reasonField.value = chip.dataset.untrackReason;
      reasonField.focus();
      reasonField.setSelectionRange(reasonField.value.length, reasonField.value.length);
    });
  });
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const ticker = modal.dataset.ticker;
    if (!ticker) return;
    const submitButton = form.querySelector('button[type="submit"]');
    const errorBox = modal.querySelector("[data-quote-untrack-modal-error]");
    errorBox.hidden = true;
    submitButton.disabled = true;
    try {
      const body = new URLSearchParams(new FormData(form));
      const response = await fetch(`/quote/${ticker}/untrack`, { method: "POST", body });
      const payload = await response.json().catch(() => ({ ok: false }));
      if (!response.ok || !payload.ok) {
        errorBox.textContent = payload.error || "保存失败，请重试";
        errorBox.hidden = false;
        return;
      }
      closeQuoteUntrackModal();
      setQuoteTrackButton(ticker, false);
      refreshQuoteStockDetails(ticker);
      const activeTicker = document.querySelector("[data-quote-favorite-toggle]")?.dataset.ticker || ticker;
      reloadQuoteWatchlist(`/quote/watchlist?active=${activeTicker}`);
    } catch (_) {
      errorBox.textContent = "网络异常，请重试";
      errorBox.hidden = false;
    } finally {
      submitButton.disabled = false;
    }
  });
}


document.addEventListener("click", (event) => {
  const planOpen = event.target.closest("[data-quote-plan-open]");
  if (planOpen) {
    openQuotePlanModal(planOpen);
    return;
  }
  const planClose = event.target.closest("[data-quote-plan-modal-close]");
  if (planClose) {
    closeQuotePlanModal();
    return;
  }
  const planBackdrop = event.target.closest("[data-quote-plan-modal]");
  if (planBackdrop && event.target === planBackdrop) {
    closeQuotePlanModal();
    return;
  }
  const trackOpen = event.target.closest("[data-quote-track-open]");
  if (trackOpen) {
    openQuoteTrackModal(trackOpen);
    return;
  }
  const trackClose = event.target.closest("[data-quote-track-modal-close]");
  if (trackClose) {
    closeQuoteTrackModal();
    return;
  }
  const trackBackdrop = event.target.closest("[data-quote-track-modal]");
  if (trackBackdrop && event.target === trackBackdrop) {
    closeQuoteTrackModal();
    return;
  }
  const untrackOpen = event.target.closest("[data-quote-untrack-open]");
  if (untrackOpen) {
    event.preventDefault();
    event.stopPropagation();
    openQuoteUntrackModal(untrackOpen);
    return;
  }
  const untrackClose = event.target.closest("[data-quote-untrack-modal-close]");
  if (untrackClose) {
    closeQuoteUntrackModal();
    return;
  }
  const untrackBackdrop = event.target.closest("[data-quote-untrack-modal]");
  if (untrackBackdrop && event.target === untrackBackdrop) {
    closeQuoteUntrackModal();
    return;
  }
  const notesOpen = event.target.closest("[data-quote-notes-open]");
  if (notesOpen) {
    openQuoteNotesModal(notesOpen);
    return;
  }
  const notesClose = event.target.closest("[data-quote-notes-modal-close]");
  if (notesClose) {
    closeQuoteNotesModal();
    return;
  }
  const notesBackdrop = event.target.closest("[data-quote-notes-modal]");
  if (notesBackdrop && event.target === notesBackdrop) {
    closeQuoteNotesModal();
    return;
  }
  const dailyPlanOpen = event.target.closest("[data-quote-daily-plan-open]");
  if (dailyPlanOpen) {
    openQuoteDailyPlanModal(dailyPlanOpen);
    return;
  }
  const dailyPlanClose = event.target.closest("[data-quote-daily-plan-modal-close]");
  if (dailyPlanClose) {
    closeQuoteDailyPlanModal();
    return;
  }
  const dailyPlanBackdrop = event.target.closest("[data-quote-daily-plan-modal]");
  if (dailyPlanBackdrop && event.target === dailyPlanBackdrop) {
    closeQuoteDailyPlanModal();
    return;
  }
  const financialsOpen = event.target.closest("[data-quote-financials-open]");
  if (financialsOpen) {
    openQuoteFinancialsModal(financialsOpen);
    return;
  }
  const financialsClose = event.target.closest("[data-quote-financials-modal-close]");
  if (financialsClose) {
    closeQuoteFinancialsModal();
    return;
  }
  const financialsBackdrop = event.target.closest("[data-quote-financials-modal]");
  if (financialsBackdrop && event.target === financialsBackdrop) {
    closeQuoteFinancialsModal();
    return;
  }
  const planDetailOpen = event.target.closest("[data-quote-plan-detail-open]");
  if (planDetailOpen) {
    openQuotePlanDetailModal(planDetailOpen);
    return;
  }
  const planDetailClose = event.target.closest("[data-quote-plan-detail-modal-close]");
  if (planDetailClose) {
    closeQuotePlanDetailModal();
    return;
  }
  const planDetailEditToggle = event.target.closest("[data-quote-plan-detail-edit-toggle]");
  if (planDetailEditToggle) {
    openQuotePlanDetailEditor(planDetailEditToggle.closest("[data-quote-plan-detail-modal]"));
    return;
  }
  const planDetailEditCancel = event.target.closest("[data-quote-plan-detail-edit-cancel]");
  if (planDetailEditCancel) {
    closeQuotePlanDetailEditor(planDetailEditCancel.closest("[data-quote-plan-detail-modal]"));
    return;
  }
  const planDetailBackdrop = event.target.closest("[data-quote-plan-detail-modal]");
  if (planDetailBackdrop && event.target === planDetailBackdrop) {
    closeQuotePlanDetailModal();
  }
});

document.addEventListener("keydown", (event) => {
  if (event.key !== "Escape") return;
  const modal = document.querySelector("[data-quote-plan-modal]");
  if (modal && !modal.hidden) closeQuotePlanModal();
  const trackModal = document.querySelector("[data-quote-track-modal]");
  if (trackModal && !trackModal.hidden) closeQuoteTrackModal();
  const untrackModal = document.querySelector("[data-quote-untrack-modal]");
  if (untrackModal && !untrackModal.hidden) closeQuoteUntrackModal();
  const notesModal = document.querySelector("[data-quote-notes-modal]");
  if (notesModal && !notesModal.hidden) closeQuoteNotesModal();
  const dailyPlanModal = document.querySelector("[data-quote-daily-plan-modal]");
  if (dailyPlanModal && !dailyPlanModal.hidden) closeQuoteDailyPlanModal();
  const financialsModal = document.querySelector("[data-quote-financials-modal]");
  if (financialsModal && !financialsModal.hidden) closeQuoteFinancialsModal();
  const planDetailModal = document.querySelector("[data-quote-plan-detail-modal]");
  if (planDetailModal && !planDetailModal.hidden) closeQuotePlanDetailModal();
});
