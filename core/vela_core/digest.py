"""分段摘记：一份装不进上下文的文档，程序切成段、每段交给一次单独的模型调用对着原文摘要点，再按顺序合起来。

为什么不让模型自己一段段读：128K 的模型读 30 万字的文档要续读二十多次，读到后面前面的早被压缩掉了，
而且它得自己记读到哪——27B 记不住，会拿读过的那一部分当全文答。这里切段、并发、记账、失败重试都是程序做，
模型只做两件它做得好的事：对着眼前这一段摘要点；拿着全部摘记回答用户。

- 切段：按窗口比例定每段多大，尽量断在章节 / 页的开头（longdoc 认出来的目录和页）。
- 每段一次调用，不带工具：只摘和 goal 有关的，带页码 / 段落号 / 条款号，关键原话和数字照抄。
- 摘记按段存进缓存（文档没变、goal 一样就复用），中途停了下次接着摘没摘完的段。
- 合并后超过一次工具结果的上限：再让模型按组压一遍（压好的也进缓存）。不另存「完整摘记」文件给模型读：
  32K 压测里一告诉它完整的在哪，它就一段段去读那份文件，读到步数用完也没回答。哪里不够细，让它读原文那一段。
- 交回的结果写清覆盖情况：切了几段、哪些段没摘成、哪些页是扫描件。摘记过的范围记进阅读账本（标明是要点不是原文）。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import threading
import time
from pathlib import Path
from typing import Callable

from . import longdoc
from .llm import LLM, Usage
from .tools import Tool, ToolContext, ToolResult, _fn, _name, open_doc

MAX_SEGMENTS = 60  # 一次最多切这么多段（一段一次模型调用）；再长就让模型给范围分几次
SEG_TIMEOUT = 240
NOTE_MIN, NOTE_MAX = 250, 1500  # 每段摘记的字数上限在这之间，按段数分摊
HEAD_ROOM = 900  # 结果开头的说明、覆盖情况占的字数

SEG_SYSTEM = (
    "你在帮一个助手读一份很长的文档。文档被切成了很多段，每段交给一个人摘记，你负责其中一段；"
    "助手之后看不到原文，只看得到各段的摘记，并靠它们完成用户的事。所以：\n"
    "- 只摘和「用户要做的事」有关的内容；每一条都带位置（页码、¶段落号、条款号，原文里有什么就写什么）\n"
    "- 关键的原话、数字、金额、日期、名称、期限照抄，不要改写、不要换算\n"
    "- 和用户的事无关的部分，用一句话说明这一段讲了什么即可\n"
    "- 整段都和用户的事无关：只写「本段无相关内容：」加一句这段讲的是什么\n"
    "- 只写这一段原文里有的，不要推测别的段有什么，不要评价，不要寒暄\n"
    "- 标着「扫描件」的页没有文字，照实写「第 N 页是扫描件，没有文字」")
REDUCE_SYSTEM = (
    "下面是一份长文档里连续几段的摘记（各由一个人对着原文摘的）。把它们压缩成一份更短的，给一个之后看不到原文的助手用：\n"
    "- 和「用户要做的事」有关的条目尽量都留，位置（页码、段落号、条款号）和原话、数字照抄\n"
    "- 无关的、重复的合并成一句\n"
    "- 保持原来的先后顺序，不要加原摘记里没有的内容")


def seg_chars(window: int) -> int:
    """一段给多少字：窗口的两成左右（按中文 0.6 token / 字留足余量），夹在 6000~40000。"""
    return min(40_000, max(6_000, int(window * 0.25)))


def split(doc: "longdoc.Doc", s: int, e: int, size: int) -> list[tuple[int, int]]:
    """把第 s–e 行切成若干段（行号，含两头），每段不超过 size 字，尽量断在章节 / 页的开头。"""
    bounds = sorted({ln for ln, _, _ in doc.outline} | set(doc.pages))
    out: list[tuple[int, int]] = []
    a = s
    while a <= e:
        n, b = 0, a
        while b <= e and (n + len(doc.lines[b - 1]) + 1 <= size or b == a):
            n += len(doc.lines[b - 1]) + 1
            b += 1
        if b <= e:  # 没到头：往回找最近的一个章节 / 页开头，但不退过这一段的六成
            lo = a + int((b - a) * 0.6)
            cut = max((x for x in bounds if lo < x <= b), default=b)
            b = cut
        out.append((a, b - 1))
        a = b
    return out


def _chapter(doc: "longdoc.Doc", line: int) -> str:
    title = ""
    for ln, lv, t in doc.outline:
        if ln > line:
            break
        if lv == 1 or not title:
            title = t
    return title


class Digester:
    """一轮里共用：并发上限、用量合计。工具在线程里跑，模型调用交回主事件循环（和 subagent.Explorer 一样）。"""

    def __init__(self, *, llm: LLM, window: int, emit: Callable[[dict], None], should_stop: Callable[[], bool],
                 max_parallel: int = 4) -> None:
        self.llm = llm
        self.window = window
        self.emit = emit
        self.should_stop = should_stop
        self.sem = asyncio.Semaphore(max(1, min(int(max_parallel or 4), 8)))
        self.loop = asyncio.get_running_loop()
        self.usage = Usage()
        self._io = threading.Lock()

    # ---- 模型调用 ----
    async def _ask(self, system: str, user: str) -> str:
        async def run() -> str:
            text = ""
            async for kind, val in self.llm.stream([{"role": "system", "content": system}, {"role": "user", "content": user}], None):
                if self.should_stop():
                    return ""
                if kind == "done":
                    self.usage.add(val.usage)
                    text = val.content or ""
            return text.strip()

        return await asyncio.wait_for(run(), SEG_TIMEOUT)

    async def _segment(self, doc: "longdoc.Doc", goal: str, seg: tuple[int, int], k: int, total: int, limit: int) -> str:
        s, e = seg
        chapter = _chapter(doc, s)
        body = "\n".join(doc.lines[s - 1:e])
        user = (f"用户要做的事：\n{goal}\n\n文档：{doc.name}。这是第 {k} / {total} 段，{doc.span(s, e)}"
                + (f"，开头在「{chapter}」里" if chapter else "") + f"。\n摘记不超过 {limit} 字。\n\n=== 这一段的原文 ===\n{body}")
        async with self.sem:
            for attempt in range(2):  # 没写出来 / 出错再试一次
                if self.should_stop():
                    return ""
                try:
                    text = await self._ask(SEG_SYSTEM, user)
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 — 一段失败不拖垮整份
                    text = ""
                if text:
                    return text[: limit * 2]
        return ""

    async def _reduce(self, goal: str, parts: list[tuple[str, str]], budget: int) -> list[tuple[str, str]]:
        """摘记合起来超过 budget 字：相邻的几段并成一组，让模型各压一遍。压不动的组照旧硬截。"""
        group_cap = seg_chars(self.window)
        groups: list[list[tuple[str, str]]] = [[]]
        for p in parts:
            if groups[-1] and sum(len(t) for _, t in groups[-1]) + len(p[1]) > group_cap:
                groups.append([])
            groups[-1].append(p)
        total = sum(len(t) for _, t in parts)

        async def one(g: list[tuple[str, str]]) -> tuple[str, str]:
            size = sum(len(t) for _, t in g)
            limit = max(NOTE_MIN, int(budget * size / max(total, 1)) - 40)
            head = g[0][0] if len(g) == 1 else f"{g[0][0]} 到 {g[-1][0]}"
            raw = "\n\n".join(f"### {h}\n{t}" for h, t in g)
            if size <= limit:
                return head, "\n".join(t for _, t in g)
            text = ""
            async with self.sem:
                try:
                    text = await self._ask(REDUCE_SYSTEM, f"用户要做的事：\n{goal}\n\n压缩到 {limit} 字以内。\n\n{raw}")
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001
                    text = ""
            text = text or "\n".join(t for _, t in g)
            return head, text if len(text) <= limit else text[:limit] + "…[这部分摘记太长截短了]"

        return list(await asyncio.gather(*(one(g) for g in groups)))

    # ---- 一份文档 ----
    def run_sync(self, doc: "longdoc.Doc", path: Path, goal: str, s: int, e: int, ctx: ToolContext) -> ToolResult:
        fut = asyncio.run_coroutine_threadsafe(self.run(doc, path, goal, s, e, ctx), self.loop)
        return fut.result()

    async def run(self, doc: "longdoc.Doc", path: Path, goal: str, s: int, e: int, ctx: ToolContext) -> ToolResult:
        size = seg_chars(self.window)
        segs = split(doc, s, e, size)
        if len(segs) > MAX_SEGMENTS:
            per = doc.span(segs[0][0], segs[MAX_SEGMENTS - 1][1])
            return ToolResult(f"错误：{doc.name} 这个范围要切成 {len(segs)} 段，一次最多 {MAX_SEGMENTS} 段。"
                              f"分几次来：先用 pages / start_line、end_line 指定一部分（比如{per}），做完再做下一部分。")
        t0 = time.time()
        total = len(segs)
        budget = max(2000, ctx.read_cap - HEAD_ROOM)
        limit = min(NOTE_MAX, max(NOTE_MIN, budget // total))
        cache = _Cache(ctx.cache_dir, doc, goal, size, self._io)
        notes: dict[tuple[int, int], str] = {seg: cache.get(seg) for seg in segs}
        reused = sum(1 for v in notes.values() if v)
        done = reused
        call_id = ctx.call_id

        def progress(final: bool = False, status: str = "") -> list[dict]:
            subs = [{"title": f"分段摘记 {doc.name}", "done": final, "ok": True,
                     "line": f"{done} / {total} 段" + (f" · {time.time() - t0:.0f} 秒" if final else "")}]
            if call_id:
                self.emit({"type": "tool_progress", "id": call_id, "subs": subs,
                           **({} if final else {"status": status or f"正在分段读 {doc.name}：{done} / {total} 段"})})
            return subs

        async def one(k: int, seg: tuple[int, int]) -> None:
            nonlocal done
            text = await self._segment(doc, goal, seg, k, total, limit)
            if text:
                notes[seg] = text
                cache.put(seg, text)
            done += 1
            progress()

        progress()
        await asyncio.gather(*(one(k, seg) for k, seg in enumerate(segs, 1) if not notes[seg]))
        if self.should_stop():
            return ToolResult(f"错误：用户点了停止，{doc.name} 摘了 {sum(1 for v in notes.values() if v)} / {total} 段（已经摘好的存下了，下次接着摘）。")
        ok = [seg for seg in segs if notes[seg]]
        failed = [seg for seg in segs if not notes[seg]]
        if not ok:
            return ToolResult(f"错误：{doc.name} 一段都没摘成（模型没有返回内容）。改用 read_file 按页 / 按行自己读。")
        parts = [(doc.span(a, b), notes[(a, b)]) for a, b in ok]
        body = "\n\n".join(f"### {h}\n{t}" for h, t in parts)
        reduced = len(body) > budget
        if reduced:
            rkey = f"reduced-{budget}-" + hashlib.sha1("|".join(f"{a}-{b}" for a, b in ok).encode()).hexdigest()[:8]
            body = cache.get(rkey)
            if not body:
                progress(status=f"正在合并 {doc.name} 的摘记")
                parts = await self._reduce(goal, parts, budget - 20 * len(parts))
                body = "\n\n".join(f"### {h}\n{t}" for h, t in parts)
                if not self.should_stop():
                    cache.put(rkey, body)
        if len(body) > budget:
            body = body[:budget] + "\n…[摘记太长截短了]"
        for a, b in ok:
            ctx.reading.mark(str(path), doc, a, b, digest=True, goal=goal)
        cover = f"切成 {total} 段，" + ("全部摘完" if not failed else f"摘成 {len(ok)} 段")
        if failed:
            cover += f"；没摘成的：{'、'.join(doc.span(a, b) for a, b in failed[:8])}（这些自己用 read_file 读，没读之前不要对它们下结论）"
        scanned = [p for p in doc.scanned if doc.pages and s <= doc.pages[p - 1] <= e]
        if scanned:
            cover += f"；第 {longdoc._ranges(scanned)} 页是扫描件，没有文字，摘记里没有这些页的内容"
        whole = s <= 1 and e >= len(doc.lines)
        head = (f"[{doc.name}{'全文' if whole else doc.span(s, e)}的分段摘记：程序{cover}。"
                "下面是各段对着原文摘的要点，按原文顺序排，不是原文：要引用原话、核对数字，按摘记里的位置用 read_file 只读那一段。"
                + ("摘记多，为了装得下又合并压缩过一遍。" if reduced else "")
                + "回答就用下面这份；哪一处不够细，读原文那一段，或者只对那一部分再调一次 digest_document（给 pages / start_line、end_line）。]")
        res = ToolResult(head + "\n\n" + body)
        res.subs = progress(final=True)
        if failed:
            res.partial = True
        return res


class _Cache:
    """按段存摘记：<缓存目录>/digests/<文档签名>-<goal 和段大小的哈希>.json。"""

    def __init__(self, cache_dir: Path | None, doc: "longdoc.Doc", goal: str, size: int, lock: threading.Lock) -> None:
        self.lock = lock
        self.data: dict[str, str] = {}
        self.path: Path | None = None
        if cache_dir is None or not doc.sig:
            return
        key = hashlib.sha1(f"{goal.strip()}|{size}".encode("utf-8", "replace")).hexdigest()[:12]
        self.path = cache_dir.parent / "digests" / f"{doc.sig}-{key}.json"
        try:
            got = json.loads(self.path.read_text(encoding="utf-8"))
            self.data = {k: v for k, v in got.items() if isinstance(v, str)}
        except (OSError, ValueError, AttributeError):
            self.data = {}

    @staticmethod
    def _k(key) -> str:
        return key if isinstance(key, str) else f"{key[0]}-{key[1]}"

    def get(self, key) -> str:
        """key：一段的（起行, 止行），或者合并压缩结果的名字。"""
        return self.data.get(self._k(key), "")

    def put(self, key, text: str) -> None:
        if self.path is None:
            return
        with self.lock:
            self.data[self._k(key)] = text
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                longdoc._prune(self.path.parent)
                tmp = self.path.with_suffix(".tmp")
                tmp.write_text(json.dumps(self.data, ensure_ascii=False), encoding="utf-8")
                tmp.replace(self.path)
            except OSError:
                pass


def digest_tool(digester_of: Callable[[], "Digester | None"]) -> Tool:
    def run(a: dict, ctx: ToolContext) -> ToolResult:
        dg = digester_of()
        if dg is None:
            return ToolResult("错误：这次不能分段摘记，用 read_file 按页 / 按行读。")
        goal = str(a.get("goal") or "").strip()
        if not goal:
            return ToolResult("错误：goal 要写清用户想从这份文档里得到什么（摘记只留和它有关的内容）。")
        p = ctx.scope.readable(a["path"])
        if not p.is_file():
            return ToolResult(f"错误：{p} 不存在或不是文件")
        if p.suffix.lower() in (".xlsx", ".xlsm", ".xls", ".csv"):
            return ToolResult("错误：表格不适合分段摘记，用 read_excel 看结构，要统计就写脚本算。")
        try:
            doc = open_doc(p, ctx)
        except longdoc.DocError as e:
            return ToolResult(f"错误：{p.name} {e}")
        if doc is None:
            raw = p.read_bytes()
            if b"\x00" in raw[:4096]:
                return ToolResult(f"错误：{p.name} 不是文本文件，读不了。")
            doc = longdoc.from_text(p.name, raw.decode("utf-8", errors="replace"))
            doc.sig = longdoc.signature(p)
        n = len(doc.lines)
        if a.get("pages") not in (None, ""):
            if not doc.pages:
                return ToolResult(f"错误：{doc.name} 没有固定的页码，范围用 start_line / end_line。")
            try:
                s, e = doc.page_lines(*longdoc.parse_pages(a["pages"], len(doc.pages)))
            except longdoc.DocError as err:
                return ToolResult(f"错误：{err}")
        else:
            s, e = max(int(a.get("start_line") or 1), 1), min(int(a.get("end_line") or n), n)
        size = sum(len(ln) + 1 for ln in doc.lines[s - 1:e])
        if size <= ctx.read_cap:
            return ToolResult(f"错误：这一段只有 {size} 字，一次就读得完，直接 read_file 读原文（比摘记准）。")
        return dg.run_sync(doc, p, goal[:2000], s, e, ctx)

    return Tool(_fn("digest_document",
                    "通读一份很长的文档（Word / PDF / PPT / 文本）：程序把它切成段，每段由一个助手对着原文摘要点，几段同时进行，"
                    "再按顺序合起来交给你，并写明覆盖了哪些页。用在要总结全文、全文核对、把所有同类内容找全的时候——"
                    "一次读不完的文档不要自己一段段 read_file 读到底。只找某一处内容用 search_files；要逐字引用的那几页再用 read_file 读原文。",
                    {"path": {"type": "string", "description": "文档的完整路径"},
                     "goal": {"type": "string", "description": "用户想从这份文档里得到什么，写具体：摘记只保留和它有关的内容。"
                                                                "如「总结每一章的主要规定」「找出所有涉及付款期限、违约金的条款，带条款号和原话」"},
                     "pages": {"type": "string", "description": "可选，只摘这些页（PDF / PPT），如 \"1-120\""},
                     "start_line": {"type": "integer"}, "end_line": {"type": "integer"}},
                    ["path", "goal"]),
                run, "read", lambda a: f"分段读了 {_name(a)}")
