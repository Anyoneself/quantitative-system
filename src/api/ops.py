"""运行健康汇总（OPS-02 / UI-01）：分别检查数据库、执行层、CTP sidecar、榜单调度、研究工作进程、
后台观察、市场环境缓存与同花顺只读桥，而不是只看网页能否打开。只读，不触发任何任务。"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

from storage.connection import connect_database

STATE_ORDER = {"ok": 0, "unknown": 1, "warning": 2, "critical": 3}


def _item(key: str, label: str, state: str, summary: str, detail: dict | None = None) -> dict:
    return {"key": key, "label": label, "state": state, "summary": summary, "detail": detail or {}}


def build_ops_health(server) -> dict:
    items = [_check_database()]
    service = getattr(server, "execution_service", None)
    items.extend(_check_execution(service))
    items.append(_check_scheduler(getattr(server, "daily_scan_scheduler", None)))
    items.append(_check_research(getattr(server, "research_workbench", None)))
    items.append(_check_observers())
    items.append(_check_regime())
    items.append(_check_bridge(getattr(server, "desktop_bridge", None)))
    overall = max((item["state"] for item in items), key=lambda state: STATE_ORDER.get(state, 1))
    return {"ok": True, "checked_at": datetime.now(timezone.utc).isoformat(), "overall": overall, "items": items}


def _check_database() -> dict:
    try:
        connection = connect_database()
        try:
            connection.execute("SELECT 1").fetchone()
            version = connection.execute("SELECT MAX(version) AS v FROM schema_migrations").fetchone()["v"]
        finally:
            connection.close()
        return _item("database", "数据库", "ok", f"SQLite 可读写，迁移版本 {version}", {"migration": version})
    except sqlite3.Error as exc:
        return _item("database", "数据库", "critical", f"数据库不可用：{exc}")


def _check_execution(service) -> list[dict]:
    if service is None:
        return [_item("execution", "执行层", "critical", "执行服务未初始化")]
    summary = service.ops_summary()
    status = summary["status"]
    counts = summary.get("counts", {})
    state = "ok"
    notes = []
    if summary.get("storage_error"):
        state = "critical"
        notes.append(f"执行档案不可写：{summary['storage_error']}")
    if counts.get("unknown_orders"):
        state = "critical"
        notes.append(f"{counts['unknown_orders']} 笔委托结果未知，需查询核实")
    if status.get("halted"):
        state = max(state, "warning", key=lambda s: STATE_ORDER[s])
        notes.append(f"已暂停新增委托：{status.get('halt_reason') or '人工暂停'}")
    if counts.get("unacknowledged_critical"):
        state = "critical"
        notes.append(f"{counts['unacknowledged_critical']} 条严重事件未确认")
    elif counts.get("unacknowledged_warning"):
        state = max(state, "warning", key=lambda s: STATE_ORDER[s])
        notes.append(f"{counts['unacknowledged_warning']} 条警告事件未确认")
    channel = "CTP 真实通道" if status.get("live") else "本地模拟执行器"
    summary_text = f"{channel}，{'已连接' if status.get('connected') else '未连接'}；未完成委托 {counts.get('open_orders', 0)} 笔"
    if notes:
        summary_text += "；" + "；".join(notes)
    items = [_item("execution", "执行层", state, summary_text, {"status": status, "counts": counts})]
    if status.get("live"):
        gateway = service.gateway
        try:
            health = gateway.health()
            if health.get("error"):
                items.append(_item("ctp_sidecar", "CTP sidecar", "critical", f"网关报错：{health['error']}", health))
            elif not health.get("ready"):
                items.append(_item("ctp_sidecar", "CTP sidecar", "warning", "网关尚未就绪（登录中）", health))
            else:
                items.append(_item("ctp_sidecar", "CTP sidecar", "ok", f"就绪，模式 {health.get('mode', '?')}", health))
        except Exception as exc:  # noqa: BLE001 - 展示用
            items.append(_item("ctp_sidecar", "CTP sidecar", "critical", f"不可达：{exc}"))
    else:
        items.append(_item("ctp_sidecar", "CTP sidecar", "unknown", "未连接真实通道，未检查"))
    items.append(_check_reconcile(summary.get("last_reconcile"), summary.get("last_recovery")))
    return items


def _check_reconcile(reconcile: dict | None, recovery: dict | None) -> dict:
    if reconcile is None:
        note = ""
        if recovery and recovery.get("restored"):
            note = f"；模拟盘已按档案恢复（成交 {recovery.get('fills', 0)} 笔，挂单 {recovery.get('open_orders', 0)} 笔）"
        return _item("reconcile", "对账核实", "unknown", "本次运行尚未对账；连接 CTP 后会自动对账，也可在期货交易页手动触发" + note,
                     {"recovery": recovery})
    unverified = len(reconcile.get("unverified", []))
    external = len(reconcile.get("external", []))
    differences = len(reconcile.get("position_differences", []))
    when = datetime.fromtimestamp(reconcile["checked_at"]).strftime("%H:%M:%S")
    if unverified:
        return _item("reconcile", "对账核实", "critical", f"{when} 仍有 {unverified} 笔结果未知的委托未核实"
                     + ("，已自动暂停新增" if reconcile.get("auto_halted") else ""), reconcile)
    if external or differences:
        return _item("reconcile", "对账核实", "warning", f"{when} 外部委托 {external} 笔，持仓差异 {differences} 个合约，请人工处理", reconcile)
    return _item("reconcile", "对账核实", "ok", f"{when} 档案与通道一致（核实 {len(reconcile.get('resolved', []))} 笔）", reconcile)


def _check_scheduler(scheduler) -> dict:
    if scheduler is None:
        return _item("daily_scan", "榜单定时计算", "unknown", "未启动（MARKET_SCAN_DAILY=0 或非 Web 进程）")
    alive = scheduler.is_alive()
    last_run = getattr(scheduler, "last_run_at", "") or "尚未运行"
    error = getattr(scheduler, "last_error", "")
    if not alive:
        return _item("daily_scan", "榜单定时计算", "critical", f"线程已退出；最近运行 {last_run}", {"last_error": error})
    if error:
        return _item("daily_scan", "榜单定时计算", "warning", f"最近一次失败：{error[:160]}；最近运行 {last_run}",
                     {"last_error": error})
    return _item("daily_scan", "榜单定时计算", "ok", f"运行中；最近运行 {last_run}")


def _check_research(workbench) -> dict:
    if workbench is None:
        return _item("research_worker", "研究工作进程", "unknown", "未初始化")
    error = getattr(workbench, "worker_error", None)
    if error:
        return _item("research_worker", "研究工作进程", "warning", str(error)[:200])
    return _item("research_worker", "研究工作进程", "ok", "无错误记录")


def _check_observers() -> dict:
    try:
        from storage.research_repository import list_observers
        observers = list_observers()
    except Exception as exc:  # noqa: BLE001
        return _item("observers", "后台观察", "warning", f"无法读取观察配置：{exc}")
    enabled = [item for item in observers if item.get("enabled")]
    failed = [item for item in enabled if item.get("error")]
    if failed:
        return _item("observers", "后台观察", "warning", f"{len(failed)}/{len(enabled)} 个观察器报错",
                     {"errors": [{"session_id": i["session_id"], "error": i["error"]} for i in failed]})
    return _item("observers", "后台观察", "ok", f"{len(enabled)} 个观察器启用" if enabled else "没有启用的观察器")


def _check_regime() -> dict:
    try:
        from analysis.regime import cached_market_regime, market_regime_error
        regime = cached_market_regime()
        error = market_regime_error()
    except Exception as exc:  # noqa: BLE001
        return _item("market_regime", "市场环境", "warning", f"读取失败：{exc}")
    if regime is None:
        return _item("market_regime", "市场环境", "warning" if error else "unknown",
                     f"缓存为空{('：' + error) if error else '，尚未读取'}")
    as_of = getattr(regime, "as_of", "") or ""
    return _item("market_regime", "市场环境", "ok", f"{getattr(regime, 'code', '')} · 截至 {as_of}")


def _check_bridge(bridge) -> dict:
    if bridge is None:
        return _item("desktop_bridge", "同花顺只读桥", "unknown", "未初始化")
    snapshot = getattr(bridge, "snapshot", None)
    error = getattr(bridge, "last_error", None)
    if error:
        return _item("desktop_bridge", "同花顺只读桥", "warning", f"最近读取失败：{str(error)[:160]}")
    if not snapshot:
        return _item("desktop_bridge", "同花顺只读桥", "unknown", "尚未同步账户快照（股票侧只读，不影响期货执行）")
    captured = snapshot.get("captured_at", "")
    try:
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(captured)).total_seconds()
    except (TypeError, ValueError):
        age = None
    if age is not None and age >= 60:
        return _item("desktop_bridge", "同花顺只读桥", "warning", f"快照已过期 {int(age)} 秒", {"captured_at": captured})
    return _item("desktop_bridge", "同花顺只读桥", "ok", f"快照 {captured}", {"captured_at": captured})
