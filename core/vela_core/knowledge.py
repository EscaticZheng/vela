"""记住的事 + 以前的对话。

设计原则：
- 只记模型明确调工具写下的条目（单位、格式要求、常用文件在哪、「以后都这么做」），不从每轮对话里自动抽「记忆」，
  也不生成用户画像——避免产生大量过期记忆或串味。
- 写入不弹确认（业务人员判断不了该不该记），但每条都看得见：步骤里有一行「记住了：…」，设置里能改能删。
- 注入：装得下就整份带上（逐轮字节稳定）；装不下按本轮的话用 BM25 挑，没挑中的只列标题，要用再查。
- 以前的对话本来就在库里，不另抽，给模型一个全文检索的工具，命中后按编号取原文。
"""

from __future__ import annotations

from .store import Store
from .tools import Tool, ToolContext, ToolResult, _fn

BUDGET_CHARS = 6000  # 每轮注入的上限（按常见大窗口模型控制每轮注入成本）
INDEX_CHARS = 1500  # 没挑中的条目列标题，占这么多
MAX_CONTENT = 600  # 一条的正文上限：只留结论，过程别记
MAX_ENTRIES = 500


def _fmt(e: dict) -> str:
    return f"- **{e['title']}**：{e['content']}"


def context(store: Store, query: str, folder: str = "") -> str:
    entries = store.kb_list(folder)
    # 跨模式软互通：通用办公模式（folder == ""）顺带了解对话模式沉淀的「基础个人背景（profile）」，
    # 但不引入情感经历、近期情绪吐槽或自定义角色专属记忆；代码模式保持项目纯净。
    if not folder:
        profiles = store.kb_list_exact("talk", kind="profile")
        if profiles:
            seen_titles = {e["title"] for e in entries}
            entries = entries + [e for e in profiles if e["title"] not in seen_titles]
    if not entries:
        return ""
    head = "[记住的事] 以前记下的，可能过时：和用户这次说的冲突时以这次为准，并用 remember 更新那一条。"
    full = [_fmt(e) for e in entries]
    if sum(len(x) + 1 for x in full) <= BUDGET_CHARS:
        return head + "\n" + "\n".join(full)
    hits = store.kb_search(query, folder, limit=60)
    hit_ids = {e["id"] for e in hits}
    # 先放和这句话相关的，剩下的预算给最新记的（一条都不相关时就是「最新优先」）
    candidates = hits + [e for e in reversed(entries) if e["id"] not in hit_ids]
    picked, used = [], 0
    for e in candidates:
        line = _fmt(e)
        if used + len(line) > BUDGET_CHARS:
            continue
        picked.append(e["id"])
        used += len(line) + 1
    rest = [e for e in reversed(entries) if e["id"] not in picked]  # 新的在前
    order = {e["id"]: i for i, e in enumerate(entries)}
    lines = [_fmt(e) for e in sorted((e for e in entries if e["id"] in picked), key=lambda e: order[e["id"]])]
    titles, n = [], 0
    for e in rest:
        if n + len(e["title"]) + 1 > INDEX_CHARS:
            break
        titles.append(e["title"])
        n += len(e["title"]) + 1
    tail = ""
    if rest:
        tail = (f"\n另有 {len(rest)} 条这次没带上，要用就 search_memory 查："
                + "、".join(titles) + ("…" if len(titles) < len(rest) else ""))
    return head + "\n" + "\n".join(lines) + tail


_WHAT = ("值得记的：用户的单位 / 科室 / 职务这类长期不变的情况；常用文件、模板放在哪；格式和写法要求（字体、落款、编号规则）；"
         "用户纠正过你、并说了以后都要这样的做法；查了好几步才弄清的结论。"
         "不要记：这一次任务的具体内容、文件里本来就写着的东西、身份证号 / 密码 / 手机号这类敏感信息。")


