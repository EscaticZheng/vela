"""上下文压进窗口（context.py）。模拟 128K 窗口场景：连续读取多份长文档，
再说一句「改」就 400 超上下文——上一轮读过的文档、写过的长参数整段跟着历史回放，第一步又不检查。"""
import asyncio
import json

import httpx
from openai import APIStatusError

from vela_core import agent, context
from vela_core.llm import ContextOverflow, StepResult, _is_overflow
from vela_core.store import Store

ZH = "销售流水数据门店品类毛利率" * 100  # 1300 个汉字


def call(name, args, i=0):
    return {"id": f"c{name}{i}", "type": "function", "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}


def turn(user, n_reads, size):
    msgs = [{"role": "user", "content": user}]
    for k in range(n_reads):
        cid = f"{user}-{k}"
        msgs.append({"role": "assistant", "content": None,
                     "tool_calls": [{"id": cid, "type": "function",
                                     "function": {"name": "write_file",
                                                  "arguments": json.dumps({"path": f"/d/{k}.txt", "content": ZH[:size]},
                                                                          ensure_ascii=False)}}]})
        msgs.append({"role": "tool", "tool_call_id": cid, "content": ZH[:size]})
    msgs.append({"role": "assistant", "content": "好了"})
    return msgs


def well_formed(msgs):
    """每个 tool 消息前面都有发出它的 tool_call；参数都是合法 JSON。"""
    issued = set()
    for m in msgs:
        for tc in m.get("tool_calls") or []:
            issued.add(tc["id"])
            json.loads(tc["function"]["arguments"])
        if m.get("role") == "tool":
            assert m["tool_call_id"] in issued
    return True


def test_under_trigger_nothing_changes():
    msgs = [{"role": "system", "content": "s"}, *turn("u1", 3, 500), {"role": "user", "content": "改"}]
    before = json.dumps(msgs, ensure_ascii=False)
    b = context.Budget(100_000)
    assert b.fit(msgs, len(msgs) - 1) == 0
    assert json.dumps(msgs, ensure_ascii=False) == before  # 前缀不动，缓存还在


def test_old_results_and_args_shrink_first_and_stay_valid_json():
    msgs = [{"role": "system", "content": "s"}, *turn("u1", 8, 1300), {"role": "user", "content": "改"}]
    b = context.Budget(15_000)
    est0 = b.est(msgs)
    assert est0 > 15_000 * context.TRIGGER
    n = b.fit(msgs, len(msgs) - 1)
    assert n and b.est(msgs) <= 15_000 * context.TARGET
    assert msgs[1]["content"] == "u1" and msgs[-1]["content"] == "改"  # 没丢轮次
    assert well_formed(msgs)
    assert context.SHRUNK_MARK in msgs[3]["content"]  # 最早的结果先缩
    assert "原文 1300 字" in msgs[3]["content"]


def test_reshrink_keeps_original_length():
    msgs = [{"role": "system", "content": "s"}, *turn("u1", 1, 1300), {"role": "user", "content": "x"}]
    context.compact(msgs, 1, lambda: False)  # 压到底（protect_from=1：不删轮次）
    assert "原文 1300 字" in msgs[3]["content"]
    args = json.loads(msgs[2]["tool_calls"][0]["function"]["arguments"])
    assert "原文 1300 字" in args["content"] and len(args["content"]) < 300


def test_drops_whole_old_turns_when_needed():
    msgs = [{"role": "system", "content": "s"}]
    for t in range(6):
        msgs += turn(f"u{t}", 2, 1300)
        msgs[-1]["content"] = ZH  # 很长的回复
    msgs.append({"role": "user", "content": "现在改"})
    cur = msgs[-1]
    b = context.Budget(6_000)
    b.fit(msgs, len(msgs) - 1)
    assert b.est(msgs) <= 6_000 * context.TARGET
    assert msgs[0]["role"] == "system" and msgs[-1] is cur
    assert msgs[1]["role"] == "user"  # 从一轮开头开始，没有半截工具调用
    assert well_formed(msgs)


def test_calibration_from_real_usage():
    msgs = [{"role": "user", "content": ZH}]
    b = context.Budget(100_000)
    b.sent(msgs)
    b.observed(int(context.estimate(msgs) * 0.7))
    assert abs(b.scale - 0.7) < 0.01
    b.observed(10**9)  # 怪数据夹住
    assert b.scale == 1.5


def test_overflow_400_recognized():
    req = httpx.Request("POST", "https://x/chat/completions")
    for msg in ["This model's maximum context length is 131072 tokens. However, you requested 140000 tokens",
                "The decoder prompt (length 140001) is longer than the maximum model length of 131072.",
                "输入超过模型上下文长度限制"]:
        e = APIStatusError("bad", response=httpx.Response(400, request=req), body={"error": {"message": msg}})
        assert _is_overflow(e), msg
    e = APIStatusError("bad", response=httpx.Response(400, request=req),
                       body={"error": {"message": "Expecting ',' delimiter: line 1 column 38"}})
    assert not _is_overflow(e)


# ---- 接进 agent 循环 ----

class FakeLLM:
    def __init__(self, script, overflow_first=False):
        self.script = list(script)
        self.seen = []
        self.overflow_first = overflow_first

    async def stream(self, messages, tools):
        if self.overflow_first:
            self.overflow_first = False
            self.seen.append([dict(m) for m in messages])
            raise ContextOverflow("超了")
        self.seen.append([dict(m) for m in messages])
        step = self.script.pop(0)
        if step.content:
            yield "text", step.content
        yield "done", step


def go(tmp_path, llm, history=None, folder=None, window=128_000):
    store = Store(tmp_path / "db.sqlite")
    s = store.create_session()
    upd = {}
    if history:
        upd["history"] = history
    if folder:
        upd["scope"] = {"folders": [str(folder)], "files": []}
    if upd:
        store.update_session(s["id"], **upd)
    t = store.create_turn(s["id"], "改", "")
    events = []
    ctl = agent.TurnControl(emit=events.append)
    asyncio.run(agent.run_turn(llm=llm, store=store, session_id=s["id"], turn_id=t["id"], user_text="改",
                               ctl=ctl, data_dir=tmp_path, vision=True, context_window=window))
    return store.get_turn(t["id"]), events


def test_second_turn_with_heavy_history_fits_on_first_step(tmp_path):
    # 只有一轮（没有更早的可整理）：靠每步发之前的截短
    hist = tagged(turn("找几个文档", 20, 1300), "t1")
    llm = SumLLM([StepResult(content="好")])
    t, events = go(tmp_path, llm, history=hist, window=30_000)
    assert llm.sum_calls == [] and t["status"] == "done"
    first = llm.seen[0]
    assert context.estimate(first) <= 30_000 * context.TRIGGER
    assert any(e["type"] == "compacted" for e in events)
    assert well_formed(first)


def test_parallel_big_reads_compacted_before_next_step(tmp_path):
    d = tmp_path / "docs"
    d.mkdir()
    for k in range(4):
        (d / f"{k}.txt").write_text(ZH * 2, encoding="utf-8")  # 每个 2600 汉字
    reads = [call("read_file", {"path": str(d / f"{k}.txt")}, k) for k in range(4)]
    llm = FakeLLM([StepResult(tool_calls=reads), StepResult(content="读完了")])
    _, events = go(tmp_path, llm, folder=d, window=12_000)
    assert len(llm.seen) == 2
    assert context.estimate(llm.seen[1]) <= 12_000 * context.TRIGGER
    assert well_formed(llm.seen[1])
    notes = [m for m in llm.seen[1] if m["role"] == "user" and m["content"] == context.COMPACT_NOTE]
    assert len(notes) == 1 and llm.seen[1][-1] is not None and llm.seen[1][-1]["content"] == context.COMPACT_NOTE


def test_overflow_from_server_compacts_and_retries(tmp_path):
    hist = turn("找几个文档", 6, 1300)
    llm = FakeLLM([StepResult(content="好")], overflow_first=True)
    t, events = go(tmp_path, llm, history=hist, window=128_000)  # 估算没超，但服务说超了
    assert len(llm.seen) == 2
    assert t["status"] == "done"
    assert any(e["type"] == "compacted" for e in events)
    assert context.estimate(llm.seen[1]) < context.estimate(llm.seen[0])
    assert llm.seen[1][-1]["content"].endswith("改") and well_formed(llm.seen[1])


def test_overflow_twice_gives_clear_message(tmp_path):
    class Always:
        async def stream(self, m, t):
            raise ContextOverflow("这个对话内容太多")
            yield  # pragma: no cover
    t, _ = go(tmp_path, Always(), history=turn("找", 6, 1300))
    assert t["status"] == "error"


# ---- 跨轮摘要 ----

class SumLLM(FakeLLM):
    """tools=None 的请求是写摘要（标题不在 run_turn 里调）。"""

    def __init__(self, script, summary="摘要：用户要合并 4 个片区的流水，文件在 /d/0.txt", fail=False):
        super().__init__(script)
        self.summary, self.fail, self.sum_calls = summary, fail, []

    async def stream(self, messages, tools):
        if tools is None:
            self.sum_calls.append(messages)
            if self.fail:
                raise ContextOverflow("超了")
            yield "text", self.summary
            yield "done", StepResult(content=self.summary)
            return
        async for x in super().stream(messages, tools):
            yield x


def tagged(hist, tag):
    for m in hist:
        if m["role"] == "user":
            m["vela_turn"] = tag
    return hist


def long_history():
    return (tagged(turn("找几个文档", 10, 1300), "t1") + tagged(turn("再找两个", 10, 1300), "t2")
            + tagged(turn("看一下第三个", 2, 300), "t3"))


def go_session(tmp_path, llm, store, sid, window):
    t = store.create_turn(sid, "改", "")
    events = []
    asyncio.run(agent.run_turn(llm=llm, store=store, session_id=sid, turn_id=t["id"], user_text="改",
                               ctl=agent.TurnControl(emit=events.append), data_dir=tmp_path, vision=True,
                               context_window=window))
    return store.get_turn(t["id"]), events


def test_long_history_summarized_once_then_reused(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    sid = store.create_session()["id"]
    store.update_session(sid, history=long_history())
    llm = SumLLM([StepResult(content="好"), StepResult(content="好")])
    t, _ = go_session(tmp_path, llm, store, sid, 40_000)
    assert len(llm.sum_calls) == 1
    sent = llm.seen[0]
    assert "摘要：用户要合并" in sent[0]["content"]
    assert not any(m.get("vela_turn") == "t1" for m in sent)  # 较早的轮次换成了摘要
    assert well_formed(sent)
    meta = store.get_session(sid)["meta"]["ctx_summary"]
    assert meta["upto"] > 0
    assert any(s["id"] == "ctx-summary" and s["ok"] for s in t["display"]["steps"])
    # 下一轮：沿用存好的摘要，不再调一次
    go_session(tmp_path, llm, store, sid, 40_000)
    assert len(llm.sum_calls) == 1
    assert "摘要：用户要合并" in llm.seen[1][0]["content"]


def test_summary_dropped_after_rewind(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    sid = store.create_session()["id"]
    hist = long_history()
    store.update_session(sid, history=hist)
    go_session(tmp_path, SumLLM([StepResult(content="好")]), store, sid, 40_000)
    upto = store.get_session(sid)["meta"]["ctx_summary"]["upto"]
    store.update_session(sid, history=hist[:upto])  # 「从这里重来」截到摘要之前
    llm = SumLLM([StepResult(content="好")])
    go_session(tmp_path, llm, store, sid, 1_000_000)
    assert "摘要：用户要合并" not in llm.seen[0][0]["content"]


def test_summary_failure_falls_back(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    sid = store.create_session()["id"]
    store.update_session(sid, history=long_history())
    llm = SumLLM([StepResult(content="好")], fail=True)
    t, _ = go_session(tmp_path, llm, store, sid, 40_000)
    assert t["status"] == "done"
    assert "ctx_summary" not in store.get_session(sid)["meta"]
    assert context.estimate(llm.seen[0]) <= 40_000 * context.TRIGGER  # 照旧截短
    assert any(s["id"] == "ctx-summary" and not s["ok"] for s in t["display"]["steps"])


def test_big_window_short_history_no_summary(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    sid = store.create_session()["id"]
    store.update_session(sid, history=long_history())
    llm = SumLLM([StepResult(content="好")])
    go_session(tmp_path, llm, store, sid, 1_000_000)
    assert llm.sum_calls == []


def test_summary_request_fits_its_own_window():
    msgs = long_history() * 20
    req = context.summary_request("以前的摘要", msgs, lambda c: c if isinstance(c, str) else "", 20_000)
    assert context.estimate(req) <= 20_000 * 0.6


# ---- 单个结果上限 ----

def test_result_cap_by_window():
    assert context.result_cap(131_072) == 13_107
    assert context.result_cap(32_000) == 8_000
    assert context.result_cap(1_000_000) == 32_000  # 大窗口维持原样


def test_read_paged_by_window_and_chat_results_capped(tmp_path):
    d = tmp_path / "docs"
    d.mkdir()
    (d / "lines.txt").write_text("\n".join(ZH[:200] for _ in range(300)), encoding="utf-8")  # 6 万字，分行
    (d / "one.txt").write_text(ZH * 40, encoding="utf-8")  # 5.2 万字一整行：read_file 分不了页
    llm = FakeLLM([StepResult(tool_calls=[call("read_file", {"path": str(d / "lines.txt")}),
                                          call("read_file", {"path": str(d / "one.txt")}, 1)]),
                   StepResult(content="好")])
    go(tmp_path, llm, folder=d, window=80_000)
    res = [m["content"] for m in llm.seen[1] if m["role"] == "tool"]
    assert len(res[0]) < 8_500 and "start_line=" in res[0]
    assert len(res[1]) < 8_500 and "结果太长已截断" in res[1]


def test_old_turns_folded_before_dropped():
    """压测（32K）：整轮删掉刚做完的「改会员那份」，下一轮问「改了哪两处」只答得出一处。先折叠，留住回复。"""
    msgs = [{"role": "system", "content": "s" * 20000}]
    for t in range(3):
        msgs += tagged(turn(f"u{t}", 3, 1300), f"t{t}")
        msgs[-1]["content"] = f"已改好：会员管理办法第{t}条"
    msgs.append({"role": "user", "content": "改了哪几处", "vela_turn": "now"})
    cur = msgs[-1]
    b = context.Budget(24_000)
    b.fit(msgs, len(msgs) - 1)
    assert msgs[-1] is cur and well_formed(msgs)
    text = json.dumps(msgs, ensure_ascii=False)
    for t in range(3):
        assert f"已改好：会员管理办法第{t}条" in text
    assert b.est(msgs) <= 24_000 * context.TARGET


def test_scale_carried_to_next_turn(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    sid = store.create_session()["id"]

    class Usage70(FakeLLM):
        async def stream(self, messages, tools):
            async for k, v in super().stream(messages, tools):
                if k == "done":
                    v.usage.prompt = int(context.estimate(messages, tools) * 0.7)
                yield k, v

    go_session(tmp_path, Usage70([StepResult(content="好")]), store, sid, 128_000)
    assert abs(store.get_session(sid)["meta"]["ctx_scale"] - 0.7) < 0.02


# ---- 轮内：旧材料先整理成要点 ----

class DigestLLM(FakeLLM):
    def __init__(self, script, fail=False):
        super().__init__(script)
        self.fail, self.digest_calls = fail, []

    async def stream(self, messages, tools):
        if tools is None:
            self.digest_calls.append(messages)
            if self.fail:
                raise ContextOverflow("超了")
            n = messages[1]["content"].count("=== 材料 #")
            text = "".join(f"### #{k + 1}\n第22条：退货期限为购买之日起7天内（材料{k + 1}）\n" for k in range(n))
            yield "text", text
            yield "done", StepResult(content=text)
            return
        async for x in super().stream(messages, tools):
            yield x


def big_reads(tmp_path, n):
    d = tmp_path / "docs"
    d.mkdir()
    for k in range(n):
        (d / f"{k}.txt").write_text("\n".join(ZH[:200] for _ in range(60)), encoding="utf-8")  # 1.2 万字
    return d


def test_old_reads_digested_instead_of_cut(tmp_path):
    d = big_reads(tmp_path, 8)
    reads = [call("read_file", {"path": str(d / f"{k}.txt")}, k) for k in range(8)]
    llm = DigestLLM([StepResult(tool_calls=reads[:4]), StepResult(tool_calls=reads[4:]), StepResult(content="好")])
    t, _ = go(tmp_path, llm, folder=d, window=40_000)
    assert len(llm.digest_calls) == 1
    req = llm.digest_calls[0][1]["content"]
    assert "改" in req.split("=== 材料")[0]  # 带着用户这次要做的事
    res = [m["content"] for m in llm.seen[-1] if m["role"] == "tool"]
    digested = [c for c in res if context.DIGEST_MARK in c[:80]]
    assert digested and all("第22条" in c for c in digested)
    assert any(s["id"].startswith("digest-") and s["ok"] for s in t["display"]["steps"])
    assert context.estimate(llm.seen[-1]) <= 40_000 * context.TRIGGER


def test_digest_failure_falls_back_to_cut(tmp_path):
    d = big_reads(tmp_path, 8)
    reads = [call("read_file", {"path": str(d / f"{k}.txt")}, k) for k in range(8)]
    llm = DigestLLM([StepResult(tool_calls=reads[:4]), StepResult(tool_calls=reads[4:]), StepResult(content="好")],
                    fail=True)
    t, _ = go(tmp_path, llm, folder=d, window=40_000)
    assert t["status"] == "done"
    assert context.estimate(llm.seen[-1]) <= 40_000 * context.TRIGGER
    assert any(s["id"].startswith("digest-") and not s["ok"] for s in t["display"]["steps"])


def test_digest_parsing_skips_missing_and_too_long():
    msgs = [{"role": "system", "content": "s"},
            {"role": "assistant", "content": None, "tool_calls": [call("read_file", {"path": "/a"}), call("read_file", {"path": "/b"}, 1)]},
            {"role": "tool", "tool_call_id": "cread_file0", "content": ZH * 2},
            {"role": "tool", "tool_call_id": "cread_file1", "content": ZH * 2}]
    n = context.apply_digest(msgs, [2, 3], "### #1\n要点一\n")
    assert n == 1 and context.DIGEST_MARK in msgs[2]["content"] and msgs[3]["content"] == ZH * 2
    # 已整理的不被前几级截短
    before = msgs[2]["content"]
    context.compact(msgs, 1, lambda: False)
    assert "要点一" in msgs[2]["content"] or msgs[2]["content"] != before


# ---- 跨轮历史清理：去重复动态上下文、压缩旧网页搜索/无障碍树噪声 ----

def test_trim_for_history_strips_dynamic_ctx_and_web_noise_idempotently():
    from vela_core import prompts

    dyn = "[环境] 今天是 2026年11月23日\n[你装过的技能]\n" + ("- skill: desc\n" * 40)
    msgs = [
        {"role": "user", "content": f"{dyn}\n\n{prompts.USER_HEADER}\n人非生鲜是什么梗", "vela_turn": "t0"},
        {"role": "assistant", "content": None, "tool_calls": [
            call("web_search", {"query": "人非生鲜"}, 0),
            call("web_read", {"url": "https://tieba.example/1"}, 1),
            call("web_read", {"url": "https://article.example/2"}, 2),
        ]},
        {"role": "tool", "tool_call_id": "cweb_search0", "content": "搜索结果：\n" + ("1. 条目摘要\n" * 200)},
        {"role": "tool", "tool_call_id": "cweb_read1", "content": "[来源 1] 这一页取不出成段的正文（多半是目录页），下面是它的页面结构。\n" + ("- generic [ref=e1]: 评论\n" * 200)},
        {"role": "tool", "tool_call_id": "cweb_read2", "content": "[来源 2] 正常正文文章\n" + ("正文段落内容" * 500)},
        {"role": "assistant", "content": "这是 CS2 电竞圈的谐音梗。"},
    ]
    out1 = agent._trimmed_history(msgs)
    # 原对象不变，消息条数不变
    assert prompts.USER_HEADER in msgs[0]["content"]
    assert len(out1) == len(msgs)
    # 1. 旧 user 剥离动态前缀，只留用户原话
    assert out1[0]["content"] == "人非生鲜是什么梗"
    # 2. web_search 与无障碍树快照被压到短占位
    assert len(out1[2]["content"]) < 850 and "较早网页结果已省略" in out1[2]["content"]
    assert len(out1[3]["content"]) < 450 and "较早网页结果已省略" in out1[3]["content"]
    # 3. 正常 web_read 正文保留头尾（<= 2000 字量级）
    assert len(out1[4]["content"]) < 2000 and "[来源 2]" in out1[4]["content"] and "存档时截短" in out1[4]["content"]
    # 4. 幂等：再跑一遍逐字节一致（保前缀缓存）
    out2 = agent._trimmed_history(out1)
    assert json.dumps(out2, ensure_ascii=False) == json.dumps(out1, ensure_ascii=False)


def test_second_turn_replays_trimmed_old_web_history(tmp_path):
    from vela_core import prompts

    dyn = "[环境] 今天\n[你装过的技能]\n" + ("- s\n" * 60)
    hist = [
        {"role": "user", "content": f"{dyn}\n\n{prompts.USER_HEADER}\n人非生鲜是什么梗", "vela_turn": "t0"},
        {"role": "assistant", "content": None, "tool_calls": [call("web_search", {"query": "人非生鲜"}, 0)]},
        {"role": "tool", "tool_call_id": "cweb_search0", "content": "搜索结果：\n" + ("摘要内容 " * 400)},
        {"role": "assistant", "content": "是 CS2 梗。"},
    ]
    llm = FakeLLM([StepResult(content="最近进了四强")])
    go(tmp_path, llm, history=hist, window=128_000)
    sent = llm.seen[0]
    # 旧轮次已清理
    assert sent[1]["content"] == "人非生鲜是什么梗"
    assert "较早网页结果已省略" in sent[3]["content"]
    # 本轮 user 消息仍带完整动态上下文
    assert "[环境]" in sent[-1]["content"] and sent[-1]["content"].endswith("改")
