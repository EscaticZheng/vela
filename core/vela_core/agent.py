"""一轮对话的 agent 循环：模型 → 工具 → 模型，直到它不再调工具。

几条实战总结出来的硬约束：
- 改文件之前先过确认卡；用户说「先不要」就整轮停下，不让模型换个工具接着改。
- 同一个操作连续得到同样的结果 = 零进展，在结果里明说，打断「原地连点十几次」（评测 E3 的失败形状）。
- 截图 / 图片只在取回它的那一步可见，历史里留文字占位：每步重发全量历史，旧图每次都要付钱。
- 用户插话在步骤边界落进当前这一轮，并说清是补充不是新任务。
- 死掉的轮次也留下记录（用户消息之后补一句「本轮中断」），下一轮知道发生过什么。
- 每个 tool_call 都有对应的 tool 消息，否则下一轮重放会被接口拒掉。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import agent_home, closing, context, digest, knowledge, longdoc, procedures, prompts, repos, routines, subagent, talk_memory
from .changes import TurnChanges
from .llm import LLM, ContextOverflow, ModelUnavailable, Usage, _StreamCancelled, _iter_cancelable
from .scope import OutOfScope, Scope, default_save_dirs
from .store import PERMS, Store
from .tools import SKILL_MD_CAP, Tool, ToolContext, ToolResult, all_tools, read_reference_files
from .web_read import Sources, research_tools

MAX_STEPS = 60
MAX_STEPS_TALK = 12
MAX_STEPS_CODE = 150  # 从零做一个应用：建十几个文件、装依赖、跑测试、起服务、开页面看，60 步不够
# 改文件成功的那一步不计数（预算限制的是空转，不是干活），绝对上限是预算的这个倍数。
# 线上真题回放：18 个导入接口跨三个仓库的适配，两次都在 150 步上停在半截，其中 69 步是在改文件。
# 但同一个文件最多退回 WRITE_REFUND_PER_FILE 次，避免反复翻修同一个文件无限续命。
HARD_STEPS_FACTOR = 2
WRITE_REFUND_PER_FILE = 3
# 纯视觉检查（无报错、无交互操作的 check_page）护栏：达 WARN 提醒收尾，达 CAP 禁用工具强制交付
VISUAL_WARN_AT = 4
VISUAL_CAP = 8
# 同一个非临时文件在不同步骤里被反复修改的提醒线（之后每 6 轮再提醒一次）
FILE_CHURN_WARN = 12
# 单轮软预算提醒：超过耗时或用量时提醒一次尽快收敛交付
BUDGET_WARN_SECS = 300
BUDGET_WARN_PROMPT = 2_000_000
BUDGET_WARN_COMPLETION = 80_000
# 代码模式：本轮没交过计划就改到第 3 个原有文件时先停下交计划（新建的文件、点开头目录里的临时文件不算）。
# 回放 C 题：修一处 SQL 写法，1/4 次顺手改了 6 个文件（新方法 + 乐观锁 + 别的模块同类写法），没交计划。
PLAN_FILE_LIMIT = 2
PLAN_FIRST = ("错误：未执行。这一轮已经改了 {n} 个原有文件（{names}），再改 {target} 就是好几个文件的改动了。"
              "先停下：已经改的保留，用 propose_plan 把还要改的文件和改法列出来请用户批准；"
              "如果 {target} 其实不必改，就别改它，直接收尾。")
STEP_CAP_NOTE = "这件事步骤太多，我先停在这里。说「继续」我接着做。"
WRAP_UP_STEP_CAP = ("本轮已达到步骤上限，工具已全部关闭，禁止再调用任何工具（也不要去清理临时文件）。"
                    "请只输出给用户的纯文字总结：说明目前已经完成的内容、生成或修改的文件路径（页面用反引号写出，方便用户点击查看），"
                    "以及还剩哪些未做完的事。")
WRAP_UP_VISUAL_CAP = ("这一轮已经多次查看页面效果且页面没有脚本报错，工具已关闭，禁止再调用任何工具（也不要去删除临时预览文件）。"
                      "请只输出给用户的纯文字交付说明：说明做了什么、列出要打开查看的文件路径（用反引号括起来），"
                      "如果有仍想优化的视觉细节可以简短列出来，等用户看了再决定要不要改。")
# DeepSeek 等模型在历史里已有 tool_calls、但当前请求没带 tools 或模型执意调工具时，可能把内部 DSML 标记吐进正文
_DSML_BLOCK = re.compile(
    r"<[|｜]{1,2}DSML[|｜]{1,2}\s*(\w+)[^>]*>[\s\S]*?</[|｜]{1,2}DSML[|｜]{1,2}\s*\1\s*>|"
    r"</?[|｜]{1,2}DSML[|｜]{1,2}[\s\S]*$"
)
TOOL_RESULT_CAP = 32_000
HISTORY_MIN, HISTORY_STEP = 60, 20  # 锚定历史窗口：起点按固定步长跳，中间字节稳定，保前缀缓存
REPEAT_LIMIT = 3
FAIL_LIMIT = 3
IMAGE_NOTE = "[这一步的图片当时给模型看过，历史里不保留图片本身；要再看就重新读一次]"
NOTE_FRAME = ("[用户在你干活时补充了一句]\n{text}\n"
              "（这是对当前任务的补充或修正，不是新任务：原来的目标继续有效，冲突的地方以这句为准，"
              "已经做完的部分不要推倒重来。）")
DENIED = "用户没有同意这个操作，它没有执行。本轮到此为止，不要换别的办法去做。"
NOT_RUN = "[未执行：本轮已经停下，这个操作没有执行]"


def _step_path(args: dict, kind: str, scope: Scope) -> str:
    """读 / 改文件那一步的文件绝对路径；不是文件（目录、没给 path）就空。"""
    raw = args.get("path") if kind in ("read", "write") else None
    if not isinstance(raw, str) or not raw.strip():
        return ""
    p = Path(raw).expanduser()
    if not p.is_absolute():
        base = scope.work_dir()
        if base is None:
            return ""
        p = base / p
    return str(p) if p.suffix else ""


TOOL_SLOW_LOG_S = 3.0  # 工具跑超过这么久就在 core.log 记一行，方便定位卡在哪个工具
READ_TOOL_TIMEOUT = 120.0  # 同步读/搜/列目录工具的兜底上限，避免畸形文件永久锁死对话
_BOUNDED_READ_TOOLS = frozenset({"read_file", "read_excel", "list_directory", "search_files"})
# 内部自己轮询 should_stop 并清理子进程/子任务的工具：点停止时多给一点宽限让它优雅收尾
_COOPERATIVE_TOOLS = frozenset({"run_command", "run_python", "explore", "digest_document", "process_output"})


@dataclass
class TurnControl:
    emit: Callable[[dict], None]
    cancel: asyncio.Event = field(default_factory=asyncio.Event)
    notes: list[str] = field(default_factory=list)
    confirms: dict[str, asyncio.Future] = field(default_factory=dict)
    perm: str = "ask"  # 确认方式（store.PERMS）。轮次跑着时用户在选择器里改，server 直接改这里，下一次过闸就按新的
    last_card: dict | None = None
    last_decision: dict | None = None  # 刚过闸的这一步：问了谁、怎么答的（进步骤记录，导出给支持人员看）
    changes: TurnChanges | None = None  # 进行中这一轮的改动，代码模式的改动面板实时读它
    steps: list[dict] | None = None  # 进行中这一轮的步骤列表，供支持记录导出查看卡在哪一步
    live_messages: list[dict] | None = None  # 进行中这一轮已产生的模型消息，供支持记录导出排查

    def resolve_confirm(self, call_id: str, allow: bool, remember: bool) -> bool:
        fut = self.confirms.get(call_id)
        if not fut or fut.done():
            return False
        if allow and remember and self.perm == "ask":
            self.perm = "auto"
        fut.set_result(allow)
        return True


# 模型生成工具参数（整份文档、一大段代码）时界面上原本一片空白，几十秒看不出在干活。
# 流式期间按这个间隔报一次「在写哪个文件、已经写了多少字」；思考同理。
DRAFT_EVERY_S = 0.4
# 思考内容流式给界面（一行一行闪过，想完收成一条「想了 N 秒」，点开看全文）。攒 0.1 秒发一次，不按 token 发：
# 一步想几千字，逐 token 发事件缓冲和 SSE 都扛不住。只进步骤，不进最终回复
THINK_EVERY_S = 0.1
THINK_KEEP = 20_000  # 每步存档的思考字数上限（点开看全文用）；超出的只留开头和结尾
_STR_FIELD = re.compile(r'"(\w+)"\s*:\s*"((?:[^"\\]|\\.)*)"')


def _partial_args(raw: str) -> dict:
    """还没收完的参数 JSON 里已经完整的字符串字段（够拼出「写入 报告.docx」）。"""
    out: dict = {}
    for k, v in _STR_FIELD.findall(raw):
        try:
            out.setdefault(k, json.loads(f'"{v}"'))  # 正文里碰巧长得像字段的不覆盖前面真的字段
        except ValueError:
            pass
    return out


def _draft_label(tool: Tool | None, raw: str) -> str:
    if tool is None:
        return ""
    args = _partial_args(raw)
    if not args:  # 文件名还没收到：label 会退成「改了 文件」，界面上像卡在一个叫「文件」的东西上
        return ""
    try:
        return tool.label(args)
    except Exception:  # noqa: BLE001 —— 半截参数，label 取不到就不写
        return ""


def _think_step(step: int, text: str, secs: float) -> dict:
    """一步的思考收成步骤里的一条：「想了 N 秒」，点开看全文。"""
    text = text.strip()
    if len(text) > THINK_KEEP:
        text = text[: THINK_KEEP * 3 // 4] + f"\n…[中间省略 {len(text) - THINK_KEEP} 字]…\n" + text[-THINK_KEEP // 4:]
    secs = max(1, round(secs))
    return {"id": f"think-{step}", "kind": "think", "label": f"想了 {secs} 秒", "text": text, "ok": True}


def _window(history: list[dict]) -> list[dict]:
    return history[_window_start(history):]


def _window_start(history: list[dict]) -> int:
    n = len(history)
    if n <= HISTORY_MIN:
        start = 0
    else:
        start = ((n - HISTORY_MIN) // HISTORY_STEP + 1) * HISTORY_STEP
    # 不能从半截工具调用开始：往回退到起点所在那一轮的用户消息，不能往后找。
    # 往后找的话，一轮很长（中间没有用户消息）时会一路跳到最新那句——E 题回放里用户回答 ask_user 的「按常见理解做」
    # 成了模型看到的唯一一句话，原任务和它自己刚问的问题都被切掉，它回了句「没说明要做什么」。
    # 往回退仍然只由 len(history) 决定，跳之间字节稳定，不破前缀缓存；一轮再长由轮内压缩管
    while start > 0 and history[start].get("role") != "user":
        start -= 1
    return start


def _scratch(path: str, folder: Path | None) -> bool:
    """点开头目录里的文件（.selftest/ 之类）：模型自己的临时脚本，不是交付的改动。"""
    try:
        rel = Path(path).resolve().relative_to(folder.resolve()) if folder else Path(path)
    except ValueError:
        rel = Path(path)
    return any(part.startswith(".") for part in rel.parts[:-1])


PLAN_APPROVE_TEXT = "按这个计划执行"  # 计划卡「按计划执行」发出的那句（app.js planCard）


def _user_said(content) -> str:
    """落盘的 user 消息前面贴着动态上下文，用户原话在 USER_HEADER 之后。"""
    if isinstance(content, list):
        content = " ".join(p.get("text", "") for p in content if isinstance(p, dict))
    text = content if isinstance(content, str) else ""
    return text.rsplit(prompts.USER_HEADER, 1)[-1].lstrip()


def _planned(history: list[dict], user_text: str) -> bool:
    """最近一份计划被批准过（之后用户发过「按这个计划执行」，含本轮这句）。

    只认批准、不认「交过」：服务端线上 2026-10-28 用户对计划回了一句「????…你还想重写???」，
    模型照计划第 1 步改了，第二天被要求回滚。"""
    approved = None  # None = 没交过计划
    for m in history:
        if m.get("role") == "assistant":
            if any(tc.get("function", {}).get("name") == "propose_plan" for tc in m.get("tool_calls") or []):
                approved = False
        elif m.get("role") == "user" and approved is False and _user_said(m.get("content")).startswith(PLAN_APPROVE_TEXT):
            approved = True
    if approved is False and (user_text or "").lstrip().startswith(PLAN_APPROVE_TEXT):
        approved = True
    return bool(approved)


def _plan_first(target: str, changes: TurnChanges, folder: Path | None) -> ToolResult | None:
    t = Path(target)
    if not t.is_absolute() and folder:
        t = folder / t
    if _scratch(str(t), folder) or not t.exists():
        return None
    key = os.path.abspath(t)  # 和 scope._norm 记改动的键一致
    old = [k for k, c in changes.items.items() if not c.created and not _scratch(k, folder)]
    if key in old or str(t) in old or len(old) < PLAN_FILE_LIMIT:
        return None
    return ToolResult(PLAN_FIRST.format(n=len(old), names="、".join(Path(k).name for k in old[:5]), target=t.name))


def _data_url(b: bytes) -> str:
    mime = "image/jpeg" if b[:3] == b"\xff\xd8\xff" else "image/png"
    return f"data:{mime};base64," + base64.b64encode(b).decode()


def _pasted_note(images: list[Path] | None, vision: bool, here: bool = False) -> str:
    """here：发给模型的那份（图就在这条消息里）；否则是落盘 / 之后几轮看到的那份（图已拿掉，只剩路径）。

    两种说法不能合成一句：「图在这里，要再看用 read_file」会让模型这一轮就把同一张图再读一遍。
    """
    if not images:
        return ""
    paths = "、".join(str(p) for p in images)
    if vision and here:
        return f"\n\n[用户随这句话贴了 {len(images)} 张图，就是这条消息里附带的图片，直接看，不用再读文件。]"
    if vision:
        return (f"\n\n[用户随这句话贴了 {len(images)} 张图，当时给模型看过，历史里不保留图片本身；"
                f"之后要再看用 read_file 读：{paths}]")
    return (f"\n\n[用户随这句话贴了 {len(images)} 张图，但当前模型看不了图片。不要凭文件名猜图片内容，"
            "如实告诉用户：换一个能看图的模型，或者把图里的文字贴进来。]")


def _h(s: str) -> str:
    return hashlib.sha1(s.encode("utf-8", "replace")).hexdigest()[:12]


def _res_hash(res: ToolResult) -> str:
    """带截图的结果（check_page 等）把图片内容一起算指纹：画面变了就不算「一模一样的结果」。"""
    if not res.images:
        return _h(res.text)
    h = hashlib.sha1(res.text.encode("utf-8", "replace"))
    for img in res.images:
        h.update(b"\x00")
        h.update(img)
    return h.hexdigest()[:12]


def _is_clean_visual_check(name: str, args: dict, res: ToolResult, ok: bool) -> bool:
    """只看了页面效果（没有脚本/控制台/请求报错，也没做 click/fill 这类交互测试）：用于识别无限审美打磨。"""
    if name != "check_page" or not ok:
        return False
    if "没有脚本报错、控制台错误或失败的请求。" not in res.text:
        return False
    acts = [a for a in (args.get("actions") or []) if isinstance(a, dict)]
    return all(a.get("do") == "wait" for a in acts)


def _norm_path(raw: str, folder: Path | None) -> str:
    p = Path(raw)
    if not p.is_absolute() and folder:
        p = folder / p
    return os.path.abspath(p)


class _LoopGuard:
    """按「工具 + 参数」分桶：同一个调用连续得到同样的结果，或同一个工具连续失败。"""

    def __init__(self) -> None:
        self.last: dict[str, tuple[str, int]] = {}
        self.fails: dict[str, int] = {}

    def check(self, name: str, args_json: str, res: ToolResult) -> str:
        key = f"{name}:{args_json}"
        h = _res_hash(res)
        prev, n = self.last.get(key, ("", 0))
        n = n + 1 if prev == h else 1
        self.last[key] = (h, n)
        self.fails[name] = self.fails.get(name, 0) + 1 if res.failed else 0
        if n >= REPEAT_LIMIT:
            self.last[key] = (h, 0)
            return (f"\n\n[同样的操作已经连续 {n} 次得到一模一样的结果，说明这条路走不通。"
                    "换一种做法，或者用 ask_user 把卡住的地方告诉用户；不要再原样重试。]")
        if self.fails[name] >= FAIL_LIMIT:
            self.fails[name] = 0
            return (f"\n\n[这个操作已经连续 {FAIL_LIMIT} 次失败。先想清楚失败的原因再动手，"
                    "实在弄不清就用 ask_user 告诉用户卡在哪里。]")
        return ""


def _file_meta(p: Path, created: bool) -> str:
    head = "新建" if created else "已修改"
    try:
        if p.suffix.lower() in (".xlsx", ".xlsm"):
            from openpyxl import load_workbook

            wb = load_workbook(p, read_only=True)
            rows = sum(max((ws.max_row or 1) - 1, 0) for ws in wb.worksheets)
            n = len(wb.worksheets)
            wb.close()
            return f"{head} · {n} 张表 · {rows} 行"
        size = p.stat().st_size
        return f"{head} · {size // 1024 + 1} KB"
    except Exception:  # noqa: BLE001 — 只是卡片上的一句说明
        return head


def _move_meta(src: Path, dst: Path) -> str:
    """说挪到了哪：用户关心的是现在在哪，不是从哪来。"""
    if src.parent == dst.parent:
        return f"挪动 · 原名 {src.name}"
    rel = os.path.relpath(dst.parent, src.parent)
    return f"挪动 · 挪到 {rel.replace(os.sep, '/')}/" + (f"（原名 {src.name}）" if src.name != dst.name else "")


def _summary(steps: list[dict], files: list[dict], elapsed: float) -> str:
    # 同一份文件分几次读（长文档按页读，步骤行带着页码）只算一个文件
    reads = {re.sub(r" 第 [\d–]+ 页$", "", s["label"]) for s in steps if s.get("label", "").startswith("读了")}
    pages = {x for x in reads if x.startswith("读了网页")}  # web_read：同一页分几次读只算一页
    reads -= pages
    searches = sum(1 for s in steps if s.get("label", "").startswith("上网搜了"))
    cmds = sum(1 for s in steps if s.get("kind") == "exec")
    # 记东西不弹确认，所以要在收起的那一行里就看得见
    mem = sum(1 for s in steps if s.get("kind") == "memory" and s.get("ok") and s.get("label", "").startswith("记住了"))
    created = sum(1 for f in files if f["meta"].startswith("新建"))
    moved = sum(1 for f in files if f["meta"].startswith("挪动"))
    web = sum(1 for s in steps if s.get("kind") == "web" or s.get("label", "").startswith(("打开了", "看了网页", "后退了", "给网页")))
    desk = sum(1 for s in steps if s.get("kind") == "desktop")
    parts = []
    if searches:
        parts.append(f"上网搜了 {searches} 次")
    if pages:
        parts.append(f"读了 {len(pages)} 个网页")
    if web:
        parts.append(f"在网页上操作 {web} 步")
    if desk:
        parts.append(f"在桌面软件上操作 {desk} 步")
    if reads:
        parts.append(f"读了 {len(reads)} 个文件")
    if cmds:
        parts.append(f"运行了 {cmds} 条命令")
    if moved:
        parts.append(f"整理了 {moved} 个文件")
    if created:
        parts.append(f"新建 {created} 个")
    if mem:
        parts.append(f"记住了 {mem} 件事")
    learned = sum(1 for s in steps if s.get("kind") == "memory" and s.get("ok") and s.get("label", "").startswith("学会了做法"))
    if learned:
        parts.append("学会了这件事的做法，下次更快")
    if len(files) - created - moved:
        parts.append(f"改了 {len(files) - created - moved} 个")
    if not parts:  # 只想了没动手（直接回答的问题）：折叠行别只剩一个「4 秒」
        thinks = [x for x in steps if x.get("kind") == "think"]
        if thinks:
            parts.append(thinks[0]["label"] if len(thinks) == 1 else f"想了 {len(thinks)} 次")
    m, s = divmod(int(elapsed), 60)
    t = f"{m} 分 {s} 秒" if m else f"{s} 秒"
    return ("，".join(parts) + " · " if parts else "") + t


async def run_turn(*, llm: LLM, store: Store, session_id: str, turn_id: str, user_text: str,
                   ctl: TurnControl, images: list[Path] | None = None, data_dir: Path, vision: bool, browser=None, procs=None, pages=None, desktop=None,
                   context_window: int = 128_000, max_parallel: int = 4,
                   explore_mode: str = "auto", routine: dict | None = None,
                   web_search: bool = False, talk_tone: str = "natural", persona_prompt: str = "",
                   persona_id: str = "", share_profile: bool = True, talk_memory_on: bool = True) -> None:
    """routine：这一轮是到点自动开始的例行任务（routines.py），照它点名的做法做，并告诉模型用户多半不在。"""
    sess = store.get_session(session_id) or {}
    scope = Scope.from_json(sess.get("scope"))
    scope.own = agent_home.ensure(data_dir)
    changes = TurnChanges(data_dir / "snapshots" / turn_id)
    ctl.changes = changes
    ctx = ToolContext(scope, changes, browser=browser, should_stop=ctl.cancel.is_set, session_id=session_id,
                      procs=procs, pages=pages, vision=vision, desktop=desktop)
    loop = asyncio.get_running_loop()
    ctx.emit = lambda ev: loop.call_soon_threadsafe(ctl.emit, ev)  # 工具在 to_thread 里跑，事件要回到事件循环上发
    ctx.cache_dir = data_dir / "cache" / "docs"
    ctx.reading = longdoc.Ledger((sess.get("meta") or {}).get("reading"))
    ctx.sources = Sources((sess.get("meta") or {}).get("sources"))
    history: list[dict] = list(sess.get("history") or [])
    ctl.perm = sess.get("perm") or "ask"
    ctx.routine = (routine or {}).get("title", "")

    mode = sess.get("mode") or "chat"
    proc_hit = None
    explorer: subagent.Explorer | None = None
    digester: digest.Digester | None = None
    prep_t0 = time.monotonic()
    prep_parts: list[str] = []

    async def _prep(label: str, fn, *args, default="", timeout: float = 8.0):
        """准备阶段（git / 工具链 / 记忆 / 技能索引）：限时且随时响应「停止」，绝不能把整轮卡死在发请求之前。"""
        if ctl.cancel.is_set():
            return default
        p0 = time.monotonic()
        task = asyncio.create_task(asyncio.to_thread(fn, *args))
        stop = asyncio.create_task(ctl.cancel.wait())
        try:
            done, _ = await asyncio.wait({task, stop}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        finally:
            if not stop.done():
                stop.cancel()
                try:
                    await stop
                except asyncio.CancelledError:
                    pass
        dt_s = time.monotonic() - p0
        if task in done:
            val = task.result()
            if dt_s >= 1.0:
                prep_parts.append(f"{label}={dt_s:.1f}s")
                print(f"[vela_agent {time.strftime('%H:%M:%S')}] 准备步骤 {label} 耗时 {dt_s:.1f}s", file=sys.stderr, flush=True)
            return val
        # 超时或用户已点停止：后台线程里剩余工作不阻塞主轮次，挂个回调避免未取异常警告
        task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
        if ctl.cancel.is_set():
            print(f"[vela_agent {time.strftime('%H:%M:%S')}] 准备步骤 {label} 已按用户停止跳过（{dt_s:.1f}s）", file=sys.stderr, flush=True)
        else:
            prep_parts.append(f"{label}=超时跳过({dt_s:.1f}s)")
            print(f"[vela_agent {time.strftime('%H:%M:%S')}] 准备步骤 {label} 超时（>{timeout:.0f}s），已跳过继续", file=sys.stderr, flush=True)
        return default

    ref_imgs: list[bytes] = []
    if mode == "talk":
        folder = None
        tools = {t.name: t for t in research_tools(interactive=False)} if (web_search and browser is not None) else {}
        ref_ctx = ""
        if scope.files:
            ref_ctx, ref_imgs = await _prep("ref_files", read_reference_files, list(scope.files), ctx, default=("", []))
        is_incog = bool((sess.get("meta") or {}).get("incognito"))
        stable_mem, dynamic_mem = "", ""
        if talk_memory_on and not is_incog:
            stable_mem, dynamic_mem = await _prep(
                "talk_memory",
                lambda: talk_memory.build_context(
                    store, user_text=user_text, session_id=session_id,
                    persona_id=persona_id, share_profile=share_profile,
                ),
                default=("", ""),
            )
        system = prompts.talk_system(web=bool(tools), tone=talk_tone, persona_prompt=persona_prompt)
        if stable_mem:
            system += "\n\n" + stable_mem
        extra_talk = "\n\n".join(x for x in (dynamic_mem, ref_ctx) if x)
        content = prompts.talk_user_message(user_text, extra_talk)
    elif mode == "code":
        from . import gitinfo, project_info
        from .code_tools import code_tools, shell_name

        tools = code_tools()
        folder = scope.work_dir()
        branch = await _prep("git", gitinfo.branch, folder) if folder else ""
        project = await _prep("project_info", project_info.describe, folder)
        repo_line = await _prep("repos", repos.context_line, scope)
        if repo_line:
            project = (project + "\n" if project else "") + repo_line
        kb = await _prep("knowledge", knowledge.context, store, user_text, str(folder or ""))
        home_ctx = await _prep("agent_home", agent_home.context, scope.own, user_text)
        kb = "\n\n".join(x for x in (kb, home_ctx) if x)
        system = prompts.CODE_SYSTEM
        if browser is not None:  # 查外面的资料（库和框架的文档、报错、产品的开放接口）；不带点按钮那一套，子任务里也没有
            tools.update({t.name: t for t in research_tools(interactive=False)})
        else:
            system = system.replace(prompts.WEB_LINE, "")
        content = prompts.code_user_message(user_text, folder, branch, shell_name(), kb, project)
        explore_mode = subagent.resolve_mode(explore_mode)
        if folder and explore_mode != "never":
            explorer = subagent.Explorer(llm=llm, tools=subagent.explore_tools(tools),
                                         context=prompts.code_dynamic_context(folder, branch, shell_name(), project),
                                         emit=ctl.emit, should_stop=ctl.cancel.is_set, max_parallel=max_parallel,
                                         max_rounds=subagent.MAX_ROUNDS[explore_mode])
            tools["explore"] = subagent.explore_tool(lambda: explorer)
            explorer.gate = lambda: (
                None if explorer.skill_mode else
                "计划已经批准、开始改了，不再派子任务：要查的那一处自己读。" if planned else
                "这一轮已经改过文件了，不再派子任务：要查的那一处自己读。"
                if any(not _scratch(k, folder) for k in changes.items) else None)
            if await _prep("slash", agent_home.match_slash, scope.own, user_text, default=None):
                explorer.unlock_for_skill()
            if explore_mode == "always":
                system = system.replace(prompts.EXPLORE_LINE, prompts.EXPLORE_LINE_ALWAYS)
        else:
            system = system.replace(prompts.EXPLORE_LINE, "")
    else:
        folder = None
        scope.save_dirs = default_save_dirs()
        tools = all_tools(browser is not None, desktop is not None)
        kb = await _prep("knowledge", knowledge.context, store, user_text, "")
        proc_ctx, proc_hit = await _prep("procedures", procedures.context, store, user_text,
                                         (routine or {}).get("proc_id", ""), default=("", None))
        rt_ctx = await _prep("routines", routines.context, store)
        if routine:
            rt_ctx = routines.note(routine) + ("\n" + rt_ctx if rt_ctx else "")
        home_ctx = await _prep("agent_home", agent_home.context, scope.own, user_text)
        kb = "\n\n".join(x for x in (kb, proc_ctx, home_ctx, rt_ctx) if x)
        system, content = prompts.system(desktop is not None), prompts.user_message(user_text, scope, kb)
        tools.update({t.name: t for t in procedures.procedure_tools(store)})
        tools.update({t.name: t for t in routines.routine_tools(store)})
    prep_dt = time.monotonic() - prep_t0
    if prep_dt >= 2.0:
        detail = f"（{'，'.join(prep_parts)}）" if prep_parts else ""
        print(f"[vela_agent {time.strftime('%H:%M:%S')}] 准备阶段耗时 {prep_dt:.1f}s{detail} mode={mode}", file=sys.stderr, flush=True)
    if mode != "talk":
        tools.update({t.name: t for t in knowledge.memory_tools(store, mode, str(folder or ""))})
        # 装不进上下文的文档：程序分段、并行摘记（digest.py）。超过窗口一半的文档，文档卡会让模型用它。
        # 代码模式也带：需求文档、接口规范、日志这类长材料同样读不完（子任务 explore 里没有它，子任务只读只搜）
        digester = digest.Digester(llm=llm, window=context_window, emit=ctl.emit, should_stop=ctl.cancel.is_set,
                                   max_parallel=max_parallel)
        tools["digest_document"] = digest.digest_tool(lambda: digester)
        ctx.digest_at = int(context_window * 0.5 / 0.6)
    handoff = (sess.get("meta") or {}).get("handoff")
    if isinstance(handoff, dict) and handoff.get("context"):
        src_title = handoff.get("from_title") or "之前的对话"
        system += f"\n\n[从「对话」模式「{src_title}」带入的讨论上下文]\n{handoff['context']}"
    schemas = [t.schema for t in tools.values()]
    user_msg = {"role": "user", "content": content + _pasted_note(images, vision), "vela_turn": turn_id}
    sent_msg = user_msg
    all_imgs: list[bytes] = []
    if vision:
        if images:
            all_imgs += [p.read_bytes() for p in images]
        if ref_imgs:
            all_imgs += ref_imgs[: max(0, 6 - len(all_imgs))]
    if all_imgs:  # 图片只在这一轮的请求里，落盘的那份只留路径
        sent_msg = {**user_msg, "content": [{"type": "text", "text": content + _pasted_note(images, vision, here=True)},
                                            *({"type": "image_url", "image_url": {"url": _data_url(b)}}
                                              for b in all_imgs)],
                    "vela_plain": user_msg["content"]}
    steps: list[dict] = []
    ctl.steps = steps
    system, past = await _history_for_turn(llm=llm, store=store, session_id=session_id, sess=sess, history=history,
                                           system=system, sent_msg=sent_msg, schemas=schemas,
                                           window=context_window, ctl=ctl, steps=steps)
    # 以前几轮读过的长文档：原文在历史里早就截短了（HISTORY_TOOL_CAP），只有这份进度说得清读过哪些页
    reading_note = ctx.reading.note()
    if reading_note:
        system += "\n\n" + reading_note
    messages: list[dict] = [{"role": "system", "content": system}, *past, sent_msg]
    new: list[dict] = [user_msg]  # 落盘用：图片已换成占位
    ctl.live_messages = new
    ctx.read_cap = context.result_cap(context_window)
    if proc_hit:  # 让用户看得见「这次比上次快」是从哪来的
        rec = {"id": "procedure", "label": f"照上次学会的做法：{proc_hit['title'][:40]}", "kind": "memory", "ok": True}
        steps.append(rec)
        ctl.emit({"type": "tool_start", "id": rec["id"], "label": rec["label"], "kind": "memory"})
        ctl.emit({"type": "tool_end", "id": rec["id"], "ok": True, "label": rec["label"]})
        store.proc_used(proc_hit["id"])
    final_text = ""
    question: dict | None = None
    denied: dict | None = None
    status = "done"
    error = ""
    usage = Usage()
    guard = _LoopGuard()
    plan: list[dict] = []
    calls: list[closing.Call] = []  # 收口对账用：本轮每个工具调用的结果
    checked = False
    planned = mode == "code" and _planned(history, user_text)
    seen_results: set[str] = set()
    t0 = time.time()
    ctl.emit({"type": "turn_start", "turn_id": turn_id})

    def add(msg: dict, persisted: dict | None = None) -> None:
        messages.append(msg)
        new.append(persisted if persisted is not None else msg)

    max_steps = MAX_STEPS_CODE if mode == "code" else (MAX_STEPS_TALK if mode == "talk" else MAX_STEPS)
    used = 0
    noted = False
    budget_warned = False
    visual_checks = 0
    visual_capped = False
    write_refunds: dict[str, int] = {}
    file_churn: dict[str, int] = {}
    fitter = context.Budget(context_window, schemas, scale=(sess.get("meta") or {}).get("ctx_scale", 1.0))

    def _touched_names() -> list[str]:
        out = []
        for k in changes.items:
            if _scratch(k, folder) or scope.owned(k):
                continue
            try:
                rel = str(Path(k).resolve().relative_to(folder.resolve())) if folder else Path(k).name
            except ValueError:
                rel = Path(k).name
            out.append(rel.replace(os.sep, "/"))
        return out

    async def finish_capped(cap_status: str, prompt: str, note: str = "") -> None:
        nonlocal status, final_text
        status = cap_status
        summary = await _wrap_up(llm, messages, schemas, fitter, sent_msg, ctl, prompt, usage)
        if summary:
            new.append({"role": "assistant", "content": summary})
            final_text = summary
            ctl.emit({"type": "text", "delta": summary})
        if note:
            final_text = (final_text + "\n\n" if final_text else "") + note
            ctl.emit({"type": "text", "delta": ("\n\n" if summary else "") + note})
        elif not summary:
            names = _touched_names()
            shown = "、".join(f"`{x}`" for x in names[:5])
            fallback = (f"已完成多轮页面检查，当前版本已保存：{shown}。你可以直接点击打开查看效果，有需要调整的地方告诉我。"
                        if shown else
                        "已完成多轮页面检查，当前结果已保存在文件夹中，你可以直接打开查看并告诉我需要调整的地方。")
            final_text = fallback
            new.append({"role": "assistant", "content": fallback})
            ctl.emit({"type": "text", "delta": fallback})

    try:
        for step in range(max_steps * HARD_STEPS_FACTOR):
            if used >= max_steps:
                await finish_capped("step_cap", WRAP_UP_STEP_CAP, STEP_CAP_NOTE)
                break
            used += 1
            if ctl.cancel.is_set():
                status = "cancelled"
                break
            if ctl.notes:
                text = "\n".join(ctl.notes)
                ctl.notes.clear()
                add({"role": "user", "content": NOTE_FRAME.format(text=text)})
                ctl.emit({"type": "note_applied", "text": text})
            if step >= 10 and not budget_warned:
                elapsed_now = time.time() - t0
                if (elapsed_now >= BUDGET_WARN_SECS
                        or usage.prompt >= BUDGET_WARN_PROMPT
                        or usage.completion >= BUDGET_WARN_COMPLETION):
                    budget_warned = True
                    mins = max(1, int(elapsed_now // 60))
                    tok_w = round((usage.prompt + usage.completion) / 10_000)
                    bnote = (f"[预算提醒：本轮已运行约 {mins} 分钟"
                             + (f"、累计消耗约 {tok_w} 万 token" if tok_w else "")
                             + "。请尽快评估剩余工作：如果核心目标已基本达成，请直接验证收尾并交付当前结果，不要继续无限细化。]")
                    _append_request_note(messages, bnote)

            # 每步发之前都估一遍（含第一步：上一轮读过的文档、写过的长脚本跟着历史回放）
            n_pre = context.shrink_old_calls(messages, fitter)
            idx = context.digest_candidates(messages, fitter)
            if idx:
                await _digest(llm, messages, idx, user_text, ctl, steps, step)
            n = n_pre + fitter.fit(messages, _at(messages, sent_msg))
            if n:
                ctl.emit({"type": "compacted", "n": n})
                if step and not noted:  # 轮内第一次缩：教它边读边记（只进这次请求，不落盘）
                    noted = True
                    # 这一轮读着的长文档：缩掉之后模型分不清读过哪些页，把程序记的进度一起给它
                    progress = ctx.reading.note()
                    _append_request_note(messages, context.COMPACT_NOTE + ("\n" + progress if progress else ""))
            ctl.emit({"type": "step", "n": step + 1, "status": "thinking"})
            result = None
            last_draft, thought = 0.0, 0
            think_buf, think_all, last_think, think_t0, think_t1 = "", "", 0.0, 0.0, 0.0

            def flush_think() -> None:
                nonlocal think_buf, last_think
                if think_buf:
                    ctl.emit({"type": "thinking", "chars": thought, "delta": think_buf})
                    think_buf, last_think = "", time.monotonic()

            def end_think() -> None:
                """这一步想完了（开始出正文 / 工具参数，或者流结束）：收成步骤里的一条。只收一次。"""
                nonlocal think_t1
                if not thought or think_t1:
                    return
                think_t1 = time.monotonic()
                flush_think()
                rec = _think_step(step, think_all, think_t1 - think_t0)
                if rec["text"]:
                    steps.append(rec)
                    ctl.emit({"type": "thinking_end", **rec})

            async for kind, val in _stream_fitting(llm, messages, schemas, fitter, sent_msg, ctl):
                if ctl.cancel.is_set():
                    break
                if kind != "reasoning":
                    end_think()  # 思考在正文 / 工具参数之前收尾：界面上那行「正在想」要在正文出来前收起
                if kind == "text":
                    ctl.emit({"type": "text", "delta": val})
                elif kind == "reasoning":
                    if not thought:
                        think_t0 = time.monotonic()
                    thought += len(val)
                    think_buf += val
                    think_all += val
                    if time.monotonic() - last_think >= THINK_EVERY_S:
                        flush_think()
                elif kind == "tool_args":
                    if time.monotonic() - last_draft >= DRAFT_EVERY_S:
                        last_draft = time.monotonic()
                        name, raw = val
                        tool = tools.get(name)
                        ctl.emit({"type": "drafting", "label": _draft_label(tool, raw),
                                  "kind": tool.kind if tool else "", "chars": len(raw)})
                elif kind == "done":
                    result = val
            end_think()  # 想到一半被停下
            if result is None:
                status = "cancelled"
                break
            usage.add(result.usage)
            fitter.observed(result.usage.prompt)
            asst: dict = {"role": "assistant", "content": result.content or None}
            if result.tool_calls:
                asst["tool_calls"] = result.tool_calls
            if result.content or result.tool_calls:  # 空回复不存：DeepSeek 见到它整个请求 400，对话从此发不出去
                add(asst)
            if result.content:
                final_text = result.content
            if not result.tool_calls:
                if ctl.notes:  # 收尾那一刻用户又补了一句：这一轮还没结束
                    continue
                nudge = None if checked else closing.check(last_content=result.content or "",
                                                           calls=calls, user_text=user_text,
                                                           unread=ctx.reading.unread())
                if nudge:
                    checked = True
                    # 刚才那段话收进步骤（界面上 text_end 就是这么处理过程叙述的），结论由下一步重新给
                    ctl.emit({"type": "text_end"})
                    rec = {"id": f"check-{step}", "label": "回头核对了一下结果", "kind": "check", "ok": True}
                    steps.append(rec)
                    ctl.emit({"type": "tool_start", "id": rec["id"], "label": rec["label"], "kind": "check"})
                    ctl.emit({"type": "tool_end", "id": rec["id"], "ok": True, "label": rec["label"]})
                    add({"role": "user", "content": nudge})
                    continue
                break

            ctl.emit({"type": "text_end"})
            images: list[bytes] = []
            stop = False
            wrote_files: set[str] = set()
            step_touched: set[str] = set()
            novel = True  # 这一步每个结果都是这一轮没见过的（查到了新东西）
            for i, tc in enumerate(result.tool_calls):
                call_id, name = tc["id"], tc["function"]["name"]
                if stop or ctl.cancel.is_set():
                    add({"role": "tool", "tool_call_id": call_id, "content": NOT_RUN})
                    continue
                tool: Tool | None = tools.get(name)
                try:
                    args = json.loads(tc["function"]["arguments"] or "{}")
                    if not isinstance(args, dict):
                        raise ValueError
                except ValueError:
                    args = None
                if tool is None or args is None:
                    msg = f"错误：没有叫 {name} 的工具" if tool is None else "错误：参数不是合法的 JSON 对象（可能被截断了），请重新发起"
                    add({"role": "tool", "tool_call_id": call_id, "content": msg})
                    continue
                label = tool.label(args)
                rec = {"id": call_id, "label": label, "kind": tool.kind, "ok": True}
                fp = _step_path(args, tool.kind, scope)
                if fp:
                    rec["path"] = fp  # 界面上「改了 登录.html」的文件名点一下就能看（网页在应用里的浏览器窗格打开）
                steps.append(rec)
                ctl.emit({"type": "tool_start", "id": call_id, "label": label, "kind": tool.kind,
                          **({"path": fp} if fp else {}),
                          **({"desktop": True} if name.startswith("desktop_") else {})})

                res: ToolResult | None = None
                ctx.confirmed = False
                target = str(args.get("path") or "")
                if mode == "code" and not planned and tool.kind == "write" and target:
                    res = _plan_first(target, changes, folder)
                if res is None and (tool.kind in closing.SIDE_EFFECT or tool.kind == "schedule"):  # 设例行任务也要用户点头
                    ctl.last_decision = None
                    res = await _gate(tool, args, ctx, ctl, call_id)
                    if ctl.last_decision:
                        rec["confirm"] = ctl.last_decision
                    if res is not None and res.text == DENIED:
                        stop = True
                        status = "cancelled" if ctl.cancel.is_set() else "denied"
                        # 这一步的正文是动手前的叙述（「现在提交审批。」）：没做成就不能留着当结论
                        if result.content and final_text == result.content:
                            final_text = ""
                        denied = ctl.last_card
                touched = set(changes.items)
                before = touched if scope.readonly else None
                if res is None:
                    ctx.call_id = call_id
                    rec["at"] = time.time()  # 导出的操作记录写每一步几点开始、跑了多久：「是不是卡住了」靠它判断
                    res, tool_cancelled = await _run_tool(tool, args, ctx, ctl, label)
                    if tool_cancelled:
                        stop = True
                        status = "cancelled"
                if "at" in rec:
                    rec["secs"] = round(time.time() - rec["at"], 1)
                text = res.text
                if before is not None:
                    hit = [p for p in changes.items if p not in before and repos.readonly_of(scope, p)]
                    if hit:
                        names = sorted({repos.readonly_of(scope, p).name for p in hit})
                        rec["readonly_touched"] = names
                        text += (f"\n[注意：这一步改到了只读仓库 {'、'.join(names)} 里的 {len(hit)} 个文件"
                                 f"（{'、'.join(Path(p).name for p in hit[:5])}），用户没有同意改这个仓库。"
                                 "把这些改动还原，回复里说清楚；要改它先用 propose_plan 请用户批准。]")
                # 以前这行缩进在只读仓库的检查里：聊天模式的工具结果（read_excel、run_python 的输出）从来不截，
                # 开了只读仓库时短结果反倒也被贴上「太长已截断」
                read_cap = (max(ctx.read_cap, SKILL_MD_CAP)
                            if (name == "read_file" and fp and scope.owned(fp) and fp.lower().endswith(".md"))
                            else ctx.read_cap)
                if len(text) > read_cap:
                    text = text[:read_cap] + f"\n…[结果太长已截断（原文 {len(text)} 字），按需分段再读]"
                text += guard.check(name, tc["function"]["arguments"], res)
                rec["ok"] = not res.failed and res.text != DENIED
                if (explorer is not None and rec["ok"] and name == "read_file"
                        and fp and scope.owned(fp) and Path(fp).name.lower() == "skill.md"):
                    explorer.unlock_for_skill()
                h = _h(res.text)
                # 只认查看类（读文件、看网页，不含 check_page）：写临时脚本、跑命令、反复截图每次输出都可能不同，但那正是要计数的空转
                novel = novel and rec["ok"] and tool.kind in ("read", "web") and name != "check_page" and h not in seen_results
                seen_results.add(h)
                touched_here: list[str] = []
                if rec["ok"] and tool.kind == "write":
                    cands = (set(changes.items) - touched) | ({_norm_path(target, folder)} if target else set())
                    for k in cands:
                        if not _scratch(k, folder) and not scope.owned(k):
                            wrote_files.add(k)
                            touched_here.append(k)
                elif rec["ok"] and res.changed:
                    for k in res.changed:
                        nk = _norm_path(k, folder)
                        if not _scratch(nk, folder) and not scope.owned(nk):
                            touched_here.append(nk)
                for p in touched_here:
                    if p not in step_touched:
                        step_touched.add(p)
                        file_churn[p] = file_churn.get(p, 0) + 1
                        if file_churn[p] >= FILE_CHURN_WARN and (file_churn[p] - FILE_CHURN_WARN) % 6 == 0:
                            text += (f"\n\n[提醒：你已经在 {file_churn[p]} 个步骤里反复修改 {Path(p).name}。"
                                     "如果主功能已经成立、只是局部微调或陷入返工，请停下来评估并先向用户交付当前版本。]")
                if _is_clean_visual_check(name, args, res, rec["ok"]):
                    visual_checks += 1
                    if visual_checks >= VISUAL_CAP:
                        visual_capped = True
                        stop = True
                    elif visual_checks >= VISUAL_WARN_AT and (visual_checks - VISUAL_WARN_AT) % 2 == 0:
                        text += (f"\n\n[提醒：本轮已经连续查看页面效果 {visual_checks} 次且没有脚本报错。"
                                 "如果页面已基本成型，请不要再继续微调细节，直接向用户交付当前版本并说明可查看的路径。]")
                calls.append(closing.Call(name, tool.kind, str(args.get("path") or args.get("command") or ""),
                                          rec["ok"], res.text == DENIED, res.partial))
                if res.term:
                    rec["term"] = res.term
                if res.subs:
                    rec["subs"] = res.subs
                if res.plan is not None:
                    plan = res.plan
                    ctl.emit({"type": "plan", "items": plan})
                add({"role": "tool", "tool_call_id": call_id, "content": text})
                if res.label and rec["ok"]:
                    label = rec["label"] = res.label
                ctl.emit({"type": "tool_end", "id": call_id, "ok": rec["ok"], "label": label,
                          "denied": res.text == DENIED, **({"term": res.term} if res.term else {}),
                          **({"proc": res.proc} if res.proc else {})})
                images += res.images
                if name == "propose_plan":
                    planned = True
                if res.ends_turn:
                    question = res.question
                    stop = True
                    status = "ask"
            if images:
                if vision:
                    for m in messages:  # 只让最新一步的图片留在请求里
                        if m.get("role") == "user" and isinstance(m.get("content"), list):
                            m["content"] = m.pop("vela_plain", IMAGE_NOTE)  # 用户贴图的那句：话留着，图拿掉
                    parts = [{"type": "text", "text": "以下是刚才读到的图片，不是用户新发的消息。看完继续你正在做的事。"}]
                    parts += [{"type": "image_url", "image_url": {"url": _data_url(b)}} for b in images[:6]]
                    add({"role": "user", "content": parts}, {"role": "user", "content": IMAGE_NOTE})
                else:
                    add({"role": "user", "content": "[当前模型看不了图片。不要凭文件名猜图片内容，如实告诉用户。]"})
            if visual_capped:
                await finish_capped("done", WRAP_UP_VISUAL_CAP)
                break
            if stop:
                break
            wrote = any(write_refunds.get(p, 0) < WRITE_REFUND_PER_FILE for p in wrote_files)
            if wrote:
                for p in wrote_files:
                    if write_refunds.get(p, 0) < WRITE_REFUND_PER_FILE:
                        write_refunds[p] = write_refunds.get(p, 0) + 1
            if wrote or novel:
                # 干活的步不计数：改了文件（每个文件最多退 WRITE_REFUND_PER_FILE 次），或者每个结果都是新的（逐个查单号、翻页、读没读过的文件）。
                # 评测 C6：查询页只能按单号查，挨个查 24 张单子正当地用掉五十多步，在 60 步上被截断、「继续」后又从头查。
                # 空转（同样的调用拿到同样的结果、反复翻修同一文件）照样计数，绝对上限仍是 HARD_STEPS_FACTOR 倍
                used -= 1
        else:
            await finish_capped("step_cap", WRAP_UP_STEP_CAP, STEP_CAP_NOTE)
    except ModelUnavailable as e:
        status, error = "error", str(e)
    except asyncio.CancelledError:
        status = "cancelled"
        raise
    except Exception as e:  # noqa: BLE001
        status, error = "error", f"出了点问题：{type(e).__name__}: {e}"
    finally:
        _seal(new)
        _trim_for_history(new)
        if status in ("cancelled", "error") and not any(m.get("role") == "assistant" and m.get("content") for m in new[1:]):
            new.append({"role": "assistant", "content": "（本轮中断，未产出回复" + (f"：{error}" if error else "") + "）"})
        await asyncio.to_thread(changes.finalize)
        # 挪过的文件：只给新位置一张卡片（写「挪自…」），原位置那条只留着给撤销用
        moved_from = set(ctx.moves.values())
        files = [{"path": c.path, "name": Path(c.path).name,
                  "meta": _move_meta(Path(ctx.moves[c.path]), Path(c.path)) if c.path in ctx.moves
                  else _file_meta(Path(c.path), c.created)}
                 for c in changes.items.values() if c.path not in moved_from or Path(c.path).exists()]
        elapsed = time.time() - t0
        if explorer is not None:
            usage.add(explorer.usage)  # 子会话的用量算进这一轮
        if digester is not None:
            usage.add(digester.usage)
        display = {"text": final_text, "steps": steps, "files": files, "question": question, "error": error,
                   "plan": plan, "sources": ctx.sources.shown(final_text),
                   "denied": {k: denied.get(k) for k in ("title", "deny_pill", "deny_text")} if denied else None,
                   "elapsed": round(elapsed, 1), "summary": _summary(steps, files, elapsed),
                   "undoable": changes.undoable and bool(files),
                   "usage": {"prompt": usage.prompt, "completion": usage.completion, "cached": usage.cached}}
        store.finish_turn(turn_id, display=display, changes=changes.to_json(), status=status)
        upd: dict = {"history": history + new, "scope": scope.to_json(), "auto_allow": PERMS.index(ctl.perm)}
        reading = ctx.reading.to_json()
        if fitter.calibrated or reading or (sess.get("meta") or {}).get("reading") or ctx.sources.read_now:
            # 估算系数存进对话，下一轮第一步就按它算（重新读：这一轮里可能刚存过摘要）；长文档读到哪了也存
            meta = dict((store.get_session(session_id) or {}).get("meta") or {})
            if fitter.calibrated:
                meta["ctx_scale"] = round(fitter.calibrated, 3)
            meta["reading"] = reading
            if ctx.sources.items:  # 读过的网页和编号：下一轮接着编、还能标以前读的那几页
                meta["sources"] = ctx.sources.to_json()
            upd["meta"] = meta
        if not sess.get("title"):
            upd["title"] = _title(user_text)
        store.update_session(session_id, **upd)
        ctl.emit({"type": "done", "status": status, "display": display})


HISTORY_TOOL_CAP = 6000
HISTORY_WEB_SEARCH_CAP = 800
HISTORY_WEB_READ_CAP = 2000
HISTORY_ARIA_CAP = 400
_ARIA_MARKERS = ("这一页取不出成段的正文", "没能把「")
SUMMARY_TIMEOUT = 180


def _anchor(m: dict) -> str:
    """摘要接在哪条消息前面：认这条消息本身。「从这里重来」截掉历史后对不上，摘要就作废。"""
    return m.get("vela_turn") or hashlib.sha1(json.dumps(m.get("content"), ensure_ascii=False).encode()).hexdigest()[:16]


def _stored_summary(sess: dict, history: list[dict]) -> tuple[str, int]:
    s = (sess.get("meta") or {}).get("ctx_summary") or {}
    upto = s.get("upto")
    if isinstance(upto, int) and 0 < upto < len(history) and s.get("text") and _anchor(history[upto]) == s.get("anchor"):
        return s["text"], upto
    return "", 0


async def _summarize(llm: LLM, old: str, msgs: list[dict], window: int, cancel: asyncio.Event | None = None,
                     *, mode: str = "chat") -> str:
    out = ""
    try:
        async for kind, val in _iter_cancelable(llm.stream(context.summary_request(old, msgs, _user_said, window, mode=mode), None), cancel):
            if kind == "text":
                out += val
    except _StreamCancelled:
        return ""
    return out.strip()[: context.SUMMARY_MAX]


DIGEST_TIMEOUT = 180


async def _digest(llm: LLM, messages: list[dict], idx: list[int], task: str, ctl: TurnControl,
                  steps: list[dict], step: int) -> None:
    """要缩的旧材料先写成要点（context.digest_request）；失败就什么都不动，交给后面的截短。"""
    rec = {"id": f"digest-{step}", "kind": "memory", "label": "正在整理读过的材料…", "ok": True}
    ctl.emit({"type": "tool_start", "id": rec["id"], "label": rec["label"], "kind": "memory"})
    try:
        async def run() -> str:
            out = ""
            async for kind, val in _iter_cancelable(llm.stream(context.digest_request(messages, idx, task), None), ctl.cancel):
                if kind == "text":
                    out += val
            return out
        n = context.apply_digest(messages, idx, await asyncio.wait_for(run(), DIGEST_TIMEOUT))
        if not n:
            raise ValueError("没写出可用的要点")
        rec["label"] = f"把较早读到的 {n} 份材料整理成了要点"
    except _StreamCancelled:
        return
    except asyncio.CancelledError:
        raise
    except Exception as e:  # noqa: BLE001 —— 整理不成就照旧截短
        rec.update(label="读过的材料没整理成，只把较早的截短了", ok=False, text=f"{type(e).__name__}: {e}"[:300])
    ctl.emit({"type": "tool_end", "id": rec["id"], "ok": rec["ok"], "label": rec["label"]})
    steps.append(rec)


async def _history_for_turn(*, llm: LLM, store: Store, session_id: str, sess: dict, history: list[dict], system: str,
                            sent_msg: dict, schemas: list[dict], window: int, ctl: TurnControl,
                            steps: list[dict]) -> tuple[str, list[dict]]:
    """这一轮带哪些历史：返回（系统提示，可能接上摘要；要发的历史原文）。

    以前只按条数开窗，窗口外的历史悄悄丢掉；长对话靠截短硬塞。现在越线时把较早的轮次让模型写成交接摘要，
    存进对话，之后接着用。写摘要失败就照旧（按条数开窗 + 每步发之前截短），这一轮不受影响。"""
    old, base = _stored_summary(sess, history)

    def with_summary(text: str) -> str:
        return system + (f"\n\n{context.SUMMARY_HEADER}\n{text}" if text else "")

    start = max(_window_start(history), base)
    if ctl.cancel.is_set():
        return with_summary(old), _trimmed_history(history[start:])
    past_view = _trimmed_history(history[start:])
    est = context.Budget(window, schemas, scale=(sess.get("meta") or {}).get("ctx_scale", 1.0)).est([{"role": "system", "content": with_summary(old)}, *past_view, sent_msg])
    if est <= window * context.SUMMARY_AT and start <= base:
        return with_summary(old), past_view
    upto = context.keep_from(history, start, window * context.KEEP_RAW)
    if upto <= base:  # 只剩最近一轮，没有更早的可整理：交给每步发之前的截短
        return with_summary(old), past_view
    n_turns = len([i for i in context.turn_starts(history) if base <= i < upto])
    rec = {"id": "ctx-summary", "kind": "memory", "label": "正在整理较早的对话…", "ok": True}
    ctl.emit({"type": "tool_start", "id": rec["id"], "label": rec["label"], "kind": "memory"})
    try:
        text = await asyncio.wait_for(
            _summarize(llm, old, history[base:upto], window, ctl.cancel, mode=sess.get("mode") or "chat"),
            SUMMARY_TIMEOUT,
        )
        if ctl.cancel.is_set():
            return with_summary(old), past_view
        if not text:
            raise ValueError("模型没写出摘要")
    except asyncio.CancelledError:
        raise
    except Exception as e:  # noqa: BLE001 —— 摘要是锦上添花，失败了照旧发
        rec.update(label="较早的对话没整理成，只把内容截短了", ok=False, text=f"{type(e).__name__}: {e}"[:300])
        ctl.emit({"type": "tool_end", "id": rec["id"], "ok": False, "label": rec["label"]})
        steps.append(rec)
        return with_summary(old), past_view
    meta = {**((store.get_session(session_id) or {}).get("meta") or {}),
            "ctx_summary": {"text": text, "upto": upto, "anchor": _anchor(history[upto])}}
    store.update_session(session_id, meta=meta)
    rec.update(label=f"把较早的 {n_turns} 轮对话整理成了摘要" if n_turns else "把较早的对话整理成了摘要", text=text)
    ctl.emit({"type": "tool_end", "id": rec["id"], "ok": True, "label": rec["label"]})
    steps.append(rec)
    return with_summary(text), _trimmed_history(history[upto:])


def _at(messages: list[dict], msg: dict) -> int:
    return next(i for i, m in enumerate(messages) if m is msg)


def _append_request_note(messages: list[dict], note: str) -> None:
    """只进请求、不落盘的提醒。末尾已经是临时 user 消息（贴图占位等）时并进去，避免连续两条 user；不动带 vela_turn 的本轮锚点。"""
    if messages and messages[-1].get("role") == "user" and not messages[-1].get("vela_turn"):
        c = messages[-1].get("content")
        if isinstance(c, list):
            messages[-1] = {**messages[-1], "content": [*c, {"type": "text", "text": "\n\n" + note}]}
        else:
            messages[-1] = {**messages[-1], "content": f"{c}\n\n{note}"}
    else:
        messages.append({"role": "user", "content": note})


def _strip_dsml(text: str) -> str:
    return _DSML_BLOCK.sub("", text or "").strip()


def _call_stream(llm, messages: list[dict], schemas, tool_choice: str | None):
    if tool_choice is None:
        return llm.stream(messages, schemas)
    try:
        return llm.stream(messages, schemas, tool_choice=tool_choice)
    except TypeError:
        # 仅接收 (messages, tools) 的测试桩：退回 tools=None
        return llm.stream(messages, None)


async def _wrap_up(llm: LLM, messages: list[dict], schemas: list[dict], fitter: context.Budget, anchor: dict,
                   ctl: TurnControl, prompt: str, usage: Usage) -> str:
    """达到上限前做最后一步收尾总结，把已有成果和路径交代给用户。
    历史里已有 tool_calls 时必须继续带上 tools 并传 tool_choice='none'：省略 tools 会让 DeepSeek 关掉工具解析器，
    模型试图调工具时把原始 <｜｜DSML｜｜ ...> 标记直接吐进正文。结果缓冲清洗后再发给界面。"""
    if ctl.cancel.is_set():
        return ""
    wrap_msgs = list(messages)
    _append_request_note(wrap_msgs, prompt)
    try:
        n = context.shrink_old_calls(wrap_msgs, fitter) + fitter.fit(wrap_msgs, _at(wrap_msgs, anchor))
        if n:
            ctl.emit({"type": "compacted", "n": n})
        res = None
        for tc_opt in ("none", None):
            try:
                async for kind, val in _stream_fitting(llm, wrap_msgs, schemas, fitter, anchor, ctl, tool_choice=tc_opt):
                    if ctl.cancel.is_set():
                        return ""
                    if kind == "done":
                        res = val
                break
            except ModelUnavailable:
                if tc_opt is None:
                    raise
        if res is not None:
            usage.add(res.usage)
            return _strip_dsml(res.content or "")
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 — 收尾总结失败不影响返回已做的改动
        return ""
    return ""


async def _stream_fitting(llm, messages: list[dict], schemas, fitter: context.Budget, anchor: dict, ctl: TurnControl,
                          *, tool_choice: str | None = None):
    """估算没拦住、接口仍报超上下文（分词比估的密 / 网关窗口比配置小）：校准系数、压一遍再发一次。
    超上下文在建请求时就报，还没吐过任何片段，重发是安全的。压不动了就照常报错。"""
    fitter.sent(messages)
    try:
        async for item in _iter_cancelable(_call_stream(llm, messages, schemas, tool_choice), ctl.cancel):
            yield item
        return
    except _StreamCancelled:
        return
    except ContextOverflow:
        fitter.overflowed()
        n = fitter.fit(messages, _at(messages, anchor), force=True)  # 系数已按「上次至少满窗」校准
        if not n:
            raise
        ctl.emit({"type": "compacted", "n": n})
    fitter.sent(messages)
    try:
        async for item in _iter_cancelable(_call_stream(llm, messages, schemas, tool_choice), ctl.cancel):
            yield item
    except _StreamCancelled:
        return


def _trim_for_history(msgs: list[dict]) -> None:
    """落盘 / 重放旧轮次前清理冗余，保持幂等且不改消息条数（保前缀缓存）：
    1. 旧 user 消息去掉重复的动态上下文前缀（最新一轮的 sent_msg 会带上最新完整版）；
    2. web_search 摘要列表和退回页面结构（无障碍树）的网页结果跨轮后价值低、噪声极大，缩到短占位；
    3. 正常抽到正文的 web_read 留前 1500 + 后 300 字（支撑下一轮追问复用）；其余工具照旧按 HISTORY_TOOL_CAP 截短。
    """
    names: dict[str, str] = {}
    for m in msgs:
        for tc in m.get("tool_calls") or []:
            f = tc.get("function") or {}
            if tc.get("id"):
                names[tc["id"]] = f.get("name") or ""
    for i, m in enumerate(msgs):
        role = m.get("role")
        c = m.get("content")
        if not isinstance(c, str):
            continue
        if role == "user" and prompts.USER_HEADER in c:
            tail = c.rsplit(prompts.USER_HEADER, 1)[-1].lstrip("\n")
            if tail:
                msgs[i] = {**m, "content": tail}
            continue
        if role != "tool":
            continue
        name = names.get(m.get("tool_call_id") or "", "")
        is_aria = any(k in c[:160] for k in _ARIA_MARKERS)
        if name == "web_search" or is_aria:
            cap = HISTORY_ARIA_CAP if is_aria else HISTORY_WEB_SEARCH_CAP
            if len(c) > cap and "较早网页结果已省略" not in c[-80:]:
                msgs[i] = {**m, "content": c[: cap - 40].rstrip() + f"\n…[较早网页结果已省略，原文 {len(c)} 字]"}
        elif name == "web_read":
            if len(c) > HISTORY_WEB_READ_CAP and "存档时截短" not in c:
                msgs[i] = {**m, "content": c[: HISTORY_WEB_READ_CAP - 500] + "\n…[存档时截短，原文 " + str(len(c)) + " 字]…\n" + c[-300:]}
        elif len(c) > HISTORY_TOOL_CAP:
            msgs[i] = {**m, "content": c[: HISTORY_TOOL_CAP - 1500] + "\n…[存档时截短，原文 " + str(len(c)) + " 字]…\n" + c[-1200:]}


def _trimmed_history(msgs: list[dict]) -> list[dict]:
    out = list(msgs)
    _trim_for_history(out)
    return out


def _seal(msgs: list[dict]) -> None:
    """每个 tool_call 都要有 tool 回应：半路停下的轮次补上占位。"""
    answered = {m.get("tool_call_id") for m in msgs if m.get("role") == "tool"}
    out: list[dict] = []
    for m in msgs:
        out.append(m)
        for tc in m.get("tool_calls") or []:
            if tc["id"] not in answered:
                out.append({"role": "tool", "tool_call_id": tc["id"], "content": NOT_RUN})
                answered.add(tc["id"])
    msgs[:] = out


def _title(text: str) -> str:
    t = " ".join(text.split())
    return t[:24] + ("…" if len(t) > 24 else "")


_TITLE_PROMPT = (
    "给下面这段对话起一个标题，让人在列表里一眼看出这次要做什么：中文，不超过 14 个字，"
    "写清动作和对象（文件名、主题、系统名），不要「帮我」「请」「一下」这类词，不要引号和句末标点。只输出标题。")


async def summarize_title(llm: LLM, text: str, attached: str = "") -> str:
    """按第一句话概括对话标题；写不出来返回空串（调用方保留截断的原话）。"""
    body = f"{_TITLE_PROMPT}\n\n用户的话：{text[:2000]}" + (f"\n附带：{attached}" if attached else "")
    out = ""
    async for kind, val in llm.stream([{"role": "user", "content": body}], None):
        if kind == "text":
            out += val
    line = next((x.strip() for x in out.splitlines() if x.strip()), "")
    line = re.sub(r"^标题[:：]\s*", "", line).strip("「」『』\"'`*#。．.!！ ")
    return line[:20]


def _tool_log(msg: str) -> None:
    print(f"[vela_tool {time.strftime('%H:%M:%S')}] {msg}", file=sys.stderr, flush=True)


def _tool_result_from_task(task: asyncio.Task) -> ToolResult:
    try:
        return task.result()
    except OutOfScope as e:
        return ToolResult(f"错误：{e}")
    except FileNotFoundError as e:
        return ToolResult(f"错误：找不到文件 {e.filename or e}")
    except Exception as e:  # noqa: BLE001 — 工具出错回给模型，不中断这一轮
        return ToolResult(f"错误：{type(e).__name__}: {e}")


async def _run_tool(tool: Tool, args: dict, ctx: ToolContext, ctl: TurnControl, label: str) -> tuple[ToolResult, bool]:
    """在线程中执行同步工具，同时监听用户停止、记录慢工具并在读工具卡死时兜底超时。

    返回 (ToolResult, detached_by_cancel)。detached_by_cancel=True 表示用户点了停止且工作线程未在宽限内返回，
    主循环应立刻收尾，避免整轮被阻塞的同步库（如解析畸形 Excel）锁死。
    """
    t0 = time.monotonic()
    name = tool.name
    short = (label or name)[:60]
    timeout = READ_TOOL_TIMEOUT if name in _BOUNDED_READ_TOOLS else None
    task = asyncio.create_task(asyncio.to_thread(tool.run, args, ctx))
    stop = asyncio.create_task(ctl.cancel.wait())
    slow_logged = False
    try:
        while True:
            elapsed = time.monotonic() - t0
            rem = None if timeout is None else max(0.0, timeout - elapsed)
            if not slow_logged:
                wait_s = TOOL_SLOW_LOG_S - elapsed
                if rem is not None:
                    wait_s = min(wait_s, rem)
                wait_s = max(0.0, wait_s)
            else:
                wait_s = rem
            done, _ = await asyncio.wait({task, stop}, timeout=wait_s, return_when=asyncio.FIRST_COMPLETED)
            if task in done:
                res = _tool_result_from_task(task)
                dt_s = time.monotonic() - t0
                if slow_logged or dt_s >= TOOL_SLOW_LOG_S:
                    _tool_log(f"完成 {name}（{short}）耗时={dt_s:.1f}s ok={not res.failed}")
                return res, False
            if stop in done:
                grace = 2.5 if name in _COOPERATIVE_TOOLS else 0.25
                done2, _ = await asyncio.wait({task}, timeout=grace)
                if task in done2:
                    res = _tool_result_from_task(task)
                    _tool_log(f"用户停止后收尾完成 {name}（{short}）耗时={time.monotonic() - t0:.1f}s")
                    return res, False
                task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
                _tool_log(f"用户停止，已脱离等待 {name}（{short}）耗时={time.monotonic() - t0:.1f}s")
                return ToolResult("错误：用户停下了这一轮，操作已中止"), True
            # 未完成也未取消：要么刚过慢日志阈值，要么到达超时上限
            elapsed = time.monotonic() - t0
            if timeout is not None and elapsed >= timeout:
                task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
                _tool_log(f"超时（>{timeout:.0f}s），已中止 {name}（{short}）")
                return ToolResult(f"错误：读取或搜索耗时超过 {int(timeout)} 秒，文件可能过大或格式异常，已中止。"), False
            if not slow_logged:
                slow_logged = True
                _tool_log(f"仍在运行 {name}（{short}）已耗时={elapsed:.1f}s")
    finally:
        if not stop.done():
            stop.cancel()
            try:
                await stop
            except asyncio.CancelledError:
                pass


async def _until(cond, every: float = 0.5) -> None:
    while not cond():
        await asyncio.sleep(every)


async def _gate(tool: Tool, args: dict, ctx: ToolContext, ctl: TurnControl, call_id: str) -> ToolResult | None:
    """有副作用的操作先过这里。返回 None = 放行；返回结果 = 不执行，直接把这个结果交给模型。

    看对话的确认方式（store.PERMS）：手动都问；自动只问卡片带 always 的（撤不回的删除、推送、网页上的提交 / 发送…）；
    跳过权限确认什么都不问——用户在选择器里明确启用过（启用时有二次确认），这是他的选择。
    """
    if tool.kind == "exec" and ctx.scope.work_dir() is None:
        return ToolResult("错误：还没有打开文件夹。")
    if tool.precheck:
        try:
            problem = tool.precheck(args, ctx)
        except Exception as e:  # noqa: BLE001 — 参数形状不对之类，交回模型
            problem = f"{type(e).__name__}: {e}"
        if problem:
            return ToolResult(f"错误：{problem}")
    if tool.kind == "write":
        try:
            if "path" in args:
                ctx.scope.writable(str(args["path"]))
            elif ctx.scope.work_dir() is None and tool.name not in ("run_python", "install_python_packages"):
                # run_python 没给文件时在临时目录里跑（算数、整理网页上抄下来的数），不能在这里拦掉：
                # 10-31 本机会话里它连拦 3 次，模型照样回了一句「算好了」，数是凭空写的
                return ToolResult("错误：用户这次没有给你文件或文件夹。")
        except OutOfScope as e:
            return ToolResult(f"错误：{e}")
        if "path" in args and ctx.scope.owned(str(args["path"])):
            return None  # 自己的目录：不是用户的文件，不问
    card = tool.confirm(args, ctx)
    if tool.kind == "write" and card is None and tool.name != "install_python_packages":  # 装过了：什么都不下载，不用问
        card = {"title": "要改动文件，可以吗？", "body": ""}
    if card is None:
        return None
    # 交给用户去做的（登录、人机验证）不是权限问题，跳过确认也得弹：不弹的话浏览器根本没交出去，
    # 工具直接回「用户登录好了」，模型以为过了
    if tool.handoff is None and (ctl.perm == "bypass" or (ctl.perm == "auto" and not card.get("always"))):
        ctx.confirmed = True
        ctl.last_decision = {"title": card.get("title", ""), "auto": True, "perm": ctl.perm}
        return None
    ho = tool.handoff
    if ho is not None:
        try:
            await asyncio.to_thread(ho.start, args, ctx)
        except Exception as e:  # noqa: BLE001
            return ToolResult(f"错误：{e}")
    ctl.last_card = card
    fut: asyncio.Future = asyncio.get_running_loop().create_future()
    ctl.confirms[call_id] = fut
    ctl.emit({"type": "confirm", "id": call_id, **card})
    waits = {fut, asyncio.create_task(ctl.cancel.wait())}
    if ho is not None:  # 用户直接关了交出去的窗口 = 做完了
        waits.add(asyncio.create_task(_until(lambda: not ho.is_open(ctx))))
    try:
        done, _ = await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for w in waits:
            if w is not fut:
                w.cancel()
        ctl.confirms.pop(call_id, None)
        if ho is not None:
            await asyncio.to_thread(ho.end, ctx)
    allowed = bool(fut.done() and fut.result()) or (
        ho is not None and not fut.done() and not ctl.cancel.is_set())
    ctl.last_decision = {"title": card.get("title", ""), "allow": allowed}
    ctl.emit({"type": "confirm_result", "id": call_id, "allow": allowed})
    ctx.confirmed = allowed
    return None if allowed else ToolResult(DENIED)
