"""市场判断（快照驱动）：板块资金流向、板块强弱、明日资金倾向（启发式评分）、推荐买入与持仓卖出建议。

只用本地已有数据：日线缓存（不触发实时抓取）、资金流缓存（东方财富，带期限缓存）、榜单归档、行业分类缓存、
同花顺快照与持仓卖出建议。板块部分按日归档到 data/app/market_view/<date>.json，持仓部分每次按当前快照重算。
“明日倾向”是对近期资金与价格动量的排序评分，不是预测保证；所有结论只用于解释与辅助决策，不产生订单。
"""
from __future__ import annotations

import json
import os
import statistics
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from analysis.regime import cached_market_regime, regime_payload
from analysis.scan_archive import DAILY_POOLS, has_archive, load_latest_archive, shanghai_today
from data.bar_cache import load_cached_bars
from data.industry import INDUSTRIES
from data.source import fetch_fund_flow_bars

SHANGHAI = ZoneInfo("Asia/Shanghai")
MAX_SYMBOLS = int(os.getenv("MARKET_VIEW_MAX_SYMBOLS", "60"))
SELL_ORDER = {"STOP_LOSS": 0, "TAKE_PROFIT": 1, "REDUCE": 2, "WATCH": 3, "HOLD": 4}
SELL_LABELS = {"STOP_LOSS": "止损", "TAKE_PROFIT": "止盈", "REDUCE": "减仓", "WATCH": "警惕", "HOLD": "持有", "NO_POSITION": "参考"}


def archive_dir() -> Path:
    return Path(os.getenv("MARKET_VIEW_DIR") or "data/app/market_view")


def _universe(server, scanner) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    try:
        from api.recommendations import build_buy_recommendations
        rec = build_buy_recommendations(scanner)
        for item in rec["recommendations"] + rec["watch"]:
            found.append((item["symbol"], item.get("name") or item["symbol"]))
    except Exception:  # noqa: BLE001
        pass
    for pool in DAILY_POOLS:
        archive = load_latest_archive(pool)
        for item in (archive or {}).get("top_results", []):
            if item.get("symbol"):
                found.append((str(item["symbol"]), item.get("name") or str(item["symbol"])))
    bridge = getattr(server, "desktop_bridge", None)
    snapshot = getattr(bridge, "snapshot", None) if bridge else None
    for item in (snapshot or {}).get("positions", []) or []:
        if item.get("symbol"):
            found.append((str(item["symbol"]), item.get("name") or str(item["symbol"])))
    watchlist = getattr(bridge, "watchlist", None) if bridge else None
    for item in (watchlist or {}).get("items", []) or []:
        if isinstance(item, dict) and item.get("symbol"):
            found.append((str(item["symbol"]), item.get("name") or str(item["symbol"])))
    pool_file = Path(os.getenv("STOCK_POOL_FILE") or "config/stock_pool.txt")
    if pool_file.exists():
        for line in pool_file.read_text(encoding="utf-8").splitlines():
            code = line.strip().split("#", 1)[0].strip()
            if code:
                found.append((code, code))
    ordered: dict[str, str] = {}
    for symbol, name in found:
        if symbol not in ordered or ordered[symbol] == symbol:
            ordered[symbol] = name
    return list(ordered.items())[:MAX_SYMBOLS]


def _zscores(values: list[float]) -> list[float]:
    if len(values) < 2:
        return [0.0 for _ in values]
    mean = statistics.fmean(values)
    spread = statistics.pstdev(values) or 1.0
    return [(value - mean) / spread for value in values]


def _symbol_metrics(symbol: str) -> dict:
    metrics = {"symbol": symbol, "inflow_today": None, "inflow_5d": None, "inflow_20d": None, "positive_days_5": None,
               "ret_5d": None, "ret_20d": None, "last_close": None, "as_of": None}
    try:
        flows = fetch_fund_flow_bars(symbol, 20)
    except Exception:  # noqa: BLE001 - 资金流不可用不影响其它指标
        flows = []
    if flows:
        flows = sorted(flows, key=lambda bar: bar.trade_date)
        metrics["inflow_today"] = flows[-1].main_net_inflow
        metrics["inflow_5d"] = sum(bar.main_net_inflow for bar in flows[-5:])
        metrics["inflow_20d"] = sum(bar.main_net_inflow for bar in flows)
        metrics["positive_days_5"] = sum(1 for bar in flows[-5:] if bar.main_net_inflow > 0)
        metrics["as_of"] = flows[-1].trade_date.isoformat()
    try:
        bars = load_cached_bars(symbol)
    except Exception:  # noqa: BLE001
        bars = []
    if len(bars) >= 21:
        closes = [bar.close for bar in bars]
        metrics["ret_5d"] = closes[-1] / closes[-6] - 1
        metrics["ret_20d"] = closes[-1] / closes[-21] - 1
        metrics["last_close"] = closes[-1]
        metrics["as_of"] = metrics["as_of"] or bars[-1].trade_date.isoformat()
    return metrics


