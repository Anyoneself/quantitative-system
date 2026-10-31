"""本地日线缓存：先读 SQLite 的 daily_bars，新鲜就直接用；缺失或过期才去公开行情源抓取并回写。

新鲜度规则：每个交易日 08:00（上海时间）之后，期望库里已有“前一交易日”的日线；08:00 之前只要求“前两个交易日”。
这样每天的后台刷新（见 data/daily_refresh.py）把库更新一次后，当天其余时间的分析、榜单、持仓建议都只读本地，
不再逐次实时抓取；手动“强制刷新”或库里没有该标的时才会联网。节假日取执行层登记的交易日历（没有则按周一至周五）。
"""
from __future__ import annotations

import os
import sqlite3
import threading
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from data.models import PriceVolumeBar
from storage.connection import connect_database
from storage.market_repository import list_daily_bars, upsert_daily_bars, upsert_instrument
from storage.models import DailyBarRecord, InstrumentRecord

SHANGHAI = ZoneInfo("Asia/Shanghai")
REFRESH_HOUR = int(os.getenv("DAILY_BARS_REFRESH_HOUR", "8"))
_LOCAL = threading.local()
_WRITE_LOCK = threading.Lock()


def last_meta() -> dict | None:
    """当前线程最近一次 get_bars 的来源信息（cache / live、数据截至日期），供接口回传给页面。"""
    return getattr(_LOCAL, "meta", None)


def _holidays() -> set[str]:
    try:
        from storage import execution_repository as repo
        connection = connect_database()
        try:
            record = repo.get_setting(connection, "holidays")
        finally:
            connection.close()
        return set((record or {}).get("value", {}).get("dates", []))
    except Exception:  # noqa: BLE001 - 没有日历就按周一至周五
        return set()


def _previous_trading_day(day: date, holidays: set[str]) -> date:
    cursor = day - timedelta(days=1)
    while cursor.weekday() >= 5 or cursor.isoformat() in holidays:
        cursor -= timedelta(days=1)
    return cursor


def expected_last_trading_day(now: datetime | None = None, holidays: set[str] | None = None) -> date:
    current = now or datetime.now(SHANGHAI)
    if current.tzinfo is None:
        current = current.replace(tzinfo=SHANGHAI)
    current = current.astimezone(SHANGHAI)
    holidays = _holidays() if holidays is None else holidays
    anchor = current.date() if current.hour >= REFRESH_HOUR else current.date() - timedelta(days=1)
    return _previous_trading_day(anchor, holidays)


def is_fresh(bars: list[PriceVolumeBar], now: datetime | None = None) -> bool:
    return bool(bars) and bars[-1].trade_date >= expected_last_trading_day(now)


def load_cached_bars(symbol: str, *, adjustment_type: str = "qfq", db_path=None) -> list[PriceVolumeBar]:
    connection = connect_database(db_path)
    try:
        records = list_daily_bars(connection, [symbol], adjustment_type=adjustment_type)
        name_row = connection.execute("SELECT name FROM instruments WHERE symbol = ?", (symbol,)).fetchone()
    finally:
        connection.close()
    name = name_row["name"] if name_row else symbol
    return [PriceVolumeBar(name=name, trade_date=date.fromisoformat(r.trade_date), open=r.open_price_cents / 100,
                           high=r.high_price_cents / 100, low=r.low_price_cents / 100, close=r.close_price_cents / 100,
                           volume=float(r.volume), amount=r.amount_cents / 100) for r in records]


def _market_of(symbol: str) -> str:
    if symbol.startswith("index:"):
        return "INDEX"
    if symbol.startswith(("sh", "SH")) or symbol[:1] in ("6", "9"):
        return "SH"
    if symbol.startswith(("sz", "SZ")) or symbol[:1] in ("0", "3"):
        return "SZ"
    return "OTHER"


