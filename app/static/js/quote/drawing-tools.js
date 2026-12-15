import { openSimilarSearchPanel } from "./watchlist.js";

export const SVG_NS = "http://www.w3.org/2000/svg";
export const TRENDLINE_COLORS = ["#f8b84e", "#ef5b69", "#36b37e", "#3bc6e8", "#a78bfa", "#e8eef7"];
export const TRENDLINE_WIDTHS = [1, 2, 3, 4];
// A note's own font size (its stroke-width equivalent, since notes have no
// stroke) -- small/medium/large. 11 is also the implicit size for every
// note saved before this field existed (font_size null/undefined), so it
// has to stay first and match .trendline-note-text's own hardcoded size.
export const TRENDLINE_FONT_SIZES = [11, 14, 18];
export const TRENDLINE_DEFAULT_FONT_SIZE = TRENDLINE_FONT_SIZES[0];
export const TRENDLINE_DEFAULT_COLOR = TRENDLINE_COLORS[0];
export const TRENDLINE_POINT_RADIUS = 4;
// Freehand brush stroke capture: only keep a new sample once the cursor has
// actually moved this many px since the last kept one (a slow drag would
// otherwise pile up near-duplicate points every mousemove tick for no visual
// gain), and cap the total regardless of how long a single drag runs — both
// bound the size of the JSON path this ends up persisting as a single query
// string param (see addTrendline), not just render cost.
export const BRUSH_MIN_STEP_PX = 4;
export const BRUSH_MAX_POINTS = 300;

// The current on-screen width of one bar, in px, at whatever zoom level the
// chart is at right now — measured fresh via two adjacent LOGICAL indices
// (a continuous, zoom-scaled coordinate space Lightweight Charts exposes
// specifically for this kind of custom pixel math) rather than trusting a
// cached/configured barSpacing option, so it stays correct immediately after
// a zoom/pan with no extra bookkeeping.
function estimateBarSpacingPx(timeScale, barX, logical) {
  const nextX = timeScale.logicalToCoordinate(logical + 1);
  if (nextX !== null) return Math.abs(nextX - barX) || 1;
  const prevX = timeScale.logicalToCoordinate(logical - 1);
  if (prevX !== null) return Math.abs(barX - prevX) || 1;
  return 8; // last-resort fallback, matches chart-core.js's configured default barSpacing
}

// A brush point is stored as [date, price, fraction] rather than plain
// [date, price] — "fraction" is this point's position across its own bar's
// width (-0.5..0.5, 0 = bar center). Lightweight Charts' time axis only has
// one slot per bar; converting a raw pixel straight through
// coordinateToTime()/timeToCoordinate() alone collapses every point sampled
// within the same few-px-wide bar column onto one identical x, which turns
// a smooth diagonal drag into a jagged vertical staircase once re-rendered.
// The fraction is what preserves the sub-bar horizontal position the user
// actually drew, while still anchoring to a stable absolute date (unlike a
// raw logical index, which shifts if older history gets prepended later).
export function pixelToBrushPoint(timeScale, candlesSeries, x, y) {
  const time = timeScale.coordinateToTime(x);
  const price = candlesSeries.coordinateToPrice(y);
  if (time === null || price === null) return null;
  const barX = timeScale.timeToCoordinate(time);
  if (barX === null) return [String(time), price, 0];
  const logical = timeScale.coordinateToLogical(barX);
  const barSpacingPx = estimateBarSpacingPx(timeScale, barX, logical);
  const fraction = Math.max(-0.5, Math.min(0.5, (x - barX) / barSpacingPx));
  return [String(time), price, Math.round(fraction * 1000) / 1000];
}

// The inverse of pixelToBrushPoint — re-projects a stored [date, price,
// fraction] point to a live pixel position, recomputing the current bar
// spacing fresh each call so it tracks pan/zoom exactly like every other
// kind's plain (date, price) points do.
export function brushPointToPixel(timeScale, candlesSeries, point) {
  const [date, price, fraction] = point;
  const barX = timeScale.timeToCoordinate(date);
  const y = candlesSeries.priceToCoordinate(Number(price));
  if (barX === null || y === null) return null;
  let x = barX;
  if (fraction) {
    const logical = timeScale.coordinateToLogical(barX);
    x = barX + fraction * estimateBarSpacingPx(timeScale, barX, logical);
  }
  return { x, y };
}
// A brand-new note's label defaults to sitting a bit to the right of its
// pin instead of stacked exactly on top of it — the two are meant to read
// as pin + callout from the very first frame, not as one overlapping blob
// the user then has to manually drag apart just to see the pin at all.
// Expressed in bars (see enterNoteDrawingMode), not pixels, so the gap
// comes out the same every time regardless of the sub-pixel spot inside
// its own bar the pin happened to be clicked at; NOTE_LABEL_DEFAULT_OFFSET_X
// only backstops the rare case where the pin's own date isn't found in the
// loaded bar list at all.
export const NOTE_LABEL_DEFAULT_OFFSET_BARS = 2;
export const NOTE_LABEL_DEFAULT_OFFSET_X = 16;
// A comfortable "looks like a real input box" floor for the note editor's
// shrink-to-fit width (see openNoteTextEditor) -- an empty/1-2-char box
// would otherwise measure far narrower than this, reading as broken rather
// than just short. enterNoteDrawingMode's placement gap is sized to clear
// this exact floor, so a fresh empty note doesn't start out covering its
// own pin either.
export const NOTE_EDITOR_MIN_WIDTH = 90;
// Two separate grouped toolbar slots share this same mechanism: trend
// line/channel/horizontal line under one "line tools" button, and price
// range/date range under one "range tools" button (each a main button plus
// a caret flyout to pick which of its own set to use, like TradingView's
// grouped tool buttons). Every group's own wrapper + label map is listed
// here; adding a future group only means adding one more entry.
export const LINE_TOOL_GROUPS = [
  {
    wrap: "[data-stock-line-tools]",
    labels: {
      trend: "画趋势线", channel: "平行通道", horizontal: "画水平线",
      "price-range": "价格范围", "date-range": "日期范围", "date-price-range": "日期和价格范围",
    },
  },
  { wrap: "[data-stock-note-tools]", labels: { text: "文字标注", note: "图钉笔记" } },
];
// Price Range / Date Range / Date and Price Range are persisted drawings,
// like trend/channel/horizontal — TradingView's own versions stay on the
// chart once drawn (two boundary lines + a double-headed arrow reading off
// the delta), not a one-shot measurement that vanishes on the next pan.
// They share the exact same root._trendlines / addTrendline persistence
// pipeline as every other line kind; only their on-screen shape differs.
export const RANGE_SHAPE_KINDS = ["price-range", "date-range", "date-price-range"];
// "note" (图钉笔记, a pin+connector anchored to a specific bar/price) and
// "text" (文字标注, a free-floating box with no anchor) render as the exact
// same DOM marker (pin/connector/text-box triplet, see renderNotes) and
// share point1/point2 -- "text" just never shows its pin/connector and
// never diverges point1 from point2, since it has nothing to anchor to.
export const NOTE_LIKE_KINDS = ["note", "text"];
export const RANGE_SHAPE_TOOL_BUTTON = {
  "price-range": "[data-stock-draw-price-range]",
  "date-range": "[data-stock-draw-date-range]",
  "date-price-range": "[data-stock-draw-date-price-range]",
};

// Keeps each group's main button label/pressed-state in sync with whichever
// of ITS OWN tools (if any) is the currently active root._drawingMode.
// Called from every relevant enter/exit function, so it always reflects the
// current state regardless of which group (or neither) is active.
export function syncLineToolsMainButton(root) {
  const panel = root.closest(".stock-history-panel") || root.parentElement;
  if (!panel) return;
  LINE_TOOL_GROUPS.forEach(({ wrap: wrapSelector, labels }) => {
    const wrap = panel.querySelector(wrapSelector);
    const mainButton = wrap ? wrap.querySelector("[data-stock-line-tools-main]") : null;
    if (!mainButton) return;
    const activeKind = Object.prototype.hasOwnProperty.call(labels, root._drawingMode) ? root._drawingMode : null;
    // Only the label span's text changes — mainButton.textContent would
    // also wipe out the LayUI down-icon rendered alongside it.
    const labelEl = mainButton.querySelector("[data-line-tool-label]");
    if (activeKind) {
      mainButton.dataset.tool = activeKind;
      if (labelEl) labelEl.textContent = labels[activeKind]; else mainButton.textContent = labels[activeKind];
      mainButton.classList.add("active");
      mainButton.setAttribute("aria-pressed", "true");
    } else {
      mainButton.classList.remove("active");
      mainButton.setAttribute("aria-pressed", "false");
      // Label/data-tool deliberately left as whichever tool was last active
      // in THIS group, so the next click on this group's main button
      // re-activates that same one.
    }
  });
}

// created_at comes from the server already in 北京时间 as an ISO string
// ("2026-11-21T01:52:56+08:00"), so the wall-clock parts are read straight
// off the string — no Date() round-trip through the viewer's own time zone.
// The year is dropped when it's the current 北京时间 year.
export function formatAnnotationCreatedAt(iso) {
  if (!iso || iso.length < 16) return "";
  const year = iso.slice(0, 4);
  const thisYear = new Intl.DateTimeFormat("en-CA", { timeZone: "Asia/Shanghai", year: "numeric" }).format(new Date());
  const day = year === thisYear ? iso.slice(5, 10) : iso.slice(0, 10);
  return `${day} ${iso.slice(11, 16)}`;
}

function withCreatedAt(text, iso) {
  const created = formatAnnotationCreatedAt(iso);
  if (!created) return text || "";
  return text ? `${text}\n创建于 ${created}` : `创建于 ${created}`;
}

export function formatTrendlineAxisDate(dateStr) {
  const parts = String(dateStr).split("-");
  if (parts.length !== 3) return String(dateStr);
  const [year, month, day] = parts;
  return `${Number(day)} ${Number(month)}月 '${year.slice(2)}`;
}

// Price Range / Date Range / Date and Price Range each need a shape built
// once (when the line's <g> is first constructed, or for the live preview
// while placing one) and then repositioned on every pan/zoom/resize — same
// two-phase split as everything else in this file. One pair of functions
// per concern, parameterized by kind, instead of three near-duplicate
// implementations. All three share the same bounding box (point1 -> point2,
// exactly like a trend line's own two points) with a soft tinted fill and
// no border stroke — only the boundary lines/arrow(s) drawn inside it
// differ:
//   - price-range: two horizontal boundary lines at the box's top/bottom,
//     with a single-headed vertical arrow (pointing the direction the
//     price actually moved) centered on the box.
//   - date-range: two vertical boundary lines at the box's left/right —
//     bounded by the box's own height, NOT the full pane — with a
//     single-headed horizontal arrow centered on the box. Neutral cyan,
//     not tinted red/green: it marks a span, not a gain/loss verdict.
//   - date-price-range: no boundary lines, just both arrows at once.
// Every visible stroke also gets its own invisible, fat-stroked companion
// with class "trendline-hit" (same convention as a plain trend line's own
// single hit line) so clicking ANY of a shape's boundary lines or arrows
// selects it — not just a lucky click on the empty diagonal between its
// two corners. The axis highlight + boundary price/date labels are NOT
// part of this shape at all — those reuse the exact same selected-only
// mechanism every other line kind already goes through (see
// positionTrendlines), so they only show up while the shape is selected.
export function buildRangeShapeChildren(g, kind) {
  const fill = document.createElementNS(SVG_NS, "rect");
  fill.setAttribute("class", "range-fill");
  g.appendChild(fill);
  if (kind === "date-price-range") {
    ["price", "date"].forEach((role) => {
      const shaft = document.createElementNS(SVG_NS, "line");
      shaft.setAttribute("class", "range-arrow-shaft");
      shaft.dataset.role = role;
      const head = document.createElementNS(SVG_NS, "polyline");
      head.setAttribute("class", "range-arrow-head");
      head.dataset.role = role;
      const hit = document.createElementNS(SVG_NS, "line");
      hit.setAttribute("class", "trendline-hit");
      hit.dataset.hitRole = role;
      g.append(shaft, head, hit);
    });
    return;
  }
  const lineA = document.createElementNS(SVG_NS, "line");
  lineA.setAttribute("class", "range-boundary-line");
  lineA.dataset.role = "a";
  const lineB = document.createElementNS(SVG_NS, "line");
  lineB.setAttribute("class", "range-boundary-line");
  lineB.dataset.role = "b";
  const shaft = document.createElementNS(SVG_NS, "line");
  shaft.setAttribute("class", "range-arrow-shaft");
  const head = document.createElementNS(SVG_NS, "polyline");
  head.setAttribute("class", "range-arrow-head");
  const hitA = document.createElementNS(SVG_NS, "line");
  hitA.setAttribute("class", "trendline-hit");
  hitA.dataset.hitRole = "a";
  const hitB = document.createElementNS(SVG_NS, "line");
  hitB.setAttribute("class", "trendline-hit");
  hitB.dataset.hitRole = "b";
  const hitShaft = document.createElementNS(SVG_NS, "line");
  hitShaft.setAttribute("class", "trendline-hit");
  hitShaft.dataset.hitRole = "shaft";
  g.append(lineA, lineB, shaft, head, hitA, hitB, hitShaft);
}

// A single-headed chevron at (ex, ey) pointing along +/-x (axis="horizontal")
// or +/-y (axis="vertical"), matching whichever direction the drag actually
// went — TradingView's own range tools never arrow both ends, only the one
// the cursor moved toward.
export function arrowHeadPoints(axis, ex, ey, pointingPositive) {
  if (axis === "vertical") {
    return pointingPositive
      ? `${ex - 4},${ey - 7} ${ex},${ey} ${ex + 4},${ey - 7}`
      : `${ex - 4},${ey + 7} ${ex},${ey} ${ex + 4},${ey + 7}`;
  }
  return pointingPositive
    ? `${ex - 7},${ey - 4} ${ex},${ey} ${ex - 7},${ey + 4}`
    : `${ex + 7},${ey - 4} ${ex},${ey} ${ex + 7},${ey + 4}`;
}

// Positions/tints every child built above from raw pixel coordinates
// (x1,y1,x2,y2 are point1 -> point2, in original drag order — not sorted —
// so the arrow can point the way the drag actually went) and returns
// {midX, labelY}: where the readout label should sit, centered horizontally
// on the shape and just above its top edge, never blocking the candles
// underneath it. All three kinds share the same bounding box (the fill),
// bounded by the drag's own x AND y extent — a date-range shape does NOT
// span the full pane height, same as a price-range shape doesn't span the
// full width.
export function positionRangeShapeChildren(g, kind, x1, y1, x2, y2, up) {
  const tinted = kind !== "date-range";
  const cls = tinted ? (up ? "up" : "down") : "neutral";
  const yTop = Math.min(y1, y2), yBottom = Math.max(y1, y2);
  const xLeft = Math.min(x1, x2), xRight = Math.max(x1, x2);

  const fill = g.querySelector(".range-fill");
  if (fill) {
    fill.setAttribute("x", String(xLeft));
    fill.setAttribute("y", String(yTop));
    fill.setAttribute("width", String(xRight - xLeft));
    fill.setAttribute("height", String(yBottom - yTop));
    fill.setAttribute("class", `range-fill ${cls}`);
  }

  // Every visible line gets a same-position, fat-invisible-stroke twin with
  // class "trendline-hit" so clicking the line itself (not just the empty
  // diagonal between the two corners) selects the shape.
  const mirrorHit = (hit, visible) => {
    if (!hit || !visible) return;
    hit.setAttribute("x1", visible.getAttribute("x1")); hit.setAttribute("y1", visible.getAttribute("y1"));
    hit.setAttribute("x2", visible.getAttribute("x2")); hit.setAttribute("y2", visible.getAttribute("y2"));
  };

  if (kind === "price-range") {
    const cx = (xLeft + xRight) / 2;
    const lineA = g.querySelector('.range-boundary-line[data-role="a"]');
    const lineB = g.querySelector('.range-boundary-line[data-role="b"]');
    const shaft = g.querySelector(".range-arrow-shaft");
    const head = g.querySelector(".range-arrow-head");
    [lineA, lineB].forEach((el) => el && el.setAttribute("class", `range-boundary-line ${cls}`));
    if (shaft) shaft.setAttribute("class", `range-arrow-shaft ${cls}`);
    if (head) head.setAttribute("class", `range-arrow-head ${cls}`);
    if (lineA) { lineA.setAttribute("x1", xLeft); lineA.setAttribute("y1", yTop); lineA.setAttribute("x2", xRight); lineA.setAttribute("y2", yTop); }
    if (lineB) { lineB.setAttribute("x1", xLeft); lineB.setAttribute("y1", yBottom); lineB.setAttribute("x2", xRight); lineB.setAttribute("y2", yBottom); }
    if (shaft) { shaft.setAttribute("x1", cx); shaft.setAttribute("y1", y1); shaft.setAttribute("x2", cx); shaft.setAttribute("y2", y2); }
    if (head) head.setAttribute("points", arrowHeadPoints("vertical", cx, y2, y2 >= y1));
    mirrorHit(g.querySelector('.trendline-hit[data-hit-role="a"]'), lineA);
    mirrorHit(g.querySelector('.trendline-hit[data-hit-role="b"]'), lineB);
    mirrorHit(g.querySelector('.trendline-hit[data-hit-role="shaft"]'), shaft);
    return { midX: cx, labelY: yTop - 16 };
  }

  if (kind === "date-range") {
    const cy = (yTop + yBottom) / 2;
    const lineA = g.querySelector('.range-boundary-line[data-role="a"]');
    const lineB = g.querySelector('.range-boundary-line[data-role="b"]');
    const shaft = g.querySelector(".range-arrow-shaft");
    const head = g.querySelector(".range-arrow-head");
    [lineA, lineB].forEach((el) => el && el.setAttribute("class", `range-boundary-line ${cls}`));
    if (shaft) shaft.setAttribute("class", `range-arrow-shaft ${cls}`);
    if (head) head.setAttribute("class", `range-arrow-head ${cls}`);
    if (lineA) { lineA.setAttribute("x1", xLeft); lineA.setAttribute("y1", yTop); lineA.setAttribute("x2", xLeft); lineA.setAttribute("y2", yBottom); }
    if (lineB) { lineB.setAttribute("x1", xRight); lineB.setAttribute("y1", yTop); lineB.setAttribute("x2", xRight); lineB.setAttribute("y2", yBottom); }
    if (shaft) { shaft.setAttribute("x1", x1); shaft.setAttribute("y1", cy); shaft.setAttribute("x2", x2); shaft.setAttribute("y2", cy); }
    if (head) head.setAttribute("points", arrowHeadPoints("horizontal", x2, cy, x2 >= x1));
    mirrorHit(g.querySelector('.trendline-hit[data-hit-role="a"]'), lineA);
    mirrorHit(g.querySelector('.trendline-hit[data-hit-role="b"]'), lineB);
    mirrorHit(g.querySelector('.trendline-hit[data-hit-role="shaft"]'), shaft);
    return { midX: (xLeft + xRight) / 2, labelY: yTop - 16 };
  }

  // date-price-range: a vertical (price) arrow centered on the box's own
  // x-midpoint and a horizontal (date) arrow centered on its own
  // y-midpoint — two perpendicular, centered arrows, not a diagonal.
  const priceShaft = g.querySelector('.range-arrow-shaft[data-role="price"]');
  const priceHead = g.querySelector('.range-arrow-head[data-role="price"]');
  const dateShaft = g.querySelector('.range-arrow-shaft[data-role="date"]');
  const dateHead = g.querySelector('.range-arrow-head[data-role="date"]');
  const cx = (x1 + x2) / 2, cy = (y1 + y2) / 2;
  if (priceShaft) { priceShaft.setAttribute("class", `range-arrow-shaft ${cls}`); priceShaft.setAttribute("x1", cx); priceShaft.setAttribute("y1", y1); priceShaft.setAttribute("x2", cx); priceShaft.setAttribute("y2", y2); }
  if (priceHead) { priceHead.setAttribute("class", `range-arrow-head ${cls}`); priceHead.setAttribute("points", arrowHeadPoints("vertical", cx, y2, y2 >= y1)); }
  if (dateShaft) { dateShaft.setAttribute("class", `range-arrow-shaft ${cls}`); dateShaft.setAttribute("x1", x1); dateShaft.setAttribute("y1", cy); dateShaft.setAttribute("x2", x2); dateShaft.setAttribute("y2", cy); }
  if (dateHead) { dateHead.setAttribute("class", `range-arrow-head ${cls}`); dateHead.setAttribute("points", arrowHeadPoints("horizontal", x2, cy, x2 >= x1)); }
  mirrorHit(g.querySelector('.trendline-hit[data-hit-role="price"]'), priceShaft);
  mirrorHit(g.querySelector('.trendline-hit[data-hit-role="date"]'), dateShaft);
  return { midX: cx, labelY: Math.min(y1, y2) - 16 };
}

