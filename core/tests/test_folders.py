"""代码模式的文件夹列表：删光对话还在；仓库勾选记在文件夹上，新对话沿用；计划临时放开的不改文件夹。"""
import subprocess

from fastapi.testclient import TestClient

from vela_core import repos
from vela_core.scope import Scope
from vela_core.server import create_app
from vela_core.store import Store


def _two_repos(tmp_path):
    root = tmp_path / "work"
    for n in ("front", "back"):
        (root / n).mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(root / n)], check=True)
    return root


def _client(tmp_path):
    return TestClient(create_app(tmp_path / "data", "tk"), headers={"x-vela-token": "tk"})


def test_folder_survives_deleting_its_last_conversation(tmp_path):
    root = _two_repos(tmp_path)
    c = _client(tmp_path)
    assert c.post("/api/folders", json={"path": str(root)}).json()["writable"] is None
    s = c.post("/api/sessions", json={"mode": "code", "folder": str(root), "writable_repos": ["back"]}).json()
    c.delete(f"/api/sessions/{s['id']}")
    f = c.get("/api/folders").json()
    assert [x["path"] for x in f] == [str(root)] and f[0]["writable"] == ["back"]


def test_new_conversation_reuses_folder_choice(tmp_path):
    root = _two_repos(tmp_path)
    c = _client(tmp_path)
    c.post("/api/sessions", json={"mode": "code", "folder": str(root), "writable_repos": ["back"]})
    s2 = c.post("/api/sessions", json={"mode": "code", "folder": str(root)}).json()
    got = {r["name"]: r["writable"] for r in c.get(f"/api/sessions/{s2['id']}").json()["repos"]}
    assert got == {"back": True, "front": False}
    assert c.post("/api/folders", json={"path": str(root)}).json()["writable"] == ["back"]


def test_changing_choice_updates_folder_but_plan_approval_does_not(tmp_path):
    root = _two_repos(tmp_path)
    c = _client(tmp_path)
    s = c.post("/api/sessions", json={"mode": "code", "folder": str(root), "writable_repos": ["back"]}).json()
    c.post(f"/api/sessions/{s['id']}/repos", json={"add": ["front"]})  # 计划批准临时放开
    assert c.get("/api/folders").json()[0]["writable"] == ["back"]
    c.post(f"/api/sessions/{s['id']}/repos", json={"writable": ["front"]})  # 人在顶上改
    assert c.get("/api/folders").json()[0]["writable"] == ["front"]


def test_remove_only_drops_from_list(tmp_path):
    root = _two_repos(tmp_path)
    c = _client(tmp_path)
    s = c.post("/api/sessions", json={"mode": "code", "folder": str(root)}).json()
    c.delete("/api/folders", params={"path": str(root)})
    assert c.get("/api/folders").json() == []
    assert root.is_dir() and c.get(f"/api/sessions/{s['id']}").status_code == 200


def test_backfill_from_existing_conversations(tmp_path):
    root = _two_repos(tmp_path)
    st = Store(tmp_path / "db.sqlite")
    for w in (["front"], ["back"]):  # 后一个更新：勾选取最近那个对话的
        sid = st.create_session("code")["id"]
        sc = Scope()
        sc.add(str(root))
        repos.set_writable(sc, w)
        st.update_session(sid, scope=sc.to_json())
    repos.backfill_folders(st)
    f = st.folder_list()
    assert [x["path"] for x in f] == [str(root)] and f[0]["writable"] == ["back"]


def test_reopening_removed_folder_keeps_choice(tmp_path):
    root = _two_repos(tmp_path)
    c = _client(tmp_path)
    c.post("/api/sessions", json={"mode": "code", "folder": str(root), "writable_repos": ["front"]})
    c.delete("/api/folders", params={"path": str(root)})
    assert c.post("/api/folders", json={"path": str(root)}).json()["writable"] == ["front"]
    assert len(c.get("/api/folders").json()) == 1
