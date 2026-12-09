// 期货交易视图（买入卖出页内的独立子视图）：本地模拟执行器与 CTP 网关的通道切换、下单前风控与暂停新增、
// 下单、撤单、模拟标记价，账户 / 持仓 / 委托 / 成交快照，委托追溯、档案查询与执行日报。
// 只调用 /api/execution/*，不经过同花顺桥。真实通道的委托与撤单每笔都需确认。
// 依赖 app.js 的 requestJson / setText / formatOptionalNumber / showToast / currentPage，sidebar.js 的 tradeView。
const FUTURES_API = "/api/execution";
const FUTURES_STATUS_LABELS = {
  PENDING: "待报", SUBMITTED: "已报", PARTIAL: "部分成交", FILLED: "全部成交", CANCELLED: "已撤单", REJECTED: "已拒绝",
  UNKNOWN: "结果未知",
};
const FUTURES_OFFSET_LABELS = { OPEN: "开仓", CLOSE: "平仓", CLOSETODAY: "平今" };
const FUTURES_TERMINAL = new Set(["FILLED", "CANCELLED", "REJECTED"]);
const FUTURES_SEVERITY_LABELS = { info: "信息", warning: "警告", critical: "严重" };
let futuresDirection = "LONG";
let futuresBusy = false;
let futuresStatus = null;
let futuresRisk = null;
let futuresLimits = null;
let futuresRequestVersion = 0;
let futuresPollTimer = null;
let futuresReport = null;
let futuresPlan = null;
let futuresStrategies = [];
let futuresStaticsDirty = true;
let futuresSignals = [];
let futuresTab = "trade";
let futuresDetailOpen = false;

// ---------- 分区标签：交易 / 策略与信号 / 档案与报告 / 规格与设置 ----------
function applyFuturesTab(tab) {
  futuresTab = ["trade", "risk", "strategy", "plan", "archive", "account"].includes(tab) ? tab : "trade";
  const subview = futuresSubviewFor(futuresTab);
  if (typeof tradeView !== "undefined" && tradeView !== subview) {
    tradeView = subview;
    if (typeof syncSidebar === "function" && typeof currentPage !== "undefined") syncSidebar(currentPage, null);
    return;
  }
  renderFuturesTabState();
}

function renderFuturesTabState() {
  renderFuturesKpis();
  document.querySelectorAll("#futures-view [data-futures-tab]").forEach((node) => {
    let show = node.dataset.futuresTab === futuresTab;
    if (node.id === "futures-order-detail") show = show && futuresDetailOpen;
    if (node.id === "futures-strategy-detail") show = show && !node.classList.contains("hidden");
    if (node.id === "futures-reconcile-result") show = show && node.childElementCount > 0;
    node.classList.toggle("hidden", !show);
  });
  document.querySelectorAll("[data-futures-tab-button]").forEach((button) => {
    const active = button.dataset.futuresTabButton === futuresTab;
    button.classList.toggle("active", active);
    button.setAttribute("aria-selected", String(active));
  });
}
document.querySelectorAll("[data-futures-tab-button]").forEach((button) => {
  button.addEventListener("click", () => applyFuturesTab(button.dataset.futuresTabButton));
});
const OPERATOR_TOKEN_KEY = "quantlab.operatorToken";

function operatorToken() {
  try { return window.sessionStorage.getItem(OPERATOR_TOKEN_KEY) || ""; } catch (error) { return ""; }
}

function futuresVisible() {
  return currentPage === "trade" && typeof tradeView !== "undefined" && String(tradeView).startsWith("futures");
}

// 侧栏三个期货子项各带两个小标签：期货交易（交易 / 风控与通道）、策略与信号（策略 / 信号与计划）、档案与设置（档案与报告 / 账户与规格）。
const FUTURES_SUBVIEW_TABS = { futures: ["trade", "risk"], "futures-strategy": ["strategy", "plan"], "futures-archive": ["archive", "account"] };

function futuresSubviewFor(tab) {
  return Object.keys(FUTURES_SUBVIEW_TABS).find((key) => FUTURES_SUBVIEW_TABS[key].includes(tab)) || "futures";
}

function syncFuturesSubview(subview) {
  const allowed = FUTURES_SUBVIEW_TABS[subview] || FUTURES_SUBVIEW_TABS.futures;
  if (!allowed.includes(futuresTab)) futuresTab = allowed[0];
  document.querySelectorAll("[data-futures-tab-button]").forEach((button) => {
    button.classList.toggle("hidden", !allowed.includes(button.dataset.futuresTabButton));
  });
  renderFuturesTabState();
}

async function futuresRequest(path, body) {
  const token = operatorToken();
  const options = body === undefined
    ? { cache: "no-store" }
    : { method: "POST", headers: { "Content-Type": "application/json", ...(token ? { "X-Operator-Token": token } : {}) },
        body: JSON.stringify(body) };
  return requestJson(`${FUTURES_API}${path}`, options);
}

function setFuturesMessage(message, tone = "") {
  const node = document.querySelector("#futures-message");
  node.textContent = message;
  node.dataset.tone = tone;
}

function setFuturesError(message) {
  setText("#futures-error", message);
  document.querySelector("#futures-error").classList.toggle("hidden", !message);
}

function setFuturesBusy(busy) {
  futuresBusy = busy;
  renderFuturesStatus(futuresStatus);
  ["#futures-submit", "#futures-mark-submit", "#futures-refresh", "#futures-limits-save", "#futures-halt-confirm", "#futures-reconcile"]
    .forEach((selector) => { document.querySelector(selector).disabled = busy; });
  document.querySelectorAll(".futures-cancel").forEach((button) => {
    button.disabled = busy || button.dataset.terminal === "true";
  });
}

function renderFuturesStatus(status) {
  futuresStatus = status || null;
  const live = Boolean(status?.live);
  const halted = Boolean(status?.halted);
  document.querySelector("#futures-channel-dot").dataset.live = String(live);
  setText("#futures-channel-name", live ? "CTP 期货通道" : "本地模拟执行器");
  const mini = document.querySelector("#futures-channel-mini");
  if (mini) {
    mini.textContent = live ? "CTP 真实通道" : "本地模拟";
    mini.dataset.live = String(live);
  }
  setText("#futures-channel-detail", live
    ? (status.connected ? "已连接 sidecar，委托将发送到期货通道" : "通道未就绪")
    : "不发送真实委托；按标记价本地撮合，T+0 多空开平");
  document.querySelector("#futures-connect").disabled = live || futuresBusy;
  document.querySelector("#futures-disconnect").disabled = !live || futuresBusy;
  document.querySelector("#futures-mark-form").classList.toggle("hidden", live);
  setText("#futures-submit", live ? "发送真实委托" : "提交模拟委托");
  setText("#futures-order-hint", live
    ? "真实通道：合约用 tqsdk 全称（如 SHFE.rb2601）；成交与状态以柜台回报为准，上期所/能源中心平仓自动区分平今平昨。"
    : "模拟撮合：限价单在标记价穿越时成交，市价单按标记价即时成交；没有标记价的限价单保持挂单。平多用卖出，平空用买入。");
  document.querySelector("#futures-halt").classList.toggle("hidden", halted);
  document.querySelector("#futures-resume").classList.toggle("hidden", !halted);
  document.querySelector("#futures-risk").dataset.halted = String(halted);
  if (status?.storage_error) setFuturesMessage(`执行档案不可写，新委托会被拒绝：${status.storage_error}`, "error");
}

function renderFuturesRisk(risk) {
  futuresRisk = risk || null;
  if (!risk) return;
  const pnl = document.querySelector("#futures-daily-pnl");
  pnl.textContent = `${formatOptionalNumber(risk.daily_realized)} / -${formatOptionalNumber(risk.daily_loss_limit)}`;
  if (typeof applyTone === "function") applyTone(pnl, risk.daily_realized);
  setText("#futures-margin-usage", `${formatOptionalNumber(risk.margin_used)} / ${formatOptionalNumber(risk.max_total_margin)}`);
  setText("#futures-limits-revision", risk.limits_defaults ? "未保存（默认值）" : `v${risk.limits_revision}`);
  setText("#futures-risk-summary", risk.halted
    ? `已暂停新增委托：${risk.halt_reason || "人工暂停"}；平仓仍允许`
    : (risk.limits_defaults ? "限额仍是默认值，未经你确认；请按自己的风险承受能力保存限额" : "每笔委托发送前都会逐项检查限额，结果随委托留档"));
}

async function loadFuturesSnapshot() {
  const version = ++futuresRequestVersion;
  if (!document.querySelector("#futures-positions tr")) {
    futuresEmptyRow(document.querySelector("#futures-positions"), 5, "正在读取...");
    futuresEmptyRow(document.querySelector("#futures-orders"), 10, "正在读取...");
    futuresEmptyRow(document.querySelector("#futures-fills"), 6, "正在读取...");
    setText("#futures-snapshot-time", "正在读取...");
  }
  try {
    const [payload, strategies] = await Promise.all([
      futuresRequest("/snapshot"),
      futuresRequest("/strategies").catch(() => null),
    ]);
    if (version !== futuresRequestVersion) return;
    if (strategies) renderFuturesStrategies(strategies.strategies || [], strategies.summary);
    renderFuturesSnapshot(payload);
    if (futuresStaticsDirty) loadFuturesStatics();
  } catch (error) {
    if (version !== futuresRequestVersion) return;
    const last = document.querySelector("#futures-snapshot-time").textContent.replace(/^读取于 /, "");
    setFuturesMessage(`读取执行快照失败：${error.message}`, "error");
    if (last && !/读取/.test(last)) setText("#futures-snapshot-time", `读取失败，显示的是 ${last} 的数据，可能已过期`);
  } finally {
    if (version === futuresRequestVersion) scheduleFuturesPoll();
  }
}

