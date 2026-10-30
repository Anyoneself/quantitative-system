from __future__ import annotations

import secrets
from urllib.parse import urlsplit

from desktop.tonghuashun import BridgeError
from research.workbench import (
    compare_experiments, import_dataset, read_snapshot, save_strategy,
)
from storage import research_repository as repository


def validate_research_request(headers, *, mutation: bool, token: str) -> None:
    host = headers.get("Host", "")
    try:
        parsed = urlsplit(f"http://{host}")
        valid_host = (parsed.hostname in {"127.0.0.1", "localhost", "::1"}
                      and parsed.port is not None and parsed.username is None and parsed.password is None
                      and not parsed.path and not parsed.query and not parsed.fragment)
    except ValueError:
        valid_host = False
    if (len(headers.get_all("Host", [])) != 1 or not valid_host
            or headers.get("Origin") not in (None, f"http://{host}")
            or headers.get("Sec-Fetch-Site") not in (None, "none", "same-origin")):
        raise BridgeError("LOCAL_ONLY", "研究与模拟只接受同源的本机地址访问。")
    # Research works through Colima's port mapping; it never authorizes the desktop bridge.
    if mutation:
        supplied = headers.get("X-Research-Token", headers.get("X-Desktop-Token", ""))
        content_type = headers.get("Content-Type", "").split(";")[0].strip().lower()
        if content_type != "application/json" or not secrets.compare_digest(supplied.encode(), token.encode()):
            raise BridgeError("FORBIDDEN", "研究操作校验失败，请刷新页面后重试。")


def workbench_response(service, parts: list[str], *, payload: dict | None = None, query=None) -> dict:
    if payload is None:
        if not parts:
            return {"ok": True, **service.overview()}
        if len(parts) == 2 and parts[0] == "jobs":
            return {"ok": True, "job": repository.get_job_record(parts[1])}
        if len(parts) == 2 and parts[0] == "strategies":
            return {"ok": True, "strategy": repository.get_strategy_record(parts[1])}
        if len(parts) == 3 and parts[0] == "datasets" and parts[2] == "snapshot":
            return {"ok": True, "snapshot": read_snapshot(parts[1]).to_dict()}
        if parts == ["compare"]:
            runs = (query or {}).get("runs", [""])[0].split(",")
            return {"ok": True, "comparison": compare_experiments(runs)}
        if len(parts) == 2 and parts[0] == "observers":
            from research.paper import load_session
            load_session(parts[1])
            return {"ok": True, "observer": repository.get_observer(parts[1])}
    else:
        from research.paper import _check_code
        _check_code()
        if parts == ["datasets"]:
            return {"ok": True, "dataset": import_dataset(payload)}
        if parts == ["strategies"]:
            return {"ok": True, "strategy": save_strategy(payload)}
        if parts == ["jobs"]:
            return {"ok": True, "job": service.submit(payload)}
        if len(parts) == 3 and parts[0] == "jobs" and parts[2] == "cancel":
            if payload:
                raise ValueError("取消任务不接受额外参数。")
            return {"ok": True, "job": repository.cancel_job(parts[1])}
        if len(parts) == 3 and parts[0] == "observers":
            if parts[2] == "start" and set(payload) == {"interval_seconds"}:
                return {"ok": True, "observer": service.observers.start(parts[1], payload["interval_seconds"])}
            if parts[2] == "stop" and not payload:
                return {"ok": True, "observer": service.observers.stop(parts[1])}
            raise ValueError("后台观察操作或参数无效。")
    raise LookupError("未找到研究接口。")
