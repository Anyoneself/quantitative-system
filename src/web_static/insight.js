// 市场环境、评分归因、置信度与交易计划的渲染；依赖 app.js 的 setText / prepareCanvas / format* 全局函数。
let marketRegime = null;
let marketRegimeRequestVersion = 0;

const regimeCodeText = {
  RISK_ON: "顺势做多",
  NEUTRAL: "震荡试探",
  HIGH_VOL: "高波动谨慎",
  RISK_OFF: "防守观望",
};

const contributionGroupOrder = ["模型", "环境", "资金", "动能", "形态", "位置", "门禁"];

async function loadMarketRegime(force = false) {
  const version = ++marketRegimeRequestVersion;
  try {
    const response = await fetch(`/api/market-regime${force ? "?refresh=1" : ""}`, { cache: "no-store" });
    const payload = await response.json();
    if (version !== marketRegimeRequestVersion) return;
    if (!response.ok || !payload.ok) throw new Error(payload.error || "市场环境读取失败");
    marketRegime = payload.regime;
    renderRegimeHero(marketRegime);
  } catch (error) {
    if (version !== marketRegimeRequestVersion) return;
    marketRegime = { available: false, error: error.message };
    renderRegimeHero(marketRegime);
  }
}

function renderRegimeHero(regime) {
  const panel = document.querySelector("#regime-panel");
  if (!panel) return;
  const badge = document.querySelector("#regime-badge");
  if (!regime || !regime.available) {
    badge.textContent = "环境不可用";
    badge.dataset.code = "";
    panel.dataset.code = "";
    setText("#regime-summary", regime?.error || "市场环境尚未读取。");
    setText("#regime-close", "--");
    setText("#regime-change", "--");
    setText("#regime-as-of", "--");
    ["#regime-return-20d", "#regime-return-60d", "#regime-volatility", "#regime-drawdown", "#regime-exposure", "#regime-adjustment"]
      .forEach((selector) => setText(selector, "--"));
    document.querySelector("#regime-guidance").replaceChildren();
    document.querySelector("#regime-checklist")?.replaceChildren();
    clearCanvas(document.querySelector("#regime-sparkline"));
    if (typeof renderSidebarRegime === "function") renderSidebarRegime(regime);
    return;
  }
  badge.textContent = `${regime.trend}市 · ${regime.label}`;
  badge.dataset.code = regime.code;
  panel.dataset.code = regime.code;
  setText("#regime-index-name", regime.name);
  setText("#regime-as-of", `收盘 ${regime.as_of} · 读取 ${regime.fetched_at || "--"}`);
  setText("#regime-close", formatNumber(regime.close));
  const change = document.querySelector("#regime-change");
  change.textContent = `${formatSignedPercent(regime.return_1d)} 今日 · ${formatSignedPercent(regime.return_5d)} 5 日`;
  applyTone(change, regime.return_1d);
  setText("#regime-summary", regime.summary);
  setToneText("#regime-return-20d", regime.return_20d);
  setToneText("#regime-return-60d", regime.return_60d);
  setText("#regime-volatility", `${formatPercent(regime.volatility_20d)} · ${regime.volatility_level}`);
  setToneText("#regime-drawdown", regime.drawdown_60d);
  setText("#regime-exposure", `${Math.round(regime.exposure_cap * 100)}%`);
  setText("#regime-adjustment", `${regime.score_adjustment > 0 ? "+" : ""}${regime.score_adjustment} 分`);
  const guidance = document.querySelector("#regime-guidance");
  guidance.replaceChildren();
  (regime.guidance || []).forEach((text) => {
    const li = document.createElement("li");
    li.textContent = text;
    guidance.append(li);
  });
  renderRegimeChecklist(regime);
  document.querySelectorAll(".regime-rules-table tr[data-code]").forEach((row) => {
    row.classList.toggle("is-current", row.dataset.code === regime.code);
  });
  requestAnimationFrame(() => drawSparkline(document.querySelector("#regime-sparkline"), regime));
  if (typeof renderSidebarRegime === "function") renderSidebarRegime(regime);
}

