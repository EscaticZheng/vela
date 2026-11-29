"""2026-11-09 用户反馈「又卡在运行命令上」：复现是 18 页截图跑到第 17 页、离跑完差 2 秒被用户停了——
命令没卡，是界面半分钟没有任何动静。这里管三件事：
- run_command 跑着时每秒报一次已跑秒数和输出末尾（tool_output），这个事件不存、不编号，不挤掉正式事件；
- 导出的操作记录里每一步写几点开始、跑了多久；
- 模型的命令 / 脚本不在用户屏幕上弹浏览器窗口。
"""
import asyncio
import os
import subprocess
import sys
from pathlib import Path

import pytest

from vela_core import pylib
from vela_core.code_tools import POPUP_HINT, code_env, code_tools, run_shell
from vela_core.support_export import _step_line
from vela_core.turns import TurnStream

from test_code_mode import _ctx

PY = sys.executable
posix = pytest.mark.skipif(sys.platform == "win32", reason="命令用 bash 写")


@posix
def test_run_shell_reports_progress_every_second(tmp_path):
    seen = []
    code, out, reason = run_shell("echo 第一页; sleep 1.5; echo 第二页; sleep 1.5; echo 完", tmp_path, 30,
                                  progress=lambda secs, tail: seen.append((secs, tail)))
    assert (code, reason) == (0, "") and out.strip().endswith("完")
    assert len(seen) >= 2
    assert all(b >= a for (a, _), (b, _) in zip(seen, seen[1:]))  # 秒数只增不减
    assert "第一页" in seen[0][1] and "第二页" in seen[-1][1]


@posix
def test_run_command_emits_tool_output_with_call_id(tmp_path):
    d = tmp_path / "repo"
    d.mkdir()
    ctx = _ctx(d, tmp_path)
    evs = []
    ctx.emit = evs.append
    ctx.call_id = "c1"
    r = code_tools()["run_command"].run({"command": "echo 开始; sleep 2.2; echo 结束"}, ctx)
    assert not r.failed
    live = [e for e in evs if e["type"] == "tool_output"]
    assert live and all(e["id"] == "c1" and e["cmd"].startswith("echo 开始") and e["cwd"] == str(d) for e in live)
    assert "开始" in live[-1]["out"]


def test_tool_output_is_not_stored_and_does_not_shadow_the_next_event():
    async def go():
        ts = TurnStream(id="t", session_id="s")
        q: asyncio.Queue = asyncio.Queue()
        ts.subscribers.add(q)
        ts.emit({"type": "tool_start", "id": "c1"})
        ts.emit({"type": "tool_output", "id": "c1", "out": "x", "elapsed": 1})
        ts.emit({"type": "tool_end", "id": "c1"})
        got = [q.get_nowait() for _ in range(3)]
        return ts, got

    ts, got = asyncio.run(go())
    assert [e["type"] for e in ts.events] == ["tool_start", "tool_end"]  # 不存
    assert [e.get("seq") for e in got] == [0, None, 1]  # 不编号：编了就和 tool_end 撞号，被订阅方当看过的丢掉


def test_subscribe_passes_ephemeral_events_through():
    from vela_core.turns import TurnManager

    async def go():
        tm = TurnManager()
        ts = TurnStream(id="t", session_id="s")
        tm._turns["t"] = ts
        ts.emit({"type": "tool_start", "id": "c1"})
        out = []

        async def reader():
            async for ev in tm.subscribe("t", 0):
                out.append(ev)
                if ev["type"] == "done":
                    return

        task = asyncio.create_task(reader())
        await asyncio.sleep(0)
        ts.emit({"type": "tool_output", "id": "c1", "out": "x", "elapsed": 1})
        ts.emit({"type": "tool_end", "id": "c1"})
        ts.emit({"type": "done"})
        await asyncio.wait_for(task, 2)
        return out

    assert [e["type"] for e in asyncio.run(go())] == ["tool_start", "tool_output", "tool_end", "done"]


def test_export_step_line_has_start_time_and_duration():
    st = {"id": "c1", "label": "运行 ./safarishot fi_*.json", "kind": "exec", "ok": False, "at": 1762675612.0, "secs": 38.2,
          "term": {"cmd": "./safarishot", "code": None, "stopped": "用户停下了这一轮"}}
    line = _step_line(1, st, {})[0]
    assert " 起 · 用时 38.2 秒" in line and "（运行命令）" in line
    assert "起" not in _step_line(1, {"label": "读了 a", "kind": "read"}, {})[0]  # 旧记录没有时间，照旧


