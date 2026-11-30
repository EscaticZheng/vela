"""用假模型跑 agent 循环：确认卡、拒绝即停、零进展提示、tool_call 封口。"""
import asyncio
import json

from vela_core import agent
from vela_core.llm import StepResult
from vela_core.store import Store


class FakeLLM:
    def __init__(self, script):
        self.script = list(script)
        self.seen = []

    async def stream(self, messages, tools):
        self.seen.append([dict(m) for m in messages])
        step = self.script.pop(0)
        if step.content:
            yield "text", step.content
        yield "done", step


def call(name, args, i=0):
    return {"id": f"c{name}{i}", "type": "function", "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}


def run(tmp_path, script, on_event=None, folder=None, perm=None, on_ctl=None):
    store = Store(tmp_path / "db.sqlite")
    s = store.create_session()
    if folder:
        store.update_session(s["id"], scope={"folders": [str(folder)], "files": []})
    if perm:
        store.update_session(s["id"], auto_allow=["ask", "auto", "bypass"].index(perm))
    t = store.create_turn(s["id"], "做事", "")
    events = []

    async def go():
        ctl = None

        def emit(ev):
            events.append(ev)
            if on_event:
                on_event(ev, ctl)

        ctl = agent.TurnControl(emit=emit)
        llm = FakeLLM(script)
        await agent.run_turn(llm=llm, store=store, session_id=s["id"], turn_id=t["id"], user_text="做事",
                             ctl=ctl, data_dir=tmp_path, vision=True)
        return llm

    llm = asyncio.run(go())
    return store, s["id"], events, llm


def test_write_asks_and_deny_stops_turn(tmp_path):
    d = tmp_path / "w"
    d.mkdir()
    script = [StepResult(tool_calls=[call("write_file", {"path": str(d / "a.txt"), "content": "x"}),
                                     call("write_file", {"path": str(d / "b.txt"), "content": "y"}, 1)])]

    def on(ev, ctl):
        if ev["type"] == "confirm":
            assert ev["title"] == "要新建《a.txt》，可以吗？"
            asyncio.get_event_loop().call_soon(ctl.resolve_confirm, ev["id"], False, False)

    store, sid, events, _ = run(tmp_path, script, on, folder=d)
    assert not (d / "a.txt").exists() and not (d / "b.txt").exists()
    done = [e for e in events if e["type"] == "done"][0]
    assert done["status"] == "denied"
    hist = store.get_session(sid)["history"]
    tool_ids = {m["tool_call_id"] for m in hist if m["role"] == "tool"}
    assert tool_ids == {"cwrite_file0", "cwrite_file1"}  # 两个调用都有回应，下一轮重放不会 400


def test_allow_writes_and_records_change(tmp_path):
    d = tmp_path / "w"
    d.mkdir()
    script = [StepResult(tool_calls=[call("write_file", {"path": str(d / "a.txt"), "content": "x"})]),
              StepResult(content="写好了 a.txt")]

    def on(ev, ctl):
        if ev["type"] == "confirm":
            asyncio.get_event_loop().call_soon(ctl.resolve_confirm, ev["id"], True, True)

    store, sid, events, _ = run(tmp_path, script, on, folder=d)
    assert (d / "a.txt").read_text() == "x"
    turn = store.list_turns(sid)[0]
    assert turn["display"]["files"][0]["name"] == "a.txt" and turn["display"]["undoable"]
    assert store.get_session(sid)["auto_allow"]  # 勾了「这次对话里不再问」


def test_out_of_scope_write_never_shows_card(tmp_path):
    script = [StepResult(tool_calls=[call("write_file", {"path": str(tmp_path / "x.txt"), "content": "x"})]),
              StepResult(content="没有文件")]
    _, _, events, llm = run(tmp_path, script)
    assert not any(e["type"] == "confirm" for e in events)
    tool_msg = [m for m in llm.seen[1] if m["role"] == "tool"][0]
    assert "没有给你任何文件" in tool_msg["content"]


def test_repeated_identical_results_get_flagged(tmp_path):
    d = tmp_path / "w"
    d.mkdir()
    (d / "a.txt").write_text("同样的内容")
    same = lambda i: StepResult(tool_calls=[call("read_file", {"path": str(d / "a.txt")}, i)])
    script = [same(0), same(1), same(2), StepResult(content="完")]
    _, _, _, llm = run(tmp_path, script, folder=d)
    last_tool = [m for m in llm.seen[3] if m["role"] == "tool"][-1]["content"]
    assert "连续 3 次得到一模一样的结果" in last_tool


def test_notes_land_mid_turn_with_framing(tmp_path):
    d = tmp_path / "w"
    d.mkdir()
    (d / "a.txt").write_text("a")
    script = [StepResult(tool_calls=[call("read_file", {"path": str(d / "a.txt")})]), StepResult(content="好")]

    def on(ev, ctl):
        if ev["type"] == "tool_start":
            ctl.notes.append("只要前两行")

    _, _, events, llm = run(tmp_path, script, on, folder=d)
    note = [m for m in llm.seen[1] if m["role"] == "user"][-1]["content"]
    assert "只要前两行" in note and "不是新任务" in note
    assert any(e["type"] == "note_applied" for e in events)


def test_model_failure_leaves_a_record(tmp_path):
    from vela_core.llm import ModelUnavailable

    class Down:
        async def stream(self, m, t):
            raise ModelUnavailable("连不上单位的模型服务。")
            yield  # pragma: no cover

    store = Store(tmp_path / "db.sqlite")
    s = store.create_session()
    t = store.create_turn(s["id"], "x", "")
    ev = []
    asyncio.run(agent.run_turn(llm=Down(), store=store, session_id=s["id"], turn_id=t["id"], user_text="x",
                               ctl=agent.TurnControl(emit=ev.append), data_dir=tmp_path, vision=True))
    hist = store.get_session(s["id"])["history"]
    assert hist[-1]["role"] == "assistant" and "本轮中断" in hist[-1]["content"]
    assert store.get_turn(t["id"])["display"]["error"].startswith("连不上")


def test_deny_drops_the_narration_of_that_step(tmp_path):
    d = tmp_path / "w"
    d.mkdir()
    script = [StepResult(content="现在写入文件。", tool_calls=[call("write_file", {"path": str(d / "a.txt"), "content": "x"})])]

    def on(ev, ctl):
        if ev["type"] == "confirm":
            asyncio.get_event_loop().call_soon(ctl.resolve_confirm, ev["id"], False, False)

    store, sid, _, _ = run(tmp_path, script, on, folder=d)
    disp = store.list_turns(sid)[0]["display"]
    assert disp["text"] == ""  # 「现在写入文件。」留着会被读成已经写了
    assert disp["denied"]["title"].startswith("要新建")


def test_chat_prompt_writes_first_asks_rarely():
    """聊天模式提问太多（实测 24 次里问 19 次）之后定的规矩，别被改回去。eval/ask_rate.py 是对应的实测。"""
    from vela_core import prompts
    from vela_core.tools import ask_user_tool

    assert "能写就直接写，不要先问再写" in prompts.SYSTEM
    assert "不要编" in prompts.SYSTEM and "【待填" in prompts.SYSTEM
    desc = ask_user_tool().schema["function"]["description"]
    assert "对外动作" not in desc  # 对外动作由确认卡把关，不再用 ask_user 先问一遍
    assert "【待填】" in desc


def _organize_fixture(tmp_path):
    d = tmp_path / "w"
    d.mkdir()
    for n in ["总结-终稿.docx", "总结-终稿(1).docx", "扫描件001.pdf"]:
        (d / n).write_bytes(n.encode())
    return d


def test_move_files_card_lists_every_move_and_undo_puts_back(tmp_path):
    from vela_core.changes import TurnChanges, undo

    d = _organize_fixture(tmp_path)
    moves = [{"from": str(d / "总结-终稿(1).docx"), "to": str(d / "重复文件" / "总结-终稿(1).docx")},
             {"from": str(d / "扫描件001.pdf"), "to": str(d / "扫描件" / "合同扫描件.pdf")}]
    script = [StepResult(tool_calls=[call("move_files", {"moves": moves})]), StepResult(content="整理好了")]
    cards = []

    def on(ev, ctl):
        if ev["type"] == "confirm":
            cards.append(ev)
            asyncio.get_event_loop().call_soon(ctl.resolve_confirm, ev["id"], True, False)

    store, sid, _, _ = run(tmp_path, script, on, folder=d)
    sep = __import__("os").sep
    assert cards[0]["items"] == [f"总结-终稿(1).docx → 重复文件{sep}总结-终稿(1).docx", f"扫描件001.pdf → 扫描件{sep}合同扫描件.pdf"]
    assert cards[0]["body"].startswith("2 个挪进别的文件夹。")  # 两个都换了文件夹，没有单纯改名的
    assert (d / "扫描件" / "合同扫描件.pdf").read_bytes() == "扫描件001.pdf".encode()
    turn = store.list_turns(sid)[0]
    assert [f["name"] for f in turn["display"]["files"]] == ["总结-终稿(1).docx", "合同扫描件.pdf"]
    assert [f["meta"] for f in turn["display"]["files"]] == ["挪动 · 挪到 重复文件/", "挪动 · 挪到 扫描件/（原名 扫描件001.pdf）"]
    assert "整理了 2 个文件" in turn["display"]["summary"]
    res = undo(TurnChanges.from_json(tmp_path / "snapshots" / turn["id"], turn["changes"]), tmp_path / "trash")
    assert len(res["moved_back"]) == 2 and not res["restored"] and not res["removed"]  # 原样挪回，不是「放副本 + 扔回收区」
    assert sorted(p.name for p in d.iterdir()) == ["总结-终稿(1).docx", "总结-终稿.docx", "扫描件001.pdf"]  # 新建的子文件夹也删了
    assert not (tmp_path / "trash").exists()


def test_move_files_refuses_whole_plan_before_any_card(tmp_path):
    d = _organize_fixture(tmp_path)
    moves = [{"from": str(d / "扫描件001.pdf"), "to": str(d / "a" / "x.pdf")},
             {"from": str(d / "总结-终稿(1).docx"), "to": str(d / "总结-终稿.docx")}]  # 目标已存在
    script = [StepResult(tool_calls=[call("move_files", {"moves": moves})]), StepResult(content="换个名")]
    store, sid, events, llm = run(tmp_path, script, folder=d)
    assert not any(e["type"] == "confirm" for e in events)
    tool_msg = [m for m in llm.seen[1] if m["role"] == "tool"][0]["content"]
    assert "已经有同名文件" in tool_msg and "一个都没动" in tool_msg
    assert (d / "扫描件001.pdf").exists()  # 前一条合法的也没挪


def test_move_files_refuses_same_source_twice(tmp_path):
    # 同一个文件写了两条：原来两条都过校验，挪到第二条时文件已经不在，挪了一半才报「找不到文件」
    d = _organize_fixture(tmp_path)
    moves = [{"from": str(d / "扫描件001.pdf"), "to": str(d / "a" / "x.pdf")},
             {"from": str(d / "扫描件001.pdf"), "to": str(d / "b" / "x.pdf")}]
    script = [StepResult(tool_calls=[call("move_files", {"moves": moves})]), StepResult(content="改一下")]
    _, _, events, llm = run(tmp_path, script, folder=d)
    assert not any(e["type"] == "confirm" for e in events)
    assert "出现了两次" in [m for m in llm.seen[1] if m["role"] == "tool"][0]["content"]
    assert (d / "扫描件001.pdf").exists()


def test_script_without_plan_is_sent_back_before_card(tmp_path):
    d = _organize_fixture(tmp_path)
    script = [StepResult(tool_calls=[call("run_python", {"code": "print(1)"})]), StepResult(content="补上")]
    _, _, events, llm = run(tmp_path, script, folder=d)
    assert not any(e["type"] == "confirm" for e in events)
    assert "缺少 plan" in [m for m in llm.seen[1] if m["role"] == "tool"][0]["content"]


def test_list_directory_marks_identical_files_and_empty_files(tmp_path):
    from vela_core.changes import TurnChanges
    from vela_core.scope import Scope
    from vela_core.tools import ToolContext, all_tools

    d = _organize_fixture(tmp_path)
    (d / "总结-终稿 - 副本.docx").write_bytes("总结-终稿.docx".encode())
    (d / "新建文本文档.txt").write_bytes(b"")
    sc = Scope()
    sc.add(str(d))
    ctx = ToolContext(sc, TurnChanges(tmp_path / "s"))
    tools = all_tools()
    out = tools["list_directory"].run({}, ctx).text
    assert "内容完全相同" in out and "空文件" in out
    assert out.count("内容完全相同") == 1  # 一对重复只标后出现的那个
    assert tools["read_file"].run({"path": str(d / "新建文本文档.txt")}, ctx).text.endswith("里面什么都没有。")


def test_read_file_refuses_broken_image_instead_of_sending_it(tmp_path):
    # 坏图进了请求，模型服务 400 掉整轮（排练时一张损坏的 jpg 让整理文件夹直接报错）
    import io

    from PIL import Image

    from vela_core.changes import TurnChanges
    from vela_core.scope import Scope
    from vela_core.tools import ToolContext, all_tools

    d = tmp_path / "pics"
    d.mkdir()
    (d / "坏.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"x" * 200)
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), "red").save(buf, "PNG")
    (d / "好.png").write_bytes(buf.getvalue())
    sc = Scope()
    sc.add(str(d))
    ctx = ToolContext(sc, TurnChanges(tmp_path / "s"))
    read = all_tools()["read_file"]
    bad = read.run({"path": str(d / "坏.jpg")}, ctx)
    assert "打不开" in bad.text and not bad.images
    assert read.run({"path": str(d / "好.png")}, ctx).images


