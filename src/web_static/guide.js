// 用户向导：总览首屏的「开始使用」面板（系统能力、今日流程、下一步建议、一键动作）与顶栏「这页能做什么」帮助抽屉。
// 依赖 app.js 的 navigateTo / requestJson / setText / showToast，sidebar.js 的 setOverviewView / setTradeView，
// futures.js 的 applyFuturesTab，ops.js 的 applyOpsTab，client.js 的 runClientAction。
const GUIDE_COLLAPSED_KEY = "quantlab.guide.collapsed";
const GUIDE_STATE_LABELS = { ready: "可用", attention: "待处理", unavailable: "暂不可用" };
let guideRequestVersion = 0;

function guideNavigate(target) {
  if (!target) return;
  window.setTimeout(() => { if (!document.querySelector("#help-drawer").classList.contains("hidden")) renderHelp(); }, 50);
  if (target.page === "overview") {
    if (target.view && typeof setOverviewView === "function") setOverviewView(target.view);
    navigateTo("overview");
    if (target.opsTab && typeof applyOpsTab === "function") applyOpsTab(target.opsTab);
    return;
  }
  if (target.page === "trade") {
    const view = target.futuresTab && typeof futuresSubviewFor === "function" ? futuresSubviewFor(target.futuresTab) : (target.tradeView || "stock");
    if (typeof setTradeView === "function") setTradeView(view);
    navigateTo("trade");
    if (target.futuresTab && typeof applyFuturesTab === "function") window.setTimeout(() => applyFuturesTab(target.futuresTab), 0);
    return;
  }
  navigateTo(target.page, target.mode || "scan");
}

async function loadGuide() {
  const version = ++guideRequestVersion;
  const panel = document.querySelector("#guide-panel");
  if (!panel) return;
  try {
    const payload = await requestJson("/api/guide", { cache: "no-store" });
    if (version !== guideRequestVersion) return;
    renderGuide(payload);
  } catch (error) {
    if (version !== guideRequestVersion) return;
    setText("#guide-summary", `读取系统状态失败：${error.message}`);
  }
}

function renderGuide(payload) {
  const summary = payload.summary || {};
  setText("#guide-summary", `${payload.date} · 可用 ${summary.ready || 0} 项 · 待处理 ${summary.attention || 0} 项 · 暂不可用 ${summary.unavailable || 0} 项`);
  const steps = document.querySelector("#guide-steps");
  steps.replaceChildren();
  if (!payload.next_steps.length) {
    const li = document.createElement("li");
    li.textContent = "没有待办：今日流程已就绪，可直接查看榜单或下单。";
    steps.append(li);
  }
  payload.next_steps.forEach((step, index) => {
    const li = document.createElement("li");
    const button = document.createElement("button");
    button.type = "button";
    button.className = "text-button";
    button.textContent = `${index + 1}. ${step.text}`;
    button.addEventListener("click", () => guideNavigate(step));
    li.append(button);
    steps.append(li);
  });
  const flow = document.querySelector("#guide-flow");
  flow.replaceChildren(...payload.flow.map((phase) => {
    const column = document.createElement("div");
    column.className = "guide-phase";
    const title = document.createElement("strong");
    title.textContent = phase.phase;
    column.append(title);
    phase.items.forEach((item) => {
      const row = document.createElement("button");
      row.type = "button";
      row.className = "guide-flow-item";
      row.dataset.done = String(Boolean(item.done));
      const mark = document.createElement("span");
      mark.textContent = item.done ? "✓" : "○";
      const text = document.createElement("span");
      text.textContent = item.text;
      row.append(mark, text);
      row.addEventListener("click", () => guideNavigate(item));
      column.append(row);
    });
    return column;
  }));
  const grid = document.querySelector("#guide-capabilities");
  grid.replaceChildren(...payload.capabilities.map((cap) => {
    const card = document.createElement("article");
    card.className = "guide-card";
    card.dataset.state = cap.state;
    const head = document.createElement("div");
    head.className = "guide-card-head";
    const dot = document.createElement("span");
    dot.className = "status-dot";
    const title = document.createElement("strong");
    title.textContent = cap.title;
    const state = document.createElement("em");
    state.textContent = GUIDE_STATE_LABELS[cap.state] || cap.state;
    head.append(dot, title, state);
    const summaryText = document.createElement("p");
    summaryText.textContent = cap.summary;
    const detail = document.createElement("small");
    detail.textContent = cap.detail;
    const actions = document.createElement("div");
    actions.className = "guide-card-actions";
    if (cap.action) {
      const go = document.createElement("button");
      go.type = "button";
      go.className = "secondary-button";
      go.textContent = cap.action.label;
      go.addEventListener("click", () => guideNavigate(cap.action));
      actions.append(go);
    }
    if (cap.quick) {
      const quick = document.createElement("button");
      quick.type = "button";
      quick.className = "text-button";
      quick.textContent = cap.quick.label;
      quick.addEventListener("click", () => runGuideQuick(cap.quick.kind, quick));
      actions.append(quick);
    }
    card.append(head, summaryText, detail, actions);
    return card;
  }));
}

