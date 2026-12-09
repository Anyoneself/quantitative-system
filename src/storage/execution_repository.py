"""期货执行层的持久化：订单档案、成交回报、运行事件与风控设置。

所有函数接收已打开的 sqlite3 连接，由调用方（execution.service）负责事务与关闭。
成交用 fill_key 去重，同一回报重复到达只记一次（ORD-04）；设置用 revision 做乐观并发（与实盘草案一致）。
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone

ORDER_COLUMNS = (
    "order_id", "gateway", "symbol", "direction", "offset", "volume", "price", "status", "filled_volume",
    "avg_fill_price", "client_order_id", "note", "reject_reason", "risk_result", "created_at", "updated_at",
    "strategy_id",
)
STRATEGY_STATUSES = ("DRAFT", "ACTIVE", "PAUSED", "ARCHIVED")


def upsert_order(connection: sqlite3.Connection, order: dict, *, risk_result: dict | None = None) -> None:
    row = {key: order.get(key) for key in ORDER_COLUMNS}
    if risk_result is not None:
        row["risk_result"] = json.dumps(risk_result, ensure_ascii=False)
    else:
        existing = connection.execute(
            "SELECT risk_result FROM execution_orders WHERE order_id = ?", (row["order_id"],)).fetchone()
        row["risk_result"] = existing["risk_result"] if existing else None
    row["note"] = row.get("note") or ""
    row["reject_reason"] = row.get("reject_reason") or ""
    row["filled_volume"] = int(row.get("filled_volume") or 0)
    row["avg_fill_price"] = float(row.get("avg_fill_price") or 0.0)
    connection.execute(
        f"""
        INSERT INTO execution_orders({', '.join(ORDER_COLUMNS)})
        VALUES ({', '.join(':' + key for key in ORDER_COLUMNS)})
        ON CONFLICT(order_id) DO UPDATE SET
            status = excluded.status, filled_volume = excluded.filled_volume,
            avg_fill_price = excluded.avg_fill_price, reject_reason = excluded.reject_reason,
            price = COALESCE(excluded.price, execution_orders.price),
            symbol = CASE WHEN excluded.symbol = '' THEN execution_orders.symbol ELSE excluded.symbol END,
            direction = CASE WHEN excluded.direction = '' THEN execution_orders.direction ELSE excluded.direction END,
            offset = CASE WHEN excluded.offset = '' THEN execution_orders.offset ELSE excluded.offset END,
            volume = CASE WHEN excluded.volume = 0 THEN execution_orders.volume ELSE excluded.volume END,
            note = CASE WHEN excluded.note = '' THEN execution_orders.note ELSE excluded.note END,
            risk_result = COALESCE(excluded.risk_result, execution_orders.risk_result),
            strategy_id = COALESCE(NULLIF(excluded.strategy_id, ''), execution_orders.strategy_id),
            updated_at = excluded.updated_at
        """,
        row,
    )


def get_order(connection: sqlite3.Connection, order_id: str) -> dict | None:
    row = connection.execute("SELECT * FROM execution_orders WHERE order_id = ?", (order_id,)).fetchone()
    return _order_from_row(row) if row else None


def find_order_by_client_id(connection: sqlite3.Connection, client_order_id: str) -> dict | None:
    row = connection.execute(
        "SELECT * FROM execution_orders WHERE client_order_id = ? ORDER BY created_at DESC LIMIT 1",
        (client_order_id,)).fetchone()
    return _order_from_row(row) if row else None


def list_orders(connection: sqlite3.Connection, *, limit: int = 100, status: str | None = None,
                symbol: str | None = None, since: float | None = None, until: float | None = None,
                strategy_id: str | None = None) -> list[dict]:
    clauses, params = [], []
    if strategy_id:
        clauses.append("strategy_id = ?")
        params.append(strategy_id)
    if status:
        clauses.append("status = ?")
        params.append(status)
    if symbol:
        clauses.append("symbol = ?")
        params.append(symbol)
    if since is not None:
        clauses.append("created_at >= ?")
        params.append(since)
    if until is not None:
        clauses.append("created_at < ?")
        params.append(until)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = connection.execute(
        f"SELECT * FROM execution_orders {where} ORDER BY created_at DESC LIMIT ?", (*params, int(limit))).fetchall()
    return [_order_from_row(row) for row in rows]


def count_orders(connection: sqlite3.Connection, *, statuses: tuple[str, ...]) -> int:
    marks = ", ".join("?" for _ in statuses)
    row = connection.execute(f"SELECT COUNT(*) AS n FROM execution_orders WHERE status IN ({marks})", statuses).fetchone()
    return int(row["n"])


def recent_order_times(connection: sqlite3.Connection, since: float) -> list[float]:
    rows = connection.execute(
        "SELECT created_at FROM execution_orders WHERE created_at >= ? AND status != 'REJECTED'", (since,)).fetchall()
    return [float(row["created_at"]) for row in rows]


def insert_fill(connection: sqlite3.Connection, fill: dict, *, gateway: str) -> bool:
    """插入成交；重复回报（同网关、委托、时间、手数、价格）返回 False 且不重复记账。"""
    fill_key = "|".join(str(fill.get(key, "")) for key in ("order_id", "at", "volume", "price"))
    fill_key = f"{gateway}|{fill_key}"
    cursor = connection.execute(
        """
        INSERT OR IGNORE INTO execution_fills(fill_key, order_id, gateway, symbol, direction, offset, volume, price, at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (fill_key, fill["order_id"], gateway, fill.get("symbol", ""), fill.get("direction", ""),
         fill.get("offset", ""), int(fill["volume"]), float(fill["price"]), float(fill.get("at") or 0.0)),
    )
    return cursor.rowcount > 0


