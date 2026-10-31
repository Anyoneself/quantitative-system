"""执行服务：持有当前激活的执行网关，对上层（API/CLI）提供统一入口，并负责交易闭环的
持久化（订单档案、成交、事件）、下单前风控、暂停新增、日报与追溯。

默认使用本地模拟执行器；真实期货通道（CTP / tqsdk）只在用户显式 connect_live 且 sidecar 可达时启用，
连接失败不切换、不回落。所有委托在发送前先落库为意图（ORD-03），风控结果随委托一起留档（RISK-06）；
执行档案不可写时拒绝发送新委托，而不是发出无记录的委托。
"""
from __future__ import annotations

import contextlib
import csv
import fcntl
import io
import json
import uuid
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from execution.gateway import ExecutionError, ExecutionGateway, SimulationGateway
from execution.models import TERMINAL_STATUSES, Order, OrderRequest
from execution.risk import DEFAULT_LIMITS, RiskCheck, _symbol_allowed, evaluate_order, validate_limits
from execution.rules import evaluate_rule, required_points, validate_rule
from execution.contracts import PRODUCT_SPECS, _product
from storage import execution_repository as repo
from storage.connection import connect_database, resolve_database_path

SHANGHAI = ZoneInfo("Asia/Shanghai")
LIMITS_KEY = "risk_limits"
HALT_KEY = "halt"
ALERTS_KEY = "alerts"
HOLIDAYS_KEY = "holidays"
RELEASE_KEY = "live_release"
CONTRACTS_KEY = "contract_overrides"
SIGNAL_STATUS_LABELS = {"NEW": "待处理", "PLANNED": "已生成计划", "EXECUTED": "已执行", "EXPIRED": "已过期", "CANCELLED": "已取消"}
STRATEGY_STATUS_LABELS = {"DRAFT": "草稿", "ACTIVE": "启用", "PAUSED": "暂停", "ARCHIVED": "归档"}
SEVERITY_RANK = {"info": 0, "warning": 1, "critical": 2}
DEFAULT_ALERTS = {"enabled": False, "webhook_url": "", "min_severity": "warning"}
OPEN_STATUSES = ("PENDING", "SUBMITTED", "PARTIAL")
STATUS_LABELS = {"PENDING": "待报", "SUBMITTED": "已报", "PARTIAL": "部分成交", "FILLED": "全部成交",
                 "CANCELLED": "已撤单", "REJECTED": "已拒绝", "UNKNOWN": "结果未知"}


