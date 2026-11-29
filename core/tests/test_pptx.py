"""PowerPoint：读成带 [#编号] 的页，edit_pptx 在原件上改（确认卡说人话、可撤销），桌面端没有的工具不出现在描述和回执里。"""
import asyncio

from pptx import Presentation
from pptx.util import Inches

from vela_core.changes import TurnChanges, undo
from vela_core.llm import StepResult
from vela_core.tools import all_tools

from test_agent_loop import call, run

GONE = ("view_pptx", "pptx_to_slides", "rollback_file", "演示稿", "工作区", "export_pptx", "slides.html")


def _deck(path):
    prs = Presentation()
    s = prs.slides.add_slide(prs.slide_layouts[5])  # 仅标题
    s.shapes.title.text = "2025 年工作总结"
    rows = s.shapes.add_table(2, 2, Inches(1), Inches(2), Inches(6), Inches(1.5)).table
    rows.cell(0, 0).text, rows.cell(0, 1).text = "科室", "完成数"
    rows.cell(1, 0).text, rows.cell(1, 1).text = "办公室", "12"
    prs.save(path)
    return s.shapes.title.shape_id, [sh for sh in s.shapes if sh.has_table][0].shape_id


def test_description_has_no_unavailable_tools():
    d = all_tools()["edit_pptx"].schema["function"]["description"]
    assert "replace_text" in d and not [w for w in GONE if w in d]


def test_read_then_edit_with_card_and_undo(tmp_path):
    d = tmp_path / "w"
    d.mkdir()
    f = d / "总结.pptx"
    title_id, table_id = _deck(f)
    original = f.read_bytes()
    script = [StepResult(tool_calls=[call("read_file", {"path": str(f)})]),
              StepResult(tool_calls=[call("edit_pptx", {"path": str(f), "ops": [
                  {"op": "replace_text", "find": "2025", "replace": "2026"},
                  {"op": "set_cell", "slide": 1, "shape": table_id, "row": 2, "col": 2, "text": "15"}]})]),
              StepResult(content="改好了")]
    cards = []

    def on(ev, ctl):
        if ev["type"] == "confirm":
            cards.append(ev)
            asyncio.get_event_loop().call_soon(ctl.resolve_confirm, ev["id"], True, False)

    store, sid, events, _ = run(tmp_path, script, on, folder=d)
    hist = store.get_session(sid)["history"]
    read_res, edit_res = [m["content"] for m in hist if m["role"] == "tool"]
    assert f"[#{table_id} 表格" in read_res and "2025 年工作总结" in read_res and "办公室" in read_res
    assert not [w for w in GONE if w in read_res + edit_res], edit_res
    assert "✓" in edit_res and not edit_res.startswith("错误")
    assert cards[0]["title"] == "要改《总结.pptx》，可以吗？"
    assert cards[0]["body"].startswith("替换文字（整份）、改表格（第 1 页）。")
    prs = Presentation(str(f))
    assert prs.slides[0].shapes.title.text == "2026 年工作总结"
    tbl = [sh for sh in prs.slides[0].shapes if sh.has_table][0].table
    assert tbl.cell(1, 1).text == "15"

    turn = store.list_turns(sid)[0]
    assert turn["display"]["undoable"]
    undo(TurnChanges.from_json(tmp_path / "snap", turn["changes"]), tmp_path / "trash")
    assert f.read_bytes() == original


def test_failed_edit_is_an_error_and_file_untouched(tmp_path):
    d = tmp_path / "w"
    d.mkdir()
    f = d / "a.pptx"
    _deck(f)
    before = f.read_bytes()
    tools = all_tools()
    from vela_core.scope import Scope
    from vela_core.tools import ToolContext

    sc = Scope()
    sc.add(str(d))
    ctx = ToolContext(scope=sc, changes=TurnChanges(tmp_path / "snap"))
    r = tools["edit_pptx"].run({"path": str(f), "ops": [{"op": "replace_text", "find": "不存在的字", "replace": "x"}]}, ctx)
    assert r.failed and f.read_bytes() == before


def test_card_names_pages_per_action():
    from vela_core.tools import _pptx_summary

    ops = [{"op": "set_notes", "slide": i, "text": "x"} for i in (1, 2, 3, 4)] + [{"op": "delete_slides", "slides": [5]}]
    assert _pptx_summary({"ops": ops}) == "改备注（第 1–4 页）、删页（第 5 页）。"