function renderRegimeChecklist(regime) {
  const list = document.querySelector("#regime-checklist");
  if (!list) return;
  list.replaceChildren();
  const items = [
    ["收盘高于 20 日线", regime.close > regime.ma20, `${formatNumber(regime.close)} vs ${formatNumber(regime.ma20)}`],
    ["收盘高于 60 日线", regime.close > regime.ma60, `${formatNumber(regime.close)} vs ${formatNumber(regime.ma60)}`],
    ["20 日线向上", Boolean(regime.ma20_rising), regime.ma20_rising ? "较 5 日前抬升" : "较 5 日前回落"],
    ["收盘高于年线", regime.ma250 > 0 && regime.close > regime.ma250, regime.ma250 > 0 ? `${formatNumber(regime.close)} vs ${formatNumber(regime.ma250)}` : "年线样本不足"],
    ["波动未进入高位", regime.volatility_level !== "高", `20 日年化 ${formatPercent(regime.volatility_20d)}`],
  ];
  items.forEach(([label, passed, note]) => {
    const li = document.createElement("li");
    li.dataset.passed = String(passed);
    const mark = document.createElement("i");
    mark.setAttribute("aria-hidden", "true");
    const text = document.createElement("span");
    text.textContent = label;
    const small = document.createElement("small");
    small.textContent = note;
    li.append(mark, text, small);
    list.append(li);
  });
}

function drawSparkline(canvas, regime) {
  if (!canvas || !regime?.sparkline_closes?.length) return;
  const ctx = prepareCanvas(canvas);
  const width = canvas.clientWidth;
  const height = canvas.clientHeight;
  const closes = regime.sparkline_closes;
  const min = Math.min(...closes);
  const max = Math.max(...closes);
  const pad = 10;
  const x = (index) => pad + (index / Math.max(closes.length - 1, 1)) * (width - pad * 2);
  const y = (value) => pad + (1 - normalize(value, min, max)) * (height - pad * 2);
  const tone = regime.code === "RISK_OFF" ? "#0f9d6e" : regime.code === "RISK_ON" ? "#e0453a" : "#3b5bdb";
  const ma20 = regime.ma20;
  if (ma20 >= min && ma20 <= max) {
    ctx.strokeStyle = "#c9d2e3";
    ctx.setLineDash([4, 4]);
    ctx.beginPath();
    ctx.moveTo(pad, y(ma20));
    ctx.lineTo(width - pad, y(ma20));
    ctx.stroke();
    ctx.setLineDash([]);
  }
  const gradient = ctx.createLinearGradient(0, pad, 0, height);
  gradient.addColorStop(0, `${tone}33`);
  gradient.addColorStop(1, `${tone}00`);
  ctx.beginPath();
  closes.forEach((value, index) => (index ? ctx.lineTo(x(index), y(value)) : ctx.moveTo(x(index), y(value))));
  ctx.lineTo(x(closes.length - 1), height - pad);
  ctx.lineTo(x(0), height - pad);
  ctx.closePath();
  ctx.fillStyle = gradient;
  ctx.fill();
  ctx.beginPath();
  closes.forEach((value, index) => (index ? ctx.lineTo(x(index), y(value)) : ctx.moveTo(x(index), y(value))));
  ctx.strokeStyle = tone;
  ctx.lineWidth = 2;
  ctx.lineJoin = "round";
  ctx.stroke();
  ctx.fillStyle = tone;
  ctx.beginPath();
  ctx.arc(x(closes.length - 1), y(closes[closes.length - 1]), 3.5, 0, Math.PI * 2);
  ctx.fill();
  ctx.fillStyle = "#7b8697";
  ctx.font = "11px sans-serif";
  ctx.fillText(regime.sparkline_dates[0] || "", pad, height - 1);
  const last = regime.sparkline_dates[regime.sparkline_dates.length - 1] || "";
  ctx.fillText(last, width - pad - ctx.measureText(last).width, height - 1);
}