class ExecutionService:
    def __init__(self, gateway: ExecutionGateway | None = None, *, initial_cash: float = 200000.0,
                 contract_spec=None, db_path=None, clock=time.time, exclusive: bool = False):
        self._lock = threading.RLock()
        self._marks: dict[str, float] = {}
        self._base_contract_spec = contract_spec or (lambda symbol: {"multiplier": 1.0, "margin_rate": 0.10})
        self._overrides_cache: tuple[float, dict] | None = None
        self._contract_spec = self._spec_with_overrides
        self._db_path = db_path
        self._clock = clock
        self._simulation = gateway if isinstance(gateway, SimulationGateway) else SimulationGateway(
            initial_cash=initial_cash, price_source=self._marks.get, contract_spec=self._contract_spec)
        self._gateway = gateway or self._simulation
        # 单执行者（OPS-06）：Web 进程以 exclusive=True 持有文件锁；拿不到锁的实例只读，拒绝一切会产生委托或改变授权的操作。
        self.executor_role = "primary"
        self._lock_handle = None
        if exclusive:
            self._acquire_executor_lock()
        self._day_anchor: tuple[str, float] | None = None  # (上海日期, 当日起始实现盈亏)
        self.storage_error: str | None = None
        self._recovered = False
        self.last_recovery: dict | None = None
        self.last_reconcile: dict | None = None
        self._alert_recent: dict[tuple[str, str], float] = {}
        self._operator = threading.local()
        self.last_strategy_run: dict | None = None
        self.alert_status: dict = {"delivered": 0, "failed": 0, "last_error": "", "last_delivered_at": None}

    # ---------- 单执行者锁 ----------
    def _acquire_executor_lock(self) -> None:
        path = resolve_database_path(self._db_path).parent / ".execution.lock"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            handle = open(path, "a+")  # noqa: SIM115 - 需要长期持有
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._lock_handle = handle
            self.executor_role = "primary"
        except OSError:
            self.executor_role = "standby"

    def _require_primary(self) -> None:
        if self.executor_role != "primary":
            raise ExecutionError("EXECUTOR_STANDBY", "本实例未持有执行锁（另一进程正在运行执行层），只读，不能下单、撤单或更改授权。")

    def release(self) -> None:
        if self._lock_handle is not None:
            try:
                fcntl.flock(self._lock_handle.fileno(), fcntl.LOCK_UN)
                self._lock_handle.close()
            except OSError:
                pass
            self._lock_handle = None

    # ---------- 合约规格（DATA-01）：内置表 + 用户覆盖 ----------
    def _spec_with_overrides(self, symbol: str) -> dict:
        base = dict(self._base_contract_spec(symbol))
        overrides = self._contract_overrides()
        bare = symbol.split(".", 1)[-1]
        product = _product(bare)
        override = overrides.get(symbol) or overrides.get(bare) or overrides.get(product)
        if override:
            base.update({"multiplier": float(override["multiplier"]), "margin_rate": float(override["margin_rate"]),
                         "override": True})
        return base

    def _contract_overrides(self) -> dict:
        now = self._clock()
        if self._overrides_cache and now - self._overrides_cache[0] < 5:
            return self._overrides_cache[1]
        record = self._with_db(lambda c: repo.get_setting(c, CONTRACTS_KEY), required=False)
        overrides = dict(record["value"]) if record else {}
        self._overrides_cache = (now, overrides)
        return overrides

    def contracts(self) -> dict:
        overrides = self._contract_overrides()
        products = []
        for product, (multiplier, margin_rate) in sorted(PRODUCT_SPECS.items()):
            override = overrides.get(product)
            products.append({"key": product, "multiplier": float(override["multiplier"]) if override else multiplier,
                             "margin_rate": float(override["margin_rate"]) if override else margin_rate,
                             "default_multiplier": multiplier, "default_margin_rate": margin_rate,
                             "source": "覆盖" if override else "内置"})
        extra = [{"key": key, "multiplier": float(value["multiplier"]), "margin_rate": float(value["margin_rate"]),
                  "default_multiplier": None, "default_margin_rate": None, "source": "覆盖"}
                 for key, value in sorted(overrides.items()) if key not in PRODUCT_SPECS]
        return {"contracts": products + extra, "overrides": overrides,
                "note": "内置为常见近似值，真实通道以柜台参数为准；覆盖值用于模拟撮合与保证金估算。"}

    def save_contract_override(self, payload: dict) -> dict:
        if not isinstance(payload, dict) or not isinstance(payload.get("key"), str) or not 1 <= len(payload["key"].strip()) <= 32:
            raise ExecutionError("BAD_REQUEST", "需要 1 到 32 字符的品种前缀或合约代码。")
        key = payload["key"].strip()
        overrides = dict(self._contract_overrides())
        if payload.get("remove"):
            overrides.pop(key, None)
            message = f"已删除合约规格覆盖 {key}，恢复内置值"
        else:
            multiplier, margin_rate = payload.get("multiplier"), payload.get("margin_rate")
            for name, value, low, high in (("multiplier", multiplier, 0.0001, 1e7), ("margin_rate", margin_rate, 0.0001, 1.0)):
                if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
                    raise ExecutionError("BAD_REQUEST", f"{name} 必须在 {low} 到 {high} 之间。")
            overrides[key] = {"multiplier": float(multiplier), "margin_rate": float(margin_rate)}
            message = f"合约规格覆盖 {key}：乘数 {multiplier}，保证金率 {margin_rate}"
        self._with_db(lambda c: repo.save_setting(c, CONTRACTS_KEY, overrides, expected_revision=None), required=True)
        self._overrides_cache = None
        self._with_db(lambda c: self._event(c, "CONTRACT_OVERRIDE", "info", message, detail=overrides.get(key)), required=False)
        return self.contracts()

    # ---------- 存储 ----------
    @contextlib.contextmanager
    def _db(self):
        connection = connect_database(self._db_path)
        try:
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _with_db(self, fn, *, required: bool):
        try:
            with self._db() as connection:
                result = fn(connection)
            self.storage_error = None
            return result
        except sqlite3.Error as exc:
            self.storage_error = f"{type(exc).__name__}: {exc}"
            if required:
                raise ExecutionError("STORAGE_UNAVAILABLE", f"执行档案不可写，已拒绝该操作：{exc}") from exc
            return None

    def set_operator(self, name: str | None) -> None:
        """当前请求的操作者（由 Web 层按令牌解析），写入该线程后续产生的事件。"""
        self._operator.name = name

    def current_operator(self) -> str | None:
        return getattr(self._operator, "name", None)

    def _event(self, connection, kind: str, severity: str, message: str, *, order_id: str | None = None,
               detail: dict | None = None) -> None:
        repo.insert_event(connection, at=self._clock(), kind=kind, severity=severity, message=message,
                          gateway=self._gateway.name, order_id=order_id, detail=detail, operator=self.current_operator())
        self._notify(kind, severity, message, order_id)

    def record_event(self, kind: str, severity: str, message: str, *, order_id: str | None = None,
                     detail: dict | None = None) -> None:
        """供其他模块（备份、调度）写入运行事件。"""
        self._with_db(lambda c: self._event(c, kind, severity, message, order_id=order_id, detail=detail), required=False)

    # ---------- 告警推送（OPS-03） ----------
    def alerts(self) -> dict:
        record = self._with_db(lambda c: repo.get_setting(c, ALERTS_KEY), required=False)
        value = {**DEFAULT_ALERTS, **(record["value"] if record else {})}
        return {"alerts": value, "revision": record["revision"] if record else 0, "status": self.alert_status}

    def save_alerts(self, payload: dict) -> dict:
        if not isinstance(payload, dict):
            raise ExecutionError("BAD_REQUEST", "请求必须是对象。")
        value = dict(DEFAULT_ALERTS)
        if "enabled" in payload:
            if not isinstance(payload["enabled"], bool):
                raise ExecutionError("BAD_REQUEST", "enabled 必须是布尔值。")
            value["enabled"] = payload["enabled"]
        url = str(payload.get("webhook_url", "")).strip()
        if url and not (url.startswith("https://") or url.startswith("http://")) or len(url) > 500:
            raise ExecutionError("BAD_REQUEST", "webhook_url 必须是 http(s) 地址且不超过 500 字符。")
        if value["enabled"] and not url:
            raise ExecutionError("BAD_REQUEST", "启用推送需要填写 webhook 地址。")
        value["webhook_url"] = url
        severity = str(payload.get("min_severity", "warning"))
        if severity not in SEVERITY_RANK:
            raise ExecutionError("BAD_REQUEST", "min_severity 只能是 info / warning / critical。")
        value["min_severity"] = severity
        record = self._with_db(lambda c: repo.save_setting(c, ALERTS_KEY, value, expected_revision=None), required=True)
        return {"alerts": record["value"], "revision": record["revision"], "status": self.alert_status}

    def _notify(self, kind: str, severity: str, message: str, order_id: str | None) -> None:
        try:
            settings = self.alerts()["alerts"]
        except Exception:  # noqa: BLE001
            return
        if not settings.get("enabled") or not settings.get("webhook_url"):
            return
        if SEVERITY_RANK.get(severity, 0) < SEVERITY_RANK.get(settings.get("min_severity", "warning"), 1):
            return
        now = self._clock()
        key = (kind, message)
        self._alert_recent = {k: v for k, v in self._alert_recent.items() if now - v < 300}
        if key in self._alert_recent:
            return  # 5 分钟内同类同文告警去重
        self._alert_recent[key] = now
        body = json.dumps({"source": "quantitative-system", "kind": kind, "severity": severity, "message": message,
                           "order_id": order_id, "gateway": self._gateway.name, "at": now}, ensure_ascii=False).encode()
        threading.Thread(target=self._deliver, args=(settings["webhook_url"], body), daemon=True).start()

    def _deliver(self, url: str, body: bytes) -> None:
        request = urllib.request.Request(url, data=body, method="POST", headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=8) as response:
                response.read()
            self.alert_status["delivered"] += 1
            self.alert_status["last_delivered_at"] = self._clock()
            self.alert_status["last_error"] = ""
        except (urllib.error.URLError, OSError, ValueError) as exc:
            self.alert_status["failed"] += 1
            self.alert_status["last_error"] = str(exc)[:200]

    # ---------- 标记价 / 通道 ----------
    def set_mark(self, symbol: str, price: float) -> dict:
        if not isinstance(symbol, str) or not symbol:
            raise ExecutionError("BAD_SYMBOL", "缺少合约。")
        try:
            value = float(price)
        except (TypeError, ValueError) as exc:
            raise ExecutionError("BAD_PRICE", "标记价非法。") from exc
        if value <= 0 or value > 1_000_000:
            raise ExecutionError("BAD_PRICE", "标记价必须大于 0。")
        with self._lock:
            self._marks[symbol] = value
            matched = self._simulation.retry_open_orders() if hasattr(self._simulation, "retry_open_orders") else 0
        self._with_db(lambda c: repo.insert_price(c, symbol, self._clock(), value, "mark"), required=False)
        if matched:
            self._sync_gateway_state()
        return {"symbol": symbol, "mark": value, "matched": matched}

    @property
    def gateway(self) -> ExecutionGateway:
        return self._gateway

    def use_gateway(self, gateway: ExecutionGateway) -> None:
        with self._lock:
            previous = self._gateway
            self._gateway = gateway
            self._day_anchor = None
            if previous is not None and previous is not gateway:
                try:
                    previous.close()
                except Exception:
                    pass

    def connect_live(self, payload: dict) -> dict:
        """显式切换到真实期货通道（CTP sidecar）。连接失败不切换、不回落到模拟；连接后立即对账核实。"""
        self._require_primary()
        from execution.ctp_gateway import CtpGateway
        payload = payload or {}
        base_url = str(payload.get("base_url") or "http://127.0.0.1:8765")
        if payload.get("confirm") is not True:
            raise ExecutionError("CONFIRM_REQUIRED", "连接真实通道需要确认发布记录（confirm=true）。")
        limits_record = self.limits()
        if limits_record["defaults"]:
            raise ExecutionError("LIMITS_UNSAVED", "实盘前必须先按自己的风险承受能力保存风控限额，默认值不能作为实盘限额。")
        gateway = CtpGateway(base_url=base_url)
        try:
            gateway.connect()  # 失败抛 ExecutionError，上层据此返回错误
        except ExecutionError as exc:
            self._with_db(lambda c: self._event(c, "CONNECT_FAILED", "warning", f"连接 CTP 网关失败：{exc}",
                                                detail={"base_url": base_url, "code": exc.code}), required=False)
            raise
        self.use_gateway(gateway)
        strategies = self._with_db(lambda c: repo.list_strategies(c, include_archived=False), required=False) or []
        release = {
            "base_url": base_url, "limits_revision": limits_record["revision"], "limits": limits_record["limits"],
            "halted": self.halt_state()["halted"], "active_strategies": [s["id"] for s in strategies if s["status"] == "ACTIVE"],
            "reason": str(payload.get("reason", ""))[:200], "at": self._clock(),
        }

        def record_release(connection):
            repo.save_setting(connection, RELEASE_KEY, release, expected_revision=None)
            self._event(connection, "LIVE_RELEASE", "critical",
                        f"实盘发布确认：通道 {base_url}，限额 v{limits_record['revision']}，启用策略 {len(release['active_strategies'])} 个"
                        + (f"，理由：{release['reason']}" if release["reason"] else ""), detail=release)

        self._with_db(record_release, required=False)
        reconcile = None
        try:
            reconcile = self.reconcile(trigger="connect")
        except ExecutionError as exc:
            reconcile = {"ok": False, "error": str(exc)}
        return {"status": self.status(), "reconcile": reconcile, "release": release}

    def use_simulation(self) -> dict:
        was_live = self._gateway is not self._simulation
        self.use_gateway(self._simulation)
        if was_live:
            self._with_db(lambda c: self._event(c, "DISCONNECT", "info", "已回到本地模拟执行器"), required=False)
        return {"status": self.status()}

    def status(self) -> dict:
        gateway = self._gateway
        halted = self.halt_state()
        return {"gateway": gateway.name, "connected": gateway.connected(), "live": gateway.name != "simulation",
                "halted": bool(halted.get("halted")), "halt_reason": halted.get("reason", ""),
                "storage_error": self.storage_error, "executor": self.executor_role}

    # ---------- 风控设置 / 暂停 ----------
    def limits(self) -> dict:
        record = self._with_db(lambda c: repo.get_setting(c, LIMITS_KEY), required=False)
        if record is None:
            return {"limits": dict(DEFAULT_LIMITS), "revision": 0, "updated_at": None, "defaults": True}
        return {"limits": {**DEFAULT_LIMITS, **record["value"]}, "revision": record["revision"],
                "updated_at": record["updated_at"], "defaults": False}

    def save_limits(self, payload: dict) -> dict:
        self._require_primary()
        if not isinstance(payload, dict):
            raise ExecutionError("BAD_REQUEST", "请求必须是对象。")
        limits = validate_limits(payload.get("limits") or {})
        expected = payload.get("expected_revision")
        if expected is not None and (isinstance(expected, bool) or not isinstance(expected, int)):
            raise ExecutionError("BAD_REQUEST", "expected_revision 必须是整数。")

        def save(connection):
            try:
                record = repo.save_setting(connection, LIMITS_KEY, limits, expected_revision=expected)
            except LookupError as exc:
                raise ExecutionError("CONFIG_CONFLICT", str(exc)) from exc
            self._event(connection, "LIMITS_SAVED", "info", f"风控限额已保存（版本 {record['revision']}）", detail=limits)
            return record

        record = self._with_db(save, required=True)
        return {"limits": record["value"], "revision": record["revision"], "updated_at": record["updated_at"],
                "defaults": False}

    def halt_state(self) -> dict:
        record = self._with_db(lambda c: repo.get_setting(c, HALT_KEY), required=False)
        if record is None:
            return {"halted": False, "reason": "", "at": None}
        return {"halted": bool(record["value"].get("halted")), "reason": str(record["value"].get("reason", "")),
                "at": record["value"].get("at")}

    def set_halt(self, payload: dict) -> dict:
        self._require_primary()
        if not isinstance(payload, dict) or not isinstance(payload.get("halted"), bool):
            raise ExecutionError("BAD_REQUEST", "halted 必须是布尔值。")
        reason = str(payload.get("reason", "")).strip()
        if len(reason) > 200:
            raise ExecutionError("BAD_REQUEST", "原因不超过 200 字。")
        if payload["halted"] and not reason:
            raise ExecutionError("BAD_REQUEST", "暂停新增委托需要填写原因。")
        value = {"halted": payload["halted"], "reason": reason, "at": self._clock()}

        def save(connection):
            repo.save_setting(connection, HALT_KEY, value, expected_revision=None)
            if payload["halted"]:
                self._event(connection, "HALT", "critical", f"已暂停新增委托：{reason}（平仓仍允许）")
            else:
                self._event(connection, "RESUME", "info", f"已恢复新增委托{('：' + reason) if reason else ''}")

        self._with_db(save, required=True)
        return {"halt": self.halt_state(), "status": self.status()}

    # ---------- 下单 / 撤单 ----------
    def _safe(self, fn):
        try:
            return fn()
        except ExecutionError:
            return None

    def _daily_realized(self, account) -> float:
        if account is None:
            return 0.0
        if self._gateway.name == "ctp":
            return float(account.realized_pnl)  # CTP 的 close_profit 本身就是当日口径
        today = datetime.fromtimestamp(self._clock(), SHANGHAI).strftime("%Y-%m-%d")
        if self._day_anchor is None or self._day_anchor[0] != today:
            self._day_anchor = (today, float(account.realized_pnl))
        return float(account.realized_pnl) - self._day_anchor[1]

    def place_order(self, payload: dict) -> dict:
        self._require_primary()
        request = _parse_request(payload)
        with self._lock:
            self._ensure_recovered()
            gateway = self._gateway
            status = self.status()
            if isinstance(payload, dict) and payload.get("client_order_id"):
                existing = self._with_db(lambda c: repo.find_order_by_client_id(c, request.client_order_id), required=True)
                if existing:
                    return {"order": existing, "risk": existing.get("risk_result"), "status": status, "duplicate": True}
            account = self._safe(gateway.account)
            positions = self._safe(gateway.positions) or []
            reference = request.price if request.price is not None else self._marks.get(request.symbol)
            halted = self.halt_state()
            halted["daily_realized"] = self._daily_realized(account)
            now = self._clock()
            limits_record = self.limits()
            recent = self._with_db(lambda c: repo.recent_order_times(c, now - 60), required=True) or []
            risk = evaluate_order(request, limits=limits_record["limits"], limits_revision=limits_record["revision"],
                                  account=account, positions=positions, reference_price=reference,
                                  contract_spec=self._contract_spec(request.symbol), status=status, halted=halted,
                                  recent_order_times=recent, now=now)
            strategy = None
            if request.strategy_id:
                strategy = self._with_db(lambda c: repo.get_strategy(c, request.strategy_id), required=True)
                risk.checks.extend(self._strategy_checks(request, strategy))
                risk.allowed = all(check.passed for check in risk.checks)
            order = Order(order_id=request.client_order_id, symbol=request.symbol, direction=request.direction,
                          offset=request.offset, volume=request.volume, price=request.price, status="PENDING",
                          client_order_id=request.client_order_id, note=request.note, gateway=gateway.name,
                          created_at=now, updated_at=now, strategy_id=request.strategy_id)
            summary = f"{request.direction} {request.offset} {request.symbol} {request.volume} 手"
            risk_dict = risk.to_dict()
            if not risk.allowed:
                order.status = "REJECTED"
                order.reject_reason = risk.reason()

                def record_block(connection):
                    repo.upsert_order(connection, order.to_dict(), risk_result=risk_dict)
                    self._event(connection, "RISK_BLOCK", "warning", f"风控拒绝 {summary}：{order.reject_reason}",
                                order_id=order.order_id, detail=risk_dict)

                self._with_db(record_block, required=True)
                return {"order": order.to_dict(), "risk": risk_dict, "status": status}

            # 发送前持久化意图（ORD-03）；策略预算在同一个 BEGIN IMMEDIATE 事务里检查并预占（RISK-02），
            # SQLite 单写者保证并发策略不会重复使用同一预算；档案不可写则不发送。
            def reserve(connection):
                connection.execute("BEGIN IMMEDIATE")
                if strategy is not None and request.offset == "OPEN":
                    usage = self._strategy_usage(connection, strategy)
                    spec = self._contract_spec(request.symbol)
                    estimate = (reference or 0.0) * request.volume * float(spec.get("multiplier", 1.0)) * float(spec.get("margin_rate", 0.10))
                    committed = usage["margin_used"] + usage["margin_reserved"]
                    ok = committed + estimate <= strategy["budget_margin"]
                    risk.checks.append(RiskCheck("STRATEGY_BUDGET", "策略预算", ok,
                                                 f"已占用 {committed:,.0f} + 本笔约 {estimate:,.0f} / 预算 {strategy['budget_margin']:,.0f}"))
                    same_side = abs(usage["positions"].get(request.symbol, {}).get("long" if request.direction == "LONG" else "short", 0))
                    within = same_side + request.volume <= strategy["max_position_volume"]
                    risk.checks.append(RiskCheck("STRATEGY_POSITION", "策略单合约持仓", within,
                                                 f"开仓后 {same_side + request.volume} 手 / 策略上限 {strategy['max_position_volume']} 手"))
                    risk.allowed = all(check.passed for check in risk.checks)
                    if not risk.allowed:
                        order.status = "REJECTED"
                        order.reject_reason = risk.reason()
                repo.upsert_order(connection, order.to_dict(), risk_result=risk.to_dict())
                if order.status == "REJECTED":
                    self._event(connection, "RISK_BLOCK", "warning", f"风控拒绝 {summary}：{order.reject_reason}",
                                order_id=order.order_id, detail=risk.to_dict())

            self._with_db(reserve, required=True)
            risk_dict = risk.to_dict()
            if order.status == "REJECTED":
                return {"order": order.to_dict(), "risk": risk_dict, "status": status}
            try:
                placed = gateway.place_order(request)
            except ExecutionError as exc:
                unknown = exc.code in ("CTP_GATEWAY_UNREACHABLE",)
                order.status = "UNKNOWN" if unknown else "REJECTED"
                order.reject_reason = str(exc)
                order.updated_at = self._clock()

                def record_failure(connection):
                    repo.upsert_order(connection, order.to_dict())
                    if unknown:
                        self._event(connection, "ORDER_UNKNOWN", "critical",
                                    f"{summary} 发送后未收到通道回应，结果未知，请查询核实后再决定是否重发",
                                    order_id=order.order_id, detail={"code": exc.code})
                    else:
                        self._event(connection, "ORDER_REJECTED", "warning", f"{summary} 被通道拒绝：{exc}",
                                    order_id=order.order_id, detail={"code": exc.code})

                self._with_db(record_failure, required=False)
                raise
            placed.client_order_id = request.client_order_id
            placed.note = request.note
            placed.created_at = now
            placed.strategy_id = request.strategy_id

            def record_result(connection):
                if placed.order_id != order.order_id:
                    repo.rekey_order(connection, order.order_id, placed.order_id)
                repo.upsert_order(connection, placed.to_dict())
                for fill in gateway.fills():
                    if fill.order_id == placed.order_id:
                        repo.insert_fill(connection, fill.to_dict(), gateway=gateway.name)
                label = STATUS_LABELS.get(placed.status, placed.status)
                if placed.status == "REJECTED":
                    self._event(connection, "ORDER_REJECTED", "warning", f"{summary} 被拒绝：{placed.reject_reason}",
                                order_id=placed.order_id)
                else:
                    self._event(connection, "ORDER_SUBMITTED", "info",
                                f"{summary} 已提交到{'CTP 通道' if status['live'] else '本地模拟'}，状态 {label}",
                                order_id=placed.order_id,
                                detail={"price": placed.price, "filled_volume": placed.filled_volume})

            self._with_db(record_result, required=False)
            return {"order": placed.to_dict(), "risk": risk_dict, "status": status}

    def cancel_order(self, order_id: str) -> dict:
        self._require_primary()
        if not isinstance(order_id, str) or not order_id:
            raise ExecutionError("BAD_ORDER_ID", "缺少委托编号。")
        with self._lock:
            try:
                order = self._gateway.cancel_order(order_id)
            except ExecutionError as exc:
                self._with_db(lambda c: self._event(c, "CANCEL_FAILED", "warning", f"撤单失败 {order_id}：{exc}",
                                                    order_id=order_id, detail={"code": exc.code}), required=False)
                raise

            def record(connection):
                repo.upsert_order(connection, order.to_dict())
                self._event(connection, "CANCEL_REQUESTED", "info",
                            f"已请求撤单 {order_id}，当前状态 {STATUS_LABELS.get(order.status, order.status)}",
                            order_id=order_id)

            self._with_db(record, required=False)
            return {"order": order.to_dict()}

    # ---------- 策略登记与预算（STR-01/02、PORT-01/05） ----------
    def strategies(self) -> dict:
        def load(connection):
            items = []
            for record in repo.list_strategies(connection):
                record["usage"] = self._strategy_usage(connection, record)
                items.append(record)
            return items

        items = self._with_db(load, required=True)
        active = [item for item in items if item["status"] == "ACTIVE"]
        account = self._safe(self._gateway.account)
        allocated = sum(item["budget_margin"] for item in active)
        used = sum(item["usage"]["margin_used"] + item["usage"]["margin_reserved"] for item in active)
        summary = {
            "active_count": len(active), "allocated_budget": allocated, "committed": used,
            "account_available": account.available if account else None,
            "account_margin": account.margin if account else None,
            "manual_margin": (account.margin - sum(item["usage"]["margin_used"] for item in items)) if account else None,
            "over_allocated": bool(account and allocated > account.available + account.margin),
        }
        return {"strategies": items, "summary": summary}

    def strategy_detail(self, strategy_id: str) -> dict:
        def load(connection):
            record = repo.get_strategy(connection, strategy_id)
            if record is None:
                raise ExecutionError("STRATEGY_NOT_FOUND", "策略不存在。")
            record["usage"] = self._strategy_usage(connection, record)
            return {"strategy": record, "versions": repo.list_strategy_versions(connection, strategy_id),
                    "orders": repo.list_orders(connection, limit=100, strategy_id=strategy_id)}

        return self._with_db(load, required=True)

    def save_strategy(self, payload: dict, *, strategy_id: str | None = None) -> dict:
        fields = _validate_strategy(payload, partial=strategy_id is not None)
        now = self._clock()

        def save(connection):
            if strategy_id is None:
                record = dict(fields)
                record.setdefault("owner", "")
                record.setdefault("description", "")
                record.setdefault("symbols", [])
                record["id"] = uuid.uuid4().hex[:12]
                record["status"] = "DRAFT"
                record["created_at"] = now
                try:
                    saved = repo.insert_strategy(connection, record)
                except sqlite3.IntegrityError as exc:
                    raise ExecutionError("STRATEGY_CONFLICT", "已有同名策略。") from exc
                self._event(connection, "STRATEGY_SAVED", "info", f"登记策略「{saved['name']}」（草稿 v1）", detail=fields)
            else:
                try:
                    saved = repo.update_strategy(connection, strategy_id, fields, now)
                except LookupError as exc:
                    raise ExecutionError("STRATEGY_NOT_FOUND", str(exc)) from exc
                except sqlite3.IntegrityError as exc:
                    raise ExecutionError("STRATEGY_CONFLICT", "已有同名策略。") from exc
                self._event(connection, "STRATEGY_SAVED", "info", f"策略「{saved['name']}」更新为 v{saved['version']}",
                            detail=fields)
            saved["usage"] = self._strategy_usage(connection, saved)
            return saved

        return {"strategy": self._with_db(save, required=True)}

    def set_strategy_status(self, strategy_id: str, payload: dict) -> dict:
        self._require_primary()
        status = str((payload or {}).get("status", "")).upper()
        if status not in STRATEGY_STATUS_LABELS:
            raise ExecutionError("BAD_REQUEST", "状态只能是 DRAFT / ACTIVE / PAUSED / ARCHIVED。")
        now = self._clock()

        def save(connection):
            current = repo.get_strategy(connection, strategy_id)
            if current is None:
                raise ExecutionError("STRATEGY_NOT_FOUND", "策略不存在。")
            if status == "ACTIVE" and current["budget_margin"] <= 0:
                raise ExecutionError("BAD_REQUEST", "启用策略前需要设置大于 0 的保证金预算。")
            record = repo.set_strategy_status(connection, strategy_id, status, now)
            self._event(connection, "STRATEGY_STATUS", "warning" if status == "ACTIVE" else "info",
                        f"策略「{record['name']}」v{record['version']} 状态：{STRATEGY_STATUS_LABELS[current['status']]} → {STRATEGY_STATUS_LABELS[status]}")
            record["usage"] = self._strategy_usage(connection, record)
            return record

        return {"strategy": self._with_db(save, required=True)}

    def _strategy_usage(self, connection, strategy: dict) -> dict:
        """策略当前占用：按归属成交推导的净持仓保证金估算 + 未完成开仓委托的预占估算。"""
        exposure = repo.strategy_exposure(connection, strategy["id"])
        margin = 0.0
        held = 0
        for symbol, item in exposure["positions"].items():
            spec = self._contract_spec(symbol)
            price = self._marks.get(symbol) or item["last_price"]
            lots = abs(item["long"]) + abs(item["short"])
            held += lots
            margin += lots * price * float(spec.get("multiplier", 1.0)) * float(spec.get("margin_rate", 0.10))
        reserved = 0.0
        for pending in exposure["pending_opens"]:
            spec = self._contract_spec(pending["symbol"])
            price = pending["price"] or self._marks.get(pending["symbol"]) or 0.0
            reserved += pending["remaining"] * price * float(spec.get("multiplier", 1.0)) * float(spec.get("margin_rate", 0.10))
        return {"margin_used": margin, "margin_reserved": reserved, "held_lots": held,
                "positions": exposure["positions"], "pending_opens": len(exposure["pending_opens"]),
                "budget_margin": strategy["budget_margin"],
                "budget_left": strategy["budget_margin"] - margin - reserved}

    def _strategy_checks(self, request: OrderRequest, strategy: dict | None) -> list[RiskCheck]:
        checks: list[RiskCheck] = []
        if not request.strategy_id:
            return checks
        if strategy is None:
            checks.append(RiskCheck("STRATEGY", "策略状态", False, f"策略 {request.strategy_id} 不存在"))
            return checks
        active = strategy["status"] == "ACTIVE"
        checks.append(RiskCheck("STRATEGY", "策略状态", active,
                                f"「{strategy['name']}」v{strategy['version']} {STRATEGY_STATUS_LABELS.get(strategy['status'], strategy['status'])}"
                                + ("" if active else "，只有启用状态的策略可以下单")))
        scope_ok = not strategy["symbols"] or _symbol_allowed(request.symbol, strategy["symbols"])
        checks.append(RiskCheck("STRATEGY_SCOPE", "策略交易范围", scope_ok,
                                "策略未限制合约" if not strategy["symbols"]
                                else (f"{request.symbol} 在范围内" if scope_ok else f"{request.symbol} 不在策略范围 {', '.join(strategy['symbols'])} 内")))
        return checks

    def holidays(self) -> dict:
        record = self._with_db(lambda c: repo.get_setting(c, HOLIDAYS_KEY), required=False)
        return {"holidays": sorted(record["value"].get("dates", [])) if record else [],
                "revision": record["revision"] if record else 0}

    def save_holidays(self, payload: dict) -> dict:
        dates = (payload or {}).get("dates")
        if not isinstance(dates, list) or len(dates) > 400:
            raise ExecutionError("BAD_REQUEST", "dates 必须是不超过 400 项的日期列表。")
        cleaned = []
        for item in dates:
            if not isinstance(item, str):
                raise ExecutionError("BAD_REQUEST", "日期必须是字符串。")
            try:
                datetime.strptime(item.strip(), "%Y-%m-%d")
            except ValueError as exc:
                raise ExecutionError("BAD_REQUEST", f"日期格式应为 YYYY-MM-DD：{item}") from exc
            if item.strip() not in cleaned:
                cleaned.append(item.strip())
        record = self._with_db(lambda c: repo.save_setting(c, HOLIDAYS_KEY, {"dates": sorted(cleaned)}, expected_revision=None),
                               required=True)
        self._with_db(lambda c: self._event(c, "HOLIDAYS_SAVED", "info", f"节假日日历已更新，共 {len(cleaned)} 天"), required=False)
        return {"holidays": record["value"]["dates"], "revision": record["revision"]}

    def is_holiday(self, date_text: str) -> bool:
        return date_text in set(self.holidays()["holidays"])

    def events_csv(self, query: dict) -> str:
        events = self.events({**query, "limit": _query_str(query, "limit") or "500"})["events"]
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(["at", "severity", "kind", "gateway", "order_id", "message", "acknowledged_at"])
        for event in events:
            writer.writerow([datetime.fromtimestamp(event["at"], SHANGHAI).isoformat(), event["severity"], event["kind"],
                             event["gateway"], event.get("order_id") or "", event["message"],
                             datetime.fromtimestamp(event["acknowledged_at"], SHANGHAI).isoformat() if event.get("acknowledged_at") else ""])
        return buffer.getvalue()

    # ---------- 可执行策略：规则 → 信号（→ 模拟盘可自动执行） ----------
    def save_strategy_rule(self, strategy_id: str, payload: dict) -> dict:
        self._require_primary()
        if not isinstance(payload, dict):
            raise ExecutionError("BAD_REQUEST", "请求必须是对象。")
        rule = validate_rule(payload["rule"]) if payload.get("rule") else None
        auto_execute = bool(payload.get("auto_execute", False))
        now = self._clock()

        def save(connection):
            current = repo.get_strategy(connection, strategy_id)
            if current is None:
                raise ExecutionError("STRATEGY_NOT_FOUND", "策略不存在。")
            if rule and current["symbols"] and not _symbol_allowed(rule["symbol"], current["symbols"]):
                raise ExecutionError("BAD_REQUEST", f"规则合约 {rule['symbol']} 不在策略交易范围内。")
            record = repo.update_strategy(connection, strategy_id, {"rule": rule, "auto_execute": auto_execute}, now)
            self._event(connection, "STRATEGY_RULE", "warning" if auto_execute else "info",
                        f"策略「{record['name']}」v{record['version']} 规则：{rule['type'] + ' ' + rule['symbol'] if rule else '已清除'}"
                        f"，自动执行{'开启（仅模拟盘生效）' if auto_execute else '关闭'}", detail={"rule": rule, "auto_execute": auto_execute})
            record["usage"] = self._strategy_usage(connection, record)
            return record

        return {"strategy": self._with_db(save, required=True)}

    def _price_series(self, symbol: str, length: int) -> tuple[list[float], str]:
        gateway = self._gateway
        if hasattr(gateway, "klines"):
            try:
                closes = gateway.klines(symbol, length)
                if len(closes) >= length:
                    return closes, "klines"
            except ExecutionError:
                pass
        rows = self._with_db(lambda c: repo.list_prices(c, symbol, limit=length), required=False) or []
        return [float(row["price"]) for row in rows], "recorded"

    def run_strategies(self, *, trigger: str = "manual", strategy_id: str | None = None) -> dict:
        """对启用且配置了规则的策略求值并登记信号；模拟盘且开启自动执行时直接生成计划并提交通过的步骤。"""
        with self._lock:
            self._ensure_recovered()
            strategies = self._with_db(lambda c: repo.list_strategies(c, include_archived=False), required=True) or []
            now = self._clock()
            results = []
            for strategy in strategies:
                if strategy_id and strategy["id"] != strategy_id:
                    continue
                rule = strategy.get("rule")
                if not rule or strategy["status"] != "ACTIVE":
                    continue
                closes, source = self._price_series(rule["symbol"], required_points(rule) + 5)
                outcome = {"strategy_id": strategy["id"], "name": strategy["name"], "symbol": rule["symbol"],
                           "points": len(closes), "source": source, "signal": None, "executed": None, "skipped": None}
                if len(closes) < required_points(rule):
                    outcome["skipped"] = f"价格点不足（{len(closes)}/{required_points(rule)}），不输出信号"
                    results.append(outcome)
                    continue
                verdict = evaluate_rule(rule, closes)
                if verdict is None:
                    outcome["skipped"] = "规则无明确方向，不改变目标"
                    results.append(outcome)
                    continue
                latest = self._with_db(lambda c: repo.latest_signal_for(c, strategy["id"], rule["symbol"]), required=False)
                if latest and latest["target_long"] == verdict["target_long"] and latest["target_short"] == verdict["target_short"]:
                    outcome["skipped"] = f"目标未变化（多 {verdict['target_long']} / 空 {verdict['target_short']}），不重复登记"
                    results.append(outcome)
                    continue
                signal = self.register_signals({"signals": [{
                    "strategy_id": strategy["id"], "symbol": rule["symbol"], "target_long": verdict["target_long"],
                    "target_short": verdict["target_short"], "reason": f"[{rule['type']}] {verdict['reason']}",
                    "data_as_of": datetime.fromtimestamp(now, SHANGHAI).strftime("%Y-%m-%d %H:%M:%S") + f"（{source}）",
                    "valid_seconds": rule["valid_minutes"] * 60,
                }], "source": f"rule:{trigger}"})["signals"][0]
                outcome["signal"] = signal["id"]
                if strategy.get("auto_execute") and self._gateway is self._simulation and self.executor_role == "primary":
                    outcome["executed"] = self._auto_execute(signal)
                elif strategy.get("auto_execute"):
                    outcome["executed"] = {"skipped": "真实通道不自动执行，请人工按信号生成计划并确认"}
                results.append(outcome)
            summary = {"trigger": trigger, "at": now, "evaluated": len(results),
                       "signals": sum(1 for r in results if r["signal"]),
                       "executed": sum(1 for r in results if r.get("executed") and r["executed"].get("submitted")),
                       "results": results}
            self.last_strategy_run = summary
            if summary["signals"]:
                self._with_db(lambda c: self._event(c, "STRATEGY_RUN", "info",
                                                    f"规则求值（{trigger}）：{summary['evaluated']} 个策略，新信号 {summary['signals']} 条，自动执行 {summary['executed']} 条",
                                                    detail={k: v for k, v in summary.items() if k != "results"}), required=False)
            return summary

    def _auto_execute(self, signal: dict) -> dict:
        try:
            plan = self.plan_from_signals({"ids": [signal["id"]]})["plan"]
        except ExecutionError as exc:
            return {"submitted": 0, "error": str(exc)}
        submitted, results = 0, []
        for step in plan["steps"]:
            if not step["risk"]["allowed"]:
                results.append({"step": step["step"], "status": "SKIPPED", "reason": step["risk"]["reason"]})
                continue
            try:
                placed = self.place_order({"symbol": step["symbol"], "direction": step["direction"], "offset": step["offset"],
                                           "volume": step["volume"], "price": step["price"],
                                           "note": f"自动执行 信号 {signal['id']} 第 {step['step']} 步",
                                           **({"strategy_id": step["strategy_id"]} if step.get("strategy_id") else {})})
                results.append({"step": step["step"], "status": placed["order"]["status"], "order_id": placed["order"]["order_id"]})
                if placed["order"]["status"] in ("REJECTED", "UNKNOWN"):
                    break
                submitted += 1
            except ExecutionError as exc:
                results.append({"step": step["step"], "status": "ERROR", "reason": str(exc)})
                break
        if submitted and submitted == len([s for s in plan["steps"] if s["risk"]["allowed"]]):
            self.set_signal_status({"ids": [signal["id"]], "status": "EXECUTED"})
        return {"submitted": submitted, "steps": results}

    # ---------- 信号（STR-03 / UI-03）：目标仓位 + 原因 + 数据时点 + 有效期，不直接触达通道 ----------
    def signals(self, query: dict) -> dict:
        limit = _query_int(query, "limit", 100, 1, 500)
        status = _query_str(query, "status") or None
        strategy_id = _query_str(query, "strategy_id") or None
        now = self._clock()

        def load(connection):
            repo.expire_signals(connection, now)
            return repo.list_signals(connection, limit=limit, status=status, strategy_id=strategy_id)

        return {"signals": self._with_db(load, required=True)}

    def register_signals(self, payload: dict) -> dict:
        if not isinstance(payload, dict) or not isinstance(payload.get("signals"), list) or not 1 <= len(payload["signals"]) <= 100:
            raise ExecutionError("BAD_REQUEST", "signals 必须是 1 到 100 项的列表。")
        source = str(payload.get("source", "manual"))[:40] or "manual"
        now = self._clock()
        records = []
        for raw in payload["signals"]:
            if not isinstance(raw, dict) or not isinstance(raw.get("symbol"), str) or not raw["symbol"].strip():
                raise ExecutionError("BAD_REQUEST", "每个信号需要 symbol。")
            price = raw.get("price")
            if price not in (None, ""):
                try:
                    price = float(price)
                except (TypeError, ValueError) as exc:
                    raise ExecutionError("BAD_REQUEST", "信号价格非法。") from exc
                if price <= 0:
                    raise ExecutionError("BAD_REQUEST", "信号价格必须大于 0。")
            else:
                price = None
            valid_seconds = raw.get("valid_seconds")
            if valid_seconds not in (None, ""):
                if isinstance(valid_seconds, bool) or not isinstance(valid_seconds, (int, float)) or not 60 <= valid_seconds <= 7 * 86400:
                    raise ExecutionError("BAD_REQUEST", "有效期需在 60 秒到 7 天之间。")
            reason = str(raw.get("reason", "")).strip()
            if not reason or len(reason) > 300:
                raise ExecutionError("BAD_REQUEST", "每个信号需要 1 到 300 字的原因说明。")
            records.append({
                "id": uuid.uuid4().hex[:12], "strategy_id": str(raw.get("strategy_id") or "") or None,
                "symbol": raw["symbol"].strip(), "target_long": _target_volume(raw.get("target_long", 0)),
                "target_short": _target_volume(raw.get("target_short", 0)), "price": price, "reason": reason,
                "data_as_of": str(raw.get("data_as_of", ""))[:40], "valid_until": now + float(valid_seconds) if valid_seconds else None,
                "status": "NEW", "source": source, "plan": None, "created_at": now, "updated_at": now,
            })

        def save(connection):
            saved = []
            for record in records:
                if record["strategy_id"]:
                    strategy = repo.get_strategy(connection, record["strategy_id"])
                    if strategy is None:
                        raise ExecutionError("STRATEGY_NOT_FOUND", f"策略 {record['strategy_id']} 不存在。")
                    if strategy["status"] != "ACTIVE":
                        raise ExecutionError("BAD_REQUEST", f"策略「{strategy['name']}」未启用，不能登记信号。")
                saved.append(repo.insert_signal(connection, record))
            self._event(connection, "SIGNAL", "info", f"登记 {len(saved)} 条信号（来源 {source}）：" + "；".join(
                f"{s['symbol']} 多 {s['target_long']} / 空 {s['target_short']}" for s in saved[:5]),
                        detail={"ids": [s["id"] for s in saved]})
            return saved

        return {"signals": self._with_db(save, required=True)}

    def plan_from_signals(self, payload: dict) -> dict:
        ids = (payload or {}).get("ids")
        if not isinstance(ids, list) or not 1 <= len(ids) <= 50 or not all(isinstance(i, str) for i in ids):
            raise ExecutionError("BAD_REQUEST", "ids 必须是 1 到 50 个信号编号。")
        now = self._clock()

        def load(connection):
            repo.expire_signals(connection, now)
            items = []
            for signal_id in ids:
                record = repo.get_signal(connection, signal_id)
                if record is None:
                    raise ExecutionError("SIGNAL_NOT_FOUND", f"信号 {signal_id} 不存在。")
                if record["status"] != "NEW":
                    raise ExecutionError("BAD_REQUEST", f"信号 {signal_id} 状态为 {SIGNAL_STATUS_LABELS.get(record['status'], record['status'])}，不能生成计划。")
                items.append(record)
            return items

        signals = self._with_db(load, required=True)
        strategies = {s["strategy_id"] or "" for s in signals}
        if len(strategies) > 1:
            raise ExecutionError("BAD_REQUEST", "一次计划只能包含同一策略（或同为手工）的信号。")
        symbols = [s["symbol"] for s in signals]
        if len(set(symbols)) != len(symbols):
            raise ExecutionError("BAD_REQUEST", "同一合约的多条信号请先取消旧的再生成计划。")
        targets = [{"symbol": s["symbol"], "long": s["target_long"], "short": s["target_short"],
                    **({"price": s["price"]} if s["price"] is not None else {})} for s in signals]
        plan = self.plan_rebalance({"targets": targets, "strategy_id": next(iter(strategies))})["plan"]
        plan["signal_ids"] = [s["id"] for s in signals]
        for step in plan["steps"]:
            step["signal_id"] = next((s["id"] for s in signals if s["symbol"] == step["symbol"]), None)

        def mark(connection):
            for signal in signals:
                repo.update_signal(connection, signal["id"], status="PLANNED",
                                   plan={"created_at": now, "steps": len([x for x in plan["steps"] if x["symbol"] == signal["symbol"]])}, now=now)

        self._with_db(mark, required=False)
        return {"plan": plan}

    def set_signal_status(self, payload: dict) -> dict:
        ids = (payload or {}).get("ids")
        status = str((payload or {}).get("status", "")).upper()
        if not isinstance(ids, list) or not ids or status not in ("EXECUTED", "CANCELLED"):
            raise ExecutionError("BAD_REQUEST", "需要 ids 与状态（EXECUTED / CANCELLED）。")
        now = self._clock()

        def save(connection):
            updated = []
            for signal_id in ids:
                record = repo.get_signal(connection, str(signal_id))
                if record is None or record["status"] in ("EXECUTED", "CANCELLED"):
                    continue
                updated.append(repo.update_signal(connection, record["id"], status=status, now=now))
            if updated:
                self._event(connection, "SIGNAL_STATUS", "info",
                            f"{len(updated)} 条信号标记为{SIGNAL_STATUS_LABELS[status]}", detail={"ids": [u["id"] for u in updated]})
            return updated

        return {"signals": self._with_db(save, required=True)}

    # ---------- 账户日终记录（ACC-06） ----------
    def record_account_snapshot(self, *, source: str = "manual") -> dict:
        with self._lock:
            self._ensure_recovered()
            gateway = self._gateway
            account = gateway.account()
            positions = [item.to_dict() for item in gateway.positions()]
            now = self._clock()
            record = {"date": datetime.fromtimestamp(now, SHANGHAI).strftime("%Y-%m-%d"), "gateway": gateway.name,
                      "balance": account.balance, "available": account.available, "margin": account.margin,
                      "realized_pnl": self._daily_realized(account), "positions": positions, "source": source,
                      "created_at": now}
            self._with_db(lambda c: repo.upsert_account_snapshot(c, record), required=True)
            return {"snapshot": record}

    def account_history(self, query: dict) -> dict:
        limit = _query_int(query, "limit", 90, 1, 365)
        gateway = _query_str(query, "gateway") or self._gateway.name
        items = self._with_db(lambda c: repo.list_account_snapshots(c, gateway=gateway, limit=limit), required=True)
        for index, item in enumerate(items):
            previous = items[index + 1] if index + 1 < len(items) else None
            item["balance_change"] = (item["balance"] - previous["balance"]) if previous else None
        return {"snapshots": items, "gateway": gateway}

    # ---------- 调仓计划（PORT-02 / UI-03） ----------
    def plan_rebalance(self, payload: dict) -> dict:
        """目标持仓 → 调仓步骤：先平后开，按当前持仓算差额，每步做一次只读风控预检（不预占、不发送）。

        预检基于当前账户与持仓，不模拟前序步骤的影响；真正提交时每笔仍会重新完整检查。
        """
        if not isinstance(payload, dict) or not isinstance(payload.get("targets"), list):
            raise ExecutionError("BAD_REQUEST", "targets 必须是列表。")
        targets = payload["targets"]
        if not 1 <= len(targets) <= 50:
            raise ExecutionError("BAD_REQUEST", "目标持仓需要 1 到 50 个合约。")
        strategy_id = str(payload.get("strategy_id") or "")
        with self._lock:
            self._ensure_recovered()
            gateway = self._gateway
            strategy = self._with_db(lambda c: repo.get_strategy(c, strategy_id), required=True) if strategy_id else None
            budget_left = None
            if strategy is not None:
                usage = self._with_db(lambda c: self._strategy_usage(c, strategy), required=True)
                budget_left = usage["budget_left"]
            status = self.status()
            account = self._safe(gateway.account)
            positions = {item.symbol: item for item in (self._safe(gateway.positions) or [])}
            halted = self.halt_state()
            halted["daily_realized"] = self._daily_realized(account)
            now = self._clock()
            limits_record = self.limits()
            recent = self._with_db(lambda c: repo.recent_order_times(c, now - 60), required=False) or []
            steps = []
            seen = set()
            for raw in targets:
                if not isinstance(raw, dict) or not isinstance(raw.get("symbol"), str) or not raw["symbol"].strip():
                    raise ExecutionError("BAD_REQUEST", "每个目标需要 symbol。")
                symbol = raw["symbol"].strip()
                if symbol in seen:
                    raise ExecutionError("BAD_REQUEST", f"合约 {symbol} 重复。")
                seen.add(symbol)
                target_long, target_short = _target_volume(raw.get("long", 0)), _target_volume(raw.get("short", 0))
                price = raw.get("price")
                if price not in (None, ""):
                    try:
                        price = float(price)
                    except (TypeError, ValueError) as exc:
                        raise ExecutionError("BAD_REQUEST", f"{symbol} 的价格非法。") from exc
                    if price <= 0:
                        raise ExecutionError("BAD_REQUEST", f"{symbol} 的价格必须大于 0。")
                else:
                    price = None
                current = positions.get(symbol)
                cur_long = current.long_volume if current else 0
                cur_short = current.short_volume if current else 0
                legs = []
                if target_long < cur_long:
                    legs.append(("SHORT", "CLOSE", cur_long - target_long))
                if target_short < cur_short:
                    legs.append(("LONG", "CLOSE", cur_short - target_short))
                if target_long > cur_long:
                    legs.append(("LONG", "OPEN", target_long - cur_long))
                if target_short > cur_short:
                    legs.append(("SHORT", "OPEN", target_short - cur_short))
                for direction, offset, volume in legs:
                    request = OrderRequest(symbol=symbol, direction=direction, offset=offset, volume=volume, price=price,
                                           strategy_id=strategy_id)
                    reference = price if price is not None else self._marks.get(symbol)
                    risk = evaluate_order(request, limits=limits_record["limits"], limits_revision=limits_record["revision"],
                                          account=account, positions=list(positions.values()), reference_price=reference,
                                          contract_spec=self._contract_spec(symbol), status=status, halted=halted,
                                          recent_order_times=recent, now=now)
                    if strategy_id:
                        risk.checks.extend(self._strategy_checks(request, strategy))
                        if strategy is not None and offset == "OPEN" and budget_left is not None:
                            spec = self._contract_spec(symbol)
                            estimate = (reference or 0.0) * volume * float(spec.get("multiplier", 1.0)) * float(spec.get("margin_rate", 0.10))
                            ok = estimate <= budget_left
                            risk.checks.append(RiskCheck("STRATEGY_BUDGET", "策略预算", ok,
                                                         f"本笔约 {estimate:,.0f} / 计划内剩余预算 {budget_left:,.0f}（按步骤累计）"))
                            if ok:
                                budget_left -= estimate
                        risk.allowed = all(check.passed for check in risk.checks)
                    steps.append({"symbol": symbol, "direction": direction, "offset": offset, "volume": volume,
                                  "price": price, "current_long": cur_long, "current_short": cur_short,
                                  "target_long": target_long, "target_short": target_short, "risk": risk.to_dict(),
                                  "strategy_id": strategy_id})
            # 先平后开：降低风险的步骤排在前面
            steps.sort(key=lambda step: 0 if step["offset"] == "CLOSE" else 1)
            for index, step in enumerate(steps, start=1):
                step["step"] = index
            plan = {"steps": steps, "status": status, "created_at": now,
                    "blocked": sum(1 for step in steps if not step["risk"]["allowed"]),
                    "note": "预检基于当前持仓与资金，不含前序步骤影响；提交时每笔重新检查。目标与当前一致的合约不产生步骤。"}
            if steps:
                self._with_db(lambda c: self._event(c, "PLAN_CREATED", "info",
                                                    f"生成调仓计划 {len(steps)} 步（预检未通过 {plan['blocked']} 步）",
                                                    detail={"steps": [{k: v for k, v in s.items() if k != "risk"} for s in steps]}),
                              required=False)
            return {"plan": plan}

    # ---------- 人工干预：撤销全部挂单（RISK-05） ----------
    def cancel_all(self) -> dict:
        self._require_primary()
        with self._lock:
            self._ensure_recovered()
            gateway = self._gateway
            open_orders = [item for item in gateway.list_orders() if item.status in ("SUBMITTED", "PARTIAL", "PENDING")]
            results = []
            for item in open_orders:
                try:
                    order = gateway.cancel_order(item.order_id)
                    results.append({"order_id": item.order_id, "symbol": item.symbol, "ok": True, "status": order.status})
                    self._with_db(lambda c, o=order: repo.upsert_order(c, o.to_dict()), required=False)
                except ExecutionError as exc:
                    results.append({"order_id": item.order_id, "symbol": item.symbol, "ok": False, "error": str(exc)})
            succeeded = sum(1 for item in results if item["ok"])
            self._with_db(lambda c: self._event(
                c, "CANCEL_ALL", "warning" if open_orders else "info",
                f"人工撤销全部挂单：共 {len(open_orders)} 笔，已发出撤单 {succeeded} 笔，失败 {len(open_orders) - succeeded} 笔",
                detail={"results": results}), required=False)
            return {"requested": len(open_orders), "succeeded": succeeded, "results": results}

    # ---------- 行情读取（真实通道经 sidecar，模拟返回标记价） ----------
    def quote(self, symbol: str) -> dict:
        if not isinstance(symbol, str) or not symbol.strip():
            raise ExecutionError("BAD_SYMBOL", "缺少合约。")
        symbol = symbol.strip()
        gateway = self._gateway
        if hasattr(gateway, "quote"):
            data = gateway.quote(symbol)
            if data.get("last_price") is not None:
                self._marks[symbol] = float(data["last_price"])  # 真实行情同时作为保证金估算参考价
                self._with_db(lambda c: repo.insert_price(c, symbol, self._clock(), float(data["last_price"]), "quote"),
                              required=False)
            return {"quote": {**data, "symbol": symbol, "source": "ctp"}}
        mark = self._marks.get(symbol)
        return {"quote": {"symbol": symbol, "last_price": mark, "source": "mark",
                          "note": "模拟执行器没有行情源，返回当前标记价；可在下方更新标记价"}}

    # ---------- 快照 / 同步 ----------
    def _sync_gateway_state(self) -> dict:
        gateway = self._gateway
        orders = [item.to_dict() for item in gateway.list_orders()]
        fills = [item.to_dict() for item in gateway.fills()]

        def sync(connection):
            for data in orders:
                previous = repo.get_order(connection, data["order_id"])
                if previous and previous["status"] == data["status"] and previous["filled_volume"] == data["filled_volume"]:
                    continue
                if previous:
                    data["client_order_id"] = data.get("client_order_id") or previous.get("client_order_id")
                    data["note"] = data.get("note") or previous.get("note") or ""
                    data["created_at"] = previous["created_at"]
                repo.upsert_order(connection, data)
                if previous and data["status"] != previous["status"] and data["status"] in TERMINAL_STATUSES:
                    severity = "info" if data["status"] == "FILLED" else "warning"
                    self._event(connection, f"ORDER_{data['status']}", severity,
                                f"委托 {data['order_id']} 状态变为 {STATUS_LABELS.get(data['status'], data['status'])}",
                                order_id=data["order_id"], detail={"filled_volume": data["filled_volume"]})
            for fill in fills:
                repo.insert_fill(connection, fill, gateway=gateway.name)

        self._with_db(sync, required=False)
        return {"orders": orders, "fills": fills}

    def snapshot(self) -> dict:
        with self._lock:
            self._ensure_recovered()
            gateway = self._gateway
            account = gateway.account()
            positions = [item.to_dict() for item in gateway.positions()]
            synced = self._sync_gateway_state()
            halted = self.halt_state()
            limits = self.limits()
            daily = self._daily_realized(account)
            # 通道只保留它自己接受过的委托；把当日档案里被风控拒绝、结果未知的委托合并进来，便于在一处看到全部结果。
            today_start, _ = _date_bounds(datetime.fromtimestamp(self._clock(), SHANGHAI).strftime("%Y-%m-%d"))
            archived = self._with_db(lambda c: repo.list_orders(c, limit=200, since=today_start), required=False) or []
            known = {item["order_id"] for item in synced["orders"]}
            # 真实通道的委托对象不带策略归属，用档案补齐归属与备注。
            by_id = {item["order_id"]: item for item in archived}
            for item in synced["orders"]:
                record = by_id.get(item["order_id"])
                if record:
                    item["strategy_id"] = item.get("strategy_id") or record.get("strategy_id") or ""
                    item["note"] = item.get("note") or record.get("note") or ""
            merged = synced["orders"] + [
                {key: item[key] for key in item if key != "risk_result"} | {"risk_blocked": bool(item.get("risk_result") and not item["risk_result"].get("allowed"))}
                for item in archived if item["order_id"] not in known and item["gateway"] == gateway.name]
            return {
                "status": self.status(),
                "account": account.to_dict(),
                "positions": positions,
                "orders": merged,
                "fills": synced["fills"],
                "risk": {
                    "halted": halted["halted"], "halt_reason": halted["reason"], "halted_at": halted["at"],
                    "daily_realized": daily, "daily_loss_limit": limits["limits"]["daily_loss_limit"],
                    "margin_used": account.margin, "max_total_margin": limits["limits"]["max_total_margin"],
                    "limits_revision": limits["revision"], "limits_defaults": limits["defaults"],
                },
            }

    # ---------- 重启恢复 / 对账核实 ----------
    def _ensure_recovered(self) -> None:
        """首次使用时按档案重建模拟盘状态（OPS-04）：先恢复持久状态，再决定是否允许新增。"""
        if self._recovered:
            return
        self._recovered = True
        if self._gateway is not self._simulation or not hasattr(self._simulation, "restore_state"):
            return

        def load(connection):
            return (repo.list_fills_by_gateway(connection, self._simulation.name),
                    repo.list_orders_by_status(connection, gateway=self._simulation.name, statuses=OPEN_STATUSES))

        loaded = self._with_db(load, required=False)
        if loaded is None:
            self.last_recovery = {"ok": False, "error": self.storage_error}
            return
        fills, open_orders = loaded
        if not fills and not open_orders:
            self.last_recovery = {"ok": True, "restored": False}
            return
        summary = self._simulation.restore_state(fills=fills, open_orders=open_orders)
        self._day_anchor = None
        self.last_recovery = {"ok": True, "restored": True, **summary, "at": self._clock()}
        self._with_db(lambda c: self._event(
            c, "RECOVERED", "info",
            f"模拟盘已按档案恢复：重放成交 {summary['fills']} 笔，持仓 {summary['positions']} 个合约，"
            f"恢复挂单 {summary['open_orders']} 笔；挂单需重新设置标记价后才会撮合", detail=summary), required=False)

    def reconcile(self, *, trigger: str = "manual") -> dict:
        """对账核实（ACC-04 / ORD-03）：用通道当前状态核对档案中的未完成与结果未知委托、识别本系统未记录的委托，
        并比较由档案成交推导的持仓与通道持仓。存在仍无法核实的委托时自动暂停新增（RISK-04），不自动抹平差异。"""
        with self._lock:
            self._ensure_recovered()
            gateway = self._gateway
            now = self._clock()
            try:
                gateway_orders = {item.order_id: item for item in gateway.list_orders()}
                gateway_positions = {item.symbol: item for item in gateway.positions()}
                gateway_fills = [item.to_dict() for item in gateway.fills()]
            except ExecutionError as exc:
                raise ExecutionError("RECONCILE_UNAVAILABLE", f"无法读取通道状态，对账未完成：{exc}") from exc
            today_start, _ = _date_bounds(datetime.fromtimestamp(now, SHANGHAI).strftime("%Y-%m-%d"))

            def run(connection):
                resolved, unverified, external, stale = [], [], [], []
                for fill in gateway_fills:
                    repo.insert_fill(connection, fill, gateway=gateway.name)
                pending = repo.list_orders_by_status(connection, gateway=gateway.name,
                                                     statuses=(*OPEN_STATUSES, "UNKNOWN"))
                for record in pending:
                    match = gateway_orders.get(record["order_id"])
                    if match is None and record.get("client_order_id"):
                        match = next((o for o in gateway_orders.values()
                                      if o.client_order_id and o.client_order_id == record["client_order_id"]), None)
                    if match is not None:
                        data = match.to_dict()
                        if record["status"] != data["status"] or record["filled_volume"] != data["filled_volume"]:
                            data["client_order_id"] = record.get("client_order_id") or data.get("client_order_id")
                            data["note"] = record.get("note") or data.get("note") or ""
                            data["created_at"] = record["created_at"]
                            if match.order_id != record["order_id"]:
                                repo.rekey_order(connection, record["order_id"], match.order_id)
                            repo.upsert_order(connection, data)
                            resolved.append({"order_id": match.order_id, "from": record["status"], "to": data["status"],
                                             "symbol": record["symbol"]})
                            if record["status"] == "UNKNOWN":
                                self._event(connection, "ORDER_RESOLVED", "info",
                                            f"结果未知的委托 {match.order_id} 已核实为 {STATUS_LABELS.get(data['status'], data['status'])}",
                                            order_id=match.order_id)
                        continue
                    if record["status"] == "UNKNOWN":
                        unverified.append({"order_id": record["order_id"], "symbol": record["symbol"],
                                           "status": record["status"], "created_at": record["created_at"]})
                    elif gateway.name != "simulation" and record["created_at"] >= today_start:
                        # 当日已报委托柜台却没有：按结果未知处理，等待人工核实
                        data = dict(record)
                        data["status"] = "UNKNOWN"
                        data["reject_reason"] = "对账时柜台没有该委托"
                        data["updated_at"] = now
                        repo.upsert_order(connection, {key: data[key] for key in repo.ORDER_COLUMNS if key in data})
                        self._event(connection, "ORDER_UNKNOWN", "critical",
                                    f"对账发现委托 {record['order_id']} 在柜台不存在，已标记为结果未知",
                                    order_id=record["order_id"])
                        unverified.append({"order_id": record["order_id"], "symbol": record["symbol"],
                                           "status": "UNKNOWN", "created_at": record["created_at"]})
                    elif gateway.name != "simulation":
                        stale.append({"order_id": record["order_id"], "symbol": record["symbol"], "status": record["status"]})
                for order_id, item in gateway_orders.items():
                    if repo.get_order(connection, order_id) is None:
                        data = item.to_dict()
                        data["note"] = "对账同步：本系统未记录的委托（可能来自其他终端）"
                        repo.upsert_order(connection, data)
                        external.append({"order_id": order_id, "symbol": item.symbol, "status": item.status,
                                         "volume": item.volume})
                        self._event(connection, "EXTERNAL_ORDER", "warning",
                                    f"对账发现本系统未记录的委托 {order_id}（{item.symbol} {item.volume} 手），已登记但不归属任何策略",
                                    order_id=order_id)
                derived: dict[str, dict] = {}
                for fill in repo.list_fills_by_gateway(connection, gateway.name):
                    row = derived.setdefault(fill["symbol"], {"long": 0, "short": 0})
                    sign = 1 if fill["offset"] == "OPEN" else -1
                    side = "long" if (fill["direction"] == "LONG") == (fill["offset"] == "OPEN") else "short"
                    row[side] += sign * int(fill["volume"])
                differences = []
                for symbol in sorted(set(derived) | set(gateway_positions)):
                    expect = derived.get(symbol, {"long": 0, "short": 0})
                    actual = gateway_positions.get(symbol)
                    actual_long = actual.long_volume if actual else 0
                    actual_short = actual.short_volume if actual else 0
                    if expect["long"] != actual_long or expect["short"] != actual_short:
                        differences.append({"symbol": symbol, "archive_long": expect["long"], "archive_short": expect["short"],
                                            "gateway_long": actual_long, "gateway_short": actual_short})
                return resolved, unverified, external, stale, differences

            resolved, unverified, external, stale, differences = self._with_db(run, required=True)
            result = {
                "ok": not unverified, "trigger": trigger, "gateway": gateway.name, "checked_at": now,
                "resolved": resolved, "unverified": unverified, "external": external, "stale_open_orders": stale,
                "position_differences": differences,
            }
            halted = self.halt_state()
            auto_halted = False
            if unverified and not halted["halted"]:
                reason = f"对账发现 {len(unverified)} 笔结果未知的委托，待人工核实后恢复"
                self.set_halt({"halted": True, "reason": reason})
                auto_halted = True
            result["auto_halted"] = auto_halted
            severity = "critical" if unverified else ("warning" if external or differences else "info")
            summary = (f"对账完成（{trigger}）：核实 {len(resolved)} 笔，未核实 {len(unverified)} 笔，"
                       f"外部委托 {len(external)} 笔，持仓差异 {len(differences)} 个合约")
            self._with_db(lambda c: self._event(c, "RECONCILE", severity, summary, detail=result), required=False)
            result["summary"] = summary
            self.last_reconcile = result
            return result

    # ---------- 档案 / 事件 / 追溯 ----------
    def orders(self, query: dict) -> dict:
        limit = _query_int(query, "limit", 100, 1, 500)
        status = _query_str(query, "status")
        symbol = _query_str(query, "symbol")
        since, until = _date_bounds(_query_str(query, "date"))
        strategy_id = _query_str(query, "strategy_id")
        items = self._with_db(lambda c: repo.list_orders(c, limit=limit, status=status or None, symbol=symbol or None,
                                                         since=since, until=until, strategy_id=strategy_id or None), required=True)
        return {"orders": items}

    def order_detail(self, order_id: str) -> dict:
        def load(connection):
            order = repo.get_order(connection, order_id)
            if order is None:
                raise ExecutionError("ORDER_NOT_FOUND", "档案中没有该委托。")
            return {"order": order, "fills": repo.list_fills(connection, order_id=order_id),
                    "events": repo.list_events(connection, order_id=order_id, limit=50)}

        return self._with_db(load, required=True)

    def events(self, query: dict) -> dict:
        limit = _query_int(query, "limit", 100, 1, 500)
        severity = _query_str(query, "severity")
        if severity and severity not in ("info", "warning", "critical"):
            raise ExecutionError("BAD_REQUEST", "severity 只能是 info / warning / critical。")
        unacknowledged = _query_str(query, "unacknowledged") == "1"
        items = self._with_db(lambda c: repo.list_events(c, limit=limit, severity=severity or None,
                                                         unacknowledged=unacknowledged), required=True)
        return {"events": items}

    def acknowledge_event(self, event_id) -> dict:
        try:
            event_id = int(event_id)
        except (TypeError, ValueError) as exc:
            raise ExecutionError("BAD_REQUEST", "事件编号非法。") from exc
        event = self._with_db(lambda c: repo.acknowledge_event(c, event_id, self._clock()), required=True)
        if event is None:
            raise ExecutionError("EVENT_NOT_FOUND", "未找到该事件。")
        return {"event": event}

    def ops_summary(self) -> dict:
        """供运行健康面板使用的执行层摘要。"""
        def load(connection):
            return {
                "open_orders": repo.count_orders(connection, statuses=OPEN_STATUSES),
                "unknown_orders": repo.count_orders(connection, statuses=("UNKNOWN",)),
                "unacknowledged_critical": repo.count_events(connection, severity="critical"),
                "unacknowledged_warning": repo.count_events(connection, severity="warning"),
            }

        counts = self._with_db(load, required=False) or {}
        return {"status": self.status(), "counts": counts, "storage_error": self.storage_error,
                "last_recovery": self.last_recovery, "last_reconcile": self.last_reconcile,
                "last_strategy_run": self.last_strategy_run}

    # ---------- 日报 ----------
    def daily_report(self, query: dict) -> dict:
        date_text = _query_str(query, "date") or datetime.fromtimestamp(self._clock(), SHANGHAI).strftime("%Y-%m-%d")
        since, until = _date_bounds(date_text)
        today = datetime.fromtimestamp(self._clock(), SHANGHAI).strftime("%Y-%m-%d")
        if date_text != today:
            archived = _load_archived_report(date_text)
            if archived is not None:
                archived["archived"] = True
                archived.setdefault("markdown", _report_markdown(archived))
                return {"report": archived}

        def load(connection):
            return (repo.list_orders(connection, limit=500, since=since, until=until),
                    repo.list_fills(connection, since=since, until=until, limit=2000),
                    repo.list_events(connection, limit=500, since=since))

        orders, fills, events = self._with_db(load, required=True)
        events = [event for event in events if since <= event["at"] < until]
        status_counts: dict[str, int] = {}
        for order in orders:
            status_counts[order["status"]] = status_counts.get(order["status"], 0) + 1
        by_symbol: dict[str, dict] = {}
        turnover = 0.0
        for fill in fills:
            spec = self._contract_spec(fill["symbol"])
            notional = fill["price"] * fill["volume"] * float(spec.get("multiplier", 1.0))
            turnover += notional
            row = by_symbol.setdefault(fill["symbol"], {"symbol": fill["symbol"], "fills": 0, "buy_volume": 0,
                                                          "sell_volume": 0, "open_volume": 0, "close_volume": 0,
                                                          "notional": 0.0})
            row["fills"] += 1
            row["buy_volume" if fill["direction"] == "LONG" else "sell_volume"] += fill["volume"]
            row["open_volume" if fill["offset"] == "OPEN" else "close_volume"] += fill["volume"]
            row["notional"] += notional
        orders_by_id = {order["order_id"]: order for order in orders}
        latencies, slippages, limit_fills = [], [], 0
        for fill in fills:
            order = orders_by_id.get(fill["order_id"])
            if not order:
                continue
            if fill["at"] and order["created_at"]:
                latencies.append(max(0.0, fill["at"] - order["created_at"]))
            if order.get("price") is not None:
                limit_fills += 1
                sign = 1 if fill["direction"] == "LONG" else -1
                slippages.append((fill["price"] - order["price"]) * sign)  # 正值表示比限价更差
        submitted = [order for order in orders if not (order.get("risk_result") and not order["risk_result"].get("allowed"))]
        quality = {
            "submitted": len(submitted),
            "filled": sum(1 for order in submitted if order["status"] == "FILLED"),
            "partial": sum(1 for order in submitted if order["status"] == "PARTIAL"),
            "rejected": sum(1 for order in submitted if order["status"] == "REJECTED"),
            "cancelled": sum(1 for order in submitted if order["status"] == "CANCELLED"),
            "fill_rate": (sum(1 for order in submitted if order["status"] == "FILLED") / len(submitted)) if submitted else None,
            "avg_latency_seconds": (sum(latencies) / len(latencies)) if latencies else None,
            "max_latency_seconds": max(latencies) if latencies else None,
            "avg_slippage": (sum(slippages) / len(slippages)) if slippages else None,
            "limit_fills": limit_fills, "market_fills": len(fills) - limit_fills,
        }
        realized = None
        if date_text == today:
            account = self._safe(self._gateway.account)
            realized = self._daily_realized(account) if account else None
        report = {
            "date": date_text,
            "gateway": self._gateway.name,
            "orders_total": len(orders),
            "status_counts": status_counts,
            "risk_blocks": sum(1 for event in events if event["kind"] == "RISK_BLOCK"),
            "unknown_orders": status_counts.get("UNKNOWN", 0),
            "fills_total": len(fills),
            "fill_volume": sum(fill["volume"] for fill in fills),
            "turnover": turnover,
            "realized_pnl": realized,
            "realized_note": ("当日实现盈亏按当前通道账户口径（模拟：自当日首次读取起；CTP：柜台 close_profit）"
                              if realized is not None else "历史日期的实现盈亏未留档，只展示成交与委托统计"),
            "by_symbol": sorted(by_symbol.values(), key=lambda row: -row["notional"]),
            "quality": quality,
            "events": [{"at": e["at"], "kind": e["kind"], "severity": e["severity"], "message": e["message"]}
                       for e in events if e["severity"] != "info"][:50],
        }
        report["markdown"] = _report_markdown(report)
        return {"report": report}


