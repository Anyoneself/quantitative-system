"""操作员账户与角色（SEC-01/03）：按令牌识别操作者，按动作要求角色，事件记录操作者。

配置文件 config/operators.json（可用 EXECUTION_OPERATORS_FILE 指定）：
[{"name": "刘", "token_sha256": "<sha256 hex>", "roles": ["trade", "risk", "release", "admin"]}]
未配置文件但设置了 EXECUTION_OPERATOR_TOKEN 时，视为单个拥有全部角色的操作员；两者都未设置则不校验（单机开发模式）。
令牌只以 SHA-256 存放在配置中，页面输入的明文只留在浏览器 sessionStorage。
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
from pathlib import Path

ROLES = {
    "trade": "下单、撤单、提交调仓计划",
    "risk": "限额、暂停/恢复、策略状态与规则、撤销全部挂单",
    "release": "连接真实通道（实盘发布）",
    "admin": "告警推送、合约规格、节假日、备份与调度",
}
ROLE_BY_ACTION = {
    "order": "trade", "cancel": "trade", "cancel-all": "risk", "halt": "risk", "risk": "risk",
    "connect": "release", "alerts": "admin", "contracts": "admin", "holidays": "admin",
}


def _config_path() -> Path:
    return Path(os.getenv("EXECUTION_OPERATORS_FILE") or "config/operators.json")


def load_operators() -> list[dict]:
    path = _config_path()
    operators: list[dict] = []
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            data = []
        for item in data if isinstance(data, list) else []:
            if not isinstance(item, dict) or not item.get("name") or not item.get("token_sha256"):
                continue
            roles = [role for role in item.get("roles", []) if role in ROLES]
            operators.append({"name": str(item["name"])[:40], "token_sha256": str(item["token_sha256"]).lower(),
                              "roles": roles})
    single = os.getenv("EXECUTION_OPERATOR_TOKEN", "").strip()
    if not operators and single:
        operators.append({"name": "operator", "token_sha256": hashlib.sha256(single.encode()).hexdigest(),
                          "roles": list(ROLES)})
    return operators


def gating_enabled() -> bool:
    return bool(load_operators())


def resolve_operator(token: str) -> dict | None:
    if not token:
        return None
    digest = hashlib.sha256(token.encode()).hexdigest()
    for operator in load_operators():
        if secrets.compare_digest(operator["token_sha256"], digest):
            return {"name": operator["name"], "roles": operator["roles"]}
    return None


def required_role(parts: list[str]) -> str | None:
    if not parts:
        return None
    if parts[0] == "strategies" and len(parts) == 3 and parts[2] in ("status", "rule"):
        return "risk"
    if parts[0] == "strategies" and len(parts) == 2 and parts[1] == "run":
        return "trade"
    if parts[0] == "signals" and len(parts) == 2 and parts[1] == "status":
        return "trade"
    return ROLE_BY_ACTION.get(parts[0])


def describe(operator: dict | None) -> dict:
    return {"operator": operator["name"] if operator else None, "roles": operator["roles"] if operator else [],
            "gating": gating_enabled(), "role_labels": ROLES}
