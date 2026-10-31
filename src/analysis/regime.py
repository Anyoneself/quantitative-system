from __future__ import annotations

import threading
import time
from dataclasses import asdict, dataclass
from math import sqrt

from data.errors import DataRefreshError
from data.public_sources import _exclude_incomplete_current_bar, _fetch_sina_stock_bars
from data.quality import validate_price_bars

BENCHMARK_SYMBOL = "000300"
BENCHMARK_NAME = "沪深300"
CACHE_SECONDS = 15 * 60
HISTORY_DAYS = 320


@dataclass(frozen=True)
class MarketRegime:
    """市场环境判断：只依据公开指数收盘日线，不含任何合成或预测数据。"""

    symbol: str
    name: str
    as_of: str
    close: float
    ma20: float
    ma60: float
    ma250: float
    return_1d: float
    return_5d: float
    return_20d: float
    return_60d: float
    volatility_20d: float
    drawdown_60d: float
    trend: str
    ma20_rising: bool
    volatility_level: str
    code: str
    label: str
    exposure_cap: float
    score_adjustment: int
    summary: str
    guidance: list[str]
    sparkline_dates: list[str]
    sparkline_closes: list[float]
    fetched_at: str

    def to_dict(self) -> dict:
        return asdict(self)


_LOCK = threading.Lock()
_CACHE: dict = {"regime": None, "error": "", "loaded_at": 0.0}


def analyze_market_regime(bars, *, symbol: str = BENCHMARK_SYMBOL, name: str = BENCHMARK_NAME,
                          fetched_at: str = "") -> MarketRegime:
    if len(bars) < 61:
        raise DataRefreshError("指数日线不足 61 个交易日，无法判断市场环境。")
    closes = [bar.close for bar in bars]
    close = closes[-1]
    ma20 = _average(closes[-20:])
    ma60 = _average(closes[-60:])
    ma250 = _average(closes[-250:]) if len(closes) >= 250 else 0.0
    ma20_prev = _average(closes[-25:-5])
    daily_returns = [_return_rate(closes[i], closes[i - 1]) for i in range(len(closes) - 20, len(closes))]
    volatility_20d = _std(daily_returns) * sqrt(252)
    drawdown_60d = _return_rate(close, max(closes[-60:]))

    above_ma20 = close > ma20
    above_ma60 = close > ma60
    ma20_rising = ma20 > ma20_prev
    trend_votes = int(above_ma20) + int(above_ma60) + int(ma20_rising) + int(ma250 > 0 and close > ma250)
    if above_ma20 and above_ma60 and ma20_rising:
        trend = "上行"
    elif not above_ma20 and not above_ma60:
        trend = "下行"
    else:
        trend = "震荡"

    if volatility_20d >= 0.28:
        volatility_level = "高"
    elif volatility_20d <= 0.14:
        volatility_level = "低"
    else:
        volatility_level = "中"

    if trend == "上行" and volatility_level != "高":
        code, label, exposure_cap, score_adjustment = "RISK_ON", "顺势做多", 1.0, 3
    elif trend == "下行":
        code, label, exposure_cap, score_adjustment = "RISK_OFF", "防守观望", 0.35, -6
    elif volatility_level == "高":
        code, label, exposure_cap, score_adjustment = "HIGH_VOL", "高波动谨慎", 0.5, -3
    else:
        code, label, exposure_cap, score_adjustment = "NEUTRAL", "震荡试探", 0.7, 0

    summary = (
        f"{name} 收盘 {close:.2f}，{'高于' if above_ma20 else '低于'} 20 日线 {ma20:.2f}，"
        f"{'高于' if above_ma60 else '低于'} 60 日线 {ma60:.2f}；近 20 日 {_pct(_return_rate(close, closes[-21]))}，"
        f"年化波动 {volatility_20d * 100:.2f}%（{volatility_level}），距 60 日高点 {_pct(drawdown_60d)}。"
        f"判定为{trend}市、{label}。"
    )
    guidance = _guidance(code, trend, volatility_level, exposure_cap, trend_votes)
    tail = bars[-60:]
    return MarketRegime(
        symbol=symbol,
        name=name,
        as_of=bars[-1].trade_date.isoformat(),
        close=close,
        ma20=ma20,
        ma60=ma60,
        ma250=ma250,
        return_1d=_return_rate(close, closes[-2]),
        return_5d=_return_rate(close, closes[-6]),
        return_20d=_return_rate(close, closes[-21]),
        return_60d=_return_rate(close, closes[-61]),
        volatility_20d=volatility_20d,
        drawdown_60d=drawdown_60d,
        trend=trend,
        ma20_rising=ma20_rising,
        volatility_level=volatility_level,
        code=code,
        label=label,
        exposure_cap=exposure_cap,
        score_adjustment=score_adjustment,
        summary=summary,
        guidance=guidance,
        sparkline_dates=[bar.trade_date.isoformat() for bar in tail],
        sparkline_closes=[bar.close for bar in tail],
        fetched_at=fetched_at,
    )


