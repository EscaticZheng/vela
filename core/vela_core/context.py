"""发给模型之前把 messages 压进上下文窗口。

以前只看上一步接口报的用量，超了六成才缩较早的工具结果，漏了几种情况（线上 2026-11-05，内置 128K 模型 400 超上下文）：
- 一步并行读几个文档，每个 3.2 万字，用量一步从五成跳过 100%，缩的时机根本没到；
- 「最近 8 条不缩」本身就能有 25 万字；
- 模型写的脚本 / 整份文档在 tool_calls.arguments 里，从来不缩；
- 新一轮第一步不检查，上一轮读过的文档、写过的长脚本整段跟着历史回放（找了几个文档，再说一句「改」就超了）。
现在每次发之前按字数估一遍（用接口报的真实用量校准），超了就从旧到新逐级压，直到回到目标以内。
"""
from __future__ import annotations

import json
import re

# 每次发之前都检查，所以触发线可以高：留两成给模型这一步的输出就够。缩掉的是模型还没消化完的材料，
# 压得越早丢得越多——27B 实测 6 份共 18 万字的制度，按六成触发、压到四成半，第一页里的关键条款被缩掉，结论变成「没有这条」
TRIGGER = 0.8   # 估算超过窗口的这个比例才动手：平时不改前缀，保住前缀缓存
TARGET = 0.6    # 一动手就压到这里，免得每步都缩一点、每步都破缓存
IMAGE_TOKENS = 2000
SHRUNK_MARK = "为腾出上下文"
_SHRUNK_RESULT = "…[这一步的结果较早，" + SHRUNK_MARK + "只留了开头 {keep} 字，原文 {n} 字；不要整份重读，要某处细节就按行号 / 页码只读那一段]"
_SHRUNK_TEXT = "…[" + SHRUNK_MARK + "省略了后面 {n} 字]"
_SHRUNK_ARG = "…[" + SHRUNK_MARK + "省略，原文 {n} 字；这一步已经执行过]"
_CJK = re.compile(r"[^\x00-\x7f]")


def _chars_tokens(s: str) -> float:
    # 实测常见中文大模型 tokenizer：docx 中文正文每字约 0.55 token，
    # 代码 / 英文每字约 0.3，工具定义 JSON 约 0.36。取 0.6 / 0.33：中文和代码多估一成、JSON 少估一点，整体约 1 倍。
    # 以前按 1.0 / 0.35，中文多估将近一倍：27B 实测真实才 41% 就开始缩，把刚读的文档第一页缩掉，第 22 条没看到
    if not s:
        return 0.0
    wide = len(_CJK.findall(s))
    return wide * 0.6 + (len(s) - wide) * 0.33


def _msg_tokens(m: dict) -> float:
    n = 8.0  # 角色、分隔符
    c = m.get("content")
    if isinstance(c, str):
        n += _chars_tokens(c)
    elif isinstance(c, list):
        for p in c:
            if not isinstance(p, dict):
                continue
            if p.get("type") == "text":
                n += _chars_tokens(p.get("text") or "")
            else:
                n += IMAGE_TOKENS
    for tc in m.get("tool_calls") or []:
        f = tc.get("function") or {}
        n += 12 + _chars_tokens(f.get("name") or "") + _chars_tokens(f.get("arguments") or "")
    return n


def estimate(messages: list[dict], tools: list[dict] | None = None) -> int:
    n = sum(_msg_tokens(m) for m in messages)
    if tools:
        n += _chars_tokens(json.dumps(tools, ensure_ascii=False))
    return int(n)


# 一轮里第一次压缩时告诉模型怎么办：32K 压测里模型看到「重新读」就整份重读、读完又被缩，60 步全耗在重读上
COMPACT_NOTE = ("[上下文快满了：较早读到的内容已经缩短，只留了开头。接下来每读完一份材料，先把要点（关键条款、数字、位置）"
                "写进你的回复里再读下一份——写下来的不会被缩掉；已经缩掉的不要整份重读，要某处细节就按行号 / 页码只读那一段。]")


