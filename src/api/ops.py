"""运行健康汇总（OPS-02 / UI-01）：分别检查数据库、执行层、CTP sidecar、榜单调度、研究工作进程、
后台观察、市场环境缓存与同花顺只读桥，而不是只看网页能否打开。只读，不触发任何任务。"""
from __future__ import annotations

import os
import shutil
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from storage.connection import connect_database, resolve_database_path

STATE_ORDER = {"ok": 0, "unknown": 1, "warning": 2, "critical": 3}


def _item(key: str, label: str, state: str, summary: str, detail: dict | None = None) -> dict:
    return {"key": key, "label": label, "state": state, "summary": summary, "detail": detail or {}}


def build_ops_health(server) -> dict:
    items = [_check_database()]
    service = getattr(server, "execution_service", None)
    items.extend(_check_execution(service))
    items.append(_check_execution_scheduler(getattr(server, "execution_scheduler", None)))
    items.append(_check_alerts(service))
    items.append(_check_backups())
    items.append(_check_capacity())
    items.append(_check_scheduler(getattr(server, "daily_scan_scheduler", None)))
    items.append(_check_bars_refresh(getattr(server, "daily_bars_refresher", None)))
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


def _check_execution_scheduler(scheduler) -> dict:
    if scheduler is None:
        return _item("execution_scheduler", "交易时段调度", "unknown", "未启动（EXECUTION_SCHEDULER=0 或非 Web 进程）")
    status = scheduler.status()
    if not status["alive"]:
        return _item("execution_scheduler", "交易时段调度", "critical", "线程已退出", status)
    failed = [run for run in status["runs"].values() if not run.get("ok")]
    if failed or status["last_error"]:
        return _item("execution_scheduler", "交易时段调度", "warning", f"最近失败：{status['last_error'][:160]}", status)
    done = [f"{run['label']} {run['at']}" for run in status["runs"].values() if run.get("ok")]
    return _item("execution_scheduler", "交易时段调度", "ok",
                 ("今日已完成：" + "；".join(done)) if done else "运行中；盘前 08:45 对账、15:30 日报归档、16:00 备份", status)


def _check_alerts(service) -> dict:
    if service is None:
        return _item("alerts", "告警推送", "unknown", "执行服务未初始化")
    data = service.alerts()
    settings, status = data["alerts"], data["status"]
    if not settings.get("enabled"):
        return _item("alerts", "告警推送", "unknown", "未启用 webhook 推送；事件仍在页面内可见", data)
    if status.get("last_error"):
        return _item("alerts", "告警推送", "warning", f"最近推送失败：{status['last_error']}（成功 {status['delivered']} / 失败 {status['failed']}）", data)
    return _item("alerts", "告警推送", "ok", f"已启用（≥{settings['min_severity']}），成功 {status['delivered']} 次", data)


def _check_backups() -> dict:
    try:
        from storage.backup import list_backups
        backups = list_backups()
    except Exception as exc:  # noqa: BLE001
        return _item("backups", "数据库备份", "warning", f"无法读取备份目录：{exc}")
    if not backups:
        return _item("backups", "数据库备份", "warning", "尚无备份；可在运行与风险页立即备份，调度器每日 16:00 自动备份")
    latest = backups[0]
    try:
        age_hours = (datetime.now(timezone.utc) - datetime.fromisoformat(latest["created_at"])).total_seconds() / 3600
    except (TypeError, ValueError):
        age_hours = None
    verified = "已演练" if latest.get("verified_at") else "未演练"
    if age_hours is not None and age_hours > 48:
        return _item("backups", "数据库备份", "warning", f"最近备份已超过 {int(age_hours)} 小时（{latest['name']}，{verified}）", latest)
    return _item("backups", "数据库备份", "ok", f"{latest['created_at'][:16]} · {latest['size'] // 1024} KB · 完整性 {latest['integrity']} · {verified}", latest)


