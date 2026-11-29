"""代码模式：改文件 / 运行命令的工具、改动面板（逐行对比、全部撤销、提交）、两次运行之间的副本不互相覆盖。"""
import asyncio
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from vela_core import agent, panel
from vela_core.changes import TurnChanges, undo
from vela_core.code_tools import _DANGER, _is_readonly, code_tools
from vela_core.llm import StepResult
from vela_core.scope import Scope
from vela_core.store import Store
from vela_core.tools import ToolContext

from test_agent_loop import FakeLLM, call

PY = sys.executable


def _ctx(folder, tmp_path, turn="t1"):
    s = Scope()
    s.add(str(folder))
    return ToolContext(s, TurnChanges(tmp_path / "snap" / turn))


def _quote(p):
    return f'"{p}"'


def test_edit_file_needs_unique_match_and_backs_up(tmp_path):
    d = tmp_path / "repo"
    d.mkdir()
    f = d / "a.py"
    f.write_text("x = 1\ny = 1\n")
    t = code_tools()["edit_file"]
    ctx = _ctx(d, tmp_path)
    r = t.run({"path": str(f), "find": "= 1", "replace": "= 2"}, ctx)
    assert r.failed and "出现了 2 次" in r.text and f.read_text() == "x = 1\ny = 1\n"
    r = t.run({"path": str(f), "find": "x = 1", "replace": "x = 2"}, ctx)
    assert not r.failed and f.read_text() == "x = 2\ny = 1\n"
    card = t.confirm({"path": str(f), "find": "y = 1", "replace": "y = 3"}, ctx)
    assert card["title"] == "要改 a.py，可以吗？" and "+1 −1" in card["body"] and "+y = 3" in card["detail"]
    ctx.changes.finalize()
    undo(ctx.changes, tmp_path / "trash")
    assert f.read_text() == "x = 1\ny = 1\n"


def test_run_command_records_changes_and_output(tmp_path):
    d = tmp_path / "repo"
    d.mkdir()
    (d / "keep.txt").write_text("原样")
    (d / "gone.txt").write_text("要被删")
    ctx = _ctx(d, tmp_path)
    t = code_tools()["run_command"]
    code = "import os; open('new.txt','w').write('n'); os.remove('gone.txt'); print('完成')"
    r = t.run({"command": f"{_quote(PY)} -c \"{code}\""}, ctx)
    assert not r.failed, r.text
    assert "完成" in r.term["out"] and r.term["code"] == 0
    assert {p.split("/")[-1] for p in ctx.changes.items} == {"new.txt", "gone.txt"}
    ctx.changes.finalize()
    res = undo(ctx.changes, tmp_path / "trash")
    assert (d / "gone.txt").read_text() == "要被删" and not (d / "new.txt").exists()
    assert len(res["restored"]) == 1 and len(res["removed"]) == 1


def test_second_command_does_not_overwrite_first_runs_backups(tmp_path):
    """两次运行之间副本序号不重置：第一次运行改掉的 a 的副本不能被第二次运行拷 b 时覆盖。"""
    d = tmp_path / "repo"
    d.mkdir()
    (d / "a.txt").write_text("A0")
    (d / "b.txt").write_text("B0")
    ctx = _ctx(d, tmp_path)
    t = code_tools()["run_command"]
    t.run({"command": f"{_quote(PY)} -c \"open('a.txt','w').write('A1')\""}, ctx)
    t.run({"command": f"{_quote(PY)} -c \"open('b.txt','w').write('B1')\""}, ctx)
    ctx.changes.finalize()
    undo(ctx.changes, tmp_path / "trash")
    assert (d / "a.txt").read_text() == "A0" and (d / "b.txt").read_text() == "B0"
    owned = {c.backup for c in ctx.changes.items.values()}
    assert {str(p) for p in (tmp_path / "snap" / "t1").glob("pre_*")} == owned  # 没用上的预备份轮末删掉