function scheduleFuturesPoll() {
  window.clearTimeout(futuresPollTimer);
  if (!futuresVisible()) return;
  futuresPollTimer = window.setTimeout(() => {
    if (futuresVisible() && !futuresBusy) loadFuturesSnapshot();
  }, 10000);
}

function renderFuturesSnapshot(payload) {
  futuresLastSnapshot = payload;
  renderFuturesStatus(payload.status);
  renderFuturesRisk(payload.risk);
  renderFuturesKpis();
  const account = payload.account || {};
  setText("#futures-balance", formatOptionalNumber(account.balance));
  setText("#futures-available", formatOptionalNumber(account.available));
  setText("#futures-margin", formatOptionalNumber(account.margin));
  const realized = document.querySelector("#futures-realized");
  realized.textContent = formatOptionalNumber(account.realized_pnl);
  if (typeof applyTone === "function") applyTone(realized, account.realized_pnl);
  setText("#futures-snapshot-time", `读取于 ${new Date().toLocaleTimeString("zh-CN")}`);
  renderFuturesPositions(payload.positions || []);
  renderFuturesOrders(payload.orders || []);
  renderFuturesFills(payload.fills || []);
}

function futuresRow(cells) {
  const row = document.createElement("tr");
  cells.forEach((value) => {
    const cell = document.createElement("td");
    if (value instanceof Node) cell.append(value);
    else cell.textContent = value;
    row.append(cell);
  });
  return row;
}

function futuresEmptyRow(body, span, text, action) {
  const row = document.createElement("tr");
  const cell = document.createElement("td");
  cell.colSpan = span;
  cell.className = "futures-empty";
  cell.textContent = text;
  if (action) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "text-button table-empty-action";
    button.textContent = action.label;
    button.addEventListener("click", action.onClick);
    cell.append(button);
  }
  row.append(cell);
  body.replaceChildren(row);
}

// ---------- 关键指标条：按当前子视图显示 6 项左右的数字，避免页面只有一张表 ----------
let futuresLastSnapshot = null;
let futuresLastSummary = null;
let futuresLastHistoryCount = null;

function kpiCell(label, value, tone) {
  const cell = document.createElement("div");
  const name = document.createElement("span");
  name.textContent = label;
  const strong = document.createElement("strong");
  strong.textContent = value;
  if (tone) strong.dataset.tone = tone;
  cell.append(name, strong);
  return cell;
}

// ---------- 快捷操作：按当前子视图给出 3-4 个最常用动作 ----------
function quickButton(label, onClick, primary = false) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = primary ? "primary-button" : "secondary-button";
  button.textContent = label;
  button.addEventListener("click", onClick);
  return button;
}

function renderFuturesQuick() {
  const strip = document.querySelector("#futures-quick");
  if (!strip) return;
  const subview = typeof tradeView !== "undefined" ? tradeView : "futures";
  const buttons = [];
  if (subview === "futures-strategy") {
    buttons.push(quickButton("新建策略", () => openFuturesStrategyForm(null), true));
    buttons.push(quickButton("立即求值规则", () => document.querySelector("#futures-strategies-run").click()));
    buttons.push(quickButton("去信号与计划 →", () => applyFuturesTab("plan")));
  } else if (subview === "futures-archive") {
    buttons.push(quickButton("查今日档案", () => {
      applyFuturesTab("archive");
      document.querySelector("#futures-history-date").value = new Date(Date.now() - new Date().getTimezoneOffset() * 60000).toISOString().slice(0, 10);
      document.querySelector("#futures-history-form").requestSubmit();
    }, true));
    buttons.push(quickButton("生成今日日报", () => { applyFuturesTab("archive"); document.querySelector("#futures-report-form").requestSubmit(); }));
    buttons.push(quickButton("记录账户快照", () => { applyFuturesTab("account"); document.querySelector("#futures-snapshot-now").click(); }));
  } else {
    buttons.push(quickButton("读取行情", () => { applyFuturesTab("trade"); document.querySelector("#futures-quote").click(); }, true));
    if (!futuresStatus?.live) buttons.push(quickButton("设置标记价", () => { applyFuturesTab("trade"); document.querySelector("#futures-mark-price").focus(); }));
    buttons.push(quickButton("对账核实", () => { applyFuturesTab("risk"); document.querySelector("#futures-reconcile").click(); }));
    buttons.push(quickButton(futuresStatus?.halted ? "恢复新增委托" : "暂停新增委托", () => {
      applyFuturesTab("risk");
      document.querySelector(futuresStatus?.halted ? "#futures-resume" : "#futures-halt").click();
    }));
  }
  strip.replaceChildren(...buttons);
}

async function loadFuturesStrategyDetail(item) {
  const section = document.querySelector("#futures-strategy-detail");
  section.classList.remove("hidden");
  setText("#futures-strategy-detail-title", `${item.name} v${item.version}`);
  setText("#futures-strategy-detail-summary", "正在读取...");
  try {
    const payload = await futuresRequest(`/strategies/${encodeURIComponent(item.id)}`);
    const strategy = payload.strategy;
    setText("#futures-strategy-detail-summary",
      `${FUTURES_STRATEGY_STATUS[strategy.status] || strategy.status} · 负责人 ${strategy.owner || "--"} · 范围 ${strategy.symbols.length ? strategy.symbols.join(", ") : "不限"} · 预算 ${formatOptionalNumber(strategy.budget_margin, 0)} · 单合约上限 ${strategy.max_position_volume} 手${strategy.description ? ` · ${strategy.description}` : ""}`);
    const versions = document.querySelector("#futures-strategy-versions");
    versions.replaceChildren(...payload.versions.map((version) => futuresListItem(
      `v${version.version} · ${new Date(version.created_at * 1000).toLocaleString("zh-CN")} · 预算 ${formatOptionalNumber(version.payload.budget_margin, 0)}${version.payload.rule ? ` · 规则 ${version.payload.rule.type} ${version.payload.rule.symbol}` : ""}${version.payload.auto_execute ? " · 自动执行" : ""}`)));
    const exposure = document.querySelector("#futures-strategy-exposure");
    const positions = Object.entries(strategy.usage?.positions || {});
    exposure.replaceChildren(...(positions.length ? positions.map(([symbol, pos]) => futuresListItem(
      `${symbol}：多 ${pos.long} / 空 ${pos.short} 手，最近成交价 ${formatOptionalNumber(pos.last_price)}`)) : [futuresListItem("暂无归属持仓")]));
    const orders = document.querySelector("#futures-strategy-orders");
    orders.replaceChildren(...(payload.orders.length ? payload.orders.slice(0, 8).map((order) => futuresListItem(
      `${new Date(order.created_at * 1000).toLocaleString("zh-CN")} ${futuresDirectionLabel(order.direction)}${FUTURES_OFFSET_LABELS[order.offset] || order.offset} ${order.symbol} ${order.volume} 手 · ${FUTURES_STATUS_LABELS[order.status] || order.status}`)) : [futuresListItem("暂无归属委托")]));
    section.scrollIntoView({ behavior: "smooth", block: "nearest" });
  } catch (error) {
    setText("#futures-strategy-detail-summary", `读取失败：${error.message}`);
  }
}

function renderFuturesKpis() {
  renderFuturesQuick();
  const strip = document.querySelector("#futures-kpis");
  if (!strip) return;
  const snap = futuresLastSnapshot || {};
  const orders = snap.orders || [];
  const fills = snap.fills || [];
  const account = snap.account || {};
  const status = futuresStatus || {};
  const subview = typeof tradeView !== "undefined" ? tradeView : "futures";
  const cells = [];
  if (subview === "futures-strategy") {
    const active = futuresStrategies.filter((s) => s.status === "ACTIVE");
    const withRule = active.filter((s) => s.rule);
    const summary = futuresLastSummary || {};
    const today = new Date().toDateString();
    cells.push(kpiCell("启用策略", `${active.length} / ${futuresStrategies.length}`));
    cells.push(kpiCell("配置规则", `${withRule.length} 个${withRule.some((s) => s.auto_execute) ? " · 含自动" : ""}`));
    cells.push(kpiCell("预算合计", formatOptionalNumber(summary.allocated_budget, 0)));
    cells.push(kpiCell("已占用 / 预占", formatOptionalNumber(summary.committed, 0)));
    cells.push(kpiCell("待处理信号", String(futuresSignals.filter((s) => s.status === "NEW").length)));
    cells.push(kpiCell("今日信号", String(futuresSignals.filter((s) => new Date(s.created_at * 1000).toDateString() === today).length)));
  } else if (subview === "futures-archive") {
    const count = (statusName) => orders.filter((o) => o.status === statusName).length;
    cells.push(kpiCell("今日委托", String(orders.length)));
    cells.push(kpiCell("全部成交", String(count("FILLED")), "ok"));
    cells.push(kpiCell("已拒绝", String(count("REJECTED")), count("REJECTED") ? "warn" : ""));
    cells.push(kpiCell("结果未知", String(count("UNKNOWN")), count("UNKNOWN") ? "bad" : ""));
    cells.push(kpiCell("今日成交手数", String(fills.reduce((sum, f) => sum + (f.volume || 0), 0))));
    cells.push(kpiCell("日终记录", futuresLastHistoryCount === null ? "--" : `${futuresLastHistoryCount} 天`));
  } else {
    const open = orders.filter((o) => ["PENDING", "SUBMITTED", "PARTIAL"].includes(o.status)).length;
    const marginRatio = account.balance ? (account.margin || 0) / account.balance : null;
    cells.push(kpiCell("通道", status.live ? "CTP 真实" : "本地模拟", status.live ? "warn" : ""));
    cells.push(kpiCell("新增委托", status.halted ? "已暂停" : "允许", status.halted ? "bad" : "ok"));
    cells.push(kpiCell("持仓合约", String((snap.positions || []).length)));
    cells.push(kpiCell("保证金占用率", marginRatio === null ? "--" : `${(marginRatio * 100).toFixed(1)}%`, marginRatio !== null && marginRatio > 0.6 ? "warn" : ""));
    cells.push(kpiCell("今日委托 / 未完成", `${orders.length} / ${open}`, open ? "warn" : ""));
    cells.push(kpiCell("今日成交", `${fills.length} 笔 · ${fills.reduce((sum, f) => sum + (f.volume || 0), 0)} 手`));
  }
  strip.replaceChildren(...cells);
}

