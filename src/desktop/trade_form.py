"""同花顺 macOS 客户端交易页的辅助功能探测与填单。

与 ``macos.AccessibilityReader`` 不同，这里允许写入文本框和按下按钮，但严格限定：
- 只写入证券代码、价格、数量三个文本框，写入后逐项回读核对；
- 只按下与委托方向一致的“买入/卖出”按钮，且默认不按；
- 永远不按确认/确定类按钮，确认弹窗的内容只回传给用户核对；
- 不读取、不写入任何密码框。
"""
from __future__ import annotations

import ctypes as ct
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from desktop.macos import MAX_NODES, AccessibilityReader, client_pids  # noqa: E402

FIELD_PATTERNS = {
    "symbol": re.compile(r"证券代码|股票代码|代码|证券"),
    "price": re.compile(r"买入价|卖出价|委托价|限价|价格"),
    "quantity": re.compile(r"买入量|卖出量|委托量|股数|数量"),
}
SIDE_TITLES = {"BUY": re.compile(r"^\s*买\s*入\s*$"), "SELL": re.compile(r"^\s*卖\s*出\s*$")}
# 同花顺 Mac 版交易页：提交按钮为“确定买入 / 确定卖出”，纯“买入 / 卖出”是方向页签。
SUBMIT_TITLES = {"BUY": re.compile(r"^\s*(确定|确认)?\s*买\s*入\s*(下单)?\s*$"),
                 "SELL": re.compile(r"^\s*(确定|确认)?\s*卖\s*出\s*(下单)?\s*$")}
LABEL_TEXTS = {"symbol": {"代码", "证券代码", "股票代码"}, "price": {"价格", "委托价", "买入价", "卖出价", "限价"},
               "quantity": {"数量", "委托量", "买入量", "卖出量", "股数"}}
CONFIRM_TITLE = re.compile(r"确认|确定|提交|下单")
CONTROL_ROLES = {"AXTextField", "AXSecureTextField", "AXButton", "AXRadioButton", "AXCheckBox",
                 "AXPopUpButton", "AXStaticText", "AXTabGroup", "AXComboBox"}
MAX_CONTROLS = 400


