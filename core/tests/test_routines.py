"""例行任务：时间规则、在对话里设（要先有做法、确认卡每次都问）、到点开一个对话照做法做、错过的不补。"""
import asyncio
import datetime as dt
import time

import pytest
from fastapi.testclient import TestClient

from vela_core import agent, routines, server
from vela_core.config import ModelConfig
from vela_core.llm import StepResult
from vela_core.scope import Scope
from vela_core.server import create_app
from vela_core.store import Store
from vela_core.tools import ToolContext
from test_agent_loop import FakeLLM, call

D = dt.datetime


def nxt(spec, after):
    s, err = routines.normalize(spec)
    assert not err, err
    return routines.next_run(s, after)


def test_next_run_rules():
    fri_10 = D(2026, 11, 6, 10, 0)  # 周五
    assert nxt({"repeat": "workdays", "time": "09:00"}, fri_10) == D(2026, 11, 9, 9, 0)
    assert nxt({"repeat": "workdays", "time": "10:30"}, fri_10) == D(2026, 11, 6, 10, 30)
    assert nxt({"repeat": "daily", "time": "9:00"}, fri_10) == D(2026, 11, 7, 9, 0)
    assert nxt({"repeat": "weekly", "time": "08:00", "weekday": 1}, fri_10) == D(2026, 11, 9, 8, 0)
    assert nxt({"repeat": "monthly", "time": "17:00", "day": -1}, D(2027, 2, 28, 18, 0)) == D(2027, 3, 31, 17, 0)
    assert nxt({"repeat": "monthly", "time": "09:00", "day": 31}, D(2026, 11, 4, 12, 0)) == D(2026, 11, 30, 9, 0)
    # 正好到点那一刻不算「之后」
    assert nxt({"repeat": "daily", "time": "09:00"}, D(2026, 11, 4, 9, 0)) == D(2026, 11, 5, 9, 0)


def test_normalize_rejects_and_describes():
    assert routines.normalize({"repeat": "hourly", "time": "09:00"})[1]
    assert routines.normalize({"repeat": "daily", "time": "25:00"})[1]
    assert routines.normalize({"repeat": "weekly", "time": "09:00"})[1]  # 没给周几
    assert routines.describe(routines.normalize({"repeat": "workdays", "time": "09:00"})[0]) == "每个工作日 9:00"
    assert routines.describe(routines.normalize({"repeat": "weekly", "time": "14:30", "weekday": 1})[0]) == "每周一 14:30"
    assert routines.describe(routines.normalize({"repeat": "monthly", "time": "09:00", "day": -1})[0]) == "每月最后一天 9:00"


def _tool(store):
    return routines.routine_tools(store)[0]


def test_needs_procedure_and_card_always_asks(tmp_path):
    st = Store(tmp_path / "db.sqlite")
    tool = _tool(st)
    d = tmp_path / "日报"
    d.mkdir()
    scope = Scope()
    scope.add(str(d))
    ctx = ToolContext(scope, changes=None, session_id="s1")
    a = {"title": "销售日报汇总", "instruction": "把日报文件夹里今天的销售日报汇总进总表", "repeat": "workdays", "time": "09:00"}
    assert "save_procedure" in tool.precheck(a, ctx)  # 没做成过的事不设

    st.proc_save(title="销售日报汇总", when_text="汇总每天的销售日报", steps="1. 读日报")
    assert tool.precheck(a, ctx) is None
    card = tool.confirm(a, ctx)
    assert card["always"] and "每个工作日 9:00" in card["items"][0] and "能用的文件：日报" == card["items"][2]

    out = tool.run(a, ctx).text
    assert "已设好" in out
    r = st.routine_find("销售日报汇总")
    assert r["scope"]["folders"] == [str(d)] and r["proc_id"] == st.proc_find("销售日报汇总")["id"]
    assert r["next_at"] > time.time()

    # 在没给文件的对话里改时间：时间换了，文件范围留着
    ctx2 = ToolContext(Scope(), changes=None)
    assert "改成" in tool.confirm({**a, "time": "08:30", "instruction": ""}, ctx2)["title"]
    tool.run({**a, "time": "08:30", "instruction": ""}, ctx2)
    r2 = st.routine_find("销售日报汇总")
    assert r2["id"] == r["id"] and r2["schedule"]["time"] == "08:30" and r2["scope"]["folders"] == [str(d)]
    assert r2["instruction"] == a["instruction"]

    assert tool.precheck({"title": "销售日报汇总", "cancel": True}, ctx2) is None
    tool.run({"title": "销售日报汇总", "cancel": True}, ctx2)
    assert st.routine_list() == []


