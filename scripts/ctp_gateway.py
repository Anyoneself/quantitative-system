#!/usr/bin/env python3
"""期货执行 sidecar：在独立的 Python 3.12 环境中用 tqsdk 连接期货通道，向主系统（3.14）
提供一个本机 HTTP 接口（下单/撤单/查询）。主系统通过 execution.ctp_gateway 调用本进程。

通道选择（环境变量）：
  CTP_MODE=kq     天勤快期模拟（真实行情、服务器端模拟撮合），需 TQ_USER/TQ_PWD（信易账户，免费注册）
  CTP_MODE=sim    tqsdk 本地模拟（TqSim），也需 TQ_USER/TQ_PWD 做鉴权
  CTP_MODE=real   真实 CTP 账户，需 CTP_BROKER/CTP_USER/CTP_PWD/CTP_APPID/CTP_AUTHCODE + TQ_USER/TQ_PWD
本脚本只监听 127.0.0.1，默认端口 CTP_GATEWAY_PORT=8765。合约用 tqsdk 全称，如 SHFE.rb2601。

接口（均为 JSON）：
  GET  /health    {"ready", "error", "mode"}
  GET  /snapshot  {"account", "positions", "orders", "trades"}
  GET  /quote?symbol=SHFE.rb2601  {"quote": {"last_price", "bid", "ask", "upper_limit", "lower_limit", "datetime"}}
  GET  /klines?symbol=SHFE.rb2601&duration=60&length=200  {"closes": [...]}  规则引擎的价格序列
  POST /order     {"symbol", "direction": LONG|SHORT, "offset": OPEN|CLOSE, "volume", "price"?}
  POST /cancel    {"order_id"}
direction 是本笔委托的买卖方向（LONG=BUY、SHORT=SELL），平多用 SHORT、平空用 LONG，与主系统模拟执行器一致。
上期所/能源中心平仓时按持仓的今/昨自动选择 CLOSE 或 CLOSETODAY；今昨都不足以整笔平仓则拒绝，请拆单。

本脚本不在本仓库主环境运行；由 scripts/ctp_setup.sh 建的 .venv-ctp 启动。
"""
from __future__ import annotations

import json
import math
import os
import queue
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DIRECTION_MAP = {"LONG": "BUY", "SHORT": "SELL"}
CLOSE_TODAY_EXCHANGES = {"SHFE", "INE"}
COMMAND_TIMEOUT = 15.0


class GatewayState:
    def __init__(self):
        self.commands: queue.Queue = queue.Queue()
        self.ready = threading.Event()
        self.error: str | None = None
        self.api = None

    def submit(self, fn):
        """把操作交给 tqsdk 事件循环线程执行（tqsdk 对象不能跨线程访问），同步等待结果。"""
        done = threading.Event()
        box = {}

        def task():
            try:
                box["result"] = fn()
            except Exception as exc:  # noqa: BLE001 - 回传给调用方
                box["error"] = str(exc)
            finally:
                done.set()

        self.commands.put(task)
        if not done.wait(timeout=COMMAND_TIMEOUT):
            raise RuntimeError("gateway busy or disconnected (command timed out)")
        if "error" in box:
            raise RuntimeError(box["error"])
        return box.get("result")


STATE = GatewayState()


def _require_env(*names: str) -> None:
    missing = [name for name in names if not os.getenv(name)]
    if missing:
        raise RuntimeError(f"缺少环境变量 {'/'.join(missing)}：天勤信易账户（免费注册 https://account.shinnytech.com）"
                           "及 CTP_MODE=real 时的券商 CTP 账户需在启动 sidecar 时通过环境变量提供")


def _build_api():
    from tqsdk import TqApi, TqAuth, TqKq, TqSim

    mode = os.getenv("CTP_MODE", "kq").lower()
    _require_env("TQ_USER", "TQ_PWD")
    if mode == "real":
        _require_env("CTP_BROKER", "CTP_USER", "CTP_PWD")
    auth = TqAuth(os.environ["TQ_USER"], os.environ["TQ_PWD"])
    if mode == "sim":
        return TqApi(TqSim(), auth=auth)
    if mode == "real":
        from tqsdk import TqAccount
        account = TqAccount(os.environ["CTP_BROKER"], os.environ["CTP_USER"], os.environ["CTP_PWD"],
                            app_id=os.environ.get("CTP_APPID", ""), auth_code=os.environ.get("CTP_AUTHCODE", ""))
        return TqApi(account, auth=auth)
    return TqApi(TqKq(), auth=auth)


