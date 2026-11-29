"""Mac 后端：辅助功能接口（AX）读控件、CGEvent 键鼠、CGWindowListCreateImage 截图（不行就 screencapture）。

- 坐标一律是全局「点」（左上角为主显示器原点），AX 的位置、CGEvent 的坐标同一套；截图是 Retina 的 2 倍像素，
  由 service 按截图宽 / 窗口宽换算，这里不管。
- 要两项系统权限，授给的是 Vela（核心是它起的子进程，算在它头上；开发时算在终端头上）：
  辅助功能（读控件、动键鼠，没有就整组用不了）、屏幕录制（截图，没有就只按编号操作、不带截图）。
  ⚠️ 没做苹果签名，每个新版本的签名都不同，而系统按 bundle id 存授权、连旧签名一起存：升级后列表里照样勾着，
  校验却对不上（tccd：Failed to match existing code requirement）。在设置里「−」删掉再「+」加回来**不会**换掉旧签名
  （10-27 实测），只有 tccutil reset 能清。所以没权限时先 reset 自己那条，再让系统重新弹框。
- 每个 AX 调用都可能卡在一个没响应的程序上：全局消息超时设成 1.5 秒；读控件再限节点数和总时长。
- 打字走 CGEventKeyboardSetUnicodeString，不经键位；但中文输入法开着时它会截走按键进组字框，
  所以打字前临时切到英文键盘布局、打完切回去。
- 「Ctrl」按 ⌘ 处理：模型照 Windows 习惯说 Ctrl+A / Ctrl+C / Ctrl+S，在 Mac 上要的就是 ⌘。
"""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import tempfile
import time

import objc
import Quartz
from ApplicationServices import (
    AXIsProcessTrusted,
    AXIsProcessTrustedWithOptions,
    AXUIElementCopyAttributeValue,
    AXUIElementCopyMultipleAttributeValues,
    AXUIElementCreateApplication,
    AXUIElementCreateSystemWide,
    AXUIElementGetPid,
    AXUIElementGetTypeID,
    AXUIElementIsAttributeSettable,
    AXUIElementPerformAction,
    AXUIElementSetAttributeValue,
    AXUIElementSetMessagingTimeout,
    AXValueGetType,
    AXValueGetTypeID,
    AXValueGetValue,
    kAXTrustedCheckOptionPrompt,
    kAXValueAXErrorType,
    kAXValueCGPointType,
    kAXValueCGSizeType,
)
from CoreFoundation import CFEqual, CFGetTypeID

from .backend import Control, Rect, Window

AX_TIMEOUT = 1.5
WALK_MAX_NODES = 4000
WALK_MAX_SECONDS = 4.0

_PERM_AX = ("Vela 还没有「辅助功能」权限，读不了别的软件的界面、也动不了鼠标键盘。"
            "已经打开了 系统设置 → 隐私与安全性 → 辅助功能：请用户打开 Vela 旁边的开关，打开后直接再试，不用重开 Vela。")
# 和 app/build-mac.sh 的 --app-bundle-id 一致
_BUNDLE_ID = "com.vela.desktop"
_PERM_SCREEN = ("（没有「屏幕录制」权限，这次没带截图，只能按编号操作。已经打开了 系统设置 → 隐私与安全性 → 屏幕与系统录音："
                "要截图请用户打开 Vela 旁边的开关；列表里没有 Vela 就点列表下面的「+」，在「应用程序」里选 Vela。"
                "打开后要退出 Vela 再重新打开。）")
_SETTINGS_AX = "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"
_SETTINGS_SCREEN = "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture"

# 窗口：普通窗口和对话框；浮动面板（调色板、工具条）不算，同 Windows 跳过 WS_EX_TOOLWINDOW
_WINDOW_SUBROLES = {"AXStandardWindow", "AXDialog", "AXSystemDialog", None, "AXUnknown"}

_ATTRS = ["AXRole", "AXSubrole", "AXTitle", "AXDescription", "AXValue", "AXPlaceholderValue",
          "AXPosition", "AXSize", "AXEnabled", "AXFocused", "AXChildren"]