def _check_capacity() -> dict:
    db_path = resolve_database_path()
    data_dir = Path("data")
    db_size = db_path.stat().st_size if db_path.exists() else 0
    data_size = _dir_size(data_dir)
    try:
        usage = shutil.disk_usage(data_dir if data_dir.exists() else Path("."))
        free_gb = usage.free / 1e9
    except OSError:
        free_gb = None
    detail = {"database_bytes": db_size, "data_bytes": data_size, "free_bytes": None if free_gb is None else int(free_gb * 1e9)}
    summary = f"数据库 {db_size / 1e6:.1f} MB，data/ 共 {data_size / 1e6:.0f} MB，磁盘可用 {'--' if free_gb is None else f'{free_gb:.1f} GB'}"
    if free_gb is not None and free_gb < 2:
        return _item("capacity", "存储容量", "critical", summary + "；磁盘不足，关键写入可能失败", detail)
    if (free_gb is not None and free_gb < 10) or db_size > 2e9:
        return _item("capacity", "存储容量", "warning", summary, detail)
    return _item("capacity", "存储容量", "ok", summary, detail)


def _dir_size(path: Path) -> int:
    total = 0
    if not path.exists():
        return 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += (Path(root) / name).stat().st_size
            except OSError:
                continue
    return total


# ---------- 数据健康（DATA-06） ----------
def build_data_health(server=None) -> dict:
    items = [_data_bars(getattr(server, "daily_bars_refresher", None)), _data_scans(), _data_regime(), _data_raw(),
             _data_industries(), _data_paper()]
    overall = max((item["state"] for item in items), key=lambda state: STATE_ORDER.get(state, 1))
    return {"ok": True, "checked_at": datetime.now(timezone.utc).isoformat(), "overall": overall, "items": items}


def _data_bars(refresher=None) -> dict:
    try:
        from data.bar_cache import cache_status
        status = cache_status()
    except sqlite3.Error as exc:
        return _item("daily_bars", "本地日线库", "critical", f"读取失败：{exc}")
    schedule = refresher.status()["schedule"] if refresher else "未启动"
    if not status["bars"]:
        return _item("daily_bars", "本地日线库", "attention" if False else "unknown",
                     f"尚无缓存；首次分析或榜单会实时抓取并写入，之后每个交易日 {schedule} 刷新", status)
    state = "ok" if status["fresh"] else "warning"
    summary = (f"{status['symbols']} 只标的 {status['bars']} 条前复权日线，截至 {status['last_trade_date']}"
               f"（期望 {status['expected_last_trading_day']}）；{'新鲜，分析直接读本地' if status['fresh'] else '已过期，使用时会实时补抓'}；每日 {schedule} 刷新")
    return _item("daily_bars", "本地日线库", state, summary, status)


def _data_scans() -> dict:
    root = Path(os.getenv("MARKET_SCAN_ARCHIVE_DIR") or "data/app/market_scans")
    if not root.exists():
        return _item("market_scans", "榜单归档", "unknown", "尚无榜单归档目录")
    pools = {}
    for pool_dir in sorted(root.iterdir()):
        if pool_dir.is_dir():
            dates = sorted(p.stem for p in pool_dir.glob("*.json"))
            if dates:
                pools[pool_dir.name] = {"count": len(dates), "latest": dates[-1]}
    if not pools:
        return _item("market_scans", "榜单归档", "unknown", "尚无归档结果")
    latest = max(info["latest"] for info in pools.values())
    today = datetime.now(timezone.utc).date().isoformat()
    state = "ok" if latest >= today else "warning"
    summary = "；".join(f"{pool} {info['count']} 份，最新 {info['latest']}" for pool, info in pools.items())
    return _item("market_scans", "榜单归档", state, summary, pools)