def test_progress_while_model_drafts_tool_args(tmp_path):
    """模型生成大段参数时界面不能是空白：思考和写参数都要报进度，且带上正在写哪个文件。"""
    d = tmp_path / "w"
    d.mkdir()
    args = json.dumps({"path": str(d / "周报.md"), "content": "正文" * 2000}, ensure_ascii=False)
    final = StepResult(tool_calls=[call("write_file", json.loads(args))])

    class Drafting(FakeLLM):
        async def stream(self, messages, tools):
            step = self.script.pop(0)
            if step.tool_calls:
                yield "reasoning", "先想想"
                for i in range(0, len(args), 500):
                    yield "tool_args", ("write_file", args[: i + 500])
                    await asyncio.sleep(agent.DRAFT_EVERY_S / 3)
            yield "done", step

    store = Store(tmp_path / "db.sqlite")
    s = store.create_session()
    store.update_session(s["id"], scope={"folders": [str(d)], "files": []}, auto_allow=True)
    t = store.create_turn(s["id"], "做事", "")
    events = []

    async def go():
        ctl = agent.TurnControl(emit=events.append)
        await agent.run_turn(llm=Drafting([final, StepResult(content="写好了")]), store=store, session_id=s["id"],
                             turn_id=t["id"], user_text="做事", ctl=ctl, data_dir=tmp_path, vision=True)

    asyncio.run(go())
    assert any(e["type"] == "thinking" and e["chars"] == 3 for e in events)
    drafts = [e for e in events if e["type"] == "drafting"]
    assert len(drafts) >= 2  # 节流过，但不止一次
    assert all(e["label"] == "写入 周报.md" and e["kind"] == "write" for e in drafts)
    assert drafts[-1]["chars"] > drafts[0]["chars"]
    assert (d / "周报.md").exists()