_KIND = {"AXButton": "按钮", "AXMenuButton": "按钮", "AXDisclosureTriangle": "按钮", "AXColorWell": "按钮",
         "AXPopUpButton": "下拉框", "AXComboBox": "下拉框", "AXCheckBox": "勾选框", "AXRadioButton": "单选框",
         "AXTextField": "输入框", "AXTextArea": "输入框", "AXLink": "链接", "AXMenuItem": "菜单项",
         "AXMenuBarItem": "菜单项", "AXSlider": "滑块", "AXIncrementor": "数字框", "AXRow": "列表项",
         "AXCell": "单元格", "AXDateField": "输入框", "AXSortButton": "表头"}
_TEXT_KIND = {"AXStaticText": "文字", "AXHeading": "文字", "AXImage": "图片"}
# 标题栏的红黄绿三个按钮、文本编辑这类的正文区，AX 里都没名字：按子角色补一个（Windows 的 UIA 本来就带名字）
_SUBROLE_NAME = {"AXCloseButton": "关闭窗口", "AXDisclosureTriangle": "展开 / 收起", "AXMinimizeButton": "最小化", "AXZoomButton": "缩放窗口",
                 "AXFullScreenButton": "全屏", "AXToolbarButton": "工具栏"}
_NAME_FROM_TEXTS = {"AXRow", "AXCell", "AXButton", "AXLink", "AXMenuItem", "AXRadioButton", "AXCheckBox"}

# 修饰键（CGEvent flag, 键码）。Ctrl 按 ⌘：见文件头
_FLAG_CMD, _FLAG_SHIFT, _FLAG_OPT, _FLAG_CTRL = 0x100000, 0x20000, 0x80000, 0x40000
_MODS = {"ctrl": (_FLAG_CMD, 55), "control": (_FLAG_CMD, 55), "cmd": (_FLAG_CMD, 55), "command": (_FLAG_CMD, 55),
         "⌘": (_FLAG_CMD, 55), "win": (_FLAG_CMD, 55), "meta": (_FLAG_CMD, 55),
         "shift": (_FLAG_SHIFT, 56), "alt": (_FLAG_OPT, 58), "option": (_FLAG_OPT, 58), "opt": (_FLAG_OPT, 58),
         "⌥": (_FLAG_OPT, 58), "realctrl": (_FLAG_CTRL, 59), "⌃": (_FLAG_CTRL, 59)}
_KEYS = {"enter": 36, "return": 36, "tab": 48, "esc": 53, "escape": 53, "backspace": 51, "delete": 117, "del": 117,
         "forwarddelete": 117, "space": 49, "up": 126, "down": 125, "left": 123, "right": 124, "home": 115,
         "end": 119, "pageup": 116, "pgup": 116, "pagedown": 121, "pgdn": 121}
_KEYS.update(dict(zip([f"f{i}" for i in range(1, 13)], [122, 120, 99, 118, 96, 97, 98, 100, 101, 109, 103, 111])))
# 美式键位的键码（与当前输入法无关，键码是物理位置）
_CHAR_KEYS = {**dict(zip("asdfhgzxcv", [0, 1, 2, 3, 4, 5, 6, 7, 8, 9])), "b": 11, "q": 12, "w": 13, "e": 14, "r": 15,
              "y": 16, "t": 17, "1": 18, "2": 19, "3": 20, "4": 21, "6": 22, "5": 23, "=": 24, "9": 25, "7": 26,
              "-": 27, "8": 28, "0": 29, "]": 30, "o": 31, "u": 32, "[": 33, "i": 34, "p": 35, "l": 37, "j": 38,
              "'": 39, "k": 40, ";": 41, "\\": 42, ",": 43, "/": 44, "n": 45, "m": 46, ".": 47, "`": 50}


def _ok(v) -> bool:
    """AX 多属性读取里取不到的属性是一个 AXError 类型的 AXValue，不是 None。"""
    if v is None:
        return False
    try:
        return not (CFGetTypeID(v) == AXValueGetTypeID() and AXValueGetType(v) == kAXValueAXErrorType)
    except Exception:  # noqa: BLE001
        return True


def _get(el, attr):
    try:
        err, v = AXUIElementCopyAttributeValue(el, attr, None)
    except Exception:  # noqa: BLE001
        return None
    return v if err == 0 and _ok(v) else None


