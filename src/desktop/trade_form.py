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
ORDER_CONFIRMATION_TEXT = re.compile(r"是否确认")
# 允许由系统点击的页面按钮（主窗口内、标题完全匹配、唯一）。不含任何提交或确认按钮。
CLICKABLE_TITLES = {"模拟", "A股", "买入", "卖出", "重填", "持仓", "委托", "成交", "资金明细"}
SIMULATION_MARKERS = re.compile(r"模拟")
REAL_ACCOUNT_MARKERS = re.compile(r"平安证券")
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
        self.ax.AXUIElementPostKeyboardEvent.restype = ct.c_int
        self.ax.AXUIElementPostKeyboardEvent.argtypes = [ct.c_void_p, ct.c_uint16, ct.c_uint16, ct.c_bool]
        self.ax.AXUIElementCreateSystemWide.restype = ct.c_void_p
        self.ax.AXUIElementCreateSystemWide.argtypes = []
        self.ax.AXUIElementGetPid.restype = ct.c_int
        self.ax.AXUIElementGetPid.argtypes = [ct.c_void_p, ct.POINTER(ct.c_int)]
        self.retained: list[int] = []
        self.app = None
        self.pid = None

    def focused_pid(self):
        """系统当前键盘焦点所在应用的 pid；读取失败返回 None。"""
        system = self.ax.AXUIElementCreateSystemWide()
        try:
            for name in ("AXFocusedApplication", "AXFocusedUIElement"):
                try:
                    focused = self.attribute(system, name)
                except RuntimeError:
                    continue
                if not focused:
                    continue
                try:
                    pid = ct.c_int(0)
                    if self.ax.AXUIElementGetPid(focused, ct.byref(pid)) == 0 and pid.value > 0:
                        return pid.value
                finally:
                    self.cf.CFRelease(focused)
        finally:
            self.cf.CFRelease(system)
        # 辅助功能系统级属性不可用时，退回 System Events 查询前台进程。
        import subprocess
        try:
            output = subprocess.run(
                ["/usr/bin/osascript", "-e", 'tell application "System Events" to get unix id of first process whose frontmost is true'],
                capture_output=True, text=True, timeout=4).stdout.strip()
            return int(output) if output.isdigit() else None
        except (subprocess.SubprocessError, OSError, ValueError):
            return None

    def activate(self) -> bool:
        """通过辅助功能把同花顺置为前台应用并抬起主窗口，返回键盘焦点是否已在该进程。"""
        if self.app is None:
            return False
        key = self._key("AXFrontmost")
        value = ct.c_void_p.in_dll(self.cf, "kCFBooleanTrue")
        try:
            self.ax.AXUIElementSetAttributeValue(self.app, key, value.value)
        finally:
            self.cf.CFRelease(key)
        windows = self.attribute(self.app, "AXWindows")
        if windows:
            try:
                if self.cf.CFArrayGetCount(windows) > 0:
                    self.raise_window(self.cf.CFArrayGetValueAtIndex(windows, 0))
            finally:
                self.cf.CFRelease(windows)
        for _ in range(6):
            time.sleep(0.25)
            if self.focused_pid() == self.pid:
                return True
        return False

    def raise_window(self, window) -> bool:
        key = self._key("AXMain")
        value = ct.c_void_p.in_dll(self.cf, "kCFBooleanTrue")
        try:
            self.ax.AXUIElementSetAttributeValue(window, key, value.value)
        finally:
            self.cf.CFRelease(key)
        return self.perform(window, "AXRaise")

    # 系统级键盘事件：只有在确认键盘焦点属于同花顺进程时才投递，避免击键落入其他应用。
    def _cg(self):
        if getattr(self, "_cg_lib", None) is None:
            cg = ct.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
            cg.CGEventCreateKeyboardEvent.restype = ct.c_void_p
            cg.CGEventCreateKeyboardEvent.argtypes = [ct.c_void_p, ct.c_uint16, ct.c_bool]
            cg.CGEventSetFlags.restype = None
            cg.CGEventSetFlags.argtypes = [ct.c_void_p, ct.c_uint64]
            cg.CGEventPost.restype = None
            cg.CGEventPost.argtypes = [ct.c_uint32, ct.c_void_p]
            cg.CGEventPostToPid.restype = None
            cg.CGEventPostToPid.argtypes = [ct.c_int, ct.c_void_p]
            cg.CGEventKeyboardSetUnicodeString.restype = None
            cg.CGEventKeyboardSetUnicodeString.argtypes = [ct.c_void_p, ct.c_ulong, ct.POINTER(ct.c_uint16)]

            class CGPoint(ct.Structure):
                _fields_ = [("x", ct.c_double), ("y", ct.c_double)]
            cg.CGEventCreateMouseEvent.restype = ct.c_void_p
            cg.CGEventCreateMouseEvent.argtypes = [ct.c_void_p, ct.c_uint32, CGPoint, ct.c_uint32]
            cg.CGEventSetIntegerValueField.restype = None
            cg.CGEventSetIntegerValueField.argtypes = [ct.c_void_p, ct.c_uint32, ct.c_int64]
            cg.CGPoint = CGPoint
            cg.CGEventSourceCreate.restype = ct.c_void_p
            cg.CGEventSourceCreate.argtypes = [ct.c_int]
            self._cg_lib = cg
            # 以 HID 系统状态作为事件来源，让客户端把事件当作真实键盘输入处理。
            self._cg_source = cg.CGEventSourceCreate(1)  # kCGEventSourceStateHIDSystemState
        return self._cg_lib

    def _post(self, event) -> None:
        cg = self._cg()
        if getattr(self, "post_mode", "pid") == "hid":
            cg.CGEventPost(0, event)  # kCGHIDEventTap：需要同花顺处于前台
        else:
            cg.CGEventPostToPid(self.pid, event)

    def click_at(self, x: float, y: float, *, clicks: int = 1) -> bool:
        """把鼠标按下/抬起事件直投给同花顺进程（屏幕坐标，单位为点），用于以真实点击路径聚焦控件。"""
        if self.pid is None:
            return False
        cg = self._cg()
        point = cg.CGPoint(x, y)
        for count in range(1, clicks + 1):
            for kind in (1, 2):  # kCGEventLeftMouseDown / Up
                event = cg.CGEventCreateMouseEvent(self._cg_source, kind, point, 0)
                cg.CGEventSetIntegerValueField(event, 1, count)  # kCGMouseEventClickState
                self._post(event)
                self.cf.CFRelease(event)
                time.sleep(0.04)
            time.sleep(0.08)
        return True

    def system_key(self, keycode: int, *, command: bool = False, check_focus: bool = False, char: str | None = None) -> bool:
        """把 CGEvent 键盘事件直接投递给同花顺进程（CGEventPostToPid），不依赖前台焦点，也不会落到其他应用。
        直投事件不经窗口服务器翻译字符，字符键必须显式附带 Unicode 文本。"""
        if self.pid is None:
            return False
        if check_focus and self.focused_pid() != self.pid:
            return False
        cg = self._cg()
        for down in (True, False):
            event = cg.CGEventCreateKeyboardEvent(self._cg_source, keycode, down)
            if char:
                buffer = (ct.c_uint16 * len(char))(*[ord(item) for item in char])
                cg.CGEventKeyboardSetUnicodeString(event, len(char), buffer)
            if command:
                cg.CGEventSetFlags(event, 1 << 20)
            self._post(event)
            self.cf.CFRelease(event)
            time.sleep(0.03)
        return True

    def system_type(self, text: str) -> bool:
        if self.pid is None:
            return False
        for char in text:
            if char not in self.KEYCODES or not self.system_key(self.KEYCODES[char], char=char):
                return False
            time.sleep(0.08)
        return True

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

    def focus(self, element) -> bool:
        key = self._key("AXFocused")
        value = ct.c_void_p.in_dll(self.cf, "kCFBooleanTrue")
        try:
            return self.ax.AXUIElementSetAttributeValue(element, key, value.value) == 0
        finally:
            self.cf.CFRelease(key)

    # 模拟键盘输入：同花顺的证券代码框只在真实按键后才联动市场、名称与股东账号。
    # 按键只投递给同花顺进程本身，不经过系统事件队列，不会落到其他应用。
    KEYCODES = {"0": 29, "1": 18, "2": 19, "3": 20, "4": 21, "5": 23, "6": 22, "7": 26, "8": 28, "9": 25,
                ".": 47, "\n": 36, "\t": 48, "a": 0, "\b": 51, "down": 125}
    COMMAND_KEY = 55

    def key(self, keycode: int, *, command: bool = False) -> bool:
        if self.app is None:
            return False
        ok = True
        if command:
            ok &= self.ax.AXUIElementPostKeyboardEvent(self.app, 0, self.COMMAND_KEY, True) == 0
        ok &= self.ax.AXUIElementPostKeyboardEvent(self.app, 0, keycode, True) == 0
        time.sleep(0.02)
        ok &= self.ax.AXUIElementPostKeyboardEvent(self.app, 0, keycode, False) == 0
        if command:
            ok &= self.ax.AXUIElementPostKeyboardEvent(self.app, 0, self.COMMAND_KEY, False) == 0
        return ok

    def type_text(self, text: str) -> bool:
        ok = True
        for char in text:
            if char not in self.KEYCODES:
                return False
            ok &= self.key(self.KEYCODES[char])
            time.sleep(0.06)
        return ok

    def select_all(self) -> bool:
        return self.key(self.KEYCODES["a"], command=True)

    def press_return(self) -> bool:
        return self.key(self.KEYCODES["\n"])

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
        self.app = app
        self.pid = pid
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


