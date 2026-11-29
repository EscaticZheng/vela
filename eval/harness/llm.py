"""OpenAI 兼容客户端：只做评测要的事——带工具调用一次、按厂商形状取用量。"""

from __future__ import annotations

import configparser
import json
import time
from dataclasses import dataclass, field
from pathlib import Path

import httpx
from openai import OpenAI

EVAL_DIR = Path(__file__).resolve().parents[1]


@dataclass
class Usage:
    prompt: int = 0
    completion: int = 0
    cached: int | None = None  # None = 端点不报缓存，不是 0
    reasoning: int | None = None

    def add(self, other: "Usage") -> None:
        self.prompt += other.prompt
        self.completion += other.completion
        if other.cached is not None:
            self.cached = (self.cached or 0) + other.cached
        if other.reasoning is not None:
            self.reasoning = (self.reasoning or 0) + other.reasoning


def _usage(u) -> Usage:
    if u is None:
        return Usage()
    d = u.model_dump() if hasattr(u, "model_dump") else dict(u)
    cached = d.get("prompt_cache_hit_tokens")  # DeepSeek
    if cached is None:
        cached = (d.get("prompt_tokens_details") or {}).get("cached_tokens")
    reasoning = (d.get("completion_tokens_details") or {}).get("reasoning_tokens")
    return Usage(d.get("prompt_tokens") or 0, d.get("completion_tokens") or 0, cached, reasoning)


@dataclass
class Reply:
    content: str
    reasoning: str
    tool_calls: list[dict]
    usage: Usage
    latency_ms: int
    finish_reason: str | None


@dataclass
class LLM:
    base_url: str
    api_key: str
    model: str
    thinking: str = "default"  # default | off | low | high | max（deepseek 方言）
    vision: bool = True
    extra_body: dict = field(default_factory=dict)
    proxy: str | None = None

    @classmethod
    def from_config(cls, path: Path | None = None, thinking: str = "default") -> "LLM":
        cfg = configparser.ConfigParser()
        cfg.read(path or EVAL_DIR / "config.ini", encoding="utf-8")
        m = cfg["model"]
        extra = json.loads(m.get("extra_body", "{}") or "{}")
        return cls(m["base_url"], m.get("api_key", ""), m["model"], thinking, m.getboolean("vision", True), extra,
                   m.get("proxy") or None)

    def __post_init__(self) -> None:
        # trust_env=False：本机的代理变量可能是坏的，内网模型也不该走代理；要代理就在 config.ini 里显式写
        self._client = OpenAI(base_url=self.base_url, api_key=self.api_key or "none", timeout=180,
                              http_client=httpx.Client(trust_env=False, proxy=self.proxy, timeout=180))

    def _thinking_body(self) -> dict:
        if self.thinking == "default":
            return {}
        if self.thinking == "off":
            return {"thinking": {"type": "disabled"}}
        return {"thinking": {"type": "enabled"}, "reasoning_effort": self.thinking}

    def chat(self, messages: list[dict], tools: list[dict] | None) -> Reply:
        body = {**self.extra_body, **self._thinking_body()}
        kw = {"model": self.model, "messages": messages}
        if tools:
            kw["tools"] = tools
        if body:
            kw["extra_body"] = body
        last = None
        for attempt in range(3):
            t0 = time.perf_counter()
            try:
                r = self._client.chat.completions.create(**kw)
                break
            except Exception as e:  # noqa: BLE001 — 网络抖动重试两次，其余照抛
                last = e
                if attempt == 2 or getattr(e, "status_code", 500) < 500 and not isinstance(e, httpx.TransportError):
                    raise
                time.sleep(3 * (attempt + 1))
        else:  # pragma: no cover
            raise last  # type: ignore[misc]
        ms = int((time.perf_counter() - t0) * 1000)
        ch = r.choices[0]
        msg = ch.message
        calls = []
        for tc in msg.tool_calls or []:
            calls.append({"id": tc.id, "type": "function",
                          "function": {"name": tc.function.name, "arguments": tc.function.arguments or "{}"}})
        reasoning = getattr(msg, "reasoning_content", None) or ""
        return Reply(msg.content or "", reasoning, calls, _usage(r.usage), ms, ch.finish_reason)
