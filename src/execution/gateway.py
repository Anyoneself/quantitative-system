"""执行网关：抽象接口 + 模拟执行器。

抽象接口 ExecutionGateway 让模拟执行器与真实 CTP/tqsdk 网关对上层一致。
SimulationGateway 在本进程内按参考价撮合，不发任何真实委托，期货口径 T+0、支持多空与开平，
维护持仓、账户与成交流水；用于策略联调与回放，也是实盘通道接通前的默认执行器。
"""
from __future__ import annotations

import threading
from dataclasses import replace

from execution.models import (
    TERMINAL_STATUSES,
    Account,
    Fill,
    Order,
    OrderRequest,
    Position,
)


class ExecutionError(ValueError):
    def __init__(self, code: str, message: str | None = None):
        self.code = code
        super().__init__(message or code)


class ExecutionGateway:
    """所有执行通道的统一接口。真实网关在独立模块实现，连接失败不影响本层。"""

    name = "base"

    def connect(self) -> None:  # pragma: no cover - 由子类实现
        raise NotImplementedError

    def close(self) -> None:
        pass

    def connected(self) -> bool:
        return False

    def place_order(self, request: OrderRequest) -> Order:
        raise NotImplementedError

    def cancel_order(self, order_id: str) -> Order:
        raise NotImplementedError

    def get_order(self, order_id: str) -> Order:
        raise NotImplementedError

    def list_orders(self) -> list[Order]:
        raise NotImplementedError

    def positions(self) -> list[Position]:
        raise NotImplementedError

    def account(self) -> Account:
        raise NotImplementedError

    def fills(self) -> list[Fill]:
        raise NotImplementedError