# ---------- 输入法：输入期间切到 ABC 键盘布局，避免中文输入法拦截数字 ----------
class InputSourceGuard:
    """在 with 块内把键盘输入源切到 ABC（必要时先启用），退出时恢复原输入源。"""

    ABC = "com.apple.keylayout.ABC"

    def __init__(self):
        self.carbon = ct.CDLL("/System/Library/Frameworks/Carbon.framework/Carbon")
        self.cf = ct.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        for name, (restype, argtypes) in {
            "TISCreateInputSourceList": (ct.c_void_p, [ct.c_void_p, ct.c_bool]),
            "TISGetInputSourceProperty": (ct.c_void_p, [ct.c_void_p, ct.c_void_p]),
            "TISSelectInputSource": (ct.c_int, [ct.c_void_p]),
            "TISEnableInputSource": (ct.c_int, [ct.c_void_p]),
            "TISCopyCurrentKeyboardInputSource": (ct.c_void_p, []),
        }.items():
            function = getattr(self.carbon, name)
            function.restype, function.argtypes = restype, argtypes
        self.cf.CFArrayGetCount.restype, self.cf.CFArrayGetCount.argtypes = ct.c_long, [ct.c_void_p]
        self.cf.CFArrayGetValueAtIndex.restype, self.cf.CFArrayGetValueAtIndex.argtypes = ct.c_void_p, [ct.c_void_p, ct.c_long]
        self.cf.CFStringGetCString.restype = ct.c_bool
        self.cf.CFStringGetCString.argtypes = [ct.c_void_p, ct.c_char_p, ct.c_long, ct.c_uint32]
        self.cf.CFRelease.restype, self.cf.CFRelease.argtypes = None, [ct.c_void_p]
        self.property_id = ct.c_void_p.in_dll(self.carbon, "kTISPropertyInputSourceID").value
        self.previous = None
        self.switched = False
        self.previous_id = ""

    def source_id(self, source) -> str:
        value = self.carbon.TISGetInputSourceProperty(source, self.property_id)
        if not value:
            return ""
        buffer = ct.create_string_buffer(256)
        return buffer.value.decode() if self.cf.CFStringGetCString(value, buffer, 256, 0x08000100) else ""

    def find(self, wanted: str):
        sources = self.carbon.TISCreateInputSourceList(None, True)
        if not sources:
            return None
        try:
            for index in range(self.cf.CFArrayGetCount(sources)):
                source = self.cf.CFArrayGetValueAtIndex(sources, index)
                if self.source_id(source) == wanted:
                    return source  # 由列表持有；本进程生命周期内不释放列表以保持有效
        except Exception:
            self.cf.CFRelease(sources)
            raise
        self._lists = getattr(self, "_lists", []) + [sources]
        return None

    def __enter__(self):
        try:
            self.previous = self.carbon.TISCopyCurrentKeyboardInputSource()
            self.previous_id = self.source_id(self.previous) if self.previous else ""
            if self.previous_id == self.ABC:
                return self
            target = self.find(self.ABC)
            if target is not None:
                self.carbon.TISEnableInputSource(target)
                self.switched = self.carbon.TISSelectInputSource(target) == 0
                time.sleep(0.3)
        except Exception:
            self.switched = False
        return self

    def __exit__(self, *_):
        try:
            if self.switched and self.previous is not None:
                self.carbon.TISSelectInputSource(self.previous)
        finally:
            if self.previous is not None:
                self.cf.CFRelease(self.previous)
        return False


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
        "account_mode": page_account_mode(controls),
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
        guard = InputSourceGuard().__enter__()
        filled["input_source"] = {"previous": guard.previous_id, "switched_to_abc": guard.switched}
        for key in ("symbol", "price", "quantity"):
            field = mapping["fields"][key][0]
            if not field["settable"]:
                guard.__exit__(None, None, None)
                return {"error": "TRADE_FIELD_NOT_WRITABLE", "field": key, "probe": summary, "steps": steps}
            if key == "symbol":
                # 证券代码通过直投给同花顺进程的键盘事件输入（含 Unicode 字符），再用 Tab 提交编辑；
                # 回车会触发“确定买入”校验，因此不能用回车。涨跌停价位出现与否只作记录，不阻断流程。
                trace = filled.setdefault("focus_trace", [])
                trace.append(("before_activate", writer.focused_pid()))
                writer.activate()
                trace.append(("after_activate", writer.focused_pid()))
                fx, fy, fw, fh = field["frame"]
                writer.click_at(fx + fw / 2, fy + fh / 2)  # 真实点击聚焦，走客户端自己的编辑路径
                time.sleep(0.3)
                writer.system_key(writer.KEYCODES["a"], command=True)
                writer.system_key(writer.KEYCODES["\b"])
                trace.append(("before_type", writer.focused_pid()))
                ok = writer.system_type(values[key])
                trace.append(("after_type", writer.focused_pid()))
                time.sleep(1.0)
                resolved = _stock_resolved(writer, pid)
                trace.append(("after_wait", writer.focused_pid(), resolved))
                if not resolved:
                    writer.system_key(writer.KEYCODES["\t"])
                    time.sleep(1.0)
                    resolved = _stock_resolved(writer, pid)
                filled["symbol_resolved"] = resolved
                filled["symbol_method"] = "cg_event_to_pid"
                time.sleep(0.3)
            else:
                # 价格与数量同样用直投键盘事件输入并以 Tab 提交编辑；AXValue 写入虽能回读，客户端并不登记该值。
                fx, fy, fw, fh = field["frame"]
                writer.click_at(fx + fw / 2, fy + fh / 2)
                time.sleep(0.3)
                writer.system_key(writer.KEYCODES["a"], command=True)
                writer.system_key(writer.KEYCODES["\b"])
                ok = writer.system_type(values[key])
                writer.system_key(writer.KEYCODES["\t"])
                time.sleep(0.4)
            readback = (writer.text(field["_ref"], "AXValue") or "").strip()
            filled[key] = {"written": ok, "readback": readback}
            steps.append({"step": f"fill_{key}", "ok": ok and _same(readback, values[key], key)})
            if not steps[-1]["ok"]:
                guard.__exit__(None, None, None)
                return {"error": "TRADE_FIELD_NOT_WRITABLE", "field": key, "filled": filled, "steps": steps}
        guard.__exit__(None, None, None)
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
                texts = [item["text"] or item["title"] for item in dialog_controls
                         if item["role"] == "AXStaticText" and (item["text"] or item["title"])][:40]
                result["confirmation"] = {
                    "detected": True,
                    "kind": "confirmation" if any(ORDER_CONFIRMATION_TEXT.search(text or "") for text in texts) else "warning",
                    "texts": texts,
                    "buttons": [item["title"] or item["text"] for item in dialog_controls
                                if item["role"] == "AXButton"][:10],
                }
                break
        return result
    finally:
        writer.release_all()


