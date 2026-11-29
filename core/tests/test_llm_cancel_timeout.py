"""模型请求挂起时的「立刻停止」与首包读超时不白等 9 分钟。"""
import asyncio
import time
from types import SimpleNamespace

import httpx
import pytest
from openai import APITimeoutError

from vela_core import agent, llm as llm_mod
from vela_core.config import ModelConfig
from vela_core.llm import LLM, ModelUnavailable, StepResult
from vela_core.store import Store


def test_cancel_aborts_hanging_create_immediately():
    """TCP 建连后首包一直不回来：用户点停止必须立刻中止，而不是干等 180 秒 × 3 次。"""
    cancel = asyncio.Event()
    m = LLM(ModelConfig(base_url="http://127.0.0.1:9", model="x"), cancel=cancel)
    calls = 0

    async def hanging_create(**kw):
        nonlocal calls
        calls += 1
        await asyncio.sleep(30)

    m._client.chat.completions.create = hanging_create  # type: ignore[method-assign]

    async def run():
        async def trigger():
            await asyncio.sleep(0.05)
            cancel.set()

        t = asyncio.create_task(trigger())
        t0 = time.monotonic()
        items = [x async for x in m.stream([{"role": "user", "content": "hi"}], None)]
        dt = time.monotonic() - t0
        await t
        await m.close()
        return items, dt

    items, dt = asyncio.run(run())
    assert items == []
    assert calls == 1
    assert dt < 0.5


def test_cancel_aborts_hanging_chunk_and_closes_stream():
    """流建立后卡在等下一块数据：点停止立刻中止并关闭底层流。"""
    cancel = asyncio.Event()
    m = LLM(ModelConfig(base_url="http://127.0.0.1:9", model="x"), cancel=cancel)
    closed = False

    class HangingStream:
        def __init__(self):
            self.sent = False

        def __aiter__(self):
            return self

        async def __anext__(self):
            if not self.sent:
                self.sent = True
                delta = SimpleNamespace(content="头", reasoning_content=None, tool_calls=None)
                return SimpleNamespace(usage=None, choices=[SimpleNamespace(delta=delta, finish_reason=None)])
            await asyncio.sleep(30)

        async def close(self):
            nonlocal closed
            closed = True

    async def fake_create(**kw):
        return HangingStream()

    m._client.chat.completions.create = fake_create  # type: ignore[method-assign]

    async def run():
        async def trigger():
            await asyncio.sleep(0.05)
            cancel.set()

        t = asyncio.create_task(trigger())
        t0 = time.monotonic()
        items = [x async for x in m.stream([{"role": "user", "content": "hi"}], None)]
        dt = time.monotonic() - t0
        await t
        await m.close()
        return items, dt

    items, dt = asyncio.run(run())
    assert items == [("text", "头")]
    assert closed is True
    assert dt < 0.5


def test_cancel_aborts_retry_sleep(monkeypatch):
    """重试退避等待期间点停止：立刻结束，不继续发起下一次重试。"""
    cancel = asyncio.Event()
    m = LLM(ModelConfig(base_url="http://127.0.0.1:9", model="x"), cancel=cancel)
    calls = 0

    async def once(kw):
        nonlocal calls
        calls += 1
        raise httpx.ReadError("drop")
        yield  # pragma: no cover

    monkeypatch.setattr(m, "_stream_once", once)

    async def run():
        async def trigger():
            await asyncio.sleep(0.05)
            cancel.set()

        t = asyncio.create_task(trigger())
        t0 = time.monotonic()
        items = [x async for x in m.stream([{"role": "user", "content": "hi"}], None)]
        dt = time.monotonic() - t0
        await t
        await m.close()
        return items, dt

    items, dt = asyncio.run(run())
    assert items == []
    assert calls == 1
    assert dt < 0.5


