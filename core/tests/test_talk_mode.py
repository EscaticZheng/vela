"""对话模式（talk）：零工具省 token、可选联网研究工具、只读参考文件、API 隔离与一键转通用/代码模式。"""
import asyncio
import time

import pytest
from fastapi.testclient import TestClient

from vela_core import agent
from vela_core.config import ModelConfig
from vela_core.llm import StepResult, Usage
from vela_core.server import create_app
from vela_core.store import Store


class CaptureLLM:
    def __init__(self, script):
        self.script = list(script)
        self.calls: list[tuple[list[dict], list[dict]]] = []

    async def stream(self, messages, tools):
        self.calls.append(([dict(m) for m in messages], list(tools or [])))
        step = self.script.pop(0)
        if step.content:
            yield "text", step.content
        yield "done", step


def _run_talk(tmp_path, script, *, text="你好，介绍下 Rust 所有权", files=None, web_search=False, browser=None):
    store = Store(tmp_path / "db.sqlite")
    s = store.create_session("talk")
    if files:
        store.update_session(s["id"], scope={"folders": [], "files": [str(p) for p in files]})
    t = store.create_turn(s["id"], text, "")
    events = []

    async def go():
        ctl = agent.TurnControl(emit=events.append)
        llm = CaptureLLM(script)
        await agent.run_turn(
            llm=llm, store=store, session_id=s["id"], turn_id=t["id"], user_text=text,
            ctl=ctl, data_dir=tmp_path, vision=True, browser=browser, web_search=web_search,
        )
        return llm

    llm = asyncio.run(go())
    return store, s["id"], t["id"], events, llm


def test_talk_mode_zero_tools_and_short_prompt(tmp_path):
    script = [StepResult(content="所有权有三条核心规则。", usage=Usage(prompt=120, completion=45))]
    store, sid, tid, _, llm = _run_talk(tmp_path, script)
    assert len(llm.calls) == 1
    msgs, tools = llm.calls[0]
    assert tools == []  # 未开联网时零工具 schema，兼容不支持 tool calling 的模型且省 token
    sys_prompt = msgs[0]["content"]
    assert "纯聊天" in sys_prompt
    assert len(sys_prompt) < 400
    assert "save_procedure" not in sys_prompt
    assert "move_files" not in sys_prompt
    turn = store.list_turns(sid)[0]
    assert turn["id"] == tid
    assert turn["display"]["text"] == "所有权有三条核心规则。"
    assert turn["display"]["usage"]["prompt"] == 120
    assert turn["display"]["usage"]["completion"] == 45


def test_talk_mode_web_search_attaches_only_research_tools(tmp_path):
    script = [StepResult(content="已查证。")]
    _, _, _, _, llm = _run_talk(tmp_path, script, web_search=True, browser=object())
    msgs, tools = llm.calls[0]
    names = {t["function"]["name"] for t in tools}
    assert names == {"web_search", "web_read"}
    assert "已开启联网搜索" in msgs[0]["content"]


def test_talk_mode_reference_files_read_only(tmp_path):
    ref = tmp_path / "notes.md"
    ref.write_text("# 项目要点\n预算上限 50 万元，周期 3 个月。\n", encoding="utf-8")
    script = [StepResult(content="预算上限是 50 万元。")]
    _, _, _, _, llm = _run_talk(tmp_path, script, text="预算上限是多少？", files=[ref])
    msgs, tools = llm.calls[0]
    assert tools == []
    user_content = msgs[-1]["content"]
    assert "参考文件：notes.md" in user_content
    assert "预算上限 50 万元" in user_content
    assert ref.read_text(encoding="utf-8").startswith("# 项目要点")


@pytest.fixture
def api_client(tmp_path, monkeypatch):
    monkeypatch.setenv("VELA_NO_SCHEDULER", "1")
    monkeypatch.setattr("vela_core.config.ConfigStore.load",
                        lambda self: ModelConfig(base_url="http://x", model="m", thinking="off"))

    async def fake_run_turn(**kw):
        store = kw["store"]
        sid = kw["session_id"]
        tid = kw["turn_id"]
        disp = {"text": f"回复：{kw['user_text']}", "steps": [], "files": [],
                "usage": {"prompt": 80, "completion": 20, "cached": None}}
        store.finish_turn(tid, display=disp, changes="{}", status="done")
        kw["ctl"].emit({"type": "done", "status": "done", "display": disp})

    monkeypatch.setattr(agent, "run_turn", fake_run_turn)
    return TestClient(create_app(tmp_path / "data", "tk"), headers={"x-vela-token": "tk"})


