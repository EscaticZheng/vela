"""浏览器通道：用 Playwright 驱动本机已装的浏览器（Windows 上是 Edge，其次 Chrome），窗口是看得见的。

- 独立的登录资料目录（数据目录下 browser_profile/）：用户在里面登录一次 OA，下次还在；不碰用户平时用的浏览器资料。
- Playwright 的同步接口只能在启动它的那个线程里用，所以所有操作都排进一个专用线程。
- 页面角上挂一个「轻舟 正在操作这个页面」的标记，挂在 <html> 下、对读屏隐藏，不进页面快照。
- 页面弹出的 alert 直接确定；confirm / prompt 只有在用户刚点头的那次操作之后才确定，否则取消并告诉模型。
- 登录交给用户（handoff_*）：被程序接管的浏览器网页里能看出来（navigator.webdriver，开着调试端口就是 true，
  浏览器自己标的），知乎这类网站据此把登录判成机器人（客户 10-29 报 10001）。登录时先关掉接管的浏览器，用同一份
  登录资料按平常的方式（不带调试端口）把它重新打开，用户登好、点「登录好了」或关掉窗口，再接回来、回到原来那页。
  不去藏这个标记：那是专门躲网站的机器人检测。
- 嵌入模式（外壳给了 VELA_PANE）：浏览器就是应用窗口右边的窗格（app/pane.js），Playwright 经外壳的 CDP 端点驱动它。
  用户直接在窗格里登录、过人机验证，不用关掉再重开；网站也看不到自动化启动参数带来的 navigator.webdriver。
  下载由外壳存进「下载」文件夹，这里去外壳那儿取。没有 VELA_PANE（单独跑核心、测试）或 VELA_BROWSER=external 时
  照旧开一个外部的 Edge / Chrome。
- 网页上下载的文件存进这台电脑的「下载」文件夹（重名加序号，不覆盖）。Playwright 默认把下载放在临时目录、浏览器一关就删，
  所以要在浏览器线程里接住 download 事件、save_as 到下载文件夹，再告诉模型存在哪。
"""

from __future__ import annotations

import json
import os
import signal
import urllib.request
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .scope import known_folders, unique_path as _unique

SNAPSHOT_CAP = 12_000
_BADGE_JS = r"""
(() => {
  const add = () => {
    if (!document.documentElement || document.getElementById('__vela_badge')) return;
    const b = document.createElement('div');
    b.id = '__vela_badge';
    b.setAttribute('aria-hidden', 'true');
    b.textContent = '轻舟 正在操作这个页面';
    b.style.cssText = 'position:fixed;right:12px;bottom:12px;z-index:2147483647;pointer-events:none;' +
      'background:#00746d;color:#fefdfb;font:600 12px/1 system-ui,"Microsoft YaHei",sans-serif;' +
      'padding:7px 10px;border-radius:999px;box-shadow:0 4px 12px rgba(0,0,0,.18);opacity:.92';
    document.documentElement.appendChild(b);
  };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', add); else add();
})();
"""


class BrowserUnavailable(RuntimeError):
    pass