def _validate_strategy(payload: dict, *, partial: bool) -> dict:
    if not isinstance(payload, dict):
        raise ExecutionError("BAD_REQUEST", "策略必须是对象。")
    known = {"name", "owner", "description", "symbols", "budget_margin", "max_position_volume"}
    unknown = set(payload) - known
    if unknown:
        raise ExecutionError("BAD_REQUEST", f"未知的策略字段：{', '.join(sorted(unknown))}。")
    fields: dict = {}
    if "name" in payload or not partial:
        name = str(payload.get("name", "")).strip()
        if not 1 <= len(name) <= 60:
            raise ExecutionError("BAD_REQUEST", "策略名称需要 1 到 60 字符。")
        fields["name"] = name
    if "owner" in payload:
        owner = str(payload["owner"]).strip()
        if len(owner) > 60:
            raise ExecutionError("BAD_REQUEST", "负责人不超过 60 字符。")
        fields["owner"] = owner
    if "description" in payload:
        description = str(payload["description"]).strip()
        if len(description) > 500:
            raise ExecutionError("BAD_REQUEST", "说明不超过 500 字符。")
        fields["description"] = description
    if "symbols" in payload:
        symbols = payload["symbols"]
        if not isinstance(symbols, list) or len(symbols) > 50 or not all(isinstance(s, str) and 1 <= len(s.strip()) <= 32 for s in symbols):
            raise ExecutionError("BAD_REQUEST", "交易范围必须是不超过 50 项的合约或品种前缀列表。")
        fields["symbols"] = list(dict.fromkeys(s.strip() for s in symbols))
    if "budget_margin" in payload or not partial:
        budget = payload.get("budget_margin", 0)
        if isinstance(budget, bool) or not isinstance(budget, (int, float)) or not 0 <= budget <= 1e12:
            raise ExecutionError("BAD_REQUEST", "保证金预算必须是不小于 0 的数。")
        fields["budget_margin"] = float(budget)
    if "max_position_volume" in payload or not partial:
        volume = payload.get("max_position_volume", 1)
        if isinstance(volume, bool) or not isinstance(volume, (int, float)) or int(volume) != volume or not 1 <= volume <= 100000:
            raise ExecutionError("BAD_REQUEST", "策略单合约持仓上限必须是 1 到 100000 的整数。")
        fields["max_position_volume"] = int(volume)
    return fields


