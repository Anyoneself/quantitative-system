from __future__ import annotations

import json
from contextlib import closing
from datetime import datetime, timezone
from uuid import uuid4

from storage.connection import connect_database


def canonical_json(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def register_dataset(identifier: str, metadata: dict) -> dict:
    with closing(connect_database()) as connection, connection:
        connection.execute(
            "INSERT OR IGNORE INTO research_datasets VALUES (?, ?, ?)",
            (identifier, canonical_json(metadata), metadata["created_at"]),
        )
    return get_dataset_record(identifier)


def get_dataset_record(identifier: str) -> dict:
    with closing(connect_database()) as connection:
        row = connection.execute("SELECT metadata FROM research_datasets WHERE id = ?", (identifier,)).fetchone()
    if row is None:
        raise LookupError("未找到研究数据快照。")
    return json.loads(row["metadata"])


def list_dataset_records() -> list[dict]:
    with closing(connect_database()) as connection:
        rows = connection.execute(
            "SELECT metadata FROM research_datasets ORDER BY created_at DESC LIMIT 100"
        ).fetchall()
    return [json.loads(row["metadata"]) for row in rows]


def register_strategy(name: str, fingerprint: str, payload: dict) -> dict:
    with closing(connect_database()) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        existing = connection.execute(
            "SELECT payload FROM research_strategies WHERE fingerprint = ?", (fingerprint,),
        ).fetchone()
        if existing:
            return json.loads(existing["payload"])
        version = connection.execute(
            "SELECT COALESCE(MAX(version), 0) + 1 FROM research_strategies WHERE name = ?", (name,),
        ).fetchone()[0]
        record = {**payload, "id": uuid4().hex, "version": version, "fingerprint": fingerprint,
                  "created_at": now_iso(), "live_trading_enabled": False}
        connection.execute(
            "INSERT INTO research_strategies VALUES (?, ?, ?, ?, ?, ?)",
            (record["id"], name, version, fingerprint, canonical_json(record), record["created_at"]),
        )
    return record


def get_strategy_record(identifier: str) -> dict:
    with closing(connect_database()) as connection:
        row = connection.execute("SELECT payload FROM research_strategies WHERE id = ?", (identifier,)).fetchone()
    if row is None:
        raise LookupError("未找到策略版本。")
    return json.loads(row["payload"])


def list_strategy_records() -> list[dict]:
    with closing(connect_database()) as connection:
        rows = connection.execute(
            "SELECT payload FROM research_strategies ORDER BY created_at DESC LIMIT 100"
        ).fetchall()
    return [json.loads(row["payload"]) for row in rows]


def _job(row) -> dict:
    record = dict(row)
    record["input"] = json.loads(record.pop("payload"))
    record["result"] = json.loads(record["result"]) if record["result"] else None
    return record


def enqueue_job(kind: str, payload: dict, request_id: str) -> dict:
    encoded = canonical_json(payload)
    with closing(connect_database()) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute("SELECT * FROM research_jobs WHERE request_id = ?", (request_id,)).fetchone()
        if row:
            if row["kind"] != kind or row["payload"] != encoded:
                raise RuntimeError("同一请求编号已用于其他研究任务，请重新核对。")
            return _job(row)
        pending = connection.execute(
            "SELECT COUNT(*) FROM research_jobs WHERE status IN ('QUEUED', 'RUNNING')"
        ).fetchone()[0]
        if pending >= 10:
            raise RuntimeError("研究队列已满（最多 10 个待完成任务），请等待或取消排队任务。")
        identifier, now = uuid4().hex, now_iso()
        connection.execute(
            "INSERT INTO research_jobs VALUES (?, ?, ?, 'QUEUED', ?, NULL, NULL, ?, ?)",
            (identifier, request_id, kind, encoded, now, now),
        )
        row = connection.execute("SELECT * FROM research_jobs WHERE id = ?", (identifier,)).fetchone()
    return _job(row)


def get_job_record(identifier: str) -> dict:
    with closing(connect_database()) as connection:
        row = connection.execute("SELECT * FROM research_jobs WHERE id = ?", (identifier,)).fetchone()
    if row is None:
        raise LookupError("未找到研究任务。")
    return _job(row)


def list_job_records() -> list[dict]:
    with closing(connect_database()) as connection:
        rows = connection.execute("SELECT * FROM research_jobs ORDER BY created_at DESC LIMIT 50").fetchall()
    return [_job(row) for row in rows]


def interrupt_running_jobs() -> None:
    with closing(connect_database()) as connection, connection:
        connection.execute(
            "UPDATE research_jobs SET status = 'INTERRUPTED', error = ?, updated_at = ? WHERE status = 'RUNNING'",
            ("服务中断；任务未自动重跑，请检查已有实验或模拟存档后重新提交。", now_iso()),
        )


def claim_job() -> dict | None:
    with closing(connect_database()) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            "SELECT * FROM research_jobs WHERE status = 'QUEUED' ORDER BY created_at, id LIMIT 1"
        ).fetchone()
        if row is None:
            return None
        connection.execute(
            "UPDATE research_jobs SET status = 'RUNNING', updated_at = ? WHERE id = ?", (now_iso(), row["id"]),
        )
    return {**_job(row), "status": "RUNNING"}


def finish_job(identifier: str, *, result: dict | None = None, error: str | None = None) -> None:
    with closing(connect_database()) as connection, connection:
        connection.execute(
            "UPDATE research_jobs SET status = ?, result = ?, error = ?, updated_at = ? WHERE id = ? AND status = 'RUNNING'",
            ("FAILED" if error else "SUCCEEDED", canonical_json(result) if result is not None else None,
             error, now_iso(), identifier),
        )


def cancel_job(identifier: str) -> dict:
    with closing(connect_database()) as connection, connection:
        changed = connection.execute(
            "UPDATE research_jobs SET status = 'CANCELLED', updated_at = ? WHERE id = ? AND status = 'QUEUED'",
            (now_iso(), identifier),
        ).rowcount
    if not changed:
        get_job_record(identifier)
        raise RuntimeError("仅排队中的任务可以取消，已运行任务会继续留档。")
    return get_job_record(identifier)


def list_observers() -> list[dict]:
    with closing(connect_database()) as connection:
        rows = connection.execute("SELECT * FROM research_observers ORDER BY updated_at DESC").fetchall()
    return [{**dict(row), "enabled": bool(row["enabled"])} for row in rows]


def get_observer(session_id: str) -> dict:
    return next((row for row in list_observers() if row["session_id"] == session_id),
                {"session_id": session_id, "enabled": False, "interval_seconds": 1800, "error": None})


def save_observer(session_id: str, enabled: bool, interval: int, code_hash: str, error=None) -> dict:
    with closing(connect_database()) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        count = connection.execute(
            "SELECT COUNT(*) FROM research_observers WHERE enabled = 1 AND session_id != ?", (session_id,),
        ).fetchone()[0]
        if enabled and count >= 3:
            raise RuntimeError("最多同时启用 3 个后台观察器，请先停止其他观察。")
        connection.execute(
            """INSERT INTO research_observers VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(session_id) DO UPDATE SET enabled = excluded.enabled,
               interval_seconds = excluded.interval_seconds, code_hash = excluded.code_hash,
               error = excluded.error, updated_at = excluded.updated_at""",
            (session_id, int(enabled), interval, code_hash, error, now_iso()),
        )
    return get_observer(session_id)
