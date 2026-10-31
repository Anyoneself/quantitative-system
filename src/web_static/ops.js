// 总览「运行与风险」视图：分项运行健康（数据库 / 执行层 / CTP sidecar / 榜单调度 / 研究进程 / 后台观察 / 市场环境 /
// 同花顺只读桥）与风险异常事件中心（按严重程度筛选、逐条确认）。只读轮询，不触发任何交易。
// 依赖 app.js 的 requestJson / setText / currentPage，sidebar.js 的 overviewView。
const OPS_STATE_LABELS = { ok: "正常", warning: "警告", critical: "严重", unknown: "未检查" };
const OPS_SEVERITY_LABELS = { info: "信息", warning: "警告", critical: "严重" };
let opsPollTimer = null;
let opsRequestVersion = 0;
let opsTab = "health";

function applyOpsTab(tab) {
  opsTab = ["health", "data", "events", "backup", "alerts"].includes(tab) ? tab : "health";
  document.querySelectorAll("[data-ops-tab]").forEach((node) => node.classList.toggle("hidden", node.dataset.opsTab !== opsTab));
  document.querySelectorAll("[data-ops-tab-button]").forEach((button) => {
    const active = button.dataset.opsTabButton === opsTab;
    button.classList.toggle("active", active);
    button.setAttribute("aria-selected", String(active));
  });
}
document.querySelectorAll("[data-ops-tab-button]").forEach((button) => {
  button.addEventListener("click", () => applyOpsTab(button.dataset.opsTabButton));
});
applyOpsTab("health");

function opsVisible() {
  return currentPage === "overview" && typeof overviewView !== "undefined" && overviewView === "ops";
}

async function loadOpsView() {
  const version = ++opsRequestVersion;
  setText("#ops-summary", "正在检查...");
  if (!document.querySelector("#ops-health-grid .ops-card")) renderOpsPlaceholder("#ops-health-grid", "正在检查运行健康...");
  if (!document.querySelector("#ops-data-grid .ops-card")) renderOpsPlaceholder("#ops-data-grid", "正在检查数据健康...");
  const [health, events, data, backups, alerts, holidays, readiness] = await Promise.allSettled([
    requestJson("/api/ops/health", { cache: "no-store" }),
    requestJson(`/api/execution/events?${opsEventQuery()}`, { cache: "no-store" }),
    requestJson("/api/ops/data-health", { cache: "no-store" }),
    requestJson("/api/ops/backups", { cache: "no-store" }),
    requestJson("/api/execution/alerts", { cache: "no-store" }),
    requestJson("/api/execution/holidays", { cache: "no-store" }),
    requestJson("/api/ops/live-readiness", { cache: "no-store" }),
  ]);
  if (readiness.status === "fulfilled") renderOpsReadiness(readiness.value);
  else setText("#ops-readiness-summary", `就绪检查失败：${readiness.reason?.message || ""}`);
  if (holidays.status === "fulfilled" && !opsHolidaysDirty) {
    document.querySelector("#ops-holidays").value = (holidays.value.holidays || []).join("\n");
    setText("#ops-holidays-status", `已登记 ${(holidays.value.holidays || []).length} 天`);
  }
  if (version !== opsRequestVersion) return;
  if (health.status === "fulfilled") renderOpsHealth(health.value);
  else setText("#ops-summary", `运行健康检查失败：${health.reason?.message || "未知错误"}`);
  if (events.status === "fulfilled") renderOpsEvents(events.value.events || []);
  else renderOpsEventsError(events.reason?.message || "未知错误");
  if (data.status === "fulfilled") renderOpsCards("#ops-data-grid", data.value.items);
  else renderOpsPlaceholder("#ops-data-grid", `数据健康检查失败：${data.reason?.message || "未知错误"}`);
  if (backups.status === "fulfilled") renderOpsBackups(backups.value.backups || []);
  if (alerts.status === "fulfilled" && !opsAlertsDirty) renderOpsAlerts(alerts.value);
  window.clearTimeout(opsPollTimer);
  if (opsVisible()) opsPollTimer = window.setTimeout(() => { if (opsVisible()) loadOpsView(); }, 15000);
}

function opsEventQuery() {
  const params = new URLSearchParams({ limit: "100" });
  const severity = document.querySelector("#ops-severity").value;
  if (severity) params.set("severity", severity);
  if (document.querySelector("#ops-unacked").checked) params.set("unacknowledged", "1");
  return params.toString();
}

let opsAlertsDirty = false;
let opsHolidaysDirty = false;

document.querySelector("#ops-holidays").addEventListener("input", () => { opsHolidaysDirty = true; });
document.querySelector("#ops-holidays-save").addEventListener("click", async () => {
  const dates = document.querySelector("#ops-holidays").value.split(/[\s,，]+/).map((item) => item.trim()).filter(Boolean);
  try {
    const payload = await requestJson("/api/execution/holidays", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ dates }),
    });
    opsHolidaysDirty = false;
    document.querySelector("#ops-holidays").value = payload.holidays.join("\n");
    setText("#ops-holidays-status", `已登记 ${payload.holidays.length} 天`);
    showToast("节假日日历已保存");
  } catch (error) {
    setText("#ops-holidays-status", `保存失败：${error.message}`);
  }
});

