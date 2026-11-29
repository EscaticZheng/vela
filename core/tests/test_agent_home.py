"""模型自己的目录：下载、装技能放这里，读写不问、不进改动；每轮带上装过的技能。"""
import asyncio

import pytest

from vela_core import agent_home
from vela_core.llm import StepResult
from vela_core.scope import OutOfScope, Scope
from test_agent_loop import call, run

SKILL = """---
name: pdf-tools
description: >
  拆分、合并 PDF，
  提取表格
---
# PDF
步骤……
"""


def test_frontmatter_plain_quoted_and_folded():
    assert agent_home.frontmatter(SKILL) == {"name": "pdf-tools", "description": "拆分、合并 PDF， 提取表格"}
    assert agent_home.frontmatter('---\nname: "x"\ndescription: \'做 y\'\nlicense: MIT\n---\n') == {"name": "x", "description": "做 y"}
    assert agent_home.frontmatter("# 没有 frontmatter") == {}


def test_skills_found_anywhere_up_to_five_levels(tmp_path):
    home = agent_home.ensure(tmp_path)
    (home / "skills" / "pdf").mkdir(parents=True)
    (home / "skills" / "pdf" / "SKILL.md").write_text(SKILL, encoding="utf-8")
    (home / "skills" / "pdf" / "examples" / "x").mkdir(parents=True)  # skill 里面嵌的不算
    (home / "skills" / "pdf" / "examples" / "x" / "SKILL.md").write_text("---\nname: 示例\n---\n")
    (home / "repo-main" / "skills" / "docx").mkdir(parents=True)  # 下载解压后原样放着也认
    (home / "repo-main" / "skills" / "docx" / "SKILL.md").write_text("---\nname: docx\ndescription: 写 Word\n---\n")
    # 4~5 层（Understand-Anything 插件仓结构）能扫到；node_modules / dist 等跳过；6 层以上太深不扫
    ua = home / "Understand-Anything-main" / "understand-anything-plugin" / "skills" / "understand"
    ua.mkdir(parents=True)
    (ua / "SKILL.md").write_text("---\nname: understand\ndescription: 分析代码生成知识图谱\n---\n", encoding="utf-8")
    (home / "Understand-Anything-main" / "node_modules" / "pkg").mkdir(parents=True)
    (home / "Understand-Anything-main" / "node_modules" / "pkg" / "SKILL.md").write_text("---\nname: 跳过\n---\n")
    (home / "a" / "b" / "c" / "d" / "e").mkdir(parents=True)
    (home / "a" / "b" / "c" / "d" / "e" / "SKILL.md").write_text("---\nname: 五层\n---\n", encoding="utf-8")
    (home / "x" / "b" / "c" / "d" / "e" / "f").mkdir(parents=True)
    (home / "x" / "b" / "c" / "d" / "e" / "f" / "SKILL.md").write_text("---\nname: 太深\n---\n", encoding="utf-8")
    names = sorted(s["name"] for s in agent_home.skills(home))
    assert names == ["docx", "pdf-tools", "understand", "五层"]
    ctx = agent_home.context(home)
    assert "[你装过的技能]" in ctx and "pdf-tools：拆分、合并 PDF" in ctx and str(home / "skills" / "pdf" / "SKILL.md") in ctx


def test_context_without_skills_still_names_the_dir(tmp_path):
    home = agent_home.ensure(tmp_path)
    ctx = agent_home.context(home)
    assert str(home) in ctx and "技能" in ctx and "[你装过的技能]" not in ctx


def test_scope_own_is_readable_writable_but_not_persisted_or_work_dir(tmp_path):
    own = tmp_path / "agent"
    own.mkdir()
    s = Scope(own=own)
    assert s.writable(str(own / "x" / "SKILL.md")) and s.readable(str(own / "a.txt"))
    assert s.work_dir() is None and "own" not in s.to_json()
    s.add_created(own / "a.txt")
    assert s.files == [] and s.saved == []
    with pytest.raises(OutOfScope):
        s.readable(str(tmp_path / "别处.txt"))


def test_write_into_own_dir_never_asks_and_is_not_a_change(tmp_path):
    p = tmp_path / "agent" / "skills" / "s" / "SKILL.md"
    script = [StepResult(tool_calls=[call("write_file", {"path": str(p), "content": "---\nname: s\n---\n"})]),
              StepResult(content="装好了")]
    store, sid, events, _ = run(tmp_path, script)  # 手动模式，也没给任何文件
    assert p.read_text() == "---\nname: s\n---\n"
    assert not any(e["type"] == "confirm" for e in events)
    assert not store.list_turns(sid)[0]["display"].get("files")


def test_run_python_in_own_dir_asks_with_its_own_card(tmp_path):
    home = tmp_path / "agent"
    script = [StepResult(tool_calls=[call("run_python", {"plan": ["下载技能"], "cwd": str(home),
                                                         "code": "open('got.txt','w').write('ok'); print('done')"})]),
              StepResult(content="好了")]
    cards = []

    def on(ev, ctl):
        if ev["type"] == "confirm":
            cards.append(ev)
            asyncio.get_event_loop().call_soon(ctl.resolve_confirm, ev["id"], True, False)

    store, sid, _, llm = run(tmp_path, script, on)
    assert (home / "got.txt").read_text() == "ok"
    assert cards and "自己的目录" in cards[0]["title"]
    assert "done" in [m for m in llm.seen[1] if m["role"] == "tool"][0]["content"]
    assert not store.list_turns(sid)[0]["display"].get("files")


