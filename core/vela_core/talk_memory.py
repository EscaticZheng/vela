"""对话模式的拟人长期记忆：情感/重要度分级、自然遗忘曲线、角色隔离、跨模式软互通与后台合并提炼。

设计原则：
- 不按 7 天一刀切清空：本机 SQLite 永久留存，靠「重要度 × 遗忘曲线 + 回想强化」决定哪些常驻想起、哪些沉入潜意识、哪些细枝末节自然淡忘。
- 零工具读写：不挂任何 tool schema，既兼容不支持 function calling 的模型、省 token，也不打断聊天沉浸感。
- 5 种内置语气共用默认角色记忆层（scope='talk'）；每个自定义角色拥有独立专属记忆层（scope='talk:<pid>'），
  可在创建/编辑角色时选择是否了解用户的基础背景（scope='talk', kind='profile'）。
- 跨模式不完全隔离：对话默认角色聊到工作相关词时按需 BM25 弱召回工作记忆（scope=''）；
  通用模式也只读用户基础画像（kind='profile'），互不把公文规范或私密心事硬灌给对方。
"""

from __future__ import annotations

import datetime as dt
import json
import math
import re
import time
from typing import Iterable

from .store import Store

TALK_SCOPE = "talk"
VALID_KINDS = frozenset({"profile", "milestone", "preference", "recent", "fact"})

# 衰减半衰期（天）：重要度 5 永不衰减；3~4 按月淡入潜意识；1~2 细枝末节按天自然遗忘
HALF_LIFE_DAYS: dict[int, float | None] = {
    5: None,
    4: 90.0,
    3: 35.0,
    2: 6.0,
    1: 2.5,
}
ACTIVE_THRESHOLD = 0.75   # >= 此分：常驻想起，直接注入稳定前缀
PRUNE_THRESHOLD = 0.40    # importance <= 2 且 < 此分（且非用户手写）：后台整理时自然清理

ACTIVE_BUDGET_CHARS = 2400
ACTIVE_MAX_ITEMS = 28
PROFILE_BUDGET_CHARS = 600
MAX_TALK_ENTRIES = 120
MAX_CONTENT = 300
EXTRACT_EVERY_TURNS = 4

# 显式记忆指令或强情绪/人生大事信号：命中后该轮结束立刻异步提炼，不等凑满 N 轮
_IMMEDIATE_CUE = re.compile(
    r"记住|别忘|不要忘|以后都|以后别|以后不要|我叫|叫我|我是做|我最近|刚换|离职|辞职|裁员|"
    r"分手|离婚|结婚|恋爱|怀孕|搬家|生病|住院|手术|去世|考上|录取|上岸|崩溃|难受死了|太开心|终于"
)
# 回溯过去聊过的线索：命中时放宽历史对话检索
_RECALL_CUE = re.compile(
    r"上次|之前|那次|以前|还记得|前几天|上周|上个月|去年|聊过|说过|提过|后来怎么样|那件事"
)

_MEM_HEADER = (
    "[你平时记住的事]\n"
    "这些是你们之前自然聊到、记在心里的事，像真朋友一样放在心里就好：\n"
    "- 话题沾边时顺口照应或暗中体谅，不要刻意背诵，也不要生硬复述来证明自己记得；\n"
    "- 标着「近期」的可能已经过去了，记忆和用户现在说的冲突时，一律以现在说的为准。"
)