def test_agent_records_step_time(tmp_path):
    from vela_core.llm import StepResult

    from test_agent_loop import call, run

    d = tmp_path / "w"
    d.mkdir()
    (d / "a.txt").write_text("内容")
    store, sid, _, _ = run(tmp_path, [StepResult(tool_calls=[call("read_file", {"path": str(d / "a.txt")})]),
                                      StepResult(content="好了")], folder=d)
    steps = store.list_turns(sid)[-1]["display"]["steps"]
    rd = [s for s in steps if s.get("kind") == "read"][0]
    assert rd["at"] > 0 and rd["secs"] >= 0


# ---------------- 不弹浏览器窗口 ----------------

@pytest.mark.parametrize("cmd", [
    "open http://127.0.0.1:8765/", "cd x && open '登录.html'", "open -a Safari http://x", 'open -a "Google Chrome" a.html',
    "osascript -e 'tell application \"Safari\" to activate'", "xdg-open http://x"])
def test_precheck_blocks_opening_browser_windows(tmp_path, cmd):
    if sys.platform == "win32":
        pytest.skip("Mac / Linux 的写法")
    assert code_tools()["run_command"].precheck({"command": cmd}, _ctx(tmp_path, tmp_path)) == POPUP_HINT


@pytest.mark.parametrize("cmd", ["grep -n open x.html", "cat open.html", "python3 -c \"open('a.html').read()\"",
                                 "rg 'open http' docs/", "./open_page.sh"])
def test_precheck_leaves_ordinary_commands_alone(tmp_path, cmd):
    assert code_tools()["run_command"].precheck({"command": cmd}, _ctx(tmp_path, tmp_path)) is None


def _py(code, python=PY, extra_env=None):
    env = {**code_env(), **(extra_env or {})}
    # 万一补丁没生效也不能真弹出浏览器：webbrowser 先试 BROWSER 里的命令，true 什么也不做
    env["BROWSER"] = "true"
    return subprocess.run([python, "-c", code], capture_output=True, text=True, env=env, timeout=60)


def test_commands_python_webbrowser_does_not_open_a_window():
    r = _py("import webbrowser; print(webbrowser.open('http://127.0.0.1:1/'), webbrowser.get().open_new_tab('x.html'))")
    assert r.returncode == 0 and r.stdout.strip() == "True True"
    assert r.stderr.count("没有打开浏览器窗口") == 2 and "应用里的浏览器窗格" in r.stderr


@pytest.mark.skipif(not Path("/usr/bin/python3").exists() or sys.platform != "darwin", reason="Mac 自带的 Python")
def test_works_on_macs_own_old_python():
    # 用户机器上模型多半直接敲 python3，命中的是 /usr/bin/python3（3.9）
    r = _py("import webbrowser; print(webbrowser.open('http://127.0.0.1:1/'))", python="/usr/bin/python3")
    assert r.returncode == 0 and r.stdout.strip() == "True" and "没有打开浏览器窗口" in r.stderr


def test_playwright_headful_launch_is_forced_headless():
    pytest.importorskip("playwright")
    r = _py("from playwright._impl._browser_type import BrowserType as B; import inspect;"
            "src = inspect.getsource(B.launch); print('headless' in src and '_say' in src)")
    assert r.stdout.strip() == "True", r.stderr


def test_project_sitecustomize_still_runs(tmp_path):
    (tmp_path / "sitecustomize.py").write_text("import builtins; builtins.PROJECT_SITE = 1\n")
    env = {"PYTHONPATH": os.pathsep.join([str(pylib.NOPOPUP_DIR), str(tmp_path)])}
    r = _py("import builtins, webbrowser; print(getattr(builtins, 'PROJECT_SITE', 0), webbrowser.open('x'))", extra_env=env)
    assert r.stdout.strip() == "1 True", r.stderr


def test_run_python_boot_installs_the_hook(tmp_path):
    code = "import webbrowser; print(webbrowser.open('http://127.0.0.1:1/'))"
    r = subprocess.run([PY, "-I", "-c", pylib.boot(None), code], capture_output=True, text=True,
                       env={"BROWSER": "true", "PATH": os.environ.get("PATH", "")}, timeout=60)
    assert r.stdout.strip() == "True" and "没有打开浏览器窗口" in r.stderr