// The little always-on readout above the shape — price diff/pct, trading
// day count, or (for the combined tool) both together.
export function computeRangeShapeReadout(root, kind, time1, time2, price1, price2) {
  const up = price2 >= price1;
  if (kind === "date-range") {
    const days = countTradingDaysBetween(root, time1, time2);
    return { text: `${days} 个交易日`, up, tinted: false };
  }
  const diff = price2 - price1;
  const pct = price1 ? (diff / price1) * 100 : 0;
  const priceText = `${diff >= 0 ? "+" : ""}${diff.toFixed(2)}（${pct >= 0 ? "+" : ""}${pct.toFixed(2)}%）`;
  if (kind === "price-range") return { text: priceText, up, tinted: true };
  const days = countTradingDaysBetween(root, time1, time2);
  return { text: `${priceText} · ${days} 个交易日`, up, tinted: true };
}

// The tint's actual CSS color, as a value usable in inline styles (the
// axis-point labels below are plain HTML divs, not SVG, so they can't just
// take a class the way the shape's own SVG children do).
export function rangeShapeTintColor(cls) {
  if (cls === "up") return "var(--red)";
  if (cls === "down") return "var(--green)";
  return "var(--cyan)";
}

export function getRangeShapeLabelMap(root) {
  if (!root._rangeShapeLabels) root._rangeShapeLabels = new Map();
  return root._rangeShapeLabels;
}

export function updateRangeShapeLabels(root, canvas, entries) {
  const map = getRangeShapeLabelMap(root);
  if (!canvas) { map.forEach((label) => { label.style.display = "none"; }); return; }
  const seen = new Set();
  entries.forEach((entry) => {
    seen.add(entry.id);
    let label = map.get(entry.id);
    if (!label) {
      label = document.createElement("div");
      label.className = "range-shape-label";
      root.appendChild(label);
      map.set(entry.id, label);
    }
    label.textContent = entry.text;
    label.classList.toggle("up", entry.tinted && entry.up);
    label.classList.toggle("down", entry.tinted && !entry.up);
    label.classList.toggle("neutral", !entry.tinted);
    label.style.left = `${canvas.offsetLeft + entry.x}px`;
    label.style.top = `${canvas.offsetTop + entry.y}px`;
    label.style.display = "";
  });
  map.forEach((label, id) => {
    if (!seen.has(id)) { label.remove(); map.delete(id); }
  });
}

// Each trendline is a <g> holding a fat invisible "hit" line (for an easy
// click/drag target), the visible line on top of it in the line's own
// color/width, and a circle at each endpoint — small and decorative normally,
// enlarged into draggable handles once the line is selected (see
// updateTrendlineSelectionVisuals). All four are re-projected from
// (date, price) to pixels on every pan/zoom/resize by positionTrendlines,
// the same way execution markers track the chart.
export function renderTrendlines(root, chart, candles, svg) {
  svg.querySelectorAll("g[data-trendline-id]").forEach((g) => g.remove());
  (root._trendlines || []).filter((line) => !NOTE_LIKE_KINDS.includes(line.kind)).forEach((line) => {
    const g = document.createElementNS(SVG_NS, "g");
    g.dataset.trendlineId = line.id;
    const isChannel = line.kind === "channel";
    const isRangeShape = RANGE_SHAPE_KINDS.includes(line.kind);
    const isBrush = line.kind === "brush";
    const color = line.color || TRENDLINE_DEFAULT_COLOR;

    // A channel's shaded band sits under everything else, so it's appended
    // first — SVG paints later siblings on top of earlier ones.
    if (isChannel) {
      const fill = document.createElementNS(SVG_NS, "polygon");
      fill.setAttribute("class", "channel-fill");
      fill.setAttribute("fill", color);
      g.appendChild(fill);
    }

    // A brush's hit target has to trace the same freehand shape as the
    // stroke itself (positionTrendlines sets an identical "d" on both, just
    // a much fatter invisible stroke-width via CSS) — a straight <line> hit
    // the way every other kind uses would only be clickable along the
    // chord between the stroke's first and last point, not along the
    // actual hand-drawn curve.
    const hit = document.createElementNS(SVG_NS, isBrush ? "path" : "line");
    hit.setAttribute("class", "trendline-hit");
    hit.dataset.hitRole = "main";
    if (isBrush) hit.setAttribute("fill", "none");
    g.appendChild(hit);

    if (isRangeShape) {
      // Its own shape (boundary lines + arrow, or a measure-style rect) is
      // built once here and repositioned by positionTrendlines below — it
      // ignores the line's own color/width, same as the Measure tool: it's
      // always tinted by direction (or neutral for date-range), never a
      // free-pick color, so there's nothing to set from `color`/`line.width`
      // at construction time.
      buildRangeShapeChildren(g, line.kind);
    } else if (isChannel) {
      // Each boundary is drawn as two segments with a gap between them (only
      // opened up while selected) so the width-square handle at the midpoint
      // reads as sitting on top of the line rather than the line visibly
      // running straight through its hollow center.
      ["channel-main-a", "channel-main-b"].forEach((segClass) => {
        const seg = document.createElementNS(SVG_NS, "line");
        seg.setAttribute("class", `trendline-visible ${segClass}`);
        seg.setAttribute("stroke", color);
        seg.setAttribute("stroke-width", String(line.width || 2));
        g.appendChild(seg);
      });
      ["channel-second-a", "channel-second-b"].forEach((segClass) => {
        const seg = document.createElementNS(SVG_NS, "line");
        seg.setAttribute("class", `trendline-visible channel-line2 ${segClass}`);
        seg.setAttribute("stroke", color);
        seg.setAttribute("stroke-width", String(line.width || 2));
        g.appendChild(seg);
      });
      // The main hit-target above only covers point1/point2 (the first
      // boundary) — without a second one sized to point3/point4, only the
      // top line of the channel could actually be clicked to select/drag it,
      // even though the bottom boundary looks just as clickable.
      const secondHit = document.createElementNS(SVG_NS, "line");
      secondHit.setAttribute("class", "trendline-hit");
      secondHit.dataset.hitRole = "second";
      g.appendChild(secondHit);
      const midline = document.createElementNS(SVG_NS, "line");
      midline.setAttribute("class", "channel-midline");
      midline.setAttribute("stroke", color);
      g.appendChild(midline);
    } else if (isBrush) {
      const visible = document.createElementNS(SVG_NS, "path");
      visible.setAttribute("class", "trendline-visible brush-stroke");
      visible.setAttribute("fill", "none");
      visible.setAttribute("stroke", color);
      visible.setAttribute("stroke-width", String(line.width || 2));
      visible.setAttribute("stroke-linecap", "round");
      visible.setAttribute("stroke-linejoin", "round");
      g.appendChild(visible);
    } else {
      const visible = document.createElementNS(SVG_NS, "line");
      visible.setAttribute("class", "trendline-visible");
      visible.setAttribute("stroke", color);
      visible.setAttribute("stroke-width", String(line.width || 2));
      g.appendChild(visible);
    }

    // A brush stroke has no discrete endpoints to drag (its whole shape
    // moves together, see beginTrendlineBodyDrag) — no point handles at all,
    // rather than two dead ones sitting at the stroke's first/last sample.
    const points = [];
    if (!isBrush) {
      const point1 = document.createElementNS(SVG_NS, "circle");
      point1.setAttribute("class", "trendline-point");
      point1.dataset.handle = "1";
      const point2 = document.createElementNS(SVG_NS, "circle");
      point2.setAttribute("class", "trendline-point");
      point2.dataset.handle = "2";
      points.push(point1, point2);
    }
    // A channel has 4 corner handles, paired into two edges: point1+point3
    // share a date (the "left" edge) and point2+point4 share a date (the
    // "right" edge). Dragging either circle on an edge moves both points of
    // that edge together, so the channel is always a true parallelogram —
    // same length, same slope on both lines — never a free-floating corner.
    if (isChannel) {
      const point3 = document.createElementNS(SVG_NS, "circle");
      point3.setAttribute("class", "trendline-point");
      point3.dataset.handle = "3";
      const point4 = document.createElementNS(SVG_NS, "circle");
      point4.setAttribute("class", "trendline-point");
      point4.dataset.handle = "4";
      points.push(point3, point4);
    }
    points.forEach((point) => {
      point.setAttribute("fill", "none");
      point.setAttribute("stroke", color);
      point.setAttribute("stroke-width", "2");
    });
    g.append(...points);
    // Two square handles, one at the midpoint of each boundary line — drag
    // either one straight up/down to translate that whole line (both its
    // endpoints together) closer to or further from the other, adjusting
    // the channel's width without touching its length or slope.
    if (isChannel) {
      const widthMain = document.createElementNS(SVG_NS, "rect");
      widthMain.setAttribute("class", "channel-width-handle");
      widthMain.dataset.handle = "main";
      const widthSecond = document.createElementNS(SVG_NS, "rect");
      widthSecond.setAttribute("class", "channel-width-handle");
      widthSecond.dataset.handle = "second";
      [widthMain, widthSecond].forEach((handle) => {
        handle.setAttribute("width", "9");
        handle.setAttribute("height", "9");
        handle.setAttribute("fill", "none");
        handle.setAttribute("stroke", color);
        handle.setAttribute("stroke-width", "2");
      });
      g.append(widthMain, widthSecond);
    }
    wireTrendlineInteractions(root, g, line.id);
    svg.appendChild(g);
  });
  updateTrendlineSelectionVisuals(root, svg);
  renderNotes(root);
}

// Where a line's text annotation sits: a fixed distance perpendicular to
// the line (not just "above the topmost point", which for a steep line
// could be far from the line itself), rotated to match its slope — flat for
// a horizontal line, angled for a trend line. Shared by the rendered label
// (positionTrendlines) and the inline editor's own position (editLineText)
// so the input box you type into is never at a different angle/spot than
// the label that results from it.
export function lineLabelPlacement(x1, y1, x2, y2, offset = 12) {
  const dx = x2 - x1, dy = y2 - y1;
  const length = Math.hypot(dx, dy) || 1;
  let angle = Math.atan2(dy, dx) * (180 / Math.PI);
  if (angle > 90) angle -= 180;
  if (angle < -90) angle += 180;
  let perpX = -dy / length, perpY = dx / length;
  if (perpY >= 0) { perpX = -perpX; perpY = -perpY; } // keep the offset pointing screen-up
  return { x: (x1 + x2) / 2 + perpX * offset, y: (y1 + y2) / 2 + perpY * offset, angle };
}

// A channel boundary is drawn as two segments (segAClass from its own start
// to the midpoint, segBClass from the midpoint to its own end) so a gap can
// open around the width-square handle sitting at that midpoint — otherwise
// the square's hollow center would show the line running straight through
// it. The gap (and the same endpoint trim used near the corner rings) only
// opens up while selected; unselected, the two segments meet exactly at the
// midpoint and read as one unbroken line, same as before this existed.
export function positionChannelBoundarySegments(g, segAClass, segBClass, x1, y1, x2, y2, selected) {
  const segA = g.querySelector(`.${segAClass}`);
  const segB = g.querySelector(`.${segBClass}`);
  if (!segA || !segB) return;
  const dx = x2 - x1, dy = y2 - y1;
  const length = Math.hypot(dx, dy) || 1;
  const ux = dx / length, uy = dy / length;
  const mx = (x1 + x2) / 2, my = (y1 + y2) / 2;
  const endpointTrim = TRENDLINE_POINT_RADIUS + 2;
  const gapHalf = 7.5; // roughly the width-square's half-diagonal plus a little breathing room
  let sx1 = x1, sy1 = y1, sx2 = x2, sy2 = y2;
  let gapStartX = mx, gapStartY = my, gapEndX = mx, gapEndY = my;
  if (selected && length > endpointTrim * 2 + gapHalf * 2 + 4) {
    sx1 = x1 + ux * endpointTrim; sy1 = y1 + uy * endpointTrim;
    sx2 = x2 - ux * endpointTrim; sy2 = y2 - uy * endpointTrim;
    gapStartX = mx - ux * gapHalf; gapStartY = my - uy * gapHalf;
    gapEndX = mx + ux * gapHalf; gapEndY = my + uy * gapHalf;
  }
  segA.setAttribute("x1", sx1); segA.setAttribute("y1", sy1);
  segA.setAttribute("x2", gapStartX); segA.setAttribute("y2", gapStartY);
  segB.setAttribute("x1", gapEndX); segB.setAttribute("y1", gapEndY);
  segB.setAttribute("x2", sx2); segB.setAttribute("y2", sy2);
}

export function positionTrendlines(root, chart, candles, svg) {
  const canvas = root.querySelector("[data-stock-chart-canvas]");
  if (canvas) {
    svg.style.left = `${canvas.offsetLeft}px`;
    svg.style.top = `${canvas.offsetTop}px`;
    svg.setAttribute("width", canvas.clientWidth);
    svg.setAttribute("height", canvas.clientHeight);
  }
  const timeScale = chart.timeScale();
  const canvasWidth = canvas ? canvas.clientWidth : 0;
  const priceScaleWidth = candles.priceScale().width ? candles.priceScale().width() : 52;
  const plotWidth = Math.max(0, canvasWidth - priceScaleWidth);
  let selectedRange = null;
  let selectedPriceRange = null;
  const horizontalPrices = [];
  const lineTexts = [];
  const rangeShapeLabels = [];
  let rangeShapeTint = null;
  svg.querySelectorAll("g[data-trendline-id]").forEach((g) => {
    const line = (root._trendlines || []).find((item) => item.id === g.dataset.trendlineId);
    if (!line) { g.remove(); return; }
    const isHorizontal = line.kind === "horizontal";
    const isChannel = line.kind === "channel";
    const isRangeShape = RANGE_SHAPE_KINDS.includes(line.kind);
    const isBrush = line.kind === "brush";
    let x1, y1, x2, y2;
    if (isHorizontal) {
      const y = candles.priceToCoordinate(Number(line.point1_price));
      // Stop at the plot/price-scale boundary — the line shouldn't run
      // underneath the axis labels themselves.
      x1 = 0; x2 = plotWidth; y1 = y; y2 = y;
    } else {
      x1 = timeScale.timeToCoordinate(line.point1_date);
      y1 = candles.priceToCoordinate(Number(line.point1_price));
      x2 = timeScale.timeToCoordinate(line.point2_date);
      y2 = candles.priceToCoordinate(Number(line.point2_price));
    }
    const visible = x1 !== null && y1 !== null && x2 !== null && y2 !== null;
    g.style.display = visible ? "" : "none";
    if (!visible) return;
    // Looked up by class/attribute rather than g.children[N] — a channel's
    // <g> has extra elements (fill, second boundary, midline, third point)
    // that a plain trend/horizontal line doesn't, so positional indices
    // don't line up between kinds.
    const hit = g.querySelector('.trendline-hit[data-hit-role="main"]') || g.querySelector(".trendline-hit");
    const point1 = g.querySelector('[data-handle="1"]');
    const point2 = g.querySelector('[data-handle="2"]');
    // A brush's hit/visible are <path>s driven entirely by its own point
    // array below (built once its "d" is computed), not by point1/point2 —
    // and it has no endpoint circles at all (see renderTrendlines).
    if (!isBrush) {
      hit.setAttribute("x1", x1); hit.setAttribute("y1", y1);
      hit.setAttribute("x2", x2); hit.setAttribute("y2", y2);
      point1.setAttribute("cx", x1); point1.setAttribute("cy", y1);
      point2.setAttribute("cx", x2); point2.setAttribute("cy", y2);
    }

    // When selected (and its endpoint rings are visible), stop the visible
    // stroke short of each ring instead of running through its center, so
    // the line reads as "pointing at" the handle rather than piercing it.
    // Horizontal lines have no rings at all, so never need trimming.
    const selected = g.dataset.trendlineId === root._selectedTrendlineId;
    rangeShapeTint = null;
    if (isRangeShape) {
      const up = Number(line.point2_price) >= Number(line.point1_price);
      const cls = line.kind === "date-range" ? "neutral" : (up ? "up" : "down");
      rangeShapeTint = rangeShapeTintColor(cls);
      const placement = positionRangeShapeChildren(g, line.kind, x1, y1, x2, y2, up);
      const readout = computeRangeShapeReadout(
        root, line.kind, line.point1_date, line.point2_date, Number(line.point1_price), Number(line.point2_price),
      );
      rangeShapeLabels.push({
        id: line.id, x: placement.midX, y: placement.labelY, text: readout.text, up: readout.up, tinted: readout.tinted,
      });
      // The axis highlight + boundary price/date labels are NOT built here —
      // they reuse the exact same selected-only mechanism every other line
      // kind goes through, below (the `selected && !isChannel` / `selected
      // && !isHorizontal` blocks), just like a plain trend line's own
      // endpoint labels. Only tinted by direction instead of line.color.
    } else if (isBrush) {
      // Re-projected from (date, price, fraction) fresh every frame via
      // brushPointToPixel, same as every other kind — not cached pixel
      // positions — so a brush stroke tracks pan/zoom exactly like a
      // straight line does. A point whose date has scrolled out of the
      // visible range comes back null (the same clamped-coordinate trap
      // noted throughout this file) and is simply dropped rather than
      // snapped to an edge, which would otherwise visibly warp the curve's
      // shape as it scrolls off-screen.
      const points = (line.path || [])
        .map((point) => brushPointToPixel(timeScale, candles, point))
        .filter(Boolean);
      if (points.length < 2) { g.style.display = "none"; return; }
      const d = `M ${points.map((p) => `${p.x},${p.y}`).join(" L ")}`;
      g.querySelector(".trendline-visible").setAttribute("d", d);
      hit.setAttribute("d", d);
    } else if (!isChannel) {
      let vx1 = x1, vy1 = y1, vx2 = x2, vy2 = y2;
      if (!isHorizontal) {
        const dx = x2 - x1, dy = y2 - y1;
        const length = Math.hypot(dx, dy);
        const trim = TRENDLINE_POINT_RADIUS + 2;
        if (selected && length > trim * 2 + 2) {
          const ux = dx / length, uy = dy / length;
          vx1 = x1 + ux * trim; vy1 = y1 + uy * trim;
          vx2 = x2 - ux * trim; vy2 = y2 - uy * trim;
        }
      }
      const visibleLine = g.querySelector(".trendline-visible");
      visibleLine.setAttribute("x1", vx1); visibleLine.setAttribute("y1", vy1);
      visibleLine.setAttribute("x2", vx2); visibleLine.setAttribute("y2", vy2);
    }

    // point3/point4 are always kept as a rigid translate of point1/point2
    // (edge and width drags above enforce this), so the second line is
    // always the same length and slope as the main one — a true parallelogram.
    if (isChannel && line.point3_date != null && line.point3_price != null
        && line.point4_date != null && line.point4_price != null) {
      const x3 = timeScale.timeToCoordinate(line.point3_date);
      const y3 = candles.priceToCoordinate(Number(line.point3_price));
      const x4 = timeScale.timeToCoordinate(line.point4_date);
      const y4 = candles.priceToCoordinate(Number(line.point4_price));
      if (x3 !== null && y3 !== null && x4 !== null && y4 !== null) {
        const midlineEl = g.querySelector(".channel-midline");
        const fillEl = g.querySelector(".channel-fill");
        const point3El = g.querySelector('[data-handle="3"]');
        const point4El = g.querySelector('[data-handle="4"]');
        positionChannelBoundarySegments(g, "channel-main-a", "channel-main-b", x1, y1, x2, y2, selected);
        positionChannelBoundarySegments(g, "channel-second-a", "channel-second-b", x3, y3, x4, y4, selected);
        const secondHit = g.querySelector('.trendline-hit[data-hit-role="second"]');
        if (secondHit) {
          secondHit.setAttribute("x1", x3); secondHit.setAttribute("y1", y3);
          secondHit.setAttribute("x2", x4); secondHit.setAttribute("y2", y4);
        }
        if (midlineEl) {
          midlineEl.setAttribute("x1", (x1 + x3) / 2); midlineEl.setAttribute("y1", (y1 + y3) / 2);
          midlineEl.setAttribute("x2", (x2 + x4) / 2); midlineEl.setAttribute("y2", (y2 + y4) / 2);
        }
        if (fillEl) {
          fillEl.setAttribute("points", `${x1},${y1} ${x2},${y2} ${x4},${y4} ${x3},${y3}`);
        }
        if (point3El) { point3El.setAttribute("cx", x3); point3El.setAttribute("cy", y3); }
        if (point4El) { point4El.setAttribute("cx", x4); point4El.setAttribute("cy", y4); }
        // The width squares sit at each boundary line's own midpoint (not
        // the shared midline) — dragging one moves just that line.
        const HALF = 4.5;
        const mainHandle = g.querySelector('.channel-width-handle[data-handle="main"]');
        const secondHandle = g.querySelector('.channel-width-handle[data-handle="second"]');
        if (mainHandle) { mainHandle.setAttribute("x", (x1 + x2) / 2 - HALF); mainHandle.setAttribute("y", (y1 + y2) / 2 - HALF); }
        if (secondHandle) { secondHandle.setAttribute("x", (x3 + x4) / 2 - HALF); secondHandle.setAttribute("y", (y3 + y4) / 2 - HALF); }

        if (selected) {
          // A channel genuinely has 4 distinct prices (2 per boundary line),
          // not 2 — label every corner. The highlighted band on the price
          // axis spans the channel's actual full extent: its highest corner
          // (wherever that is) down to its lowest, not just one line's own
          // 2 points.
          horizontalPrices.push({ id: `${line.id}-p1`, y: y1, price: line.point1_price, color: line.color, selected: true });
          horizontalPrices.push({ id: `${line.id}-p2`, y: y2, price: line.point2_price, color: line.color, selected: true });
          horizontalPrices.push({ id: `${line.id}-p3`, y: y3, price: line.point3_price, color: line.color, selected: true });
          horizontalPrices.push({ id: `${line.id}-p4`, y: y4, price: line.point4_price, color: line.color, selected: true });
          selectedPriceRange = {
            y1: Math.min(y1, y2, y3, y4), y2: Math.max(y1, y2, y3, y4), color: line.color,
          };
        }
      }
    }

    if (isHorizontal) {
      horizontalPrices.push({ id: line.id, y: y1, price: line.point1_price, color: line.color, selected });
    } else if (selected && !isChannel) {
      // Matches TradingView: a selected trend line labels both of its
      // endpoints' prices on the price axis, same as the date range it
      // already highlights on the time axis below. A channel's own 4 prices
      // are pushed separately above, where its 4 corners are in scope. A
      // range shape (price-range/date-range/date-price-range) goes through
      // this exact same selected-only path as a plain trend line — only
      // its color comes from its own direction tint instead of line.color,
      // since its stroke color isn't user-pickable (see
      // syncTrendlineToolbarState hiding the color swatches for it).
      const highlightColor = isRangeShape ? rangeShapeTint : line.color;
      horizontalPrices.push({ id: `${line.id}-p1`, y: y1, price: line.point1_price, color: highlightColor, selected: true });
      horizontalPrices.push({ id: `${line.id}-p2`, y: y2, price: line.point2_price, color: highlightColor, selected: true });
      selectedPriceRange = { y1: Math.min(y1, y2), y2: Math.max(y1, y2), color: highlightColor };
    }
    if (line.text) {
      const placement = lineLabelPlacement(x1, y1, x2, y2);
      lineTexts.push({
        id: line.id, x: placement.x, y: placement.y, angle: placement.angle,
        text: line.text, color: line.color, selected, createdAt: line.created_at,
      });
    }
    if (selected && !isHorizontal) {
      const point1IsLeft = x1 <= x2;
      const highlightColor = isRangeShape ? rangeShapeTint : line.color;
      selectedRange = {
        x1: Math.min(x1, x2), x2: Math.max(x1, x2), color: highlightColor,
        leftDate: point1IsLeft ? line.point1_date : line.point2_date,
        rightDate: point1IsLeft ? line.point2_date : line.point1_date,
      };
    }
  });
  positionNotes(root, canvas, chart, candles);
  if (root._selectedTrendlineId) positionTrendlineToolbar(root, canvas);
  updateTrendlineAxisHighlight(root, svg, canvas, chart, selectedRange);
  updateTrendlinePriceAxisHighlight(root, svg, canvas, priceScaleWidth, selectedPriceRange);
  updateTrendlinePriceLabels(root, canvas, priceScaleWidth, horizontalPrices);
  updateTrendlineTextLabels(root, canvas, lineTexts);
  updateRangeShapeLabels(root, canvas, rangeShapeLabels);
}

