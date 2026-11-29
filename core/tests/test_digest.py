"""分段摘记（digest.py）：程序切段、并行摘、合并、记覆盖。"""
import asyncio
import re

import pytest

from vela_core import agent, digest, longdoc
from vela_core.changes import TurnChanges
from vela_core.llm import StepResult, Usage
from vela_core.scope import Scope
from vela_core.store import Store
from vela_core.tools import ToolContext

from test_context_fit import call
from test_longdoc import SCANNED, big_pdf


class SegLLM:
    """按请求内容回答：分段请求回「这一段的位置 + 有没有那句违约金」，压缩请求回一句短的；主对话按脚本走。"""

    def __init__(self, script=(), fail=(), long_notes=False):
        self.script = list(script)
        self.fail = set(fail)  # 这些段（第几段）一直不返回内容
        self.long_notes = long_notes
        self.seg_calls, self.reduce_calls, self.seen = [], [], []

    async def stream(self, messages, tools):
        sys_, user = messages[0]["content"], messages[-1]["content"]
        if sys_ == digest.SEG_SYSTEM:
            k = int(re.search(r"这是第 (\d+) / \d+ 段", user).group(1))
            self.seg_calls.append(k)
            await asyncio.sleep(0)
            text = "" if k in self.fail else (f"第 {k} 段要点。" + ("迟交货违约金 3.75 percent（第 27 页）。" if "3.75 percent" in user else "")
                                               + ("废话" * 700 if self.long_notes else ""))
            yield "done", StepResult(content=text, usage=Usage(prompt=100, completion=10))
        elif sys_ == digest.REDUCE_SYSTEM:
            self.reduce_calls.append(user)
            yield "done", StepResult(content="压缩后的要点：迟交货违约金 3.75 percent（第 27 页）。", usage=Usage(prompt=50, completion=5))
        else:
            self.seen.append([dict(m) for m in messages])
            step = self.script.pop(0)
            if step.content:
                yield "text", step.content
            yield "done", step


def run_tool(tmp_path, llm, args, window=32_768, own=True):
    """在事件循环里起 Digester，工具放线程里跑（和真实的 agent 循环一样）。"""
    pdf = tmp_path / "contract.pdf"
    if not pdf.exists():
        pdf.write_bytes(big_pdf())
    scope = Scope(folders=[str(tmp_path)])
    if own:
        scope.own = tmp_path / "agent"
    ctx = ToolContext(scope, TurnChanges(tmp_path / "snap"), read_cap=8000, cache_dir=tmp_path / "cache" / "docs", call_id="c1")
    events = []

    async def main():
        dg = digest.Digester(llm=llm, window=window, emit=events.append, should_stop=lambda: False, max_parallel=3)
        tool = digest.digest_tool(lambda: dg)
        res = await asyncio.to_thread(tool.run, {"path": str(pdf), **args}, ctx)
        return res, dg

    res, dg = asyncio.run(main())
    return res, ctx, events, dg, pdf


@pytest.fixture(autouse=True)
def _fresh():
    longdoc._mem.clear()


def test_split_prefers_page_and_chapter_starts():
    lines = []
    for p in range(1, 11):
        lines += [f"--- 第 {p} 页 ---"] + ["x" * 99] * 10
    doc = longdoc.Doc("a.pdf", "pdf", lines)
    segs = digest.split(doc, 1, len(lines), 2500)  # 一页约 1010 字：一段放得下两页多
    assert segs[0][0] == 1 and segs[-1][1] == len(lines)
    assert all(b + 1 == segs[i + 1][0] for i, (_, b) in enumerate(segs[:-1]))  # 不重不漏
    assert all(a in doc.pages for a, _ in segs)  # 每段都从页的开头起
    assert all(sum(len(x) + 1 for x in lines[a - 1:b]) <= 2500 for a, b in segs)


def test_digest_covers_whole_doc_in_order_and_records_ledger(tmp_path):
    llm = SegLLM()
    res, ctx, events, dg, pdf = run_tool(tmp_path, llm, {"goal": "迟交货违约金怎么约定"})
    total = len(llm.seg_calls)
    assert total >= 4 and sorted(llm.seg_calls) == list(range(1, total + 1))
    assert not res.failed and len(res.text) <= ctx.read_cap
    assert f"切成 {total} 段，全部摘完" in res.text and f"第 {SCANNED} 页是扫描件" in res.text
    assert "3.75 percent（第 27 页）" in res.text
    heads = [int(x) for x in re.findall(r"^### 第 (\d+)", res.text, re.M)]
    assert heads == sorted(heads) and heads[0] == 1  # 按原文顺序
    line = ctx.reading.line(str(pdf))
    assert "共 40 页，全部读过" in line and "要点不是原文" in line
    assert dg.usage.prompt == 100 * total
    assert events[-1]["subs"][0]["done"] and res.subs[0]["line"].startswith(f"{total} / {total} 段")
    assert "goal「迟交货违约金怎么约定」" in line  # 下一轮摘记不在上下文里了：原样再调就拿到缓存


