from __future__ import annotations

import json
import os
import re
import threading
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path

from research.archive import experiment_root, list_experiments, load_experiment
from research.audit import audit_dataset
from research.capture import capture_dataset, capture_historical_dataset
from research.config import parse_config
from research.dataset import build_demo_dataset, canonical_json, load_dataset, parse_dataset
from research.experiment import _code_hash, run_experiment, save_experiment
from research.paper import create_session, list_sessions
from research.observers import PaperObservers
from research.session_store import atomic_write, locked
from storage import research_repository as repository
from storage.migrations import initialize_database


def research_root() -> Path:
    return Path(os.environ.get("QUANT_RESEARCH_DIR", "data/research"))


def _identifier(value: object, length: int = 32) -> str:
    if not isinstance(value, str) or not re.fullmatch(rf"[0-9a-f]{{{length}}}", value):
        raise ValueError("研究对象编号格式错误。")
    return value


def _text(value: object, label: str, maximum: int = 200) -> str:
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= maximum:
        raise ValueError(f"{label}不能为空，且不能超过 {maximum} 字。")
    return value.strip()


def store_dataset(dataset, name: str) -> dict:
    name = _text(name, "快照名称", 100)
    identifier = dataset.fingerprint()
    directory = research_root() / "datasets"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{identifier}.json"
    if path.exists():
        if path.is_symlink() or load_dataset(path).fingerprint() != identifier:
            raise ValueError("已有冻结快照无法校验，禁止覆盖。")
    else:
        atomic_write(path, dataset.to_dict())
    days = dataset.bars[dataset.benchmark]
    audit = audit_dataset(dataset)
    return repository.register_dataset(identifier, {
        "id": identifier, "name": name, "source": dataset.source, "synthetic": dataset.synthetic,
        "adjustment": dataset.adjustment, "benchmark": dataset.benchmark, "days": len(days),
        "start": days[0].trade_date.isoformat(), "end": days[-1].trade_date.isoformat(),
        "symbols": sorted(symbol for symbol in dataset.bars if symbol != dataset.benchmark),
        "universe_start": dataset.universe[0].effective_date.isoformat(),
        "audit": audit, "created_at": repository.now_iso(),
    })


def read_snapshot(identifier: str):
    _identifier(identifier, 64)
    repository.get_dataset_record(identifier)
    path = research_root() / "datasets" / f"{identifier}.json"
    if path.is_symlink():
        raise ValueError("冻结快照不能是符号链接。")
    dataset = load_dataset(path)
    if dataset.fingerprint() != identifier:
        raise ValueError("冻结数据快照指纹不一致，禁止继续研究。")
    return dataset


def import_dataset(payload: dict) -> dict:
    if not isinstance(payload, dict) or set(payload) - {"name", "dataset", "demo"}:
        raise ValueError("导入仅支持名称和完整快照，或明确选择合成演示。")
    demo = payload.get("demo", False)
    if type(demo) is not bool or demo == ("dataset" in payload):
        raise ValueError("必须且只能选择 demo=true 或完整 dataset。")
    dataset = build_demo_dataset() if demo else parse_dataset(payload["dataset"])
    return store_dataset(dataset, payload.get("name"))


def save_strategy(payload: dict) -> dict:
    if not isinstance(payload, dict) or set(payload) - {"name", "owner", "description", "config", "origin_run_id"}:
        raise ValueError("策略版本包含未知字段。")
    origin = payload.get("origin_run_id")
    config = payload.get("config", {})
    if origin is not None:
        if "config" in payload:
            raise ValueError("从实验冻结参数时不得额外修改配置。")
        report = load_experiment(origin)
        if report["synthetic"]:
            raise ValueError("合成实验不能生成用于真实市场前向观察的候选版本。")
        if report.get("code_hash") != _code_hash():
            raise ValueError("实验代码与当前代码不一致，请重新研究后冻结版本。")
        config = {**report["config"], "strategy": report["holdout"]["frozen_strategy"]}
    strategy, simulation, validation = parse_config(config)
    record = {
        "name": _text(payload.get("name"), "策略名称", 80),
        "owner": _text(payload.get("owner"), "负责人", 80),
        "description": _text(payload.get("description"), "策略说明及停止条件", 1000),
        "engine": "momentum_trend_inverse_volatility",
        "config": {"strategy": asdict(strategy), "simulation": asdict(simulation), "validation": asdict(validation)},
        "code_hash": _code_hash(), "origin_run_id": origin,
        "status": "FROZEN_RESEARCH", "live_trading_enabled": False,
    }
    fingerprint = sha256(canonical_json(record).encode()).hexdigest()
    return repository.register_strategy(record["name"], fingerprint, record)


