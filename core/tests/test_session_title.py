"""新对话的标题：先是截断的原话，和第一轮并行让模型概括一个；人在这期间改过名就不动。"""
import asyncio
import threading
import time

import pytest
from fastapi.testclient import TestClient

from vela_core import agent, server
from vela_core.config import ModelConfig
from vela_core.llm import StepResult
from vela_core.server import create_app


class TitleLLM:
    reply = "季度销售表汇总"
    gate: threading.Event | None = None
    seen: list = []

    def __init__(self, cfg):
        self.cfg = cfg

    async def stream(self, messages, tools):
        TitleLLM.seen.append((self.cfg, messages))
        if TitleLLM.gate:
            await asyncio.to_thread(TitleLLM.gate.wait, 5)
        yield "text", TitleLLM.reply
        yield "done", StepResult(content=TitleLLM.reply)

    async def close(self):
        pass


@pytest.fixture
def client(tmp_path, monkeypatch):
    TitleLLM.reply, TitleLLM.gate, TitleLLM.seen = "季度销售表汇总", None, []
    monkeypatch.setattr("vela_core.config.ConfigStore.load",
                        lambda self: ModelConfig(base_url="http://x", model="m", thinking="default"))

    async def fake_run_turn(**kw):
        kw["ctl"].emit({"type": "done", "status": "done", "display": {}})

    monkeypatch.setattr(agent, "run_turn", fake_run_turn)
    monkeypatch.setattr(server, "LLM", TitleLLM)
    return TestClient(create_app(tmp_path / "data", "tk"), headers={"x-vela-token": "tk"})


def _title(c, sid, want, timeout=2.0):
    end = time.time() + timeout
    while time.time() < end:
        t = c.get(f"/api/sessions/{sid}").json()["title"]
        if t == want:
            return t
        time.sleep(0.02)
    return c.get(f"/api/sessions/{sid}").json()["title"]


LONG = "你好，麻烦帮我把附件里这个季度各个门店的销售数据按区域汇总一下，再算一下环比"


def test_first_turn_gets_a_summarized_title(client):
    sid = client.post("/api/sessions", json={"mode": "chat"}).json()["id"]
    client.post(f"/api/sessions/{sid}/turns", json={"text": LONG})
    assert _title(client, sid, "季度销售表汇总") == "季度销售表汇总"
    cfg, msgs = TitleLLM.seen[0]
    assert cfg.thinking == "off"  # 起个标题不用思考
    assert LONG in msgs[0]["content"]


def test_later_turns_do_not_retitle(client):
    sid = client.post("/api/sessions", json={"mode": "chat"}).json()["id"]
    client.post(f"/api/sessions/{sid}/turns", json={"text": LONG})
    _title(client, sid, "季度销售表汇总")
    TitleLLM.reply = "别的标题"
    time.sleep(0.1)
    client.post(f"/api/sessions/{sid}/turns", json={"text": "再按月份拆一下"})
    time.sleep(0.2)
    assert client.get(f"/api/sessions/{sid}").json()["title"] == "季度销售表汇总"
    assert len(TitleLLM.seen) == 1


def test_rename_while_summarizing_wins(client):
    TitleLLM.gate = threading.Event()
    sid = client.post("/api/sessions", json={"mode": "chat"}).json()["id"]
    client.post(f"/api/sessions/{sid}/turns", json={"text": LONG})
    client.patch(f"/api/sessions/{sid}", json={"title": "我自己起的名"})
    TitleLLM.gate.set()
    time.sleep(0.3)
    assert client.get(f"/api/sessions/{sid}").json()["title"] == "我自己起的名"


def test_model_failure_keeps_the_truncated_text(client, monkeypatch):
    async def boom(*a, **k):
        raise RuntimeError("down")
    monkeypatch.setattr(agent, "summarize_title", boom)
    sid = client.post("/api/sessions", json={"mode": "chat"}).json()["id"]
    client.post(f"/api/sessions/{sid}/turns", json={"text": LONG})
    time.sleep(0.2)
    assert client.get(f"/api/sessions/{sid}").json()["title"] == agent._title(LONG)


@pytest.mark.parametrize("raw,want", [
    ("标题：「季度销售汇总」。", "季度销售汇总"),
    ("\n\n**门店数据按区域汇总**\n解释一下", "门店数据按区域汇总"),
    ("", ""),
])
def test_summarize_title_cleans_model_output(raw, want):
    class L:
        async def stream(self, messages, tools):
            if raw:
                yield "text", raw
            yield "done", StepResult(content=raw)
    assert asyncio.run(agent.summarize_title(L(), "x")) == want


def test_turn_uses_think_pref(client, monkeypatch):
    """思考强度按输入框底下这个模式选的：对话默认关、代码默认高，改了下一句话起生效，两个模式互不影响。"""
    got = []

    async def fake_run_turn(**kw):
        got.append(kw["llm"].cfg.thinking)
        kw["ctl"].emit({"type": "done", "status": "done", "display": {}})

    monkeypatch.setattr(agent, "run_turn", fake_run_turn)
    sid = client.post("/api/sessions", json={"mode": "chat"}).json()["id"]
    client.post(f"/api/sessions/{sid}/turns", json={"text": "第一句"})
    _wait(lambda: len(got) == 1)
    assert client.put("/api/prefs", json={"think_chat": "high"}).json()["think_chat"] == "high"
    client.post(f"/api/sessions/{sid}/turns", json={"text": "第二句"})
    _wait(lambda: len(got) == 2)
    assert got == ["off", "high"]
    assert client.get("/api/prefs").json()["think_code"] == "high"  # 代码模式那份没被动


def _wait(cond, timeout=2.0):
    end = time.time() + timeout
    while time.time() < end and not cond():
        time.sleep(0.02)