def list_fills(connection: sqlite3.Connection, *, order_id: str | None = None, since: float | None = None,
               until: float | None = None, limit: int = 500) -> list[dict]:
    clauses, params = [], []
    if order_id:
        clauses.append("order_id = ?")
        params.append(order_id)
    if since is not None:
        clauses.append("at >= ?")
        params.append(since)
    if until is not None:
        clauses.append("at < ?")
        params.append(until)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = connection.execute(
        f"SELECT * FROM execution_fills {where} ORDER BY at DESC, id DESC LIMIT ?", (*params, int(limit))).fetchall()
    return [dict(row) for row in rows]


def insert_event(connection: sqlite3.Connection, *, at: float, kind: str, severity: str, message: str,
                 gateway: str = "", order_id: str | None = None, detail: dict | None = None,
                 operator: str | None = None) -> int:
    cursor = connection.execute(
        """
        INSERT INTO execution_events(at, kind, severity, gateway, order_id, message, detail, operator)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (at, kind, severity, gateway, order_id, message, json.dumps(detail, ensure_ascii=False) if detail else None,
         operator),
    )
    return int(cursor.lastrowid)


def list_events(connection: sqlite3.Connection, *, limit: int = 100, severity: str | None = None,
                order_id: str | None = None, unacknowledged: bool = False, since: float | None = None) -> list[dict]:
    clauses, params = [], []
    if severity:
        clauses.append("severity = ?")
        params.append(severity)
    if order_id:
        clauses.append("order_id = ?")
        params.append(order_id)
    if unacknowledged:
        clauses.append("acknowledged_at IS NULL")
    if since is not None:
        clauses.append("at >= ?")
        params.append(since)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = connection.execute(
        f"SELECT * FROM execution_events {where} ORDER BY at DESC, id DESC LIMIT ?", (*params, int(limit))).fetchall()
    return [_event_from_row(row) for row in rows]


def count_events(connection: sqlite3.Connection, *, severity: str, unacknowledged: bool = True) -> int:
    clause = "AND acknowledged_at IS NULL" if unacknowledged else ""
    row = connection.execute(
        f"SELECT COUNT(*) AS n FROM execution_events WHERE severity = ? {clause}", (severity,)).fetchone()
    return int(row["n"])


def acknowledge_event(connection: sqlite3.Connection, event_id: int, at: float) -> dict | None:
    connection.execute(
        "UPDATE execution_events SET acknowledged_at = COALESCE(acknowledged_at, ?) WHERE id = ?", (at, event_id))
    row = connection.execute("SELECT * FROM execution_events WHERE id = ?", (event_id,)).fetchone()
    return _event_from_row(row) if row else None


def get_setting(connection: sqlite3.Connection, key: str) -> dict | None:
    row = connection.execute("SELECT * FROM execution_settings WHERE key = ?", (key,)).fetchone()
    if row is None:
        return None
    return {"key": key, "value": json.loads(row["value"]), "revision": int(row["revision"]),
            "updated_at": row["updated_at"]}


def save_setting(connection: sqlite3.Connection, key: str, value: dict, *, expected_revision: int | None) -> dict:
    """乐观并发保存：expected_revision 与当前不符时抛 LookupError（由服务层映射为冲突）。"""
    current = get_setting(connection, key)
    current_revision = current["revision"] if current else 0
    if expected_revision is not None and int(expected_revision) != current_revision:
        raise LookupError(f"设置已被其他页面更新（当前版本 {current_revision}），请刷新后重试。")
    now = datetime.now(timezone.utc).isoformat()
    connection.execute(
        """
        INSERT INTO execution_settings(key, value, revision, updated_at) VALUES (?, ?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value, revision = excluded.revision, updated_at = excluded.updated_at
        """,
        (key, json.dumps(value, ensure_ascii=False), current_revision + 1, now),
    )
    return {"key": key, "value": value, "revision": current_revision + 1, "updated_at": now}


def _order_from_row(row: sqlite3.Row) -> dict:
    data = dict(row)
    raw = data.get("risk_result")
    data["risk_result"] = json.loads(raw) if raw else None
    return data


def _event_from_row(row: sqlite3.Row) -> dict:
    data = dict(row)
    raw = data.get("detail")
    data["detail"] = json.loads(raw) if raw else None
    return data


def rekey_order(connection: sqlite3.Connection, old_id: str, new_id: str) -> None:
    """通道返回了自己的委托编号时，把发送前落库的意图记录改用通道编号，保持一条档案。"""
    connection.execute("UPDATE execution_orders SET order_id = ? WHERE order_id = ?", (new_id, old_id))
    connection.execute("UPDATE execution_events SET order_id = ? WHERE order_id = ?", (new_id, old_id))


def list_orders_by_status(connection: sqlite3.Connection, *, gateway: str, statuses: tuple[str, ...],
                          since: float | None = None) -> list[dict]:
    marks = ", ".join("?" for _ in statuses)
    params: list = [gateway, *statuses]
    clause = ""
    if since is not None:
        clause = " AND created_at >= ?"
        params.append(since)
    rows = connection.execute(
        f"SELECT * FROM execution_orders WHERE gateway = ? AND status IN ({marks}){clause} ORDER BY created_at",
        params).fetchall()
    return [_order_from_row(row) for row in rows]


def list_fills_by_gateway(connection: sqlite3.Connection, gateway: str) -> list[dict]:
    rows = connection.execute("SELECT * FROM execution_fills WHERE gateway = ? ORDER BY at, id", (gateway,)).fetchall()
    return [dict(row) for row in rows]


# ---------- 策略登记（STR-01/02）与预算占用（PORT-01） ----------
def list_strategies(connection: sqlite3.Connection, *, include_archived: bool = True) -> list[dict]:
    clause = "" if include_archived else "WHERE status != 'ARCHIVED'"
    rows = connection.execute(f"SELECT * FROM execution_strategies {clause} ORDER BY created_at").fetchall()
    return [_strategy_from_row(row) for row in rows]


def get_strategy(connection: sqlite3.Connection, strategy_id: str) -> dict | None:
    row = connection.execute("SELECT * FROM execution_strategies WHERE id = ?", (strategy_id,)).fetchone()
    return _strategy_from_row(row) if row else None


def insert_strategy(connection: sqlite3.Connection, record: dict) -> dict:
    connection.execute(
        """
        INSERT INTO execution_strategies(id, name, owner, description, symbols, budget_margin, max_position_volume,
                                         status, version, created_at, updated_at)
        VALUES (:id, :name, :owner, :description, :symbols, :budget_margin, :max_position_volume, :status, 1,
                :created_at, :created_at)
        """,
        {**record, "symbols": json.dumps(record["symbols"], ensure_ascii=False)},
    )
    _insert_strategy_version(connection, record["id"], 1, record, record["created_at"])
    return get_strategy(connection, record["id"])


def update_strategy(connection: sqlite3.Connection, strategy_id: str, changes: dict, now: float) -> dict:
    current = get_strategy(connection, strategy_id)
    if current is None:
        raise LookupError("策略不存在。")
    merged = {**current, **changes}
    version = current["version"] + 1
    connection.execute(
        """
        UPDATE execution_strategies SET name = ?, owner = ?, description = ?, symbols = ?, budget_margin = ?,
            max_position_volume = ?, rule = ?, auto_execute = ?, version = ?, updated_at = ? WHERE id = ?
        """,
        (merged["name"], merged["owner"], merged["description"], json.dumps(merged["symbols"], ensure_ascii=False),
         merged["budget_margin"], merged["max_position_volume"],
         json.dumps(merged["rule"], ensure_ascii=False) if merged.get("rule") else None,
         1 if merged.get("auto_execute") else 0, version, now, strategy_id),
    )
    _insert_strategy_version(connection, strategy_id, version, merged, now)
    return get_strategy(connection, strategy_id)


def set_strategy_status(connection: sqlite3.Connection, strategy_id: str, status: str, now: float) -> dict:
    if status not in STRATEGY_STATUSES:
        raise ValueError("状态非法。")
    connection.execute("UPDATE execution_strategies SET status = ?, updated_at = ? WHERE id = ?", (status, now, strategy_id))
    record = get_strategy(connection, strategy_id)
    if record is None:
        raise LookupError("策略不存在。")
    return record


def list_strategy_versions(connection: sqlite3.Connection, strategy_id: str) -> list[dict]:
    rows = connection.execute(
        "SELECT version, payload, created_at FROM execution_strategy_versions WHERE strategy_id = ? ORDER BY version DESC",
        (strategy_id,)).fetchall()
    return [{"version": int(row["version"]), "payload": json.loads(row["payload"]), "created_at": row["created_at"]}
            for row in rows]


def strategy_exposure(connection: sqlite3.Connection, strategy_id: str) -> dict:
    """按档案推导某策略的净持仓（按成交）与未完成开仓委托（预占），供预算检查与展示。"""
    positions: dict[str, dict] = {}
    rows = connection.execute(
        """
        SELECT f.symbol, f.direction, f.offset, f.volume, f.price
        FROM execution_fills f JOIN execution_orders o ON o.order_id = f.order_id
        WHERE o.strategy_id = ? ORDER BY f.at, f.id
        """,
        (strategy_id,)).fetchall()
    for row in rows:
        item = positions.setdefault(row["symbol"], {"long": 0, "short": 0, "last_price": 0.0})
        side = "long" if (row["direction"] == "LONG") == (row["offset"] == "OPEN") else "short"
        item[side] += int(row["volume"]) if row["offset"] == "OPEN" else -int(row["volume"])
        item["last_price"] = float(row["price"])
    for item in positions.values():
        # 策略平掉的可能是手工开的仓，推导结果会出现负数；归属持仓以 0 为下限，不表示反向持仓。
        item["long"] = max(0, item["long"])
        item["short"] = max(0, item["short"])
    pending = connection.execute(
        """
        SELECT symbol, direction, price, volume - filled_volume AS remaining FROM execution_orders
        WHERE strategy_id = ? AND offset = 'OPEN' AND status IN ('PENDING', 'SUBMITTED', 'PARTIAL', 'UNKNOWN')
        """,
        (strategy_id,)).fetchall()
    return {"positions": positions,
            "pending_opens": [{"symbol": r["symbol"], "direction": r["direction"], "price": r["price"],
                               "remaining": int(r["remaining"])} for r in pending]}


def _insert_strategy_version(connection: sqlite3.Connection, strategy_id: str, version: int, record: dict, now: float) -> None:
    payload = {key: record.get(key) for key in ("name", "owner", "description", "symbols", "budget_margin",
                                                 "max_position_volume", "rule", "auto_execute")}
    connection.execute(
        "INSERT INTO execution_strategy_versions(strategy_id, version, payload, created_at) VALUES (?, ?, ?, ?)",
        (strategy_id, version, json.dumps(payload, ensure_ascii=False), now),
    )


def _strategy_from_row(row: sqlite3.Row) -> dict:
    data = dict(row)
    data["symbols"] = json.loads(data.get("symbols") or "[]")
    data["rule"] = json.loads(data["rule"]) if data.get("rule") else None
    data["auto_execute"] = bool(data.get("auto_execute"))
    return data


def insert_price(connection: sqlite3.Connection, symbol: str, at: float, price: float, source: str) -> None:
    connection.execute("INSERT INTO execution_prices(symbol, at, price, source) VALUES (?, ?, ?, ?)",
                       (symbol, at, float(price), source))


def list_prices(connection: sqlite3.Connection, symbol: str, *, limit: int = 500) -> list[dict]:
    rows = connection.execute(
        "SELECT at, price, source FROM execution_prices WHERE symbol = ? ORDER BY at DESC, id DESC LIMIT ?",
        (symbol, int(limit))).fetchall()
    return [dict(row) for row in reversed(rows)]


def latest_signal_for(connection: sqlite3.Connection, strategy_id: str, symbol: str) -> dict | None:
    row = connection.execute(
        """
        SELECT * FROM execution_signals WHERE strategy_id = ? AND symbol = ? AND status NOT IN ('CANCELLED', 'EXPIRED')
        ORDER BY created_at DESC LIMIT 1
        """,
        (strategy_id, symbol)).fetchone()
    return _signal_from_row(row) if row else None


# ---------- 信号（STR-03）与账户日终记录（ACC-06） ----------
SIGNAL_STATUSES = ("NEW", "PLANNED", "EXECUTED", "EXPIRED", "CANCELLED")
SIGNAL_COLUMNS = ("id", "strategy_id", "symbol", "target_long", "target_short", "price", "reason", "data_as_of",
                  "valid_until", "status", "source", "plan", "created_at", "updated_at")


def insert_signal(connection: sqlite3.Connection, record: dict) -> dict:
    row = {key: record.get(key) for key in SIGNAL_COLUMNS}
    row["plan"] = json.dumps(row["plan"], ensure_ascii=False) if row.get("plan") is not None else None
    connection.execute(
        f"INSERT INTO execution_signals({', '.join(SIGNAL_COLUMNS)}) VALUES ({', '.join(':' + k for k in SIGNAL_COLUMNS)})", row)
    return get_signal(connection, record["id"])


def get_signal(connection: sqlite3.Connection, signal_id: str) -> dict | None:
    row = connection.execute("SELECT * FROM execution_signals WHERE id = ?", (signal_id,)).fetchone()
    return _signal_from_row(row) if row else None


def list_signals(connection: sqlite3.Connection, *, limit: int = 100, status: str | None = None,
                 strategy_id: str | None = None) -> list[dict]:
    clauses, params = [], []
    if status:
        clauses.append("status = ?")
        params.append(status)
    if strategy_id:
        clauses.append("strategy_id = ?")
        params.append(strategy_id)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = connection.execute(
        f"SELECT * FROM execution_signals {where} ORDER BY created_at DESC LIMIT ?", (*params, int(limit))).fetchall()
    return [_signal_from_row(row) for row in rows]


def update_signal(connection: sqlite3.Connection, signal_id: str, *, status: str | None = None, plan: dict | None = None,
                  now: float) -> dict | None:
    if status is not None and status not in SIGNAL_STATUSES:
        raise ValueError("信号状态非法。")
    sets, params = ["updated_at = ?"], [now]
    if status is not None:
        sets.append("status = ?")
        params.append(status)
    if plan is not None:
        sets.append("plan = ?")
        params.append(json.dumps(plan, ensure_ascii=False))
    params.append(signal_id)
    connection.execute(f"UPDATE execution_signals SET {', '.join(sets)} WHERE id = ?", params)
    return get_signal(connection, signal_id)


def expire_signals(connection: sqlite3.Connection, now: float) -> int:
    cursor = connection.execute(
        "UPDATE execution_signals SET status = 'EXPIRED', updated_at = ? WHERE status = 'NEW' AND valid_until IS NOT NULL AND valid_until < ?",
        (now, now))
    return cursor.rowcount


def upsert_account_snapshot(connection: sqlite3.Connection, record: dict) -> None:
    connection.execute(
        """
        INSERT INTO execution_account_snapshots(date, gateway, balance, available, margin, realized_pnl, positions, source, created_at)
        VALUES (:date, :gateway, :balance, :available, :margin, :realized_pnl, :positions, :source, :created_at)
        ON CONFLICT(date, gateway) DO UPDATE SET balance = excluded.balance, available = excluded.available,
            margin = excluded.margin, realized_pnl = excluded.realized_pnl, positions = excluded.positions,
            source = excluded.source, created_at = excluded.created_at
        """,
        {**record, "positions": json.dumps(record["positions"], ensure_ascii=False)},
    )


def list_account_snapshots(connection: sqlite3.Connection, *, gateway: str | None = None, limit: int = 90) -> list[dict]:
    clause, params = "", []
    if gateway:
        clause = "WHERE gateway = ?"
        params.append(gateway)
    rows = connection.execute(
        f"SELECT * FROM execution_account_snapshots {clause} ORDER BY date DESC LIMIT ?", (*params, int(limit))).fetchall()
    items = []
    for row in rows:
        data = dict(row)
        data["positions"] = json.loads(data["positions"] or "[]")
        items.append(data)
    return items


def _signal_from_row(row: sqlite3.Row) -> dict:
    data = dict(row)
    data["plan"] = json.loads(data["plan"]) if data.get("plan") else None
    return data
