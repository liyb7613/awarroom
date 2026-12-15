// 锚定类指标（锚定 VWAP）的起点：在 K 线上点一下选起点，起点那根 K 线下面插一面小旗子，
// 按住旗子左右拖可以改起点。起点按股票存在指标参数里（indicator-anchors.js）。
import { setIndicatorAnchor } from "./indicator-store.js";
import { dateToUnix } from "./indicator-anchors.js";

const FLAG_SVG = '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><path d="M4 14V2.5" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/><path d="M4.6 2.8h7.6l-1.9 2.7 1.9 2.7H4.6z" fill="currentColor"/></svg>';

const rowDates = (root) => new Set((root._plottedRows || []).map((row) => String(row.trade_date)));

// ---------- 在图上点选起点 ----------
export function startAnchorPick({ root, uid, key, ticker, label, exitDrawing, onDone }) {
  const chart = root._stockChart;
  if (!chart) return;
  if (root._anchorPick) root._anchorPick.cancel();
  if (exitDrawing) exitDrawing();
  const hint = document.createElement("div");
  hint.className = "stock-chart-pick-hint";
  hint.setAttribute("role", "status");
  hint.textContent = `在 K 线上点一下，选择 ${label} 的起点（Esc 取消）`;
  root.append(hint);
  root.classList.add("is-picking-anchor");
  const dates = rowDates(root);
  const cleanup = () => {
    chart.unsubscribeClick(onClick);
    document.removeEventListener("keydown", onKey, true);
    hint.remove();
    root.classList.remove("is-picking-anchor");
    if (root._anchorPick === pick) root._anchorPick = null;
  };
  const onClick = (param) => {
    // 只认真实 K 线（不认右侧预留的未来空白日期）
    if (!param || !param.time || !dates.has(String(param.time))) return;
    cleanup();
    setIndicatorAnchor(uid, ticker, key, dateToUnix(String(param.time)));
    onDone();
  };
  const onKey = (event) => {
    if (event.key !== "Escape") return;
    event.preventDefault();
    event.stopPropagation();
    cleanup();
  };
  const pick = { cancel: cleanup };
  root._anchorPick = pick;
  chart.subscribeClick(onClick);
  document.addEventListener("keydown", onKey, true);
}

// ---------- 起点小旗子 ----------
// descriptors：indicator-renderer 返回的指标描述，带 anchors: [{ key, date, color, isDefault }]
export function renderAnchorFlags({ root, chart, canvas, descriptors, onChange }) {
  if (typeof root._anchorFlagsCleanup === "function") root._anchorFlagsCleanup();
  root._anchorFlagsCleanup = null;
  root.querySelector("[data-stock-chart-anchor-flags]")?.remove();
  const flags = [];
  descriptors.forEach((item) => (item.anchors || []).forEach((anchor) => flags.push({ item, anchor })));
  if (!flags.length) return;

  const layer = document.createElement("div");
  layer.className = "stock-chart-anchor-flags";
  layer.dataset.stockChartAnchorFlags = "";
  root.append(layer);
  const rows = root._plottedRows || [];
  const rowByDate = new Map(rows.map((row) => [String(row.trade_date), row]));
  const timeScale = chart.timeScale();

  // 旗子固定在主图最底下一排（和 TradingView 的事件标记一样），
  // 不放在 K 线正下方，免得和买卖点 B/S 标记叠在一起。
  const placeAt = (element, date) => {
    const x = timeScale.timeToCoordinate(date);
    const paneHeight = chart.panes()[0]?.getHeight?.() ?? canvas.clientHeight;
    if (x === null || !rowByDate.has(date) || x < 0 || x > canvas.clientWidth) { element.hidden = true; return; }
    element.hidden = false;
    element.style.left = `${canvas.offsetLeft + x}px`;
    element.style.top = `${canvas.offsetTop + paneHeight - 22}px`;
  };

  const elements = flags.map(({ item, anchor }) => {
    const flag = document.createElement("button");
    flag.type = "button";
    flag.className = `stock-chart-anchor-flag${anchor.isDefault ? " is-default" : ""}`;
    flag.style.color = anchor.color;
    flag.innerHTML = FLAG_SVG;
    const name = item.label.split(" ")[0];
    const describe = (date) => `${name} 起点：${date}${anchor.isDefault ? "（默认起点，拖动或点图例 ⚑ 重新选）" : "（按住左右拖动可以改起点）"}`;
    flag.title = describe(anchor.date);
    flag.setAttribute("aria-label", flag.title);
    let currentDate = anchor.date;
    flag.addEventListener("pointerdown", (event) => {
      event.preventDefault();
      event.stopPropagation();
      flag.setPointerCapture(event.pointerId);
      flag.classList.add("is-dragging");
      const rect = canvas.getBoundingClientRect();
      const move = (moveEvent) => {
        const time = timeScale.coordinateToTime(moveEvent.clientX - rect.left);
        if (time && rowByDate.has(String(time))) {
          currentDate = String(time);
          placeAt(flag, currentDate);
          flag.title = describe(currentDate);
        }
      };
      const up = () => {
        flag.removeEventListener("pointermove", move);
        flag.removeEventListener("pointerup", up);
        flag.removeEventListener("pointercancel", up);
        flag.classList.remove("is-dragging");
        if (currentDate !== anchor.date) onChange(item.uid, anchor.key, currentDate);
      };
      flag.addEventListener("pointermove", move);
      flag.addEventListener("pointerup", up);
      flag.addEventListener("pointercancel", up);
    });
    layer.append(flag);
    return { flag, date: () => currentDate };
  });

  const positionAll = () => elements.forEach(({ flag, date }) => { if (!flag.classList.contains("is-dragging")) placeAt(flag, date()); });
  positionAll();
  requestAnimationFrame(positionAll);
  timeScale.subscribeVisibleLogicalRangeChange(positionAll);
  const observer = new ResizeObserver(() => requestAnimationFrame(positionAll));
  observer.observe(canvas);
  // 拖价格轴缩放时图表库没有事件，和画线一样靠按住鼠标移动时重新定位
  const onDrag = (event) => { if (event.buttons === 1) positionAll(); };
  canvas.addEventListener("mousemove", onDrag);
  root._anchorFlagsCleanup = () => {
    timeScale.unsubscribeVisibleLogicalRangeChange(positionAll);
    observer.disconnect();
    canvas.removeEventListener("mousemove", onDrag);
  };
  root._positionAnchorFlags = positionAll;
}
