"""代码模式的后台程序：开发服务器、watch 这类不会自己结束的命令。

run_command 等命令结束才返回，起一个开发服务器就是干等到超时、再被杀掉——做网页应用最要紧的那一步
（跑起来看看）因此做不成。这里把它们放到后台：
- 输出由读线程一直排空进环形缓冲。不排空的话管道写满，程序下一次打印就永久卡住，看起来和崩了一样；
- 输出里出现的本机地址（http://localhost:5173）记下来，面板上给「在浏览器打开」；
- 按对话归属：对话删掉、核心退出时一并结束（整个进程树，npm 起的 node 是孙进程）。
"""

from __future__ import annotations

import atexit
import collections
import itertools
import re
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

IS_WIN = sys.platform == "win32"
MAX_PER_SESSION = 4
LOG_LINES = 2000
_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07")
_URL = re.compile(r"https?://(?:localhost|127\.0\.0\.1|0\.0\.0\.0|\[::1?\]|[\w.-]+\.local)(?::\d{2,5})?(?:/[^\s'\"<>)]*)?")
_ids = itertools.count(1)


@dataclass
class Proc:
    id: str
    session_id: str
    command: str
    cwd: str
    popen: subprocess.Popen
    started_at: float = field(default_factory=time.time)
    lines: collections.deque = field(default_factory=lambda: collections.deque(maxlen=LOG_LINES))
    total_lines: int = 0
    urls: list[str] = field(default_factory=list)
    exit_code: int | None = None
    ended_at: float | None = None
    stopped_by: str = ""  # 用户 / 模型 / 对话删除 / 退出
    from_command: bool = False  # run_command 到点没跑完、转过来的（会自己结束，不是服务）
    _cv: threading.Condition = field(default_factory=threading.Condition)

    @property
    def running(self) -> bool:
        return self.popen.poll() is None

    def elapsed(self) -> float:
        """跑了多久：还在跑算到现在，结束了算到结束那一刻（给模型估下次该等多久）。"""
        end = time.time() if self.running or not self.ended_at else self.ended_at
        return end - self.started_at

    def public(self, log_tail: int = 0) -> dict:
        code = self.popen.poll()
        d = {"id": self.id, "command": self.command, "cwd": self.cwd, "running": code is None, "exit_code": code,
             "stopped_by": self.stopped_by, "urls": self.urls, "started_at": self.started_at, "lines": self.total_lines}
        if log_tail:
            d["log"] = list(self.lines)[-log_tail:]
        return d


def _normalize_url(u: str) -> str:
    u = u.rstrip(".,;:")
    return re.sub(r"//(0\.0\.0\.0|\[::1?\])", "//localhost", u)


