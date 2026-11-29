"""会话管理：置顶 / 归档 / 取消归档 / 排序 / 搜索 / 批量操作 / 老库迁移 / 发消息自动取消归档。"""
import asyncio
import sqlite3
import threading
import time

import pytest
from fastapi.testclient import TestClient

from vela_core import agent, server
from vela_core.config import ModelConfig
from vela_core.server import create_app
from vela_core.store import Store


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("VELA_NO_SCHEDULER", "1")
    monkeypatch.setattr("vela_core.config.ConfigStore.load",
                        lambda self: ModelConfig(base_url="http://x", model="m", thinking="off"))

    async def fake_run_turn(**kw):
        kw["ctl"].emit({"type": "done", "status": "done", "display": {"text": "好的"}})

    monkeypatch.setattr(agent, "run_turn", fake_run_turn)
    return TestClient(create_app(tmp_path / "data", "tk"), headers={"x-vela-token": "tk"})


def _mk(c, title, mode="chat", folder=""):
    body = {"mode": mode}
    if folder:
        body["folder"] = folder
    sid = c.post("/api/sessions", json=body).json()["id"]
    c.patch(f"/api/sessions/{sid}", json={"title": title})
    return sid


def test_pin_orders_above_recent_and_preserves_updated_at(client):
    s1 = _mk(client, "第一条")
    time.sleep(0.02)
    s2 = _mk(client, "第二条")
    time.sleep(0.02)
    s3 = _mk(client, "第三条")

    before = {x["id"]: x["updated_at"] for x in client.get("/api/sessions").json()}
    assert [x["id"] for x in client.get("/api/sessions").json()] == [s3, s2, s1]

    r = client.patch(f"/api/sessions/{s1}", json={"pinned": True})
    assert r.status_code == 200 and r.json()["pinned_at"] > 0
    assert [x["id"] for x in client.get("/api/sessions").json()] == [s1, s3, s2]

    time.sleep(0.02)
    client.patch(f"/api/sessions/{s2}", json={"pinned": True})
    assert [x["id"] for x in client.get("/api/sessions").json()] == [s2, s1, s3]

    # 取消置顶后回到原时间位置，不篡改 updated_at
    client.patch(f"/api/sessions/{s1}", json={"pinned": False})
    rows = client.get("/api/sessions").json()
    assert [x["id"] for x in rows] == [s2, s3, s1]
    after = {x["id"]: x["updated_at"] for x in rows}
    assert after[s1] == before[s1]
    assert after[s2] == before[s2]


def test_archive_unarchive_and_counts(client):
    s1 = _mk(client, "周报")
    s2 = _mk(client, "合同")
    client.patch(f"/api/sessions/{s1}", json={"pinned": True})
    assert client.get("/api/sessions/counts").json() == {"active": 2, "pinned": 1, "archived": 0}

    # 归档自动取消置顶
    r = client.patch(f"/api/sessions/{s1}", json={"archived": True})
    assert r.status_code == 200
    assert r.json()["archived_at"] > 0 and r.json()["pinned_at"] == 0

    assert [x["id"] for x in client.get("/api/sessions").json()] == [s2]
    assert [x["id"] for x in client.get("/api/sessions?archived=only").json()] == [s1]
    assert len(client.get("/api/sessions?archived=all").json()) == 2
    assert client.get("/api/sessions/counts").json() == {"active": 1, "pinned": 0, "archived": 1}

    # 详情里带 archived_at / pinned_at
    detail = client.get(f"/api/sessions/{s1}").json()
    assert detail["archived_at"] > 0 and detail["pinned_at"] == 0

    # 搜索支持 active / only / all
    assert [x["id"] for x in client.get("/api/sessions?q=周报&archived=active").json()] == []
    assert [x["id"] for x in client.get("/api/sessions?q=周报&archived=only").json()] == [s1]
    assert [x["id"] for x in client.get("/api/sessions?q=周报&archived=all").json()] == [s1]

    # 取消归档回到活跃列表
    r = client.patch(f"/api/sessions/{s1}", json={"archived": False})
    assert r.status_code == 200 and r.json()["archived_at"] == 0
    assert len(client.get("/api/sessions").json()) == 2
    assert client.get("/api/sessions/counts").json() == {"active": 2, "pinned": 0, "archived": 0}


