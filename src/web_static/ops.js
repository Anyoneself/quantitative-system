// 总览「运行与风险」视图：分项运行健康（数据库 / 执行层 / CTP sidecar / 榜单调度 / 研究进程 / 后台观察 / 市场环境 /
// 同花顺只读桥）与风险异常事件中心（按严重程度筛选、逐条确认）。只读轮询，不触发任何交易。
// 依赖 app.js 的 requestJson / setText / currentPage，sidebar.js 的 overviewView。
const OPS_STATE_LABELS = { ok: "正常", warning: "警告", critical: "严重", unknown: "未检查" };
const OPS_SEVERITY_LABELS = { info: "信息", warning: "警告", critical: "严重" };
let opsPollTimer = null;
let opsRequestVersion = 0;

function opsVisible() {
  return currentPage === "overview" && typeof overviewView !== "undefined" && overviewView === "ops";
}

async function loadOpsView() {
  const version = ++opsRequestVersion;
  setText("#ops-summary", "正在检查...");
  const [health, events] = await Promise.allSettled([
    requestJson("/api/ops/health", { cache: "no-store" }),
    requestJson(`/api/execution/events?${opsEventQuery()}`, { cache: "no-store" }),
  ]);
  if (version !== opsRequestVersion) return;
  if (health.status === "fulfilled") renderOpsHealth(health.value);
  else setText("#ops-summary", `运行健康检查失败：${health.reason?.message || "未知错误"}`);
  if (events.status === "fulfilled") renderOpsEvents(events.value.events || []);
  else renderOpsEventsError(events.reason?.message || "未知错误");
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

function renderOpsHealth(payload) {
  const grid = document.querySelector("#ops-health-grid");
  grid.replaceChildren();
  const counts = { ok: 0, warning: 0, critical: 0, unknown: 0 };
  payload.items.forEach((item) => {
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
  const overall = OPS_STATE_LABELS[payload.overall] || payload.overall;
  setText("#ops-summary", `总体：${overall} · 严重 ${counts.critical} · 警告 ${counts.warning} · 正常 ${counts.ok} · 未检查 ${counts.unknown} · 检查于 ${new Date(payload.checked_at).toLocaleTimeString("zh-CN")}`);
  document.querySelector("#ops-summary").dataset.state = payload.overall;
}

function renderOpsEvents(events) {
  const body = document.querySelector("#ops-events");
  if (!events.length) {
    const row = document.createElement("tr");
    const cell = document.createElement("td");
    cell.colSpan = 6;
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
      if (index === 4 && event.order_id) cell.title = String(event.order_id);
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
  cell.colSpan = 6;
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

document.querySelector("#ops-refresh").addEventListener("click", () => loadOpsView());
document.querySelector("#ops-severity").addEventListener("change", () => loadOpsView());
document.querySelector("#ops-unacked").addEventListener("change", () => loadOpsView());
