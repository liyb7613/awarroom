function escapeHTML(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#039;");
}

function drawPulseChart(canvas) {
  const pulse = JSON.parse(canvas.dataset.pulse || "{}");
  const data = pulse.days || [];
  if (!data.length) return;
  const rect = canvas.getBoundingClientRect();
  const ratio = window.devicePixelRatio || 1;
  canvas.width = Math.max(1, Math.round(rect.width * ratio));
  canvas.height = Math.max(1, Math.round(rect.height * ratio));
  const ctx = canvas.getContext("2d");
  ctx.scale(ratio, ratio);
  const width = rect.width;
  const height = rect.height;
  const pad = { top: 30, right: 24, bottom: 29, left: 38 };
  const gap = 32;
  const topHeight = Math.max(125, Math.round((height - pad.top - pad.bottom - gap) * .63));
  const bottomTop = pad.top + topHeight + gap;
  const bottomHeight = height - bottomTop - pad.bottom;
  // Day positions come from the heatmap's own date columns below the chart
  // when they all fit inside the chart's width, so each bar sits exactly over
  // its heatmap column. The two lay out differently (the heatmap has a 56px
  // row-label column and 3px gaps, the chart a 38px axis and a right pad),
  // so computing positions independently drifted by ~20px at both ends.
  // When the heatmap is too wide and scrolls (narrow screens), fall back to
  // spreading the days evenly between the chart's own paddings.
  const lastIndex = data.length - 1;
  const fallbackStep = (width - pad.left - pad.right) / Math.max(data.length, 1);
  let centers = data.map((_, i) => pad.left + fallbackStep * (i + .5));
  const heads = canvas.closest("[data-pulse-panel]")?.querySelectorAll(".heatmap-date") || [];
  const scroller = heads[0]?.closest(".heatmap-scroll");
  const heatmapScrolls = scroller && scroller.scrollWidth > scroller.clientWidth + 1;
  if (heads.length === data.length && !heatmapScrolls) {
    const measured = [...heads].map((head) => {
      const box = head.getBoundingClientRect();
      return box.left + box.width / 2 - rect.left;
    });
    const measuredStep = lastIndex > 0 ? (measured[lastIndex] - measured[0]) / lastIndex : fallbackStep;
    // Needs room on the left for the y-axis numbers, and every day inside the canvas.
    if (measuredStep > 0 && measured[0] - measuredStep / 2 >= 24 && measured[lastIndex] < width) {
      centers = measured;
    }
  }
  const step = lastIndex > 0 ? (centers[lastIndex] - centers[0]) / lastIndex : fallbackStep;
  const plotLeft = centers[0] - step / 2;
  const plotRight = centers[lastIndex] + step / 2;
  const chartWidth = plotRight - plotLeft;
  const x = (i) => centers[i];
  const indexAt = (offsetX) => Math.max(0, Math.min(lastIndex, Math.round((offsetX - centers[0]) / step)));
  const maxTotal = Math.max(...data.filter((d) => d.available).map((d) => d.total || 0), 1);
  const yTop = (v) => pad.top + topHeight - (v / maxTotal) * topHeight;
  const yRate = (v) => bottomTop + bottomHeight - (Math.max(0, Math.min(100, v || 0)) / 100) * bottomHeight;
  const isLight = document.body.dataset.theme === "light";
  const colors = isLight ? {
    grid: "rgba(71,85,105,.14)", text: "#64748b", total: "#c43c54", multi: "#087ea4",
    early: "#b77913", retention: "#416fc4", selected: "rgba(183,121,19,.07)",
  } : {
    grid: "rgba(128,170,190,.10)", text: "#718a95", total: "#ff5d68", multi: "#38bdf8",
    early: "#f8b84e", retention: "#7aa2f7", selected: "rgba(248,184,78,.08)",
  };

  ctx.clearRect(0, 0, width, height);
  ctx.font = "11px ui-monospace, SFMono-Regular, Menlo, monospace";
  ctx.lineWidth = 1;
  for (let tick = 0; tick <= 4; tick += 1) {
    const y = pad.top + (topHeight / 4) * tick;
    ctx.strokeStyle = colors.grid;
    ctx.beginPath(); ctx.moveTo(plotLeft, y); ctx.lineTo(plotRight, y); ctx.stroke();
    ctx.fillStyle = colors.text; ctx.textAlign = "right";
    ctx.fillText(String(Math.round(maxTotal * (1 - tick / 4))), plotLeft - 7, y + 3);
  }
  ctx.fillStyle = colors.text; ctx.textAlign = "left";
  ctx.fillText("数量（只）", plotLeft, 13);
  ctx.fillText("比率（%）", plotLeft, bottomTop - 10);
  [0, 50, 100].forEach((rate) => {
    const y = yRate(rate);
    ctx.strokeStyle = colors.grid;
    ctx.beginPath(); ctx.moveTo(plotLeft, y); ctx.lineTo(plotRight, y); ctx.stroke();
    ctx.fillStyle = colors.text; ctx.textAlign = "right"; ctx.fillText(String(rate), plotLeft - 7, y + 3);
  });

  const selectedDate = canvas.dataset.selectedDate || pulse.selected_date;
  const selectedIndex = data.findIndex((d) => d.date === selectedDate);
  if (selectedIndex >= 0) {
    ctx.fillStyle = colors.selected;
    ctx.fillRect(x(selectedIndex) - Math.max(5, step * .46), pad.top, Math.max(10, step * .92), height - pad.top - pad.bottom);
  }

  data.forEach((day, index) => {
    if (!day.available) return;
    const barWidth = Math.max(2, Math.min(8, step * .25));
    const totalX = x(index) - barWidth - 1;
    const multiX = x(index) + 1;
    ctx.fillStyle = colors.total;
    ctx.fillRect(totalX, yTop(day.total), barWidth, pad.top + topHeight - yTop(day.total));
    ctx.fillStyle = colors.multi;
    ctx.fillRect(multiX, yTop(day.multi), barWidth, pad.top + topHeight - yTop(day.multi));
  });

  const drawRateLine = (field, color, dashed) => {
    let started = false;
    ctx.beginPath();
    data.forEach((day, index) => {
      if (!day.available || day[field] == null) { started = false; return; }
      const px = x(index); const py = yRate(day[field]);
      if (!started) { ctx.moveTo(px, py); started = true; } else { ctx.lineTo(px, py); }
    });
    ctx.strokeStyle = color; ctx.lineWidth = 1.7; ctx.setLineDash(dashed ? [5, 4] : []); ctx.stroke(); ctx.setLineDash([]);
    data.forEach((day, index) => {
      if (!day.available || day[field] == null) return;
      ctx.beginPath(); ctx.arc(x(index), yRate(day[field]), 2, 0, Math.PI * 2);
      ctx.fillStyle = color; ctx.fill();
    });
  };
  drawRateLine("early_rate", colors.early, true);
  drawRateLine("seal_retention", colors.retention, false);

  const labelEvery = width < 640 ? 6 : 4;
  const labelIndices = [];
  for (let index = 0; index <= lastIndex; index += labelEvery) labelIndices.push(index);
  if (labelIndices[labelIndices.length - 1] !== lastIndex) {
    // Always label the most recent day (it's "today") -- but drop the
    // previous regular-interval label first if it sits too close to it to
    // avoid colliding into unreadable overlapping text, which unconditionally
    // forcing the last index's label on top of a regular one (whenever the
    // window length wasn't itself a multiple of labelEvery) used to do.
    if (lastIndex - labelIndices[labelIndices.length - 1] < Math.ceil(labelEvery / 2)) labelIndices.pop();
    labelIndices.push(lastIndex);
  }
  data.forEach((day, index) => {
    if (!labelIndices.includes(index)) return;
    ctx.fillStyle = colors.text; ctx.textAlign = "center";
    // Keep the label inside the canvas: the last column now reaches the
    // right edge, where a centred label would be clipped.
    const half = ctx.measureText(day.date_short).width / 2;
    ctx.fillText(day.date_short, Math.min(width - half - 1, Math.max(half + 1, x(index))), height - 8);
  });

  canvas._pulseGeometry = { left: plotLeft, chartWidth, step, data };
  const tooltip = canvas.parentElement.querySelector(".chart-tooltip");
  canvas.onmousemove = (event) => {
    const bounds = canvas.getBoundingClientRect();
    const index = indexAt(event.clientX - bounds.left);
    const point = data[index];
    if (!point || !point.available) { tooltip.hidden = true; return; }
    tooltip.hidden = false;
    tooltip.textContent = `${point.date} · 涨停 ${point.total} · 连板 ${point.multi} · 早封 ${point.early_rate}% · 封单保持 ${point.seal_retention}%`;
    tooltip.style.left = `${Math.max(70, Math.min(width - 130, x(index)))}px`;
    tooltip.style.top = `${Math.max(38, yTop(point.total))}px`;
  };
  canvas.onmouseleave = () => { tooltip.hidden = true; };
  canvas.onclick = (event) => {
    const bounds = canvas.getBoundingClientRect();
    const index = indexAt(event.clientX - bounds.left);
    const day = data[index];
    if (day && day.available && typeof canvas._selectPulseDate === "function") canvas._selectPulseDate(day.date);
  };
}

