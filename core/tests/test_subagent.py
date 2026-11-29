"""探索子会话：几件事同时查、并发不超过上限、只读、交回结论 + 行号、用量算进这一轮、停止跟着停。"""
import asyncio
import json

from vela_core import agent, subagent
from vela_core.llm import StepResult, Usage
from vela_core.scope import Scope
from vela_core.store import Store

from test_agent_loop import call


class RoutingLLM:
    """主会话按 main 脚本走；子会话按「要你查的事」里的问题各走各的脚本，并记录同时在跑的个数。"""

    def __init__(self, main, subs, delay=0.05):
        self.main = list(main)
        self.subs = {k: list(v) for k, v in subs.items()}
        self.delay = delay
        self.live = 0
        self.peak = 0
        self.main_seen = []
        self.sub_seen = {}

    async def stream(self, messages, tools):
        if messages[0]["content"] == subagent.EXPLORE_SYSTEM:
            q = messages[1]["content"].split("[要你查的事]\n", 1)[1].split("\n", 1)[0]
            self.sub_seen.setdefault(q, []).append([dict(m) for m in messages])
            self.live += 1
            self.peak = max(self.peak, self.live)
            try:
                await asyncio.sleep(self.delay)
                step = self.subs[q].pop(0)
            finally:
                self.live -= 1
        else:
            self.main_seen.append([dict(m) for m in messages])
            step = self.main.pop(0)
        if step.content:
            yield "text", step.content
        yield "done", step


def _turn(tmp_path, folder, llm, max_parallel=4, on=None, explore_mode="auto", user_text="查一下"):
    store = Store(tmp_path / "db.sqlite")
    s = store.create_session("code")
    sc = Scope()
    sc.add(str(folder))
    store.update_session(s["id"], scope=sc.to_json())
    t = store.create_turn(s["id"], user_text, "")
    events = []

    async def go():
        ctl = None

        def emit(ev):
            events.append(ev)
            if on:
                on(ev, ctl)

        ctl = agent.TurnControl(emit=emit)
        await agent.run_turn(llm=llm, store=store, session_id=s["id"], turn_id=t["id"], user_text=user_text,
                             ctl=ctl, data_dir=tmp_path, vision=True, max_parallel=max_parallel,
                             explore_mode=explore_mode)

    asyncio.run(go())
    return store, store.get_turn(t["id"]) if hasattr(store, "get_turn") else None, events


def _repo(tmp_path):
    d = tmp_path / "repo"
    d.mkdir()
    (d / "a.py").write_text("def alpha():\n    return 1\n")
    (d / "b.py").write_text("def beta():\n    return 2\n")
    (d / "c.py").write_text("def gamma():\n    return 3\n")
    return d


