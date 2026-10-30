from __future__ import annotations

import threading
import os
from pathlib import Path

from research.experiment import _code_hash
from research.paper import load_session, watch_session
from research.session_store import locked
from storage import research_repository as repository


class PaperObservers:
    def __init__(self):
        self._guard = threading.RLock()
        self._workers = {}
        self._closed = False
        self._ownership = locked(Path(os.environ.get("QUANT_RESEARCH_DIR", "data/research")), ".observers.lock")
        try:
            self._ownership.__enter__()
        except RuntimeError:
            self._ownership = None

    def restore(self) -> None:
        if self._ownership is None:
            return
        for record in repository.list_observers():
            if record["enabled"]:
                try:
                    self.start(record["session_id"], record["interval_seconds"], restoring=True)
                except (ValueError, LookupError, OSError, RuntimeError) as exc:
                    repository.save_observer(record["session_id"], False, record["interval_seconds"],
                                             record["code_hash"], str(exc)[:1000])

    def start(self, session_id: str, interval: int, *, restoring: bool = False) -> dict:
        if self._ownership is None:
            raise RuntimeError("另一个服务进程正在管理后台观察，请通过该进程操作。")
        if type(interval) is not int or not 60 <= interval <= 86400:
            raise ValueError("后台观察间隔需为 60 至 86400 秒。")
        state = load_session(session_id)
        code = _code_hash()
        if state["status"] == "PAUSED" or state["code_hash"] != code:
            raise ValueError("模拟已暂停或代码已改变，后台观察未启动。")
        with self._guard:
            if self._closed:
                raise RuntimeError("服务正在关闭，不能启动后台观察。")
            existing = self._workers.get(session_id)
            if existing and existing[0].is_alive():
                current = repository.get_observer(session_id)
                if not restoring and (not current["enabled"] or current["interval_seconds"] != interval):
                    raise RuntimeError("旧观察器尚在退出，请稍后重新开启。")
                return current
            record = repository.save_observer(session_id, True, interval, code)
            event = threading.Event()
            worker = threading.Thread(target=self._run, args=(session_id, interval, code, event),
                                      name=f"paper-{session_id[:8]}", daemon=True)
            self._workers[session_id] = (worker, event)
            worker.start()
            return record

    def stop(self, session_id: str) -> dict:
        if self._ownership is None:
            raise RuntimeError("另一个服务进程正在管理后台观察，请通过该进程操作。")
        load_session(session_id)
        current = repository.get_observer(session_id)
        with self._guard:
            record = repository.save_observer(session_id, False, current["interval_seconds"], _code_hash())
            if session_id in self._workers:
                self._workers[session_id][1].set()
            return record

    def _run(self, session_id, interval, code, event) -> None:
        try:
            watch_session(session_id, interval_seconds=interval, stop_event=event, emit=lambda _: None)
            if not event.is_set():
                repository.save_observer(session_id, False, interval, code, "观察器已退出，请核对会话状态后显式开启。")
        except RuntimeError as exc:
            # Another web process or the existing CLI observer may own .watch.lock.
            repository.save_observer(session_id, False, interval, code, str(exc)[:1000])
        except Exception as exc:
            repository.save_observer(session_id, False, interval, code, f"{type(exc).__name__}: {str(exc)[:1000]}")
        finally:
            with self._guard:
                self._workers.pop(session_id, None)

    def close(self) -> None:
        with self._guard:
            self._closed = True
            workers = list(self._workers.values())
            for _, event in workers:
                event.set()
        for worker, _ in workers:
            worker.join(timeout=1)
        if self._ownership is not None:
            self._ownership.__exit__(None, None, None)
            self._ownership = None
