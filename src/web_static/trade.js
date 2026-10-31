const tradeForm = document.querySelector("#trade-form");
let tradeSide = "BUY";
let tradeDraft = null;
let tradeRequestVersion = 0;
let tradeReviewBusy = false;

function invalidateTradeDraft() {
  tradeRequestVersion++;
  tradeDraft = null;
  document.querySelector("#trade-draft").classList.add("hidden");
  document.querySelector("#trade-client-open").disabled = true;
  setText("#trade-status", "未提交");
}

function selectTradeSide(side) {
  tradeSide = side;
  invalidateTradeDraft();
  document.querySelectorAll("[data-trade-side]").forEach(tab => {
    const selected = tab.dataset.tradeSide === side;
    tab.setAttribute("aria-selected", String(selected));
    tab.tabIndex = selected ? 0 : -1;
    if (selected) tradeForm.setAttribute("aria-labelledby", tab.id);
  });
  document.querySelector("#trade-price").value = "";
  document.querySelector("#trade-quantity").value = "";
  setTradeError("");
  renderTradeFreshness();
}

for (const tab of document.querySelectorAll("[data-trade-side]")) {
  tab.addEventListener("click", () => selectTradeSide(tab.dataset.tradeSide));
  tab.addEventListener("keydown", event => {
    if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
    event.preventDefault();
    const side = event.key === "Home" ? "BUY" : event.key === "End" ? "SELL" : tradeSide === "BUY" ? "SELL" : "BUY";
    selectTradeSide(side);
    document.querySelector(side === "BUY" ? "#trade-buy" : "#trade-sell").focus();
  });
}
tradeForm.addEventListener("input", () => {
  invalidateTradeDraft();
  setTradeError("");
  renderTradeFreshness();
});
document.querySelector("#trade-stock-picker").addEventListener("change", event => {
  document.querySelector("#trade-symbol").value = event.target.value;
  document.querySelector("#trade-price").value = "";
  document.querySelector("#trade-quantity").value = "";
  invalidateTradeDraft();
  renderTradeFreshness();
});
document.querySelector("#trade-sync").addEventListener("click", () => {
  invalidateTradeDraft();
  runClientAction("sync");
});
document.querySelector("#trade-launch").addEventListener("click", () => runClientAction("launch"));

function setTradeError(message) {
  setText("#trade-error", message);
  document.querySelector("#trade-error").classList.toggle("hidden", !message);
}

tradeForm.addEventListener("submit", async event => {
  event.preventDefault();
  if (clientBusy || tradeReviewBusy) return;
  invalidateTradeDraft();
  const version = tradeRequestVersion;
  const ticket = { side: tradeSide, symbol: document.querySelector("#trade-symbol").value.trim(),
    price: document.querySelector("#trade-price").value, quantity: Number(document.querySelector("#trade-quantity").value) };
  tradeReviewBusy = clientBusy = true;
  setTradeError("");
  renderClientConnection();
  try {
    if (!clientConnection?.request_token) await clientRequest();
    const payload = await clientRequest("prepare-trade", ticket);
    if (version !== tradeRequestVersion || currentPage !== "trade") return;
    const draft = payload.draft;
    if (!draft || draft.status !== "NOT_SUBMITTED" || draft.submitted !== false
        || draft.side !== ticket.side || draft.symbol !== ticket.symbol
        || Number(draft.price) !== Number(ticket.price) || draft.quantity !== ticket.quantity) {
      throw new Error("委托核对结果不一致，请重新核对。");
    }
    tradeDraft = draft;
    renderTradeDraft();
    setText("#trade-status", "资金与数量已核对，委托未提交");
  } catch (error) {
    if (version !== tradeRequestVersion || currentPage !== "trade") return;
    invalidateClientView(error);
    setTradeError(error.name === "AbortError" ? "核对超时，委托未提交，请重试。" : error.message);
    tradeDraft = null;
  } finally {
    tradeReviewBusy = clientBusy = false;
    renderClientConnection();
  }
});

document.querySelector("#trade-client-open").addEventListener("click", async () => {
  renderTradeFreshness();
  if (!tradeDraft || clientBusy) return;
  const version = tradeRequestVersion;
  clientBusy = true;
  renderClientConnection();
  try {
    await clientRequest("launch");
    if (version === tradeRequestVersion) setText("#trade-status", "客户端已打开；请手动填写并确认，系统未提交委托");
  } catch (error) {
    if (version === tradeRequestVersion) invalidateClientView(error);
  } finally {
    clientBusy = false;
    renderClientConnection();
  }
});

