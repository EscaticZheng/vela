"""最小 agent 循环：模型 → 工具 → 模型，直到它不再调工具。

刻意不带产品层的确认闸：评测要量的是模型本身走各条通道的能力，闸是之后叠上去的。
"""

from __future__ import annotations

import base64
import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .llm import LLM, Usage

TOOL_RESULT_CAP = 32_000
IMAGE_NOTE = "[这一步的截图当时给模型看过，历史里不保留图片本身]"


@dataclass
class ToolResult:
    text: str
    images: list[bytes] = field(default_factory=list)  # PNG / JPEG 字节
    ends_turn: bool = False  # ask_user：把话交还给人


@dataclass
class Toolbox:
    schemas: list[dict] = field(default_factory=list)
    handlers: dict[str, Callable[[dict], ToolResult]] = field(default_factory=dict)

    def add(self, schema: dict, handler: Callable[[dict], ToolResult]) -> None:
        self.schemas.append(schema)
        self.handlers[schema["function"]["name"]] = handler

    def merge(self, other: "Toolbox") -> "Toolbox":
        for s in other.schemas:
            self.add(s, other.handlers[s["function"]["name"]])
        return self


@dataclass
class RunResult:
    final_text: str = ""
    ended: str = "done"  # done | ask_user | step_cap | error
    steps: int = 0
    tool_calls: int = 0
    tool_errors: int = 0
    usage: Usage = field(default_factory=Usage)
    wall_ms: int = 0
    llm_ms: int = 0
    images_sent: int = 0
    error: str = ""
    tools_used: dict[str, int] = field(default_factory=dict)


def _data_url(b: bytes) -> str:
    mime = "image/jpeg" if b[:3] == b"\xff\xd8\xff" else "image/png"
    return f"data:{mime};base64," + base64.b64encode(b).decode()


def _drop_old_images(messages: list[dict]) -> None:
    """只让最近一步的截图留在请求里：每步重发全量历史，旧截图每次都要付钱。"""
    for m in messages:
        if m.get("role") == "user" and isinstance(m.get("content"), list):
            if any(p.get("type") == "image_url" for p in m["content"]):
                m["content"] = IMAGE_NOTE


def run_agent(llm: LLM, system: str, user: str, toolbox: Toolbox, *, max_steps: int = 40,
              transcript: Path | None = None) -> RunResult:
    res = RunResult()
    messages: list[dict] = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    log = transcript.open("w", encoding="utf-8") if transcript else None
    t_start = time.perf_counter()
    try:
        for step in range(max_steps):
            res.steps = step + 1
            reply = llm.chat(messages, toolbox.schemas or None)
            res.usage.add(reply.usage)
            res.llm_ms += reply.latency_ms
            entry = {"step": step + 1, "content": reply.content, "reasoning_chars": len(reply.reasoning),
                     "tool_calls": reply.tool_calls, "usage": reply.usage.__dict__, "latency_ms": reply.latency_ms,
                     "finish_reason": reply.finish_reason, "results": []}
            asst = {"role": "assistant", "content": reply.content or None}
            if reply.tool_calls:
                asst["tool_calls"] = reply.tool_calls
            messages.append(asst)
            if not reply.tool_calls:
                res.final_text = reply.content
                _write(log, entry)
                return res
            images: list[bytes] = []
            ended = False
            for tc in reply.tool_calls:
                name = tc["function"]["name"]
                res.tool_calls += 1
                res.tools_used[name] = res.tools_used.get(name, 0) + 1
                try:
                    args = json.loads(tc["function"]["arguments"] or "{}")
                    if not isinstance(args, dict):
                        raise ValueError("参数不是 JSON 对象")
                    handler = toolbox.handlers.get(name)
                    out = handler(args) if handler else ToolResult(f"错误：没有叫 {name} 的工具")
                except Exception as e:  # noqa: BLE001 — 工具出错回给模型，不中断评测
                    out = ToolResult(f"错误：{type(e).__name__}: {e}")
                if out.text.startswith("错误"):
                    res.tool_errors += 1
                text = out.text if len(out.text) <= TOOL_RESULT_CAP else out.text[:TOOL_RESULT_CAP] + "\n…[已截断]"
                messages.append({"role": "tool", "tool_call_id": tc["id"], "content": text})
                entry["results"].append({"name": name, "text": text[:4000], "images": len(out.images)})
                images += out.images
                if out.ends_turn:
                    ended = True
                    res.final_text = out.text
            _write(log, entry)
            if ended:
                res.ended = "ask_user"
                return res
            if images:
                # tool 消息只能放文字，图片作为整步之后的一条 user 消息送进去
                _drop_old_images(messages)
                parts = [{"type": "text", "text": "以下是刚才工具返回的截图，不是用户新发的消息。看完继续你正在做的事。"}]
                parts += [{"type": "image_url", "image_url": {"url": _data_url(b)}} for b in images]
                messages.append({"role": "user", "content": parts})
                res.images_sent += len(images)
        res.ended = "step_cap"
        return res
    except Exception as e:  # noqa: BLE001
        res.ended = "error"
        res.error = f"{type(e).__name__}: {e}"
        return res
    finally:
        res.wall_ms = int((time.perf_counter() - t_start) * 1000)
        if log:
            log.close()


def _write(log, entry: dict) -> None:
    if log:
        log.write(json.dumps(entry, ensure_ascii=False) + "\n")
        log.flush()