def result_cap(window: int) -> int:
    """单个工具结果（读一次文件）最多多少字：窗口的一成，夹在 8000~32000。
    128K 的模型一步并行读 4 个文档也只占四成；大窗口模型维持原来的 32000，行为不变。"""
    return min(32_000, max(8_000, window // 10))


class Budget:
    """一轮（或一个子任务）里共用：记住上一次发出去的估算，拿接口报的真实用量校准系数。"""

    def __init__(self, window: int, tools: list[dict] | None = None, scale: float = 1.0):
        self.window = window
        self.tools_est = estimate([], tools)
        # scale：上一轮校准好的系数（存在对话里）。实测 deepseek 真实用量只有估算的 0.7~0.8，每轮从 1 起步会压得过早
        self.scale = min(1.5, max(0.5, scale)) if isinstance(scale, (int, float)) else 1.0
        self.calibrated = 0.0  # 这一轮从接口用量校准出来的系数（0 = 没校准过），存回对话
        self._last_est = 0

    def est(self, messages: list[dict]) -> int:
        return int((estimate(messages) + self.tools_est) * self.scale)

    def sent(self, messages: list[dict]) -> None:
        self._last_est = estimate(messages) + self.tools_est

    def observed(self, prompt_tokens: int) -> None:
        """接口报回来的 prompt 用量：估多了就少缩点，估少了就多缩点。夹在 0.5~1.5 之间，防止一次怪数据带偏。"""
        if prompt_tokens > 0 and self._last_est > 0:
            self.scale = self.calibrated = min(1.5, max(0.5, prompt_tokens / self._last_est))

    def overflowed(self) -> None:
        """服务说上次发的超了窗口：那次至少有 window 个 token，估少了，系数往上调（最多 4 倍）。"""
        if self._last_est > 0:
            self.scale = min(4.0, max(self.scale, self.window * 1.05 / self._last_est))

    def fit(self, messages: list[dict], protect_from: int, *, target: float | None = None, force: bool = False) -> int:
        """估算超了 TRIGGER（或 force）就压到 target。protect_from：本轮用户消息在 messages 里的下标，
        它和系统提示不会被删。返回动了几条。"""
        if not force and self.est(messages) <= self.window * TRIGGER:
            return 0
        goal = int(self.window * (target if target is not None else TARGET))
        return compact(messages, protect_from, lambda: self.est(messages) <= goal)


_ORIG = re.compile(r"\n?…\[[^\[]*?" + SHRUNK_MARK + r"[^\]]*?(?:原文 (\d+) 字|省略了后面 (\d+) 字)[^\]]*\]$")


def _split(s: str) -> tuple[str, int]:
    """已经缩过的：拆出开头和原文长度，好再缩一次时说对原文多长。"""
    m = _ORIG.search(s)
    if not m:
        return s, len(s)
    head = s[: m.start()]
    n = int(m.group(1)) if m.group(1) else len(head) + int(m.group(2))
    return head, n


def _shrink_text(s: str, keep: int, tmpl: str) -> str | None:
    """没缩过的超过 keep 两倍才缩（缩一点不值得破缓存）；缩过的开头比 keep 长就再缩。不必缩返回 None。"""
    head, n = _split(s)
    if (len(head) <= keep * 2) if head is s else (len(head) <= keep):
        return None
    return head[:keep] + "\n" + tmpl.format(keep=keep, n=n - keep if tmpl is _SHRUNK_TEXT else n)


def _shrink_args(raw: str, keep: int) -> str | None:
    """工具参数缩短后还得是合法 JSON（vLLM 渲染历史时要解析）：只截长字符串值。"""
    try:
        obj = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return "{}"
    if not isinstance(obj, dict):
        return None
    changed = False
    for k, v in obj.items():
        if isinstance(v, str) and len(v) > keep * 2:
            head, n = _split(v)
            if len(head) > keep:
                obj[k] = head[:keep] + _SHRUNK_ARG.format(n=n)
                changed = True
        elif isinstance(v, (list, dict)):
            s = json.dumps(v, ensure_ascii=False)
            if len(s) > keep * 2:
                obj[k] = s[:keep] + _SHRUNK_ARG.format(n=len(s))
                changed = True
    return json.dumps(obj, ensure_ascii=False) if changed else None


def compact(messages: list[dict], protect_from: int, ok) -> int:
    """从旧到新逐级压，每压一条就看一次 ok()，够了就停。顺序是信息损失从小到大：
    1. 较早的工具结果（最近 4 条先不动）只留开头 600 字
    2. 较早的工具参数（模型写过的脚本、整份文档）只留开头
    3. 最近的工具结果也缩到 4000 字（一步并行读了好几个大文档）
    4. 较早轮次里很长的用户消息 / 回复只留开头
    5. 较早的轮次折叠成「用户的话 + 助手的回复」
    6. 所有工具结果、参数缩到最短
    7. 最后一招：整轮丢掉最早的历史（不留半截工具调用）
    """
    n = 0
    if ok():
        return 0
    tool_idx = [i for i, m in enumerate(messages) if m.get("role") == "tool"]
    call_idx = [i for i, m in enumerate(messages) if m.get("role") == "assistant" and m.get("tool_calls")]

    def shrink_result(i: int, keep: int) -> bool:
        c = messages[i].get("content")
        if isinstance(c, str) and keep > 300 and DIGEST_MARK in c[:80]:
            return False  # 已经整理成要点的不再截，只有最后一级才动
        new = _shrink_text(c, keep, _SHRUNK_RESULT) if isinstance(c, str) else None
        if new is not None:
            messages[i] = {**messages[i], "content": new}
            return True
        return False

    def shrink_call(i: int, keep: int) -> bool:
        m = messages[i]
        tcs, hit = [], False
        for tc in m["tool_calls"]:
            f = tc.get("function") or {}
            new = _shrink_args(f.get("arguments") or "", keep)
            if new is not None and len(new) < len(f.get("arguments") or ""):
                tc = {**tc, "function": {**f, "arguments": new}}
                hit = True
            tcs.append(tc)
        if hit:
            messages[i] = {**m, "tool_calls": tcs}
        return hit

    def shrink_plain(i: int, keep: int) -> bool:
        c = messages[i].get("content")
        new = _shrink_text(c, keep, _SHRUNK_TEXT) if isinstance(c, str) else None
        if new is not None:
            messages[i] = {**messages[i], "content": new}
            return True
        return False

    passes = [
        lambda: ((i, 600) for i in tool_idx[:-4]),
        lambda: ((i, 400) for i in call_idx[:-2]),
        lambda: ((i, 4000) for i in tool_idx[-4:]),
        lambda: ((i, 2000) for i in call_idx[-2:]),
    ]
    fns = [shrink_result, shrink_call, shrink_result, shrink_call]
    for gen, fn in zip(passes, fns):
        for i, keep in gen():
            if fn(i, keep):
                n += 1
                if ok():
                    return n
    for i in range(1, protect_from):
        if messages[i].get("role") in ("user", "assistant") and shrink_plain(i, 3000):
            n += 1
            if ok():
                return n
    # 较早的轮次折叠：去掉中间的工具调用和结果，只留用户的话和助手的回复（「已改好：xx 第 22 条…」）。
    # 比整轮删掉强得多：线上压测里整轮删掉刚做完的那一轮，下一轮问「刚才改了哪两处」只答得出一处
    starts = [i for i in range(1, protect_from) if messages[i].get("role") == "user" and
              (messages[i].get("vela_turn") or not any(messages[j].get("vela_turn") for j in range(1, protect_from)))]
    for k, a in enumerate(starts):
        b = starts[k + 1] if k + 1 < len(starts) else protect_from
        seg = messages[a + 1:b]
        if not any(m.get("role") == "tool" or m.get("tool_calls") for m in seg):
            continue
        said = "\n\n".join(m["content"] for m in seg if m.get("role") == "assistant" and isinstance(m.get("content"), str)
                            and m["content"].strip())
        folded = {"role": "assistant",
                  "content": (said + "\n\n" if said else "") + "[这一轮中间读文件、改文件的过程" + SHRUNK_MARK + "省略了，要细节就重新读]"}
        messages[a + 1:b] = [folded]
        n += 1
        shift = len(seg) - 1
        protect_from -= shift
        starts[k + 1:] = [x - shift for x in starts[k + 1:]]
        if ok():
            return n
    # 还不够：所有工具结果、参数缩到最短
    for i, m in enumerate(messages):
        if m.get("role") == "tool" and shrink_result(i, 300):
            n += 1
        elif m.get("role") == "assistant" and m.get("tool_calls") and shrink_call(i, 200):
            n += 1
        if ok():
            return n
    # 最后一招：整轮丢最早的历史，始终留住系统提示和本轮
    while protect_from > 1 and not ok():
        end = 2
        while end < protect_from and messages[end].get("role") != "user":
            end += 1
        del messages[1:end]
        n += end - 1
        protect_from -= end - 1
    return n


# ---- 跨轮：较早的对话整理成摘要 ----
# 新一轮开始时，历史估算超过窗口的 SUMMARY_AT，或者按条数开的窗口要丢掉还没整理过的历史，就把较早的轮次交给模型写成交接摘要，
# 存在对话里（meta.ctx_summary），之后每轮发「摘要 + 最近几轮原文」。比例按窗口算：128K 和 1M 的模型都适用，大窗口自然少触发。
# 摘要只在越线时重写一次，平时发出去的开头不变，前缀缓存照样命中。
SUMMARY_AT = 0.5
KEEP_RAW = 0.2       # 整理之后最近几轮原文最多占窗口的这么多
SUMMARY_MAX = 4000   # 摘要本身的字数上限（提示里要求 1500 字以内，这里兜底）
SUMMARY_HEADER = ("[较早对话的摘要]（这是截止到较早时候的情况，原文已经不在上下文里。"
                  "这之后的对话原文接在后面，和摘要有出入的以后面的原文为准；要用到文件内容就重新读，不要凭摘要猜细节。）")
SUMMARY_SYSTEM = (
    "你在给一个干活的助手写交接摘要。它之后只看得到这份摘要和更近的对话，看不到下面这段较早的原文；"
    "这段原文之后对话还在继续，所以只写到这段为止发生了什么，不要写「当前任务」「用户尚未确认」这类以为对话停在这里的话。\n"
    "按下面几项写，条目式，中文，不超过 1500 字，没有的项就省略：\n"
    "1. 用户交代过的事：按先后列出每一件，要求和偏好照原话抄关键部分（数字、格式、命名不要改写）\n"
    "2. 做完了什么：每件事的结果、结论和关键数字；改过文件的写清哪个文件哪一处、从什么改成什么\n"
    "3. 涉及的文件：完整路径，读过还是改过\n"
    "4. 到这段为止还没做完的事、用户还没回答的问题\n"
    "只写原文里有的，不要推测，不要寒暄，不要复述工具调用的过程。")

TALK_SUMMARY_SYSTEM = (
    "你在帮一个聊天伙伴整理较早的聊天脉络。它之后只看得到这份摘要和更近的几轮对话，看不到下面这段较早的原文；"
    "对话还在继续，只总结到这段为止聊过的内容。\n"
    "按下面几项写，简洁自然，中文，不超过 1000 字，没有的项就省略：\n"
    "1. 聊了哪些话题、事情的前因后果与关键事实（人名、时间、重要细节保持原样）\n"
    "2. 对方的情绪变化、核心顾虑、立场或看法\n"
    "3. 双方达成的共识、约定、顺嘴起的外号或共同梗\n"
    "4. 还没聊完的话头或留着待续的念头\n"
    "只写原文里有的，不要点评说教，不要寒暄。")


def turn_starts(history: list[dict]) -> list[int]:
    """每一轮用户消息的下标。有 vela_turn 就只认它（干活中途补充的话、核对结果也是 user 消息，不是新一轮）。"""
    tagged = [i for i, m in enumerate(history) if m.get("role") == "user" and m.get("vela_turn")]
    return tagged or [i for i, m in enumerate(history) if m.get("role") == "user"]


def keep_from(history: list[dict], lo: int, budget_tokens: float) -> int:
    """lo 之后、能让 history[i:] 估算不超过 budget 的最早一轮的开头；都超就是最后一轮的开头。"""
    starts = [i for i in turn_starts(history) if i >= lo]
    if not starts:
        return lo
    for i in starts:
        if estimate(history[i:]) <= budget_tokens:
            return i
    return starts[-1]


def _clip(s: str, n: int) -> str:
    s = (s or "").strip()
    return s if len(s) <= n else s[:n] + f"…（后面还有 {len(s) - n} 字）"


def _args_brief(raw: str, n: int) -> str:
    try:
        obj = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return _clip(raw, n)
    if not isinstance(obj, dict):
        return _clip(raw, n)
    # 路径、名字这类短值整段留，长内容（脚本、整份文档）只留开头
    parts = [f"{k}={_clip(v if isinstance(v, str) else json.dumps(v, ensure_ascii=False), n // 2)}" for k, v in obj.items()]
    return _clip("，".join(parts), n)


def transcript(msgs: list[dict], said, caps: tuple[int, int, int]) -> str:
    """较早的对话写成纯文本交给摘要模型。said：从落盘的用户消息里取出用户原话（去掉动态上下文）。
    caps：（用户 / 回复正文，工具参数，工具结果）各留多少字。"""
    text_cap, arg_cap, res_cap = caps
    names = {}
    out = []
    for m in msgs:
        role = m.get("role")
        if role == "user":
            out.append("用户：" + _clip(said(m.get("content")), text_cap))
        elif role == "assistant":
            if m.get("content"):
                out.append("助手：" + _clip(m["content"], text_cap))
            for tc in m.get("tool_calls") or []:
                f = tc.get("function") or {}
                names[tc.get("id")] = f.get("name", "")
                out.append(f"  → {f.get('name', '')}（{_args_brief(f.get('arguments') or '', arg_cap)}）")
        elif role == "tool":
            c = m.get("content")
            out.append(f"  ← {names.get(m.get('tool_call_id'), '')} 结果：" + _clip(c if isinstance(c, str) else "", res_cap))
    return "\n".join(out)


def summary_request(old: str, msgs: list[dict], said, window: int, *, mode: str = "chat") -> list[dict]:
    """摘要请求本身也得装得下：先按常规字数上限写，太长就收紧，再不行掐掉中间。"""
    budget = window * 0.5
    text = ""
    for caps in ((2000, 600, 800), (800, 200, 300), (300, 100, 100)):
        text = transcript(msgs, said, caps)
        if _chars_tokens(text) + _chars_tokens(old) <= budget:
            break
    else:
        keep = int(budget * 0.9)  # 汉字按 1 字 1 token 算，字数这样取不会超
        text = text[: keep // 3] + "\n…（中间太长，省略）…\n" + text[-(keep - keep // 3):]
    sys_prompt = TALK_SUMMARY_SYSTEM if mode == "talk" else SUMMARY_SYSTEM
    tail = "整理这段聊天脉络。" if mode == "talk" else "写交接摘要。"
    body = (f"以前的摘要（更早的部分）：\n{old}\n\n" if old else "") + f"较早的对话原文：\n{text}\n\n{tail}"
    return [{"role": "system", "content": sys_prompt}, {"role": "user", "content": body}]


# ---- 轮内：要缩的旧材料先让模型写成要点 ----
# 「只留开头 600 字」对文档基本等于丢掉：27B 实测 6 份共 18 万字的制度，关键的第 22 条在第一页中间，
# 缩完只剩开头的套话，结论成了「没有这条」。缩之前把这些旧结果交给模型写要点（和用户这次要做的事相关的原样留），
# 一次调用处理一批；写不出来就照旧截短。
DIGEST_MARK = "换成了要点"
DIGEST_KEEP_RECENT = 4
DIGEST_MIN = 1500  # 比这短的不值得整理
DIGEST_SYSTEM = (
    "你在帮一个干活的助手整理它读过的材料。它的上下文快满了，下面这些较早读到的内容要换成要点，原文它之后就看不到了"
    "（除非按行号重读）。它接下来还要靠这些要点完成用户的事，所以：\n"
    "- 和用户要做的事有关的内容原样保留：条款号 / 行号 / 页码、原话、数字、名称、日期，宁多勿漏\n"
    "- 和用户的事无关、或者反复出现的套话样板，一句话说明有什么、在哪些位置\n"
    "- 不要评价，不要推测原文没有的东西\n"
    "每份材料不超过 500 字。格式严格如下，编号和输入一一对应，不要写别的：\n"
    "### #1\n（要点）\n### #2\n（要点）")
_DIGEST_HEAD = re.compile(r"^###\s*#(\d+)\s*$", re.M)


def shrink_old_calls(messages: list[dict], budget: "Budget", keep_recent: int = 2, keep: int = 400) -> int:
    """发前估算越过触发线时：如果占满窗口的是较早已经执行过的长工具参数（反复内联写脚本 / 整份文件），
    先直接截短这些旧参数，够了就不必花几十秒调模型整理旧工具结果，也能保留读过的文件内容。"""
    if budget.est(messages) <= budget.window * TRIGGER:
        return 0
    call_idx = [i for i, m in enumerate(messages) if m.get("role") == "assistant" and m.get("tool_calls")]
    old_calls = call_idx[:-keep_recent] if keep_recent else call_idx
    if not old_calls:
        return 0
    call_tokens = sum(_msg_tokens(messages[i]) for i in old_calls) * budget.scale
    tool_idx = [i for i, m in enumerate(messages) if m.get("role") == "tool"]
    old_tools = tool_idx[:-DIGEST_KEEP_RECENT] if DIGEST_KEEP_RECENT else tool_idx
    tool_tokens = sum(_msg_tokens(messages[i]) for i in old_tools) * budget.scale
    if call_tokens < budget.window * 0.25 and call_tokens <= tool_tokens:
        return 0
    goal = int(budget.window * TARGET)
    n = 0
    for i in old_calls:
        m = messages[i]
        tcs, hit = [], False
        for tc in m["tool_calls"]:
            f = tc.get("function") or {}
            new = _shrink_args(f.get("arguments") or "", keep)
            if new is not None and len(new) < len(f.get("arguments") or ""):
                tc = {**tc, "function": {**f, "arguments": new}}
                hit = True
            tcs.append(tc)
        if hit:
            messages[i] = {**m, "tool_calls": tcs}
            n += 1
            if budget.est(messages) <= goal:
                break
    return n


def digest_candidates(messages: list[dict], budget: "Budget") -> list[int]:
    """估算越过触发线时，较早的、还没整理过的长工具结果（最近几条不动），从旧到新。总量控制在窗口一半以内，整理请求本身装得下。"""
    if budget.est(messages) <= budget.window * TRIGGER:
        return []
    tool_idx = [i for i, m in enumerate(messages) if m.get("role") == "tool"]
    out, total = [], 0.0
    for i in tool_idx[:-DIGEST_KEEP_RECENT] if DIGEST_KEEP_RECENT else tool_idx:
        c = messages[i].get("content")
        if not isinstance(c, str) or len(c) < DIGEST_MIN or DIGEST_MARK in c[:80] or SHRUNK_MARK in c[-120:]:
            continue
        t = _chars_tokens(c)
        if total + t > budget.window * 0.5:
            break
        out.append(i)
        total += t
    return out


def digest_request(messages: list[dict], idx: list[int], task: str) -> list[dict]:
    calls = {}
    for m in messages:
        for tc in m.get("tool_calls") or []:
            f = tc.get("function") or {}
            calls[tc.get("id")] = f"{f.get('name', '')}（{_args_brief(f.get('arguments') or '', 300)}）"
    parts = [f"=== 材料 #{k + 1}：{calls.get(messages[i].get('tool_call_id'), '')}\n{messages[i]['content']}"
             for k, i in enumerate(idx)]
    body = f"用户这一轮要做的事：\n{_clip(task, 3000)}\n\n" + "\n\n".join(parts) + "\n\n按格式给每份材料写要点。"
    return [{"role": "system", "content": DIGEST_SYSTEM}, {"role": "user", "content": body}]


def apply_digest(messages: list[dict], idx: list[int], text: str) -> int:
    """按「### #k」拆开填回去；某份没写出来或写得比原文还长，就留给后面的截短。返回换了几份。"""
    heads = list(_DIGEST_HEAD.finditer(text or ""))
    got = {}
    for k, h in enumerate(heads):
        end = heads[k + 1].start() if k + 1 < len(heads) else len(text)
        got[int(h.group(1))] = text[h.end():end].strip()
    n = 0
    for k, i in enumerate(idx):
        d = got.get(k + 1, "")
        c = messages[i]["content"]
        if not d or len(d) > min(1500, len(c) // 2):
            continue
        messages[i] = {**messages[i], "content": f"[较早读到的内容，{SHRUNK_MARK}{DIGEST_MARK}（原文 {len(c)} 字）；"
                                                   f"要原话就按行号 / 页码重读那一段]\n{d}"}
        n += 1
    return n
