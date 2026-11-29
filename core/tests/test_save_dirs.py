"""没拖文件夹时，新产出可以新建在桌面 / 文稿 / 下载，但碰不了那里已有的文件。"""
import asyncio

import pytest

from vela_core import agent
from vela_core.llm import StepResult
from vela_core.scope import OutOfScope, Scope
from vela_core.tools import ToolContext
from test_agent_loop import call, run


def test_save_dir_is_create_only(tmp_path):
    desk = tmp_path / "Desktop"
    desk.mkdir()
    (desk / "旧.docx").write_text("x")
    s = Scope(save_dirs=[desk])
    assert s.writable(str(desk / "报告.docx")) == desk / "报告.docx"
    assert s.writable(str(desk / "新文件夹" / "报告.docx"))
    with pytest.raises(OutOfScope, match="已经存在"):
        s.writable(str(desk / "旧.docx"))
    with pytest.raises(OutOfScope):
        s.readable(str(desk / "旧.docx"))
    with pytest.raises(OutOfScope):
        s.writable(str(tmp_path / "别处.docx"))


def test_created_file_in_save_dir_stays_editable(tmp_path):
    desk = tmp_path / "Desktop"
    desk.mkdir()
    ctx = ToolContext(Scope(save_dirs=[desk]), changes=None)
    p = desk / "报告.md"
    p.write_text("v1")
    ctx.created(p)
    assert ctx.scope.readable(str(p)) == p and ctx.scope.writable(str(p)) == p
    # 建在桌面上的产出不让桌面变成脚本的当前目录：脚本能动整个文件夹
    assert ctx.scope.work_dir() is None and ctx.scope.files == []
    with pytest.raises(OutOfScope):
        ctx.scope.readable(str(desk / "别的.txt"))


def test_created_beside_given_file_still_counts_as_file(tmp_path):
    desk = tmp_path / "Desktop"
    desk.mkdir()
    given = desk / "原件.xlsx"
    given.write_text("x")
    ctx = ToolContext(Scope(files=[given], save_dirs=[desk]), changes=None)
    ctx.created(desk / "汇总.xlsx")
    assert ctx.scope.files == [given, desk / "汇总.xlsx"] and ctx.scope.saved == []


def test_save_dirs_not_persisted_but_saved_files_are(tmp_path):
    s = Scope(save_dirs=[tmp_path], saved=[tmp_path / "a.docx"])
    assert "save_dirs" not in s.to_json()
    assert Scope.from_json(s.to_json()).saved == [tmp_path / "a.docx"]


def test_empty_scope_can_save_to_desktop(tmp_path, monkeypatch):
    desk = tmp_path / "Desktop"
    desk.mkdir()
    (desk / "旧.txt").write_text("别动")
    monkeypatch.setattr(agent, "default_save_dirs", lambda: [desk])
    script = [StepResult(tool_calls=[call("write_file", {"path": str(desk / "旧.txt"), "content": "覆盖"})]),
              StepResult(tool_calls=[call("write_file", {"path": str(desk / "报告.md"), "content": "# 报告"}, 1)]),
              StepResult(content="存到桌面了")]
    cards = []

    def on(ev, ctl):
        if ev["type"] == "confirm":
            cards.append(ev["title"])
            asyncio.get_event_loop().call_soon(ctl.resolve_confirm, ev["id"], True, False)

    store, sid, events, llm = run(tmp_path, script, on)
    assert (desk / "旧.txt").read_text() == "别动"
    assert (desk / "报告.md").read_text() == "# 报告"
    assert cards == ["要新建《报告.md》，可以吗？"]  # 覆盖那次没弹卡就被拒
    first_user = [m for m in llm.seen[0] if m["role"] == "user"][-1]["content"]
    assert "[可新建文件的位置]" in first_user and str(desk) in first_user
    refused = [m for m in llm.seen[1] if m["role"] == "tool"][0]["content"]
    assert "已经存在" in refused
    sc = store.get_session(sid)["scope"]
    assert sc["files"] == [] and sc["saved"] == [str(desk / "报告.md")]