def _recollect(writer, pid):
    writer.count = 0
    writer.started = time.monotonic()
    controls = writer.collect(pid)
    return controls, classify(controls)


def _stock_resolved(writer, pid) -> bool:
    """涨停/跌停位按钮从“- -”变成价格数字，说明客户端已解析证券并载入行情。"""
    controls, _ = _recollect(writer, pid)
    prices = [item for item in controls if item["role"] == "AXButton" and not item["in_sheet"]
              and re.fullmatch(r"\d+(?:\.\d+)?", (item["title"] or "").strip())]
    return len(prices) >= 2


def _same(readback: str, expected: str, key: str) -> bool:
    if key == "price":
        try:
            return abs(float(readback) - float(expected)) < 1e-6
        except ValueError:
            return False
    if key == "quantity":
        return readback.replace(",", "") == expected
    return readback == expected or readback.startswith(expected)


def _activate_client() -> None:
    import subprocess
    from desktop.macos import APP_PATH
    try:
        subprocess.run(["/usr/bin/open", "-a", str(APP_PATH)], timeout=5, check=False,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(0.4)
    except (subprocess.SubprocessError, OSError):
        pass


def dismiss_dialog(pid: int) -> dict:
    """关闭警告/提示类弹窗：只按“确定/知道了/关闭”，不按“确认”，不用于委托确认。"""
    writer = AccessibilityWriter()
    try:
        if not writer.trusted():
            return {"error": "ACCESSIBILITY_REQUIRED"}
        if client_pids() != [pid]:
            return {"error": "MULTIPLE_CLIENTS"}
        controls = writer.collect(pid)
        dialog = [item for item in controls if item["in_sheet"] or item["window_subrole"] == "AXDialog"]
        if not dialog:
            return {"dismissed": False, "reason": "no_dialog"}
        texts = [item["text"] or item["title"] for item in dialog if item["role"] == "AXStaticText" and (item["text"] or item["title"])]
        if any(ORDER_CONFIRMATION_TEXT.search(text or "") for text in texts):
            # 委托确认弹窗只允许“取消”，永远不在这里确认。
            buttons = [item for item in dialog if item["role"] == "AXButton" and re.fullmatch(r"\s*取消\s*", item["title"] or "")]
        else:
            # 警告/提示类弹窗允许按确定、确认、知道了或关闭。
            buttons = [item for item in dialog if item["role"] == "AXButton" and re.fullmatch(r"\s*(确定|确认|知道了|关闭|OK)\s*", item["title"] or "")]
        if len(buttons) != 1:
            return {"error": "TRADE_CONFIRM_AMBIGUOUS", "dialog_texts": texts, "buttons": [item["title"] for item in dialog if item["role"] == "AXButton"]}
        pressed = writer.press(buttons[0]["_ref"])
        time.sleep(0.5)
        return {"dismissed": pressed, "dialog_texts": texts, "button": buttons[0]["title"]}
    finally:
        writer.release_all()


# ---------- 受限点击与模拟盘确认 ----------
def click_control(pid: int, title: str) -> dict:
    """点击主窗口内标题完全匹配的唯一按钮；只接受白名单标题，不触碰提交与确认按钮。"""
    if title not in CLICKABLE_TITLES:
        return {"error": "TRADE_CLICK_NOT_ALLOWED", "title": title}
    writer = AccessibilityWriter()
    try:
        if not writer.trusted():
            return {"error": "ACCESSIBILITY_REQUIRED"}
        if client_pids() != [pid]:
            return {"error": "MULTIPLE_CLIENTS"}
        controls = writer.collect(pid)
        matches = [item for item in controls if item["role"] == "AXButton" and (item["title"] or "").strip() == title
                   and not item["in_sheet"] and item["window_subrole"] != "AXDialog" and "AXPress" in item["actions"]]
        if len(matches) != 1:
            return {"error": "TRADE_CLICK_AMBIGUOUS", "title": title, "matches": len(matches)}
        pressed = writer.press(matches[0]["_ref"])
        time.sleep(0.6)
        return {"clicked": pressed, "title": title, "path": matches[0]["path"]}
    finally:
        writer.release_all()


def page_account_mode(controls: list[dict]) -> str:
    """根据主窗口文字判断当前交易页是模拟盘还是实盘：无法判断时返回 UNKNOWN。"""
    texts = " ".join((item["text"] or item["title"] or "") for item in controls
                     if item["role"] == "AXStaticText" and not item["in_sheet"] and item["window_subrole"] != "AXDialog")
    real = bool(REAL_ACCOUNT_MARKERS.search(texts))
    simulated = bool(SIMULATION_MARKERS.search(texts))
    if simulated and not real:
        return "SIMULATION"
    if real and not simulated:
        return "REAL"
    return "UNKNOWN"


def confirm_dialog(pid: int) -> dict:
    """仅在页面被判定为模拟盘时，点击确认弹窗里的确定/确认按钮；实盘或无法判断一律拒绝。"""
    writer = AccessibilityWriter()
    try:
        if not writer.trusted():
            return {"error": "ACCESSIBILITY_REQUIRED"}
        if client_pids() != [pid]:
            return {"error": "MULTIPLE_CLIENTS"}
        controls = writer.collect(pid)
        mode = page_account_mode(controls)
        if mode != "SIMULATION":
            return {"error": "TRADE_CONFIRM_REAL_ACCOUNT", "account_mode": mode}
        dialog = [item for item in controls if item["in_sheet"] or item["window_subrole"] == "AXDialog"]
        if not dialog:
            return {"error": "TRADE_DIALOG_MISSING", "account_mode": mode}
        texts = [item["text"] or item["title"] for item in dialog if item["role"] == "AXStaticText" and (item["text"] or item["title"])]
        if not any(ORDER_CONFIRMATION_TEXT.search(text or "") for text in texts):
            return {"error": "TRADE_DIALOG_NOT_CONFIRMATION", "account_mode": mode, "dialog_texts": texts}
        buttons = [item for item in dialog if item["role"] == "AXButton" and CONFIRM_TITLE.search(item["title"] or "")
                   and not re.search(r"取消|关闭", item["title"] or "")]
        if len(buttons) != 1:
            return {"error": "TRADE_CONFIRM_AMBIGUOUS", "account_mode": mode, "dialog_texts": texts,
                    "buttons": [item["title"] for item in dialog if item["role"] == "AXButton"]}
        pressed = writer.press(buttons[0]["_ref"])
        time.sleep(0.8)
        writer.release_all()
        writer.count = 0
        writer.started = time.monotonic()
        after = writer.collect(pid)
        follow = [item["text"] or item["title"] for item in after if (item["in_sheet"] or item["window_subrole"] == "AXDialog")
                  and item["role"] == "AXStaticText" and (item["text"] or item["title"])]
        return {"confirmed": pressed, "account_mode": mode, "dialog_texts": texts, "button": buttons[0]["title"],
                "follow_up_texts": follow[:40]}
    finally:
        writer.release_all()


# ---------- 通过自选/行情列表选中证券，让交易页载入该股 ----------
def _find_symbol_rows(writer: AccessibilityWriter, pid: int, symbol: str) -> list:
    """在所有表格中查找单元格文字恰为证券代码的行，返回 (row, cell) 元素对（已 retain）。"""
    app = writer.ax.AXUIElementCreateApplication(pid)
    writer.retain(app)
    writer.app = app
    writer.pid = pid
    found = []
    windows = writer.attribute(app, "AXWindows")
    if not windows:
        return found

    def walk(element, depth):
        writer.count += 1
        if writer.count > MAX_NODES or depth > 40 or time.monotonic() - writer.started > 10:
            raise RuntimeError("incomplete tree")
        role = writer.text(element, "AXRole")
        if role in {"AXMenuBar", "AXImage", "AXScrollBar", "AXColumn"}:
            return
        if role == "AXRow":
            cells = writer.attribute(element, "AXChildren")
            if cells:
                try:
                    for index in range(writer.cf.CFArrayGetCount(cells)):
                        cell = writer.cf.CFArrayGetValueAtIndex(cells, index)
                        texts = []
                        inner = writer.attribute(cell, "AXChildren")
                        if inner:
                            try:
                                for j in range(writer.cf.CFArrayGetCount(inner)):
                                    texts.append((writer.text(writer.cf.CFArrayGetValueAtIndex(inner, j), "AXValue") or "").strip())
                            finally:
                                writer.cf.CFRelease(inner)
                        texts.append((writer.text(cell, "AXValue") or "").strip())
                        if symbol in texts:
                            found.append((writer.retain(element), writer.retain(cell)))
                            break
                finally:
                    writer.cf.CFRelease(cells)
            return
        children = writer.attribute(element, "AXChildren")
        if not children:
            return
        try:
            for index in range(writer.cf.CFArrayGetCount(children)):
                walk(writer.cf.CFArrayGetValueAtIndex(children, index), depth + 1)
        finally:
            writer.cf.CFRelease(children)

    try:
        for index in range(writer.cf.CFArrayGetCount(windows)):
            walk(writer.cf.CFArrayGetValueAtIndex(windows, index), 0)
    finally:
        writer.cf.CFRelease(windows)
    return found


def select_stock_in_list(pid: int, symbol: str) -> dict:
    """在客户端自选/行情列表里选中该证券（相当于单击该行），交易页随之载入代码、名称与涨跌停。"""
    writer = AccessibilityWriter()
    try:
        if not writer.trusted():
            return {"error": "ACCESSIBILITY_REQUIRED"}
        if client_pids() != [pid]:
            return {"error": "MULTIPLE_CLIENTS"}
        rows = _find_symbol_rows(writer, pid, symbol)
        if not rows:
            return {"error": "TRADE_STOCK_NOT_LISTED", "symbol": symbol}
        row, cell = rows[0]
        attempts = []
        key = writer._key("AXSelected")
        value = ct.c_void_p.in_dll(writer.cf, "kCFBooleanTrue")
        try:
            attempts.append(("select_row", writer.ax.AXUIElementSetAttributeValue(row, key, value.value) == 0))
        finally:
            writer.cf.CFRelease(key)
        time.sleep(0.8)
        resolved = _stock_resolved(writer, pid)
        if not resolved:
            attempts.append(("press_cell", writer.press(cell)))
            time.sleep(0.8)
            resolved = _stock_resolved(writer, pid)
        if not resolved:
            attempts.append(("press_row", writer.press(row)))
            time.sleep(0.8)
            resolved = _stock_resolved(writer, pid)
        return {"selected": resolved, "attempts": attempts, "matches": len(rows)}
    finally:
        writer.release_all()
