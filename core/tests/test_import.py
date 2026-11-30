"""DeepSeek 聊天记录导入（v3 目录/ZIP/单文件、v1/v2 mapping、去重更新、图片压缩、SSE 进度、分页与 FTS 搜索）。"""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from vela_core.config import ModelConfig
from vela_core.server import create_app


def _png_bytes(color=(30, 140, 120), size=(64, 48)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def _make_v3_bundle(root: Path, *, updated_at: str = "2026-11-29T10:05:00.000Z", extra_turn: bool = False) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "manifest.json").write_text(json.dumps({"export_format_version": 3}), encoding="utf-8")
    cdir = root / "chat_sessions"
    cdir.mkdir(exist_ok=True)

    # 会话 1：含分支、思考、联网搜索、图片附件、CONTENT_RISK
    s1_id = "11111111-1111-1111-1111-111111111111"
    fdir = cdir / f"{s1_id}_files"
    fdir.mkdir(exist_ok=True)
    img_rel = f"chat_sessions/{s1_id}_files/img1_demo.png"
    (root / img_rel).write_bytes(_png_bytes())

    msgs1 = [
        {
            "id": 1,
            "parent_id": None,
            "role": "USER",
            "status": "FINISHED",
            "inserted_at": "2026-11-29T10:00:00.000Z",
            "fragments": [
                {
                    "type": "FILE",
                    "files": [
                        {
                            "id": "img1",
                            "file_name": "demo.png",
                            "export_path": img_rel,
                            "is_image": True,
                        },
                        {
                            "id": "doc1",
                            "file_name": "notes.txt",
                            "export_path": None,
                            "is_image": False,
                        },
                    ],
                },
                {"type": "REQUEST", "content": "帮我查一下小猫怪在哪里抓"},
            ],
        },
        {
            "id": 2,
            "parent_id": 1,
            "role": "ASSISTANT",
            "status": "FINISHED",
            "inserted_at": "2026-11-29T10:00:05.000Z",
            "accumulated_token_usage": 200,
            "fragments": [{"type": "RESPONSE", "content": "旧分支回答（不应进入主线）"}],
        },
        {
            "id": 3,
            "parent_id": 1,
            "role": "ASSISTANT",
            "status": "FINISHED",
            "inserted_at": "2026-11-29T10:00:12.000Z",
            "accumulated_token_usage": 320,
            "fragments": [
                {
                    "type": "TOOL_SEARCH",
                    "status": "FINISHED",
                    "queries": ["小猫怪 捕捉地点"],
                    "results": [
                        {"url": "https://example.com/shinx", "title": "小猫怪图鉴", "site_name": "Example"}
                    ],
                },
                {"type": "THINK", "content": "查一下 202 号道路的概率。", "elapsed_secs": 4.2},
                {"type": "RESPONSE", "content": "在 202 号道路草丛和地下大洞窟都能遇到小猫怪。"},
                {"type": "CONTENT_RISK", "content": "This response is AI-generated, for reference only.", "style": "WARNING"},
            ],
        },
    ]
    cur_id = 3
    if extra_turn:
        msgs1.extend([
            {
                "id": 4,
                "parent_id": 3,
                "role": "USER",
                "status": "FINISHED",
                "inserted_at": "2026-11-29T10:04:00.000Z",
                "fragments": [{"type": "REQUEST", "content": "几级进化？"}],
            },
            {
                "id": 5,
                "parent_id": 4,
                "role": "ASSISTANT",
                "status": "FINISHED",
                "inserted_at": "2026-11-29T10:04:06.000Z",
                "fragments": [{"type": "RESPONSE", "content": "15 级进化为勒克猫。"}],
            },
        ])
        cur_id = 5

    s1 = {
        "id": s1_id,
        "title": "小猫怪捕捉位置",
        "pinned": True,
        "current_message_id": cur_id,
        "inserted_at": "2026-11-29T10:00:00.000Z",
        "updated_at": updated_at,
        "messages": msgs1,
    }
    (cdir / f"{s1_id}.json").write_text(json.dumps(s1, ensure_ascii=False), encoding="utf-8")

    # 会话 2：含 TEMPLATE_RESPONSE 兜底与 READ_LINK
    s2_id = "22222222-2222-2222-2222-222222222222"
    s2 = {
        "id": s2_id,
        "title": "视频链接解读",
        "pinned": False,
        "current_message_id": 2,
        "inserted_at": "2026-11-28T08:00:00.000Z",
        "updated_at": "2026-11-28T08:01:00.000Z",
        "messages": [
            {
                "id": 1,
                "parent_id": None,
                "role": "USER",
                "status": "FINISHED",
                "inserted_at": "2026-11-28T08:00:00.000Z",
                "fragments": [{"type": "REQUEST", "content": "总结下这个链接"}],
            },
            {
                "id": 2,
                "parent_id": 1,
                "role": "ASSISTANT",
                "status": "FINISHED",
                "inserted_at": "2026-11-28T08:01:00.000Z",
                "fragments": [
                    {"type": "READ_LINK", "results": [{"url": "https://b23.tv/demo", "title": "演示视频"}]},
                    {"type": "TEMPLATE_RESPONSE", "content": "服务器繁忙，请稍后再试。"},
                ],
            },
        ],
    }
    (cdir / f"{s2_id}.json").write_text(json.dumps(s2, ensure_ascii=False), encoding="utf-8")

    index = [
        {
            "id": s1_id,
            "title": s1["title"],
            "pinned": True,
            "message_count": len(msgs1),
            "inserted_at": s1["inserted_at"],
            "updated_at": s1["updated_at"],
        },
        {
            "id": s2_id,
            "title": s2["title"],
            "pinned": False,
            "message_count": 2,
            "inserted_at": s2["inserted_at"],
            "updated_at": s2["updated_at"],
        },
    ]
    (root / "chat_session_index.json").write_text(json.dumps(index, ensure_ascii=False), encoding="utf-8")
    return root


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("VELA_NO_SCHEDULER", "1")
    monkeypatch.setattr(
        "vela_core.config.ConfigStore.load",
        lambda self: ModelConfig(base_url="http://x", model="m", thinking="off"),
    )
    return TestClient(create_app(tmp_path / "data", "tk"), headers={"x-vela-token": "tk"})