function renderOpsPlaceholder(selector, text) {
  const grid = document.querySelector(selector);
  const note = document.createElement("p");
  note.className = "client-boundary";
  note.textContent = text;
  grid.replaceChildren(note);
}

function renderOpsCards(selector, items) {
  const grid = document.querySelector(selector);
  grid.replaceChildren();
  const counts = { ok: 0, warning: 0, critical: 0, unknown: 0 };
  items.forEach((item) => {
    counts[item.state] = (counts[item.state] || 0) + 1;
    const card = document.createElement("article");
    card.className = "ops-card";
    card.dataset.state = item.state;
    const head = document.createElement("div");
    head.className = "ops-card-head";
    const dot = document.createElement("span");
    dot.className = "status-dot";
    const title = document.createElement("strong");
    title.textContent = item.label;
    const badge = document.createElement("span");
    badge.className = "ops-state";
    badge.textContent = OPS_STATE_LABELS[item.state] || item.state;
    head.append(dot, title, badge);
    const summary = document.createElement("p");
    summary.textContent = item.summary;
    card.append(head, summary);
    grid.append(card);
  });
  return counts;
}

function renderOpsHealth(payload) {
  const counts = renderOpsCards("#ops-health-grid", payload.items);
  const overall = OPS_STATE_LABELS[payload.overall] || payload.overall;
  setText("#ops-summary", `总体：${overall} · 严重 ${counts.critical} · 警告 ${counts.warning} · 正常 ${counts.ok} · 未检查 ${counts.unknown} · 检查于 ${new Date(payload.checked_at).toLocaleTimeString("zh-CN")}`);
  document.querySelector("#ops-summary").dataset.state = payload.overall;
}

function renderOpsReadiness(payload) {
  const list = document.querySelector("#ops-readiness");
  list.replaceChildren(...payload.items.map((item) => {
    const li = document.createElement("li");
    li.dataset.ok = String(item.ok);
    li.dataset.blocking = String(item.blocking);
    const label = document.createElement("strong");
    label.textContent = item.label;
    const text = document.createElement("span");
    text.textContent = item.summary;
    const tag = document.createElement("em");
    tag.textContent = item.ok ? "通过" : (item.blocking ? "阻断" : "建议");
    li.append(tag, label, text);
    return li;
  }));
  const summary = document.querySelector("#ops-readiness-summary");
  summary.textContent = payload.ready
    ? `可以连接真实通道：无阻断项，${payload.warnings.length} 项建议处理`
    : `暂不具备实盘条件：${payload.blocking.length} 项阻断，${payload.warnings.length} 项建议`;
  summary.dataset.state = payload.ready ? "ok" : "critical";
}

function renderOpsEvents(events) {
  const body = document.querySelector("#ops-events");
  if (!events.length) {
    const row = document.createElement("tr");
    const cell = document.createElement("td");
    cell.colSpan = 7;
    cell.className = "futures-empty";
    cell.textContent = document.querySelector("#ops-unacked").checked ? "没有未确认的事件" : "暂无事件";
    row.append(cell);
    body.replaceChildren(row);
    return;
  }
  body.replaceChildren(...events.map((event) => {
    const row = document.createElement("tr");
    row.dataset.severity = event.severity;
    const cells = [
      new Date(event.at * 1000).toLocaleString("zh-CN"),
      OPS_SEVERITY_LABELS[event.severity] || event.severity,
      event.kind,
      event.message,
      event.operator || "系统",
      event.order_id ? `${String(event.order_id).slice(0, 10)}…` : "--",
    ];
    cells.forEach((text, index) => {
      const cell = document.createElement("td");
      if (index === 1) {
        const badge = document.createElement("span");
        badge.className = "ops-severity";
        badge.dataset.severity = event.severity;
        badge.textContent = text;
        cell.append(badge);
      } else {
        cell.textContent = text;
      }
      if (index === 5 && event.order_id) cell.title = String(event.order_id);
      row.append(cell);
    });
    const actionCell = document.createElement("td");
    if (event.acknowledged_at) {
      actionCell.textContent = `已确认 ${new Date(event.acknowledged_at * 1000).toLocaleTimeString("zh-CN")}`;
    } else {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "secondary-button ops-ack";
      button.textContent = "确认";
      button.addEventListener("click", () => acknowledgeOpsEvent(event.id, button));
      actionCell.append(button);
    }
    row.append(actionCell);
    return row;
  }));
}

function renderOpsEventsError(message) {
  const body = document.querySelector("#ops-events");
  const row = document.createElement("tr");
  const cell = document.createElement("td");
  cell.colSpan = 7;
  cell.className = "futures-empty";
  cell.textContent = `读取事件失败：${message}`;
  row.append(cell);
  body.replaceChildren(row);
}

