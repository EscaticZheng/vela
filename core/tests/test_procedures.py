"""学会的做法：存下来、对得上的那条带全文、对不上的不带、脚本能直接取本轮跑成功的那段。"""
import asyncio

from vela_core import procedures
from vela_core.llm import StepResult
from vela_core.store import Store
from vela_core.tools import ToolContext
from vela_core.scope import Scope
from test_agent_loop import call, run


def _save(store, **kw):
    return procedures.procedure_tools(store)[0].run(kw, ToolContext(Scope(), changes=None))


def test_match_needs_real_overlap(tmp_path):
    st = Store(tmp_path / "db.sqlite")
    st.proc_save(title="季度差旅费核查（超标准 / 重复报销）", when_text="统计差旅费、查住宿超标准或重复报销", steps="1. 读明细")
    assert procedures.best_match(st.proc_list(), "帮我把四季度的差旅费也统计一下，看看有没有超标")
    assert procedures.best_match(st.proc_list(), "帮我写一份元旦放假通知") is None
    assert procedures.best_match(st.proc_list(), "帮我看一下这个文件") is None  # 只有泛泛的两字组


def test_context_full_for_hit_titles_for_rest(tmp_path):
    st = Store(tmp_path / "db.sqlite")
    st.proc_save(title="差旅费核查", when_text="统计差旅费 超标准", steps="按晚折算", script="print(1)")
    st.proc_save(title="周报汇总", when_text="把各科周报合成一份", steps="逐个读")
    text, hit = procedures.context(st, "统计三季度差旅费")
    assert hit["title"] == "差旅费核查" and "按晚折算" in text and "print(1)" in text and "周报汇总" in text
    assert "逐个读" not in text
    text, hit = procedures.context(st, "今天天气怎么样")
    assert hit is None and "差旅费核查" in text and "按晚折算" not in text


def test_save_defaults_to_last_writing_script_and_updates(tmp_path):
    st = Store(tmp_path / "db.sqlite")
    tool = procedures.procedure_tools(st)[0]
    ctx = ToolContext(Scope(), changes=None)
    ctx.scripts += ["print('旧')", "print('新')"]
    assert "带脚本" in tool.run({"title": "差旅费核查", "when": "差旅费", "steps": "v1"}, ctx).text
    assert st.proc_list()[0]["script"] == "print('新')"
    assert "已更新" in tool.run({"title": "差旅费核查", "when": "差旅费", "steps": "v2", "no_script": True}, ctx).text
    [e] = st.proc_list()
    assert e["steps"] == "v2" and e["script"] == ""
    assert tool.run({"title": "x", "when": "y", "steps": "长" * 2000}, ctx).failed


def test_turn_shows_procedure_step_and_counts_use(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    store.proc_save(title="做事流程", when_text="做事 处理事情", steps="第一步做事")
    events = []
    _, sid, events, llm = run(tmp_path, [StepResult(content="做完了")])
    first_user = [m for m in llm.seen[0] if m["role"] == "user"][-1]["content"]
    assert "第一步做事" in first_user
    assert any(e.get("label", "").startswith("照上次学会的做法") for e in events if e["type"] == "tool_end")
    assert Store(tmp_path / "db.sqlite").proc_list()[0]["uses"] == 1