def test_partial_args_reads_only_complete_fields():
    raw = '{"path": "C:\\\\报告\\\\周报.docx", "markdown": "# 标题\\n正文 \\"path\\": \\"假的\\" 还没写完'
    assert agent._partial_args(raw) == {"path": "C:\\报告\\周报.docx"}



def test_perm_auto_still_asks_irreversible_bypass_does_not(tmp_path, monkeypatch):
    """自动：普通改动不问，撤不回的（always）照样问；跳过权限确认：都不问。"""
    import dataclasses
    d = tmp_path / "w"
    d.mkdir()
    script = lambda: [StepResult(tool_calls=[call("write_file", {"path": str(d / "a.txt"), "content": "x"})]),
                      StepResult(content="好了")]
    _, _, ev, _ = run(tmp_path / "1", script(), folder=d, perm="auto")
    assert not any(e["type"] == "confirm" for e in ev) and (d / "a.txt").exists()
    (d / "a.txt").unlink()

    orig = agent.all_tools

    def with_always(*a, **kw):  # 把 write_file 的卡换成撤不回那类
        ts = dict(orig(*a, **kw))
        ts["write_file"] = dataclasses.replace(ts["write_file"], confirm=lambda args, ctx: {"title": "撤不回，可以吗？", "always": True})
        return ts
    monkeypatch.setattr(agent, "all_tools", with_always)

    def deny(e, ctl):
        if e["type"] == "confirm":
            asyncio.get_event_loop().call_soon(ctl.resolve_confirm, e["id"], False, False)
    _, _, ev, _ = run(tmp_path / "2", script(), deny, folder=d, perm="auto")
    assert any(e["type"] == "confirm" for e in ev) and not (d / "a.txt").exists()
    store, sid, ev, _ = run(tmp_path / "3", script(), folder=d, perm="bypass")
    assert not any(e["type"] == "confirm" for e in ev) and (d / "a.txt").exists()
    assert store.get_session(sid)["perm"] == "bypass"