// ---------- 自动填单 · 人工确认 ----------
document.querySelector("#trade-probe").addEventListener("click", async () => {
  if (clientBusy) return;
  clientBusy = true;
  renderClientConnection();
  setText("#trade-fill-status", "正在探测同花顺交易页控件...");
  try {
    const payload = await clientRequest("trade-form-probe", {});
    renderTradeProbe(payload.probe, payload.probed_at);
    setText("#trade-fill-status", payload.probe.ready
      ? "已唯一识别代码、价格、数量输入框，可以尝试自动填单。"
      : "未能唯一识别交易表单，请在同花顺打开买入/卖出页后重新探测；下方列出已发现的控件。");
  } catch (error) {
    invalidateClientView(error);
    setText("#trade-fill-status", `探测失败：${error.message}`);
    if (error.payload?.probe) renderTradeProbe(error.payload.probe, null);
  } finally {
    clientBusy = false;
    renderClientConnection();
  }
});

document.querySelector("#trade-fill-button").addEventListener("click", async () => {
  renderTradeFreshness();
  if (!tradeDraft || clientBusy) return;
  const draft = tradeDraft;
  const pressSubmit = document.querySelector("#trade-press-submit").checked;
  if (pressSubmit && !window.confirm("系统将在填好后点击买入/卖出按钮。若客户端已关闭确认弹窗，这会直接提交委托。确定继续？")) return;
  const version = tradeRequestVersion;
  clientBusy = true;
  renderClientConnection();
  setText("#trade-fill-status", "正在写入同花顺交易页...");
  document.querySelector("#trade-fill-result").classList.add("hidden");
  try {
    const payload = await clientRequest("fill-trade", {
      side: draft.side, symbol: draft.symbol, price: draft.price, quantity: draft.quantity, press_submit: pressSubmit,
    });
    if (version !== tradeRequestVersion) return;
    renderTradeFill(payload.fill, draft);
    setText("#trade-status", payload.fill.submit_pressed
      ? "已填单并点击买入/卖出；请在同花顺确认弹窗中核对后确认，系统未提交委托"
      : "已填入同花顺交易页；请在客户端核对后手动点击买入/卖出并确认，系统未提交委托");
    setText("#trade-fill-status", "填单完成，等待你在同花顺中人工确认。");
  } catch (error) {
    if (version !== tradeRequestVersion) return;
    invalidateClientView(error);
    setText("#trade-fill-status", `填单未完成：${error.message}`);
    if (error.payload?.filled || error.payload?.steps) renderTradeFill({ ...error.payload, submit_pressed: Boolean(error.payload.submit_pressed) }, draft);
    if (error.payload?.probe) renderTradeProbe(error.payload.probe, null);
  } finally {
    clientBusy = false;
    renderClientConnection();
  }
});

function renderTradeProbe(probe, probedAt) {
  const box = document.querySelector("#trade-probe-result");
  box.replaceChildren();
  const head = document.createElement("p");
  head.className = "trade-probe-head";
  head.textContent = `控件 ${probe.control_count} 个 · ${probe.ready ? "表单可识别" : "表单未识别"}${probe.dialog_open ? " · 检测到弹窗" : ""}${probedAt ? ` · ${new Date(probedAt).toLocaleString("zh-CN")}` : ""}`;
  box.append(head);
  const list = document.createElement("dl");
  list.className = "trade-probe-fields";
  const describe = (item) => `${item.role.replace("AX", "")}${item.title ? ` “${item.title}”` : ""}${item.placeholder ? ` 占位“${item.placeholder}”` : ""}${item.nearby_label ? ` 邻近“${item.nearby_label}”` : ""}${item.settable ? " 可写" : item.role === "TextField" || item.role === "AXTextField" ? " 不可写" : ""}${item.in_sheet ? " 弹窗内" : ""}`;
  for (const [label, items] of [["证券代码", probe.fields.symbol], ["价格", probe.fields.price], ["数量", probe.fields.quantity],
    ["买入按钮", probe.submit_buttons.BUY], ["卖出按钮", probe.submit_buttons.SELL],
    ["方向页签", [...probe.side_tabs.BUY, ...probe.side_tabs.SELL]], ["确认类按钮", probe.confirm_buttons]]) {
    const row = document.createElement("div");
    const dt = document.createElement("dt");
    dt.textContent = label;
    const dd = document.createElement("dd");
    dd.textContent = items.length ? items.map(describe).join("；") : "未发现";
    dd.dataset.state = items.length === 1 ? "one" : items.length ? "many" : "none";
    row.append(dt, dd);
    list.append(row);
  }
  box.append(list);
  const details = document.createElement("details");
  const summary = document.createElement("summary");
  summary.textContent = `全部控件（${probe.controls.length}）`;
  const ul = document.createElement("ul");
  probe.controls.forEach((item) => {
    const li = document.createElement("li");
    li.textContent = `${item.path.join("/")} ${describe(item)}${item.text ? ` = ${item.text}` : ""}`;
    ul.append(li);
  });
  details.append(summary, ul);
  box.append(details);
  box.classList.remove("hidden");
}