class SimulationGateway(ExecutionGateway):
    """本地撮合模拟盘：限价单在参考价满足时成交，市价单按参考价即时成交。

    参考价由 price_source(symbol) 提供（如接公开行情）；没有参考价的限价单保持挂单。
    合约乘数与保证金率按 contract_spec(symbol) 提供，缺省乘数 1、保证金率 10%。
    """

    name = "simulation"

    def __init__(self, *, initial_cash: float = 200000.0, price_source=None, contract_spec=None):
        self._lock = threading.RLock()
        self._initial_cash = float(initial_cash)
        self._price_source = price_source or (lambda symbol: None)
        self._contract_spec = contract_spec or (lambda symbol: {"multiplier": 1.0, "margin_rate": 0.10})
        self._orders: dict[str, Order] = {}
        self._fills: list[Fill] = []
        self._positions: dict[str, Position] = {}
        self._realized_pnl = 0.0

    def connect(self) -> None:
        return None

    def connected(self) -> bool:
        return True

    # ---------- 撮合 ----------
    def place_order(self, request: OrderRequest) -> Order:
        request.validate()
        with self._lock:
            order = Order(
                order_id=request.client_order_id,
                symbol=request.symbol,
                direction=request.direction,
                offset=request.offset,
                volume=request.volume,
                price=request.price,
                status="SUBMITTED",
                client_order_id=request.client_order_id,
                note=request.note,
                gateway=self.name,
                strategy_id=request.strategy_id,
            )
            if request.offset == "CLOSE" and not self._closable(request):
                order.status = "REJECTED"
                order.reject_reason = "可平手数不足"
                self._orders[order.order_id] = order
                return replace(order)
            self._orders[order.order_id] = order
            self._try_match(order)
            return replace(order)

    def _closable(self, request: OrderRequest) -> bool:
        position = self._positions.get(request.symbol)
        if position is None:
            return False
        # 平仓方向与持仓相反：平多用 SHORT 单，平空用 LONG 单。
        available = position.long_volume if request.direction == "SHORT" else position.short_volume
        return available >= request.volume

    def _reference_price(self, order: Order) -> float | None:
        try:
            price = self._price_source(order.symbol)
        except Exception:
            return None
        return float(price) if price else None

    def _try_match(self, order: Order) -> None:
        reference = self._reference_price(order)
        if order.price is None:
            if reference is None:
                order.status = "REJECTED"
                order.reject_reason = "缺少参考价，市价单无法成交"
                return
            fill_price = reference
        else:
            if reference is None:
                return  # 挂单等待行情
            crosses = (order.direction == "LONG" and reference <= order.price) or (
                order.direction == "SHORT" and reference >= order.price
            )
            if not crosses:
                return
            fill_price = order.price
        self._apply_fill(order, fill_price)

    def _apply_fill(self, order: Order, price: float) -> None:
        fill = Fill(order.order_id, order.symbol, order.direction, order.offset, order.volume, price)
        self._fills.append(fill)
        self._update_position(order, price)
        order.filled_volume = order.volume
        order.avg_fill_price = price
        order.status = "FILLED"

    def _update_position(self, order: Order, price: float) -> None:
        position = self._positions.setdefault(order.symbol, Position(order.symbol))
        multiplier = float(self._contract_spec(order.symbol).get("multiplier", 1.0))
        if order.offset == "OPEN":
            if order.direction == "LONG":
                total = position.long_cost * position.long_volume + price * order.volume
                position.long_volume += order.volume
                position.long_cost = total / position.long_volume
            else:
                total = position.short_cost * position.short_volume + price * order.volume
                position.short_volume += order.volume
                position.short_cost = total / position.short_volume
        else:  # CLOSE
            if order.direction == "SHORT":  # 平多
                pnl = (price - position.long_cost) * order.volume * multiplier
                position.long_volume -= order.volume
                if position.long_volume == 0:
                    position.long_cost = 0.0
            else:  # 平空
                pnl = (position.short_cost - price) * order.volume * multiplier
                position.short_volume -= order.volume
                if position.short_volume == 0:
                    position.short_cost = 0.0
            self._realized_pnl += pnl
        if position.long_volume == 0 and position.short_volume == 0:
            self._positions.pop(order.symbol, None)

    def restore_state(self, *, fills: list[dict], open_orders: list[dict]) -> dict:
        """服务重启后按档案重建模拟盘：按时间顺序重放成交得到持仓与实现盈亏，恢复未完成挂单等待撮合。

        只用于模拟执行器（真实通道的状态以柜台为准）。重放不发任何委托，不改变档案。
        """
        with self._lock:
            self._orders.clear()
            self._fills.clear()
            self._positions.clear()
            self._realized_pnl = 0.0
            for fill in sorted(fills, key=lambda item: (float(item.get("at") or 0.0), item.get("id", 0))):
                order = Order(order_id=str(fill["order_id"]), symbol=fill["symbol"], direction=fill["direction"],
                              offset=fill["offset"], volume=int(fill["volume"]), price=float(fill["price"]),
                              status="FILLED", filled_volume=int(fill["volume"]), avg_fill_price=float(fill["price"]),
                              gateway=self.name)
                self._fills.append(Fill(order.order_id, order.symbol, order.direction, order.offset, order.volume,
                                        float(fill["price"]), at=float(fill.get("at") or 0.0)))
                self._update_position(order, float(fill["price"]))
            for data in open_orders:
                self._orders[str(data["order_id"])] = Order(
                    order_id=str(data["order_id"]), symbol=data["symbol"], direction=data["direction"],
                    offset=data["offset"], volume=int(data["volume"]), price=data.get("price"), status="SUBMITTED",
                    filled_volume=int(data.get("filled_volume") or 0), client_order_id=data.get("client_order_id") or "",
                    note=data.get("note") or "", created_at=float(data.get("created_at") or 0.0),
                    updated_at=float(data.get("updated_at") or 0.0), gateway=self.name,
                    strategy_id=data.get("strategy_id") or "")
            return {"fills": len(self._fills), "open_orders": len(self._orders), "positions": len(self._positions),
                    "realized_pnl": self._realized_pnl}

    def retry_open_orders(self) -> int:
        """行情更新后重新尝试撮合所有挂单，返回新成交的笔数。"""
        with self._lock:
            matched = 0
            for order in self._orders.values():
                if order.status in ("SUBMITTED", "PARTIAL"):
                    before = order.status
                    self._try_match(order)
                    matched += int(order.status == "FILLED" and before != "FILLED")
            return matched

    # ---------- 撤单 / 查询 ----------
    def cancel_order(self, order_id: str) -> Order:
        with self._lock:
            order = self._orders.get(order_id)
            if order is None:
                raise ExecutionError("ORDER_NOT_FOUND", "未找到该委托。")
            if order.status in TERMINAL_STATUSES:
                raise ExecutionError("ORDER_NOT_CANCELLABLE", f"委托已是终态 {order.status}，不能撤销。")
            order.status = "CANCELLED"
            return replace(order)

    def get_order(self, order_id: str) -> Order:
        with self._lock:
            order = self._orders.get(order_id)
            if order is None:
                raise ExecutionError("ORDER_NOT_FOUND", "未找到该委托。")
            return replace(order)

    def list_orders(self) -> list[Order]:
        with self._lock:
            return [replace(order) for order in self._orders.values()]

    def positions(self) -> list[Position]:
        with self._lock:
            return [replace(position) for position in self._positions.values()]

    def fills(self) -> list[Fill]:
        with self._lock:
            return list(self._fills)

    def account(self) -> Account:
        with self._lock:
            margin = 0.0
            for position in self._positions.values():
                spec = self._contract_spec(position.symbol)
                multiplier = float(spec.get("multiplier", 1.0))
                rate = float(spec.get("margin_rate", 0.10))
                margin += position.long_cost * position.long_volume * multiplier * rate
                margin += position.short_cost * position.short_volume * multiplier * rate
            balance = self._initial_cash + self._realized_pnl
            return Account(balance=balance, available=balance - margin, margin=margin,
                           realized_pnl=self._realized_pnl)