export function initializePulsePanels() {
  document.querySelectorAll("[data-pulse-panel]").forEach((panel) => {
    const canvas = panel.querySelector(".pulse-chart");
    if (!canvas) return;
    const pulse = JSON.parse(canvas.dataset.pulse || "{}");
    const days = pulse.days || [];
    const renderSelection = (date) => {
      const day = days.find((item) => item.date === date && item.available);
      if (!day) return;
      canvas.dataset.selectedDate = day.date;
      panel.querySelectorAll("[data-pulse-date]").forEach((button) => {
        button.classList.toggle("active", button.dataset.pulseDate === day.date);
      });
      const dateLabel = panel.querySelector("[data-pulse-date-label]");
      if (dateLabel) dateLabel.textContent = day.date;
      ["total", "multi", "max_board"].forEach((key) => {
        const node = panel.querySelector(`[data-pulse-kpi="${key}"]`);
        if (node) node.textContent = String(day[key] ?? "—");
      });
      ["broken_rate", "early_rate", "seal_retention"].forEach((key) => {
        const node = panel.querySelector(`[data-pulse-kpi="${key}"]`);
        if (node) node.textContent = day[key] == null ? "—" : `${day[key]}%`;
      });
      const brokenLabel = panel.querySelector("[data-pulse-broken-label]");
      if (brokenLabel) brokenLabel.textContent = day.broken_estimated ? "触板未封率（估）" : "炸板率";
      const promotion = panel.querySelector("[data-pulse-promotion]");
      const promotionItems = panel.querySelector("[data-pulse-promotion-items]");
      if (promotion && promotionItems) {
        promotionItems.innerHTML = (day.promotion || []).map((tier) =>
          `<span><em>${escapeHTML(tier.label)}</em><b>${tier.rate == null ? "—" : `${tier.rate.toFixed(1)}%`}</b></span>`
        ).join("");
      }
      const ladder = panel.querySelector("[data-pulse-ladder]");
      if (ladder) {
        const rows = (day.boards || []).map((level) => {
          const returnTo = encodeURIComponent(window.location.pathname + window.location.search);
          const stocks = (level.stocks || []).map((stock, index) =>
            `<a class="pulse-stock${index >= 2 ? " pulse-stock-extra" : ""}"${index >= 2 ? " hidden" : ""} href="/quote/${escapeHTML(stock.ticker)}?return_to=${returnTo}&return_label=${encodeURIComponent("市场情绪")}" title="${escapeHTML(stock.thscode)} · 封单 ${escapeHTML(stock.seal_money_text)}"><b>${escapeHTML(stock.name)}</b><small>${escapeHTML(stock.ticker)}${level.key === "six_plus" ? `<em>${stock.board}板</em>` : ""}</small></a>`
          ).join("");
          const expand = level.count > 2
            ? `<button type="button" class="pulse-stock pulse-expand-card" data-pulse-expand aria-expanded="false" data-more-count="${level.count - 2}"><b>+${level.count - 2}</b><small>展开全部</small></button>` : "";
          const content = stocks || '<span class="pulse-ladder-empty">—</span>';
          return `<div class="pulse-ladder-row"><span><b>${escapeHTML(level.label)}</b><small>${level.count} 只</small></span><div>${content}${expand}</div></div>`;
        }).join("");
        ladder.innerHTML = rows;
      }
      drawPulseChart(canvas);
    };
    canvas._selectPulseDate = renderSelection;
    // The chart's box follows the right column's height (see .pulse-chart-wrap
    // in app.css), which can change without a window resize, e.g. when a
    // ladder row is expanded. Redraw so the bitmap matches the box instead
    // of being stretched.
    if (!canvas._pulseResizeObserver && "ResizeObserver" in window) {
      let lastSize = "";
      let frame = 0;
      canvas._pulseResizeObserver = new ResizeObserver(([entry]) => {
        const size = `${Math.round(entry.contentRect.width)}x${Math.round(entry.contentRect.height)}`;
        if (size === lastSize) return;
        lastSize = size;
        cancelAnimationFrame(frame);
        frame = requestAnimationFrame(() => { if (canvas.isConnected) drawPulseChart(canvas); });
      });
      canvas._pulseResizeObserver.observe(canvas.parentElement);
    }
    if (panel.dataset.pulseReady !== "true") {
      panel.dataset.pulseReady = "true";
      panel.querySelectorAll("[data-pulse-date]").forEach((button) => {
        button.addEventListener("click", () => renderSelection(button.dataset.pulseDate));
      });
      panel.addEventListener("click", (event) => {
        const button = event.target.closest("[data-pulse-expand]");
        if (!button || !panel.contains(button)) return;
        const row = button.closest(".pulse-ladder-row");
        const expanded = button.getAttribute("aria-expanded") === "true";
        row.querySelectorAll(".pulse-stock-extra").forEach((stock) => { stock.hidden = expanded; });
        row.classList.toggle("expanded", !expanded);
        button.setAttribute("aria-expanded", String(!expanded));
        button.innerHTML = expanded
          ? `<b>+${button.dataset.moreCount}</b><small>展开全部</small>`
          : "<b>收起</b><small>折叠列表</small>";
      });
    }
    renderSelection(canvas.dataset.selectedDate || pulse.selected_date);
  });
}

