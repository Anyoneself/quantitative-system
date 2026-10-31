"""常见期货合约规格：合约乘数与保证金率。用于模拟执行器估算保证金与盈亏。

数值为常见近似值，交易所与券商实际参数会调整；真实通道（CTP/tqsdk）以柜台返回为准。
按合约代码的品种字母前缀匹配，匹配不到时回退默认（乘数 10、保证金率 10%）。
"""
from __future__ import annotations

import re

# 品种前缀 -> (合约乘数, 近似保证金率)
PRODUCT_SPECS: dict[str, tuple[float, float]] = {
    "IF": (300.0, 0.12), "IC": (200.0, 0.12), "IH": (300.0, 0.12), "IM": (200.0, 0.12),
    "TF": (10000.0, 0.012), "T": (10000.0, 0.02), "TS": (20000.0, 0.005),
    "rb": (10.0, 0.10), "hc": (10.0, 0.10), "i": (100.0, 0.13), "j": (100.0, 0.15),
    "jm": (60.0, 0.15), "cu": (5.0, 0.10), "al": (5.0, 0.10), "zn": (5.0, 0.10),
    "ni": (1.0, 0.12), "au": (1000.0, 0.09), "ag": (15.0, 0.11), "ru": (10.0, 0.11),
    "MA": (10.0, 0.10), "TA": (5.0, 0.08), "FG": (20.0, 0.10), "SA": (20.0, 0.10),
    "m": (10.0, 0.10), "y": (10.0, 0.10), "p": (10.0, 0.10), "c": (10.0, 0.08),
    "cs": (10.0, 0.09), "a": (10.0, 0.10), "SR": (10.0, 0.08), "CF": (5.0, 0.09),
    "OI": (10.0, 0.10), "RM": (10.0, 0.10), "sc": (1000.0, 0.15), "eb": (5.0, 0.12),
    "pp": (5.0, 0.10), "l": (5.0, 0.10), "v": (5.0, 0.10), "sp": (10.0, 0.10),
}
DEFAULT_SPEC = {"multiplier": 10.0, "margin_rate": 0.10}


def _product(symbol: str) -> str:
    # 合约代码形如 rb2601 / IF2512 / SHFE.rb2601（tqsdk 全称）；去掉交易所前缀后取开头的字母部分作为品种。
    bare = (symbol or "").split(".", 1)[-1]
    match = re.match(r"[A-Za-z]+", bare)
    return match.group(0) if match else ""


def contract_spec(symbol: str) -> dict:
    product = _product(symbol)
    if product in PRODUCT_SPECS:
        multiplier, margin_rate = PRODUCT_SPECS[product]
        return {"multiplier": multiplier, "margin_rate": margin_rate, "product": product}
    # 郑商所部分品种为两位大写，已覆盖；其余回退默认。
    return {**DEFAULT_SPEC, "product": product}
