"""每日日线刷新（默认交易日 07:50，上海时间）：把本地日线库更新到前一交易日，之后全天只读本地。

刷新范围：最近 30 天使用过的标的（库里已有）、同花顺快照里的持仓与自选股、config/stock_pool.txt。
与榜单定时计算一样是守护线程、到点幂等（当日成功后不重复）、失败后 30 分钟重试；状态供运行健康面板。
"""
from __future__ import annotations

import os
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

SHANGHAI = ZoneInfo("Asia/Shanghai")


class DailyBarsRefresher(threading.Thread):
    def __init__(self, *, bridge=None, hour: int = 7, minute: int = 50, retry_seconds: float = 30 * 60,
                 pause_seconds: float = 0.2) -> None:
        super().__init__(name="daily-bars-refresh", daemon=True)
        self._bridge = bridge
        self._hour, self._minute = hour, minute
        self._retry_seconds = retry_seconds
        self._pause_seconds = pause_seconds
        self._stop = threading.Event()
        self.running = False
        self.last_run_at: str = ""
        self.last_success_date: str = ""
        self.last_error: str = ""
        self.last_summary: dict = {}
        self.after_refresh = None  # 刷新完成后的回调（如重算市场判断），失败只记录

    def stop(self) -> None:
        self._stop.set()

    def _now(self) -> datetime:
        return datetime.now(SHANGHAI)

    def _is_trading_day(self, day: datetime) -> bool:
        if day.weekday() >= 5:
            return False
        try:
            from data.bar_cache import _holidays
            return day.strftime("%Y-%m-%d") not in _holidays()
        except Exception:  # noqa: BLE001
            return True

    def is_due(self) -> bool:
        now = self._now()
        if not self._is_trading_day(now) or (now.hour, now.minute) < (self._hour, self._minute):
            return False
        return self.last_success_date != now.strftime("%Y-%m-%d")

    def _seconds_until_next(self) -> float:
        now = self._now()
        target = now.replace(hour=self._hour, minute=self._minute, second=0, microsecond=0)
        while target <= now or not self._is_trading_day(target):
            target += timedelta(days=1)
        return (target - now).total_seconds()

    def run(self) -> None:
        while not self._stop.is_set():
            if self.is_due():
                try:
                    self.refresh_now(trigger="scheduled")
                except Exception as exc:  # noqa: BLE001 - 定时任务不能因单次异常退出
                    self.last_error = str(exc)[:300]
            wait = self._retry_seconds if self.is_due() else self._seconds_until_next()
            self._stop.wait(max(30.0, min(wait, 3600.0)))

    def symbols(self) -> list[str]:
        from data.bar_cache import cached_symbols
        found: list[str] = []
        try:
            found.extend(cached_symbols())
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"读取已缓存标的失败：{exc}"
        snapshot = getattr(self._bridge, "snapshot", None) if self._bridge is not None else None
        for item in (snapshot or {}).get("positions", []) or []:
            if item.get("symbol"):
                found.append(str(item["symbol"]))
        watchlist = getattr(self._bridge, "watchlist", None) if self._bridge is not None else None
        for item in (watchlist or {}).get("items", []) or []:
            if isinstance(item, dict) and item.get("symbol"):
                found.append(str(item["symbol"]))
        pool = Path(os.getenv("STOCK_POOL_FILE") or "config/stock_pool.txt")
        if pool.exists():
            for line in pool.read_text(encoding="utf-8").splitlines():
                code = line.strip().split("#", 1)[0].strip()
                if code:
                    found.append(code)
        ordered: list[str] = []
        for symbol in found:
            if symbol not in ordered:
                ordered.append(symbol)
        return ordered

    def refresh_now(self, *, trigger: str = "manual", symbols: list[str] | None = None) -> dict:
        from data.source import fetch_bars
        if self.running:
            return {"ok": False, "error": "刷新正在进行中"}
        self.running = True
        started = self._now()
        targets = symbols if symbols is not None else self.symbols()
        refreshed, failed = 0, []
        try:
            for symbol in targets:
                if self._stop.is_set():
                    break
                try:
                    fetch_bars(symbol, refresh=True)
                    refreshed += 1
                except Exception as exc:  # noqa: BLE001
                    failed.append({"symbol": symbol, "error": str(exc)[:120]})
                time.sleep(self._pause_seconds)
            summary = {"trigger": trigger, "started_at": started.strftime("%Y-%m-%d %H:%M:%S"),
                       "finished_at": self._now().strftime("%Y-%m-%d %H:%M:%S"), "targets": len(targets),
                       "refreshed": refreshed, "failed": failed[:50], "failed_count": len(failed)}
            self.last_summary = summary
            self.last_run_at = summary["finished_at"]
            if targets and refreshed == 0:
                self.last_error = f"全部 {len(targets)} 个标的刷新失败"
            else:
                self.last_error = ""
                self.last_success_date = started.strftime("%Y-%m-%d")
            if self.after_refresh is not None:
                try:
                    self.after_refresh()
                    summary["after_refresh"] = "ok"
                except Exception as exc:  # noqa: BLE001
                    summary["after_refresh"] = f"失败：{str(exc)[:120]}"
            return {"ok": True, **summary}
        finally:
            self.running = False

    def status(self) -> dict:
        return {"alive": self.is_alive(), "running": self.running, "last_run_at": self.last_run_at,
                "last_success_date": self.last_success_date, "last_error": self.last_error, "last_summary": self.last_summary,
                "schedule": f"{self._hour:02d}:{self._minute:02d}", "due": self.is_due()}


def start_daily_bars_refresher(bridge=None) -> DailyBarsRefresher | None:
    if os.getenv("DAILY_BARS_REFRESH", "1").strip().lower() in {"0", "false", "off"}:
        return None
    hour, minute = (os.getenv("DAILY_BARS_REFRESH_TIME", "07:50") + ":0").split(":")[:2]
    refresher = DailyBarsRefresher(bridge=bridge, hour=int(hour), minute=int(minute))
    refresher.start()
    return refresher
