"""PowerPoint：拖进一份 pptx，让它在原件上改，脚本自己验收（python-pptx 打开核对）。

    core/.venv/bin/python eval/pptx_tasks.py <含 config.json 的数据目录> [题号,题号|all] [次数]

确认卡一律自动点「可以」，记下卡片标题和正文（看说得是不是人话）。
"""
import asyncio
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "core"))
from pptx import Presentation  # noqa: E402
from pptx.chart.data import CategoryChartData  # noqa: E402
from pptx.enum.chart import XL_CHART_TYPE  # noqa: E402
from pptx.util import Inches, Pt  # noqa: E402

from vela_core import agent  # noqa: E402
from vela_core.config import ConfigStore  # noqa: E402
from vela_core.llm import LLM  # noqa: E402
from vela_core.store import Store  # noqa: E402

TURN_TIMEOUT = 240
cfg = ConfigStore(Path(sys.argv[1])).load()


def deck(path: Path) -> None:
    prs = Presentation()
    s = prs.slides.add_slide(prs.slide_layouts[0])
    s.shapes.title.text = "2025 年度工作总结"
    s.placeholders[1].text = "综合办公室 · 2025 年 12 月"
    s = prs.slides.add_slide(prs.slide_layouts[1])
    s.shapes.title.text = "主要工作"
    tf = s.placeholders[1].text_frame
    tf.text = "完成 2025 年度预算编制"
    for t in ("组织安全生产检查 4 次", "各科室办结公文 326 件"):
        tf.add_paragraph().text = t
    s = prs.slides.add_slide(prs.slide_layouts[5])
    s.shapes.title.text = "各科室完成情况"
    tb = s.shapes.add_table(4, 2, Inches(1), Inches(1.8), Inches(5), Inches(2)).table
    for r, (a, b) in enumerate([("科室", "完成数"), ("办公室", "12"), ("财务科", "9"), ("统计科", "15")]):
        tb.cell(r, 0).text, tb.cell(r, 1).text = a, b
    s = prs.slides.add_slide(prs.slide_layouts[5])
    s.shapes.title.text = "季度趋势"
    cd = CategoryChartData()
    cd.categories = ["一季度", "二季度", "三季度", "四季度"]
    cd.add_series("办结数", (70, 80, 85, 91))
    s.shapes.add_chart(XL_CHART_TYPE.COLUMN_CLUSTERED, Inches(1), Inches(1.6), Inches(7), Inches(4.5), cd)
    s = prs.slides.add_slide(prs.slide_layouts[5])
    s.shapes.title.text = "谢谢"
    for sl in prs.slides:
        for sh in sl.shapes:
            if sh.has_text_frame:
                for p in sh.text_frame.paragraphs:
                    for r in p.runs:
                        r.font.size = r.font.size or Pt(24)
    prs.save(path)


def texts(prs) -> str:
    out = []
    for sl in prs.slides:
        for sh in sl.shapes:
            if sh.has_text_frame:
                out.append(sh.text_frame.text)
            if sh.has_table:
                out += [c.text for row in sh.table.rows for c in row.cells]
    return "\n".join(out)


def table(prs):
    for sl in prs.slides:
        for sh in sl.shapes:
            if sh.has_table:
                return {sh.table.cell(r, 0).text: sh.table.cell(r, 1).text for r in range(len(sh.table.rows))}
    return {}


def chart_values(prs):
    for sl in prs.slides:
        for sh in sl.shapes:
            if sh.has_chart:
                return list(sh.chart.plots[0].series[0].values)
    return []


def notes(prs):
    return [sl.notes_slide.notes_text_frame.text if sl.has_notes_slide else "" for sl in prs.slides]


TASKS = {
    "P1": ("把这份 PPT 里的 2025 都改成 2026，表里财务科的完成数改成 11。",
           lambda p: ("2025" not in texts(p) and "2026 年度工作总结" in texts(p) and table(p).get("财务科") == "11",
                      f"财务科={table(p).get('财务科')}")),
    "P2": ("删掉最后那页「谢谢」，再给每一页的备注写上「内部资料，注意保密」。",
           lambda p: (len(p.slides) == 4 and all("内部资料" in n for n in notes(p)), f"{len(p.slides)} 页，备注 {notes(p)}")),
    "P3": ("季度趋势那张图的数据改一下：四个季度分别是 72、81、88、95。",
           lambda p: ([round(v) for v in chart_values(p)] == [72, 81, 88, 95], f"图表 {chart_values(p)}")),
    "P4": ("在「主要工作」那页最后加一条：完成办公楼节能改造。",
           lambda p: ("完成办公楼节能改造" in p.slides[1].placeholders[1].text_frame.text
                      and "各科室办结公文 326 件" in p.slides[1].placeholders[1].text_frame.text,
                      p.slides[1].placeholders[1].text_frame.text.replace("\n", " / "))),
}


async def one(key: str):
    text, check = TASKS[key]
    d = Path(tempfile.mkdtemp())
    w = d / "work"
    w.mkdir()
    f = w / "年度总结.pptx"
    deck(f)
    st = Store(d / "db.sqlite")
    s = st.create_session()
    st.update_session(s["id"], scope={"folders": [], "files": [str(f)]})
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
    try:
        await asyncio.wait_for(agent.run_turn(llm=llm, store=st, session_id=s["id"], turn_id=t["id"], user_text=text,
                                              ctl=ctl, data_dir=d, vision=True), TURN_TIMEOUT)
    except asyncio.TimeoutError:
        return key, False, "超时", cards, steps, 0
    finally:
        await llm.close()
    ok, detail = check(Presentation(str(f)))
    return key, ok, detail, cards, steps, round(time.time() - t0, 1)


async def main():
    keys = sys.argv[2].split(",") if len(sys.argv) > 2 and sys.argv[2] != "all" else list(TASKS)
    n = int(sys.argv[3]) if len(sys.argv) > 3 else 1
    res = await asyncio.gather(*[one(k) for k in keys for _ in range(n)])
    passed = 0
    for key, ok, detail, cards, steps, secs in res:
        passed += ok
        print(f"{'通过' if ok else '失败'} {key} {secs}s {len(steps)} 步 | {detail}")
        print("    步骤：" + " → ".join(steps))
        for c in cards:
            print("    卡片：" + c)
    print(f"== {passed}/{len(res)}")


asyncio.run(main())