def memory_tools(store: Store, mode: str, folder: str = "") -> list[Tool]:
    code = mode == "code"

    def remember(a: dict, ctx: ToolContext) -> ToolResult:
        title = str(a.get("title") or "").strip()[:60]
        content = str(a.get("content") or "").strip()
        if not title or not content:
            return ToolResult("错误：title 和 content 都要有")
        if len(content) > MAX_CONTENT:
            cut = content[max(0, MAX_CONTENT - 15):MAX_CONTENT]
            return ToolResult(
                f"错误：正文 {len(content)} 字，超过 {MAX_CONTENT} 字"
                f"（要删掉至少 {len(content) - MAX_CONTENT} 字，第 {MAX_CONTENT} 字在「{cut}」处）。"
                "只留结论，过程和例子别记，拆成几条也行"
            )
        scope = folder if code and not a.get("everywhere") else ""
        old_title = str(a.get("replaces") or "").strip()
        old = store.kb_find(old_title, scope) if old_title else None
        old = old or store.kb_find(title, scope)
        if not old and len(store.kb_list(None)) >= MAX_ENTRIES:
            return ToolResult(f"错误：已经记了 {MAX_ENTRIES} 条，先用 forget 删掉过时的")
        e = store.kb_save(title=title, content=content, keywords=str(a.get("keywords") or ""), scope=scope,
                          kid=old["id"] if old else None)
        return ToolResult(f"{'已更新' if old else '已记下'}「{e['title']}」" + ("（只在这个文件夹里用）" if scope else ""))

    props = {"title": {"type": "string", "description": "一句话标题，说这条是关于什么的，如「公文落款格式」"},
             "content": {"type": "string", "description": f"结论本身，{MAX_CONTENT} 字以内"},
             "keywords": {"type": "string", "description": "可选。别的叫法、近义词，空格隔开，方便以后查到，如「报销 差旅费 出差」"},
             "replaces": {"type": "string", "description": "可选。要更新的旧条目的标题（结论变了、标题也要换时用）"}}
    if code:
        props["everywhere"] = {"type": "boolean", "description": "true = 不只这个文件夹，哪里都用（比如用户的个人习惯）"}

    def forget(a: dict, ctx: ToolContext) -> ToolResult:
        title = str(a.get("title") or "").strip()
        e = store.kb_find(title, folder if code else "") or store.kb_find(title, "")
        if not e:
            return ToolResult(f"错误：没有标题叫「{title}」的条目")
        store.kb_delete(e["id"])
        return ToolResult(f"已删掉「{title}」")

    def search_memory(a: dict, ctx: ToolContext) -> ToolResult:
        from . import procedures

        q = str(a.get("query") or "")
        hits = store.kb_search(q, folder if code else "", limit=10)
        proc = "" if code else procedures.search(store, q)
        if not hits and not proc:
            return ToolResult(f"记住的事里没有和「{q}」相关的。换个说法再查一次，或者直接问用户。")
        return ToolResult("\n".join(_fmt(e) for e in hits) + (f"\n\n[学会的做法]\n{proc}" if proc else ""))

    def search_history(a: dict, ctx: ToolContext) -> ToolResult:
        ref = str(a.get("ref") or "").strip()
        if ref:
            t = store.get_turn(ref)
            if not t:
                return ToolResult(f"错误：没有编号 {ref} 的那一轮")
            reply = (t.get("display") or {}).get("text") or "（没有回复）"
            return ToolResult(f"[当时的原话，不是文件现在的样子]\n用户：{t['user_text']}\n\n回复：{reply[:6000]}")
        q = str(a.get("query") or "")
        hits = store.search_turns(q, limit=8)
        if not hits:
            return ToolResult(f"以前的对话里没找到「{q}」。换个说法再查一次；还没有就别再翻历史，直接问用户或看文件。")
        lines = []
        for t in hits:
            reply = " ".join(((t.get("display") or {}).get("text") or "").split())
            lines.append(f"- 编号 {t['id']} ·「{t['session_title'] or '对话'}」：{t['user_text'][:120]} → {reply[:200]}")
        return ToolResult("[以前对话里说过的话，不是文件现在的样子；要看全文就带 ref=编号 再调一次]\n" + "\n".join(lines))

    return [
        Tool(_fn("remember", "记下一件以后用得上的事，以后每次对话都看得到。不用问用户，直接记，记完在回复里不用特意说。"
                             + _WHAT + "同一件事已经记过就用同样的 title（或 replaces）更新，不要重复记。", props, ["title", "content"]),
             remember, "memory", lambda a: f"记住了：{str(a.get('title') or '')[:40]}"),
        Tool(_fn("forget", "删掉一条记住的事：用户说它不对、过时了，或者不要记它。",
                 {"title": {"type": "string"}}, ["title"]),
             forget, "memory", lambda a: f"忘掉了：{str(a.get('title') or '')[:40]}"),
        Tool(_fn("search_memory", "在记住的事和学会的做法里按关键词查。每轮带上的只是一部分，列出了标题但没带正文的用它取。",
                 {"query": {"type": "string"}}, ["query"]),
             search_memory, "read", lambda a: "查了记住的事"),
        Tool(_fn("search_history", "在以前的对话里查用户说过的话和你的回复（「上次那份汇总怎么做的」）。"
                                   "按关键词查，返回片段和编号；带 ref=编号 取那一轮的全文。",
                 {"query": {"type": "string"}, "ref": {"type": "string", "description": "可选，某一轮的编号，取全文"}}, []),
             search_history, "read", lambda a: "翻了以前的对话"),
    ]
