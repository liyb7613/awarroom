import {
  RANGE_SHAPE_KINDS, RANGE_SHAPE_TOOL_BUTTON,
  enterTrendlineDrawingMode, exitTrendlineDrawingMode,
  enterChannelDrawingMode, exitChannelDrawingMode,
  enterHLineDrawingMode, exitHLineDrawingMode,
  enterNoteDrawingMode, exitNoteDrawingMode,
  enterTextDrawingMode, exitTextDrawingMode,
  enterBrushDrawingMode, exitBrushDrawingMode,
  enterRangeTool, exitRangeTool,
  enterRangeShapeDrawingMode, exitRangeShapeDrawingMode,
  exitAnyTrendlineDrawingMode, deselectTrendline,
  refreshTrendlineOverlay, deleteTrendline, clearMeasurementVisuals,
} from "./drawing-tools.js";
import { KEY_LEVEL_CATEGORIES } from "./key-levels.js";
import { applyKeyLevelLines, drawStockChart, loadOlderHistoryPage, trackDocListener, disposeOrphanedCharts } from "../chart-core.js";
import { getEmaPeriods, setEmaPeriod, getActiveEmaSlots, setActiveEmaSlots, EMA_PERIOD_MIN, EMA_PERIOD_MAX } from "./ema-settings.js";
import { getMacdEnabled, setMacdEnabled } from "./macd-settings.js";
import { getChipsEnabled, setChipsEnabled } from "./chip-settings.js";

