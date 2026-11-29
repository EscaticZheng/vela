"""多仓库文件夹：没勾的仓库只读、计划卡批准后开成可改、命令改到只读仓库要说出来；改文件成功的那一步不计步数。"""
import asyncio
import subprocess
import sys

from vela_core import cmd_sandbox, agent
from vela_core.llm import StepResult
from vela_core import repos
from vela_core.scope import Scope
from vela_core.store import Store

from test_agent_loop import FakeLLM, call


def _repos(tmp_path, *names):
    root = tmp_path / "code"
    for n in names:
        (root / n / "src").mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(root / n)], check=True)
    return root


def _turn(tmp_path, folder, script, text="改一下", auto_allow=True, on=None, store=None, sid=None, writable=None):
    store = store or Store(tmp_path / "db.sqlite")
    if sid is None:
        s = store.create_session("code")
        sc = Scope()
        sc.add(str(folder))
        repos.set_writable(sc, writable)
        store.update_session(s["id"], scope=sc.to_json(), auto_allow=auto_allow)
        sid = s["id"]
    t = store.create_turn(sid, text, "")
    events = []

    async def go():
        ctl = None

        def emit(ev):
            events.append(ev)
            if on:
                on(ev, ctl)

        ctl = agent.TurnControl(emit=emit)
        await agent.run_turn(llm=FakeLLM(script), store=store, session_id=sid, turn_id=t["id"], user_text=text,
                             ctl=ctl, data_dir=tmp_path, vision=True)

    asyncio.run(go())
    return store, sid, store.get_turn(t["id"]), events


def _w(path, i):
    return call("write_file", {"path": str(path), "content": "x"}, i)


def _tool_results(store, sid):
    return [m["content"] for m in store.get_session(sid)["history"] if m.get("role") == "tool"]


def test_unchecked_repo_is_readonly_but_readable(tmp_path):
    root = _repos(tmp_path, "svc-a", "svc-b@feature-x")
    (root / "svc-b@feature-x/src/B.java").write_text("class B {}")
    script = [StepResult(tool_calls=[call("read_file", {"path": str(root / "svc-b@feature-x/src/B.java")}, 0),
                                     _w(root / "svc-b@feature-x/src/B.java", 1), _w(root / "svc-a/src/A.java", 2)]),
              StepResult(content="好了")]
    store, sid, turn, _ = _turn(tmp_path, root, script, writable=["svc-a"])
    res = _tool_results(store, sid)
    assert "class B" in res[0]
    assert res[1].startswith("错误") and "只读" in res[1] and "propose_plan" in res[1]
    assert (root / "svc-b@feature-x/src/B.java").read_text() == "class B {}" and (root / "svc-a/src/A.java").exists()


def test_context_line_and_default_all_readonly(tmp_path):
    root = _repos(tmp_path, "svc-a", "svc-b")
    sc = Scope()
    sc.add(str(root))
    repos.set_writable(sc, None)
    assert {r.name for r in sc.readonly} == {"svc-a", "svc-b"}
    assert "全部只读" in repos.context_line(sc)
    repos.add_writable(sc, ["svc-b"])
    line = repos.context_line(sc)
    assert "可以改：svc-b" in line and "只读（能读能搜，不能改）：svc-a" in line
    # 文件夹本身是仓库：不分
    one = tmp_path / "one"
    (one / "sub").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(one)], check=True)
    (one / "sub" / ".git").mkdir()
    s1 = Scope()
    s1.add(str(one))
    repos.set_writable(s1, None)
    assert s1.readonly == [] and repos.context_line(s1) == ""


def test_propose_plan_ends_turn_with_card(tmp_path):
    root = _repos(tmp_path, "svc-a", "sh-user-center@feature-x")
    plan = {"summary": "改两处后缀判断", "steps": [{"title": "A 改 getFileSuffix"}, "B 同样改"],
            "repos": ["svc-a", "sh-user-center"]}
    script = [StepResult(tool_calls=[call("propose_plan", plan, 0), _w(root / "svc-a/src/A.java", 1)])]
    store, sid, turn, _ = _turn(tmp_path, root, script, writable=["svc-a"])
    q = turn["display"]["question"]
    assert turn["status"] == "ask" and q["kind"] == "plan" and len(q["steps"]) == 2
    assert q["repos"] == [{"name": "svc-a", "writable": True}, {"name": "sh-user-center@feature-x", "writable": False}]
    assert not (root / "svc-a/src/A.java").exists()  # 交了计划这一轮就停
    bad = [StepResult(tool_calls=[call("propose_plan", {**plan, "repos": ["svc-z"]}, 0)]), StepResult(content="x")]
    store, sid, _, _ = _turn(tmp_path / "b", root, bad, writable=["svc-a"])
    assert "没有叫 svc-z 的仓库" in _tool_results(store, sid)[0]