function renderScanContext(snapshot) {
  const context = document.querySelector("#scan-context");
  if (!context) return;
  const regime = snapshot.regime;
  const badge = document.querySelector("#scan-regime-badge");
  if (regime?.available) {
    badge.textContent = `${regime.trend}市 · ${regime.label}`;
    badge.dataset.code = regime.code;
    setText("#scan-regime-text", `${regime.name} ${formatSignedPercent(regime.return_20d)}（20 日）· 波动${regime.volatility_level} · 新买入评分 ${regime.score_adjustment > 0 ? "+" : ""}${regime.score_adjustment} 分 · 总仓位上限 ${Math.round(regime.exposure_cap * 100)}%`);
  } else {
    badge.textContent = "环境未读取";
    badge.dataset.code = "";
    setText("#scan-regime-text", regime?.error || "市场环境尚未读取，评分未包含环境调整。");
  }
  const counts = snapshot.action_counts || {};
  const total = ["BUY", "WATCH", "HOLD", "AVOID"].reduce((sum, key) => sum + (counts[key] || 0), 0);
  const distribution = document.querySelector("#scan-distribution");
  distribution.replaceChildren();
  const summary = snapshot.score_summary || {};
  const title = document.createElement("span");
  title.className = "scan-distribution-title";
  title.textContent = total
    ? `已分析 ${total} 只 · 平均分 ${summary.average ?? "--"} · 最高 ${summary.max ?? "--"} · 买入观察占比 ${summary.buy_ratio != null ? formatPercent(summary.buy_ratio) : "--"}`
    : "本轮尚无有效分析结果。";
  distribution.append(title);
  const bar = document.createElement("div");
  bar.className = "scan-distribution-bar";
  const legend = document.createElement("div");
  legend.className = "scan-distribution-legend";
  [["BUY", "买入观察"], ["WATCH", "继续观察"], ["HOLD", "中性"], ["AVOID", "暂不买入"]].forEach(([key, label]) => {
    const count = counts[key] || 0;
    const segment = document.createElement("i");
    segment.dataset.action = key;
    segment.style.flexGrow = String(count);
    segment.title = `${label} ${count} 只`;
    bar.append(segment);
    const item = document.createElement("span");
    item.dataset.action = key;
    item.textContent = `${label} ${count}`;
    legend.append(item);
  });
  if (total) distribution.append(bar, legend);
  context.classList.remove("hidden");
  if (typeof renderSidebarScan === "function") renderSidebarScan(snapshot, counts, total);
}

function scanRowDriversText(item) {
  const parts = [];
  if (item.confidence_label) parts.push(`置信度${item.confidence_label}`);
  if (item.relative_strength_label) parts.push(item.relative_strength_label);
  (item.drivers || []).slice(0, 2).forEach((driver) => parts.push(driver));
  return parts.join(" · ");
}

function scanPlanLines(item) {
  const lines = [];
  if (item.stop_price != null) {
    lines.push(`参考止损 ${formatNumber(item.stop_price)}（距收盘 ${formatPercent(item.stop_pct || 0)}）`);
  }
  if (item.position_pct != null) {
    lines.push(item.position_pct > 0
      ? `按单笔 1% 资金风险与市场环境折算，建议单票仓位不超过 ${formatPercent(item.position_pct)}`
      : "当前结论不支持建仓，建议仓位 0%");
  }
  if (item.reward_risk != null) lines.push(`到前阻力位的盈亏比约 ${item.reward_risk.toFixed(2)}`);
  if (item.confidence_score != null) lines.push(`置信度 ${item.confidence_score} / 100（${item.confidence_label || "--"}）`);
  if (item.excess_return_20d != null) {
    lines.push(`近 20 日相对沪深300 ${formatSignedPercent(item.excess_return_20d)}，${item.relative_strength_label || ""}`);
  }
  return lines;
}

function renderInsight(payload) {
  const advice = payload.advice || {};
  const insight = advice.insight;
  const contributions = advice.contributions || [];
  renderScoreBreakdown(contributions, advice.score);
  if (!insight) {
    setText("#insight-headline", "");
    setText("#confidence-label", "--");
    setText("#relative-strength", "--");
    document.querySelector("#plan-levels").replaceChildren();
    return;
  }
  setText("#insight-headline", insight.headline || "");
  renderConfidence(insight.confidence);
  renderPlan(insight.key_levels, insight.plan);
  const relative = insight.relative_strength;
  const relativeNode = document.querySelector("#relative-strength");
  if (relative) {
    relativeNode.textContent = `${formatSignedPercent(relative.excess_20d)} · ${relative.label}`;
    applyTone(relativeNode, relative.excess_20d);
  } else {
    relativeNode.textContent = payload.regime?.available === false ? "环境不可用" : "--";
    relativeNode.classList.remove("positive-value", "negative-value");
  }
}

