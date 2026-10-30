from __future__ import annotations

from threading import Lock

from research.archive import experiment_root, list_experiments, load_experiment
from research.config import parse_config
from research.dataset import build_demo_dataset, parse_dataset
from research.experiment import run_experiment, save_experiment


_EXPERIMENT_LOCK = Lock()


def build_experiment_response(payload: dict) -> dict:
    if set(payload) - {"demo", "dataset", "config"}:
        raise ValueError("研究请求包含未知字段。")
    demo = payload.get("demo", False)
    if not isinstance(demo, bool) or demo == ("dataset" in payload):
        raise ValueError("必须且只能选择 demo=true 或上传 dataset。")
    config = parse_config(payload.get("config"))
    dataset = build_demo_dataset() if demo else parse_dataset(payload["dataset"])
    # 单用户服务一次只运行一个组合实验，避免多次点击耗尽本地计算资源。
    if not _EXPERIMENT_LOCK.acquire(blocking=False):
        raise RuntimeError("已有组合实验运行中，请稍后重试。")
    try:
        report = run_experiment(dataset, *config)
        output = save_experiment(report, dataset, experiment_root())
        return {"ok": True, "experiment": load_experiment(output.name)}
    finally:
        _EXPERIMENT_LOCK.release()
