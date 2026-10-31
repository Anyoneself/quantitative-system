"""执行层数据模型：面向期货（CTP 口径）的委托、成交、持仓与账户。

方向 direction：LONG 多 / SHORT 空；开平 offset：OPEN 开仓 / CLOSE 平仓（含平今平昨由网关处理）。
所有价格、金额用 float，手数 volume 为正整数。模型与具体通道（模拟 / tqsdk / CTP）无关。
"""
from __future__ import annotations

import time
import uuid
from dataclasses import asdict, dataclass, field

DIRECTIONS = ("LONG", "SHORT")
OFFSETS = ("OPEN", "CLOSE")
# UNKNOWN：已尝试发送但未收到通道回应（如 sidecar 超时），需人工/查询核实，不盲目重发（ORD-03）。
ORDER_STATUSES = ("PENDING", "SUBMITTED", "PARTIAL", "FILLED", "CANCELLED", "REJECTED", "UNKNOWN")
TERMINAL_STATUSES = frozenset({"FILLED", "CANCELLED", "REJECTED"})


def new_order_id() -> str:
    return uuid.uuid4().hex


@dataclass(frozen=True)
class OrderRequest:
    """一笔委托请求；price 为 None 表示市价单（模拟执行器按参考价成交）。"""

    symbol: str
    direction: str
    offset: str
    volume: int
    price: float | None = None
    client_order_id: str = field(default_factory=new_order_id)
    note: str = ""
    strategy_id: str = ""  # 归属策略；为空表示手工委托（PORT-05）

    def validate(self) -> None:
        if self.direction not in DIRECTIONS:
            raise ValueError("direction 必须是 LONG 或 SHORT。")
        if self.offset not in OFFSETS:
            raise ValueError("offset 必须是 OPEN 或 CLOSE。")
        if not isinstance(self.volume, int) or self.volume <= 0 or self.volume > 10000:
            raise ValueError("volume 必须是 1 到 10000 之间的整数手。")
        if self.price is not None and (self.price <= 0 or self.price > 1_000_000):
            raise ValueError("price 必须大于 0 且不超过 1000000。")
        if not isinstance(self.symbol, str) or not 1 <= len(self.symbol) <= 32:
            raise ValueError("symbol 非法。")


@dataclass
class Order:
    order_id: str
    symbol: str
    direction: str
    offset: str
    volume: int
    price: float | None
    status: str
    filled_volume: int = 0
    avg_fill_price: float = 0.0
    client_order_id: str = ""
    note: str = ""
    reject_reason: str = ""
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    gateway: str = ""
    strategy_id: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class Fill:
    order_id: str
    symbol: str
    direction: str
    offset: str
    volume: int
    price: float
    at: float = field(default_factory=time.time)

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class Position:
    symbol: str
    long_volume: int = 0
    short_volume: int = 0
    long_cost: float = 0.0   # 多头持仓均价
    short_cost: float = 0.0  # 空头持仓均价

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class Account:
    balance: float
    available: float
    margin: float = 0.0
    realized_pnl: float = 0.0
    currency: str = "CNY"

    def to_dict(self) -> dict:
        return asdict(self)
