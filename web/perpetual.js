const $ = (selector) => document.querySelector(selector);
const formatter = new Intl.NumberFormat("zh-CN", {maximumFractionDigits: 8});
const timeFormat = new Intl.DateTimeFormat("zh-CN", {timeZone: "Asia/Shanghai", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false});
const price = (value) => formatter.format(value);
const clock = (value) => timeFormat.format(value);
const periodNames = {"1m": "1m", "15m": "15m", "30m": "30m", "1h": "1H", "4h": "4H", "1d": "1D"};
const sides = {long: "做多", short: "做空", mixed: "方向未一致"};
const compressionStrategy = "eth_compression_short";
const btcStrategy = "btc_trend_reclaim";
const dualStrategy = "dual_trend_engine";
const autoRegimeStrategy = "auto_regime_router";
const macroAggressiveStrategy = "macro_a1_aggressive";
const macroSteadyStrategy = "macro_a1_steady";
const btcSqueezeStrategy = "btc_squeeze_don14";
const btcDon20Strategy = "btc_daily_don20";
const ethWideStStrategy = "eth_wide_st_don14";
const solDailyStStrategy = "sol_daily_st30";
const dogeStrategy = "doge_don10_rsi";
const adaStrategy = "ada_daily_sweep";
const xrpStrategy = "xrp_daily_bb";
const macroStrategies = new Set([macroAggressiveStrategy, macroSteadyStrategy]);
const dedicatedStrategies = new Set([btcSqueezeStrategy, btcDon20Strategy, ethWideStStrategy, solDailyStStrategy, dogeStrategy, adaStrategy, xrpStrategy]);
const strategyPeriods = {
  [btcSqueezeStrategy]: "4h", [btcDon20Strategy]: "1d", [ethWideStStrategy]: "4h", [solDailyStStrategy]: "4h", [dogeStrategy]: "4h",
  [adaStrategy]: "4h", [xrpStrategy]: "4h",
  [autoRegimeStrategy]: "4h", [dualStrategy]: "1h", [macroAggressiveStrategy]: "4h", [macroSteadyStrategy]: "4h",
  [compressionStrategy]: "30m", [btcStrategy]: "1h",
};
const setups = {
  [btcSqueezeStrategy]: "BTC 专属 D3 · 4H挤压 + 1D唐奇安", [btcDon20Strategy]: "BTC 专属 D6 · 1D唐奇安20",
  [ethWideStStrategy]: "ETH 专属 D3/D6 · 4H宽超趋势 + 1D唐奇安", [solDailyStStrategy]: "SOL 日线超趋势 + 日线与 4H RSI 回穿",
  [dogeStrategy]: "DOGE 日线区间突破与 RSI 回穿 + 4H 动量",
  [adaStrategy]: "ADA 日线 10 日假突破反转 + 4H RSI 回穿", [xrpStrategy]: "XRP 日线布林带回归 + 4H RSI 回穿",
  [autoRegimeStrategy]: "自动切换 A", [dualStrategy]: "S10 双引擎顺势",
  [macroAggressiveStrategy]: "A1 宏观双引擎 · 激进版", [macroSteadyStrategy]: "A1 宏观双引擎 · 稳健版",
  [btcStrategy]: "BTC 多周期均线确认", [compressionStrategy]: "30 分钟波动收缩做空",
  pullback: "旧版趋势回踩", breakout: "旧版收缩放量突破", trend_pullback: "十五分钟趋势回踩", channel_breakout: "十五分钟区间突破",
};
const engines = {
  s4_pullback: "S4 顺势回踩", s3_keltner: "S3 通道突破", m3_4h_supertrend: "M3 4H超趋势", m5_1d_donchian: "M5 1D唐奇安CTA",
  m7_4h_squeeze: "4H TTM压缩突破", m2_1d_donchian20: "1D 唐奇安20", m7_4h_st14_38: "4H 宽超趋势", m4_1d_st30: "1D 宽超趋势",
  sol_1d_rsi_recovery: "日线低波动 RSI 回穿", sol_4h_rsi_recovery: "4H 顺势 RSI 回穿",
  sol_4h_low_volume_rsi: "4H 缩量 RSI 回穿",
  doge_1d_don10: "1D 唐奇安 10 突破", doge_1d_rsi_recovery: "1D 低波动 RSI 回穿", doge_4h_rsi_recovery: "4H 顺势 RSI 回穿",
  doge_4h_rsi_momentum: "4H 低波动 RSI 动量", ada_4h_rsi_recovery: "4H 强趋势 RSI 回穿", xrp_4h_rsi_recovery: "4H 低波动 RSI 回穿",
  ada_1d_sweep: "1D 10 日假突破反转", xrp_1d_bb_reentry: "1D 布林带回归",
};
const statusLabels = {stopped: "已停止", online: "行情在线", connecting: "连接中", reconnecting: "重连中", error: "监控异常"};
const outcomeLabels = {
  take_profit: "成功 · 止盈", stop_loss: "失败 · 止损", time_limit: "到期退出",
  entry_expired: "未入场 · 窗口到期", pending: "追踪中", unverified: "待核实 · 缺成交证据",
  entry_unfilled: "未成交", entry_rejected: "开仓受阻", entry_skipped: "未送单", entry_ordered: "核对入场单",
  closing: "平仓核对中", protected: "止盈止损已挂", binance_closed: "已结案", public_signal: "行情信号",
};
let snapshot = null;
let period = "15m";
let chartKey = "";
let command = false;