def test_first_byte_read_timeout_does_not_retry_three_times():
    """首包等满 180 秒的 APITimeoutError（非 ConnectTimeout）：不再重试 3 次拖成 9 分钟。"""
    m = LLM(ModelConfig(base_url="http://127.0.0.1:9", model="x"))
    calls = 0

    async def timeout_create(**kw):
        nonlocal calls
        calls += 1
        req = httpx.Request("POST", "http://127.0.0.1:9/chat/completions")
        err = APITimeoutError(request=req)
        err.__cause__ = httpx.ReadTimeout("read timed out")
        raise err

    m._client.chat.completions.create = timeout_create  # type: ignore[method-assign]

    async def run():
        try:
            with pytest.raises(ModelUnavailable, match="超过 3 分钟"):
                async for _ in m.stream([{"role": "user", "content": "hi"}], None):
                    pass
        finally:
            await m.close()

    asyncio.run(run())
    assert calls == 1


def test_connect_timeout_still_retries_three_times(monkeypatch):
    """10 秒建连超时（ConnectTimeout）照旧重试 3 次应对临时抖动。"""
    m = LLM(ModelConfig(base_url="http://127.0.0.1:9", model="x"))
    calls = 0

    async def connect_timeout_create(**kw):
        nonlocal calls
        calls += 1
        req = httpx.Request("POST", "http://127.0.0.1:9/chat/completions")
        err = APITimeoutError(request=req)
        err.__cause__ = httpx.ConnectTimeout("connect timed out")
        raise err

    m._client.chat.completions.create = connect_timeout_create  # type: ignore[method-assign]
    real = asyncio.sleep
    monkeypatch.setattr(llm_mod.asyncio, "sleep", lambda s: real(0))

    async def run():
        try:
            with pytest.raises(ModelUnavailable, match="连不上"):
                async for _ in m.stream([{"role": "user", "content": "hi"}], None):
                    pass
        finally:
            await m.close()

    asyncio.run(run())
    assert calls == 3


def test_run_turn_cancel_while_model_stalled(tmp_path):
    """端到端 run_turn：哪怕模型桩完全不吐任何 chunk，点停止也能在 0.5 秒内落盘为 cancelled。"""
    store = Store(tmp_path / "t.db")
    sess = store.create_session("chat")
    turn = store.create_turn(sess["id"], "1", "")
    events: list[dict] = []
    ctl = agent.TurnControl(emit=events.append)

    class StalledLLM:
        async def stream(self, messages, tools, **kw):
            await asyncio.sleep(30)
            yield  # pragma: no cover

    async def run():
        async def trigger():
            await asyncio.sleep(0.05)
            ctl.cancel.set()

        t = asyncio.create_task(trigger())
        t0 = time.monotonic()
        await agent.run_turn(llm=StalledLLM(), store=store, session_id=sess["id"], turn_id=turn["id"],
                             user_text="1", ctl=ctl, data_dir=tmp_path, vision=False)
        dt = time.monotonic() - t0
        await t
        return dt

    dt = asyncio.run(run())
    assert dt < 0.5
    done = next(e for e in events if e["type"] == "done")
    assert done["status"] == "cancelled"
    assert store.get_turn(turn["id"])["status"] == "cancelled"