function renderTradeFill(fill, draft) {
  const box = document.querySelector("#trade-fill-result");
  box.replaceChildren();
  const title = document.createElement("strong");
  title.textContent = `${draft.side === "BUY" ? "买入" : "卖出"} ${draft.symbol} · 限价 ${draft.price} · ${draft.quantity} 股 · 未提交`;
  box.append(title);
  const list = document.createElement("ul");
  for (const [key, label] of [["symbol", "证券代码"], ["price", "限价"], ["quantity", "数量"]]) {
    const item = fill.filled?.[key];
    const li = document.createElement("li");
    li.textContent = item ? `${label}：${item.written ? "已写入" : "写入失败"}，客户端回读 “${item.readback}”` : `${label}：未写入`;
    li.dataset.ok = String(Boolean(item?.written));
    list.append(li);
  }
  const press = document.createElement("li");
  press.textContent = fill.submit_pressed ? "已点击买入/卖出按钮" : "未点击买入/卖出按钮";
  list.append(press);
  const confirm = document.createElement("li");
  if (fill.confirmation?.detected) {
    confirm.textContent = `检测到确认弹窗：${fill.confirmation.texts.join(" ")}（按钮：${fill.confirmation.buttons.join(" / ")}）。请在同花顺中核对后点击确认。`;
  } else if (fill.submit_pressed) {
    confirm.textContent = "未检测到确认弹窗，请立即到同花顺核对委托是否已直接提交。";
  } else {
    confirm.textContent = "下一步：到同花顺核对表单，手动点击买入/卖出并确认。";
  }
  list.append(confirm);
  box.append(list);
  box.classList.remove("hidden");
}

function renderTradeDraft() {
  const draft = tradeDraft;
  const list = document.querySelector("#trade-draft-fields");
  list.replaceChildren();
  for (const [label, value, copyValue] of [
    ["方向", draft.side === "BUY" ? "买入" : "卖出"],
    ["股票代码", draft.symbol, draft.symbol],
    ["限价", formatOptionalNumber(draft.price), draft.price],
    ["数量", `${draft.quantity} 股`, String(draft.quantity)],
    ["委托金额", formatOptionalNumber(draft.amount)],
    ...(draft.fee_reserve ? [["手续费预留（非实际费用）", formatOptionalNumber(draft.fee_reserve)]] : []),
  ]) {
    const row = document.createElement("div");
    const term = document.createElement("dt");
    const valueNode = document.createElement("dd");
    term.textContent = label;
    valueNode.textContent = value;
    row.append(term, valueNode);
    if (copyValue !== undefined) {
      const copy = document.createElement("button");
      copy.type = "button";
      copy.className = "icon-button";
      copy.title = `复制${label}`;
      copy.setAttribute("aria-label", copy.title);
      copy.textContent = "⧉";
      copy.addEventListener("click", async () => {
        renderTradeFreshness();
        if (tradeDraft !== draft) return;
        try { await navigator.clipboard.writeText(copyValue); showToast(`${label}已复制`); }
        catch { setTradeError("无法访问剪贴板，请手动输入客户端。"); }
      });
      row.append(copy);
    }
    list.append(row);
  }
  setText("#trade-draft-time", `核对时间：${new Date(draft.checked_at).toLocaleString("zh-CN")} · 60秒内有效 · 账户编号未核验`);
  document.querySelector("#trade-draft").classList.remove("hidden");
}