def test_sending_turn_in_archived_session_auto_unarchives(client):
    sid = _mk(client, "旧对话")
    client.patch(f"/api/sessions/{sid}", json={"archived": True})
    assert client.get("/api/sessions?archived=only").json()[0]["id"] == sid

    r = client.post(f"/api/sessions/{sid}/turns", json={"text": "继续聊聊"})
    assert r.status_code == 200
    assert client.get(f"/api/sessions/{sid}").json()["archived_at"] == 0
    assert any(x["id"] == sid for x in client.get("/api/sessions").json())


def test_archive_blocked_while_running_and_batch_skips_running(tmp_path, monkeypatch):
    monkeypatch.setenv("VELA_NO_SCHEDULER", "1")
    monkeypatch.setattr("vela_core.config.ConfigStore.load",
                        lambda self: ModelConfig(base_url="http://x", model="m", thinking="off"))
    gate = threading.Event()
    started = threading.Event()

    async def slow_turn(**kw):
        started.set()
        await asyncio.to_thread(gate.wait, 5)
        kw["ctl"].emit({"type": "done", "status": "done", "display": {}})

    monkeypatch.setattr(agent, "run_turn", slow_turn)
    with TestClient(create_app(tmp_path / "data", "tk"), headers={"x-vela-token": "tk"}) as c:
        s_run = _mk(c, "进行中")
        s_idle = _mk(c, "空闲中")

        c.post(f"/api/sessions/{s_run}/turns", json={"text": "干活"})
        assert started.wait(2)
        try:
            assert c.patch(f"/api/sessions/{s_run}", json={"archived": True}).status_code == 409
            r = c.post("/api/sessions/batch", json={"ids": [s_run, s_idle], "action": "archive"})
            assert r.status_code == 200
            body = r.json()
            assert body["affected"] == 1
            assert body["skipped_running"] == [s_run]
            assert [x["id"] for x in c.get("/api/sessions?archived=only").json()] == [s_idle]
        finally:
            gate.set()


def test_batch_pin_unpin_unarchive_delete(client):
    s1 = _mk(client, "一")
    s2 = _mk(client, "二")
    s3 = _mk(client, "三")

    r = client.post("/api/sessions/batch", json={"ids": [s1, s2], "action": "pin"})
    assert r.status_code == 200 and r.json()["affected"] == 2
    assert client.get("/api/sessions/counts").json()["pinned"] == 2

    r = client.post("/api/sessions/batch", json={"ids": [s1, s2], "action": "unpin"})
    assert r.status_code == 200 and client.get("/api/sessions/counts").json()["pinned"] == 0

    r = client.post("/api/sessions/batch", json={"ids": [s1, s2], "action": "archive"})
    assert r.status_code == 200 and client.get("/api/sessions/counts").json()["archived"] == 2

    r = client.post("/api/sessions/batch", json={"ids": [s1], "action": "unarchive"})
    assert r.status_code == 200 and client.get("/api/sessions/counts").json() == {"active": 2, "pinned": 0, "archived": 1}

    r = client.post("/api/sessions/batch", json={"ids": [s2, s3], "action": "delete"})
    assert r.status_code == 200 and r.json()["affected"] == 2
    assert [x["id"] for x in client.get("/api/sessions?archived=all").json()] == [s1]

    assert client.post("/api/sessions/batch", json={"ids": [s1], "action": "bogus"}).status_code == 400


