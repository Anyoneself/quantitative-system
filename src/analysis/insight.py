from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from math import sqrt

from analysis.advisor import Advice
from analysis.evaluation import _wilson_interval
from analysis.regime import MarketRegime
from data.models import PriceVolumeBar

RISK_PER_TRADE = 0.01          # 单笔交易承担的总资金风险
SINGLE_NAME_CAP = 0.25         # 单票仓位硬上限
ATR_PERIOD = 14
ATR_STOP_MULTIPLE = 2.0


@dataclass(frozen=True)
class Confidence:
    score: int
    label: str
    sample_adequacy: int
    decisiveness: int
    agreement: int
    interval_low: float | None
    interval_high: float | None
    notes: list[str]


@dataclass(frozen=True)
class KeyLevels:
    close: float
    atr14: float
    atr_pct: float
    support: float
    support_source: str
    resistance: float
    resistance_source: str
    stop_price: float
    stop_pct: float
    stop_source: str
    target_price: float
    reward_risk: float | None


@dataclass(frozen=True)
class PositionPlan:
    action: str
    entry_style: str
    entry_note: str
    position_pct: float
    position_basis: str
    exposure_cap: float
    invalidation: str


@dataclass(frozen=True)
class RelativeStrength:
    benchmark: str
    stock_return_5d: float
    benchmark_return_5d: float
    stock_return_20d: float
    benchmark_return_20d: float
    excess_5d: float
    excess_20d: float
    label: str


@dataclass(frozen=True)
class Insight:
    confidence: Confidence
    key_levels: KeyLevels | None
    plan: PositionPlan | None
    relative_strength: RelativeStrength | None
    drivers: list[str]
    headline: str


def enrich_advice(advice: Advice, bars: list[PriceVolumeBar], regime: MarketRegime | None = None) -> Advice:
    """在不改变评分的前提下补充置信度、关键价位、仓位计划与相对强弱。"""
    indicators = advice.indicators
    if indicators is None:
        return advice
    confidence = _confidence(advice)
    levels = _key_levels(advice, bars)
    plan = _position_plan(advice, levels, regime) if levels else None
    relative = _relative_strength(advice, regime)
    drivers = _drivers(advice)
    insight = Insight(confidence, levels, plan, relative, drivers, _headline(advice, confidence, plan, relative))
    return replace(advice, insight=asdict(insight))


def _confidence(advice: Advice) -> Confidence:
    prediction = advice.ml_prediction
    notes: list[str] = []
    if prediction is None:
        return Confidence(10, "低", 0, 0, 0, None, None, ["没有可用的模型结果，置信度按最低处理。"])
    sample_adequacy = round(min(prediction.sample_count / 200, 1.0) * 40)
    decisiveness = round(min(abs(prediction.buy_probability - 0.5) * 2 / 0.4, 1.0) * 35)
    positive = [item for item in advice.contributions if item["points"] > 0 and item["key"] != "model"]
    negative = [item for item in advice.contributions if item["points"] < 0]
    total = len(positive) + len(negative)
    bullish = prediction.buy_probability >= 0.5
    agree = len(positive) if bullish else len(negative)
    agreement = round((agree / total if total else 0.5) * 25)
    low = high = None
    if prediction.neighbor_count > 0:
        low, high = _wilson_interval(prediction.positive_count, prediction.neighbor_count)
        # 相似样本区间越宽，概率点估计越不可靠，按区间宽度折减“判别力”。
        decisiveness = round(decisiveness * (1 - min((high - low), 0.6)))
        notes.append(
            f"最近邻 {prediction.neighbor_count} 个样本中 {prediction.positive_count} 个达标，"
            f"95% 区间 {low * 100:.0f}%–{high * 100:.0f}%。"
        )
        if high - low > 0.4:
            notes.append("相似样本太少，区间很宽，概率点估计不应直接当作胜率。")
    notes.append(f"训练样本 {prediction.sample_count} 个（{'充足' if prediction.sample_count >= 200 else '偏少'}）。")
    if total:
        notes.append(f"{total} 项计分信号中 {agree} 项与模型方向一致。")
    score = sample_adequacy + decisiveness + agreement
    label = "高" if score >= 70 else "中" if score >= 45 else "低"
    return Confidence(score, label, sample_adequacy, decisiveness, agreement, low, high, notes)