class AccessibilityWriter(AccessibilityReader):
    def __init__(self):
        super().__init__()
        self.cf.CFRetain.restype = ct.c_void_p
        self.cf.CFRetain.argtypes = [ct.c_void_p]
        self.ax.AXUIElementSetAttributeValue.restype = ct.c_int
        self.ax.AXUIElementSetAttributeValue.argtypes = [ct.c_void_p, ct.c_void_p, ct.c_void_p]
        self.ax.AXUIElementIsAttributeSettable.restype = ct.c_int
        self.ax.AXUIElementIsAttributeSettable.argtypes = [ct.c_void_p, ct.c_void_p, ct.POINTER(ct.c_bool)]
        self.ax.AXUIElementPerformAction.restype = ct.c_int
        self.ax.AXUIElementPerformAction.argtypes = [ct.c_void_p, ct.c_void_p]
        self.ax.AXUIElementCopyActionNames.restype = ct.c_int
        self.ax.AXUIElementCopyActionNames.argtypes = [ct.c_void_p, ct.POINTER(ct.c_void_p)]
        self.ax.AXValueGetValue.restype = ct.c_bool
        self.ax.AXValueGetValue.argtypes = [ct.c_void_p, ct.c_int, ct.c_void_p]
        self.retained: list[int] = []

    def frame(self, element):
        """返回 (x, y, w, h)，读取失败返回 None。"""
        values = []
        for name, kind in (("AXPosition", 1), ("AXSize", 2)):
            value = self.attribute(element, name)
            if not value:
                return None
            try:
                pair = (ct.c_double * 2)()
                if not self.ax.AXValueGetValue(value, kind, pair):
                    return None
                values.extend([float(pair[0]), float(pair[1])])
            finally:
                self.cf.CFRelease(value)
        return tuple(values)

    # ---------- 基础读写 ----------
    def _key(self, name: str):
        return self.cf.CFStringCreateWithCString(None, name.encode(), 0x08000100)

    def boolean(self, element, name):
        value = self.attribute(element, name)
        if not value:
            return None
        try:
            if self.cf.CFGetTypeID(value) != self.cf.CFBooleanGetTypeID():
                return None
            return bool(self.cf.CFBooleanGetValue(value))
        finally:
            self.cf.CFRelease(value)

    def settable(self, element, name="AXValue"):
        key = self._key(name)
        flag = ct.c_bool(False)
        try:
            return self.ax.AXUIElementIsAttributeSettable(element, key, ct.byref(flag)) == 0 and bool(flag.value)
        finally:
            self.cf.CFRelease(key)

    def actions(self, element):
        result = ct.c_void_p()
        if self.ax.AXUIElementCopyActionNames(element, ct.byref(result)) != 0 or not result.value:
            return []
        try:
            names = []
            for index in range(self.cf.CFArrayGetCount(result)):
                item = self.cf.CFArrayGetValueAtIndex(result, index)
                buffer = ct.create_string_buffer(256)
                if self.cf.CFStringGetCString(item, buffer, len(buffer), 0x08000100):
                    names.append(buffer.value.decode("utf-8"))
            return names
        finally:
            self.cf.CFRelease(result)

    def set_text(self, element, text: str) -> bool:
        value = self._key(text)
        key = self._key("AXValue")
        try:
            return self.ax.AXUIElementSetAttributeValue(element, key, value) == 0
        finally:
            self.cf.CFRelease(key)
            self.cf.CFRelease(value)

    def press(self, element) -> bool:
        return self.perform(element, "AXPress")

    def perform(self, element, action: str) -> bool:
        key = self._key(action)
        try:
            return self.ax.AXUIElementPerformAction(element, key) == 0
        finally:
            self.cf.CFRelease(key)

    def retain(self, element):
        self.cf.CFRetain(element)
        self.retained.append(element)
        return element

    def release_all(self):
        for element in self.retained:
            self.cf.CFRelease(element)
        self.retained = []

    # ---------- 控件树采集 ----------
    def collect(self, pid) -> list[dict]:
        """返回交易窗口内的控件清单，每项带路径与保留的元素引用。"""
        app = self.ax.AXUIElementCreateApplication(pid)
        self.retain(app)
        self.ax.AXUIElementSetMessagingTimeout(app, 0.5)
        windows = self.attribute(app, "AXWindows")
        controls: list[dict] = []
        if not windows:
            return controls
        try:
            for index in range(self.cf.CFArrayGetCount(windows)):
                window = self.cf.CFArrayGetValueAtIndex(windows, index)
                title = self.text(window, "AXTitle")
                subrole = self.text(window, "AXSubrole")
                self._walk(window, [index], 0, controls, {"window": index, "window_title": title,
                                                           "window_subrole": subrole, "in_sheet": False})
        finally:
            self.cf.CFRelease(windows)
        return controls

    def _walk(self, element, path, depth, controls, context, last_label=None):
        self.count += 1
        if self.count > MAX_NODES or depth > 40 or time.monotonic() - self.started > 10 or len(controls) > MAX_CONTROLS:
            raise RuntimeError("incomplete tree")
        role = self.text(element, "AXRole")
        if role in {"AXMenuBar", "AXImage", "AXColumn", "AXScrollBar"}:
            return last_label
        if role == "AXSheet":
            context = {**context, "in_sheet": True}
        if role in CONTROL_ROLES:
            record = self._describe(element, role, path, context, last_label)
            controls.append(record)
            if role == "AXStaticText" and record["text"]:
                last_label = record["text"]
        if role in {"AXTable", "AXOutline"}:
            return last_label  # 行情与持仓表格不是交易表单，跳过以控制规模
        children = self.attribute(element, "AXChildren")
        if not children:
            return last_label
        try:
            if self.cf.CFGetTypeID(children) != self.cf.CFArrayGetTypeID():
                return last_label
            sibling_label = None
            for index in range(self.cf.CFArrayGetCount(children)):
                child = self.cf.CFArrayGetValueAtIndex(children, index)
                sibling_label = self._walk(child, [*path, index], depth + 1, controls, context, sibling_label)
        finally:
            self.cf.CFRelease(children)
        return last_label

    def _describe(self, element, role, path, context, last_label):
        record = {"role": role, "path": path, "window": context["window"], "window_title": context["window_title"],
                  "window_subrole": context["window_subrole"], "in_sheet": context["in_sheet"],
                  "title": self.text(element, "AXTitle"), "description": self.text(element, "AXDescription"),
                  "placeholder": self.text(element, "AXPlaceholderValue"),
                  "enabled": self.boolean(element, "AXEnabled"), "text": "", "settable": False, "actions": [],
                  "nearby_label": last_label or "", "frame": self.frame(element)}
        if role != "AXSecureTextField":
            record["text"] = (self.text(element, "AXValue") or "")[:64]
        if role in {"AXTextField", "AXComboBox"}:
            record["settable"] = self.settable(element)
        if role in {"AXButton", "AXRadioButton", "AXCheckBox", "AXPopUpButton", "AXTextField", "AXComboBox"}:
            record["actions"] = self.actions(element)
            record["selected"] = self.boolean(element, "AXSelected")
        record["_ref"] = self.retain(element)
        return record