def _multi(el, attrs: list[str]) -> dict:
    try:
        err, vals = AXUIElementCopyMultipleAttributeValues(el, attrs, 0, None)
    except Exception:  # noqa: BLE001
        return {}
    if err != 0 or vals is None:
        return {}
    return {a: v for a, v in zip(attrs, vals) if _ok(v)}


def _point(v) -> tuple[float, float] | None:
    try:
        ok, p = AXValueGetValue(v, kAXValueCGPointType, None)
        return (p.x, p.y) if ok else None
    except Exception:  # noqa: BLE001
        return None


def _size(v) -> tuple[float, float] | None:
    try:
        ok, s = AXValueGetValue(v, kAXValueCGSizeType, None)
        return (s.width, s.height) if ok else None
    except Exception:  # noqa: BLE001
        return None


def _rect(pos, size) -> Rect | None:
    p, s = (_point(pos) if pos is not None else None), (_size(size) if size is not None else None)
    if p is None or s is None:
        return None
    return Rect(round(p[0]), round(p[1]), round(s[0]), round(s[1]))


def _s(v) -> str:
    if v is None:
        return ""
    if isinstance(v, str):
        return v.strip()
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return str(v)
    return ""


def _is_ax(v) -> bool:
    try:
        return CFGetTypeID(v) == AXUIElementGetTypeID()
    except Exception:  # noqa: BLE001
        return False


# ---- 输入法：打字前切到英文键盘布局（Carbon 的 TIS，pyobjc 没包，走 ctypes） ----
class _InputSource:
    def __init__(self) -> None:
        self.ok = False
        try:
            carbon = ctypes.CDLL("/System/Library/Frameworks/Carbon.framework/Carbon")
            cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
            self._cur = carbon.TISCopyCurrentKeyboardInputSource
            self._ascii = carbon.TISCopyCurrentASCIICapableKeyboardInputSource
            self._select = carbon.TISSelectInputSource
            for f in (self._cur, self._ascii):
                f.restype = ctypes.c_void_p
                f.argtypes = []
            self._select.argtypes = [ctypes.c_void_p]
            self._select.restype = ctypes.c_int32
            self._eq = cf.CFEqual
            self._eq.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            self._eq.restype = ctypes.c_bool
            self._release = cf.CFRelease
            self._release.argtypes = [ctypes.c_void_p]
            self.ok = True
        except (OSError, AttributeError):
            pass

    def to_ascii(self):
        """切到英文布局；返回之后要切回去的原输入法（本来就是英文布局返回 None）。"""
        if not self.ok:
            return None
        cur, asc = self._cur(), self._ascii()
        if not cur or not asc:
            for r in (cur, asc):
                if r:
                    self._release(r)
            return None
        if self._eq(cur, asc):
            self._release(cur)
            self._release(asc)
            return None
        self._select(asc)
        self._release(asc)
        return cur

    def restore(self, prev) -> None:
        if prev:
            self._select(prev)
            self._release(prev)


