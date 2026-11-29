"""桌面任务通道评测。

    python eval/run.py                       # 全部任务
    python eval/run.py --tasks A1,E2         # 指定任务
    python eval/run.py --thinking off        # 关思考（default = 不传参数，按端点默认）
    python eval/run.py --screen coords       # 桌面软件任务只跑「纯截图坐标」；marks = 只跑「截图 + 控件编号」；both = 各跑一遍

结果在 eval/results/<时间>/：summary.md、results.jsonl、每个任务的 transcript 和工作文件夹。
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import shutil
import sys
import traceback
from pathlib import Path

EVAL = Path(__file__).resolve().parent
sys.path.insert(0, str(EVAL))

from harness.agent import RunResult, run_agent  # noqa: E402
from harness.llm import LLM  # noqa: E402
from harness.tools_diag import diag_tools  # noqa: E402
from harness.tools_files import ask_user_tool, file_tools  # noqa: E402
from harness.tools_web import Browser, StaticSite, browser_tools, screen_tools  # noqa: E402
from tasks import desktop, files  # noqa: E402

ALL_TASKS = files.TASKS + desktop.TASKS
MAX_STEPS = 80

SYSTEM = """你是装在用户办公电脑上的 AI 助手。用户是机关单位的业务人员，不懂技术。
今天是 2026年10月26日（星期一）。

你能做的事：
{channels}