function node(tag, text = "") {
  const element = document.createElement(tag);
  element.textContent = text;
  return element;
}

function metric(label, value) {
  const group = node("div");
  group.append(node("dt", label), node("dd", value));
  return group;
}

function chartColor(token) {
  const canvas = document.createElement("canvas");
  const context = canvas.getContext("2d");
  context.fillStyle = getComputedStyle(document.documentElement).getPropertyValue(token).trim();
  context.fillRect(0, 0, 1, 1);
  const [r, g, b] = context.getImageData(0, 0, 1, 1).data;
  return `rgb(${r},${g},${b})`;
}

async function request(path = "", body) {
  const response = await fetch(`/api/perpetual/${$("#instrument").value}${path}`, body === undefined ? {cache: "no-store"} : {method: "POST", cache: "no-store", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)});
  const data = await response.json();
  if (!response.ok) throw new Error(data.error?.message ?? `本地监控接口返回 HTTP ${response.status}`);
  return data;
}

function showError(error) {
  $("#monitor-error").textContent = error.message;
  $("#monitor-error").hidden = false;
}

function render() {
  const status = $("#monitor-status");
  const label = statusLabels[snapshot.status];
  if (status.textContent !== label) status.textContent = label;
  status.dataset.status = snapshot.status;
  const fixedSignal = snapshot.selected_strategy in strategyPeriods;
  const binance = snapshot.exchange === "Binance";
  const mode = snapshot.execution_mode;
  const marketLabel = {quotes: "币安行情", demo: "币安 Demo", live: "币安实盘", off: "币安待机"}[mode] ?? "币安行情";
  const canTrade = mode === "demo" || mode === "live";
  const sizing = snapshot.risk_percent != null
    ? `单笔风险 ${snapshot.risk_percent}% 逐仓 · ${snapshot.leverage} 倍`
    : `钱包余额 ${snapshot.margin_percent}% 逐仓 · ${snapshot.leverage} 倍`;
  const signalMode = binance ? `${marketLabel} · ${canTrade ? `自动下单 · ${sizing}` : "信号"}`
    : fixedSignal ? "模拟信号 · 250 USDT 逐仓 · 30 倍"
    : snapshot.model_configured ? "信号模式 · 仅复核合格候选" : "模型未配置";
  $("#exchange-label").textContent = `${marketLabel} · USDT 线性永续`;
  $("#execution-label").textContent = canTrade ? `${marketLabel} · 每个合约同时最多一仓`
    : `${marketLabel} · 研究信号 · 无下单权限`;
  $("#signal-result-label").textContent = canTrade ? "下单结果" : binance ? "信号结果" : "模拟结果";
  $('#review-mode [value="signals"]').textContent = canTrade ? "自动下单并推送" : "生成并推送信号";
  $("#stop-monitor").textContent = canTrade ? "停止开新仓" : "停止监控";
  $("#strategy-select").disabled = command;
  syncInstrumentControls();
  $("#model-config").textContent = snapshot.mode === "observe" ? "观察模式 · 收盘评估" : signalMode;
  $("#start-monitor").textContent = snapshot.running ? "应用方式" : "启动监控";
  $("#start-monitor").disabled = command;
  $("#stop-monitor").disabled = command || !snapshot.running;
  $("#market-note").textContent = snapshot.market_note;
  $("#policy-label").textContent = `${snapshot.policy_version} · ${snapshot.policy_id}`;
  renderChart();
  renderEvidence(fixedSignal);
  renderSignals();
}