class MacBackend:
    def __init__(self) -> None:
        if not _trusted():
            _ask_ax_permission()
            raise LookupError(_PERM_AX)
        AXUIElementSetMessagingTimeout(AXUIElementCreateSystemWide(), AX_TIMEOUT)
        self.own = {os.getpid(), os.getppid()}  # 核心自己和 Electron 主进程：自己的窗口不给模型操作
        self._ax: dict[tuple, object] = {}  # Window.handle → AX 窗口元素
        self._names: dict[int, str] = {}  # 进程号 → 程序名（列窗口时取）
        self._ime = _InputSource()
        self._wid_fn = _load_get_window()
        self._last_post = 0.0  # 最后一次发键鼠事件的 time.monotonic()：系统的「距上次输入」也算上了我们自己发的

    # ---- 窗口 ----
    def _handle(self, pid: int, el, fallback: str) -> tuple:
        if self._wid_fn is not None:
            wid = ctypes.c_uint32(0)
            try:
                if self._wid_fn(objc.pyobjc_id(el), ctypes.byref(wid)) == 0 and wid.value:
                    return (pid, wid.value)
            except Exception:  # noqa: BLE001
                pass
        return (pid, fallback)

    def _app_windows(self, pid: int, proc: str) -> list[Window]:
        app = AXUIElementCreateApplication(pid)
        out: list[Window] = []
        for i, el in enumerate(_get(app, "AXWindows") or []):
            a = _multi(el, ["AXTitle", "AXSubrole", "AXMinimized"])
            title = _s(a.get("AXTitle"))
            if not title or a.get("AXSubrole") not in _WINDOW_SUBROLES:
                continue
            h = self._handle(pid, el, f"{i}:{title}")
            self._ax[h] = el
            out.append(Window(handle=h, title=title, process=proc, pid=pid, minimized=bool(a.get("AXMinimized"))))
        return out

    def windows(self) -> list[Window]:
        # 程序的先后按窗口的前后层次（屏幕上最前面的程序在前），最小化了全部窗口的程序排后面
        order: list[int] = []
        names: dict[int, str] = {}
        for opt in (Quartz.kCGWindowListOptionOnScreenOnly, Quartz.kCGWindowListOptionAll):
            info = Quartz.CGWindowListCopyWindowInfo(opt | Quartz.kCGWindowListExcludeDesktopElements,
                                                     Quartz.kCGNullWindowID) or []
            for w in info:
                pid = int(w.get("kCGWindowOwnerPID") or 0)
                if w.get("kCGWindowLayer") != 0 or pid in self.own or pid in names:
                    continue
                names[pid] = str(w.get("kCGWindowOwnerName") or "")
                order.append(pid)
        self._ax.clear()
        self._names.update(names)
        out: list[Window] = []
        for pid in order:
            out += self._app_windows(pid, names[pid])
        return out

    def _el(self, win: Window):
        el = self._ax.get(win.handle)
        if el is None:
            for w in self._app_windows(win.pid, win.process):
                if w.handle == win.handle:
                    return self._ax[w.handle]
        return el

    def alive(self, win: Window) -> bool:
        el = self._el(win)
        return el is not None and _get(el, "AXRole") is not None

    def foreground(self) -> Window | None:
        app = _get(AXUIElementCreateSystemWide(), "AXFocusedApplication")
        if app is None:
            return None
        err, pid = AXUIElementGetPid(app, None)
        if err != 0 or pid in self.own:
            return None
        el = _get(app, "AXFocusedWindow") or _get(app, "AXMainWindow")
        if el is None:
            return None
        title = _s(_get(el, "AXTitle"))
        if not title:
            return None
        proc = self._names.get(pid, "")
        h = self._handle(pid, el, f"fg:{title}")
        self._ax[h] = el
        return Window(handle=h, title=title, process=proc, pid=pid)

    def activate(self, win: Window) -> None:
        el = self._el(win)
        if el is None:
            raise LookupError(f"窗口「{win.title}」已经关掉了。用 desktop_windows 看看现在开着哪些窗口。")
        if _get(el, "AXMinimized"):
            AXUIElementSetAttributeValue(el, "AXMinimized", False)
        app = AXUIElementCreateApplication(win.pid)
        AXUIElementSetAttributeValue(app, "AXFrontmost", True)
        AXUIElementSetAttributeValue(el, "AXMain", True)
        AXUIElementPerformAction(el, "AXRaise")
        for _ in range(15):
            fg = self.foreground()
            if fg is not None and fg.handle == win.handle:
                break
            time.sleep(0.03)

    def _screen(self) -> Rect:
        err, ids, n = Quartz.CGGetActiveDisplayList(16, None, None)
        rs = [Quartz.CGDisplayBounds(i) for i in (ids or [])[:n]] or [Quartz.CGDisplayBounds(Quartz.CGMainDisplayID())]
        x0 = min(r.origin.x for r in rs)
        y0 = min(r.origin.y for r in rs)
        x1 = max(r.origin.x + r.size.width for r in rs)
        y1 = max(r.origin.y + r.size.height for r in rs)
        return Rect(round(x0), round(y0), round(x1 - x0), round(y1 - y0))

    def window_rect(self, win: Window) -> Rect:
        el = self._el(win)
        a = _multi(el, ["AXPosition", "AXSize"]) if el is not None else {}
        r = _rect(a.get("AXPosition"), a.get("AXSize")) or Rect(0, 0, 0, 0)
        s = self._screen()
        x0, y0 = max(r.x, s.x), max(r.y, s.y)
        x1, y1 = min(r.x + r.w, s.x + s.w), min(r.y + r.h, s.y + s.h)  # 拖到屏幕外的部分截不到，也点不到
        return Rect(x0, y0, max(x1 - x0, 0), max(y1 - y0, 0))

    # ---- 控件 ----
    def controls(self, win: Window, limit: int) -> list[Control]:
        root = self._el(win)
        if root is None:
            return []
        wr = self.window_rect(win)
        out: list[Control] = []
        # 焦点问程序要「那一个」焦点元素：元素自己的 AXFocused 不可信（访达列表里每个单元格都报 True）
        budget = {"nodes": 0, "until": time.monotonic() + WALK_MAX_SECONDS,
                  "focus": _get(AXUIElementCreateApplication(win.pid), "AXFocusedUIElement")}
        self._walk(root, wr, out, limit, budget, parent_role="", depth=0)
        return out

    def _walk(self, el, wr: Rect, out: list[Control], limit: int, budget: dict, parent_role: str, depth: int) -> list[str]:
        """先序遍历，返回这棵子树里的文字（没名字的行、单元格、按钮拿它当名字）。"""
        if budget["nodes"] >= WALK_MAX_NODES or time.monotonic() > budget["until"] or depth > 40:
            return []
        budget["nodes"] += 1
        a = _multi(el, _ATTRS)
        if not a:
            return []
        role = a.get("AXRole")
        sub = a.get("AXSubrole")
        r = _rect(a.get("AXPosition"), a.get("AXSize"))
        if r is not None and depth > 0 and r.w > 0 and r.h > 0:
            if r.x >= wr.x + wr.w or r.y >= wr.y + wr.h or r.x + r.w <= wr.x or r.y + r.h <= wr.y:
                return []  # 整块在窗口外（滚走了的内容）：不往下读
        rect = None
        if r is not None:
            x0, y0 = max(r.x, wr.x), max(r.y, wr.y)
            x1, y1 = min(r.x + r.w, wr.x + wr.w), min(r.y + r.h, wr.y + wr.h)
            if x1 - x0 >= 2 and y1 - y0 >= 2:
                rect = Rect(x0, y0, x1 - x0, y1 - y0)

        name = _s(a.get("AXTitle")) or _s(a.get("AXDescription")) or _SUBROLE_NAME.get(sub or role, "")
        value = a.get("AXValue")
        c: Control | None = None
        kind = _KIND.get(role)
        if role == "AXRadioButton" and parent_role == "AXTabGroup":
            kind = "页签"
        if role == "AXRow" and sub == "AXOutlineRow":
            kind = "树节点"
        if role == "AXCell" and parent_role == "AXRow":
            kind = None  # 行已经代表了它的各个单元格（名字是整行的文字），再逐格编号只是重复
        if kind and rect is not None and len(out) < limit:
            checked = None
            sval = ""
            if role in ("AXCheckBox", "AXRadioButton") or kind == "页签":
                checked = bool(value) if isinstance(value, (int, bool)) else None
            elif kind == "输入框":
                if sub == "AXSecureTextField":
                    sval = "（密码，看不到）" if _s(value) else ""
                else:
                    sval = _s(value)
                if not name:
                    name = _s(a.get("AXPlaceholderValue")) or ("正文" if role == "AXTextArea" else "")
                try:
                    err, settable = AXUIElementIsAttributeSettable(el, "AXValue", None)
                    if err == 0 and not settable:
                        kind = "输入框（只读）"
                except Exception:  # noqa: BLE001
                    pass
            elif role in ("AXPopUpButton", "AXComboBox", "AXSlider", "AXIncrementor"):
                sval = _s(value)
            focus = budget["focus"]
            c = Control(kind=kind, name=name, rect=rect, value=sval, ref=el,
                        enabled=a.get("AXEnabled") is not False, checked=checked,
                        focused=focus is not None and bool(CFEqual(focus, el)))
            out.append(c)
        elif role in _TEXT_KIND and rect is not None and len(out) < limit:
            text = _s(value) if role == "AXStaticText" else (name or _s(value))
            if text:
                c = Control(kind=_TEXT_KIND[role], name=text, rect=rect, interactive=False, ref=el)
                out.append(c)

        texts: list[str] = []
        if role in ("AXStaticText", "AXTextField") and _s(value) and sub != "AXSecureTextField":
            texts.append(_s(value))  # 访达列表里文件名是一个输入框（改名用），整行的名字要带上它
        kids = a.get("AXChildren") or []
        start = len(out)
        for k in kids:
            if _is_ax(k):
                texts += self._walk(k, wr, out, limit, budget, role or "", depth + 1)
        if c is not None and c.interactive and not c.name and role in _NAME_FROM_TEXTS and texts:
            c.name = " ".join(texts)[:80]
            # 名字取自子孙文字的，那些文字不再单独列一遍
            absorbed = set(texts)
            out[start:] = [x for x in out[start:] if x.interactive or x.name not in absorbed]
        return texts

    def control_rect(self, c: Control) -> Rect:
        a = _multi(c.ref, ["AXPosition", "AXSize"])
        return _rect(a.get("AXPosition"), a.get("AXSize")) or Rect(0, 0, 0, 0)

    def focus(self, c: Control) -> bool:
        try:
            return AXUIElementSetAttributeValue(c.ref, "AXFocused", True) == 0 and bool(_get(c.ref, "AXFocused"))
        except Exception:  # noqa: BLE001
            return False

    # ---- 截图 / 键鼠 ----
    def screenshot(self, rect: Rect):
        if not Quartz.CGPreflightScreenCaptureAccess():
            _ask_screen_permission()
            raise PermissionError(_PERM_SCREEN)
        img = _cg_capture(rect)
        return img if img is not None else _screencapture(rect)

    def _post(self, ev) -> None:
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
        self._last_post = time.monotonic()

    def user_input_age(self) -> float | None:
        """用户在我们最后一次发事件之后按过键 / 点过鼠标的话，返回离那次有几秒；没有返回 None。

        系统按事件类型记「距上次多久」，我们自己发的也算在里面（10-28 实测），所以和自己最后一次发的时刻比。
        只看按键和鼠标按下：光挪鼠标不算在用电脑。
        """
        now = time.monotonic()
        src = Quartz.kCGEventSourceStateHIDSystemState
        ages = [Quartz.CGEventSourceSecondsSinceLastEventType(src, t)
                for t in (Quartz.kCGEventKeyDown, Quartz.kCGEventLeftMouseDown, Quartz.kCGEventRightMouseDown)]
        age = min(ages)
        return age if now - age > self._last_post + 0.15 else None

    def click(self, x: int, y: int, *, button: str = "left", double: bool = False) -> None:
        p = Quartz.CGPointMake(x, y)
        if button == "right":
            down, up, btn = Quartz.kCGEventRightMouseDown, Quartz.kCGEventRightMouseUp, Quartz.kCGMouseButtonRight
        else:
            down, up, btn = Quartz.kCGEventLeftMouseDown, Quartz.kCGEventLeftMouseUp, Quartz.kCGMouseButtonLeft
        self._post(Quartz.CGEventCreateMouseEvent(None, Quartz.kCGEventMouseMoved, p, btn))
        time.sleep(0.05)
        for n in range(1, (2 if double else 1) + 1):
            for t in (down, up):
                ev = Quartz.CGEventCreateMouseEvent(None, t, p, btn)
                Quartz.CGEventSetIntegerValueField(ev, Quartz.kCGMouseEventClickState, n)
                self._post(ev)
            if double and n == 1:
                time.sleep(0.06)

    def _tap(self, code: int, flags: int = 0) -> None:
        for down in (True, False):
            ev = Quartz.CGEventCreateKeyboardEvent(None, code, down)
            Quartz.CGEventSetFlags(ev, flags)
            self._post(ev)

    def type_text(self, text: str) -> None:
        prev = self._ime.to_ascii()
        try:
            if prev:
                time.sleep(0.05)
            buf = ""

            def flush():
                nonlocal buf
                if buf:
                    _post_unicode(self._post, buf)
                    buf = ""

            for ch in text.replace("\r\n", "\n"):
                if ch in "\n\t":
                    flush()
                    self._tap(36 if ch == "\n" else 48)
                    time.sleep(0.01)
                    continue
                buf += ch
                if len(buf.encode("utf-16-le")) >= 40:  # 一个事件最多带 20 个 UTF-16 码元
                    flush()
                    time.sleep(0.01)
            flush()
        finally:
            if prev:
                time.sleep(0.15)  # 事件是异步进队的：等目标程序吃完再切回输入法
                self._ime.restore(prev)

    def key(self, combo: str) -> None:
        code, flags, mods = parse_combo(combo)
        for m in mods:  # 修饰键自己的按下 / 抬起也发：有的程序只看修饰键事件
            ev = Quartz.CGEventCreateKeyboardEvent(None, m[1], True)
            Quartz.CGEventSetFlags(ev, flags)
            self._post(ev)
        self._tap(code, flags)
        for m in reversed(mods):
            ev = Quartz.CGEventCreateKeyboardEvent(None, m[1], False)
            Quartz.CGEventSetFlags(ev, 0)
            self._post(ev)

    def scroll(self, x: int, y: int, clicks: int) -> None:
        p = Quartz.CGPointMake(x, y)
        self._post(Quartz.CGEventCreateMouseEvent(None, Quartz.kCGEventMouseMoved, p, Quartz.kCGMouseButtonLeft))
        time.sleep(0.03)
        for _ in range(abs(clicks)):  # 一格三行，同 Windows 滚轮一格
            self._post(Quartz.CGEventCreateScrollWheelEvent(None, Quartz.kCGScrollEventUnitLine, 1, 3 if clicks > 0 else -3))
            time.sleep(0.01)

    def close(self) -> None:
        self._ax.clear()