def read_strategy(identifier: str) -> dict:
    record = repository.get_strategy_record(_identifier(identifier))
    frozen = {key: value for key, value in record.items()
              if key not in {"id", "version", "fingerprint", "created_at"}}
    if sha256(canonical_json(frozen).encode()).hexdigest() != record["fingerprint"]:
        raise ValueError("策略版本指纹不一致，禁止继续执行。")
    return record


def compare_experiments(identifiers: list[str]) -> dict:
    if not 2 <= len(identifiers) <= 4 or len(set(identifiers)) != len(identifiers):
        raise ValueError("请选择 2 到 4 个不同实验进行比较。")
    reports = [load_experiment(identifier) for identifier in identifiers]
    comparable = len({(report["data_hash"], report["code_hash"],
                      report["out_of_sample"]["equity_curve"][0]["date"],
                      report["out_of_sample"]["equity_curve"][-1]["date"])
                      for report in reports}) == 1
    return {
        "comparable": comparable,
        "warning": ("同一数据、代码与样本外区间；反复比较仍会消耗留出期独立性。" if comparable
                    else "数据、代码或样本外区间不同，指标不能直接用于排名。"),
        "experiments": [{
            "run_id": report["run_id"], "synthetic": report["synthetic"],
            "research_status": report["research_status"], "summary": report["out_of_sample"]["summary"],
            "holdout": report["holdout"]["summary"], "cost_stress": report["cost_stress"]["summary"],
            "benchmark": report["benchmark"]["total_return"], "config": report["config"],
            "data_hash": report["data_hash"], "code_hash": report["code_hash"],
            "prior_reports_for_same_data": report.get("prior_reports_for_same_data", 0),
        } for report in reports],
        "live_trading_enabled": False,
    }