def _api_loop():
    try:
        STATE.api = _build_api()
    except Exception as exc:  # noqa: BLE001
        STATE.error = str(exc)
        STATE.ready.set()
        return
    STATE.ready.set()
    api = STATE.api
    while True:
        try:
            while True:
                STATE.commands.get_nowait()()
        except queue.Empty:
            pass
        try:
            api.wait_update(deadline=time.time() + 1)
        except Exception as exc:  # noqa: BLE001 - 通道断开：health 报错，后续请求 503
            STATE.error = str(exc)


def _num(value):
    """tqsdk 用 nan 表示缺省（如市价单的 limit_price）；转成 None 以便 JSON 与主系统处理。"""
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(number) else number


def _symbol(obj) -> str:
    exchange = getattr(obj, "exchange_id", "") or ""
    instrument = getattr(obj, "instrument_id", "") or ""
    return f"{exchange}.{instrument}" if exchange else instrument


def _order_dict(order) -> dict:
    volume = int(getattr(order, "volume_orign", 0) or 0)
    inserted = getattr(order, "insert_date_time", 0) or 0
    return {
        "order_id": order.order_id, "symbol": _symbol(order), "status": order.status,
        "volume": volume, "volume_left": int(order.volume_left or 0),
        "price": _num(order.limit_price), "direction": order.direction, "offset": order.offset,
        "trade_price": _num(getattr(order, "trade_price", None)),
        "is_error": bool(getattr(order, "is_error", False)), "last_msg": getattr(order, "last_msg", "") or "",
        "created_at": inserted / 1e9 if inserted else None,
    }


def _resolve_offset(api, symbol: str, direction: str, offset: str, volume: int) -> str:
    """上期所/能源中心区分平今平昨：优先平昨，其次平今；两者都不够整笔平时拒绝。"""
    if offset != "CLOSE" or symbol.split(".", 1)[0] not in CLOSE_TODAY_EXCHANGES:
        return offset
    position = api.get_position(symbol)
    side = "long" if direction == "SELL" else "short"
    his = int(getattr(position, f"pos_{side}_his", 0) or 0)
    today = int(getattr(position, f"pos_{side}_today", 0) or 0)
    if his >= volume:
        return "CLOSE"
    if today >= volume:
        return "CLOSETODAY"
    raise RuntimeError(f"可平手数不足：昨仓 {his} 手、今仓 {today} 手，无法整笔平 {volume} 手，请拆单")


def _place(payload: dict) -> dict:
    api = STATE.api
    symbol = str(payload["symbol"])
    direction = DIRECTION_MAP[str(payload["direction"]).upper()]
    offset = str(payload["offset"]).upper()
    volume = int(payload["volume"])
    offset = _resolve_offset(api, symbol, direction, offset, volume)
    kwargs = {"symbol": symbol, "direction": direction, "offset": offset, "volume": volume}
    price = payload.get("price")
    if price not in (None, ""):
        kwargs["limit_price"] = float(price)
    order = api.insert_order(**kwargs)
    return _order_dict(order)


def _cancel(payload: dict) -> dict:
    api = STATE.api
    order_id = str(payload["order_id"])
    orders = api.get_order()
    if order_id not in orders:
        raise RuntimeError("order not found")
    api.cancel_order(orders[order_id])
    return _order_dict(orders[order_id])


def _quote(symbol: str) -> dict:
    api = STATE.api
    quote = api.get_quote(symbol)
    api.wait_update(deadline=time.time() + 3)  # 首次订阅后等一拍，拿到有效行情
    return {"symbol": symbol, "last_price": _num(quote.last_price), "bid": _num(quote.bid_price1),
            "ask": _num(quote.ask_price1), "upper_limit": _num(quote.upper_limit), "lower_limit": _num(quote.lower_limit),
            "datetime": quote.datetime, "volume": _num(quote.volume),
            "volume_multiple": _num(getattr(quote, "volume_multiple", None)),
            "price_tick": _num(getattr(quote, "price_tick", None))}


