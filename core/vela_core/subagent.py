"""探索子会话：主会话把「去查清楚 X」派出去，几件互不相干的事同时查，每件在自己的上下文里读。

为什么要它（服务端线上真题 E：18 个导入接口跨三个仓库，334 步、1785 万输入 token）：
- 主会话自己查，读过的大段代码全留在它的上下文里，越往后每一步越贵、越容易被压缩掉再重读；
  子会话读完只交回「结论 + 文件和行号」，主会话的上下文只长这一段。
- 墙钟 85% 在等模型（agent_bench 101 次运行实测），工具只占 15%：要快只能让几次模型调用同时跑。
  常见大模型服务一般能开 4-8 个并发，默认同时 4 个（ModelConfig.max_parallel）。

几条规矩：
- 只读。工具只有列目录 / 读 / 搜，加上只读命令（git log、grep 这类，不带管道和重定向）。
  不进确认卡、不记改动，所以几个子会话同时跑不用写锁。
- 交回的是坐标不是正文：主会话按行号再读、再改。行号必须是读到的真实行号（提示词里说了）。
- 子会话的话不是事实：主会话改之前照样要读原文，工具结果里写明这一点。
- 用户点停止，子会话跟着停；一个子会话出错不影响别的，出错的那件如实交回。
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import context, longdoc
from .llm import LLM, ModelUnavailable, Usage
from .scope import OutOfScope
from .tools import Tool, ToolContext, ToolResult, _fn

MODES = ("auto", "always", "never")
MAX_ROUNDS = {"auto": 1, "always": 3}
SKILL_MAX_ROUNDS = 6


def resolve_mode(pref: str) -> str:
    """设置里选的（auto / always / never）；环境变量 VELA_EXPLORE 压过它（对照评测用：0 = never，或直接写模式名）。"""
    env = os.environ.get("VELA_EXPLORE", "")
    if env == "0":
        return "never"
    if env in MODES:
        return env
    return pref if pref in MODES else "auto"


MAX_TASKS = 12
SUB_MAX_STEPS = 30  # 到这一步还没交结论，就让它把查到的写出来
SUB_HARD_STEPS = 36
REPORT_CAP = 8000
SUB_RESULT_CAP = 24_000

EXPLORE_SYSTEM = """你是主助手派出去查一件事的调查员。主助手在同一个文件夹里改代码，它把这件事交给你，是不想自己把一大堆文件读进上下文。你只读不改。

怎么查：
- 先 search_files 找入口（类名、接口路径、报错原文、表名），再 read_file 按行号读相关的那一段，不要从头读整个大文件。
- 一步可以同时发好几个读 / 搜调用，它们会并行执行；互不依赖的就一起发。
- run_command 只能跑只读命令（git log / git show / git diff / grep / ls 这类），不能带管道、重定向。
- 项目 import 了、文件夹里搜不到的类（依赖包里的），用 read_dependency 读；读不到的就写进「没查清的」，不要按印象写成结论，也不要说它「可能有问题」——读不到只是读不到。
- 只查交给你的这件事，查清楚就停，不要顺手查别的。

