// 总览「市场判断」视图：板块资金流向与强弱、明日资金倾向（启发式排序）、推荐买入、持仓卖出建议。
// 全部来自本地快照与归档（/api/market-view），不产生订单；带入买卖表单后仍走原有核对与确认流程。
// 依赖 app.js 的 requestJson / setText / showToast / navigateTo / formatOptionalNumber，sidebar.js 的 setTradeView，
// trade.js 的 applyTradeRecommendation / selectTradeSide。
let judgmentRequestVersion = 0;

function formatYi(value) {
  if (value === null || value === undefined) return "--";
  const yi = Number(value) / 1e8;
  return `${yi >= 0 ? "+" : ""}${yi.toFixed(2)} 亿`;
}

function formatPct(value, digits = 1) {
  if (value === null || value === undefined) return "--";
  return `${Number(value) >= 0 ? "+" : ""}${(Number(value) * 100).toFixed(digits)}%`;
}

function toneFor(value) {
  if (value === null || value === undefined) return "";
  return Number(value) > 0 ? "up" : Number(value) < 0 ? "down" : "";
}

async function loadMarketView(refresh = false) {
  const version = ++judgmentRequestVersion;
  setText("#judgment-status", refresh ? "正在按最新快照重算..." : "正在读取市场判断...");
  document.querySelector("#judgment-refresh").disabled = true;
  try {
    const payload = await requestJson(`/api/market-view${refresh ? "?refresh=1" : ""}`, { cache: "no-store" });
    if (version !== judgmentRequestVersion) return;
    renderMarketView(payload);
  } catch (error) {
    if (version !== judgmentRequestVersion) return;
    setText("#judgment-status", `读取失败：${error.message}`);
  } finally {
    if (version === judgmentRequestVersion) document.querySelector("#judgment-refresh").disabled = false;
  }
}

function renderJudgmentKpis(payload) {
  const strip = document.querySelector("#judgment-kpis");
  if (!strip) return;
  const scored = payload.sectors.filter((s) => s.rank);
  const inflow = payload.sectors.filter((s) => s.inflow_5d !== null && s.inflow_5d !== undefined);
  const top = inflow.length ? inflow.reduce((a, b) => (b.inflow_5d > a.inflow_5d ? b : a)) : null;
  const bottom = inflow.length ? inflow.reduce((a, b) => (b.inflow_5d < a.inflow_5d ? b : a)) : null;
  const cells = [
    kpiCell("样本板块", `${payload.sectors.length} 个 / ${payload.universe_size} 只`),
    kpiCell("可评分板块", String(scored.length)),
    kpiCell("倾向高", String(scored.filter((s) => s.tendency === "高").length), "ok"),
    kpiCell("5 日流入最多", top ? `${top.industry} ${formatYi(top.inflow_5d)}` : "--", top && top.inflow_5d > 0 ? "ok" : ""),
    kpiCell("5 日流出最多", bottom && bottom.inflow_5d < 0 ? `${bottom.industry} ${formatYi(bottom.inflow_5d)}` : "--", bottom && bottom.inflow_5d < 0 ? "bad" : ""),
    kpiCell("推荐买入", `${payload.buy.filter((b) => b.kind === "BUY").length} 只`),
    kpiCell("建议卖出", payload.sell?.available ? `${(payload.sell.items || []).filter((i) => i.suggest_sell).length} 只` : "未同步持仓"),
  ];
  strip.replaceChildren(...cells);
}

