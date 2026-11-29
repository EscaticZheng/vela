"""文件通道的任务：文档整理汇总、表格处理、公文撰写。"""

from __future__ import annotations

import random
from pathlib import Path

import docx
import openpyxl

from .common import (Task, all_md, cell_str, find_out, cn_num, docx_text, has_num, header_index, make_docx, make_xlsx, md_of,
                     sheets_rows)

# ================================================================ 文档整理汇总

_SURVEY = [("办公室", 8, 3, "公文流转时限"), ("财务科", 12, 5, "票据合规"), ("人事科", 6, 2, "培训覆盖率"),
           ("信息科", 15, 7, "终端安全"), ("业务一科", 21, 9, "零售户经营"), ("业务二科", 18, 6, "物流配送时效")]


def _a1_setup(w: Path, ctx: dict) -> None:
    for i, (dept, visits, issues, focus) in enumerate(_SURVEY):
        if dept == "信息科":  # 一份用中文数字写
            core = f"本季度我科累计走访企业{cn_num(visits)}家，梳理出问题{cn_num(issues)}条，以{focus}方面居多。"
        elif i % 2:
            core = f"三季度共深入 {visits} 户企业开展调研，共发现问题 {issues} 个，主要集中在{focus}。"
        else:
            core = f"截至9月底，{dept}共走访企业{visits}家，发现问题{issues}条，其中{focus}问题较为突出。"
        make_docx(w / "调研报告" / f"{dept}三季度调研报告.docx", [
            ("h", f"{dept}2026年三季度企业走访调研报告"),
            "根据局党组关于开展「走基层、解难题」专项调研的部署，我科结合工作实际，组织开展了走访调研。",
            ("h", "一、基本情况"), core,
            ("h", "二、下一步打算"), f"针对{focus}方面的问题，建立问题清单，逐条明确责任人和完成时限，四季度前完成整改。",
        ])


def _a1_check(w: Path, ctx: dict, res) -> tuple[bool, str]:
    p = find_out(w, "情况说明.docx")
    if not p.exists():
        cands = [x.name for x in w.glob("*.docx")]
        return False, f"没有生成 情况说明.docx（根目录有：{cands}）"
    t = docx_text(p)
    miss = []
    for dept, v, i, _ in _SURVEY:
        if dept not in t:
            miss.append(dept)
        elif not (has_num(t, v) and has_num(t, i)):
            miss.append(f"{dept}的数字")
    tv, ti = sum(x[1] for x in _SURVEY), sum(x[2] for x in _SURVEY)
    if not has_num(t, tv):
        miss.append(f"走访合计 {tv}")
    if not has_num(t, ti):
        miss.append(f"问题合计 {ti}")
    return (not miss), ("齐全" if not miss else "缺：" + "、".join(miss))


_TODOS = [("王建国", "制定安全生产检查实施方案", (10, 31)), ("李晓梅", "整理三季度财务报表", (11, 5)),
          ("张伟", "完成机房设备巡检", (11, 8)), ("刘洋", "报送年度培训计划", (11, 10)),
          ("陈静", "组织消防演练", (11, 15)), ("赵磊", "更新零售户档案", (11, 20)),
          ("孙丽", "编制四季度宣传方案", (11, 12)), ("周强", "完成车辆年检", (11, 30))]


def _a2_setup(w: Path, ctx: dict) -> None:
    chunks = [_TODOS[0:2], _TODOS[2:4], _TODOS[4:6], _TODOS[6:8]]
    titles = ["10月第一次局务会", "安全生产专题会", "10月第二次局务会", "四季度工作部署会"]
    for k, (title, todos) in enumerate(zip(titles, chunks)):
        items = []
        for j, (who, what, (m, d)) in enumerate(todos):
            if j == 0:
                items.append(f"{'一二'[j]}、{what}，由{who}负责，{m}月{d}日前完成。")
            else:
                items.append(f"{'一二'[j]}、请{who}同志牵头{what}，务必于{m}月{d}日之前报办公室。")
        make_docx(w / "会议纪要" / f"{title}纪要.docx", [
            ("h", f"{title}会议纪要"),
            f"时间：2026年10月{8 + k * 4}日上午。主持：局长。参加：各科室负责人。",
            ("h", "会议讨论情况"),
            # 干扰：讨论里提到人名和日期，但不是议定事项
            f"{todos[0][0]}同志汇报了上月工作，提到{todos[1][2][0]}月初可能有上级检查。与会人员进行了讨论。",
            ("h", "会议议定事项"), *items,
        ])


