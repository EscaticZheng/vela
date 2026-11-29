"""python -m vela_core --data <数据目录> [--preset <预置配置>] [--port 0]

令牌走环境变量 VELA_TOKEN（命令行参数在进程列表里谁都看得见）。就绪后往 stdout 打一行
`VELA_READY <端口>`，外壳读到这行才开窗口。启动各阶段耗时打到 stderr，外壳会写进日志：
客户机上「起不来」多半是慢（杀软逐个扫描首次导入的文件），有分段耗时才分得清是慢在哪。
"""

from __future__ import annotations

import time

_T0 = time.perf_counter()

import argparse  # noqa: E402
import os  # noqa: E402
import socket  # noqa: E402
import sys  # noqa: E402
from pathlib import Path  # noqa: E402


def _log(msg: str) -> None:
    print(f"[vela_core {time.perf_counter() - _T0:6.2f}s] {msg}", file=sys.stderr, flush=True)


def _wait_stdin_eof(exited) -> None:
    """等待父进程关闭 stdin（正常退出或崩溃后由内核关闭管道）。

    Windows 上不能用阻塞的 `sys.stdin.buffer.read()`：后台线程在空管道上阻塞在 UCRT
    `_read(0)` / Win32 `ReadFile` 会一直占住 UCRT fd 0 锁和内核管道同步锁；之后任意线程
    首次 `import openpyxl` -> `import numpy` 加载 `libscipy_openblas64_.dll`（MinGW/gfortran
    初始化会查 `_fstat64(0)` / `_isatty(0)`）时，就会与这把锁死锁（NumPy #24290），导致读
    Excel 永久挂死、且连带锁住 Python import lock 使后续重试全部继续卡死。
    Windows 管道改用非阻塞 `PeekNamedPipe` 轮询，不碰 UCRT fd 0 也不长期占住同步 `ReadFile`。
    """
    if sys.platform != "win32":
        while sys.stdin.buffer.read(4096):
            pass
        return

    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.GetStdHandle.argtypes = [wintypes.DWORD]
    k32.GetStdHandle.restype = wintypes.HANDLE
    k32.GetFileType.argtypes = [wintypes.HANDLE]
    k32.GetFileType.restype = wintypes.DWORD
    k32.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    k32.GetConsoleMode.restype = wintypes.BOOL
    k32.PeekNamedPipe.argtypes = [
        wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD),
    ]
    k32.PeekNamedPipe.restype = wintypes.BOOL
    k32.ReadFile.argtypes = [
        wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID,
    ]
    k32.ReadFile.restype = wintypes.BOOL

    STD_INPUT_HANDLE = 0xFFFFFFF6  # (DWORD)-10
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
    FILE_TYPE_UNKNOWN = 0x0000
    FILE_TYPE_CHAR = 0x0002
    FILE_TYPE_PIPE = 0x0003

    handle = k32.GetStdHandle(STD_INPUT_HANDLE)
    if not handle or handle == INVALID_HANDLE_VALUE:
        return
    ftype = k32.GetFileType(handle)
    if ftype == FILE_TYPE_UNKNOWN:
        return
    if ftype != FILE_TYPE_PIPE:
        if ftype == FILE_TYPE_CHAR:
            mode = wintypes.DWORD(0)
            if k32.GetConsoleMode(handle, ctypes.byref(mode)):
                # 真实控制台窗口（手动调试运行）：不阻塞读 stdin，等进程自行退出
                exited.wait()
                return
            # 例如 NUL（stdin=DEVNULL）：等价立即 EOF
            return
        # 普通文件：直接用 Win32 ReadFile 读到 EOF（不会长期阻塞）
        read_n = wintypes.DWORD(0)
        buf = ctypes.create_string_buffer(4096)
        while not exited.is_set():
            if not k32.ReadFile(handle, buf, 4096, ctypes.byref(read_n), None) or read_n.value == 0:
                return
        return

    avail = wintypes.DWORD(0)
    read_n = wintypes.DWORD(0)
    buf = ctypes.create_string_buffer(4096)
    while not exited.is_set():
        avail.value = 0
        if not k32.PeekNamedPipe(handle, None, 0, None, ctypes.byref(avail), None):
            # ERROR_BROKEN_PIPE (109) / ERROR_PIPE_NOT_CONNECTED (233) 等表示父进程已关管道或退出
            return
        if avail.value > 0:
            to_read = min(avail.value, 4096)
            if not k32.ReadFile(handle, buf, to_read, ctypes.byref(read_n), None) or read_n.value == 0:
                return
            continue
        if exited.wait(0.2):
            return


def main() -> None:
    _log(f"Python {sys.version.split()[0]} 启动，{sys.executable}")
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", required=True)
    ap.add_argument("--preset")
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--watch-stdin", action="store_true",
                    help="父进程关闭 stdin 时优雅退出并清理子进程（由外壳传入，防孤儿进程）")
    a = ap.parse_args()
    token = os.environ.get("VELA_TOKEN") or ""
    if len(token) < 16:
        sys.exit("VELA_TOKEN 没设或太短")
    data = Path(a.data)
    data.mkdir(parents=True, exist_ok=True)

    from .processes import enable_kill_on_exit, kill_all_active

    # Windows：把核心自己绑进 KILL_ON_JOB_CLOSE 的 Job Object，崩了或被强杀也由内核清干净整棵子进程树
    enable_kill_on_exit()

    import uvicorn

    _log("已加载 uvicorn")
    from .server import create_app

    _log("已加载核心模块")
    app = create_app(data, token, Path(a.preset) if a.preset else None)
    _log("已打开数据库")
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", a.port))
    port = sock.getsockname()[1]
    # timeout_graceful_shutdown=1：界面开着 /api/feed 这类 SSE 长连接时，关机不干等 15 秒才进 shutdown 钩子
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning", access_log=False, timeout_graceful_shutdown=1))
    # 用户终端里的 PATH / JAVA_HOME + 开发工具链探测放后台预热：不拖慢就绪，也避免代码模式首轮卡在探测工具上
    import threading

    from . import project_info, user_env

    def _warmup_env() -> None:
        try:
            user_env.refresh()
            project_info.toolchain()
        except Exception:  # noqa: BLE001
            pass

    threading.Thread(target=_warmup_env, daemon=True, name="nx-env-warmup").start()
    exited = threading.Event()

    if a.watch_stdin:
        def _watch_parent() -> None:
            try:
                _wait_stdin_eof(exited)
            except Exception:  # noqa: BLE001
                pass
            if exited.is_set():
                return
            _log("父进程已断开，正在退出并清理后台程序")
            server.should_exit = True
            if exited.wait(5.0):
                return
            _log("优雅退出超时，强制清理后台程序并退出")
            try:
                app.state.procs.shutdown()
            except Exception:  # noqa: BLE001
                pass
            kill_all_active(grace=0.0)
            os._exit(0)

        threading.Thread(target=_watch_parent, daemon=True, name="nx-parent-watch").start()

    print(f"VELA_READY {port}", flush=True)
    _log(f"就绪，端口 {port}")
    try:
        server.run(sockets=[sock])
    finally:
        exited.set()
        try:
            app.state.procs.shutdown()
        except Exception:  # noqa: BLE001
            pass
        kill_all_active(grace=0.0)


if __name__ == "__main__":
    main()