export function initializeStockCharts() {
  disposeOrphanedCharts();
  document.querySelectorAll("[data-stock-chart]").forEach((root) => {
    const panel = root.closest(".stock-history-panel") || root.parentElement;
    const windowButtons = panel ? panel.querySelectorAll("[data-stock-window]") : [];
    windowButtons.forEach((button) => {
      const selected = button.dataset.stockWindow === (root.dataset.stockWindowCurrent || "60");
      button.classList.toggle("active", selected);
      button.setAttribute("aria-pressed", String(selected));
      if (button.dataset.stockWindowBound) return;
      button.dataset.stockWindowBound = "true";
      button.addEventListener("click", async () => {
        windowButtons.forEach((candidate) => {
          const active = candidate === button;
          candidate.classList.toggle("active", active);
          candidate.setAttribute("aria-pressed", String(active));
        });
        if (button.dataset.stockWindow === "all") {
          const label = button.textContent;
          button.disabled = true;
          button.textContent = "加载中…";
          while (!root._noMoreHistory) { await loadOlderHistoryPage(root); }
          button.disabled = false;
          button.textContent = label;
          root.dataset.stockWindowCurrent = String(root._allRows.length);
        } else {
          root.dataset.stockWindowCurrent = button.dataset.stockWindow;
        }
        root._resetChartView = true;
        drawStockChart(root);
      });
    });
    const periodButtons = panel ? panel.querySelectorAll("[data-stock-period]") : [];
    periodButtons.forEach((button) => {
      const selected = button.dataset.stockPeriod === (root.dataset.stockPeriodCurrent || "day");
      button.classList.toggle("active", selected);
      button.setAttribute("aria-pressed", String(selected));
      if (button.dataset.stockPeriodBound) return;
      button.dataset.stockPeriodBound = "true";
      button.addEventListener("click", () => {
        root.dataset.stockPeriodCurrent = button.dataset.stockPeriod;
        periodButtons.forEach((candidate) => {
          const active = candidate === button;
          candidate.classList.toggle("active", active);
          candidate.setAttribute("aria-pressed", String(active));
        });
        root._resetChartView = true;
        drawStockChart(root);
      });
    });
    const emaButtons = panel ? panel.querySelectorAll("[data-stock-ema-slot]") : [];
    const emaPeriods = getEmaPeriods();
    emaButtons.forEach((button) => {
      const slot = button.dataset.stockEmaSlot;
      // Same store as the periods above — which slots are on/off is a
      // personal preference, not something the server's per-ticker markup
      // should keep resetting to its hardcoded default.
      const selected = getActiveEmaSlots().includes(Number(slot));
      button.classList.toggle("active", selected);
      button.setAttribute("aria-pressed", String(selected));
      // Reflects whatever's currently in localStorage, not just whatever the
      // server happened to render — a saved custom period must show up the
      // same way on every ticker's page, not just the one it was set on.
      if (button.dataset.editing !== "1") button.textContent = `EMA${emaPeriods[Number(slot) - 1]}`;
      if (button.dataset.stockEmaBound) return;
      button.dataset.stockEmaBound = "true";
      // click and dblclick both fire on a double-click in every browser —
      // without this delay, a double-click meant only to open the period
      // editor would also fire two toggles first (a harmless no-op net
      // effect, but still two wasted redraws right before the real one).
      let clickTimer = null;
      button.addEventListener("click", () => {
        if (clickTimer) return;
        clickTimer = setTimeout(() => {
          clickTimer = null;
          const slotNumber = Number(slot);
          const selectedSlots = new Set(getActiveEmaSlots());
          if (selectedSlots.has(slotNumber)) selectedSlots.delete(slotNumber); else selectedSlots.add(slotNumber);
          setActiveEmaSlots([1, 2, 3, 4].filter((candidate) => selectedSlots.has(candidate)));
          emaButtons.forEach((candidate) => {
            const active = selectedSlots.has(Number(candidate.dataset.stockEmaSlot));
            candidate.classList.toggle("active", active);
            candidate.setAttribute("aria-pressed", String(active));
          });
          drawStockChart(root);
        }, 250);
      });
      button.addEventListener("dblclick", (event) => {
        event.preventDefault();
        if (clickTimer) { clearTimeout(clickTimer); clickTimer = null; }
        if (button.dataset.editing === "1") return;
        button.dataset.editing = "1";
        const slotIndex = Number(slot) - 1;
        const input = document.createElement("input");
        input.type = "number";
        input.min = String(EMA_PERIOD_MIN);
        input.max = String(EMA_PERIOD_MAX);
        input.className = "ema-edit-input";
        input.value = String(getEmaPeriods()[slotIndex]);
        button.textContent = "";
        button.appendChild(input);
        input.focus();
        input.select();
        input.addEventListener("click", (evt) => evt.stopPropagation());
        input.addEventListener("mousedown", (evt) => evt.stopPropagation());
        const finish = (commit) => {
          if (button.dataset.editing !== "1") return;
          button.dataset.editing = "0";
          const value = Math.round(Number(input.value));
          if (commit && Number.isFinite(value) && value >= EMA_PERIOD_MIN && value <= EMA_PERIOD_MAX) {
            setEmaPeriod(slotIndex, value);
          }
          button.textContent = `EMA${getEmaPeriods()[slotIndex]}`;
          drawStockChart(root);
        };
        input.addEventListener("keydown", (evt) => {
          if (evt.key === "Enter") { evt.preventDefault(); finish(true); }
          else if (evt.key === "Escape") { evt.preventDefault(); finish(false); }
        });
        input.addEventListener("blur", () => finish(true));
      });
    });
    // 「指标」菜单：按需加载（连带指标库），只有专业看盘页有这个按钮。
    const indicatorMenuButtons = panel ? panel.querySelectorAll("[data-stock-indicator-menu]") : [];
    indicatorMenuButtons.forEach((button) => {
      if (button.dataset.stockIndicatorMenuBound) return;
      button.dataset.stockIndicatorMenuBound = "true";
      button.addEventListener("click", () => {
        import("./indicator-menu.js")
          .then((module) => module.openIndicatorMenu({ root, redraw: () => drawStockChart(root) }))
          .catch(() => {});
      });
    });
    // 「筹码」：主图右侧叠加筹码分布（chip-overlay.js）。
    const chipButtons = panel ? panel.querySelectorAll("[data-stock-chip-toggle]") : [];
    chipButtons.forEach((button) => {
      const selected = getChipsEnabled();
      button.classList.toggle("active", selected);
      button.setAttribute("aria-pressed", String(selected));
      if (button.dataset.stockChipBound) return;
      button.dataset.stockChipBound = "true";
      button.addEventListener("click", () => {
        const next = !getChipsEnabled();
        setChipsEnabled(next);
        chipButtons.forEach((candidate) => {
          candidate.classList.toggle("active", next);
          candidate.setAttribute("aria-pressed", String(next));
        });
        drawStockChart(root);
      });
    });
    const macdButtons = panel ? panel.querySelectorAll("[data-stock-macd]") : [];
    macdButtons.forEach((button) => {
      const selected = getMacdEnabled();
      button.classList.toggle("active", selected);
      button.setAttribute("aria-pressed", String(selected));
      if (button.dataset.stockMacdBound) return;
      button.dataset.stockMacdBound = "true";
      button.addEventListener("click", () => {
        const next = !getMacdEnabled();
        setMacdEnabled(next);
        macdButtons.forEach((candidate) => {
          candidate.classList.toggle("active", next);
          candidate.setAttribute("aria-pressed", String(next));
        });
        drawStockChart(root);
      });
    });
    // 关键价位 is a multi-select toggle SET, not a "pick one tool" group like
    // the trend-line/range-tool flyouts below it — clicking an item toggles
    // it on/off and the panel stays open (LayUI's click callback returning
    // false), instead of closing after every single toggle. Rendered via
    // LayUI's dropdown module (see quote.html for the CDN include) — this
    // whole block is UI shell only; root.dataset.stockKeylevelsCurrent and
    // applyKeyLevelLines(root) are the same state/business logic as before.
    const keyLevelsGroup = panel ? panel.querySelector("[data-stock-keylevels-group]") : null;
    if (keyLevelsGroup) {
      const mainButton = keyLevelsGroup.querySelector("[data-stock-keylevels-main]");
      // mainButton.textContent would also wipe out the LayUI down-icon
      // rendered alongside the label — only the label span's text changes.
      const labelEl = mainButton.querySelector("[data-line-tool-label]");
      const updateMainButton = () => {
        const count = (root.dataset.stockKeylevelsCurrent || "").split(",").filter(Boolean).length;
        const text = count > 0 ? `关键价位 (${count})` : "关键价位";
        if (labelEl) labelEl.textContent = text; else mainButton.textContent = text;
        mainButton.classList.toggle("active", count > 0);
      };
      updateMainButton();
      const buildKeyLevelData = () => {
        const activeKeys = new Set((root.dataset.stockKeylevelsCurrent || "").split(",").filter(Boolean));
        return KEY_LEVEL_CATEGORIES.map((category) => ({
          title: (activeKeys.has(category.key) ? "✓ " : "　　") + category.label,
          id: category.key,
        }));
      };
      if (!keyLevelsGroup.dataset.stockKeylevelsBound && typeof layui !== "undefined" && mainButton.id) {
        keyLevelsGroup.dataset.stockKeylevelsBound = "true";
        const dropdownId = mainButton.id + "-menu";
        layui.use(function () {
          const dropdown = layui.dropdown;
          dropdown.render({
            elem: "#" + mainButton.id,
            id: dropdownId,
            data: buildKeyLevelData(),
            click: function (obj) {
              const allKeys = KEY_LEVEL_CATEGORIES.map((category) => category.key);
              const activeKeys = new Set((root.dataset.stockKeylevelsCurrent || "").split(",").filter(Boolean));
              if (activeKeys.has(obj.id)) activeKeys.delete(obj.id); else activeKeys.add(obj.id);
              root.dataset.stockKeylevelsCurrent = allKeys.filter((key) => activeKeys.has(key)).join(",");
              updateMainButton();
              applyKeyLevelLines(root);
              dropdown.reload(dropdownId, { data: buildKeyLevelData(), show: true });
              return false;
            },
          });
        });
      }
    }
    const drawButtons = panel ? panel.querySelectorAll("[data-stock-draw-trendline]") : [];
    drawButtons.forEach((button) => {
      if (button.dataset.stockDrawBound) return;
      button.dataset.stockDrawBound = "true";
      button.addEventListener("click", () => {
        if (root._drawingMode === "trend") exitTrendlineDrawingMode(root);
        else enterTrendlineDrawingMode(root);
      });
    });
    const drawChannelButtons = panel ? panel.querySelectorAll("[data-stock-draw-channel]") : [];
    drawChannelButtons.forEach((button) => {
      if (button.dataset.stockDrawBound) return;
      button.dataset.stockDrawBound = "true";
      button.addEventListener("click", () => {
        if (root._drawingMode === "channel") exitChannelDrawingMode(root);
        else enterChannelDrawingMode(root);
      });
    });
    const drawHLineButtons = panel ? panel.querySelectorAll("[data-stock-draw-hline]") : [];
    drawHLineButtons.forEach((button) => {
      if (button.dataset.stockDrawBound) return;
      button.dataset.stockDrawBound = "true";
      button.addEventListener("click", () => {
        if (root._drawingMode === "horizontal") exitHLineDrawingMode(root);
        else enterHLineDrawingMode(root);
      });
    });
    // Each of the groups in LINE_TOOL_GROUPS (trend/channel/horizontal, and
    // price-range/date-range) is one LayUI-styled button (label + down-icon,
    // see quote_panel.html) that behaves as a split button: clicking the
    // label directly re-activates whichever tool is current (falling back to
    // defaultTool), while clicking just the down-icon opens the LayUI
    // dropdown to pick a different tool. The two zones share one seamless
    // visual button (no divider) — only the click target differs.
    //
    // LayUI's dropdown positions its panel relative to whatever `elem` it is
    // bound to — binding it to just the small down-icon (instead of the
    // whole button) made the panel appear anchored under the icon on the
    // button's right edge, not under the label where the button visually
    // starts. So `elem` stays the whole mainButton (correct anchor/position),
    // and label-vs-icon click routing is done ourselves: a capture-phase
    // listener on mainButton runs before LayUI's own (bubble-phase) listener
    // reaches it, so a label click can stopPropagation() and activate the
    // tool directly, while an icon click is left alone to reach LayUI and
    // open the dropdown normally, correctly positioned under the button.
    //
    // The real per-tool buttons (hidden in the toolbar) keep their own
    // independent toggle behavior untouched; the dropdown items just click
    // through to them.
    const bindLineToolsGroup = (wrapSelector, defaultTool, toolItems) => {
      const wrap = panel ? panel.querySelector(wrapSelector) : null;
      if (!wrap || wrap.dataset.stockLineToolsBound) return;
      wrap.dataset.stockLineToolsBound = "true";
      const mainButton = wrap.querySelector("[data-stock-line-tools-main]");
      const activateTool = (tool) => {
        const realButton = panel.querySelector(`[data-stock-line-tool="${tool}"]`);
        if (realButton) realButton.click();
      };
      if (!mainButton) return;
      mainButton.addEventListener("click", (event) => {
        if (event.target.closest(".layui-icon")) return;
        event.stopPropagation();
        activateTool(mainButton.dataset.tool || defaultTool);
      }, { capture: true });
      if (typeof layui !== "undefined" && mainButton.id) {
        layui.use(function () {
          layui.dropdown.render({
            elem: "#" + mainButton.id,
            data: toolItems,
            click: function (obj) { activateTool(obj.id); },
          });
        });
      }
    };
    // 价格范围/日期范围/日期和价格范围 used to be their own separate split
    // button next to this one -- merged in here (below a divider) purely to
    // free up room in an already-crowded toolbar row on small screens, not
    // because they're the same kind of tool as horizontal/trend/channel.
    // LayUI's menu module treats an item with type "-" as a divider (see
    // its own dropdown source, not documented in the CDN version's docs).
    bindLineToolsGroup("[data-stock-line-tools]", "horizontal", [
      { title: "水平线", id: "horizontal" },
      { title: "趋势线", id: "trend" },
      { title: "平行通道", id: "channel" },
      { type: "-" },
      { title: "价格范围", id: "price-range" },
      { title: "日期范围", id: "date-range" },
      { title: "日/价范围", id: "date-price-range" },
    ]);
    const drawTextButtons = panel ? panel.querySelectorAll('[data-stock-line-tool="text"]') : [];
    drawTextButtons.forEach((button) => {
      if (button.dataset.stockDrawBound) return;
      button.dataset.stockDrawBound = "true";
      button.addEventListener("click", () => {
        if (root._drawingMode === "text") exitTextDrawingMode(root);
        else enterTextDrawingMode(root);
      });
    });
    const drawNoteButtons = panel ? panel.querySelectorAll('[data-stock-line-tool="note"]') : [];
    drawNoteButtons.forEach((button) => {
      if (button.dataset.stockDrawBound) return;
      button.dataset.stockDrawBound = "true";
      button.addEventListener("click", () => {
        if (root._drawingMode === "note") exitNoteDrawingMode(root);
        else enterNoteDrawingMode(root);
      });
    });
    bindLineToolsGroup("[data-stock-note-tools]", "text", [
      { title: "文字标注", id: "text" },
      { title: "图钉笔记", id: "note" },
    ]);
    const drawMeasureButtons = panel ? panel.querySelectorAll("[data-stock-draw-measure]") : [];
    drawMeasureButtons.forEach((button) => {
      if (button.dataset.stockDrawBound) return;
      button.dataset.stockDrawBound = "true";
      button.addEventListener("click", () => {
        if (root._drawingMode === "measure") exitRangeTool(root, "measure");
        else enterRangeTool(root, "measure");
      });
    });
    const drawBrushButtons = panel ? panel.querySelectorAll("[data-stock-draw-brush]") : [];
    drawBrushButtons.forEach((button) => {
      if (button.dataset.stockDrawBound) return;
      button.dataset.stockDrawBound = "true";
      button.addEventListener("click", () => {
        if (root._drawingMode === "brush") exitBrushDrawingMode(root);
        else enterBrushDrawingMode(root);
      });
    });
    RANGE_SHAPE_KINDS.forEach((kind) => {
      const buttons = panel ? panel.querySelectorAll(RANGE_SHAPE_TOOL_BUTTON[kind]) : [];
      buttons.forEach((button) => {
        if (button.dataset.stockDrawBound) return;
        button.dataset.stockDrawBound = "true";
        button.addEventListener("click", () => {
          if (root._drawingMode === kind) exitRangeShapeDrawingMode(root);
          else enterRangeShapeDrawingMode(root, kind);
        });
      });
    });
    // Same split-button idea as 画水平线/价格范围 (main button + LayUI
    // dropdown off a trailing caret) but neither zone "picks a tool" here —
    // the main button toggles show/hide (a plain CSS class, see
    // .trendlines-hidden in app.css; refreshTrendlineOverlay/
    // repositionTrendlineOverlay don't need to know about it at all) and
    // the dropdown's one item is the actual "清空画线" destructive action,
    // now gated behind a confirm() so it can't fire from a stray click.
    const visibilityWrap = panel ? panel.querySelector("[data-stock-visibility-tools]") : null;
    if (visibilityWrap && !visibilityWrap.dataset.stockVisibilityBound) {
      visibilityWrap.dataset.stockVisibilityBound = "true";
      const mainButton = visibilityWrap.querySelector("[data-stock-visibility-main]");
      const icon = visibilityWrap.querySelector("[data-stock-visibility-icon]");
      const label = visibilityWrap.querySelector("[data-stock-visibility-label]");
      const caret = visibilityWrap.querySelector("[data-stock-visibility-caret]");
      const setHidden = (hidden) => {
        root.classList.toggle("trendlines-hidden", hidden);
        if (icon) icon.className = `layui-icon ${hidden ? "layui-icon-eye-invisible" : "layui-icon-eye"}`;
        if (label) label.textContent = hidden ? "显示画线" : "隐藏画线";
        if (mainButton) {
          mainButton.classList.toggle("active", hidden);
          mainButton.setAttribute("aria-pressed", String(hidden));
        }
      };
      if (mainButton && caret && mainButton.id) {
        // Same click-routing lesson as the quote heading's 加自选 dropdown:
        // comparing the click's raw X position against the caret's own
        // rect (not element.closest()) is what correctly catches a click
        // that lands on the button's own top/bottom border pixels — those
        // resolve event.target to the button itself, not any child, so a
        // closest()-based check would misroute them to the toggle instead
        // of letting LayUI's dropdown open.
        //
        // Must be capture:true — LayUI's own listener (registered below via
        // dropdown.render) is a plain bubble listener on this SAME button,
        // and stopPropagation() from a bubble-phase listener never blocks
        // another bubble listener on the very same node (only ancestors).
        // Only a capture-phase listener actually stops the event before it
        // ever reaches that later bubble revisit, which is why an earlier
        // version of this without capture:true opened the dropdown on
        // every click, label included, not just the caret.
        mainButton.addEventListener("click", (event) => {
          if (event.clientX >= caret.getBoundingClientRect().left) return;
          event.stopPropagation();
          setHidden(!root.classList.contains("trendlines-hidden"));
        }, { capture: true });
        if (typeof layui !== "undefined") {
          layui.use(function () {
            layui.dropdown.render({
              elem: "#" + mainButton.id,
              data: [{ title: "清除全部画线", id: "clear" }],
              click: function () {
                if (!window.confirm("确定要清除全部画线吗？此操作无法撤销。")) return;
                if (root._drawingMode) exitAnyTrendlineDrawingMode(root);
                deselectTrendline(root);
                const ids = (root._trendlines || []).map((item) => item.id);
                if (!ids.length) return;
                root._trendlines = [];
                refreshTrendlineOverlay(root);
                ids.forEach((id) => {
                  fetch(`/quote/${root.dataset.stockTicker}/trendlines/${id}`, { method: "DELETE" }).catch(() => {});
                });
              },
            });
          });
        }
      }
    }
    // Clicking empty chart space (not a line, not a drag, not mid-measure)
    // deselects whatever trendline was selected and clears any finished
    // measurement still lingering on screen — the per-line click-to-select
    // handlers and the measure tool's own mousedown both stopPropagation()
    // or otherwise take priority before this ever sees those clicks.
    const canvasDiv = root.querySelector("[data-stock-chart-canvas]");
    if (canvasDiv && !canvasDiv.dataset.trendlineDeselectBound) {
      canvasDiv.dataset.trendlineDeselectBound = "true";
      canvasDiv.addEventListener("mousedown", () => {
        if (!root._drawingMode) {
          deselectTrendline(root);
          clearMeasurementVisuals(root);
        }
      });
    }
    // Delete/Backspace removes whichever trendline/hline/channel/note is
    // currently selected — skipped while focus is in a text field so it
    // doesn't hijack normal typing (the search box, the inline line-text
    // editor, etc).
    if (!root.dataset.trendlineKeyboardDeleteBound) {
      root.dataset.trendlineKeyboardDeleteBound = "true";
      trackDocListener(root, "keydown", (event) => {
        if (event.key !== "Delete" && event.key !== "Backspace") return;
        const lineId = root._selectedTrendlineId;
        if (!lineId) return;
        const active = document.activeElement;
        const tag = active ? active.tagName : "";
        if (tag === "INPUT" || tag === "TEXTAREA" || (active && active.isContentEditable)) return;
        event.preventDefault();
        deselectTrendline(root);
        deleteTrendline(root, lineId);
      });
    }
    // Only draw brand-new chart roots here. initializeDashboard() re-runs on
    // every async-region refresh anywhere on the page (e.g. the watchlist
    // favoriting a different stock), and this function's own job is just to
    // (re)bind the toolbar buttons on whatever chart root currently exists —
    // redrawing an already-drawn chart on every such unrelated refresh would
    // reset its zoom/pan for no reason.
    if (!root._stockChart) drawStockChart(root);
  });
}