def _target_volume(value) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or int(value) != value or not 0 <= value <= 100000:
        raise ExecutionError("BAD_REQUEST", "目标手数必须是 0 到 100000 的整数。")
    return int(value)


def _load_archived_report(date_text: str) -> dict | None:
    """收盘后调度器归档的日报（含当日实现盈亏）；没有归档时回退为按档案重新统计。"""
    import os
    from pathlib import Path
    root = Path(os.getenv("EXECUTION_REPORT_DIR") or "data/app/execution_reports")
    path = root / f"{date_text}.json"
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _query_str(query: dict, key: str) -> str:
    value = (query or {}).get(key)
    if isinstance(value, list):
        value = value[0] if value else ""
    return str(value or "").strip()


def _query_int(query: dict, key: str, default: int, low: int, high: int) -> int:
    raw = _query_str(query, key)
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ExecutionError("BAD_REQUEST", f"{key} 必须是整数。") from exc
    return max(low, min(high, value))


def _date_bounds(date_text: str) -> tuple[float | None, float | None]:
    if not date_text:
        return None, None
    try:
        day = datetime.strptime(date_text, "%Y-%m-%d").replace(tzinfo=SHANGHAI)
    except ValueError as exc:
        raise ExecutionError("BAD_REQUEST", "日期格式应为 YYYY-MM-DD。") from exc
    return day.timestamp(), (day + timedelta(days=1)).timestamp()