def _routine(st, **kw):
    st.proc_save(title="销售日报汇总", when_text="汇总每天的销售日报", steps="1. 读日报 2. 按门店加总")
    spec = {"repeat": "daily", "time": "09:00"}
    return st.routine_save(title="销售日报汇总", instruction="把今天的销售日报汇总一下", schedule=spec, scope={},
                           proc_id=st.proc_find("销售日报汇总")["id"], next_at=kw.get("next_at", time.time() - 5))


def test_scheduler_runs_due_and_skips_missed(tmp_path):
    st = Store(tmp_path / "db.sqlite")
    r = _routine(st)
    started = []

    async def start(x):
        started.append(x["id"])
        return "sid1", "tid1"

    sch = routines.Scheduler(st, start)
    assert asyncio.run(sch.tick()) == [r["id"]]
    r1 = st.routine_get(r["id"])
    assert r1["last_status"] == "running" and r1["last_session"] == "sid1" and r1["next_at"] > time.time()
    assert asyncio.run(sch.tick()) == []  # 挪到明天了，不会再跑

    st.routine_finished(r["id"], "sid1", "done")
    assert st.routine_get(r["id"])["runs"] == 1 and st.routine_get(r["id"])["last_status"] == "done"

    # 暂停的不跑
    st.routine_update(r["id"], next_at=time.time() - 5, enabled=False)
    assert asyncio.run(sch.tick()) == []


def _ts(*a):
    return D(*a).timestamp()


def test_missed_runs_offer_or_skip(tmp_path):
    """每天 9:00 的：12:00 才打开 → 不自动补，问一句；第二天 8:00 才打开 → 只记错过；
    关了三天、某天 9:20 打开 → 当天 9:00 那次照常做，不补前几天的。"""
    st = Store(tmp_path / "db.sqlite")
    r = _routine(st, next_at=_ts(2026, 11, 4, 9, 0))
    started, events = [], []

    async def start(x):
        started.append(x["id"])
        return "sid", "tid"

    sch = routines.Scheduler(st, start, on_event=events.append)
    assert asyncio.run(sch.tick(_ts(2026, 11, 4, 12, 0))) == []
    r1 = st.routine_get(r["id"])
    assert r1["missed_at"] == _ts(2026, 11, 4, 9, 0) and r1["last_status"] == "missed"
    assert r1["next_at"] == _ts(2026, 11, 5, 9, 0)
    assert events and events[0]["type"] == "routine_missed" and events[0]["routine_id"] == r["id"]
    asyncio.run(sch.run(st.routine_get(r["id"])))  # 用户点了「现在做」
    assert st.routine_get(r["id"])["missed_at"] == 0 and started == [r["id"]]

    st.routine_update(r["id"], next_at=_ts(2026, 11, 5, 9, 0), last_status="done")
    events.clear()
    assert asyncio.run(sch.tick(_ts(2026, 11, 6, 8, 0))) == []  # 23 小时前的：不问了
    r2 = st.routine_get(r["id"])
    assert r2["missed_at"] == 0 and r2["last_status"] == "missed" and not events

    st.routine_update(r["id"], next_at=_ts(2026, 11, 6, 9, 0))
    assert asyncio.run(sch.tick(_ts(2026, 11, 9, 9, 20))) == [r["id"]]  # 11-9 9:00 那次照常做
    assert st.routine_get(r["id"])["next_at"] == _ts(2026, 11, 10, 9, 0) and len(started) == 2


