#!/usr/bin/env python3
"""把同花顺主窗口截图保存到文件（跨桌面空间也可捕获），用于排查自动填单时的界面状态。

用法：scripts/capture_client_window.py [输出文件]  默认 data/client-window.jpg
"""
from __future__ import annotations

import ctypes as ct
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from desktop.macos import client_pids  # noqa: E402


def list_windows(pid: int) -> list[dict]:
    cf = ct.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    cg = ct.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
    cf.CFArrayGetCount.restype, cf.CFArrayGetCount.argtypes = ct.c_long, [ct.c_void_p]
    cf.CFArrayGetValueAtIndex.restype, cf.CFArrayGetValueAtIndex.argtypes = ct.c_void_p, [ct.c_void_p, ct.c_long]
    cf.CFDictionaryGetValue.restype, cf.CFDictionaryGetValue.argtypes = ct.c_void_p, [ct.c_void_p, ct.c_void_p]
    cf.CFStringCreateWithCString.restype = ct.c_void_p
    cf.CFStringCreateWithCString.argtypes = [ct.c_void_p, ct.c_char_p, ct.c_uint32]
    cf.CFNumberGetValue.restype, cf.CFNumberGetValue.argtypes = ct.c_bool, [ct.c_void_p, ct.c_int, ct.c_void_p]
    cf.CFRelease.restype, cf.CFRelease.argtypes = None, [ct.c_void_p]
    cg.CGWindowListCopyWindowInfo.restype = ct.c_void_p
    cg.CGWindowListCopyWindowInfo.argtypes = [ct.c_uint32, ct.c_uint32]

    def key(name):
        return cf.CFStringCreateWithCString(None, name.encode(), 0x08000100)

    def number(dictionary, name):
        k = key(name)
        try:
            value = cf.CFDictionaryGetValue(dictionary, k)
            if not value:
                return None
            out = ct.c_double(0)
            return out.value if cf.CFNumberGetValue(value, 13, ct.byref(out)) else None  # kCFNumberDoubleType
        finally:
            cf.CFRelease(k)

    rows = []
    array = cg.CGWindowListCopyWindowInfo(0, 0)  # kCGWindowListOptionAll
    if not array:
        return rows
    try:
        for index in range(cf.CFArrayGetCount(array)):
            item = cf.CFArrayGetValueAtIndex(array, index)
            if int(number(item, "kCGWindowOwnerPID") or 0) != pid:
                continue
            bounds_key = key("kCGWindowBounds")
            bounds = cf.CFDictionaryGetValue(item, bounds_key)
            cf.CFRelease(bounds_key)
            size = {name: number(bounds, name) for name in ("X", "Y", "Width", "Height")} if bounds else {}
            rows.append({"id": int(number(item, "kCGWindowNumber") or 0), "layer": int(number(item, "kCGWindowLayer") or 0),
                         "alpha": number(item, "kCGWindowAlpha"), "bounds": size})
    finally:
        cf.CFRelease(array)
    return rows


def main() -> int:
    target = Path(sys.argv[1] if len(sys.argv) > 1 else "data/client-window.jpg")
    pids = client_pids()
    if len(pids) != 1:
        print("client pids:", pids)
        return 1
    windows = list_windows(pids[0])
    print(windows)
    candidates = [w for w in windows if w["layer"] == 0 and (w["alpha"] or 0) > 0 and (w["bounds"].get("Width") or 0) > 300]
    if not candidates:
        return 1
    candidates.sort(key=lambda w: w["bounds"]["Width"] * w["bounds"]["Height"], reverse=True)
    target.parent.mkdir(parents=True, exist_ok=True)
    png = target.with_suffix(".png")
    subprocess.run(["screencapture", "-x", "-o", f"-l{candidates[0]['id']}", str(png)], check=True, timeout=15)
    subprocess.run(["sips", "-s", "format", "jpeg", "-Z", "1728", str(png), "--out", str(target)],
                   check=True, capture_output=True, timeout=30)
    print("saved", target)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