def parse_combo(combo: str) -> tuple[int, int, list[tuple[int, int]]]:
    """「Ctrl+Shift+S」→ (主键键码, 修饰 flag, [(flag, 修饰键键码)…])。认不出来抛 LookupError。"""
    parts = [p.strip().lower() for p in combo.replace(" ", "").split("+") if p.strip()]
    if not parts:
        raise LookupError("没说按哪个键")
    mods, main = parts[:-1], parts[-1]
    flags = 0
    seen: list[tuple[int, int]] = []
    for m in mods:
        if m not in _MODS:
            raise LookupError(f"不认识的组合键「{combo}」：修饰键只认 Ctrl（Mac 上就是 ⌘）/ Cmd / Shift / Alt（Option）")
        if _MODS[m] not in seen:
            seen.append(_MODS[m])
            flags |= _MODS[m][0]
    if main in _KEYS:
        code = _KEYS[main]
    elif main in _CHAR_KEYS:
        code = _CHAR_KEYS[main]
    elif main in _MODS:
        code = _MODS[main][1]
    else:
        raise LookupError(f"不认识的键「{combo}」。认得的：Enter、Tab、Esc、Backspace、Delete、Space、方向键、"
                          "Home、End、PageUp、PageDown、F1–F12、字母、数字，可加 Ctrl（⌘）/ Shift / Alt（Option）组合。")
    return code, flags, seen