def _key_levels(advice: Advice, bars: list[PriceVolumeBar]) -> KeyLevels | None:
    indicators = advice.indicators
    if indicators is None or len(bars) < ATR_PERIOD + 1:
        return None
    close = indicators.close
    atr = _atr(bars[-(ATR_PERIOD + 1):])
    atr_pct = atr / close if close else 0.0

    candidates = [(indicators.low_20d_prev, "前 20 日低点")]
    if indicators.ma20 < close:
        candidates.append((indicators.ma20, "20 日均线"))
    if 0 < indicators.ma250 < close:
        candidates.append((indicators.ma250, "年线"))
    support, support_source = max(candidates, key=lambda item: item[0])

    resist = [(indicators.high_20d_prev, "前 20 日高点")]
    if indicators.ma250 > close:
        resist.append((indicators.ma250, "年线"))
    if indicators.ma20 > close:
        resist.append((indicators.ma20, "20 日均线"))
    above = [item for item in resist if item[0] > close]
    resistance, resistance_source = (min(above, key=lambda item: item[0]) if above
                                      else (close + 2 * atr, "收盘价加 2 倍 ATR"))

    atr_stop = close - ATR_STOP_MULTIPLE * atr
    structure_stop = support * 0.99
    if structure_stop >= close:
        stop_price, stop_source = atr_stop, "2 倍 ATR"
    elif structure_stop >= atr_stop:
        stop_price, stop_source = structure_stop, f"{support_source}下方 1%"
    else:
        stop_price, stop_source = atr_stop, "2 倍 ATR"
    stop_price = max(stop_price, 0.01)
    stop_pct = (close - stop_price) / close if close else 0.0
    risk = close - stop_price
    reward = resistance - close
    reward_risk = round(reward / risk, 2) if risk > 0 and reward > 0 else None
    return KeyLevels(close, atr, atr_pct, support, support_source, resistance, resistance_source,
                     stop_price, stop_pct, stop_source, resistance, reward_risk)


def _position_plan(advice: Advice, levels: KeyLevels, regime: MarketRegime | None) -> PositionPlan:
    patterns = advice.patterns
    exposure_cap = regime.exposure_cap if regime else 0.7
    if advice.action in {"AVOID", "NO_DATA"} or levels.stop_pct <= 0:
        return PositionPlan(advice.action, "暂不建仓", "买入证据不足或止损距离无效，当前不给出建仓比例。",
                            0.0, "无", exposure_cap, "等待评分重新达到观察门槛。")
    raw = RISK_PER_TRADE / levels.stop_pct
    position = min(raw, SINGLE_NAME_CAP) * exposure_cap
    if advice.action == "WATCH":
        position *= 0.5
    elif advice.action == "HOLD":
        position *= 0.25
    position = round(position, 4)
    if patterns and (patterns.breakout_with_volume or patterns.yearline_breakout_with_volume):
        style, note = "突破跟进", f"放量突破后按收盘价附近分批买入，跌回 {levels.support:.2f}（{levels.support_source}）视为假突破。"
    elif patterns and (patterns.pullback_low_volume or patterns.yearline_pullback_low_volume):
        style, note = "回踩承接", f"在 {levels.support:.2f}（{levels.support_source}）附近缩量企稳时分批买入。"
    elif patterns and patterns.low_position_rebound:
        style, note = "反弹试探", "止跌信号后只用试探仓位，放量站回 5 日线再考虑加仓。"
    else:
        style, note = "分批观察", f"不追高，等待回落到 {levels.support:.2f} 至收盘之间再决定。"
    basis = (f"单笔风险 {RISK_PER_TRADE * 100:.0f}% ÷ 止损距离 {levels.stop_pct * 100:.1f}% = {min(raw, SINGLE_NAME_CAP) * 100:.1f}%"
             f"，乘市场环境上限 {exposure_cap * 100:.0f}%"
             + ("，观察级再减半" if advice.action == "WATCH" else "，中性级取四分之一" if advice.action == "HOLD" else ""))
    invalidation = f"收盘跌破 {levels.stop_price:.2f}（{levels.stop_source}）即视为计划失效，不再补仓。"
    return PositionPlan(advice.action, style, note, position, basis, exposure_cap, invalidation)


def _relative_strength(advice: Advice, regime: MarketRegime | None) -> RelativeStrength | None:
    indicators = advice.indicators
    if regime is None or indicators is None:
        return None
    excess_5d = indicators.return_5d - regime.return_5d
    excess_20d = indicators.return_20d - regime.return_20d
    if excess_20d > 0.05 and excess_5d >= 0:
        label = "明显强于大盘"
    elif excess_20d > 0:
        label = "略强于大盘"
    elif excess_20d > -0.05:
        label = "略弱于大盘"
    else:
        label = "明显弱于大盘"
    return RelativeStrength(regime.name, indicators.return_5d, regime.return_5d, indicators.return_20d,
                            regime.return_20d, excess_5d, excess_20d, label)


def _drivers(advice: Advice) -> list[str]:
    scored = [item for item in advice.contributions if item["key"] != "model" and item["points"]]
    scored.sort(key=lambda item: abs(item["points"]), reverse=True)
    return [f"{item['label']} {item['points']:+d}" for item in scored[:3]]


def _headline(advice: Advice, confidence: Confidence, plan: PositionPlan | None, relative: RelativeStrength | None) -> str:
    parts = [f"置信度{confidence.label}"]
    if relative:
        parts.append(relative.label)
    if plan and plan.position_pct > 0:
        parts.append(f"建议仓位 ≤{plan.position_pct * 100:.1f}%")
    elif plan:
        parts.append("暂不建仓")
    return " · ".join(parts)


def _atr(bars: list[PriceVolumeBar]) -> float:
    ranges = []
    for previous, current in zip(bars, bars[1:]):
        ranges.append(max(current.high - current.low,
                          abs(current.high - previous.close),
                          abs(current.low - previous.close)))
    return sum(ranges) / len(ranges) if ranges else 0.0


def _std(values: list[float]) -> float:
    if len(values) < 2:
        return 0.0
    mean = sum(values) / len(values)
    return sqrt(sum((value - mean) ** 2 for value in values) / (len(values) - 1))