def test_prefs_perm_round_trip(tmp_path):
    from vela_core.config import Prefs
    p = Prefs(tmp_path)
    assert p.get() == {"perm": "ask", "explore": "auto", "think_talk": "off", "think_chat": "off", "think_code": "high",
                       "talk_web": "off", "talk_memory": "on", "talk_tone": "natural", "talk_persona": ""}
    p.save({"perm": "bypass", "junk": 1})
    p.save({"perm": "nonsense", "think_code": "default", "talk_web": "yes", "talk_memory": "maybe", "talk_tone": "bogus"})
    assert Prefs(tmp_path).get() == {"perm": "bypass", "explore": "auto", "think_talk": "off", "think_chat": "off",
                                     "think_code": "high", "talk_web": "off", "talk_memory": "on",
                                     "talk_tone": "natural", "talk_persona": ""}
    p.save({"think_chat": "max", "think_talk": "low", "talk_web": "on", "talk_memory": "off", "talk_tone": "candid", "talk_persona": "p123"})
    cur = Prefs(tmp_path).get()
    assert cur["think_chat"] == "max" and cur["think_talk"] == "low" and cur["think_code"] == "high"
    assert cur["talk_web"] == "on" and cur["talk_memory"] == "off" and cur["talk_tone"] == "candid" and cur["talk_persona"] == "p123"


