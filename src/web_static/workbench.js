let workbenchState = null;
let workbenchToken = null;
let workbenchLoad = null;
let workbenchComparison = new Set();
const workbenchPendingRequests = new Map();
const workbenchEndpoint = "/api/research-workbench";

const researchRoutes = [
  ["workbench", "数据与版本"], ["experiments", "组合实验"],
  ["research", "单股验证"], ["backtest", "单股回测"], ["paper", "前向模拟"],
];
document.querySelectorAll(".research-route").forEach(section => {
  const tabs = document.createElement("nav");
  tabs.className = "research-tabs";
  tabs.setAttribute("aria-label", "研究分区");
  researchRoutes.forEach(([route, title]) => {
    const link = document.createElement("a");
    link.href = `#${route}`;
    link.textContent = title;
    if (window.location.hash === `#${route}`) {
      link.classList.add("active");
      link.setAttribute("aria-current", "page");
    }
    tabs.append(link);
  });
  section.querySelector(".page-heading").after(tabs);
});
for (const selector of ["#evaluation-algorithm", "#backtest-algorithm"]) {
  document.querySelector(selector).replaceChildren(
    ...[...document.querySelector("#algorithm").options].map(option => option.cloneNode(true)),
  );
}

const workbenchLabels = {
  strategy: ["策略参数", {
    lookback: "动量窗口（日）", trend_window: "趋势窗口（日）", volatility_window: "波动窗口（日）",
    rebalance_days: "调仓间隔（日）", max_positions: "最多持仓数", max_weight: "单股权重上限",
    gross_limit: "总仓位上限", target_volatility: "目标波动率", min_average_amount: "最低日均成交额（元）",
  }],
  simulation: ["模拟执行与风控", {
    initial_cash: "模拟资金（元）", commission_rate: "佣金比例", min_commission: "最低佣金（元）",
    stamp_duty_rate: "卖出印花税比例", slippage_rate: "滑点比例", participation_rate: "成交量参与上限",
    max_drawdown: "回撤熔断阈值", daily_loss_limit: "单日亏损暂停阈值", max_stale_days: "最多陈旧交易日",
  }],
  validation: ["时间顺序验证", {
    train_days: "滚动训练日数", test_days: "每段测试日数", min_oos_days: "最少样本外日数",
    min_folds: "最少测试分段", min_trades: "最少模拟成交数", min_sharpe: "最低 Sharpe",
    bootstrap_samples: "重采样次数", holdout_days: "最终留出日数",
  }],
};
const workbenchIntegers = new Set([
  "lookback", "trend_window", "volatility_window", "rebalance_days", "max_positions", "max_stale_days",
  "train_days", "test_days", "min_oos_days", "min_folds", "min_trades", "bootstrap_samples", "holdout_days",
]);

function renderWorkbenchConfig(config) {
  const target = document.querySelector("#workbench-config");
  target.replaceChildren();
  for (const [group, [title, labels]] of Object.entries(workbenchLabels)) {
    const fieldset = document.createElement("fieldset");
    const legend = document.createElement("legend");
    legend.textContent = title;
    fieldset.append(legend);
    for (const [key, label] of Object.entries(labels)) {
      const field = document.createElement("label");
      const caption = document.createElement("span");
      const input = document.createElement("input");
      caption.textContent = label;
      input.type = "number";
      input.step = workbenchIntegers.has(key) ? "1" : "any";
      input.required = true;
      input.value = config[group][key];
      input.dataset.configGroup = group;
      input.dataset.configKey = key;
      input.id = `workbench-param-${key}`;
      field.append(caption, input);
      fieldset.append(field);
    }
    target.append(fieldset);
  }
}

function readWorkbenchConfig() {
  const config = { strategy: {}, simulation: {}, validation: {} };
  document.querySelectorAll("[data-config-group]").forEach(input => {
    if (!input.value.trim() || !Number.isFinite(input.valueAsNumber)) throw new Error("请填写完整的有限数值参数。");
    config[input.dataset.configGroup][input.dataset.configKey] = input.valueAsNumber;
  });
  return config;
}

