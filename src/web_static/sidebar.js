// 左侧导航：分组折叠、子项直达（页面 / 行情模式 / 总览分区）、收窄模式与迷你图表。
// 依赖 app.js 的 navigateTo / setMode / prepareCanvas / normalize / formatNumber 等全局函数。
const SIDEBAR_COLLAPSED_KEY = "quantlab.sidebar.collapsed";
const sidebarGroupForPage = {
  overview: "overview",
  market: "market",
  workbench: "workbench",
  research: "market",
  backtest: "market",
  experiments: "workbench",
  paper: "workbench",
  trade: "trade",
  automation: "automation",
  settings: "settings",
};
let overviewView = "account";
let tradeView = "stock";
let sidebarRegime = null;

setupSidebar();

function setupSidebar() {
  document.querySelectorAll(".nav-sub-item").forEach((node) => {
    node.addEventListener("click", () => {
      const { target, mode, view } = node.dataset;
      if (target === "market") {
        if (window.location.hash.slice(1) === "market") setMode(mode || "scan");
        else navigateTo("market", mode || "scan");
        return;
      }
      if (view) setOverviewView(view);
      if (node.dataset.tradeView) setTradeView(node.dataset.tradeView);
      navigateTo(target);
    });
  });
  document.querySelectorAll(".nav-item[data-view-link]").forEach((node) => {
    node.addEventListener("click", () => {
      setOverviewView(node.dataset.viewLink);
      navigateTo("overview");
    });
  });
  document.querySelector("#nav-regime").addEventListener("click", () => {
    setOverviewView("market");
    navigateTo("overview");
  });

  const collapse = document.querySelector("#sidebar-collapse");
  collapse.addEventListener("click", () => setSidebarCollapsed(!document.body.classList.contains("sidebar-collapsed")));
  let stored = null;
  try { stored = window.localStorage.getItem(SIDEBAR_COLLAPSED_KEY); } catch (error) { stored = null; }
  if (stored === "1" && window.innerWidth > 820) setSidebarCollapsed(true, false);

  window.addEventListener("DOMContentLoaded", () => {
    const page = window.location.hash.slice(1) || "overview";
    if (page !== "overview" && typeof loadMarketRegime === "function") loadMarketRegime();
  });
  window.addEventListener("resize", () => {
    if (sidebarRegime?.available) drawNavSparkline(sidebarRegime);
  });
  pollAlertBadge();
  window.setInterval(pollAlertBadge, 30000);
}

// 导航上的未确认事件角标：只读轮询执行层事件计数，不触发任何交易。
async function pollAlertBadge() {
  const badge = document.querySelector("#nav-alert-badge");
  if (!badge) return;
  try {
    const response = await fetch("/api/execution/alerts/summary", { cache: "no-store", headers: { Accept: "application/json" } });
    const payload = await response.json();
    const counts = payload?.counts || {};
    const total = (counts.unacknowledged_critical || 0) + (counts.unacknowledged_warning || 0);
    badge.textContent = total > 99 ? "99+" : String(total);
    badge.dataset.severity = counts.unacknowledged_critical ? "critical" : "warning";
    badge.classList.toggle("hidden", total === 0);
  } catch (error) {
    badge.classList.add("hidden");
  }
}

function setSidebarCollapsed(collapsed, persist = true) {
  document.body.classList.toggle("sidebar-collapsed", collapsed);
  const button = document.querySelector("#sidebar-collapse");
  button.setAttribute("aria-pressed", String(collapsed));
  button.title = collapsed ? "展开导航" : "收起导航";
  button.setAttribute("aria-label", button.title);
  if (persist) {
    try { window.localStorage.setItem(SIDEBAR_COLLAPSED_KEY, collapsed ? "1" : "0"); } catch (error) { /* 无存储权限时忽略 */ }
  }
  if (sidebarRegime?.available) requestAnimationFrame(() => drawNavSparkline(sidebarRegime));
  window.dispatchEvent(new Event("resize"));
}

const sidebarPageTitles = {
  overview: "总览", market: "行情中心", workbench: "研究工作台", research: "行情中心", backtest: "行情中心",
  experiments: "研究工作台", paper: "研究工作台", trade: "买入卖出", automation: "自动化交易", settings: "系统设置",
};

// 总览的「开始使用」是顶层项，「运行与风险」归入系统设置分组：按当前视图决定展开与高亮的分组。
function sidebarGroupFor(page) {
  if (page === "overview" && overviewView === "guide") return "guide";
  if (page === "overview" && overviewView === "ops") return "settings";
  return sidebarGroupForPage[page] || "overview";
}

