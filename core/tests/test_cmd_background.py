"""run_command 的计时：模型按预计耗时定 timeout，到点没跑完不杀、转到后台接着跑（同 Claude Code），
之后用 process_output 加 wait_seconds 等它跑完；结果里带用时，模型下次照着估。"""
import sys
import time

import pytest

from vela_core import code_tools as ct
from vela_core.changes import TurnChanges
from vela_core.code_tools import REASON_BG, code_tools, run_shell
from vela_core.processes import MAX_PER_SESSION, ProcessManager
from vela_core.scope import Scope
from vela_core.tools import ToolContext

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="用 bash 的 sleep")


def _ctx(folder, tmp_path, procs):
    s = Scope()
    s.add(str(folder))
    return ToolContext(s, TurnChanges(tmp_path / "snap"), session_id="s1", procs=procs, vision=False)


def test_run_shell_hands_off_instead_of_killing(tmp_path):
    pm = ProcessManager()
    got = []

    def handoff(proc, started, initial):
        p, feed = pm.adopt("s1", "x", tmp_path, proc, started, initial)
        got.append(p)
        return feed

    t = time.time()
    code, out, reason = run_shell("echo 开始; sleep 2; echo 结束; exit 3", tmp_path, 1, handoff=handoff)
    assert reason == REASON_BG and code is None and "开始" in out
    assert time.time() - t < 2  # 到点就返回，不等它跑完
    p = got[0]
    assert p.running and p.from_command
    assert pm.wait(p, 10, None, until_exit=True) == "exited"
    assert p.exit_code == 3 and list(p.lines) == ["开始", "结束"]  # 转手前后的输出都在，没丢没重
    assert 1.5 < p.elapsed() < 5  # 从命令开始算，不是从转后台算


def test_run_command_moves_to_background_then_wait(tmp_path, monkeypatch):
    monkeypatch.setattr(ct, "CMD_TIMEOUT_MIN", 1)
    pm = ProcessManager()
    ctx = _ctx(tmp_path, tmp_path, pm)
    tools = code_tools()
    r = tools["run_command"].run({"command": "echo 第一步; sleep 2.5; echo 第二步", "timeout": 1}, ctx)
    assert not r.failed, r.text  # 转后台不是失败
    assert "还在运行，已转到后台" in r.text and "用时" in r.text and "process_output" in r.text
    pid = r.proc["id"]
    assert r.proc["running"] and r.term["bg"] == pid and r.term["code"] is None
    w = tools["process_output"].run({"id": pid, "wait_seconds": 30}, ctx)
    assert "已退出，退出码 0" in w.text and "第二步" in w.text and "共运行" in w.text
    assert w.proc and not w.proc["running"]  # 界面「运行中」跟着刷新


def test_wait_seconds_returns_on_timeout_with_hint(tmp_path, monkeypatch):
    monkeypatch.setattr(ct, "CMD_TIMEOUT_MIN", 1)
    pm = ProcessManager()
    ctx = _ctx(tmp_path, tmp_path, pm)
    tools = code_tools()
    r = tools["run_command"].run({"command": "sleep 30", "timeout": 1}, ctx)
    pid = r.proc["id"]
    t = time.time()
    w = tools["process_output"].run({"id": pid, "wait_seconds": 1}, ctx)
    assert time.time() - t < 3 and "还没跑完" in w.text and "已运行" in w.text
    tools["stop_process"].run({"id": pid}, ctx)
    assert not pm.get(pid).running


def test_finished_command_reports_elapsed(tmp_path):
    ctx = _ctx(tmp_path, tmp_path, ProcessManager())
    r = code_tools()["run_command"].run({"command": "echo hi"}, ctx)
    assert r.text.startswith("退出码 0（用时 ") and r.proc is None


def test_background_full_falls_back_to_kill(tmp_path, monkeypatch):
    monkeypatch.setattr(ct, "CMD_TIMEOUT_MIN", 1)
    pm = ProcessManager()
    ctx = _ctx(tmp_path, tmp_path, pm)
    tools = code_tools()
    for i in range(MAX_PER_SESSION):
        pm.start("s1", f"sleep 30 # {i}", tmp_path, ct.code_env())
    r = tools["run_command"].run({"command": "sleep 30", "timeout": 1}, ctx)
    assert r.failed and "已终止" in r.text and "转不到后台" in r.text and r.proc is None
    pm.stop_session("s1")