function futuresIdCell(id) {
  const span = document.createElement("span");
  span.className = "futures-order-id";
  span.title = id;
  span.textContent = id.length > 12 ? `${id.slice(0, 10)}…` : id;
  return span;
}

function futuresDirectionLabel(direction) {
  return direction === "LONG" ? "买入" : direction === "SHORT" ? "卖出" : direction || "--";
}

function futuresStatusNode(order) {
  const status = document.createElement("span");
  status.className = "futures-order-status";
  status.dataset.status = order.status;
  status.textContent = `${FUTURES_STATUS_LABELS[order.status] || order.status}${order.reject_reason ? `：${order.reject_reason}` : ""}`;
  return status;
}

function futuresActionCell(order, { allowCancel }) {
  const wrap = document.createElement("div");
  wrap.className = "futures-row-actions";
  if (allowCancel) {
    const terminal = FUTURES_TERMINAL.has(order.status);
    const cancel = document.createElement("button");
    cancel.type = "button";
    cancel.className = "secondary-button futures-cancel";
    cancel.textContent = "撤单";
    cancel.dataset.terminal = String(terminal);
    cancel.disabled = terminal || futuresBusy;
    cancel.addEventListener("click", () => cancelFuturesOrder(order));
    wrap.append(cancel);
  }
  const detail = document.createElement("button");
  detail.type = "button";
  detail.className = "text-button futures-detail-button";
  detail.textContent = "追溯";
  detail.addEventListener("click", () => loadFuturesOrderDetail(order.order_id));
  wrap.append(detail);
  return wrap;
}

function renderFuturesPositions(positions) {
  const body = document.querySelector("#futures-positions");
  if (!positions.length) {
    futuresEmptyRow(body, 5, "暂无持仓：左侧下单成交后显示多空手数与均价。");
    return;
  }
  body.replaceChildren(...positions.map((position) => futuresRow([
    position.symbol,
    String(position.long_volume), position.long_volume ? formatOptionalNumber(position.long_cost) : "--",
    String(position.short_volume), position.short_volume ? formatOptionalNumber(position.short_cost) : "--",
  ])));
}

function futuresOrderCells(order, options) {
  const filled = `${order.filled_volume || 0}/${order.volume}${order.avg_fill_price ? ` @ ${formatOptionalNumber(order.avg_fill_price)}` : ""}`;
  return [
    futuresIdCell(String(order.order_id)), order.symbol, futuresDirectionLabel(order.direction),
    FUTURES_OFFSET_LABELS[order.offset] || order.offset, String(order.volume),
    order.price === null || order.price === undefined ? "市价" : formatOptionalNumber(order.price),
    futuresStatusNode(order), filled, futuresOwnerLabel(order), futuresActionCell(order, options),
  ];
}

function futuresOwnerLabel(order) {
  if (order.strategy_id) {
    const strategy = futuresStrategies.find((item) => item.id === order.strategy_id);
    return strategy ? `${strategy.name}` : `策略 ${order.strategy_id}`;
  }
  if ((order.note || "").startsWith("对账同步")) return "外部";
  return "手工";
}

function renderFuturesOrders(orders) {
  const body = document.querySelector("#futures-orders");
  if (!orders.length) {
    futuresEmptyRow(body, 10, "今日暂无委托；历史委托在「期货档案与设置 › 档案与报告」查询。");
    return;
  }
  const sorted = [...orders].sort((a, b) => (b.created_at || 0) - (a.created_at || 0));
  body.replaceChildren(...sorted.map((order) => futuresRow(futuresOrderCells(order, { allowCancel: true }))));
}

function renderFuturesFills(fills) {
  const body = document.querySelector("#futures-fills");
  if (!fills.length) {
    futuresEmptyRow(body, 6, "今日暂无成交。");
    return;
  }
  const sorted = [...fills].sort((a, b) => (b.at || 0) - (a.at || 0)).slice(0, 100);
  body.replaceChildren(...sorted.map((fill) => futuresRow([
    fill.at ? new Date(fill.at * 1000).toLocaleString("zh-CN") : "--", fill.symbol,
    futuresDirectionLabel(fill.direction), FUTURES_OFFSET_LABELS[fill.offset] || fill.offset,
    String(fill.volume), formatOptionalNumber(fill.price),
  ])));
}

// ---------- 风控检查结果 / 追溯 ----------
function renderFuturesRiskResult(risk, order) {
  const box = document.querySelector("#futures-risk-result");
  box.replaceChildren();
  if (!risk?.checks?.length) {
    box.classList.add("hidden");
    return;
  }
  const head = document.createElement("strong");
  head.textContent = risk.allowed ? "风控检查通过，委托已发送" : `风控拒绝：${risk.reason || "未通过"}`;
  head.dataset.allowed = String(Boolean(risk.allowed));
  box.append(head, futuresChecksList(risk.checks));
  if (order?.status === "UNKNOWN") {
    const note = document.createElement("p");
    note.textContent = "委托已发送但未收到通道回应：请先在通道侧查询，确认前不要重发。";
    box.append(note);
  }
  box.classList.remove("hidden");
}

function futuresChecksList(checks) {
  const list = document.createElement("ul");
  list.className = "futures-checks";
  checks.forEach((check) => {
    const item = document.createElement("li");
    item.dataset.passed = String(Boolean(check.passed));
    const label = document.createElement("strong");
    label.textContent = check.label;
    const text = document.createElement("span");
    text.textContent = check.message;
    item.append(label, text);
    list.append(item);
  });
  return list;
}

async function loadFuturesOrderDetail(orderId) {
  const section = document.querySelector("#futures-order-detail");
  futuresDetailOpen = true;
  applyFuturesTab("archive");
  setText("#futures-order-detail-id", orderId);
  const checks = document.querySelector("#futures-detail-checks");
  const fills = document.querySelector("#futures-detail-fills");
  const events = document.querySelector("#futures-detail-events");
  [checks, fills, events].forEach((node) => { node.replaceChildren(); });
  setText("#futures-order-detail-summary", "正在读取档案...");
  try {
    const payload = await futuresRequest(`/orders/${encodeURIComponent(orderId)}`);
    const order = payload.order;
    setText("#futures-order-detail-summary",
      `${futuresDirectionLabel(order.direction)}${FUTURES_OFFSET_LABELS[order.offset] || order.offset} ${order.symbol} ${order.volume} 手 · `
      + `${order.price === null ? "市价" : `限价 ${formatOptionalNumber(order.price)}`} · ${FUTURES_STATUS_LABELS[order.status] || order.status}`
      + `${order.reject_reason ? `：${order.reject_reason}` : ""} · ${order.gateway === "ctp" ? "CTP 通道" : "本地模拟"} · `
      + `${new Date(order.created_at * 1000).toLocaleString("zh-CN")}${order.note ? ` · 备注：${order.note}` : ""}`);
    if (order.risk_result?.checks?.length) checks.replaceChildren(...futuresChecksList(order.risk_result.checks).children);
    else checks.append(futuresListItem("该委托没有留档的风控结果（可能由通道侧同步而来）"));
    if (payload.fills.length) {
      payload.fills.forEach((fill) => checks && fills.append(futuresListItem(
        `${new Date(fill.at * 1000).toLocaleString("zh-CN")} ${futuresDirectionLabel(fill.direction)}${FUTURES_OFFSET_LABELS[fill.offset] || fill.offset} ${fill.volume} 手 @ ${formatOptionalNumber(fill.price)}`)));
    } else fills.append(futuresListItem("暂无成交"));
    if (payload.events.length) {
      [...payload.events].reverse().forEach((event) => {
        const item = futuresListItem(`${new Date(event.at * 1000).toLocaleTimeString("zh-CN")} [${FUTURES_SEVERITY_LABELS[event.severity] || event.severity}] ${event.message}`);
        item.dataset.severity = event.severity;
        events.append(item);
      });
    } else events.append(futuresListItem("暂无事件"));
    section.scrollIntoView({ behavior: "smooth", block: "nearest" });
  } catch (error) {
    setText("#futures-order-detail-summary", `读取档案失败：${error.message}`);
  }
}

function futuresListItem(text) {
  const item = document.createElement("li");
  item.textContent = text;
  return item;
}

// ---------- 档案查询 / 日报 ----------
async function loadFuturesHistory() {
  const body = document.querySelector("#futures-history");
  const date = document.querySelector("#futures-history-date").value;
  const status = document.querySelector("#futures-history-status").value;
  const params = new URLSearchParams({ limit: "200" });
  if (date) params.set("date", date);
  if (status) params.set("status", status);
  futuresEmptyRow(body, 10, "正在读取档案...");
  try {
    const payload = await futuresRequest(`/orders?${params}`);
    if (!payload.orders.length) {
      futuresEmptyRow(body, 10, "档案中没有匹配的委托");
      return;
    }
    body.replaceChildren(...payload.orders.map((order) => futuresRow(futuresOrderCells(order, { allowCancel: false }))));
  } catch (error) {
    futuresEmptyRow(body, 10, `读取档案失败：${error.message}`);
  }
}