def save_bars(symbol: str, bars: list[PriceVolumeBar], *, adjustment_type: str, source: str, db_path=None,
              instrument_type: str = "STOCK") -> int:
    if not bars:
        return 0
    records = []
    for bar in bars:
        cents = [round(value * 100) for value in (bar.open, bar.high, bar.low, bar.close)]
        if min(cents) <= 0:
            return 0  # 前复权后价格低于 0.01 的历史极端值无法按分存储，这类标的不缓存
        records.append(DailyBarRecord(
            symbol=symbol, trade_date=bar.trade_date.isoformat(), open_price_cents=cents[0], high_price_cents=max(cents),
            low_price_cents=min(cents), close_price_cents=cents[3], volume=int(bar.volume), amount_cents=max(0, round(bar.amount * 100)),
            adjustment_type=adjustment_type, source=source, fetched_at=datetime.now(SHANGHAI).isoformat(timespec="seconds")))
    with _WRITE_LOCK:
        connection = connect_database(db_path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            upsert_instrument(connection, InstrumentRecord(symbol=symbol, name=bars[-1].name or symbol,
                                                           market=_market_of(symbol), instrument_type=instrument_type))
            # 前复权序列会整体变化：先删旧序列再写入，避免复权因子变动后新旧混排
            connection.execute("DELETE FROM daily_bars WHERE symbol = ? AND adjustment_type = ?", (symbol, adjustment_type))
            upsert_daily_bars(connection, records)
            connection.commit()
        except sqlite3.Error:
            connection.rollback()
            raise
        finally:
            connection.close()
    return len(records)


def get_bars(symbol: str, fetcher, *, adjustment_type: str = "qfq", source: str = "public", refresh: bool = False,
             instrument_type: str = "STOCK", db_path=None) -> list[PriceVolumeBar]:
    """返回该标的的日线：缓存新鲜且未要求刷新时直接用本地；否则调用 fetcher 实时抓取并回写。"""
    cached: list[PriceVolumeBar] = []
    if not refresh:
        try:
            cached = load_cached_bars(symbol, adjustment_type=adjustment_type, db_path=db_path)
        except sqlite3.Error:
            cached = []
        if cached and is_fresh(cached):
            _LOCAL.meta = {"symbol": symbol, "source": "cache", "as_of": cached[-1].trade_date.isoformat(), "bars": len(cached)}
            return cached
    try:
        bars = fetcher()
    except Exception:
        if cached:  # 行情源不可用时退回过期缓存并标明
            _LOCAL.meta = {"symbol": symbol, "source": "stale-cache", "as_of": cached[-1].trade_date.isoformat(), "bars": len(cached)}
            return cached
        raise
    try:
        saved = save_bars(symbol, bars, adjustment_type=adjustment_type, source=source, db_path=db_path,
                          instrument_type=instrument_type)
    except sqlite3.Error:
        saved = 0
    _LOCAL.meta = {"symbol": symbol, "source": "live", "as_of": bars[-1].trade_date.isoformat() if bars else None,
                   "bars": len(bars), "cached": bool(saved)}
    return bars


def cached_symbols(*, adjustment_type: str = "qfq", recent_days: int = 30, db_path=None) -> list[str]:
    """最近 recent_days 天内被使用过（抓取回写过）的标的，供每日刷新。"""
    since = (datetime.now(SHANGHAI) - timedelta(days=recent_days)).isoformat(timespec="seconds")
    connection = connect_database(db_path)
    try:
        rows = connection.execute(
            "SELECT symbol, MAX(fetched_at) AS fetched FROM daily_bars WHERE adjustment_type = ? GROUP BY symbol HAVING fetched >= ? ORDER BY symbol",
            (adjustment_type, since)).fetchall()
    finally:
        connection.close()
    return [row["symbol"] for row in rows]


def cache_status(db_path=None) -> dict:
    connection = connect_database(db_path)
    try:
        row = connection.execute(
            "SELECT COUNT(DISTINCT symbol) AS symbols, COUNT(*) AS bars, MAX(trade_date) AS last, MAX(fetched_at) AS fetched FROM daily_bars WHERE adjustment_type = 'qfq'"
        ).fetchone()
    finally:
        connection.close()
    expected = expected_last_trading_day()
    return {"symbols": int(row["symbols"] or 0), "bars": int(row["bars"] or 0), "last_trade_date": row["last"],
            "last_fetched_at": row["fetched"], "expected_last_trading_day": expected.isoformat(),
            "fresh": bool(row["last"] and row["last"] >= expected.isoformat())}