class ProcessManager:
    def __init__(self) -> None:
        self._procs: dict[str, Proc] = {}
        self._lock = threading.Lock()
        atexit.register(self.shutdown)

    # ---- 启停 ----
    def start(self, session_id: str, command: str, cwd: Path, env: dict, wrap=lambda args: args) -> Proc:
        with self._lock:
            mine = [p for p in self._procs.values() if p.session_id == session_id and p.running]
            if len(mine) >= MAX_PER_SESSION:
                raise RuntimeError(f"这个对话已经有 {len(mine)} 个程序在后台运行，先停掉用不着的（stop_process）")
        if IS_WIN:
            args, kw = f"chcp 65001>nul & {command}", {"shell": True, "creationflags": 0x00000200 | 0x08000000}
        else:
            bash = "/bin/bash" if Path("/bin/bash").exists() else "/bin/sh"
            args, kw = wrap([bash, "-c", command]), {"start_new_session": True}
        popen = subprocess.Popen(args, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, env=env, **kw)
        p = Proc(id=f"p{next(_ids)}", session_id=session_id, command=command, cwd=str(cwd), popen=popen)
        with self._lock:
            self._procs[p.id] = p
        threading.Thread(target=self._pump, args=(p,), daemon=True, name=f"nx-proc-{p.id}").start()
        return p

    def adopt(self, session_id: str, command: str, cwd: Path, popen: subprocess.Popen, started_at: float,
              initial: bytes = b"") -> tuple[Proc, "callable"]:
        """接过一条已经在跑的命令（run_command 到了模型定的时间还没跑完）：不杀、不重跑，转到后台接着跑。

        输出管道仍由 run_shell 的读线程在读，这里返回 feed(bytes)：读线程把之后读到的每一块交过来，
        读到头（b""）时交一个空块。命令起的子进程另开进程组、一直握着管道的话读不到头，
        所以另有一个线程等进程本身退出，最多再等 3 秒输出排空就记退出码。"""
        with self._lock:
            mine = [p for p in self._procs.values() if p.session_id == session_id and p.running]
            if len(mine) >= MAX_PER_SESSION:
                raise RuntimeError(f"这个对话已经有 {len(mine)} 个程序在后台运行")
            p = Proc(id=f"p{next(_ids)}", session_id=session_id, command=command, cwd=str(cwd), popen=popen,
                     started_at=started_at, from_command=True)
            self._procs[p.id] = p
        buf = bytearray()
        eof = threading.Event()

        def feed(b: bytes) -> None:
            if not b:
                if buf:
                    self._add_line(p, bytes(buf))
                    buf.clear()
                eof.set()
                return
            buf.extend(b)
            while True:
                i = buf.find(b"\n")
                if i < 0:
                    break
                self._add_line(p, bytes(buf[:i + 1]))
                del buf[:i + 1]

        def _watch() -> None:
            popen.wait()
            eof.wait(3)
            self._mark_exit(p)

        feed(initial)
        threading.Thread(target=_watch, daemon=True, name=f"nx-proc-{p.id}").start()
        return p, feed

    def _add_line(self, p: Proc, raw: bytes) -> None:
        try:
            line = raw.decode("utf-8")
        except UnicodeDecodeError:
            line = raw.decode("gbk" if IS_WIN else "utf-8", "replace")
        line = _ANSI.sub("", line.rstrip("\r\n"))
        # 有的程序用 \r 刷新同一行（进度条），只留最后一段
        line = line.rsplit("\r", 1)[-1]
        with p._cv:
            p.lines.append(line)
            p.total_lines += 1
            for u in _URL.findall(line):
                u = _normalize_url(u)
                if u not in p.urls and len(p.urls) < 5:
                    p.urls.append(u)
            p._cv.notify_all()

    def _mark_exit(self, p: Proc) -> None:
        with p._cv:
            p.exit_code = p.popen.returncode
            p.ended_at = time.time()
            p._cv.notify_all()

    def _pump(self, p: Proc) -> None:
        out = p.popen.stdout
        for raw in iter(out.readline, b""):
            self._add_line(p, raw)
        p.popen.wait()
        self._mark_exit(p)

    def stop(self, pid: str, by: str = "用户") -> bool:
        p = self._procs.get(pid)
        if not p:
            return False
        if p.running:
            p.stopped_by = by
            _kill_tree(p.popen)
        return True

    def stop_session(self, session_id: str, by: str = "对话删除") -> None:
        for p in list(self._procs.values()):
            if p.session_id == session_id:
                self.stop(p.id, by)
        with self._lock:
            for k in [k for k, p in self._procs.items() if p.session_id == session_id]:
                self._procs.pop(k, None)

    def shutdown(self) -> None:
        running = []
        with self._lock:
            for p in self._procs.values():
                if p.running:
                    p.stopped_by = "退出"
                    running.append(p.popen)
        _kill_trees(running, grace=2.0)
        kill_all_active(grace=0.0)

    # ---- 查询 ----
    def get(self, pid: str) -> Proc | None:
        return self._procs.get(pid)

    def for_session(self, session_id: str) -> list[Proc]:
        return [p for p in self._procs.values() if p.session_id == session_id]

    def find_same(self, session_id: str, command: str, cwd: str) -> Proc | None:
        for p in self._procs.values():
            if p.session_id == session_id and p.running and p.command.strip() == command.strip() and p.cwd == cwd:
                return p
        return None

    def _probe_ports(self, p: Proc) -> bool:
        """输出里没打印地址（有的程序不打、有的被缓冲住）：命令里写了端口号就直接连一下看是不是在听。"""
        for port in dict.fromkeys(int(x) for x in _PORT_IN_CMD.findall(p.command)):
            if port <= 65535 and _listening(port):
                p.urls.append(f"http://localhost:{port}/")
                return True
        return False

    def wait(self, p: Proc, seconds: float, pattern: re.Pattern | None, since: int = 0, should_stop=lambda: False,
             until_exit: bool = False) -> str:
        """等到：出现本机地址 / 输出里出现 pattern / 程序退出 / 时间到。返回等到的是什么。
        until_exit：只等程序退出（或 pattern），不因为出现本机地址就返回——等一条转到后台的构建跑完用。"""
        deadline = time.time() + seconds
        with p._cv:
            while True:
                if p.exit_code is not None:  # 读线程排空最后几行之后才设，所以这时日志是全的
                    return "exited"
                new = list(p.lines)[-(p.total_lines - since):] if p.total_lines > since else []
                if pattern is not None and any(pattern.search(x) for x in new):
                    return "matched"
                if pattern is None and not until_exit and (p.urls or self._probe_ports(p)):
                    return "url"
                left = deadline - time.time()
                if left <= 0 or should_stop():
                    return "timeout"
                p._cv.wait(min(left, 0.5))


_PORT_IN_CMD = re.compile(r"(?<![\d.])([1-9]\d{3,4})(?![\d.])")


def _listening(port: int) -> bool:
    import socket

    with socket.socket() as s:
        s.settimeout(0.2)
        return s.connect_ex(("127.0.0.1", port)) == 0