def _data_regime() -> dict:
    try:
        from analysis.regime import cached_market_regime, market_regime_error
        regime = cached_market_regime()
        error = market_regime_error()
    except Exception as exc:  # noqa: BLE001
        return _item("regime", "市场环境数据", "warning", f"读取失败：{exc}")
    if regime is None:
        return _item("regime", "市场环境数据", "warning" if error else "unknown", f"缓存为空{('：' + error) if error else ''}")
    return _item("regime", "市场环境数据", "ok", f"沪深300 截至 {regime.as_of}，{regime.code}（缓存 15 分钟）")


def _data_raw() -> dict:
    root = Path(os.getenv("PUBLIC_DATA_RAW_DIR") or "data/raw/http")
    if not root.exists():
        return _item("raw_http", "原始行情归档", "unknown", "尚无原始响应归档")
    size = _dir_size(root)
    latest = 0.0
    files = 0
    for dirpath, _dirs, names in os.walk(root):
        for name in names:
            files += 1
            try:
                latest = max(latest, (Path(dirpath) / name).stat().st_mtime)
            except OSError:
                continue
    when = datetime.fromtimestamp(latest).strftime("%Y-%m-%d %H:%M") if latest else "--"
    return _item("raw_http", "原始行情归档", "ok", f"{files} 个文件，{size / 1e6:.0f} MB，最近写入 {when}", {"files": files, "bytes": size})


def _data_industries() -> dict:
    path = Path("data/cache/industries.json")
    if not path.exists():
        return _item("industries", "行业分类缓存", "unknown", "尚未缓存")
    age_days = (datetime.now(timezone.utc).timestamp() - path.stat().st_mtime) / 86400
    return _item("industries", "行业分类缓存", "ok" if age_days < 30 else "warning",
                 f"更新于 {datetime.fromtimestamp(path.stat().st_mtime).strftime('%Y-%m-%d')}（{int(age_days)} 天前）")


def _data_paper() -> dict:
    try:
        from research.paper import list_sessions
        sessions = list_sessions()
    except Exception as exc:  # noqa: BLE001
        return _item("paper", "前向模拟会话", "warning", f"读取失败：{str(exc)[:120]}")
    if not sessions:
        return _item("paper", "前向模拟会话", "unknown", "没有前向模拟会话")
    errors = [s for s in sessions if s.get("error")]
    return _item("paper", "前向模拟会话", "warning" if errors else "ok",
                 f"{len(sessions)} 个会话，{len(errors)} 个有错误记录", {"sessions": len(sessions), "errors": len(errors)})


