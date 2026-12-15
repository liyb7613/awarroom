// 指标总目录：A 股自己的定义（indicators-cn.js）+ Quant Terminal 指标库。
// 同 id 时 A 股版本优先。只在专业看盘页按需加载。中文名/分组见 indicator-i18n.js。
import { INDICATORS as QT_INDICATORS, ta } from "../../vendor/quant-terminal/indicators.js";
import { CN_INDICATORS } from "./indicators-cn.js";
import { GROUP_ORDER, HIDDEN_ON_DAILY, localName, localShort, localGroup } from "./indicator-i18n.js";

const ALL = [...CN_INDICATORS, ...QT_INDICATORS.filter((def) => !CN_INDICATORS.some((cn) => cn.id === def.id))];
const BY_ID = new Map(ALL.map((def) => [def.id, def]));

export function getIndicatorDef(id) {
  return BY_ID.get(id) || null;
}

// 菜单用：[{ id, name, short, group, overlay }]，按分组顺序排好，日线/周线下用不了的去掉。
export function listIndicatorsForMenu() {
  return ALL
    .filter((def) => !HIDDEN_ON_DAILY.has(def.id))
    .map((def) => ({ id: def.id, name: localName(def), short: localShort(def), group: localGroup(def), overlay: !!def.overlay }))
    .sort((a, b) => {
      const ga = GROUP_ORDER.indexOf(a.group);
      const gb = GROUP_ORDER.indexOf(b.group);
      return (ga === -1 ? 99 : ga) - (gb === -1 ? 99 : gb);
    });
}

export function indicatorDefaults(def) {
  return Object.fromEntries((def?.inputs || []).map((input) => [input.key, input.default]));
}

export function computeIndicator(def, bars, params = {}) {
  return def.calc(bars, { ...indicatorDefaults(def), ...params }, ta);
}

// 图例里的名字：缩写 + 数值参数，例如 "KDJ 9 3 3"、"BOLL 20 2"。
export function indicatorLabel(def, params = {}) {
  const merged = { ...indicatorDefaults(def), ...params };
  const numbers = (def.inputs || [])
    .filter((input) => input.type === "int" || input.type === "float")
    .map((input) => merged[input.key])
    .filter((value) => value !== undefined && value !== null && value !== "");
  const short = localShort(def);
  return numbers.length ? `${short} ${numbers.join(" ")}` : short;
}
