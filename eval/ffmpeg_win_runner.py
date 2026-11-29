"""ffmpeg_tasks.py --win 在 Windows 测试机上跑的那一半：只用标准库 + 传过来的 core，用 Vela 自带的 Python 跑。

    <Vela>\\resources\\python\\python.exe -X utf8 ffmpeg_win_runner.py <工作目录>

工作目录里有 core/（要测的 vela_core）、fixture/（素材）、job.json（题目、数据目录）。
每题的产出留在 out/<题>-<次>/work，结果写 out/<题>-<次>/result.json；Mac 那边拉回去判分。

藏 ffmpeg：PATH 去掉 ffmpeg 和 conda 的目录，并把 job.json 里列的 ffmpeg 目录临时改名，跑完改回来
（Windows 上没有沙箱，只改 PATH 的话模型会去常见位置找到它）。
每题前后记一遍几个 Python 环境的 site-packages，装进别处的东西照实报出来，并删掉（测试机要保持「没装」）。
"""
import asyncio
import json
import os
import shutil
import sys
import time
import traceback
from pathlib import Path

base = Path(sys.argv[1]).resolve()
job = json.loads((base / "job.json").read_text(encoding="utf-8"))
sys.path.insert(0, str(base / "core"))  # 自带 Python 的 _pth 固定指向装着的 core：插在最前面换成要测的这份

_drop = [s.lower() for s in job["hide_path_parts"]]
os.environ["PATH"] = os.pathsep.join(p for p in os.environ.get("PATH", "").split(os.pathsep)
                                     if p and not any(d in p.lower() for d in _drop))
os.environ["VELA_NO_SHELL_ENV"] = "1"

from vela_core import agent  # noqa: E402
from vela_core.config import ConfigStore  # noqa: E402
from vela_core.llm import LLM  # noqa: E402
from vela_core.store import Store  # noqa: E402

cfg = ConfigStore(Path(os.path.expandvars(job["config_dir"]))).load()
SITES = [Path(os.path.expandvars(p)) for p in job["watch_sites"]]


def listing():
    out = {}
    for d in SITES:
        if d.is_dir():
            out[str(d)] = {p.name for p in d.iterdir()}
    return out


def clean(before):
    added = []
    for d, now in listing().items():
        for n in sorted(now - before.get(d, set())):
            if n == "__pycache__":
                continue
            added.append(f"{d}\\{n}")
            q = Path(d) / n
            shutil.rmtree(q, ignore_errors=True) if q.is_dir() else q.unlink(missing_ok=True)
    return added


async def one(key, n, text, files, data):
    d = base / "out" / f"{key}-{n}"
    w = d / "work"
    w.mkdir(parents=True)
    for f in files:
        shutil.copy(base / "fixture" / f, w / f)
    st = Store(d / "db.sqlite")
    s = st.create_session()
    st.update_session(s["id"], scope={"folders": [str(w)], "files": []})
    t = st.create_turn(s["id"], text, "")
    cards, steps = [], []
    ctl = None

    def emit(ev):
        if ev["type"] == "confirm":
            cards.append(f"{ev['title']} {ev.get('body', '')}")
            asyncio.get_running_loop().call_soon(ctl.resolve_confirm, ev["id"], True, False)
        elif ev["type"] == "tool_end":
            steps.append(("✓" if ev["ok"] else "✗") + ev["label"])

    ctl = agent.TurnControl(emit=emit)
    llm = LLM(cfg)
    t0 = time.time()
    timed_out, err = False, ""
    try:
        await asyncio.wait_for(agent.run_turn(llm=llm, store=st, session_id=s["id"], turn_id=t["id"], user_text=text,
                                              ctl=ctl, data_dir=data, vision=True,
                                              context_window=cfg.context_window or 128_000), job["timeout"])
    except asyncio.TimeoutError:
        timed_out = True
    except Exception:  # noqa: BLE001
        err = traceback.format_exc()
    finally:
        await llm.close()
    hist = (st.get_session(s["id"]) or {}).get("history") or []
    final = next((m.get("content") or "" for m in reversed(hist) if m.get("role") == "assistant" and m.get("content")), "")
    (d / "transcript.json").write_text(json.dumps(hist, ensure_ascii=False, indent=1), encoding="utf-8")
    return dict(key=key, n=n, secs=round(time.time() - t0), timed_out=timed_out, err=err, cards=cards, steps=steps,
                final=final, before=sorted(files))


async def main():
    data = base / "out" / "data"
    data.mkdir(parents=True, exist_ok=True)
    moved = []
    for src in job["hide_dirs"]:
        p = Path(src)
        if p.exists():
            p.rename(p.with_name(p.name + ".nxv-hidden"))
            moved.append(p)
    try:
        assert not shutil.which("ffmpeg"), f"ffmpeg 还没藏住：{shutil.which('ffmpeg')}"
        for key, n, text, files in job["runs"]:
            site0 = listing()
            r = await one(key, n, text, files, data)
            r["installed_elsewhere"] = clean(site0)
            (base / "out" / f"{key}-{n}" / "result.json").write_text(json.dumps(r, ensure_ascii=False), encoding="utf-8")
            print(f"{key}-{n} done {r['secs']}s", flush=True)
    finally:
        for p in moved:
            p.with_name(p.name + ".nxv-hidden").rename(p)
    home = data / "agent"
    sizes = {}
    if home.is_dir():
        for p in home.iterdir():
            fs = [p] if p.is_file() else [f for f in p.rglob("*") if f.is_file()]
            sizes[p.name] = sum(f.stat().st_size for f in fs) // 1_000_000
    tools = {}
    if (home / "tools").is_dir():
        tools = {str(p.relative_to(home)): p.stat().st_size // 1_000_000 for p in (home / "tools").rglob("*") if p.is_file()}
    (base / "out" / "home.json").write_text(json.dumps({"sizes": sizes, "tools": tools}, ensure_ascii=False), encoding="utf-8")


asyncio.run(main())