def test_workdays_follow_holidays(tmp_path):
    from vela_core import holidays
    spec = {"repeat": "workdays", "time": "09:00"}
    # 2026 国庆：10-1 至 10-7 放假，10-10（周六）上班
    assert nxt(spec, D(2026, 9, 30, 10, 0)) == D(2026, 10, 8, 9, 0)
    assert nxt(spec, D(2026, 10, 9, 10, 0)) == D(2026, 10, 10, 9, 0)
    # 春节 2-15 至 2-23；2-14（周六）上班
    assert nxt(spec, D(2026, 2, 13, 10, 0)) == D(2026, 2, 14, 9, 0)
    assert nxt(spec, D(2026, 2, 14, 10, 0)) == D(2026, 2, 24, 9, 0)
    # 2027（国办发明电〔2026〕10号）：春节 2-5 至 2-13，1-31（周日）、2-14（周日）上班；端午只放 6-9 一天
    assert nxt(spec, D(2027, 1, 30, 10, 0)) == D(2027, 1, 31, 9, 0)
    assert nxt(spec, D(2027, 2, 4, 10, 0)) == D(2027, 2, 14, 9, 0)
    assert nxt(spec, D(2027, 6, 8, 10, 0)) == D(2027, 6, 10, 9, 0)
    assert nxt(spec, D(2026, 12, 31, 10, 0)) == D(2027, 1, 4, 9, 0)  # 元旦 1-1 至 1-3
    assert holidays.note(2026) == "工作日按法定节假日和调休算"
    assert "2028 年的安排还没更新" in holidays.note(2027)
    # 单位放在数据目录里的表：先补上 2028 的元旦（周六），1-3（周一）补休
    (tmp_path / "holidays.json").write_text('{"2028": {"off": ["2028-01-03"], "work": []}}', encoding="utf-8")
    holidays.configure(tmp_path)
    try:
        assert nxt(spec, D(2027, 12, 31, 10, 0)) == D(2028, 1, 4, 9, 0)
        assert holidays.note(2027) == "工作日按法定节假日和调休算"
    finally:
        holidays.configure()


def test_routine_turn_uses_named_procedure_and_note(tmp_path):
    st = Store(tmp_path / "db.sqlite")
    r = _routine(st)
    st.proc_save(title="周报汇总", when_text="把各科周报合成一份", steps="逐个读")
    s = st.create_session()
    t = st.create_turn(s["id"], "做一下", "")  # 这句话本身对不上任何做法，照样要用点名的那条
    llm = FakeLLM([StepResult(content="今天的日报没找到。")])
    ctl = agent.TurnControl(emit=lambda ev: None)
    asyncio.run(agent.run_turn(llm=llm, store=st, session_id=s["id"], turn_id=t["id"], user_text="做一下",
                               ctl=ctl, data_dir=tmp_path, vision=True, routine=r))
    sent = llm.seen[0][-1]["content"]
    assert "按晚折算" not in sent and "按门店加总" in sent and "自动开始的例行任务「销售日报汇总」" in sent
    assert "[例行任务] 已经设好" in sent
    assert st.list_turns(s["id"])[0]["display"]["steps"][0]["label"].startswith("照上次学会的做法")


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("VELA_NO_SCHEDULER", "1")
    monkeypatch.setattr("vela_core.config.ConfigStore.load",
                        lambda self: ModelConfig(base_url="http://x", model="m", thinking="default"))
    seen = []

    async def fake_run_turn(**kw):
        seen.append(kw)
        kw["ctl"].emit({"type": "done", "status": "done", "display": {}})
        kw["store"].finish_turn(kw["turn_id"], display={}, changes={}, status="done")

    class NoLLM:
        def __init__(self, cfg):
            pass

        async def close(self):
            pass

    monkeypatch.setattr(agent, "run_turn", fake_run_turn)
    monkeypatch.setattr(server, "LLM", NoLLM)
    c = TestClient(create_app(tmp_path / "data", "tk"), headers={"x-vela-token": "tk"})
    c.seen = seen
    c.store = Store(tmp_path / "data" / "vela.db")
    return c