def _sector_table(universe: list[tuple[str, str]], scan_actions: dict[str, str]) -> list[dict]:
    groups: dict[str, dict] = {}
    for symbol, name in universe:
        industry = INDUSTRIES.lookup(symbol).get("industry") or "未分类"
        metrics = _symbol_metrics(symbol)
        group = groups.setdefault(industry, {"industry": industry, "symbols": [], "members": []})
        group["symbols"].append(symbol)
        group["members"].append({"symbol": symbol, "name": name, "action": scan_actions.get(symbol), **metrics})
    sectors = []
    for group in groups.values():
        members = group["members"]
        flows = [m for m in members if m["inflow_5d"] is not None]
        prices = [m for m in members if m["ret_5d"] is not None]
        sectors.append({
            "industry": group["industry"], "count": len(members),
            "inflow_today": sum(m["inflow_today"] for m in flows) if flows else None,
            "inflow_5d": sum(m["inflow_5d"] for m in flows) if flows else None,
            "inflow_20d": sum(m["inflow_20d"] for m in flows) if flows else None,
            "persistence": (statistics.fmean(m["positive_days_5"] for m in flows) / 5) if flows else None,
            "ret_5d": statistics.fmean(m["ret_5d"] for m in prices) if prices else None,
            "ret_20d": statistics.fmean(m["ret_20d"] for m in prices) if prices else None,
            "buy_count": sum(1 for m in members if m["action"] == "BUY"),
            "members": sorted(members, key=lambda m: -(m["inflow_5d"] or 0))[:6],
        })
    scored = [s for s in sectors if s["inflow_5d"] is not None or s["ret_5d"] is not None]
    z_in5 = _zscores([s["inflow_5d"] or 0.0 for s in scored])
    z_in1 = _zscores([s["inflow_today"] or 0.0 for s in scored])
    z_ret = _zscores([s["ret_5d"] or 0.0 for s in scored])
    for index, sector in enumerate(scored):
        persistence = sector["persistence"] if sector["persistence"] is not None else 0.5
        score = 0.35 * z_in5[index] + 0.25 * z_in1[index] + 0.2 * z_ret[index] + 0.2 * ((persistence - 0.5) * 4)
        sector["tendency_score"] = round(score, 3)
    ranked = sorted(scored, key=lambda s: -s.get("tendency_score", 0))
    for rank, sector in enumerate(ranked, start=1):
        sector["rank"] = rank
        third = max(1, round(len(ranked) / 3))
        sector["tendency"] = "高" if rank <= third else ("低" if rank > len(ranked) - third else "中")
        reasons = []
        if sector["inflow_5d"] is not None:
            reasons.append(f"近 5 日主力净{'流入' if sector['inflow_5d'] >= 0 else '流出'} {abs(sector['inflow_5d']) / 1e8:.2f} 亿")
        if sector["inflow_today"] is not None:
            reasons.append(f"最新一日净{'流入' if sector['inflow_today'] >= 0 else '流出'} {abs(sector['inflow_today']) / 1e8:.2f} 亿")
        if sector["persistence"] is not None:
            reasons.append(f"流入持续度 {sector['persistence'] * 100:.0f}%")
        if sector["ret_5d"] is not None:
            reasons.append(f"5 日均涨幅 {sector['ret_5d'] * 100:+.1f}%")
        sector["reason"] = "；".join(reasons) or "样本不足"
    for sector in sectors:
        if "rank" not in sector:
            sector.update(rank=None, tendency="--", tendency_score=None, reason="缺少资金流与日线缓存，无法评分")
    return ranked + [s for s in sectors if s.get("rank") is None]


def _buy_recommendations(scanner, sectors: list[dict]) -> list[dict]:
    try:
        from api.recommendations import build_buy_recommendations
        rec = build_buy_recommendations(scanner)
    except Exception:  # noqa: BLE001
        return []
    by_industry = {s["industry"]: s for s in sectors}
    items = []
    for item in rec["recommendations"] or rec["watch"]:
        industry = INDUSTRIES.lookup(item["symbol"]).get("industry") or item.get("industry") or "未分类"
        sector = by_industry.get(industry)
        entry = dict(item)
        entry["industry"] = industry
        entry["sector_rank"] = sector["rank"] if sector else None
        entry["sector_tendency"] = sector["tendency"] if sector else "--"
        entry["sector_reason"] = sector["reason"] if sector else "该板块不在样本内"
        entry["kind"] = "BUY" if item["action"] == "BUY" else "WATCH"
        items.append(entry)
    tendency_rank = {"高": 0, "中": 1, "低": 2, "--": 3}
    items.sort(key=lambda e: (0 if e["kind"] == "BUY" else 1, tendency_rank.get(e["sector_tendency"], 3), -(e.get("score") or 0)))
    return items[:8]


