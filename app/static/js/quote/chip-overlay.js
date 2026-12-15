// 筹码分布叠加层：主图右侧（价格刻度左边）横向画筹码柱，和同花顺一样
// 收盘价以下（获利盘）红色、以上（套牢盘）蓝色，黄线是平均成本；
// 右上角小框显示获利比例、平均成本、90%/70% 成本区间和集中度。
// 鼠标在哪一天就显示哪一天的筹码，鼠标移开回到最新一天。
import { computeChipDistribution } from "./chip-distribution.js";

const PROFIT_COLOR = "rgba(239, 83, 80, 0.32)";
const TRAPPED_COLOR = "rgba(41, 98, 255, 0.24)";
const AVERAGE_COLOR = "#e0a800";

function lastIndexOnOrBefore(rows, date) {
  let found = -1;
  for (let index = 0; index < rows.length; index += 1) {
    if (String(rows[index].trade_date) <= date) found = index; else break;
  }
  return found;
}

const percent = (value) => `${(value * 100).toFixed(1)}%`;
const price = (value) => (Number.isFinite(value) ? value.toFixed(2) : "—");

export function createChipOverlay({ root, chart, candles, chartContainer, dailyRows, basis }) {
  root.querySelectorAll(".stock-chip-canvas, .stock-chip-stats").forEach((node) => node.remove());
  const surface = document.createElement("canvas");
  surface.className = "stock-chip-canvas";
  surface.setAttribute("aria-hidden", "true");
  const stats = document.createElement("div");
  stats.className = "stock-chip-stats";
  root.append(surface, stats);

  // 统计框贴在主图右上角（价格刻度左边）。不管是"正在估算"、出错还是正常显示，
  // 都先摆到这里——不设位置的话它会停在左上角，压住股票名称那一行。
  const positionStats = () => {
    const plotWidth = chart.timeScale().width();
    stats.style.left = `${chartContainer.offsetLeft + Math.max(0, plotWidth - stats.offsetWidth - 8)}px`;
    stats.style.top = `${chartContainer.offsetTop + 8}px`;
  };

  if (!basis?.ok) {
    surface.hidden = true;
    stats.innerHTML = `<b>筹码分布</b><span>${basis?.error || "正在估算流通股本…"}</span>`;
    // 图表刚建好时宽度可能还是 0：先摆一次，排好版后、尺寸变化时再摆。
    positionStats();
    let pendingFrame = requestAnimationFrame(() => { pendingFrame = requestAnimationFrame(positionStats); });
    const pendingObserver = new ResizeObserver(positionStats);
    pendingObserver.observe(chartContainer);
    return {
      update() {},
      redraw: positionStats,
      destroy() {
        cancelAnimationFrame(pendingFrame);
        pendingObserver.disconnect();
        surface.remove();
        stats.remove();
      },
    };
  }

  const cache = new Map();
  let currentDate = null;

  const distributionFor = (date) => {
    const endIndex = date ? lastIndexOnOrBefore(dailyRows, date) : dailyRows.length - 1;
    if (endIndex < 0) return null;
    if (!cache.has(endIndex)) {
      if (cache.size > 300) cache.clear();
      cache.set(endIndex, computeChipDistribution(dailyRows, endIndex, basis.shares));
    }
    return cache.get(endIndex);
  };

  const renderStats = (result) => {
    if (!result) { stats.innerHTML = "<b>筹码分布</b><span>数据不够</span>"; return; }
    const { profitRatio, averageCost, range90, range70 } = result.stats;
    stats.innerHTML = `
      <b>筹码分布 <small>${result.date}</small></b>
      <span><i>获利比例</i><em class="up">${percent(profitRatio)}</em></span>
      <span><i>平均成本</i><em class="avg">${price(averageCost)}</em></span>
      <span><i>90%成本</i><em>${price(range90.low)}–${price(range90.high)}</em></span>
      <span><i>集中度</i><em>${percent(range90.concentration)}</em></span>
      <span><i>70%成本</i><em>${price(range70.low)}–${price(range70.high)}</em></span>
      <span><i>集中度</i><em>${percent(range70.concentration)}</em></span>
      <small class="stock-chip-note" title="同花顺接口没有股本数据：流通股本 ≈ 市净率 × 净资产 ÷ 收盘价（${basis.report_date || "最新"} 报表）。次新股、限售股多的股票换手率会偏低。">股本为估算值 ⓘ</small>`;
  };

  const draw = () => {
    const result = distributionFor(currentDate);
    renderStats(result);
    const panes = chart.panes();
    const paneHeight = panes[0]?.getHeight?.() || 0;
    const plotWidth = chart.timeScale().width();
    positionStats();
    if (!result || !paneHeight || !plotWidth) { surface.hidden = true; return; }
    surface.hidden = false;
    const width = Math.round(Math.min(220, plotWidth * 0.28));
    const ratio = window.devicePixelRatio || 1;
    surface.style.left = `${chartContainer.offsetLeft + plotWidth - width}px`;
    surface.style.top = `${chartContainer.offsetTop}px`;
    surface.style.width = `${width}px`;
    surface.style.height = `${paneHeight}px`;
    surface.width = Math.round(width * ratio);
    surface.height = Math.round(paneHeight * ratio);
    const context = surface.getContext("2d");
    context.setTransform(ratio, 0, 0, ratio, 0, 0);
    context.clearRect(0, 0, width, paneHeight);
    const maxWeight = Math.max(...result.weights);
    if (!(maxWeight > 0)) return;
    result.prices.forEach((binPrice, index) => {
      const weight = result.weights[index];
      if (!(weight > 0)) return;
      const top = candles.priceToCoordinate(binPrice + result.step / 2);
      const bottom = candles.priceToCoordinate(binPrice - result.step / 2);
      if (top === null || bottom === null) return;
      const y = Math.min(top, bottom);
      const height = Math.max(1, Math.abs(bottom - top) - 0.5);
      if (y > paneHeight || y + height < 0) return;
      const length = (weight / maxWeight) * (width - 6);
      context.fillStyle = binPrice <= result.close ? PROFIT_COLOR : TRAPPED_COLOR;
      context.fillRect(width - length, y, length, height);
    });
    const averageY = candles.priceToCoordinate(result.stats.averageCost);
    if (averageY !== null && averageY >= 0 && averageY <= paneHeight) {
      context.strokeStyle = AVERAGE_COLOR;
      context.lineWidth = 1;
      context.beginPath();
      context.moveTo(0, Math.round(averageY) + 0.5);
      context.lineTo(width, Math.round(averageY) + 0.5);
      context.stroke();
    }
  };

  let frame = 0;
  const schedule = () => {
    cancelAnimationFrame(frame);
    frame = requestAnimationFrame(draw);
  };
  const onRangeChange = () => schedule();
  chart.timeScale().subscribeVisibleLogicalRangeChange(onRangeChange);
  const resizeObserver = new ResizeObserver(schedule);
  resizeObserver.observe(chartContainer);
  // 首帧图表还没排好版，等两帧再画。
  requestAnimationFrame(() => requestAnimationFrame(draw));

  return {
    update(time) {
      // 每次鼠标移动都重画：价格刻度被拖动缩放时也要跟上（分布本身有缓存，重画很便宜）。
      currentDate = time === null || time === undefined ? null : String(time);
      schedule();
    },
    redraw: schedule,
    destroy() {
      cancelAnimationFrame(frame);
      resizeObserver.disconnect();
      try { chart.timeScale().unsubscribeVisibleLogicalRangeChange(onRangeChange); } catch (_) {}
      surface.remove();
      stats.remove();
    },
  };
}
