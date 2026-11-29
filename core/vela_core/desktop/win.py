"""Windows 后端：UIA 读控件、SendInput 键鼠、mss 截图。

使用标准 Win32 / UIA 接口，已在常见终端安全环境下验证可用。
⚠️ 这个文件还没在 Windows 上跑过（2026-10-26 写的时候只有 Mac），逻辑在 Mac 上用 page_backend 走通。

- 进程按每显示器 DPI 感知运行：UIA 的矩形、SendInput 的坐标、mss 的截图三者都是物理像素，不用换算。
- UIA 一次 FindAllBuildCache 把要的属性批量取回来，不逐个跨进程问（probe 里逐个问，任务栏 300 个控件就要几百毫秒）。
- comtypes 第一次用要生成 UIA 接口文件（几秒）；包在 zip 里写不了时它自己换到 %APPDATA% 下的缓存目录。
- 打字走 KEYEVENTF_UNICODE，不经过输入法；组合键走虚拟键码。
"""

from __future__ import annotations

import ctypes
import os
import sys
import time
from ctypes import wintypes

from .backend import Control, Rect, Window

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

ULONG_PTR = ctypes.c_size_t


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD), ("wParamH", wintypes.WORD)]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]


user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
user32.SendInput.restype = wintypes.UINT
WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
user32.GetForegroundWindow.restype = wintypes.HWND
user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
user32.MapVirtualKeyW.argtypes = [wintypes.UINT, wintypes.UINT]
user32.MapVirtualKeyW.restype = wintypes.UINT
kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]

# 鼠标
_MOVE, _ABS, _VDESK = 0x0001, 0x8000, 0x4000
_BTN = {"left": (0x0002, 0x0004), "right": (0x0008, 0x0010)}
_WHEEL = 0x0800
# 键盘
_KEYUP, _UNICODE, _EXT = 0x0002, 0x0004, 0x0001
_MODS = {"ctrl": 0x11, "control": 0x11, "shift": 0x10, "alt": 0x12, "win": 0x5B}
_KEYS = {"enter": 0x0D, "return": 0x0D, "tab": 0x09, "esc": 0x1B, "escape": 0x1B, "backspace": 0x08,
         "delete": 0x2E, "del": 0x2E, "space": 0x20, "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27,
         "home": 0x24, "end": 0x23, "pageup": 0x21, "pgup": 0x21, "pagedown": 0x22, "pgdn": 0x22, "insert": 0x2D,
         "menu": 0x5D, "apps": 0x5D}
_KEYS.update({f"f{i}": 0x6F + i for i in range(1, 13)})
_EXTENDED = {0x26, 0x28, 0x25, 0x27, 0x24, 0x23, 0x21, 0x22, 0x2D, 0x2E, 0x5D}

# UIA
_T_DESC = 4
P_RECT, P_CTYPE, P_NAME, P_FOCUS, P_FOCUSABLE, P_ENABLED, P_OFFSCREEN = 30001, 30003, 30005, 30008, 30009, 30010, 30022
P_HAS_VALUE, P_HAS_TOGGLE, P_HAS_INVOKE = 30043, 30041, 30031
P_VALUE, P_READONLY, P_TOGGLE = 30045, 30046, 30086
P_HAS_TEXT, PAT_TEXT = 30040, 10014
_KIND = {50000: "按钮", 50031: "按钮", 50002: "勾选框", 50003: "下拉框", 50004: "输入框", 50005: "链接",
         50007: "列表项", 50011: "菜单项", 50013: "单选框", 50015: "滑块", 50016: "数字框", 50019: "页签",
         50024: "树节点", 50029: "单元格", 50035: "表头", 50001: "日历"}
_TEXT_KIND = {50020: "文字", 50006: "图片", 50017: "状态栏"}


class LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]