def _post_unicode(post, s: str) -> None:
    n = len(s.encode("utf-16-le")) // 2
    for down in (True, False):
        ev = Quartz.CGEventCreateKeyboardEvent(None, 0, down)
        Quartz.CGEventSetFlags(ev, 0)
        Quartz.CGEventKeyboardSetUnicodeString(ev, n, s)
        post(ev)


def _cg_capture(rect: Rect):
    """CGWindowListCreateImage：macOS 15 起标了废弃但仍能用（26 上实测 20 ms）；拿不到就返回 None 走 screencapture。"""
    from PIL import Image

    try:
        img = Quartz.CGWindowListCreateImage(Quartz.CGRectMake(rect.x, rect.y, max(rect.w, 1), max(rect.h, 1)),
                                             Quartz.kCGWindowListOptionOnScreenOnly, Quartz.kCGNullWindowID,
                                             Quartz.kCGWindowImageDefault)
    except Exception:  # noqa: BLE001
        return None
    if img is None:
        return None
    w, h = Quartz.CGImageGetWidth(img), Quartz.CGImageGetHeight(img)
    bpr = Quartz.CGImageGetBytesPerRow(img)
    data = Quartz.CGDataProviderCopyData(Quartz.CGImageGetDataProvider(img))
    if not w or not h or data is None or Quartz.CGImageGetBitsPerPixel(img) != 32:
        return None
    return Image.frombuffer("RGB", (w, h), bytes(data), "raw", "BGRX", bpr, 1)