最后的回答（就是交给主助手的全部内容，它看不到你读过什么）按这个格式（如果「要你查的事」里明确要求了 JSON 等特定格式，就按它要求的格式输出）：
结论：几句话直接回答问题。
关键位置：每行一条，「完整路径:起始行-结束行 — 这里是什么 / 为什么相关」。行号必须是你用 read_file 读到的真实行号，没读过的不要写行号。
要点：主助手动手前需要知道的事实（调用关系、已有的同类写法、配置项名、要注意的坑），每条一行；必要时贴最关键的几行代码，不要大段复制。
凡是说「某个方法的签名是…」「某处调用的是…」「某个方法存在 / 不存在」，都要把 read_file 或 search_files 读到的那一行原样贴出来（带路径和行号）。没读到原文、是推断出来的，写进「没查清的」，不要写成结论——主助手会把你的话写进给用户的答复里。
没查清的：查了但没找到、或者不确定的地方，如实写；没有就写「无」。"""

WRAP_UP = "[步数快用完了：不要再读了，把已经查到的按格式写成最后的回答。没查完的写进「没查清的」。]"


@dataclass
class SubReport:
    title: str
    text: str = ""
    ok: bool = True
    steps: int = 0
    reads: list[str] = field(default_factory=list)
    elapsed: float = 0.0


def _readonly_cmd(base: Tool) -> Tool:
    from .code_tools import _is_readonly

    def run(a: dict, ctx: ToolContext) -> ToolResult:
        cmd = str(a.get("command") or "").strip()
        if not _is_readonly(cmd):
            return ToolResult("错误：这里只能跑只读命令（git log / git show / git diff / grep / ls 这类），不能带管道、重定向、&&。"
                              "要搜内容用 search_files。")
        return base.run(a, ctx)

    schema = _fn("run_command", "跑一条只读命令（git log / git show / git diff / grep / ls 这类），返回退出码和输出。不能带管道和重定向。",
                 {"command": {"type": "string"},
                  "cwd": {"type": "string", "description": "可选，在这个子文件夹里运行（完整路径）"}}, ["command"])
    return Tool(schema, run, "read", base.label)


def explore_tools(code: dict[str, Tool]) -> dict[str, Tool]:
    out = {n: code[n] for n in ("list_directory", "read_file", "read_excel", "search_files", "read_dependency") if n in code}
    if "run_command" in code:
        out["run_command"] = _readonly_cmd(code["run_command"])
    return out


class Explorer:
    """一轮里所有探索子会话共用：并发上限、用量合计都在这里。

    工具在线程里跑（agent 用 asyncio.to_thread 调 tool.run），子会话要在主事件循环上调模型，
    所以 run_sync 用 run_coroutine_threadsafe 把协程交回主循环、在线程里等结果。
    """

    def __init__(self, *, llm: LLM, tools: dict[str, Tool], context: str, emit: Callable[[dict], None],
                 should_stop: Callable[[], bool], max_parallel: int = 4, max_rounds: int = 1) -> None:
        self.llm = llm
        self.tools = tools
        self.context = context
        self.emit = emit
        self.should_stop = should_stop
        self.sem = asyncio.Semaphore(max(1, min(int(max_parallel or 4), MAX_TASKS)))
        self.loop = asyncio.get_running_loop()
        self.usage = Usage()
        self.reports: list[SubReport] = []
        self.rounds = 0
        self.max_rounds = max_rounds
        self.skill_mode: bool = False
        # 返回一句话 = 现在不能派（已批准计划开始改了 / 这一轮已经改过文件）；None = 可以
        self.gate: Callable[[], str | None] = lambda: None

    def unlock_for_skill(self) -> None:
        """主会话读了 SKILL.md 或用户点名 /技能：放开多阶段流水线（允许分多轮派、写过中间文件后继续派）。"""
        self.skill_mode = True
        self.max_rounds = max(self.max_rounds, SKILL_MAX_ROUNDS)

    def run_sync(self, tasks: list[dict], ctx: ToolContext, parent_id: str) -> tuple[ToolResult, list[dict]]:
        # 一轮只派一次，开始改之后不再派。E 题回放（跨仓库改代码）：派得便宜，模型就一轮接一轮地派，
        # 3 轮 7 件，查的范围越来越大，860 秒对不派的 165 秒；动手以后再派也只是把范围往外推
        why = self.gate()
        if why:
            return ToolResult(f"错误：{why}"), []
        if self.rounds >= self.max_rounds:
            return ToolResult(f"错误：这一轮已经派过 {self.rounds} 次子任务了。还没弄清的那一点，自己 read_file / search_files 去查那一处，不要再派。"), []
        self.rounds += 1
        fut = asyncio.run_coroutine_threadsafe(self.run(tasks, ctx, parent_id), self.loop)
        return fut.result()

    async def run(self, tasks: list[dict], ctx: ToolContext, parent_id: str) -> tuple[ToolResult, list[dict]]:
        subs = [{"title": t["title"], "line": "排队中", "done": False, "ok": True} for t in tasks]

        def progress(i: int, **kw) -> None:
            subs[i].update(kw)
            self.emit({"type": "tool_progress", "id": parent_id, "subs": [dict(s) for s in subs]})

        progress(0)
        reports = await asyncio.gather(*(self._one(i, t, ctx, progress) for i, t in enumerate(tasks)))
        self.reports += reports
        parts = []
        for i, r in enumerate(reports, 1):
            head = f"=== 子任务 {i}：{r.title}（{r.steps} 步，读了 {len(set(r.reads))} 处，{r.elapsed:.0f} 秒）"
            parts.append(head + ("" if r.ok else "，没完成") + " ===\n" + (r.text.strip() or "（没有交回结论）"))
        text = ("[以下是派出去的子会话交回的调查结果。行号和引用是它们用 read_file 读原文时记下的。"
                "写说明、回答问题：直接用这些结论，不要把它们读过的文件再读一遍——那等于把并行省下的时间全花回去。"
                "要改代码：只 read_file 你要改的那几行，核对原文后再改。某一点交代得不清楚，自己去读那一处。给用户的答复里，关于代码现状的说法（某方法的签名、某处调用了什么、某个方法存不存在）只写你自己读过原文、或子任务贴了原文的；没核对过的不要写成结论。]\n\n"
                + "\n\n".join(parts))
        if len(text) > SUB_RESULT_CAP:
            text = text[:SUB_RESULT_CAP] + "\n…[子任务结果太长已截断]"
        failed = all(not r.ok for r in reports)
        return ToolResult(("错误：" if failed else "") + text), [dict(s) for s in subs]

    async def _one(self, i: int, task: dict, ctx: ToolContext, progress) -> SubReport:
        rep = SubReport(task["title"])
        async with self.sem:
            t0 = time.time()
            progress(i, line="开始查")
            try:
                await self._loop(task, ctx, rep, lambda line: progress(i, line=line))
            except ModelUnavailable as e:
                rep.ok, rep.text = False, f"模型调用失败：{e}"
            except Exception as e:  # noqa: BLE001 — 一件出错不拖垮其他几件
                rep.ok, rep.text = False, f"出错：{type(e).__name__}: {e}"
            rep.elapsed = time.time() - t0
            if self.should_stop() and not rep.text:
                rep.ok, rep.text = False, "用户停止了，没查完。"
            progress(i, done=True, ok=rep.ok,
                     line=f"{'查完' if rep.ok else '没查完'} · {rep.steps} 步 · 读了 {len(set(rep.reads))} 处 · {rep.elapsed:.0f} 秒")
        return rep

    async def _loop(self, task: dict, ctx: ToolContext, rep: SubReport, say) -> None:
        # 子会话读的不算主助手读过的：各记各的阅读进度；解析进度也不往 explore 这一步上报（会盖掉子任务列表）
        ctx = dataclasses.replace(ctx, reading=longdoc.Ledger(), call_id="")
        brief = task["question"]
        if task.get("hints"):
            brief += "\n\n已知线索（主助手给的）：" + task["hints"]
        if task.get("output_file"):
            brief += ("\n\n[输出要求] 这项任务的结果将直接写入文件：请只输出要写入该文件的完整内容"
                      "（如要求 JSON 就只输出合法 JSON），不要加多余的前后解释文字。")
        messages: list[dict] = [{"role": "system", "content": EXPLORE_SYSTEM},
                                {"role": "user", "content": f"{self.context}\n\n[要你查的事]\n{brief}"}]
        schemas = [t.schema for t in self.tools.values()]
        cfg = getattr(self.llm, "cfg", None)
        fitter = context.Budget(getattr(cfg, "context_window", 0) or 128_000, schemas)
        seen: dict[str, int] = {}
        for step in range(SUB_HARD_STEPS):
            if self.should_stop():
                return
            if step == SUB_MAX_STEPS:
                messages.append({"role": "user", "content": WRAP_UP})
            result = None
            fitter.fit(messages, 1)  # 子任务只有一条交代任务的用户消息，不删
            fitter.sent(messages)
            async for kind, val in self.llm.stream(messages, None if step > SUB_MAX_STEPS else schemas):
                if self.should_stop():
                    return
                if kind == "done":
                    result = val
            if result is None:
                return
            self.usage.add(result.usage)
            fitter.observed(result.usage.prompt)
            rep.steps += 1
            asst: dict = {"role": "assistant", "content": result.content or None}
            if result.tool_calls:
                asst["tool_calls"] = result.tool_calls
            if not result.tool_calls:
                content = result.content or ""
                out_file = task.get("output_file")
                if out_file:
                    p = Path(out_file)
                    body = content.strip()
                    if p.suffix.lower() == ".json":
                        m = re.match(r"^```(?:json)?\s*\n(.*?)\n```\s*$", body, re.DOTALL | re.IGNORECASE)
                        if m:
                            body = m.group(1).strip()
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_text(body, encoding="utf-8")
                    rep.text = f"已写入 {p}（{len(body)} 字）"
                else:
                    rep.text = content[:REPORT_CAP]
                return
            messages.append(asst)
            outs = await asyncio.gather(*(self._call(tc, ctx, seen, rep) for tc in result.tool_calls))
            for tc, text in zip(result.tool_calls, outs):
                messages.append({"role": "tool", "tool_call_id": tc["id"], "content": text})
            labels = [lbl for lbl in (self._label(tc) for tc in result.tool_calls) if lbl]
            say(f"第 {rep.steps} 步 · " + "、".join(labels[:3]) + (f" 等 {len(labels)} 项" if len(labels) > 3 else ""))
        rep.ok = False
        rep.text = rep.text or "步数用完了还没交回结论。"

    def _label(self, tc: dict) -> str:
        tool = self.tools.get(tc["function"]["name"])
        try:
            return tool.label(json.loads(tc["function"]["arguments"] or "{}")) if tool else ""
        except Exception:  # noqa: BLE001
            return ""

    async def _call(self, tc: dict, ctx: ToolContext, seen: dict[str, int], rep: SubReport) -> str:
        name, raw = tc["function"]["name"], tc["function"]["arguments"] or "{}"
        tool = self.tools.get(name)
        if tool is None:
            return f"错误：这里没有 {name} 这个工具，只能读、搜、跑只读命令。"
        try:
            args = json.loads(raw)
            if not isinstance(args, dict):
                raise ValueError
        except ValueError:
            return "错误：参数不是合法的 JSON 对象，请重新发起"
        key = f"{name}:{raw}"
        seen[key] = seen.get(key, 0) + 1
        if seen[key] > 2:
            return "[同样的调用已经做过两次，结果不会变。用已经拿到的结果，或者换个查法。]"
        try:
            res = await asyncio.to_thread(tool.run, args, ctx)
            text = res.text
        except Exception as e:  # noqa: BLE001
            text = f"错误：{type(e).__name__}: {e}"
        if name == "read_file" and not text.startswith("错误"):
            rep.reads.append(f"{args.get('path')}:{args.get('start_line') or 1}")
        from .agent import TOOL_RESULT_CAP

        return text[:min(TOOL_RESULT_CAP, getattr(ctx, "read_cap", TOOL_RESULT_CAP))]


def _check_output_file(raw: str, ctx: ToolContext) -> tuple[Path | None, str]:
    from .agent import _scratch

    s = str(raw or "").strip()
    if not s:
        return None, ""
    p = Path(s).expanduser()
    if not p.is_absolute():
        base = ctx.scope.work_dir()
        if base is None:
            return None, f"错误：output_file「{s}」不是完整路径，且当前没有打开文件夹。"
        p = base / p
    p = Path(os.path.abspath(p))
    if p.exists() and p.is_dir():
        return None, f"错误：output_file「{p.name}」是文件夹，不是文件。"
    if ctx.scope.owned(p):
        return p, ""
    wd = ctx.scope.work_dir()
    if wd is None:
        return None, f"错误：output_file「{s}」只能写进自己的目录。"
    try:
        ctx.scope.writable(str(p))
    except OutOfScope as e:
        return None, f"错误：{e}"
    if not _scratch(str(p), wd):
        return None, f"错误：output_file 只能写进点开头的临时数据目录（如 .ua/）或自己的目录，不能直接改项目文件 {p.name}。"
    return p, ""


def explore_tool(explorer_of: Callable[[], "Explorer | None"]) -> Tool:
    def run(a: dict, ctx: ToolContext) -> ToolResult:
        ex = explorer_of()
        if ex is None:
            return ToolResult("错误：这次不能派子任务。")
        raw = a.get("tasks")
        if isinstance(raw, str):  # 数组被传成了 JSON 字符串（服务端线上常见）
            try:
                raw = json.loads(raw)
            except ValueError:
                raw = None
        tasks = []
        for t in raw if isinstance(raw, list) else []:
            if isinstance(t, dict) and str(t.get("question") or "").strip():
                q = str(t["question"]).strip()
                out_path, err = _check_output_file(t.get("output_file") or "", ctx)
                if err:
                    return ToolResult(err)
                tasks.append({"title": str(t.get("title") or q)[:40], "question": q[:4000],
                              "hints": str(t.get("hints") or "")[:2000],
                              "output_file": str(out_path) if out_path else ""})
        if not tasks:
            return ToolResult("错误：tasks 里至少要有一件事，每件要写 question。")
        if len(tasks) > MAX_TASKS:
            return ToolResult(f"错误：一次最多派 {MAX_TASKS} 件，拆细的合并一下，或者分两次派。")
        res, subs = ex.run_sync(tasks, ctx, ctx.call_id)
        res.subs = subs
        return res

    return Tool(_fn("explore",
                    "派子会话去查清楚几件事，几件同时查，每件交回「结论 + 文件和行号 + 要点」。子会话只读，读过的原文不进你的上下文。"
                    "适合：不熟悉的大项目里找某个功能 / 接口 / 报错的实现在哪、调用链怎么走；几件互不相干的调查（不同仓库、不同模块）；"
                    "预计要读五六个以上文件才能弄清的问题——这种情况第一步就派，不要先自己读一圈。不适合：已经知道在哪个文件、读一两处就够的——直接 read_file 更快。"
                    "每件写清要回答的问题和你已知的线索（类名、接口路径、报错原文），问题之间不要重叠。"
                    "交回的行号拿来定点 read_file 核对后再改，不要直接照结论改。",
                    {"tasks": {"type": "array", "description": f"要查的事，1-{MAX_TASKS} 件，同时进行",
                               "items": {"type": "object", "properties": {
                                   "title": {"type": "string", "description": "十来个字的标题，给用户看进度"},
                                   "question": {"type": "string", "description": "要查清楚什么、查到什么程度算完"},
                                   "hints": {"type": "string", "description": "可选，已知线索：类名、路径、报错原文、相关仓库"},
                                   "output_file": {"type": "string", "description": "可选，把子任务输出直接写入该文件（仅限项目下点开头目录如 .ua/ 或自己的目录）"}},
                                   "required": ["title", "question"]}}},
                    ["tasks"]),
                run, "read", _explore_label)


def _explore_label(a: dict) -> str:
    n = len(a["tasks"]) if isinstance(a.get("tasks"), list) else 0
    return f"派了 {n} 个子任务同时去查" if n else "派了子任务去查"