// A trend/horizontal line's optional annotation (added via the toolbar's
// 加标注/编辑标注 button or a double-click) sits above the line's on-screen
// midpoint, always visible — same "keep it on screen, not just while
// selected" treatment as a horizontal line's price. One label per line,
// keyed by id and reused across redraws, same pattern as the price labels.
export function getLineTextLabelMap(root) {
  if (!root._lineTextLabels) root._lineTextLabels = new Map();
  return root._lineTextLabels;
}

export function updateTrendlineTextLabels(root, canvas, entries) {
  const map = getLineTextLabelMap(root);
  if (!canvas) { map.forEach((label) => { label.style.display = "none"; }); return; }
  const seen = new Set();
  entries.forEach((entry) => {
    seen.add(entry.id);
    let label = map.get(entry.id);
    if (!label) {
      label = document.createElement("div");
      label.className = "trendline-text-label";
      root.appendChild(label);
      map.set(entry.id, label);
    }
    label.textContent = entry.text;
    label.title = withCreatedAt(entry.text, entry.createdAt);
    label.style.background = entry.color || TRENDLINE_DEFAULT_COLOR;
    label.style.left = `${canvas.offsetLeft + entry.x}px`;
    label.style.top = `${canvas.offsetTop + entry.y}px`;
    label.style.transform = `translate(-50%, -50%) rotate(${entry.angle || 0}deg)`;
    label.classList.toggle("selected", entry.selected);
    label.style.display = "";
  });
  map.forEach((label, id) => {
    if (!seen.has(id)) { label.remove(); map.delete(id); }
  });
}

// Notes are single-point pins, not lines, so they skip the SVG <g> pipeline
// entirely and get their own small DOM markers, always visible — that's the
// point of pinning a note, unlike a trend/horizontal line's endpoint rings
// which only appear while selected. Each note gets THREE independent
// markers now (pin at point1, text label at point2, a connector between
// them) instead of one rigid pin+text unit, so the label can be dragged
// off to open chart space without dragging the pin away from what it's
// actually annotating.
export function getNoteMarkerMap(root) {
  if (!root._noteMarkers) root._noteMarkers = new Map();
  return root._noteMarkers;
}

export function renderNotes(root) {
  const map = getNoteMarkerMap(root);
  const notes = (root._trendlines || []).filter((line) => NOTE_LIKE_KINDS.includes(line.kind));
  const seen = new Set();
  notes.forEach((note) => {
    seen.add(note.id);
    let entry = map.get(note.id);
    if (!entry) {
      const connector = document.createElement("div");
      connector.className = "trendline-note-connector";
      const pin = document.createElement("div");
      pin.className = "trendline-note-pin";
      const text = document.createElement("div");
      text.className = "trendline-note-text";
      root.appendChild(connector);
      root.appendChild(pin);
      root.appendChild(text);
      entry = { pin, text, connector };
      map.set(note.id, entry);
      wireNoteInteractions(root, entry, note.id);
    }
    entry.text.textContent = note.text || "";
    entry.text.title = withCreatedAt(note.text, note.created_at);
    entry.pin.title = withCreatedAt(note.text, note.created_at);
    const color = note.color || TRENDLINE_DEFAULT_COLOR;
    entry.pin.style.background = color;
    entry.text.style.background = color;
    entry.connector.style.background = color;
  });
  map.forEach((entry, id) => {
    if (!seen.has(id)) { entry.pin.remove(); entry.text.remove(); entry.connector.remove(); map.delete(id); }
  });
}

export function positionNotes(root, canvas, chart, candles) {
  const map = getNoteMarkerMap(root);
  if (!canvas) return;
  const timeScale = chart.timeScale();
  const visibleRange = timeScale.getVisibleRange();
  (root._trendlines || []).filter((line) => NOTE_LIKE_KINDS.includes(line.kind)).forEach((note) => {
    const entry = map.get(note.id);
    if (!entry) return;
    // "text" (文字标注) is a free-floating box with nothing to anchor to --
    // point1 exists in the data model (shared with "note") but is never
    // shown or read here; the pin and connector just stay permanently
    // hidden and every position comes from point2 alone.
    const isFreeText = note.kind === "text";
    // Same clamped-coordinate trap as plan-day/dragon-tiger markers:
    // timeToCoordinate returns an edge pixel instead of null for a date
    // that's scrolled out of the currently visible range (panning the
    // chart), so a visible-range check has to gate the call first. Without
    // it, the render-time clamp further down (needed only to absorb a
    // genuine few-px round-trip rounding error) would instead glue a note
    // whose anchor candle has scrolled off-screen to the canvas edge,
    // making it look like the note stayed put while the chart panned away
    // underneath it.
    const pinInRange = !isFreeText && visibleRange && note.point1_date >= visibleRange.from && note.point1_date <= visibleRange.to;
    const labelInRange = visibleRange && note.point2_date >= visibleRange.from && note.point2_date <= visibleRange.to;
    const pinX = pinInRange ? timeScale.timeToCoordinate(note.point1_date) : null;
    const pinY = pinX !== null ? candles.priceToCoordinate(Number(note.point1_price)) : null;
    const labelX = labelInRange ? timeScale.timeToCoordinate(note.point2_date) : null;
    const labelY = labelX !== null ? candles.priceToCoordinate(Number(note.point2_price)) : null;
    const visible = isFreeText ? (labelX !== null && labelY !== null) : (pinX !== null && pinY !== null && labelX !== null && labelY !== null);
    entry.pin.style.display = (visible && !isFreeText) ? "" : "none";
    entry.text.style.display = visible ? "" : "none";
    if (!visible) { entry.connector.style.display = "none"; return; }
    // Set before measuring offsetWidth/offsetHeight below -- everything
    // downstream (the on-canvas clamp, the connector's edge-intersection)
    // reads the box's live rendered size, which font-size directly changes.
    entry.text.style.fontSize = `${note.font_size || TRENDLINE_DEFAULT_FONT_SIZE}px`;
    const pinLeft = isFreeText ? null : canvas.offsetLeft + pinX, pinTop = isFreeText ? null : canvas.offsetTop + pinY;
    const halfW = (entry.text.offsetWidth || 0) / 2;
    const halfH = (entry.text.offsetHeight || 0) / 2;
    // Clamped to stay fully on-canvas as a render-time safety net --
    // beginNoteDrag's own live clamp already keeps a drag from leaving the
    // canvas, but that clamp goes through a coordinate->price->coordinate
    // round-trip (so it can be stored as point2_date/point2_price), and
    // that round-trip isn't perfectly lossless right at the price scale's
    // own margins (candles reserve the bottom ~28% of the pane for volume,
    // see baseChartOptions' scaleMargins) -- a stored point2 a few px past
    // the clamp target could otherwise still render a few px over the edge
    // after being read back. Clamping the actual render position, not just
    // the drag, guarantees the box is on-canvas regardless of any such
    // imprecision, and also covers a note that was simply loaded with an
    // out-of-canvas point2 (e.g. after a resize) rather than freshly dragged.
    const labelLeft = Math.min(Math.max(canvas.offsetLeft + labelX, canvas.offsetLeft + halfW), canvas.offsetLeft + canvas.clientWidth - halfW);
    const labelTop = Math.min(Math.max(canvas.offsetTop + labelY, canvas.offsetTop + halfH), canvas.offsetTop + canvas.clientHeight - halfH);
    // The box is centered exactly on point2 (CSS: translate(-50%,-50%), see
    // .trendline-note-text) and NEVER shifts in response to point1 -- no
    // per-side anchor logic here at all, so the box's screen position is a
    // pure function of point2 and dragging the pin can't move it, jump it,
    // or delay-snap it once an async PATCH round-trip comes back.
    entry.text.style.left = `${labelLeft}px`;
    entry.text.style.top = `${labelTop}px`;
    if (isFreeText) {
      entry.connector.style.display = "none";
    } else {
      entry.pin.style.left = `${pinLeft}px`;
      entry.pin.style.top = `${pinTop}px`;
      // The connector still has to look right regardless of which point
      // just moved, so unlike the box, ITS geometry is recomputed every
      // frame off the live pin<->label relationship -- it runs from the
      // pin and stops exactly at the box's rectangle boundary (a ray/
      // rectangle intersection) instead of penetrating to the label's
      // exact center, so it always meets a real edge of the (now
      // perfectly still) box.
      const dx = labelLeft - pinLeft, dy = labelTop - pinTop;
      const length = Math.hypot(dx, dy);
      const ux = length ? -dx / length : 0, uy = length ? -dy / length : 0; // unit vector from box center toward the pin
      const tX = ux !== 0 ? halfW / Math.abs(ux) : Infinity;
      const tY = uy !== 0 ? halfH / Math.abs(uy) : Infinity;
      const edgeDist = Math.min(tX, tY);
      const connectorLength = Math.max(0, length - edgeDist);
      if (connectorLength < 2) {
        entry.connector.style.display = "none";
      } else {
        entry.connector.style.display = "";
        entry.connector.style.width = `${connectorLength}px`;
        entry.connector.style.left = `${pinLeft}px`;
        entry.connector.style.top = `${pinTop}px`;
        entry.connector.style.transform = `rotate(${Math.atan2(dy, dx) * (180 / Math.PI)}deg)`;
      }
    }
    const selected = note.id === root._selectedTrendlineId;
    entry.pin.classList.toggle("selected", selected);
    entry.text.classList.toggle("selected", selected);
  });
}

export function wireNoteInteractions(root, entry, noteId) {
  const bind = (el, part) => {
    el.addEventListener("mousedown", (event) => {
      if (root._drawingMode) return;
      event.stopPropagation();
      selectTrendline(root, noteId);
      const note = (root._trendlines || []).find((item) => item.id === noteId);
      if (!note || note.locked) return;
      beginNoteDrag(root, noteId, event, part);
    });
    el.addEventListener("dblclick", (event) => {
      event.stopPropagation();
      const note = (root._trendlines || []).find((item) => item.id === noteId);
      if (!note || note.locked) return;
      editLineText(root, noteId);
    });
  };
  bind(entry.pin, "pin");
  bind(entry.text, "label");
}

// part: "pin" drags point1 (the anchor) only; "label" drags point2 (the
// text box) only — same drag mechanics either way, just aimed at a
// different pair of fields, so the other point never moves.
export function beginNoteDrag(root, noteId, startEvent, part = "pin") {
  const chart = root._stockChart;
  const canvasDiv = root.querySelector("[data-stock-chart-canvas]");
  if (!chart || !canvasDiv || !root._candlesSeries) return;
  const note = (root._trendlines || []).find((item) => item.id === noteId);
  if (!note) return;
  const rect = canvasDiv.getBoundingClientRect();
  const timeScale = chart.timeScale();
  const dateField = part === "pin" ? "point1_date" : "point2_date";
  const priceField = part === "pin" ? "point1_price" : "point2_price";
  // Track the offset from the mousedown point to the dragged point's own
  // position, and apply that same offset throughout the drag — using the
  // raw cursor position directly would snap the point under the cursor the
  // instant the drag starts (a visible jump whenever you grab it anywhere
  // but exactly on the pin/label's own reference corner).
  const startX = timeScale.timeToCoordinate(note[dateField]);
  const startY = root._candlesSeries.priceToCoordinate(Number(note[priceField]));
  const startMouseX = startEvent.clientX - rect.left;
  const startMouseY = startEvent.clientY - rect.top;
  // Only the label is clamped to the canvas -- the pin marks an actual
  // K-line anchor and is expected to scroll the same way any other point
  // on the chart would. Half-extents come from the box's OWN current
  // rendered size (it shrink-to-fits its text, see openNoteTextEditor) so
  // the clamp always keeps the whole box on-canvas, not just its center.
  const entry = part === "label" ? getNoteMarkerMap(root).get(noteId) : null;
  const halfW = entry ? entry.text.offsetWidth / 2 : 0;
  const halfH = entry ? entry.text.offsetHeight / 2 : 0;
  let moved = false;
  const onMove = (event) => {
    if (startX === null || startY === null) return;
    const dx = (event.clientX - rect.left) - startMouseX;
    const dy = (event.clientY - rect.top) - startMouseY;
    if (!moved && Math.hypot(dx, dy) < 3) return;
    moved = true;
    let targetX = startX + dx, targetY = startY + dy;
    if (entry) {
      targetX = Math.min(Math.max(targetX, halfW), canvasDiv.clientWidth - halfW);
      targetY = Math.min(Math.max(targetY, halfH), canvasDiv.clientHeight - halfH);
    }
    const time = timeScale.coordinateToTime(targetX);
    const price = root._candlesSeries.coordinateToPrice(targetY);
    if (time === null || price === null) return;
    note[dateField] = String(time); note[priceField] = price;
    repositionTrendlineOverlay(root);
  };
  const onUp = () => {
    document.removeEventListener("mousemove", onMove);
    document.removeEventListener("mouseup", onUp);
    if (!moved) return;
    updateTrendline(root, noteId, { [dateField]: note[dateField], [priceField]: note[priceField] });
  };
  document.addEventListener("mousemove", onMove);
  document.addEventListener("mouseup", onUp);
}

