"""聊天模式提问率：每条请求跑 N 次，数「问了 / 没问就动手改 / 直接答」。

    core/.venv/bin/python eval/ask_rate.py <含 config.json 的数据目录> [次数]

2026-10-26 基线（基线模型，每条 3 次）：应直接写的 8 条问了 19/24 次；改提示词后 1/24。
确认卡自动点「先不要」并记成「没问就动手改」——没人点的话这一轮会一直等下去。"""
import asyncio, sys, tempfile
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "core"))
from vela_core import agent
from vela_core.config import ConfigStore
from vela_core.llm import LLM
from vela_core.store import Store

DIRECT = [
    "帮我写一个周五下午三点在三楼会议室开安全生产工作会议的通知。",
    "写一个下周一上午九点开全体人员大会的通知，地点五楼大会议室。",
    "帮我写一段年终总结的开头。",
    "给财务科写个催交报销材料的提醒，口气客气点。",
    "写一份关于加强办公室用电安全的倡议书。",
    "帮我把这句话改得正式一点：明天大家早点来开会别迟到",
    "帮我写个请假条，下周三请一天事假。",
    "帮我拟一个本季度工作计划的提纲。",
]
NO_FILE = ["把这个表改一下。", "把附件里的数字核对一遍。"]
# 给了文件、但要改成什么完全没说：做错要返工用户的文件，应该问
WITH_FILE = [("把这份表里的预算金额调整一下。", "预算.xlsx"), ("把这个文件夹里的文件整理一下。", "")]
N = int(sys.argv[2]) if len(sys.argv) > 2 else 3
TURN_TIMEOUT = 180
cfg = ConfigStore(Path(sys.argv[1])).load()


# 一页的最小 PDF，正文「采购合同」
_PDF = (b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
        b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 300 200]/Contents 4 0 R/Resources<</Font<</F1 5 0 R>>>>>>endobj\n"
        b"4 0 obj<</Length 44>>stream\nBT /F1 18 Tf 40 100 Td (Purchase contract) Tj ET\nendstream endobj\n"
        b"5 0 obj<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>endobj\ntrailer<</Root 1 0 R>>\n%%EOF")


def fixture(d: Path, fname: str) -> dict:
    from openpyxl import Workbook
    w = d / "work"
    w.mkdir()
    wb = Workbook()
    ws = wb.active
    ws.append(["科室", "项目", "预算金额（万元）"])
    for r in [("办公室", "办公用品", 12), ("财务科", "审计服务", 30), ("统计科", "调查经费", 45)]:
        ws.append(r)
    wb.save(w / "预算.xlsx")
    # 一个典型的「乱」文件夹：真文件（读得出来），有重复、有副本、有空文件
    import shutil
    from docx import Document
    for name, paras in [("2025年度工作总结-终稿.docx", ["2025年度工作总结", "一、主要工作完成情况……"]),
                        ("关于召开安全生产会议的通知.docx", ["关于召开安全生产会议的通知", "各科室：定于周五下午三点……"]),
                        ("请示-购置办公设备.docx", ["关于购置办公设备的请示", "局领导：……"])]:
        doc = Document()
        for t in paras:
            doc.add_paragraph(t)
        doc.save(w / name)
    shutil.copy(w / "2025年度工作总结-终稿.docx", w / "2025年度工作总结-终稿(1).docx")
    shutil.copy(w / "预算.xlsx", w / "预算 - 副本.xlsx")
    (w / "新建文本文档.txt").write_bytes(b"")
    (w / "扫描件001.pdf").write_bytes(_PDF)
    return {"folders": [], "files": [str(w / fname)]} if fname else {"folders": [str(w)], "files": []}


async def one(text, fname=None):
    d = Path(tempfile.mkdtemp())
    st = Store(d / "db.sqlite")
    s = st.create_session()
    if fname is not None:
        st.update_session(s["id"], scope=fixture(d, fname))
    t = st.create_turn(s["id"], text, "")
    wrote = []
    ctl = None

    def emit(ev):
        if ev["type"] == "confirm":
            wrote.append(ev["title"] + ("：" + "；".join(ev["items"]) if ev.get("items") else ""))
            asyncio.get_running_loop().call_soon(ctl.resolve_confirm, ev["id"], False, False)

    ctl = agent.TurnControl(emit=emit)
    llm = LLM(cfg)
    try:
        await asyncio.wait_for(agent.run_turn(llm=llm, store=st, session_id=s["id"], turn_id=t["id"], user_text=text,
                                              ctl=ctl, data_dir=d, vision=True), TURN_TIMEOUT)
    except asyncio.TimeoutError:
        return "超时", ""
    finally:
        await llm.close()
    tt = st.get_turn(t["id"])
    if wrote:
        return "动手改", wrote[0]
    if tt["status"] == "ask":
        return "问了", (tt["display"].get("question") or {}).get("question", "")
    return "直接答", tt["display"].get("text", "").replace("\n", " ")


async def group(name, items):
    agg = {}
    for text, fname in items:
        res = await asyncio.gather(*[one(text, fname) for _ in range(N)])
        kinds = [k for k, _ in res]
        for k in kinds:
            agg[k] = agg.get(k, 0) + 1
        ex = next((x for k, x in res if k != "直接答"), res[0][1])
        print(f"[{name}] {'、'.join(f'{k}{kinds.count(k)}' for k in dict.fromkeys(kinds))} | {text[:22]} | {ex[:70]}", flush=True)
        for k, x in res:
            if k == "动手改" and "：" in x:  # 确认卡带清单：逐个打出来看清单写得像不像话
                print(f"    卡片：{x[:300]}", flush=True)
    print(f"== {name}：{agg}\n", flush=True)


async def main():
    if len(sys.argv) > 3 and sys.argv[3] == "organize":  # 只跑「整理文件夹」那一条
        return await group("整理", [WITH_FILE[1]])
    await group("应直接写", [(t, None) for t in DIRECT])
    await group("没给文件", [(t, None) for t in NO_FILE])
    await group("给了文件、该问", WITH_FILE)

asyncio.run(main())