def test_command_touching_readonly_repo_is_flagged(tmp_path):
    root = _repos(tmp_path, "svc-a", "svc-b")
    py = sys.executable
    cmd = f'"{py}" -c "open(\'svc-b/src/x.txt\',\'w\').write(\'1\')"'
    script = [StepResult(tool_calls=[call("run_command", {"command": cmd}, 0)]), StepResult(content="好")]
    store, sid, turn, _ = _turn(tmp_path, root, script, writable=["svc-a"])
    out = _tool_results(store, sid)[0]
    if cmd_sandbox.available():  # Mac：系统直接拦下，文件根本没写出来
        assert not (root / "svc-b" / "src" / "x.txt").exists() and "只读仓库" in out and "propose_plan" in out
    else:  # Windows 没有沙箱：事后说出来
        assert "改到了只读仓库 svc-b" in out and "x.txt" in out


def test_write_steps_are_refunded_but_hard_cap_holds(tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "MAX_STEPS_CODE", 3)
    d = tmp_path / "proj"
    d.mkdir()
    # 5 步都在改文件：超过预算 3 也能做完
    script = [StepResult(tool_calls=[_w(d / f"f{i}.txt", i)]) for i in range(5)] + [StepResult(content="改完了")]
    _, _, turn, _ = _turn(tmp_path, d, script)
    assert turn["status"] == "done" and all((d / f"f{i}.txt").exists() for i in range(5))
    # 只读不写：第 3 步之后就停
    reads = [StepResult(tool_calls=[call("list_directory", {"path": str(d)}, i)]) for i in range(10)]
    _, _, turn, _ = _turn(tmp_path / "r", d, reads)
    assert turn["status"] == "step_cap"
    # 一直在写也有绝对上限（预算的 HARD_STEPS_FACTOR 倍）
    script = [StepResult(tool_calls=[_w(d / f"g{i}.txt", i)]) for i in range(20)]
    _, _, turn, _ = _turn(tmp_path / "w", d, script)
    assert turn["status"] == "step_cap" and not (d / f"g{3 * agent.HARD_STEPS_FACTOR}.txt").exists()


def test_server_repo_endpoints(tmp_path):
    import warnings
    warnings.simplefilter("ignore")
    from fastapi.testclient import TestClient
    from vela_core.server import create_app

    root = _repos(tmp_path, "svc-a", "svc-b")
    c = TestClient(create_app(tmp_path / "data", "tk"), headers={"x-vela-token": "tk"})
    assert [r["name"] for r in c.get("/api/repos", params={"folder": str(root)}).json()] == ["svc-a", "svc-b"]
    assert c.get("/api/repos", params={"folder": str(root / "svc-a")}).json() == []  # 单个仓库不分
    s = c.post("/api/sessions", json={"mode": "code", "folder": str(root), "writable_repos": ["svc-a"]}).json()
    got = c.get(f"/api/sessions/{s['id']}").json()["repos"]
    assert got == [{"name": "svc-a", "path": str(root / "svc-a"), "writable": True},
                   {"name": "svc-b", "path": str(root / "svc-b"), "writable": False}]
    r = c.post(f"/api/sessions/{s['id']}/repos", json={"add": ["svc-b"]}).json()
    assert all(x["writable"] for x in r["repos"])
    r = c.post(f"/api/sessions/{s['id']}/repos", json={"writable": []}).json()
    assert not any(x["writable"] for x in r["repos"])


