"""SQLite 一致性备份与恢复演练（OPS-05 / INF-04）。

用 sqlite3 在线备份 API 生成完整副本（WAL 下仍一致），随后在副本上执行 integrity_check 并记录哈希与大小；
`verify_backup` 以只读方式再次校验，作为“可恢复性演练”而不是只检查文件存在。备份目录默认 data/backups，
按数量保留；清理只删除超出保留数的旧备份，不碰主库与归档。异机副本需用户自行同步该目录。
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from storage.connection import connect_database, resolve_database_path

DEFAULT_BACKUP_DIR = Path("data/backups")
DEFAULT_RETENTION = 30


def backup_dir() -> Path:
    configured = os.getenv("QUANT_BACKUP_DIR")
    return Path(configured) if configured else DEFAULT_BACKUP_DIR


def create_backup(*, retention: int = DEFAULT_RETENTION, reason: str = "manual") -> dict:
    target_dir = backup_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    name = f"quantitative_system-{stamp}.db"
    target = target_dir / name
    temp = target_dir / f".{name}.tmp"
    source = connect_database()
    try:
        destination = sqlite3.connect(temp)
        try:
            source.backup(destination)
        finally:
            destination.close()
    finally:
        source.close()
    integrity = _integrity(temp)
    if integrity != "ok":
        temp.unlink(missing_ok=True)
        raise RuntimeError(f"备份副本完整性检查失败：{integrity}")
    os.replace(temp, target)
    record = {
        "name": name, "path": str(target), "size": target.stat().st_size, "sha256": _sha256(target),
        "created_at": datetime.now(timezone.utc).isoformat(), "integrity": integrity, "reason": reason,
        "source": str(resolve_database_path()), "verified_at": None,
    }
    record["mirror"] = _mirror(target, record)
    (target_dir / f"{name}.json").write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    removed = _apply_retention(target_dir, retention)
    record["removed"] = removed
    return record


def _mirror(target: Path, record: dict) -> dict | None:
    """异机副本：把备份复制到 QUANT_BACKUP_MIRROR_DIR（如挂载的网络盘 / 同步目录）并校验哈希。未配置则跳过。"""
    import shutil
    mirror_dir = os.getenv("QUANT_BACKUP_MIRROR_DIR", "").strip()
    if not mirror_dir:
        return None
    try:
        destination = Path(mirror_dir)
        destination.mkdir(parents=True, exist_ok=True)
        copied = destination / target.name
        shutil.copy2(target, copied)
        ok = _sha256(copied) == record["sha256"]
        (destination / f"{target.name}.json").write_text(json.dumps({**record, "mirror": None}, ensure_ascii=False, indent=2),
                                                         encoding="utf-8")
        return {"path": str(copied), "ok": ok, "error": None if ok else "镜像副本哈希不一致"}
    except OSError as exc:
        return {"path": mirror_dir, "ok": False, "error": str(exc)}


def list_backups() -> list[dict]:
    target_dir = backup_dir()
    if not target_dir.exists():
        return []
    records = []
    for manifest in sorted(target_dir.glob("*.db.json"), reverse=True):
        try:
            record = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        record["exists"] = Path(record.get("path", "")).exists()
        records.append(record)
    return records


def verify_backup(name: str) -> dict:
    if not name or "/" in name or "\\" in name or not name.endswith(".db"):
        raise ValueError("备份名称非法。")
    target_dir = backup_dir()
    target = target_dir / name
    manifest = target_dir / f"{name}.json"
    if not target.exists() or not manifest.exists():
        raise LookupError("备份不存在。")
    record = json.loads(manifest.read_text(encoding="utf-8"))
    sha_ok = _sha256(target) == record.get("sha256")
    integrity = _integrity(target, readonly=True)
    tables = _count_tables(target)
    record.update({
        "verified_at": datetime.now(timezone.utc).isoformat(), "integrity": integrity, "hash_match": sha_ok,
        "tables": tables, "restorable": sha_ok and integrity == "ok" and tables > 0,
    })
    manifest.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    return record


def latest_backup_date() -> str | None:
    records = list_backups()
    return records[0]["created_at"][:10] if records else None


def _integrity(path: Path, *, readonly: bool = False) -> str:
    uri = f"file:{path}?mode=ro" if readonly else str(path)
    connection = sqlite3.connect(uri, uri=readonly)
    try:
        if not readonly:
            # 副本改回单文件日志模式，备份目录里只有一个 .db 文件，不带 -wal/-shm。
            connection.execute("PRAGMA journal_mode = DELETE")
        row = connection.execute("PRAGMA integrity_check").fetchone()
        return str(row[0]) if row else "empty"
    finally:
        connection.close()


def _count_tables(path: Path) -> int:
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return int(connection.execute("SELECT COUNT(*) FROM sqlite_master WHERE type = 'table'").fetchone()[0])
    finally:
        connection.close()


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _apply_retention(target_dir: Path, retention: int) -> list[str]:
    backups = sorted(target_dir.glob("quantitative_system-*.db"))
    removed = []
    for old in backups[:-retention] if retention > 0 else []:
        old.unlink(missing_ok=True)
        (target_dir / f"{old.name}.json").unlink(missing_ok=True)
        removed.append(old.name)
    return removed
