"""输入框粘贴的图片：随这一句发给模型，落盘只留路径，之后能按路径再读、气泡里能取回来。"""
import asyncio
import base64
import io

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from vela_core import agent, pasted
from vela_core.config import ModelConfig
from vela_core.llm import StepResult
from vela_core.scope import Scope
from vela_core.server import create_app
from vela_core.store import Store

from test_agent_loop import FakeLLM, call


def _png_url(color=(200, 30, 30), size=(40, 30)) -> str:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


def _run(tmp_path, script, images, vision=True, text="这个报错怎么回事"):
    store = Store(tmp_path / "db.sqlite")
    s = store.create_session()
    t = store.create_turn(s["id"], text, "")
    paths = pasted.save(tmp_path, t["id"], pasted.check(images))
    sc = Scope.from_json(s["scope"])
    sc.saved += paths
    store.update_session(s["id"], scope=sc.to_json())
    llm = FakeLLM(script)

    async def go():
        await agent.run_turn(llm=llm, store=store, session_id=s["id"], turn_id=t["id"], user_text=text,
                             images=paths, ctl=agent.TurnControl(emit=lambda e: None), data_dir=tmp_path, vision=vision)

    asyncio.run(go())
    return store, s["id"], llm, paths


def test_images_go_with_the_message_and_history_keeps_only_paths(tmp_path):
    store, sid, llm, paths = _run(tmp_path, [StepResult(content="看到了")], [_png_url(), _png_url((0, 0, 200))])
    sent = llm.seen[0][-1]
    assert isinstance(sent["content"], list)
    assert [p["type"] for p in sent["content"]] == ["text", "image_url", "image_url"]
    assert "这个报错怎么回事" in sent["content"][0]["text"]
    assert "read_file" not in sent["content"][0]["text"]  # 图就在这条消息里，别让模型这一轮再读一遍
    hist = store.get_session(sid)["history"]
    first = hist[0]
    assert isinstance(first["content"], str) and "base64" not in first["content"]
    assert str(paths[0]) in first["content"]  # 之后的轮次按路径再读
    assert "vela_plain" not in first


def test_later_image_step_drops_pasted_images_but_keeps_the_words(tmp_path):
    img = tmp_path / "x.png"
    img.write_bytes(base64.b64decode(_png_url().split(",", 1)[1]))
    script = [StepResult(tool_calls=[call("read_file", {"path": str(img)})]), StepResult(content="好")]
    store = Store(tmp_path / "db.sqlite")
    s = store.create_session()
    store.update_session(s["id"], scope={"folders": [str(tmp_path)], "files": []})
    t = store.create_turn(s["id"], "比一下", "")
    paths = pasted.save(tmp_path, t["id"], pasted.check([_png_url()]))
    llm = FakeLLM(script)

    async def go():
        await agent.run_turn(llm=llm, store=store, session_id=s["id"], turn_id=t["id"], user_text="比一下",
                             images=paths, ctl=agent.TurnControl(emit=lambda e: None), data_dir=tmp_path, vision=True)

    asyncio.run(go())
    second = llm.seen[1]
    user = next(m for m in second if m.get("role") == "user" and "比一下" in str(m.get("content")))
    assert isinstance(user["content"], str)  # 只让最新一步的图片留在请求里，但用户那句话没被换成占位


def test_no_vision_model_is_told_it_cannot_see(tmp_path):
    _, _, llm, _ = _run(tmp_path, [StepResult(content="看不了")], [_png_url()], vision=False)
    sent = llm.seen[0][-1]
    assert isinstance(sent["content"], str) and "看不了图片" in sent["content"]


def test_bad_images_rejected():
    with pytest.raises(pasted.BadImage):
        pasted.check(["data:image/png;base64,bm90IGFuIGltYWdl"])
    with pytest.raises(pasted.BadImage):
        pasted.check(["data:text/plain;base64,aGk="])
    with pytest.raises(pasted.BadImage):
        pasted.check([_png_url()] * 7)


def _client(tmp_path, monkeypatch, seen):
    monkeypatch.setattr("vela_core.config.ConfigStore.load",
                        lambda self: ModelConfig(base_url="http://x", model="m"))

    async def fake_run_turn(**kw):
        seen.update(kw)
        kw["ctl"].emit({"type": "done", "status": "done", "display": {}})

    monkeypatch.setattr(agent, "run_turn", fake_run_turn)
    return TestClient(create_app(tmp_path / "data", "tk"), headers={"x-vela-token": "tk"})


@pytest.mark.parametrize("mode", ["chat", "code"])
def test_server_saves_images_and_serves_them_back(tmp_path, monkeypatch, mode):
    seen = {}
    c = _client(tmp_path, monkeypatch, seen)
    body = {"mode": mode}
    if mode == "code":
        (tmp_path / "proj").mkdir()
        body["folder"] = str(tmp_path / "proj")
    sid = c.post("/api/sessions", json=body).json()["id"]
    r = c.post(f"/api/sessions/{sid}/turns", json={"text": "", "images": [_png_url()]})
    assert r.status_code == 200, r.text
    tid = r.json()["turn_id"]
    for _ in range(50):
        if seen:
            break
        import time
        time.sleep(0.02)
    assert seen["user_text"] == "（见图片）"
    assert len(seen["images"]) == 1 and seen["images"][0].exists()
    s = c.get(f"/api/sessions/{sid}").json()
    assert s["turns"][0]["images"] == 1
    assert str(seen["images"][0]) in s["scope"]["saved"]
    assert Scope.from_json(s["scope"]).readable(str(seen["images"][0]))
    img = c.get(f"/api/turns/{tid}/images/0")
    assert img.status_code == 200 and img.content[:4] == b"\x89PNG"
    assert c.get(f"/api/turns/{tid}/images/1").status_code == 404


def test_server_rejects_bad_image_before_creating_turn(tmp_path, monkeypatch):
    seen = {}
    c = _client(tmp_path, monkeypatch, seen)
    sid = c.post("/api/sessions", json={"mode": "chat"}).json()["id"]
    r = c.post(f"/api/sessions/{sid}/turns", json={"text": "看", "images": ["data:image/png;base64,eHh4"]})
    assert r.status_code == 400
    assert c.get(f"/api/sessions/{sid}").json()["turns"] == []
