"""桌面软件通道（立项方案第 4、5 层）：控件树编号优先，读不到控件的窗口退到截图坐标。

- `backend.py`：后端要提供的几样原语（列窗口、读控件、截图、键鼠），和平台无关的数据形状
- `win.py`：Windows 实现（UIA + SendInput + mss）
- `mac.py`：Mac 实现（辅助功能 AX + CGEvent + CGWindowListCreateImage），要辅助功能和屏幕录制两项权限
- `page_backend.py`：用无头浏览器里的一个页面假装一个窗口，Mac 上开发、评测用
- `service.py`：专用线程 + 当前窗口 / 上一次的编号；`tools.py`：给模型的工具
"""

from __future__ import annotations

import os
import sys


def make_desktop():
    """Windows / Mac 上返回 DesktopService（后端用到时才在专用线程里创建）；别的平台返回 None，模型看不到这组工具。

    VELA_DESKTOP_PAGE=<网址>：开发 / 评测时用无头浏览器里的这个页面假装一个桌面窗口。
    """
    from .service import DesktopService

    page = os.environ.get("VELA_DESKTOP_PAGE")
    if page:
        from .page_backend import PageBackend

        return DesktopService(lambda: PageBackend(page))
    if sys.platform == "win32" and os.environ.get("VELA_DESKTOP") != "0":
        from .win import WinBackend

        return DesktopService(WinBackend)
    if sys.platform == "darwin" and os.environ.get("VELA_DESKTOP") != "0":
        from .mac import MacBackend  # import 只读模块；要权限的检查在第一次用到时（专用线程里）才做

        return DesktopService(MacBackend)
    return None