class BrowserService:
    def __init__(self, profile_dir: Path, headless: bool | None = None, downloads_dir: Path | None = None):
        self.profile_dir = profile_dir
        self.downloads_dir = downloads_dir or known_folders()["downloads"]
        self._pending_downloads: list = []
        self.saved: list[Path] = []  # 存好、还没并进本轮可处理文件的下载
        self.headless = headless if headless is not None else os.environ.get("VELA_BROWSER_HEADLESS") == "1"
        self._ex = ThreadPoolExecutor(1, thread_name_prefix="nx-browser")
        self._pw = None
        self._ctx = None
        self._page = None
        self._dialogs: list[str] = []
        self._approved_until = 0.0
        self.channel = ""
        self.last_title = ""
        self.ref_names: dict[str, str] = {}  # 最近一次快照里 ref → 元素名字（确认卡按真名判断，见 web_tools._label）
        self._handoff: subprocess.Popen | None = None
        self._resume_url = ""
        self._lock = threading.Lock()
        self.pane = "" if os.environ.get("VELA_BROWSER") == "external" else os.environ.get("VELA_PANE", "")
        self._browser = None  # 嵌入模式下 connect_over_cdp 得到的那个
        self._handoff_pane = False
        self._pane_seq = 0  # 外壳那边的下载记录取到第几条了

    @property
    def embedded(self) -> bool:
        return bool(self.pane)

    def _pane_get(self, path: str, data: bytes | None = None) -> dict:
        base = self.pane.replace("ws://", "http://", 1)
        req = urllib.request.Request(f"{base}/{path}", data=data, method="POST" if data is not None else "GET")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # 回环地址，不走代理
        with opener.open(req, timeout=10) as r:
            return json.loads(r.read() or b"{}")

    # ---- 线程调度 ----
    def call(self, fn, *args, timeout: float = 120):
        return self._ex.submit(fn, *args).result(timeout=timeout)

    def approve_next_dialog(self, seconds: float = 15) -> None:
        self._approved_until = time.time() + seconds

    def take_dialogs(self) -> list[str]:
        out, self._dialogs = self._dialogs, []
        return out

    def take_saved(self) -> list[Path]:
        out, self.saved = self.saved, []
        return out

    # ---- 下面这些只在浏览器线程里调用 ----
    def page(self):
        self._ensure()
        if self._page is None or self._page.is_closed():
            alive = [p for p in self._ctx.pages if not p.is_closed()]
            self._page = alive[-1] if alive else self._ctx.new_page()
        if self._resume_url:  # 用户刚登录完：回到交出去时那一页
            url, self._resume_url = self._resume_url, ""
            try:
                self._page.goto(url, wait_until="domcontentloaded", timeout=30_000)
            except Exception:  # noqa: BLE001 — 回不去就停在新标签页，模型看了快照自己再开
                pass
        return self._page

    # ---- 登录交给用户 ----
    def handoff_start(self, url: str = "") -> str:
        """关掉被接管的浏览器，用同一份资料按平常方式打开 url（不给就用当前那页）。返回打开的网址。
        嵌入模式：给了别的网址先打开那一页，再断开 CDP、让外壳把窗格的调试器松开并重新载入这页，然后展开窗格。
        调试器挂着网页看得出来（爱企查弹「请关闭浏览器调试窗口」，11-03 用户报），所以交给用户时要真松开，
        和外部浏览器那边「关掉、按平常方式重开」是一个意思；用户点「好了」后下次用到浏览器再连上。"""
        if self.embedded:
            page = self.page()
            if url and url.startswith("http") and url != page.url:
                try:
                    page.goto(url, wait_until="domcontentloaded", timeout=30_000)
                except Exception:  # noqa: BLE001 — 打不开也照样交给用户，他看得见是什么情况
                    pass
            shown = page.url
            self._disconnect_pane()
            self._handoff_pane = True
            try:
                self._pane_get("release", b"{}")
            except Exception:  # noqa: BLE001 — 外壳没应：窗格照样在，用户自己展开也能做
                pass
            return shown
        if not url and self._ctx is not None and self._page is not None and not self._page.is_closed():
            url = self._page.url
        url = url or "about:blank"
        if self._ctx is None:
            self._ensure()  # 要知道用哪个浏览器
        exe = _browser_exe(self.channel, self._pw)
        if not exe:
            raise BrowserUnavailable("找不到浏览器程序，没法单独打开它让你登录。")
        try:
            self._ctx.close()
        except Exception:  # noqa: BLE001
            pass
        self._ctx = self._page = None
        args = [exe, f"--user-data-dir={self.profile_dir}", "--no-first-run", "--no-default-browser-check",
                "--disable-background-mode", url]  # 关了窗口进程就退，不在后台挂着（不然等不到「关掉窗口」）
        flags = subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0
        # 刚关掉的那个浏览器可能还没把资料目录放开：这时再开，新进程把网址转交给它就立刻退了，
        # 看起来就像用户关了窗口（10-29 实测）。等锁放开再开；开了马上退的重试一次，还不行就报错
        for attempt in range(2):
            _wait_profile_free(self.profile_dir)
            p = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 creationflags=flags, start_new_session=sys.platform != "win32")
            try:
                p.wait(timeout=2)
            except subprocess.TimeoutExpired:
                break
        else:
            raise BrowserUnavailable("浏览器没能单独打开（可能还有一个浏览器窗口占着登录资料）。")
        self._handoff = p
        self._resume_url = url if url.startswith("http") else ""
        return url

    def _disconnect_pane(self) -> None:
        """只断开和窗格的 CDP 连接（窗格归外壳管，不关它）。"""
        b, self._browser = self._browser, None
        self._ctx = self._page = None
        if b is not None:
            try:
                b.close()
            except Exception:  # noqa: BLE001 — 已经断了
                pass

    def handoff_open(self) -> bool:
        if self.embedded:
            return self._handoff_pane  # 没有窗口可关：等用户在确认卡上点「好了」
        return self._handoff is not None and self._handoff.poll() is None

    def handoff_end(self) -> None:
        """用户说登好了：窗口还开着就正常关掉它（登录状态要写回资料目录，不能硬杀），再等它退出。"""
        self._handoff_pane = False
        p, self._handoff = self._handoff, None
        if p is None or p.poll() is not None:
            return
        try:
            if sys.platform == "win32":  # 不带 /F 的 taskkill = 发关闭消息，和点右上角叉一样
                subprocess.run(["taskkill", "/PID", str(p.pid)], capture_output=True, timeout=10)
            else:
                p.send_signal(signal.SIGTERM)
            p.wait(timeout=15)
        except Exception:  # noqa: BLE001
            try:
                p.kill()
                p.wait(timeout=5)
            except Exception:  # noqa: BLE001
                pass

    def _ensure(self) -> None:
        if self._ctx is not None:
            return
        if self.handoff_open():  # 嵌入模式也不能这时连上：一连调试器又挂回去了，网页又看得出来
            raise BrowserUnavailable("浏览器正交给用户登录，等用户登好再操作。")
        from .pwnode import use_shell_node
        use_shell_node()
        from playwright.sync_api import sync_playwright

        if self._pw is None:
            self._pw = sync_playwright().start()
        if self.embedded:
            try:
                self._browser = self._pw.chromium.connect_over_cdp(self.pane + "/devtools/browser", timeout=15_000)
            except Exception as e:  # noqa: BLE001
                raise BrowserUnavailable(f"接不上应用里的浏览器窗格：{type(e).__name__}") from e
            self.channel = "embedded"
            ctx = self._browser.contexts[0]
            self._browser.on("disconnected", lambda _b: self._on_ctx_close(None))
            ctx.on("page", self._on_page)
            for p in ctx.pages:
                self._wire(p)
            self._ctx = ctx
            return
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        last = None
        for channel in ("msedge", "chrome", None):
            try:
                kw = dict(headless=self.headless, locale="zh-CN", no_viewport=True,
                          args=["--no-first-run", "--no-default-browser-check"])
                if channel:
                    kw["channel"] = channel
                ctx = self._pw.chromium.launch_persistent_context(str(self.profile_dir), **kw)
                self.channel = channel or "chromium"
                break
            except Exception as e:  # noqa: BLE001 — 这个渠道没装，试下一个
                last = e
        else:
            raise BrowserUnavailable("打不开浏览器：这台电脑上没找到 Edge 或 Chrome。") from last
        ctx.add_init_script(_BADGE_JS)
        ctx.on("page", self._on_page)
        ctx.on("close", self._on_ctx_close)  # 用户把浏览器窗口关了：下次用到时重新起
        for p in ctx.pages:
            self._wire(p)
        self._ctx = ctx

    def _on_ctx_close(self, _ctx) -> None:
        self._ctx = None
        self._page = None
        self._browser = None

    def _on_page(self, p) -> None:
        self._wire(p)
        self._page = p  # 点链接弹出的新标签页：接下来就在它上面操作

    def _wire(self, p) -> None:
        p.on("dialog", self._on_dialog)
        p.on("download", self._on_download)  # 事件回调里不做阻塞操作，存盘留给 save_downloads
        p.on("close", lambda _p: setattr(self, "_page", None) if self._page is _p else None)

    def _on_download(self, d) -> None:
        self._pending_downloads.append(d)

    def _on_dialog(self, d) -> None:
        msg = (d.message or "").strip()
        if d.type == "alert" or d.type == "beforeunload":
            self._dialogs.append(f"页面弹出提示「{msg}」，已点确定")
            d.accept()
        elif time.time() < self._approved_until:
            self._dialogs.append(f"页面问「{msg}」，用户刚同意过这次操作，已点确定")
            d.accept()
        else:
            self._dialogs.append(f"页面问「{msg}」，已点取消（用户没同意过这个操作）")
            d.dismiss()

    def _pane_downloads(self) -> list[dict]:
        try:
            return self._pane_get(f"downloads?since={self._pane_seq}").get("downloads") or []
        except Exception:  # noqa: BLE001
            return []

    def wait_for_download(self, page, ms: int) -> bool:
        """点了下载链接：服务器响应头回来才触发 download 事件，多等一会儿，别让模型以为什么都没发生。返回等到了没有。"""
        waited = 0
        while waited < ms:
            if self._pending_downloads or (self.embedded and self._pane_downloads()):
                return True
            page.wait_for_timeout(250)
            waited += 250
        return False

    def save_downloads(self) -> list[str]:
        """把已触发的下载存进下载文件夹，返回给模型看的说明。等文件下完才返回。"""
        if self.embedded:
            return self._save_pane_downloads()
        notes = []
        while self._pending_downloads:
            d = self._pending_downloads.pop(0)
            name = d.suggested_filename or "下载的文件"
            try:
                self.downloads_dir.mkdir(parents=True, exist_ok=True)
                dest = _unique(self.downloads_dir / name)
                d.save_as(str(dest))
            except Exception as e:  # noqa: BLE001
                why = ""
                try:
                    why = d.failure() or ""
                except Exception:  # noqa: BLE001
                    pass
                notes.append(f"下载「{name}」失败：{why or type(e).__name__}")
                continue
            self.saved.append(dest)
            notes.append(f"已下载「{dest.name}」（{_size(dest)}），存在 {dest}")
        return notes

    def _save_pane_downloads(self, timeout: float = 590) -> list[str]:
        """外壳已经把文件存进下载文件夹了：等这几个下完，报给模型。"""
        notes = []
        end = time.time() + timeout
        recs = self._pane_downloads()
        while any(r.get("state") == "progressing" for r in recs) and time.time() < end:
            time.sleep(0.5)
            recs = self._pane_downloads()
        for r in recs:
            self._pane_seq = max(self._pane_seq, int(r.get("seq") or 0))
            dest = Path(str(r.get("path") or ""))
            name = r.get("name") or dest.name or "下载的文件"
            if r.get("state") == "completed" and dest.is_file():
                self.saved.append(dest)
                notes.append(f"已下载「{dest.name}」（{_size(dest)}），存在 {dest}")
            elif r.get("state") == "progressing":
                notes.append(f"「{name}」还在下载，等了很久没下完")
            else:
                notes.append(f"下载「{name}」失败：{r.get('state')}")
        return notes

    def close(self) -> None:
        def _close():
            try:
                if self._browser:  # 嵌入模式：只断开，窗格归外壳管
                    self._browser.close()
                elif self._ctx:
                    self._ctx.close()
                if self._pw:
                    self._pw.stop()
            except Exception:  # noqa: BLE001
                pass
            self._ctx = self._pw = self._page = self._browser = None

        try:
            self.call(_close, timeout=10)
        except Exception:  # noqa: BLE001
            pass
        self._ex.shutdown(wait=False)


