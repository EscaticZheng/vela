"""代码模式：用看不见的浏览器打开本机页面，把「跑起来是什么样」交给模型。

做网页应用时模型最常见的失败不是代码写不出来，而是写完没看过：脚本一行报错整页白屏，回复里照样说「已完成」。
这里一次给齐：控制台报错、页面报错、加载失败的请求、页面结构（无障碍树）、截图（模型能看图时）。
可以先做几步操作（点按钮、填表）再看，验证交互而不只是首屏。

只开本机地址和打开的文件夹里的 .html：对外网站在聊天模式的浏览器里操作，这里不当通用浏览器用。
和聊天模式那个看得见的浏览器分开：那个带用户的登录资料，这个每次都是干净的、无头的。

这台电脑上没有 Edge / Chrome（Mac 版不带 Chromium，很多 Mac 只有 Safari）：改用应用右边的浏览器窗格看
（经 BrowserService 那条连接，在它的线程里做）。用户在应用里就能看到模型在看什么，不会再有模型自己找
safaridriver、编 WKWebView 截图程序、窗口一个个弹到屏幕上（11-09 客户反馈）。文件夹里的 .html 窗格开不了
file:，经 page_server 给一个本机地址。窗格的宽度就是窗格当时的宽度，viewport 参数不起作用。
"""

from __future__ import annotations

import re
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlparse

from . import aria

SNAPSHOT_CAP = 8000
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "0.0.0.0", "::1", "[::1]"}
_VIEWPORTS = {"desktop": {"width": 1280, "height": 800}, "mobile": {"width": 390, "height": 844}}


class PageCheckUnavailable(RuntimeError):
    pass


def is_local_url(url: str) -> bool:
    u = urlparse(url)
    return u.scheme in ("http", "https") and (u.hostname or "") in _LOCAL_HOSTS


class PageChecker:
    def __init__(self, browser=None) -> None:
        self._ex = ThreadPoolExecutor(1, thread_name_prefix="nx-pagecheck")
        self._pw = None
        self._browser = None
        self._lock = threading.Lock()
        self.pane_browser = browser  # BrowserService：嵌入模式（有 VELA_PANE）时没有 Edge / Chrome 就借它的窗格
        self.via_pane = False

    def check(self, url: str, actions: list[dict], viewport: str, shot: bool, timeout: float = 90,
              root: Path | None = None) -> dict:
        """root：url 是 file: 时它所在的打开的文件夹（改用窗格看时据此给本机地址，页面里的 ../ 链接才走得通）。"""
        if not self.via_pane:
            try:
                return self._ex.submit(self._check, url, actions, viewport, shot).result(timeout=timeout)
            except PageCheckUnavailable:
                if not getattr(self.pane_browser, "embedded", False):
                    raise
                self.via_pane = True
        if url.startswith("file:"):
            from urllib.request import url2pathname

            from .page_server import SERVER
            url = SERVER.url_for(Path(url2pathname(urlparse(url).path)), root)
        return self.pane_browser.call(self._check_pane, url, actions, shot, timeout=timeout)

    def _check_pane(self, url: str, actions: list[dict], shot: bool) -> dict:
        from .browser import BrowserUnavailable

        b = self.pane_browser
        try:
            page = b.page()
        except BrowserUnavailable as e:
            raise PageCheckUnavailable(str(e)) from e
        b.take_dialogs()  # 之前聊天模式留下的不算这次的
        console, errors, failed, detach = _listen(page)
        try:
            out = _visit(page, url, actions, shot)
            try:
                out["pane_width"] = page.evaluate("window.innerWidth")
            except Exception:  # noqa: BLE001
                pass
        finally:
            detach()
        # 弹框由 BrowserService 统一应付（alert 确定；confirm 没经用户点头就取消），这里照它记下的报
        out.update(console=console[:20], errors=errors[:10], failed=failed[:15], dialogs=b.take_dialogs()[:10], via="pane")
        return out

    def _ensure(self):
        if self._browser is not None and self._browser.is_connected():
            return self._browser
        from .pwnode import use_shell_node
        use_shell_node()
        from playwright.sync_api import sync_playwright

        if self._pw is None:
            self._pw = sync_playwright().start()
        last = None
        for channel in (None, "msedge", "chrome"):  # 打包带的 chromium 优先；客户机上一般只有 Edge
            try:
                kw = {"headless": True}
                if channel:
                    kw["channel"] = channel
                self._browser = self._pw.chromium.launch(**kw)
                return self._browser
            except Exception as e:  # noqa: BLE001 — 这个渠道没有，试下一个
                last = e
        raise PageCheckUnavailable("打不开浏览器：这台电脑上没找到 Edge 或 Chrome。") from last

    def _check(self, url: str, actions: list[dict], viewport: str, shot: bool) -> dict:
        b = self._ensure()
        ctx = b.new_context(viewport=_VIEWPORTS.get(viewport, _VIEWPORTS["desktop"]), locale="zh-CN",
                            ignore_https_errors=True)  # 本机开发服务器的证书都是自签的
        page = ctx.new_page()
        console, errors, failed, _ = _listen(page)
        dialogs = []

        def on_dialog(d):
            dialogs.append(f"{d.type}：{d.message}"[:200])
            d.accept()

        page.on("dialog", on_dialog)
        out: dict = {"url": url, "steps": []}
        try:
            out = _visit(page, url, actions, shot)
        finally:
            out.update(console=console[:20], errors=errors[:10], failed=failed[:15], dialogs=dialogs[:10])
            ctx.close()
        return out

    def close(self) -> None:
        def _close():
            try:
                if self._browser:
                    self._browser.close()
                if self._pw:
                    self._pw.stop()
            except Exception:  # noqa: BLE001
                pass
            self._browser = self._pw = None

        try:
            self._ex.submit(_close).result(timeout=10)
        except Exception:  # noqa: BLE001
            pass
        self._ex.shutdown(wait=False)