def test_run_now_opens_routine_session(client, tmp_path):
    d = tmp_path / "日报"
    d.mkdir()
    st = client.store
    r = _routine(st, next_at=time.time() + 3600)
    st.routine_save(title=r["title"], instruction=r["instruction"], schedule=r["schedule"], scope={"folders": [str(d)], "files": []},
                    proc_id=r["proc_id"], next_at=r["next_at"], rid=r["id"])
    sid = client.post(f"/api/routines/{r['id']}/run").json()["session_id"]
    for _ in range(100):
        if st.routine_get(r["id"])["last_status"] == "done":
            break
        time.sleep(0.02)
    s = client.get(f"/api/sessions/{sid}").json()
    assert s["meta"] == {"routine": r["id"]} and s["title"].startswith("销售日报汇总 · ") and s["perm"] == "auto"
    assert s["scope"]["folders"] == [str(d)] and s["turns"][0]["user_text"] == "把今天的销售日报汇总一下"
    kw = client.seen[0]
    assert kw["routine"]["id"] == r["id"] and "desktop" in kw  # 桌面软件照给，第一次动鼠标键盘等人点「开始」
    lst = client.get("/api/routines").json()
    assert lst[0]["runs"] == 1 and lst[0]["files"] == [str(d)] and lst[0]["when"] == "每天 9:00"
    assert [x for x in client.get("/api/sessions").json() if x["id"] == sid][0]["meta"]["routine"] == r["id"]

    p = client.patch(f"/api/routines/{r['id']}", json={"enabled": False}).json()
    assert p["enabled"] is False and p["next_text"] == ""
    assert client.delete(f"/api/routines/{r['id']}").json()["ok"] and client.get("/api/routines").json() == []


def test_auto_mode_still_asks_before_setting(tmp_path):
    from test_agent_loop import run
    sched = {"title": "差旅费核查", "instruction": "核查上个月的差旅费", "repeat": "monthly", "time": "09:00", "day": 1}
    script = [StepResult(tool_calls=[call("save_procedure", {"title": "差旅费核查", "when": "差旅费核查", "steps": "按晚折算"}),
                                     call("schedule_routine", sched, 1)]),
              StepResult(content="设好了，下个月 1 号 9 点做。")]
    cards = []

    def on(ev, ctl):
        if ev["type"] == "confirm":
            cards.append(ev)
            asyncio.get_event_loop().call_soon(ctl.resolve_confirm, ev["id"], True, False)

    store, sid, events, _ = run(tmp_path, script, on, folder=tmp_path, perm="auto")
    assert len(cards) == 1 and cards[0]["title"] == "设成例行任务「差旅费核查」，可以吗？"
    r = store.routine_find("差旅费核查")
    assert r and r["schedule"]["day"] == 1 and r["source_session"] == sid


def test_phase1_db_gets_missed_at(tmp_path):
    import sqlite3
    db = tmp_path / "db.sqlite"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE routines (id TEXT PRIMARY KEY, title TEXT NOT NULL, instruction TEXT NOT NULL, "
                "proc_id TEXT NOT NULL DEFAULT '', schedule TEXT NOT NULL, scope TEXT NOT NULL DEFAULT '{}', "
                "enabled INTEGER NOT NULL DEFAULT 1, runs INTEGER NOT NULL DEFAULT 0, next_at REAL, last_at REAL, "
                "last_status TEXT NOT NULL DEFAULT '', last_session TEXT NOT NULL DEFAULT '', last_error TEXT NOT NULL DEFAULT '', "
                "source_session TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL, updated_at REAL NOT NULL)")
    con.execute("INSERT INTO routines(id, title, instruction, schedule, created_at, updated_at) VALUES ('r1','日报','做日报',"
                "'{\"repeat\":\"daily\",\"time\":\"09:00\"}', 0, 0)")
    con.commit()
    con.close()
    st = Store(db)
    assert st.routine_get("r1")["missed_at"] == 0
    st.routine_update("r1", missed_at=5.0)


