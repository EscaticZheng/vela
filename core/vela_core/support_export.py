"""操作记录一键导出：用户说「它把我文件改坏了」时，支持人员靠这个包看清它到底做了什么。

包里是一个 zip：
- `操作记录.md`：人读的。每轮的原话、每一步做了什么（成没成、确认卡上用户怎么答的）、改了哪些文件、
  改前副本在哪（支持人员远程恢复用）、回复和报错。
- `模型消息/<对话>.json`：发给模型的原始消息（工具参数和结果都在里面），排查「它为什么这么做」用。
  图片早就换成了文字占位；AI 读到的文件内容片段会在里面，导出前界面上说清楚。
- `core.log`：核心的启动与报错日志（末尾 2 MB）。
- `环境.txt`：版本、系统、模型地址和模型名。密钥一律不导出，地址里带的账号密码也抹掉。

不放文件本身，也不放改前副本：它们是用户的文档，体积也大；需要的话按记录里的路径去找。
"""

from __future__ import annotations

import json
import platform
import re
import sys
import time
import zipfile
from pathlib import Path

from .config import ModelConfig
from .store import Store

LOG_TAIL = 2 * 1024 * 1024
FAIL_DETAIL = 600  # 失败那一步附上的工具结果，最多这么多字

_STATUS = {"done": "完成", "ask": "停下来问了用户", "denied": "用户没同意，停了", "cancelled": "用户点了停止",
           "error": "出错", "step_cap": "步骤太多先停了", "interrupted": "程序退出时中断", "running": "进行中"}
_KIND = {"read": "读", "write": "改文件", "exec": "运行命令", "web": "网页操作", "desktop": "桌面操作",
         "ask": "提问", "check": "核对"}


def _ts(t: float | None) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t)) if t else "—"


def _mask_url(u: str) -> str:
    """http://user:pass@host → http://***@host"""
    return re.sub(r"(//)[^/@\s]+@", r"\1***@", u or "")


def _tool_results(history: list[dict]) -> dict[str, str]:
    return {m["tool_call_id"]: str(m.get("content") or "") for m in history
            if m.get("role") == "tool" and m.get("tool_call_id")}


def _step_line(i: int, st: dict, results: dict[str, str]) -> list[str]:
    mark = "✓" if st.get("ok", True) else "✗"
    kind = _KIND.get(st.get("kind", ""), st.get("kind", ""))
    line = f"{i}. {mark} {st.get('label', '')}" + (f"（{kind}）" if kind else "")
    if st.get("at"):  # 旧记录没有
        if st.get("secs") is not None:
            dur = f" · 用时 {st['secs']} 秒"
        else:
            dur = f" · 进行中（已用 {round(max(0.0, time.time() - st['at']), 1)} 秒）"
        line += f" · {time.strftime('%H:%M:%S', time.localtime(st['at']))} 起{dur}"
    out = [line]
    c = st.get("confirm")
    if c:
        how = ("直接做，没问（用户启用了跳过权限确认）" if c.get("perm") == "bypass" else "直接做，没问（确认方式是自动）") if c.get("auto") else ("用户同意" if c.get("allow") else "用户没同意")
        out.append(f"   - 确认卡「{c.get('title', '')}」：{how}")
    term = st.get("term") or {}
    if term.get("cmd"):
        code = term.get("code")
        out.append(f"   - 命令：`{term['cmd']}`" + (f"，退出码 {code}" if code is not None else f"，{term.get('stopped') or '没跑完'}"))
    if not st.get("ok", True):
        detail = results.get(st.get("id", ""), "").strip()
        if detail:
            detail = detail[:FAIL_DETAIL] + ("…" if len(detail) > FAIL_DETAIL else "")
            out.append("   - 结果：" + detail.replace("\n", "\n     "))
    return out


def _turn_md(t: dict, results: dict[str, str], live: dict | None = None) -> list[str]:
    d = dict(t.get("display") or {})
    is_live = bool(live and t.get("status") == "running" and live.get("turn_id") == t.get("id"))
    if is_live and not d.get("steps") and live.get("steps"):
        d["steps"] = live["steps"]
    elapsed = d.get("elapsed")
    head = f"### 第 {t['seq'] + 1} 轮 · {_ts(t.get('started_at'))}"
    if elapsed is not None:
        head += f" · 用时 {elapsed} 秒"
    head += f" · {_STATUS.get(t.get('status', ''), t.get('status', ''))}"
    if is_live and live.get("waiting") == "confirm":
        head += " · 等待用户确认"
    if t.get("undone"):
        head += " · 已撤销"
    out = [head, "", "**用户**：" + (t.get("user_text") or "").strip()]
    if t.get("attach_label"):
        out.append(f"**这次给的文件**：{t['attach_label']}")
    steps = d.get("steps") or []
    if steps:
        out += ["", "**步骤**："]
        for i, st in enumerate(steps, 1):
            out += _step_line(i, st, results)
    items = (t.get("changes") or {}).get("items") or []
    if items:
        out += ["", "**改动的文件**："]
        for c in items:
            what = "新建" if c.get("created") else "修改"
            line = f"- {what}：{c.get('path')}"
            if c.get("backup"):
                line += f"\n  改前副本：{c['backup']}"
            out.append(line)
        if not (t.get("changes") or {}).get("undoable", True):
            out.append("- （这一轮没留副本，撤销不了）")
    if d.get("text"):
        out += ["", "**回复**：", "", d["text"].strip()]
    if d.get("question"):
        q = d["question"]
        out += ["", "**问用户**：" + str(q.get("question") or q.get("text") or json.dumps(q, ensure_ascii=False))]
    if d.get("error"):
        out += ["", "**出错**：" + d["error"]]
    return out + [""]


