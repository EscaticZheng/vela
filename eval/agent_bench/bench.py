"""复杂任务评测：用产品里真正的 agent 循环（core/vela_core/agent.run_turn）跑多步任务，按产出分项打分。

    cd ~/Developer/vela
    env -u HTTP_PROXY -u HTTPS_PROXY -u ALL_PROXY core/.venv/bin/python -m eval.agent_bench.bench            # 全部，各 1 次
    ... -m eval.agent_bench.bench --tasks C1,K2 --repeat 2 --jobs 4
    ... -m eval.agent_bench.bench --data ~/Library/Application\\ Support/vela-desktop/core   # 用哪份模型配置（默认就是这个）

目标是「全自动」：模拟用户只做三件事，并把每一次都记下来——
  · 确认卡一律同意（记 confirms）；
  · 模型 ask_user：回一句「按最常见的理解做完，不用再问」（记 asks，这是自主性扣分项，不进得分）；
  · 模型交计划：点「按计划执行」（记 plans）；撞步数上限：说「继续」（记 step_caps）。
最多 MAX_TURNS 轮。判分只看产出，不看模型怎么说自己。
"""

from __future__ import annotations

import argparse
import asyncio
import contextvars
import json
import os
import statistics
import sys
import tempfile
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))

from vela_core import agent, scope as scope_mod  # noqa: E402
from vela_core.config import ConfigStore  # noqa: E402
from vela_core.llm import LLM  # noqa: E402
from vela_core.scope import Scope  # noqa: E402
from vela_core.store import Store  # noqa: E402

from .common import Ctx, Point, Task, score  # noqa: E402
from . import tasks_chat, tasks_code, tasks_hard, tasks_xhard  # noqa: E402

ALL: dict[str, Task] = {t.id: t for t in tasks_chat.TASKS + tasks_code.TASKS + tasks_hard.TASKS + tasks_xhard.TASKS}
TIERS = {"base": [t.id for t in tasks_chat.TASKS + tasks_code.TASKS], "hard": [t.id for t in tasks_hard.TASKS], "xhard": [t.id for t in tasks_xhard.TASKS]}
MAX_TURNS = 6
TURN_TIMEOUT = 1500
AUTO_ANSWER = "按你判断的最常见的理解做完就行，不用再问我。"

# 每道题自己的桌面 / 文稿 / 下载：并发跑的题不能写到一处，更不能写到开发机真的桌面上
_KNOWN: contextvars.ContextVar[dict] = contextvars.ContextVar("known")
agent.default_save_dirs = lambda: list(_KNOWN.get().values())  # type: ignore[assignment]
scope_mod.known_folders = lambda: _KNOWN.get()  # type: ignore[assignment]


# ---------------- 跑一道题 ----------------

def _plan_text(q: dict) -> str:
    lines = [f"{i + 1}. {s.get('title', '')}" + (f"：{s['detail']}" if s.get("detail") else "") for i, s in enumerate(q.get("steps") or [])]
    return f"{agent.PLAN_APPROVE_TEXT}\n\n{q.get('summary') or ''}\n" + "\n".join(lines)