def _run_py(ctx, code):
    from vela_core.tools import file_tools
    tool = next(t for t in file_tools() if t.name == "run_python")
    return tool.run({"code": code, "plan": ["测试"]}, ctx)


def test_script_output_in_save_dir_is_tracked(tmp_path):
    """评测 H2：脚本把比价表写到桌面，模型再读它被拒（「已经存在，不能覆盖」），只好另存一份「(1)」。
    脚本在存放处新建的文件要和工具新建的一样：记进 saved（读得回、改得了）、进本轮改动（撤得回）。"""
    from vela_core.changes import TurnChanges, undo
    desk, work = tmp_path / "Desktop", tmp_path / "材料"
    desk.mkdir(), work.mkdir()
    (desk / "旧.txt").write_text("别人的")
    ch = TurnChanges(tmp_path / "snap")
    ctx = ToolContext(Scope(folders=[work], save_dirs=[desk]), changes=ch)
    res = _run_py(ctx, f"open({str(desk / '表.txt')!r}, 'w').write('v1')")
    assert not res.failed and "表.txt" in res.text
    assert ctx.scope.readable(str(desk / "表.txt")) and str(desk / "表.txt") in ch.items
    # 接着改自己刚建的那份：不算「改了原有文件」
    res = _run_py(ctx, f"open({str(desk / '表.txt')!r}, 'w').write('v2')")
    assert "原来就有" not in res.text
    # 碰了桌面上原有的文件：说出来
    res = _run_py(ctx, f"open({str(desk / '旧.txt')!r}, 'a').write('!')")
    assert "旧.txt" in res.text and "原来就有" in res.text
    ch.finalize()
    out = undo(ch, tmp_path / "trash")
    assert str(desk / "表.txt") in out["removed"] and not (desk / "表.txt").exists()


def test_run_python_without_files_runs_in_scratch(tmp_path):
    """没给文件也能用脚本算数（评测 H1：从网页抄下来的金额心算加错了 1 万）。"""
    ctx = ToolContext(Scope(save_dirs=[]), changes=None)
    from vela_core.changes import TurnChanges
    ctx.changes = TurnChanges(tmp_path / "snap")
    res = _run_py(ctx, "import os; print(sum([380, 15600, 9800, 2560, 1020]), os.getcwd())")
    assert not res.failed and "29360" in res.text
    cwd = res.text.split()[-1]
    import os
    assert not os.path.exists(cwd) and ctx.scope.work_dir() is None


def test_new_file_confirm_says_where(tmp_path, monkeypatch):
    """确认卡上说清楚新文件存到哪：拖进来的文件夹说文件夹名，存放处说「桌面」这种叫法。"""
    from vela_core import scope as scope_mod
    from vela_core.tools import file_tools
    desk, reports = tmp_path / "Desktop", tmp_path / "各科室月报"
    desk.mkdir(), reports.mkdir()
    monkeypatch.setattr(scope_mod, "known_folders", lambda: {"desktop": desk})
    ctx = ToolContext(Scope(folders=[reports], save_dirs=[desk]), changes=None)
    w = next(t for t in file_tools() if t.name == "write_file")
    assert "存到「各科室月报」文件夹" in w.confirm({"path": str(reports / "汇总.md"), "content": "x"}, ctx)["body"]
    assert "存到桌面" in w.confirm({"path": str(desk / "汇总.md"), "content": "x"}, ctx)["body"]
    # 问的是「要新建」，按钮也说「建」；改已有文件还是「改吧」（不给 allow_label，界面用默认）
    assert w.confirm({"path": str(desk / "汇总.md"), "content": "x"}, ctx)["allow_label"] == "可以，建吧"
    (reports / "旧.md").write_text("v1")
    assert "allow_label" not in w.confirm({"path": str(reports / "旧.md"), "content": "x"}, ctx)