def _report_markdown(report: dict) -> str:
    lines = [f"# 期货执行日报 {report['date']}", "",
             f"- 通道：{'CTP 真实通道' if report['gateway'] == 'ctp' else '本地模拟执行器'}",
             f"- 委托 {report['orders_total']} 笔：" + "、".join(
                 f"{STATUS_LABELS.get(k, k)} {v}" for k, v in sorted(report["status_counts"].items())) if report["orders_total"] else "- 委托 0 笔",
             f"- 风控拒绝 {report['risk_blocks']} 笔；结果未知 {report['unknown_orders']} 笔",
             f"- 成交 {report['fills_total']} 笔，共 {report['fill_volume']} 手，成交名义金额 {report['turnover']:,.0f}",
             f"- 实现盈亏：{report['realized_pnl']:,.2f}" if report["realized_pnl"] is not None else "- 实现盈亏：未留档",
             f"  （{report['realized_note']}）", ""]
    quality = report.get("quality") or {}
    if quality.get("submitted"):
        fill_rate = f"{quality['fill_rate'] * 100:.0f}%" if quality.get("fill_rate") is not None else "--"
        latency = f"{quality['avg_latency_seconds']:.2f}s（最长 {quality['max_latency_seconds']:.2f}s）" if quality.get("avg_latency_seconds") is not None else "--"
        slippage = f"{quality['avg_slippage']:+.2f}" if quality.get("avg_slippage") is not None else "--"
        lines += ["## 执行质量", f"- 已发送 {quality['submitted']} 笔：全部成交 {quality['filled']}、部分 {quality['partial']}、"
                  f"拒绝 {quality['rejected']}、撤单 {quality['cancelled']}，成交率 {fill_rate}",
                  f"- 成交等待：平均 {latency}；限价单相对限价的平均偏差 {slippage}（正值更差）", ""]
    if report["by_symbol"]:
        lines += ["| 合约 | 成交笔数 | 买入手数 | 卖出手数 | 开仓手数 | 平仓手数 | 名义金额 |", "| --- | ---: | ---: | ---: | ---: | ---: | ---: |"]
        for row in report["by_symbol"]:
            lines.append(f"| {row['symbol']} | {row['fills']} | {row['buy_volume']} | {row['sell_volume']} | "
                         f"{row['open_volume']} | {row['close_volume']} | {row['notional']:,.0f} |")
        lines.append("")
    if report["events"]:
        lines.append("## 风险与异常事件")
        for event in report["events"]:
            at = datetime.fromtimestamp(event["at"], SHANGHAI).strftime("%H:%M:%S")
            lines.append(f"- {at} [{event['severity']}] {event['message']}")
        lines.append("")
    lines.append("本日报由执行档案生成，模拟成交不代表真实可成交；实现盈亏口径见上文说明。")
    return "\n".join(lines)


