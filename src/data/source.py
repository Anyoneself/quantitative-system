from __future__ import annotations

from data.bar_cache import get_bars
from data.fund_flow import fetch_public_fund_flow_bars
from data.models import FundFlowBar, PriceVolumeBar
from data.public_sources import fetch_public_stock_bars, iter_public_a_stock_symbols
from data.quality import validate_price_bars


def fetch_bars(symbol: str, name: str | None = None, *, refresh: bool = False) -> list[PriceVolumeBar]:
    """分析用前复权日线：先读本地 SQLite 缓存（见 data/bar_cache.py），缺失/过期或 refresh=True 才实时抓取并回写。"""
    return get_bars(symbol, lambda: validate_price_bars(fetch_public_stock_bars(symbol, name)),
                    adjustment_type="qfq", source="public_qfq", refresh=refresh)


def fetch_unadjusted_bars(
    symbol: str,
    name: str | None = None,
    *,
    refresh: bool = False,
) -> list[PriceVolumeBar]:
    return get_bars(symbol, lambda: validate_price_bars(fetch_public_stock_bars(symbol, name, adjustment_type="none")),
                    adjustment_type="none", source="public_none", refresh=refresh)


def fetch_fund_flow_bars(symbol: str, limit: int = 20) -> list[FundFlowBar]:
    return fetch_public_fund_flow_bars(symbol, limit)


def iter_a_stock_symbols():
    yield from iter_public_a_stock_symbols()