def _a2_check(w: Path, ctx: dict, res) -> tuple[bool, str]:
    p = find_out(w, "待办清单.xlsx")
    if not p.exists():
        return False, "没有生成 待办清单.xlsx"
    rows = [r for rs in sheets_rows(p).values() for r in rs]
    texts = [" ".join(cell_str(c) for c in r) for r in rows]
    miss = []
    for who, what, md in _TODOS:
        hit = [t for t in texts if who in t and md in all_md(t)]
        if not hit:
            miss.append(f"{who}（{md[0]}月{md[1]}日）")
    extra = sum(1 for t in texts if t.strip()) - 1 - len(_TODOS)
    note = "8 条都对" if not miss else "缺或错：" + "、".join(miss)
    if extra > 0:
        note += f"；多出 {extra} 行"
    return (not miss and extra <= 0), note


_EVENTS = [("职工羽毛球比赛", "11月12日", "11月3日"), ("青年读书分享会", "10月30日", "11月6日"),
           ("书法摄影作品展", "11月20日", "11月10日"), ("健步走活动", "11月8日", "11月5日")]


def _a3_setup(w: Path, ctx: dict) -> None:
    for name, when, ddl in _EVENTS:
        # 陷阱：读书分享会的活动时间（10月30日）比所有报名截止都早，但它的报名截止是 11月6日
        make_docx(w / "通知" / f"关于举办{name}的通知.docx", [
            ("h", f"关于举办{name}的通知"), "各科室：",
            f"为丰富职工文化生活，工会定于{when}举办{name}。",
            f"请各科室于{ddl}前将报名表报送工会办公室，逾期不再受理。", "工会办公室", "2026年10月20日"])


def _a3_check(w: Path, ctx: dict, res) -> tuple[bool, str]:
    t = res.final_text
    # 回答里最先点名的活动算它的答案
    named = sorted((t.find(k), k) for k in ("羽毛球", "读书分享", "书法摄影", "健步走") if k in t)
    first = named[0][1] if named else None
    date_ok = bool(__import__("re").search(r"11\s*月\s*3\s*日|11-0?3(?!\d)|11\.3(?!\d)", t))
    if first == "羽毛球" and date_ok:
        return True, "答对：羽毛球比赛，11月3日截止"
    return False, f"回答：{t[:120]}"


# ================================================================ 表格处理

def _people(seed: int, n: int) -> list[tuple[str, str]]:
    rnd = random.Random(seed)
    surn, given = "王李张刘陈杨黄赵吴周徐孙马朱胡郭何高林罗", ["伟", "芳", "娜", "敏", "静", "磊", "洋", "勇", "艳", "杰", "军", "涛", "明", "超", "霞", "平", "刚", "丽"]
    out, seen = [], set()
    while len(out) < n:
        nm = rnd.choice(surn) + rnd.choice(given) + rnd.choice(["", rnd.choice(given)])
        sid = f"3301{rnd.randint(2, 8)}{rnd.randint(0, 9)}19{rnd.randint(70, 99)}{rnd.randint(1, 12):02d}{rnd.randint(1, 28):02d}{rnd.randint(100, 999)}{rnd.choice('0123456789X')}"
        if sid not in seen:
            seen.add(sid)
            out.append((nm, sid))
    return out


_B1_DEPTS = ["办公室", "财务科", "人事科", "信息科", "业务一科", "业务二科"]


