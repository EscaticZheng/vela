"""OpenAI 兼容的流式客户端（支持任意 OpenAI 兼容接口）。

只做 agent 循环要的事：流式出正文 / 思考，收齐工具调用，按厂商形状取用量。
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
import time
from dataclasses import dataclass, field
from typing import AsyncIterator

import httpx
from openai import APIConnectionError, APIStatusError, APITimeoutError, AsyncOpenAI

from .config import ModelConfig


def _log(msg: str) -> None:
    """写到 stderr（外壳会收进 core.log）：只记耗时、字节数和错误类型，绝不写密钥或正文。"""
    print(f"[vela_llm {time.strftime('%H:%M:%S')}] {msg}", file=sys.stderr, flush=True)


class _StreamCancelled(Exception):
    """用户主动点了停止：用于立刻打断等待与重试，不对外报错。"""


async def _sleep_cancelable(seconds: float, cancel: asyncio.Event | None) -> None:
    if cancel is None:
        await asyncio.sleep(seconds)
        return
    if cancel.is_set():
        raise _StreamCancelled
    try:
        await asyncio.wait_for(cancel.wait(), timeout=seconds)
    except asyncio.TimeoutError:
        return
    raise _StreamCancelled


async def _iter_cancelable(aiter, cancel: asyncio.Event | None):
    """在同一个 Task 中消费异步迭代器，避免跨 Context 推进生成器；cancel 触发时立刻取消生产者并关闭流。"""
    if cancel is None:
        async for item in aiter:
            yield item
        return
    if cancel.is_set():
        raise _StreamCancelled
    q: asyncio.Queue = asyncio.Queue(maxsize=1)

    async def pump() -> None:
        try:
            async for item in aiter:
                await q.put((0, item))
            await q.put((1, None))
        except BaseException as e:  # noqa: BLE001
            await q.put((2, e))

    prod = asyncio.create_task(pump())
    stop = asyncio.create_task(cancel.wait())
    try:
        while True:
            if cancel.is_set():
                raise _StreamCancelled
            get = asyncio.create_task(q.get())
            done, _ = await asyncio.wait({get, stop}, return_when=asyncio.FIRST_COMPLETED)
            if stop in done:
                if not get.done():
                    get.cancel()
                    try:
                        await get
                    except BaseException:  # noqa: BLE001
                        pass
                raise _StreamCancelled
            kind, val = get.result()
            if kind == 0:
                yield val
            elif kind == 1:
                return
            else:
                raise val
    finally:
        if not stop.done():
            stop.cancel()
            try:
                await stop
            except asyncio.CancelledError:
                pass
        if not prod.done():
            prod.cancel()
        try:
            await prod
        except BaseException:  # noqa: BLE001
            pass

# 只在本地簿记、绝不能发给接口的消息字段
_LOCAL_KEYS = ("reasoning_content", "vela_turn", "vela_plain")  # vela_turn：这条用户消息开的是哪一轮（「从这里重来」按它截历史）；vela_plain：贴了图的那句去掉图后的文字


class ModelUnavailable(RuntimeError):
    """连不上 / 被拒：给用户的话已经写好在 message 里。"""


class ContextOverflow(ModelUnavailable):
    """请求超了模型的上下文窗口：调用方压一压 messages 还能再发一次。"""


CONTEXT_FULL = "这个对话内容太多，模型一次装不下了。开一个新对话接着做（可以把要点说一句带过去）。"
# vLLM：「maximum context length is 131072 tokens」「longer than the maximum model length」；
# OpenAI 系：context_length_exceeded；其他网关：prompt is too long / too many tokens / 上下文超长
_OVERFLOW = re.compile(r"context.?length|maximum model length|max_model_len|context window|too many tokens|"
                       r"prompt is too long|input is too long|longer than the maximum|exceeds? the (?:model'?s? )?"
                       r"(?:maximum|max|context)|上下文|超长", re.I)


def _is_overflow(e: APIStatusError) -> bool:
    if e.status_code not in (400, 413, 422):
        return False
    return bool(_OVERFLOW.search(_status_text(e)))


def _is_temp_unsupported(e: APIStatusError) -> bool:
    """推理模型或特定网关拒绝自定义 temperature 时返回 400/422：识别后自动剥离重试，不打断用户。"""
    if e.status_code not in (400, 422):
        return False
    return "temperature" in _status_text(e).lower()


@dataclass
class Usage:
    prompt: int = 0
    completion: int = 0
    cached: int | None = None  # None = 端点不报缓存，不是 0

    def add(self, o: "Usage") -> None:
        self.prompt += o.prompt
        self.completion += o.completion
        if o.cached is not None:
            self.cached = (self.cached or 0) + o.cached


@dataclass
class StepResult:
    content: str = ""
    reasoning: str = ""
    tool_calls: list[dict] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
    finish_reason: str | None = None


def _usage(u) -> Usage:
    if u is None:
        return Usage()
    d = u.model_dump() if hasattr(u, "model_dump") else dict(u)
    cached = d.get("prompt_cache_hit_tokens")
    if cached is None:
        cached = (d.get("prompt_tokens_details") or {}).get("cached_tokens")
    return Usage(d.get("prompt_tokens") or 0, d.get("completion_tokens") or 0, cached)


def _status_text(e: APIStatusError) -> str:
    """4xx 是请求本身被拒，重试也一样：说清楚并带上服务给的原因，不然导出的操作记录里只剩一个数字。"""
    detail = ""
    body = e.body if isinstance(e.body, dict) else {}
    err = body.get("error") if isinstance(body.get("error"), dict) else body
    if isinstance(err, dict) and err.get("message"):
        detail = str(err["message"])
    elif getattr(e, "message", None):
        detail = str(e.message)
    detail = f"：{detail[:300]}" if detail else ""
    if e.status_code >= 500:
        return f"模型服务返回错误（{e.status_code}{detail}）。稍后再试，或请给你配置服务的人看一下。"
    return f"模型服务拒绝了这次请求（{e.status_code}{detail}）。重试多半还是一样，请把操作记录发给给你配置服务的人。"


def _strip_local(messages: list[dict]) -> list[dict]:
    out = []
    for m in messages:
        # 既没正文也没工具调用的 assistant（模型那一步回了个空）：DeepSeek 整个请求 400
        # 「content or tool_calls must be set」，存进历史后这个对话之后每一轮都发不出去。老历史里已经有的在这里跳过
        if m.get("role") == "assistant" and not m.get("content") and not m.get("tool_calls"):
            continue
        if any(k in m for k in _LOCAL_KEYS):
            m = {k: v for k, v in m.items() if k not in _LOCAL_KEYS}
        if m.get("tool_calls") and any(not _json_ok(tc.get("function", {}).get("arguments")) for tc in m["tool_calls"]):
            m = {**m, "tool_calls": [_fix_args(tc) for tc in m["tool_calls"]]}
        out.append(m)
    return out


def _json_ok(s) -> bool:
    try:
        json.loads(s or "{}")
        return True
    except (TypeError, ValueError):
        return False


def _fix_args(tc: dict) -> dict:
    """模型吐出的参数不是合法 JSON（截断 / 少逗号）：vLLM 等网关渲染历史时要解析它，整个请求 400
    「Expecting ',' delimiter: line 1 column …」，存进历史后这个对话之后每一轮都发不出去。
    发出去时换成 {}（那一步的工具结果已经告诉模型参数不合法），本地历史不动。"""
    f = tc.get("function") or {}
    if _json_ok(f.get("arguments")):
        return tc
    return {**tc, "function": {**f, "arguments": "{}"}}


def thinking_body(cfg: ModelConfig) -> dict:
    if cfg.thinking_dialect != "deepseek" or cfg.thinking == "default":
        return {}
    if cfg.thinking == "off":
        return {"thinking": {"type": "disabled"}}
    return {"thinking": {"type": "enabled"}, "reasoning_effort": cfg.thinking}


class LLM:
    def __init__(self, cfg: ModelConfig, *, cancel: asyncio.Event | None = None):
        self.cfg = cfg
        self._cancel = cancel
        self._drop_temp = False
        # trust_env=False：内网模型不该走系统代理（办公机的代理设置五花八门）；要代理就在配置里显式写
        # 连接 10 秒：域名解析得到、地址却不通（不在办公网、连着别的 VPN）时，180 秒 × 3 次重试 = 干等 9 分钟才报错
        timeout = httpx.Timeout(180, connect=10)
        self._client = AsyncOpenAI(
            base_url=cfg.base_url, api_key=cfg.api_key or "none", timeout=timeout, max_retries=0,
            http_client=httpx.AsyncClient(trust_env=False, proxy=cfg.proxy or None, timeout=timeout))

    def set_cancel(self, cancel: asyncio.Event | None) -> None:
        self._cancel = cancel

    async def stream(self, messages: list[dict], tools: list[dict] | None, *,
                     tool_choice: str | None = None,
                     cancel: asyncio.Event | None = None) -> AsyncIterator[tuple[str, object]]:
        """逐条产出 ("text", 片段) / ("reasoning", 片段) / ("tool_args", (工具名, 已收到的参数))，
        最后一条是 ("done", StepResult)。cancel 触发时立刻中断等待与连接，不再重试。"""
        ev = cancel if cancel is not None else self._cancel
        body = {**self.cfg.extra_body, **thinking_body(self.cfg)}
        kw: dict = {"model": self.cfg.model, "messages": _strip_local(messages), "stream": True,
                    "stream_options": {"include_usage": True}}
        if self.cfg.temperature is not None and not self._drop_temp and body.get("thinking", {}).get("type") != "enabled":
            kw["temperature"] = self.cfg.temperature
        if tools:
            kw["tools"] = tools
            if tool_choice:
                kw["tool_choice"] = tool_choice
        if body:
            kw["extra_body"] = body
        req_kb = len(json.dumps(kw, ensure_ascii=False).encode("utf-8", "replace")) / 1024
        n_tools = len(tools) if tools else 0
        t0 = time.monotonic()
        first_at: float | None = None
        _log(f"发起请求 model={self.cfg.model} msgs={len(kw['messages'])} tools={n_tools} body={req_kb:.1f}KB")
        for attempt in range(3):
            if ev and ev.is_set():
                _log(f"请求已取消（未发出，耗时 {time.monotonic() - t0:.1f}s）")
                return
            sent = False  # 已经往外交过片段：再重试界面上会出现两遍，只能报错
            try:
                async for item in _iter_cancelable(self._stream_once(kw), ev):
                    if first_at is None and item[0] != "done":
                        first_at = time.monotonic() - t0
                    sent = sent or item[0] != "done"
                    yield item
                total = time.monotonic() - t0
                _log(f"请求完成 model={self.cfg.model} 首包={first_at if first_at is not None else total:.2f}s 总计={total:.2f}s")
                return
            except _StreamCancelled:
                _log(f"请求已按用户停止中断 model={self.cfg.model} 耗时={time.monotonic() - t0:.2f}s")
                return
            except httpx.TransportError as e:
                if ev and ev.is_set():
                    _log(f"请求中断且已取消 model={self.cfg.model} 耗时={time.monotonic() - t0:.2f}s")
                    return
                _log(f"流传输异常({attempt + 1}/3) {type(e).__name__}: {e} sent={sent} 耗时={time.monotonic() - t0:.1f}s")
                # 流读到一半断了 / 读超时（api.deepseek.com 实测：四路并发跑 A/B，两路整轮死在 ReadError / ReadTimeout）。
                # 还没吐出任何东西就整步重来，什么都没执行过，重来是安全的
                if sent or attempt == 2:
                    raise ModelUnavailable("和模型服务的连接中途断了。说「继续」接着做；总是这样就请给你配置服务的人看一下网络。") from e
                try:
                    await _sleep_cancelable(2 * (attempt + 1), ev)
                except _StreamCancelled:
                    _log(f"重试等待已取消 model={self.cfg.model} 耗时={time.monotonic() - t0:.2f}s")
                    return

    async def _stream_once(self, kw: dict) -> AsyncIterator[tuple[str, object]]:
        res = StepResult()
        slots: dict[int, dict] = {}
        ev = self._cancel
        stream = None
        for attempt in range(3):
            if ev and ev.is_set():
                raise _StreamCancelled
            try:
                stream = await self._client.chat.completions.create(**kw)
                break
            except APITimeoutError as e:
                if ev and ev.is_set():
                    raise _StreamCancelled from None
                is_connect = isinstance(getattr(e, "__cause__", None), httpx.ConnectTimeout)
                _log(f"请求超时({attempt + 1}/3) connect={is_connect} {type(e).__name__}: {e}")
                if not is_connect:
                    # TCP 已连上但等首包超 180 秒没有任何响应（典型场景：大包被网络中间件/WAF/MTU 静默丢弃或服务挂死）：
                    # 不再重试 3 次白等 9 分钟，直接报清楚原因
                    raise ModelUnavailable(
                        "等模型回复超过 3 分钟没有任何响应（已连上服务，但一直没有返回内容）。"
                        "可能是网络中间件拦截了较大的请求，或模型服务正忙；请稍后再试，或把操作记录发给 IT 排查。"
                    ) from e
                if attempt == 2:
                    raise ModelUnavailable("连不上模型服务。检查网络，或请给你配置服务的人确认服务是否正常。") from e
            except APIConnectionError as e:
                if ev and ev.is_set():
                    raise _StreamCancelled from None
                _log(f"连接失败({attempt + 1}/3) {type(e).__name__}: {e}")
                if attempt == 2:
                    raise ModelUnavailable("连不上模型服务。检查网络，或请给你配置服务的人确认服务是否正常。") from e
            except APIStatusError as e:
                _log(f"服务端错误({attempt + 1}/3) HTTP {e.status_code}")
                if "temperature" in kw and _is_temp_unsupported(e):
                    _log("模型不支持自定义 temperature，已自动去掉该参数重试")
                    self._drop_temp = True
                    kw.pop("temperature", None)
                    continue
                if e.status_code in (401, 403):
                    raise ModelUnavailable("模型服务拒绝了访问（密钥不对或没有权限）。请在设置里核对，或问给你密钥的人。") from e
                if _is_overflow(e):
                    raise ContextOverflow(CONTEXT_FULL + "\n（" + _status_text(e).split("。")[0] + "）") from e
                if e.status_code < 500 or attempt == 2:
                    raise ModelUnavailable(_status_text(e)) from e
            await _sleep_cancelable(2 * (attempt + 1), ev)
        try:
            async for chunk in stream:
                if getattr(chunk, "usage", None):
                    res.usage = _usage(chunk.usage)
                if not chunk.choices:
                    continue
                ch = chunk.choices[0]
                d = ch.delta
                if ch.finish_reason:
                    res.finish_reason = ch.finish_reason
                rc = getattr(d, "reasoning_content", None)
                if rc:
                    res.reasoning += rc
                    yield "reasoning", rc
                if d.content:
                    res.content += d.content
                    yield "text", d.content
                for tc in d.tool_calls or []:
                    s = slots.setdefault(tc.index, {"id": "", "name": "", "arguments": ""})
                    if tc.id:
                        s["id"] = tc.id
                    if tc.function and tc.function.name:
                        s["name"] += tc.function.name
                    if tc.function and tc.function.arguments:
                        s["arguments"] += tc.function.arguments
                    if s["name"]:
                        yield "tool_args", (s["name"], s["arguments"])
        finally:
            close = getattr(stream, "close", None)
            if close:
                try:
                    await close()
                except Exception:  # noqa: BLE001
                    pass
        for i in sorted(slots):
            s = slots[i]
            res.tool_calls.append({"id": s["id"] or f"call_{i}", "type": "function",
                                   "function": {"name": s["name"], "arguments": s["arguments"] or "{}"}})
        yield "done", res

    async def close(self) -> None:
        await self._client.close()