class ResearchWorkbench:
    """Persistent, bounded single-worker queue; strategy code never receives a broker."""

    def __init__(self):
        initialize_database()
        self.root = research_root()
        self.root.mkdir(parents=True, exist_ok=True)
        self._guard = threading.Lock()
        self._thread = None
        self.worker_error = None
        self.observers = PaperObservers()
        self.observers.restore()
        self._closed = False

    def overview(self) -> dict:
        jobs = repository.list_job_records()
        if any(job["status"] in {"QUEUED", "RUNNING"} for job in jobs):
            self.ensure_worker()
        return {
            "datasets": repository.list_dataset_records(), "strategies": repository.list_strategy_records(),
            "jobs": jobs, "experiments": list_experiments(),
            "sessions": list_sessions(), "worker_error": self.worker_error,
            "observers": repository.list_observers(),
            "live_trading_enabled": False,
            "defaults": {key: asdict(config) for key, config in zip(
                ("strategy", "simulation", "validation"), parse_config())},
        }

    def submit(self, payload: dict) -> dict:
        if not isinstance(payload, dict) or set(payload) != {"kind", "input", "request_id"}:
            raise ValueError("任务需提供 kind、input 和唯一 request_id。")
        kind, inputs = payload["kind"], payload["input"]
        request_id = _text(payload["request_id"], "请求编号", 100)
        if not re.fullmatch(r"[a-zA-Z0-9_-]{8,100}", request_id):
            raise ValueError("请求编号仅支持字母、数字、下划线和连字符，至少 8 位。")
        if not isinstance(inputs, dict):
            raise ValueError("任务 input 必须为对象。")
        if kind == "experiment":
            if set(inputs) != {"dataset_id", "strategy_id"}:
                raise ValueError("实验需要固定的数据快照与策略版本。")
            read_snapshot(inputs["dataset_id"])
            version = read_strategy(inputs["strategy_id"])
            if version["code_hash"] != _code_hash():
                raise ValueError("策略登记后代码已变更，请另存新版本。")
        elif kind == "capture":
            if set(inputs) - {"name", "symbols", "benchmark", "days", "manifest"}:
                raise ValueError("数据采集包含未知字段。")
            _text(inputs.get("name"), "快照名称", 100)
            if ("symbols" in inputs) == ("manifest" in inputs):
                raise ValueError("采集须选择证券代码，或提供有来源的历史证券池清单。")
            if "symbols" in inputs and (
                not isinstance(inputs["symbols"], list) or not 1 <= len(inputs["symbols"]) <= 20
                or any(not isinstance(symbol, str) or not re.fullmatch(r"[0-9]{6}", symbol)
                       for symbol in inputs["symbols"])
            ):
                raise ValueError("采集证券需为 1 至 20 个六位代码。")
            if "manifest" in inputs and not isinstance(inputs["manifest"], dict):
                raise ValueError("历史证券池清单必须为对象。")
            days = inputs.get("days", 1200)
            if type(days) is not int or not 60 <= days <= 3000:
                raise ValueError("采集日数需为 60 至 3000 的整数。")
        elif kind == "paper":
            if set(inputs) - {"run_id", "dataset_id"} or "run_id" not in inputs:
                raise ValueError("前向模拟需要来源实验，可选择今日快照。")
            report = load_experiment(inputs["run_id"])
            if report["synthetic"]:
                raise ValueError("合成实验不能创建真实市场前向模拟。")
            if report.get("code_hash") != _code_hash():
                raise ValueError("来源实验与当前代码不一致，请先重新研究。")
            if "dataset_id" in inputs:
                read_snapshot(inputs["dataset_id"])
        else:
            raise ValueError("未知研究任务类型。")
        job = repository.enqueue_job(kind, {**inputs, "_code_hash": _code_hash()}, request_id)
        self.ensure_worker()
        return job

    def ensure_worker(self) -> None:
        with self._guard:
            if self._closed:
                raise RuntimeError("研究服务正在关闭。")
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._work, name="research-worker", daemon=True)
                self._thread.start()

    def _work(self) -> None:
        drained = False
        try:
            with locked(self.root, ".worker.lock"):
                self.worker_error = None
                repository.interrupt_running_jobs()
                while not self._closed:
                    job = repository.claim_job()
                    if job is None:
                        drained = True
                        return
                    try:
                        if job["input"]["_code_hash"] != _code_hash():
                            raise ValueError("提交后代码已改变，任务禁止使用不同版本执行。")
                        result = self._execute(job)
                    except Exception as exc:
                        repository.finish_job(job["id"], error=f"{type(exc).__name__}: {str(exc)[:1500]}")
                    else:
                        repository.finish_job(job["id"], result=result)
        except RuntimeError:
            # A different process holding the same file lock owns this queue.
            pass
        except Exception as exc:
            self.worker_error = f"研究工作进程不可用：{type(exc).__name__}: {str(exc)[:500]}"
        finally:
            # A submission racing the last claim must not remain queued after the page closes.
            with self._guard:
                self._thread = None
                if drained and not self._closed and any(job["status"] == "QUEUED" for job in repository.list_job_records()):
                    self._thread = threading.Thread(target=self._work, name="research-worker", daemon=True)
                    self._thread.start()

    def close(self) -> None:
        self._closed = True
        self.observers.close()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=2)

    def _execute(self, job: dict) -> dict:
        payload = job["input"]
        if job["kind"] == "capture":
            options = {"benchmark": payload.get("benchmark", "000300"), "days": payload.get("days", 1200)}
            dataset = (capture_historical_dataset(payload["manifest"], **options) if "manifest" in payload
                       else capture_dataset(payload["symbols"], **options))
            record = store_dataset(dataset, payload["name"])
            return {"dataset_id": record["id"]}
        if job["kind"] == "experiment":
            dataset = read_snapshot(payload["dataset_id"])
            version = read_strategy(payload["strategy_id"])
            report = run_experiment(dataset, *parse_config(version["config"]))
            if payload["_code_hash"] != _code_hash():
                raise ValueError("计算期间代码发生变更，未发布实验报告，请重启后重新研究。")
            report["provenance"] = {
                "job_id": job["id"], "dataset_id": payload["dataset_id"],
                "strategy_id": version["id"], "strategy_version": version["version"],
                "strategy_name": version["name"], "strategy_fingerprint": version["fingerprint"],
            }
            output = save_experiment(report, dataset, experiment_root())
            return {"run_id": output.name, "strategy_id": version["id"], "dataset_id": payload["dataset_id"]}
        report = load_experiment(payload["run_id"])
        frozen = load_dataset(experiment_root() / report["run_id"] / "dataset.json")
        members = list(frozen.members_on(frozen.bars[frozen.benchmark][-1].trade_date))
        dataset = (read_snapshot(payload["dataset_id"]) if "dataset_id" in payload
                   else capture_dataset(members, frozen.benchmark, days=1200))
        if (dataset.synthetic or dataset.benchmark != frozen.benchmark
                or set(dataset.members_on(dataset.bars[dataset.benchmark][-1].trade_date)) != set(members)):
            raise ValueError("前向数据的基准和证券池必须与来源实验最终证券池一致。")
        config = {**report["config"], "strategy": report["holdout"]["frozen_strategy"]}
        strategy, simulation, _ = parse_config(config)
        state = create_session(dataset, strategy, simulation, provenance={
            "run_id": report["run_id"], "data_hash": report["data_hash"], "code_hash": report["code_hash"],
            "research_status": report["research_status"], "job_id": job["id"],
            "strategy": report.get("provenance"),
        })
        return {"session_id": state["session_id"], "run_id": report["run_id"]}
