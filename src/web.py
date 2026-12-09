from __future__ import annotations

import argparse
import errno
import json
import os
import secrets
import sqlite3
from dataclasses import asdict
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from threading import Lock

from api.portfolio import (
    build_create_portfolio_response,
    build_dashboard_response,
    build_portfolio_detail_response,
    build_portfolio_list_response,
    build_record_transaction_response,
    build_refresh_portfolio_response,
)
from api.research import build_backtest_response, build_evaluation_response
from api.experiments import build_experiment_response, list_experiments, load_experiment
from api.paper import build_paper_response
from api.workbench import validate_research_request, workbench_response
from research.workbench import ResearchWorkbench
from research.paper import list_sessions, get_session_view
from analysis.ml_model import ALGORITHMS
from analysis.market_scanner import MARKET_SCANNER
from analysis.market_scanner import refresh_market_regime_async
from analysis.scan_archive import start_daily_scan_scheduler
from execution.service import ExecutionService
from execution.gateway import ExecutionError
from execution.contracts import contract_spec as futures_contract_spec
from api.ops import build_data_health, build_ops_health
from data import bar_cache
from data.daily_refresh import start_daily_bars_refresher
from execution.scheduler import start_execution_scheduler
from data.industry import INDUSTRIES
from analysis.scanner import parse_symbols, scan_top_stocks
from analysis.regime import load_market_regime, regime_payload
from analysis.service import analyze_stock_sell, build_advice
from data.errors import DataRefreshError
from data.source import fetch_bars
from desktop.tonghuashun import BridgeError, TonghuashunBridge, validate_local_request
from output.formatter import advice_to_dict
from storage.migrations import initialize_database