async function loadFuturesReport() {
  const box = document.querySelector("#futures-report");
  const date = document.querySelector("#futures-report-date").value;
  box.classList.remove("hidden");
  box.replaceChildren(futuresListItem("正在生成日报..."));
  document.querySelector("#futures-report-download").disabled = true;
  try {
    const payload = await futuresRequest(`/report${date ? `?date=${encodeURIComponent(date)}` : ""}`);
    futuresReport = payload.report;
    renderFuturesReport(payload.report);
    document.querySelector("#futures-report-download").disabled = false;
  } catch (error) {
    box.replaceChildren(futuresListItem(`生成日报失败：${error.message}`));
  }
}

function renderFuturesReport(report) {
  const box = document.querySelector("#futures-report");
  box.replaceChildren();
  const grid = document.createElement("div");
  grid.className = "futures-report-grid";
  const metrics = [
    ["委托", String(report.orders_total)], ["成交", `${report.fills_total} 笔 / ${report.fill_volume} 手`],
    ["风控拒绝", String(report.risk_blocks)], ["结果未知", String(report.unknown_orders)],
    ["成交名义金额", formatOptionalNumber(report.turnover)],
    ["实现盈亏", report.realized_pnl === null ? "未留档" : formatOptionalNumber(report.realized_pnl)],
  ];
  metrics.forEach(([label, value]) => {
    const cell = document.createElement("div");
    const name = document.createElement("span");
    name.textContent = label;
    const strong = document.createElement("strong");
    strong.textContent = value;
    cell.append(name, strong);
    grid.append(cell);
  });
  box.append(grid);
  const note = document.createElement("p");
  note.className = "client-boundary";
  note.textContent = `${report.date} · ${report.gateway === "ctp" ? "CTP 真实通道" : "本地模拟执行器"} · ${report.realized_note}`;
  box.append(note);
  if (report.by_symbol.length) {
    const table = document.createElement("table");
    table.className = "data-table";
    const head = document.createElement("thead");
    head.append(futuresRow(["合约", "成交笔数", "买入手数", "卖出手数", "开仓手数", "平仓手数", "名义金额"]).cloneNode(true));
    head.querySelectorAll("td").forEach((cell) => {
      const th = document.createElement("th");
      th.textContent = cell.textContent;
      cell.replaceWith(th);
    });
    const tbody = document.createElement("tbody");
    report.by_symbol.forEach((row) => tbody.append(futuresRow([
      row.symbol, String(row.fills), String(row.buy_volume), String(row.sell_volume), String(row.open_volume),
      String(row.close_volume), formatOptionalNumber(row.notional),
    ])));
    table.append(head, tbody);
    const scroll = document.createElement("div");
    scroll.className = "table-scroll";
    scroll.append(table);
    box.append(scroll);
  }
  if (report.events.length) {
    const list = document.createElement("ul");
    list.className = "futures-report-events";
    report.events.forEach((event) => {
      const item = futuresListItem(`${new Date(event.at * 1000).toLocaleTimeString("zh-CN")} [${FUTURES_SEVERITY_LABELS[event.severity] || event.severity}] ${event.message}`);
      item.dataset.severity = event.severity;
      list.append(item);
    });
    box.append(list);
  }
}

