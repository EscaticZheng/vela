"""run_command 卡住的两种形状（2026-10-30 用户反馈：模型跑了一条命令后一直挂着）。"""
import sys
import time

import pytest

from vela_core import code_tools
from vela_core.code_tools import REASON_SERVER, run_shell

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="命令用 bash 写")
PY = sys.executable


def test_foreground_server_is_recognized_not_waited_to_timeout(tmp_path, monkeypatch):
    # http.server 第一行就打出地址然后不吭声，原来要挂满 timeout（默认 180、最多 600 秒）
    monkeypatch.setattr(code_tools, "SERVER_QUIET_S", 1)
    t = time.time()
    code, out, reason = run_shell(f'"{PY}" -u -m http.server 0 --bind 127.0.0.1', tmp_path, 120)
    assert time.time() - t < 10
    assert code is None and reason == REASON_SERVER and "http://" in out


def test_url_then_exit_is_not_killed(tmp_path, monkeypatch):
    monkeypatch.setattr(code_tools, "SERVER_QUIET_S", 3)  # 打了地址、安静的时间短于窗口就结束了
    code, out, reason = run_shell("echo http://localhost:3000; sleep 1; echo done", tmp_path, 60)
    assert (code, reason) == (0, "") and "done" in out


def test_detached_child_does_not_hold_the_call(tmp_path):
    # 另开进程组的子进程握着输出管道：communicate 会等它退出（脱组的服务就是永远），停止键也叫不醒
    cmd = f'"{PY}" -c "import subprocess; subprocess.Popen([\'sleep\', \'30\'], start_new_session=True)"; echo ok'
    t = time.time()
    code, out, _ = run_shell(cmd, tmp_path, 60)
    assert time.time() - t < 8 and code == 0 and out.startswith("ok")
    assert "start_process" in out


def test_stop_after_kill_returns_even_if_child_escaped(tmp_path):
    cmd = f'"{PY}" -c "import subprocess; subprocess.Popen([\'sleep\', \'30\'], start_new_session=True)"; sleep 60'
    t = time.time()
    code, _, reason = run_shell(cmd, tmp_path, 120, should_stop=lambda: time.time() - t > 1)
    assert time.time() - t < 8 and code is None and reason