function renderChart() {
  const series = snapshot.charts[period];
  $("#swap-chart").hidden = !series;
  $("#chart-empty").hidden = Boolean(series);
  if (!series) {
    chartKey = "";
    $("#chart-time").textContent = "";
    $("#chart-empty span").textContent = snapshot.market_note;
    return;
  }
  const last = series.closed.at(-1);
  const theme = document.documentElement.dataset.theme || "dark";
  const key = JSON.stringify([theme, snapshot.instrument, snapshot.status, period, last, series.current]);
  if (key === chartKey) return;
  chartKey = key;
  const priceStatus = snapshot.status !== "online" ? "上次收盘" : series.current ? "形成中" : "收盘";
  const candlePrice = snapshot.status === "online" && series.current ? series.current[4] : last[4];
  $("#chart-time").textContent = `${periodNames[period]} · ${priceStatus} ${price(candlePrice)} USDT`;
  const colors = {
    bg: chartColor("--well"),
    muted: chartColor("--muted"),
    line: chartColor("--line"),
    positive: chartColor("--positive"),
    negative: chartColor("--negative"),
  };
  const candle = (rows, colorUp, colorDown, name) => ({
    type: "candlestick",
    name,
    x: rows.map((r) => new Date(r[0]).toISOString()),
    open: rows.map((r) => r[1]),
    high: rows.map((r) => r[2]),
    low: rows.map((r) => r[3]),
    close: rows.map((r) => r[4]),
    increasing: {line: {color: colorUp, width: 1.15}, fillcolor: colorUp},
    decreasing: {line: {color: colorDown, width: 1.15}, fillcolor: colorDown},
  });
  const traces = [candle(series.closed, colors.positive, colors.negative, "已收盘")];
  if (series.current && snapshot.status === "online") traces.push(candle([series.current], colors.muted, colors.muted, "形成中"));
  Plotly.react("swap-chart", traces, {
    paper_bgcolor: colors.bg,
    plot_bgcolor: colors.bg,
    showlegend: false,
    dragmode: "pan",
    margin: {l: 6, r: 72, t: 16, b: 26},
    font: {family: '"JetBrains Mono", "SFMono-Regular", Consolas, monospace', size: 10.5, color: colors.muted},
    xaxis: {type: "date", rangeslider: {visible: false}, tickformat: "%m-%d %H:%M", showgrid: false, zeroline: false, tickfont: {color: colors.muted}},
    yaxis: {side: "right", gridcolor: colors.line, zeroline: false, tickformat: ",.2f", tickfont: {color: colors.muted}},
    uirevision: `${snapshot.instrument}:${period}`,
  }, {responsive: true, displayModeBar: false, scrollZoom: true});
}

