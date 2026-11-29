"""防孤儿进程清理测试：父进程断开（--watch-stdin）、顽固孙进程（忽略 SIGTERM）、
并行清理、以及运行中的 run_shell 进程回收。"""
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

import pytest

from vela_core.code_tools import run_shell
from vela_core.processes import _ACTIVE_PROCS, ProcessManager, kill_all_active

PY = sys.executable
IS_WIN = sys.platform == "win32"
CORE_DIR = str(Path(__file__).resolve().parents[1])


def _core_env(**extra: str) -> dict[str, str]:
    env = {**os.environ, "VELA_NO_SCHEDULER": "1", **extra}
    pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{CORE_DIR}{os.pathsep}{pp}" if pp else CORE_DIR
    return env


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


@pytest.mark.skipif(IS_WIN, reason="Unix 进程组与 SIGTERM 忽略行为")
def test_kill_tree_kills_stubborn_grandchild_ignoring_sigterm(tmp_path):
    """组长收到 SIGTERM 先退出，孙进程忽略 SIGTERM：shutdown 必须继续按进程组补 SIGKILL 清掉孙进程。"""
    pid_file = tmp_path / "grandchild.pid"
    child = tmp_path / "grandchild.py"
    child.write_text(
        "import os, pathlib, signal, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()))\n"
        "time.sleep(60)\n"
    )
    pm = ProcessManager()
    p = pm.start("s1", f'"{PY}" "{child}" & wait', tmp_path, {"PATH": os.environ.get("PATH", "")})
    try:
        deadline = time.time() + 5
        while not pid_file.exists() and time.time() < deadline:
            time.sleep(0.05)
        assert pid_file.exists(), "孙进程没起来"
        gpid = int(pid_file.read_text().strip())
        assert _pid_alive(gpid)
        pm.shutdown()
        assert not p.running
        # 等极短时间让内核完成回收
        end = time.time() + 2
        while _pid_alive(gpid) and time.time() < end:
            time.sleep(0.05)
        assert not _pid_alive(gpid), f"忽略 SIGTERM 的孙进程 {gpid} 残留了"
    finally:
        pm.shutdown()


@pytest.mark.skipif(IS_WIN, reason="Unix 信号测试")
def test_shutdown_kills_multiple_stubborn_procs_in_parallel(tmp_path):
    """多个后台进程都忽略 SIGTERM 时，shutdown 应并行等待而不是逐个串行等满。"""
    script = tmp_path / "stubborn.py"
    script.write_text(
        "import signal, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "print('ready', flush=True)\n"
        "time.sleep(60)\n"
    )
    pm = ProcessManager()
    procs = [pm.start("s1", f'"{PY}" "{script}" # {i}', tmp_path, {"PATH": os.environ.get("PATH", "")}) for i in range(3)]
    try:
        for p in procs:
            pm.wait(p, 5, None)
        t0 = time.monotonic()
        pm.shutdown()
        elapsed = time.monotonic() - t0
        assert all(not p.running for p in procs)
        assert elapsed < 4.5, f"3 个进程串行等太久：{elapsed:.2f}s"
    finally:
        pm.shutdown()


def test_shutdown_reaps_active_run_shell(tmp_path):
    """正在跑着、还没转后台的 run_shell 命令，在核心 shutdown 时也要一并被杀掉并清空活跃表。"""
    cmd = f'"{PY}" -c "import time; time.sleep(60)"'
    res = {}

    def _run():
        res["out"] = run_shell(cmd, tmp_path, timeout=60)

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    deadline = time.time() + 5
    while not _ACTIVE_PROCS and time.time() < deadline:
        time.sleep(0.05)
    assert _ACTIVE_PROCS, "run_shell 子进程没登记进活跃表"
    kill_all_active(grace=0.0)
    t.join(timeout=5)
    assert not t.is_alive(), "kill_all_active 后 run_shell 没退出"
    assert not _ACTIVE_PROCS