def _klines(symbol: str, duration: int, length: int) -> dict:
    api = STATE.api
    klines = api.get_kline_serial(symbol, duration_seconds=duration, data_length=length)
    api.wait_update(deadline=time.time() + 5)
    closes = [float(x) for x in klines["close"].tolist() if x == x]  # 过滤 nan
    return {"symbol": symbol, "duration": duration, "closes": closes}


def _snapshot() -> dict:
    api = STATE.api
    account = api.get_account()
    positions = []
    for symbol, pos in api.get_position().items():
        if pos.pos_long or pos.pos_short:
            positions.append({"symbol": symbol, "long_volume": int(pos.pos_long), "short_volume": int(pos.pos_short),
                              "long_cost": _num(pos.open_price_long) or 0.0, "short_cost": _num(pos.open_price_short) or 0.0})
    orders = [_order_dict(order) for order in api.get_order().values()]
    trades = []
    for trade in api.get_trade().values():
        at = getattr(trade, "trade_date_time", 0) or 0
        trades.append({"trade_id": trade.trade_id, "order_id": trade.order_id, "symbol": _symbol(trade),
                       "direction": trade.direction, "offset": trade.offset, "volume": int(trade.volume),
                       "price": _num(trade.price) or 0.0, "at": at / 1e9 if at else None})
    return {"account": {"balance": _num(account.balance) or 0.0, "available": _num(account.available) or 0.0,
                        "margin": _num(account.margin) or 0.0, "realized_pnl": _num(account.close_profit) or 0.0,
                        "float_pnl": _num(getattr(account, "float_profit", None)) or 0.0},
            "positions": positions, "orders": orders, "trades": trades}


class Handler(BaseHTTPRequestHandler):
    def _send(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):  # 静默
        pass

    def do_GET(self):
        if self.path == "/health":
            self._send({"ready": STATE.ready.is_set(), "error": STATE.error,
                        "mode": os.getenv("CTP_MODE", "kq")})
            return
        if self.path == "/snapshot":
            self._guard(lambda: self._send({"ok": True, **STATE.submit(_snapshot)}))
            return
        if self.path.startswith("/klines"):
            from urllib.parse import parse_qs, urlsplit
            query = parse_qs(urlsplit(self.path).query)
            symbol = query.get("symbol", [""])[0]
            duration = int(query.get("duration", ["60"])[0])
            length = min(int(query.get("length", ["200"])[0]), 2000)
            if not symbol:
                self._send({"ok": False, "error": "missing symbol"}, 400)
                return
            self._guard(lambda: self._send({"ok": True, **STATE.submit(lambda: _klines(symbol, duration, length))}))
            return
        if self.path.startswith("/quote"):
            from urllib.parse import parse_qs, urlsplit
            symbol = parse_qs(urlsplit(self.path).query).get("symbol", [""])[0]
            if not symbol:
                self._send({"ok": False, "error": "missing symbol"}, 400)
                return
            self._guard(lambda: self._send({"ok": True, "quote": STATE.submit(lambda: _quote(symbol))}))
            return
        self._send({"ok": False, "error": "not found"}, 404)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        try:
            payload = json.loads(self.rfile.read(length) or "{}")
        except json.JSONDecodeError:
            self._send({"ok": False, "error": "invalid json"}, 400)
            return
        if self.path == "/order":
            self._guard(lambda: self._send({"ok": True, "order": STATE.submit(lambda: _place(payload))}))
        elif self.path == "/cancel":
            self._guard(lambda: self._send({"ok": True, "order": STATE.submit(lambda: _cancel(payload))}))
        else:
            self._send({"ok": False, "error": "not found"}, 404)

    def _guard(self, fn):
        if not STATE.ready.wait(timeout=20) or STATE.error:
            self._send({"ok": False, "error": STATE.error or "gateway not ready"}, 503)
            return
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            self._send({"ok": False, "error": str(exc)}, 502)


def main():
    threading.Thread(target=_api_loop, daemon=True).start()
    port = int(os.getenv("CTP_GATEWAY_PORT", "8765"))
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"ctp-gateway listening on 127.0.0.1:{port} mode={os.getenv('CTP_MODE', 'kq')}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
