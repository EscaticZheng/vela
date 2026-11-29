"""模型配置：多模型管理、可选 vela.json 预置、旧版单模型 config.json 兼容、环境变量覆盖。"""

import json

from fastapi.testclient import TestClient

from vela_core.config import BUILTIN_ID, ConfigStore
from vela_core.server import create_app


def test_new_user_starts_unconfigured_without_preset(tmp_path):
    st = ConfigStore(tmp_path)
    cfg = st.load()
    assert not cfg.configured and not cfg.builtin
    assert st.listing() == {"active": "", "items": []}


def test_old_single_model_is_kept_and_still_used(tmp_path):
    (tmp_path / "config.json").write_text(json.dumps(
        {"model": {"base_url": "http://127.0.0.1:8000/v1", "model": "deepseek-chat", "api_key": "k", "extra_body": {"x": 1}}}))
    st = ConfigStore(tmp_path)
    cfg = st.load()
    assert not cfg.builtin and cfg.configured
    assert (cfg.base_url, cfg.model, cfg.api_key, cfg.extra_body) == ("http://127.0.0.1:8000/v1", "deepseek-chat", "k", {"x": 1})
    lst = st.listing()
    assert lst["active"] == cfg.id
    assert [it["builtin"] for it in lst["items"]] == [False]
    assert lst["items"][0]["name"] == "127.0.0.1"


def test_add_edit_switch_remove(tmp_path):
    st = ConfigStore(tmp_path)
    a = st.add({"base_url": "api.example.com/v1/chat/completions/", "model": "m-a", "api_key": "ka"})
    assert st.load().id == a and st.load().base_url == "http://api.example.com/v1"
    b = st.add({"name": "备用", "base_url": "http://b/v1", "model": "m-b"}, activate=False)
    assert st.load().id == a
    st.update(a, {"api_key": "已设置", "model": "m-a2"})  # 遮罩不算新密钥
    assert (st.load().model, st.load().api_key) == ("m-a2", "ka")
    st.activate(b)
    assert st.load().name == "备用"
    st.remove(b)  # 删掉正在用的：切回剩下的模型
    assert st.load().id == a
    assert [it["id"] for it in st.listing()["items"]] == [a]
    st.remove(a)
    assert not st.load().configured


def test_listing_hides_keys_and_preset_url(tmp_path):
    preset = tmp_path / "vela.json"
    preset.write_text(json.dumps({"model": {"base_url": "http://preset/v1", "model": "p-model", "api_key": "p-secret"}}))
    data = tmp_path / "d"
    data.mkdir()
    st = ConfigStore(data, preset)
    st.add({"base_url": "http://b/v1", "model": "m", "api_key": "secret"})
    items = st.listing()["items"]
    assert items[0]["builtin"] is True and items[0]["base_url"] == "" and items[0]["api_key"] == "已设置"
    assert items[1]["api_key"] == "已设置"
    assert "secret" not in json.dumps(items) and "p-secret" not in json.dumps(items)


def test_preset_and_env_override(tmp_path, monkeypatch):
    preset = tmp_path / "vela.json"
    preset.write_text(json.dumps({"model": {"base_url": "http://team/v1", "model": "team-model"}}))
    data = tmp_path / "d"
    data.mkdir()
    cfg = ConfigStore(data, preset).load()
    assert cfg.builtin and cfg.configured and (cfg.base_url, cfg.model) == ("http://team/v1", "team-model")
    env = tmp_path / "env.json"
    env.write_text(json.dumps({"model": {"model": "env-model"}}))
    monkeypatch.setenv("VELA_CONFIG", str(env))
    assert ConfigStore(data, preset).load().model == "env-model"


def test_api(tmp_path):
    preset = tmp_path / "vela.json"
    preset.write_text(json.dumps({"model": {"base_url": "http://team/v1", "model": "team-model"}}))
    data = tmp_path / "d"
    data.mkdir()
    c = TestClient(create_app(data, "t", preset=preset), headers={"x-vela-token": "t"})
    assert c.get("/api/config").json()["builtin"] is True
    r = c.post("/api/models", json={"base_url": "http://b/v1", "model": "m", "api_key": "k"}).json()
    assert r["active"] == r["id"]
    assert c.get("/api/config").json()["model"] == "m"
    assert c.put(f"/api/models/{r['id']}", json={"name": "我的"}).json()["items"][1]["name"] == "我的"
    assert c.put("/api/models/active", json={"id": BUILTIN_ID}).json()["active"] == BUILTIN_ID
    assert c.put(f"/api/models/{BUILTIN_ID}", json={"model": "x"}).status_code == 400
    assert c.delete(f"/api/models/{BUILTIN_ID}").status_code == 400
    assert c.post("/api/models", json={"base_url": "", "model": "m"}).status_code == 400
    assert c.post("/api/models/test", json={"base_url": "", "model": ""}).json()["ok"] is False
    assert c.delete(f"/api/models/{r['id']}").json()["items"][-1]["builtin"] is True