_EXTRACT_SYSTEM = """你在为一个情感陪伴型聊天助手整理长期记忆。请像一个细心、克制的真朋友那样，只留下值得记住的事，忽略细枝末节和一次性闲聊。

重要度打分标准（importance，1~5 整数）：
- 5（核心/刻骨，永不遗忘）：重大人生节点（离职、分手、搬家、生病、亲人/宠物大事）、强烈情绪吐露、核心身份与价值观、用户明确说「记住/以后都/别忘了」的事。
- 4（重要长期）：持续推进的重要目标、长期困扰、重要人际关系、明确的沟通偏好或雷区。
- 3（较重要）：稳定兴趣爱好、习惯、值得留存的共同话题或约定。
- 2（近期近况，约一两周后自然淡忘）：这阵子在忙的小事、在看的书/剧、近期身体小状况或阶段性情绪。
- 1（当下小细节，两三天后自然淡忘）：今天刚发生的小插曲、临时安排。

分类（kind）：
- profile：对方是谁（称呼、职业、所在城市、家庭/宠物等长期基础背景）
- milestone：重要人生事件、强烈情绪节点、你们之间难忘的共同经历
- preference：聊天偏好、雷区、兴趣习惯、价值观
- recent：短期近况、当下状态

严格禁止记录：
- 一次性知识问答（例如「Rust 所有权是什么」「帮我翻译这段话」）、纯客套寒暄、毫无信息量的废话；
- 密码、身份证号、手机号、银行卡号、具体门牌号等敏感隐私。

合并原则：
- 对照「已有记忆清单」做增量更新：同一件事状态变了（如「准备跳槽」→「已入职新公司」）用 update 覆盖旧条，不要重复新增；
- 某条旧记忆被用户明确否定或明确结束了，用 forget 删掉；
- 这几轮如果只是普通闲聊或知识问答、没有值得记的新东西，ops 必须返回空数组 []。

只输出一个合法 JSON 对象，不要 markdown 代码块，不要任何多余解释：
{
  "session_brief": "用一句自然的话概括这段对话聊了什么（20字以内；纯寒暄或无主题留空串）",
  "ops": [
    {"op": "add", "title": "简短标题(15字内)", "content": "精炼结论(120字内，带必要时间锚点)", "kind": "profile|milestone|preference|recent", "importance": 1, "keywords": "可选近义词空格隔开"},
    {"op": "update", "target": "要更新的已有记忆原标题", "title": "新标题", "content": "更新后的内容", "kind": "profile|milestone|preference|recent", "importance": 3, "keywords": ""},
    {"op": "forget", "target": "要忘掉的已有记忆原标题"}
  ]
}"""


def scope_for(persona_id: str = "") -> str:
    pid = (persona_id or "").strip()
    return f"{TALK_SCOPE}:{pid}" if pid else TALK_SCOPE


def is_talk_scope(scope: str) -> bool:
    return scope == TALK_SCOPE or scope.startswith(f"{TALK_SCOPE}:")


def freshness(entry: dict, now: float | None = None) -> float:
    """计算单条记忆当前的鲜活度：重要度 × 指数衰减 + 回想次数强化。"""
    now = time.time() if now is None else float(now)
    imp = max(1, min(5, int(entry.get("importance") or 3)))
    uses = max(0, int(entry.get("uses") or 0))
    boost = min(1.2, 0.25 * math.log1p(uses))
    hl = HALF_LIFE_DAYS.get(imp, 35.0)
    if hl is None:
        return 5.0 + boost
    ts = float(entry.get("last_used_at") or entry.get("updated_at") or entry.get("created_at") or now)
    days = max(0.0, (now - ts) / 86400.0)
    return imp * math.exp(-math.log(2.0) * days / hl) + boost


def memory_state(entry: dict, now: float | None = None) -> str:
    """返回记忆当前所处状态：'active'（常驻）| 'dormant'（潜意识）| 'prunable'（可自然淡忘）。"""
    imp = max(1, min(5, int(entry.get("importance") or 3)))
    score = freshness(entry, now)
    if imp >= 5 or score >= ACTIVE_THRESHOLD:
        return "active"
    if imp <= 2 and score < PRUNE_THRESHOLD and entry.get("source") != "user":
        return "prunable"
    return "dormant"


def _fmt_item(e: dict, *, show_recent: bool = True) -> str:
    tag = ""
    if show_recent and (e.get("kind") == "recent" or int(e.get("importance") or 3) <= 2):
        ts = float(e.get("updated_at") or e.get("created_at") or 0)
        if ts:
            d = dt.datetime.fromtimestamp(ts)
            tag = f"（近期 · {d.month}月{d.day}日）"
        else:
            tag = "（近期）"
    return f"- **{e['title']}**{tag}：{e['content']}"


def _fmt_day(ts: float) -> str:
    if not ts:
        return ""
    d = dt.datetime.fromtimestamp(ts)
    return f"{d.month}月{d.day}日"