# ---------- 识别 ----------
def _label_of(control: dict) -> str:
    return " ".join(filter(None, [control.get("title"), control.get("placeholder"),
                                  control.get("description"), control.get("nearby_label")]))


def _normalize(text: str) -> str:
    return re.sub(r"[\s:：*＊]", "", text or "")


def _align_fields(controls: list[dict]) -> dict:
    """按屏幕坐标把“代码/价格/数量”标签与同一行、位于其右侧的可写输入框配对。"""
    labels = {key: [] for key in LABEL_TEXTS}
    for control in controls:
        if control["role"] == "AXStaticText" and control.get("frame"):
            text = _normalize(control["text"] or control["title"])
            for key, names in LABEL_TEXTS.items():
                if text in names:
                    labels[key].append(control)
    inputs = [item for item in controls if item["role"] in {"AXTextField", "AXComboBox"}
              and item["settable"] and item["enabled"] is not False and item.get("frame") and not item["placeholder"]]
    result = {key: [] for key in LABEL_TEXTS}
    for key, items in labels.items():
        for label in items:
            lx, ly, lw, lh = label["frame"]
            best, best_gap = None, None
            for field in inputs:
                fx, fy, fw, fh = field["frame"]
                if fx + fw <= lx:
                    continue  # 输入框必须在标签右侧
                gap = abs((fy + fh / 2) - (ly + lh / 2))
                if gap <= max(fh, lh) and (best_gap is None or gap < best_gap or (gap == best_gap and fx < best["frame"][0])):
                    best, best_gap = field, gap
            if best is not None and best not in result[key]:
                result[key].append(best)
    return result


def classify(controls: list[dict]) -> dict:
    fields = _align_fields(controls)
    for control in controls:  # 坐标对齐失败时退回到标题/占位/邻近标签关键词
        if control["role"] in {"AXTextField", "AXComboBox"} and control["enabled"] is not False:
            label = _label_of(control)
            for key, pattern in FIELD_PATTERNS.items():
                if not fields[key] and pattern.search(label):
                    fields[key].append(control)
                    break
    submit = {"BUY": [], "SELL": []}
    plain = {"BUY": [], "SELL": []}
    side_tabs = {"BUY": [], "SELL": []}
    confirm_buttons = []
    for control in controls:
        if control["role"] not in {"AXButton", "AXRadioButton"}:
            continue
        title = control["title"] or control["text"] or control["description"] or ""
        in_dialog = control["in_sheet"] or control["window_subrole"] == "AXDialog"
        if in_dialog:
            if CONFIRM_TITLE.search(title):
                confirm_buttons.append(control)
            continue
        for side in ("BUY", "SELL"):
            if SIDE_TITLES[side].match(title):
                (plain if control["role"] == "AXButton" else side_tabs)[side].append(control)
            elif SUBMIT_TITLES[side].match(title):
                submit[side].append(control)
    for side in ("BUY", "SELL"):
        if submit["BUY"] or submit["SELL"]:
            side_tabs[side].extend(plain[side])  # 存在“确定买入/卖出”时，纯“买入/卖出”是方向页签
        else:
            submit[side].extend(plain[side])
    return {"fields": fields, "submit": submit, "side_tabs": side_tabs, "confirm_buttons": confirm_buttons}


def public(control: dict) -> dict:
    return {key: value for key, value in control.items() if not key.startswith("_")}


def summarize(controls: list[dict], mapping: dict) -> dict:
    return {
        "control_count": len(controls),
        "fields": {key: [public(item) for item in items] for key, items in mapping["fields"].items()},
        "submit_buttons": {side: [public(item) for item in items] for side, items in mapping["submit"].items()},
        "side_tabs": {side: [public(item) for item in items] for side, items in mapping["side_tabs"].items()},
        "confirm_buttons": [public(item) for item in mapping["confirm_buttons"]],
        "ready": all(len(mapping["fields"][key]) == 1 for key in ("symbol", "price", "quantity")),
        "dialog_open": any(item["in_sheet"] or item["window_subrole"] == "AXDialog" for item in controls),
        "controls": [public(item) for item in controls],
    }


# ---------- 动作 ----------
def probe(pid: int) -> dict:
    writer = AccessibilityWriter()
    try:
        if not writer.trusted():
            return {"error": "ACCESSIBILITY_REQUIRED"}
        if client_pids() != [pid]:
            return {"error": "MULTIPLE_CLIENTS"}
        controls = writer.collect(pid)
        if not controls:
            return {"error": "READ_FAILED"}
        mapping = classify(controls)
        return {"probe": summarize(controls, mapping)}
    finally:
        writer.release_all()


