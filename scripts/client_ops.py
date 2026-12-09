#!/usr/bin/env python3
"""与本机运行中的 Web 服务交互的命令行工具：读取状态、探测交易页、点击白名单按钮、填单、模拟盘确认。

仅访问 127.0.0.1 上的本服务；令牌从 GET /api/client 取得，不保存到磁盘。
用法：
  scripts/client_ops.py status
  scripts/client_ops.py sync
  scripts/client_ops.py probe [--full]
  scripts/client_ops.py click 模拟
  scripts/client_ops.py fill BUY 603369 30.00 100 [--press]
  scripts/client_ops.py confirm          # 仅模拟盘页面有效
  scripts/client_ops.py place-sim BUY 603369 30.00 100   # 模拟盘全流程
"""
from __future__ import annotations

import json
import os
import sys
import urllib.request
from pathlib import Path

BASE = os.getenv("QUANT_WEB_URL", "http://127.0.0.1:8000")


def request(path: str, payload=None, token: str | None = None):
    data = None if payload is None else json.dumps(payload).encode()
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    if token:
        headers["X-Desktop-Token"] = token
    req = urllib.request.Request(f"{BASE}{path}", data=data, headers=headers, method="POST" if payload is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=60) as response:
            return json.loads(response.read().decode())
    except urllib.error.HTTPError as exc:
        return json.loads(exc.read().decode() or "{}")


def token() -> str:
    return request("/api/client")["connection"]["request_token"]


def brief_connection(connection: dict) -> dict:
    snapshot = connection.get("snapshot") or {}
    return {"client": connection["client"]["code"], "stale": connection["stale"],
            "error": (connection.get("last_error") or {}).get("message"),
            "funds": snapshot.get("funds"), "positions": [(p["symbol"], p["name"], p["quantity"], p["available"], p["price"])
                                                           for p in snapshot.get("positions", [])],
            "account_mode": snapshot.get("account_mode")}


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__)
        return 2
    command, args = argv[0], argv[1:]
    if command == "status":
        print(json.dumps(brief_connection(request("/api/client")["connection"]), ensure_ascii=False, indent=1))
        return 0
    tok = token()
    if command == "sync":
        result = request("/api/client/sync", {}, tok)
        print(json.dumps({"ok": result.get("ok"), "error": result.get("error"), **brief_connection(result["connection"])}, ensure_ascii=False, indent=1))
        return 0
    if command == "probe":
        result = request("/api/client/trade-form-probe", {}, tok)
        probe = result.get("probe") or {}
        if "--full" in args:
            print(json.dumps(result, ensure_ascii=False, indent=1))
            return 0
        summary = {"ok": result.get("ok"), "error": result.get("error"), "ready": probe.get("ready"),
                   "account_mode": probe.get("account_mode"), "dialog_open": probe.get("dialog_open"),
                   "fields": {k: ["/".join(map(str, i["path"])) for i in v] for k, v in (probe.get("fields") or {}).items()},
                   "submit": {k: [i["title"] for i in v] for k, v in (probe.get("submit_buttons") or {}).items()},
                   "texts": [i["text"] or i["title"] for i in probe.get("controls", []) if i["role"] == "AXStaticText" and (i["text"] or i["title"])][:60]}
        print(json.dumps(summary, ensure_ascii=False, indent=1))
        return 0
    if command == "click":
        aliases = {"sim": "模拟", "real": "A股", "buy": "买入", "sell": "卖出", "reset": "重填",
                   "positions": "持仓", "orders": "委托", "deals": "成交", "funds": "资金明细"}
        title = aliases.get(args[0], args[0])
        result = request("/api/client/client-click", {"title": title}, tok)
        result.pop("connection", None)
        print(json.dumps(result, ensure_ascii=False))
        return 0
    if command == "fill":
        side, symbol, price, quantity = args[0], args[1], args[2], int(args[3])
        result = request("/api/client/fill-trade", {"side": side, "symbol": symbol, "price": price, "quantity": quantity,
                                                    "press_submit": "--press" in args}, tok)
        result.pop("connection", None)
        if isinstance(result.get("probe"), dict):
            result["probe"] = {k: result["probe"].get(k) for k in ("ready", "account_mode", "dialog_open")}
        print(json.dumps(result, ensure_ascii=False, indent=1))
        return 0
    if command == "place-sim":
        side, symbol, price, quantity = args[0], args[1], args[2], int(args[3])
        result = request("/api/client/place-simulated-order", {"side": side, "symbol": symbol, "price": price, "quantity": quantity}, tok)
        connection = result.pop("connection", None) or {}
        result["account"] = brief_connection(connection) if connection else None
        Path("data").mkdir(exist_ok=True)
        Path("data/last-client-op.json").write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
        if isinstance(result.get("probe"), dict):
            probe = result["probe"]
            result["probe"] = {"ready": probe.get("ready"), "account_mode": probe.get("account_mode"), "dialog_open": probe.get("dialog_open"),
                               "buttons": [i.get("title") for i in probe.get("controls", []) if i.get("role") == "AXButton" and i.get("title")][:40]}
        print(json.dumps(result, ensure_ascii=False, indent=1))
        return 0
    if command == "dismiss":
        result = request("/api/client/dismiss-dialog", {}, tok)
        result.pop("connection", None)
        print(json.dumps(result, ensure_ascii=False))
        return 0
    if command == "confirm":
        result = request("/api/client/confirm-simulated-order", {}, tok)
        result.pop("connection", None)
        print(json.dumps(result, ensure_ascii=False, indent=1))
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