function workbenchError(error) {
  setText("#workbench-error", error.message || String(error));
  document.querySelector("#workbench-error").classList.remove("hidden");
}

async function workbenchRequest(path = "", payload) {
  if (payload !== undefined && !workbenchToken) {
    await loadResearchWorkbench();
    if (!workbenchToken) throw new Error("研究令牌尚未取得，请先检查服务状态。");
  }
  return requestJson(`${workbenchEndpoint}${path}`, {
    signal: AbortSignal.timeout(30000),
    ...(payload === undefined ? {} : {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Research-Token": workbenchToken },
      body: JSON.stringify(payload),
    }),
  });
}

async function loadResearchWorkbench() {
  if (workbenchLoad) return workbenchLoad;
  workbenchLoad = (async () => {
    document.querySelector("#workbench-refresh").disabled = true;
    setText("#workbench-status", "正在读取研究档案…");
    try {
      const data = await workbenchRequest();
      workbenchState = data;
      workbenchToken = data.request_token;
      if (!document.querySelector("[data-config-group]")) renderWorkbenchConfig(data.defaults);
      renderResearchWorkbench(data);
      if (data.worker_error) workbenchError(data.worker_error);
      setText("#workbench-status", `已读取 · ${new Date().toLocaleTimeString("zh-CN", { hour12: false })}`);
    } catch (error) {
      setText("#workbench-status", "读取失败 · 上次记录不代表当前任务状态");
      workbenchError(error);
    } finally {
      document.querySelector("#workbench-refresh").disabled = false;
      workbenchLoad = null;
    }
  })();
  return workbenchLoad;
}

function workbenchButton(label, action) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "text-button";
  button.textContent = label;
  button.addEventListener("click", async () => {
    button.disabled = true;
    try { await action(); } catch (error) { workbenchError(error); showToast(error.message); }
    finally { button.disabled = false; }
  });
  return button;
}

function workbenchRow(target, values) {
  const row = document.createElement("tr");
  values.forEach(value => appendCell(row, value));
  document.querySelector(target).append(row);
  return row;
}

function replaceWorkbenchSelect(selector, values, label) {
  const select = document.querySelector(selector);
  const previous = select.value;
  select.replaceChildren(new Option("请选择", ""), ...values.map(item => new Option(label(item), item.id)));
  if (values.some(item => item.id === previous)) select.value = previous;
}

