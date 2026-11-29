"""桌面通道的状态：当前操作的窗口、上一次给模型的控件编号、截图到屏幕的坐标换算。

后端（UIA 的 COM 对象、Playwright 页面）只能在创建它的线程里用，所以所有操作排进一个专用线程，
同 BrowserService。
"""

from __future__ import annotations

import hashlib
import io
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Callable

from .backend import Backend, Control, Rect, Window

MAX_MARKS = 150  # 编号上限：再多截图上的数字就叠成一片，清单也太长
MAX_TEXTS = 80  # 不编号的文字（标签、合计、提示）最多带几条
LISTING_CAP = 9000
SHOT_MAX_W = 1280
USER_QUIET = 1.0  # 用户停手多久才接着动键鼠
USER_WAIT_CAP = 5.0  # 最多等多久：用户一直在用也得接着做，只是不在他按键的那一下抢过来


class DesktopService:
    def __init__(self, factory: Callable[[], Backend]):
        self._factory = factory
        self._b: Backend | None = None
        self._ex = ThreadPoolExecutor(1, thread_name_prefix="nx-desktop")
        self.win: Window | None = None
        self.listed: list[Window] = []  # desktop_windows 最近一次列出来的，按编号取
        self.marks: list[Control] = []  # 编号 n = 下标 + 1
        self.origin = (0, 0)  # 截图左上角在屏幕上的位置
        self.shot_size: tuple[int, int] | None = None  # 截图时窗口的宽高：变了截图坐标就对不上
        self.scale = 1.0  # 截图像素 / 屏幕像素
        self.sig = ""  # 上一次看到的界面指纹：操作之后没变要跟模型明说
        self.allowed: set[str] = set()  # 用户点过「可以，开始吧」的对话

    # ---- 线程调度 ----
    def call(self, fn, *args, timeout: float = 90):
        return self._ex.submit(fn, *args).result(timeout=timeout)

    @property
    def backend(self) -> Backend:
        if self._b is None:
            self._b = self._factory()
        return self._b

    def close(self) -> None:
        def _close():
            closer = getattr(self._b, "close", None)
            if closer:
                closer()

        try:
            self.call(_close, timeout=10)
        except Exception:  # noqa: BLE001
            pass
        self._ex.shutdown(wait=False)

    # ---- 下面这些只在专用线程里调用 ----
    def list_windows(self) -> list[Window]:
        self.listed = [w for w in self.backend.windows() if w.title.strip()]
        return self.listed

    def pick(self, which: str) -> Window:
        which = which.strip()
        if which.isdigit():
            wins = self.listed or self.list_windows()
            if 1 <= int(which) <= len(wins):
                return wins[int(which) - 1]
        wins = self.listed or self.list_windows()
        hits = [w for w in wins if which and which.lower() in w.title.lower()]
        if not hits:
            hits = [w for w in self.list_windows() if which and which.lower() in (w.title + " " + w.process).lower()]
        if not hits:
            raise LookupError(f"没有标题里带「{which}」的窗口。先用 desktop_windows 看看开着哪些窗口；要用的软件没开就请用户先打开。")
        return hits[0]

    def follow_foreground(self) -> str:
        """操作之后最前面换了窗口：同一个程序的（弹出的对话框、新开的窗口）接着操作它；别的程序的不碰。

        用户可能趁间隙点开了别的东西（微信、另一份文件）。原来不分程序一律跟过去，下一步就点进了用户的窗口。
        真是刚才这一下打开了别的程序，模型从提示里知道，要操作就用 desktop_look 点名它。
        """
        b = self.backend
        fg = b.foreground()
        if self.win is not None and not b.alive(self.win):
            old = self.win
            if fg is not None and fg.pid == old.pid:
                self.win = fg
                return f"原来的窗口关掉了，现在最前面的是同一个程序的「{fg.title}」，接下来操作它。\n"
            self.win = None
            self.marks = []
            other = f"现在最前面的是另一个程序的窗口「{fg.title}」（可能是用户自己打开的），没有接着操作它。" if fg else ""
            raise LookupError(f"「{old.title}」已经关掉了。{other}用 desktop_windows 看看现在开着哪些窗口。")
        if fg is not None and self.win is not None and fg.handle != self.win.handle:
            if fg.pid == self.win.pid:
                old = self.win.title
                self.win = fg
                return f"最前面换成了窗口「{fg.title}」（可能是「{old}」弹出来的），接下来操作它。\n"
            return (f"最前面出现了另一个程序的窗口「{fg.title}」，可能是用户自己打开的，也可能是刚才这一下打开的。"
                    f"没有去操作它，接下来仍操作「{self.win.title}」（下面的截图可能被它挡住一部分）；"
                    "确实要操作它就用 desktop_look 传它的标题。\n")
        return ""

    def wait_for_user(self) -> float:
        """用户正在按键 / 点鼠标时先等他停手，再把窗口提到前面、动键鼠：不然两边的字会打在一起，焦点也是从他手里抢的。"""
        age_fn = getattr(self.backend, "user_input_age", None)
        if age_fn is None:
            return 0.0
        start = time.monotonic()
        while True:
            try:
                age = age_fn()
            except Exception:  # noqa: BLE001 — 查不到就不等
                return 0.0
            waited = time.monotonic() - start
            if age is None or age >= USER_QUIET or waited >= USER_WAIT_CAP:
                return waited
            time.sleep(min(USER_QUIET - age, USER_WAIT_CAP - waited) + 0.05)

    def look(self, vision: bool, prefix: str = "", after_action: bool = False) -> tuple[str, list[bytes]]:
        b = self.backend
        if self.win is None:
            raise LookupError("还没选要操作的窗口：先用 desktop_windows 列出窗口，再用 desktop_look 打开其中一个。")
        rect = b.window_rect(self.win)
        ctrls = b.controls(self.win, limit=600)
        inter = [c for c in ctrls if c.interactive and not c.rect.empty]
        self.marks = inter[:MAX_MARKS]
        listing = self._listing(ctrls)
        images: list[bytes] = []
        thumb = ""
        no_shot = ""
        if vision:
            try:
                img = b.screenshot(rect)
            except PermissionError as e:  # Mac 没给屏幕录制权限：编号照样能用，只是不带截图
                img, no_shot = None, str(e)
            if img is not None:
                thumb = _thumb_sig(img)
                images.append(self._marked(img, rect))
        shot = bool(images)
        sig = hashlib.sha1((listing + thumb).encode("utf-8", "replace")).hexdigest()[:12]
        same = after_action and sig == self.sig
        self.sig = sig
        head = f"窗口「{self.win.title}」" + (f"（{self.win.process}）" if self.win.process else "") + f"，{rect.w}×{rect.h}。"
        if same:
            head = "界面看起来没有变化（控件和画面都和操作前一样）。" + head
        if not self.marks:
            head += ("\n这个窗口读不到可操作的控件（可能是自绘界面、老系统或远程桌面）。"
                     + ("只能按截图坐标操作：desktop_click 传 x、y（截图里的像素位置）。" if shot
                        else "没有截图可看，没法按截图操作这个窗口，如实告诉用户。" if no_shot
                        else "当前模型看不了图片，没法按截图操作这个窗口，如实告诉用户。"))
        elif shot:
            head += "截图见随后的图片，红色数字是控件编号，和下面的清单对应；优先按编号操作。"
        head += no_shot
        return prefix + head + ("\n" + listing if listing else ""), images

    def _listing(self, ctrls: list[Control]) -> str:
        num = {id(c): i + 1 for i, c in enumerate(self.marks)}
        lines: list[str] = []
        texts = 0
        for c in ctrls:
            n = num.get(id(c))
            if n is None:
                if c.interactive or texts >= MAX_TEXTS or not c.name.strip():
                    continue
                texts += 1
                lines.append(f"     {c.kind}「{_short(c.name)}」")
                continue
            s = f"[{n}] {c.kind}「{_short(c.name)}」"
            if c.value and c.value != c.name:
                s += f" = {_short(c.value, 60)}"
            if c.checked is not None:
                s += " ☑ 已勾选" if c.checked else " ☐ 未勾选"
            if not c.enabled:
                s += "（不可用）"
            if c.focused:
                s += " ← 当前焦点"
            lines.append(s)
        out = "\n".join(lines)
        if len(out) > LISTING_CAP:
            out = out[:LISTING_CAP] + "\n…[控件太多，后面截断了；需要的控件没列出来就先滚动或点进具体页面]"
        hidden = sum(1 for c in ctrls if c.interactive and not c.rect.empty) - len(self.marks)
        if hidden > 0:
            out += f"\n（还有 {hidden} 个控件没编号，窗口里东西太多；缩小范围再看。）"
        return out

    def _marked(self, img, rect: Rect) -> bytes:
        from PIL import ImageDraw, ImageFont

        img = img.convert("RGB")
        self.origin = (rect.x, rect.y)
        self.shot_size = (rect.w, rect.h)
        # 截图像素 / 屏幕坐标：Windows 两者一样大；Mac 的 Retina 截图是 2 倍。先压到 SHOT_MAX_W 以内再算
        target = min(img.width, SHOT_MAX_W)
        if img.width != target:
            img = img.resize((target, max(1, round(img.height * target / img.width))))
        self.scale = target / max(rect.w, 1)
        d = ImageDraw.Draw(img)
        try:
            font = ImageFont.load_default(size=12)
        except TypeError:  # 老版本 Pillow
            font = ImageFont.load_default()
        for i, c in enumerate(self.marks, 1):
            x = (c.rect.x - rect.x) * self.scale
            y = (c.rect.y - rect.y) * self.scale
            d.rectangle([x, y, x + c.rect.w * self.scale, y + c.rect.h * self.scale], outline=(225, 17, 17), width=1)
            label = str(i)
            tw = d.textlength(label, font=font)
            ty = max(y - 13, 0)
            d.rectangle([x, ty, x + tw + 4, ty + 13], fill=(225, 17, 17))
            d.text((x + 2, ty), label, fill=(255, 255, 255), font=font)
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=80)
        return buf.getvalue()

    def to_screen(self, x: float, y: float) -> tuple[int, int]:
        """截图像素 → 屏幕坐标。"""
        return round(self.origin[0] + x / self.scale), round(self.origin[1] + y / self.scale)

    def mark(self, n: int) -> Control:
        if not self.marks:
            raise LookupError("还没有控件编号：先用 desktop_look 看一下窗口。")
        if not 1 <= n <= len(self.marks):
            raise LookupError(f"没有编号 [{n}]。编号每次看窗口都会重排，用最近一次清单里的编号。")
        return self.marks[n - 1]

    def mark_at(self, sx: int, sy: int) -> Control | None:
        """屏幕上这个点落在哪个控件里（取最小的那个），确认卡据此说出要点的是什么。"""
        hits = [c for c in self.marks if c.rect.contains(sx, sy)]
        return min(hits, key=lambda c: c.rect.w * c.rect.h) if hits else None


def _short(s: str, n: int = 40) -> str:
    s = " ".join((s or "").split())
    return s if len(s) <= n else s[: n - 1] + "…"


def _thumb_sig(img) -> str:
    """画面的粗指纹：缩成 24×24 灰度再量化，光标闪烁、抗锯齿这类细微差别不算变化。"""
    t = img.convert("L").resize((24, 24))
    return bytes(p // 24 for p in (t.get_flattened_data() if hasattr(t, 'get_flattened_data') else t.getdata())).hex()
