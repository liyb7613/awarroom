// 专业看盘的「指标」菜单（搜索、分组、收藏、最近使用）和指标参数设置窗口。
// 两个弹窗都按需创建、挂在 body 上，沿用看盘页已有的 .quote-modal 弹窗样式。
import {
  getIndicators, setIndicators, addIndicator, updateIndicator,
  getFavoriteIndicators, toggleFavoriteIndicator, getRecentIndicators, pushRecentIndicator,
  getMacdParams, setMacdParams,
} from "./indicator-store.js";
import { getMacdEnabled, setMacdEnabled } from "./macd-settings.js";
import { listIndicatorsForMenu, getIndicatorDef, indicatorDefaults, localName } from "./indicator-renderer.js";
import { GROUP_ORDER, localInputLabel, localSourceLabel, localOptionLabel, SOURCE_OPTIONS } from "./indicator-i18n.js";
import { savedAnchor, withAnchor, unixToDate, dateToUnix } from "./indicator-anchors.js";

const make = (tag, className, text) => {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
};

function openModal({ title, className, onClose }) {
  const backdrop = make("div", "quote-modal-backdrop indicator-modal-backdrop");
  const modal = make("div", `quote-modal ${className || ""}`);
  modal.setAttribute("role", "dialog");
  modal.setAttribute("aria-modal", "true");
  const header = make("header");
  const heading = make("h3", "", title);
  const close = make("button", "quote-modal-close", "×");
  close.type = "button";
  close.setAttribute("aria-label", "关闭");
  header.append(heading, close);
  const body = make("div", "indicator-modal-body");
  modal.append(header, body);
  backdrop.append(modal);
  document.body.append(backdrop);
  const dismiss = () => {
    backdrop.remove();
    document.removeEventListener("keydown", onKey, true);
    if (onClose) onClose();
  };
  const onKey = (event) => {
    if (event.key === "Escape") { event.preventDefault(); event.stopPropagation(); dismiss(); }
  };
  document.addEventListener("keydown", onKey, true);
  close.addEventListener("click", dismiss);
  backdrop.addEventListener("mousedown", (event) => { if (event.target === backdrop) dismiss(); });
  return { body, heading, dismiss, modal };
}

function syncMacdToolbar(root, enabled) {
  const panel = root.closest(".stock-history-panel") || root.parentElement;
  (panel ? panel.querySelectorAll("[data-stock-macd]") : []).forEach((button) => {
    button.classList.toggle("active", enabled);
    button.setAttribute("aria-pressed", String(enabled));
  });
}