function renderResearchWorkbench(data) {
  for (const selector of ["datasets", "strategies", "jobs", "experiments"]) {
    document.querySelector(`#workbench-${selector}`).replaceChildren();
  }
  setText("#workbench-dataset-count", data.datasets.length);
  setText("#workbench-strategy-count", data.strategies.length);
  setText("#workbench-report-count", data.experiments.length);
  setText("#workbench-job-count", data.jobs.filter(job => ["QUEUED", "RUNNING"].includes(job.status)).length);
  replaceWorkbenchSelect("#workbench-run-dataset", data.datasets, item =>
    `${item.name} · ${item.synthetic ? "合成" : "历史"} · ${item.days} 日`);
  replaceWorkbenchSelect("#workbench-run-strategy", data.strategies, item => `${item.name} · v${item.version}`);
  document.querySelector("#workbench-run-submit").disabled = !data.datasets.length || !data.strategies.length;
  for (const item of data.datasets) {
    const row = workbenchRow("#workbench-datasets", [
      item.name, `${item.synthetic ? "合成演示" : "外部数据"} / ${item.adjustment === "none" ? "未复权" : "前复权"}`,
      `${item.start} — ${item.end}`, `${item.symbols.length} / ${item.days}`, item.universe_start,
      item.audit.status === "BLOCKED" ? "有阻断项" : "待独立核验", "",
    ]);
    row.lastChild.append(
      workbenchButton("体检", () => {
        renderResearchAudit("workbench", item.audit);
        document.querySelector("#workbench-audit").classList.remove("hidden");
      }),
      workbenchButton("导出", async () => {
        const response = await workbenchRequest(`/datasets/${item.id}/snapshot`);
        downloadWorkbenchJson(response.snapshot, `dataset-${item.id.slice(0, 12)}.json`);
      }),
    );
  }
  for (const item of data.strategies) {
    const row = workbenchRow("#workbench-strategies", [
      `${item.name} · v${item.version}`, item.owner,
      `${item.config.strategy.lookback} / ${item.config.strategy.rebalance_days} 日`,
      formatCurrency(item.config.simulation.initial_cash), item.origin_run_id || "独立登记",
      item.code_hash.slice(0, 12), "",
    ]);
    row.lastChild.append(workbenchButton("载入参数", () => {
      renderWorkbenchConfig(item.config);
      document.querySelector("#workbench-strategy-name").value = item.name;
      document.querySelector("#workbench-strategy-owner").value = item.owner;
      document.querySelector("#workbench-strategy-description").value = item.description;
      setText("#workbench-version-origin", `已载入 ${item.name} v${item.version}；保存变更将另建版本`);
      document.querySelector("#workbench-run-strategy").value = item.id;
    }));
  }
  const statuses = {
    QUEUED: "排队中", RUNNING: "运行中", SUCCEEDED: "已完成", FAILED: "失败",
    INTERRUPTED: "服务中断 · 未自动重跑", CANCELLED: "已取消",
  };
  const kinds = { capture: "数据采集", experiment: "组合研究", paper: "创建前向模拟" };
  for (const job of data.jobs) {
    const row = workbenchRow("#workbench-jobs", [
      new Date(job.created_at).toLocaleString("zh-CN", { hour12: false }),
      kinds[job.kind], statuses[job.status], job.error || job.result?.run_id
        || job.result?.dataset_id?.slice(0, 12) || (job.status === "RUNNING" ? "后台计算中" : "—"), "",
    ]);
    if (job.status === "QUEUED") row.lastChild.append(workbenchButton("取消", async () => {
      await workbenchRequest(`/jobs/${job.id}/cancel`, {});
      await loadResearchWorkbench();
    }));
    if (job.result?.session_id) row.lastChild.append(workbenchButton("查看模拟", async () => {
      paperSelectedId = job.result.session_id;
      navigateTo("paper");
    }));
    else if (job.result?.run_id) row.lastChild.append(workbenchButton("查看报告", () => openWorkbenchExperiment(job.result.run_id)));
    row.cells[3].className = "research-job-detail";
  }
  const available = new Set(data.experiments.filter(item => !item.error).map(item => item.run_id));
  workbenchComparison = new Set([...workbenchComparison].filter(id => available.has(id)));
  for (const report of data.experiments) {
    const summary = report.summary || {};
    const row = workbenchRow("#workbench-experiments", [
      "", `${report.run_id} · ${report.error || (report.synthetic ? "合成" : "历史")}`,
      formatOptionalPercent(summary.total_return), formatOptionalPercent(summary.max_drawdown),
      formatOptionalPercent(report.holdout_summary?.total_return),
      report.error || (report.research_status === "PASSED_RESEARCH_CHECKS" ? "研究检查通过" : "有未通过项"), "",
    ]);
    if (report.error) continue;
    const checkbox = document.createElement("input");
    checkbox.type = "checkbox";
    checkbox.setAttribute("aria-label", `比较实验 ${report.run_id}`);
    checkbox.checked = workbenchComparison.has(report.run_id);
    checkbox.addEventListener("change", () => {
      if (checkbox.checked) workbenchComparison.add(report.run_id);
      else workbenchComparison.delete(report.run_id);
      updateWorkbenchCompare();
    });
    row.firstChild.append(checkbox);
    row.lastChild.append(workbenchButton("查看", () => openWorkbenchExperiment(report.run_id)));
    row.cells[1].className = "research-fingerprint";
  }
  for (const [name, columns, message] of [
    ["datasets", 7, "暂无冻结数据"], ["strategies", 7, "暂无固定策略版本"],
    ["jobs", 5, "暂无研究任务"], ["experiments", 7, "暂无实验报告"],
  ]) {
    const table = document.querySelector(`#workbench-${name}`);
    if (!table.rows.length) appendEmptyRow(table, columns, message);
  }
  updateWorkbenchCompare();
}

function updateWorkbenchCompare() {
  document.querySelector("#workbench-compare").disabled = workbenchComparison.size < 2 || workbenchComparison.size > 4;
}

