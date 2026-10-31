"""CTP / tqsdk 真实（或服务器端模拟）期货通道适配器。

真实下单能力运行在独立的 Python 3.12 sidecar（scripts/ctp_gateway.py，用 tqsdk）中，
本类通过本机 HTTP 调用它，把统一的 ExecutionGateway 接口映射过去。
sidecar 未启动或不可达时，connect() 抛错，服务层据此拒绝切换到真实通道，绝不静默回落到模拟。

启用实盘前提：用户已注册天勤（信易）账户、按需开通券商 CTP 账户，并自行启动 sidecar。
本模块不保存任何凭据，凭据只存在于 sidecar 进程的环境变量里。

字段映射（tqsdk -> 本系统）：
  order.status ALIVE/FINISHED + volume_left + is_error -> SUBMITTED/PARTIAL/FILLED/CANCELLED/REJECTED
  order.direction BUY/SELL -> LONG/SHORT；offset 原样保留（OPEN/CLOSE/CLOSETODAY）
  position.pos_long/pos_short/open_price_* -> Position；account.balance/available/margin/close_profit -> Account
  trade（成交回报）-> Fill
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request

from execution.gateway import ExecutionError, ExecutionGateway
from execution.models import Account, Fill, Order, OrderRequest, Position

_DIRECTION_FROM_TQ = {"BUY": "LONG", "SELL": "SHORT"}


class CtpGateway(ExecutionGateway):
    name = "ctp"

    def __init__(self, base_url: str = "http://127.0.0.1:8765", *, timeout: float = 20.0, snapshot_ttl: float = 0.5):
        self._base = base_url.rstrip("/")
        self._timeout = timeout
        self._snapshot_ttl = snapshot_ttl
        self._connected = False
        self._cache: tuple[float, dict] | None = None

    def _call(self, method: str, path: str, payload: dict | None = None) -> dict:
        data = json.dumps(payload).encode() if payload is not None else None
        request = urllib.request.Request(f"{self._base}{path}", data=data, method=method,
                                         headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=self._timeout) as response:
                return json.loads(response.read().decode())
        except urllib.error.HTTPError as exc:
            try:
                body = json.loads(exc.read().decode())
            except Exception:
                body = {"error": str(exc)}
            raise ExecutionError("CTP_GATEWAY_ERROR", body.get("error", "sidecar 返回错误")) from exc
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            raise ExecutionError("CTP_GATEWAY_UNREACHABLE",
                                 "期货网关 sidecar 未运行或不可达；请先用 scripts/ctp_setup.sh 建环境并启动 scripts/ctp_gateway.py。") from exc

    def quote(self, symbol: str) -> dict:
        """sidecar 的 /quote：最新价、买一卖一、涨跌停与行情时间，供参考价与前端展示。"""
        data = self._call("GET", f"/quote?symbol={urllib.parse.quote(symbol)}").get("quote") or {}
        return {"last_price": data.get("last_price"), "bid": data.get("bid"), "ask": data.get("ask"),
                "upper_limit": data.get("upper_limit"), "lower_limit": data.get("lower_limit"),
                "datetime": data.get("datetime"), "volume": data.get("volume"),
                "volume_multiple": data.get("volume_multiple"), "price_tick": data.get("price_tick")}

    def klines(self, symbol: str, length: int, *, duration: int = 60) -> list[float]:
        """sidecar 的 /klines：收盘价序列（默认 1 分钟），供规则引擎求值。"""
        data = self._call("GET", f"/klines?symbol={urllib.parse.quote(symbol)}&duration={int(duration)}&length={int(length)}")
        return [float(x) for x in data.get("closes", [])]

    def health(self) -> dict:
        """sidecar 的 /health 原样返回（ready / error / mode），供运行健康面板展示。"""
        return self._call("GET", "/health")

    def connect(self) -> None:
        health = self._call("GET", "/health")
        if health.get("error"):
            raise ExecutionError("CTP_GATEWAY_ERROR", health["error"])
        if not health.get("ready"):
            raise ExecutionError("CTP_GATEWAY_NOT_READY", "期货网关尚未就绪（可能在登录中）。")
        self._connected = True

    def close(self) -> None:
        self._connected = False
        self._cache = None

    def connected(self) -> bool:
        return self._connected

    def place_order(self, request: OrderRequest) -> Order:
        request.validate()
        data = self._call("POST", "/order", {
            "symbol": request.symbol, "direction": request.direction, "offset": request.offset,
            "volume": request.volume, "price": request.price,
        }).get("order") or {}
        self._cache = None
        return self._order_from_payload(data, request=request)

    def cancel_order(self, order_id: str) -> Order:
        data = self._call("POST", "/cancel", {"order_id": order_id}).get("order") or {}
        self._cache = None
        order = self._order_from_payload({"order_id": order_id, **data})
        order.note = "撤单请求已发送，以柜台回报为准"
        return order

    def _snapshot(self) -> dict:
        """一次快照服务层会连续读账户/持仓/委托/成交，短暂缓存避免对 sidecar 的重复请求。"""
        now = time.monotonic()
        if self._cache and now - self._cache[0] < self._snapshot_ttl:
            return self._cache[1]
        data = self._call("GET", "/snapshot")
        self._cache = (now, data)
        return data

    def get_order(self, order_id: str) -> Order:
        for item in self._snapshot().get("orders", []):
            if str(item.get("order_id")) == order_id:
                return self._order_from_payload(item)
        raise ExecutionError("ORDER_NOT_FOUND", "未找到该委托。")

    def positions(self) -> list[Position]:
        return [Position(symbol=p["symbol"], long_volume=int(p["long_volume"]), short_volume=int(p["short_volume"]),
                         long_cost=float(p["long_cost"]), short_cost=float(p["short_cost"]))
                for p in self._snapshot().get("positions", [])]

    def account(self) -> Account:
        data = self._snapshot().get("account", {})
        return Account(balance=float(data.get("balance", 0.0)), available=float(data.get("available", 0.0)),
                       margin=float(data.get("margin", 0.0)), realized_pnl=float(data.get("realized_pnl", 0.0)))

    def list_orders(self) -> list[Order]:
        return [self._order_from_payload(item) for item in self._snapshot().get("orders", [])]

    def fills(self) -> list[Fill]:
        fills = []
        for item in self._snapshot().get("trades", []):
            fills.append(Fill(order_id=str(item.get("order_id", "")), symbol=item.get("symbol", ""),
                              direction=_DIRECTION_FROM_TQ.get(item.get("direction"), item.get("direction", "")),
                              offset=item.get("offset", ""), volume=int(item.get("volume", 0)),
                              price=float(item.get("price") or 0.0), at=float(item.get("at") or 0.0)))
        return fills

    def _order_from_payload(self, data: dict, *, request: OrderRequest | None = None) -> Order:
        volume = int(data.get("volume") or (request.volume if request else 0))
        left = int(data.get("volume_left", volume))
        status = _map_status(data.get("status"), volume, left, bool(data.get("is_error")))
        direction = data.get("direction") or (request.direction if request else "")
        price = data.get("price", request.price if request else None)
        return Order(
            order_id=str(data.get("order_id") or (request.client_order_id if request else "")),
            symbol=data.get("symbol") or (request.symbol if request else ""),
            direction=_DIRECTION_FROM_TQ.get(direction, direction),
            offset=data.get("offset") or (request.offset if request else ""),
            volume=volume, price=None if price in (None, "") else float(price), status=status,
            filled_volume=max(volume - left, 0), avg_fill_price=float(data.get("trade_price") or 0.0),
            client_order_id=request.client_order_id if request else "", note=request.note if request else "",
            reject_reason=str(data.get("last_msg") or "") if status == "REJECTED" else "",
            created_at=float(data.get("created_at") or time.time()), gateway=self.name,
        )


def _map_status(status: str | None, volume: int, left: int, is_error: bool) -> str:
    if is_error:
        return "REJECTED"
    if status == "FINISHED":
        return "FILLED" if left == 0 else "CANCELLED"
    return "PARTIAL" if 0 < left < volume else "SUBMITTED"
