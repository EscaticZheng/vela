"""流读到一半断了：还没吐出东西就整步重来；已经吐出片段就报清楚的错，不再以 ReadError 整轮死掉。"""
import asyncio

import httpx
import pytest

from vela_core import llm as llm_mod
from vela_core.config import ModelConfig
from vela_core.llm import LLM, ModelUnavailable, StepResult


def _llm(monkeypatch, plan):
    m = LLM(ModelConfig(base_url="http://127.0.0.1:9", model="x"))
    calls = []

    async def once(kw):
        calls.append(1)
        kind = plan.pop(0)
        if kind == "partial-then-drop":
            yield "text", "半句"
            raise httpx.ReadError("drop")
        if kind == "drop":
            raise httpx.ReadTimeout("stall")
        yield "text", "好"
        yield "done", StepResult(content="好")

    monkeypatch.setattr(m, "_stream_once", once)
    real = asyncio.sleep
    monkeypatch.setattr(llm_mod.asyncio, "sleep", lambda s: real(0))
    return m, calls


async def _collect(m):
    return [x async for x in m.stream([{"role": "user", "content": "hi"}], None)]


def test_drop_before_output_retries(monkeypatch):
    m, calls = _llm(monkeypatch, ["drop", "drop", "ok"])
    out = asyncio.run(_collect(m))
    assert len(calls) == 3 and out[-1][0] == "done" and out[0] == ("text", "好")


def test_drop_after_output_is_clear_error(monkeypatch):
    m, calls = _llm(monkeypatch, ["partial-then-drop", "ok"])
    with pytest.raises(ModelUnavailable, match="中途断了"):
        asyncio.run(_collect(m))
    assert len(calls) == 1


def test_gives_up_after_three(monkeypatch):
    m, calls = _llm(monkeypatch, ["drop", "drop", "drop"])
    with pytest.raises(ModelUnavailable):
        asyncio.run(_collect(m))
    assert len(calls) == 3