def _wait_profile_free(profile: Path, timeout: float = 10) -> None:
    """Chromium 用资料目录里的锁防两个进程同时用一份资料：Mac / Linux 是 SingletonLock 链接，Windows 是 lockfile。"""
    locks = [profile / "SingletonLock", profile / "lockfile"]
    end = time.time() + timeout
    while time.time() < end:
        if not any(os.path.lexists(x) for x in locks):
            return
        if sys.platform == "win32":
            try:  # Windows 上锁文件在进程退出前删不掉；删得掉就是没人占着
                (profile / "lockfile").unlink(missing_ok=True)
                return
            except OSError:
                pass
        time.sleep(0.2)


def _browser_exe(channel: str, pw) -> str:
    """Playwright 的 channel 对应的浏览器程序。Playwright 自己不暴露这个路径，按各系统的默认安装位置找。"""
    if channel in ("", "chromium"):
        try:
            return pw.chromium.executable_path if pw else ""
        except Exception:  # noqa: BLE001
            return ""
    if sys.platform == "darwin":
        app = {"msedge": "Microsoft Edge", "chrome": "Google Chrome"}.get(channel, "")
        cands = [Path(f"/Applications/{app}.app/Contents/MacOS/{app}"), Path.home() / f"Applications/{app}.app/Contents/MacOS/{app}"]
    elif sys.platform == "win32":
        rel = {"msedge": r"Microsoft\Edge\Application\msedge.exe", "chrome": r"Google\Chrome\Application\chrome.exe"}.get(channel, "")
        roots = [os.environ.get(k, "") for k in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA")]
        cands = [Path(r) / rel for r in roots if r]
    else:
        cands = [Path(p) for p in {"msedge": ["/usr/bin/microsoft-edge"], "chrome": ["/usr/bin/google-chrome"]}.get(channel, [])]
    return next((str(c) for c in cands if c.is_file()), "")


def _size(p: Path) -> str:
    n = p.stat().st_size
    return f"{n / 1048576:.1f} MB" if n >= 1048576 else f"{max(1, n // 1024)} KB"
