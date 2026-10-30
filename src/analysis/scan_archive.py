from __future__ import annotations

import json
import os
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

SHANGHAI = ZoneInfo("Asia/Shanghai")
SCHEDULE_HOUR = 8
DAILY_POOLS = ("gainers", "losers")
ARCHIVED_STATUSES = {"finished"}
_LOCK = threading.Lock()


def archive_root() -> Path:
    return Path(os.getenv("MARKET_SCAN_ARCHIVE_DIR", "data/app/market_scans"))


def shanghai_today() -> date:
    return datetime.now(SHANGHAI).date()


def archive_path(pool: str, day: date) -> Path:
    return archive_root() / pool / f"{day.isoformat()}.json"


def has_archive(pool: str, day: date | None = None) -> bool:
    return archive_path(pool, day or shanghai_today()).is_file()


def save_archive(snapshot_dict: dict) -> Path | None:
    """只归档完整完成的一轮结果；未完成、失败或行情源不可用的轮次不落盘。"""
    if snapshot_dict.get("status") not in ARCHIVED_STATUSES or not snapshot_dict.get("pool"):
        return None
    day = shanghai_today()
    path = archive_path(snapshot_dict["pool"], day)
    payload = {**snapshot_dict, "archived_at": datetime.now(SHANGHAI).isoformat(), "archived_date": day.isoformat()}
    with _LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_suffix(".json.tmp")
        temp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(temp, path)
    return path


def load_latest_archive(pool: str) -> dict | None:
    """返回该股票池最近一次归档；没有归档或文件损坏时返回 None。"""
    directory = archive_root() / pool
    if not directory.is_dir():
        return None
    candidates = sorted(directory.glob("????-??-??.json"), reverse=True)
    for path in candidates:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(payload, dict) and payload.get("pool") == pool and isinstance(payload.get("top_results"), list):
            return payload
    return None


def next_schedule_time(now: datetime | None = None) -> datetime:
    now = now or datetime.now(SHANGHAI)
    target = now.replace(hour=SCHEDULE_HOUR, minute=0, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    while target.weekday() >= 5:
        target += timedelta(days=1)
    return target


def is_due(pool: str, now: datetime | None = None) -> bool:
    now = now or datetime.now(SHANGHAI)
    return now.weekday() < 5 and now.hour >= SCHEDULE_HOUR and not has_archive(pool, now.date())


class DailyScanScheduler(threading.Thread):
    """每个交易日 08:00（上海时间）按顺序计算涨幅/跌幅股票池；已有当日归档则跳过。"""

    def __init__(self, scanner, *, algorithm: str = "robust_ensemble", top_n: int = 10,
                 pools: tuple[str, ...] = DAILY_POOLS, poll_seconds: float = 2.0, run_timeout: float = 3600.0,
                 retry_seconds: float = 30 * 60) -> None:
        super().__init__(name="market-scan-daily", daemon=True)
        self._scanner = scanner
        self._algorithm = algorithm
        self._top_n = top_n
        self._pools = pools
        self._poll_seconds = poll_seconds
        self._run_timeout = run_timeout
        self._retry_seconds = retry_seconds
        self._stop = threading.Event()
        self.last_run_at: str = ""
        self.last_error: str = ""

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:
        while not self._stop.is_set():
            try:
                self.run_due_pools()
            except Exception as exc:  # 定时任务不能因单次异常退出
                self.last_error = str(exc)
            if any(is_due(pool) for pool in self._pools):
                # 行情源暂不可用或本轮失败时未落盘，稍后重试，直到当日成功为止。
                wait = self._retry_seconds
            else:
                wait = max(30.0, (next_schedule_time() - datetime.now(SHANGHAI)).total_seconds())
            self._stop.wait(wait)

    def run_due_pools(self) -> list[str]:
        completed = []
        for pool in self._pools:
            if self._stop.is_set() or not is_due(pool):
                continue
            snapshot = self._scanner.snapshot()
            if snapshot.running:
                self._wait_idle()
            self._scanner.start(self._algorithm, self._top_n, pool=pool, force=True)
            if self._wait_idle():
                completed.append(pool)
            self.last_run_at = datetime.now(SHANGHAI).strftime("%Y-%m-%d %H:%M:%S")
        return completed

    def _wait_idle(self) -> bool:
        deadline = time.monotonic() + self._run_timeout
        while time.monotonic() < deadline and not self._stop.is_set():
            if not self._scanner.snapshot().running:
                return True
            self._stop.wait(self._poll_seconds)
        return False


def start_daily_scan_scheduler(scanner) -> DailyScanScheduler | None:
    if os.getenv("MARKET_SCAN_DAILY", "1").strip().lower() in {"0", "false", "off"}:
        return None
    scheduler = DailyScanScheduler(scanner)
    scheduler.start()
    return scheduler
