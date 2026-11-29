"""代码模式的「跑起来看看」：后台程序、本机页面检查、计划、项目概况、新建项目。"""
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from vela_core import gitinfo, project_info
from vela_core.changes import TurnChanges
from vela_core.code_tools import code_tools
from vela_core.page_check import PageChecker
from vela_core.processes import ProcessManager
from vela_core.scope import Scope
from vela_core.tools import ToolContext

PY = sys.executable


def _ctx(folder, tmp_path, procs=None, pages=None):
    s = Scope()
    s.add(str(folder))
    return ToolContext(s, TurnChanges(tmp_path / "snap"), session_id="s1", procs=procs, pages=pages, vision=False)


SERVER = '''
import http.server, os, sys
class H(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a): pass
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
print(f"listening on http://localhost:{srv.server_address[1]}/", flush=True)
srv.serve_forever()
'''


def test_start_process_reports_url_and_stops_tree(tmp_path):
    d = tmp_path / "app"
    d.mkdir()
    (d / "srv.py").write_text(SERVER)
    (d / "garbled.html").write_text("<h1>你好</h1>")
    (d / "index.html").write_text("<meta charset=utf-8><h1>你好</h1><button id=b onclick=\"document.body.dataset.x=1;nope()\">点我</button>")
    pm = ProcessManager()
    ctx = _ctx(d, tmp_path, procs=pm, pages=PageChecker())
    tools = code_tools()
    r = tools["start_process"].run({"command": f'"{PY}" srv.py'}, ctx)
    assert not r.failed, r.text
    assert "本机地址：http://localhost:" in r.text and r.proc["running"]
    url = r.proc["urls"][0]
    again = tools["start_process"].run({"command": f'"{PY}" srv.py'}, ctx)
    assert "已经在后台运行" in again.text and len(pm.for_session("s1")) == 1
    page = tools["check_page"].run({"url": url + "index.html"}, ctx)
    assert "你好" in page.text and not page.failed
    garbled = tools["check_page"].run({"url": url + "garbled.html"}, ctx)
    assert garbled.failed and "乱码" in garbled.text
    clicked = tools["check_page"].run({"url": url + "index.html", "actions": [{"do": "click", "text": "点我"}]}, ctx)
    assert clicked.failed and "nope is not defined" in clicked.text  # 点了之后的脚本报错要报出来
    out = tools["process_output"].run({"id": r.proc["id"]}, ctx)
    assert "运行中" in out.text
    stop = tools["stop_process"].run({"id": r.proc["id"]}, ctx)
    assert not stop.proc["running"]
    ctx.pages.close()


def test_process_that_exits_fast_is_an_error(tmp_path):
    d = tmp_path / "app"
    d.mkdir()
    ctx = _ctx(d, tmp_path, procs=ProcessManager())
    r = code_tools()["start_process"].run({"command": f'"{PY}" -c "import sys; print(\'boom\'); sys.exit(3)"'}, ctx)
    assert r.failed and "boom" in r.text and "退出码 3" in r.text


def test_stop_session_kills_its_processes(tmp_path):
    pm = ProcessManager()
    p = pm.start("s9", f'"{PY}" -c "import time; time.sleep(60)"', tmp_path, {"PATH": ""})
    assert p.running
    pm.stop_session("s9")
    pm.wait(p, 5, None)
    assert not p.running and not pm.for_session("s9")


def test_check_page_refuses_outside(tmp_path):
    d = tmp_path / "app"
    d.mkdir()
    ctx = _ctx(d, tmp_path, pages=object())
    t = code_tools()["check_page"]
    assert "只能打开本机地址" in t.run({"url": "https://example.com"}, ctx).text
    with pytest.raises(Exception):
        t.run({"url": str(tmp_path / "other.html")}, ctx)


@pytest.mark.parametrize("cmd,bad", [("node server.js &", True), ("nohup python app.py", True),
                                     ("npm test 2>&1 | tail -5", False), ('curl "http://x/?a=1&b=2"', False),
                                     ("npm install && npm run build", False)])
def test_run_command_refuses_backgrounding(tmp_path, cmd, bad):
    if sys.platform == "win32":
        pytest.skip("cmd.exe 里 & 是顺序执行")
    t = code_tools()["run_command"]
    assert bool(t.precheck({"command": cmd}, _ctx(tmp_path, tmp_path))) is bad