def test_explore_runs_tasks_in_parallel_under_cap_and_reports(tmp_path):
    d = _repo(tmp_path)
    tasks = [{"title": f"找 {n}", "question": f"{n} 在哪"} for n in ("alpha", "beta", "gamma")]
    main = [StepResult(tool_calls=[call("explore", {"tasks": tasks})]), StepResult(content="查完了。")]
    subs = {}
    for n, f in (("alpha", "a.py"), ("beta", "b.py"), ("gamma", "c.py")):
        subs[f"{n} 在哪"] = [
            StepResult(tool_calls=[call("search_files", {"pattern": f"def {n}"}),
                                   call("read_file", {"path": str(d / f), "start_line": 1, "end_line": 2}, 1)],
                       usage=Usage(100, 10, 50)),
            StepResult(content=f"结论：{n} 在 {f}。\n关键位置：{d / f}:1-2 — 定义", usage=Usage(200, 20, 150))]
    llm = RoutingLLM(main, subs)
    store, _, events = _turn(tmp_path, d, llm, max_parallel=2)

    assert llm.peak == 2  # 三件事、上限 2：确实并行了，也没超
    # 子会话只拿到只读的工具，主会话的工具里有 explore
    tool_msg = next(m for m in llm.main_seen[1] if m.get("role") == "tool")
    for n, f in (("alpha", "a.py"), ("beta", "b.py"), ("gamma", "c.py")):
        assert f"结论：{n} 在 {f}" in tool_msg["content"]
    assert "只 read_file 你要改的那几行" in tool_msg["content"] and "不要把它们读过的文件再读一遍" in tool_msg["content"]
    # 子会话在第一步一次发了两个调用，都拿到了结果（search 命中带行号、read 带行号）
    sub_msgs = llm.sub_seen["alpha 在哪"][1]
    results = [m["content"] for m in sub_msgs if m.get("role") == "tool"]
    assert any("a.py:1:" in r for r in results) and any(r.startswith("1\tdef alpha") for r in results)

    prog = [e for e in events if e["type"] == "tool_progress"]
    assert prog and all(s["done"] and s["ok"] for s in prog[-1]["subs"])
    done = next(e for e in events if e["type"] == "done")
    step = next(s for s in done["display"]["steps"] if s["label"].startswith("派了"))
    assert step["label"] == "派了 3 个子任务同时去查" and len(step["subs"]) == 3
    assert "2 步" in step["subs"][0]["line"]
    # 用量：主会话两步（0）+ 三个子会话各 300
    assert done["display"]["usage"]["prompt"] == 900


def test_explore_tools_are_read_only(tmp_path):
    from vela_core.code_tools import code_tools
    from vela_core.changes import TurnChanges
    from vela_core.tools import ToolContext

    tools = subagent.explore_tools(code_tools())
    assert set(tools) == {"list_directory", "read_file", "read_excel", "search_files", "read_dependency", "run_command"}
    assert all(t.kind == "read" for t in tools.values())
    d = _repo(tmp_path)
    sc = Scope()
    sc.add(str(d))
    ctx = ToolContext(sc, TurnChanges(tmp_path / "snap"))
    r = tools["run_command"].run({"command": "rm a.py"}, ctx)
    assert r.failed and "只读命令" in r.text and (d / "a.py").exists()
    r = tools["run_command"].run({"command": "ls | xargs rm"}, ctx)
    assert r.failed and (d / "b.py").exists()
    r = tools["run_command"].run({"command": "ls"}, ctx)
    assert not r.failed and "a.py" in r.text


def test_one_failing_subtask_does_not_sink_others(tmp_path):
    d = _repo(tmp_path)
    tasks = [{"title": "好的", "question": "好的那件"}, {"title": "坏的", "question": "坏的那件"}]
    main = [StepResult(tool_calls=[call("explore", {"tasks": json.dumps(tasks, ensure_ascii=False)})]),  # 数组被传成字符串也认
            StepResult(content="好。")]

    class Boom(list):
        def pop(self, i=0):
            raise RuntimeError("端点断了")

    llm = RoutingLLM(main, {"好的那件": [StepResult(content="结论：好")]})
    llm.subs["坏的那件"] = Boom()
    _, _, events = _turn(tmp_path, d, llm)
    tool_msg = next(m for m in llm.main_seen[1] if m.get("role") == "tool")
    assert "结论：好" in tool_msg["content"] and "没完成" in tool_msg["content"] and "端点断了" in tool_msg["content"]
    last = [e for e in events if e["type"] == "tool_progress"][-1]["subs"]
    assert [s["ok"] for s in last] == [True, False]


def test_subtask_wraps_up_when_out_of_steps(tmp_path):
    d = _repo(tmp_path)
    loop_step = [StepResult(tool_calls=[call("list_directory", {"path": str(d)}, i)]) for i in range(subagent.SUB_MAX_STEPS)]
    llm = RoutingLLM([StepResult(tool_calls=[call("explore", {"tasks": [{"title": "转圈", "question": "转圈"}]})]),
                      StepResult(content="好。")],
                     {"转圈": loop_step + [StepResult(content="结论：没查清")]}, delay=0)
    _turn(tmp_path, d, llm)
    last = llm.sub_seen["转圈"][-1]
    assert last[-1]["content"] == subagent.WRAP_UP  # 到点让它收尾
    tool_msg = next(m for m in llm.main_seen[1] if m.get("role") == "tool")
    assert "结论：没查清" in tool_msg["content"]