def test_store_migrates_legacy_db_without_pin_or_archive_columns(tmp_path):
    db = tmp_path / "legacy.db"
    conn = sqlite3.connect(db)
    conn.executescript("""
        CREATE TABLE sessions (
          id TEXT PRIMARY KEY,
          title TEXT NOT NULL DEFAULT '',
          mode TEXT NOT NULL DEFAULT 'chat',
          scope TEXT NOT NULL DEFAULT '{}',
          history TEXT NOT NULL DEFAULT '[]',
          auto_allow INTEGER NOT NULL DEFAULT 0,
          created_at REAL NOT NULL,
          updated_at REAL NOT NULL
        );
        INSERT INTO sessions(id, title, mode, created_at, updated_at) VALUES ('old1', '老对话', 'chat', 100, 200);
    """)
    conn.close()

    st = Store(db)
    s = st.get_session("old1")
    assert s["pinned_at"] == 0.0 and s["archived_at"] == 0.0 and s["group_id"] == ""
    assert [x["id"] for x in st.list_sessions("chat", archived="active")] == ["old1"]
    assert st.session_counts("chat") == {"active": 1, "pinned": 0, "archived": 0}


def test_session_groups_crud_assign_batch_and_delete_preserves_sessions(client, tmp_path):
    # 创建、重名校验、改名
    g1 = client.post("/api/session-groups", json={"name": "年度采购"}).json()
    assert g1["name"] == "年度采购" and g1["count"] == 0
    assert client.post("/api/session-groups", json={"name": "年度采购"}).status_code == 409
    assert client.post("/api/session-groups", json={"name": "   "}).status_code == 400

    g2 = client.post("/api/session-groups", json={"name": "合同审查"}).json()
    assert client.patch(f"/api/session-groups/{g2['id']}", json={"name": "年度采购"}).status_code == 409
    renamed = client.patch(f"/api/session-groups/{g2['id']}", json={"name": "法务合规"}).json()
    assert renamed["name"] == "法务合规"

    # 新建对话直接归入分组 + 单个移入 / 移出 + 不篡改 updated_at
    s1 = client.post("/api/sessions", json={"mode": "chat", "group_id": g1["id"]}).json()
    assert s1["group_id"] == g1["id"]
    s2 = _mk(client, "临时材料")
    before_u = client.get("/api/sessions").json()
    u2 = [x["updated_at"] for x in before_u if x["id"] == s2][0]

    r = client.patch(f"/api/sessions/{s2}", json={"group_id": g1["id"]})
    assert r.status_code == 200 and r.json()["group_id"] == g1["id"]
    after_u = [x["updated_at"] for x in client.get("/api/sessions").json() if x["id"] == s2][0]
    assert after_u == u2
    assert {g["id"]: g["count"] for g in client.get("/api/session-groups").json()}[g1["id"]] == 2

    # 批量移到另一个分组 & 批量移出分组
    r = client.post("/api/sessions/batch", json={"ids": [s1["id"], s2], "action": "group", "group_id": g2["id"]})
    assert r.status_code == 200 and r.json()["affected"] == 2
    counts = {g["id"]: g["count"] for g in client.get("/api/session-groups").json()}
    assert counts[g1["id"]] == 0 and counts[g2["id"]] == 2

    # 归档保留 group_id，但不计入活跃分组数；取消归档后回到原分组
    client.patch(f"/api/sessions/{s2}", json={"archived": True})
    assert client.get(f"/api/sessions/{s2}").json()["group_id"] == g2["id"]
    assert {g["id"]: g["count"] for g in client.get("/api/session-groups").json()}[g2["id"]] == 1
    client.patch(f"/api/sessions/{s2}", json={"archived": False})
    assert {g["id"]: g["count"] for g in client.get("/api/session-groups").json()}[g2["id"]] == 2

    # 代码模式不允许设分组
    proj = tmp_path / "proj"
    proj.mkdir()
    sc = client.post("/api/sessions", json={"mode": "code", "folder": str(proj)}).json()
    assert client.patch(f"/api/sessions/{sc['id']}", json={"group_id": g2["id"]}).status_code == 409

    # 删除分组只解散分组，对话本身保留并回到未分组
    assert client.delete(f"/api/session-groups/{g2['id']}").status_code == 200
    assert client.get(f"/api/sessions/{s1['id']}").json()["group_id"] == ""
    assert client.get(f"/api/sessions/{s2}").json()["group_id"] == ""
    assert [g["id"] for g in client.get("/api/session-groups").json()] == [g1["id"]]