function renderEvidence(fixedSignal) {
  const evaluation = snapshot.evaluation;
  const setup = evaluation?.setup;
  const dual = snapshot.selected_strategy === dualStrategy;
  const autoRegime = snapshot.selected_strategy === autoRegimeStrategy;
  const macro = macroStrategies.has(snapshot.selected_strategy);
  const dedicated = dedicatedStrategies.has(snapshot.selected_strategy);
  const btc = snapshot.selected_strategy === btcStrategy;
  const compression = snapshot.selected_strategy === compressionStrategy;
  const engineTag = setup?.engine && engines[setup.engine] ? `（${engines[setup.engine]}）` : "";
  const regimeBadge = autoRegime && setup?.regime ? `${setup.regime.label} · ` : "";
  const title = setup?.strategy ? `${sides[setup.side]} · ${setups[setup.strategy]}${engineTag}`
    : autoRegime ? (setup ? `${regimeBadge}${sides[setup.side]} · 等待触发` : "等待市场状态识别")
    : (dual || macro || dedicated) ? (setup ? `${sides[setup.side]} · 等待专属引擎触发` : "等待策略评估")
    : btc ? "等待多空条件" : setup ? `${sides[setup.side]} · 等待条件` : "暂无收盘评估";
  $("#setup-title").textContent = title;
  const timeframes = (macro || autoRegime || dedicated) ? ["4h", "1h", "15m"] : dual ? ["4h", "1h", "15m"] : btc ? ["4h", "1h", "30m"] : compression ? ["1h", "30m", "1m"] : ["1h", "15m", "1m"];
  $("#swap-context").replaceChildren(...(evaluation ? timeframes.filter((tf) => evaluation.context[tf]).map((tf) => {
    const values = evaluation.context[tf];
    const row = node("div");
    row.className = "cycle-row";
    row.append(node("strong", periodNames[tf]), node("span", sides[values.bias]), node("small", `ADX ${values.adx.toFixed(1)} · RSI ${values.rsi.toFixed(0)}`));
    return row;
  }) : []));
  const checks = $("#setup-info");
  checks.hidden = !(dedicated || autoRegime || dual || macro || btc || compression) || !setup;
  if ((dedicated || macro) && setup?.engines) {
    checks.replaceChildren(...setup.engines.map((item) => {
      if (item.engine === "m7_4h_squeeze") {
        return metric(`${item.label}（${sides[item.side]}）`, [
          item.squeeze_now ? "BB压缩中" : item.squeeze_released ? "压缩刚释放" : "无近期压缩",
          item.active ? "已触发突破" : "等待上下轨突破",
          item.active ? "通过" : "未齐",
        ].join(" · "));
      }
      if (item.engine === "m7_4h_st14_38" || item.engine === "m3_4h_supertrend") {
        return metric(`${item.label}（${sides[item.side]}）`, [
          item.trend_pass ? "1D均线顺势" : "1D方向未立",
          item.flip_pass ? "4H超趋势刚共振翻转" : `4H超趋势${item.st_dir === 1 ? "多头延续" : item.st_dir === -1 ? "空头延续" : "待定"}`,
          item.active ? "通过" : "未齐",
        ].join(" · "));
      }
      if (item.engine === "m4_1d_st30") {
        return metric(`${item.label}（${sides[item.side]}）`, [
          item.flip_pass ? "1D超趋势刚翻转" : `1D超趋势${item.st_dir === 1 ? "多头延续" : item.st_dir === -1 ? "空头延续" : "待定"}`,
          item.active ? "日线收盘触发" : "等待日线收盘翻转",
        ].join(" · "));
      }
      if (item.engine === "ada_1d_sweep" || item.engine === "xrp_1d_bb_reentry") {
        const ada = item.engine === "ada_1d_sweep";
        return metric(item.label, [
          `ADX ${item.adx.toFixed(1)} / 上限 ${item.max_adx}`,
          `${ada ? "前 10 日" : "布林带(20,1.5)"} ${price(item.lower)} ~ ${price(item.upper)}`,
          item.active ? sides[item.side] : ada ? "等待日线刺破后反向收回" : "等待日线从轨外回穿",
        ].join(" · "));
      }
      if (item.engine === "doge_1d_don10") {
        return metric(item.label, [
          `ADX ${item.adx.toFixed(1)} / 上限 25`, `前 10 日 ${price(item.don_low)} ~ ${price(item.don_high)}`,
          item.active ? sides[item.side] : "等待日线首次突破",
        ].join(" · "));
      }
      if (item.engine === "doge_4h_rsi_momentum" || item.engine === "xrp_4h_rsi_recovery") {
        const doge = item.engine === "doge_4h_rsi_momentum";
        return metric(item.label, [
          `RSI(14) ${item.rsi.toFixed(1)}`, (doge ? item.quiet : item.ready) ? "日线低波动" : "等待日线低波动",
          item.active ? sides[item.side] : doge ? "上穿 55 做多，下穿 45 做空" : "上穿 45 做多，下穿 55 做空",
        ].join(" · "));
      }
      if (item.engine === "ada_4h_rsi_recovery") {
        return metric(item.label, [
          `RSI(14) ${item.rsi.toFixed(1)}`, item.ready ? "日线 ADX > 25" : "等待日线 ADX > 25",
          item.active ? sides[item.side] : "上穿 35 做多，下穿 65 做空",
        ].join(" · "));
      }
      if (item.engine === "sol_4h_rsi_recovery") {
        return metric(item.label, [
          `RSI(14) ${item.rsi.toFixed(1)}`,
          item.active ? `日线 EMA50 同向 · ${sides[item.side]}` : "日线 EMA50 上方等上穿 30，下方等下穿 70",
        ].join(" · "));
      }
      if (item.engine === "sol_4h_low_volume_rsi") {
        return metric(item.label, [
          `RSI(21) ${item.rsi.toFixed(1)}`,
          item.low_volume ? "成交量低于前 20 根均量" : "未缩量",
          item.active ? `日线 EMA50 同向 · ${sides[item.side]}` : "日线 EMA50 上方等上穿 37.5，下方等下穿 62.5",
        ].join(" · "));
      }
      if (item.engine === "sol_1d_rsi_recovery" || item.engine === "doge_1d_rsi_recovery") {
        const doge = item.engine === "doge_1d_rsi_recovery";
        return metric(item.label, [
          item.quiet ? "相对波动率低于前 60 日中位数" : "未进入低波动区间",
          `RSI ${item.rsi.toFixed(1)}`,
          item.active ? `${sides[item.side]} · 名义仓位上限 1 倍`
            : `上穿 45 做多，下穿 55 做空，${doge ? "通道突破" : "超趋势"}优先`,
        ].join(" · "));
      }
      const range = item.don_low != null && item.don_high != null ? `区间 ${price(item.don_low)}~${price(item.don_high)}` : "等待日线";
      return metric(`${item.label}（${sides[item.side]}）`, [
        item.trend_pass ? "1D均线顺势" : "1D方向未立",
        item.breakout_pass ? "突破前N日极值" : range,
        item.active ? "日线收盘触发" : "等待日线收盘",
      ].join(" · "));
    }));
  } else if (autoRegime && setup?.regime) {
    const r = setup.regime;
    const regimeMetric = metric("市场状态识别（1D + 4H）", [
      r.label, `1D ${sides[r.d1_side]} (ADX ${r.d1_adx.toFixed(1)})`, `4H ${sides[r.h4_side]} (ADX ${r.h4_adx.toFixed(1)})`,
      `当前档位 ${r.active_risk_percent}%风险 × ${r.active_leverage}×`,
    ].join(" · "));
    const engineItems = (setup.engines || []).map((item) => {
      if (item.engine === "s4_pullback") {
        return metric(`[S10] ${item.label}`, [item.trend_pass ? "4H强趋势" : "4H弱", item.pullback_pass ? "RSI已复位" : "未回踩", item.trigger_pass ? "突破触发" : "待触发"].join(" · "));
      }
      if (item.engine === "s3_keltner") {
        return metric(`[S10] ${item.label}`, [item.trend_pass ? "4H强趋势" : "4H弱", item.breakout_pass ? "破KC轨" : "轨内", item.volume_pass ? `量比${item.volume_ratio.toFixed(2)}` : "量弱"].join(" · "));
      }
      if (item.engine === "m3_4h_supertrend") {
        return metric(`[A1] ${item.label}`, [item.trend_pass ? "1D顺势" : "1D未立", item.flip_pass ? "4H超趋势刚翻转" : "未翻转", item.active ? "通过" : "等待"].join(" · "));
      }
      return metric(`[A1] ${item.label}`, [item.trend_pass ? "1D顺势" : "1D未立", item.breakout_pass ? "破14日极值" : "区间内", item.active ? "通过" : "等待"].join(" · "));
    });
    checks.replaceChildren(regimeMetric, ...engineItems);
  } else if (dual && setup?.engines) {
    checks.replaceChildren(...setup.engines.map((item) => {
      if (item.engine === "s4_pullback") {
        return metric(`${item.label}（${sides[item.side]}）`, [
          item.trend_pass ? `4H趋势达标 (ADX ${setup.h4_adx.toFixed(1)})` : `4H趋势偏弱 (ADX ${setup.h4_adx.toFixed(1)})`,
          item.pullback_pass ? "RSI回踩蓄力完成" : "等待RSI回踩",
          item.trigger_pass ? "突破前高/低触发" : "未触发重拾趋势",
          item.active ? "通过" : "未齐",
        ].join(" · "));
      }
      return metric(`${item.label}（${sides[item.side]}）`, [
        item.trend_pass ? "4H趋势达标" : "4H趋势偏弱",
        item.breakout_pass ? "突破Keltner通道" : "未破通道上下轨",
        item.volume_pass ? `放量 ${item.volume_ratio.toFixed(2)}x` : `量比 ${item.volume_ratio.toFixed(2)}x`,
        item.active ? "通过" : "未齐",
      ].join(" · "));
    }));
  } else if (btc && setup?.legs) {
    checks.replaceChildren(...setup.legs.map((leg) => metric(
      `${periodNames[leg.timeframe]} ${sides[leg.side]}`,
      [leg.trend_pass ? "4H 趋势通过" : "4H 趋势不符", leg.range_cross ? "均线突破通过" : "未突破均线与前一根极值",
        leg.volume_pass ? `量比 ${leg.volume_ratio.toFixed(2)}` : `量比不足 ${leg.volume_ratio.toFixed(2)}`,
        leg.strategy ? "通过" : "未齐"].join(" · "),
    )));
  } else if (compression && setup) {
    checks.replaceChildren(
      metric("前一根 ATR 比值", `${setup.previous_atr_ratio.toFixed(3)} / 阈值 ${setup.atr_ratio_threshold.toFixed(3)} · ${setup.compressed ? "收缩通过" : "未收缩"}`),
      metric("前 12 小时低点", `${price(setup.prior_low)} · 收盘 ${price(setup.close)} · ${setup.range_cross ? "跌破通过" : "未跌破"}`),
      metric("30m 成交量比", `${setup.volume_ratio.toFixed(2)} / 最低 1.25 · ${setup.volume_pass ? "放量通过" : "量能不足"}`),
    );
  }
  const quote = snapshot.quote;
  const quoteBox = $("#quote-info");
  quoteBox.hidden = !quote;
  if (quote) {
    quoteBox.replaceChildren(
      metric("买一 / 卖一", `${price(quote.bid)} / ${price(quote.ask)}`),
      metric("标记价", price(quote.mark)),
      metric("最新成交", price(quote.last)),
      metric("当期资金费率", `${(quote.funding_rate * 100).toFixed(4)}%`),
    );
  }
  const review = snapshot.review;
  const binance = snapshot.exchange === "Binance";
  $("#review-heading").textContent = binance ? "币安入场核验" : fixedSignal ? "模拟入场核验" : "模型复核";
  if (!review) {
    $("#review-meta").textContent = snapshot.mode === "observe" ? "当前为观察模式，不发起开仓核验"
      : fixedSignal ? "等待触发 K 线收盘" : "等待十五分钟趋势条件满足";
    $("#review-cost").textContent = "";
    $("#review-summary").textContent = "";
    $("#review-counter").textContent = "";
    $("#review-evidence").textContent = "";
    return;
  }
  $("#review-meta").textContent = `${clock(review.closed_at)} 收盘 · ${review.note}`;
  $("#review-cost").textContent = review.candidate?.cost_to_stop !== undefined ? `成本占止损距离 ${(review.candidate.cost_to_stop * 100).toFixed(1)}%` : "";
  const result = snapshot.mode === "signals" ? review.result : null;
  $("#review-summary").textContent = result?.analysis ?? "";
  const counter = result?.counter_evidence;
  $("#review-counter").textContent = counter ? `失效关注：${Array.isArray(counter) ? counter.join("；") : counter}` : "";
  const evidenceIds = Array.isArray(result?.evidence_ids) ? result.evidence_ids : [];
  $("#review-evidence").textContent = result ? [result.model, result.service_tier, evidenceIds.join(" / ")].filter(Boolean).join(" · ") : "";
}