def test_third_existing_file_asks_for_plan_first(tmp_path):
    d = tmp_path / "proj"
    d.mkdir()
    for i in range(4):
        (d / f"f{i}.java").write_text("old")
    # 新建文件不算；改第 3 个原有文件时拦下，要求 propose_plan
    script = [StepResult(tool_calls=[_w(d / "f0.java", 0), _w(d / "f1.java", 1), _w(d / "new.java", 2),
                                     _w(d / "f0.java", 3), _w(d / "f2.java", 4)]),
              StepResult(content="好了")]
    store, sid, turn, _ = _turn(tmp_path, d, script)
    res = _tool_results(store, sid)
    assert all(not r.startswith("错误") for r in res[:4])
    assert res[4].startswith("错误") and "propose_plan" in res[4] and "f0.java" in res[4]
    assert (d / "f2.java").read_text() == "old"
    # 这个对话里交过计划（用户批准后的下一轮）：不再拦
    script = [StepResult(tool_calls=[call("propose_plan", {"summary": "改三个文件", "steps": ["a", "b"]}, 0)])]
    store, sid, _, _ = _turn(tmp_path / "p", d, script)
    script = [StepResult(tool_calls=[_w(d / f"f{i}.java", i) for i in range(4)]), StepResult(content="改完了")]
    store, sid, turn, _ = _turn(tmp_path / "p", d, script, text="按这个计划执行", store=store, sid=sid)
    assert all((d / f"f{i}.java").read_text() == "x" for i in range(4))


def test_rejected_plan_does_not_lift_plan_first(tmp_path):
    """服务端线上 qf0un5lp：用户对计划回「????…你还想重写???」，模型照计划改了。交过 ≠ 批准过。"""
    d = tmp_path / "proj"
    d.mkdir()
    for i in range(4):
        (d / f"f{i}.java").write_text("old")
    script = [StepResult(tool_calls=[call("propose_plan", {"summary": "改三个文件", "steps": ["a", "b"]}, 0)])]
    store, sid, _, _ = _turn(tmp_path / "p", d, script)
    script = [StepResult(tool_calls=[_w(d / f"f{i}.java", i) for i in range(3)]), StepResult(content="好了")]
    store, sid, _, _ = _turn(tmp_path / "p", d, script, text="????  已有现成实现，你参考之前的不就行了，还想重写???",
                             store=store, sid=sid)
    assert (d / "f2.java").read_text() == "old"
    # 之后点了「按计划执行」，再下一轮说「继续」也不拦
    script = [StepResult(content="收到")]
    store, sid, _, _ = _turn(tmp_path / "p", d, script, text="按这个计划执行\n\n改三个文件", store=store, sid=sid)
    script = [StepResult(tool_calls=[_w(d / f"f{i}.java", i) for i in range(4)]), StepResult(content="改完了")]
    _turn(tmp_path / "p", d, script, text="继续", store=store, sid=sid)
    assert all((d / f"f{i}.java").read_text() == "x" for i in range(4))


def test_scratch_writes_are_not_refunded(tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "MAX_STEPS_CODE", 3)
    d = tmp_path / "proj"
    d.mkdir()
    # 一直在写自己的临时调试脚本（.selftest/dbgN.py）：按预算 3 步停，不退步数
    script = [StepResult(tool_calls=[_w(d / ".selftest" / f"dbg{i}.py", i)]) for i in range(10)]
    _, _, turn, _ = _turn(tmp_path, d, script)
    assert turn["status"] == "step_cap" and not (d / ".selftest" / "dbg3.py").exists()


def test_novel_reads_are_refunded_repeats_are_not(tmp_path, monkeypatch):
    """评测 C6：查询页只能按单号查，挨个查 24 张单子在 60 步上被截断。每一步都查到新东西的不计数；同样的结果照样计数。"""
    monkeypatch.setattr(agent, "MAX_STEPS_CODE", 3)
    d = tmp_path / "proj"
    d.mkdir()
    for i in range(6):
        (d / f"单{i}.txt").write_text(f"第 {i} 张")
    # 预算 3、绝对上限 6：5 次各读一张新的 + 收尾 = 6 步，做得完
    reads = [StepResult(tool_calls=[call("read_file", {"path": str(d / f"单{i}.txt")}, i)]) for i in range(5)]
    _, _, turn, _ = _turn(tmp_path / "a", d, reads + [StepResult(content="5 张都看完了")])
    assert turn["status"] == "done"
    same = [StepResult(tool_calls=[call("read_file", {"path": str(d / "单0.txt")}, i)]) for i in range(6)]
    _, _, turn, _ = _turn(tmp_path / "b", d, same + [StepResult(content="好")])
    assert turn["status"] == "step_cap"
