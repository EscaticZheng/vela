"""操作记录导出：支持人员要从包里看出每一步、用户怎么点的确认卡、改了哪个文件、失败的原因；密钥不能出去。"""
import asyncio
import json
import zipfile

from vela_core.config import ModelConfig
from vela_core.llm import StepResult
from vela_core.support_export import export

from test_agent_loop import call, run


def test_export_has_steps_decisions_changes_and_no_secret(tmp_path):
    d = tmp_path / "w"
    d.mkdir()
    (d / "a.txt").write_text("旧")
    script = [StepResult(tool_calls=[call("write_file", {"path": str(d / "a.txt"), "content": "新"}),
                                     call("read_file", {"path": str(d / "没有.txt")}, 1)]),
              StepResult(content="改好了 a.txt")]

    def on(ev, ctl):
        if ev["type"] == "confirm":
            asyncio.get_event_loop().call_soon(ctl.resolve_confirm, ev["id"], True, False)

    store, sid, _, _ = run(tmp_path, script, on, folder=d)
    log = tmp_path / "core.log"
    log.write_text("启动\n")
    cfg = ModelConfig(base_url="http://u:pw@10.0.0.8/v1", api_key="sk-秘密", model="deepseek-chat")
    out = tmp_path / "导出" / "记录.zip"
    r = export(store, out, session_id=sid, cfg=cfg, log_path=log, app_version="0.1.0")
    assert r["sessions"] == 1 and r["turns"] == 1
    with zipfile.ZipFile(out) as z:
        names = set(z.namelist())
        md = z.read("操作记录.md").decode()
        env = z.read("环境.txt").decode()
        everything = b"".join(z.read(n) for n in names).decode()
    assert {"操作记录.md", "环境.txt", "core.log"} <= names
    assert any(n.startswith("模型消息/") for n in names)
    assert "确认卡「要改《a.txt》，可以吗？」：用户同意" in md
    assert "✗" in md and "没有.txt" in md  # 失败那一步带上结果
    assert f"修改：{d / 'a.txt'}" in md and "改前副本：" in md
    assert "改好了 a.txt" in md
    assert "sk-秘密" not in everything and "pw@" not in env and "0.1.0" in env
    assert not out.with_name("记录.zip.part").exists()


def test_recent_range_skips_old_sessions(tmp_path):
    store, sid, _, _ = run(tmp_path, [StepResult(content="好")])
    old = store.create_session()
    store._q("UPDATE sessions SET updated_at=0 WHERE id=?", (old["id"],))
    r = export(store, tmp_path / "x.zip", days=7)
    assert r["sessions"] == 1
    with zipfile.ZipFile(tmp_path / "x.zip") as z:
        hist = json.loads(z.read([n for n in z.namelist() if n.startswith("模型消息/")][0]))
    assert hist["id"] == sid


def test_export_includes_live_running_turn(tmp_path):
    """轮次仍在运行（例如卡在某个工具里）时导出，也能看到正在执行的步骤与实时 tool_calls。"""
    import time
    from vela_core.store import Store

    store = Store(tmp_path / "t.db")
    sess = store.create_session("code")
    store.update_session(sess["id"], title="卡住的读表对话")
    turn = store.create_turn(sess["id"], "读取异常订单.xlsx", "")
    live_turns = {
        sess["id"]: {
            "turn_id": turn["id"],
            "waiting": "",
            "steps": [{"id": "c1", "label": "读了 异常订单.xlsx", "kind": "read", "ok": True, "at": time.time() - 12.5}],
            "messages": [
                {"role": "user", "content": "读取异常订单.xlsx"},
                {"role": "assistant", "content": None, "tool_calls": [
                    {"id": "c1", "type": "function", "function": {"name": "read_excel", "arguments": '{"path": "D:/a.xlsx"}'}}
                ]},
            ],
        }
    }
    out = tmp_path / "live.zip"
    export(store, out, session_id=sess["id"], live_turns=live_turns)
    with zipfile.ZipFile(out) as z:
        md = z.read("操作记录.md").decode()
        hist = json.loads(z.read([n for n in z.namelist() if n.startswith("模型消息/")][0]))
    assert "读了 异常订单.xlsx" in md and "进行中（已用" in md
    assert hist["live_turn_id"] == turn["id"]
    assert any(m.get("tool_calls") for m in hist["history"])