// A small floating editor positioned right where the note goes, instead of
// a native prompt() dialog — type, Enter/blur to confirm, Escape to cancel.
// Only one can be open at a time per chart root.
//
// For a trend/horizontal line's label (shrinkToFit=false), this is a plain
// <textarea> at a fixed `width` (sized off the line's own on-screen length,
// unrelated to the text) with JS-driven auto-height as lines wrap.
//
// For a note (shrinkToFit=true), it's a CONTENTEDITABLE DIV using the exact
// same "trendline-note-text" class as the finished, non-editing note box --
// not a second <textarea> being sized in JS to APPROXIMATE that box. Several
// rounds of trying to keep a textarea's width in sync with a hidden
// measuring element (or with the final box) kept surfacing a new mismatch
// every time: the untyped placeholder getting measured instead of the real
// value, a few px lost to a border the measuring element didn't share, CJK
// IME composition making .value a transient pinyin romanization the whole
// time a character is being chosen, non-monotonic width once a wrapped
// measurement was involved, and finally a browser-level form-control text
// layout that's a systematic ~1px off from a plain div's even with padding
// /border/font all matched. A contenteditable div sidesteps the entire
// category: it edits AND renders using the SAME box, so width and height
// are both fully native CSS shrink-to-fit/wrap -- there's nothing left to
// keep in sync because there's only one element, not two.
export function openNoteTextEditor(root, x, y, initialText, onDone, angle = 0, width = 190, shrinkToFit = false, fontSize = TRENDLINE_DEFAULT_FONT_SIZE, anchor = "center") {
  closeNoteTextEditor(root);
  const input = document.createElement(shrinkToFit ? "div" : "textarea");
  input.className = "trendline-note-input";
  if (shrinkToFit) {
    input.classList.add("trendline-note-text");
    // Matches the note's own saved font_size, same width-matching
    // rationale as sharing the .trendline-note-text class itself -- a
    // different size here than what positionNotes() applies to the
    // rendered box would visibly resize the box the instant editing
    // starts or ends.
    input.style.fontSize = `${fontSize}px`;
  }
  input.style.left = `${x}px`;
  input.style.top = `${y}px`;
  // Tilted to match the line's own slope while typing — otherwise the box
  // you type into is flat and only the finished label snaps to the angle,
  // which reads as a jarring flip the moment you hit Enter. Centered
  // (angle=0 just reduces to rotate(0)) to match how both a note's text box
  // (.trendline-note-text, translate(-50%,-50%)) and a trend/horizontal
  // line's label (updateTrendlineTextLabels, same transform) actually
  // render once confirmed -- EXCEPT a note being typed/edited with an
  // explicit "left"/"right" anchor, where x is deliberately the pin-side
  // EDGE, not the center: growing only away from a fixed edge, instead of
  // symmetrically from a fixed center, is what keeps that edge (and so the
  // connector to the pin) motionless the entire time you type -- see
  // enterNoteDrawingMode and editLineText for the edge<->center
  // reconciliation this implies once the edit is confirmed.
  const anchorTransform = anchor === "left" ? "translate(0, -50%)"
    : anchor === "right" ? "translate(-100%, -50%)"
    : "translate(-50%, -50%)";
  input.style.transform = `${anchorTransform} rotate(${angle}deg)`;
  input.addEventListener("mousedown", (event) => event.stopPropagation());
  // Attached before either branch below runs -- the else branch's own
  // autoResizeHeight() reads input.scrollHeight, which is 0 on a detached
  // node (no layout box yet), so calling it before this appendChild locked
  // every trend/channel/horizontal-line label editor at a squashed ~0px
  // tall the instant it opened (still-empty first paint; only the
  // subsequent "input" event listener call ever recalculated it, i.e. not
  // until you'd already started typing).
  root.appendChild(input);
  root._noteTextEditor = input;

  if (shrinkToFit) {
    // "plaintext-only" (no rich-paste HTML ever entering the DOM at all)
    // isn't universally supported yet -- older engines throw on an
    // unrecognized contentEditable value rather than ignoring it, so this
    // has to be tried and caught, not just read back and compared.
    try { input.contentEditable = "plaintext-only"; } catch (_) { /* fall through */ }
    if (input.contentEditable !== "plaintext-only") input.contentEditable = "true";
    input.dataset.placeholder = "输入笔记内容…";
    // .trendline-note-text's own max-width:220px already caps growth; a
    // min-width keeps an EMPTY box from measuring as a barely-there sliver
    // (and, before typing, keeps a comfortable click target near the pin).
    // It only applies while truly empty, though -- if left on permanently
    // it holds even a short note's box open at 90px the entire time you're
    // editing, then only lets go once you confirm and the non-editing
    // .trendline-note-text (no min-width) takes over. Point2 is fixed and
    // the box is centered on it, so that confirm-time shrink pulls BOTH
    // edges in symmetrically -- including the edge nearest the pin, which
    // reads as the connector suddenly growing/the note "backing away" from
    // its own pin the instant you finish typing. Dropping the floor as
    // soon as there's any real content means the box is already at its
    // true final width well before you ever hit Enter, so there's nothing
    // left to shrink at confirm time.
    const syncMinWidth = () => { input.style.minWidth = input.textContent.length ? "" : `${NOTE_EDITOR_MIN_WIDTH}px`; };
    input.textContent = initialText || "";
    syncMinWidth();
    // contenteditable has no native maxlength -- trim on input and put the
    // caret back at the end, same place typing past a native maxlength
    // would have left it.
    input.addEventListener("input", () => {
      syncMinWidth();
      if (input.textContent.length <= 120) return;
      input.textContent = input.textContent.slice(0, 120);
      const range = document.createRange();
      range.selectNodeContents(input);
      range.collapse(false);
      const sel = window.getSelection();
      sel.removeAllRanges();
      sel.addRange(range);
    });
    // Plain text only -- paste (e.g. copying a price off another site)
    // would otherwise carry along that source's own formatting.
    input.addEventListener("paste", (event) => {
      event.preventDefault();
      const text = (event.clipboardData || window.clipboardData).getData("text/plain");
      document.execCommand("insertText", false, text);
    });
  } else {
    input.rows = 1;
    input.maxLength = 120;
    input.placeholder = "输入笔记内容…";
    input.value = initialText || "";
    input.style.width = `${width}px`;
    const autoResizeHeight = () => {
      input.style.height = "auto";
      input.style.height = `${input.scrollHeight}px`;
    };
    input.addEventListener("input", autoResizeHeight);
    autoResizeHeight();
  }

  // Deferred: focusing synchronously inside the mousedown handler that
  // triggers this loses the focus a moment later when the browser applies
  // its own default mousedown-focus behavior to the click's original
  // target (the chart canvas) — that fires after this handler returns and
  // steals focus right back, blurring the input before anything is typed.
  setTimeout(() => {
    input.focus();
    if (shrinkToFit) {
      const range = document.createRange();
      range.selectNodeContents(input);
      const sel = window.getSelection();
      sel.removeAllRanges();
      sel.addRange(range);
    } else {
      input.select();
    }
  }, 0);

  let settled = false;
  const finish = (commit) => {
    if (settled) return;
    settled = true;
    if (root._noteTextEditor === input) root._noteTextEditor = null;
    const finalWidth = input.offsetWidth, finalHeight = input.offsetHeight;
    const value = shrinkToFit ? input.textContent : input.value;
    input.remove();
    onDone(commit ? value.trim().slice(0, 120) : null, finalWidth, finalHeight);
  };
  input.addEventListener("keydown", (event) => {
    // isComposing (and the legacy keyCode 229 some browsers use instead) is
    // true for the Enter/Escape keydown that CONFIRMS or CANCELS an active
    // IME composition candidate -- e.g. pinyin input where Enter picks the
    // highlighted character. Without this guard, that keydown ALSO hit our
    // own Enter handler below and closed/submitted the whole note editor
    // mid-composition, saving whatever partial romanized text was in
    // .value at that instant instead of the character being composed.
    if (event.isComposing || event.keyCode === 229) return;
    // Enter still confirms (rather than inserting a newline/new block) so
    // the shortcut stays the same one users already know from the old
    // <input>, and so a contenteditable div never gets a <div>/<br> stuffed
    // into it that plain textContent reads back out as.
    if (event.key === "Enter") { event.preventDefault(); finish(true); }
    else if (event.key === "Escape") { event.preventDefault(); finish(false); }
  });
  input.addEventListener("blur", () => finish(true));
}

export function closeNoteTextEditor(root) {
  if (root._noteTextEditor) { root._noteTextEditor.remove(); root._noteTextEditor = null; }
}

// Works for any kind — a note edits in place at its pin, a trend/horizontal
// line edits at its current on-screen midpoint. Reads positions straight off
// the already-rendered DOM (the note marker's style, or the <g>'s line
// coordinates) rather than recomputing them, so the editor always lines up
// with whatever's actually on screen right now.
export function editLineText(root, lineId) {
  const line = (root._trendlines || []).find((item) => item.id === lineId);
  const canvas = root.querySelector("[data-stock-chart-canvas]");
  if (!line || !canvas) return;
  let x, y, angle = 0, width = 190, anchorSide = "center";
  if (NOTE_LIKE_KINDS.includes(line.kind)) {
    const entry = getNoteMarkerMap(root).get(lineId);
    if (!entry) return;
    const textLeft = parseFloat(entry.text.style.left);
    const textHalfWidth = (entry.text.offsetWidth || 0) / 2;
    if (line.kind === "text") {
      // "text" has no pin to anchor from, so it always grows from its
      // current left edge -- there's no pin-side to preserve.
      anchorSide = "left";
    } else {
      const pinLeft = parseFloat(entry.pin.style.left);
      // Snapshot which side the pin is CURRENTLY on once, when editing
      // starts -- not re-decided live -- and edit from THAT edge instead of
      // the box's center, same reasoning as a brand-new note's editor
      // (enterNoteDrawingMode): growing a box that's centered on a fixed
      // point pulls its near (pin-side) edge toward the pin as you type,
      // which is what looked like "flickering" before. A note that was
      // never dragged always has its pin to the left (see
      // enterNoteDrawingMode), but one you've since dragged around could
      // have it on either side, so this has to be checked per-edit rather
      // than assumed.
      anchorSide = Number.isFinite(pinLeft) && pinLeft > textLeft ? "right" : "left";
    }
    x = anchorSide === "left" ? textLeft - textHalfWidth : textLeft + textHalfWidth;
    y = parseFloat(entry.text.style.top);
  } else if (line.kind === "brush") {
    // A brush's hit is a <path>, not a <line> with x1/y1/x2/y2 attributes
    // the way every other kind's is (see the else branch below) — so
    // instead of reading its geometry back off the rendered DOM, project
    // point1/point2 (the stroke's first/last sample) fresh, the same way
    // positionTrendlines does. The label lands on the chord between those
    // two points rather than tracing the actual curve, which is a fine
    // approximation for where to drop an annotation.
    const chart = root._stockChart;
    if (!chart || !root._candlesSeries) return;
    const x1 = chart.timeScale().timeToCoordinate(line.point1_date);
    const y1 = root._candlesSeries.priceToCoordinate(Number(line.point1_price));
    const x2 = chart.timeScale().timeToCoordinate(line.point2_date);
    const y2 = root._candlesSeries.priceToCoordinate(Number(line.point2_price));
    if (x1 === null || y1 === null || x2 === null || y2 === null) return;
    const placement = lineLabelPlacement(x1, y1, x2, y2);
    x = canvas.offsetLeft + placement.x;
    y = canvas.offsetTop + placement.y;
    angle = placement.angle;
    const length = Math.hypot(x2 - x1, y2 - y1);
    width = Math.max(90, Math.min(220, Math.round(length * 0.7)));
  } else {
    const svg = root.querySelector("[data-stock-chart-lines]");
    const hit = svg?.querySelector(`g[data-trendline-id="${lineId}"] .trendline-hit`);
    if (!hit) return;
    const x1 = Number(hit.getAttribute("x1")), y1 = Number(hit.getAttribute("y1"));
    const x2 = Number(hit.getAttribute("x2")), y2 = Number(hit.getAttribute("y2"));
    const placement = lineLabelPlacement(x1, y1, x2, y2);
    x = canvas.offsetLeft + placement.x;
    y = canvas.offsetTop + placement.y;
    angle = placement.angle;
    // Scale the box to the line's own on-screen length so a short line
    // doesn't get an input box that visibly overshoots both its ends.
    const length = Math.hypot(x2 - x1, y2 - y1);
    width = Math.max(90, Math.min(220, Math.round(length * 0.7)));
  }
  if (!Number.isFinite(x) || !Number.isFinite(y)) return;
  openNoteTextEditor(root, x, y, line.text || "", (text, editorWidth) => {
    if (text === null || text === line.text) return;
    line.text = text || "";
    const fields = { text: line.text };
    // Same edge->center reconciliation as enterNoteDrawingMode: the editor
    // was anchored at a fixed EDGE (anchorSide) the whole time you edited,
    // but positionNotes() always centers the saved note on point2 -- so
    // point2 has to move to wherever that edge implies the center now is,
    // or the box would jump the width it grew/shrank by the instant this
    // edit is confirmed.
    if (NOTE_LIKE_KINDS.includes(line.kind) && editorWidth) {
      const chart = root._stockChart;
      if (chart) {
        const halfWidth = editorWidth / 2;
        const centerX = (x - canvas.offsetLeft) + (anchorSide === "left" ? halfWidth : -halfWidth);
        const centerTime = chart.timeScale().coordinateToTime(centerX);
        if (centerTime !== null) { line.point2_date = String(centerTime); fields.point2_date = line.point2_date; }
      }
    }
    refreshTrendlineOverlay(root);
    updateTrendline(root, lineId, fields);
  }, angle, width, NOTE_LIKE_KINDS.includes(line.kind), line.font_size || TRENDLINE_DEFAULT_FONT_SIZE, anchorSide);
}

// Every horizontal line keeps its price labeled on the price axis at all
// times (not just while selected) — that's the whole point of the tool, a
// support/resistance level you want to keep seeing. The label's width and
// left edge match the price scale's own width/position (candles.priceScale
// ().width()) so it reads as part of the axis rather than a floating badge.
// One label per horizontal line, keyed by id and reused across redraws.
export function getTrendlinePriceLabelMap(root) {
  if (!root._trendlinePriceLabels) root._trendlinePriceLabels = new Map();
  return root._trendlinePriceLabels;
}

export function updateTrendlinePriceLabels(root, canvas, priceScaleWidth, entries) {
  const map = getTrendlinePriceLabelMap(root);
  if (!canvas) { map.forEach((label) => { label.style.display = "none"; }); return; }
  const seen = new Set();
  entries.forEach((entry) => {
    seen.add(entry.id);
    let label = map.get(entry.id);
    if (!label) {
      label = document.createElement("div");
      label.className = "trendline-price-label";
      root.appendChild(label);
      map.set(entry.id, label);
    }
    label.textContent = Number(entry.price).toFixed(2);
    label.style.background = entry.color || TRENDLINE_DEFAULT_COLOR;
    label.style.width = `${priceScaleWidth}px`;
    label.style.left = `${canvas.offsetLeft + canvas.clientWidth - priceScaleWidth}px`;
    label.style.top = `${canvas.offsetTop + entry.y}px`;
    label.classList.toggle("selected", entry.selected);
    label.style.display = "";
  });
  map.forEach((label, id) => {
    if (!seen.has(id)) { label.remove(); map.delete(id); }
  });
}

// Lazily-built pair of small date-pill labels marking where the selected
// line's date range starts and ends on the time axis — same lifetime as the
// style toolbar (created once, appended to root, survives redraws).
export function getTrendlineAxisLabels(root) {
  if (root._trendlineAxisLabels) return root._trendlineAxisLabels;
  const left = document.createElement("div");
  left.className = "trendline-axis-label";
  const right = document.createElement("div");
  right.className = "trendline-axis-label";
  root.append(left, right);
  root._trendlineAxisLabels = { left, right };
  return root._trendlineAxisLabels;
}

// Highlights the stretch of the date axis the selected line spans, the same
// cue TradingView shows — a translucent bar in the line's own color sitting
// in the time-axis strip, with the start/end dates labeled at its edges.
export function updateTrendlineAxisHighlight(root, svg, canvas, chart, range) {
  let rect = svg.querySelector(".trendline-axis-highlight");
  const labels = getTrendlineAxisLabels(root);
  if (!range) {
    if (rect) rect.style.display = "none";
    labels.left.style.display = "none";
    labels.right.style.display = "none";
    return;
  }
  if (!rect) {
    rect = document.createElementNS(SVG_NS, "rect");
    rect.setAttribute("class", "trendline-axis-highlight");
    svg.insertBefore(rect, svg.firstChild);
  }
  const axisHeight = chart.timeScale().height ? chart.timeScale().height() : 28;
  const canvasHeight = canvas ? canvas.clientHeight : 0;
  const axisTop = Math.max(0, canvasHeight - axisHeight);
  rect.setAttribute("x", range.x1);
  rect.setAttribute("y", axisTop);
  rect.setAttribute("width", Math.max(0, range.x2 - range.x1));
  rect.setAttribute("height", axisHeight);
  rect.setAttribute("fill", range.color || TRENDLINE_DEFAULT_COLOR);
  rect.style.display = "";

  const baseLeft = canvas ? canvas.offsetLeft : 0;
  const baseTop = canvas ? canvas.offsetTop : 0;
  const labelTop = baseTop + axisTop + axisHeight / 2;
  labels.left.textContent = formatTrendlineAxisDate(range.leftDate);
  labels.left.style.left = `${baseLeft + range.x1}px`;
  labels.left.style.top = `${labelTop}px`;
  labels.left.style.display = "";
  labels.right.textContent = formatTrendlineAxisDate(range.rightDate);
  labels.right.style.left = `${baseLeft + range.x2}px`;
  labels.right.style.top = `${labelTop}px`;
  labels.right.style.display = "";
}

// Same idea as updateTrendlineAxisHighlight but on the price axis — used only
// for a selected channel, where the "range" a single line's own 2 endpoints
// don't capture the full picture: a channel spans from its upper boundary's
// high point down to its lower boundary's low point, across all 4 corners.
export function updateTrendlinePriceAxisHighlight(root, svg, canvas, priceScaleWidth, range) {
  let rect = svg.querySelector(".trendline-price-axis-highlight");
  if (!range) {
    if (rect) rect.style.display = "none";
    return;
  }
  if (!rect) {
    rect = document.createElementNS(SVG_NS, "rect");
    rect.setAttribute("class", "trendline-price-axis-highlight");
    svg.insertBefore(rect, svg.firstChild);
  }
  const canvasWidth = canvas ? canvas.clientWidth : 0;
  const plotWidth = Math.max(0, canvasWidth - priceScaleWidth);
  rect.setAttribute("x", plotWidth);
  rect.setAttribute("y", Math.min(range.y1, range.y2));
  rect.setAttribute("width", priceScaleWidth);
  rect.setAttribute("height", Math.max(0, Math.abs(range.y2 - range.y1)));
  rect.setAttribute("fill", range.color || TRENDLINE_DEFAULT_COLOR);
  rect.style.display = "";
}

// Full rebuild — used after a line is added or removed (the <g> list itself
// changed). A dragged endpoint/body only needs repositionTrendlineOverlay.
export function refreshTrendlineOverlay(root) {
  const svg = root.querySelector("[data-stock-chart-lines]");
  if (!svg || !root._stockChart || !root._candlesSeries) return;
  renderTrendlines(root, root._stockChart, root._candlesSeries, svg);
  positionTrendlines(root, root._stockChart, root._candlesSeries, svg);
}

export function repositionTrendlineOverlay(root) {
  const svg = root.querySelector("[data-stock-chart-lines]");
  if (!svg || !root._stockChart || !root._candlesSeries) return;
  positionTrendlines(root, root._stockChart, root._candlesSeries, svg);
}

export function updateTrendlineSelectionVisuals(root, svg) {
  svg.querySelectorAll("g[data-trendline-id]").forEach((g) => {
    const line = (root._trendlines || []).find((item) => item.id === g.dataset.trendlineId);
    const selected = g.dataset.trendlineId === root._selectedTrendlineId;
    g.classList.toggle("selected", selected);
    const locked = !!(line && line.locked);
    const isHorizontal = !!(line && line.kind === "horizontal");
    g.querySelectorAll(".trendline-hit").forEach((hit) => hit.classList.toggle("locked", locked));
    g.querySelectorAll(".trendline-point").forEach((point) => {
      // Horizontal lines have a single degree of freedom (price), so there's
      // no separate "endpoint" to grab — no rings for them, ever.
      point.classList.toggle("handle", selected && !locked && !isHorizontal);
      point.setAttribute("r", String(TRENDLINE_POINT_RADIUS));
      point.style.display = (selected && !isHorizontal) ? "" : "none";
    });
    g.querySelectorAll(".channel-width-handle").forEach((handle) => {
      handle.classList.toggle("handle", selected && !locked);
      handle.style.display = selected ? "" : "none";
    });
  });
  if (root._selectedTrendlineId) showTrendlineToolbar(root); else hideTrendlineToolbar(root);
}

export function selectTrendline(root, lineId) {
  if (root._selectedTrendlineId === lineId) return;
  root._selectedTrendlineId = lineId;
  const svg = root.querySelector("[data-stock-chart-lines]");
  if (svg) { updateTrendlineSelectionVisuals(root, svg); positionTrendlines(root, root._stockChart, root._candlesSeries, svg); }
}

export function deselectTrendline(root) {
  if (!root._selectedTrendlineId) return;
  root._selectedTrendlineId = null;
  const svg = root.querySelector("[data-stock-chart-lines]");
  if (svg) { updateTrendlineSelectionVisuals(root, svg); positionTrendlines(root, root._stockChart, root._candlesSeries, svg); }
}

export async function addTrendline(root, point1, point2, kind = "trend", text = "", point3 = null, point4 = null, path = null) {
  const ticker = root.dataset.stockTicker;
  const params = new URLSearchParams({
    point1_date: point1.date, point1_price: String(point1.price),
    point2_date: point2.date, point2_price: String(point2.price),
    kind,
  });
  if (text) params.set("text", text);
  if (point3) {
    params.set("point3_date", point3.date);
    params.set("point3_price", String(point3.price));
  }
  if (point4) {
    params.set("point4_date", point4.date);
    params.set("point4_price", String(point4.price));
  }
  if (path) params.set("path", JSON.stringify(path));
  try {
    const response = await fetch(`/quote/${ticker}/trendlines?${params.toString()}`, { method: "POST" });
    if (!response.ok) return null;
    const line = await response.json();
    root._trendlines = [...(root._trendlines || []), line];
    refreshTrendlineOverlay(root);
    return line;
  } catch (_) { return null; /* offline/local-only use is fine without a saved line */ }
}

export async function updateTrendline(root, lineId, fields) {
  const params = new URLSearchParams();
  // "path" is the one field that's a structured array, not a plain
  // string/number the way every other updatable field is — it needs the
  // same JSON encoding addTrendline already uses when first creating a
  // brush stroke, not a comma-joined String(value) that would silently
  // mangle it into something the backend's JSON parser rejects.
  Object.entries(fields).forEach(([key, value]) => params.set(key, key === "path" ? JSON.stringify(value) : String(value)));
  try {
    const response = await fetch(`/quote/${root.dataset.stockTicker}/trendlines/${lineId}?${params.toString()}`, { method: "PATCH" });
    if (!response.ok) return;
    const updated = await response.json();
    root._trendlines = (root._trendlines || []).map((item) => (item.id === lineId ? updated : item));
    refreshTrendlineOverlay(root);
  } catch (_) { /* local state already reflects the change; a reload will resync */ }
}

export async function deleteTrendline(root, lineId) {
  root._trendlines = (root._trendlines || []).filter((item) => item.id !== lineId);
  refreshTrendlineOverlay(root);
  try {
    await fetch(`/quote/${root.dataset.stockTicker}/trendlines/${lineId}`, { method: "DELETE" });
  } catch (_) { /* local removal already happened; a retry on next load is fine */ }
}

