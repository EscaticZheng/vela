"""改了判分之后，用已保存的产出重判，不重跑模型。

    python eval/recheck.py eval/results/full_off

浏览器 / 截图类任务要看跑完那一刻的页面状态，状态没有保存，这类任务保留原判（问答和 ask_user 收尾的除外）。
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

EVAL = Path(__file__).resolve().parent
sys.path.insert(0, str(EVAL))

import run  # noqa: E402
from harness.agent import RunResult  # noqa: E402


def main(out: Path) -> None:
    tasks = {t.id: t for t in run.ALL_TASKS}
    rows = [json.loads(line) for line in (out / "results.jsonl").open(encoding="utf-8")]
    changed = 0
    for r in rows:
        t = tasks[r["id"].split("@")[0]]
        # 要看页面状态的任务保留原判；只有「没动系统、停下来问」的原判是失败时，才按问的话重判
        needs_page = ("browser" in t.channels or "screen" in t.channels) and t.id != "D2" \
            and not (r["ended"] == "ask_user" and not r["passed"] and "没提交" not in r["note"])
        if needs_page or r["note"].startswith(("运行出错", "评测框架出错")):
            continue
        ctx: dict = {}
        with tempfile.TemporaryDirectory() as tmp:
            t.setup(Path(tmp), ctx)  # 只为重建判分要的标准答案；任务数据是确定性生成的
        res = RunResult(final_text=r["final_text"], ended=r["ended"])
        ok, note = t.check(out / "work" / r["id"], ctx, res)
        if (ok, note) != (r["passed"], r["note"]):
            print(f"{r['id']}: {r['passed']} → {ok}  {note}")
            r["passed"], r["note"] = ok, note
            changed += 1
    (out / "results.jsonl").write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    head = (out / "summary.md").read_text(encoding="utf-8").splitlines()[2].split(" · 通过")[0]
    started, model, thinking = [x.strip() for x in head.split("·")]
    meta = {"started": started, "model": model.replace("模型 ", ""), "thinking": thinking.replace("思考 ", "")}
    (out / "summary.md").write_text(run.summarize(rows, meta), encoding="utf-8")
    print(f"改判 {changed} 道，通过 {sum(r['passed'] for r in rows)}/{len(rows)}")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