def test_v3_dir_preview_import_dedup_and_update(client, tmp_path):
    bundle = _make_v3_bundle(tmp_path / "deepseek_data")

    # 1. 预览
    prev = client.post("/api/import/preview", json={"path": str(bundle)})
    assert prev.status_code == 200
    p = prev.json()
    assert p["source"] == "deepseek"
    assert p["total_sessions"] == 2
    assert p["new_sessions"] == 2
    assert p["duplicate_count"] == 0
    assert p["image_count"] == 1
    assert p["image_bytes"] > 0

    # 2. 导入到 talk 模式（不归档 + 导图片）
    res = client.post("/api/import/run", json={
        "path": str(bundle),
        "mode": "talk",
        "archived": False,
        "import_images": True,
    })
    assert res.status_code == 200
    r = res.json()
    assert r["imported"] == 2 and r["skipped"] == 0 and r["failed"] == 0
    assert r["turns"] == 2 and r["images"] == 1

    # 校验列表、置顶、分页
    sess = client.get("/api/sessions?mode=talk&limit=1&offset=0").json()
    assert len(sess) == 1 and sess[0]["title"] == "小猫怪捕捉位置"
    assert sess[0]["pinned_at"] > 0
    sess2 = client.get("/api/sessions?mode=talk&limit=1&offset=1").json()
    assert len(sess2) == 1 and sess2[0]["title"] == "视频链接解读"

    # 校验详情：主线分支、思考步骤、网页来源、附件名、图片可读取
    detail = client.get(f"/api/sessions/{sess[0]['id']}").json()
    assert len(detail["turns"]) == 1
    t0 = detail["turns"][0]
    assert t0["user_text"] == "帮我查一下小猫怪在哪里抓"
    assert t0["attach_label"] == "notes.txt"
    assert t0["images"] == 1
    assert "202 号道路" in t0["display"]["text"]
    assert "旧分支" not in t0["display"]["text"]
    assert any(st["kind"] == "think" and "202 号道路" in st["text"] for st in t0["display"]["steps"])
    assert any(st["label"].startswith("上网搜了") for st in t0["display"]["steps"])
    assert any(src["url"] == "https://example.com/shinx" for src in t0["display"]["sources"])

    img_r = client.get(f"/api/turns/{t0['id']}/images/0")
    assert img_r.status_code == 200 and len(img_r.content) > 20

    # 校验 FTS 预过滤精确子串搜索
    hits = client.get("/api/sessions?mode=talk&q=小猫怪").json()
    assert [x["id"] for x in hits] == [sess[0]["id"]]
    assert client.get("/api/sessions?mode=talk&q=不存在的词").json() == []

    # 3. 再次导入同一个包：全部去重跳过
    prev2 = client.post("/api/import/preview", json={"path": str(bundle)}).json()
    assert prev2["duplicate_count"] == 2 and prev2["new_sessions"] == 0 and prev2["updatable_count"] == 0
    res2 = client.post("/api/import/run", json={"path": str(bundle), "mode": "talk"}).json()
    assert res2["imported"] == 0 and res2["skipped"] == 2

    # 4. 源包里会话 1 有新增轮次与更新时间戳 -> 增量覆盖更新
    _make_v3_bundle(bundle, updated_at="2026-11-30T12:00:00.000Z", extra_turn=True)
    prev3 = client.post("/api/import/preview", json={"path": str(bundle)}).json()
    assert prev3["duplicate_count"] == 2 and prev3["updatable_count"] == 1
    res3 = client.post("/api/import/run", json={
        "path": str(bundle),
        "mode": "talk",
        "duplicate_policy": "update_newer",
    }).json()
    assert res3["updated"] == 1 and res3["skipped"] == 1
    all_talk = client.get("/api/sessions?mode=talk").json()
    assert len(all_talk) == 2
    s1_new = next(x for x in all_talk if x["title"] == "小猫怪捕捉位置")
    assert len(client.get(f"/api/sessions/{s1_new['id']}").json()["turns"]) == 2