def test_same_goal_reuses_cache_and_failed_segments_resume(tmp_path):
    llm = SegLLM(fail={2})
    res, ctx, _, _, pdf = run_tool(tmp_path, llm, {"goal": "总结"})
    total = len(set(llm.seg_calls))
    assert llm.seg_calls.count(2) == 2  # 没写出来的重试一次
    assert res.partial and f"摘成 {total - 1} 段" in res.text and "没摘成的：" in res.text
    assert "没读第" in ctx.reading.line(str(pdf))  # 没摘成的那几页不算读过
    longdoc._mem.clear()
    again = SegLLM()
    res2, ctx2, _, _, _ = run_tool(tmp_path, again, {"goal": "总结"})
    assert again.seg_calls == [2]  # 只补上次没成的那段
    assert "全部摘完" in res2.text and "全部读过" in ctx2.reading.line(str(pdf))
    other = SegLLM()
    run_tool(tmp_path, other, {"goal": "找仲裁条款"})
    assert len(other.seg_calls) == total  # 换了目标要重新摘


def test_long_notes_get_reduced_to_fit(tmp_path):
    llm = SegLLM(long_notes=True)
    res, ctx, _, _, _ = run_tool(tmp_path, llm, {"goal": "迟交货违约金"})
    assert llm.reduce_calls and len(res.text) <= ctx.read_cap
    assert "合并压缩过一遍" in res.text and "3.75 percent" in res.text
    assert not (tmp_path / "agent").exists()  # 不另存完整摘记给模型读（32K 压测里它会一直读那份文件）
    longdoc._mem.clear()
    again = SegLLM(long_notes=True)
    res2, *_ = run_tool(tmp_path, again, {"goal": "迟交货违约金"})
    assert not again.seg_calls and not again.reduce_calls and res2.text == res.text  # 压缩好的也复用


def test_short_range_and_bad_args_are_refused(tmp_path):
    llm = SegLLM()
    res, *_ = run_tool(tmp_path, llm, {"goal": "x", "pages": "3-4"})
    assert res.failed and "直接 read_file" in res.text and not llm.seg_calls
    res, *_ = run_tool(tmp_path, llm, {"goal": ""})
    assert res.failed and "goal" in res.text


def test_chat_turn_has_tool_and_card_points_to_it(tmp_path):
    d = tmp_path / "docs"
    d.mkdir()
    pdf = d / "contract.pdf"
    pdf.write_bytes(big_pdf(120))  # 约 13 万字符，超过 32K 窗口的一半
    store = Store(tmp_path / "db.sqlite")
    sid = store.create_session()["id"]
    store.update_session(sid, scope={"folders": [str(d)], "files": []})
    llm = SegLLM([StepResult(tool_calls=[call("read_file", {"path": str(pdf)})]),
                  StepResult(tool_calls=[call("digest_document", {"path": str(pdf), "goal": "总结合同"})]),
                  StepResult(content="总结好了")])
    t = store.create_turn(sid, "总结", "")
    asyncio.run(agent.run_turn(llm=llm, store=store, session_id=sid, turn_id=t["id"], user_text="总结",
                               ctl=agent.TurnControl(emit=lambda e: None), data_dir=tmp_path, vision=True, context_window=32_768))
    turn = store.get_turn(t["id"])
    assert turn["status"] == "done"
    card = llm.seen[1][-1]["content"]
    assert "digest_document(path=" in card
    result = llm.seen[2][-1]["content"]
    assert "的分段摘记" in result and "全部摘完" in result
    assert turn["display"]["usage"]["prompt"] >= 100 * len(llm.seg_calls) > 0
    step = [s for s in turn["display"]["steps"] if s.get("label", "").startswith("分段读了")][0]
    assert step["ok"] and step["subs"][0]["done"]
    assert "全部读过" in longdoc.Ledger(store.get_session(sid)["meta"]["reading"]).line(str(pdf))
