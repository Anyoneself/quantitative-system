"""交易时段调度（OPS-01）：盘前对账核实、收盘后日报归档、日终备份。

与 analysis.scan_archive.DailyScanScheduler 同一模式：守护线程、Event 停止、到点检查幂等（已有当日产物则跳过）、
失败记录到 last_error 并稍后重试。只处理执行层自己的任务，不触发任何委托；上海时间、周一至周五，不含节假日历。
"""
from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

SHANGHAI = ZoneInfo("Asia/Shanghai")
DEFAULT_REPORT_DIR = Path("data/app/execution_reports")
TASKS = (
    ("pre_open_reconcile", "盘前对账核实", (8, 45)),
    ("post_close_report", "收盘后日报归档", (15, 30)),
    ("daily_backup", "日终数据库备份", (16, 0)),
)


class ExecutionScheduler(threading.Thread):
    def __init__(self, service, *, report_dir: Path | None = None, retry_seconds: float = 30 * 60) -> None:
        super().__init__(name="execution-scheduler", daemon=True)
        self._service = service
        self._report_dir = report_dir or Path(os.getenv("EXECUTION_REPORT_DIR") or DEFAULT_REPORT_DIR)
        self._retry_seconds = retry_seconds
        self._strategy_interval = float(os.getenv("EXECUTION_STRATEGY_INTERVAL", "60"))
        self._stop = threading.Event()
        self.last_run_at: str = ""
        self.last_error: str = ""
        self.runs: dict[str, dict] = {}

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:
        while not self._stop.is_set():
            try:
                self.run_due_tasks()
            except Exception as exc:  # noqa: BLE001 - 调度线程不能因单次异常退出
                self.last_error = str(exc)
            if self.in_session():
                try:
                    summary = self._service.run_strategies(trigger="scheduled")
                    self.runs["strategy_run"] = {"date": self._now().strftime("%Y-%m-%d"), "at": self._now().strftime("%H:%M:%S"),
                                                 "ok": True, "label": "盘中规则求值",
                                                 "detail": {"evaluated": summary["evaluated"], "signals": summary["signals"]}}
                except Exception as exc:  # noqa: BLE001
                    self.runs["strategy_run"] = {"date": None, "at": self._now().strftime("%H:%M:%S"), "ok": False,
                                                 "label": "盘中规则求值", "error": str(exc)[:200]}
                self._stop.wait(self._strategy_interval)
                continue
            wait = self._retry_seconds if any(self.is_due(key) for key, _, _ in TASKS) else self._seconds_until_next()
            self._stop.wait(max(30.0, min(wait, 300.0)))

    def in_session(self) -> bool:
        """日盘交易时段（09:00-15:00，上海时间，交易日）；夜盘不自动求值，避免无行情时误判。"""
        now = self._now()
        return self._is_trading_day(now) and (9, 0) <= (now.hour, now.minute) < (15, 0)

    # ---------- 到期判断 ----------
    def _now(self) -> datetime:
        return datetime.now(SHANGHAI)

    def _is_trading_day(self, day: datetime) -> bool:
        if day.weekday() >= 5:
            return False
        try:
            return not self._service.is_holiday(day.strftime("%Y-%m-%d"))
        except Exception:  # noqa: BLE001 - 日历读取失败时按工作日处理
            return True

    def is_due(self, key: str) -> bool:
        now = self._now()
        if not self._is_trading_day(now):
            return False
        hour, minute = next(when for k, _, when in TASKS if k == key)
        if (now.hour, now.minute) < (hour, minute):
            return False
        today = now.strftime("%Y-%m-%d")
        if key == "post_close_report":
            return not (self._report_dir / f"{today}.md").exists()
        if key == "daily_backup":
            from storage.backup import latest_backup_date
            return latest_backup_date() != today
        last = self.runs.get(key, {}).get("date")
        return last != today

    def _seconds_until_next(self) -> float:
        now = self._now()
        candidates = []
        for _, _, (hour, minute) in TASKS:
            target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            while target <= now or not self._is_trading_day(target):
                target += timedelta(days=1)
            candidates.append((target - now).total_seconds())
        return min(candidates)

    # ---------- 任务 ----------
    def run_due_tasks(self) -> list[str]:
        completed = []
        for key, label, _ in TASKS:
            if self._stop.is_set() or not self.is_due(key):
                continue
            started = self._now()
            try:
                detail = getattr(self, f"_task_{key}")()
                self.runs[key] = {"date": started.strftime("%Y-%m-%d"), "at": started.strftime("%H:%M:%S"),
                                  "ok": True, "detail": detail, "label": label}
                completed.append(key)
                self.last_error = ""
            except Exception as exc:  # noqa: BLE001
                self.runs[key] = {"date": None, "at": started.strftime("%H:%M:%S"), "ok": False,
                                  "error": str(exc)[:300], "label": label}
                self.last_error = f"{label}：{str(exc)[:200]}"
            self.last_run_at = started.strftime("%Y-%m-%d %H:%M:%S")
        return completed

    def _task_pre_open_reconcile(self) -> dict:
        result = self._service.reconcile(trigger="scheduled")
        return {"ok": result["ok"], "unverified": len(result["unverified"]), "external": len(result["external"])}

    def _task_post_close_report(self) -> dict:
        today = self._now().strftime("%Y-%m-%d")
        report = self._service.daily_report({"date": today})["report"]
        self._report_dir.mkdir(parents=True, exist_ok=True)
        (self._report_dir / f"{today}.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        (self._report_dir / f"{today}.md").write_text(report["markdown"], encoding="utf-8")
        snapshot = self._service.record_account_snapshot(source="scheduled")["snapshot"]
        return {"path": str(self._report_dir / f"{today}.md"), "orders": report["orders_total"], "fills": report["fills_total"],
                "balance": snapshot["balance"]}

    def _task_daily_backup(self) -> dict:
        from storage.backup import create_backup
        record = create_backup(reason="scheduled")
        return {"name": record["name"], "size": record["size"], "integrity": record["integrity"]}

    def status(self) -> dict:
        return {"alive": self.is_alive(), "last_run_at": self.last_run_at, "last_error": self.last_error,
                "in_session": self.in_session(), "strategy_interval": self._strategy_interval,
                "runs": self.runs, "tasks": [{"key": k, "label": label, "at": f"{h:02d}:{m:02d}", "due": self.is_due(k)}
                                            for k, label, (h, m) in TASKS]}


def start_execution_scheduler(service) -> ExecutionScheduler | None:
    if os.getenv("EXECUTION_SCHEDULER", "1").strip().lower() in {"0", "false", "off"}:
        return None
    scheduler = ExecutionScheduler(service)
    scheduler.start()
    return scheduler