# ---- 新文件到了就做 ----
import os

from vela_core import watch


def test_watch_listing_skips_temp_and_matches_pattern(tmp_path):
    for n in ["销售日报-11-04.xlsx", "~$销售日报-11-04.xlsx", "销售日报-11-05.xlsx.crdownload", "日报汇总.xlsx", ".DS_Store"]:
        (tmp_path / n).write_text("x")
    (tmp_path / "子文件夹").mkdir()
    assert set(watch.listing(tmp_path, "销售日报-*.XLSX")) == {"销售日报-11-04.xlsx"}
    assert set(watch.listing(tmp_path)) == {"销售日报-11-04.xlsx", "日报汇总.xlsx"}
    assert watch.listing(tmp_path / "没有") is None


def _watch_routine(st, folder, pattern="销售日报-*.csv"):
    st.proc_save(title="销售日报汇总", when_text="汇总每天的销售日报", steps="1. 读日报")
    scope = Scope()
    scope.add(str(folder))
    ctx = ToolContext(scope, changes=None, session_id="s0")
    a = {"title": "销售日报汇总", "instruction": "把新来的销售日报汇总进《日报汇总.csv》", "repeat": "new_file",
         "folder": str(folder), "pattern": pattern}
    tool = _tool(st)
    assert tool.precheck(a, ctx) is None
    card = tool.confirm(a, ctx)
    assert "里来了新的「销售日报-*.csv」就做" in card["items"][0] and "已经在里面的不算" in card["items"][0]
    assert "之后来的才做" in tool.run(a, ctx).text
    return st.routine_find("销售日报汇总")


def test_new_file_folder_must_be_in_scope(tmp_path):
    st = Store(tmp_path / "db.sqlite")
    st.proc_save(title="销售日报汇总", when_text="汇总每天的销售日报", steps="1")
    other = tmp_path / "别处"
    other.mkdir()
    ctx = ToolContext(Scope(), changes=None)
    a = {"title": "销售日报汇总", "instruction": "汇总", "repeat": "new_file", "folder": str(other)}
    assert "拖进" in _tool(st).precheck(a, ctx)