function renderSignals() {
  const signals = snapshot.signals;
  const active = signals.find((item) => item.id === snapshot.active_signal_id);
  const strip = $("#signal-strip");
  strip.hidden = !active;
  if (active) {
    strip.dataset.active = "true";
    const engineLabel = active.engine && engines[active.engine] ? ` · ${engines[active.engine]}` : "";
    const sizingText = active.exchange === "Binance"
      ? (active.risk_percent != null ? `风险 ${active.risk_percent}% · ${active.leverage}×` : `余额 ${active.margin_percent}% · ${active.leverage}×`)
      : active.risk_percent != null ? `模拟 ${active.risk_percent}%风险 · ${active.leverage}×`
      : active.margin_budget ? `${active.margin_budget}U 逐仓 · ${active.leverage}×` : "";
    const statusPrefix = active.execution_mode === "live" ? "币安实盘委托"
      : active.execution_mode === "demo" ? "币安 Demo 委托"
      : active.exchange === "Binance" ? "币安策略信号"
      : active.margin_budget || active.risk_percent != null ? "模拟信号" : "已通过复核";
    const limit = [solDailyStStrategy, dogeStrategy, adaStrategy, xrpStrategy].includes(active.strategy) && active.max_notional_multiple != null
      ? `名义仓位上限 ${active.max_notional_multiple} 倍` : "";
    $("#signal-status").textContent = [statusPrefix, sizingText, limit].filter(Boolean).join(" · ");
    $("#signal-title").textContent = `${active.instrument} · ${sides[active.side]} · ${setups[active.strategy]}${engineLabel}`;
    $("#signal-clock").textContent = `触发收盘 ${clock(active.closed_at)} · 有效至 ${clock(active.expires_at)}（北京时间）`;
    $("#signal-levels").replaceChildren(
      metric("开仓参考", price(active.entry)),
      metric("止盈", price(active.take_profit)),
      metric("止损", price(active.stop_loss)),
      metric("净收益风险比", `${active.net_reward_risk} R`),
    );
  }
  $("#signals-empty").hidden = signals.length > 0;
  $("#history-table").hidden = signals.length === 0;
  $("#signal-rows").replaceChildren(...signals.map((signal) => {
    const row = node("tr");
    const {status, at, price: exitPrice, verdict, pnl_usdt: pnl} = signal.outcome;
    const engineSuffix = signal.engine && engines[signal.engine] ? ` · ${engines[signal.engine]}` : "";
    const cells = [
      ["触发收盘", clock(signal.closed_at)],
      ["策略", `${sides[signal.side]} · ${setups[signal.strategy]}${engineSuffix}`],
      ["开仓参考", price(signal.entry)],
      ["止盈", price(signal.take_profit)],
      ["止损", price(signal.stop_loss)],
      ["净收益风险比", `${signal.net_reward_risk} R`],
    ];
    for (const [label, value] of cells) {
      const cell = node("td", value);
      cell.dataset.label = label;
      row.append(cell);
    }
    const outcome = node("td");
    outcome.dataset.label = $("#signal-result-label").textContent;
    outcome.dataset.outcome = status;
    outcome.append(node("strong", [verdict, outcomeLabels[status]].filter(Boolean).join(" · ")));
    if (at !== undefined) outcome.append(node("small", `${clock(at)} · ${price(exitPrice)}`));
    if (pnl !== undefined) outcome.append(node("small", `净盈亏 ${price(pnl)} USDT`));
    row.append(outcome);
    return row;
  }));
}

