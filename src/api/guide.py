"""用户向导（UI-01 补充）：用一句话说明系统每项能力“能做什么、现在是否可用、下一步去哪里”，
并给出今日流程（盘前 / 盘中 / 盘后）的完成情况与按优先级排序的下一步建议。只读汇总，不触发任何任务。"""
from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path

from analysis.scan_archive import DAILY_POOLS, has_archive, shanghai_today

STATE_RANK = {"ready": 0, "attention": 1, "unavailable": 2}


def _cap(key, title, summary, state, detail, action=None, quick=None):
    return {"key": key, "title": title, "summary": summary, "state": state, "detail": detail,
            "action": action, "quick": quick}


def build_guide(server, scanner=None) -> dict:
    caps: list[dict] = []
    steps: list[dict] = []
    today = shanghai_today()
    today_text = today.isoformat()

    # 行情榜单
    snapshot = None
    try:
        snapshot = scanner.snapshot().to_dict() if scanner is not None else None
    except Exception:  # noqa: BLE001
        snapshot = None
    archived = any(has_archive(pool, today) for pool in DAILY_POOLS)
    running = bool(snapshot and snapshot.get("running"))
    if running:
        caps.append(_cap("scan", "股票榜单", "从涨幅/跌幅等股票池里筛出值得关注的股票，给出评分、原因与风险", "attention",
                         f"正在筛选：{snapshot.get('scanned_count', 0)}/{snapshot.get('total_count', 0)}",
                         {"label": "查看进度", "page": "market", "mode": "scan"}))
    elif archived or (snapshot and snapshot.get("status") == "finished"):
        caps.append(_cap("scan", "股票榜单", "从涨幅/跌幅等股票池里筛出值得关注的股票，给出评分、原因与风险", "ready",
                         f"今日榜单已计算（{today_text}）", {"label": "查看榜单", "page": "market", "mode": "scan"}))
    else:
        caps.append(_cap("scan", "股票榜单", "从涨幅/跌幅等股票池里筛出值得关注的股票，给出评分、原因与风险", "attention",
                         "今日榜单尚未计算（每个交易日 08:00 自动计算，也可手动更新）",
                         {"label": "去更新候选", "page": "market", "mode": "scan"}, {"kind": "scan", "label": "立即更新榜单"}))
        steps.append({"priority": 2, "text": "更新今日股票榜单，才能得到推荐买入", "page": "market", "mode": "scan"})

    caps.append(_cap("advise", "查看个股", "输入任意 6 位代码，查看评分、置信度、关键价位、止损与仓位计划", "ready", "随时可用，使用公开行情",
                     {"label": "查看个股", "page": "market", "mode": "single"}))

    # 账户同步
    bridge = getattr(server, "desktop_bridge", None)
    snap = getattr(bridge, "snapshot", None) if bridge else None
    age = None
    if snap and snap.get("captured_at"):
        try:
            age = (datetime.now(timezone.utc) - datetime.fromisoformat(snap["captured_at"])).total_seconds()
        except (TypeError, ValueError):
            age = None
    if snap and age is not None and age < 60:
        caps.append(_cap("client", "同花顺账户同步", "只读同步同花顺客户端的资金、持仓与自选股，用于折算买入数量与卖出建议", "ready",
                         "快照有效", {"label": "查看账户", "page": "overview", "view": "account"}, {"kind": "sync", "label": "重新同步"}))
    elif snap:
        caps.append(_cap("client", "同花顺账户同步", "只读同步同花顺客户端的资金、持仓与自选股，用于折算买入数量与卖出建议", "attention",
                         f"快照已过期（{int(age)} 秒前）" if age is not None else "快照状态未知",
                         {"label": "去系统设置", "page": "settings"}, {"kind": "sync", "label": "重新同步"}))
    else:
        caps.append(_cap("client", "同花顺账户同步", "只读同步同花顺客户端的资金、持仓与自选股，用于折算买入数量与卖出建议", "attention",
                         "尚未同步：需要本机已登录同花顺并授予辅助功能权限",
                         {"label": "去系统设置", "page": "settings"}, {"kind": "sync", "label": "立即同步"}))
        steps.append({"priority": 1, "text": "在系统设置同步同花顺账户，之后买入数量可以按可用资金自动折算", "page": "settings"})

    # 推荐买入 / 股票买卖
    buys = 0
    try:
        from api.recommendations import build_buy_recommendations
        buys = len(build_buy_recommendations(scanner)["recommendations"])
    except Exception:  # noqa: BLE001
        buys = 0
    caps.append(_cap("trade_stock", "股票买入卖出", "点推荐买入或持仓即可带入代码、参考价与数量，核对后填入同花顺，由你在客户端确认",
                     "ready" if snap else "attention",
                     (f"今日 {buys} 只“买入观察”可一键带入" if buys else "今日没有“买入观察”结论，可手动输入代码") + ("" if snap else "；账户未同步时无法自动折算数量"),
                     {"label": "去买入卖出", "page": "trade", "tradeView": "stock"}))

    # 期货
    service = getattr(server, "execution_service", None)
    if service is not None:
        status = service.status()
        try:
            positions = len(service.gateway.positions())
        except Exception:  # noqa: BLE001
            positions = 0
        caps.append(_cap("futures_sim", "期货模拟交易", "本地撮合的期货模拟盘：下单前风控、委托撤单、调仓计划、档案与日报，不发真实委托",
                         "ready" if not status["live"] else "ready",
                         (f"当前通道：{'CTP 真实通道' if status['live'] else '本地模拟'}，持仓 {positions} 个合约"
                          + ("；已暂停新增" if status["halted"] else "")),
                         {"label": "去期货交易", "page": "trade", "tradeView": "futures", "futuresTab": "trade"}))
        try:
            from api.ops import build_live_readiness
            readiness = build_live_readiness(server)
        except Exception:  # noqa: BLE001
            readiness = None
        if readiness and readiness["ready"]:
            caps.append(_cap("futures_live", "期货实盘（CTP）", "经天勤 tqsdk 连接期货公司 CTP 通道，真实委托每笔确认", "ready", "就绪检查全部通过，可在期货交易页连接",
                             {"label": "去连接", "page": "trade", "tradeView": "futures", "futuresTab": "trade"}))
        else:
            blocking = (readiness or {}).get("blocking", [])
            labels = {"tqsdk": "未安装 tqsdk 环境", "sidecar": "sidecar 未启动（需天勤账户）", "limits": "风控限额未保存",
                      "halt": "处于暂停新增状态", "executor": "本实例无执行权", "reconcile": "存在未核实委托"}
            caps.append(_cap("futures_live", "期货实盘（CTP）", "经天勤 tqsdk 连接期货公司 CTP 通道，真实委托每笔确认", "unavailable",
                             "暂不可用：" + ("、".join(labels.get(k, k) for k in blocking) if blocking else "就绪检查未完成"),
                             {"label": "查看就绪清单", "page": "overview", "view": "ops"}))
            if "limits" in blocking:
                steps.append({"priority": 3, "text": "在期货交易页保存风控限额（默认值不能用于实盘）", "page": "trade", "tradeView": "futures", "futuresTab": "trade"})
            if "sidecar" in blocking or "tqsdk" in blocking:
                steps.append({"priority": 6, "text": "注册天勤账户并按 README 启动 CTP sidecar，才能连接期货实盘", "page": "overview", "view": "ops"})
        strategies = service.strategies()
        active = [s for s in strategies["strategies"] if s["status"] == "ACTIVE"]
        with_rule = [s for s in active if s.get("rule")]
        caps.append(_cap("strategies", "策略、规则与信号", "登记策略与预算，配置均线/突破规则自动产生信号，按信号生成调仓计划逐笔确认",
                         "ready" if active else "attention",
                         f"启用 {len(active)} 个策略，其中 {len(with_rule)} 个配置了规则" if active else "尚未启用策略；手工下单不受影响",
                         {"label": "去策略与信号", "page": "trade", "tradeView": "futures", "futuresTab": "strategy"}))
        summary = service.ops_summary()
        counts = summary.get("counts", {})
        unack = counts.get("unacknowledged_critical", 0) + counts.get("unacknowledged_warning", 0)
        caps.append(_cap("ops", "运行与风险", "运行健康、实盘就绪清单、风险事件、备份演练、告警推送与交易日历",
                         "attention" if counts.get("unacknowledged_critical") else "ready",
                         f"{unack} 条事件待确认" if unack else "没有待确认事件",
                         {"label": "去运行与风险", "page": "overview", "view": "ops"}))
        if counts.get("unacknowledged_critical"):
            steps.append({"priority": 0, "text": f"处理 {counts['unacknowledged_critical']} 条严重事件", "page": "overview", "view": "ops"})

    # 研究 / 前向
    caps.append(_cap("research", "研究工作台", "导入或采集数据快照，保存策略版本，后台跑组合实验、单股验证与回测", "ready", "随时可用",
                     {"label": "去研究工作台", "page": "workbench"}))
    try:
        from research.paper import list_sessions
        sessions = list_sessions()
    except Exception:  # noqa: BLE001
        sessions = []
    caps.append(_cap("paper", "前向模拟", "冻结策略后用新到的数据持续观察，独立模拟资金，不碰真实账户",
                     "ready", f"{len(sessions)} 个前向会话" if sessions else "尚无会话，可从组合实验一键创建",
                     {"label": "去前向模拟", "page": "paper"}))

    # 备份
    try:
        from storage.backup import list_backups
        backups = list_backups()
    except Exception:  # noqa: BLE001
        backups = []
    backup_today = bool(backups and backups[0]["created_at"][:10] == today_text)
    caps.append(_cap("backup", "数据库备份", "每日 16:00 自动备份并可做恢复演练，也可随时手动备份",
                     "ready" if backups else "attention", f"最近备份 {backups[0]['created_at'][:16]}" if backups else "尚无备份",
                     {"label": "去备份", "page": "overview", "view": "ops", "opsTab": "backup"}))
    if not backups:
        steps.append({"priority": 5, "text": "做一次数据库备份并演练恢复", "page": "overview", "view": "ops", "opsTab": "backup"})

    report_dir = Path(os.getenv("EXECUTION_REPORT_DIR") or "data/app/execution_reports")
    orders_today = 0
    reconciled_today = False
    if service is not None:
        try:
            orders_today = len(service.orders({"date": today_text, "limit": "500"})["orders"])
        except Exception:  # noqa: BLE001
            orders_today = 0
        last = service.last_reconcile
        reconciled_today = bool(last and datetime.fromtimestamp(last["checked_at"]).date() == today)
    flow = [
        {"phase": "盘前", "items": [
            {"text": "更新今日榜单", "done": archived, "page": "market", "mode": "scan"},
            {"text": "同步同花顺账户", "done": bool(snap and age is not None and age < 60), "page": "settings"},
            {"text": "期货通道对账核实", "done": reconciled_today, "page": "trade", "tradeView": "futures", "futuresTab": "trade"},
        ]},
        {"phase": "盘中", "items": [
            {"text": "查看推荐买入并核对委托", "done": buys > 0 and bool(snap), "page": "trade", "tradeView": "stock"},
            {"text": "期货：规则信号 / 调仓计划 / 下单", "done": orders_today > 0, "page": "trade", "tradeView": "futures", "futuresTab": "strategy"},
            {"text": "处理待确认事件", "done": service is not None and not unack, "page": "overview", "view": "ops"},
        ]},
        {"phase": "盘后", "items": [
            {"text": "执行日报归档（15:30 自动）", "done": (report_dir / f"{today_text}.md").exists(), "page": "trade", "tradeView": "futures", "futuresTab": "archive"},
            {"text": "数据库备份（16:00 自动）", "done": backup_today, "page": "overview", "view": "ops", "opsTab": "backup"},
        ]},
    ]
    steps.sort(key=lambda item: item["priority"])
    return {"ok": True, "date": today_text, "capabilities": caps, "next_steps": steps[:5], "flow": flow,
            "summary": {state: sum(1 for c in caps if c["state"] == state) for state in STATE_RANK}}