async function openWorkbenchExperiment(identifier) {
  navigateTo("experiments");
  const version = ++experimentRequestVersion;
  setExperimentState("loading");
  try {
    const response = await requestJson(`/api/experiments/${encodeURIComponent(identifier)}`);
    if (version !== experimentRequestVersion) return;
    renderExperiment(response.experiment);
    await loadExperimentHistory(identifier);
  } catch (error) {
    if (version === experimentRequestVersion) {
      setExperimentState("error");
      setText("#experiment-error", error.message);
    }
  }
}

async function submitWorkbenchJob(kind, input) {
  const key = JSON.stringify({ kind, input });
  if (!workbenchPendingRequests.has(key)) workbenchPendingRequests.set(key, crypto.randomUUID());
  const response = await workbenchRequest("/jobs", {
    kind, input, request_id: workbenchPendingRequests.get(key),
  });
  workbenchPendingRequests.delete(key);
  await loadResearchWorkbench();
  return response.job;
}

function downloadWorkbenchJson(payload, filename) {
  const url = URL.createObjectURL(new Blob([JSON.stringify(payload, null, 2)], { type: "application/json" }));
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  link.click();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}

async function readWorkbenchFile(selector) {
  const file = document.querySelector(selector).files[0];
  if (!file || file.size > 19_000_000) throw new Error("请选择不超过 19 MB 的 JSON 文件。");
  return JSON.parse(await file.text());
}

async function workbenchFormAction(buttonSelector, action) {
  const button = document.querySelector(buttonSelector);
  if (button.disabled) return;
  button.disabled = true;
  document.querySelector("#workbench-error").classList.add("hidden");
  try { await action(); } catch (error) { workbenchError(error); }
  finally { button.disabled = false; }
}