def test_run_python_without_folder_goes_through_the_loop(tmp_path):
    """没给文件时 run_python 在临时目录里算数。只测 tool.run 会漏掉 _gate 那一道（10-31 就是这样漏的）。"""
    script = [StepResult(tool_calls=[call("run_python", {"plan": ["算一下 1/21"], "code": "print(round(1/21, 4))"})]),
              StepResult(content="约 4.76%")]
    _, _, events, llm = run(tmp_path, script, perm="auto")
    out = [m for m in llm.seen[1] if m["role"] == "tool"][0]["content"]
    assert "没有给你文件" not in out and "0.0476" in out


def test_window_never_skips_past_a_long_turn():
    """一轮里一百多条工具消息、中间没有用户消息：回答这轮末尾的问题时，原任务和问题都得还在。"""
    hist = [{"role": "user", "content": "原任务"}]
    for i in range(80):
        hist.append({"role": "assistant", "content": None,
                     "tool_calls": [{"id": f"t{i}", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}]})
        hist.append({"role": "tool", "tool_call_id": f"t{i}", "content": "x"})
    hist.append({"role": "assistant", "content": "要哪种做法？"})
    w = agent._window(hist)
    assert w[0]["content"] == "原任务" and w[-1]["content"] == "要哪种做法？"
    # 短的多轮：起点仍然落在某条用户消息上，并且只往回退
    multi = []
    for i in range(50):
        multi += [{"role": "user", "content": f"u{i}"}, {"role": "assistant", "content": f"a{i}"}]
    w = agent._window(multi)
    assert w[0]["role"] == "user" and len(w) <= agent.HISTORY_MIN + agent.HISTORY_STEP


def test_thinking_streams_into_steps_not_reply(tmp_path, monkeypatch):
    """思考内容流式给界面、想完收成一条「想了 N 秒」进步骤（点开看全文），不进最终回复。"""
    monkeypatch.setattr(agent, "THINK_EVERY_S", 0)

    class Thinking:
        async def stream(self, messages, tools):
            for part in ("先看看文件。\n", "再算一下。\n", "可以回答了。"):
                yield "reasoning", part
            yield "text", "答案是 42"
            yield "done", StepResult(content="答案是 42", reasoning="先看看文件。\n再算一下。\n可以回答了。")

    store = Store(tmp_path / "db.sqlite")
    s = store.create_session()
    t = store.create_turn(s["id"], "问个事", "")
    events = []

    async def go():
        await agent.run_turn(llm=Thinking(), store=store, session_id=s["id"], turn_id=t["id"], user_text="问个事",
                             ctl=agent.TurnControl(emit=events.append), data_dir=tmp_path, vision=True)

    asyncio.run(go())
    deltas = [e["delta"] for e in events if e["type"] == "thinking"]
    assert "".join(deltas) == "先看看文件。\n再算一下。\n可以回答了。" and len(deltas) == 3
    kinds = [e["type"] for e in events if e["type"] in ("thinking", "thinking_end", "text")]
    assert kinds.index("thinking_end") < kinds.index("text")  # 想完再出正文，界面上顺序对
    display = [e for e in events if e["type"] == "done"][0]["display"]
    think = [x for x in display["steps"] if x["kind"] == "think"]
    assert len(think) == 1 and think[0]["label"].startswith("想了") and "再算一下" in think[0]["text"]
    assert display["text"] == "答案是 42"
    assert "再算一下" not in json.dumps(store.get_session(s["id"])["history"], ensure_ascii=False)