def test_new_file_triggers_once_written_and_not_by_own_output(tmp_path):
    d = tmp_path / "日报"
    d.mkdir()
    (d / "销售日报-11-03.csv").write_text("旧的")
    st = Store(tmp_path / "db.sqlite")
    r = _watch_routine(st, d)
    assert set(r["watch"]["seen"]) == {"销售日报-11-03.csv"} and r["next_at"] is None
    got = []

    async def start(x):
        got.append(x)
        return f"sid{len(got)}", f"tid{len(got)}"

    sch = routines.Scheduler(st, start)
    now = time.time()
    assert asyncio.run(sch.tick(now)) == []  # 没有新的
    (d / "销售日报-11-04.csv").write_text("门店,金额\n")
    assert asyncio.run(sch.tick(now)) == []  # 第一次看到：等它写完
    with open(d / "销售日报-11-04.csv", "a") as f:
        f.write("城东店,100\n")  # 还在写
    assert asyncio.run(sch.tick(now)) == []
    assert asyncio.run(sch.tick(now)) == [r["id"]]  # 两次看下来没变了
    assert got[0]["new_files"] == ["销售日报-11-04.csv"]
    assert "《销售日报-11-04.csv》，就处理这几份" in routines.note(got[0])

    # 做的过程中又来了一份：不开第二个，等这次做完
    (d / "销售日报-11-05.csv").write_text("x")
    assert asyncio.run(sch.tick(now)) == [] and asyncio.run(sch.tick(now)) == []
    # 这一轮自己把 11-04 那份改了（比如在原表里加了合计行）：不算新来的
    with open(d / "销售日报-11-04.csv", "a") as f:
        f.write("合计,100\n")
    turn = {"status": "done", "display": {"files": [{"path": str(d / "销售日报-11-04.csv")}]}}
    sch.finished(r["id"], "sid1", turn)
    assert asyncio.run(sch.tick(now)) == []
    assert asyncio.run(sch.tick(now)) == [r["id"]]
    assert got[1]["new_files"] == ["销售日报-11-05.csv"]

    # 同名文件被换成新的一份（每天覆盖《今日日报》那种）也算
    sch.finished(r["id"], "sid2", {"status": "done", "display": {"files": []}})
    os.utime(d / "销售日报-11-03.csv", (now + 50, now + 50))
    asyncio.run(sch.tick(now))
    assert asyncio.run(sch.tick(now)) == [r["id"]] and got[2]["new_files"] == ["销售日报-11-03.csv"]


def test_new_file_long_ago_offers_then_runs_pending(tmp_path):
    d = tmp_path / "日报"
    d.mkdir()
    st = Store(tmp_path / "db.sqlite")
    r = _watch_routine(st, d)
    got, events = [], []

    async def start(x):
        got.append(x)
        return "sid", "tid"

    sch = routines.Scheduler(st, start, on_event=events.append)
    f = d / "销售日报-11-01.csv"
    f.write_text("x")
    old = time.time() - 3 * 86400  # 拷进来时带着三天前的修改时间
    os.utime(f, (old, old))
    asyncio.run(sch.tick())
    assert asyncio.run(sch.tick()) == [] and events[0]["type"] == "routine_missed"
    r1 = st.routine_get(r["id"])
    assert r1["missed_at"] and set(r1["watch"]["pending"]) == {"销售日报-11-01.csv"}
    assert routines.public(r1)["pending"] == ["销售日报-11-01.csv"]
    assert asyncio.run(sch.tick()) == []  # 已经记进 seen，不会反复问
    asyncio.run(sch.run(st.routine_get(r["id"])))  # 用户点「现在做」
    assert got[0]["new_files"] == ["销售日报-11-01.csv"]
    r2 = st.routine_get(r["id"])
    assert r2["missed_at"] == 0 and not r2["watch"]["pending"]


def test_new_file_folder_gone_reports_error(tmp_path):
    d = tmp_path / "日报"
    d.mkdir()
    st = Store(tmp_path / "db.sqlite")
    r = _watch_routine(st, d)
    sch = routines.Scheduler(st, lambda x: None)
    d.rmdir()
    asyncio.run(sch.tick())
    assert "打不开" in routines.public(st.routine_get(r["id"]))["watch_error"]
    d.mkdir()
    asyncio.run(sch.tick())
    assert routines.public(st.routine_get(r["id"]))["watch_error"] == ""


def test_desktop_first_card_waits_for_user_in_routine():
    from types import SimpleNamespace
    from vela_core.desktop import tools as dt_tools
    svc = SimpleNamespace(allowed=set(), win=SimpleNamespace(title="财务报销系统"))
    ctx = ToolContext(Scope(), changes=None, session_id="s1")
    assert dt_tools._first_card(svc, ctx)["title"] == "要开始操作「财务报销系统」了，可以吗？"
    ctx.routine = "报销录入"
    card = dt_tools._first_card(svc, ctx)
    assert card["always"] and card["allow_label"] == "开始" and "例行任务「报销录入」" in card["title"]
    assert "之前我不会动鼠标键盘" in card["body"]