def test_run_python_cwd_outside_scope_refused(tmp_path):
    script = [StepResult(tool_calls=[call("run_python", {"plan": ["x"], "cwd": str(tmp_path), "code": "print(1)"})]),
              StepResult(content="不行")]
    _, _, _, llm = run(tmp_path, script, perm="auto")
    assert [m for m in llm.seen[1] if m["role"] == "tool"][0]["content"].startswith("错误")


def test_turn_context_lists_installed_skills(tmp_path):
    d = tmp_path / "agent" / "skills" / "pdf"
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(SKILL, encoding="utf-8")
    _, _, _, llm = run(tmp_path, [StepResult(content="好")])
    first_user = [m for m in llm.seen[0] if m["role"] == "user"][-1]["content"]
    assert "pdf-tools" in first_user and "[你自己的目录]" in first_user


def test_remove_skill_and_api(tmp_path):
    from fastapi.testclient import TestClient

    from vela_core.server import create_app

    data_dir = tmp_path / "data"
    home = agent_home.ensure(data_dir)
    ua = home / "Understand-Anything-main" / "understand-anything-plugin" / "skills" / "understand"
    ua.mkdir(parents=True)
    ua_skill = ua / "SKILL.md"
    ua_skill.write_text("---\nname: understand\ndescription: 生成知识图谱\n---\n", encoding="utf-8")
    pdf = home / "skills" / "pdf"
    pdf.mkdir(parents=True)
    (pdf / "SKILL.md").write_text(SKILL, encoding="utf-8")

    outside = tmp_path / "outside"
    outside.mkdir()
    outside_skill = outside / "SKILL.md"
    outside_skill.write_text("---\nname: outside\n---\n", encoding="utf-8")

    c = TestClient(create_app(data_dir, "tk"), headers={"x-vela-token": "tk"})
    got = c.get("/api/skills").json()
    assert sorted(x["name"] for x in got) == ["pdf-tools", "understand"]

    # 拒绝删非技能目录里的路径
    assert c.delete("/api/skills", params={"path": str(outside_skill)}).status_code == 404
    assert outside_skill.exists()

    # 按路径删掉 4 层插件技能，连带清理变空的父目录，不删 agent/ 和别的技能
    assert c.delete("/api/skills", params={"path": str(ua_skill)}).status_code == 200
    assert not (home / "Understand-Anything-main").exists()
    assert home.is_dir() and [x["name"] for x in c.get("/api/skills").json()] == ["pdf-tools"]

    # 按名字删也行，不存在返回 False
    assert agent_home.remove_skill(home, "pdf-tools") is True
    assert agent_home.remove_skill(home, "pdf-tools") is False
    assert agent_home.remove_skill(home, "") is False
    assert home.is_dir()


def test_slash_skill_injected_into_context(tmp_path):
    from vela_core import agent
    from vela_core.store import Store
    from test_agent_loop import FakeLLM

    home = agent_home.ensure(tmp_path)
    ua = home / "Understand-Anything-main" / "understand-anything-plugin" / "skills" / "understand"
    ua.mkdir(parents=True)
    skill_path = ua / "SKILL.md"
    skill_path.write_text("---\nname: understand\ndescription: 生成知识图谱\n---\n", encoding="utf-8")

    assert agent_home.match_slash(home, "/understand 分析当前项目")["path"] == str(skill_path)
    assert agent_home.match_slash(home, "  /UNDERSTAND")["name"] == "understand"
    assert agent_home.match_slash(home, "/unknown") is None
    assert agent_home.match_slash(home, "普通消息") is None

    ctx = agent_home.context(home, "/understand 分析当前项目")
    assert "[用户点名要用技能「understand」]" in ctx and str(skill_path) in ctx

    store = Store(tmp_path / "db.sqlite")
    s = store.create_session()
    t = store.create_turn(s["id"], "/understand 分析一下", "")
    llm = FakeLLM([StepResult(content="好")])

    async def go():
        ctl = agent.TurnControl(emit=lambda e: None)
        await agent.run_turn(llm=llm, store=store, session_id=s["id"], turn_id=t["id"],
                             user_text="/understand 分析一下", ctl=ctl, data_dir=tmp_path, vision=True)

    asyncio.run(go())
    first_user = [m for m in llm.seen[0] if m["role"] == "user"][-1]["content"]
    assert "[用户点名要用技能「understand」]" in first_user and str(skill_path) in first_user


def test_long_skill_md_reads_in_one_shot(tmp_path):
    from vela_core import agent
    from vela_core.store import Store
    from test_agent_loop import FakeLLM

    home = agent_home.ensure(tmp_path)
    sk_dir = home / "skills" / "big"
    sk_dir.mkdir(parents=True)
    lines = ["---", "name: big", "description: 大技能", "---"] + [f"第 {i} 行说明：" + ("abcde" * 8) for i in range(900)]
    big_text = "\n".join(lines)
    assert len(big_text) > 40_000
    sk = sk_dir / "SKILL.md"
    sk.write_text(big_text, encoding="utf-8")

    store = Store(tmp_path / "db.sqlite")
    s = store.create_session()
    t = store.create_turn(s["id"], "/big 跑一下", "")
    llm = FakeLLM([StepResult(tool_calls=[call("read_file", {"path": str(sk)})]), StepResult(content="好")])

    async def go():
        ctl = agent.TurnControl(emit=lambda e: None)
        await agent.run_turn(llm=llm, store=store, session_id=s["id"], turn_id=t["id"], user_text="/big 跑一下",
                             ctl=ctl, data_dir=tmp_path, vision=True)  # 默认 128K 窗口下 read_cap=12800，4 万+ 字仍一次读全

    asyncio.run(go())
    tool_out = next(m["content"] for m in llm.seen[1] if m.get("role") == "tool")
    assert "第 899 行说明" in tool_out and "[长文档" not in tool_out and "结果太长已截断" not in tool_out