function renderTrading() {
  const data = clientConnection;
  const snapshot = data?.snapshot;
  setText("#trade-cash", formatOptionalNumber(snapshot?.funds.available_cash));
  setText("#trade-market-value", formatOptionalNumber(snapshot?.funds.market_value));
  setText("#trade-captured", snapshot ? new Date(snapshot.captured_at).toLocaleString("zh-CN") : "--");
  document.querySelector("#trade-launch").disabled = clientBusy || !data?.capabilities.launch;
  document.querySelector("#trade-sync").disabled = clientBusy || !data?.capabilities.read_account;
  document.querySelector("#trade-review").disabled = clientBusy || !data?.capabilities.read_account;
  setText("#trade-review", tradeReviewBusy ? "正在核对..." : "核对委托");
  const picker = document.querySelector("#trade-stock-picker");
  const previous = picker.value;
  picker.replaceChildren(new Option("手动输入股票代码", ""));
  const seen = new Set();
  for (const stock of [...(snapshot?.positions || []), ...(data?.watchlist?.stocks || [])]) {
    if (seen.has(stock.symbol)) continue;
    seen.add(stock.symbol);
    picker.append(new Option(`${stock.symbol} ${stock.name}`, stock.symbol));
  }
  picker.value = previous;
  const tbody = document.querySelector("#trade-positions");
  tbody.replaceChildren();
  for (const position of snapshot?.positions || []) {
    const row = tbody.insertRow();
    for (const value of [`${position.name} ${position.symbol}`, position.quantity, position.available,
      formatOptionalNumber(position.price)]) row.insertCell().textContent = value;
    const sell = document.createElement("button");
    sell.type = "button";
    sell.className = "text-button";
    sell.textContent = "准备卖出";
    sell.setAttribute("aria-label", `准备卖出 ${position.name}`);
    sell.dataset.available = position.available;
    sell.addEventListener("click", () => {
      selectTradeSide("SELL");
      document.querySelector("#trade-symbol").value = position.symbol;
      picker.value = position.symbol;
      renderTradeFreshness();
      document.querySelector("#trade-price").focus();
    });
    row.insertCell().append(sell);
  }
  if (!snapshot?.positions.length) {
    const cell = tbody.insertRow().insertCell();
    cell.colSpan = 5;
    cell.textContent = snapshot ? "该快照暂无持仓" : "尚未同步持仓";
  }
  renderTradeFreshness();
}

function renderTradeFreshness() {
  const stale = clientSnapshotStale("positions");
  const data = clientConnection;
  setText("#trade-account-state", !data?.snapshot ? "尚未同步" : stale ? "快照过期，须重新核对" : "快照有效，非实时");
  setText("#trade-connection-message", data?.last_error?.message || (!stale
    ? "账户页面读取成功，账户编号未核验。" : data?.client.message || "尚未获取连接状态。"));
  document.querySelectorAll("#trade-positions button").forEach(button => {
    button.disabled = stale || clientBusy || Number(button.dataset.available) <= 0;
  });
  if (tradeDraft && (stale || !Number.isFinite(Date.parse(tradeDraft.expires_at))
      || Date.now() >= Date.parse(tradeDraft.expires_at) || tradeDraft.snapshot_id !== data?.snapshot?.snapshot_id)) {
    invalidateTradeDraft();
    setText("#trade-status", "核对已失效，委托未提交，请重新核对");
  }
  document.querySelector("#trade-client-open").disabled = !tradeDraft || clientBusy || !data?.capabilities.launch;
  document.querySelector("#trade-probe").disabled = clientBusy || !data?.capabilities.fill_order;
  document.querySelector("#trade-fill-button").disabled = !tradeDraft || clientBusy || !data?.capabilities.fill_order;
  const symbol = document.querySelector("#trade-symbol").value.trim();
  const available = data?.snapshot?.positions.find(item => item.symbol === symbol)?.available || 0;
  setText("#trade-availability", tradeSide === "BUY" ? "主板买入：100股整数倍；手续费以客户端为准。"
    : stale ? "可卖数量待重新核对" : `客户端快照可卖 ${available} 股；当日新买入或冻结股份不计入可卖数量。`);
  const price = Number(document.querySelector("#trade-price").value);
  const quantity = Number(document.querySelector("#trade-quantity").value);
  setText("#trade-amount", price > 0 && Number.isInteger(quantity) && quantity > 0
    ? formatOptionalNumber(Math.round(price * 100) * quantity / 100) : "--");
}

// ---------- 推荐买入：榜单“买入观察”结论一键带入 ----------
let tradeRecommendationVersion = 0;

