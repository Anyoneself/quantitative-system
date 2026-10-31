"""下单前风控（RISK-01/03/05）：账户级限额、暂停新增、逐项可解释的检查结果（RISK-06）。

限额必须由用户显式保存；默认值只用于首次展示，不代表适合用户的风险承受能力。
检查只读取执行层自己的账户/持仓/标记价与通道状态，不读取同花顺桥；每次结果随委托一起持久化。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from execution.gateway import ExecutionError
from execution.models import Account, OrderRequest, Position

DEFAULT_LIMITS: dict = {
    "max_order_volume": 10,          # 单笔最大手数
    "max_position_volume": 50,       # 单合约单边最大持仓手数
    "max_total_volume": 200,         # 账户所有合约多空合计最大持仓手数（集中度 / 总敞口）
    "max_total_margin": 100000.0,    # 占用保证金上限（含本笔估算）
    "daily_loss_limit": 5000.0,      # 当日实现亏损达到该值后停止新增开仓
    "max_orders_per_minute": 10,     # 每分钟最多提交的委托数（不含被风控拒绝的）
    "symbol_whitelist": [],          # 允许交易的合约或品种前缀；为空表示不限制
    "live_limit_price_only": True,   # 真实通道只允许限价单
}
WHITELIST_MAX = 50


def validate_limits(payload: dict) -> dict:
    if not isinstance(payload, dict):
        raise ExecutionError("BAD_REQUEST", "风控限额必须是对象。")
    unknown = set(payload) - set(DEFAULT_LIMITS)
    if unknown:
        raise ExecutionError("BAD_REQUEST", f"未知的限额字段：{', '.join(sorted(unknown))}。")
    limits = dict(DEFAULT_LIMITS)
    for key in ("max_order_volume", "max_position_volume", "max_total_volume", "max_orders_per_minute"):
        if key in payload:
            value = payload[key]
            if isinstance(value, bool) or not isinstance(value, (int, float)) or int(value) != value or not 1 <= value <= 100000:
                raise ExecutionError("BAD_REQUEST", f"{key} 必须是 1 到 100000 的整数。")
            limits[key] = int(value)
    for key in ("max_total_margin", "daily_loss_limit"):
        if key in payload:
            value = payload[key]
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value <= 1e12:
                raise ExecutionError("BAD_REQUEST", f"{key} 必须是大于 0 的数。")
            limits[key] = float(value)
    if "symbol_whitelist" in payload:
        items = payload["symbol_whitelist"]
        if not isinstance(items, list) or len(items) > WHITELIST_MAX:
            raise ExecutionError("BAD_REQUEST", f"白名单必须是不超过 {WHITELIST_MAX} 项的列表。")
        cleaned = []
        for item in items:
            if not isinstance(item, str) or not 1 <= len(item.strip()) <= 32:
                raise ExecutionError("BAD_REQUEST", "白名单项必须是 1 到 32 字符的合约或品种前缀。")
            if item.strip() not in cleaned:
                cleaned.append(item.strip())
        limits["symbol_whitelist"] = cleaned
    if "live_limit_price_only" in payload:
        if not isinstance(payload["live_limit_price_only"], bool):
            raise ExecutionError("BAD_REQUEST", "live_limit_price_only 必须是布尔值。")
        limits["live_limit_price_only"] = payload["live_limit_price_only"]
    return limits


@dataclass
class RiskCheck:
    code: str
    label: str
    passed: bool
    message: str

    def to_dict(self) -> dict:
        return {"code": self.code, "label": self.label, "passed": self.passed, "message": self.message}


@dataclass
class RiskResult:
    allowed: bool
    checks: list[RiskCheck] = field(default_factory=list)
    limits_revision: int = 0

    @property
    def blocking(self) -> list[RiskCheck]:
        return [check for check in self.checks if not check.passed]

    def reason(self) -> str:
        return "；".join(f"{check.label}：{check.message}" for check in self.blocking)

    def to_dict(self) -> dict:
        return {"allowed": self.allowed, "checks": [check.to_dict() for check in self.checks],
                "blocking": [check.code for check in self.blocking], "limits_revision": self.limits_revision,
                "reason": self.reason()}


def _symbol_allowed(symbol: str, whitelist: list[str]) -> bool:
    if not whitelist:
        return True
    bare = symbol.split(".", 1)[-1]
    for item in whitelist:
        item_bare = item.split(".", 1)[-1]
        if symbol == item or bare == item_bare:
            return True
        # 品种前缀：rb 匹配 rb2601 / SHFE.rb2601
        if item_bare.isalpha() and bare.lower().startswith(item_bare.lower()) and bare[len(item_bare):len(item_bare) + 1].isdigit():
            return True
    return False


def evaluate_order(request: OrderRequest, *, limits: dict, limits_revision: int, account: Account | None,
                   positions: list[Position], reference_price: float | None, contract_spec: dict,
                   status: dict, halted: dict | None, recent_order_times: list[float], now: float) -> RiskResult:
    checks: list[RiskCheck] = []
    live = bool(status.get("live"))
    is_open = request.offset == "OPEN"

    halted_on = bool((halted or {}).get("halted"))
    checks.append(RiskCheck("HALT", "暂停新增",
                            not (halted_on and is_open),
                            f"已暂停新增委托（{(halted or {}).get('reason') or '人工暂停'}），只允许平仓" if halted_on and is_open
                            else ("已暂停新增，但平仓允许" if halted_on else "未暂停")))

    connected = bool(status.get("connected"))
    checks.append(RiskCheck("CHANNEL", "执行通道", connected,
                            f"{'CTP 通道' if live else '本地模拟'}{'已连接' if connected else '未连接或未就绪'}"))

    whitelist = limits.get("symbol_whitelist") or []
    allowed = _symbol_allowed(request.symbol, whitelist)
    checks.append(RiskCheck("WHITELIST", "交易白名单", allowed,
                            "未设置白名单，不限制合约" if not whitelist
                            else (f"{request.symbol} 在白名单内" if allowed else f"{request.symbol} 不在白名单 {', '.join(whitelist)} 内")))

    max_order = int(limits["max_order_volume"])
    checks.append(RiskCheck("ORDER_VOLUME", "单笔手数", request.volume <= max_order,
                            f"{request.volume} 手 / 上限 {max_order} 手"))

    position = next((item for item in positions if item.symbol == request.symbol), None)
    same_side = (position.long_volume if request.direction == "LONG" else position.short_volume) if position else 0
    opposite = (position.short_volume if request.direction == "LONG" else position.long_volume) if position else 0
    if is_open:
        max_position = int(limits["max_position_volume"])
        after = same_side + request.volume
        checks.append(RiskCheck("POSITION_VOLUME", "单合约持仓", after <= max_position,
                                f"开仓后 {after} 手 / 上限 {max_position} 手"))
        max_total = int(limits.get("max_total_volume", DEFAULT_LIMITS["max_total_volume"]))
        total_after = sum(item.long_volume + item.short_volume for item in positions) + request.volume
        checks.append(RiskCheck("TOTAL_VOLUME", "账户总持仓", total_after <= max_total,
                                f"开仓后全部合约合计 {total_after} 手 / 上限 {max_total} 手"))
    else:
        checks.append(RiskCheck("CLOSABLE", "可平手数", opposite >= request.volume,
                                f"可平 {opposite} 手，申请平 {request.volume} 手"))

    if is_open:
        if reference_price is None:
            checks.append(RiskCheck("MARGIN", "保证金", False, "缺少委托价或标记价，无法估算保证金"))
        elif account is None:
            checks.append(RiskCheck("MARGIN", "保证金", False, "无法读取账户资金"))
        else:
            multiplier = float(contract_spec.get("multiplier", 1.0))
            rate = float(contract_spec.get("margin_rate", 0.10))
            estimate = reference_price * request.volume * multiplier * rate
            cap = float(limits["max_total_margin"])
            total_after = account.margin + estimate
            ok = estimate <= account.available and total_after <= cap
            detail = (f"本笔约 {estimate:,.0f}，可用 {account.available:,.0f}；"
                      f"占用后 {total_after:,.0f} / 上限 {cap:,.0f}")
            checks.append(RiskCheck("MARGIN", "保证金", ok, detail))

    daily_limit = float(limits["daily_loss_limit"])
    daily_pnl = float((halted or {}).get("daily_realized", 0.0)) if halted else 0.0
    loss_hit = daily_pnl <= -daily_limit
    checks.append(RiskCheck("DAILY_LOSS", "当日亏损", not (loss_hit and is_open),
                            f"当日实现盈亏 {daily_pnl:,.0f} / 停机线 -{daily_limit:,.0f}"
                            + ("，已触发，停止新增开仓" if loss_hit else "")))

    per_minute = int(limits["max_orders_per_minute"])
    recent = len([at for at in recent_order_times if at >= now - 60])
    checks.append(RiskCheck("RATE", "委托频率", recent < per_minute, f"近 1 分钟 {recent} 笔 / 上限 {per_minute} 笔"))

    if live and limits.get("live_limit_price_only", True):
        checks.append(RiskCheck("LIVE_LIMIT_PRICE", "真实通道限价", request.price is not None,
                                "真实通道只允许限价单" if request.price is None else "限价单"))

    return RiskResult(allowed=all(check.passed for check in checks), checks=checks, limits_revision=limits_revision)