def _listen(page):
    """收控制台报错、页面报错、失败的请求。返回三个列表和一个摘掉监听的函数（窗格那一页之后还要接着用）。"""
    console, errors, failed = [], [], []
    hs = [("console", lambda m: m.type in ("error", "warning") and console.append(f"[{m.type}] {m.text}"[:400])),
          ("pageerror", lambda e: errors.append(str(e)[:600])),
          ("requestfailed", lambda r: failed.append(f"{r.method} {r.url} — {r.failure or '失败'}"[:300])),
          ("response", lambda r: r.status >= 400 and failed.append(f"{r.request.method} {r.url} — HTTP {r.status}"[:300]))]
    for ev, fn in hs:
        page.on(ev, fn)

    def detach():
        for ev, fn in hs:
            try:
                page.remove_listener(ev, fn)
            except Exception:  # noqa: BLE001
                pass

    return console, errors, failed, detach


def _visit(page, url: str, actions: list[dict], shot: bool) -> dict:
    """打开、按顺序做操作、读结构、截图。无头浏览器和窗格共用。"""
    out: dict = {"url": url, "steps": []}
    try:
        resp = page.goto(url, wait_until="load", timeout=20_000)
        out["status"] = resp.status if resp else None
    except Exception as e:  # noqa: BLE001
        out["load_error"] = _short(e)
        return out
    _settle(page)
    _snap(page)
    for i, act in enumerate(actions[:15]):
        try:
            out["steps"].append(f"{i + 1}. {_do(page, act)}")
        except Exception as e:  # noqa: BLE001
            out["steps"].append(f"{i + 1}. 失败：{_describe(act)} — {_short(e)}")
            break
        _settle(page)
        _snap(page)
    out["title"] = page.title()
    out["final_url"] = page.url
    try:
        tree, _ = aria.compact(_snap(page, strict=True))
    except Exception as e:  # noqa: BLE001
        tree = f"（读不到页面结构：{_short(e)}）"
    out["tree"] = tree if len(tree) <= SNAPSHOT_CAP else tree[:SNAPSHOT_CAP] + "\n…[页面太长，后面截断了]"
    if shot:
        # 截图失败不能连累前面读到的结构和报错：Win11 上头一次起 Edge 时
        # captureScreenshot 报过一次 Unable to capture screenshot（10-27，重跑即好），重试一次，还不行就不带图
        # 带无限动画的独立 .svg / 页面用默认 30 秒超时会干等一分钟：单次限时 10 秒，重试时停掉动画并只截视口
        for i in range(2):
            try:
                kw = {"type": "jpeg", "quality": 70, "timeout": 10_000,
                      "full_page": False if i else _short_page(page)}
                if i:
                    kw["animations"] = "disabled"
                out["png"] = page.screenshot(**kw)
                break
            except Exception as e:  # noqa: BLE001
                out["shot_error"] = _short(e)
                page.wait_for_timeout(500)
        if out.get("png"):
            out.pop("shot_error", None)
    return out


