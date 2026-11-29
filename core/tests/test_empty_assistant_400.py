"""模型某一步回了个空（没正文也没工具调用）：DeepSeek 对这种 assistant 消息整个请求 400
「content or tool_calls must be set」，存进历史后这个对话之后每一轮都 0.2 秒报 400（2026-10-30 用户操作记录）。"""
from openai import APIStatusError
import httpx

from vela_core.llm import _status_text, _strip_local


def test_empty_assistant_dropped_when_sending():
    msgs = [{"role": "user", "content": "a"},
            {"role": "assistant", "content": None},
            {"role": "assistant", "content": ""},
            {"role": "user", "content": "[核对结果：…]"},
            {"role": "assistant", "content": None, "tool_calls": [{"id": "1"}]},
            {"role": "tool", "tool_call_id": "1", "content": "x"},
            {"role": "assistant", "content": "ok"}]
    out = _strip_local(msgs)
    assert [m["role"] for m in out] == ["user", "user", "assistant", "tool", "assistant"]
    assert out[2]["tool_calls"]


def test_4xx_text_carries_reason_and_does_not_say_retry():
    req = httpx.Request("POST", "https://x/chat/completions")
    body = {"error": {"message": "Invalid assistant message: content or tool_calls must be set"}}
    e = APIStatusError("bad", response=httpx.Response(400, request=req), body=body)
    t = _status_text(e)
    assert "400" in t and "content or tool_calls must be set" in t and "稍后再试" not in t
    e5 = APIStatusError("bad", response=httpx.Response(502, request=req), body=None)
    assert "稍后再试" in _status_text(e5)