def test_talk_mode_api_isolation_scope_and_prefs(api_client, tmp_path):
    # 创建 talk / chat 会话互相隔离
    t_s = api_client.post("/api/sessions", json={"mode": "talk"}).json()
    c_s = api_client.post("/api/sessions", json={"mode": "chat"}).json()
    assert t_s["mode"] == "talk" and c_s["mode"] == "chat"

    talk_ids = [x["id"] for x in api_client.get("/api/sessions?mode=talk").json()]
    chat_ids = [x["id"] for x in api_client.get("/api/sessions?mode=chat").json()]
    assert talk_ids == [t_s["id"]]
    assert chat_ids == [c_s["id"]]

    # talk 模式不允许分组
    g = api_client.post("/api/session-groups", json={"name": "报销"}).json()
    assert api_client.patch(f"/api/sessions/{t_s['id']}", json={"group_id": g["id"]}).status_code == 409

    # talk 模式允许添加参考文件，但拒绝文件夹
    ref = tmp_path / "memo.txt"
    ref.write_text("hello", encoding="utf-8")
    folder = tmp_path / "dir_a"
    folder.mkdir()
    assert api_client.post(f"/api/sessions/{t_s['id']}/scope", json={"add": [str(folder)]}).status_code == 400
    r = api_client.post(f"/api/sessions/{t_s['id']}/scope", json={"add": [str(ref)]})
    assert r.status_code == 200
    assert str(ref.resolve()) in [str(p) for p in r.json()["scope"]["files"]]

    # prefs 支持 think_talk 和 talk_web
    pr = api_client.put("/api/prefs", json={"think_talk": "high", "talk_web": "on"})
    assert pr.status_code == 200
    assert pr.json()["think_talk"] == "high"
    assert pr.json()["talk_web"] == "on"


def test_handoff_to_chat_and_code_injects_context(api_client, tmp_path):
    # 在 talk 模式完成一轮对话并附带一个参考文件
    ref = tmp_path / "spec.md"
    ref.write_text("接口规范", encoding="utf-8")
    src = api_client.post("/api/sessions", json={"mode": "talk"}).json()
    api_client.patch(f"/api/sessions/{src['id']}", json={"title": "登录接口方案"})
    api_client.post(f"/api/sessions/{src['id']}/scope", json={"add": [str(ref)]})
    assert api_client.post(f"/api/sessions/{src['id']}/turns", json={"text": "帮我定一个 JWT 刷新方案"}).status_code == 200
    # 等待异步 fake_run_turn 落盘
    for _ in range(50):
        cur = api_client.get(f"/api/sessions/{src['id']}").json()
        if cur["turns"] and cur["turns"][0]["status"] == "done":
            break
        time.sleep(0.02)

    # 1. 转到通用模式（chat）：带走上下文和参考文件
    r_chat = api_client.post(f"/api/sessions/{src['id']}/handoff", json={"target_mode": "chat"})
    assert r_chat.status_code == 200
    dst_chat = r_chat.json()
    assert dst_chat["mode"] == "chat"
    assert dst_chat["title"] == "登录接口方案"
    assert dst_chat["meta"]["handoff"]["from_id"] == src["id"]
    assert "JWT 刷新方案" in dst_chat["meta"]["handoff"]["context"]
    assert str(ref.resolve()) in [str(p) for p in dst_chat["scope"]["files"]]

    # 2. 转到代码模式（code）：缺少文件夹返回 400，给出文件夹后正常创建并绑定
    assert api_client.post(f"/api/sessions/{src['id']}/handoff", json={"target_mode": "code"}).status_code == 400
    proj = tmp_path / "myproj"
    proj.mkdir()
    r_code = api_client.post(f"/api/sessions/{src['id']}/handoff",
                             json={"target_mode": "code", "folder": str(proj)})
    assert r_code.status_code == 200
    dst_code = r_code.json()
    assert dst_code["mode"] == "code"
    assert dst_code["meta"]["handoff"]["from_id"] == src["id"]
    assert str(proj.resolve()) in [str(p) for p in dst_code["scope"]["folders"]]