def _sell_suggestions(server, sectors: list[dict]) -> dict:
    bridge = getattr(server, "desktop_bridge", None)
    snapshot = getattr(bridge, "snapshot", None) if bridge else None
    advice = getattr(bridge, "holding_advice", None) if bridge else None
    if not snapshot or not snapshot.get("positions"):
        return {"available": False, "note": "尚未同步同花顺持仓；在系统设置同步后，这里会按持仓给出卖出建议。", "items": []}
    by_industry = {s["industry"]: s for s in sectors}
    names = {p["symbol"]: p.get("name") or p["symbol"] for p in snapshot["positions"]}
    items = []
    for item in (advice or {}).get("items", []):
        industry = INDUSTRIES.lookup(item["symbol"]).get("industry") or "未分类"
        sector = by_industry.get(industry)
        weak = bool(sector and sector.get("tendency") == "低")
        action = item.get("action", "HOLD")
        priority = SELL_ORDER.get(action, 5) - (1 if weak and action in ("HOLD", "WATCH") else 0)
        items.append({
            "symbol": item["symbol"], "name": names.get(item["symbol"], item["symbol"]), "action": action,
            "action_label": SELL_LABELS.get(action, action), "holding_return": item.get("holding_return"),
            "available_quantity": item.get("available_quantity"), "reason": item.get("reason", ""),
            "decision": item.get("decision", ""), "industry": industry,
            "sector_tendency": sector["tendency"] if sector else "--",
            "sector_note": (f"所属板块「{industry}」明日倾向低，资金趋于流出" if weak
                            else (f"所属板块「{industry}」倾向{sector['tendency']}" if sector else "板块不在样本内")),
            "suggest_sell": action in ("STOP_LOSS", "TAKE_PROFIT", "REDUCE") or (weak and action == "WATCH"),
            "priority": priority,
        })
    items.sort(key=lambda e: (e["priority"], -(abs(e["holding_return"] or 0))))
    note = ("持仓建议来自同花顺快照与完整日线的卖出规则，再叠加板块资金倾向；不是交易指令，可卖数量以客户端为准。"
            if items else "持仓卖出建议尚未计算完成，请稍后刷新。")
    return {"available": True, "note": note, "items": items, "snapshot_captured_at": snapshot.get("captured_at")}


def _scan_actions() -> tuple[dict[str, str], list[str]]:
    actions: dict[str, str] = {}
    dates: list[str] = []
    for pool in DAILY_POOLS:
        archive = load_latest_archive(pool)
        if not archive:
            continue
        dates.append(str(archive.get("archived_date") or ""))
        for item in archive.get("top_results", []):
            if item.get("symbol"):
                actions[str(item["symbol"])] = item.get("action")
    return actions, dates


def build_market_view(server=None, scanner=None, *, refresh: bool = False) -> dict:
    today = shanghai_today()
    path = archive_dir() / f"{today.isoformat()}.json"
    archived = None
    if not refresh and path.exists():
        try:
            archived = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            archived = None
    scan_actions, scan_dates = _scan_actions()
    if archived is not None and sorted(archived.get("scan_dates", [])) != sorted(scan_dates):
        archived = None  # 当日榜单已更新，重算板块视图
    if archived is None:
        universe = _universe(server, scanner)
        sectors = _sector_table(universe, scan_actions)
        inflow = [s for s in sectors if s.get("inflow_5d") is not None]
        top_in = sorted(inflow, key=lambda s: -s["inflow_5d"])[:3]
        top_out = sorted(inflow, key=lambda s: s["inflow_5d"])[:2]
        top_tendency = [s for s in sectors if s.get("tendency") == "高"][:3]
        summary = ("资金近 5 日主要流向：" + "、".join(s["industry"] for s in top_in) if top_in else "样本内暂无可用资金流数据")
        if top_out and any(s["inflow_5d"] < 0 for s in top_out):
            summary += "；流出：" + "、".join(s["industry"] for s in top_out if s["inflow_5d"] < 0)
        if top_tendency:
            summary += "。明日资金倾向较高：" + "、".join(s["industry"] for s in top_tendency)
        archived = {
            "date": today.isoformat(), "built_at": datetime.now(SHANGHAI).isoformat(timespec="seconds"),
            "universe_size": len(universe), "scan_dates": scan_dates, "sectors": sectors, "summary": summary,
            "buy": _buy_recommendations(scanner, sectors),
            "method": ("板块按行业分类聚合样本股（榜单候选、推荐、持仓、自选、股票池，≤%d 只）的主力资金净流入与缓存日线涨幅；"
                       "明日倾向 = 0.35×5 日净流入 z 分 + 0.25×最新一日净流入 z 分 + 0.2×5 日涨幅 z 分 + 0.2×流入持续度，按排名分高/中/低。"
                       "这是对近期动量的排序，不是预测保证。" % MAX_SYMBOLS),
        }
        try:
            archive_dir().mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(archived, ensure_ascii=False, indent=1), encoding="utf-8")
            os.replace(tmp, path)
        except OSError:
            pass
    sectors = archived["sectors"]
    return {
        "ok": True, **archived, "from_archive": not refresh,
        "regime": regime_payload(cached_market_regime()),
        "sell": _sell_suggestions(server, sectors),
        "scan_available": any(has_archive(pool, today) for pool in DAILY_POOLS),
    }


def list_market_view_dates(limit: int = 30) -> list[str]:
    root = archive_dir()
    if not root.exists():
        return []
    return sorted((p.stem for p in root.glob("????-??-??.json")), reverse=True)[:limit]