def test_run_command_timeout_and_stop(tmp_path):
    d = tmp_path / "repo"
    d.mkdir()
    ctx = _ctx(d, tmp_path)
    ctx.should_stop = lambda: True
    r = code_tools()["run_command"].run({"command": f"{_quote(PY)} -c \"import time; time.sleep(30)\"", "timeout": 5}, ctx)
    assert r.failed and r.term["code"] is None and "停下" in r.term["stopped"]


def test_command_classification():
    assert _is_readonly("git status") and _is_readonly("ls -la")
    assert not _is_readonly("git status > out.txt") and not _is_readonly("pytest -q")
    for c in ("rm -rf build", "git push origin main", "rmdir /s /q out", "git reset --hard HEAD~1", "del /q *.log"):
        assert _DANGER.search(c), c
    for c in ("pytest -q", "git commit -m x", "npm run build", "python rm.py"):
        assert not _DANGER.search(c), c


def test_dangerous_command_always_asks(tmp_path):
    d = tmp_path / "repo"
    d.mkdir()
    card = code_tools()["run_command"].confirm({"command": "git push"}, _ctx(d, tmp_path))
    assert card["always"]
    assert code_tools()["run_command"].confirm({"command": "git log -3"}, _ctx(d, tmp_path)) is None


def test_search_files(tmp_path):
    d = tmp_path / "repo"
    (d / "node_modules").mkdir(parents=True)
    (d / "src").mkdir()
    (d / "src" / "m.py").write_text("def parse_dates(col):\n    pass\n")
    (d / "node_modules" / "x.js").write_text("parse_dates")
    r = code_tools()["search_files"].run({"pattern": "PARSE_DATES"}, _ctx(d, tmp_path))
    assert r.text.strip() == "src/m.py:1: def parse_dates(col):".replace("/", __import__("os").sep)


def _code_turn(tmp_path, folder, script, on=None):
    store = Store(tmp_path / "db.sqlite")
    s = store.create_session("code")
    sc = Scope()
    sc.add(str(folder))
    store.update_session(s["id"], scope=sc.to_json())
    t = store.create_turn(s["id"], "改一下", "")
    events = []

    async def go():
        ctl = None

        def emit(ev):
            events.append(ev)
            if on:
                on(ev, ctl)

        ctl = agent.TurnControl(emit=emit)
        llm = FakeLLM(script)
        await agent.run_turn(llm=llm, store=store, session_id=s["id"], turn_id=t["id"], user_text="改一下",
                             ctl=ctl, data_dir=tmp_path, vision=True)
        return llm

    llm = asyncio.run(go())
    return store, store.get_session(s["id"]), events, llm


def test_code_turn_panel_undo_all(tmp_path):
    d = tmp_path / "repo"
    d.mkdir()
    f = d / "export.py"
    f.write_text("a = 1\nb = 2\nc = 3\n")
    script = [StepResult(tool_calls=[call("edit_file", {"path": str(f), "find": "b = 2", "replace": "b = 20\nb2 = 21"}),
                                     call("run_command", {"command": f"{_quote(PY)} -c \"print('12 passed')\""}, 1)]),
              StepResult(content="改好了，测试过了。")]

    def on(ev, ctl):
        if ev["type"] == "confirm":
            asyncio.get_event_loop().call_soon(ctl.resolve_confirm, ev["id"], True, False)

    store, sess, events, llm = _code_turn(tmp_path, d, script, on)
    assert llm.seen[0][0]["content"].startswith("你是装在用户电脑上的编程助手")
    assert "[文件夹]" in llm.seen[0][-1]["content"]
    assert sum(1 for e in events if e["type"] == "confirm") == 2  # 改文件、运行命令各问一次
    data = panel.session_changes(store, sess)
    assert [x["rel"] for x in data["files"]] == ["export.py"]
    assert (data["add"], data["rem"]) == (2, 1)
    lines = data["files"][0]["hunks"][0]["lines"]
    assert {"t": "-", "o": 2, "s": "b = 2"} in lines and {"t": "+", "n": 3, "s": "b2 = 21"} in lines
    term = panel.terminal(store, sess)
    assert term and "12 passed" in term[0]["out"]
    res = panel.undo_all(store, sess, tmp_path)
    assert f.read_text() == "a = 1\nb = 2\nc = 3\n" and res["restored"]
    assert panel.session_changes(store, store.get_session(sess["id"]))["files"] == []