// Selecting a line shows drag handles at its two points plus a small style
// toolbar (color/width/lock/delete). Clicking the line body selects it and,
// if the mouse actually moves before release, drags the whole line; a plain
// click just selects. Dragging a handle moves that one endpoint. Locked
// lines can still be selected (so they can be unlocked) but not dragged.
export function wireTrendlineInteractions(root, g, lineId) {
  // A range shape has several visible strokes (2 boundary lines + an
  // arrow, or 2 arrows) rather than the single line a trend/horizontal
  // line has — each gets its own same-position invisible ".trendline-hit"
  // twin (see buildRangeShapeChildren), so every one of them needs the
  // exact same click/drag wiring, not just the first hit line found.
  const hits = g.querySelectorAll(".trendline-hit");
  hits.forEach((hit) => hit.addEventListener("mousedown", (event) => {
    if (root._drawingMode) return;
    event.stopPropagation();
    selectTrendline(root, lineId);
    const line = (root._trendlines || []).find((item) => item.id === lineId);
    if (!line || line.locked) return;
    if (line.kind === "horizontal") beginHorizontalLineDrag(root, lineId, event);
    else beginTrendlineBodyDrag(root, lineId, event);
  }));
  g.querySelectorAll(".trendline-point").forEach((point) => {
    point.addEventListener("mousedown", (event) => {
      if (root._drawingMode) return;
      event.stopPropagation();
      const line = (root._trendlines || []).find((item) => item.id === lineId);
      if (!line || line.locked || root._selectedTrendlineId !== lineId) return;
      const handle = point.dataset.handle;
      if (line.kind === "channel") {
        // point1+point3 share a date (the "left" edge), point2+point4 share
        // the other (the "right" edge) — grabbing either circle on an edge
        // drags both of that edge's points together, always keeping the
        // channel a true parallelogram.
        beginChannelEdgeDrag(root, lineId, handle === "1" || handle === "3" ? "left" : "right", event);
      } else {
        beginTrendlineEndpointDrag(root, lineId, handle, event);
      }
    });
  });
  g.querySelectorAll(".channel-width-handle").forEach((handle) => {
    handle.addEventListener("mousedown", (event) => {
      if (root._drawingMode) return;
      event.stopPropagation();
      const line = (root._trendlines || []).find((item) => item.id === lineId);
      if (!line || line.locked || root._selectedTrendlineId !== lineId) return;
      beginChannelWidthDrag(root, lineId, handle.dataset.handle, event);
    });
  });
  hits.forEach((hit) => hit.addEventListener("dblclick", (event) => {
    event.stopPropagation();
    const line = (root._trendlines || []).find((item) => item.id === lineId);
    if (!line || line.locked) return;
    editLineText(root, lineId);
  }));
}

export function beginTrendlineEndpointDrag(root, lineId, which, startEvent) {
  const chart = root._stockChart;
  const canvasDiv = root.querySelector("[data-stock-chart-canvas]");
  if (!chart || !canvasDiv || !root._candlesSeries) return;
  const line = (root._trendlines || []).find((item) => item.id === lineId);
  if (!line) return;
  const onMove = (event) => {
    const rect = canvasDiv.getBoundingClientRect();
    const time = chart.timeScale().coordinateToTime(event.clientX - rect.left);
    const price = root._candlesSeries.coordinateToPrice(event.clientY - rect.top);
    if (time === null || price === null) return;
    if (which === "1") { line.point1_date = String(time); line.point1_price = price; }
    else { line.point2_date = String(time); line.point2_price = price; }
    repositionTrendlineOverlay(root);
  };
  const onUp = () => {
    document.removeEventListener("mousemove", onMove);
    document.removeEventListener("mouseup", onUp);
    updateTrendline(root, lineId, which === "1"
      ? { point1_date: line.point1_date, point1_price: line.point1_price }
      : { point2_date: line.point2_date, point2_price: line.point2_price });
  };
  document.addEventListener("mousemove", onMove);
  document.addEventListener("mouseup", onUp);
}

// A channel edge is point1+point3 (they share a date) or point2+point4 —
// dragging either circle on that edge translates both of its points by the
// identical pixel delta, which keeps the two boundary lines the same length
// and slope automatically: if line2 = line1 + a fixed offset vector before
// the drag, moving one edge's pair by the same delta preserves that offset
// vector at both ends, so line2 stays a perfect translate of line1.
export function beginChannelEdgeDrag(root, lineId, edge, startEvent) {
  const chart = root._stockChart;
  const canvasDiv = root.querySelector("[data-stock-chart-canvas]");
  if (!chart || !canvasDiv || !root._candlesSeries) return;
  const line = (root._trendlines || []).find((item) => item.id === lineId);
  if (!line) return;
  const mainKey = edge === "left" ? "point1" : "point2";
  const pairKey = edge === "left" ? "point3" : "point4";
  if (line[`${pairKey}_date`] == null || line[`${pairKey}_price`] == null) return;
  const rect = canvasDiv.getBoundingClientRect();
  const timeScale = chart.timeScale();
  const startXMain = timeScale.timeToCoordinate(line[`${mainKey}_date`]);
  const startYMain = root._candlesSeries.priceToCoordinate(Number(line[`${mainKey}_price`]));
  const startXPair = timeScale.timeToCoordinate(line[`${pairKey}_date`]);
  const startYPair = root._candlesSeries.priceToCoordinate(Number(line[`${pairKey}_price`]));
  const startMouseX = startEvent.clientX - rect.left;
  const startMouseY = startEvent.clientY - rect.top;
  let moved = false;
  const onMove = (event) => {
    if (startXMain === null || startYMain === null || startXPair === null || startYPair === null) return;
    const dx = (event.clientX - rect.left) - startMouseX;
    const dy = (event.clientY - rect.top) - startMouseY;
    if (!moved && Math.hypot(dx, dy) < 3) return;
    moved = true;
    const timeMain = timeScale.coordinateToTime(startXMain + dx);
    const priceMain = root._candlesSeries.coordinateToPrice(startYMain + dy);
    const timePair = timeScale.coordinateToTime(startXPair + dx);
    const pricePair = root._candlesSeries.coordinateToPrice(startYPair + dy);
    if (timeMain === null || priceMain === null || timePair === null || pricePair === null) return;
    line[`${mainKey}_date`] = String(timeMain); line[`${mainKey}_price`] = priceMain;
    line[`${pairKey}_date`] = String(timePair); line[`${pairKey}_price`] = pricePair;
    repositionTrendlineOverlay(root);
  };
  const onUp = () => {
    document.removeEventListener("mousemove", onMove);
    document.removeEventListener("mouseup", onUp);
    if (!moved) return;
    updateTrendline(root, lineId, {
      [`${mainKey}_date`]: line[`${mainKey}_date`], [`${mainKey}_price`]: line[`${mainKey}_price`],
      [`${pairKey}_date`]: line[`${pairKey}_date`], [`${pairKey}_price`]: line[`${pairKey}_price`],
    });
  };
  document.addEventListener("mousemove", onMove);
  document.addEventListener("mouseup", onUp);
}

// A channel's width handles sit at each boundary line's own midpoint —
// dragging one straight up/down translates just that line's two points by
// the same price delta (the line keeps its own shape, only its distance
// from the other line changes), never touching the other boundary.
export function beginChannelWidthDrag(root, lineId, whichLine, startEvent) {
  const canvasDiv = root.querySelector("[data-stock-chart-canvas]");
  if (!canvasDiv || !root._candlesSeries) return;
  const line = (root._trendlines || []).find((item) => item.id === lineId);
  if (!line) return;
  const keyA = whichLine === "main" ? "point1" : "point3";
  const keyB = whichLine === "main" ? "point2" : "point4";
  if (line[`${keyA}_price`] == null || line[`${keyB}_price`] == null) return;
  const rect = canvasDiv.getBoundingClientRect();
  const startYA = root._candlesSeries.priceToCoordinate(Number(line[`${keyA}_price`]));
  const startYB = root._candlesSeries.priceToCoordinate(Number(line[`${keyB}_price`]));
  const startMouseY = startEvent.clientY - rect.top;
  let moved = false;
  const onMove = (event) => {
    if (startYA === null || startYB === null) return;
    const dy = (event.clientY - rect.top) - startMouseY;
    if (!moved && Math.abs(dy) < 3) return;
    moved = true;
    const priceA = root._candlesSeries.coordinateToPrice(startYA + dy);
    const priceB = root._candlesSeries.coordinateToPrice(startYB + dy);
    if (priceA === null || priceB === null) return;
    line[`${keyA}_price`] = priceA;
    line[`${keyB}_price`] = priceB;
    repositionTrendlineOverlay(root);
  };
  const onUp = () => {
    document.removeEventListener("mousemove", onMove);
    document.removeEventListener("mouseup", onUp);
    if (!moved) return;
    updateTrendline(root, lineId, { [`${keyA}_price`]: line[`${keyA}_price`], [`${keyB}_price`]: line[`${keyB}_price`] });
  };
  document.addEventListener("mousemove", onMove);
  document.addEventListener("mouseup", onUp);
}

export function beginTrendlineBodyDrag(root, lineId, startEvent) {
  const chart = root._stockChart;
  const canvasDiv = root.querySelector("[data-stock-chart-canvas]");
  if (!chart || !canvasDiv || !root._candlesSeries) return;
  const line = (root._trendlines || []).find((item) => item.id === lineId);
  if (!line) return;
  const rect = canvasDiv.getBoundingClientRect();
  const timeScale = chart.timeScale();
  const startX1 = timeScale.timeToCoordinate(line.point1_date);
  const startY1 = root._candlesSeries.priceToCoordinate(Number(line.point1_price));
  const startX2 = timeScale.timeToCoordinate(line.point2_date);
  const startY2 = root._candlesSeries.priceToCoordinate(Number(line.point2_price));
  // A channel's second boundary (point3/point4) is independent of the main
  // line, but dragging the body should still carry the whole shape along
  // together rather than leaving that boundary behind.
  const hasSecondBoundary = line.kind === "channel"
    && line.point3_date != null && line.point3_price != null
    && line.point4_date != null && line.point4_price != null;
  const startX3 = hasSecondBoundary ? timeScale.timeToCoordinate(line.point3_date) : null;
  const startY3 = hasSecondBoundary ? root._candlesSeries.priceToCoordinate(Number(line.point3_price)) : null;
  const startX4 = hasSecondBoundary ? timeScale.timeToCoordinate(line.point4_date) : null;
  const startY4 = hasSecondBoundary ? root._candlesSeries.priceToCoordinate(Number(line.point4_price)) : null;
  // A brush stroke has no point3/point4 either, but it DOES have a whole
  // array of its own points that all need to translate together — snapshot
  // every one's starting pixel position once here (same idea as
  // startX1/startY1 above), then shift each by the live drag delta on every
  // move. A point that can't be projected (its date has scrolled out of
  // range) is left untouched rather than dropped, so the stroke's point
  // count — and thus its shape — never changes from a drag alone.
  const isBrush = line.kind === "brush";
  const startPathPositions = isBrush && Array.isArray(line.path)
    ? line.path.map(([date, price]) => ({
        x: timeScale.timeToCoordinate(date),
        y: root._candlesSeries.priceToCoordinate(Number(price)),
      }))
    : null;
  const startMouseX = startEvent.clientX - rect.left;
  const startMouseY = startEvent.clientY - rect.top;
  let moved = false;
  const onMove = (event) => {
    if (startX1 === null || startY1 === null || startX2 === null || startY2 === null) return;
    const dx = (event.clientX - rect.left) - startMouseX;
    const dy = (event.clientY - rect.top) - startMouseY;
    if (!moved && Math.hypot(dx, dy) < 3) return;
    moved = true;
    const time1 = timeScale.coordinateToTime(startX1 + dx);
    const price1 = root._candlesSeries.coordinateToPrice(startY1 + dy);
    const time2 = timeScale.coordinateToTime(startX2 + dx);
    const price2 = root._candlesSeries.coordinateToPrice(startY2 + dy);
    if (time1 === null || price1 === null || time2 === null || price2 === null) return;
    line.point1_date = String(time1); line.point1_price = price1;
    line.point2_date = String(time2); line.point2_price = price2;
    if (hasSecondBoundary && startX3 !== null && startY3 !== null && startX4 !== null && startY4 !== null) {
      const time3 = timeScale.coordinateToTime(startX3 + dx);
      const price3 = root._candlesSeries.coordinateToPrice(startY3 + dy);
      const time4 = timeScale.coordinateToTime(startX4 + dx);
      const price4 = root._candlesSeries.coordinateToPrice(startY4 + dy);
      if (time3 !== null && price3 !== null) { line.point3_date = String(time3); line.point3_price = price3; }
      if (time4 !== null && price4 !== null) { line.point4_date = String(time4); line.point4_price = price4; }
    }
    if (startPathPositions) {
      line.path = startPathPositions.map((pos, index) => {
        if (pos.x === null || pos.y === null) return line.path[index];
        // Same pixel->point conversion the initial draw uses (see
        // pixelToBrushPoint) — translating by raw dx/dy and reprojecting
        // through it keeps the sub-bar fraction correct after a drag,
        // instead of losing it back to bar-level (date-only) resolution
        // and reintroducing the exact jaggedness it exists to prevent.
        const point = pixelToBrushPoint(timeScale, root._candlesSeries, pos.x + dx, pos.y + dy);
        return point || line.path[index];
      });
    }
    repositionTrendlineOverlay(root);
  };
  const onUp = () => {
    document.removeEventListener("mousemove", onMove);
    document.removeEventListener("mouseup", onUp);
    if (!moved) return;
    const fields = {
      point1_date: line.point1_date, point1_price: line.point1_price,
      point2_date: line.point2_date, point2_price: line.point2_price,
    };
    if (hasSecondBoundary) {
      fields.point3_date = line.point3_date; fields.point3_price = line.point3_price;
      fields.point4_date = line.point4_date; fields.point4_price = line.point4_price;
    }
    if (isBrush) fields.path = line.path;
    updateTrendline(root, lineId, fields);
  };
  document.addEventListener("mousemove", onMove);
  document.addEventListener("mouseup", onUp);
}

// A horizontal line only has one meaningful degree of freedom — its price —
// so dragging it (anywhere along its length, there are no endpoint handles)
// only tracks vertical mouse movement and ignores x entirely.
export function beginHorizontalLineDrag(root, lineId, startEvent) {
  const canvasDiv = root.querySelector("[data-stock-chart-canvas]");
  if (!canvasDiv || !root._candlesSeries) return;
  const line = (root._trendlines || []).find((item) => item.id === lineId);
  if (!line) return;
  const rect = canvasDiv.getBoundingClientRect();
  const startY = startEvent.clientY - rect.top;
  let moved = false;
  const onMove = (event) => {
    const y = event.clientY - rect.top;
    if (!moved && Math.abs(y - startY) < 3) return;
    moved = true;
    const price = root._candlesSeries.coordinateToPrice(y);
    if (price === null) return;
    line.point1_price = price;
    line.point2_price = price;
    repositionTrendlineOverlay(root);
  };
  const onUp = () => {
    document.removeEventListener("mousemove", onMove);
    document.removeEventListener("mouseup", onUp);
    if (!moved) return;
    updateTrendline(root, lineId, { point1_price: line.point1_price, point2_price: line.point2_price });
  };
  document.addEventListener("mousemove", onMove);
  document.addEventListener("mouseup", onUp);
}

// Lazily-built floating panel for the selected line's color/width/lock/delete
// controls. Created once per chart root and reused — drawStockChart() only
// clears the canvas/markers/lines layers on redraw, not root's own children,
// so this survives EMA/window/period toggles same as the toolbar buttons.
export function getTrendlineToolbar(root) {
  if (root._trendlineToolbar) return root._trendlineToolbar;
  const toolbar = document.createElement("div");
  toolbar.className = "trendline-toolbar";
  toolbar.hidden = true;
  toolbar.addEventListener("mousedown", (event) => event.stopPropagation());

  const colors = document.createElement("div");
  colors.className = "tl-colors";
  TRENDLINE_COLORS.forEach((color) => {
    const swatch = document.createElement("button");
    swatch.type = "button";
    swatch.className = "tl-color";
    swatch.style.background = color;
    swatch.dataset.color = color;
    swatch.title = "线条颜色";
    swatch.addEventListener("click", () => {
      const line = (root._trendlines || []).find((item) => item.id === root._selectedTrendlineId);
      if (!line || line.locked) return;
      line.color = color;
      refreshTrendlineOverlay(root);
      updateTrendline(root, line.id, { color });
    });
    colors.appendChild(swatch);
  });

  const widths = document.createElement("div");
  widths.className = "tl-widths";
  TRENDLINE_WIDTHS.forEach((width) => {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "tl-width";
    button.dataset.width = String(width);
    button.title = `线宽 ${width}`;
    const bar = document.createElement("span");
    bar.style.height = `${width}px`;
    button.appendChild(bar);
    button.addEventListener("click", () => {
      const line = (root._trendlines || []).find((item) => item.id === root._selectedTrendlineId);
      if (!line || line.locked) return;
      line.width = width;
      refreshTrendlineOverlay(root);
      updateTrendline(root, line.id, { width });
    });
    widths.appendChild(button);
  });

  const fonts = document.createElement("div");
  fonts.className = "tl-fonts";
  TRENDLINE_FONT_SIZES.forEach((fontSize) => {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "tl-font";
    button.dataset.fontSize = String(fontSize);
    button.title = `字号 ${fontSize}`;
    button.textContent = "A";
    button.style.fontSize = `${fontSize}px`;
    button.addEventListener("click", () => {
      const line = (root._trendlines || []).find((item) => item.id === root._selectedTrendlineId);
      if (!line || line.locked) return;
      line.font_size = fontSize;
      refreshTrendlineOverlay(root);
      syncTrendlineToolbarState(root);
      updateTrendline(root, line.id, { font_size: fontSize });
    });
    fonts.appendChild(button);
  });

  const editButton = document.createElement("button");
  editButton.type = "button";
  editButton.className = "tl-edit";
  editButton.textContent = "编辑";
  editButton.addEventListener("click", () => {
    const line = (root._trendlines || []).find((item) => item.id === root._selectedTrendlineId);
    if (!line || line.locked) return;
    editLineText(root, line.id);
  });

  const lockButton = document.createElement("button");
  lockButton.type = "button";
  lockButton.className = "tl-lock";
  lockButton.addEventListener("click", () => {
    const line = (root._trendlines || []).find((item) => item.id === root._selectedTrendlineId);
    if (!line) return;
    line.locked = !line.locked;
    refreshTrendlineOverlay(root);
    updateTrendline(root, line.id, { locked: line.locked });
  });

  const deleteButton = document.createElement("button");
  deleteButton.type = "button";
  deleteButton.className = "tl-delete";
  deleteButton.textContent = "删除";
  deleteButton.addEventListener("click", () => {
    const lineId = root._selectedTrendlineId;
    if (!lineId) return;
    deselectTrendline(root);
    deleteTrendline(root, lineId);
  });

  const sep1 = document.createElement("span"); sep1.className = "tl-sep";
  const sep2 = document.createElement("span"); sep2.className = "tl-sep";
  const sep3 = document.createElement("span"); sep3.className = "tl-sep tl-created-sep";
  // When the selected drawing was made — read-only, so it sits last.
  const created = document.createElement("span");
  created.className = "tl-created";
  toolbar.append(colors, sep1, widths, fonts, sep2, editButton, lockButton, deleteButton, sep3, created);
  root.appendChild(toolbar);
  root._trendlineToolbar = toolbar;
  return toolbar;
}

export function syncTrendlineToolbarState(root) {
  const toolbar = root._trendlineToolbar;
  const line = (root._trendlines || []).find((item) => item.id === root._selectedTrendlineId);
  if (!toolbar || !line) return;
  const isNote = NOTE_LIKE_KINDS.includes(line.kind);
  const isRangeShape = RANGE_SHAPE_KINDS.includes(line.kind);
  toolbar.querySelectorAll(".tl-color").forEach((swatch) => {
    swatch.classList.toggle("active", swatch.dataset.color === line.color);
    swatch.disabled = !!line.locked;
  });
  // A note's color tints its pin/label, not a stroke — no line width to set.
  // A range shape is always tinted by direction (or neutral for
  // date-range), same as the Measure tool it's modeled on — there's no
  // free-pick color or stroke width to offer, so both controls hide.
  toolbar.querySelector(".tl-colors").style.display = isRangeShape ? "none" : "";
  toolbar.querySelector(".tl-widths").style.display = (isNote || isRangeShape) ? "none" : "";
  // Font size is the note's equivalent of stroke width -- shown only for a
  // note, exactly the inverse of when .tl-widths shows.
  toolbar.querySelector(".tl-fonts").style.display = (isNote && !isRangeShape) ? "" : "none";
  toolbar.querySelectorAll(".tl-sep")[0].style.display = (isNote || isRangeShape) ? "none" : "";
  toolbar.querySelectorAll(".tl-width").forEach((button) => {
    button.classList.toggle("active", Number(button.dataset.width) === Number(line.width));
    button.disabled = !!line.locked;
  });
  toolbar.querySelectorAll(".tl-font").forEach((button) => {
    const active = Number(button.dataset.fontSize) === Number(line.font_size || TRENDLINE_DEFAULT_FONT_SIZE);
    button.classList.toggle("active", active);
    button.disabled = !!line.locked;
  });
  const editButton = toolbar.querySelector(".tl-edit");
  editButton.textContent = line.text ? "编辑标注" : "加标注";
  editButton.disabled = !!line.locked;
  const lockButton = toolbar.querySelector(".tl-lock");
  lockButton.textContent = line.locked ? "🔒 已锁定" : "🔓 锁定";
  lockButton.classList.toggle("active", !!line.locked);
  const createdText = formatAnnotationCreatedAt(line.created_at);
  toolbar.querySelector(".tl-created").textContent = createdText ? `创建于 ${createdText}` : "";
  toolbar.querySelector(".tl-created").hidden = !createdText;
  toolbar.querySelector(".tl-created-sep").hidden = !createdText;
}