// ---------- 指标菜单 ----------
export function openIndicatorMenu({ root, redraw }) {
  const all = listIndicatorsForMenu();
  const { body, dismiss } = openModal({ title: "指标", className: "indicator-menu-modal" });
  const search = make("input", "indicator-menu-search");
  search.type = "search";
  search.placeholder = "搜索指标：名称或缩写，例如 KDJ、布林、均线";
  search.setAttribute("aria-label", "搜索指标");
  const layout = make("div", "indicator-menu-layout");
  const tabs = make("nav", "indicator-menu-tabs");
  const list = make("div", "indicator-menu-list");
  list.setAttribute("role", "list");
  const status = make("p", "indicator-menu-status");
  status.setAttribute("aria-live", "polite");
  layout.append(tabs, list);
  body.append(search, layout, status);

  let activeTab = getFavoriteIndicators().length ? "收藏" : "A股常用";
  const tabNames = ["收藏", "最近", ...GROUP_ORDER.filter((group) => all.some((item) => item.group === group))];

  const addedCount = (id) => {
    if (id === "cn_macd") return getMacdEnabled() ? 1 : 0;
    return getIndicators().filter((item) => item.id === id).length;
  };

  // 点一行 = 开/关：没加过就加上，加过了就把这个指标（所有份）都移除，避免误点重复添加。
  // 真想用不同参数同时开两份，点已添加那一行末尾的「＋再加一个」。
  const add = (item) => {
    let uid = null;
    if (item.id === "cn_macd") {
      setMacdEnabled(true);
      syncMacdToolbar(root, true);
    } else {
      uid = addIndicator(item.id);
    }
    pushRecentIndicator(item.id);
    redraw();
    // 需要起点的指标（锚定 VWAP）：关掉菜单，直接进入"在 K 线上点一下选起点"
    const def = getIndicatorDef(item.id);
    if (uid && (def?.inputs || []).some((input) => input.type === "time") && typeof root._startAnchorPick === "function") {
      dismiss();
      requestAnimationFrame(() => root._startAnchorPick(uid, def));
      return;
    }
    status.textContent = `已添加：${item.name}`;
    renderList();
  };
  const remove = (item) => {
    if (item.id === "cn_macd") {
      setMacdEnabled(false);
      syncMacdToolbar(root, false);
    } else {
      setIndicators(getIndicators().filter((spec) => spec.id !== item.id));
    }
    redraw();
    status.textContent = `已移除：${item.name}`;
    renderList();
  };

  const renderTabs = () => {
    tabs.replaceChildren(...tabNames.map((name) => {
      const button = make("button", `indicator-menu-tab${name === activeTab && !search.value.trim() ? " is-active" : ""}`, name);
      button.type = "button";
      button.addEventListener("click", () => { activeTab = name; search.value = ""; renderTabs(); renderList(); });
      return button;
    }));
  };

  const renderList = () => {
    const query = search.value.trim().toLowerCase();
    let items;
    if (query) {
      items = all.filter((item) => `${item.name} ${item.short} ${item.id}`.toLowerCase().includes(query));
    } else if (activeTab === "收藏") {
      const favorites = getFavoriteIndicators();
      items = favorites.map((id) => all.find((item) => item.id === id)).filter(Boolean);
    } else if (activeTab === "最近") {
      items = getRecentIndicators().map((id) => all.find((item) => item.id === id)).filter(Boolean);
    } else {
      items = all.filter((item) => item.group === activeTab);
    }
    const favorites = new Set(getFavoriteIndicators());
    if (!items.length) {
      const empty = make("p", "indicator-menu-empty",
        query ? "没有找到匹配的指标" : activeTab === "收藏" ? "还没有收藏。点指标右边的 ☆ 收藏常用的。" : "还没有用过的指标");
      list.replaceChildren(empty);
      return;
    }
    list.replaceChildren(...items.map((item) => {
      const row = make("div", "indicator-menu-row");
      row.setAttribute("role", "listitem");
      const count = addedCount(item.id);
      const main = make("button", `indicator-menu-add${count ? " is-added" : ""}`);
      main.type = "button";
      main.setAttribute("aria-pressed", String(count > 0));
      main.title = count
        ? `再点一下从图上移除 ${item.name}${count > 1 ? `（共 ${count} 个）` : ""}`
        : `添加 ${item.name}${item.overlay ? "（叠加在主图上）" : "（新开一个副图）"}`;
      main.append(make("span", "indicator-menu-name", item.name), make("span", "indicator-menu-short", item.short));
      main.append(make("span", "indicator-menu-where", item.overlay ? "主图" : "副图"));
      if (count) main.append(make("span", "indicator-menu-added", count > 1 ? `✓ 已添加 ×${count}` : "✓ 已添加"));
      main.addEventListener("click", () => (count ? remove(item) : add(item)));
      const star = make("button", `indicator-menu-star${favorites.has(item.id) ? " is-active" : ""}`, favorites.has(item.id) ? "★" : "☆");
      star.type = "button";
      star.title = favorites.has(item.id) ? "取消收藏" : "收藏";
      star.setAttribute("aria-label", `${star.title} ${item.name}`);
      star.addEventListener("click", () => { toggleFavoriteIndicator(item.id); renderList(); });
      row.append(main);
      if (count && item.id !== "cn_macd") {
        const again = make("button", "indicator-menu-again", "＋再加一个");
        again.type = "button";
        again.title = `再加一个 ${item.name}（可以设成不同参数同时看）`;
        again.addEventListener("click", () => add(item));
        row.append(again);
      }
      row.append(star);
      return row;
    }));
  };

  search.addEventListener("input", () => { renderTabs(); renderList(); });
  // 回车：添加第一个搜索结果（已经加过的不会因为回车被移除）。
  search.addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      const first = list.querySelector(".indicator-menu-add:not(.is-added)");
      if (first) first.click();
    }
  });
  renderTabs();
  renderList();
  requestAnimationFrame(() => search.focus());
  return dismiss;
}