function downloadFuturesReport() {
  if (!futuresReport) return;
  const blob = new Blob([futuresReport.markdown], { type: "text/markdown;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = `futures-report-${futuresReport.date}.md`;
  document.body.append(link);
  link.click();
  link.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}

// ---------- 限额 / 暂停 ----------
async function loadFuturesLimits() {
  const payload = await futuresRequest("/risk");
  futuresLimits = payload.risk;
  const limits = payload.risk.limits;
  document.querySelector("#limit-max-order-volume").value = limits.max_order_volume;
  document.querySelector("#limit-max-position-volume").value = limits.max_position_volume;
  document.querySelector("#limit-max-total-volume").value = limits.max_total_volume;
  document.querySelector("#limit-max-total-margin").value = limits.max_total_margin;
  document.querySelector("#limit-daily-loss").value = limits.daily_loss_limit;
  document.querySelector("#limit-rate").value = limits.max_orders_per_minute;
  document.querySelector("#limit-whitelist").value = (limits.symbol_whitelist || []).join(", ");
  document.querySelector("#limit-live-limit-only").checked = Boolean(limits.live_limit_price_only);
  return payload;
}

function toggleFuturesLimitsForm(show) {
  document.querySelector("#futures-limits-form").classList.toggle("hidden", !show);
  document.querySelector("#futures-limits-toggle").setAttribute("aria-expanded", String(show));
}

async function runFuturesAction(fn, failPrefix) {
  if (futuresBusy) return false;
  setFuturesBusy(true);
  setFuturesError("");
  try {
    await fn();
    return true;
  } catch (error) {
    setFuturesError(`${failPrefix}：${error.message}`);
    return false;
  } finally {
    setFuturesBusy(false);
    futuresStaticsDirty = true;
    loadFuturesSnapshot();
  }
}

// ---------- 低频数据：状态/令牌、信号、账户日终记录、合约规格 ----------
async function loadFuturesStatics() {
  futuresStaticsDirty = false;
  const [status, signals, history, contracts] = await Promise.allSettled([
    futuresRequest("/status"), futuresRequest("/signals?limit=100"), futuresRequest("/account-history?limit=60"),
    futuresRequest("/contracts"),
  ]);
  if (status.status === "fulfilled") {
    document.querySelector("#futures-token-wrap").classList.toggle("hidden", !status.value.operator_token_required);
    const note = document.querySelector("#futures-operator");
    if (!status.value.operator_token_required) note.textContent = "";
    else if (status.value.operator) {
      futuresRequest("/whoami").then((who) => {
        note.textContent = `操作员 ${who.operator}：${(who.roles || []).map((r) => who.role_labels?.[r]?.split("、")[0] || r).join(" / ") || "无权限"}`;
      }).catch(() => { note.textContent = `操作员 ${status.value.operator}`; });
    } else note.textContent = "未识别操作员：输入令牌后才能下单或更改授权";
    if (status.value.status?.executor === "standby") {
      setFuturesMessage("本实例未持有执行锁（另一进程正在运行执行层），只能查看，不能下单或更改授权。", "error");
    }
  }
  if (signals.status === "fulfilled") renderFuturesSignals(signals.value.signals || []);
  else futuresEmptyRow(document.querySelector("#futures-signals"), 10, `读取信号失败：${signals.reason?.message || ""}`);
  if (history.status === "fulfilled") renderFuturesAccountHistory(history.value.snapshots || []);
  else futuresEmptyRow(document.querySelector("#futures-account-history"), 8, `读取失败：${history.reason?.message || ""}`);
  if (contracts.status === "fulfilled") renderFuturesContracts(contracts.value.contracts || []);
  else futuresEmptyRow(document.querySelector("#futures-contracts"), 5, `读取失败：${contracts.reason?.message || ""}`);
}

function openFuturesRuleForm(item) {
  const rule = item.rule || {};
  document.querySelector("#rule-strategy-id").value = item.id;
  setText("#rule-title", `为「${item.name}」配置规则：规则只产出信号；自动执行只在模拟盘生效`);
  document.querySelector("#rule-type").value = rule.type || "ma_cross";
  document.querySelector("#rule-symbol").value = rule.symbol || (item.symbols[0] || "");
  document.querySelector("#rule-side").value = rule.side || "both";
  document.querySelector("#rule-lots").value = rule.lots || 1;
  document.querySelector("#rule-fast").value = rule.fast || 5;
  document.querySelector("#rule-slow").value = rule.slow || 20;
  document.querySelector("#rule-lookback").value = rule.lookback || 20;
  document.querySelector("#rule-valid").value = rule.valid_minutes || 240;
  document.querySelector("#rule-auto").checked = Boolean(item.auto_execute);
  updateFuturesRuleFields();
  document.querySelector("#futures-rule-form").classList.remove("hidden");
  document.querySelector("#futures-rule-form").scrollIntoView({ behavior: "smooth", block: "nearest" });
}

function updateFuturesRuleFields() {
  const type = document.querySelector("#rule-type").value;
  document.querySelectorAll("[data-rule-field]").forEach((node) => {
    node.classList.toggle("hidden", node.dataset.ruleField !== type);
  });
}
document.querySelector("#rule-type").addEventListener("change", updateFuturesRuleFields);
document.querySelector("#futures-rule-cancel").addEventListener("click", () => {
  document.querySelector("#futures-rule-form").classList.add("hidden");
});
document.querySelector("#futures-rule-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const id = document.querySelector("#rule-strategy-id").value;
  const type = document.querySelector("#rule-type").value;
  const body = { auto_execute: document.querySelector("#rule-auto").checked };
  if (type) {
    body.rule = {
      type, symbol: document.querySelector("#rule-symbol").value.trim(), side: document.querySelector("#rule-side").value,
      lots: Number(document.querySelector("#rule-lots").value), valid_minutes: Number(document.querySelector("#rule-valid").value),
      ...(type === "ma_cross"
        ? { fast: Number(document.querySelector("#rule-fast").value), slow: Number(document.querySelector("#rule-slow").value) }
        : { lookback: Number(document.querySelector("#rule-lookback").value) }),
    };
  }
  if (body.auto_execute && !window.confirm("开启自动执行后，模拟盘会按规则信号自动生成计划并提交通过风控的步骤。真实通道不受影响。确定？")) return;
  await runFuturesAction(async () => {
    const payload = await futuresRequest(`/strategies/${encodeURIComponent(id)}/rule`, body);
    document.querySelector("#futures-rule-form").classList.add("hidden");
    showToast(`策略「${payload.strategy.name}」规则已保存为 v${payload.strategy.version}`);
  }, "规则未保存");
});
document.querySelector("#futures-strategies-run").addEventListener("click", async () => {
  await runFuturesAction(async () => {
    const payload = await futuresRequest("/strategies/run", {});
    const run = payload.run;
    const lines = run.results.map((r) => `${r.name}：${r.signal ? `新信号${r.executed?.submitted ? `，自动提交 ${r.executed.submitted} 步` : ""}` : (r.skipped || "无变化")}（${r.points} 个价格点，${r.source === "klines" ? "K 线" : "记录价"}）`);
    setText("#futures-rule-run", run.evaluated ? `规则求值 ${new Date(run.at * 1000).toLocaleTimeString("zh-CN")}：${lines.join("；")}` : "没有启用且配置了规则的策略");
    showToast(run.signals ? `产生 ${run.signals} 条信号` : "规则无新信号");
  }, "规则求值失败");
});

const FUTURES_SIGNAL_STATUS = { NEW: "待处理", PLANNED: "已生成计划", EXECUTED: "已执行", EXPIRED: "已过期", CANCELLED: "已取消" };

function futuresSelectedSignalIds() {
  return [...document.querySelectorAll("#futures-signals input[type=checkbox]:checked")].map((box) => box.value);
}

function updateFuturesSignalButtons() {
  const selected = futuresSelectedSignalIds().length;
  document.querySelector("#futures-signals-plan").disabled = selected === 0 || futuresBusy;
  document.querySelector("#futures-signals-cancel").disabled = selected === 0 || futuresBusy;
}

function renderFuturesSignals(signals) {
  futuresSignals = signals;
  const body = document.querySelector("#futures-signals");
  const select = document.querySelector("#signal-strategy");
  const current = select.value;
  const first = select.options[0];
  select.replaceChildren(first);
  futuresStrategies.filter((item) => item.status === "ACTIVE").forEach((item) => {
    const option = document.createElement("option");
    option.value = item.id;
    option.textContent = `${item.name} v${item.version}`;
    select.append(option);
  });
  if ([...select.options].some((option) => option.value === current)) select.value = current;
  if (!signals.length) {
    futuresEmptyRow(body, 10, "暂无信号：可手动登记，或在「策略」里配置规则后点“立即求值规则”。", {
      label: "登记信号 →", onClick: () => document.querySelector("#futures-signal-new").click(),
    });
    updateFuturesSignalButtons();
    renderFuturesKpis();
    return;
  }
  body.replaceChildren(...signals.map((signal) => {
    const box = document.createElement("input");
    box.type = "checkbox";
    box.value = signal.id;
    box.disabled = signal.status !== "NEW";
    box.setAttribute("aria-label", `选择信号 ${signal.symbol}`);
    box.addEventListener("change", updateFuturesSignalButtons);
    const status = document.createElement("span");
    status.className = "futures-order-status";
    status.dataset.status = signal.status === "NEW" ? "SUBMITTED" : signal.status === "EXECUTED" ? "FILLED" : "CANCELLED";
    status.textContent = FUTURES_SIGNAL_STATUS[signal.status] || signal.status;
    const strategy = futuresStrategies.find((item) => item.id === signal.strategy_id);
    return futuresRow([
      box, new Date(signal.created_at * 1000).toLocaleString("zh-CN"), strategy ? strategy.name : (signal.strategy_id ? `策略 ${signal.strategy_id}` : "手工"),
      signal.symbol, `${signal.target_long} / ${signal.target_short}`,
      signal.price === null || signal.price === undefined ? "--" : formatOptionalNumber(signal.price), signal.reason,
      signal.data_as_of || "--", signal.valid_until ? new Date(signal.valid_until * 1000).toLocaleString("zh-CN") : "不限", status,
    ]);
  }));
  updateFuturesSignalButtons();
  renderFuturesKpis();
}

function renderFuturesAccountHistory(snapshots) {
  const body = document.querySelector("#futures-account-history");
  futuresLastHistoryCount = snapshots.length;
  renderFuturesKpis();
  if (!snapshots.length) {
    futuresEmptyRow(body, 8, "尚无日终记录；收盘后调度器会自动记录。", { label: "记录当前 →", onClick: () => document.querySelector("#futures-snapshot-now").click() });
    return;
  }
  body.replaceChildren(...snapshots.map((item) => {
    const change = document.createElement("span");
    change.textContent = item.balance_change === null || item.balance_change === undefined ? "--" : formatOptionalNumber(item.balance_change);
    if (typeof applyTone === "function" && item.balance_change !== null) applyTone(change, item.balance_change);
    return futuresRow([
      item.date, formatOptionalNumber(item.balance), change, formatOptionalNumber(item.available), formatOptionalNumber(item.margin),
      formatOptionalNumber(item.realized_pnl), String((item.positions || []).length), item.source === "scheduled" ? "调度" : "手动",
    ]);
  }));
}

function renderFuturesContracts(contracts) {
  const body = document.querySelector("#futures-contracts");
  if (!contracts.length) {
    futuresEmptyRow(body, 5, "暂无合约规格");
    return;
  }
  body.replaceChildren(...contracts.map((item) => {
    const action = document.createElement("button");
    action.type = "button";
    action.className = "text-button futures-detail-button";
    action.textContent = item.source === "覆盖" ? "删除覆盖" : "覆盖";
    action.addEventListener("click", async () => {
      if (item.source === "覆盖") {
        await runFuturesAction(async () => {
          await futuresRequest("/contracts", { key: item.key, remove: true });
          showToast(`已删除 ${item.key} 的覆盖`);
        }, "删除覆盖失败");
      } else {
        document.querySelector("#contract-key").value = item.key;
        document.querySelector("#contract-multiplier").value = item.multiplier;
        document.querySelector("#contract-margin").value = item.margin_rate;
        document.querySelector("#contract-key").focus();
      }
    });
    const source = item.source === "覆盖" && item.default_multiplier !== null
      ? `覆盖（内置 ${item.default_multiplier} / ${item.default_margin_rate}）` : item.source;
    return futuresRow([item.key, String(item.multiplier), String(item.margin_rate), source, action]);
  }));
}

document.querySelector("#futures-token").addEventListener("input", (event) => {
  try { window.sessionStorage.setItem(OPERATOR_TOKEN_KEY, event.target.value.trim()); } catch (error) { /* 无存储权限时忽略 */ }
});
document.querySelector("#futures-token").value = operatorToken();

document.querySelector("#futures-signal-new").addEventListener("click", () => {
  document.querySelector("#futures-signal-form").classList.remove("hidden");
  if (!document.querySelector("#signal-asof").value) {
    document.querySelector("#signal-asof").value = new Date().toLocaleString("zh-CN", { hour12: false });
  }
  document.querySelector("#signal-symbol").focus();
});
document.querySelector("#futures-signal-cancel").addEventListener("click", () => {
  document.querySelector("#futures-signal-form").classList.add("hidden");
});
document.querySelector("#futures-signal-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const strategyId = document.querySelector("#signal-strategy").value;
  const priceRaw = document.querySelector("#signal-price").value;
  const signal = {
    symbol: document.querySelector("#signal-symbol").value.trim(),
    target_long: Number(document.querySelector("#signal-long").value),
    target_short: Number(document.querySelector("#signal-short").value),
    reason: document.querySelector("#signal-reason").value.trim(),
    data_as_of: document.querySelector("#signal-asof").value.trim(),
    valid_seconds: Number(document.querySelector("#signal-valid").value || 240) * 60,
    ...(priceRaw ? { price: Number(priceRaw) } : {}),
    ...(strategyId ? { strategy_id: strategyId } : {}),
  };
  await runFuturesAction(async () => {
    await futuresRequest("/signals", { signals: [signal], source: "manual" });
    document.querySelector("#futures-signal-form").classList.add("hidden");
    showToast("信号已登记");
  }, "信号未登记");
});
document.querySelector("#futures-signals-plan").addEventListener("click", async () => {
  const ids = futuresSelectedSignalIds();
  if (!ids.length) return;
  await runFuturesAction(async () => {
    const payload = await futuresRequest("/signals/plan", { ids });
    renderFuturesPlan(payload.plan);
    const strategyId = payload.plan.steps[0]?.strategy_id || "";
    const select = document.querySelector("#futures-plan-strategy");
    if ([...select.options].some((option) => option.value === strategyId)) select.value = strategyId;
    document.querySelector("#futures-plan-targets").value = payload.plan.steps.map((step) => `${step.symbol} ${step.target_long} ${step.target_short}${step.price ? ` ${step.price}` : ""}`).join("\n");
    setFuturesMessage(`已按 ${ids.length} 条信号生成调仓计划 ${payload.plan.steps.length} 步，核对预检后点“提交通过的步骤”。`, "ok");
    document.querySelector("#futures-plan-steps").scrollIntoView({ behavior: "smooth", block: "nearest" });
  }, "按信号生成计划失败");
});
document.querySelector("#futures-signals-cancel").addEventListener("click", async () => {
  const ids = futuresSelectedSignalIds();
  if (!ids.length) return;
  await runFuturesAction(async () => {
    await futuresRequest("/signals/status", { ids, status: "CANCELLED" });
    showToast(`已取消 ${ids.length} 条信号`);
  }, "取消信号失败");
});
document.querySelector("#futures-snapshot-now").addEventListener("click", async () => {
  await runFuturesAction(async () => {
    await futuresRequest("/account-snapshot", {});
    showToast("已记录账户快照");
  }, "记录失败");
});
document.querySelector("#futures-contract-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  await runFuturesAction(async () => {
    await futuresRequest("/contracts", {
      key: document.querySelector("#contract-key").value.trim(),
      multiplier: Number(document.querySelector("#contract-multiplier").value),
      margin_rate: Number(document.querySelector("#contract-margin").value),
    });
    document.querySelector("#futures-contract-form").reset();
    showToast("合约规格覆盖已保存");
  }, "覆盖未保存");
});