document.querySelector("#workbench-refresh").addEventListener("click", () => loadResearchWorkbench());
document.querySelector("#workbench-data-source").addEventListener("change", event => {
  const source = event.target.value;
  document.querySelector("#workbench-data-file-label").classList.toggle("hidden", source !== "file");
  for (const name of ["symbols", "days", "manifest"]) {
    document.querySelector(`#workbench-${name}-label`).classList.toggle("hidden", source !== "public");
  }
  setText("#workbench-data-boundary", source === "public"
    ? "当前选股只从登记日生效；历史回测需提供带来源、effective_date 和 known_at 的历史证券池清单。"
    : source === "demo" ? "合成数据仅检验工程链路，不能生成真实市场前向证据。" : "快照需包含来源、未复权日线和当时已知的历史证券池。");
});
document.querySelector("#workbench-data-form").addEventListener("submit", event => {
  event.preventDefault();
  workbenchFormAction("#workbench-data-submit", async () => {
    const source = document.querySelector("#workbench-data-source").value;
    const name = document.querySelector("#workbench-data-name").value.trim();
    if (source === "public") {
      const input = { name, days: readNumberInput("#workbench-days") };
      if (document.querySelector("#workbench-manifest").files.length) {
        input.manifest = await readWorkbenchFile("#workbench-manifest");
      } else {
        input.symbols = document.querySelector("#workbench-symbols").value.split(/[,，\s]+/).filter(Boolean);
      }
      await submitWorkbenchJob("capture", input);
      showToast("采集任务已进入后台队列。");
    } else {
      const payload = { name };
      if (source === "demo") payload.demo = true;
      else payload.dataset = await readWorkbenchFile("#workbench-data-file");
      const response = await workbenchRequest("/datasets", payload);
      await loadResearchWorkbench();
      document.querySelector("#workbench-run-dataset").value = response.dataset.id;
      showToast("数据快照已冻结保存。");
    }
  });
});
document.querySelector("#workbench-strategy-form").addEventListener("submit", event => {
  event.preventDefault();
  workbenchFormAction("#workbench-strategy-submit", async () => {
    const response = await workbenchRequest("/strategies", {
      name: document.querySelector("#workbench-strategy-name").value.trim(),
      owner: document.querySelector("#workbench-strategy-owner").value.trim(),
      description: document.querySelector("#workbench-strategy-description").value.trim(),
      config: readWorkbenchConfig(),
    });
    await loadResearchWorkbench();
    document.querySelector("#workbench-run-strategy").value = response.strategy.id;
    showToast(`已保存 ${response.strategy.name} v${response.strategy.version}。`);
  });
});
document.querySelector("#workbench-run-form").addEventListener("submit", event => {
  event.preventDefault();
  workbenchFormAction("#workbench-run-submit", async () => {
    await submitWorkbenchJob("experiment", {
      dataset_id: document.querySelector("#workbench-run-dataset").value,
      strategy_id: document.querySelector("#workbench-run-strategy").value,
    });
    showToast("研究任务已进入后台队列。");
  });
});
document.querySelector("#workbench-compare").addEventListener("click", () => {
  workbenchFormAction("#workbench-compare", async () => {
    const response = await workbenchRequest(`/compare?runs=${[...workbenchComparison].join(",")}`);
    const comparison = response.comparison;
    document.querySelector("#workbench-comparison").classList.remove("hidden");
    setText("#workbench-comparison-warning", comparison.warning);
    document.querySelector("#workbench-comparison-rows").replaceChildren();
    for (const report of comparison.experiments) {
      workbenchRow("#workbench-comparison-rows", [
        report.run_id, formatOptionalPercent(report.summary.total_return),
        formatOptionalPercent(report.summary.max_drawdown), formatOptionalNumber(report.summary.sharpe),
        formatOptionalPercent(report.cost_stress.total_return), formatOptionalPercent(report.holdout.total_return),
        formatOptionalPercent(report.benchmark), report.prior_reports_for_same_data,
      ]);
    }
  });
});
document.querySelector("#experiment-paper").addEventListener("click", async event => {
  const report = currentExperiment;
  if (!report || report.synthetic || event.currentTarget.disabled) return;
  const button = event.currentTarget;
  button.disabled = true;
  try {
    await submitWorkbenchJob("paper", { run_id: report.run_id });
    navigateTo("workbench");
    showToast("已提交冻结参数的前向模拟任务，需今日收盘后的真实行情。");
  } catch (error) { showToast(error.message); }
  finally { button.disabled = !currentExperiment || currentExperiment.synthetic; }
});
window.setInterval(() => {
  if (currentPage === "workbench" && !document.hidden) loadResearchWorkbench();
}, 4000);

let paperObserverVersion = 0;
async function loadPaperObserver(sessionId) {
  const version = ++paperObserverVersion;
  document.querySelector("#paper-watch-start").disabled = true;
  document.querySelector("#paper-watch-stop").disabled = true;
  try {
    const response = await workbenchRequest(`/observers/${sessionId}`);
    if (version !== paperObserverVersion || paperSession?.session_id !== sessionId) return;
    const record = response.observer;
    document.querySelector("#paper-watch-minutes").value = record.interval_seconds / 60;
    document.querySelector("#paper-watch-start").disabled = record.enabled
      || paperSession.status === "PAUSED" || Boolean(paperSession.operations?.code_changed);
    document.querySelector("#paper-watch-stop").disabled = !record.enabled;
    setText("#paper-watch-status", record.error || (record.enabled ? "后台观察已启用" : "后台观察未启用"));
  } catch (error) {
    if (version === paperObserverVersion) setText("#paper-watch-status", `配置待核验：${error.message}`);
  }
}
for (const action of ["start", "stop"]) {
  document.querySelector(`#paper-watch-${action}`).addEventListener("click", async () => {
    const sessionId = paperSession?.session_id;
    if (!sessionId) return;
    document.querySelector("#paper-watch-start").disabled = true;
    document.querySelector("#paper-watch-stop").disabled = true;
    try {
      await workbenchRequest(`/observers/${sessionId}/${action}`, action === "start"
        ? { interval_seconds: readNumberInput("#paper-watch-minutes") * 60 } : {});
      showToast(action === "start" ? "后台观察已启用，关闭页面不停止观察。" : "已停止后续调度；正在进行的采集可能仍会完成。");
    } catch (error) { paperError(error.message); }
    finally { await loadPaperObserver(sessionId); }
  });
}