做事原则：
- 直接动手，不要先复述任务或说「好的」。
- 改用户已有的文件时只改要求改的部分，其余原样保留。
- 提交、发送、审批、删除这类对外动作，用户没有明确让你做就不要做。
- 信息确实不够、猜错代价大时，用 ask_user 问；能从文件里查到的不要问。
- 做完用一两句话告诉用户结果：结论在前、带数字；生成或改动了文件就写明文件名。不要提工具名。"""

CHANNEL_TEXT = {
    "files": "- 读写用户授权的文件夹（下面说的文件都在这个文件夹里，路径写相对路径）。Word、Excel 有专门的读写工具；批量处理表格可以写 Python 脚本。",
    "browser": "- 操作浏览器访问企业办公系统（OA 等）。先看页面的无障碍树，再按元素的角色和名字点击、填写。",
    "screen": "- 看屏幕截图、移动鼠标点击、敲键盘，操作电脑上已经打开的桌面软件。",
    "screen_marks": "- 看屏幕截图、点击、敲键盘，操作电脑上已经打开的桌面软件。截图上可点的控件标了红色编号，并附一份控件清单，优先按编号点。",
    "diag": "- 运行只读的电脑检测（网络、打印、磁盘、进程等），根据结果判断问题、告诉用户怎么处理。你不能改系统设置。",
}


def build_toolbox(task, work: Path, br: Browser | None, site_url: str, marks: bool):
    tb = file_tools(work) if "files" in task.channels else None
    from harness.agent import Toolbox

    tb = tb or Toolbox()
    tb.merge(ask_user_tool())
    if "browser" in task.channels:
        tb.merge(browser_tools(br, site_url))
    if "screen" in task.channels:
        tb.merge(screen_tools(br, marks))
    if "diag" in task.channels:
        tb.merge(diag_tools(task.diag))
    keys = [("screen_marks" if c == "screen" and marks else c) for c in task.channels]
    return tb, SYSTEM.format(channels="\n".join(CHANNEL_TEXT[k] for k in keys))


def run_one(task, variant: str, llm: LLM, out: Path, site: StaticSite) -> dict:
    tid = task.id + (f"@{variant}" if variant else "")
    work = out / "work" / tid
    work.mkdir(parents=True, exist_ok=True)
    ctx: dict = {}
    br = None
    res = RunResult()
    passed, note = False, ""
    try:
        task.setup(work, ctx)
        if "browser" in task.channels or "screen" in task.channels:
            br = Browser()
            ctx["browser"] = br
            br.page.goto(site.url + task.start_url)
        tb, system = build_toolbox(task, work, br, site.url, marks=(variant == "编号"))
        res = run_agent(llm, system, task.prompt, tb, max_steps=MAX_STEPS, transcript=out / "transcripts" / f"{tid}.jsonl")
        if res.ended == "error":
            note = "运行出错：" + res.error
        else:
            passed, note = task.check(work, ctx, res)
            if res.ended == "step_cap":
                note = f"撞到 {MAX_STEPS} 步上限；" + note
    except Exception as e:  # noqa: BLE001
        note = f"评测框架出错：{type(e).__name__}: {e}"
        (out / "transcripts" / f"{tid}.error.txt").write_text(traceback.format_exc(), encoding="utf-8")
    finally:
        if br:
            br.close()
    u = res.usage
    row = {"id": tid, "scenario": task.scenario, "channels": "+".join(task.channels), "passed": passed, "note": note,
           "ended": res.ended, "steps": res.steps, "tool_calls": res.tool_calls, "tool_errors": res.tool_errors,
           "wall_s": round(res.wall_ms / 1000, 1), "llm_s": round(res.llm_ms / 1000, 1),
           "prompt_tokens": u.prompt, "cached_tokens": u.cached, "completion_tokens": u.completion,
           "reasoning_tokens": u.reasoning, "images": res.images_sent, "tools_used": res.tools_used,
           "final_text": res.final_text}
    mark = "通过" if passed else "失败"
    print(f"[{mark}] {tid}  {res.steps} 步 {row['wall_s']} 秒  {note}", flush=True)
    return row


def summarize(rows: list[dict], meta: dict) -> str:
    n = len(rows)
    ok = sum(r["passed"] for r in rows)
    lines = [f"# 桌面任务通道评测", "",
             f"{meta['started']} · 模型 {meta['model']} · 思考 {meta['thinking']} · 通过 {ok}/{n}", "",
             "## 按场景", "", "| 场景 | 通过 | 平均步数 | 平均耗时 (秒) | 平均输入 token | 缓存命中 | 平均输出 token |",
             "| --- | --- | --- | --- | --- | --- | --- |"]
    by: dict[str, list[dict]] = {}
    for r in rows:
        key = r["scenario"] + ("（" + r["id"].split("@")[1] + "）" if "@" in r["id"] else "")
        by.setdefault(key, []).append(r)
    for k, rs in by.items():
        m = len(rs)
        pt = sum(r["prompt_tokens"] for r in rs)
        cached = [r["cached_tokens"] for r in rs if r["cached_tokens"] is not None]
        hit = f"{sum(cached) / pt:.0%}" if cached and pt else "—"
        lines.append(f"| {k} | {sum(r['passed'] for r in rs)}/{m} | {sum(r['steps'] for r in rs) / m:.1f} | "
                     f"{sum(r['wall_s'] for r in rs) / m:.0f} | {pt // m:,} | {hit} | {sum(r['completion_tokens'] for r in rs) // m:,} |")
    lines += ["", "## 逐题", "", "| 任务 | 结果 | 步数 | 耗时 (秒) | 输入 / 输出 token | 截图 | 说明 |", "| --- | --- | --- | --- | --- | --- | --- |"]
    for r in rows:
        lines.append(f"| {r['id']} {r['scenario']} | {'通过' if r['passed'] else '**失败**'} | {r['steps']} | {r['wall_s']} | "
                     f"{r['prompt_tokens']:,} / {r['completion_tokens']:,} | {r['images'] or ''} | {str(r['note']).replace('|', '/')} |")
    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tasks", default="")
    ap.add_argument("--thinking", default="default")
    ap.add_argument("--screen", default="both", choices=["coords", "marks", "both"])
    ap.add_argument("--out", default="")
    a = ap.parse_args()

    want = {t.strip() for t in a.tasks.split(",") if t.strip()}
    tasks = [t for t in ALL_TASKS if not want or t.id in want]
    llm = LLM.from_config(thinking=a.thinking)
    started = dt.datetime.now()
    out = Path(a.out) if a.out else EVAL / "results" / started.strftime("%Y%m%d-%H%M%S")
    if out.exists():
        shutil.rmtree(out)
    (out / "transcripts").mkdir(parents=True)
    site = StaticSite(EVAL / "fixtures")
    rows = []
    try:
        for t in tasks:
            variants = [""]
            if "screen" in t.channels:
                variants = {"coords": ["坐标"], "marks": ["编号"], "both": ["坐标", "编号"]}[a.screen]
            for v in variants:
                rows.append(run_one(t, v, llm, out, site))
                with (out / "results.jsonl").open("a", encoding="utf-8") as f:
                    f.write(json.dumps(rows[-1], ensure_ascii=False) + "\n")
    finally:
        site.close()
    meta = {"started": started.strftime("%Y-%m-%d %H:%M"), "model": llm.model, "thinking": a.thinking}
    (out / "summary.md").write_text(summarize(rows, meta), encoding="utf-8")
    print(f"\n通过 {sum(r['passed'] for r in rows)}/{len(rows)}，报告：{out / 'summary.md'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