def fill_order(pid: int, ticket: dict) -> dict:
    side = ticket["side"]
    values = {"symbol": str(ticket["symbol"]), "price": str(ticket["price"]), "quantity": str(ticket["quantity"])}
    press_submit = bool(ticket.get("press_submit"))
    writer = AccessibilityWriter()
    try:
        if not writer.trusted():
            return {"error": "ACCESSIBILITY_REQUIRED"}
        if client_pids() != [pid]:
            return {"error": "MULTIPLE_CLIENTS"}
        controls = writer.collect(pid)
        mapping = classify(controls)
        summary = summarize(controls, mapping)
        if summary["dialog_open"]:
            return {"error": "TRADE_DIALOG_OPEN", "probe": summary}
        if not summary["ready"]:
            return {"error": "TRADE_FORM_UNRECOGNIZED", "probe": summary}
        steps = []
        # 方向页签：当前页没有本方向的提交按钮而有本方向页签时，按一次页签后重新采集控件。
        tabs = mapping["side_tabs"][side]
        if not mapping["submit"][side] and len(tabs) == 1 and "AXPress" in tabs[0]["actions"]:
            writer.press(tabs[0]["_ref"])
            steps.append({"step": "select_side", "ok": True})
            time.sleep(0.4)
            writer.release_all()
            writer.count = 0
            controls = writer.collect(pid)
            mapping = classify(controls)
            summary = summarize(controls, mapping)
            if not summary["ready"]:
                return {"error": "TRADE_FORM_UNRECOGNIZED", "probe": summary, "steps": steps}
        if not mapping["submit"][side]:
            return {"error": "TRADE_SIDE_MISMATCH", "probe": summary, "steps": steps}
        filled = {}
        for key in ("symbol", "price", "quantity"):
            field = mapping["fields"][key][0]
            if not field["settable"]:
                return {"error": "TRADE_FIELD_NOT_WRITABLE", "field": key, "probe": summary, "steps": steps}
            ok = writer.set_text(field["_ref"], values[key])
            if ok and "AXConfirm" in field["actions"]:
                writer.perform(field["_ref"], "AXConfirm")  # 相当于回车，让客户端按代码联动行情
            time.sleep(0.8 if key == "symbol" else 0.3)
            readback = (writer.text(field["_ref"], "AXValue") or "").strip()
            filled[key] = {"written": ok, "readback": readback}
            steps.append({"step": f"fill_{key}", "ok": ok and _same(readback, values[key], key)})
            if not steps[-1]["ok"]:
                return {"error": "TRADE_FIELD_NOT_WRITABLE", "field": key, "filled": filled, "steps": steps}
        result = {"filled": filled, "steps": steps, "submit_pressed": False,
                  "confirmation": {"detected": False, "texts": [], "buttons": []}}
        if not press_submit:
            return result
        buttons = mapping["submit"][side]
        if len(buttons) != 1 or "AXPress" not in buttons[0]["actions"]:
            return {**result, "error": "TRADE_SUBMIT_AMBIGUOUS", "probe": summary}
        # 按下前再次回读三个字段，防止客户端联动改写数量或价格。
        for key in ("symbol", "price", "quantity"):
            readback = (writer.text(mapping["fields"][key][0]["_ref"], "AXValue") or "").strip()
            if not _same(readback, values[key], key):
                return {**result, "error": "TRADE_FIELD_CHANGED", "field": key}
        result["submit_pressed"] = writer.press(buttons[0]["_ref"])
        steps.append({"step": "press_submit", "ok": result["submit_pressed"]})
        deadline = time.monotonic() + 2.5
        while time.monotonic() < deadline:
            time.sleep(0.3)
            writer.release_all()
            writer.count = 0
            writer.started = time.monotonic()
            try:
                dialog_controls = [item for item in writer.collect(pid)
                                   if item["in_sheet"] or item["window_subrole"] == "AXDialog"]
            except RuntimeError:
                dialog_controls = []
            if dialog_controls:
                result["confirmation"] = {
                    "detected": True,
                    "texts": [item["text"] or item["title"] for item in dialog_controls
                              if item["role"] == "AXStaticText" and (item["text"] or item["title"])][:40],
                    "buttons": [item["title"] or item["text"] for item in dialog_controls
                                if item["role"] == "AXButton"][:10],
                }
                break
        return result
    finally:
        writer.release_all()


def _same(readback: str, expected: str, key: str) -> bool:
    if key == "price":
        try:
            return abs(float(readback) - float(expected)) < 1e-6
        except ValueError:
            return False
    if key == "quantity":
        return readback.replace(",", "") == expected
    return readback == expected