def test_watch_stdin_eof_exits_cleanly_even_with_open_sse(tmp_path):
    """传了 --watch-stdin 时，即使界面开着 /api/feed SSE 长连接，父进程关掉 stdin 后核心也应在几秒内优雅退出。"""
    token = "t" * 24
    env = _core_env(VELA_TOKEN=token)
    proc = subprocess.Popen(
        [PY, "-m", "vela_core", "--data", str(tmp_path / "data"), "--port", "0", "--watch-stdin"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
    )
    sse_stop = threading.Event()
    try:
        port = 0
        deadline = time.time() + 15
        while time.time() < deadline:
            line = proc.stdout.readline().decode("utf-8", "replace")
            if not line:
                break
            if line.startswith("VELA_READY "):
                port = int(line.split()[1])
                break
        assert port > 0, f"核心没打印 VELA_READY，stderr: {proc.stderr.read().decode('utf-8', 'replace')}"

        # 模拟前端开着 /api/feed SSE 长连接不主动断
        def _hold_sse():
            req = urllib.request.Request(f"http://127.0.0.1:{port}/api/feed", headers={"x-vela-token": token})
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            try:
                with opener.open(req, timeout=10) as r:
                    while not sse_stop.is_set() and r.read(64):
                        pass
            except Exception:
                pass

        sse_t = threading.Thread(target=_hold_sse, daemon=True)
        sse_t.start()
        time.sleep(0.3)

        # 关闭 stdin（等同于 Electron 正常退出或崩了之后内核关闭管道）
        t0 = time.monotonic()
        proc.stdin.close()
        code = proc.wait(timeout=8)
        elapsed = time.monotonic() - t0
        assert code == 0, f"核心退出码异常：{code}"
        assert elapsed < 5.0, f"核心关闭耗时过长：{elapsed:.2f}s"
    finally:
        sse_stop.set()
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


@pytest.mark.skipif(IS_WIN, reason="用 os.kill 检查子进程存活")
def test_watch_stdin_eof_kills_background_server_in_core(tmp_path):
    """端到端：核心里挂着 ProcessManager 后台服务，父进程关闭 stdin 后，核心退出且后台服务一并被清掉。"""
    pid_file = tmp_path / "srv.pid"
    child = tmp_path / "bg_child.py"
    child.write_text(
        "import os, pathlib, time\n"
        f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()))\n"
        "time.sleep(60)\n"
    )
    runner = tmp_path / "run_core.py"
    runner.write_text(
        "import os, pathlib, socket, sys, threading, uvicorn\n"
        "from vela_core.processes import kill_all_active\n"
        "from vela_core.server import create_app\n"
        f"data = pathlib.Path({str(tmp_path / 'data')!r})\n"
        "data.mkdir(parents=True, exist_ok=True)\n"
        "app = create_app(data, 'x' * 24)\n"
        f"app.state.procs.start('s1', {f'\"{PY}\" \"{child}\"'!r}, data, {{'PATH': os.environ.get('PATH', '')}})\n"
        "sock = socket.socket()\n"
        "sock.bind(('127.0.0.1', 0))\n"
        "srv = uvicorn.Server(uvicorn.Config(app, log_level='error', access_log=False, timeout_graceful_shutdown=1))\n"
        "exited = threading.Event()\n"
        "def watch():\n"
        "    while sys.stdin.buffer.read(4096): pass\n"
        "    srv.should_exit = True\n"
        "    if not exited.wait(5): app.state.procs.shutdown(); kill_all_active(); os._exit(0)\n"
        "threading.Thread(target=watch, daemon=True).start()\n"
        "print('READY', flush=True)\n"
        "try: srv.run(sockets=[sock])\n"
        "finally: exited.set(); app.state.procs.shutdown(); kill_all_active()\n"
    )
    proc = subprocess.Popen(
        [PY, str(runner)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env=_core_env(),
    )
    bg_pid = None
    try:
        line = proc.stdout.readline().decode().strip()
        assert line == "READY", f"未就绪：{line!r}，stderr: {proc.stderr.read().decode('utf-8', 'replace')}"
        deadline = time.time() + 5
        while not pid_file.exists() and time.time() < deadline:
            time.sleep(0.05)
        assert pid_file.exists(), "后台服务没起来"
        bg_pid = int(pid_file.read_text().strip())
        assert _pid_alive(bg_pid)

        proc.stdin.close()
        assert proc.wait(timeout=8) == 0
        end = time.time() + 2
        while _pid_alive(bg_pid) and time.time() < end:
            time.sleep(0.05)
        assert not _pid_alive(bg_pid), f"核心退出后后台服务 {bg_pid} 仍残留"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        if bg_pid and _pid_alive(bg_pid):
            try:
                os.kill(bg_pid, signal.SIGKILL)
            except OSError:
                pass


def test_wait_stdin_eof_windows_uses_peek_named_pipe(monkeypatch):
    """Windows 管道模式下 _wait_stdin_eof 必须用非阻塞 PeekNamedPipe，绝不能调阻塞的 sys.stdin.buffer.read。"""
    import ctypes
    from vela_core import __main__ as main_mod

    class _Fn:
        def __init__(self, fn):
            self._fn = fn

        def __call__(self, *a):
            return self._fn(*a)

    class _FakeKernel32:
        def __init__(self, peek_seq):
            self.peek_seq = list(peek_seq)
            self.reads: list[int] = []
            for name in ("GetStdHandle", "GetFileType", "GetConsoleMode", "PeekNamedPipe", "ReadFile"):
                setattr(self, name, _Fn(getattr(self, f"_{name}")))

        def _GetStdHandle(self, which):
            assert which == 0xFFFFFFF6
            return 1234

        def _GetFileType(self, h):
            assert h == 1234
            return 0x0003  # FILE_TYPE_PIPE

        def _GetConsoleMode(self, h, pmode):
            return 0

        def _PeekNamedPipe(self, h, buf, size, pread, pavail, pleft):
            assert h == 1234
            ok, avail = self.peek_seq.pop(0)
            pavail._obj.value = avail
            return ok

        def _ReadFile(self, h, buf, n, pread, ovl):
            self.reads.append(n)
            pread._obj.value = n
            return 1

    class _NoReadStdin:
        @property
        def buffer(self):
            raise AssertionError("Windows 管道模式不应调用阻塞的 sys.stdin.buffer.read")

    fake = _FakeKernel32([(1, 0), (1, 5), (0, 0)])
    monkeypatch.setattr(main_mod.sys, "platform", "win32")
    monkeypatch.setattr(main_mod.sys, "stdin", _NoReadStdin())
    monkeypatch.setattr(ctypes, "WinDLL", lambda name, use_last_error=False: fake, raising=False)

    exited = threading.Event()
    main_mod._wait_stdin_eof(exited)
    assert fake.reads == [5]
    assert fake.peek_seq == []

    # 进程主动退出时，exited.set() 应立即唤醒等待，不必等到父管道断开
    fake2 = _FakeKernel32([(1, 0)] * 50)
    monkeypatch.setattr(ctypes, "WinDLL", lambda name, use_last_error=False: fake2, raising=False)
    exited2 = threading.Event()
    t = threading.Thread(target=main_mod._wait_stdin_eof, args=(exited2,), daemon=True)
    t.start()
    time.sleep(0.05)
    exited2.set()
    t.join(timeout=1.0)
    assert not t.is_alive()


def test_watch_stdin_allows_openpyxl_and_excel_read(tmp_path):
    """回归测试（NumPy #24290）：后台跑 _wait_stdin_eof 监听空 stdin 管道时，工作线程首次 import openpyxl/numpy 读 Excel 不得死锁。"""
    runner = tmp_path / "run_excel_watch.py"
    runner.write_text(
        "import threading, time\n"
        "from concurrent.futures import ThreadPoolExecutor\n"
        "from vela_core.__main__ import _wait_stdin_eof\n"
        "from vela_core.office import excel_service\n"
        "exited = threading.Event()\n"
        "eof = threading.Event()\n"
        "def watch():\n"
        "    _wait_stdin_eof(exited)\n"
        "    eof.set()\n"
        "threading.Thread(target=watch, daemon=True).start()\n"
        "time.sleep(0.1)\n"
        "def read_one():\n"
        "    raw, _, _, _ = excel_service.build_workbook([{'name': 'S1', 'headers': ['A'], 'rows': [['1']]}])\n"
        "    return excel_service.read_sheet(raw, 'demo.xlsx')\n"
        "with ThreadPoolExecutor(max_workers=1) as pool:\n"
        "    out = pool.submit(read_one).result(timeout=15)\n"
        "assert 'S1' in out and '1' in out\n"
        "print('EXCEL_OK', flush=True)\n"
        "assert eof.wait(5), '关闭 stdin 后未检测到 EOF'\n"
        "print('EOF_OK', flush=True)\n",
        encoding="utf-8",
    )
    proc = subprocess.Popen(
        [PY, str(runner)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env=_core_env(),
    )
    try:
        line = proc.stdout.readline().decode("utf-8", "replace").strip()
        assert line == "EXCEL_OK", f"读 Excel 失败或卡住：{line!r}，stderr={proc.stderr.read().decode('utf-8', 'replace')}"
        proc.stdin.close()
        line2 = proc.stdout.readline().decode("utf-8", "replace").strip()
        assert line2 == "EOF_OK", f"未触发 EOF：{line2!r}"
        assert proc.wait(timeout=5) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