def test_handoff_context_injected_into_system_prompt(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    s = store.create_session("chat")
    store.update_session(s["id"], meta={
        "handoff": {
            "from_id": "abc",
            "from_mode": "talk",
            "from_title": "周报大纲",
            "turns": 2,
            "context": "用户：列出本周三件重点\n助手：1. 完成对话模式 MVP",
        }
    })
    t = store.create_turn(s["id"], "把它做成 Word 放桌面", "")

    async def go():
        ctl = agent.TurnControl(emit=lambda ev: None)
        llm = CaptureLLM([StepResult(content="好的")])
        await agent.run_turn(llm=llm, store=store, session_id=s["id"], turn_id=t["id"],
                             user_text="把它做成 Word 放桌面", ctl=ctl, data_dir=tmp_path, vision=True)
        return llm

    llm = asyncio.run(go())
    sys_prompt = llm.calls[0][0][0]["content"]
    assert "从「对话」模式「周报大纲」带入的讨论上下文" in sys_prompt
    assert "完成对话模式 MVP" in sys_prompt


def test_talk_tones_and_custom_persona_prompt(tmp_path):
    from vela_core import prompts

    seen = set()
    for tid in ("natural", "concise", "warm", "candid", "pro"):
        sp = prompts.talk_system(web=False, tone=tid)
        assert sp not in seen
        seen.add(sp)
    assert "客服腔" in prompts.talk_system(tone="natural")
    assert "先接人，不接活" in prompts.talk_system(tone="warm")
    assert "别顺着哄" in prompts.talk_system(tone="candid")

    # 自定义角色优先于内置语气，同时保留联网搜索约束
    custom = prompts.talk_system(web=True, tone="warm", persona_prompt="你是毒舌老友，平时互怼惯了。")
    assert custom.startswith("你是毒舌老友，平时互怼惯了。")
    assert "已开启联网搜索" in custom
    assert "先接人，不接活" not in custom


def test_talk_personas_crud_and_prefs(api_client):
    r0 = api_client.get("/api/talk/presets")
    assert r0.status_code == 200
    d0 = r0.json()
    assert [t["id"] for t in d0["tones"]] == ["natural", "concise", "warm", "candid", "pro"]
    assert d0["active_tone"] == "natural" and d0["active_persona"] == "" and d0["personas"] == []

    # 校验空字段
    assert api_client.post("/api/talk/personas", json={"name": "", "prompt": "x"}).status_code == 400
    assert api_client.post("/api/talk/personas", json={"name": "评审", "prompt": "  "}).status_code == 400

    # 新建并自动启用
    r1 = api_client.post("/api/talk/personas", json={"name": "毒舌评审", "prompt": "说话直接不客套"})
    assert r1.status_code == 200
    pid = r1.json()["item"]["id"]
    assert r1.json()["active_persona"] == pid
    assert len(r1.json()["personas"]) == 1

    # 编辑
    r2 = api_client.put(f"/api/talk/personas/{pid}", json={"name": "资深评审", "prompt": "先指核心风险"})
    assert r2.status_code == 200
    assert r2.json()["item"]["name"] == "资深评审"
    assert r2.json()["item"]["prompt"] == "先指核心风险"

    # 切回内置语气
    api_client.put("/api/prefs", json={"talk_tone": "candid", "talk_persona": ""})
    d_tone = api_client.get("/api/talk/presets").json()
    assert d_tone["active_tone"] == "candid" and d_tone["active_persona"] == ""

    # 再次启用后删除，自动回退清空 active_persona
    api_client.put("/api/prefs", json={"talk_persona": pid})
    r3 = api_client.delete(f"/api/talk/personas/{pid}")
    assert r3.status_code == 200
    assert r3.json()["active_persona"] == ""
    assert r3.json()["personas"] == []


def test_talk_temperature_mapping_and_llm_fallback():
    import httpx
    from openai import APIStatusError
    from vela_core import prompts
    from vela_core.llm import LLM

    # 全部语气温度落在安全区间 (0, 1.0]，避免 Claude 等端点 400
    for tid in ("pro", "concise", "candid", "natural", "warm"):
        t = prompts.talk_temperature(tid)
        assert 0.0 < t <= 1.0
    assert prompts.talk_temperature("pro") < prompts.talk_temperature("natural") <= prompts.talk_temperature("warm")
    assert prompts.talk_temperature("pro", has_persona=True) == prompts.TALK_PERSONA_TEMP

    # 开启思考时自动省略 temperature
    seen_kw = []

    class _FakeStream:
        def __aiter__(self):
            return self

        async def __anext__(self):
            raise StopAsyncIteration

    async def run_check():
        # 1. thinking=high 时不传 temperature
        llm_think = LLM(ModelConfig(base_url="http://127.0.0.1:1/v1", model="m", thinking="high", temperature=0.9))

        async def fake_create_think(**kw):
            seen_kw.append(dict(kw))
            return _FakeStream()

        llm_think._client.chat.completions.create = fake_create_think
        async for _ in llm_think.stream([{"role": "user", "content": "hi"}], None):
            pass
        await llm_think.close()
        assert "temperature" not in seen_kw[-1]

        # 2. thinking=off 且端点返回不支持 temperature 的 400 时，自动剥离并重试成功
        llm_fb = LLM(ModelConfig(base_url="http://127.0.0.1:1/v1", model="m", thinking="off", temperature=0.9))
        fb_calls = []

        async def fake_create_fb(**kw):
            fb_calls.append(dict(kw))
            if "temperature" in kw:
                req = httpx.Request("POST", "http://127.0.0.1:1/v1/chat/completions")
                resp = httpx.Response(400, request=req, json={"error": {"message": "Unsupported parameter: 'temperature'"}})
                raise APIStatusError("bad request", response=resp, body={"error": {"message": "Unsupported parameter: 'temperature'"}})
            return _FakeStream()

        llm_fb._client.chat.completions.create = fake_create_fb
        async for _ in llm_fb.stream([{"role": "user", "content": "hi"}], None):
            pass
        # 同一实例后续调用直接跳过 temperature，不再触发第二次 400
        async for _ in llm_fb.stream([{"role": "user", "content": "hi again"}], None):
            pass
        await llm_fb.close()
        assert len(fb_calls) == 3
        assert fb_calls[0]["temperature"] == 0.9
        assert "temperature" not in fb_calls[1]
        assert "temperature" not in fb_calls[2]

    asyncio.run(run_check())


def test_server_turn_cfg_applies_talk_temperature(tmp_path, monkeypatch):
    monkeypatch.setenv("VELA_NO_SCHEDULER", "1")
    monkeypatch.setattr("vela_core.config.ConfigStore.load",
                        lambda self: ModelConfig(base_url="http://x", model="m", thinking="off"))
    captured = []

    async def fake_run_turn(**kw):
        captured.append((kw["llm"].cfg.thinking, kw["llm"].cfg.temperature))
        kw["store"].finish_turn(kw["turn_id"], display={"text": "ok"}, changes="{}", status="done")
        kw["ctl"].emit({"type": "done", "status": "done", "display": {"text": "ok"}})

    monkeypatch.setattr(agent, "run_turn", fake_run_turn)
    c = TestClient(create_app(tmp_path / "data", "tk"), headers={"x-vela-token": "tk"})

    def send_and_wait(sid):
        n = len(captured)
        assert c.post(f"/api/sessions/{sid}/turns", json={"text": "hi"}).status_code == 200
        for _ in range(50):
            if len(captured) > n:
                break
            time.sleep(0.02)
        return captured[-1]

    s_talk = c.post("/api/sessions", json={"mode": "talk"}).json()["id"]
    s_chat = c.post("/api/sessions", json={"mode": "chat"}).json()["id"]

    # 通用模式不传 temperature
    assert send_and_wait(s_chat) == ("off", None)
    # 对话模式默认自然语气 -> 0.9
    assert send_and_wait(s_talk) == ("off", 0.9)
    # 切严谨语气 -> 0.3
    c.put("/api/prefs", json={"talk_tone": "pro"})
    assert send_and_wait(s_talk) == ("off", 0.3)
    # 开深度思考 -> 自动避让不传 temperature
    c.put("/api/prefs", json={"think_talk": "high"})
    assert send_and_wait(s_talk) == ("high", None)