async function acknowledgeOpsEvent(eventId, button) {
  button.disabled = true;
  try {
    await requestJson(`/api/execution/events/${encodeURIComponent(eventId)}/ack`, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: "{}",
    });
    showToast("事件已确认");
    loadOpsView();
  } catch (error) {
    button.disabled = false;
    showToast(`确认失败：${error.message}`);
  }
}

function renderOpsBackups(backups) {
  const body = document.querySelector("#ops-backups");
  if (!backups.length) {
    const row = document.createElement("tr");
    const cell = document.createElement("td");
    cell.colSpan = 6;
    cell.className = "futures-empty";
    cell.textContent = "尚无备份";
    row.append(cell);
    body.replaceChildren(row);
    return;
  }
  body.replaceChildren(...backups.slice(0, 20).map((backup) => {
    const row = document.createElement("tr");
    const cells = [
      new Date(backup.created_at).toLocaleString("zh-CN"), backup.name, `${Math.round(backup.size / 1024)} KB`,
      backup.integrity, backup.verified_at ? `${backup.restorable === false ? "失败" : "通过"} ${new Date(backup.verified_at).toLocaleString("zh-CN")}` : "未演练",
    ];
    cells.forEach((text) => {
      const cell = document.createElement("td");
      cell.textContent = text;
      row.append(cell);
    });
    const actionCell = document.createElement("td");
    const button = document.createElement("button");
    button.type = "button";
    button.className = "secondary-button ops-ack";
    button.textContent = "演练校验";
    button.disabled = !backup.exists;
    button.addEventListener("click", async () => {
      button.disabled = true;
      try {
        const payload = await requestJson("/api/ops/backups/verify", {
          method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ name: backup.name }),
        });
        showToast(payload.backup.restorable ? "恢复演练通过" : "恢复演练失败，请查看事件");
        loadOpsView();
      } catch (error) {
        button.disabled = false;
        showToast(`演练失败：${error.message}`);
      }
    });
    actionCell.append(button);
    row.append(actionCell);
    return row;
  }));
}

function renderOpsAlerts(payload) {
  const settings = payload.alerts || {};
  document.querySelector("#alerts-enabled").checked = Boolean(settings.enabled);
  document.querySelector("#alerts-url").value = settings.webhook_url || "";
  document.querySelector("#alerts-severity").value = settings.min_severity || "warning";
  const status = payload.status || {};
  setText("#alerts-status", settings.enabled
    ? `已推送 ${status.delivered || 0} 次，失败 ${status.failed || 0} 次${status.last_error ? `；最近错误：${status.last_error}` : ""}`
    : "未启用");
}

document.querySelector("#ops-alerts-form").addEventListener("input", () => { opsAlertsDirty = true; });
document.querySelector("#ops-alerts-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  try {
    const token = (() => { try { return window.sessionStorage.getItem("quantlab.operatorToken") || ""; } catch (error) { return ""; } })();
    const payload = await requestJson("/api/execution/alerts", {
      method: "POST", headers: { "Content-Type": "application/json", ...(token ? { "X-Operator-Token": token } : {}) },
      body: JSON.stringify({
        enabled: document.querySelector("#alerts-enabled").checked,
        webhook_url: document.querySelector("#alerts-url").value.trim(),
        min_severity: document.querySelector("#alerts-severity").value,
      }),
    });
    opsAlertsDirty = false;
    renderOpsAlerts(payload);
    showToast("推送设置已保存");
  } catch (error) {
    setText("#alerts-status", `保存失败：${error.message}`);
  }
});

document.querySelector("#ops-backup-now").addEventListener("click", async () => {
  const button = document.querySelector("#ops-backup-now");
  button.disabled = true;
  try {
    const payload = await requestJson("/api/ops/backup", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
    showToast(`已备份 ${payload.backup.name}`);
    loadOpsView();
  } catch (error) {
    showToast(`备份失败：${error.message}`);
  } finally {
    button.disabled = false;
  }
});

document.querySelector("#ops-scheduler-run").addEventListener("click", async () => {
  try {
    const payload = await requestJson("/api/ops/scheduler/run", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
    showToast(payload.completed.length ? `已运行：${payload.completed.join("、")}` : "没有到期的调度任务");
    loadOpsView();
  } catch (error) {
    showToast(`运行失败：${error.message}`);
  }
});

document.querySelector("#ops-data-refresh").addEventListener("click", () => loadOpsView());
document.querySelector("#ops-bars-refresh").addEventListener("click", async () => {
  const button = document.querySelector("#ops-bars-refresh");
  button.disabled = true;
  try {
    const payload = await requestJson("/api/ops/bars-refresh", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
    showToast(payload.started ? `已开始后台刷新 ${payload.targets} 个标的的日线` : (payload.note || "刷新未开始"));
    window.setTimeout(loadOpsView, 3000);
  } catch (error) {
    showToast(`刷新失败：${error.message}`);
  } finally {
    button.disabled = false;
  }
});
document.querySelector("#ops-refresh").addEventListener("click", () => loadOpsView());
document.querySelector("#ops-severity").addEventListener("change", () => loadOpsView());
document.querySelector("#ops-unacked").addEventListener("change", () => loadOpsView());