def test_stop_cancels_subtasks(tmp_path):
    d = _repo(tmp_path)
    many = [StepResult(tool_calls=[call("list_directory", {"path": str(d)}, i)]) for i in range(40)]
    llm = RoutingLLM([StepResult(tool_calls=[call("explore", {"tasks": [{"title": "慢", "question": "慢"}]})]),
                      StepResult(content="好。")], {"慢": many}, delay=0.02)

    def on(ev, ctl):
        if ev["type"] == "tool_progress" and "第 2 步" in ev["subs"][0]["line"]:
            ctl.cancel.set()

    _, _, events = _turn(tmp_path, d, llm, on=on)
    assert len(llm.sub_seen["慢"]) < 6
    assert next(e for e in events if e["type"] == "done")["status"] == "cancelled"


def test_only_one_round_per_turn(tmp_path):
    d = _repo(tmp_path)
    one = {"tasks": [{"title": "一", "question": "一"}]}
    two = {"tasks": [{"title": "二", "question": "二"}]}
    llm = RoutingLLM([StepResult(tool_calls=[call("explore", one)]), StepResult(tool_calls=[call("explore", two, 1)]),
                      StepResult(content="好。")], {"一": [StepResult(content="结论：一")]})
    _turn(tmp_path, d, llm)
    second = [m for m in llm.main_seen[2] if m.get("role") == "tool"][-1]["content"]
    assert second.startswith("错误：这一轮已经派过 1 次") and "二" not in llm.sub_seen


def test_no_explore_after_writing(tmp_path):
    d = _repo(tmp_path)
    llm = RoutingLLM([StepResult(tool_calls=[call("edit_file", {"path": str(d / "a.py"), "find": "return 1", "replace": "return 10"})]),
                      StepResult(tool_calls=[call("explore", {"tasks": [{"title": "一", "question": "一"}]})]),
                      StepResult(content="好。")], {})

    def on(ev, ctl):
        if ev["type"] == "confirm":
            asyncio.get_event_loop().call_soon(ctl.resolve_confirm, ev["id"], True, False)

    _turn(tmp_path, d, llm, on=on)
    res = [m for m in llm.main_seen[2] if m.get("role") == "tool"][-1]["content"]
    assert "改过文件了，不再派" in res and not llm.sub_seen


def test_no_explore_after_plan_approved(tmp_path):
    d = _repo(tmp_path)
    store = Store(tmp_path / "db.sqlite")
    s = store.create_session("code")
    sc = Scope()
    sc.add(str(d))
    hist = [{"role": "user", "content": "改一下"},
            {"role": "assistant", "content": None, "tool_calls": [call("propose_plan", {"summary": "x", "steps": [{"title": "a"}]})]},
            {"role": "tool", "tool_call_id": "cpropose_plan0", "content": "[计划已交给用户]"}]
    store.update_session(s["id"], scope=sc.to_json(), history=hist)
    t = store.create_turn(s["id"], agent.PLAN_APPROVE_TEXT, "")
    llm = RoutingLLM([StepResult(tool_calls=[call("explore", {"tasks": [{"title": "一", "question": "一"}]})]),
                      StepResult(content="好。")], {})

    async def go():
        ctl = agent.TurnControl(emit=lambda e: None)
        await agent.run_turn(llm=llm, store=store, session_id=s["id"], turn_id=t["id"], user_text=agent.PLAN_APPROVE_TEXT,
                             ctl=ctl, data_dir=tmp_path, vision=True)

    asyncio.run(go())
    res = [m for m in llm.main_seen[1] if m.get("role") == "tool"][-1]["content"]
    assert "计划已经批准" in res and not llm.sub_seen