function selectFuturesDirection(direction) {
  futuresDirection = direction === "SHORT" ? "SHORT" : "LONG";
  document.querySelectorAll("[data-futures-direction]").forEach((tab) => {
    const selected = tab.dataset.futuresDirection === futuresDirection;
    tab.setAttribute("aria-selected", String(selected));
    tab.tabIndex = selected ? 0 : -1;
    if (selected) document.querySelector("#futures-form").setAttribute("aria-labelledby", tab.id);
  });
  setFuturesError("");
}

async function cancelFuturesOrder(order) {
  const summary = `${futuresDirectionLabel(order.direction)}${FUTURES_OFFSET_LABELS[order.offset] || order.offset} ${order.symbol} ${order.volume} 手`;
  if (futuresStatus?.live && !window.confirm(`向 CTP 通道发送撤单：${summary}。确定？`)) return;
  await runFuturesAction(async () => {
    const payload = await futuresRequest("/cancel", { order_id: order.order_id });
    setFuturesMessage(`已请求撤单：${summary} · ${FUTURES_STATUS_LABELS[payload.order.status] || payload.order.status}`, "ok");
    showToast("撤单请求已提交");
  }, "撤单失败");
}

document.querySelectorAll("[data-futures-direction]").forEach((tab) => {
  tab.addEventListener("click", () => selectFuturesDirection(tab.dataset.futuresDirection));
  tab.addEventListener("keydown", (event) => {
    if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
    event.preventDefault();
    const next = event.key === "Home" ? "LONG" : event.key === "End" ? "SHORT" : futuresDirection === "LONG" ? "SHORT" : "LONG";
    selectFuturesDirection(next);
    document.querySelector(next === "LONG" ? "#futures-long" : "#futures-short").focus();
  });
});

document.querySelector("#futures-form").addEventListener("input", () => setFuturesError(""));

document.querySelector("#futures-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const symbol = document.querySelector("#futures-symbol").value.trim();
  const offset = document.querySelector("#futures-offset").value;
  const volume = Number(document.querySelector("#futures-volume").value);
  const priceRaw = document.querySelector("#futures-price").value.trim();
  const note = document.querySelector("#futures-note").value.trim();
  if (!symbol) {
    setFuturesError("请填写合约代码。");
    return;
  }
  if (!Number.isInteger(volume) || volume <= 0) {
    setFuturesError("手数必须是正整数。");
    return;
  }
  const price = priceRaw === "" ? null : Number(priceRaw);
  if (price !== null && !(price > 0)) {
    setFuturesError("限价必须大于 0，留空表示市价。");
    return;
  }
  const summary = `${futuresDirectionLabel(futuresDirection)}${FUTURES_OFFSET_LABELS[offset]} ${symbol} ${volume} 手 · ${price === null ? "市价" : `限价 ${price}`}`;
  if (futuresStatus?.live && !window.confirm(`即将通过 CTP 通道发送真实委托：\n${summary}\n确定发送？`)) return;
  const clientOrderId = typeof createClientRequestId === "function" ? createClientRequestId() : `${Date.now()}-${Math.random().toString(16).slice(2)}`;
  const ok = await runFuturesAction(async () => {
    const strategyId = document.querySelector("#futures-strategy").value;
    const payload = await futuresRequest("/order", {
      symbol, direction: futuresDirection, offset, volume, price, note, client_order_id: clientOrderId,
      ...(strategyId ? { strategy_id: strategyId } : {}),
    });
    const order = payload.order;
    const label = FUTURES_STATUS_LABELS[order.status] || order.status;
    const detail = order.reject_reason ? `：${order.reject_reason}` : "";
    setFuturesMessage(`${summary} · ${label}${detail}`, order.status === "REJECTED" ? "error" : "ok");
    renderFuturesRiskResult(payload.risk, order);
    showToast(`委托${label}`);
  }, "委托未提交");
  if (ok) document.querySelector("#futures-volume").value = "";
});

document.querySelector("#futures-mark-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const symbol = (document.querySelector("#futures-mark-symbol").value.trim() || document.querySelector("#futures-symbol").value.trim());
  const price = Number(document.querySelector("#futures-mark-price").value);
  if (!symbol || !(price > 0)) {
    setFuturesError("更新标记价需要合约代码和大于 0 的价格。");
    return;
  }
  await runFuturesAction(async () => {
    const payload = await futuresRequest("/mark", { symbol, price });
    setFuturesMessage(`标记价已更新：${symbol} @ ${formatOptionalNumber(payload.mark)}，重新撮合成交 ${payload.matched} 笔`, "ok");
  }, "标记价未更新");
});

document.querySelector("#futures-connect-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const baseUrl = document.querySelector("#futures-gateway-url").value.trim() || "http://127.0.0.1:8765";
  if (futuresRisk?.limits_defaults) {
    setFuturesError("实盘前必须先保存风控限额：默认值未经你确认，不能作为实盘限额。");
    return;
  }
  if (!window.confirm(`实盘发布确认：\n通道 ${baseUrl}\n限额版本 v${futuresRisk?.limits_revision ?? "?"}\n连接后将形成发布记录，之后的委托会发送到真实通道并逐笔确认。确定？`)) return;
  await runFuturesAction(async () => {
    const payload = await futuresRequest("/connect", { base_url: baseUrl, confirm: true });
    renderFuturesStatus(payload.status);
    renderFuturesReconcile(payload.reconcile);
    setFuturesMessage("已切换到 CTP 期货通道并完成对账：之后的委托会发送到真实通道，每笔都需在弹窗中确认。", "ok");
    showToast("已连接 CTP 网关");
  }, "未切换到 CTP 通道");
});

document.querySelector("#futures-disconnect").addEventListener("click", async () => {
  await runFuturesAction(async () => {
    const payload = await futuresRequest("/disconnect", {});
    renderFuturesStatus(payload.status);
    setFuturesMessage("已回到本地模拟执行器，不再发送真实委托。", "");
  }, "未切换回模拟");
});

document.querySelector("#futures-refresh").addEventListener("click", () => loadFuturesSnapshot());

// ---------- 对账核实 ----------
function renderFuturesReconcile(result) {
  const box = document.querySelector("#futures-reconcile-result");
  box.replaceChildren();
  if (!result) {
    box.classList.add("hidden");
    return;
  }
  const head = document.createElement("strong");
  head.dataset.allowed = String(Boolean(result.ok));
  head.textContent = result.error ? `对账未完成：${result.error}` : result.summary;
  box.append(head);
  applyFuturesTab("risk");
  const list = document.createElement("ul");
  list.className = "futures-detail-list";
  (result.resolved || []).forEach((item) => list.append(futuresListItem(
    `已核实 ${item.order_id}（${item.symbol}）：${FUTURES_STATUS_LABELS[item.from] || item.from} → ${FUTURES_STATUS_LABELS[item.to] || item.to}`)));
  (result.unverified || []).forEach((item) => {
    const li = futuresListItem(`未核实 ${item.order_id}（${item.symbol}）：结果未知，请到通道侧查询后再决定是否重发`);
    li.dataset.severity = "critical";
    list.append(li);
  });
  (result.external || []).forEach((item) => {
    const li = futuresListItem(`外部委托 ${item.order_id}（${item.symbol} ${item.volume} 手，${FUTURES_STATUS_LABELS[item.status] || item.status}）：本系统未记录，已登记但不归属策略`);
    li.dataset.severity = "warning";
    list.append(li);
  });
  (result.position_differences || []).forEach((item) => {
    const li = futuresListItem(`持仓差异 ${item.symbol}：档案多 ${item.archive_long} / 空 ${item.archive_short}，通道多 ${item.gateway_long} / 空 ${item.gateway_short}`);
    li.dataset.severity = "warning";
    list.append(li);
  });
  (result.stale_open_orders || []).forEach((item) => list.append(futuresListItem(
    `历史未完成委托 ${item.order_id}（${item.symbol}）柜台今日无记录，请人工确认后处理`)));
  if (result.auto_halted) {
    const li = futuresListItem("已自动暂停新增委托，核实完成后请手动恢复。");
    li.dataset.severity = "critical";
    list.append(li);
  }
  if (list.children.length) box.append(list);
  box.classList.remove("hidden");
}

document.querySelector("#futures-cancel-all").addEventListener("click", async () => {
  const open = [...document.querySelectorAll("#futures-orders .futures-cancel")].filter((b) => b.dataset.terminal !== "true").length;
  if (!open) {
    setFuturesMessage("当前没有可撤销的挂单。", "");
    return;
  }
  if (!window.confirm(`将撤销当前通道全部 ${open} 笔未完成委托${futuresStatus?.live ? "（真实通道）" : ""}。确定？`)) return;
  await runFuturesAction(async () => {
    const payload = await futuresRequest("/cancel-all", {});
    setFuturesMessage(`已发出撤单 ${payload.succeeded}/${payload.requested} 笔${payload.requested > payload.succeeded ? "，失败的请到委托表逐笔处理" : ""}`,
      payload.requested === payload.succeeded ? "ok" : "error");
    showToast("撤销全部挂单已提交");
  }, "撤销全部挂单失败");
});