export function showTrendlineToolbar(root) {
  getTrendlineToolbar(root).hidden = false;
  syncTrendlineToolbarState(root);
}

export function hideTrendlineToolbar(root) {
  if (root._trendlineToolbar) root._trendlineToolbar.hidden = true;
}

// Fixed top-center, like TradingView — not anchored to the selected object's
// position. That space is normally empty, and pinning it there means the
// toolbar can never end up covering the very thing it's editing (a
// horizontal line's price label, a trend line's own annotation, etc.).
export function positionTrendlineToolbar(root, canvas) {
  const toolbar = root._trendlineToolbar;
  if (!toolbar || toolbar.hidden || !canvas) return;
  const toolbarWidth = toolbar.offsetWidth || 230;
  const left = Math.max(8, (canvas.clientWidth - toolbarWidth) / 2);
  toolbar.style.left = `${left}px`;
  toolbar.style.top = "10px";
}

// Click-to-place: first click drops a marker at the start point and starts
// a dashed line that follows the cursor; second click drops the end marker
// and saves the real line. Uses raw mousedown/mousemove listeners on the
// canvas instead of the library's own subscribeClick — Lightweight Charts
// treats two clicks less than ~300ms apart as a double-click and silently
// drops the first one, which was swallowing the start point whenever the
// two points were placed quickly. mousedown has no such coalescing.
export function exitAnyTrendlineDrawingMode(root) {
  if (root._drawingMode === "trend") exitTrendlineDrawingMode(root);
  else if (root._drawingMode === "channel") exitChannelDrawingMode(root);
  else if (root._drawingMode === "horizontal") exitHLineDrawingMode(root);
  else if (root._drawingMode === "note") exitNoteDrawingMode(root);
  else if (root._drawingMode === "text") exitTextDrawingMode(root);
  else if (root._drawingMode === "brush") exitBrushDrawingMode(root);
  else if (RANGE_TOOL_CONFIG[root._drawingMode]) exitRangeTool(root, root._drawingMode);
  else if (RANGE_SHAPE_KINDS.includes(root._drawingMode)) exitRangeShapeDrawingMode(root);
  // A finished measurement can be lingering with drawingMode already back to
  // null (it's single-shot) — clear it unconditionally whenever something
  // else is about to happen, not just while measure mode itself is active.
  clearMeasurementVisuals(root);
}

export function clearMeasurementVisuals(root) {
  root.querySelectorAll(".measure-box, .measure-axis-label, .measure-price-label").forEach((el) => el.remove());
  root.querySelector("[data-stock-chart-lines]")?.querySelectorAll(".measure-group").forEach((el) => el.remove());
  const chart = root._stockChart;
  if (chart && root._measureRangeChangeHandler) {
    chart.timeScale().unsubscribeVisibleLogicalRangeChange(root._measureRangeChangeHandler);
    root._measureRangeChangeHandler = null;
  }
}

export function enterTrendlineDrawingMode(root) {
  const chart = root._stockChart;
  const canvasDiv = root.querySelector("[data-stock-chart-canvas]");
  const svg = root.querySelector("[data-stock-chart-lines]");
  if (!chart || !canvasDiv) return;
  exitAnyTrendlineDrawingMode(root);
  deselectTrendline(root);
  root._drawingMode = "trend";
  root._trendlineFirstPoint = null;
  root.classList.add("is-drawing-trendline");
  const panel = root.closest(".stock-history-panel") || root.parentElement;
  const button = panel ? panel.querySelector("[data-stock-draw-trendline]") : null;
  if (button) { button.classList.add("active"); button.setAttribute("aria-pressed", "true"); }
  syncLineToolsMainButton(root);

  let previewGroup = null;
  const removePreview = () => { if (previewGroup) { previewGroup.remove(); previewGroup = null; } };
  root._trendlineRemovePreview = removePreview;

  root._trendlineMousedownHandler = (event) => {
    if (!root._candlesSeries) return;
    const rect = canvasDiv.getBoundingClientRect();
    const x = event.clientX - rect.left;
    const y = event.clientY - rect.top;
    const time = chart.timeScale().coordinateToTime(x);
    const price = root._candlesSeries.coordinateToPrice(y);
    if (time === null || price === null) return;
    if (!root._trendlineFirstPoint) {
      root._trendlineFirstPoint = { date: String(time), price };
      if (svg) {
        previewGroup = document.createElementNS(SVG_NS, "g");
        previewGroup.setAttribute("class", "trendline-preview");
        const startPoint = document.createElementNS(SVG_NS, "circle");
        startPoint.setAttribute("class", "trendline-point trendline-preview-point");
        startPoint.setAttribute("r", String(TRENDLINE_POINT_RADIUS));
        startPoint.setAttribute("fill", "none");
        startPoint.setAttribute("stroke", TRENDLINE_DEFAULT_COLOR);
        startPoint.setAttribute("stroke-width", "2");
        startPoint.setAttribute("cx", x);
        startPoint.setAttribute("cy", y);
        previewGroup.appendChild(startPoint);
        svg.appendChild(previewGroup);
      }
      return;
    }
    const point1 = root._trendlineFirstPoint;
    const point2 = { date: String(time), price };
    exitTrendlineDrawingMode(root);
    addTrendline(root, point1, point2);
  };
  root._trendlineMousemoveHandler = (event) => {
    if (!root._trendlineFirstPoint || !previewGroup || !root._candlesSeries) return;
    const rect = canvasDiv.getBoundingClientRect();
    const x1 = chart.timeScale().timeToCoordinate(root._trendlineFirstPoint.date);
    const y1 = root._candlesSeries.priceToCoordinate(root._trendlineFirstPoint.price);
    if (x1 === null || y1 === null) return;
    let rubberBand = previewGroup.querySelector(".trendline-preview-line");
    if (!rubberBand) {
      rubberBand = document.createElementNS(SVG_NS, "line");
      rubberBand.setAttribute("class", "trendline-visible trendline-preview-line");
      rubberBand.setAttribute("stroke", TRENDLINE_DEFAULT_COLOR);
      rubberBand.setAttribute("stroke-width", "2");
      previewGroup.insertBefore(rubberBand, previewGroup.firstChild);
    }
    // Pull the start end back off the ring's center, same as a selected
    // line's trimmed stroke — otherwise the rubber band visibly pierces the
    // start marker instead of pointing at its edge. Only the start end: the
    // cursor end has no ring (nothing's been placed there yet) and should
    // track the cursor exactly.
    const cursorX = event.clientX - rect.left, cursorY = event.clientY - rect.top;
    const dx = cursorX - x1, dy = cursorY - y1;
    const length = Math.hypot(dx, dy);
    const trim = TRENDLINE_POINT_RADIUS + 2;
    const startX = length > trim ? x1 + (dx / length) * trim : x1;
    const startY = length > trim ? y1 + (dy / length) * trim : y1;
    rubberBand.setAttribute("x1", startX); rubberBand.setAttribute("y1", startY);
    rubberBand.setAttribute("x2", cursorX); rubberBand.setAttribute("y2", cursorY);
  };
  canvasDiv.addEventListener("mousedown", root._trendlineMousedownHandler);
  canvasDiv.addEventListener("mousemove", root._trendlineMousemoveHandler);
}

export function exitTrendlineDrawingMode(root) {
  const canvasDiv = root.querySelector("[data-stock-chart-canvas]");
  if (canvasDiv && root._trendlineMousedownHandler) {
    canvasDiv.removeEventListener("mousedown", root._trendlineMousedownHandler);
  }
  if (canvasDiv && root._trendlineMousemoveHandler) {
    canvasDiv.removeEventListener("mousemove", root._trendlineMousemoveHandler);
  }
  if (root._trendlineRemovePreview) root._trendlineRemovePreview();
  root._drawingMode = null;
  root._trendlineFirstPoint = null;
  root._trendlineMousedownHandler = null;
  root._trendlineMousemoveHandler = null;
  root._trendlineRemovePreview = null;
  root.classList.remove("is-drawing-trendline");
  const panel = root.closest(".stock-history-panel") || root.parentElement;
  const button = panel ? panel.querySelector("[data-stock-draw-trendline]") : null;
  if (button) { button.classList.remove("active"); button.setAttribute("aria-pressed", "false"); }
  syncLineToolsMainButton(root);
}

// Parallel channel, matching TradingView's own three-click flow: click 1
// drops the main line's start, click 2 its end (identical to the trend-line
// rubber band up to this point), then click 3 drags a parallel second
// boundary out to whatever vertical offset the cursor is at — the preview
// shows the shaded fill + dashed midline live as that offset changes, so
// what you see while dragging is exactly what gets saved on the third click.
export function enterChannelDrawingMode(root) {
  const chart = root._stockChart;
  const canvasDiv = root.querySelector("[data-stock-chart-canvas]");
  const svg = root.querySelector("[data-stock-chart-lines]");
  if (!chart || !canvasDiv) return;
  exitAnyTrendlineDrawingMode(root);
  deselectTrendline(root);
  root._drawingMode = "channel";
  root._channelPoints = [];
  root.classList.add("is-drawing-trendline");
  const panel = root.closest(".stock-history-panel") || root.parentElement;
  const button = panel ? panel.querySelector("[data-stock-draw-channel]") : null;
  if (button) { button.classList.add("active"); button.setAttribute("aria-pressed", "true"); }
  syncLineToolsMainButton(root);

  let previewGroup = null;
  const removePreview = () => { if (previewGroup) { previewGroup.remove(); previewGroup = null; } };
  root._channelRemovePreview = removePreview;

  const buildPreviewSkeleton = () => {
    previewGroup = document.createElementNS(SVG_NS, "g");
    previewGroup.setAttribute("class", "trendline-preview");
    const fill = document.createElementNS(SVG_NS, "polygon");
    fill.setAttribute("class", "channel-fill");
    fill.setAttribute("fill", TRENDLINE_DEFAULT_COLOR);
    fill.style.display = "none";
    const line2 = document.createElementNS(SVG_NS, "line");
    line2.setAttribute("class", "trendline-visible channel-line2");
    line2.setAttribute("stroke", TRENDLINE_DEFAULT_COLOR);
    line2.setAttribute("stroke-width", "2");
    line2.style.display = "none";
    const midline = document.createElementNS(SVG_NS, "line");
    midline.setAttribute("class", "channel-midline");
    midline.setAttribute("stroke", TRENDLINE_DEFAULT_COLOR);
    midline.style.display = "none";
    const mainLine = document.createElementNS(SVG_NS, "line");
    mainLine.setAttribute("class", "trendline-visible trendline-preview-line");
    mainLine.setAttribute("stroke", TRENDLINE_DEFAULT_COLOR);
    mainLine.setAttribute("stroke-width", "2");
    const startPoint = document.createElementNS(SVG_NS, "circle");
    startPoint.setAttribute("class", "trendline-point trendline-preview-point");
    startPoint.setAttribute("r", String(TRENDLINE_POINT_RADIUS));
    startPoint.setAttribute("fill", "none");
    startPoint.setAttribute("stroke", TRENDLINE_DEFAULT_COLOR);
    startPoint.setAttribute("stroke-width", "2");
    previewGroup.append(fill, line2, midline, mainLine, startPoint);
    svg.appendChild(previewGroup);
  };

  root._channelMousedownHandler = (event) => {
    if (!root._candlesSeries) return;
    const rect = canvasDiv.getBoundingClientRect();
    const x = event.clientX - rect.left;
    const y = event.clientY - rect.top;
    const time = chart.timeScale().coordinateToTime(x);
    const price = root._candlesSeries.coordinateToPrice(y);
    if (time === null || price === null) return;
    const point = { date: String(time), price };

    if (root._channelPoints.length === 0) {
      root._channelPoints = [point];
      if (svg) {
        buildPreviewSkeleton();
        const startPoint = previewGroup.querySelector(".trendline-preview-point");
        startPoint.setAttribute("cx", x);
        startPoint.setAttribute("cy", y);
      }
      return;
    }
    if (root._channelPoints.length === 1) {
      root._channelPoints = [root._channelPoints[0], point];
      // Main line is now fixed — reveal the second boundary/midline/fill so
      // the third click's offset-drag has something visible to react to.
      if (previewGroup) {
        previewGroup.querySelector(".channel-fill").style.display = "";
        previewGroup.querySelector(".channel-line2").style.display = "";
        previewGroup.querySelector(".channel-midline").style.display = "";
      }
      return;
    }
    const [point1, point2] = root._channelPoints;
    // The 3rd click only sets a single offset — same one-click-for-width UX
    // as TradingView — which then becomes two independent corner points
    // (point3 sharing point1's date, point4 sharing point2's date) via a
    // uniform vertical translate, so the channel starts out perfectly
    // parallel even though point3/point4 can later be dragged independently.
    let point3 = point1, point4 = point2;
    const timeScale = chart.timeScale();
    const x1 = timeScale.timeToCoordinate(point1.date);
    const y1 = root._candlesSeries.priceToCoordinate(point1.price);
    const x2 = timeScale.timeToCoordinate(point2.date);
    const y2 = root._candlesSeries.priceToCoordinate(point2.price);
    const x3raw = timeScale.timeToCoordinate(point.date);
    const y3raw = root._candlesSeries.priceToCoordinate(point.price);
    if (x1 !== null && y1 !== null && x2 !== null && y2 !== null && x3raw !== null && y3raw !== null) {
      const dxMain = x2 - x1;
      const mainYAtX3 = dxMain !== 0 ? y1 + (y2 - y1) * (x3raw - x1) / dxMain : y1;
      const offsetY = y3raw - mainYAtX3;
      const price3 = root._candlesSeries.coordinateToPrice(y1 + offsetY);
      const price4 = root._candlesSeries.coordinateToPrice(y2 + offsetY);
      if (price3 !== null && price4 !== null) {
        point3 = { date: point1.date, price: price3 };
        point4 = { date: point2.date, price: price4 };
      }
    }
    exitChannelDrawingMode(root);
    // Land straight in the selected state, handles and toolbar showing —
    // matches TradingView, and gives the fresh channel's 6 handles somewhere
    // to be immediately useful.
    addTrendline(root, point1, point2, "channel", "", point3, point4).then((line) => {
      if (line) selectTrendline(root, line.id);
    });
  };

  root._channelMousemoveHandler = (event) => {
    if (!previewGroup || !root._candlesSeries) return;
    const rect = canvasDiv.getBoundingClientRect();
    const cursorX = event.clientX - rect.left, cursorY = event.clientY - rect.top;

    if (root._channelPoints.length === 1) {
      const x1 = chart.timeScale().timeToCoordinate(root._channelPoints[0].date);
      const y1 = root._candlesSeries.priceToCoordinate(root._channelPoints[0].price);
      if (x1 === null || y1 === null) return;
      const mainLine = previewGroup.querySelector(".trendline-preview-line");
      const dx = cursorX - x1, dy = cursorY - y1;
      const length = Math.hypot(dx, dy);
      const trim = TRENDLINE_POINT_RADIUS + 2;
      const startX = length > trim ? x1 + (dx / length) * trim : x1;
      const startY = length > trim ? y1 + (dy / length) * trim : y1;
      mainLine.setAttribute("x1", startX); mainLine.setAttribute("y1", startY);
      mainLine.setAttribute("x2", cursorX); mainLine.setAttribute("y2", cursorY);
      return;
    }
    if (root._channelPoints.length === 2) {
      const [point1, point2] = root._channelPoints;
      const x1 = chart.timeScale().timeToCoordinate(point1.date);
      const y1 = root._candlesSeries.priceToCoordinate(point1.price);
      const x2 = chart.timeScale().timeToCoordinate(point2.date);
      const y2 = root._candlesSeries.priceToCoordinate(point2.price);
      if (x1 === null || y1 === null || x2 === null || y2 === null) return;
      const mainLine = previewGroup.querySelector(".trendline-preview-line");
      mainLine.setAttribute("x1", x1); mainLine.setAttribute("y1", y1);
      mainLine.setAttribute("x2", x2); mainLine.setAttribute("y2", y2);
      const dxMain = x2 - x1;
      const mainYAtCursor = dxMain !== 0 ? y1 + (y2 - y1) * (cursorX - x1) / dxMain : y1;
      const offsetY = cursorY - mainYAtCursor;
      const line2 = previewGroup.querySelector(".channel-line2");
      line2.setAttribute("x1", x1); line2.setAttribute("y1", y1 + offsetY);
      line2.setAttribute("x2", x2); line2.setAttribute("y2", y2 + offsetY);
      const midline = previewGroup.querySelector(".channel-midline");
      midline.setAttribute("x1", x1); midline.setAttribute("y1", y1 + offsetY / 2);
      midline.setAttribute("x2", x2); midline.setAttribute("y2", y2 + offsetY / 2);
      const fill = previewGroup.querySelector(".channel-fill");
      fill.setAttribute("points", `${x1},${y1} ${x2},${y2} ${x2},${y2 + offsetY} ${x1},${y1 + offsetY}`);
    }
  };

  canvasDiv.addEventListener("mousedown", root._channelMousedownHandler);
  canvasDiv.addEventListener("mousemove", root._channelMousemoveHandler);
}

export function exitChannelDrawingMode(root) {
  const canvasDiv = root.querySelector("[data-stock-chart-canvas]");
  if (canvasDiv && root._channelMousedownHandler) {
    canvasDiv.removeEventListener("mousedown", root._channelMousedownHandler);
  }
  if (canvasDiv && root._channelMousemoveHandler) {
    canvasDiv.removeEventListener("mousemove", root._channelMousemoveHandler);
  }
  if (root._channelRemovePreview) root._channelRemovePreview();
  root._drawingMode = null;
  root._channelPoints = [];
  root._channelMousedownHandler = null;
  root._channelMousemoveHandler = null;
  root._channelRemovePreview = null;
  root.classList.remove("is-drawing-trendline");
  const panel = root.closest(".stock-history-panel") || root.parentElement;
  const button = panel ? panel.querySelector("[data-stock-draw-channel]") : null;
  if (button) { button.classList.remove("active"); button.setAttribute("aria-pressed", "false"); }
  syncLineToolsMainButton(root);
}

// Horizontal line: a single click commits it (there's only one degree of
// freedom — price), with a dashed line tracking the cursor's Y beforehand so
// you can see where it'll land before you click.
export function enterHLineDrawingMode(root) {
  const chart = root._stockChart;
  const canvasDiv = root.querySelector("[data-stock-chart-canvas]");
  const svg = root.querySelector("[data-stock-chart-lines]");
  if (!chart || !canvasDiv) return;
  exitAnyTrendlineDrawingMode(root);
  deselectTrendline(root);
  root._drawingMode = "horizontal";
  root.classList.add("is-drawing-trendline");
  const panel = root.closest(".stock-history-panel") || root.parentElement;
  const button = panel ? panel.querySelector("[data-stock-draw-hline]") : null;
  if (button) { button.classList.add("active"); button.setAttribute("aria-pressed", "true"); }
  syncLineToolsMainButton(root);

  let previewLine = null;
  const removePreview = () => { if (previewLine) { previewLine.remove(); previewLine = null; } };
  root._hlineRemovePreview = removePreview;

  root._hlineMousemoveHandler = (event) => {
    if (!svg) return;
    const rect = canvasDiv.getBoundingClientRect();
    const y = event.clientY - rect.top;
    if (!previewLine) {
      previewLine = document.createElementNS(SVG_NS, "line");
      previewLine.setAttribute("class", "trendline-visible trendline-preview-line");
      previewLine.setAttribute("stroke", TRENDLINE_DEFAULT_COLOR);
      previewLine.setAttribute("stroke-width", "2");
      svg.appendChild(previewLine);
    }
    const priceScaleWidth = root._candlesSeries.priceScale().width ? root._candlesSeries.priceScale().width() : 52;
    previewLine.setAttribute("x1", "0");
    previewLine.setAttribute("x2", String(Math.max(0, canvasDiv.clientWidth - priceScaleWidth)));
    previewLine.setAttribute("y1", String(y));
    previewLine.setAttribute("y2", String(y));
  };
  root._hlineMousedownHandler = (event) => {
    if (!root._candlesSeries) return;
    const rect = canvasDiv.getBoundingClientRect();
    const time = chart.timeScale().coordinateToTime(event.clientX - rect.left);
    const price = root._candlesSeries.coordinateToPrice(event.clientY - rect.top);
    if (time === null || price === null) return;
    exitHLineDrawingMode(root);
    addTrendline(root, { date: String(time), price }, { date: String(time), price }, "horizontal");
  };
  canvasDiv.addEventListener("mousemove", root._hlineMousemoveHandler);
  canvasDiv.addEventListener("mousedown", root._hlineMousedownHandler);
}