def test_run_turn_real_llm_multichunk_no_contextvar_error(tmp_path):
    """端到端 run_turn + 真实 LLM 多块流式返回：跨 Task 推进异步生成器不能报 ContextVar reset 错误。"""
    store = Store(tmp_path / "t.db")
    sess = store.create_session("chat")
    turn = store.create_turn(sess["id"], "1", "")
    events: list[dict] = []
    ctl = agent.TurnControl(emit=events.append)
    llm = LLM(ModelConfig(base_url="http://127.0.0.1:9", model="x"))
    llm.set_cancel(ctl.cancel)

    class MultiChunkStream:
        def __init__(self):
            self.parts = ["你", "好", "！"]

        def __aiter__(self):
            return self

        async def __anext__(self):
            if not self.parts:
                raise StopAsyncIteration
            ch = self.parts.pop(0)
            delta = SimpleNamespace(content=ch, reasoning_content=None, tool_calls=None)
            return SimpleNamespace(usage=None, choices=[SimpleNamespace(delta=delta, finish_reason=None if self.parts else "stop")])

        async def close(self):
            pass

    async def fake_create(**kw):
        return MultiChunkStream()

    llm._client.chat.completions.create = fake_create  # type: ignore[method-assign]

    async def run():
        try:
            await agent.run_turn(llm=llm, store=store, session_id=sess["id"], turn_id=turn["id"],
                                 user_text="1", ctl=ctl, data_dir=tmp_path, vision=False)
        finally:
            await llm.close()

    asyncio.run(run())
    done = next(e for e in events if e["type"] == "done")
    assert done["status"] == "done"
    assert done["display"]["error"] == ""
    assert done["display"]["text"] == "你好！"


def test_cancel_during_code_mode_prep_hang(tmp_path, monkeypatch):
    """代码模式准备阶段（如 Windows 上工具链探测卡住）：点停止必须立刻中止，绝不能把整轮锁死在发请求之前。"""
    from vela_core import project_info
    from vela_core.scope import Scope

    proj = tmp_path / "proj"
    proj.mkdir()
    store = Store(tmp_path / "t.db")
    sess = store.create_session("code")
    sc = Scope()
    sc.add(str(proj))
    store.update_session(sess["id"], scope=sc.to_json())
    turn = store.create_turn(sess["id"], "这个文件夹下有什么？", "")
    events: list[dict] = []
    ctl = agent.TurnControl(emit=events.append)

    def hanging_describe(folder):
        time.sleep(10)
        return ""

    monkeypatch.setattr(project_info, "describe", hanging_describe)

    class UnusedLLM:
        async def stream(self, messages, tools, **kw):
            raise AssertionError("准备阶段取消后不该再发模型请求")
            yield  # pragma: no cover

    async def run():
        async def trigger():
            await asyncio.sleep(0.05)
            ctl.cancel.set()

        t = asyncio.create_task(trigger())
        t0 = time.monotonic()
        await agent.run_turn(llm=UnusedLLM(), store=store, session_id=sess["id"], turn_id=turn["id"],
                             user_text="这个文件夹下有什么？", ctl=ctl, data_dir=tmp_path, vision=False)
        dt = time.monotonic() - t0
        await t
        return dt

    dt = asyncio.run(run())
    assert dt < 0.5
    done = next(e for e in events if e["type"] == "done")
    assert done["status"] == "cancelled"


def test_gitinfo_branch_reads_head_without_spawning_git(tmp_path, monkeypatch):
    """读分支优先直读 .git/HEAD（无 .git 直接返回空），避免 Windows 上拉起 git.exe 卡住。"""
    from vela_core import gitinfo

    monkeypatch.setattr(gitinfo, "_git", lambda *a, **k: (_ for _ in ()).throw(AssertionError("不应启动 git.exe")))
    plain = tmp_path / "plain"
    plain.mkdir()
    assert gitinfo.branch(plain) == ""

    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".git" / "HEAD").write_text("ref: refs/heads/feature/demo\n", encoding="utf-8")
    assert gitinfo.branch(repo) == "feature/demo"

    (repo / ".git" / "HEAD").write_text("0123456789abcdef0123456789abcdef01234567\n", encoding="utf-8")
    assert gitinfo.branch(repo) == "0123456"


