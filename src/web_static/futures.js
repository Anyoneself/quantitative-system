// 期货交易视图（买入卖出页内的独立子视图）：本地模拟执行器与 CTP 网关的通道切换、下单、撤单、
// 模拟标记价，以及账户 / 持仓 / 委托 / 成交快照。只调用 /api/execution/*，不经过同花顺桥。
// 依赖 app.js 的 requestJson / setText / formatOptionalNumber / showToast / currentPage，sidebar.js 的 tradeView。
const FUTURES_API = "/api/execution";
const FUTURES_STATUS_LABELS = {
  PENDING: "待报", SUBMITTED: "已报", PARTIAL: "部分成交", FILLED: "全部成交", CANCELLED: "已撤单", REJECTED: "已拒绝",
};
const FUTURES_OFFSET_LABELS = { OPEN: "开仓", CLOSE: "平仓", CLOSETODAY: "平今" };
const FUTURES_TERMINAL = new Set(["FILLED", "CANCELLED", "REJECTED"]);
let futuresDirection = "LONG";
let futuresBusy = false;
let futuresStatus = null;
let futuresRequestVersion = 0;
let futuresPollTimer = null;

function futuresVisible() {
  return currentPage === "trade" && typeof tradeView !== "undefined" && tradeView === "futures";
}

async function futuresRequest(path, body) {
  const options = body === undefined
    ? { cache: "no-store" }
    : { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) };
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
  ["#futures-submit", "#futures-mark-submit", "#futures-refresh"].forEach((selector) => {
    document.querySelector(selector).disabled = busy;
  });
  document.querySelectorAll(".futures-cancel").forEach((button) => {
    button.disabled = busy || button.dataset.terminal === "true";
  });
}

function renderFuturesStatus(status) {
  futuresStatus = status || null;
  const live = Boolean(status?.live);
  document.querySelector("#futures-channel-dot").dataset.live = String(live);
  setText("#futures-channel-name", live ? "CTP 期货通道" : "本地模拟执行器");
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
}

async function loadFuturesSnapshot() {
  const version = ++futuresRequestVersion;
  try {
    const payload = await futuresRequest("/snapshot");
    if (version !== futuresRequestVersion) return;
    renderFuturesSnapshot(payload);
  } catch (error) {
    if (version !== futuresRequestVersion) return;
    setFuturesMessage(`读取执行快照失败：${error.message}`, "error");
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
  renderFuturesStatus(payload.status);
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

function futuresEmptyRow(body, span, text) {
  const row = document.createElement("tr");
  const cell = document.createElement("td");
  cell.colSpan = span;
  cell.className = "futures-empty";
  cell.textContent = text;
  row.append(cell);
  body.replaceChildren(row);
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

function renderFuturesPositions(positions) {
  const body = document.querySelector("#futures-positions");
  if (!positions.length) {
    futuresEmptyRow(body, 5, "暂无持仓");
    return;
  }
  body.replaceChildren(...positions.map((position) => futuresRow([
    position.symbol,
    String(position.long_volume), position.long_volume ? formatOptionalNumber(position.long_cost) : "--",
    String(position.short_volume), position.short_volume ? formatOptionalNumber(position.short_cost) : "--",
  ])));
}

function renderFuturesOrders(orders) {
  const body = document.querySelector("#futures-orders");
  if (!orders.length) {
    futuresEmptyRow(body, 9, "暂无委托");
    return;
  }
  const sorted = [...orders].sort((a, b) => (b.created_at || 0) - (a.created_at || 0));
  body.replaceChildren(...sorted.map((order) => {
    const status = document.createElement("span");
    status.className = "futures-order-status";
    status.dataset.status = order.status;
    status.textContent = `${FUTURES_STATUS_LABELS[order.status] || order.status}${order.reject_reason ? `：${order.reject_reason}` : ""}`;
    const terminal = FUTURES_TERMINAL.has(order.status);
    const action = document.createElement("button");
    action.type = "button";
    action.className = "secondary-button futures-cancel";
    action.textContent = "撤单";
    action.dataset.terminal = String(terminal);
    action.disabled = terminal || futuresBusy;
    action.addEventListener("click", () => cancelFuturesOrder(order));
    const filled = `${order.filled_volume || 0}/${order.volume}${order.avg_fill_price ? ` @ ${formatOptionalNumber(order.avg_fill_price)}` : ""}`;
    return futuresRow([
      futuresIdCell(String(order.order_id)), order.symbol, futuresDirectionLabel(order.direction),
      FUTURES_OFFSET_LABELS[order.offset] || order.offset, String(order.volume),
      order.price === null || order.price === undefined ? "市价" : formatOptionalNumber(order.price),
      status, filled, action,
    ]);
  }));
}

function renderFuturesFills(fills) {
  const body = document.querySelector("#futures-fills");
  if (!fills.length) {
    futuresEmptyRow(body, 6, "暂无成交");
    return;
  }
  const sorted = [...fills].sort((a, b) => (b.at || 0) - (a.at || 0)).slice(0, 100);
  body.replaceChildren(...sorted.map((fill) => futuresRow([
    fill.at ? new Date(fill.at * 1000).toLocaleString("zh-CN") : "--", fill.symbol,
    futuresDirectionLabel(fill.direction), FUTURES_OFFSET_LABELS[fill.offset] || fill.offset,
    String(fill.volume), formatOptionalNumber(fill.price),
  ])));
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
    loadFuturesSnapshot();
  }
}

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
  const ok = await runFuturesAction(async () => {
    const payload = await futuresRequest("/order", { symbol, direction: futuresDirection, offset, volume, price, note });
    const order = payload.order;
    const label = FUTURES_STATUS_LABELS[order.status] || order.status;
    const detail = order.reject_reason ? `：${order.reject_reason}` : "";
    setFuturesMessage(`${summary} · ${label}${detail}`, order.status === "REJECTED" ? "error" : "ok");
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
  await runFuturesAction(async () => {
    const payload = await futuresRequest("/connect", { base_url: baseUrl });
    renderFuturesStatus(payload.status);
    setFuturesMessage("已切换到 CTP 期货通道：之后的委托会发送到真实通道，每笔都需在弹窗中确认。", "ok");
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

renderFuturesStatus(null);
