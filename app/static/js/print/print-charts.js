import { drawStockChart } from "../chart-core.js";

// Same drawStockChart used by 专业看盘/个股跟踪 -- reused as-is so the PDF's
// candles/买卖点标记 look identical to the live app, just without any of
// the interactive toolbar (window presets, EMA/MACD toggles) this static
// export has no use for.
document.querySelectorAll("[data-stock-chart]").forEach((root) => {
  drawStockChart(root);
});

// pdf_render.py waits for every chart root to carry this before printing --
// drawStockChart's own createChart/setData calls return before Lightweight
// Charts has actually painted a frame, so printing right after would risk
// capturing a still-blank canvas. Two rAFs is the standard "let a real
// render cycle complete" trick.
requestAnimationFrame(() => {
  requestAnimationFrame(() => {
    document.querySelectorAll("[data-stock-chart]").forEach((root) => {
      root.dataset.chartReady = "true";
    });
  });
});