def test_report_rules_in_prompts():
    from vela_core import prompts

    assert "原样贴出来" in subagent.EXPLORE_SYSTEM and "没查清的" in subagent.EXPLORE_SYSTEM
    assert "一轮最多派一次" in prompts.EXPLORE_LINE and "读过原文" in prompts.EXPLORE_LINE
    assert "改代码：定位和阅读自己来" in prompts.EXPLORE_LINE
    assert "改动所依据的事实" in prompts.CODE_SYSTEM and "read_dependency" in prompts.CODE_SYSTEM


def test_modes(tmp_path, monkeypatch):
    d = _repo(tmp_path)
    # never：没有 explore 工具，提示词里也没有那一行，「改动依据要读原文」那条照样在
    llm = RoutingLLM([StepResult(content="好。")], {})

    class Spy(RoutingLLM):
        async def stream(self, messages, tools):
            self.tools_seen = tools
            async for x in super().stream(messages, tools):
                yield x

    spy = Spy([StepResult(content="好。")], {})
    _turn(tmp_path / "n", d, spy, explore_mode="never") if (tmp_path / "n").mkdir() is None else None
    names = {t["function"]["name"] for t in spy.tools_seen}
    sys_prompt = spy.main_seen[0][0]["content"]
    assert "explore" not in names and "explore" not in sys_prompt and "改动所依据的事实" in sys_prompt
    # always：可以派第二次，提示词换成 always 那一行
    one = {"tasks": [{"title": "一", "question": "一"}]}
    two = {"tasks": [{"title": "二", "question": "二"}]}
    llm = RoutingLLM([StepResult(tool_calls=[call("explore", one)]), StepResult(tool_calls=[call("explore", two, 1)]),
                      StepResult(content="好。")], {"一": [StepResult(content="结论：一")], "二": [StepResult(content="结论：二")]})
    (tmp_path / "a").mkdir()
    _turn(tmp_path / "a", d, llm, explore_mode="always")
    from vela_core import prompts
    assert prompts.EXPLORE_LINE_ALWAYS in llm.main_seen[0][0]["content"] and "二" in llm.sub_seen
    # 环境变量压过设置
    monkeypatch.setenv("VELA_EXPLORE", "0")
    assert subagent.resolve_mode("always") == "never"
    monkeypatch.setenv("VELA_EXPLORE", "always")
    assert subagent.resolve_mode("auto") == "always"
    monkeypatch.delenv("VELA_EXPLORE")
    assert subagent.resolve_mode("bogus") == "auto"


def test_prefs_explore_choice(tmp_path):
    from vela_core.config import Prefs

    p = Prefs(tmp_path)
    assert p.get()["explore"] == "auto"
    assert p.save({"explore": "never"})["explore"] == "never"
    assert p.save({"explore": "whatever"})["explore"] == "never"
    assert Prefs(tmp_path).get()["explore"] == "never"