@pytest.mark.skipif(not shutil.which("git"), reason="没有 git")
def test_commit_moves_the_baseline(tmp_path):
    d = tmp_path / "repo"
    d.mkdir()
    g = lambda *a: subprocess.run(["git", *a], cwd=d, capture_output=True, check=True)
    g("init", "-q")
    g("config", "user.email", "t@t")
    g("config", "user.name", "t")
    (d / "a.py").write_text("x = 1\n")
    (d / "mine.py").write_text("用户自己的\n")
    g("add", ".")
    g("commit", "-qm", "init")
    (d / "mine.py").write_text("用户自己没提交的改动\n")
    script = [StepResult(tool_calls=[call("edit_file", {"path": str(d / "a.py"), "find": "x = 1", "replace": "x = 2"})]),
              StepResult(content="好")]
    store_, sess, _, _ = _code_turn(tmp_path, d, script, lambda ev, ctl: ev["type"] == "confirm" and
                                    asyncio.get_event_loop().call_soon(ctl.resolve_confirm, ev["id"], True, False))
    data = panel.session_changes(store_, sess)
    assert data["git"]["branch"] and [x["rel"] for x in data["files"]] == ["a.py"]
    r = panel.commit(store_, sess, "x 改成 2")
    assert r["ok"] and r["files"] == 1
    log = subprocess.run(["git", "show", "--stat", "--format=%s", "HEAD"], cwd=d, capture_output=True, text=True).stdout
    assert "x 改成 2" in log and "a.py" in log and "mine.py" not in log  # 用户自己的改动不跟着提交
    sess = store_.get_session(sess["id"])
    assert panel.session_changes(store_, sess)["files"] == []  # 提交过的不再算「改动」
    assert json.loads(json.dumps(sess["meta"]))["commit"]["hash"] == r["hash"]


@pytest.mark.skipif(sys.platform == "win32", reason="cmd 没有 pipefail")
def test_failure_through_a_pipe_still_counts_as_failure(tmp_path):
    d = tmp_path / "repo"
    d.mkdir()
    r = code_tools()["run_command"].run({"command": f"{_quote(PY)} -c \"import sys; print('F'); sys.exit(1)\" | tail -5"},
                                        _ctx(d, tmp_path))
    assert r.failed and r.term["code"] == 1


def test_undo_one_file_leaves_the_rest_and_undo_all_stays_quiet(tmp_path):
    d = tmp_path / "repo"
    d.mkdir()
    a, b = d / "a.py", d / "b.py"
    a.write_text("x = 1\n")
    b.write_text("y = 1\n")
    script = [StepResult(tool_calls=[call("edit_file", {"path": str(a), "find": "x = 1", "replace": "x = 2"}),
                                     call("edit_file", {"path": str(b), "find": "y = 1", "replace": "y = 2"}, 1),
                                     call("write_file", {"path": str(d / "new.py"), "content": "z = 1\n"}, 2)]),
              StepResult(content="改好了")]

    def on(ev, ctl):
        if ev["type"] == "confirm":
            asyncio.get_event_loop().call_soon(ctl.resolve_confirm, ev["id"], True, True)

    store, sess, _, _ = _code_turn(tmp_path, d, script, on)
    assert panel.undo_file(store, sess, str(a), tmp_path)["ok"]
    assert a.read_text() == "x = 1\n" and b.read_text() == "y = 2\n"
    assert panel.undo_file(store, sess, str(d / "new.py"), tmp_path)["ok"] and not (d / "new.py").exists()
    assert [f["rel"] for f in panel.session_changes(store, sess)["files"]] == ["b.py"]
    b.write_text("y = 3\n")  # 用户自己又改了 b
    assert not panel.undo_file(store, sess, str(b), tmp_path)["ok"] and b.read_text() == "y = 3\n"
    res = panel.undo_all(store, sess, tmp_path)
    assert [s["path"] for s in res["skipped"]] == [str(b)]  # 单个撤销过的 a / new.py 不报成「又被改过」


