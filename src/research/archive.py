from __future__ import annotations

import json
import os
import re
from hashlib import sha256
from pathlib import Path
from functools import lru_cache
from copy import deepcopy


RUN_ID = re.compile(r"\d{8}T\d{6}-[0-9a-f]{12}")


def experiment_root() -> Path:
    return Path(os.environ.get("QUANT_EXPERIMENT_DIR", "data/experiments"))


def load_experiment(run_id: str) -> dict:
    if not isinstance(run_id, str) or not RUN_ID.fullmatch(run_id):
        raise ValueError("实验编号格式错误。")
    directory = experiment_root() / run_id
    return _read_report(directory)


def _read_report(directory: Path) -> dict:
    if not (directory / "report.json").is_file():
        raise LookupError("未找到该实验。")
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    if not isinstance(manifest, dict):
        raise ValueError("实验清单格式错误。")
    for name in ("report.json", "dataset.json", "config.json", "report.md"):
        path = directory / name
        if path.is_symlink() or manifest.get(name) != sha256(path.read_bytes()).hexdigest():
            raise ValueError("实验留档校验失败，文件可能被修改。")
    return json.loads((directory / "report.json").read_text(encoding="utf-8"))


@lru_cache(maxsize=128)
def _summary(directory: str, signatures: tuple) -> dict:
    report = _read_report(Path(directory))
    return {
        "run_id": report["run_id"], "created_at": report["created_at"],
        "synthetic": report["synthetic"], "release_status": report["release_status"],
        "research_status": report["research_status"], "summary": report["out_of_sample"]["summary"],
        "data_hash": report["data_hash"], "provenance": report.get("provenance"),
        "holdout_summary": report.get("holdout", {}).get("summary"),
    }


def list_experiments() -> list[dict]:
    reports = []
    for path in sorted(experiment_root().glob("*/report.json"), reverse=True):
        if not RUN_ID.fullmatch(path.parent.name):
            continue
        try:
            # Polling unchanged archives must not hash every full dataset again.
            signatures = []
            for name in ("manifest.json", "report.json", "dataset.json", "config.json", "report.md"):
                item = path.parent / name
                if item.is_symlink():
                    raise ValueError("实验存档不能是符号链接。")
                stat = item.stat()
                signatures.append((stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns))
            reports.append(deepcopy(_summary(str(path.parent.resolve()), tuple(signatures))))
        except (ValueError, KeyError, TypeError, OSError):
            reports.append({"run_id": path.parent.name, "error": "报告损坏，需检查留档文件。"})
        if len(reports) >= 50:
            break
    return reports
