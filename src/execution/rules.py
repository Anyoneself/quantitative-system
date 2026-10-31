"""内置策略规则（可执行策略，STR-02/03）：对价格序列求值，输出目标仓位与原因，不直接触达通道。

规则只产出信号（目标多/空手数 + 原因 + 数据时点），信号再经调仓计划与风控生成委托。
价格序列来自真实通道的 K 线（sidecar）或本系统记录的标记价/行情点，数据不足时不输出信号而不是猜测。
"""
from __future__ import annotations

from execution.gateway import ExecutionError

RULE_TYPES = {
    "ma_cross": "均线交叉：快线在慢线上方做多、下方做空（按 side 选择只多/只空/双向）",
    "breakout": "区间突破：收盘突破近 N 根最高价做多、跌破最低价做空；区间内不改变目标",
}
SIDES = ("long", "short", "both")


def validate_rule(payload: dict) -> dict:
    if not isinstance(payload, dict):
        raise ExecutionError("BAD_REQUEST", "规则必须是对象。")
    rule_type = str(payload.get("type", ""))
    if rule_type not in RULE_TYPES:
        raise ExecutionError("BAD_REQUEST", f"规则类型只能是 {', '.join(RULE_TYPES)}。")
    symbol = str(payload.get("symbol", "")).strip()
    if not 1 <= len(symbol) <= 32:
        raise ExecutionError("BAD_REQUEST", "规则需要交易合约。")
    side = str(payload.get("side", "both"))
    if side not in SIDES:
        raise ExecutionError("BAD_REQUEST", "side 只能是 long / short / both。")
    lots = payload.get("lots", 1)
    if isinstance(lots, bool) or not isinstance(lots, (int, float)) or int(lots) != lots or not 1 <= lots <= 10000:
        raise ExecutionError("BAD_REQUEST", "lots 必须是 1 到 10000 的整数。")
    valid_minutes = payload.get("valid_minutes", 240)
    if isinstance(valid_minutes, bool) or not isinstance(valid_minutes, (int, float)) or not 1 <= valid_minutes <= 10080:
        raise ExecutionError("BAD_REQUEST", "valid_minutes 必须在 1 到 10080 之间。")
    rule = {"type": rule_type, "symbol": symbol, "side": side, "lots": int(lots), "valid_minutes": int(valid_minutes)}
    if rule_type == "ma_cross":
        fast, slow = payload.get("fast", 5), payload.get("slow", 20)
        for name, value in (("fast", fast), ("slow", slow)):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or int(value) != value or not 2 <= value <= 500:
                raise ExecutionError("BAD_REQUEST", f"{name} 必须是 2 到 500 的整数。")
        if fast >= slow:
            raise ExecutionError("BAD_REQUEST", "快线周期必须小于慢线周期。")
        rule.update({"fast": int(fast), "slow": int(slow)})
    else:
        lookback = payload.get("lookback", 20)
        if isinstance(lookback, bool) or not isinstance(lookback, (int, float)) or int(lookback) != lookback or not 2 <= lookback <= 500:
            raise ExecutionError("BAD_REQUEST", "lookback 必须是 2 到 500 的整数。")
        rule["lookback"] = int(lookback)
    return rule


def required_points(rule: dict) -> int:
    return int(rule["slow"]) + 1 if rule["type"] == "ma_cross" else int(rule["lookback"]) + 1


def evaluate_rule(rule: dict, closes: list[float]) -> dict | None:
    """返回 {"target_long", "target_short", "reason"}；数据不足或无明确方向时返回 None。"""
    if len(closes) < required_points(rule):
        return None
    lots = int(rule["lots"])
    side = rule["side"]
    if rule["type"] == "ma_cross":
        fast = sum(closes[-rule["fast"]:]) / rule["fast"]
        slow = sum(closes[-rule["slow"]:]) / rule["slow"]
        if fast == slow:
            return None
        bullish = fast > slow
        reason = f"MA{rule['fast']} {fast:.2f} {'上方' if bullish else '下方'} MA{rule['slow']} {slow:.2f}，最新价 {closes[-1]:.2f}"
        return _targets(bullish, lots, side, reason)
    window = closes[-rule["lookback"] - 1:-1]
    last = closes[-1]
    if last > max(window):
        return _targets(True, lots, side, f"最新价 {last:.2f} 突破近 {rule['lookback']} 根最高价 {max(window):.2f}")
    if last < min(window):
        return _targets(False, lots, side, f"最新价 {last:.2f} 跌破近 {rule['lookback']} 根最低价 {min(window):.2f}")
    return None


def _targets(bullish: bool, lots: int, side: str, reason: str) -> dict:
    if side == "long":
        return {"target_long": lots if bullish else 0, "target_short": 0, "reason": reason + ("，做多" if bullish else "，离场")}
    if side == "short":
        return {"target_long": 0, "target_short": lots if not bullish else 0, "reason": reason + ("，做空" if not bullish else "，离场")}
    return {"target_long": lots if bullish else 0, "target_short": 0 if bullish else lots,
            "reason": reason + ("，做多" if bullish else "，做空")}
