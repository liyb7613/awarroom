// Quant Terminal 指标库的中文名、缩写和分组。指标库文件本身保持原样（方便以后升级），
// 中文化全部在这里做。没有收录的 id/文字会原样显示英文，不会出错。

export const GROUP_ORDER = ["A股常用", "均线", "趋势", "动量", "波动", "成交量", "形态", "量化"];

const GROUP_BY_QT = {
  "Moving averages": "均线",
  Trend: "趋势",
  Momentum: "动量",
  Volatility: "波动",
  Volume: "成交量",
  Patterns: "形态",
  "Quant (bonus)": "量化",
};

// id: [中文名, 图例缩写, 分组（可选，覆盖默认分组）]
const NAMES = {
  sma: ["简单移动平均", "SMA"],
  ema: ["指数移动平均", "EMA"],
  wma: ["加权移动平均", "WMA"],
  vwma: ["成交量加权均线", "VWMA"],
  hma: ["赫尔均线", "HMA"],
  dema: ["双重指数均线", "DEMA"],
  tema: ["三重指数均线", "TEMA"],
  smma: ["平滑移动平均", "SMMA"],
  alma: ["ALMA 均线", "ALMA"],
  lsma: ["最小二乘均线", "LSMA"],
  mcginley: ["麦金利动态均线", "McGinley"],
  macross: ["均线交叉", "MA Cross"],
  ribbon: ["均线带", "MA Ribbon"],
  guppy: ["顾比均线", "GMMA"],
  vwap: ["成交量加权均价 VWAP", "VWAP"],
  avwap: ["锚定 VWAP", "AVWAP"],
  twap: ["时间加权均价 TWAP", "TWAP"],
  bb: ["布林带（国际版）", "BB"],
  bbpb: ["布林带 %B", "%B"],
  bbw: ["布林带宽度", "BBW"],
  bbtrend: ["布林趋势", "BBTrend"],
  kc: ["肯特纳通道", "KC"],
  donchian: ["唐奇安通道", "DC"],
  envelope: ["包络线", "ENV"],
  atr: ["平均真实波幅 ATR", "ATR"],
  stdev: ["标准差", "STD"],
  hv: ["历史波动率", "HV"],
  rvi: ["相对波动率指数", "RVI"],
  rsi: ["RSI（国际版）", "RSI"],
  rsibars: ["RSI K 线着色", "RSI Bars"],
  crsi: ["康纳斯 RSI", "CRSI"],
  stoch: ["随机指标（国际版 KD）", "Stoch"],
  stochrsi: ["随机 RSI", "StochRSI"],
  macd: ["MACD（国际版，柱子 1 倍）", "MACD"],
  cci: ["顺势指标 CCI", "CCI", "A股常用"],
  willr: ["威廉 %R（国际版）", "%R"],
  fisher: ["费舍尔变换", "Fisher"],
  roc: ["变动率 ROC", "ROC", "A股常用"],
  mom: ["动量 MTM", "MTM"],
  mfi: ["资金流量 MFI", "MFI"],
  cmo: ["钱德动量摆动", "CMO"],
  rci: ["等级相关指数", "RCI"],
  trix: ["三重指数平滑 TRIX", "TRIX", "A股常用"],
  ao: ["动量震荡 AO", "AO"],
  uo: ["终极震荡 UO", "UO"],
  tsi: ["真实强度 TSI", "TSI"],
  smiergodic: ["SMI 遍历指标", "SMI"],
  ppo: ["价格震荡百分比 PPO", "PPO"],
  coppock: ["估波曲线", "Coppock"],
  kst: ["确然指标 KST", "KST"],
  dpo: ["区间震荡 DPO", "DPO"],
  elder: ["艾达透视（多空力量）", "Elder"],
  bop: ["多空力量平衡 BOP", "BOP"],
  rvgi: ["相对活力指数", "RVGI"],
  dmi: ["趋向指标 DMI", "DMI", "A股常用"],
  adx: ["平均趋向指数 ADX", "ADX"],
  aroon: ["阿隆指标", "Aroon"],
  vortex: ["涡旋指标", "VI"],
  chop: ["震荡指数 CHOP", "CHOP"],
  chopzone: ["震荡区间", "Chop Zone"],
  trendstrength: ["趋势强度", "TSI"],
  mass: ["梅斯线", "Mass"],
  psar: ["抛物线转向 SAR", "SAR", "A股常用"],
  supertrend: ["超级趋势", "SuperTrend"],
  vstop: ["波动止损", "VStop"],
  cks: ["钱德-克罗止损", "CKS"],
  ichimoku: ["一目均衡表", "Ichimoku"],
  alligator: ["鳄鱼线", "Alligator"],
  pivots: ["枢轴点", "Pivots"],
  pdhl: ["前一日高低点", "PDHL"],
  pivotshl: ["高低枢轴点", "Pivots HL"],
  zigzag: ["之字转向 ZigZag", "ZigZag"],
  volume: ["成交量", "VOL"],
  obv: ["能量潮 OBV", "OBV", "A股常用"],
  cmf: ["蔡金资金流 CMF", "CMF"],
  ad: ["累积/派发 A/D", "A/D"],
  chaikinosc: ["蔡金震荡", "Chaikin"],
  pvt: ["量价趋势 PVT", "PVT"],
  eom: ["简易波动 EMV", "EMV"],
  efi: ["艾达强力指数", "EFI"],
  kvo: ["克林格成交量震荡", "KVO"],
  volosc: ["成交量震荡", "Vol Osc"],
  netvol: ["净成交量", "Net Vol"],
  markov: ["马尔可夫市况（多/空/震荡概率）", "Markov"],
  vpvr: ["可见区间成交量分布", "VPVR"],
  svp: ["时段成交量分布", "SVP"],
  frvp: ["固定区间成交量分布", "FRVP"],
  patterns: ["K 线形态识别", "形态"],
  fractals: ["威廉分形", "Fractals"],
};

