"""从某一轮重来：截对话 + 退回那几轮改过的文件；轮次标记不发给模型。"""
import asyncio

from fastapi.testclient import TestClient

from vela_core import agent
from vela_core.llm import StepResult, _strip_local
from vela_core.server import create_app
from vela_core.store import Store
from test_agent_loop import FakeLLM, call


def _turn(store, data, sid, text, script):
    t = store.create_turn(sid, text, "")

    async def go():
        ctl = None

        def emit(ev):
            if ev["type"] == "confirm":
                asyncio.get_event_loop().call_soon(ctl.resolve_confirm, ev["id"], True, False)

        ctl = agent.TurnControl(emit=emit)
        await agent.run_turn(llm=FakeLLM(script), store=store, session_id=sid, turn_id=t["id"], user_text=text,
                             ctl=ctl, data_dir=data, vision=True)

    asyncio.run(go())
    return t["id"]


def test_rewind_cuts_history_and_puts_files_back(tmp_path):
    data, w = tmp_path / "data", tmp_path / "w"
    data.mkdir()
    w.mkdir()
    (w / "a.txt").write_text("原来")
    store = Store(data / "vela.db")
    sid = store.create_session()["id"]
    store.update_session(sid, scope={"folders": [str(w)], "files": []})
    _turn(store, data, sid, "第一句", [StepResult(content="好的")])
    t2 = _turn(store, data, sid, "改 a", [StepResult(tool_calls=[call("write_file", {"path": str(w / "a.txt"), "content": "改过"})]),
                                         StepResult(content="改好了")])
    t3 = _turn(store, data, sid, "新建 b", [StepResult(tool_calls=[call("write_file", {"path": str(w / "b.txt"), "content": "b"})]),
                                          StepResult(content="建好了")])
    assert (w / "a.txt").read_text() == "改过" and (w / "b.txt").exists()
    hist = store.get_session(sid)["history"]
    assert [m.get("vela_turn") for m in hist if m.get("vela_turn")][-2:] == [t2, t3]

    c = TestClient(create_app(data, "tk"), headers={"x-vela-token": "tk"})
    r = c.post(f"/api/sessions/{sid}/rewind", json={"turn_id": t2})
    assert r.status_code == 200, r.text
    assert r.json()["restored"] == 2
    assert (w / "a.txt").read_text() == "原来" and not (w / "b.txt").exists()
    s = c.get(f"/api/sessions/{sid}").json()
    assert [t["user_text"] for t in s["turns"]] == ["第一句"]
    hist = Store(data / "vela.db").get_session(sid)["history"]
    assert hist[-1] == {"role": "assistant", "content": "好的"}


def test_rewind_can_keep_files(tmp_path):
    data, w = tmp_path / "data", tmp_path / "w"
    data.mkdir()
    w.mkdir()
    store = Store(data / "vela.db")
    sid = store.create_session()["id"]
    store.update_session(sid, scope={"folders": [str(w)], "files": []})
    t1 = _turn(store, data, sid, "新建 b", [StepResult(tool_calls=[call("write_file", {"path": str(w / "b.txt"), "content": "b"})]),
                                          StepResult(content="建好了")])
    c = TestClient(create_app(data, "tk"), headers={"x-vela-token": "tk"})
    r = c.post(f"/api/sessions/{sid}/rewind", json={"turn_id": t1, "undo_files": False})
    assert r.status_code == 200 and (w / "b.txt").exists()
    assert c.get(f"/api/sessions/{sid}").json()["turns"] == []


def test_untagged_old_history_refuses_instead_of_guessing(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    store = Store(data / "vela.db")
    sid = store.create_session()["id"]
    t = store.create_turn(sid, "旧的", "")
    store.finish_turn(t["id"], display={"text": "x"}, changes={}, status="done")
    store.update_session(sid, history=[{"role": "user", "content": "旧的"}, {"role": "assistant", "content": "x"}])
    c = TestClient(create_app(data, "tk"), headers={"x-vela-token": "tk"})
    assert c.post(f"/api/sessions/{sid}/rewind", json={"turn_id": t["id"]}).status_code == 409


def test_turn_tag_never_reaches_the_model():
    out = _strip_local([{"role": "user", "content": "x", "vela_turn": "t1"}])
    assert out == [{"role": "user", "content": "x"}]
