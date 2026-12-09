"""mitmproxy 回放脚本：把同花顺相关域名的请求/响应摘要导出为 JSON，供离线分析接口。

用法：mitmdump -nr data/ths-flows.mitm -s scripts/ths_flows_summary.py --set summary_out=data/ths-flows-summary.json
"""
from __future__ import annotations

import json
import re

from mitmproxy import ctx, http

HOST_PATTERN = re.compile(r"10jqka|hexin|ths|thsi\.cn|tonghuashun|moni|trade", re.I)
MAX_BODY = 4000


class Summary:
    def __init__(self):
        self.rows = []

    def load(self, loader):
        loader.add_option("summary_out", str, "data/ths-flows-summary.json", "output path")

    def response(self, flow: http.HTTPFlow):
        self.record(flow)

    def error(self, flow: http.HTTPFlow):
        self.record(flow)

    def record(self, flow: http.HTTPFlow):
        host = flow.request.pretty_host
        if not HOST_PATTERN.search(host):
            return
        request = flow.request
        response = flow.response
        row = {
            "ts": request.timestamp_start,
            "method": request.method,
            "url": request.pretty_url,
            "host": host,
            "path": request.path,
            "request_headers": {k: v for k, v in request.headers.items()},
            "request_body": _text(request.content, request.headers.get("content-type", "")),
            "status": response.status_code if response else None,
            "response_headers": {k: v for k, v in response.headers.items()} if response else {},
            "response_body": _text(response.content, response.headers.get("content-type", "")) if response else None,
            "error": str(flow.error) if flow.error else None,
        }
        self.rows.append(row)

    def done(self):
        self.rows.sort(key=lambda row: row["ts"] or 0)
        with open(ctx.options.summary_out, "w", encoding="utf-8") as stream:
            json.dump(self.rows, stream, ensure_ascii=False, indent=1)
        ctx.log.info(f"wrote {len(self.rows)} rows to {ctx.options.summary_out}")


def _text(content: bytes | None, content_type: str) -> str | None:
    if not content:
        return None
    if any(kind in content_type for kind in ("image", "font", "octet-stream", "video", "zip")):
        return f"<{len(content)} bytes {content_type}>"
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError:
        try:
            text = content.decode("gbk")
        except UnicodeDecodeError:
            return f"<{len(content)} bytes binary>"
    return text[:MAX_BODY] + (f"... <{len(text) - MAX_BODY} more>" if len(text) > MAX_BODY else "")


addons = [Summary()]