# ---------- 实盘就绪检查（阶段 C 验收清单） ----------
def build_live_readiness(server) -> dict:
    service = getattr(server, "execution_service", None)
    items: list[dict] = []

    def add(key, label, ok, summary, *, blocking=True):
        items.append({"key": key, "label": label, "ok": bool(ok), "blocking": blocking, "summary": summary})

    venv = Path(".venv-ctp/bin/python")
    add("tqsdk", "tqsdk 运行环境", venv.exists(), ".venv-ctp 已建立" if venv.exists() else "未建立：运行 PIP_INDEX_URL=https://pypi.org/simple bash scripts/ctp_setup.sh")
    health = None
    try:
        from execution.ctp_gateway import CtpGateway
        health = CtpGateway().health()
    except Exception as exc:  # noqa: BLE001
        add("sidecar", "CTP sidecar", False, f"不可达：{exc}")
    if health is not None:
        if health.get("error"):
            add("sidecar", "CTP sidecar", False, f"已启动但报错：{health['error']}")
        else:
            add("sidecar", "CTP sidecar", bool(health.get("ready")), f"就绪，模式 {health.get('mode')}" if health.get("ready") else "登录中")
    if service is None:
        add("service", "执行服务", False, "未初始化")
        return {"ok": True, "ready": False, "items": items, "blocking": [i["key"] for i in items if not i["ok"] and i["blocking"]]}
    limits = service.limits()
    add("limits", "风控限额", not limits["defaults"], f"已保存 v{limits['revision']}" if not limits["defaults"] else "仍是默认值，实盘前必须由你保存")
    halt = service.halt_state()
    add("halt", "暂停状态", not halt["halted"], f"已暂停：{halt['reason']}" if halt["halted"] else "未暂停")
    add("executor", "执行权", service.executor_role == "primary", "本实例持有执行锁" if service.executor_role == "primary" else "本实例为只读备用实例")
    strategies = service.strategies()
    active = strategies["summary"]["active_count"]
    add("strategies", "启用策略", active > 0, f"{active} 个策略启用" if active else "没有启用的策略；可手工下单，但策略归属与预算不生效", blocking=False)
    add("budget", "预算与权益", not strategies["summary"]["over_allocated"],
        "策略预算合计未超过账户权益" if not strategies["summary"]["over_allocated"] else "策略预算合计超过账户权益", blocking=False)
    try:
        from storage.backup import list_backups
        backups = list_backups()
    except Exception:  # noqa: BLE001
        backups = []
    fresh = False
    if backups:
        try:
            fresh = (datetime.now(timezone.utc) - datetime.fromisoformat(backups[0]["created_at"])).total_seconds() < 48 * 3600
        except (TypeError, ValueError):
            fresh = False
    add("backup", "数据库备份", fresh, "48 小时内有备份" if fresh else "没有 48 小时内的备份", blocking=False)
    holidays = service.holidays()["holidays"]
    add("holidays", "交易日历", bool(holidays), f"已登记 {len(holidays)} 天节假日" if holidays else "未登记节假日，调度器按周一至周五运行", blocking=False)
    from execution import operators as operator_registry
    add("operators", "操作员分权", operator_registry.gating_enabled(), "已配置操作员令牌/角色" if operator_registry.gating_enabled() else "未配置，任何同源页面都可下单", blocking=False)
    alerts = service.alerts()["alerts"]
    add("alerts", "告警推送", bool(alerts.get("enabled")), "已启用 webhook 推送" if alerts.get("enabled") else "未启用，异常只在页面可见", blocking=False)
    reconcile = service.last_reconcile
    add("reconcile", "对账核实", bool(reconcile and reconcile.get("ok")),
        "最近一次对账无未核实委托" if reconcile and reconcile.get("ok") else ("最近对账存在未核实委托" if reconcile else "尚未对账；连接 CTP 后自动执行"),
        blocking=bool(reconcile and not reconcile.get("ok")))
    blocking = [item["key"] for item in items if not item["ok"] and item["blocking"]]
    warnings = [item["key"] for item in items if not item["ok"] and not item["blocking"]]
    return {"ok": True, "ready": not blocking, "blocking": blocking, "warnings": warnings, "items": items,
            "checked_at": datetime.now(timezone.utc).isoformat()}


def _check_bars_refresh(refresher) -> dict:
    if refresher is None:
        return _item("bars_refresh", "日线库刷新", "unknown", "未启动（DAILY_BARS_REFRESH=0 或非 Web 进程）")
    status = refresher.status()
    if not status["alive"]:
        return _item("bars_refresh", "日线库刷新", "critical", "线程已退出", status)
    if status["running"]:
        return _item("bars_refresh", "日线库刷新", "ok", "正在刷新本地日线库", status)
    if status["last_error"]:
        return _item("bars_refresh", "日线库刷新", "warning", f"最近失败：{status['last_error'][:160]}", status)
    summary = status.get("last_summary") or {}
    if summary:
        return _item("bars_refresh", "日线库刷新", "ok",
                     f"{summary['finished_at']} 刷新 {summary['refreshed']}/{summary['targets']} 个标的（失败 {summary['failed_count']}）；每日 {status['schedule']}", status)
    return _item("bars_refresh", "日线库刷新", "ok", f"运行中；每个交易日 {status['schedule']} 刷新最近使用过的标的、持仓与自选", status)