export function exitHLineDrawingMode(root) {
  const canvasDiv = root.querySelector("[data-stock-chart-canvas]");
  if (canvasDiv && root._hlineMousedownHandler) canvasDiv.removeEventListener("mousedown", root._hlineMousedownHandler);
  if (canvasDiv && root._hlineMousemoveHandler) canvasDiv.removeEventListener("mousemove", root._hlineMousemoveHandler);
  if (root._hlineRemovePreview) root._hlineRemovePreview();
  root._drawingMode = null;
  root._hlineMousedownHandler = null;
  root._hlineMousemoveHandler = null;
  root._hlineRemovePreview = null;
  root.classList.remove("is-drawing-trendline");
  const panel = root.closest(".stock-history-panel") || root.parentElement;
  const button = panel ? panel.querySelector("[data-stock-draw-hline]") : null;
  if (button) { button.classList.remove("active"); button.setAttribute("aria-pressed", "false"); }
  syncLineToolsMainButton(root);
}

// Freehand brush: unlike every click-to-place tool above, this is a single
// continuous mousedown->mousemove->mouseup drag, sampled into a point array
// as it happens (distance-decimated + capped, see BRUSH_MIN_STEP_PX/
// BRUSH_MAX_POINTS) rather than two or three discrete clicks. The live
// preview is built straight from the same raw canvas-relative pixel
// coordinates being collected — no time/price conversion happens until
// mouseup, exactly like every other preview in this file only converts its
// final point(s) once the shape is actually confirmed.
export function enterBrushDrawingMode(root) {
  const chart = root._stockChart;
  const canvasDiv = root.querySelector("[data-stock-chart-canvas]");
  const svg = root.querySelector("[data-stock-chart-lines]");
  if (!chart || !canvasDiv || !svg) return;
  exitAnyTrendlineDrawingMode(root);
  deselectTrendline(root);
  root._drawingMode = "brush";
  root.classList.add("is-drawing-trendline");
  // The chart's own built-in drag-to-pan (handleScroll.pressedMouseMove)
  // reads from the exact same mousedown+move+mouseup gesture a brush stroke
  // is drawn with — left enabled, the K-line background visibly scrolls
  // underneath the cursor while drawing. Every other tool in this file only
  // ever does discrete clicks (no held-down drag), so this conflict never
  // came up before brush. Snapshot whatever the chart's interaction options
  // currently are and restore them verbatim on exit, rather than hardcoding
  // "the" defaults, so this stays correct even if chart-core.js's own
  // baseChartOptions change later.
  // chart.options() hands back a LIVE reference into the chart's internal
  // option objects, not a copy — applyOptions() below mutates those same
  // nested objects' fields to false in place rather than replacing them
  // wholesale, so a plain reference here would "snapshot" something that
  // silently turns into the disabled state too, making the restore on exit
  // a no-op. Deep-cloning is what actually freezes the original values.
  root._brushPrevHandleScroll = JSON.parse(JSON.stringify(chart.options().handleScroll));
  root._brushPrevHandleScale = JSON.parse(JSON.stringify(chart.options().handleScale));
  chart.applyOptions({ handleScroll: false, handleScale: false });
  const panel = root.closest(".stock-history-panel") || root.parentElement;
  const button = panel ? panel.querySelector("[data-stock-draw-brush]") : null;
  if (button) { button.classList.add("active"); button.setAttribute("aria-pressed", "true"); }

  let dragging = false;
  let rawPoints = [];
  let previewPath = null;
  const buildD = (pts) => `M ${pts.map((p) => `${p.x},${p.y}`).join(" L ")}`;

  root._brushMousedownHandler = (event) => {
    if (!root._candlesSeries) return;
    dragging = true;
    const rect = canvasDiv.getBoundingClientRect();
    rawPoints = [{ x: event.clientX - rect.left, y: event.clientY - rect.top }];
    previewPath = document.createElementNS(SVG_NS, "path");
    previewPath.setAttribute("class", "trendline-visible brush-stroke");
    previewPath.setAttribute("fill", "none");
    previewPath.setAttribute("stroke", TRENDLINE_DEFAULT_COLOR);
    previewPath.setAttribute("stroke-width", "2");
    previewPath.setAttribute("stroke-linecap", "round");
    previewPath.setAttribute("stroke-linejoin", "round");
    previewPath.setAttribute("d", buildD(rawPoints));
    svg.appendChild(previewPath);
  };
  root._brushMousemoveHandler = (event) => {
    if (!dragging || rawPoints.length >= BRUSH_MAX_POINTS) return;
    const rect = canvasDiv.getBoundingClientRect();
    const x = event.clientX - rect.left, y = event.clientY - rect.top;
    const last = rawPoints[rawPoints.length - 1];
    if (Math.hypot(x - last.x, y - last.y) < BRUSH_MIN_STEP_PX) return;
    rawPoints.push({ x, y });
    if (previewPath) previewPath.setAttribute("d", buildD(rawPoints));
  };
  root._brushMouseupHandler = async () => {
    if (!dragging) return;
    dragging = false;
    const points = rawPoints;
    rawPoints = [];
    // Captured into a local const, then detached from the shared closure
    // variable right away — brush stays armed (see below), so a new stroke
    // could start (and get its own previewPath) before this one's
    // addTrendline below finishes awaiting its network round-trip; without
    // this, removing "whatever previewPath currently is" after that await
    // would end up deleting the NEXT stroke's still-in-progress preview
    // instead of this one's.
    const preview = previewPath;
    previewPath = null;
    // Unlike every click-to-place tool above, brush stays armed after each
    // stroke instead of auto-exiting — TradingView's own brush behaves the
    // same way, since brush use is typically several quick scribbles in a
    // row rather than one precise placement. The only ways out are the
    // toolbar button's own toggle (see chart-toolbar.js) or Escape, below.
    if (points.length < 2) { if (preview) preview.remove(); return; } // a plain click with no real drag draws nothing
    const path = points
      .map((p) => pixelToBrushPoint(chart.timeScale(), root._candlesSeries, p.x, p.y))
      .filter(Boolean);
    if (path.length < 2) { if (preview) preview.remove(); return; }
    const point1 = { date: path[0][0], price: path[0][1] };
    const point2 = { date: path[path.length - 1][0], price: path[path.length - 1][1] };
    // Keep the live preview on screen until the persisted stroke is
    // actually rendered in its place — addTrendline awaits a network
    // round-trip before refreshTrendlineOverlay draws the real <path>,
    // and removing the preview immediately on mouseup (before that
    // finishes) left a visible gap where the stroke briefly vanished, then
    // popped back in a moment later once the response came back.
    const line = await addTrendline(root, point1, point2, "brush", "", null, null, path);
    if (preview) preview.remove();
    // Matches TradingView's own brush: the stroke just drawn is selected
    // (its color/width toolbar shows up) and STAYS selected — the current
    // selection only moves on once another stroke is actually confirmed,
    // not merely by starting a new drag — which selectTrendline already
    // gives for free (there's only ever one root._selectedTrendlineId slot,
    // so selecting the new one automatically drops the old one).
    if (line) selectTrendline(root, line.id);
  };
  // Since brush no longer auto-exits after a stroke, Escape is the keyboard
  // way out — every other tool never needed this (they're single-shot, so
  // there's never a lingering "armed" state to cancel out of).
  root._brushEscapeHandler = (event) => {
    if (event.key !== "Escape" || root._drawingMode !== "brush") return;
    if (dragging) {
      dragging = false;
      rawPoints = [];
      if (previewPath) { previewPath.remove(); previewPath = null; }
    }
    exitBrushDrawingMode(root);
  };
  canvasDiv.addEventListener("mousedown", root._brushMousedownHandler);
  canvasDiv.addEventListener("mousemove", root._brushMousemoveHandler);
  document.addEventListener("mouseup", root._brushMouseupHandler);
  document.addEventListener("keydown", root._brushEscapeHandler);
}

export function exitBrushDrawingMode(root) {
  const canvasDiv = root.querySelector("[data-stock-chart-canvas]");
  if (canvasDiv && root._brushMousedownHandler) canvasDiv.removeEventListener("mousedown", root._brushMousedownHandler);
  if (canvasDiv && root._brushMousemoveHandler) canvasDiv.removeEventListener("mousemove", root._brushMousemoveHandler);
  if (root._brushMouseupHandler) document.removeEventListener("mouseup", root._brushMouseupHandler);
  if (root._brushEscapeHandler) document.removeEventListener("keydown", root._brushEscapeHandler);
  if (root._stockChart && root._brushPrevHandleScroll !== undefined && root._brushPrevHandleScroll !== null) {
    root._stockChart.applyOptions({ handleScroll: root._brushPrevHandleScroll, handleScale: root._brushPrevHandleScale });
  }
  root._drawingMode = null;
  root._brushMousedownHandler = null;
  root._brushMousemoveHandler = null;
  root._brushMouseupHandler = null;
  root._brushEscapeHandler = null;
  root._brushPrevHandleScroll = null;
  root._brushPrevHandleScale = null;
  root.classList.remove("is-drawing-trendline");
  const panel = root.closest(".stock-history-panel") || root.parentElement;
  const button = panel ? panel.querySelector("[data-stock-draw-brush]") : null;
  if (button) { button.classList.remove("active"); button.setAttribute("aria-pressed", "false"); }
}

// Price Range / Date Range / Date and Price Range: same click-click flow as
// a trend line (first click drops the anchor, a live preview tracks the
// cursor, second click locks it in and persists it via addTrendline) — the
// only difference from enterTrendlineDrawingMode is that the live preview
// renders the tool's actual shape (via buildRangeShapeChildren/
// positionRangeShapeChildren, the same functions positionTrendlines uses
// for the persisted version) instead of a plain rubber-band line, so what's
// dragged out is exactly what gets saved.
export function enterRangeShapeDrawingMode(root, kind) {
  const chart = root._stockChart;
  const canvasDiv = root.querySelector("[data-stock-chart-canvas]");
  const svg = root.querySelector("[data-stock-chart-lines]");
  if (!chart || !canvasDiv || !svg) return;
  exitAnyTrendlineDrawingMode(root);
  deselectTrendline(root);
  root._drawingMode = kind;
  root._rangeShapeFirstPoint = null;
  root.classList.add("is-drawing-trendline");
  const panel = root.closest(".stock-history-panel") || root.parentElement;
  const button = panel ? panel.querySelector(RANGE_SHAPE_TOOL_BUTTON[kind]) : null;
  if (button) { button.classList.add("active"); button.setAttribute("aria-pressed", "true"); }
  syncLineToolsMainButton(root);

  let previewGroup = null;
  let previewLabel = null;
  const removePreview = () => {
    if (previewGroup) { previewGroup.remove(); previewGroup = null; }
    if (previewLabel) { previewLabel.remove(); previewLabel = null; }
  };
  root._rangeShapeRemovePreview = removePreview;

  root._rangeShapeMousedownHandler = (event) => {
    if (!root._candlesSeries) return;
    const rect = canvasDiv.getBoundingClientRect();
    const x = event.clientX - rect.left;
    const y = event.clientY - rect.top;
    const time = chart.timeScale().coordinateToTime(x);
    const price = root._candlesSeries.coordinateToPrice(y);
    if (time === null || price === null) return;
    if (!root._rangeShapeFirstPoint) {
      root._rangeShapeFirstPoint = { date: String(time), price, x, y };
      previewGroup = document.createElementNS(SVG_NS, "g");
      previewGroup.setAttribute("class", "trendline-preview");
      buildRangeShapeChildren(previewGroup, kind);
      svg.appendChild(previewGroup);
      return;
    }
    const point1 = { date: root._rangeShapeFirstPoint.date, price: root._rangeShapeFirstPoint.price };
    const point2 = { date: String(time), price };
    const pendingSimilarSearch = root._pendingSimilarSearch;
    root._pendingSimilarSearch = false;
    exitRangeShapeDrawingMode(root);
    if (pendingSimilarSearch) {
      // This box was only ever a way to pick the reference dates — it's not
      // something the user meant to leave annotated on their chart, so
      // unlike every other range-shape tool, it doesn't get persisted.
      openSimilarSearchPanel(root.dataset.stockTicker, point1.date, point2.date, "all");
    } else {
      addTrendline(root, point1, point2, kind);
    }
  };
  root._rangeShapeMousemoveHandler = (event) => {
    const origin = root._rangeShapeFirstPoint;
    if (!origin || !previewGroup || !root._candlesSeries) return;
    const rect = canvasDiv.getBoundingClientRect();
    const curX = event.clientX - rect.left, curY = event.clientY - rect.top;
    const curTime = chart.timeScale().coordinateToTime(curX);
    const curPrice = root._candlesSeries.coordinateToPrice(curY);
    if (curPrice === null) return;
    const up = curPrice >= origin.price;
    const placement = positionRangeShapeChildren(previewGroup, kind, origin.x, origin.y, curX, curY, up);
    const readout = computeRangeShapeReadout(
      root, kind, origin.date, curTime !== null ? String(curTime) : origin.date, origin.price, curPrice,
    );
    if (!previewLabel) {
      previewLabel = document.createElement("div");
      previewLabel.className = "range-shape-label";
      root.appendChild(previewLabel);
    }
    previewLabel.textContent = readout.text;
    previewLabel.classList.toggle("up", readout.tinted && readout.up);
    previewLabel.classList.toggle("down", readout.tinted && !readout.up);
    previewLabel.classList.toggle("neutral", !readout.tinted);
    previewLabel.style.left = `${canvasDiv.offsetLeft + placement.midX}px`;
    previewLabel.style.top = `${canvasDiv.offsetTop + placement.labelY}px`;
  };
  canvasDiv.addEventListener("mousedown", root._rangeShapeMousedownHandler);
  canvasDiv.addEventListener("mousemove", root._rangeShapeMousemoveHandler);
}

export function exitRangeShapeDrawingMode(root) {
  const canvasDiv = root.querySelector("[data-stock-chart-canvas]");
  if (canvasDiv && root._rangeShapeMousedownHandler) canvasDiv.removeEventListener("mousedown", root._rangeShapeMousedownHandler);
  if (canvasDiv && root._rangeShapeMousemoveHandler) canvasDiv.removeEventListener("mousemove", root._rangeShapeMousemoveHandler);
  if (root._rangeShapeRemovePreview) root._rangeShapeRemovePreview();
  const kind = root._drawingMode;
  root._drawingMode = null;
  root._rangeShapeFirstPoint = null;
  root._rangeShapeMousedownHandler = null;
  root._rangeShapeMousemoveHandler = null;
  root._rangeShapeRemovePreview = null;
  root.classList.remove("is-drawing-trendline");
  const panel = root.closest(".stock-history-panel") || root.parentElement;
  const button = panel ? panel.querySelector(RANGE_SHAPE_TOOL_BUTTON[kind] || "[data-never-matches]") : null;
  if (button) { button.classList.remove("active"); button.setAttribute("aria-pressed", "false"); }
  syncLineToolsMainButton(root);
}

// Note: a single click picks the anchor point, then a native prompt() asks
// for the text — no rubber-band preview needed since there's nothing to
// stretch between two points.
export function enterNoteDrawingMode(root) {
  const chart = root._stockChart;
  const canvasDiv = root.querySelector("[data-stock-chart-canvas]");
  if (!chart || !canvasDiv) return;
  exitAnyTrendlineDrawingMode(root);
  deselectTrendline(root);
  root._drawingMode = "note";
  root.classList.add("is-drawing-trendline");
  const panel = root.closest(".stock-history-panel") || root.parentElement;
  const button = panel ? panel.querySelector('[data-stock-line-tool="note"]') : null;
  if (button) { button.classList.add("active"); button.setAttribute("aria-pressed", "true"); }
  syncLineToolsMainButton(root);

  root._noteMousedownHandler = (event) => {
    if (!root._candlesSeries) return;
    const rect = canvasDiv.getBoundingClientRect();
    const x = event.clientX - rect.left;
    const y = event.clientY - rect.top;
    const time = chart.timeScale().coordinateToTime(x);
    const price = root._candlesSeries.coordinateToPrice(y);
    if (time === null || price === null) return;
    exitNoteDrawingMode(root);
    // Snapped to the pin's own bar center (not the raw click x) for the
    // same reason the label position gets snapped below: whatever the pin
    // renders at HERE has to match pixel-for-pixel where positionNotes
    // will put it after save (timeToCoordinate(point1_date), always a bar
    // center) — otherwise the two-bars-over label offset only holds true
    // relative to a pin position that itself moves on save, so the gap
    // between them still isn't the same amount each time.
    const snappedPinX = chart.timeScale().timeToCoordinate(time) ?? x;
    const pinLeft = canvasDiv.offsetLeft + snappedPinX, pinTop = canvasDiv.offsetTop + y;
    // The label defaults to sitting a bit to the pin's right instead of
    // stacked exactly on it, same as every already-placed note. Picking
    // that default date by adding a fixed PIXEL offset to the click and
    // then snapping to the nearest bar (an earlier version of this) made
    // the resulting gap depend on exactly where within its OWN bar the
    // pin was clicked — anywhere from a full bar short of the target to a
    // full bar past it — which is why the gap visibly varied from one
    // note to the next even at the same zoom level. Looking up the pin's
    // bar INDEX in the loaded data and stepping a fixed number of bars
    // forward has no such dependency: bars are evenly spaced, so N bars
    // over is the exact same pixel distance every time, regardless of the
    // sub-pixel spot inside the pin's own bar that was actually clicked.
    const allDates = [...(root._allRows || []).map((row) => row.trade_date), ...(root._dailyFutureTradingDates || [])];
    const pinIndex = allDates.indexOf(String(time));
    // allDates is always the DAILY list regardless of 日K/周K — in week
    // view each visible bar covers ~5 of those daily entries, so stepping
    // by the same raw bar count there would only cross a sliver of one
    // visible weekly bar instead of a couple of them.
    const periodStepMultiplier = root.dataset.stockPeriodCurrent === "week" ? 5 : 1;
    // A fixed default gap, chosen ONCE and never touched again while
    // typing -- unlike the note's own final rendering (positionNotes,
    // centered on point2), the EDITOR is opened LEFT-anchored (see
    // leftAnchored below): its left edge sits exactly at labelLeft the
    // entire time you type, growing only rightward, away from the pin.
    // That's what a fresh note's pin/label relationship always starts as
    // (label is placed to the pin's right), so there's no "which side is
    // the pin on" ambiguity to resolve here the way a freely-dragged
    // existing note's connector has to handle (see positionNotes). Two
    // earlier versions of this either recomputed the label's actual DATE
    // live on every resize (bar-quantized, so position visibly stepped/
    // flickered as you typed) or left it needing a REACTIVE widen-if-
    // still-covering check at confirm (fine for avoiding overlap, but a
    // short note's box still started close and could jump wider once it
    // grew long). Left-anchoring sidesteps both: the box can never reach
    // the pin regardless of width (it only ever grows away from it), so
    // there's nothing to avoid and nothing to recompute while typing.
    const labelStep = NOTE_LABEL_DEFAULT_OFFSET_BARS * periodStepMultiplier;
    const labelTime = pinIndex >= 0 ? (allDates[pinIndex + labelStep] || allDates[allDates.length - 1] || time) : time;
    const snappedLabelX = chart.timeScale().timeToCoordinate(labelTime) ?? (x + NOTE_LABEL_DEFAULT_OFFSET_X);
    const labelLeft = canvasDiv.offsetLeft + snappedLabelX;
    const labelTop = pinTop;
    // The real pin/connector only exist once addTrendline's POST
    // round-trips and renderNotes picks them up — without stand-ins here,
    // the point this note will actually anchor to is invisible for the
    // entire time the text input is open, which reads as if only a
    // freestanding text box is being placed, with no anchor at all. Its
    // length is simply labelLeft - pinLeft -- constant for the same reason
    // the label's own position is, so unlike before this needs computing
    // only once, not on every resize.
    const previewPin = document.createElement("div");
    previewPin.className = "trendline-note-pin";
    previewPin.style.left = `${pinLeft}px`;
    previewPin.style.top = `${pinTop}px`;
    previewPin.style.background = TRENDLINE_DEFAULT_COLOR;
    const previewConnector = document.createElement("div");
    previewConnector.className = "trendline-note-connector";
    previewConnector.style.left = `${pinLeft}px`;
    previewConnector.style.top = `${pinTop}px`;
    previewConnector.style.width = `${Math.max(0, labelLeft - pinLeft)}px`;
    previewConnector.style.background = TRENDLINE_DEFAULT_COLOR;
    root.appendChild(previewConnector);
    root.appendChild(previewPin);
    openNoteTextEditor(root, labelLeft, labelTop, "", (text, editorWidth) => {
      previewPin.remove();
      previewConnector.remove();
      if (!text) return;
      // positionNotes() renders every note CENTERED on point2 (so it can
      // handle a note dragged to either side of its pin, not just one
      // that's always to the right the way a fresh one is) -- but the
      // editor was just left-anchored at labelLeft the whole time you
      // typed. Saving labelLeft itself as point2 would have
      // positionNotes() re-center the finished box ON that pixel instead
      // of treating it as the box's edge, visibly shifting it left by
      // half its own width the instant it's confirmed. Converting to the
      // equivalent CENTER coordinate here (left edge + half the REAL
      // final width) makes point2 mean what positionNotes() expects,
      // while landing the rendered box at the EXACT same on-screen edge
      // the editor already had -- so there's still no confirm-time jump,
      // just a translation between two different (but equivalent) ways of
      // describing the same box.
      let finalLabelTime = labelTime;
      if (editorWidth) {
        const centerX = (labelLeft - canvasDiv.offsetLeft) + editorWidth / 2;
        const centerTime = chart.timeScale().coordinateToTime(centerX);
        if (centerTime !== null) finalLabelTime = centerTime;
      }
      addTrendline(root, { date: String(time), price }, { date: String(finalLabelTime), price }, "note", text);
    }, 0, 190, true, TRENDLINE_DEFAULT_FONT_SIZE, "left");
  };
  canvasDiv.addEventListener("mousedown", root._noteMousedownHandler);
}