async function runGuideQuick(kind, button) {
  button.disabled = true;
  try {
    if (kind === "sync") {
      if (typeof runClientAction !== "function") throw new Error("账户同步不可用");
      await runClientAction("sync");
      showToast("已请求同步同花顺账户");
    } else if (kind === "scan") {
      if (typeof startMarketScan !== "function") throw new Error("榜单更新不可用");
      navigateTo("market", "scan");
      await startMarketScan(undefined, true);
      showToast("已开始更新今日榜单");
    }
  } catch (error) {
    showToast(`操作失败：${error.message}`);
  } finally {
    button.disabled = false;
    loadGuide();
  }
}

function setGuideCollapsed(collapsed, persist = true) {
  const panel = document.querySelector("#guide-panel");
  panel.classList.toggle("collapsed", collapsed);
  const toggle = document.querySelector("#guide-toggle");
  toggle.textContent = collapsed ? "展开" : "收起";
  toggle.setAttribute("aria-expanded", String(!collapsed));
  if (persist) {
    try { window.localStorage.setItem(GUIDE_COLLAPSED_KEY, collapsed ? "1" : "0"); } catch (error) { /* 无存储权限时忽略 */ }
  }
}

// ---------- 帮助抽屉：当前页面能做什么 / 怎么做 / 边界 ----------
const HELP_TOPICS = {
  "overview/guide": { title: "总览 · 开始使用", can: ["查看每项系统能力的状态与去向", "今日盘前/盘中/盘后流程完成情况", "下一步建议与一键同步/更新榜单"], steps: ["按下一步建议逐项处理", "点能力卡片直达对应页面"], limits: ["状态按当前数据判断，非实时推送"] },
  "overview/account": { title: "总览 · 账户与持仓", can: ["查看同花顺只读快照的资金与持仓", "按持仓给出卖出/持有建议与提醒价", "「开始使用」面板列出系统能力与今日流程"], steps: ["先在系统设置同步账户", "回到总览查看持仓建议", "点能力卡片直达对应页面"], limits: ["快照非实时，60 秒后过期", "不会自动交易"] },
  "overview/analytics": { title: "总览 · 净值与风险", can: ["按当前持仓回放历史情景净值", "风险雷达与资产分布"], steps: ["同步账户后自动计算"], limits: ["不是真实账户净值曲线"] },
  "overview/market": { title: "总览 · 市场环境", can: ["沪深300 趋势与波动判断", "仓位上限与评分调整说明"], steps: ["进入即读取，15 分钟缓存"], limits: ["只用公开指数日线"] },
  "overview/judgment": { title: "总览 · 市场判断", can: ["按行业聚合样本股的主力资金流向与涨幅，看资金去了哪些板块", "明日资金倾向排序（高/中/低，启发式评分）", "推荐买入（榜单结论叠加板块倾向）与持仓卖出建议，一键带入买卖表单"], steps: ["先更新榜单并同步持仓，样本更全", "看板块表与倾向，再看推荐与持仓建议", "带入表单后仍需核对并在客户端确认"], limits: ["倾向是近期动量排序，不是预测保证", "全部来自本地快照与归档，每日刷新后重算"] },
  "overview/ops": { title: "总览 · 运行与风险", can: ["就绪与健康：实盘就绪清单与分项运行健康", "数据健康：日线库、归档、缓存与会话", "事件中心、备份与日历、告警推送"], steps: ["先看就绪清单的阻断项", "事件中心逐条确认", "每日自动备份，也可手动"], limits: ["确认事件不改变委托状态"] },
  "market/scan": { title: "行情中心 · 股票榜单", can: ["按股票池筛选并给出评分、原因、风险、止损与仓位", "展开行查看完整依据"], steps: ["选股票池 → 更新候选 → 等待完成", "买入观察的股票会出现在买入页的推荐里"], limits: ["榜单结论不是交易指令"] },
  "market/single": { title: "行情中心 · 查看个股", can: ["输入 6 位代码查看评分、置信度、关键价位、K 线、资金流、背驰"], steps: ["输入代码 → 分析"], limits: ["使用公开前复权日线"] },
  "trade/stock": { title: "买入卖出 · 股票", can: ["点推荐买入或持仓带入代码、参考价、数量", "核对资金与可卖数量生成未提交草稿", "探测并填入同花顺交易页，由你确认"], steps: ["选推荐/持仓 → 核对委托 → 填入同花顺 → 在客户端确认"], limits: ["系统永远不点确认按钮", "草稿 60 秒失效"] },
  "trade/futures/trade": { title: "期货交易 · 交易", can: ["下单、撤单，查看持仓、当日委托与成交", "读取行情、设置模拟标记价", "每笔委托的风控检查结果"], steps: ["模拟：先设标记价再下单", "真实通道：在“风控与通道”连接后每笔确认"], limits: ["账户条上的小标签显示当前通道"] },
  "trade/futures/risk": { title: "期货交易 · 风控与通道", can: ["连接/断开 CTP 通道、操作令牌", "限额编辑、暂停/恢复新增、撤销全部挂单、全部平仓计划、对账核实"], steps: ["保存限额 → 启动 sidecar → 连接 CTP", "出现异常先暂停新增，再对账核实"], limits: ["默认限额不能上实盘", "真实通道需天勤账户"] },
  "trade/futures/strategy": { title: "期货交易 · 策略", can: ["登记策略与预算、版本、启用/暂停/归档", "配置均线/突破规则与自动执行", "立即求值规则"], steps: ["新建策略 → 启用 → 规则 → 立即求值"], limits: ["自动执行只在模拟盘"] },
  "trade/futures/plan": { title: "期货交易 · 信号与计划", can: ["登记或查看信号（含规则自动产生的）", "按信号或目标持仓生成调仓计划", "提交通过预检的步骤"], steps: ["勾选信号 → 生成计划 → 核对 → 提交通过的步骤"], limits: ["信号不直接下单，提交时每笔重新风控"] },
  "trade/futures/archive": { title: "期货交易 · 档案与报告", can: ["按日期/状态查档案、单笔追溯", "执行日报与下载"], steps: ["选日期查询", "点追溯看风控/成交/事件"], limits: ["历史日报读取归档，无归档则重算"] },
  "trade/futures/account": { title: "期货交易 · 账户与规格", can: ["账户日终记录", "查看/覆盖合约乘数与保证金率"], steps: ["收盘后自动记录，也可手动记录", "填品种与参数 → 保存覆盖"], limits: ["真实通道以柜台参数为准"] },
  "automation": { title: "自动化交易（股票）", can: ["保存实盘规则草案与限额", "查看接入缺口"], steps: ["填写并保存草案"], limits: ["股票侧没有执行器，启动始终阻断；期货自动化在期货交易页"] },
  "workbench": { title: "研究工作台", can: ["导入/采集数据快照", "保存策略版本", "后台任务与实验比较"], steps: ["数据 → 版本 → 任务"], limits: ["不读取真实账户"] },
  "research": { title: "单股验证", can: ["样本外验证一个算法在某只股票上的表现"], steps: ["输入代码与算法 → 验证"], limits: ["不是收益承诺"] },
  "backtest": { title: "单股回测", can: ["含费用、涨跌停、T+1 的单股回测"], steps: ["填参数 → 回测"], limits: ["日线模拟不代表真实成交"] },
  "experiments": { title: "组合实验", can: ["滚动选参、样本外、留出期、成本压力"], steps: ["选数据 → 运行 → 比较 → 创建前向模拟"], limits: ["发布阻断项未清不能上实盘"] },
  "paper": { title: "前向模拟", can: ["冻结策略持续观察，独立模拟资金", "后台观察器、证据报告"], steps: ["创建 → 推进/观察 → 查看证据"], limits: ["至少 126 个观察日才算初步证据"] },
  "settings": { title: "系统设置", can: ["连接同花顺、同步账户与自选、权限检查"], steps: ["打开客户端并登录 → 授权辅助功能 → 同步"], limits: ["只读连接，不下单"] },
};

