"""执行服务：持有当前激活的执行网关，对上层（API/CLI）提供统一入口。

默认使用本地模拟执行器，参考价接公开行情（期货合约用现有行情源时可注入）。
真实期货通道（CTP / tqsdk）在 execution.ctp_gateway 实现，仅在显式配置且 sidecar 可达时启用；
任何时候实盘下单都必须由用户显式选择通道并确认，本服务不自动切换到真实通道。
"""
from __future__ import annotations

import threading

from execution.gateway import ExecutionError, ExecutionGateway, SimulationGateway
from execution.models import OrderRequest


class ExecutionService:
    def __init__(self, gateway: ExecutionGateway | None = None, *, initial_cash: float = 200000.0,
                 contract_spec=None):
        self._lock = threading.RLock()
        self._marks: dict[str, float] = {}
        self._contract_spec = contract_spec or (lambda symbol: {"multiplier": 1.0, "margin_rate": 0.10})
        self._simulation = gateway if isinstance(gateway, SimulationGateway) else SimulationGateway(
            initial_cash=initial_cash, price_source=self._marks.get, contract_spec=self._contract_spec)
        self._gateway = gateway or self._simulation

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
        return {"symbol": symbol, "mark": value, "matched": matched}

    @property
    def gateway(self) -> ExecutionGateway:
        return self._gateway

    def use_gateway(self, gateway: ExecutionGateway) -> None:
        with self._lock:
            previous = self._gateway
            self._gateway = gateway
            if previous is not None and previous is not gateway:
                try:
                    previous.close()
                except Exception:
                    pass

    def connect_live(self, payload: dict) -> dict:
        """显式切换到真实期货通道（CTP sidecar）。连接失败不切换、不回落到模拟。"""
        from execution.ctp_gateway import CtpGateway
        base_url = str((payload or {}).get("base_url") or "http://127.0.0.1:8765")
        gateway = CtpGateway(base_url=base_url)
        gateway.connect()  # 失败抛 ExecutionError，上层据此返回错误
        self.use_gateway(gateway)
        return {"status": self.status()}

    def use_simulation(self) -> dict:
        self.use_gateway(self._simulation)
        return {"status": self.status()}

    def status(self) -> dict:
        gateway = self._gateway
        return {"gateway": gateway.name, "connected": gateway.connected(),
                "live": gateway.name != "simulation"}

    def place_order(self, payload: dict) -> dict:
        request = _parse_request(payload)
        order = self._gateway.place_order(request)
        return {"order": order.to_dict(), "status": self.status()}

    def cancel_order(self, order_id: str) -> dict:
        if not isinstance(order_id, str) or not order_id:
            raise ExecutionError("BAD_ORDER_ID", "缺少委托编号。")
        return {"order": self._gateway.cancel_order(order_id).to_dict()}

    def snapshot(self) -> dict:
        gateway = self._gateway
        return {
            "status": self.status(),
            "account": gateway.account().to_dict(),
            "positions": [item.to_dict() for item in gateway.positions()],
            "orders": [item.to_dict() for item in gateway.list_orders()],
            "fills": [item.to_dict() for item in gateway.fills()],
        }


def _parse_request(payload: dict) -> OrderRequest:
    if not isinstance(payload, dict):
        raise ExecutionError("BAD_REQUEST", "委托请求必须是对象。")
    allowed = {"symbol", "direction", "offset", "volume", "price", "client_order_id", "note"}
    extra = set(payload) - allowed
    if extra:
        raise ExecutionError("BAD_REQUEST", f"委托请求包含未知字段：{', '.join(sorted(extra))}。")
    try:
        request = OrderRequest(
            symbol=str(payload["symbol"]),
            direction=str(payload["direction"]).upper(),
            offset=str(payload["offset"]).upper(),
            volume=int(payload["volume"]),
            price=None if payload.get("price") in (None, "") else float(payload["price"]),
            note=str(payload.get("note", "")),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ExecutionError("BAD_REQUEST", f"委托字段非法：{exc}") from exc
    try:
        request.validate()
    except ValueError as exc:
        raise ExecutionError("BAD_REQUEST", str(exc)) from exc
    return request