export function exitNoteDrawingMode(root) {
  const canvasDiv = root.querySelector("[data-stock-chart-canvas]");
  if (canvasDiv && root._noteMousedownHandler) canvasDiv.removeEventListener("mousedown", root._noteMousedownHandler);
  root._drawingMode = null;
  root._noteMousedownHandler = null;
  root.classList.remove("is-drawing-trendline");
  const panel = root.closest(".stock-history-panel") || root.parentElement;
  const button = panel ? panel.querySelector('[data-stock-line-tool="note"]') : null;
  if (button) { button.classList.remove("active"); button.setAttribute("aria-pressed", "false"); }
  syncLineToolsMainButton(root);
}

// "文字标注" (free text): a bare card with nothing to anchor to. A single
// click drops it — no rubber-band, no preview pin/connector (there's
// nothing to preview a connection to), and point1/point2 are always saved
// identical since point1 is never read for this kind (see NOTE_LIKE_KINDS
// and positionNotes' isFreeText branch).
export function enterTextDrawingMode(root) {
  const chart = root._stockChart;
  const canvasDiv = root.querySelector("[data-stock-chart-canvas]");
  if (!chart || !canvasDiv) return;
  exitAnyTrendlineDrawingMode(root);
  deselectTrendline(root);
  root._drawingMode = "text";
  root.classList.add("is-drawing-trendline");
  const panel = root.closest(".stock-history-panel") || root.parentElement;
  const button = panel ? panel.querySelector('[data-stock-line-tool="text"]') : null;
  if (button) { button.classList.add("active"); button.setAttribute("aria-pressed", "true"); }
  syncLineToolsMainButton(root);

  root._textMousedownHandler = (event) => {
    if (!root._candlesSeries) return;
    const rect = canvasDiv.getBoundingClientRect();
    const x = event.clientX - rect.left;
    const y = event.clientY - rect.top;
    const time = chart.timeScale().coordinateToTime(x);
    const price = root._candlesSeries.coordinateToPrice(y);
    if (time === null || price === null) return;
    exitTextDrawingMode(root);
    const boxLeft = canvasDiv.offsetLeft + x, boxTop = canvasDiv.offsetTop + y;
    openNoteTextEditor(root, boxLeft, boxTop, "", (text, editorWidth) => {
      if (!text) return;
      // Same edge->center reconciliation as a fresh note's editor: the
      // editor opened left-anchored at the click point, but positionNotes()
      // always centers the saved box on point2 -- convert the edge back to
      // the equivalent center so there's no confirm-time jump.
      let finalTime = time;
      if (editorWidth) {
        const centerX = x + editorWidth / 2;
        const centerTime = chart.timeScale().coordinateToTime(centerX);
        if (centerTime !== null) finalTime = centerTime;
      }
      addTrendline(root, { date: String(finalTime), price }, { date: String(finalTime), price }, "text", text);
    }, 0, 190, true, TRENDLINE_DEFAULT_FONT_SIZE, "left");
  };
  canvasDiv.addEventListener("mousedown", root._textMousedownHandler);
}

export function exitTextDrawingMode(root) {
  const canvasDiv = root.querySelector("[data-stock-chart-canvas]");
  if (canvasDiv && root._textMousedownHandler) canvasDiv.removeEventListener("mousedown", root._textMousedownHandler);
  root._drawingMode = null;
  root._textMousedownHandler = null;
  root.classList.remove("is-drawing-trendline");
  const panel = root.closest(".stock-history-panel") || root.parentElement;
  const button = panel ? panel.querySelector('[data-stock-line-tool="text"]') : null;
  if (button) { button.classList.remove("active"); button.setAttribute("aria-pressed", "false"); }
  syncLineToolsMainButton(root);
}

// Count of loaded daily bars strictly between two dates (inclusive), minus
// one — matches the "N bars" a charting tool's measure readout usually
// shows, i.e. how many trading days elapsed, not how many candles the span
// covers.
export function countTradingDaysBetween(root, dateA, dateB) {
  const rows = root._allRows || [];
  const future = root._dailyFutureTradingDates || [];
  if (!rows.length && !future.length) return 0;
  const lo = dateA <= dateB ? dateA : dateB;
  const hi = dateA <= dateB ? dateB : dateA;
  const realCount = rows.filter((row) => row.trade_date >= lo && row.trade_date <= hi).length;
  // Measuring (or drawing) into the whitespace margin past the last real bar
  // needs its span counted too — those synthetic weekday dates approximate
  // real future trading days closely enough for a day-count readout.
  const futureCount = future.filter((date) => date >= lo && date <= hi).length;
  return Math.max(0, realCount + futureCount - 1);
}

// Measure tool: click-drag between two points shows a live readout (price
// change, % change, trading days spanned) plus a shaded zone, TradingView's
// "Measure" tool. Nothing is persisted — it's gone the moment you release
// the mouse — and unlike the other drawing tools this one stays active
// across repeated drags so you don't have to reselect it every time.
// Click-click, like TradingView's measure tool — not click-drag. First
// click drops the origin and the readout appears immediately (at zero);
// moving the mouse from there live-updates it continuously; second click
// locks it in as a fixed result. A plain click-drag was more error-prone
// (a quick unintentional drag while just trying to click could start a
// bogus measurement) and doesn't match the reference tool's actual feel.
// Measure is the one-shot, non-persisted "drag a bracket, read the delta,
// it vanishes on the next pan/zoom" tool. Price Range / Date Range / Date
// and Price Range look similar while being dragged out but are a
// different animal entirely — real persisted drawings (see
// enterRangeShapeDrawingMode below), so they're kept out of this config.
export const RANGE_TOOL_CONFIG = {
  measure: { button: "[data-stock-draw-measure]", showDate: true, showPrice: true, tinted: true },
};

export function enterRangeTool(root, mode) {
  const config = RANGE_TOOL_CONFIG[mode];
  const chart = root._stockChart;
  const canvasDiv = root.querySelector("[data-stock-chart-canvas]");
  const svg = root.querySelector("[data-stock-chart-lines]");
  if (!config || !chart || !canvasDiv || !svg) return;
  exitAnyTrendlineDrawingMode(root);
  deselectTrendline(root);
  root._drawingMode = mode;
  root.classList.add("is-drawing-trendline");
  const panel = root.closest(".stock-history-panel") || root.parentElement;
  const button = panel ? panel.querySelector(config.button) : null;
  if (button) { button.classList.add("active"); button.setAttribute("aria-pressed", "true"); }
  syncLineToolsMainButton(root);

  // A mousedown+drag on the canvas is also Lightweight Charts' own pan
  // gesture (handleScroll.pressedMouseMove) — without disabling it here, a
  // measure click can also start a pan drag, shifting the time/price
  // coordinate mapping under the still-forming measurement.
  chart.applyOptions({
    handleScroll: { mouseWheel: true, pressedMouseMove: false, horzTouchDrag: true, vertTouchDrag: false },
    handleScale: { axisPressedMouseMove: false, mouseWheel: true, pinch: true },
  });

  let origin = null; // { pxX, pxY, time, price }
  let group = null, rectEl = null, lineEl = null, axisRect = null, priceAxisRect = null, box = null;
  let axisLabelLeft = null, axisLabelRight = null, priceLabelTop = null, priceLabelBottom = null;
  // Whatever x/time last actually landed on a real bar — reused whenever the
  // cursor moves past the plotted range (before the first bar or after the
  // last) so the measurement's date stays pinned there instead of the whole
  // thing freezing; price keeps tracking the cursor regardless.
  let lastValidPxX = null, lastValidTime = null;

  const buildVisuals = () => {
    group = document.createElementNS(SVG_NS, "g");
    group.setAttribute("class", "measure-group");
    rectEl = document.createElementNS(SVG_NS, "rect");
    rectEl.setAttribute("class", "measure-rect");
    lineEl = document.createElementNS(SVG_NS, "line");
    lineEl.setAttribute("class", "measure-line");
    group.append(rectEl, lineEl);
    if (config.showDate) {
      axisRect = document.createElementNS(SVG_NS, "rect");
      axisRect.setAttribute("class", "trendline-axis-highlight");
      group.appendChild(axisRect);
    }
    if (config.showPrice) {
      priceAxisRect = document.createElementNS(SVG_NS, "rect");
      priceAxisRect.setAttribute("class", "measure-price-axis-highlight");
      group.appendChild(priceAxisRect);
    }
    svg.appendChild(group);
    box = document.createElement("div");
    box.className = "measure-box";
    root.appendChild(box);
    if (config.showDate) {
      axisLabelLeft = document.createElement("div");
      axisLabelLeft.className = "trendline-axis-label measure-axis-label";
      axisLabelRight = document.createElement("div");
      axisLabelRight.className = "trendline-axis-label measure-axis-label";
      root.append(axisLabelLeft, axisLabelRight);
    }
    if (config.showPrice) {
      priceLabelTop = document.createElement("div");
      priceLabelTop.className = "trendline-price-label measure-price-label";
      priceLabelBottom = document.createElement("div");
      priceLabelBottom.className = "trendline-price-label measure-price-label";
      root.append(priceLabelTop, priceLabelBottom);
    }
  };

  const updateVisuals = (curPxX, curPxY, curTime, curPrice) => {
    const up = curPrice >= origin.price;
    // Price Range / Measure stay tinted red/green like a gain/loss verdict;
    // Date Range marks a plain interval, not a direction, so it stays a
    // single neutral cyan regardless of which way the cursor moved.
    const upClass = config.tinted && up, downClass = config.tinted && !up, neutralClass = !config.tinted;
    rectEl.setAttribute("x", String(Math.min(origin.pxX, curPxX)));
    rectEl.setAttribute("y", String(Math.min(origin.pxY, curPxY)));
    rectEl.setAttribute("width", String(Math.abs(curPxX - origin.pxX)));
    rectEl.setAttribute("height", String(Math.abs(curPxY - origin.pxY)));
    rectEl.classList.toggle("up", upClass);
    rectEl.classList.toggle("down", downClass);
    rectEl.classList.toggle("neutral", neutralClass);
    lineEl.setAttribute("x1", String(origin.pxX)); lineEl.setAttribute("y1", String(origin.pxY));
    lineEl.setAttribute("x2", String(curPxX)); lineEl.setAttribute("y2", String(curPxY));
    lineEl.classList.toggle("up", upClass);
    lineEl.classList.toggle("down", downClass);
    lineEl.classList.toggle("neutral", neutralClass);

    box.classList.toggle("up", upClass);
    box.classList.toggle("down", downClass);
    box.replaceChildren();
    if (config.showPrice) {
      const diff = curPrice - origin.price;
      const pct = origin.price ? (diff / origin.price) * 100 : 0;
      const priceLine = document.createElement("b");
      priceLine.textContent = `${diff >= 0 ? "+" : ""}${diff.toFixed(2)}（${pct >= 0 ? "+" : ""}${pct.toFixed(2)}%）`;
      box.append(priceLine);
    }
    if (config.showDate) {
      const days = countTradingDaysBetween(root, origin.time, curTime);
      const daysLine = document.createElement("span");
      daysLine.textContent = `${days} 个交易日`;
      box.append(daysLine);
    }
    box.style.left = `${canvasDiv.offsetLeft + Math.max(origin.pxX, curPxX) + 12}px`;
    box.style.top = `${canvasDiv.offsetTop + Math.min(origin.pxY, curPxY)}px`;

    // Match TradingView: highlight the measured stretch on the relevant
    // axis/axes, with the exact value labeled at each end, not just the
    // floating result box.
    const canvasWidth = canvasDiv.clientWidth;
    const priceScaleWidth = root._candlesSeries.priceScale().width ? root._candlesSeries.priceScale().width() : 52;
    const plotWidth = Math.max(0, canvasWidth - priceScaleWidth);
    const axisHeight = chart.timeScale().height ? chart.timeScale().height() : 28;
    const canvasHeight = canvasDiv.clientHeight;
    const axisTop = Math.max(0, canvasHeight - axisHeight);
    const x1 = Math.min(origin.pxX, curPxX), x2 = Math.max(origin.pxX, curPxX);
    const y1 = Math.min(origin.pxY, curPxY), y2 = Math.max(origin.pxY, curPxY);
    const baseLeft = canvasDiv.offsetLeft, baseTop = canvasDiv.offsetTop;

    if (config.showDate) {
      axisRect.setAttribute("x", String(x1));
      axisRect.setAttribute("y", String(axisTop));
      axisRect.setAttribute("width", String(Math.max(0, x2 - x1)));
      axisRect.setAttribute("height", String(axisHeight));
      axisRect.classList.toggle("up", upClass);
      axisRect.classList.toggle("down", downClass);
      axisRect.classList.toggle("neutral", neutralClass);

      const originIsLeft = origin.pxX <= curPxX;
      axisLabelLeft.textContent = formatTrendlineAxisDate(originIsLeft ? origin.time : curTime);
      axisLabelLeft.style.left = `${baseLeft + x1}px`;
      axisLabelLeft.style.top = `${baseTop + axisTop + axisHeight / 2}px`;
      axisLabelRight.textContent = formatTrendlineAxisDate(originIsLeft ? curTime : origin.time);
      axisLabelRight.style.left = `${baseLeft + x2}px`;
      axisLabelRight.style.top = `${baseTop + axisTop + axisHeight / 2}px`;
    }

    if (config.showPrice) {
      priceAxisRect.setAttribute("x", String(plotWidth));
      priceAxisRect.setAttribute("y", String(y1));
      priceAxisRect.setAttribute("width", String(priceScaleWidth));
      priceAxisRect.setAttribute("height", String(Math.max(0, y2 - y1)));
      priceAxisRect.classList.toggle("up", upClass);
      priceAxisRect.classList.toggle("down", downClass);
      priceAxisRect.classList.toggle("neutral", neutralClass);

      // Neutral badges, not tinted red/green like the highlight bars — they're
      // marking two distinct price VALUES (origin's and the cursor's), not a
      // gain/loss verdict, so giving them the same up/down color as each other
      // read as if they were interchangeable instead of two different points.
      const originIsHigher = origin.pxY <= curPxY; // smaller pxY = higher price
      priceLabelTop.textContent = (originIsHigher ? origin.price : curPrice).toFixed(2);
      priceLabelTop.style.width = `${priceScaleWidth}px`;
      priceLabelTop.style.left = `${baseLeft + plotWidth}px`;
      priceLabelTop.style.top = `${baseTop + y1}px`;
      priceLabelBottom.textContent = (originIsHigher ? curPrice : origin.price).toFixed(2);
      priceLabelBottom.style.width = `${priceScaleWidth}px`;
      priceLabelBottom.style.left = `${baseLeft + plotWidth}px`;
      priceLabelBottom.style.top = `${baseTop + y2}px`;
    }
  };

  root._rangeMousemoveHandler = (event) => {
    if (!origin || !root._candlesSeries) return;
    const rect = canvasDiv.getBoundingClientRect();
    const rawPxX = event.clientX - rect.left;
    const curPxY = event.clientY - rect.top;
    const rawTime = chart.timeScale().coordinateToTime(rawPxX);
    const curPrice = root._candlesSeries.coordinateToPrice(curPxY);
    if (curPrice === null) return;
    let curPxX, curTime;
    if (rawTime !== null) {
      curPxX = rawPxX; curTime = String(rawTime);
      lastValidPxX = curPxX; lastValidTime = curTime;
    } else if (lastValidPxX !== null) {
      curPxX = lastValidPxX; curTime = lastValidTime;
    } else {
      return;
    }
    updateVisuals(curPxX, curPxY, curTime, curPrice);
  };

  root._rangeMousedownHandler = (event) => {
    if (!root._candlesSeries) return;
    event.preventDefault();
    const rect = canvasDiv.getBoundingClientRect();
    const pxX = event.clientX - rect.left, pxY = event.clientY - rect.top;
    const time = chart.timeScale().coordinateToTime(pxX);
    const price = root._candlesSeries.coordinateToPrice(pxY);
    if (time === null || price === null) return;

    if (!origin) {
      clearMeasurementVisuals(root);
      origin = { pxX, pxY, time: String(time), price };
      lastValidPxX = pxX; lastValidTime = origin.time;
      buildVisuals();
      updateVisuals(pxX, pxY, origin.time, origin.price);
      return;
    }
    // Second click locks it in. One measurement per activation, like
    // TradingView — the tool ends here (button un-highlights, a further
    // click won't start another until it's clicked again), but the
    // result itself stays on screen rather than vanishing.
    updateVisuals(pxX, pxY, String(time), price);
    origin = null;
    exitRangeTool(root, mode, { keepVisual: true });
    // The box/rect are drawn at fixed screen pixels, not re-projected from
    // date/price like the persisted lines are — so the moment the visible
    // range changes (pan or zoom) they'd be sitting over completely
    // different candles than the ones actually measured. Clear them the
    // first time that happens, or the next time anything is clicked on the
    // chart, rather than leave a stale, now-wrong result on screen.
    root._measureRangeChangeHandler = () => clearMeasurementVisuals(root);
    chart.timeScale().subscribeVisibleLogicalRangeChange(root._measureRangeChangeHandler);
  };
  canvasDiv.addEventListener("mousedown", root._rangeMousedownHandler);
  canvasDiv.addEventListener("mousemove", root._rangeMousemoveHandler);
}

export function exitRangeTool(root, mode, { keepVisual = false } = {}) {
  const config = RANGE_TOOL_CONFIG[mode];
  const chart = root._stockChart;
  const canvasDiv = root.querySelector("[data-stock-chart-canvas]");
  if (canvasDiv && root._rangeMousedownHandler) canvasDiv.removeEventListener("mousedown", root._rangeMousedownHandler);
  if (canvasDiv && root._rangeMousemoveHandler) canvasDiv.removeEventListener("mousemove", root._rangeMousemoveHandler);
  if (chart) {
    chart.applyOptions({
      handleScroll: { mouseWheel: true, pressedMouseMove: true, horzTouchDrag: true, vertTouchDrag: false },
      handleScale: { axisPressedMouseMove: true, mouseWheel: true, pinch: true },
    });
  }
  root._drawingMode = null;
  root._rangeMousedownHandler = null;
  root._rangeMousemoveHandler = null;
  root.classList.remove("is-drawing-trendline");
  if (!keepVisual) clearMeasurementVisuals(root);
  const panel = root.closest(".stock-history-panel") || root.parentElement;
  const button = config ? (panel ? panel.querySelector(config.button) : null) : null;
  if (button) { button.classList.remove("active"); button.setAttribute("aria-pressed", "false"); }
  syncLineToolsMainButton(root);
}