// 只对分钟线有意义、或者目前画不出来（成交量分布要专门的绘图层）的指标：日线/周线下不在菜单里出现。
// volume 也藏起来，因为看盘页已经有固定的成交额副图。
export const HIDDEN_ON_DAILY = new Set(["vwap", "twap", "pdhl", "svp", "vpvr", "frvp", "volume"]);

const OUTPUT_LABELS = {
  Upper: "上轨", Basis: "中轨", Lower: "下轨", Fast: "快线", Slow: "慢线", Signal: "信号线", Histogram: "柱",
  "RSI-based MA": "RSI 均线", "Volume MA": "量均线", "Up trend": "上升", "Down trend": "下降",
  "Stop long": "多头止损", "Stop short": "空头止损", Conversion: "转换线", Base: "基准线", "Lagging span": "迟行线",
  "Leading span A": "先行 A", "Leading span B": "先行 B", Jaw: "颚", Teeth: "齿", Lips: "唇",
  "Prev high": "前高", "Prev low": "前低", "Bull power": "多头力量", "Bear power": "空头力量",
  "Aroon up": "阿隆上", "Aroon down": "阿隆下", "Trend strength": "趋势强度", "Net volume": "净量",
  "Upper band 1": "上轨1", "Lower band 1": "下轨1", "Upper band 2": "上轨2", "Lower band 2": "下轨2",
  "Bull minus bear odds": "多空概率差", "Odds of bull next": "转多概率", "Odds of bear next": "转空概率",
  Oscillator: "震荡", Momentum: "动量", Volume: "成交量",
};