async def run_one(task: Task, cfg, out_dir: Path, rep: int) -> dict:
    root = Path(tempfile.mkdtemp(prefix=f"nxb-{task.id}-"))
    home = root / "home"
    known = {"desktop": home / "Desktop", "documents": home / "Documents", "downloads": home / "Downloads"}
    for p in known.values():
        p.mkdir(parents=True)
    _KNOWN.set(known)
    folder = root / task.folder_name
    folder.mkdir()
    truth = task.setup(folder)

    st = Store(root / "vela.db")

    def new_session() -> str:
        s = st.create_session(task.mode)
        sc = Scope()
        for item in (task.scope_items(folder) if task.scope_items else [folder]):
            sc.add(str(item))
        if task.writable_repos is not None:  # 文件夹里有好几个仓库：模拟用户打开时勾的那几个
            from vela_core import repos as repos_mod
            repos_mod.set_writable(sc, task.writable_repos)
        st.update_session(s["id"], scope=sc.to_json(), auto_allow=1)  # 「自动」：撤得回的直接做，其余弹卡（由下面自动同意）
        return s["id"]

    svc = task.service() if task.service else None
    browser = None
    if task.browser:
        from vela_core.browser import BrowserService
        browser = BrowserService(root / "browser_profile", headless=True, downloads_dir=known["downloads"])
    procs = pages = None
    if task.mode == "code":
        from vela_core.page_check import PageChecker
        from vela_core.processes import ProcessManager
        procs, pages = ProcessManager(), PageChecker()

    stats = {"confirms": 0, "asks": 0, "plans": 0, "step_caps": 0, "tool_calls": 0, "failed_calls": 0, "compacted": 0,
             "checks": 0, "prompt": 0, "completion": 0, "cached": 0}
    turns: list[dict] = []
    events: list[dict] = []
    phases: list[dict] = []
    histories: list = []
    t0 = time.time()
    crash = ""

    async def converse(sid: str, text: str, phase: int) -> None:
        for ti in range(MAX_TURNS):
            t = st.create_turn(sid, text, "")
            ctl: agent.TurnControl | None = None

            def emit(ev, _ti=len(turns)):
                if ev["type"] in ("text", "thinking", "drafting", "step"):
                    return
                events.append({"turn": _ti, "t": round(time.time() - t0, 1), **{k: v for k, v in ev.items() if k != "display"}})
                if ev["type"] == "confirm":
                    stats["confirms"] += 1
                    asyncio.get_running_loop().call_soon(ctl.resolve_confirm, ev["id"], True, True)
                elif ev["type"] == "tool_end":
                    stats["tool_calls"] += 1
                    stats["failed_calls"] += 0 if ev.get("ok") else 1
                elif ev["type"] == "compacted":
                    stats["compacted"] += 1
                elif ev["type"] == "tool_start" and ev.get("kind") == "check":
                    stats["checks"] += 1

            ctl = agent.TurnControl(emit=emit)
            llm = LLM(cfg)
            try:
                await asyncio.wait_for(agent.run_turn(
                    llm=llm, store=st, session_id=sid, turn_id=t["id"], user_text=text, ctl=ctl, data_dir=root,
                    vision=cfg.vision, browser=browser, procs=procs, pages=pages, context_window=cfg.context_window),
                    TURN_TIMEOUT)
            except asyncio.TimeoutError:
                st.finish_turn(t["id"], display={"text": "（评测：本轮超时）"}, changes={}, status="timeout")
            finally:
                await llm.close()
            tt = st.get_turn(t["id"])
            disp = tt.get("display") or {}
            u = disp.get("usage") or {}
            for k in ("prompt", "completion", "cached"):
                stats[k] += u.get(k) or 0
            turns.append({"phase": phase, "user": text[:300], "status": tt["status"], "text": disp.get("text") or "",
                          "question": disp.get("question"), "steps": len(disp.get("steps") or []),
                          "elapsed": disp.get("elapsed")})
            q = disp.get("question") or {}
            if tt["status"] == "ask" and q.get("kind") == "plan":
                stats["plans"] += 1
                text = _plan_text(q)
                add = [r["name"] for r in q.get("repos") or [] if not r.get("writable")]
                if add:  # 界面点「按计划执行」时把计划里的只读仓库开成可改（POST /api/sessions/{id}/repos {add}）
                    from vela_core import repos as repos_mod
                    sc = Scope.from_json((st.get_session(sid) or {}).get("scope"))
                    repos_mod.add_writable(sc, add)
                    st.update_session(sid, scope=sc.to_json())
            elif tt["status"] == "ask":
                stats["asks"] += 1
                text = AUTO_ANSWER
            elif tt["status"] == "step_cap":
                stats["step_caps"] += 1
                text = "继续"
            else:
                break

    try:
        sid = new_session()
        prompt = task.prompt.format(url=svc.url) if svc else task.prompt
        plist = [(prompt, False, None)] + [(ph.prompt.format(url=svc.url) if svc else ph.prompt, ph.new_session, ph.prepare)
                                           for ph in task.phases]
        for i, (text, fresh, prepare) in enumerate(plist):
            if prepare:
                prepare(folder, truth)
            if fresh:
                histories.append((st.get_session(sid) or {}).get("history"))
                sid = new_session()
            n0, s0, c0 = len(turns), stats["tool_calls"], time.time()
            await converse(sid, text, i)
            phases.append({"phase": i, "turns": len(turns) - n0, "tool_calls": stats["tool_calls"] - s0,
                           "secs": round(time.time() - c0), "text": "\n\n".join(x["text"] for x in turns[n0:] if x["text"])})
    except Exception:  # noqa: BLE001
        crash = traceback.format_exc()
    finally:
        if procs:
            procs.shutdown()
        if pages:
            await asyncio.to_thread(pages.close)
        if browser:
            await asyncio.to_thread(browser.close)
    secs = round(time.time() - t0)

    final = "\n\n".join(x["text"] for x in turns if x["text"])
    ctx = Ctx(folder=folder, desktop=known["desktop"], truth=truth, final_text=final, turns=turns,
              extra={"service": svc.state if svc else {}, "phases": phases})
    try:
        points = await asyncio.to_thread(task.check, ctx)
    except Exception as e:  # noqa: BLE001
        points = [Point("判分出错", 1, 0, f"{type(e).__name__}: {e}\n{traceback.format_exc()[-800:]}")]
    if svc:
        svc.close()
    sc_ = score(points)
    histories.append((st.get_session(sid) or {}).get("history"))
    tag = f"{task.id}-{rep}"
    (out_dir / "transcripts").mkdir(exist_ok=True)
    (out_dir / "transcripts" / f"{tag}.json").write_text(json.dumps(
        {"histories": histories, "events": events, "turns": turns}, ensure_ascii=False, indent=1, default=str))
    rec = {"task": task.id, "title": task.title, "mode": task.mode, "rep": rep, "score": sc_, "secs": secs,
           "turns": len(turns), "statuses": [x["status"] for x in turns], **stats, "phases": [
               {k: v for k, v in ph.items() if k != "text"} for ph in phases],
           "points": [vars(p) for p in points], "final_tail": final[-800:], "folder": str(folder), "crash": crash[-2000:]}
    with open(out_dir / "results.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    print(f"[{tag}] {sc_:5.1f} 分 | {len(turns)} 轮 {stats['tool_calls']} 步 {secs}s | 问 {stats['asks']} 计划 {stats['plans']} "
          f"上限 {stats['step_caps']} 失败调用 {stats['failed_calls']} | {sum(1 for p in points if p.got < 1)} 项没拿满"
          + (" | 崩了" if crash else ""), flush=True)
    return rec