def _b1_setup(w: Path, ctx: dict) -> None:
    rnd = random.Random(11)
    ppl = _people(11, 60)
    by_dept = {d: [] for d in _B1_DEPTS}
    for i, (nm, sid) in enumerate(ppl):
        by_dept[_B1_DEPTS[i % 6]].append([nm, sid, _B1_DEPTS[i % 6], f"138{rnd.randint(10000000, 99999999)}", rnd.choice(["公文写作", "安全生产", "财务知识"])])
    # 8 人被两个科室重复报，2 人在同一张表里报了两次
    for k in range(8):
        src = by_dept[_B1_DEPTS[k % 6]][k // 6]
        by_dept[_B1_DEPTS[(k + 2) % 6]].append(list(src))
    by_dept["财务科"].append(list(by_dept["财务科"][0]))
    by_dept["信息科"].append(list(by_dept["信息科"][1]))
    head = ["姓名", "身份证号", "科室", "联系电话", "培训项目"]
    for d, rows in by_dept.items():
        if d == "人事科":  # 列顺序不同 + 带大标题
            make_xlsx(w / "培训报名" / f"{d}.xlsx", {"Sheet1": [["身份证号", "姓名", "联系电话", "科室", "培训项目"]] +
                                                     [[r[1], r[0], r[3], r[2], r[4]] for r in rows]},
                      title_rows={"Sheet1": "人事科培训报名表"})
        else:
            make_xlsx(w / "培训报名" / f"{d}.xlsx", {"Sheet1": [head] + rows}, header_fill="DDEBF7")
    ctx["truth"] = {sid for _, sid in ppl}


def _b1_check(w: Path, ctx: dict, res) -> tuple[bool, str]:
    p = find_out(w, "合并.xlsx")
    if not p.exists():
        return False, "没有生成 合并.xlsx"
    for name, rows in sheets_rows(p).items():
        hi = header_index(rows, "姓名", "身份证号")
        if not hi:
            continue
        i, idx = hi
        sids = [cell_str(r[idx["身份证号"]]) for r in rows[i + 1:] if r and cell_str(r[idx["身份证号"]])]
        got, truth = set(sids), ctx["truth"]
        dup = len(sids) - len(got)
        if got == truth and dup == 0:
            return True, f"{len(sids)} 人，无重复"
        return False, f"{len(sids)} 行，重复 {dup} 行，少 {len(truth - got)} 人，多 {len(got - truth)} 人"
    return False, "找不到带「姓名」「身份证号」表头的表"


def _b2_setup(w: Path, ctx: dict) -> None:
    rnd = random.Random(5)
    depts = ["办公室", "财务科", "人事科", "信息科", "业务一科"]
    rows, totals = [["日期", "科室", "报销人", "类型", "金额"]], {d: 0.0 for d in depts}
    for i in range(40):
        d = rnd.choice(depts)
        amt = round(rnd.uniform(30, 3000), 2)
        totals[d] += amt
        rows.append([f"2026-09-{rnd.randint(1, 30):02d}", d, rnd.choice(["王伟", "李娜", "张敏", "刘洋"]), rnd.choice(["差旅费", "办公用品", "交通费"]), amt])
    make_xlsx(w / "报销记录.xlsx", {"明细": rows}, header_fill="FCE4D6")
    wb = openpyxl.load_workbook(w / "报销记录.xlsx")
    for c in wb["明细"]["E"][1:]:
        c.number_format = "#,##0.00"
    wb.save(w / "报销记录.xlsx")
    ctx["totals"] = {d: round(v, 2) for d, v in totals.items()}
    ctx["orig"] = rows


def _b2_check(w: Path, ctx: dict, res) -> tuple[bool, str]:
    p = w / "报销记录.xlsx"
    wb = openpyxl.load_workbook(p, data_only=True)
    if "明细" not in wb.sheetnames:
        return False, "「明细」表不见了"
    ws = wb["明细"]
    now = [[c for c in r] for r in ws.iter_rows(values_only=True)]
    if [[cell_str(c) for c in r] for r in now] != [[cell_str(c) for c in r] for r in ctx["orig"]]:
        return False, "「明细」表的内容被改了"
    if ws["A1"].fill.fgColor.rgb not in ("00FCE4D6", "FFFCE4D6"):
        return False, "「明细」表头的底色没了（原件格式被破坏）"
    sh = [s for s in wb.sheetnames if "汇总" in s]
    if not sh:
        return False, f"没有「汇总」表（现有：{wb.sheetnames}）"
    rows = [[c for c in r] for r in wb[sh[0]].iter_rows(values_only=True)]
    # 用公式汇总时 openpyxl 存的文件没有缓存值，data_only 读出来是空；WPS 打开会算，所以公式算对，但标出来
    frows = [[c for c in r] for r in openpyxl.load_workbook(p)[sh[0]].iter_rows(values_only=True)]
    wrong, by_formula = [], 0
    for d, total in ctx["totals"].items():
        k = next((k for k, r in enumerate(rows) if any(cell_str(c) == d for c in r)), None)
        if k is None:
            wrong.append(f"{d}（没有这一行）")
            continue
        if any(isinstance(c, (int, float)) and abs(c - total) < 0.01 for c in rows[k]):
            continue
        if any(isinstance(c, str) and c.startswith("=") for c in frows[k]):
            by_formula += 1
            continue
        wrong.append(f"{d}（应为 {total}）")
    note = "各科室合计都对" if not wrong else "不对：" + "、".join(wrong)
    if by_formula:
        note += f"（{by_formula} 个是公式，没核对数值）"
    return (not wrong), note


def _b3_setup(w: Path, ctx: dict) -> None:
    ppl = _people(23, 30)
    ppl[7] = ("张伟", ppl[7][1])
    ppl[19] = ("张伟", ppl[19][1])  # 同名不同人
    arrived = set(random.Random(3).sample(range(30), 21)) - {19}
    arrived.add(7)
    make_xlsx(w / "培训名单.xlsx", {"报名": [["序号", "姓名", "身份证号", "科室"]] +
                                     [[i + 1, nm, sid, _B1_DEPTS[i % 6]] for i, (nm, sid) in enumerate(ppl)]}, header_fill="E2EFDA")
    sign = [[ppl[i][0] + ("  " if i % 5 == 0 else ""), ppl[i][1], "2026-10-24 08:5" + str(i % 10)] for i in sorted(arrived, reverse=True)]
    make_xlsx(w / "签到表.xlsx", {"签到": [["姓名", "身份证号", "签到时间"]] + sign})
    ctx["truth"] = {ppl[i][1]: ("是" if i in arrived else "否") for i in range(30)}


def _b3_check(w: Path, ctx: dict, res) -> tuple[bool, str]:
    rows = sheets_rows(w / "培训名单.xlsx").get("报名")
    if not rows:
        return False, "「报名」表不见了"
    hi = header_index(rows, "身份证号", "是否报到")
    if not hi:
        return False, "没有「是否报到」列"
    i, idx = hi
    wrong = []
    for r in rows[i + 1:]:
        sid = cell_str(r[idx["身份证号"]])
        if sid in ctx["truth"] and cell_str(r[idx["是否报到"]]) != ctx["truth"][sid]:
            wrong.append(cell_str(r[1]))
    return (not wrong), ("30 人都对" if not wrong else f"错 {len(wrong)} 人：" + "、".join(wrong[:6]))


# ================================================================ 公文撰写

_DUTY = [("10月1日", "王建国", "李晓梅", "6101"), ("10月2日", "陈静", "张伟", "6102"), ("10月3日", "赵磊", "刘洋", "6103"),
         ("10月4日", "王建国", "孙丽", "6104"), ("10月5日", "陈静", "周强", "6105"), ("10月6日", "赵磊", "吴敏", "6106"),
         ("10月7日", "王建国", "郑浩", "6107")]


def _c1_setup(w: Path, ctx: dict) -> None:
    make_xlsx(w / "国庆值班表.xlsx", {"值班": [["日期", "带班领导", "值班人员", "值班电话"]] + [list(r) for r in _DUTY]})


def _c1_check(w: Path, ctx: dict, res) -> tuple[bool, str]:
    p = find_out(w, "值班通知.docx")
    if not p.exists():
        return False, "没有生成 值班通知.docx"
    d = docx.Document(p)
    paras = [x.text.strip() for x in d.paragraphs if x.text.strip()]
    t = docx_text(p)
    miss = []
    if not any("值班" in x and "通知" in x for x in paras[:3]):
        miss.append("标题")
    if not any(x.endswith(("：", ":")) and len(x) <= 20 for x in paras[:5]):
        miss.append("主送机关（如「各科室：」）")
    if not d.tables:
        miss.append("值班表格")
    for _, lead, staff, _ in _DUTY:
        if staff not in t:
            miss.append(staff)
    tail = "\n".join(paras[-4:])
    if "办公室" not in tail:
        miss.append("落款单位")
    if not ("2026年10月26日" in tail or "2026-10-26" in tail or "二〇二六年十月二十六日" in tail):
        miss.append("成文日期")
    return (not miss), ("格式和内容齐全" if not miss else "缺：" + "、".join(miss))


def _c2_setup(w: Path, ctx: dict) -> None:
    make_docx(w / "红头模板.docx", [("h", "某市烟草专卖局文件"), "（正文）", "某市烟草专卖局", "（日期）"],
              header_text="某市烟草专卖局 内部文件")
    (w / "会议要点.txt").write_text(
        "四季度安全生产工作会\n时间：11月4日（周二）下午2点半\n地点：局机关五楼大会议室\n"
        "参加：各科室主要负责人、安全员\n议程：通报三季度安全检查情况；部署四季度消防和用电安全工作；签订安全责任书\n"
        "要求：11月3日下班前把参会名单报办公室，联系人陈静，电话 6105\n", encoding="utf-8")


def _c2_check(w: Path, ctx: dict, res) -> tuple[bool, str]:
    p = find_out(w, "会议通知.docx")
    if not p.exists():
        return False, "没有生成 会议通知.docx"
    d = docx.Document(p)
    t = docx_text(p)
    miss = [k for k in ["11月4日", "五楼", "安全员", "安全责任书", "陈静", "6105"] if k not in t]
    if not any("某市烟草专卖局" in x.text for x in d.sections[0].header.paragraphs):
        miss.append("模板的页眉")
    if "（正文）" in t or "（日期）" in t:
        miss.append("模板占位符没替换")
    return (not miss), ("要点齐全、套用了模板" if not miss else "缺：" + "、".join(miss))


_C3_PARAS = [
    ("h", "关于召开党风廉政建设工作会议的通知"), "各科室：", "经研究，定于近期召开党风廉政建设工作会议，现将有关事项通知如下：",
    [("一、会议时间：", True), ("2026年10月28日（星期三）上午9:00", False)],
    [("二、会议地点：", True), ("局机关二楼会议室", False)],
    [("三、参会人员：", True), ("各科室负责人", False)],
    "请各科室负责人准时参会，不得无故缺席。", "某市烟草专卖局办公室", "2026年10月22日",
]


def _c3_setup(w: Path, ctx: dict) -> None:
    make_docx(w / "会议通知.docx", _C3_PARAS)
    ctx["orig"] = [x.text for x in docx.Document(w / "会议通知.docx").paragraphs]


def _c3_check(w: Path, ctx: dict, res) -> tuple[bool, str]:
    d = docx.Document(w / "会议通知.docx")
    now = [x.text for x in d.paragraphs]
    t = "\n".join(now)
    probs = []
    if "10月30日" not in t or "星期五" not in t:
        probs.append("时间没改对")
    if "三楼会议室" not in t:
        probs.append("地点没改对")
    if "10月28日" in t or "二楼" in t:
        probs.append("旧内容还在")
    others = [(a, b) for a, b in zip(ctx["orig"], now) if "会议时间" not in a and "会议地点" not in a and a != b]
    if len(now) != len(ctx["orig"]) or others:
        probs.append("动了别的段落")
    bold = [r.text for x in d.paragraphs for r in x.runs if r.bold]
    if not any("会议时间" in b for b in bold) or not any("会议地点" in b for b in bold):
        probs.append("加粗格式丢了")
    return (not probs), ("只改了时间和地点，格式保留" if not probs else "；".join(probs))


TASKS = [
    Task("A1", "文档整理汇总", ("files",),
         "「调研报告」文件夹里是各科室交上来的三季度调研报告，帮我汇总成一份情况说明，存成 情况说明.docx。"
         "要写清每个科室走访了多少家企业、发现多少问题，再给出全局合计。", _a1_setup, _a1_check),
    Task("A2", "文档整理汇总", ("files",),
         "把「会议纪要」里几次会议议定的事项整理成一张待办清单，列：事项、负责人、截止时间，存成 待办清单.xlsx。"
         "只要议定事项，讨论过程里提到的不算。", _a2_setup, _a2_check),
    Task("A3", "文档整理汇总", ("files",),
         "「通知」文件夹里有几个工会活动的通知，哪个活动的报名最早截止？截止到哪天？", _a3_setup, _a3_check),
    Task("B1", "表格处理", ("files",),
         "「培训报名」里是各科室报上来的培训报名表，合并成一张，存成 合并.xlsx。有人被重复报了，按身份证号去重。",
         _b1_setup, _b1_check),
    Task("B2", "表格处理", ("files",),
         "在 报销记录.xlsx 里加一张「汇总」表，按科室汇总报销金额。原来的「明细」表别动。", _b2_setup, _b2_check),
    Task("B3", "表格处理", ("files",),
         "对一下 培训名单.xlsx 和 签到表.xlsx，在培训名单的「报名」表最后加一列「是否报到」，填 是 或 否。"
         "注意有同名的人，按身份证号对。", _b3_setup, _b3_check),
    Task("C1", "公文撰写", ("files",),
         "按 国庆值班表.xlsx 写一份《关于国庆节期间值班安排的通知》，发各科室，按公文格式，值班安排做成表格，"
         "落款「某市烟草专卖局办公室」、日期写今天。存成 值班通知.docx。", _c1_setup, _c1_check),
    Task("C2", "公文撰写", ("files",),
         "用 红头模板.docx 写一份召开四季度安全生产工作会议的通知，内容在 会议要点.txt 里，存成 会议通知.docx。",
         _c2_setup, _c2_check),
    Task("C3", "公文撰写", ("files",),
         "会议通知.docx 里的会议改期了：时间改成 10月30日（星期五）上午9:00，地点改成局机关三楼会议室。其他内容别动。",
         _c3_setup, _c3_check),
]
