"""实机自检：不经过模型，直接用桌面工具操作一个记事本（Mac 上是文本编辑），看每一步通不通。

Windows：安装目录里双击 desktop-check.bat。Mac：终端里跑下面这行（用到的权限算在终端头上）。
结果写到桌面「Vela桌面操作自检.txt」，发回来核对。
Windows 只开、只关它自己起的那个记事本，不保存任何文件；Mac 开一个临时文件，最后按 ⌘W 关掉并删掉它。

    python -m vela_core.desktop.smoke
"""

from __future__ import annotations

import platform
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path

from ..changes import TurnChanges
from ..scope import Scope
from ..tools import ToolContext
from .service import DesktopService
from .tools import desktop_tools

MARK = "Vela自检 abc 123"


_MAC = sys.platform == "darwin"


def _wait_window(svc: DesktopService, names: tuple[str, ...], seconds: float) -> bool:
    deadline = time.time() + seconds
    while time.time() < deadline:
        if any(n in w.title for w in svc.call(svc.list_windows) for n in names):
            return True
        time.sleep(0.5)
    return False


def main() -> int:
    if _MAC:
        from .mac import MacBackend as Backend
    else:
        from .win import WinBackend as Backend

    lines: list[str] = []

    def log(s: str) -> None:
        print(s, flush=True)
        lines.append(s)

    svc = DesktopService(Backend)
    svc.allowed.add("smoke")  # 自检不弹确认卡
    tmp = Path(tempfile.gettempdir()) / "vela-smoke"
    tmp.mkdir(parents=True, exist_ok=True)
    ctx = ToolContext(Scope.from_json(None), TurnChanges(tmp), desktop=svc, session_id="smoke", vision=True)
    T = {t.name: t for t in desktop_tools()}
    if _MAC:
        doc = tmp / "vela-smoke.txt"
        doc.write_text("", encoding="utf-8")
        proc = subprocess.Popen(["/usr/bin/open", "-a", "TextEdit", str(doc)])
        names = ("vela-smoke",)
    else:
        # 经 start 起、不直接 Popen：有的机器上记事本本身坏了（10-27 实机：双击 txt 也打不开），
        # 直接 CreateProcess 会一直不返回，自检就成了一个没有任何输出的黑窗口
        quiet = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
        # 输出也不能继承：卡住的 cmd 会一直拿着自检日志的句柄（10-27 实机）
        proc = subprocess.Popen('start "" notepad.exe', shell=True, **quiet)
        names = ("记事本", "Notepad")
    ok = 0
    steps = 0
    try:
        time.sleep(2.5)
        if not _MAC and not _wait_window(svc, names, 5):
            log("记事本没打开（这台电脑上的记事本可能有问题），换写字板测")
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
            proc = subprocess.Popen('start "" wordpad.exe', shell=True, **quiet)
            names = ("写字板", "WordPad")
            _wait_window(svc, names, 8)

        def step(name: str, tool: str, args: dict, want=None, may_fail: bool = False):
            nonlocal ok, steps
            steps += 1
            t0 = time.perf_counter()
            try:
                r = T[tool].run(args, ctx)
                ms = int((time.perf_counter() - t0) * 1000)
                good = (not r.failed or may_fail) and (want is None or want(r.text))
                ok += good
                log(f"[{'通过' if good else '没过'}] {name}（{ms} ms，截图 {len(r.images)} 张）")
                log("    " + r.text[:1500].replace("\n", "\n    "))
                return r
            except Exception:  # noqa: BLE001
                log(f"[出错] {name}\n" + traceback.format_exc())
                return None

        step("列出窗口", "desktop_windows", {}, lambda t: any(n in t for n in names))
        titles = "".join(w.title for w in svc.listed)
        step("打开窗口、读控件、截图", "desktop_look", {"window": next((n for n in names if n in titles), names[0])},
             lambda t: "[1]" in t)
        def body():
            """正文框：每次操作后控件会重排编号（写字板点一下正文，字体框里就多出两个控件），按最新清单重新找。
            取面积最大的输入框——工具栏里的字体名、字号也是输入框。"""
            eds = [(i, c) for i, c in enumerate(svc.marks, 1) if c.kind == "输入框"]
            return max(eds, key=lambda x: x[1].rect.w * x[1].rect.h) if eds else (None, None)

        def body_has(want: str, absent: str = "") -> bool:
            _, c = body()
            v = c.value if c else ""
            # 读不出正文的输入框（value 为空）没法核对：如实算没过，不拿回执里的字凑数
            return bool(v) and want in v and (not absent or absent not in v)

        edit, _ = body()
        log(f"    控件 {len(svc.marks)} 个，正文输入框编号 {edit}")
        if edit:
            step("点正文输入框", "desktop_click", {"n": edit})
            step("输入中英文", "desktop_type", {"n": body()[0], "text": MARK}, lambda t: body_has(MARK))
            step("清空后重新输入", "desktop_type", {"n": body()[0], "text": "第二遍", "replace": True},
                 lambda t: body_has("第二遍", MARK))
            log(f"    正文框里现在是：{(body()[1].value if body()[1] else '')[:60]!r}")
            btn = next((i for i, c in enumerate(svc.marks, 1) if c.kind == "按钮"), None)
            if btn:
                step("往按钮里打字要被拒", "desktop_type", {"n": btn, "text": "x"}, lambda t: "不能往里打字" in t,
                     may_fail=True)
            edit = body()[0]
            step("按键 Ctrl+A", "desktop_key", {"key": "Ctrl+A"})
            step("滚动", "desktop_scroll", {"direction": "down"})
            if _MAC:
                # 关掉之后最前面没有窗口了，工具如实回「窗口已经关掉了」：这里算通过
                step("按 Ctrl+W（⌘W）关掉文档", "desktop_key", {"key": "Ctrl+W"}, may_fail=True)
                closed = not any("vela-smoke" in w.title for w in svc.call(svc.list_windows))
                log(f"[{'通过' if closed else '没过'}] 文档窗口确实关掉了")
                steps += 1
                ok += closed
        if svc.marks:
            x, y = svc.marks[0].rect.center
            ix, iy = (x - svc.origin[0]) * svc.scale, (y - svc.origin[1]) * svc.scale
            log(f"    坐标换算：控件 [1] 屏幕中心 ({x},{y}) ↔ 截图 ({ix:.0f},{iy:.0f})，缩放 {svc.scale:.3f}")
    finally:
        if _MAC:
            try:
                doc.unlink()
            except OSError:
                pass
        proc.kill()
        # Win11 的 notepad.exe 只是个启动器，真正的窗口在另一个进程里：按窗口的进程号关
        if svc.win is not None and svc.win.process.lower() in ("notepad.exe", "wordpad.exe"):
            subprocess.run(["taskkill", "/PID", str(svc.win.pid), "/F"], capture_output=True)
        svc.close()
        osver = (f"macOS {platform.mac_ver()[0]}" if _MAC
                 else f"Windows {sys.getwindowsversion().major}.{sys.getwindowsversion().build}")
        log(f"\n共 {steps} 步，通过 {ok} 步。Python {sys.version.split()[0]}，{osver}")
        out = Path.home() / "Desktop" / "Vela桌面操作自检.txt"
        try:
            out.write_text("\n".join(lines), encoding="utf-8")
            print(f"\n结果已写到 {out}")
        except OSError:
            pass
    return 0 if ok == steps else 1


if __name__ == "__main__":
    sys.exit(main())