function syncSidebar(page, mode) {
  const group = sidebarGroupFor(page);
  renderTopbarCrumb(page, mode);
  document.querySelectorAll(".nav-group").forEach((node) => {
    node.classList.toggle("expanded", node.dataset.group === group);
  });
  document.querySelectorAll(".nav-item[data-view-link]").forEach((node) => {
    node.classList.toggle("active", page === "overview" && overviewView === node.dataset.viewLink);
  });
  if (page === "overview") {
    document.querySelector('.nav-item[data-page="overview"]')?.classList.toggle("active", !["guide", "ops"].includes(overviewView));
    document.querySelector('.nav-item[data-page="settings"]')?.classList.toggle("active", overviewView === "ops");
  }
  document.querySelectorAll(".nav-sub-item").forEach((node) => {
    const { target, mode: itemMode, view } = node.dataset;
    let active = false;
    if (view) active = page === "overview" && view === overviewView;
    else if (node.dataset.tradeView) active = page === "trade" && node.dataset.tradeView === tradeView;
    else if (itemMode) active = page === "market" && (mode || "scan") === itemMode;
    else active = target === page;
    node.classList.toggle("active", active);
    if (active) node.setAttribute("aria-current", "true");
    else node.removeAttribute("aria-current");
  });
  if (page === "trade") applyTradeView(true);
}

function renderTopbarCrumb(page, mode) {
  const crumb = document.querySelector("#topbar-crumb");
  if (!crumb) return;
  const subItem = [...document.querySelectorAll(".nav-sub-item")].find((node) => {
    const { target, mode: itemMode, view } = node.dataset;
    if (view) return page === "overview" && view === overviewView;
    if (node.dataset.tradeView) return page === "trade" && node.dataset.tradeView === tradeView;
    if (itemMode) return page === "market" && (mode || "scan") === itemMode;
    return target === page && target !== "workbench" || target === page;
  });
  const title = document.createElement("strong");
  title.textContent = page === "overview" && overviewView === "guide" ? "开始使用"
    : page === "overview" && overviewView === "ops" ? "系统设置" : (sidebarPageTitles[page] || "总览");
  const sub = document.createElement("span");
  sub.textContent = subItem ? subItem.textContent : "";
  crumb.replaceChildren(title, sub);
}

// 总览模块的三个独立视图：账户与持仓 / 净值与风险 / 市场环境，互不堆叠。
function setOverviewView(view) {
  const known = ["guide", "account", "analytics", "market", "ops", "judgment"];
  overviewView = known.includes(view) ? view : "account";
  document.querySelectorAll("#overview-page .overview-view").forEach((node) => {
    node.classList.toggle("hidden", node.dataset.view !== overviewView);
  });
  syncSidebar("overview", null);
  if (overviewView === "market") {
    if (sidebarRegime?.available) requestAnimationFrame(() => drawSparkline(document.querySelector("#regime-sparkline"), sidebarRegime));
    else if (typeof loadMarketRegime === "function") loadMarketRegime();
  }
  if (overviewView === "ops" && typeof loadOpsView === "function") loadOpsView();
  if (overviewView === "guide" && typeof loadGuide === "function") loadGuide();
  if (overviewView === "judgment" && typeof loadMarketView === "function") loadMarketView();
  // 图表所在视图刚显示时画布尺寸才有效，借用 resize 流程重绘净值与雷达。
  window.dispatchEvent(new Event("resize"));
  window.scrollTo({ top: 0, behavior: "auto" });
}

// 买入卖出模块的两个独立视图：股票买卖（同花顺客户端）/ 期货交易（执行层），互不堆叠。
const TRADE_VIEWS = ["stock", "futures", "futures-strategy", "futures-archive"];

function setTradeView(view) {
  tradeView = TRADE_VIEWS.includes(view) ? view : "stock";
  applyTradeView(false);
}

function applyTradeView(load) {
  const page = document.querySelector("#trade-page");
  const futures = document.querySelector("#futures-view");
  if (!page || !futures) return;
  const showFutures = tradeView.startsWith("futures");
  if (showFutures) page.dataset.tradeView = "futures";
  else delete page.dataset.tradeView;
  futures.classList.toggle("hidden", !showFutures);
  if (showFutures && typeof syncFuturesSubview === "function") syncFuturesSubview(tradeView);
  if (load && showFutures && typeof loadFuturesSnapshot === "function") loadFuturesSnapshot();
}

