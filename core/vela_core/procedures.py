"""学会的做法：同一类事做过一次，下次照着做、做完按这次的变化改。

「记住的事」只记结论（600 字、过程别记），所以做过的事怎么做的会丢：第二次统计差旅费，模型照样从头摸索——
读表、写脚本、跑错、改口径，4 到 12 步不等，偶尔还把错的数字写进表里。这里存的就是过程：
- 什么时候用（when）、步骤和用户定下的口径（steps）、能直接复用的脚本（script，可以直接取本轮最后一次跑成功的脚本，不用再抄一遍）。
- 由模型自己判断存不存、自己更新，不让用户配置（产品原则：不做 Skills 这类要人配置的东西，AI 自己存、自己用）。
- 每轮带上所有做法的标题（短），和这句话对得上的那一条带全文（步骤 + 脚本）。对不上的不带：每轮都付钱，还会把模型带偏。

相关度不用 FTS：做法顶多几十条，直接比两字一组的重合数。泛泛的两字组（「帮我」「一下」）不算，
否则「帮我写个通知」会把「帮我统计差旅费」的做法拉进来。
"""

from __future__ import annotations

from .search import grams
from .store import Store
from .tools import Tool, ToolContext, ToolResult, _fn

MAX_STEPS = 1500
MAX_SCRIPT = 12000
MAX_ENTRIES = 200
INDEX_CHARS = 800
MIN_OVERLAP = 2
_FILLER = set(grams("帮我 给我 我把 一下 这个 那个 这些 那些 一份 一个 看看 我们 你们 然后 的话 弄一 整一 怎么 什么 可以 文件 东西"))


def _keys(text: str) -> set[str]:
    return {g for g in grams(text) if len(g) >= 2 and g not in _FILLER}


def best_match(entries: list[dict], query: str) -> dict | None:
    q = _keys(query)
    best, score = None, 0
    for e in entries:
        s = len(q & _keys(f"{e['title']} {e['when_text']}"))
        if s > score or (s == score and best and e["updated_at"] > best["updated_at"]):
            best, score = e, s
    # 整句只有一个有效的两字组（「对账」「做周报」）时，重合一个就算
    return best if score and score >= min(MIN_OVERLAP, len(q)) else None


def _full(e: dict) -> str:
    out = f"### {e['title']}\n什么时候用：{e['when_text']}\n{e['steps']}"
    if e["script"]:
        out += f"\n上次用的脚本（文件名、列名按这次的文件改）：\n```python\n{e['script']}\n```"
    return out


def context(store: Store, query: str, force_id: str = "") -> tuple[str, dict | None]:
    """force_id：例行任务点名了照哪条做，不按这句话去对。"""
    entries = store.proc_list()
    if not entries:
        return "", None
    hit = next((e for e in entries if e["id"] == force_id), None) if force_id else None
    hit = hit or best_match(entries, query)
    titles, n = [], 0
    for e in sorted(entries, key=lambda e: -e["updated_at"]):
        if hit and e["id"] == hit["id"]:
            continue
        if n + len(e["title"]) > INDEX_CHARS:
            break
        titles.append(e["title"])
        n += len(e["title"]) + 1
    parts = []
    if hit:
        parts.append("[学会的做法] 这件事以前做过，照这个做法来：步骤和口径照旧，脚本拿来改改文件名就用，不要从头摸索。"
                     "用户这次说的和做法冲突时以这次为准，做完用 save_procedure 更新这条。\n" + _full(hit))
    if titles:
        parts.append(("[其他学会的做法] " if hit else "[学会的做法] ") + "、".join(titles)
                     + "。要用哪条就 search_memory 查它的标题。")
    return "\n\n".join(parts), hit


def search(store: Store, query: str) -> str:
    e = best_match(store.proc_list(), query)
    return _full(e) if e else ""


def procedure_tools(store: Store) -> list[Tool]:
    def save(a: dict, ctx: ToolContext) -> ToolResult:
        title = str(a.get("title") or "").strip()[:60]
        when = str(a.get("when") or "").strip()[:200]
        steps = str(a.get("steps") or "").strip()
        if not title or not when or not steps:
            return ToolResult("错误：title、when、steps 都要有")
        if len(steps) > MAX_STEPS:
            return ToolResult(f"错误：步骤 {len(steps)} 字，超过 {MAX_STEPS} 字。只留下次照着做要知道的：步骤、口径、坑，别写这次的具体数字")
        # 不给 script 就默认存这一轮最后一段跑成功、改了文件的脚本：模型很少主动存（实测 3 次 0 次），
        # 而下次省掉的步数几乎全在「不用再写一遍脚本、再跑错一遍」上。no_script=true 才不存。
        script = str(a.get("script") or "").strip()
        if not script and not a.get("no_script") and ctx.scripts:
            script = ctx.scripts[-1]
        if len(script) > MAX_SCRIPT:
            return ToolResult(f"错误：脚本 {len(script)} 字，超过 {MAX_SCRIPT} 字，留下核心的处理逻辑就行")
        old_title = str(a.get("replaces") or "").strip()
        old = (store.proc_find(old_title) if old_title else None) or store.proc_find(title)
        if not old and len(store.proc_list()) >= MAX_ENTRIES:
            return ToolResult(f"错误：已经存了 {MAX_ENTRIES} 条做法，先删掉过时的")
        store.proc_save(title=title, when_text=when, steps=steps, script=script, pid=old["id"] if old else None)
        return ToolResult(f"{'已更新' if old else '已存下'}做法「{title}」" + ("（带脚本）" if script else ""))

    return [Tool(_fn(
        "save_procedure",
        "把一件做完的事的做法存下来，下次同类的事照着做，越做越快。不用问用户，记完在回复里不用特意说。"
        "什么时候存：多步才做完的事（用了脚本、试了几次才对、用户纠正过口径或格式），而且这类事以后多半还会做"
        "（定期的统计、核对、汇总、整理、填报、按固定格式写的材料）。一两步的小事、只做一次的事不存。"
        "照着做法做完、这次有变化（用户改了口径、文件格式变了、发现了新的坑）就用同一个 title 更新。",
        {"title": {"type": "string", "description": "这类事叫什么，如「季度差旅费核查（超标准 / 重复报销）」"},
         "when": {"type": "string", "description": "什么样的请求该用它，写用户会怎么说，如「统计差旅费、查超标准或重复报销」"},
         "steps": {"type": "string", "description": f"{MAX_STEPS} 字以内：按顺序的步骤、用户定下的口径和格式要求"
                                                    "（如「备注写了几晚的按晚折算」「结果加在原表下方，原明细不动」）、踩过的坑。不写这次的具体数字"},
         "script": {"type": "string", "description": "可选。不填就自动存这一轮最后一次跑成功、改了文件的脚本，不用再抄一遍；那段不是主要处理逻辑时才自己填"},
         "no_script": {"type": "boolean", "description": "可选。true = 这条做法不带脚本"},
         "replaces": {"type": "string", "description": "可选。要更新的旧做法的标题（标题也要换时用）"}},
        ["title", "when", "steps"]),
        save, "memory", lambda a: f"学会了做法：{str(a.get('title') or '')[:40]}")]