// ---------- 参数设置窗口 ----------
// spec: { uid, id, params, builtin }。MACD（工具栏开关那个）的参数单独存。
export function openIndicatorSettings({ spec, redraw, ticker = "", pickAnchor = null }) {
  const def = getIndicatorDef(spec.id);
  if (!def) return;
  const defaults = indicatorDefaults(def);
  const current = { ...defaults, ...(spec.builtin === "macd" ? getMacdParams() : spec.params || {}) };
  const { body, dismiss } = openModal({ title: `${localName(def)} · 参数`, className: "indicator-settings-modal" });
  const form = make("form", "indicator-settings-form");
  const fields = [];
  (def.inputs || []).forEach((input) => {
    const label = make("label", "indicator-settings-field");
    label.append(make("span", "", input.type === "time" ? "起点日期" : localInputLabel(input)));
    let control;
    if (input.type === "select" || input.type === "source") {
      control = make("select");
      const options = input.type === "source" ? SOURCE_OPTIONS : (input.options || []);
      options.forEach((value) => {
        const option = make("option", "", input.type === "source" ? localSourceLabel(value) : localOptionLabel(String(value)));
        option.value = String(value);
        control.append(option);
      });
      control.value = String(current[input.key]);
    } else if (input.type === "time") {
      // 起点按股票分别记：这里显示和修改的是当前这只股票的起点；留空 = 默认起点。
      control = make("input");
      control.type = "date";
      const seconds = savedAnchor(spec.params, ticker, input.key);
      control.value = seconds ? unixToDate(seconds) : "";
      control.title = "留空 = 默认起点（打开这只股票时屏幕最左边那根 K 线）";
      if (pickAnchor) {
        const wrap = make("span", "indicator-settings-time");
        const pick = make("button", "secondary-button indicator-settings-pick", "在图上选");
        pick.type = "button";
        pick.addEventListener("click", () => { dismiss(); pickAnchor(); });
        control.name = input.key;
        wrap.append(control, pick);
        label.append(wrap);
        form.append(label);
        fields.push({ input, control });
        return;
      }
    } else {
      control = make("input");
      control.type = "number";
      control.step = input.type === "float" ? "any" : "1";
      if (input.min !== undefined) control.min = String(input.min);
      if (input.max !== undefined) control.max = String(input.max);
      control.value = String(current[input.key]);
      control.required = true;
    }
    control.name = input.key;
    label.append(control);
    form.append(label);
    fields.push({ input, control });
  });
  if (!fields.length) form.append(make("p", "indicator-menu-empty", "这个指标没有可调的参数。"));
  const error = make("p", "quote-modal-error");
  error.hidden = true;
  const actions = make("div", "quote-modal-actions");
  const reset = make("button", "secondary-button indicator-settings-reset", "恢复默认");
  reset.type = "button";
  const cancel = make("button", "secondary-button", "取消");
  cancel.type = "button";
  const save = make("button", "primary-button", "确定");
  save.type = "submit";
  actions.append(reset, cancel, save);
  form.append(error, actions);
  body.append(form);

  reset.addEventListener("click", () => {
    fields.forEach(({ input, control }) => {
      const value = defaults[input.key];
      if (input.type === "time") control.value = "";
      else control.value = String(value);
    });
  });
  cancel.addEventListener("click", dismiss);
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    const params = {};
    for (const { input, control } of fields) {
      if (input.type === "select" || input.type === "source") {
        const raw = control.value;
        const original = (input.options || []).find((option) => String(option) === raw);
        params[input.key] = original !== undefined ? original : raw;
      } else if (input.type === "time") {
        params[input.key] = control.value ? dateToUnix(control.value) : null;
      } else {
        const value = Number(control.value);
        const ok = Number.isFinite(value) && (input.type === "float" || Number.isInteger(value))
          && (input.min === undefined || value >= input.min) && (input.max === undefined || value <= input.max);
        if (!ok) {
          error.textContent = `「${localInputLabel(input)}」需要${input.type === "int" ? "整数" : "数字"}${input.min !== undefined ? `，最小 ${input.min}` : ""}${input.max !== undefined ? `，最大 ${input.max}` : ""}`;
          error.hidden = false;
          control.focus();
          return;
        }
        params[input.key] = value;
      }
    }
    // 只存和默认值不同的参数，以后指标库改默认值时没改过的参数会跟着变。
    // 起点（time 参数）不放进通用参数，按当前股票存进 params.anchors。
    const timeKeys = new Set(fields.filter(({ input }) => input.type === "time").map(({ input }) => input.key));
    let changed = Object.fromEntries(Object.entries(params).filter(([key, value]) => !timeKeys.has(key) && value !== defaults[key]));
    if (spec.params?.anchors) changed.anchors = spec.params.anchors;
    timeKeys.forEach((key) => { changed = withAnchor(changed, ticker, key, params[key]); });
    if (spec.builtin === "macd") setMacdParams(changed);
    else updateIndicator(spec.uid, { params: changed });
    dismiss();
    redraw();
  });
  requestAnimationFrame(() => fields[0]?.control.focus());
}