function renderSidebarRegime(regime) {
  sidebarRegime = regime;
  const button = document.querySelector("#nav-regime");
  const badge = document.querySelector("#nav-regime-badge");
  if (!regime?.available) {
    badge.textContent = "环境不可用";
    badge.dataset.code = "";
    button.dataset.code = "";
    button.setAttribute("aria-label", `市场环境：${regime?.error || "尚未读取"}`);
    setText("#nav-regime-close", "--");
    setText("#nav-regime-return", "近 20 日 --");
    clearCanvas(document.querySelector("#nav-regime-sparkline"));
    return;
  }
  badge.textContent = `${regime.trend}市 · ${regime.label}`;
  badge.dataset.code = regime.code;
  button.dataset.code = regime.code;
  button.setAttribute("aria-label", `市场环境：${regime.name} ${regime.trend}市，${regime.label}，近 20 日 ${formatSignedPercent(regime.return_20d)}`);
  setText("#nav-regime-name", regime.name);
  setText("#nav-regime-close", formatNumber(regime.close));
  const ret = document.querySelector("#nav-regime-return");
  ret.textContent = `近 20 日 ${formatSignedPercent(regime.return_20d)}`;
  applyTone(ret, regime.return_20d);
  requestAnimationFrame(() => drawNavSparkline(regime));
}

function drawNavSparkline(regime) {
  const canvas = document.querySelector("#nav-regime-sparkline");
  if (!canvas || !regime?.sparkline_closes?.length || canvas.clientWidth === 0) return;
  const ctx = prepareCanvas(canvas);
  const width = canvas.clientWidth;
  const height = canvas.clientHeight;
  const closes = regime.sparkline_closes;
  const min = Math.min(...closes);
  const max = Math.max(...closes);
  const x = (index) => 2 + (index / Math.max(closes.length - 1, 1)) * (width - 4);
  const y = (value) => 3 + (1 - normalize(value, min, max)) * (height - 6);
  const tone = regime.code === "RISK_OFF" ? "#3ccf9a" : regime.code === "RISK_ON" ? "#ff7a6e" : "#8fa7ff";
  const gradient = ctx.createLinearGradient(0, 0, 0, height);
  gradient.addColorStop(0, `${tone}55`);
  gradient.addColorStop(1, `${tone}00`);
  ctx.beginPath();
  closes.forEach((value, index) => (index ? ctx.lineTo(x(index), y(value)) : ctx.moveTo(x(index), y(value))));
  ctx.lineTo(x(closes.length - 1), height);
  ctx.lineTo(x(0), height);
  ctx.closePath();
  ctx.fillStyle = gradient;
  ctx.fill();
  ctx.beginPath();
  closes.forEach((value, index) => (index ? ctx.lineTo(x(index), y(value)) : ctx.moveTo(x(index), y(value))));
  ctx.strokeStyle = tone;
  ctx.lineWidth = 1.6;
  ctx.lineJoin = "round";
  ctx.stroke();
}

function renderSidebarScan(snapshot, counts, total) {
  const widget = document.querySelector("#nav-scan-widget");
  if (!widget) return;
  const started = Boolean(snapshot.last_started_at) || snapshot.running;
  widget.hidden = !started;
  if (!started) return;
  const scanned = snapshot.scanned_count || 0;
  const universe = snapshot.total_count || 0;
  setText("#nav-scan-status", snapshot.running ? "筛选中" : ({
    finished: "本轮完成", stopped: "已停止", error: "筛选失败，可重试", data_unavailable: "行情源不可用", idle: "待启动",
  })[snapshot.status] || "状态未知");
  setText("#nav-scan-count", `${scanned}/${universe || "--"}`);
  const progress = document.querySelector("#nav-scan-progress");
  progress.style.width = `${universe ? Math.min(100, (scanned / universe) * 100) : 0}%`;
  progress.dataset.running = String(Boolean(snapshot.running));
  const dist = document.querySelector("#nav-scan-dist");
  dist.replaceChildren();
  [["BUY", "买入观察"], ["WATCH", "观察"], ["AVOID", "暂不"]].forEach(([key, label]) => {
    const item = document.createElement("span");
    item.dataset.action = key;
    item.textContent = `${label} ${counts?.[key] || 0}`;
    dist.append(item);
  });
  if (!total) {
    const empty = document.createElement("span");
    empty.textContent = "暂无有效结果";
    dist.replaceChildren(empty);
  }
}