def _session_md(s: dict, turns: list[dict], live: dict | None = None) -> list[str]:
    mode = {"code": "代码", "talk": "对话"}.get(s.get("mode"), "通用")
    head = f"## 对话「{s.get('title') or '（无标题）'}」 · {mode}"
    out = [head, "", f"开始于 {_ts(s.get('created_at'))}，最后一次 {_ts(s.get('updated_at'))}"]
    scope = s.get("scope") or {}
    folders, files = scope.get("folders") or [], scope.get("files") or []
    if folders or files:
        out.append("给过的文件 / 文件夹：" + "；".join(map(str, folders + files)))
    out.append("")
    hist = list(s.get("history") or [])
    if live and live.get("messages"):
        hist += live["messages"]
    results = _tool_results(hist)
    for t in turns:
        out += _turn_md(t, results, live=live)
    return out


def pick_sessions(store: Store, session_id: str | None, days: int) -> list[dict]:
    if session_id:
        s = store.get_session(session_id)
        return [s] if s else []
    since = time.time() - days * 86400
    out = []
    for brief in store.list_sessions():
        if (brief.get("updated_at") or 0) >= since:
            s = store.get_session(brief["id"])
            if s:
                out.append(s)
    return out


def _safe_name(s: str) -> str:
    return re.sub(r'[\\/:*?"<>|\x00-\x1f\s]+', "_", s).strip("_")[:40] or "对话"


def export(store: Store, out: Path, *, session_id: str | None = None, days: int = 7,
           cfg: ModelConfig | None = None, log_path: Path | None = None, app_version: str = "",
           live_turns: dict[str, dict] | None = None) -> dict:
    sessions = pick_sessions(store, session_id, days)
    n_turns = 0
    md = ["# 轻舟 操作记录", "",
          f"导出于 {_ts(time.time())}，" + ("当前这个对话" if session_id else f"最近 {days} 天的全部对话") +
          f"，共 {len(sessions)} 个对话。", "",
          "每一步前面 ✓ 是做成了、✗ 是没做成。改前副本是 AI 改文件之前留的原样，可以拿它恢复。", ""]
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.name + ".part")
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
        used: set[str] = set()
        for s in sessions:
            turns = store.list_turns(s["id"])
            n_turns += len(turns)
            live = (live_turns or {}).get(s["id"])
            md += _session_md(s, turns, live=live)
            name = _safe_name(s.get("title") or "")
            base, k = name, 2
            while name in used:
                name, k = f"{base}_{k}", k + 1
            used.add(name)
            hist = list(s.get("history") or [])
            payload = {
                "id": s["id"], "title": s.get("title"), "mode": s.get("mode"),
                "history": hist + list(live["messages"]) if live and live.get("messages") else hist,
                # 较早轮次整理成的摘要（context.py）：模型那时看到的是它，不是 upto 之前的原文
                "ctx_summary": (s.get("meta") or {}).get("ctx_summary"),
            }
            if live and live.get("turn_id"):
                payload["live_turn_id"] = live["turn_id"]
            z.writestr(f"模型消息/{name}.json", json.dumps(payload, ensure_ascii=False, indent=1))
        if not sessions:
            md.append("（这段时间里没有对话）")
        z.writestr("操作记录.md", "\n".join(md))
        z.writestr("环境.txt", _env_text(cfg, app_version))
        if log_path and log_path.is_file():
            data = log_path.read_bytes()
            z.writestr("core.log", data[-LOG_TAIL:])
    tmp.replace(out)
    return {"path": str(out), "sessions": len(sessions), "turns": n_turns, "bytes": out.stat().st_size}


def _env_text(cfg: ModelConfig | None, app_version: str) -> str:
    lines = [f"轻舟 版本：{app_version or '未知'}",
             f"系统：{platform.platform()}（{platform.machine()}）",
             f"Python：{sys.version.split()[0]}"]
    if cfg:
        lines += [f"模型地址：{_mask_url(cfg.base_url) or '未设置'}",
                  f"模型名：{cfg.model}",
                  f"看图：{'开' if cfg.vision else '关'}；思考：{cfg.thinking}；上下文窗口：{cfg.context_window}",
                  f"代理：{_mask_url(cfg.proxy) or '无'}",
                  "密钥：" + ("已设置（不导出）" if cfg.api_key else "未设置")]
    return "\n".join(lines) + "\n"
