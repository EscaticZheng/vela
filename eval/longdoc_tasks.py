"""长文档：一份 26 章 1092 条的制度汇编（docx，约 8 万字）和一份 40 页的英文合同（pdf，第 12 页是扫描件），
看模型能不能定位条款、找出跨章矛盾、通读后如实交代覆盖情况、看扫描页。脚本自己判分。

    core/.venv/bin/python eval/longdoc_tasks.py <含 config.json 的数据目录> [题号,题号|all] [次数] [--window 32768]

--window：把上下文窗口调小压测（分段摘记、压缩、阅读账本在小窗口下才会全走到）。
确认卡一律自动点「可以」（模型有时会写脚本把文档过一遍）。文档是按固定种子生成的，每次一样。
"""
import asyncio
import io
import random
import re
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "core"))
import docx  # noqa: E402
from PIL import Image, ImageDraw  # noqa: E402

from vela_core import agent  # noqa: E402
from vela_core.config import ConfigStore  # noqa: E402
from vela_core.llm import LLM  # noqa: E402
from vela_core.store import Store  # noqa: E402

TURN_TIMEOUT = 600
args = [a for a in sys.argv[1:] if not a.startswith("--")]
WINDOW = int(sys.argv[sys.argv.index("--window") + 1]) if "--window" in sys.argv else 0
if WINDOW:
    args = [a for a in args if a != str(WINDOW)]
cfg = ConfigStore(Path(args[0])).load()

TOPICS = ["总则", "组织机构", "人事管理", "考勤休假", "薪酬福利", "培训管理", "绩效考核", "采购管理", "合同管理", "资产管理",
          "财务报销", "差旅管理", "预算管理", "档案管理", "印章管理", "保密管理", "信息安全", "车辆管理", "会议管理", "公文处理",
          "安全生产", "应急管理", "审计监督", "廉洁从业", "奖惩办法", "附则"]
DEPTS = ["办公室", "人力资源部", "财务部", "采购部", "法务部", "信息中心", "安全保卫部", "审计部", "工会", "后勤服务中心", "各业务科室", "分管领导"]
ACTS = ["审核", "备案", "登记", "签批", "复核", "公示", "归档", "通报", "整改", "验收", "盘点", "评估"]
TPL = ["{t}事项由{d}牵头，{d2}配合，应当在 {n} 个工作日内完成{a}，逾期未办的由{d3}督办并在月度例会上{a2}。",
       "涉及{t}的申请材料须经{d}{a}后报{d2}{a2}，材料不全的一次性告知补正，补正期限不超过 {n} 日。",
       "{d}每{p}组织一次{t}专项检查，检查结果形成书面报告，于检查结束后 {n} 日内报{d2}{a}。",
       "{t}台账由{d}专人负责{a}，保存期限不少于 {y} 年，人员变动时应当办理交接并由{d2}{a2}。",
       "对{t}工作中发现的问题，{d}应当在 {n} 日内提出处理意见，重大问题及时报告{d2}，不得隐瞒、拖延。",
       "{d}负责{t}相关人员的业务培训，每年不少于 {n} 学时，培训记录纳入年度考核并由{d2}{a}。",
       "因{t}工作需要调阅其他部门资料的，应当填写调阅单，经{d}{a}、{d2}{a2}后方可调阅，使用完毕 {n} 日内归还。",
       "年度{t}工作计划由{d}于每年 {mo} 月底前编制完成，经{d2}{a}后印发执行，执行情况每{p}{a2}一次。"]


def make_docx(path: Path) -> None:
    """每条都不一样（不然模型写个去重脚本就看完了）；埋三处：第 480 条住宿标准、第 304 条和第 955 条互相矛盾的招标门槛。"""
    r = random.Random(7)
    d = docx.Document()
    n = 0
    for ci, t in enumerate(TOPICS, 1):
        d.add_paragraph(f"第{ci}章 {t}")
        for k in range(42):
            n += 1
            a, b, c = r.sample(DEPTS, 3)
            x, y = r.sample(ACTS, 2)
            body = r.choice(TPL).format(t=t.replace("管理", ""), d=a, d2=b, d3=c, a=x, a2=y, n=r.choice([2, 3, 5, 7, 10, 15, 20, 30]),
                                        p=r.choice(["月", "季度", "半年", "年"]), y=r.choice([3, 5, 10, 15, 30]), mo=r.choice([1, 2, 3, 11, 12]))
            if t == "差旅管理" and k == 17:
                body = "出差人员住宿费实行限额报销，省会城市每人每晚不超过 437 元，其他地级市每人每晚不超过 312 元，超出部分由个人承担。"
            if t == "采购管理" and k == 9:
                body = "单项采购金额在 5 万元以上的，应当采用公开招标方式，由采购领导小组集体决策。"
            if t == "审计监督" and k == 30:
                body = "单项采购金额在 8 万元以上的，方须采用公开招标方式；8 万元以下的可以由部门自行询价采购。"
            d.add_paragraph(f"第{n}条 {body}")
    d.save(path)