def test_reading_skill_unlocks_multi_round_explore(tmp_path):
    from vela_core import agent_home

    d = _repo(tmp_path)
    data1 = tmp_path / "d1"
    home1 = agent_home.ensure(data1)
    sk_dir = home1 / "Understand-Anything-main" / "understand-anything-plugin" / "skills" / "understand"
    sk_dir.mkdir(parents=True)
    sk = sk_dir / "SKILL.md"
    sk.write_text("---\nname: understand\ndescription: 生成知识图谱\n---\n# 步骤\n先扫描再分析再合并\n", encoding="utf-8")

    # 1. 主会话读了 agent/ 下的 SKILL.md 后，可以分多轮派 explore，且写完原有文件后依然能继续派
    main1 = [
        StepResult(tool_calls=[call("read_file", {"path": str(sk)})]),
        StepResult(tool_calls=[call("explore", {"tasks": [{"title": "阶段1", "question": "一"}]})]),
        StepResult(tool_calls=[call("edit_file", {"path": str(d / "a.py"), "find": "return 1", "replace": "return 10"})]),
        StepResult(tool_calls=[call("explore", {"tasks": [{"title": "阶段2", "question": "二"}]}, 1)]),
        StepResult(content="完成了。"),
    ]
    subs1 = {"一": [StepResult(content='{"stage": 1}')], "二": [StepResult(content='{"stage": 2}')]}
    llm1 = RoutingLLM(main1, subs1)

    def on(ev, ctl):
        if ev["type"] == "confirm":
            asyncio.get_event_loop().call_soon(ctl.resolve_confirm, ev["id"], True, False)

    _turn(data1, d, llm1, on=on, explore_mode="auto")
    assert "一" in llm1.sub_seen and "二" in llm1.sub_seen
    second_explore_res = [m for m in llm1.main_seen[4] if m.get("role") == "tool"][-1]["content"]
    assert '{"stage": 2}' in second_explore_res
    assert "JSON" in subagent.EXPLORE_SYSTEM

    # 2. 用户消息以 /技能名 开头时，即使没读文件直接派，也同样放开多轮 + 写后继续派
    data2 = tmp_path / "d2"
    home2 = agent_home.ensure(data2)
    sk_dir2 = home2 / "skills" / "understand"
    sk_dir2.mkdir(parents=True)
    (sk_dir2 / "SKILL.md").write_text("---\nname: understand\ndescription: 生成知识图谱\n---\n", encoding="utf-8")

    main2 = [
        StepResult(tool_calls=[call("explore", {"tasks": [{"title": "阶段1", "question": "一"}]})]),
        StepResult(tool_calls=[call("edit_file", {"path": str(d / "b.py"), "find": "return 2", "replace": "return 20"})]),
        StepResult(tool_calls=[call("explore", {"tasks": [{"title": "阶段2", "question": "二"}]}, 1)]),
        StepResult(content="好了。"),
    ]
    llm2 = RoutingLLM(main2, subs1)
    _turn(data2, d, llm2, on=on, explore_mode="auto", user_text="/understand 分析一下")
    assert "一" in llm2.sub_seen and "二" in llm2.sub_seen


def test_explore_output_file_writes_dotdir_and_refuses_source(tmp_path):
    from vela_core import agent_home

    d = _repo(tmp_path)
    data = tmp_path / "data"
    own = agent_home.ensure(data)
    big_json = json.dumps({"nodes": [{"id": f"n{i}", "pad": "x" * 200} for i in range(60)]})
    assert len(big_json) > subagent.REPORT_CAP

    tasks = [
        {"title": "写批次", "question": "输出批次", "output_file": ".ua/intermediate/batch-0.json"},
        {"title": "写自己目录", "question": "输出自己目录", "output_file": str(own / "tmp" / "meta.json")},
    ]
    main = [
        StepResult(tool_calls=[call("explore", {"tasks": [{"title": "非法", "question": "写源码", "output_file": "a.py"}]})]),
        StepResult(tool_calls=[call("explore", {"tasks": tasks}, 1)]),
        StepResult(content="写好了。"),
    ]
    subs = {
        "输出批次": [StepResult(content=f"```json\n{big_json}\n```")],
        "输出自己目录": [StepResult(content='{"ok": true}')],
    }
    llm = RoutingLLM(main, subs)
    _turn(data, d, llm, explore_mode="always")

    err_msg = next(m["content"] for m in llm.main_seen[1] if m.get("role") == "tool")
    assert err_msg.startswith("错误：") and "a.py" in err_msg

    ok_msg = [m["content"] for m in llm.main_seen[2] if m.get("role") == "tool"][-1]
    batch_file = d / ".ua" / "intermediate" / "batch-0.json"
    own_file = own / "tmp" / "meta.json"
    assert json.loads(batch_file.read_text(encoding="utf-8")) == json.loads(big_json)
    assert json.loads(own_file.read_text(encoding="utf-8")) == {"ok": True}
    assert f"已写入 {batch_file}" in ok_msg and "nodes" not in ok_msg
    assert "[输出要求]" in llm.sub_seen["输出批次"][0][1]["content"]