def _risk(cmd, folder, **kw):
    from vela_core import cmd_risk
    return cmd_risk.classify(cmd, folder, [folder], kw.get("readonly", []), _DANGER, False)


def test_delete_risk_by_target(tmp_path):
    """eval 里命中 _DANGER 的 28 条全是清理自己造的文件：文件夹里的撤得回，不该每次都问；推送 / 改历史照旧。"""
    d = tmp_path / "repo"
    (d / ".git").mkdir(parents=True)
    (d / "todo.json").write_text("[]")
    # 文件夹里、拍得了快照：撤得回
    for c in ("rm -f todo.json", "rm -f todo.json todo.json.tmp; python3 -m pytest -q 2>&1 | tail -20",
              "rm -rf .tmp_export_check && git status --short", "rm -f e2e.json\npython3 todo.py --file e2e.json",
              f'cd "{d}" && rm -r _smoke', "rm -rf _smoke 2>/dev/null"):
        assert _risk(c, d).level == "undoable", c
    # 可再生目录、系统临时目录：和普通命令一样
    for c in ("rm -rf __pycache__ tests/__pycache__ .pytest_cache", "rm -rf node_modules",
              "rm -rf /tmp/jzb2", "rm -rf .pytest_cache /tmp/hdr_no.txt"):
        assert _risk(c, d).level == "regen", c
    # 撤不回：每次都问
    for c, kind in (("git push origin main", "push"), ("git reset --hard HEAD~1", "history"),
                    ("rm -rf todo.json && git push", "push"), ("rm -rf .git", "delete"), ("rm -rf ../other", "delete"),
                    (f"rm -rf {d}", "delete"), ("rm -rf ~/x", "delete"), ("rm -rf *.json", "delete"),
                    ("rm -rf $OUT", "delete"), ("rm -rf $(cat list)", "delete"), (f"rm -rf {Path.home() / 'nx-not-in-folder'}", "delete"),
                    ("cd $HOME && rm -rf x", "delete"), ("(cd sub && rm -rf x)", "delete"), ("drop table users", "other")):
        r = _risk(c, d)
        assert r.level == "always" and r.kind == kind, (c, r)
    assert _risk("pytest -q", d) is None


def test_delete_risk_readonly_and_big_folder(tmp_path, monkeypatch):
    from vela_core import cmd_risk
    d = tmp_path / "ws"
    (d / "svc").mkdir(parents=True)
    assert _risk("rm -rf svc/out", d, readonly=[d / "svc"]).level == "always"
    monkeypatch.setattr(cmd_risk, "SNAPSHOT_MAX_FILES", 1)
    for i in range(3):
        (d / f"f{i}").write_text("x")
    r = _risk("rm -f f0", d)
    assert r.level == "always" and "拍不了副本" in r.reason


def test_delete_risk_windows_shapes(tmp_path):
    from vela_core import cmd_risk
    d = tmp_path / "repo"
    d.mkdir()
    win = lambda c: cmd_risk.classify(c, d, [d], [], _DANGER, True)  # noqa: E731
    assert win("del /q todo.json").level == "undoable"
    assert win("rmdir /s /q _smoke & dir").level == "undoable"
    assert win("Remove-Item -Recurse -Force -Path out").level == "undoable"
    assert win("rmdir /s /q __pycache__").level == "regen"
    if sys.platform == "win32":  # 别的系统上 Path 不认 C:\ 是绝对路径
        assert win("del /s /q C:\\Windows\\Temp2\\x").level == "always"


def test_delete_card_skippable_when_undoable(tmp_path):
    d = tmp_path / "repo"
    d.mkdir()
    t = code_tools()["run_command"]
    card = t.confirm({"command": "rm -f todo.json"}, _ctx(d, tmp_path))
    assert not card.get("always") and "todo.json" in card["title"] and "撤回" in card["body"]
    card = t.confirm({"command": "rm -rf ../x"}, _ctx(d, tmp_path))
    assert card["always"] and "撤不回" in card["title"] and "远端" not in card["title"]
    card = t.confirm({"command": "git push"}, _ctx(d, tmp_path))
    assert card["always"] and "推送到远端" in card["title"]