const INPUT_LABELS = {
  Length: "周期", Source: "价格", Offset: "偏移", Sigma: "Sigma", "Fast length": "快线周期", "Slow length": "慢线周期",
  Type: "类型", Anchor: "锚点", "Band 1 (StdDev, 0 = off)": "带宽1（标准差，0=关）", "Band 2 (StdDev, 0 = off)": "带宽2（标准差，0=关）",
  StdDev: "标准差倍数", "Short length": "短周期", "Long length": "长周期", Multiplier: "倍数", "ATR length": "ATR 周期",
  Percent: "百分比", "Periods per year": "每年周期数", "StdDev length": "标准差周期", "Smoothing length": "平滑周期",
  "Smoothing (SMA, 0 = off)": "均线平滑（0=关）", "RSI length": "RSI 周期", "Up/Down length": "涨跌连续周期",
  "ROC percent rank": "ROC 百分位", "%K length": "%K 周期", "%K smoothing": "%K 平滑", "%D smoothing": "%D 平滑",
  K: "K", D: "D", "Stochastic length": "随机周期", "Signal smoothing": "信号线平滑", Fast: "快", Middle: "中", Slow: "慢",
  "Signal length": "信号线周期", Signal: "信号线", "WMA length": "WMA 周期", "Long ROC": "长 ROC", "Short ROC": "短 ROC",
  Period: "周期", Centered: "居中", "DI length": "DI 周期", "ADX smoothing": "ADX 平滑", Start: "起始", Increment: "步长",
  "Max value": "最大值", Factor: "系数", "ATR length (p)": "ATR 周期 (p)", "ATR multiplier (x)": "ATR 倍数 (x)",
  "Stop length (q)": "止损周期 (q)", "Conversion line": "转换线", "Base line": "基准线", "Leading span B": "先行 B",
  "Lagging span": "迟行线", "Jaw length": "颚周期", "Jaw offset": "颚偏移", "Teeth length": "齿周期", "Teeth offset": "齿偏移",
  "Lips length": "唇周期", "Lips offset": "唇偏移", "Pivot period": "枢轴周期", Previous: "前一", "Bars to the left": "左侧 K 线数",
  "Bars to the right": "右侧 K 线数", "Deviation (%)": "偏离 (%)", Depth: "深度", "MA length (0 = off)": "均线周期（0=关）",
  Divisor: "除数", "Trailing return (bars)": "回看 K 线数", "Bull/bear threshold %": "多空阈值 %",
  "Transitions before odds show": "最少转换次数", Rows: "行数", "Value area %": "价值区 %", Periods: "周期",
};

const SOURCE_LABELS = {
  close: "收盘价", open: "开盘价", high: "最高价", low: "最低价", hl2: "(高+低)/2", hlc3: "(高+低+收)/3",
  ohlc4: "(开+高+低+收)/4", hlcc4: "(高+低+2收)/4", volume: "成交量",
};

const OPTION_LABELS = { day: "日", week: "周", month: "月", year: "年", auto: "自动", Auto: "自动", Day: "日", Week: "周", Month: "月", Off: "关", On: "开" };

export function localName(def) {
  if (def.id.startsWith("cn_")) return def.name;
  return NAMES[def.id]?.[0] || def.name;
}

export function localShort(def) {
  if (def.shortName) return def.shortName;
  return NAMES[def.id]?.[1] || (/\(([^)]+)\)\s*$/.exec(def.name)?.[1]) || def.name;
}

export function localGroup(def) {
  if (def.id.startsWith("cn_")) return def.group || "A股常用";
  return NAMES[def.id]?.[2] || GROUP_BY_QT[def.group] || def.group || "其他";
}

export function localOutputLabel(def, out, params) {
  const dynamic = typeof def.labels === "function" ? def.labels(params)?.[out.key] : null;
  if (dynamic) return dynamic;
  if (def.id.startsWith("cn_")) return out.label;
  // 单输出且输出名就是指标全名时（如 "Moving Average (SMA)"），用缩写
  if ((def.outputs || []).length === 1 && out.label === def.name) return localShort(def);
  return OUTPUT_LABELS[out.label] || out.label;
}

export function localInputLabel(input) {
  return INPUT_LABELS[input.label] || input.label;
}

export function localSourceLabel(value) {
  return SOURCE_LABELS[value] || value;
}

export function localOptionLabel(value) {
  return OPTION_LABELS[value] || value;
}

export const SOURCE_OPTIONS = ["close", "open", "high", "low", "hl2", "hlc3", "ohlc4", "hlcc4", "volume"];