STATIC_DIR = Path(__file__).with_name("web_static")
# 操作员与角色（SEC-01）：config/operators.json 或 EXECUTION_OPERATOR_TOKEN 配置后，会产生委托或改变授权的执行接口
# 需带 X-Operator-Token 并具备对应角色；只读接口不受影响。见 execution/operators.py。
from execution import operators as operator_registry


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="股票量价分析 Web 服务")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args(argv)

    initialize_database()
    server = _create_server(args.host, args.port)
    server.research_workbench = ResearchWorkbench()
    server.research_workbench.ensure_worker()
    MARKET_SCANNER.archive_enabled = True
    server.daily_scan_scheduler = start_daily_scan_scheduler(MARKET_SCANNER)
    server.execution_service = ExecutionService(contract_spec=futures_contract_spec, exclusive=True)
    if server.execution_service.executor_role != "primary":
        print("执行层：另一进程持有执行锁，本实例为只读备用实例，不会发送委托。")
    server.execution_scheduler = start_execution_scheduler(server.execution_service)
    server.daily_bars_refresher = start_daily_bars_refresher(bridge=server.desktop_bridge)
    if server.daily_bars_refresher is not None:
        from analysis.market_view import build_market_view
        server.daily_bars_refresher.after_refresh = lambda: build_market_view(server, MARKET_SCANNER, refresh=True)
    host, port = server.server_address
    print(f"Web 服务已启动：http://{host}:{port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        return 0
    finally:
        if getattr(server, "daily_scan_scheduler", None):
            server.daily_scan_scheduler.stop()
        if getattr(server, "execution_scheduler", None):
            server.execution_scheduler.stop()
        if getattr(server, "daily_bars_refresher", None):
            server.daily_bars_refresher.stop()
        if getattr(server, "execution_service", None):
            server.execution_service.release()
        server.research_workbench.close()
        server.server_close()
    return 0


def _create_server(host: str, port: int) -> ThreadingHTTPServer:
    candidate_ports = [port]
    if port == 8000:
        candidate_ports.extend(range(8001, 8011))

    for candidate_port in candidate_ports:
        try:
            server = ThreadingHTTPServer((host, candidate_port), QuantWebHandler)
            server.desktop_bridge = TonghuashunBridge(automation_path=Path("data/app/live_automation.json"))
            server.research_workbench = None
            server.research_lock = Lock()
            server.execution_service = ExecutionService(contract_spec=futures_contract_spec)
            return server
        except OSError as exc:
            if exc.errno != errno.EADDRINUSE:
                raise
            if port != 8000:
                raise SystemExit(
                    f"端口 {candidate_port} 已被占用，请换一个端口，例如：--port {candidate_port + 1}；"
                    "也可以使用 --port 0 自动选择空闲端口。"
                ) from exc

    raise SystemExit("端口 8000-8010 都已被占用，请使用 --port 0 自动选择空闲端口。")


class QuantWebHandler(SimpleHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(STATIC_DIR), **kwargs)

    def end_headers(self) -> None:
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        super().end_headers()

    def handle_one_request(self) -> None:
        try:
            super().handle_one_request()
        except (BrokenPipeError, ConnectionResetError):
            return

    def do_POST(self) -> None:
        path = urlsplit(self.path).path
        if path == "/api/research-workbench" or path.startswith("/api/research-workbench/"):
            self._handle_research_workbench(mutation=True)
            return
        if path == "/api/paper" or path.startswith("/api/paper/"):
            self._handle_paper(path, mutation=True)
            return
        if path.startswith("/api/client/"):
            self._handle_client_bridge(path.removeprefix("/api/client/"))
            return
        if path == "/api/advise":
            self._handle_advise()
            return
        if path == "/api/sell-advice":
            self._handle_sell_advice()
            return
        if path == "/api/scan":
            self._handle_scan()
            return
        if path == "/api/market-scan/start":
            self._handle_market_scan_start()
            return
        if path == "/api/market-scan/stop":
            MARKET_SCANNER.stop()
            self._send_json({"ok": True})
            return
        if path == "/api/evaluate":
            self._handle_evaluate()
            return
        if path == "/api/backtest":
            self._handle_backtest()
            return
        if path == "/api/experiments":
            self._handle_experiment(create=True)
            return
        if path == "/api/portfolios":
            self._handle_create_portfolio()
            return
        if path.startswith("/api/execution/"):
            self._handle_execution(path, mutation=True)
            return
        if path.startswith("/api/ops/"):
            self._handle_ops(path, mutation=True)
            return
        portfolio_route = _portfolio_route(path)
        if portfolio_route and portfolio_route[1] == "transactions":
            self._handle_record_transaction(portfolio_route[0])
            return
        if portfolio_route and portfolio_route[1] == "refresh":
            self._handle_refresh_portfolio(portfolio_route[0])
            return
        self.send_error(404)

    def do_GET(self) -> None:
        parsed = urlsplit(self.path)
        path = parsed.path
        if path == "/api/research-workbench" or path.startswith("/api/research-workbench/"):
            self._handle_research_workbench()
            return
        if path == "/api/paper" or path.startswith("/api/paper/"):
            self._handle_paper(path)
            return
        if path == "/api/client":
            self._handle_client_bridge()
            return
        if path == "/api/health":
            self._handle_health()
            return
        if path.startswith("/api/execution/"):
            self._handle_execution(path, mutation=False, query=parse_qs(parsed.query))
            return
        if path.startswith("/api/ops/"):
            self._handle_ops(path, mutation=False)
            return
        if path == "/api/market-view":
            from analysis.market_view import build_market_view
            try:
                force = parse_qs(parsed.query).get("refresh", ["0"])[0] == "1"
                self._send_json(build_market_view(self.server, MARKET_SCANNER, refresh=force))
            except Exception as exc:  # noqa: BLE001 - 市场判断只读，失败给出明确响应
                self.log_error("市场判断计算失败：%s", exc)
                self._send_json({"ok": False, "error": f"市场判断计算失败：{exc}"}, status=500)
            return
        if path == "/api/guide":
            from api.guide import build_guide
            try:
                self._send_json(build_guide(self.server, MARKET_SCANNER))
            except Exception as exc:  # noqa: BLE001 - 向导只读，失败给出明确响应
                self.log_error("向导读取失败：%s", exc)
                self._send_json({"ok": False, "error": f"向导读取失败：{exc}"}, status=500)
            return
        if path == "/api/trade/recommendations":
            from api.recommendations import build_buy_recommendations
            try:
                self._send_json(build_buy_recommendations(MARKET_SCANNER))
            except Exception as exc:  # noqa: BLE001 - 推荐只读，失败给出明确响应
                self.log_error("买入推荐读取失败：%s", exc)
                self._send_json({"ok": False, "error": f"买入推荐读取失败：{exc}"}, status=500)
            return
        if path == "/api/market-regime":
            force = parse_qs(parsed.query).get("refresh", ["0"])[0] == "1"
            self._send_json({"ok": True, "regime": regime_payload(load_market_regime(force=force))})
            return
        if path == "/api/dashboard":
            self._handle_dashboard(parse_qs(parsed.query))
            return
        if path == "/api/portfolios":
            self._handle_list_portfolios()
            return
        if path == "/api/experiments" or path.startswith("/api/experiments/"):
            self._handle_experiment(run_id=path.removeprefix("/api/experiments/") if path != "/api/experiments" else None)
            return
        portfolio_route = _portfolio_route(path)
        if portfolio_route and portfolio_route[1] == "":
            self._handle_portfolio_detail(portfolio_route[0])
            return
        if path == "/api/market-scan/status":
            self._send_json({"ok": True, "snapshot": asdict(self._market_scan_update(timeout=25))})
            return
        if path == "/api/market-scan/stream":
            self._handle_market_scan_stream()
            return
        super().do_GET()

    def _handle_paper(self, path: str, mutation: bool = False) -> None:
        try:
            if len(self.headers.get_all("Host", [])) != 1:
                raise BridgeError("LOCAL_ONLY", "本机请求 Host 无效。")
            validate_research_request(self.headers, mutation=mutation, token=self.server.desktop_bridge.token)
            parts = path.split("/")[3:]
            if not mutation:
                if not parts:
                    self._send_json({"ok": True, "sessions": list_sessions(),
                                     "request_token": self.server.desktop_bridge.token})
                elif len(parts) == 1:
                    self._send_json({"ok": True, "session": get_session_view(parts[0])})
                else:
                    self.send_error(404)
                return
            self.connection.settimeout(10)
            lengths = self.headers.get_all("Content-Length", [])
            if (len(lengths) != 1 or not lengths[0].isdigit()
                    or not 0 < int(lengths[0]) <= 1_000_000 or self.headers.get("Transfer-Encoding")):
                self.close_connection = True
                raise ValueError("模拟请求体无效。")
            payload = self._read_json()
            if not parts:
                response = build_paper_response(payload)
            elif len(parts) == 2:
                response = build_paper_response(payload, parts[0], parts[1])
            else:
                raise ValueError("模拟路径无效。")
            self._send_json(response, status=201 if not parts else 200)
        except BridgeError as exc:
            self.close_connection = True
            self._send_json({"ok": False, "error": str(exc)}, status=403)
        except LookupError as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=404)
        except DataRefreshError as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=502)
        except (ValueError, TimeoutError) as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=422)
        except RuntimeError as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=409)
        except OSError:
            self._send_json({"ok": False, "error": "模拟账本读取或存储失败。"}, status=503)

    def _handle_research_workbench(self, *, mutation: bool = False) -> None:
        try:
            validate_research_request(self.headers, mutation=mutation, token=self.server.desktop_bridge.token)
            parsed = urlsplit(self.path)
            parts = parsed.path.split("/")[3:]
            payload = None
            if mutation:
                self.connection.settimeout(30)
                lengths = self.headers.get_all("Content-Length", [])
                if (len(lengths) != 1 or not lengths[0].isdigit()
                        or self.headers.get("Transfer-Encoding")):
                    self.close_connection = True
                    raise ValueError("研究请求体无效。")
                payload = self._read_json(max_size=20_000_000)
            with self.server.research_lock:
                if self.server.research_workbench is None:
                    self.server.research_workbench = ResearchWorkbench()
                service = self.server.research_workbench
            response = workbench_response(service, parts, payload=payload, query=parse_qs(parsed.query))
            if not mutation and not parts:
                response["request_token"] = self.server.desktop_bridge.token
            self._send_json(response, status=202 if mutation and parts == ["jobs"] else 200)
        except BridgeError as exc:
            self.close_connection = True
            self._send_json({"ok": False, "error": str(exc)}, status=403)
        except LookupError as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=404)
        except (ValueError, TypeError, TimeoutError) as exc:
            self.close_connection = True
            self._send_json({"ok": False, "error": str(exc)}, status=422)
        except RuntimeError as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=409)
        except (OSError, sqlite3.Error):
            self._send_json({"ok": False, "error": "研究存储不可用，请检查磁盘及数据库，未发送任何实盘委托。"}, status=503)

    def _handle_client_bridge(self, action: str | None = None) -> None:
        from desktop.trading import TradeInputError
        bridge = self.server.desktop_bridge
        try:
            if len(self.headers.get_all("Host", [])) != 1:
                raise BridgeError("LOCAL_ONLY", "本机请求 Host 无效。")
            validate_local_request(
                bind_host=self.server.server_address[0], peer_host=self.client_address[0],
                port=self.server.server_address[1], headers=self.headers,
                mutation=action is not None, token=bridge.token,
            )
        except BridgeError as exc:
            self.close_connection = True
            self._send_json({"ok": False, "error": str(exc), "code": exc.code}, status=403)
            return
        try:
            if action is not None:
                self.connection.settimeout(5)
                lengths = self.headers.get_all("Content-Length", [])
                body_limit = 8192 if action == "automation-save" else 4096
                if (len(lengths) != 1 or not lengths[0].isdigit()
                        or not 0 < int(lengths[0]) <= body_limit or self.headers.get("Transfer-Encoding")):
                    raise ValueError("本机操作请求体无效。")
                payload = self._read_json()
                if action == "prepare-trade":
                    self._send_json({"ok": True, **bridge.prepare_trade(payload)})
                    return
                if action == "trade-form-probe":
                    if payload:
                        raise ValueError("交易页探测不接受参数。")
                    self._send_json({"ok": True, **bridge.probe_trade_form()})
                    return
                if action == "fill-trade":
                    self._send_json({"ok": True, **bridge.fill_trade(payload)})
                    return
                if action == "client-click":
                    self._send_json({"ok": True, **bridge.click_control(payload)})
                    return
                if action == "place-simulated-order":
                    self._send_json({"ok": True, **bridge.place_simulated_order(payload)})
                    return
                if action == "dismiss-dialog":
                    self._send_json({"ok": True, **bridge.dismiss_dialog()})
                    return
                if action == "confirm-simulated-order":
                    if payload:
                        raise ValueError("模拟盘确认不接受参数。")
                    self._send_json({"ok": True, **bridge.confirm_simulated_order()})
                    return
                if action == "automation-save":
                    self._send_json({"ok": True, "connection": bridge.configure_automation(payload)})
                    return
                if action == "automation-start":
                    bridge.start_automation(payload)
                if payload:
                    raise ValueError("本机操作不接受登录凭据、URL 或其他参数。")
                state = bridge.perform(action)
            else:
                state = bridge.status()
            if action in (None, "sync"):
                INDUSTRIES.refresh(MARKET_SCANNER.refresh_industries)
            self._send_json({"ok": True, "connection": state})
        except BridgeError as exc:
            response = {"ok": False, "error": str(exc), "code": exc.code, **getattr(exc, "extra", {})}
            if exc.code != "BUSY":
                response["connection"] = bridge.status()
            self._send_json(response, status=409 if exc.code in (
                "BUSY", "ACTION_UNAVAILABLE", "LIVE_TRADING_UNAVAILABLE", "CONFIG_CONFLICT") else 422)
        except TradeInputError as exc:
            self._send_json({"ok": False, "error": str(exc), "connection": bridge.status()}, status=400)
        except (ValueError, TimeoutError):
            self.close_connection = True
            self._send_json({"ok": False, "error": "本机操作请求无效。"}, status=400)

    def _handle_advise(self) -> None:
        try:
            payload = self._read_json()
            symbol = _normalize_symbol(str(payload.get("symbol", "")))
            algorithm = str(payload.get("algorithm", "robust_ensemble"))
            if not symbol:
                self._send_json({"ok": False, "error": "股票代码必须是 6 位数字。"}, status=400)
                return
            if algorithm not in ALGORITHMS:
                self._send_json({"ok": False, "error": "机器学习算法不支持。"}, status=400)
                return

            refresh = bool(payload.get("refresh", False))
            bars = fetch_bars(symbol, refresh=refresh)
            bars_meta = bar_cache.last_meta()
            regime = load_market_regime(force=refresh)
            advice = build_advice(symbol, bars, algorithm)
            chart_bars = bars[-90:]
            self._send_json(
                {
                    "ok": True,
                    "data": bars_meta,
                    "advice": advice_to_dict(advice),
                    "regime": regime_payload(regime),
                    "chart": _chart_payload(chart_bars),
                    "fund_flow": asdict(advice.fund_flow) if advice.fund_flow else None,
                    "divergence": asdict(advice.divergence) if advice.divergence else None,
                    "beginner": _beginner_payload(advice),
                }
            )
        except DataRefreshError as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=502)
        except RuntimeError as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=503)
        except json.JSONDecodeError:
            self._send_json({"ok": False, "error": "请求不是有效 JSON。"}, status=400)

    def _handle_sell_advice(self) -> None:
        try:
            payload = self._read_json()
            symbol = _normalize_symbol(str(payload.get("symbol", "")))
            if not symbol:
                self._send_json({"ok": False, "error": "股票代码必须是 6 位数字。"}, status=400)
                return
            cost_price = _parse_optional_float(payload.get("cost_price"))
            quantity = _parse_optional_float(payload.get("quantity"))
            max_loss_rate = _parse_float(payload.get("max_loss_rate"), 0.08)
            target_profit_rate = _parse_float(payload.get("target_profit_rate"), 0.20)
            sell_advice = analyze_stock_sell(symbol, cost_price, quantity, max_loss_rate, target_profit_rate)
            self._send_json(
                {
                    "ok": True,
                    "sell_advice": asdict(sell_advice),
                    "fund_flow_risk": asdict(sell_advice.fund_flow) if sell_advice.fund_flow else None,
                    "divergence_risk": asdict(sell_advice.divergence) if sell_advice.divergence else None,
                }
            )
        except DataRefreshError as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=502)
        except json.JSONDecodeError:
            self._send_json({"ok": False, "error": "请求不是有效 JSON。"}, status=400)

    def _handle_scan(self) -> None:
        try:
            payload = self._read_json()
            algorithm = str(payload.get("algorithm", "robust_ensemble"))
            symbols = parse_symbols(str(payload.get("symbols", "")).replace("\n", ","))
            top_n = _parse_int(payload.get("top"), 10)
            min_score = _parse_int(payload.get("min_score"), 52)
            if algorithm not in ALGORITHMS:
                self._send_json({"ok": False, "error": "机器学习算法不支持。"}, status=400)
                return
            if not symbols:
                self._send_json({"ok": False, "error": "请输入股票池。"}, status=400)
                return
            invalid_symbols = [symbol for symbol in symbols if not _normalize_symbol(symbol)]
            if invalid_symbols:
                self._send_json({"ok": False, "error": f"股票代码格式不正确：{', '.join(invalid_symbols)}"}, status=400)
                return

            results = scan_top_stocks(
                symbols=symbols,
                algorithm=algorithm,
                top_n=top_n,
                min_score=min_score,
            )
            self._send_json(
                {
                    "ok": True,
                    "results": [asdict(result) for result in results],
                    "scanned_count": len(symbols),
                    "top": top_n,
                    "min_score": min_score,
                }
            )
        except json.JSONDecodeError:
            self._send_json({"ok": False, "error": "请求不是有效 JSON。"}, status=400)

    def _handle_market_scan_start(self) -> None:
        try:
            payload = self._read_json()
            algorithm = str(payload.get("algorithm", "robust_ensemble"))
            top_n = _parse_int(payload.get("top"), 10)
            if algorithm not in ALGORITHMS:
                self._send_json({"ok": False, "error": "机器学习算法不支持。"}, status=400)
                return
            refresh_market_regime_async()
            MARKET_SCANNER.start(algorithm, top_n, pool=payload.get("pool", "gainers"), force=bool(payload.get("force")))
            INDUSTRIES.refresh(MARKET_SCANNER.refresh_industries)
            self._send_json({"ok": True, "snapshot": asdict(MARKET_SCANNER.snapshot())})
        except json.JSONDecodeError:
            self._send_json({"ok": False, "error": "请求不是有效 JSON。"}, status=400)
        except ValueError as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=400)

    def _handle_execution(self, path: str, *, mutation: bool, query: dict | None = None) -> None:
        service = getattr(self.server, "execution_service", None)
        if service is None:
            self._send_json({"ok": False, "error": "执行服务未初始化。"}, status=503)
            return
        try:
            # 只接受同源本机访问（与研究接口一致），不要求令牌；真实委托仍需页面逐笔确认。
            validate_research_request(self.headers, mutation=False, token="")
        except BridgeError as exc:
            self._send_json({"ok": False, "error": str(exc), "code": exc.code}, status=403)
            return
        parts = [part for part in path.split("/")[3:] if part]
        operator = operator_registry.resolve_operator(self.headers.get("X-Operator-Token", ""))
        service.set_operator(operator["name"] if operator else None)
        if mutation and operator_registry.gating_enabled():
            role = operator_registry.required_role(parts)
            if role and (operator is None or role not in operator["roles"]):
                message = ("该操作需要有效的操作令牌（X-Operator-Token）。" if operator is None
                           else f"操作员 {operator['name']} 没有「{operator_registry.ROLES[role]}」权限。")
                self._send_json({"ok": False, "error": message, "code": "OPERATOR_FORBIDDEN"}, status=403)
                return
        try:
            if mutation:
                try:
                    payload = self._read_json()
                except json.JSONDecodeError:
                    if parts[:1] in (["connect"], ["disconnect"], ["reconcile"], ["cancel-all"], ["account-snapshot"]) or parts == ["strategies", "run"] or (len(parts) == 3 and parts[2] == "ack"):
                        payload = {}
                    else:
                        raise
                result = _execution_mutation(service, parts, payload)
            elif parts == ["events"] and (query or {}).get("format", [""])[0] == "csv":
                self._send_text(service.events_csv(query or {}), "text/csv; charset=utf-8",
                                filename="execution-events.csv")
                return
            else:
                result = _execution_query(service, parts, query or {})
            if result is None:
                self._send_json({"ok": False, "error": "未知的执行接口。"}, status=404)
                return
            self._send_json({"ok": True, **result})
        except ExecutionError as exc:
            status = {"CONFIG_CONFLICT": 409, "STRATEGY_CONFLICT": 409, "ORDER_NOT_FOUND": 404, "EVENT_NOT_FOUND": 404,
                      "STRATEGY_NOT_FOUND": 404, "SIGNAL_NOT_FOUND": 404, "STORAGE_UNAVAILABLE": 503,
                      "EXECUTOR_STANDBY": 409}.get(exc.code, 422)
            self._send_json({"ok": False, "error": str(exc), "code": exc.code}, status=status)
        except json.JSONDecodeError:
            self._send_json({"ok": False, "error": "请求不是有效 JSON。"}, status=400)

    def _send_text(self, body: str, content_type: str, *, filename: str | None = None) -> None:
        data = body.encode("utf-8")
        try:
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            if filename:
                self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            return

    def _handle_ops(self, path: str, *, mutation: bool) -> None:
        try:
            validate_research_request(self.headers, mutation=False, token="")
        except BridgeError as exc:
            self._send_json({"ok": False, "error": str(exc), "code": exc.code}, status=403)
            return
        parts = [part for part in path.split("/")[3:] if part]
        try:
            if mutation:
                try:
                    payload = self._read_json()
                except json.JSONDecodeError:
                    payload = {}
                result = _ops_mutation(self.server, parts, payload)
            else:
                result = _ops_query(self.server, parts)
            if result is None:
                self._send_json({"ok": False, "error": "未知的运行接口。"}, status=404)
                return
            self._send_json({"ok": True, **result})
        except LookupError as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=404)
        except ValueError as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=422)
        except ExecutionError as exc:
            self._send_json({"ok": False, "error": str(exc), "code": exc.code}, status=422)
        except Exception as exc:  # noqa: BLE001 - 运维接口自身失败也要给出明确响应
            self.log_error("运行接口失败：%s", exc)
            self._send_json({"ok": False, "error": f"运行接口失败：{exc}"}, status=500)

    def _handle_health(self) -> None:
        try:
            initialize_database()
            self._send_json(
                {
                    "ok": True,
                    "service": "quantitative-system",
                    "database": "ready",
                }
            )
        except sqlite3.Error as exc:
            self.log_error("数据库健康检查失败：%s", exc)
            self._send_json({"ok": False, "error": "数据库不可用。"}, status=503)

    def _handle_dashboard(self, query: dict[str, list[str]]) -> None:
        try:
            portfolio_id = _optional_portfolio_id(query.get("portfolio_id", [None])[0])
            self._send_json(build_dashboard_response(portfolio_id))
        except LookupError as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=404)
        except ValueError as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=422)
        except sqlite3.Error as exc:
            self.log_error("仪表盘数据库读取失败：%s", exc)
            self._send_json(
                {"ok": False, "error": "仪表盘数据库读取失败。"},
                status=_database_error_status(exc),
            )

    def _handle_list_portfolios(self) -> None:
        try:
            self._send_json(build_portfolio_list_response())
        except sqlite3.Error as exc:
            self.log_error("组合列表读取失败：%s", exc)
            self._send_json(
                {"ok": False, "error": "组合列表读取失败。"},
                status=_database_error_status(exc),
            )

    def _handle_create_portfolio(self) -> None:
        try:
            self._send_json(build_create_portfolio_response(self._read_json()), status=201)
        except json.JSONDecodeError:
            self._send_json({"ok": False, "error": "请求不是有效 JSON。"}, status=400)
        except ValueError as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=422)
        except sqlite3.Error as exc:
            self.log_error("创建组合失败：%s", exc)
            self._send_json(
                {"ok": False, "error": "创建组合失败。"},
                status=_database_error_status(exc),
            )

    def _handle_portfolio_detail(self, portfolio_id: int) -> None:
        try:
            self._send_json(build_portfolio_detail_response(portfolio_id))
        except LookupError as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=404)
        except ValueError as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=422)
        except sqlite3.Error as exc:
            self.log_error("组合详情读取失败：%s", exc)
            self._send_json(
                {"ok": False, "error": "组合详情读取失败。"},
                status=_database_error_status(exc),
            )

    def _handle_record_transaction(self, portfolio_id: int) -> None:
        try:
            response = build_record_transaction_response(portfolio_id, self._read_json())
            self._send_json(
                response,
                status=200 if response.get("idempotent_replay") else 201,
            )
        except json.JSONDecodeError:
            self._send_json({"ok": False, "error": "请求不是有效 JSON。"}, status=400)
        except LookupError as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=404)
        except ValueError as exc:
            status = (
                409
                if (
                    "现金不足" in str(exc)
                    or "超过持仓" in str(exc)
                    or "同一 request_id 已用于不同" in str(exc)
                )
                else 422
            )
            self._send_json({"ok": False, "error": str(exc)}, status=status)
        except DataRefreshError as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=502)
        except sqlite3.Error as exc:
            self.log_error("记录交易失败：%s", exc)
            self._send_json(
                {"ok": False, "error": "记录交易失败。"},
                status=_database_error_status(exc),
            )

    def _handle_refresh_portfolio(self, portfolio_id: int) -> None:
        try:
            self._send_json(build_refresh_portfolio_response(portfolio_id))
        except LookupError as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=404)
        except ValueError as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=422)
        except sqlite3.Error as exc:
            self.log_error("刷新组合失败：%s", exc)
            self._send_json(
                {"ok": False, "error": "刷新组合失败。"},
                status=_database_error_status(exc),
            )

    def _handle_evaluate(self) -> None:
        try:
            self._send_json(build_evaluation_response(self._read_json()))
        except json.JSONDecodeError:
            self._send_json({"ok": False, "error": "请求不是有效 JSON。"}, status=400)
        except ValueError as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=422)
        except DataRefreshError as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=502)

    def _handle_backtest(self) -> None:
        try:
            self._send_json(build_backtest_response(self._read_json()))
        except json.JSONDecodeError:
            self._send_json({"ok": False, "error": "请求不是有效 JSON。"}, status=400)
        except ValueError as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=422)
        except DataRefreshError as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=502)

    def _handle_experiment(self, create: bool = False, run_id: str | None = None) -> None:
        try:
            if create:
                self._send_json(build_experiment_response(self._read_json()), status=201)
            elif run_id is not None:
                self._send_json({"ok": True, "experiment": load_experiment(run_id)})
            else:
                self._send_json({"ok": True, "experiments": list_experiments()})
        except json.JSONDecodeError:
            self._send_json({"ok": False, "error": "JSON 请求或报告无效。"}, status=400)
        except (ValueError, DataRefreshError) as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=422)
        except LookupError as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=404)
        except RuntimeError as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=409)
        except OSError:
            self._send_json({"ok": False, "error": "实验文件读取或留档失败。"}, status=503)

    def _market_scan_update(self, timeout: float = 0):
        snapshot = MARKET_SCANNER.snapshot()
        query = parse_qs(urlsplit(self.path).query)
        try:
            after = max(0, min(snapshot.version, int(query["after"][0])))
        except (KeyError, ValueError, IndexError):
            return snapshot
        return MARKET_SCANNER.wait_for_update(after, timeout)

    def _handle_market_scan_stream(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

        snapshot = self._market_scan_update()
        version = snapshot.version
        if not self._send_event(snapshot):
            return

        while True:
            snapshot = MARKET_SCANNER.wait_for_update(version, 25)
            version = snapshot.version
            if not self._send_event(snapshot):
                return

    def _read_json(self, max_size: int = 1_048_576) -> dict:
        try:
            content_length = int(self.headers.get("Content-Length", "0"))
        except ValueError as exc:
            raise json.JSONDecodeError("Content-Length 格式不正确", "", 0) from exc
        if content_length <= 0 or content_length > max_size:
            raise json.JSONDecodeError("请求体为空或过大", "", 0)
        raw_body = self.rfile.read(content_length)
        try:
            decoded_body = raw_body.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise json.JSONDecodeError("请求体必须使用 UTF-8 编码", "", 0) from exc
        payload = json.loads(
            decoded_body,
            parse_constant=_reject_json_constant,
        )
        if not isinstance(payload, dict):
            raise json.JSONDecodeError("JSON 顶层必须是对象", "", 0)
        return payload

    def _send_event(self, snapshot) -> bool:
        body = json.dumps({"ok": True, "snapshot": asdict(snapshot)}, ensure_ascii=True)
        try:
            self.wfile.write(f"data: {body}\n\n".encode("utf-8"))
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            return False
        return True

    def _send_json(self, payload: dict, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=True).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            return


def _execution_query(service, parts: list[str], query: dict):
    if parts == ["snapshot"]:
        return service.snapshot()
    if parts == ["status"]:
        return {"status": service.status(), "operator_token_required": operator_registry.gating_enabled(),
                "operator": service.current_operator()}
    if parts == ["whoami"]:
        operator = {"name": service.current_operator(), "roles": []}
        resolved = None
        if operator["name"]:
            resolved = next((o for o in operator_registry.load_operators() if o["name"] == operator["name"]), None)
        return operator_registry.describe({"name": resolved["name"], "roles": resolved["roles"]} if resolved else None)
    if parts == ["rules"]:
        from execution.rules import RULE_TYPES
        return {"rule_types": RULE_TYPES, "last_run": service.last_strategy_run}
    if parts == ["signals"]:
        return service.signals(query)
    if parts == ["contracts"]:
        return service.contracts()
    if parts == ["account-history"]:
        return service.account_history(query)
    if parts == ["orders"]:
        return service.orders(query)
    if len(parts) == 2 and parts[0] == "orders":
        return service.order_detail(parts[1])
    if parts == ["events"]:
        return service.events(query)
    if parts == ["risk"]:
        return {"risk": service.limits(), "halt": service.halt_state()}
    if parts == ["report"]:
        return service.daily_report(query)
    if parts == ["alerts"]:
        return service.alerts()
    if parts == ["alerts", "summary"]:
        summary = service.ops_summary()
        return {"counts": summary["counts"], "status": summary["status"]}
    if parts == ["strategies"]:
        return service.strategies()
    if len(parts) == 2 and parts[0] == "strategies":
        return service.strategy_detail(parts[1])
    if parts == ["holidays"]:
        return service.holidays()
    if parts == ["quote"]:
        return service.quote((query.get("symbol") or [""])[0])
    return None


def _ops_query(server, parts: list[str]):
    if parts == ["health"]:
        return build_ops_health(server)
    if parts == ["data-health"]:
        return build_data_health(server)
    if parts == ["bars-cache"]:
        refresher = getattr(server, "daily_bars_refresher", None)
        return {"cache": bar_cache.cache_status(), "refresher": refresher.status() if refresher else None}
    if parts == ["backups"]:
        from storage.backup import list_backups
        return {"backups": list_backups()}
    if parts == ["scheduler"]:
        scheduler = getattr(server, "execution_scheduler", None)
        return {"scheduler": scheduler.status() if scheduler else None}
    if parts == ["live-readiness"]:
        from api.ops import build_live_readiness
        return build_live_readiness(server)
    return None


def _ops_mutation(server, parts: list[str], payload: dict):
    if parts == ["backup"]:
        from storage.backup import create_backup
        record = create_backup(reason=str(payload.get("reason") or "manual")[:60])
        service = getattr(server, "execution_service", None)
        if service is not None:
            service.record_event("BACKUP", "info", f"已创建数据库备份 {record['name']}（{record['size'] // 1024} KB，完整性 {record['integrity']}）",
                                 detail={"name": record["name"], "sha256": record["sha256"]})
        return {"backup": record}
    if parts == ["backups", "verify"]:
        from storage.backup import verify_backup
        record = verify_backup(str(payload.get("name", "")))
        service = getattr(server, "execution_service", None)
        if service is not None:
            service.record_event("BACKUP_VERIFIED", "info" if record["restorable"] else "critical",
                                 f"备份 {record['name']} 恢复演练{'通过' if record['restorable'] else '失败'}：完整性 {record['integrity']}，哈希{'一致' if record['hash_match'] else '不一致'}",
                                 detail={"name": record["name"]})
        return {"backup": record}
    if parts == ["scheduler", "run"]:
        scheduler = getattr(server, "execution_scheduler", None)
        if scheduler is None:
            raise LookupError("调度器未启动。")
        return {"completed": scheduler.run_due_tasks(), "scheduler": scheduler.status()}
    if parts == ["bars-refresh"]:
        refresher = getattr(server, "daily_bars_refresher", None)
        if refresher is None:
            raise LookupError("日线刷新线程未启动（DAILY_BARS_REFRESH=0）。")
        if refresher.running:
            return {"started": False, "refresher": refresher.status(), "note": "刷新正在进行中"}
        symbols = payload.get("symbols") if isinstance(payload.get("symbols"), list) else None
        import threading as _threading
        _threading.Thread(target=refresher.refresh_now, kwargs={"trigger": "manual", "symbols": symbols},
                          name="daily-bars-refresh-manual", daemon=True).start()
        return {"started": True, "targets": len(symbols) if symbols is not None else len(refresher.symbols()),
                "refresher": refresher.status()}
    return None


def _execution_mutation(service, parts: list[str], payload: dict):
    if parts == ["order"]:
        return service.place_order(payload)
    if parts == ["cancel"]:
        return service.cancel_order(payload.get("order_id"))
    if parts == ["mark"]:
        return service.set_mark(payload.get("symbol"), payload.get("price"))
    if parts == ["connect"]:
        return service.connect_live(payload)
    if parts == ["disconnect"]:
        return service.use_simulation()
    if parts == ["risk"]:
        return {"risk": service.save_limits(payload)}
    if parts == ["halt"]:
        return service.set_halt(payload)
    if parts == ["reconcile"]:
        if payload:
            raise ExecutionError("BAD_REQUEST", "对账不接受参数。")
        return {"reconcile": service.reconcile(trigger="manual")}
    if parts == ["plan"]:
        return service.plan_rebalance(payload)
    if parts == ["alerts"]:
        return service.save_alerts(payload)
    if parts == ["strategies"]:
        return service.save_strategy(payload)
    if parts == ["strategies", "run"]:
        return {"run": service.run_strategies(trigger="manual", strategy_id=(payload or {}).get("strategy_id") or None)}
    if len(parts) == 3 and parts[0] == "strategies" and parts[2] == "rule":
        return service.save_strategy_rule(parts[1], payload)
    if len(parts) == 2 and parts[0] == "strategies":
        return service.save_strategy(payload, strategy_id=parts[1])
    if len(parts) == 3 and parts[0] == "strategies" and parts[2] == "status":
        return service.set_strategy_status(parts[1], payload)
    if parts == ["holidays"]:
        return service.save_holidays(payload)
    if parts == ["cancel-all"]:
        if payload:
            raise ExecutionError("BAD_REQUEST", "撤销全部挂单不接受参数。")
        return service.cancel_all()
    if parts == ["signals"]:
        return service.register_signals(payload)
    if parts == ["signals", "plan"]:
        return service.plan_from_signals(payload)
    if parts == ["signals", "status"]:
        return service.set_signal_status(payload)
    if parts == ["contracts"]:
        return service.save_contract_override(payload)
    if parts == ["account-snapshot"]:
        return service.record_account_snapshot(source="manual")
    if len(parts) == 3 and parts[0] == "events" and parts[2] == "ack":
        return service.acknowledge_event(parts[1])
    return None


def _normalize_symbol(symbol: str) -> str:
    cleaned = symbol.strip()
    if cleaned.isdigit() and len(cleaned) == 6:
        return cleaned
    return ""


def _reject_json_constant(value: str) -> None:
    raise json.JSONDecodeError(f"JSON 不允许常量 {value}", value, 0)


def _parse_int(value, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _parse_float(value, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _parse_optional_float(value) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _portfolio_route(path: str) -> tuple[int, str] | None:
    parts = [part for part in path.split("/") if part]
    if len(parts) not in {3, 4} or parts[:2] != ["api", "portfolios"]:
        return None
    try:
        portfolio_id = int(parts[2])
    except ValueError:
        return None
    if portfolio_id <= 0:
        return None
    action = parts[3] if len(parts) == 4 else ""
    if action not in {"", "transactions", "refresh"}:
        return None
    return portfolio_id, action


def _optional_portfolio_id(value: str | None) -> int | None:
    if value in (None, ""):
        return None
    try:
        portfolio_id = int(value)
    except ValueError as exc:
        raise ValueError("portfolio_id 必须是正整数。") from exc
    if portfolio_id <= 0:
        raise ValueError("portfolio_id 必须是正整数。")
    return portfolio_id


def _database_error_status(exc: sqlite3.Error) -> int:
    if isinstance(exc, sqlite3.OperationalError):
        return 503
    return 500


def _chart_payload(bars) -> dict:
    return {
        "dates": [bar.trade_date.isoformat() for bar in bars],
        "opens": [bar.open for bar in bars],
        "highs": [bar.high for bar in bars],
        "lows": [bar.low for bar in bars],
        "closes": [bar.close for bar in bars],
        "volumes": [bar.volume for bar in bars],
    }


def _beginner_payload(advice) -> dict:
    action_map = {
        "BUY": "可以进入买入观察，但仍建议控制仓位",
        "WATCH": "暂时观察，等待更强确认",
        "HOLD": "信号中性，不急着买入",
        "AVOID": "不建议下一个交易日买进",
        "NO_DATA": "数据不足，不能判断",
    }
    return {
        "headline": action_map.get(advice.action, advice.action),
        "plain_language": [
            "模型估计基于历史量价及扣费后标签，未经样本外验证，不代表实际盈利概率。",
            "判断是否可信时，优先同时看趋势、成交量、20 日位置和风险提示，不能只看概率。",
            "如果概率低但趋势理由偏强，说明技术面有亮点，但历史相似样本并不支持立刻买。",
            "新手更适合把结论当成筛选器，再结合仓位、止损和市场环境做决定。",
        ],
        "next_steps": [
            "不要满仓买入单只股票。",
            "优先观察次日是否放量上涨，而不是只看开盘涨跌。",
            "若跌破 20 日均线或放量下跌，应降低买入意愿。",
            "每次交易前先确定最大可承受亏损。",
        ],
    }


if __name__ == "__main__":
    raise SystemExit(main())