def _parse_request(payload: dict) -> OrderRequest:
    if not isinstance(payload, dict):
        raise ExecutionError("BAD_REQUEST", "委托请求必须是对象。")
    allowed = {"symbol", "direction", "offset", "volume", "price", "client_order_id", "note", "strategy_id"}
    extra = set(payload) - allowed
    if extra:
        raise ExecutionError("BAD_REQUEST", f"委托请求包含未知字段：{', '.join(sorted(extra))}。")
    client_order_id = payload.get("client_order_id")
    if client_order_id not in (None, ""):
        if not isinstance(client_order_id, str) or not 1 <= len(client_order_id) <= 64:
            raise ExecutionError("BAD_REQUEST", "client_order_id 必须是 1 到 64 字符的字符串。")
    try:
        kwargs = dict(
            symbol=str(payload["symbol"]),
            direction=str(payload["direction"]).upper(),
            offset=str(payload["offset"]).upper(),
            volume=int(payload["volume"]),
            price=None if payload.get("price") in (None, "") else float(payload["price"]),
            note=str(payload.get("note", "")),
        )
        if client_order_id not in (None, ""):
            kwargs["client_order_id"] = client_order_id
        strategy_id = payload.get("strategy_id")
        if strategy_id not in (None, ""):
            if not isinstance(strategy_id, str) or len(strategy_id) > 64:
                raise ExecutionError("BAD_REQUEST", "strategy_id 非法。")
            kwargs["strategy_id"] = strategy_id
        request = OrderRequest(**kwargs)
    except (KeyError, TypeError, ValueError) as exc:
        raise ExecutionError("BAD_REQUEST", f"委托字段非法：{exc}") from exc
    try:
        request.validate()
    except ValueError as exc:
        raise ExecutionError("BAD_REQUEST", str(exc)) from exc
    return request