kernel32.GetTickCount.restype = wintypes.DWORD
user32.GetLastInputInfo.argtypes = [ctypes.POINTER(LASTINPUTINFO)]
_last_send = [0]  # 最后一次 SendInput 时的 GetTickCount：系统记的「最后一次输入」也算上了我们自己注入的


def _send(inputs: list[INPUT]) -> int:
    arr = (INPUT * len(inputs))(*inputs)
    try:
        return user32.SendInput(len(inputs), arr, ctypes.sizeof(INPUT))
    finally:
        _last_send[0] = kernel32.GetTickCount()


def _kb(vk: int, up: bool = False) -> INPUT:
    flags = (_KEYUP if up else 0) | (_EXT if vk in _EXTENDED else 0)
    return INPUT(type=1, ki=KEYBDINPUT(vk, user32.MapVirtualKeyW(vk, 0), flags, 0, 0))


class WinBackend:
    def __init__(self) -> None:
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:  # noqa: BLE001 — 已经设过，或系统太老
            try:
                user32.SetProcessDPIAware()
            except Exception:  # noqa: BLE001
                pass
        sys.coinit_flags = 0  # 本线程是专用线程，按多线程套间初始化 COM；必须在 import comtypes 之前
        import comtypes.client

        comtypes.client.GetModule("UIAutomationCore.dll")
        from comtypes.gen.UIAutomationClient import CUIAutomation, IUIAutomation

        self.uia = comtypes.client.CreateObject(CUIAutomation, interface=IUIAutomation)
        cr = self.uia.CreateCacheRequest()
        for p in (P_RECT, P_CTYPE, P_NAME, P_FOCUS, P_FOCUSABLE, P_ENABLED, P_HAS_VALUE, P_HAS_TOGGLE, P_HAS_INVOKE,
                  P_VALUE, P_READONLY, P_TOGGLE, P_HAS_TEXT):
            cr.AddProperty(p)
        self.cache = cr
        self.cond = self.uia.CreateAndCondition(self.uia.ControlViewCondition,
                                                self.uia.CreatePropertyCondition(P_OFFSCREEN, False))
        self.own = {os.getpid(), os.getppid()}  # 核心自己和 Electron 主进程：自己的窗口不给模型操作
        self._mss = None

    # ---- 窗口 ----
    def _pid(self, h) -> int:
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(h, ctypes.byref(pid))
        return pid.value

    def _proc_name(self, pid: int) -> str:
        h = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(520)
            n = wintypes.DWORD(520)
            if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)):
                return os.path.basename(buf.value)
            return ""
        finally:
            kernel32.CloseHandle(h)

    def _cloaked(self, h) -> bool:
        v = ctypes.c_int(0)
        try:
            ctypes.windll.dwmapi.DwmGetWindowAttribute(h, 14, ctypes.byref(v), ctypes.sizeof(v))  # DWMWA_CLOAKED
        except Exception:  # noqa: BLE001
            return False
        return bool(v.value)

    def _title(self, h) -> str:
        n = user32.GetWindowTextLengthW(h)
        if n <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(n + 1)
        user32.GetWindowTextW(h, buf, n + 1)
        return buf.value

    def _window(self, h) -> Window | None:
        if not h or not user32.IsWindowVisible(h) or self._cloaked(h):
            return None
        if user32.GetWindowLongW(h, -20) & 0x80:  # WS_EX_TOOLWINDOW：浮动工具条、托盘弹窗
            return None
        title = self._title(h)
        pid = self._pid(h)
        if not title or pid in self.own:
            return None
        proc = self._proc_name(pid)
        if proc.lower() in ("vela.exe", "explorer.exe") and title in ("轻舟", "轻舟 · Vela", "Vela", "Program Manager"):
            return None
        return Window(handle=int(h), title=title, process=proc, pid=pid, minimized=bool(user32.IsIconic(h)))

    def windows(self) -> list[Window]:
        out: list[Window] = []

        def cb(h, _l):
            w = self._window(h)
            if w:
                out.append(w)
            return True

        user32.EnumWindows(WNDENUMPROC(cb), 0)
        return out  # EnumWindows 按 Z 序：最前面的在前

    def alive(self, win: Window) -> bool:
        return bool(user32.IsWindow(win.handle) and user32.IsWindowVisible(win.handle))

    def foreground(self) -> Window | None:
        return self._window(user32.GetForegroundWindow())

    def activate(self, win: Window) -> None:
        h = win.handle
        if user32.IsIconic(h):
            user32.ShowWindow(h, 9)  # SW_RESTORE
        if user32.GetForegroundWindow() == h:
            return
        fg = user32.GetForegroundWindow()
        me, other = kernel32.GetCurrentThreadId(), user32.GetWindowThreadProcessId(fg, None)
        attached = bool(other and other != me and user32.AttachThreadInput(me, other, True))
        try:
            user32.BringWindowToTop(h)
            user32.SetForegroundWindow(h)
        finally:
            if attached:
                user32.AttachThreadInput(me, other, False)
        if user32.GetForegroundWindow() != h:
            # 系统只让「最后有输入的进程」抢前台：先发一个原地不动的鼠标事件，再试一次
            _send([INPUT(type=0, mi=MOUSEINPUT(0, 0, 0, _MOVE, 0, 0))])
            user32.SetForegroundWindow(h)
        for _ in range(10):
            if user32.GetForegroundWindow() == h:
                break
            time.sleep(0.03)

    def _screen(self) -> Rect:
        g = user32.GetSystemMetrics
        return Rect(g(76), g(77), g(78), g(79))

    def window_rect(self, win: Window) -> Rect:
        r = wintypes.RECT()
        try:
            ok = ctypes.windll.dwmapi.DwmGetWindowAttribute(win.handle, 9, ctypes.byref(r), ctypes.sizeof(r)) == 0
        except Exception:  # noqa: BLE001
            ok = False
        if not ok:  # 9 = DWMWA_EXTENDED_FRAME_BOUNDS，不含窗口阴影
            user32.GetWindowRect(win.handle, ctypes.byref(r))
        s = self._screen()
        x0, y0 = max(r.left, s.x), max(r.top, s.y)
        x1, y1 = min(r.right, s.x + s.w), min(r.bottom, s.y + s.h)  # 拖到屏幕外的部分截不到，也点不到
        return Rect(x0, y0, max(x1 - x0, 0), max(y1 - y0, 0))

    # ---- 控件 ----
    def controls(self, win: Window, limit: int) -> list[Control]:
        root = self.uia.ElementFromHandle(win.handle)
        arr = root.FindAllBuildCache(_T_DESC, self.cond, self.cache)
        wr = self.window_rect(win)
        out: list[Control] = []
        for i in range(min(arr.Length, limit * 3)):
            el = arr.GetElement(i)
            try:
                c = self._control(el, wr)
            except Exception:  # noqa: BLE001 — 个别控件读属性失败，跳过
                continue
            if c:
                out.append(c)
                if len(out) >= limit:
                    break
        return out

    def _control(self, el, wr: Rect) -> Control | None:
        ct = int(el.GetCachedPropertyValue(P_CTYPE) or 0)
        name = _s(el.GetCachedPropertyValue(P_NAME))
        b = el.CachedBoundingRectangle
        x0, y0, x1, y1 = max(b.left, wr.x), max(b.top, wr.y), min(b.right, wr.x + wr.w), min(b.bottom, wr.y + wr.h)
        if x1 - x0 < 2 or y1 - y0 < 2:
            return None
        rect = Rect(x0, y0, x1 - x0, y1 - y0)
        has_value = bool(el.GetCachedPropertyValue(P_HAS_VALUE))
        has_toggle = bool(el.GetCachedPropertyValue(P_HAS_TOGGLE))
        kind = _KIND.get(ct)
        if kind is None and ct == 50030 and has_value and not el.GetCachedPropertyValue(P_READONLY):
            kind = "输入框"  # 可编辑的文档区（记事本、富文本编辑框）
        if kind is None and ct == 50025 and name and (el.GetCachedPropertyValue(P_HAS_INVOKE) or el.GetCachedPropertyValue(P_FOCUSABLE)):
            kind = "按钮"  # 自定义控件：能点、有名字的当按钮
        if kind is None:
            tk = _TEXT_KIND.get(ct)
            if tk and name:
                return Control(kind=tk, name=name, rect=rect, interactive=False, ref=el)
            return None
        value = _s(el.GetCachedPropertyValue(P_VALUE)) if has_value else ""
        if kind == "输入框" and not has_value and el.GetCachedPropertyValue(P_HAS_TEXT):
            value = _doc_text(el)  # 写字板、Word 这类富文本框只有 TextPattern：不读的话打完字核对不了打进去没有
        if kind == "输入框" and has_value and el.GetCachedPropertyValue(P_READONLY):
            kind = "输入框（只读）"
        checked = None
        if has_toggle and kind in ("勾选框", "单选框", "按钮", "菜单项", "列表项", "树节点"):
            st = el.GetCachedPropertyValue(P_TOGGLE)
            checked = bool(st == 1) if isinstance(st, int) else None
        return Control(kind=kind, name=name, rect=rect, value=value, ref=el,
                       enabled=bool(el.GetCachedPropertyValue(P_ENABLED)), checked=checked,
                       focused=bool(el.GetCachedPropertyValue(P_FOCUS)))

    def control_rect(self, c: Control) -> Rect:
        try:
            b = c.ref.CurrentBoundingRectangle
            if el_offscreen(c.ref):
                return Rect(0, 0, 0, 0)
            return Rect(b.left, b.top, b.right - b.left, b.bottom - b.top)
        except Exception:  # noqa: BLE001 — 控件已经没了
            return Rect(0, 0, 0, 0)

    def focus(self, c: Control) -> bool:
        try:
            c.ref.SetFocus()
            return True
        except Exception:  # noqa: BLE001
            return False

    # ---- 截图 / 键鼠 ----
    def screenshot(self, rect: Rect):
        from PIL import Image

        if self._mss is None:
            import mss

            self._mss = mss.MSS() if hasattr(mss, "MSS") else mss.mss()
        shot = self._mss.grab({"left": rect.x, "top": rect.y, "width": max(rect.w, 1), "height": max(rect.h, 1)})
        return Image.frombytes("RGB", shot.size, shot.rgb)

    def _abs(self, x: int, y: int) -> tuple[int, int]:
        s = self._screen()
        return ((x - s.x) * 65535) // max(s.w - 1, 1), ((y - s.y) * 65535) // max(s.h - 1, 1)

    def click(self, x: int, y: int, *, button: str = "left", double: bool = False) -> None:
        ax, ay = self._abs(x, y)
        f = _MOVE | _ABS | _VDESK
        down, up = _BTN[button]
        _send([INPUT(type=0, mi=MOUSEINPUT(ax, ay, 0, f, 0, 0))])
        time.sleep(0.05)
        for i in range(2 if double else 1):
            _send([INPUT(type=0, mi=MOUSEINPUT(ax, ay, 0, down | f, 0, 0)),
                   INPUT(type=0, mi=MOUSEINPUT(ax, ay, 0, up | f, 0, 0))])
            if double and i == 0:
                time.sleep(0.06)

    def type_text(self, text: str) -> None:
        seq: list[INPUT] = []
        for ch in text.replace("\r\n", "\n"):
            if ch == "\n":
                seq += [_kb(0x0D), _kb(0x0D, True)]
                continue
            if ch == "\t":
                seq += [_kb(0x09), _kb(0x09, True)]
                continue
            units = ch.encode("utf-16-le")
            for i in range(0, len(units), 2):
                cu = int.from_bytes(units[i:i + 2], "little")
                seq.append(INPUT(type=1, ki=KEYBDINPUT(0, cu, _UNICODE, 0, 0)))
                seq.append(INPUT(type=1, ki=KEYBDINPUT(0, cu, _UNICODE | _KEYUP, 0, 0)))
        for i in range(0, len(seq), 80):  # 分批发：老软件一次吃几百个事件会丢字
            _send(seq[i:i + 80])
            time.sleep(0.02)

    def key(self, combo: str) -> None:
        parts = [p.strip().lower() for p in combo.replace(" ", "").split("+") if p.strip()]
        if not parts:
            raise LookupError("没说按哪个键")
        mods, main = parts[:-1], parts[-1]
        vks = []
        for m in mods:
            if m not in _MODS:
                raise LookupError(f"不认识的组合键「{combo}」：修饰键只认 Ctrl / Shift / Alt / Win")
            vks.append(_MODS[m])
        if main in _KEYS:
            vk = _KEYS[main]
        elif main in _MODS:
            vk = _MODS[main]
        elif len(main) == 1 and main.isascii() and main.isalnum():
            vk = ord(main.upper())
        else:
            raise LookupError(f"不认识的键「{combo}」。认得的：Enter、Tab、Esc、Backspace、Delete、Space、方向键、"
                              "Home、End、PageUp、PageDown、F1–F12、字母、数字，可加 Ctrl / Shift / Alt 组合。")
        seq = [_kb(v) for v in vks] + [_kb(vk), _kb(vk, True)] + [_kb(v, True) for v in reversed(vks)]
        _send(seq)

    def scroll(self, x: int, y: int, clicks: int) -> None:
        ax, ay = self._abs(x, y)
        f = _MOVE | _ABS | _VDESK
        _send([INPUT(type=0, mi=MOUSEINPUT(ax, ay, 0, f, 0, 0))])
        time.sleep(0.03)
        _send([INPUT(type=0, mi=MOUSEINPUT(0, 0, (clicks * 120) & 0xFFFFFFFF, _WHEEL, 0, 0))])

    def user_input_age(self) -> float | None:
        """用户在我们最后一次注入之后动过键鼠的话，返回离那次有几秒；没动过返回 None。

        GetLastInputInfo 不分键盘鼠标、也不分谁注入的，所以拿它和我们自己最后一次 SendInput 的时刻比：晚于那次的就是用户。
        鼠标只是挪了一下也算（Windows 上分不出来，不装低级键盘钩子——那是键盘记录器的特征，杀软会报）。
        """
        lii = LASTINPUTINFO(ctypes.sizeof(LASTINPUTINFO), 0)
        if not user32.GetLastInputInfo(ctypes.byref(lii)):
            return None
        later = (lii.dwTime - _last_send[0]) & 0xFFFFFFFF  # GetTickCount 49 天回绕一次，按无符号差算
        if later > 0x7FFFFFFF or later <= 100:
            return None  # 不晚于我们自己那次（GetTickCount 约 16 毫秒一跳，留 100 毫秒余量）
        return ((kernel32.GetTickCount() - lii.dwTime) & 0xFFFFFFFF) / 1000

    def close(self) -> None:
        if self._mss is not None:
            try:
                self._mss.close()
            except Exception:  # noqa: BLE001
                pass


def el_offscreen(el) -> bool:
    try:
        return bool(el.CurrentIsOffscreen)
    except Exception:  # noqa: BLE001
        return False


def _s(v) -> str:
    return v.strip() if isinstance(v, str) else ""


def _doc_text(el, cap: int = 300) -> str:
    """富文本框的正文开头（跨进程现取，只对没有 ValuePattern 的输入框调）。"""
    try:
        from comtypes.gen.UIAutomationClient import IUIAutomationTextPattern

        tp = el.GetCurrentPattern(PAT_TEXT).QueryInterface(IUIAutomationTextPattern)
        return _s(tp.DocumentRange.GetText(cap)).replace("\r", "\n")
    except Exception:  # noqa: BLE001
        return ""
