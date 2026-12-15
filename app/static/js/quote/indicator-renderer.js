// 通用指标画图程序：任何按 Quant Terminal 格式定义的指标（主图叠加或副图），
// 都按它的 outputs 声明画成线或柱子，levels 画成虚线参考线，markers 画到 K 线上，
// barColors 给 K 线改色。chart-core.js 只在专业看盘页（data-stock-chart-terminal）
// 按需加载这个模块。
import { getIndicatorDef, computeIndicator, indicatorLabel, indicatorDefaults, listIndicatorsForMenu } from "./indicator-registry.js";
import { localName, localShort, localOutputLabel } from "./indicator-i18n.js";
import { resolveAnchors } from "./indicator-anchors.js";

export { getIndicatorDef, indicatorLabel, indicatorDefaults, listIndicatorsForMenu, localName };


// 我们的 K 线行情用 "YYYY-MM-DD" 字符串当时间；指标库内部按 Unix 秒处理（算周期、
// 分时段），所以喂给它的是 UTC 零点的秒数，算完再按下标/时间映射回日期字符串。
function toBars(rows) {
  return rows.map((row) => ({
    time: Math.round(Date.parse(`${row.trade_date}T00:00:00Z`) / 1000),
    open: Number(row.open), high: Number(row.high), low: Number(row.low), close: Number(row.close),
    volume: Number(row.volume || 0),
  }));
}

// 有的指标会画到最新一根 K 线右边（一目均衡表的先行带往前推 26 根），
// 超出部分落在图表右侧预留的未来空白日期上。
function seriesPoints(rows, values, colors, futureDates) {
  const points = [];
  for (let index = 0; index < values.length; index += 1) {
    const time = index < rows.length ? rows[index].trade_date : futureDates[index - rows.length];
    if (!time) break;
    const value = values[index];
    if (!Number.isFinite(value)) {
      if (index < rows.length) points.push({ time });
      continue;
    }
    points.push(colors && colors[index] ? { time, value, color: colors[index] } : { time, value });
  }
  return points;
}

/**
 * specs: [{ uid, id, params, hidden, paneKey? }]
 * 返回 { descriptors, nextPane }：descriptors 给图例用，
 *   { uid, def, label, paneIndex(0=主图, null=隐藏/出错), hidden, error, outputs:[{label,color,digits,values}] }
 */
export function renderIndicators({ chart, library, rows, candles, specs, startPane, levelColor, futureDates = [], ticker = "", defaultAnchorDate = null }) {
  const bars = toBars(rows);
  const dateByUnix = new Map(bars.map((bar, index) => [bar.time, rows[index].trade_date]));
  const descriptors = [];
  const markers = [];
  const barColors = new Map();
  let pane = startPane;

  for (const spec of specs) {
    const def = getIndicatorDef(spec.id);
    if (!def) continue;
    // 有起点日期参数的指标（锚定 VWAP）：按当前股票取起点，没选过就用默认起点。
    const { params: calcParams, anchors } = resolveAnchors(def, spec.params, { ticker, defaultDate: defaultAnchorDate, rows });
    const label = anchors.length ? `${localShort(def)} ${anchors[0].date.slice(5)}` : indicatorLabel(def, spec.params);
    const base = { uid: spec.uid, spec, def, label, paneIndex: null, hidden: !!spec.hidden, error: null, outputs: [], anchors: [], hasAnchors: anchors.length > 0 || def.inputs?.some((input) => input.type === "time") };
    if (spec.hidden || !rows.length) { descriptors.push(base); continue; }
    let result;
    try {
      result = computeIndicator(def, bars, calcParams) || {};
    } catch (error) {
      descriptors.push({ ...base, error: error.message || String(error) });
      continue;
    }
    const outs = (def.outputs || []).filter((out) => Array.isArray(result[out.key]));
    const hasMarks = (Array.isArray(result.markers) && result.markers.length) || Array.isArray(result.barColors);
    if (!outs.length && !hasMarks) {
      descriptors.push({ ...base, error: "这个指标没有可画的线（可能需要分钟级数据）" });
      continue;
    }
    // 只在 K 线上打标记/改颜色、没有线的指标（K 线形态、分形……）也算主图指标。
    const paneIndex = def.overlay || !outs.length ? 0 : pane++;
    const merged = { ...indicatorDefaults(def), ...calcParams };
    const created = [];
    outs.forEach((out) => {
      const common = {
        color: out.color,
        priceLineVisible: false,
        lastValueVisible: paneIndex > 0,
        crosshairMarkerVisible: false,
        title: "",
        ...(def.noAutoscale ? { autoscaleInfoProvider: () => null } : {}),
        ...(def.volumeFormat ? { priceFormat: { type: "volume" } } : {}),
      };
      const series = out.kind === "histogram"
        ? chart.addSeries(library.HistogramSeries, common, paneIndex)
        : chart.addSeries(library.LineSeries, {
          ...common,
          lineWidth: out.lineWidth || 1,
          ...(out.dots ? { lineVisible: false, pointMarkersVisible: true, pointMarkersRadius: 1.5 } : {}),
        }, paneIndex);
      series.setData(seriesPoints(rows, result[out.key], out.kind === "histogram" ? result.colors : null, futureDates));
      created.push(series);
    });
    if (paneIndex > 0 && created[0]) {
      (def.levels || []).forEach((level) => {
        created[0].createPriceLine({ price: level, color: levelColor, lineWidth: 1, lineStyle: library.LineStyle.Dashed, axisLabelVisible: false });
      });
    }
    (result.markers || []).forEach((marker) => {
      const time = dateByUnix.get(marker.time);
      if (time) markers.push({ ...marker, time });
    });
    if (Array.isArray(result.barColors)) {
      result.barColors.forEach((color, index) => { if (color && rows[index]) barColors.set(rows[index].trade_date, color); });
    }
    descriptors.push({
      ...base,
      paneIndex,
      outputs: outs.map((out) => ({ label: localOutputLabel(def, out, merged), color: out.color, digits: out.digits ?? 2, values: result[out.key] })),
      anchors: anchors.map((anchor) => ({ ...anchor, color: outs[0]?.color || "#f5b84b" })),
    });
  }

  if (markers.length && typeof library.createSeriesMarkers === "function") {
    markers.sort((a, b) => String(a.time).localeCompare(String(b.time)));
    library.createSeriesMarkers(candles, markers);
  }
  return { descriptors, barColors, nextPane: pane };
}