document.querySelector("#futures-flatten").addEventListener("click", async () => {
  const rows = [...document.querySelectorAll("#futures-positions tr")].map((row) => [...row.children].map((cell) => cell.textContent));
  const held = rows.filter((cells) => cells.length === 5);
  if (!held.length) {
    setFuturesMessage("当前没有持仓，无需平仓。", "");
    return;
  }
  document.querySelector("#futures-plan-targets").value = held.map((cells) => `${cells[0]} 0 0`).join("\n");
  document.querySelector("#futures-plan-strategy").value = "";
  setFuturesMessage("已按全部持仓生成“目标为零”的调仓计划草稿，核对预检结果后点“提交通过的步骤”；停牌或无标记价的合约可能无法成交。", "");
  applyFuturesTab("plan");
  document.querySelector("#futures-plan-form").requestSubmit();
});

document.querySelector("#futures-quote").addEventListener("click", async () => {
  const symbol = document.querySelector("#futures-symbol").value.trim();
  if (!symbol) {
    setFuturesError("请先填写合约代码。");
    return;
  }
  const line = document.querySelector("#futures-quote-line");
  line.textContent = "正在读取行情...";
  try {
    const payload = await futuresRequest(`/quote?symbol=${encodeURIComponent(symbol)}`);
    const quote = payload.quote;
    if (quote.last_price === null || quote.last_price === undefined) {
      line.textContent = quote.note || `${symbol} 暂无行情`;
      return;
    }
    line.textContent = quote.source === "ctp"
      ? `${symbol} 最新 ${formatOptionalNumber(quote.last_price)} · 买一 ${formatOptionalNumber(quote.bid)} / 卖一 ${formatOptionalNumber(quote.ask)} · 涨停 ${formatOptionalNumber(quote.upper_limit)} / 跌停 ${formatOptionalNumber(quote.lower_limit)} · ${quote.datetime || ""}`
      : `${symbol} 当前标记价 ${formatOptionalNumber(quote.last_price)}（模拟执行器无行情源）`;
    if (!document.querySelector("#futures-price").value) document.querySelector("#futures-price").value = quote.last_price;
  } catch (error) {
    line.textContent = `读取行情失败：${error.message}`;
  }
});

document.querySelector("#futures-reconcile").addEventListener("click", async () => {
  await runFuturesAction(async () => {
    const payload = await futuresRequest("/reconcile", {});
    renderFuturesReconcile(payload.reconcile);
    showToast(payload.reconcile.ok ? "对账完成，无未核实委托" : "对账发现未核实委托");
  }, "对账失败");
});

document.querySelector("#futures-limits-toggle").addEventListener("click", async () => {
  const form = document.querySelector("#futures-limits-form");
  if (!form.classList.contains("hidden")) {
    toggleFuturesLimitsForm(false);
    return;
  }
  try {
    await loadFuturesLimits();
    toggleFuturesLimitsForm(true);
  } catch (error) {
    setFuturesError(`读取限额失败：${error.message}`);
  }
});
document.querySelector("#futures-limits-cancel").addEventListener("click", () => toggleFuturesLimitsForm(false));

document.querySelector("#futures-limits-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const whitelist = document.querySelector("#limit-whitelist").value.split(/[,，\s]+/).map((item) => item.trim()).filter(Boolean);
  const limits = {
    max_order_volume: Number(document.querySelector("#limit-max-order-volume").value),
    max_position_volume: Number(document.querySelector("#limit-max-position-volume").value),
    max_total_volume: Number(document.querySelector("#limit-max-total-volume").value),
    max_total_margin: Number(document.querySelector("#limit-max-total-margin").value),
    daily_loss_limit: Number(document.querySelector("#limit-daily-loss").value),
    max_orders_per_minute: Number(document.querySelector("#limit-rate").value),
    symbol_whitelist: whitelist,
    live_limit_price_only: document.querySelector("#limit-live-limit-only").checked,
  };
  await runFuturesAction(async () => {
    const payload = await futuresRequest("/risk", { limits, expected_revision: futuresLimits?.revision ?? 0 });
    futuresLimits = payload.risk;
    toggleFuturesLimitsForm(false);
    setFuturesMessage(`风控限额已保存（v${payload.risk.revision}）`, "ok");
    showToast("限额已保存");
  }, "限额未保存");
});

document.querySelector("#futures-halt").addEventListener("click", () => {
  document.querySelector("#futures-halt-form").classList.remove("hidden");
  document.querySelector("#futures-halt-reason").focus();
});
document.querySelector("#futures-halt-cancel").addEventListener("click", () => {
  document.querySelector("#futures-halt-form").classList.add("hidden");
});
document.querySelector("#futures-halt-confirm").addEventListener("click", async () => {
  const reason = document.querySelector("#futures-halt-reason").value.trim();
  if (!reason) {
    setFuturesError("暂停新增委托需要填写原因。");
    return;
  }
  await runFuturesAction(async () => {
    await futuresRequest("/halt", { halted: true, reason });
    document.querySelector("#futures-halt-form").classList.add("hidden");
    document.querySelector("#futures-halt-reason").value = "";
    setFuturesMessage(`已暂停新增委托：${reason}。平仓仍允许；恢复需再次操作。`, "error");
    showToast("已暂停新增委托");
  }, "暂停失败");
});
document.querySelector("#futures-resume").addEventListener("click", async () => {
  if (!window.confirm("恢复新增委托前请确认触发暂停的原因已处理。确定恢复？")) return;
  await runFuturesAction(async () => {
    await futuresRequest("/halt", { halted: false, reason: "人工确认恢复" });
    setFuturesMessage("已恢复新增委托。", "ok");
    showToast("已恢复新增委托");
  }, "恢复失败");
});

document.querySelector("#futures-history-form").addEventListener("submit", (event) => {
  event.preventDefault();
  loadFuturesHistory();
});
document.querySelector("#futures-report-form").addEventListener("submit", (event) => {
  event.preventDefault();
  loadFuturesReport();
});
document.querySelector("#futures-report-download").addEventListener("click", downloadFuturesReport);
document.querySelector("#futures-order-detail-close").addEventListener("click", () => {
  futuresDetailOpen = false;
  applyFuturesTab(futuresTab);
});

// ---------- 调仓计划 ----------
function parseFuturesTargets(text) {
  const targets = [];
  text.split(/\n+/).map((line) => line.trim()).filter(Boolean).forEach((line, index) => {
    const parts = line.split(/[\s,，]+/).filter(Boolean);
    if (parts.length < 3) throw new Error(`第 ${index + 1} 行需要“合约 多头手数 空头手数 [限价]”`);
    const [symbol, longText, shortText, priceText] = parts;
    const long = Number(longText);
    const short = Number(shortText);
    if (!Number.isInteger(long) || !Number.isInteger(short) || long < 0 || short < 0) {
      throw new Error(`第 ${index + 1} 行手数必须是非负整数`);
    }
    const target = { symbol, long, short };
    if (priceText !== undefined) {
      const price = Number(priceText);
      if (!(price > 0)) throw new Error(`第 ${index + 1} 行限价必须大于 0`);
      target.price = price;
    }
    targets.push(target);
  });
  if (!targets.length) throw new Error("请至少填写一行目标持仓。");
  return targets;
}

function renderFuturesPlan(plan) {
  futuresPlan = plan;
  const body = document.querySelector("#futures-plan-steps");
  const submit = document.querySelector("#futures-plan-submit");
  if (!plan || !plan.steps.length) {
    futuresEmptyRow(body, 8, plan ? "目标与当前持仓一致，无需调仓" : "尚未生成计划");
    submit.disabled = true;
    setText("#futures-plan-note", plan ? plan.note : "");
    return;
  }
  body.replaceChildren(...plan.steps.map((step) => {
    const risk = document.createElement("span");
    risk.className = "futures-plan-risk";
    risk.dataset.allowed = String(Boolean(step.risk.allowed));
    risk.textContent = step.risk.allowed ? "通过" : `未通过：${step.risk.reason}`;
    risk.title = step.risk.checks.map((check) => `${check.label}：${check.message}`).join("\n");
    return futuresRow([
      String(step.step), step.symbol, `${step.current_long} / ${step.current_short}`, `${step.target_long} / ${step.target_short}`,
      `${futuresDirectionLabel(step.direction)}${FUTURES_OFFSET_LABELS[step.offset]}`, String(step.volume),
      step.price === null || step.price === undefined ? "市价" : formatOptionalNumber(step.price), risk,
    ]);
  }));
  const allowed = plan.steps.filter((step) => step.risk.allowed).length;
  submit.disabled = allowed === 0;
  setText("#futures-plan-note", `${plan.steps.length} 步，预检通过 ${allowed} 步、未通过 ${plan.blocked} 步。${plan.note}`);
}

document.querySelector("#futures-plan-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  let targets;
  try {
    targets = parseFuturesTargets(document.querySelector("#futures-plan-targets").value);
  } catch (error) {
    setFuturesError(error.message);
    return;
  }
  await runFuturesAction(async () => {
    const strategyId = document.querySelector("#futures-plan-strategy").value;
    const payload = await futuresRequest("/plan", { targets, ...(strategyId ? { strategy_id: strategyId } : {}) });
    renderFuturesPlan(payload.plan);
  }, "生成计划失败");
});