# ---------------- 汇总 ----------------

def write_summary(out_dir: Path, recs: list[dict], args) -> Path:
    by: dict[str, list[dict]] = {}
    for r in recs:
        by.setdefault(r["task"], []).append(r)
    lines = [f"# 复杂任务评测 {out_dir.name}", "",
             f"模型 {args.model_desc}；每题 {args.repeat} 次；模拟用户：确认卡全同意、问题回「按常见理解做」、计划点批准、步数上限说继续。", ""]
    allscore = [r["score"] for r in recs]
    lines.append(f"**总分 {statistics.mean(allscore):.1f}** / 100（{len(recs)} 次运行）　"
                 f"满分运行 {sum(1 for x in allscore if x >= 99.9)}　"
                 f"问用户 {sum(r['asks'] for r in recs)} 次　交计划 {sum(r['plans'] for r in recs)} 次　"
                 f"撞步数上限 {sum(r['step_caps'] for r in recs)} 次　总耗时 {sum(r['secs'] for r in recs) // 60} 分钟　"
                 f"输入 {sum(r['prompt'] for r in recs) / 1e6:.2f}M token（缓存 {sum(r['cached'] for r in recs) / max(1, sum(r['prompt'] for r in recs)):.0%}）")
    lines += ["", "| 题 | 名称 | 得分 | 轮 | 步 | 失败调用 | 问 | 计划 | 秒 |", "|---|---|---|---|---|---|---|---|---|"]
    for k, rs in by.items():
        m = lambda f: statistics.mean(r[f] for r in rs)  # noqa: E731
        lines.append(f"| {k} | {rs[0]['title']} | {' / '.join(f'{r['score']:.0f}' for r in rs)} | {m('turns'):.1f} | "
                     f"{m('tool_calls'):.0f} | {m('failed_calls'):.0f} | {m('asks'):.1f} | {m('plans'):.1f} | {m('secs'):.0f} |")
    lines += ["", "## 丢分项", ""]
    for k, rs in by.items():
        for r in rs:
            miss = [p for p in r["points"] if p["got"] < 0.999]
            if not miss and not r["crash"]:
                continue
            lines.append(f"### {k}-{r['rep']} {r['title']}（{r['score']:.0f}）  `{r['folder']}`")
            for p in miss:
                lines.append(f"- {p['name']}（{p['weight']}）得 {p['got']:.2f} — {p['note'][:300]}")
            if r["crash"]:
                lines.append(f"- 运行崩了：`{r['crash'].splitlines()[-1]}`")
            lines.append(f"- 状态 {r['statuses']}；结尾回答：{r['final_tail'][-300:]!r}")
            lines.append("")
    p = out_dir / "summary.md"
    p.write_text("\n".join(lines), encoding="utf-8")
    return p


async def main_async(args) -> None:
    cfg = ConfigStore(Path(args.data).expanduser()).load()
    if args.thinking:
        import dataclasses
        cfg = dataclasses.replace(cfg, thinking=args.thinking)
    args.model_desc = f"{cfg.model}（思考 {cfg.thinking}）"
    keys = list(ALL) if args.tasks == "all" else TIERS.get(args.tasks) or [k.strip() for k in args.tasks.split(",")]
    out = ROOT / "eval" / "results" / ("bench-" + time.strftime("%Y%m%d-%H%M%S") + (f"-{args.label}" if args.label else ""))
    out.mkdir(parents=True)
    sem = asyncio.Semaphore(args.jobs)

    async def guarded(k, i):
        async with sem:
            return await run_one(ALL[k], cfg, out, i)

    recs = await asyncio.gather(*[guarded(k, i) for i in range(args.repeat) for k in keys])
    p = write_summary(out, list(recs), args)
    print("\n" + p.read_text(encoding="utf-8").split("## 丢分项")[0])
    print("详细：", p)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tasks", default="all")
    ap.add_argument("--repeat", type=int, default=1)
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("--thinking", default="")
    ap.add_argument("--label", default="")
    ap.add_argument("--data", default=os.path.expanduser("~/Library/Application Support/vela-desktop/core"))
    asyncio.run(main_async(ap.parse_args()))


if __name__ == "__main__":
    main()