async function refresh(resetMode = false) {
  if (command) return;
  const data = await request();
  if (!command && data.instrument === $("#instrument").value) {
    if (resetMode || !snapshot || snapshot.instrument !== data.instrument) {
      syncInstrumentControls();
      $("#review-mode").value = data.mode;
      $("#strategy-select").value = data.selected_strategy;
      if (data.selected_strategy in strategyPeriods) selectPeriod(strategyPeriods[data.selected_strategy]);
    }
    snapshot = data;
    $("#monitor-error").hidden = true;
    render();
  }
}

async function changeMonitor(action, body) {
  command = true;
  $("#instrument").disabled = true;
  $("#strategy-select").disabled = true;
  $("#start-monitor").disabled = true;
  $("#stop-monitor").disabled = true;
  $("#monitor-error").hidden = true;
  try {
    snapshot = await request(action, body);
    if (action === "/start" && snapshot.selected_strategy in strategyPeriods) selectPeriod(strategyPeriods[snapshot.selected_strategy]);
  }
  catch (error) { showError(error); }
  finally { command = false; $("#instrument").disabled = false; render(); }
}

function selectPeriod(value) {
  period = value;
  document.querySelectorAll("[data-period]").forEach((item) => item.setAttribute("aria-selected", String(item.dataset.period === period)));
}