function renderScoreBreakdown(contributions, finalScore) {
  const container = document.querySelector("#score-breakdown");
  container.replaceChildren();
  setText("#score-breakdown-total", `最终评分 ${finalScore ?? "--"}`);
  if (!contributions.length) {
    const empty = document.createElement("p");
    empty.className = "inline-empty";
    empty.textContent = "本次没有可归因的计分项。";
    container.append(empty);
    return;
  }
  const maxPoints = Math.max(...contributions.map((item) => Math.abs(item.points)), 1);
  const ordered = [...contributions].sort((left, right) => {
    const groupDelta = contributionGroupOrder.indexOf(left.group) - contributionGroupOrder.indexOf(right.group);
    return groupDelta || Math.abs(right.points) - Math.abs(left.points);
  });
  ordered.forEach((item) => {
    const row = document.createElement("div");
    row.className = "contribution-row";
    row.dataset.group = item.group;
    row.title = item.detail || "";
    const label = document.createElement("div");
    label.className = "contribution-label";
    const group = document.createElement("span");
    group.className = "contribution-group";
    group.textContent = item.group;
    const name = document.createElement("strong");
    name.textContent = item.label;
    label.append(group, name);
    const track = document.createElement("div");
    track.className = "contribution-track";
    const fill = document.createElement("i");
    const share = Math.min(Math.abs(item.points) / maxPoints, 1) * 50;
    fill.style.width = `${share}%`;
    fill.style.left = item.points >= 0 ? "50%" : `${50 - share}%`;
    fill.dataset.sign = item.key === "model" ? "base" : item.points > 0 ? "positive" : item.points < 0 ? "negative" : "zero";
    track.append(fill);
    const value = document.createElement("span");
    value.className = "contribution-points";
    value.dataset.sign = fill.dataset.sign;
    value.textContent = item.key === "model" ? `${item.points}` : `${item.points > 0 ? "+" : ""}${item.points}`;
    const detail = document.createElement("small");
    detail.className = "contribution-detail";
    detail.textContent = item.detail || "";
    row.append(label, track, value, detail);
    container.append(row);
  });
}

function renderConfidence(confidence) {
  const pill = document.querySelector("#confidence-label");
  if (!confidence) {
    pill.textContent = "--";
    pill.dataset.level = "";
    return;
  }
  pill.textContent = `${confidence.label} · ${confidence.score}/100`;
  pill.dataset.level = confidence.label;
  document.querySelector("#confidence-meter-fill").style.width = `${confidence.score}%`;
  document.querySelector("#confidence-meter-fill").dataset.level = confidence.label;
  setText("#confidence-sample", `${confidence.sample_adequacy} / 40`);
  setText("#confidence-decisiveness", `${confidence.decisiveness} / 35`);
  setText("#confidence-agreement", `${confidence.agreement} / 25`);
  const notes = document.querySelector("#confidence-notes");
  notes.replaceChildren();
  (confidence.notes || []).forEach((text) => {
    const li = document.createElement("li");
    li.textContent = text;
    notes.append(li);
  });
}

function renderPlan(levels, plan) {
  const container = document.querySelector("#plan-levels");
  container.replaceChildren();
  setText("#plan-style", plan?.entry_style || "--");
  if (!levels) {
    setText("#plan-position", "--");
    setText("#plan-basis", "行情样本不足，无法计算 ATR 与关键价位。");
    setText("#plan-entry", "");
    setText("#plan-invalidation", "");
    return;
  }
  const rows = [
    ["收盘价", formatNumber(levels.close), ""],
    ["支撑位", formatNumber(levels.support), levels.support_source],
    ["阻力位", formatNumber(levels.resistance), levels.resistance_source],
    ["参考止损", formatNumber(levels.stop_price), `${levels.stop_source} · 距收盘 ${formatPercent(levels.stop_pct)}`],
    ["ATR(14)", formatNumber(levels.atr14), `日均波幅 ${formatPercent(levels.atr_pct)}`],
    ["盈亏比", levels.reward_risk != null ? levels.reward_risk.toFixed(2) : "--", "到阻力位收益 ÷ 到止损风险"],
  ];
  rows.forEach(([label, value, note]) => {
    const row = document.createElement("div");
    row.className = "plan-level";
    const dt = document.createElement("span");
    dt.textContent = label;
    const dd = document.createElement("strong");
    dd.textContent = value;
    const small = document.createElement("small");
    small.textContent = note;
    row.append(dt, dd, small);
    container.append(row);
  });
  if (plan) {
    const position = document.querySelector("#plan-position");
    position.textContent = plan.position_pct > 0 ? `≤ ${formatPercent(plan.position_pct)}` : "0%（暂不建仓）";
    position.dataset.empty = String(!(plan.position_pct > 0));
    setText("#plan-basis", plan.position_basis);
    setText("#plan-entry", `${plan.entry_style}：${plan.entry_note}`);
    setText("#plan-invalidation", plan.invalidation);
  }
}

function formatSignedPercent(value) {
  if (value === null || value === undefined || Number.isNaN(value)) return "--";
  return `${value > 0 ? "+" : ""}${(value * 100).toFixed(2)}%`;
}

function applyTone(node, value) {
  node.classList.toggle("positive-value", value > 0);
  node.classList.toggle("negative-value", value < 0);
}

function setToneText(selector, value) {
  const node = document.querySelector(selector);
  if (!node) return;
  node.textContent = formatSignedPercent(value);
  applyTone(node, value);
}

window.addEventListener("resize", () => {
  if (marketRegime?.available) drawSparkline(document.querySelector("#regime-sparkline"), marketRegime);
});