def load_market_regime(*, force: bool = False) -> MarketRegime | None:
    """读取并缓存市场环境；失败时返回 None 并记录原因，不伪造数据。"""
    with _LOCK:
        fresh = time.time() - _CACHE["loaded_at"] < CACHE_SECONDS
        if not force and fresh and (_CACHE["regime"] is not None or _CACHE["error"]):
            return _CACHE["regime"]
    regime, error = None, ""
    try:
        from data.bar_cache import get_bars
        bars = get_bars(f"index:{BENCHMARK_SYMBOL}",
                        lambda: _exclude_incomplete_current_bar(_fetch_sina_stock_bars(BENCHMARK_SYMBOL, BENCHMARK_NAME, HISTORY_DAYS)),
                        adjustment_type="none", source="sina_index", refresh=force, instrument_type="INDEX")
        bars = validate_price_bars(bars, minimum_count=61)
        regime = analyze_market_regime(bars, fetched_at=time.strftime("%Y-%m-%d %H:%M:%S"))
    except DataRefreshError as exc:
        error = f"市场环境不可用：{exc}"
    except (ValueError, TypeError, OSError) as exc:
        error = f"市场环境计算失败：{exc}"
    with _LOCK:
        _CACHE.update(regime=regime, error=error, loaded_at=time.time())
    return regime


def cached_market_regime() -> MarketRegime | None:
    """仅返回已缓存的市场环境，不触发网络请求。"""
    with _LOCK:
        if time.time() - _CACHE["loaded_at"] >= CACHE_SECONDS:
            return None
        return _CACHE["regime"]


def market_regime_error() -> str:
    with _LOCK:
        return _CACHE["error"]


def regime_payload(regime: MarketRegime | None) -> dict:
    if regime is None:
        return {"available": False, "error": market_regime_error() or "市场环境尚未读取。"}
    return {"available": True, **regime.to_dict()}


def _guidance(code: str, trend: str, volatility_level: str, exposure_cap: float, votes: int) -> list[str]:
    lines = [f"建议总仓位上限 {exposure_cap * 100:.0f}%，单票仓位按止损距离和市场环境共同折算。"]
    if code == "RISK_ON":
        lines.append("指数站上 20/60 日线且 20 日线向上，可优先执行放量突破和缩量回踩类买入观察。")
    elif code == "RISK_OFF":
        lines.append("指数在 20 日与 60 日线下方，新买入评分统一下调；优先处理持仓风险，不逆势加仓。")
    elif code == "HIGH_VOL":
        lines.append("指数波动偏高，止损距离需放宽，仓位相应减半，避免被正常震荡扫出。")
    else:
        lines.append("指数处于均线之间震荡，适合小仓位试探，等待趋势方向确认后再加仓。")
    if votes >= 4:
        lines.append("四项趋势条件全部满足（20 日线、60 日线、年线、20 日线斜率）。")
    elif votes <= 1:
        lines.append("趋势条件大多不满足，历史相似环境下追涨成功率明显下降。")
    lines.append("环境判断只来自沪深300 收盘日线，不包含盘中数据、情绪指标或成交额广度。")
    return lines


def _average(values) -> float:
    return sum(values) / len(values) if values else 0.0


def _std(values) -> float:
    if len(values) < 2:
        return 0.0
    mean = _average(values)
    return sqrt(sum((value - mean) ** 2 for value in values) / (len(values) - 1))


def _return_rate(current: float, previous: float) -> float:
    return (current - previous) / previous if previous else 0.0


def _pct(value: float) -> str:
    return f"{value * 100:+.2f}%"