document.querySelector("#futures-plan-submit").addEventListener("click", async () => {
  if (!futuresPlan) return;
  const steps = futuresPlan.steps.filter((step) => step.risk.allowed);
  if (!steps.length) return;
  const summary = steps.map((step) => `${step.step}. ${futuresDirectionLabel(step.direction)}${FUTURES_OFFSET_LABELS[step.offset]} ${step.symbol} ${step.volume} 手`).join("\n");
  const live = Boolean(futuresStatus?.live);
  if (!window.confirm(`${live ? "将通过 CTP 通道逐笔发送真实委托" : "将逐笔提交模拟委托"}：\n${summary}\n确定？`)) return;
  const results = [];
  await runFuturesAction(async () => {
    for (const step of steps) {
      const clientOrderId = typeof createClientRequestId === "function" ? createClientRequestId() : `${Date.now()}-${step.step}`;
      try {
        const payload = await futuresRequest("/order", {
          symbol: step.symbol, direction: step.direction, offset: step.offset, volume: step.volume,
          price: step.price ?? null, note: `调仓计划第 ${step.step} 步`, client_order_id: clientOrderId,
          ...(step.strategy_id ? { strategy_id: step.strategy_id } : {}),
        });
        results.push(`${step.step}. ${FUTURES_STATUS_LABELS[payload.order.status] || payload.order.status}${payload.order.reject_reason ? `：${payload.order.reject_reason}` : ""}`);
        if (payload.order.status === "REJECTED" || payload.order.status === "UNKNOWN") break;  // 不在异常后继续加风险
      } catch (error) {
        results.push(`${step.step}. 失败：${error.message}`);
        break;
      }
    }
    const allOk = results.length === steps.length && results.every((item) => /全部成交|已报|部分成交/.test(item));
    if (allOk && futuresPlan?.signal_ids?.length) {
      await futuresRequest("/signals/status", { ids: futuresPlan.signal_ids, status: "EXECUTED" }).catch(() => null);
    }
    setFuturesMessage(`调仓计划提交结果：${results.join("；")}${results.length < steps.length ? "；其余步骤已停止，请核对后重新生成计划" : ""}`,
      allOk ? "ok" : "error");
    renderFuturesPlan(null);
    document.querySelector("#futures-plan-steps").replaceChildren();
    futuresEmptyRow(document.querySelector("#futures-plan-steps"), 8, "计划已提交，请重新生成以查看剩余差额");
  }, "调仓提交中断");
});

// ---------- 策略与预算 ----------
const FUTURES_STRATEGY_STATUS = { DRAFT: "草稿", ACTIVE: "启用", PAUSED: "暂停", ARCHIVED: "归档" };

function renderFuturesBudgetSummary(summary) {
  const node = document.querySelector("#futures-budget-summary");
  if (!summary) {
    node.textContent = "";
    return;
  }
  const available = summary.account_available === null ? "--" : formatOptionalNumber(summary.account_available, 0);
  node.textContent = `启用策略 ${summary.active_count} 个，预算合计 ${formatOptionalNumber(summary.allocated_budget, 0)}，`
    + `已占用/预占 ${formatOptionalNumber(summary.committed, 0)}；账户可用 ${available}，占用保证金 ${formatOptionalNumber(summary.account_margin, 0)}`
    + `（其中手工/外部约 ${formatOptionalNumber(Math.max(summary.manual_margin || 0, 0), 0)}）`
    + (summary.over_allocated ? "。预算合计超过账户权益，计划额度不代表实际可用资金。" : "。");
  node.dataset.tone = summary.over_allocated ? "error" : "";
}

function renderFuturesStrategies(strategies, summary) {
  futuresStrategies = strategies;
  futuresLastSummary = summary || null;
  renderFuturesBudgetSummary(summary);
  renderFuturesKpis();
  const body = document.querySelector("#futures-strategies");
  const selects = [document.querySelector("#futures-strategy"), document.querySelector("#futures-plan-strategy")];
  selects.forEach((select) => {
    const current = select.value;
    const first = select.options[0];
    select.replaceChildren(first);
    strategies.filter((item) => item.status === "ACTIVE").forEach((item) => {
      const option = document.createElement("option");
      option.value = item.id;
      option.textContent = `${item.name} v${item.version}（剩余预算 ${formatOptionalNumber(item.usage.budget_left, 0)}）`;
      select.append(option);
    });
    if ([...select.options].some((option) => option.value === current)) select.value = current;
  });
  if (!strategies.length) {
    futuresEmptyRow(body, 11, "尚未登记策略；未归属策略的委托按手工委托记录。", { label: "新建策略 →", onClick: () => openFuturesStrategyForm(null) });
    return;
  }
  body.replaceChildren(...strategies.map((item) => {
    const status = document.createElement("span");
    status.className = "futures-order-status";
    status.dataset.status = item.status === "ACTIVE" ? "FILLED" : item.status === "PAUSED" ? "SUBMITTED" : "CANCELLED";
    status.textContent = FUTURES_STRATEGY_STATUS[item.status] || item.status;
    const actions = document.createElement("div");
    actions.className = "futures-row-actions";
    const edit = document.createElement("button");
    edit.type = "button";
    edit.className = "text-button futures-detail-button";
    edit.textContent = "编辑";
    edit.addEventListener("click", () => openFuturesStrategyForm(item));
    actions.append(edit);
    const transitions = { DRAFT: ["ACTIVE", "ARCHIVED"], ACTIVE: ["PAUSED", "ARCHIVED"], PAUSED: ["ACTIVE", "ARCHIVED"], ARCHIVED: [] };
    (transitions[item.status] || []).forEach((next) => {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "secondary-button futures-cancel";
      button.textContent = FUTURES_STRATEGY_STATUS[next];
      button.addEventListener("click", () => changeFuturesStrategyStatus(item, next));
      actions.append(button);
    });
    const ruleButton = document.createElement("button");
    ruleButton.type = "button";
    ruleButton.className = "text-button futures-detail-button";
    ruleButton.textContent = "规则";
    ruleButton.addEventListener("click", () => openFuturesRuleForm(item));
    actions.append(ruleButton);
    const ruleText = item.rule
      ? `${item.rule.type === "ma_cross" ? `MA${item.rule.fast}/${item.rule.slow}` : `突破${item.rule.lookback}`} ${item.rule.symbol} ${item.rule.lots} 手${item.auto_execute ? " · 自动" : ""}`
      : "无";
    const nameButton = document.createElement("button");
    nameButton.type = "button";
    nameButton.className = "text-button futures-detail-button futures-strategy-name";
    nameButton.textContent = item.name;
    nameButton.title = "查看版本历史、归属持仓与最近委托";
    nameButton.addEventListener("click", () => loadFuturesStrategyDetail(item));
    return futuresRow([
      nameButton, item.owner || "--", status, `v${item.version}`, item.symbols.length ? item.symbols.join(", ") : "不限", ruleText,
      formatOptionalNumber(item.budget_margin, 0),
      `${formatOptionalNumber(item.usage.margin_used, 0)} / ${formatOptionalNumber(item.usage.margin_reserved, 0)}`,
      formatOptionalNumber(item.usage.budget_left, 0), String(item.usage.held_lots), actions,
    ]);
  }));
}

function openFuturesStrategyForm(item) {
  document.querySelector("#strategy-id").value = item?.id || "";
  document.querySelector("#strategy-name").value = item?.name || "";
  document.querySelector("#strategy-owner").value = item?.owner || "";
  document.querySelector("#strategy-symbols").value = (item?.symbols || []).join(", ");
  document.querySelector("#strategy-budget").value = item?.budget_margin ?? "";
  document.querySelector("#strategy-max-position").value = item?.max_position_volume ?? "";
  document.querySelector("#strategy-description").value = item?.description || "";
  document.querySelector("#futures-strategy-form").classList.remove("hidden");
  document.querySelector("#strategy-name").focus();
}

async function changeFuturesStrategyStatus(item, next) {
  if (next === "ACTIVE" && !window.confirm(`启用策略「${item.name}」v${item.version}：之后归属该策略的委托将受其预算与范围约束，并可以实际发送。确定？`)) return;
  await runFuturesAction(async () => {
    await futuresRequest(`/strategies/${encodeURIComponent(item.id)}/status`, { status: next });
    showToast(`策略已${FUTURES_STRATEGY_STATUS[next]}`);
  }, "状态未更新");
}

document.querySelector("#futures-strategy-new").addEventListener("click", () => openFuturesStrategyForm(null));
document.querySelector("#futures-strategy-detail-close").addEventListener("click", () => {
  document.querySelector("#futures-strategy-detail").classList.add("hidden");
});
document.querySelector("#futures-strategy-cancel").addEventListener("click", () => {
  document.querySelector("#futures-strategy-form").classList.add("hidden");
});
document.querySelector("#futures-strategy-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const id = document.querySelector("#strategy-id").value;
  const body = {
    name: document.querySelector("#strategy-name").value.trim(),
    owner: document.querySelector("#strategy-owner").value.trim(),
    description: document.querySelector("#strategy-description").value.trim(),
    symbols: document.querySelector("#strategy-symbols").value.split(/[,，\s]+/).map((s) => s.trim()).filter(Boolean),
    budget_margin: Number(document.querySelector("#strategy-budget").value),
    max_position_volume: Number(document.querySelector("#strategy-max-position").value),
  };
  await runFuturesAction(async () => {
    const payload = await futuresRequest(id ? `/strategies/${encodeURIComponent(id)}` : "/strategies", body);
    document.querySelector("#futures-strategy-form").classList.add("hidden");
    showToast(`策略「${payload.strategy.name}」已保存为 v${payload.strategy.version}`);
  }, "策略未保存");
});

(() => {
  const today = new Date();
  const local = new Date(today.getTime() - today.getTimezoneOffset() * 60000).toISOString().slice(0, 10);
  document.querySelector("#futures-report-date").value = local;
})();
renderFuturesStatus(null);
applyFuturesTab("trade");