async function loadTradeRecommendations() {
  const version = ++tradeRecommendationVersion;
  const list = document.querySelector("#trade-recommend-list");
  try {
    const payload = await requestJson("/api/trade/recommendations", { cache: "no-store" });
    if (version !== tradeRecommendationVersion) return;
    renderTradeRecommendations(payload);
  } catch (error) {
    if (version !== tradeRecommendationVersion) return;
    list.replaceChildren();
    const note = document.createElement("span");
    note.className = "client-boundary";
    note.textContent = `读取榜单结论失败：${error.message}`;
    list.append(note);
  }
}

function renderTradeRecommendations(payload) {
  const list = document.querySelector("#trade-recommend-list");
  list.replaceChildren();
  const items = payload.recommendations.length ? payload.recommendations : payload.watch;
  setText("#trade-recommend-asof", payload.as_of ? ` · 榜单 ${payload.as_of}` : "");
  setText("#trade-recommend-note", payload.note);
  if (!items.length) {
    const link = document.createElement("button");
    link.type = "button";
    link.className = "text-button";
    link.textContent = "去行情中心更新候选 →";
    link.addEventListener("click", () => navigateTo("market", "scan"));
    list.append(link);
    return;
  }
  items.forEach((item) => {
    const chip = document.createElement("button");
    chip.type = "button";
    chip.className = "trade-recommend-chip";
    chip.dataset.action = item.action;
    const positionText = item.position_pct ? `${(Number(item.position_pct) * 100).toFixed(1)}%` : "";
    chip.title = `${item.reason || ""}${item.stop_price ? `\n止损参考 ${formatOptionalNumber(item.stop_price)}` : ""}${positionText ? `\n建议仓位 ${positionText}` : ""}`;
    const name = document.createElement("strong");
    name.textContent = `${item.name} ${item.symbol}`;
    const meta = document.createElement("span");
    meta.textContent = `${item.action === "BUY" ? "买入观察" : "观察"} · 评分 ${item.score ?? "--"} · 参考价 ${formatOptionalNumber(item.price)}`
      + (positionText ? ` · 仓位 ${positionText}` : "");
    chip.append(name, meta);
    chip.addEventListener("click", () => applyTradeRecommendation(item));
    list.append(chip);
  });
}

function applyTradeRecommendation(item) {
  selectTradeSide("BUY");
  document.querySelector("#trade-symbol").value = item.symbol;
  document.querySelector("#trade-stock-picker").value = "";
  if (item.price) document.querySelector("#trade-price").value = Number(item.price).toFixed(2);
  const cash = Number(clientConnection?.snapshot?.funds?.available_cash);
  const quantityInput = document.querySelector("#trade-quantity");
  let hint = "";
  const positionText = item.position_pct ? `${(Number(item.position_pct) * 100).toFixed(1)}%` : "";
  if (item.price && Number.isFinite(cash) && cash > 0 && item.position_pct) {
    const budget = cash * Number(item.position_pct);
    const lots = Math.floor(budget / Number(item.price) / 100);
    if (lots > 0) {
      quantityInput.value = String(lots * 100);
      hint = `按可用资金 ${formatOptionalNumber(cash)} 与建议仓位 ${positionText} 折算 ${lots * 100} 股，可自行调整。`;
    } else {
      quantityInput.value = "";
      hint = `可用资金 ${formatOptionalNumber(cash)} 按建议仓位 ${positionText} 不足 100 股，请手动填写数量。`;
    }
  } else {
    hint = Number.isFinite(cash) && cash > 0 ? "榜单未给出建议仓位，请手动填写数量。" : "尚未同步账户资金，无法折算数量；请先在系统设置同步后再填写数量。";
  }
  invalidateTradeDraft();
  setTradeError("");
  renderTradeFreshness();
  setText("#trade-status", `已带入 ${item.name} ${item.symbol}（${item.action === "BUY" ? "买入观察" : "仅观察"}，评分 ${item.score ?? "--"}）。${hint} 榜单结论不是交易指令，请核对后再提交。`);
  document.querySelector(quantityInput.value ? "#trade-review" : "#trade-quantity").focus();
}

document.querySelector("#trade-recommend-refresh").addEventListener("click", () => loadTradeRecommendations());
window.addEventListener("hashchange", () => { if (window.location.hash.slice(1) === "trade") loadTradeRecommendations(); });
if ((window.location.hash.slice(1) || "overview") === "trade") loadTradeRecommendations();
document.querySelectorAll('.nav-item[data-page="trade"], .nav-sub-item[data-target="trade"]').forEach((node) => {
  node.addEventListener("click", () => loadTradeRecommendations());
});

renderTrading();