_ACTIVE_LOCK = threading.Lock()
_ACTIVE_PROCS: set[subprocess.Popen] = set()
_WIN_JOB = None  # 保持句柄在进程存活期间不关；进程退出或被强杀时内核关闭它，连带清掉整棵子进程树
_CREATE_NO_WINDOW = 0x08000000


def track_popen(popen: subprocess.Popen) -> None:
    """登记正在运行的前台子进程（run_command / run_python），核心退出时一并回收。"""
    with _ACTIVE_LOCK:
        _ACTIVE_PROCS.add(popen)


def untrack_popen(popen: subprocess.Popen) -> None:
    with _ACTIVE_LOCK:
        _ACTIVE_PROCS.discard(popen)


def kill_all_active(grace: float = 0.0) -> None:
    with _ACTIVE_LOCK:
        popens = list(_ACTIVE_PROCS)
        _ACTIVE_PROCS.clear()
    _kill_trees(popens, grace=grace)


atexit.register(kill_all_active)


def enable_kill_on_exit() -> bool:
    """Windows 上给当前核心进程绑一个 KILL_ON_JOB_CLOSE 的 Job Object。

    之后核心起的所有子进程（开发服务器、npm/node、Playwright、ffmpeg 等，含中间父进程提前退出导致的断链孙进程）
    都会自动继承这个 Job；不管核心是正常退出、崩溃还是被任务管理器强杀，内核都会立刻清掉整棵进程树。"""
    global _WIN_JOB
    if not IS_WIN:
        return False
    if _WIN_JOB is not None:
        return True
    try:
        import ctypes
        from ctypes import wintypes

        class _BasicLimit(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class _IoCounters(ctypes.Structure):
            _fields_ = [(n, ctypes.c_uint64) for n in (
                "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
            )]

        class _ExtLimit(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", _BasicLimit),
                ("IoInfo", _IoCounters),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        k32 = ctypes.windll.kernel32
        k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        k32.CreateJobObjectW.restype = ctypes.c_void_p
        k32.SetInformationJobObject.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        k32.SetInformationJobObject.restype = wintypes.BOOL
        k32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        k32.AssignProcessToJobObject.restype = wintypes.BOOL
        k32.GetCurrentProcess.argtypes = []
        k32.GetCurrentProcess.restype = ctypes.c_void_p
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        k32.CloseHandle.restype = wintypes.BOOL

        job = k32.CreateJobObjectW(None, None)
        if not job:
            return False
        info = _ExtLimit()
        info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        # JobObjectExtendedLimitInformation = 9
        if not k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
            k32.CloseHandle(job)
            return False
        if not k32.AssignProcessToJobObject(job, k32.GetCurrentProcess()):
            k32.CloseHandle(job)
            return False
        _WIN_JOB = job
        return True
    except Exception:  # noqa: BLE001 — 极少数受限环境设不上也不拦启动，退回常规清理
        return False


def _pgid_alive(pgid: int) -> bool:
    import os

    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _kill_trees(popens: list[subprocess.Popen], grace: float = 2.0) -> None:
    """批量结束进程树：Unix 上同时向所有进程组发 SIGTERM，最多共等 grace 秒，再对仍存活的组补 SIGKILL。

    不只看组长 popen.poll()，还用 killpg(pgid, 0) 确认整个进程组清空，防止组长先退而孙进程抗住 SIGTERM 残留。"""
    targets = [p for p in popens if p is not None and p.poll() is None]
    if not targets:
        return
    if IS_WIN:
        for p in targets:
            try:
                subprocess.run(
                    ["taskkill", "/T", "/F", "/PID", str(p.pid)],
                    capture_output=True, timeout=10, creationflags=_CREATE_NO_WINDOW,
                )
            except (OSError, subprocess.TimeoutExpired):
                try:
                    p.kill()
                except OSError:
                    pass
        return

    import os
    import signal

    my_pgrp = os.getpgrp()
    items = [(p, p.pid, p.pid == my_pgrp) for p in targets]
    if grace > 0:
        for p, pgid, same in items:
            try:
                if same:
                    p.terminate()
                else:
                    os.killpg(pgid, signal.SIGTERM)
            except OSError:
                pass
        deadline = time.monotonic() + grace
        while time.monotonic() < deadline:
            if all(p.poll() is not None and (same or not _pgid_alive(pgid)) for p, pgid, same in items):
                return
            time.sleep(0.05)

    for p, pgid, same in items:
        if p.poll() is not None and (same or not _pgid_alive(pgid)):
            continue
        try:
            if same:
                p.kill()
            else:
                os.killpg(pgid, signal.SIGKILL)
        except OSError:
            try:
                p.kill()
            except OSError:
                pass
    for p, _, _ in items:
        try:
            p.wait(1)
        except (OSError, subprocess.TimeoutExpired):
            pass


def _kill_tree(popen: subprocess.Popen, grace: float = 2.0) -> None:
    _kill_trees([popen], grace=grace)