def build_context(
    store: Store,
    *,
    user_text: str,
    session_id: str = "",
    persona_id: str = "",
    share_profile: bool = True,
    now: float | None = None,
) -> tuple[str, str]:
    """构建对话模式的记忆上下文，返回 (stable_block, dynamic_block)。

    - stable_block 拼进 system prompt（按 created_at 稳定排序，保前缀缓存命中）；
    - dynamic_block 拼进本轮用户消息前（潜意识唤起、工作记忆按需软桥接、历史对话按需回忆）。
    """
    now = time.time() if now is None else float(now)
    scope = scope_for(persona_id)
    own_entries = store.kb_list_exact(scope)

    # 1. 常驻记忆（按鲜活度挑 Top-K，输出时按 created_at 排以保前缀字节稳定）
    scored = [(freshness(e, now), e) for e in own_entries]
    active_pool = [(sc, e) for sc, e in scored if int(e.get("importance") or 3) >= 5 or sc >= ACTIVE_THRESHOLD]
    active_pool.sort(key=lambda x: (-x[0], -float(x[1].get("updated_at") or 0)))

    picked_ids: set[str] = set()
    used_chars = 0
    for _, e in active_pool:
        if len(picked_ids) >= ACTIVE_MAX_ITEMS:
            break
        line = _fmt_item(e)
        if picked_ids and used_chars + len(line) + 1 > ACTIVE_BUDGET_CHARS:
            continue
        picked_ids.add(e["id"])
        used_chars += len(line) + 1

    active_items = [e for e in own_entries if e["id"] in picked_ids]

    # 2. 自定义角色可选了解用户基础画像（scope='talk', kind='profile'）
    profile_items: list[dict] = []
    if persona_id and share_profile:
        prof_all = store.kb_list_exact(TALK_SCOPE, kind="profile")
        prof_all.sort(key=lambda e: (-freshness(e, now), -float(e.get("updated_at") or 0)))
        p_used = 0
        p_ids: set[str] = set()
        for e in prof_all:
            line = _fmt_item(e, show_recent=False)
            if p_ids and p_used + len(line) + 1 > PROFILE_BUDGET_CHARS:
                continue
            p_ids.add(e["id"])
            p_used += len(line) + 1
        profile_items = [e for e in store.kb_list_exact(TALK_SCOPE, kind="profile") if e["id"] in p_ids]

    # 3. 最近几次对话的一句话脉络（跨会话连续感）
    recent_sessions = store.recent_talk_sessions(exclude_session=session_id, persona_id=persona_id, limit=4)

    stable_sections: list[str] = []
    if profile_items:
        stable_sections.append(
            "关于对方的基础背景（只供了解，不必刻意提起）：\n"
            + "\n".join(_fmt_item(e, show_recent=False) for e in profile_items)
        )
    if active_items:
        stable_sections.append("\n".join(_fmt_item(e) for e in active_items))
    if recent_sessions:
        lines = []
        for rs in recent_sessions:
            day = _fmt_day(rs["updated_at"])
            desc = rs["brief"] or rs["title"]
            lines.append(f"- {day}：{desc}" if day else f"- {desc}")
        stable_sections.append("最近聊过的话题：\n" + "\n".join(lines))

    stable_block = (_MEM_HEADER + "\n\n" + "\n\n".join(stable_sections)) if stable_sections else ""

    # 4. 动态按需唤起（潜意识记忆 + 跨模式工作记忆弱召回 + 历史原话回忆）
    dynamic_sections: list[str] = []
    q = (user_text or "").strip()
    if q:
        # 4a. 潜意识沉睡记忆：未在常驻列表里的条目，被本轮话 BM25 命中则「突然想起来」并刷新激活
        dormant_hits = [
            e for e in store.kb_search_scopes(q, [scope], limit=6)
            if e["id"] not in picked_ids and memory_state(e, now) != "prunable"
        ][:3]
        if dormant_hits:
            store.kb_touch([e["id"] for e in dormant_hits])
            dynamic_sections.append(
                "[聊到这里顺带想起来的旧事]\n"
                + "\n".join(_fmt_item(e) for e in dormant_hits)
            )

        # 4b. 跨模式软桥接（不完全隔离）：默认角色或开启共享画像的角色聊到工作相关词时，弱召回工作记忆 Top 2
        if not persona_id or share_profile:
            work_hits = store.kb_search_scopes(q, [""], limit=2)
            if work_hits:
                dynamic_sections.append(
                    "[顺带记得的日常/工作背景（仅话题相关时自然参考，不要生硬套公文或流程口径）]\n"
                    + "\n".join(_fmt_item(e, show_recent=False) for e in work_hits)
                )

        # 4c. 历史聊天原话按需回忆（仅搜同模式、同角色、非无痕的过往轮次）
        want_hist = bool(_RECALL_CUE.search(q)) or len(q) >= 8
        if want_hist:
            turn_lim = 3 if _RECALL_CUE.search(q) else 2
            t_hits = store.search_turns(q, limit=turn_lim, exclude_session=session_id,
                                        mode="talk", persona_id=persona_id)
            if t_hits:
                h_lines = []
                for t in t_hits:
                    day = _fmt_day(float(t.get("started_at") or 0))
                    reply = " ".join(((t.get("display") or {}).get("text") or "").split())
                    title = t.get("session_title") or "之前的对话"
                    prefix = f"{day}「{title}」" if day else f"「{title}」"
                    h_lines.append(f"- {prefix}：用户说「{t['user_text'][:100]}」→ 回复「{reply[:140]}」")
                dynamic_sections.append(
                    "[之前聊过相关的片段（供回忆参考，以现在聊的为准）]\n" + "\n".join(h_lines)
                )

    dynamic_block = "\n\n".join(dynamic_sections)
    return stable_block, dynamic_block