def test_zip_with_wrapper_dir_archived_and_sse_stream(client, tmp_path):
    src = _make_v3_bundle(tmp_path / "wrapped_src")
    zp = tmp_path / "deepseek_export.zip"
    with zipfile.ZipFile(zp, "w", zipfile.ZIP_DEFLATED) as zf:
        for f in src.rglob("*"):
            if f.is_file():
                zf.write(f, f"deepseek_data-2026-11-30/{f.relative_to(src)}")

    prev = client.post("/api/import/preview", json={"path": str(zp)})
    assert prev.status_code == 200 and prev.json()["total_sessions"] == 2 and prev.json()["image_count"] == 1

    with client.stream("POST", "/api/import/stream", json={
        "path": str(zp),
        "mode": "chat",
        "archived": True,
        "import_images": False,
    }) as resp:
        assert resp.status_code == 200
        events = []
        for line in resp.iter_lines():
            if line.startswith("data: "):
                events.append(json.loads(line[6:]))

    result = next(ev for ev in events if ev["type"] == "result")
    assert result["imported"] == 2 and result["archived"] is True and result["images"] == 0
    assert client.get("/api/sessions/counts?mode=chat").json()["archived"] == 2
    assert client.get("/api/sessions?mode=chat&archived=active").json() == []
    assert len(client.get("/api/sessions?mode=chat&archived=only").json()) == 2


def test_legacy_v1_conversations_json_and_errors(client, tmp_path):
    legacy = tmp_path / "conversations.json"
    legacy.write_text(json.dumps([
        {
            "id": "leg-1",
            "title": "旧版格式测试",
            "inserted_at": "2025-05-01T00:00:00Z",
            "updated_at": "2025-05-01T00:05:00Z",
            "mapping": {
                "root": {"id": "root", "parent": None, "children": ["n1"], "message": None},
                "n1": {
                    "id": "n1", "parent": "root", "children": ["n2"],
                    "message": {"role": "USER", "content": "什么是量子纠缠？", "inserted_at": "2025-05-01T00:00:01Z"},
                },
                "n2": {
                    "id": "n2", "parent": "n1", "children": [],
                    "message": {
                        "role": "ASSISTANT",
                        "reasoning_content": "先用通俗比喻解释。",
                        "content": "量子纠缠是指两个粒子状态相互关联的现象。",
                        "inserted_at": "2025-05-01T00:00:10Z",
                    },
                },
            },
        }
    ], ensure_ascii=False), encoding="utf-8")

    r = client.post("/api/import/run", json={"path": str(legacy), "mode": "talk"})
    assert r.status_code == 200 and r.json()["imported"] == 1
    s = client.get("/api/sessions?mode=talk").json()[0]
    d = client.get(f"/api/sessions/{s['id']}").json()
    assert d["turns"][0]["user_text"] == "什么是量子纠缠？"
    assert "相互关联" in d["turns"][0]["display"]["text"]
    assert d["turns"][0]["display"]["steps"][0]["kind"] == "think"

    # 错误输入返回 400
    assert client.post("/api/import/preview", json={"path": str(tmp_path / "nope")}).status_code == 400
    bad_dir = tmp_path / "empty_dir"
    bad_dir.mkdir()
    assert client.post("/api/import/preview", json={"path": str(bad_dir)}).status_code == 400