def _short(e: Exception) -> str:
    return (str(e).splitlines() or [type(e).__name__])[0][:300]


def _short_page(page) -> bool:
    try:
        h = page.evaluate("document.documentElement.scrollHeight || 0")
        return bool(h) and h <= 3000
    except Exception:  # noqa: BLE001
        return False


def _settle(page) -> None:
    try:
        page.wait_for_load_state("networkidle", timeout=3000)
    except Exception:  # noqa: BLE001 — 有轮询 / 长连接的页面永远等不到 networkidle
        pass
    page.wait_for_timeout(300)


def _snap(page, strict: bool = False) -> str:
    """ai 模式的页面结构：能操作的元素带 ref（含 div + onclick 这种没角色的），见 aria.py。

    ⚠️ 每次检查都是新开的页面，ref 是这一页里按「第几次拍结构时第一次见到」依次编号的。所以加载完、
    每步操作后都拍一次——下一次调用前面的操作照抄、新操作追加在后面时，拍的时机一样、编号也就一样，
    上一次结果里的 ref 在这一次照样指得到同一个元素。"""
    try:
        sel = "body" if page.evaluate("Boolean(document.body)") else ":root"
        return page.locator(sel).aria_snapshot(timeout=8000, mode="ai")
    except Exception:  # noqa: BLE001
        if strict:
            raise
        return ""


_REF = re.compile(r"^\[?(?:ref=)?(e\d+)\]?$")


def _locate(page, act: dict):
    if act.get("ref"):
        m = _REF.match(str(act["ref"]).strip())
        if not m:
            raise ValueError(f"ref 写成页面结构里 [ref=e12] 的 e12，「{act['ref']}」不对")
        loc = page.locator(f"aria-ref={m.group(1)}")
        try:
            n = loc.count()
        except Exception:  # noqa: BLE001
            n = 0
        if n == 0:
            raise ValueError(f"找不到 ref {m.group(1)}：ref 来自上一次 check_page 的结果，要沿用就让前面的操作和那次一模一样、"
                             "新操作追加在后面；页面改过就先不带操作看一次拿新的 ref")
        return loc.first
    if act.get("selector"):
        return page.locator(act["selector"]).first
    if act.get("role"):
        return page.get_by_role(act["role"], name=act.get("name") or None).first
    if act.get("text"):
        return page.get_by_text(act["text"]).first
    if act.get("label"):
        return page.get_by_label(act["label"]).first
    raise ValueError("要给 ref、selector、role（+name）、text 或 label 之一")


def _describe(act: dict) -> str:
    what = (f"[ref={act['ref']}]" if act.get("ref") else "") or act.get("selector") or (f"{act.get('role')}「{act.get('name') or ''}」" if act.get("role") else "") \
        or act.get("text") or act.get("label") or ""
    return f"{act.get('do', '?')} {what}".strip()


def _do(page, act: dict) -> str:
    do = act.get("do")
    if do == "wait":
        page.wait_for_timeout(min(int(act.get("ms") or 500), 10_000))
        return f"等了 {act.get('ms') or 500} 毫秒"
    if do == "goto":
        page.goto(act["url"], wait_until="load", timeout=20_000)
        return f"打开 {act['url']}"
    if do == "press" and not any(act.get(k) for k in ("ref", "selector", "role", "text", "label")):
        page.keyboard.press(act["key"])
        return f"按了 {act['key']}"
    loc = _locate(page, act)
    if do == "click":
        loc.click(timeout=5000)
    elif do == "fill":
        loc.fill(str(act.get("value", "")), timeout=5000)
    elif do == "select":
        loc.select_option(str(act.get("value", "")), timeout=5000)
    elif do == "check":
        loc.check(timeout=5000)
    elif do == "press":
        loc.press(act["key"], timeout=5000)
    else:
        raise ValueError(f"不认识的操作 {do}（click / fill / select / check / press / wait / goto）")
    return _describe(act) + (f" = {act.get('value')}" if do in ("fill", "select") else "")


def file_url(p: Path) -> str:
    return p.resolve().as_uri()