function currentHelpKey() {
  const page = typeof currentPage !== "undefined" ? currentPage : "overview";
  if (page === "overview") return `overview/${typeof overviewView !== "undefined" ? overviewView : "account"}`;
  if (page === "market") return `market/${typeof currentMarketMode !== "undefined" ? currentMarketMode : "scan"}`;
  if (page === "trade") {
    const view = typeof tradeView !== "undefined" ? tradeView : "stock";
    return view === "futures" ? `trade/futures/${typeof futuresTab !== "undefined" ? futuresTab : "trade"}` : "trade/stock";
  }
  return page;
}

function renderHelp() {
  const topic = HELP_TOPICS[currentHelpKey()] || HELP_TOPICS["overview/account"];
  setText("#help-title", topic.title);
  const body = document.querySelector("#help-body");
  body.replaceChildren(...[["能做什么", topic.can], ["怎么做", topic.steps], ["边界", topic.limits]].map(([label, items]) => {
    const section = document.createElement("section");
    const heading = document.createElement("h3");
    heading.textContent = label;
    const list = document.createElement("ul");
    items.forEach((text) => {
      const li = document.createElement("li");
      li.textContent = text;
      list.append(li);
    });
    section.append(heading, list);
    return section;
  }));
}

function toggleHelp(open) {
  const drawer = document.querySelector("#help-drawer");
  const show = open === undefined ? drawer.classList.contains("hidden") : open;
  drawer.classList.toggle("hidden", !show);
  document.querySelector("#help-button").setAttribute("aria-expanded", String(show));
  if (show) renderHelp();
}