def should_extract(store: Store, session_id: str, last_user_text: str = "", *, force: bool = False) -> bool:
    """判断这一轮结束后是否值得跑一次后台记忆整理。"""
    sess = store.get_session(session_id)
    if not sess or sess.get("mode") != "talk":
        return False
    meta = sess.get("meta") or {}
    if meta.get("incognito"):
        return False
    synced = int(meta.get("mem_synced_seq", -1))
    done_turns = [t for t in store.list_turns(session_id) if t["status"] == "done" and t["seq"] > synced]
    if not done_turns:
        return False
    if force:
        return True
    if _IMMEDIATE_CUE.search(last_user_text or ""):
        return True
    return len(done_turns) >= EXTRACT_EVERY_TURNS


def prune_decayed(store: Store, scope: str, *, now: float | None = None) -> int:
    """清理已经彻底淡忘的低重要度细枝末节（永不删用户手动写/改过的条目）。"""
    now = time.time() if now is None else float(now)
    removed = 0
    for e in store.kb_list_exact(scope):
        if memory_state(e, now) == "prunable":
            store.kb_delete(e["id"])
            removed += 1
    return removed


def _enforce_cap(store: Store, scope: str, now: float) -> None:
    entries = store.kb_list_exact(scope)
    if len(entries) <= MAX_TALK_ENTRIES:
        return
    # 优先淘汰非用户手写、非 5 分、鲜活度最低的条目
    victims = [e for e in entries if e.get("source") != "user" and int(e.get("importance") or 3) < 5]
    victims.sort(key=lambda e: (freshness(e, now), float(e.get("updated_at") or 0)))
    drop_n = len(entries) - MAX_TALK_ENTRIES
    for e in victims[:drop_n]:
        store.kb_delete(e["id"])


def _parse_json_obj(raw: str) -> dict | None:
    text = (raw or "").strip()
    if not text:
        return None
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.S).strip()
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else None
    except ValueError:
        pass
    m = re.search(r"\{[\s\S]*\}", text)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
        return obj if isinstance(obj, dict) else None
    except ValueError:
        return None