def test_project_info_probes_in_parallel(monkeypatch):
    """工具链探测并行执行，多个慢命令不会串行累加耗时。"""
    from vela_core import project_info, user_env

    monkeypatch.setattr(project_info, "_TOOLS", [
        ("a", ["a", "--version"]), ("b", ["b", "--version"]), ("c", ["c", "--version"]),
    ])
    monkeypatch.setattr(project_info, "_found", {})
    monkeypatch.setattr(project_info, "_missing", None)
    monkeypatch.setattr(user_env, "refresh", lambda: None)

    def slow_ver(cmd):
        time.sleep(0.15)
        return "1.0.0"

    monkeypatch.setattr(project_info, "_version", slow_ver)
    t0 = time.monotonic()
    out = project_info.toolchain()
    dt = time.monotonic() - t0
    assert "a 1.0.0" in out and "b 1.0.0" in out and "c 1.0.0" in out
    assert dt < 0.35


def test_cancel_during_blocking_read_tool(tmp_path, monkeypatch):
    """同步工具（如 read_excel）阻塞在工作线程里时：点停止必须立刻脱离等待、落盘并结束本轮。"""
    import threading
    from vela_core import project_info
    from vela_core.office import excel_service
    from vela_core.scope import Scope

    proj = tmp_path / "proj"
    proj.mkdir()
    xlsx = proj / "订单.xlsx"
    xlsx.write_bytes(b"placeholder")
    entered = threading.Event()
    release = threading.Event()

    def hanging_read(*a, **k):
        entered.set()
        release.wait(timeout=3.0)
        return "ok"

    monkeypatch.setattr(project_info, "describe", lambda folder: "")
    monkeypatch.setattr(excel_service, "read_sheet", hanging_read)

    store = Store(tmp_path / "t.db")
    sess = store.create_session("code")
    sc = Scope()
    sc.add(str(proj))
    store.update_session(sess["id"], scope=sc.to_json())
    turn = store.create_turn(sess["id"], "读订单", "")
    events: list[dict] = []
    ctl = agent.TurnControl(emit=events.append)

    class OneToolLLM:
        async def stream(self, messages, tools, **kw):
            tc = [{"id": "c1", "type": "function", "function": {"name": "read_excel", "arguments": f'{{"path": "{xlsx.as_posix()}"}}'}}]
            yield "done", StepResult(tool_calls=tc)

    async def run():
        async def trigger():
            while not entered.is_set():
                await asyncio.sleep(0.01)
            ctl.cancel.set()

        t = asyncio.create_task(trigger())
        t0 = time.monotonic()
        try:
            await agent.run_turn(llm=OneToolLLM(), store=store, session_id=sess["id"], turn_id=turn["id"],
                                 user_text="读订单", ctl=ctl, data_dir=tmp_path, vision=False)
        finally:
            release.set()
        dt = time.monotonic() - t0
        await t
        return dt

    dt = asyncio.run(run())
    assert entered.is_set()
    assert dt < 1.0
    done = next(e for e in events if e["type"] == "done")
    assert done["status"] == "cancelled"
    saved = store.get_turn(turn["id"])
    assert saved["status"] == "cancelled"
    assert saved["display"]["steps"] and saved["display"]["steps"][0]["label"] == "读了 订单.xlsx"