document.querySelector("#help-button").addEventListener("click", () => toggleHelp());
document.querySelector("#help-close").addEventListener("click", () => toggleHelp(false));
document.querySelector("#help-overview").addEventListener("click", () => {
  toggleHelp(false);
  guideNavigate({ page: "overview", view: "guide" });
  setGuideCollapsed(false);
});
document.querySelector("#dashboard-guide-link").addEventListener("click", () => guideNavigate({ page: "overview", view: "guide" }));
document.addEventListener("click", (event) => {
  if (event.target.closest(".nav-item, .nav-sub-item, .view-tab, [data-trade-side], #overview-view-tabs")) {
    window.setTimeout(() => { if (!document.querySelector("#help-drawer").classList.contains("hidden")) renderHelp(); }, 0);
  }
});
window.addEventListener("hashchange", () => {
  if (!document.querySelector("#help-drawer").classList.contains("hidden")) renderHelp();
  if ((window.location.hash.slice(1) || "overview") === "overview") loadGuide();
});
document.querySelector("#guide-toggle").addEventListener("click", () => {
  setGuideCollapsed(!document.querySelector("#guide-panel").classList.contains("collapsed"));
});
document.querySelector("#guide-refresh").addEventListener("click", () => loadGuide());
document.querySelectorAll('.nav-item[data-page="overview"], .nav-sub-item[data-target="overview"]').forEach((node) => {
  node.addEventListener("click", () => loadGuide());
});
(() => {
  let stored = null;
  try { stored = window.localStorage.getItem(GUIDE_COLLAPSED_KEY); } catch (error) { stored = null; }
  setGuideCollapsed(stored === "1", false);
  if ((window.location.hash.slice(1) || "overview") === "overview") loadGuide();
})();