export function initializePoolFilters() {
  document.querySelectorAll("[data-pool-panel]").forEach((panel) => {
    if (panel.dataset.filterReady === "true") return;
    panel.dataset.filterReady = "true";

    const form = panel.querySelector("[data-pool-filter-form]");
    const input = form && form.querySelector('input[name="q"]');
    const boardSelect = form && form.querySelector('select[name="board"]');
    const countNode = panel.querySelector("[data-pool-count]");
    const emptyRow = panel.querySelector("[data-pool-empty]");
    const rows = Array.from(panel.querySelectorAll("[data-pool-row]"));
    const themeButtons = Array.from(document.querySelectorAll("[data-theme-filter]"));
    if (!form || !input || !boardSelect) return;
    let activeTheme = "";

    const matchesBoard = (row, filter) => {
      const board = Number(row.dataset.board || 1);
      if (filter === "first") return board <= 1;
      if (filter === "multi") return board >= 2;
      if (/^\d+$/.test(filter)) return board === Number(filter);
      return true;
    };

    const applyFilters = () => {
      const query = input.value.trim().toLocaleLowerCase("zh-CN");
      const board = boardSelect.value;
      let visible = 0;
      rows.forEach((row) => {
        // Theme labels are computed once server-side (market_data.py's
        // _group_by_theme, official-concept-aware) and stamped onto the row;
        // re-deriving them here from raw reason text would drift from what
        // the "涨停原因聚合" buttons above actually show.
        const themeTags = (row.dataset.themes || "").split("|").filter(Boolean)
          .map((tag) => tag.toLocaleLowerCase("zh-CN"));
        const matchesQuery = activeTheme
          ? themeTags.includes(activeTheme.toLocaleLowerCase("zh-CN"))
          : (!query || (row.dataset.search || "").toLocaleLowerCase("zh-CN").includes(query));
        const show = matchesQuery && matchesBoard(row, board);
        row.hidden = !show;
        if (show) visible += 1;
      });
      if (countNode) countNode.textContent = String(visible);
      if (emptyRow) emptyRow.hidden = visible !== 0;
      themeButtons.forEach((button) => {
        const active = activeTheme !== "" && button.dataset.themeFilter === activeTheme;
        button.setAttribute("aria-pressed", String(active));
        button.classList.toggle("active", active);
      });
    };

    form.addEventListener("submit", (event) => event.preventDefault());
    input.addEventListener("input", () => {
      activeTheme = "";
      applyFilters();
    });
    boardSelect.addEventListener("change", applyFilters);
    themeButtons.forEach((button) => {
      button.addEventListener("click", () => {
        activeTheme = activeTheme === button.dataset.themeFilter ? "" : button.dataset.themeFilter;
        input.value = activeTheme;
        applyFilters();
        input.focus({ preventScroll: true });
        input.setSelectionRange(input.value.length, input.value.length);
      });
    });
    applyFilters();
  });
}