def test_blocking_read_tool_timeout(tmp_path, monkeypatch):
    """读工具意外卡死时由 READ_TOOL_TIMEOUT 兜底中止，不会把整轮永久锁死。"""
    import threading
    from vela_core import project_info
    from vela_core.office import excel_service
    from vela_core.scope import Scope

    proj = tmp_path / "proj"
    proj.mkdir()
    xlsx = proj / "卡死.xlsx"
    xlsx.write_bytes(b"placeholder")
    release = threading.Event()

    monkeypatch.setattr(project_info, "describe", lambda folder: "")
    monkeypatch.setattr(agent, "READ_TOOL_TIMEOUT", 0.15)
    monkeypatch.setattr(agent, "TOOL_SLOW_LOG_S", 0.05)
    monkeypatch.setattr(excel_service, "read_sheet", lambda *a, **k: (release.wait(timeout=3.0), "ok")[1])

    store = Store(tmp_path / "t.db")
    sess = store.create_session("code")
    sc = Scope()
    sc.add(str(proj))
    store.update_session(sess["id"], scope=sc.to_json())
    turn = store.create_turn(sess["id"], "读表", "")
    events: list[dict] = []
    ctl = agent.TurnControl(emit=events.append)

    class TwoStepLLM:
        def __init__(self):
            self.n = 0

        async def stream(self, messages, tools, **kw):
            self.n += 1
            if self.n == 1:
                tc = [{"id": "c1", "type": "function", "function": {"name": "read_excel", "arguments": f'{{"path": "{xlsx.as_posix()}"}}'}}]
                yield "done", StepResult(tool_calls=tc)
            else:
                assert any("耗时超过" in str(m.get("content", "")) for m in messages if m.get("role") == "tool")
                yield "done", StepResult(content="文件过大或异常，未能读出")

    async def run():
        t0 = time.monotonic()
        try:
            await agent.run_turn(llm=TwoStepLLM(), store=store, session_id=sess["id"], turn_id=turn["id"],
                                 user_text="读表", ctl=ctl, data_dir=tmp_path, vision=False)
            return time.monotonic() - t0
        finally:
            release.set()

    dt = asyncio.run(run())
    assert dt < 1.0
    done = next(e for e in events if e["type"] == "done")
    assert done["status"] == "done" and "未能读出" in done["display"]["text"]


def test_excel_ghost_dimension_stray_cell_streaming_and_xls(monkeypatch):
    """幽灵 dimension、XFD1048576 误填格、流式大表分页、老版 .xls 均快速返回且不卡死。"""
    import io
    import zipfile
    from openpyxl import Workbook
    from vela_core.office import excel_service

    wb = Workbook()
    ws = wb.active
    ws.append(["订单号", "门店", "积分"])
    for i in range(50):
        ws.append([f"ORD{i}", f"门店{i}", i * 10])
    buf = io.BytesIO()
    wb.save(buf)
    raw = buf.getvalue()

    # 1. 幽灵 dimension 膨胀到 A1:XFD1048576
    b_dim = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(raw), "r") as zin, zipfile.ZipFile(b_dim, "w", zipfile.ZIP_DEFLATED) as zout:
        for nm in zin.namelist():
            data = zin.read(nm)
            if nm == "xl/worksheets/sheet1.xml":
                data = data.decode().replace('ref="A1:C51"', 'ref="A1:XFD1048576"').encode()
            zout.writestr(nm, data)
    t0 = time.monotonic()
    out_dim = excel_service.read_sheet(b_dim.getvalue(), "ghost.xlsx")
    assert time.monotonic() - t0 < 1.0
    assert "51行×3列" in out_dim and "ORD49" in out_dim

    # 2. 真实单元格落在 XFD1048576
    b_stray = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(raw), "r") as zin, zipfile.ZipFile(b_stray, "w", zipfile.ZIP_DEFLATED) as zout:
        for nm in zin.namelist():
            data = zin.read(nm)
            if nm == "xl/worksheets/sheet1.xml":
                data = data.decode().replace("C51", "XFD1048576").encode()
            zout.writestr(nm, data)
    t0 = time.monotonic()
    out_stray = excel_service.read_sheet(b_stray.getvalue(), "stray.xlsx")
    assert time.monotonic() - t0 < 1.0
    assert "ORD49" in out_stray

    # 3. 流式模式分页正常截断
    monkeypatch.setattr(excel_service, "FULL_MODE_MAX_BYTES", 10)
    out_ro = excel_service.read_sheet(raw, "big.xlsx", max_rows=10)
    assert "流式读取" in out_ro and "start_row=12" in out_ro and "ORD9" in out_ro and "ORD15" not in out_ro

    # 4. 老版 .xls / OLE2 头清晰报错
    with pytest.raises(excel_service.ExcelError, match=r"\.xls"):
        excel_service.read_sheet(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1payload", "old.xlsx")