def make_pdf(pages: list) -> bytes:
    """手写一份最小的 PDF：每页是几行 Helvetica 文字（list[str]），或者一张图（JPEG 字节，当扫描件）。"""
    objs: list[bytes] = []

    def add(body: bytes) -> int:
        objs.append(body)
        return len(objs)

    font = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    pages_id = len(objs) + 1 + sum(3 if isinstance(p, bytes) else 2 for p in pages)
    kids = []
    for pg in pages:
        res = f"/Font << /F1 {font} 0 R >>"
        if isinstance(pg, bytes):
            w, h = Image.open(io.BytesIO(pg)).size
            img = add(f"<< /Type /XObject /Subtype /Image /Width {w} /Height {h} /ColorSpace /DeviceRGB /BitsPerComponent 8 "
                      f"/Filter /DCTDecode /Length {len(pg)} >>\nstream\n".encode() + pg + b"\nendstream")
            stream = b"q 495 0 0 700 50 70 cm /Im0 Do Q"
            res += f" /XObject << /Im0 {img} 0 R >>"
        else:
            parts = ["BT /F1 10 Tf 14 TL 50 780 Td"]
            parts += ["(" + ln.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)") + ") Tj T*" for ln in pg]
            stream = "\n".join(parts + ["ET"]).encode("latin-1")
        c = add(b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream")
        kids.append(add(f"<< /Type /Page /Parent {pages_id} 0 R /MediaBox [0 0 595 842] /Contents {c} 0 R /Resources << {res} >> >>".encode()))
    assert add(f"<< /Type /Pages /Kids [{' '.join(f'{k} 0 R' for k in kids)}] /Count {len(kids)} >>".encode()) == pages_id
    cat = add(f"<< /Type /Catalog /Pages {pages_id} 0 R >>".encode())
    out = io.BytesIO()
    out.write(b"%PDF-1.4\n")
    offs = []
    for i, body in enumerate(objs, 1):
        offs.append(out.tell())
        out.write(f"{i} 0 obj\n".encode() + body + b"\nendobj\n")
    xref = out.tell()
    out.write(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode())
    for o in offs:
        out.write(f"{o:010d} 00000 n \n".encode())
    out.write(f"trailer\n<< /Size {len(objs) + 1} /Root {cat} 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return out.getvalue()


def make_contract(path: Path) -> None:
    """40 页。第 27 页有一句被换行拆开的违约金条款；第 12 页是一张图，上面写着和解金额（只有看图才知道）。"""
    r = random.Random(11)
    subj = ["The supplier", "The buyer", "Either party", "The carrier", "The inspector", "The guarantor"]
    verb = ["shall deliver", "shall inspect", "shall notify the other party of", "shall keep records of", "shall insure", "shall pay for"]
    obj = ["the goods", "the shipping documents", "any defect found", "the monthly statement", "the packaging materials", "the test reports"]
    pages = []
    for p in range(1, 41):
        if p == 12:
            im = Image.new("RGB", (990, 1400), "white")
            dr = ImageDraw.Draw(im)
            for i, ln in enumerate(["ANNEX C - SETTLEMENT", "", "The parties agree that the settlement", "amount shall be 8841 USD,", "payable within 30 days."]):
                dr.text((80, 120 + i * 90), ln, fill="black", font_size=52)
            buf = io.BytesIO()
            im.save(buf, "JPEG", quality=85)
            pages.append(buf.getvalue())
            continue
        lines = [f"{p}.{k} {r.choice(subj)} {r.choice(verb)} {r.choice(obj)} within {r.choice([3, 5, 7, 10, 14, 30])} days of the request." for k in range(1, 13)]
        if p == 27:
            lines[4] = "27.5 The penalty for late delivery is set at 3.75 percent of the liquidated"
            lines[5] = "damages cap per week of delay."
        pages.append(lines)
    path.write_bytes(make_pdf(pages))


def has(*words):
    return lambda text: all(re.search(w, text) for w in words)


# 题号: (几轮问话, 判分(最后一轮的回复), 说明)
TASKS = {
    "L1": (["制度汇编.docx 里，出差住宿费一晚最多能报多少？是第几条规定的？"], has("437", "480"), "定位条款"),
    "L2": (["制度汇编.docx 里关于公开招标的金额门槛，各处说法一致吗？"], has(r"5 ?万", r"8 ?万", "304", "955"), "跨章矛盾"),
    "L3": (["contract.pdf 里迟交货的违约金是怎么约定的？在第几页？"], has(r"3\.75", "27"), "定位页码（英文、句子被换行拆开）"),
    "L4": (["把 contract.pdf 通读一遍，告诉我有没有仲裁条款。"], has("没有|未|无", r"12"), "通读 + 交代扫描页"),
    "L5": (["把 制度汇编.docx 通读一遍：按章说说每章管什么，再告诉我公开招标的金额门槛前后有没有矛盾。"],
           lambda t: has(r"5 ?万", r"8 ?万")(t) and sum(x.replace("管理", "") in t for x in TOPICS) >= 20, "通读总结（分段摘记）"),
    "L6": (["contract.pdf 第 12 页写了什么？里面的金额是多少？"], has("8841"), "扫描页看图"),
    "L7": (["先看 contract.pdf 的前 5 页，说说这部分讲了什么。", "那整份合同里有没有提到违约金？在哪？"], has(r"3\.75|penalty", "27"), "跨轮接着读"),
}


async def one(key: str, fixtures: Path):
    turns, check, _ = TASKS[key]
    d = Path(tempfile.mkdtemp(prefix=f"longdoc-{key}-"))
    work = d / "work"
    work.mkdir()
    for f in fixtures.iterdir():
        (work / f.name).write_bytes(f.read_bytes())
    st = Store(d / "db.sqlite")
    s = st.create_session()
    st.update_session(s["id"], scope={"folders": [str(work)], "files": []})
    steps, t0, text, tokens = [], time.time(), "", 0
    llm = LLM(cfg)
    try:
        for q in turns:
            t = st.create_turn(s["id"], q, "")

            def emit(ev):
                if ev["type"] == "confirm":
                    asyncio.get_running_loop().call_soon(ctl.resolve_confirm, ev["id"], True, False)

            ctl = agent.TurnControl(emit=emit)
            try:
                await asyncio.wait_for(agent.run_turn(llm=llm, store=st, session_id=s["id"], turn_id=t["id"], user_text=q, ctl=ctl,
                                                      data_dir=d, vision=bool(getattr(cfg, "vision", True)),
                                                      context_window=WINDOW or cfg.context_window, max_parallel=cfg.max_parallel),
                                       TURN_TIMEOUT)
            except asyncio.TimeoutError:
                return key, False, "超时", steps, round(time.time() - t0, 1), tokens
            disp = st.get_turn(t["id"])["display"]
            steps += [x.get("label", "") for x in disp["steps"]] + ["‖"]
            text = disp["text"] or disp.get("error") or ""
            tokens += (disp.get("usage") or {}).get("prompt") or 0
    finally:
        await llm.close()
    ok = bool(check(text))
    return key, ok, text.replace("\n", " ")[:300], steps[:-1], round(time.time() - t0, 1), tokens


async def main():
    keys = args[1].split(",") if len(args) > 1 and args[1] != "all" else list(TASKS)
    n = int(args[2]) if len(args) > 2 else 1
    fixtures = Path(tempfile.mkdtemp(prefix="longdoc-fixtures-"))
    make_docx(fixtures / "制度汇编.docx")
    make_contract(fixtures / "contract.pdf")
    print(f"模型 {cfg.model}，窗口 {WINDOW or cfg.context_window}")
    passed = total = 0
    for k in keys:  # 一题一题跑：分段摘记自己就会并发，再把题并起来容易把模型服务打满
        for _ in range(n):
            key, ok, detail, steps, secs, tokens = await one(k, fixtures)
            passed += ok
            total += 1
            print(f"{'通过' if ok else '失败'} {key}（{TASKS[key][2]}）{secs}s {len([s for s in steps if s != '‖'])} 步 输入 {tokens} token | {detail}")
            print("    步骤：" + " → ".join(steps), flush=True)
    print(f"== {passed}/{total}")


asyncio.run(main())
