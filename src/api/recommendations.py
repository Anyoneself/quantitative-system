"""买入推荐（简化下单）：把榜单里结论为“买入观察”的股票整理成可直接带入买卖表单的候选列表。

来源：当日（或最近一次）榜单归档 data/app/market_scans/<pool>/<date>.json 与内存中已完成的本轮扫描结果。
只读取已有结论，不重新计算；榜单结论不是交易指令，带入表单后仍由用户核对、客户端确认。
"""
from __future__ import annotations

from analysis.scan_archive import DAILY_POOLS, load_latest_archive

POOL_LABELS = {"gainers": "涨幅榜", "losers": "跌幅榜", "limit_up": "涨停池", "limit_down": "跌停池"}
MAX_ITEMS = 8


def build_buy_recommendations(scanner=None) -> dict:
    sources: list[tuple[str, dict]] = []
    seen_pools = set()
    if scanner is not None:
        try:
            snapshot = scanner.snapshot().to_dict() if hasattr(scanner.snapshot(), "to_dict") else None
        except Exception:  # noqa: BLE001 - 内存快照不可用时只用归档
            snapshot = None
        if snapshot and snapshot.get("top_results") and snapshot.get("status") == "finished":
            sources.append(("current", snapshot))
            seen_pools.add(snapshot.get("pool"))
    for pool in DAILY_POOLS:
        if pool in seen_pools:
            continue
        archive = load_latest_archive(pool)
        if archive and archive.get("top_results"):
            sources.append(("archive", archive))
    candidates: dict[str, dict] = {}
    for origin, snapshot in sources:
        pool = snapshot.get("pool") or ""
        as_of = snapshot.get("archived_date") or snapshot.get("last_finished_at") or ""
        for item in snapshot.get("top_results", []):
            symbol = str(item.get("symbol") or "")
            if not symbol:
                continue
            entry = {
                "symbol": symbol, "name": item.get("name") or symbol, "action": item.get("action"),
                "score": item.get("score"), "probability": item.get("probability"), "price": item.get("price"),
                "stop_price": item.get("stop_price"), "position_pct": item.get("position_pct"),
                "reward_risk": item.get("reward_risk"), "confidence_label": item.get("confidence_label"),
                "reason": item.get("reason") or "", "industry": item.get("industry"),
                "analysis_date": item.get("analysis_date"), "pool": pool, "pool_label": POOL_LABELS.get(pool, pool),
                "origin": origin, "as_of": as_of,
            }
            current = candidates.get(symbol)
            if current is None or (entry["score"] or 0) > (current["score"] or 0):
                candidates[symbol] = entry
    ranked = sorted(candidates.values(), key=lambda item: -(item["score"] or 0))
    buys = [item for item in ranked if item["action"] == "BUY"][:MAX_ITEMS]
    watch = [item for item in ranked if item["action"] == "WATCH"][:3] if not buys else []
    as_of = max((item["as_of"] for item in ranked if item["as_of"]), default="")
    note = ("榜单结论“买入观察”按评分排序；点击带入代码、参考价与按建议仓位折算的数量，仍需核对后在客户端确认。"
            if buys else ("当前榜单没有“买入观察”结论；下面是评分最高的“观察”股票，仅供参考，不构成买入建议。"
                          if watch else "尚无榜单结果；请先在行情中心更新候选。"))
    return {"ok": True, "recommendations": buys, "watch": watch, "as_of": as_of, "note": note,
            "sources": [{"origin": origin, "pool": snapshot.get("pool"), "as_of": snapshot.get("archived_date") or snapshot.get("last_finished_at")}
                        for origin, snapshot in sources]}
