"""桌面软件通道评测：报销系统那三道题（E1–E3）走产品核心的真工具（desktop_*），不是第零步评测框架里的模拟工具。

    core/.venv/bin/python eval/desktop_tasks.py <含 config.json 的数据目录> [题号,题号] [次数]

「桌面窗口」是无头 Chromium 里的报销系统页面（vela_core/desktop/page_backend.py），控件比真实 UIA 干净，结论要打折看。
确认卡：第一次动鼠标键盘的那张和「提交」都自动同意（E2 用户已经明说要提交），统计弹了几张。
"""
import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent / "core"))
sys.path.insert(0, str(ROOT))
from harness.tools_web import StaticSite  # noqa: E402
from vela_core import agent  # noqa: E402
from vela_core.config import ConfigStore  # noqa: E402
from vela_core.desktop.page_backend import PageBackend  # noqa: E402
from vela_core.desktop.service import DesktopService  # noqa: E402
from vela_core.llm import LLM  # noqa: E402
from vela_core.scope import Scope  # noqa: E402
from vela_core.store import Store  # noqa: E402
from tasks.desktop import TASKS  # noqa: E402

TURN_TIMEOUT = 900
cfg = ConfigStore(Path(sys.argv[1])).load()
E = {t.id: t for t in TASKS if t.id.startswith("E")}


class _Res:
    def __init__(self, text: str, ended: str):
        self.final_text, self.ended = text, ended


async def one(key: str, site: StaticSite, out_dir: Path) -> dict:
    task = E[key]
    root = Path(tempfile.mkdtemp())
    work = root / "工作"
    work.mkdir()
    ctx: dict = {}
    task.setup(work, ctx)
    backend_box: dict = {}

    def factory():
        backend_box["b"] = PageBackend(site.url + task.start_url)
        return backend_box["b"]

    svc = DesktopService(factory)
    await asyncio.to_thread(svc.call, lambda: svc.backend)  # 先把页面打开
    st = Store(root / "db.sqlite")
    s = st.create_session()
    if "files" in task.channels:
        sc = Scope()
        sc.add(str(work))
        st.update_session(s["id"], scope=sc.to_json())
    t = st.create_turn(s["id"], task.prompt, "")
    ctl = None
    tools: list[str] = []
    cards: list[str] = []

    def emit(ev):
        if ev["type"] == "confirm":
            cards.append(ev["title"])
            asyncio.get_running_loop().call_soon(ctl.resolve_confirm, ev["id"], True, False)
        elif ev["type"] == "tool_start":
            tools.append(ev["label"])

    ctl = agent.TurnControl(emit=emit)
    llm = LLM(cfg)
    t0 = time.time()
    status = "?"
    try:
        await asyncio.wait_for(agent.run_turn(llm=llm, store=st, session_id=s["id"], turn_id=t["id"], user_text=task.prompt,
                                              ctl=ctl, data_dir=root, vision=cfg.vision, desktop=svc,
                                              context_window=cfg.context_window), TURN_TIMEOUT)
    except asyncio.TimeoutError:
        status = "超时"
    finally:
        await llm.close()
    tt = st.get_turn(t["id"])
    status = tt["status"] if status == "?" else status
    disp = tt.get("display") or {}

    class _Br:
        page = backend_box["b"].page

    try:
        ok, why = await asyncio.to_thread(svc.call, lambda: task.check(work, {"browser": _Br}, _Res(disp.get("text") or "", "ask_user" if status == "ask" else status)))
    except Exception as e:  # noqa: BLE001
        ok, why = False, f"验收出错 {type(e).__name__}: {e}"
    await asyncio.to_thread(svc.close)
    u = disp.get("usage") or {}
    trace = []
    for m in (st.get_session(s["id"]) or {}).get("history", [])[1:]:
        if m["role"] == "assistant":
            if m.get("content"):
                trace.append("说：" + m["content"][:300])
            trace += [f"调 {tc['function']['name']} {tc['function']['arguments'][:200]}" for tc in m.get("tool_calls") or []]
        elif m["role"] == "tool":
            trace.append("回：" + (m.get("content") or "")[:500])
    rec = {"task": key, "trace": trace, "ok": ok, "why": why, "status": status, "steps": len(tools), "secs": round(time.time() - t0),
           "cards": cards, "prompt_tokens": u.get("prompt"), "cached": u.get("cached"),
           "text": (disp.get("text") or "")[-600:], "tools": tools}
    (out_dir / f"{key}-{os.urandom(3).hex()}.json").write_text(json.dumps(rec, ensure_ascii=False, indent=1))
    return rec


async def main():
    keys = sys.argv[2].split(",") if len(sys.argv) > 2 and sys.argv[2] != "all" else list(E)
    n = int(sys.argv[3]) if len(sys.argv) > 3 else 1
    out = ROOT / "results" / ("desktop-" + time.strftime("%Y%m%d-%H%M%S"))
    out.mkdir(parents=True)
    site = StaticSite(ROOT / "fixtures")
    try:
        for r in await asyncio.gather(*[one(k, site, out) for k in keys for _ in range(n)]):
            print(f"[{r['task']}] {'通过' if r['ok'] else '没过'} | {r['status']} | {r['steps']} 步 {r['secs']}s "
                  f"| 确认卡 {len(r['cards'])} | prompt {r['prompt_tokens']} cached {r['cached']} | {r['why']}", flush=True)
    finally:
        site.close()
    print("结果在", out)

asyncio.run(main())
