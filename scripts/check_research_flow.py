"""Run isolated research-chain scenarios without real market or account access."""
from __future__ import annotations

import http.client
import json
import os
import tempfile
import threading
import time
from dataclasses import replace
from datetime import datetime, time as clock_time
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="quant-research-") as directory:
        root = Path(directory)
        settings = {
            "QUANT_DB_PATH": str(root / "app.db"), "QUANT_RESEARCH_DIR": str(root / "research"),
            "QUANT_EXPERIMENT_DIR": str(root / "experiments"), "QUANT_PAPER_DIR": str(root / "paper"),
        }
        with patch.dict(os.environ, settings):
            from research.dataset import build_demo_dataset
            from research.archive import load_experiment
            from research.paper import load_session
            from research.workbench import ResearchWorkbench
            from storage import research_repository as repository
            from web import _create_server

            server = _create_server("127.0.0.1", 0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            token = None
            checks = 0

            def request(method, route="", payload=None, *, authorized=True, origin=None):
                connection = http.client.HTTPConnection(*server.server_address, timeout=30)
                headers = {"Content-Type": "application/json"}
                if authorized and token:
                    headers["X-Research-Token"] = token
                if origin:
                    headers["Origin"] = origin
                try:
                    connection.request(method, "/api/research-workbench" + route,
                                       body=None if payload is None else json.dumps(payload), headers=headers)
                    response = connection.getresponse()
                    return response.status, json.loads(response.read())
                finally:
                    connection.close()

            def post(route, payload, expected=200):
                status, body = request("POST", route, payload)
                assert status == expected, (status, body)
                return body

            def submit(kind, inputs, request_id):
                return post("/jobs", {"kind": kind, "input": inputs, "request_id": request_id}, 202)["job"]

            def finished(identifier, expected="SUCCEEDED"):
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline:
                    status, body = request("GET", f"/jobs/{identifier}")
                    assert status == 200, body
                    if body["job"]["status"] not in {"QUEUED", "RUNNING"}:
                        assert body["job"]["status"] == expected, body["job"]
                        return body["job"]
                    time.sleep(0.02)
                raise AssertionError("Research task did not finish")

            try:
                # Given no research state / When reading / Then return defaults and a mutation token.
                status, overview = request("GET")
                assert status == 200 and overview["datasets"] == []
                token = overview["request_token"]
                checks += 1

                # Given missing token or hostile origin / When mutating / Then reject.
                assert request("POST", "/datasets", {"demo": True, "name": "blocked"}, authorized=False)[0] == 403
                assert request("POST", "/datasets", {"demo": True, "name": "blocked"},
                               origin="https://attacker.invalid")[0] == 403
                checks += 1

                # Given identical immutable inputs / When registering twice / Then reuse records.
                dataset = post("/datasets", {"demo": True, "name": "Engineering demo"})["dataset"]
                assert post("/datasets", {"demo": True, "name": "Second name"})["dataset"]["id"] == dataset["id"]
                strategy_input = {
                    "name": "Research scenario", "owner": "Local check",
                    "description": "Engineering fixture only; no real money or performance claim.",
                    "config": overview["defaults"],
                }
                strategy = post("/strategies", strategy_input)["strategy"]
                assert post("/strategies", strategy_input)["strategy"]["id"] == strategy["id"]
                checks += 1

                # Given a fixed data/version pair / When queued / Then preserve provenance and idempotency.
                inputs = {"dataset_id": dataset["id"], "strategy_id": strategy["id"]}
                job = submit("experiment", inputs, "scenario-first")
                assert submit("experiment", inputs, "scenario-first")["id"] == job["id"]
                result = finished(job["id"])["result"]
                report = load_experiment(result["run_id"])
                assert report["provenance"]["strategy_id"] == strategy["id"]
                assert report["data_hash"] == dataset["id"] and report["live_trading_enabled"] is False
                assert report["environment"]["bootstrap_seed"] == 230923
                checks += 1

                # Given repeated experiments / When comparing / Then disclose repeated use.
                second = finished(submit("experiment", inputs, "scenario-second")["id"])
                comparison = request("GET", f'/compare?runs={result["run_id"]},{second["result"]["run_id"]}')[1]["comparison"]
                assert comparison["comparable"]
                assert comparison["experiments"][1]["prior_reports_for_same_data"] >= 1
                checks += 1

                # Given synthetic results / When requesting forward evidence / Then block.
                post("/jobs", {"kind": "paper", "input": {"run_id": result["run_id"]},
                               "request_id": "scenario-synthetic-paper"}, 422)
                checks += 1

                # Given valid config but insufficient history / When run / Then retain the failed job.
                long_config = json.loads(json.dumps(overview["defaults"]))
                long_config["validation"]["train_days"] = 1500
                long_version = post("/strategies", {**strategy_input, "config": long_config})["strategy"]
                post("/jobs", {"kind": "experiment", "input": {**inputs, "strategy_id": long_version["id"]},
                               "request_id": "scenario-first"}, 409)
                failed = finished(submit("experiment", {**inputs, "strategy_id": long_version["id"]},
                                         "scenario-too-short")["id"], "FAILED")
                assert "数据不足" in failed["error"]
                checks += 1

                # Given a corrupted frozen snapshot / When submitting / Then fail before queueing.
                snapshot_path = root / "research" / "datasets" / f'{dataset["id"]}.json'
                original = snapshot_path.read_bytes()
                try:
                    snapshot_path.write_text("{}", encoding="utf-8")
                    post("/jobs", {"kind": "experiment", "input": inputs, "request_id": "scenario-corrupt"}, 422)
                finally:
                    snapshot_path.write_bytes(original)
                checks += 1

                # This fixture is deliberately labelled non-synthetic to exercise the gate;
                # it is NOT real market evidence and is deleted with the temporary directory.
                source = replace(build_demo_dataset(), synthetic=False, source="Engineering fixture; NOT real market evidence")
                real_record = post("/datasets", {"name": "Gate fixture only", "dataset": source.to_dict()})["dataset"]
                real_job = finished(submit("experiment", {**inputs, "dataset_id": real_record["id"]},
                                          "scenario-gate-experiment")["id"])
                real_run_id = real_job["result"]["run_id"]
                observed = datetime.combine(source.bars[source.benchmark][-1].trade_date,
                                            clock_time(16), ZoneInfo("Asia/Shanghai"))
                with patch("research.paper._now", return_value=observed):
                    forward = finished(submit("paper", {"run_id": real_run_id, "dataset_id": real_record["id"]},
                                              "scenario-forward")["id"])
                session = load_session(forward["result"]["session_id"])
                assert session["provenance"]["run_id"] == real_run_id
                assert session["config"]["strategy"] == load_experiment(real_run_id)["holdout"]["frozen_strategy"]
                assert session["live_trading_enabled"] is False and session["qualified_days"] == 0
                checks += 1

                # Given an observer / When stopped / Then preserve simulation state and stop future work.
                def fake_watch(_identifier, *, stop_event, **_kwargs):
                    stop_event.wait(10)
                with patch("research.observers.watch_session", side_effect=fake_watch):
                    identifier = session["session_id"]
                    started = post(f"/observers/{identifier}/start", {"interval_seconds": 60})
                    assert started["observer"]["enabled"]
                    server.research_workbench.close()
                    server.research_workbench = ResearchWorkbench()
                    assert repository.get_observer(identifier)["enabled"]
                    stopped = post(f"/observers/{identifier}/stop", {})
                    assert not stopped["observer"]["enabled"]
                checks += 1

                # Given process interruption / When restarted / Then never replay an unknown running job.
                service = server.research_workbench
                service.close()
                orphan = repository.enqueue_job("experiment", {**inputs, "_code_hash": report["code_hash"]}, "scenario-orphan")
                assert repository.claim_job()["id"] == orphan["id"]
                server.research_workbench = ResearchWorkbench()
                server.research_workbench.ensure_worker()
                finished(orphan["id"], "INTERRUPTED")
                assert repository.get_job_record(job["id"])["status"] == "SUCCEEDED"
                checks += 1

                print(f"Passed {checks} isolated research-chain scenarios; no real market, account or order access.")
            finally:
                if server.research_workbench is not None:
                    server.research_workbench.close()
                server.shutdown()
                server.server_close()
                thread.join(timeout=3)


if __name__ == "__main__":
    main()