def _screencapture(rect: Rect):
    from PIL import Image

    fd, path = tempfile.mkstemp(suffix=".png", prefix="nx-shot-")
    os.close(fd)
    try:
        subprocess.run(["/usr/sbin/screencapture", "-x", "-t", "png", "-R", f"{rect.x},{rect.y},{rect.w},{rect.h}", path],
                       check=True, timeout=10, capture_output=True)
        with Image.open(path) as im:
            return im.convert("RGB")
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


def _load_get_window():
    """私有的 _AXUIElementGetWindow：AX 窗口 → 窗口号，拿来当窗口的身份（标题会变）。拿不到就退回按标题认。"""
    try:
        lib = ctypes.CDLL("/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices")
        fn = lib._AXUIElementGetWindow
        fn.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
        fn.restype = ctypes.c_int32
        return fn
    except (OSError, AttributeError):
        return None


def _trusted() -> bool:
    """AXIsProcessTrusted 在没有 run loop 的进程里不会刷新：用户在设置里打开开关后，本进程仍然读到 False，
    要重开 Vela 才变（10-27 装 dmg 实测）。本进程说没有时，起一个子进程重新问：子进程的权限算在 Vela
    头上、读到的是现在的状态；AX 调用本身在调用时由系统校验，不受本进程那份旧值影响。"""
    if AXIsProcessTrusted():
        return True
    try:
        r = subprocess.run([sys.executable, "-c", "from ApplicationServices import AXIsProcessTrusted as t; print(int(t()))"],
                           capture_output=True, text=True, timeout=15)
        return r.stdout.strip() == "1"
    except (OSError, subprocess.SubprocessError):
        return False


