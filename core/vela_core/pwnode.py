"""Playwright 的驱动用外壳 Electron 自带的 Node 跑，不另带一份。

Playwright 的 wheel 里有一个完整的 node（Windows 上 96 MB，占整个安装目录的六分之一），
而 Electron 本身就是 Node：设 ELECTRON_RUN_AS_NODE=1 运行外壳的 exe，就是一个普通的 node 进程。
外壳拉起核心时把自己的路径放在 VELA_NODE 里；打包脚本删掉 wheel 里的那份 node。

ELECTRON_RUN_AS_NODE 只加给驱动进程，不进核心自己的环境变量：
用户 run_command 里起的 VS Code、别的 Electron 应用继承到它就会变成 node、打不开窗口。
没有 VELA_NODE（开发时直接跑核心、测试）就用 wheel 自带的 node，什么都不改。
"""

from __future__ import annotations

import os


def use_shell_node() -> None:
    node = os.environ.get("VELA_NODE")
    if not node or not os.path.exists(node):
        return
    from playwright._impl import _driver, _transport

    if getattr(_transport, "_nx_shell_node", False):
        return
    cli = _driver.compute_driver_executable()[1]
    base_env = _transport.get_driver_env

    def env() -> dict:
        e = base_env()
        e["ELECTRON_RUN_AS_NODE"] = "1"
        return e

    _transport.compute_driver_executable = lambda: (node, cli)
    _transport.get_driver_env = env
    _transport._nx_shell_node = True