def test_plan_tool_normalizes():
    t = code_tools()["update_plan"]
    r = t.run({"items": [{"text": "建页面", "status": "done"}, {"text": "写逻辑", "status": "doing"}, "测试", {"text": ""}]}, None)
    assert [x["status"] for x in r.plan] == ["done", "doing", "todo"] and "1/3" in r.text


def test_project_info_empty_and_manifest(tmp_path):
    assert "新项目" in project_info.describe(tmp_path)
    (tmp_path / "package.json").write_text(json.dumps({"scripts": {"dev": "vite"}, "dependencies": {"vue": "3"}}))
    (tmp_path / "AGENTS.md").write_text("测试用 npm test")
    (tmp_path / "node_modules").mkdir()
    info = project_info.describe(tmp_path)
    assert "dev=`vite`" in info and "vue" in info and "测试用 npm test" in info and "node_modules/（依赖" in info


def test_new_project_git_init_and_first_commit_works(tmp_path):
    d = tmp_path / "新项目"
    d.mkdir()
    if not gitinfo.init(d):
        pytest.skip("没装 git")
    assert (d / ".gitignore").exists() and gitinfo.branch(d)
    (d / "a.txt").write_text("x")
    ok, h = gitinfo.commit(d, [d / "a.txt"], "加 a")
    assert ok, h


@pytest.mark.skipif(sys.platform == "win32", reason="用 sh 脚本冒充 java")
def test_tool_stub_that_fails_is_not_installed(tmp_path, monkeypatch):
    # Mac 没装 JDK 时 /usr/bin/java 存在，但 -version 退出码 1；不能报成「已装」
    stub = tmp_path / "java"
    stub.write_text("#!/bin/sh\necho 'Unable to locate a Java Runtime.' >&2\nexit 1\n")
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    assert project_info._version(["java", "-version"]) is None


def test_check_page_clicks_roleless_elements_by_ref_across_calls(tmp_path):
    """div + onclick 没有角色，只能按 ref 点；ref 取自上一次的结果，前面操作照抄、新操作追加时仍指同一个元素。"""
    import re

    d = tmp_path / "app"
    d.mkdir()
    (d / "list.html").write_text(
        "<meta charset=utf-8><div style='cursor:pointer' onclick=\"document.getElementById('o').innerHTML="
        "'<div style=cursor:pointer onclick=&quot;document.title=\\'第二层\\'&quot;>打开详情</div>'\">从这里开始.md</div>"
        "<div id=o></div>")
    ctx = _ctx(d, tmp_path, pages=PageChecker())
    tool = code_tools()["check_page"]
    url = str(d / "list.html")

    def ref_of(text, label):
        m = re.search(r"\[ref=(e\d+)\] \[cursor=pointer\]:(?:\s*|\n\s+- \"?)" + re.escape(label), text)
        assert m, text
        return m.group(1)

    first = tool.run({"url": url}, ctx)
    r1 = ref_of(first.text, "从这里开始.md")
    second = tool.run({"url": url, "actions": [{"do": "click", "ref": r1}]}, ctx)
    assert not second.failed and "打开详情" in second.text, second.text
    r2 = ref_of(second.text, "打开详情")
    third = tool.run({"url": url, "actions": [{"do": "click", "ref": r1}, {"do": "click", "ref": r2}]}, ctx)
    assert not third.failed and "页面：第二层" in third.text, third.text
    stale = tool.run({"url": url, "actions": [{"do": "click", "ref": "e999"}]}, ctx)
    assert stale.failed and "找不到 ref e999" in stale.text
    ctx.pages.close()


def test_start_process_sandbox_allows_own_dir(tmp_path):
    from vela_core.code_tools import writable_roots

    d = tmp_path / "app"
    d.mkdir()
    own = tmp_path / "agent"
    own.mkdir()
    (own / "srv.py").write_text(
        "import http.server, pathlib\n"
        "pathlib.Path('vite.tmp').write_text('ok')\n"
        "srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), http.server.SimpleHTTPRequestHandler)\n"
        "print(f'listening on http://127.0.0.1:{srv.server_address[1]}/', flush=True)\n"
        "srv.serve_forever()\n"
    )
    pm = ProcessManager()
    ctx = _ctx(d, tmp_path, procs=pm)
    ctx.scope.own = own
    assert own in writable_roots(ctx)
    tools = code_tools()
    r = tools["start_process"].run({"command": f'"{PY}" srv.py', "cwd": str(own)}, ctx)
    try:
        assert not r.failed, r.text
        assert (own / "vite.tmp").read_text() == "ok"
    finally:
        pm.shutdown()