def _build_extract_messages(existing: list[dict], turns: Iterable[dict], now: float) -> list[dict]:
    today = dt.datetime.fromtimestamp(now)
    if existing:
        ex_lines = [
            f"- [{e.get('kind', 'fact')}|重要度{e.get('importance', 3)}] {e['title']}：{e['content']}"
            for e in existing[:80]
        ]
        ex_text = "\n".join(ex_lines)
    else:
        ex_text = "（目前还没有记住的事）"

    t_lines = []
    for t in turns:
        u = (t.get("user_text") or "").strip()[:800]
        a = ((t.get("display") or {}).get("text") or "").strip()[:800]
        if u:
            t_lines.append(f"用户：{u}")
        if a:
            t_lines.append(f"助手：{a}")
    body = (
        f"今天日期：{today.year}年{today.month}月{today.day}日\n\n"
        f"已有记忆清单：\n{ex_text}\n\n"
        f"需要整理的新对话：\n" + "\n".join(t_lines)
    )
    return [
        {"role": "system", "content": _EXTRACT_SYSTEM},
        {"role": "user", "content": body},
    ]


async def consolidate(llm, store: Store, session_id: str, *, persona_id: str = "", now: float | None = None) -> dict:
    """后台异步合并提炼本会话未同步的轮次，应用 add/update/forget 并执行自然遗忘清理。"""
    now = time.time() if now is None else float(now)
    sess = store.get_session(session_id)
    if not sess or sess.get("mode") != "talk":
        return {"saved": 0, "pruned": 0, "titles": []}
    meta = dict(sess.get("meta") or {})
    if meta.get("incognito"):
        return {"saved": 0, "pruned": 0, "titles": []}

    pid = persona_id if persona_id else str(meta.get("persona_id") or "")
    scope = scope_for(pid)
    synced = int(meta.get("mem_synced_seq", -1))
    new_turns = [t for t in store.list_turns(session_id) if t["status"] == "done" and t["seq"] > synced]
    if not new_turns:
        return {"saved": 0, "pruned": 0, "titles": []}

    pruned = prune_decayed(store, scope, now=now)
    existing = store.kb_list_exact(scope)
    msgs = _build_extract_messages(existing, new_turns[-12:], now)

    raw = ""
    async for kind, val in llm.stream(msgs, None):
        if kind == "text":
            raw += val

    data = _parse_json_obj(raw)
    if not data:
        return {"saved": 0, "pruned": pruned, "titles": []}

    saved_titles: list[str] = []
    ops = data.get("ops") if isinstance(data.get("ops"), list) else []
    for item in ops[:12]:
        if not isinstance(item, dict):
            continue
        op = str(item.get("op") or "").strip().lower()
        if op == "forget":
            target = str(item.get("target") or item.get("title") or "").strip()
            old = store.kb_find(target, scope) if target else None
            if old and old.get("source") != "user":
                store.kb_delete(old["id"])
            continue
        if op not in ("add", "update"):
            continue
        title = str(item.get("title") or "").strip()[:60]
        content = str(item.get("content") or "").strip()[:MAX_CONTENT]
        if not title or not content:
            continue
        kind_val = str(item.get("kind") or "fact").strip().lower()
        if kind_val not in VALID_KINDS:
            kind_val = "fact"
        try:
            imp = max(1, min(5, int(item.get("importance", 3))))
        except (TypeError, ValueError):
            imp = 3
        keywords = str(item.get("keywords") or "").strip()[:120]
        target = str(item.get("target") or "").strip()
        old = (store.kb_find(target, scope) if target else None) or store.kb_find(title, scope)
        # 用户手动设为 5 分（永不忘）或手写的条目，AI 不降低其重要度
        if old and old.get("source") == "user":
            imp = max(imp, int(old.get("importance") or 3))
        saved = store.kb_save(
            title=title,
            content=content,
            keywords=keywords,
            scope=scope,
            source=old["source"] if (old and old.get("source") == "user") else "ai",
            kid=old["id"] if old else None,
            kind=kind_val,
            importance=imp,
            touch_used=True,
        )
        saved_titles.append(saved["title"])

    _enforce_cap(store, scope, now)

    # 更新同步游标与会话一句话脉络
    fresh_sess = store.get_session(session_id)
    if fresh_sess:
        cur_meta = dict(fresh_sess.get("meta") or {})
        cur_meta["mem_synced_seq"] = new_turns[-1]["seq"]
        brief = str(data.get("session_brief") or "").strip()[:40]
        if brief:
            cur_meta["talk_brief"] = brief
        store.update_session(session_id, touch=False, meta=cur_meta)

    return {"saved": len(saved_titles), "pruned": pruned, "titles": saved_titles}