function renderMarketView(payload) {
  renderJudgmentKpis(payload);
  setText("#judgment-status", `${payload.date} · 样本 ${payload.universe_size} 只 · 计算于 ${payload.built_at?.replace("T", " ").slice(0, 16) || "--"}${payload.scan_available ? "" : " · 今日榜单尚未计算，板块样本可能偏少"}`);
  setText("#judgment-summary", payload.summary);
  setText("#judgment-method", payload.method);
  const regime = payload.regime || {};
  setText("#judgment-regime", regime.available
    ? `市场环境：${regime.name} ${regime.trend}市 · ${regime.label} · 仓位上限 ${Math.round((regime.exposure_cap || 0) * 100)}%`
    : `市场环境：${regime.error || "尚未读取"}`);

  const sectorBody = document.querySelector("#judgment-sectors");
  sectorBody.replaceChildren();
  if (!payload.sectors.length) {
    const row = sectorBody.insertRow();
    const cell = row.insertCell();
    cell.colSpan = 9;
    cell.className = "futures-empty";
    cell.textContent = "样本为空：请先更新榜单或同步持仓/自选";
  }
  payload.sectors.forEach((sector) => {
    const row = sectorBody.insertRow();
    row.dataset.tendency = sector.tendency;
    const cells = [
      sector.industry, String(sector.count), formatYi(sector.inflow_today), formatYi(sector.inflow_5d), formatYi(sector.inflow_20d),
      sector.persistence === null || sector.persistence === undefined ? "--" : `${Math.round(sector.persistence * 100)}%`,
      formatPct(sector.ret_5d), formatPct(sector.ret_20d),
    ];
    cells.forEach((text, index) => {
      const cell = row.insertCell();
      cell.textContent = text;
      if (index === 2) cell.dataset.tone = toneFor(sector.inflow_today);
      if (index === 3) cell.dataset.tone = toneFor(sector.inflow_5d);
      if (index === 6) cell.dataset.tone = toneFor(sector.ret_5d);
      if (index === 7) cell.dataset.tone = toneFor(sector.ret_20d);
    });
    const tendency = row.insertCell();
    const badge = document.createElement("span");
    badge.className = "judgment-tendency";
    badge.dataset.level = sector.tendency;
    badge.textContent = sector.rank ? `${sector.tendency}（第 ${sector.rank}）` : "--";
    badge.title = sector.reason || "";
    tendency.append(badge);
    const members = document.createElement("small");
    members.textContent = (sector.members || []).slice(0, 4).map((m) => m.name).join("、");
    tendency.append(document.createElement("br"), members);
  });

  const buyList = document.querySelector("#judgment-buy");
  buyList.replaceChildren();
  if (!payload.buy.length) {
    const note = document.createElement("p");
    note.className = "client-boundary";
    note.textContent = "当前没有榜单候选。";
    const link = document.createElement("button");
    link.type = "button";
    link.className = "text-button table-empty-action";
    link.textContent = "去行情中心更新榜单 →";
    link.addEventListener("click", () => navigateTo("market", "scan"));
    note.append(link);
    buyList.append(note);
  }
  payload.buy.forEach((item) => {
    const card = document.createElement("article");
    card.className = "judgment-card";
    card.dataset.kind = item.kind;
    const head = document.createElement("div");
    head.className = "judgment-card-head";
    const name = document.createElement("strong");
    name.textContent = `${item.name} ${item.symbol}`;
    const tag = document.createElement("em");
    tag.textContent = item.kind === "BUY" ? "买入观察" : "仅观察";
    head.append(name, tag);
    const line = document.createElement("p");
    line.textContent = `评分 ${item.score ?? "--"} · 参考价 ${formatOptionalNumber(item.price)} · 板块「${item.industry}」倾向${item.sector_tendency}${item.sector_rank ? `（第 ${item.sector_rank}）` : ""}`;
    const reason = document.createElement("small");
    reason.textContent = `${item.reason || ""}${item.sector_reason ? ` 板块：${item.sector_reason}` : ""}`;
    const button = document.createElement("button");
    button.type = "button";
    button.className = "secondary-button";
    button.textContent = "带入买入表单";
    button.addEventListener("click", () => {
      if (typeof setTradeView === "function") setTradeView("stock");
      navigateTo("trade");
      window.setTimeout(() => { if (typeof applyTradeRecommendation === "function") applyTradeRecommendation(item); }, 50);
    });
    card.append(head, line, reason, button);
    buyList.append(card);
  });

  const sell = payload.sell || {};
  setText("#judgment-sell-note", sell.note || "");
  const sellBody = document.querySelector("#judgment-sell");
  sellBody.replaceChildren();
  if (!sell.available || !sell.items?.length) {
    const row = sellBody.insertRow();
    const cell = row.insertCell();
    cell.colSpan = 7;
    cell.className = "futures-empty";
    cell.textContent = sell.available ? "持仓建议计算中" : "尚未同步持仓";
    if (!sell.available) {
      const link = document.createElement("button");
      link.type = "button";
      link.className = "text-button";
      link.textContent = " 去系统设置同步 →";
      link.addEventListener("click", () => navigateTo("settings"));
      cell.append(link);
    }
  }
  (sell.items || []).forEach((item) => {
    const row = sellBody.insertRow();
    row.dataset.suggest = String(Boolean(item.suggest_sell));
    const action = document.createElement("span");
    action.className = "judgment-action";
    action.dataset.action = item.action;
    action.textContent = item.action_label;
    const ret = document.createElement("span");
    ret.textContent = formatPct(item.holding_return, 2);
    ret.dataset.tone = toneFor(item.holding_return);
    const cells = [`${item.name} ${item.symbol}`, action, ret, `${item.industry} · 倾向${item.sector_tendency}`, `${item.decision || ""} ${item.reason || ""} ${item.sector_note || ""}`.trim(),
      item.available_quantity === null || item.available_quantity === undefined ? "--" : String(item.available_quantity)];
    cells.forEach((value) => {
      const cell = row.insertCell();
      if (value instanceof Node) cell.append(value); else cell.textContent = value;
    });
    const actionCell = row.insertCell();
    const button = document.createElement("button");
    button.type = "button";
    button.className = "text-button";
    button.textContent = "去卖出";
    button.disabled = !(item.available_quantity > 0);
    button.addEventListener("click", () => {
      if (typeof setTradeView === "function") setTradeView("stock");
      navigateTo("trade");
      window.setTimeout(() => {
        if (typeof selectTradeSide === "function") selectTradeSide("SELL");
        document.querySelector("#trade-symbol").value = item.symbol;
        document.querySelector("#trade-quantity").value = item.available_quantity > 0 ? String(item.available_quantity) : "";
        if (typeof renderTradeFreshness === "function") renderTradeFreshness();
        document.querySelector("#trade-price").focus();
      }, 50);
    });
    actionCell.append(button);
  });
}

document.querySelector("#judgment-refresh").addEventListener("click", () => loadMarketView(true));