function syncInstrumentControls() {
  const inst = $("#instrument").value;
  $(`#strategy-select [value="${btcSqueezeStrategy}"]`).disabled = inst !== "BTC-USDT-SWAP";
  $(`#strategy-select [value="${btcDon20Strategy}"]`).disabled = inst !== "BTC-USDT-SWAP";
  $(`#strategy-select [value="${ethWideStStrategy}"]`).disabled = inst !== "ETH-USDT-SWAP";
  $(`#strategy-select [value="${solDailyStStrategy}"]`).disabled = inst !== "SOL-USDT-SWAP";
  const dedicatedOnly = ["DOGE-USDT-SWAP", "ADA-USDT-SWAP", "XRP-USDT-SWAP"].includes(inst);
  $(`#strategy-select [value="${dogeStrategy}"]`).disabled = inst !== "DOGE-USDT-SWAP";
  $(`#strategy-select [value="${adaStrategy}"]`).disabled = inst !== "ADA-USDT-SWAP";
  $(`#strategy-select [value="${xrpStrategy}"]`).disabled = inst !== "XRP-USDT-SWAP";
  $(`#strategy-select [value="${autoRegimeStrategy}"]`).disabled = dedicatedOnly;
  $(`#strategy-select [value="${dualStrategy}"]`).disabled = dedicatedOnly;
  $(`#strategy-select [value="${macroAggressiveStrategy}"]`).disabled = dedicatedOnly;
  $(`#strategy-select [value="${macroSteadyStrategy}"]`).disabled = dedicatedOnly;
  $(`#strategy-select [value="${compressionStrategy}"]`).disabled = inst !== "ETH-USDT-SWAP";
  $(`#strategy-select [value="${btcStrategy}"]`).disabled = inst !== "BTC-USDT-SWAP";
  $('[data-period="4h"]').hidden = false;
}

$("#instrument").addEventListener("change", () => {
  syncInstrumentControls();
  $("#start-monitor").disabled = true;
  $("#stop-monitor").disabled = true;
  refresh(true).catch(showError);
});
$("#monitor-form").addEventListener("submit", (event) => {
  event.preventDefault();
  changeMonitor("/start", {mode: $("#review-mode").value, strategy: $("#strategy-select").value});
});
$("#stop-monitor").addEventListener("click", () => changeMonitor("/stop", {}));
document.querySelectorAll("[data-period]").forEach((button) => button.addEventListener("click", () => {
  selectPeriod(button.dataset.period);
  if (snapshot) renderChart();
}));
window.addEventListener("tb:themechange", () => {
  if (snapshot) renderChart();
});
async function poll() {
  try { await refresh(); }
  catch (error) { showError(error); }
  finally { setTimeout(poll, 1600); }
}
poll();
