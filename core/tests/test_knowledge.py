"""记住的事 + 以前的对话：中文切词检索、注入（装得下整份 / 装不下按相关性挑）、工具、旧库补索引。"""
import asyncio
import sqlite3

from vela_core import agent, knowledge
from vela_core.llm import StepResult
from vela_core.search import grams, match_query
from vela_core.store import Store

from test_agent_loop import FakeLLM, call


def test_grams_handle_two_char_words_and_ascii():
    assert grams("报表模板 Q3汇总.xlsx") == ["报表", "表模", "模板", "q3", "汇总", "xlsx"]
    assert grams("表") == ["表"]
    assert match_query('说"明') == '"说" OR "明"'  # 单字段各自成词，引号转义
    assert match_query("!!!") == ""


def test_kb_search_ranks_title_and_keywords(tmp_path):
    st = Store(tmp_path / "db.sqlite")
    st.kb_save(title="公文落款格式", content="落款写单位全称，日期用阿拉伯数字，右空四字。")
    st.kb_save(title="差旅费", content="出差回来五个工作日内交到财务科。", keywords="报销 出差 发票")
    st.kb_save(title="常用模板位置", content="通知模板在 D:\\模板\\通知.docx")
    assert st.kb_search("怎么报销")[0]["title"] == "差旅费"  # 靠关键词命中，正文里没有「报销」
    assert st.kb_search("落款日期怎么写")[0]["title"] == "公文落款格式"
    assert st.kb_search("天气") == []


def test_folder_scoped_entries_stay_in_their_folder(tmp_path):
    st = Store(tmp_path / "db.sqlite")
    st.kb_save(title="跑测试", content="python -m pytest -q", scope="/repo/a")
    st.kb_save(title="单位", content="某某市统计局")
    assert {e["title"] for e in st.kb_list("/repo/a")} == {"跑测试", "单位"}
    assert {e["title"] for e in st.kb_list("")} == {"单位"}
    assert {e["title"] for e in st.kb_list("/repo/b")} == {"单位"}


def test_context_full_when_it_fits_else_relevant_plus_index(tmp_path, monkeypatch):
    st = Store(tmp_path / "db.sqlite")
    st.kb_save(title="单位", content="某某市统计局办公室")
    ctx = knowledge.context(st, "随便什么", "")
    assert "**单位**：某某市统计局办公室" in ctx and "没带上" not in ctx
    monkeypatch.setattr(knowledge, "BUDGET_CHARS", 120)
    for i in range(20):
        st.kb_save(title=f"杂项{i}", content="与本题无关的内容" * 3)
    st.kb_save(title="差旅费报销", content="五个工作日内交财务科")
    ctx = knowledge.context(st, "差旅费怎么报销", "")
    assert "**差旅费报销**" in ctx  # 相关的挑上了
    assert "这次没带上" in ctx and "search_memory" in ctx  # 其余的列标题


def test_remember_updates_instead_of_duplicating(tmp_path):
    st = Store(tmp_path / "db.sqlite")
    tools = {t.name: t for t in knowledge.memory_tools(st, "chat")}
    r = tools["remember"].run({"title": "落款", "content": "写单位全称"}, None)
    assert r.text == "已记下「落款」"
    r = tools["remember"].run({"title": "落款", "content": "写单位全称，盖章"}, None)
    assert r.text == "已更新「落款」" and len(st.kb_list(None)) == 1
    r = tools["remember"].run({"title": "落款格式", "content": "x", "replaces": "落款"}, None)
    assert [e["title"] for e in st.kb_list(None)] == ["落款格式"]
    over = tools["remember"].run({"title": "长", "content": "字" * 700}, None)
    assert over.failed and "要删掉至少 100 字" in over.text and "第 600 字在" in over.text
    assert tools["forget"].run({"title": "落款格式"}, None).text == "已删掉「落款格式」" and not st.kb_list(None)


def test_code_mode_remembers_per_folder_unless_everywhere(tmp_path):
    st = Store(tmp_path / "db.sqlite")
    tools = {t.name: t for t in knowledge.memory_tools(st, "code", "/repo")}
    tools["remember"].run({"title": "跑测试", "content": "pytest -q"}, None)
    tools["remember"].run({"title": "回复用中文", "content": "x", "everywhere": True}, None)
    assert {e["title"]: e["scope"] for e in st.kb_list(None)} == {"跑测试": "/repo", "回复用中文": ""}


def test_search_history_finds_old_turns_and_fetches_full_text(tmp_path):
    st = Store(tmp_path / "db.sqlite")
    s = st.create_session()
    t = st.create_turn(s["id"], "把三季度各科室的报表合并成一张", "")
    st.finish_turn(t["id"], display={"text": "合并好了：12 个科室共 486 行，去掉 37 行重复。"}, changes={}, status="done")
    tool = {x.name: x for x in knowledge.memory_tools(st, "chat")}["search_history"]
    r = tool.run({"query": "上次合并报表"}, None)
    assert t["id"] in r.text and "486 行" in r.text
    full = tool.run({"ref": t["id"]}, None)
    assert "三季度" in full.text and "不是文件现在的样子" in full.text
    st.delete_session(s["id"])
    assert "没找到" in tool.run({"query": "合并报表"}, None).text


def test_old_database_gets_turn_index_backfilled(tmp_path):
    st = Store(tmp_path / "db.sqlite")
    s = st.create_session()
    t = st.create_turn(s["id"], "核对一下花名册里的身份证位数", "")
    st.finish_turn(t["id"], display={"text": "有 3 行不是 18 位"}, changes={}, status="done")
    db = sqlite3.connect(tmp_path / "db.sqlite")
    db.execute("DELETE FROM turns_fts")  # 模拟检索功能上线之前的库
    db.commit()
    db.close()
    st2 = Store(tmp_path / "db.sqlite")
    assert [x["id"] for x in st2.search_turns("花名册")] == [t["id"]]


def test_turn_injects_knowledge_and_remember_shows_in_summary(tmp_path):
    st = Store(tmp_path / "db.sqlite")
    st.kb_save(title="单位", content="某某市统计局")
    s = st.create_session()
    t = st.create_turn(s["id"], "以后通知都用仿宋三号", "")
    llm = FakeLLM([StepResult(tool_calls=[call("remember", {"title": "通知字体", "content": "仿宋三号"})]),
                   StepResult(content="好的，以后照这个来。")])
    events = []
    asyncio.run(agent.run_turn(llm=llm, store=st, session_id=s["id"], turn_id=t["id"], user_text="以后通知都用仿宋三号",
                               ctl=agent.TurnControl(emit=events.append), data_dir=tmp_path, vision=True))
    first_user = llm.seen[0][-1]["content"]
    assert "[记住的事]" in first_user and "某某市统计局" in first_user
    assert not any(e["type"] == "confirm" for e in events)  # 记东西不弹确认卡
    turn = st.list_turns(s["id"])[0]
    assert "记住了 1 件事" in turn["display"]["summary"]
    assert st.kb_find("通知字体", "")["content"] == "仿宋三号"