_asked = False


def _reset_stale(service: str) -> None:
    """清掉自己那条授权（升级后它带着旧签名，校验不过又换不掉）。只在装好的 Vela 里清：开发时权限算在终端头上。"""
    if not (getattr(sys, "frozen", False) or "/Contents/Resources/" in sys.executable):
        return
    try:
        subprocess.run(["/usr/bin/tccutil", "reset", service, _BUNDLE_ID], capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        pass


_asked_screen = False


def _ask_screen_permission() -> None:
    """进程里只做一次：清旧授权、发一次请求、打开设置页。
    ⚠️ 26 上请求不弹框，多半也不会把 Vela 加进列表：tccd 回「does not allow prompting」，TCC 库里没有这一行，
    从核心、子进程、Electron 主进程（desktopCapturer）发都一样（10-27 装 dmg 实测）。所以靠设置页 + 提示里教用户点「+」。
    另：截图用的是旧接口 CGWindowListCreateImage，macOS 15 起每 30 天弹一次「正请求绕过系统专用窗口选取器」。
    换 ScreenCaptureKit 去不掉——replayd 的 ScreenCaptureApprovals.plist 对 SCK 截图同样计数提醒，只有系统的窗口选取器能免，
    而 agent 截图没法每次让人选（10-27 实测后撤回了 SCK）。"""
    global _asked_screen
    if _asked_screen:
        return
    _asked_screen = True
    _reset_stale("ScreenCapture")
    try:
        subprocess.run([sys.executable, "-c", "import Quartz; Quartz.CGRequestScreenCaptureAccess()"],
                       capture_output=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        Quartz.CGRequestScreenCaptureAccess()
    try:
        subprocess.Popen(["/usr/bin/open", _SETTINGS_SCREEN], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        pass


def _ask_ax_permission() -> None:
    """进程里只问一次：清旧授权 + 从子进程要系统弹框（让 Vela 出现在列表里）+ 打开辅助功能设置页。"""
    global _asked
    if _asked:
        return
    _asked = True
    _reset_stale("Accessibility")
    # 弹框也从子进程发：本进程已经问过一次，reset 之后在本进程里再要弹框，请求根本到不了 tccd（10-27 日志里一条都没有），
    # 列表里也就不会出现 Vela，用户没有开关可开
    try:
        subprocess.run([sys.executable, "-c", "from ApplicationServices import AXIsProcessTrustedWithOptions as t, "
                        "kAXTrustedCheckOptionPrompt as k; t({k: True})"], capture_output=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        try:
            AXIsProcessTrustedWithOptions({kAXTrustedCheckOptionPrompt: True})
        except Exception:  # noqa: BLE001
            pass
    try:
        subprocess.Popen(["/usr/bin/open", _SETTINGS_AX], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        pass
