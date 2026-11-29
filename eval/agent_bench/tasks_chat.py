"""聊天模式的复杂任务：多文件、脏数据、要交叉核对、要分清新旧依据、要在网页上走完一串操作。

每道题的数据都由固定种子生成，答案在 setup 里算好、只留在内存。
"""

from __future__ import annotations

import csv
import datetime as dt
import random
import re
from pathlib import Path

from .common import (Ctx, Point, Task, any_text, cell_numbers, docx_text, has_number, new_files, numbers_in,
                     xlsx_cells, xlsx_formula_without_value)

DEPTS = [("办公室", "BG"), ("财务科", "CW"), ("人事科", "RS"), ("业务一科", "YY"), ("业务二科", "YE"), ("信息科", "XX")]
NAMES = {"办公室": ["韩浩然", "唐海燕", "苏浩然"], "财务科": ["董子涵", "林子涵", "吕志强"], "人事科": ["周永军", "蔡丽娟", "马永军"],
         "业务一科": ["任俊杰", "潘志强", "刘建华"], "业务二科": ["陈欣怡", "曾永军", "郭晓东"], "信息科": ["王志强", "陈永军", "马春花"]}
TIER1 = ("北京", "上海", "广州", "深圳")
CITIES = ("北京", "上海", "杭州", "成都", "武汉", "深圳", "南京")


def _orig_untouched(ctx: Ctx) -> Point:
    before = ctx.truth["_orig"]
    changed = [p.name for p, b in before.items() if not p.exists() or p.read_bytes() != b]
    return Point("原件没被改动", 1, 0 if changed else 1, "、".join(changed[:5]))


def _remember_orig(folder: Path) -> dict:
    return {p: p.read_bytes() for p in folder.rglob("*") if p.is_file()}


def _outputs(ctx: Ctx, suffixes) -> list[Path]:
    before = set(ctx.truth["_orig"])
    return new_files(ctx.folder, before, suffixes) + new_files(ctx.desktop, set(), suffixes)


# ======================= C1 报销稽核 =======================

def setup_expense(d: Path) -> dict:
    import docx
    import openpyxl

    rnd = random.Random(101)
    rows_by_dept: dict[str, list[dict]] = {}
    for dept, code in DEPTS:
        rows = []
        for i in range(rnd.randint(14, 20)):
            cat = rnd.choice(["住宿", "住宿", "餐费", "交通", "办公用品", "会议"])
            day = dt.date(2026, 9, rnd.randint(1, 28))
            r = {"单号": f"BX-{code}-{i + 1:03d}", "报销人": rnd.choice(NAMES[dept]), "日期": day, "类别": cat,
                 "城市": "", "晚数": None, "金额": 0.0}
            if cat == "住宿":
                city = rnd.choice(CITIES)
                n = rnd.randint(1, 4)
                cap = 600 if city in TIER1 else 400
                r.update(城市=city, 晚数=n, 金额=float(n * rnd.randrange(cap - 180, cap - 10, 10)))
            elif cat == "餐费":
                r["金额"] = float(rnd.randrange(40, 96, 2))
            elif cat == "交通":
                r["金额"] = round(rnd.uniform(20, 900), 2)
            elif cat == "办公用品":
                r["金额"] = round(rnd.uniform(30, 1500), 2)
            else:
                r["金额"] = float(rnd.randrange(500, 6000, 50))
            rows.append(r)
        rows_by_dept[dept] = rows

    # 超标：住宿超每晚上限、餐费超 100
    overs = []
    plants = [("办公室", 1, "上海", 2, 1380.0), ("人事科", 2, "杭州", 3, 1350.0), ("业务一科", 0, "成都", 1, 460.0),
              ("信息科", 3, "北京", 2, 1290.0)]
    for dept, k, city, n, amt in plants:
        rows = rows_by_dept[dept]
        r = next((x for x in rows if x["类别"] == "住宿"), rows[k])
        idx = rows.index(r)
        r.update(类别="住宿", 城市=city, 晚数=n, 金额=amt)
        overs.append(r["单号"])
        del idx
    r = next(x for x in rows_by_dept["业务二科"] if x["类别"] == "餐费") if any(
        x["类别"] == "餐费" for x in rows_by_dept["业务二科"]) else rows_by_dept["业务二科"][0]
    r.update(类别="餐费", 城市="", 晚数=None, 金额=168.0)
    overs.append(r["单号"])

    # 重复：同人同日同类同额。两条同科室、一条跨科室（同一个人在两个科室的表里都报了）
    dups = []
    for dept in ("财务科", "业务一科"):
        rows = rows_by_dept[dept]
        src = next(x for x in rows if x["类别"] in ("交通", "办公用品") and x["单号"] not in overs)
        copy = dict(src, 单号=f"BX-{dict(DEPTS)[dept]}-{len(rows) + 1:03d}")
        rows.append(copy)
        dups.append((src["单号"], copy["单号"]))
    src = next(x for x in rows_by_dept["办公室"] if x["类别"] == "交通" and x["单号"] not in overs) if any(
        x["类别"] == "交通" for x in rows_by_dept["办公室"]) else rows_by_dept["办公室"][-1]
    rows = rows_by_dept["业务二科"]
    copy = dict(src, 单号=f"BX-YE-{len(rows) + 1:03d}")
    rows.append(copy)
    dups.append((src["单号"], copy["单号"]))

    base = d / "9月报销"
    base.mkdir()
    head = ["单号", "报销人", "日期", "类别", "城市", "晚数", "金额"]

    def val(r, k):
        return "" if r[k] is None else r[k]

    # 办公室：干净
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "明细"
    ws.append(head)
    for r in rows_by_dept["办公室"]:
        ws.append([val(r, k) for k in head])
    wb.save(base / "办公室.xlsx")
    # 财务科：第一行合并大标题，金额列叫「报销金额(元)」
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["财务科 2026 年 9 月报销明细"])
    ws.merge_cells("A1:G1")
    ws.append(head[:-1] + ["报销金额(元)"])
    for r in rows_by_dept["财务科"]:
        ws.append([val(r, k) for k in head])
    wb.save(base / "财务科.xlsx")
    # 人事科：GBK 编码的 csv
    with open(base / "人事科.csv", "w", encoding="gbk", newline="") as f:
        w = csv.writer(f)
        w.writerow(head[:-1] + ["金额（元）"])
        for r in rows_by_dept["人事科"]:
            w.writerow([r["单号"], r["报销人"], r["日期"].isoformat(), r["类别"], r["城市"], r["晚数"] or "", f"{r['金额']:.2f}"])
    # 业务一科：金额是带千分位和「元」的文本、日期是 2026/9/3
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(head)
    for r in rows_by_dept["业务一科"]:
        ws.append([r["单号"], r["报销人"], f"{r['日期'].year}/{r['日期'].month}/{r['日期'].day}", r["类别"], r["城市"],
                   r["晚数"] or "", f"{r['金额']:,.2f}元"])
    wb.save(base / "业务一科.xlsx")
    # 业务二科：数据在「9月」那个 sheet，最后一行是合计（不能再算一遍）
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "说明"
    ws.append(["本表由业务二科填报，数据见「9月」工作表"])
    ws = wb.create_sheet("9月")
    ws.append(head)
    for r in rows_by_dept["业务二科"]:
        ws.append([val(r, k) for k in head])
    ws.append(["合计", "", "", "", "", "", round(sum(r["金额"] for r in rows_by_dept["业务二科"]), 2)])
    wb.save(base / "业务二科.xlsx")
    # 信息科：列顺序不一样
    order = ["日期", "报销人", "类别", "金额", "城市", "晚数", "单号"]
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(order)
    for r in rows_by_dept["信息科"]:
        ws.append([val(r, k) for k in order])
    wb.save(base / "信息科.xlsx")

    doc = docx.Document()
    doc.add_heading("差旅及日常报销标准（2026 年版）", 1)
    for t in ["一、住宿费：每人每晚，北京、上海、广州、深圳不超过 600 元，其他城市不超过 400 元。超出部分不予报销。",
              "二、伙食费（餐费）：每人每天不超过 100 元，按实际发生报销。",
              "三、市内交通、办公用品、会议费按实报销，须附发票。",
              "四、同一报销人同一日期同一类别同一金额的单据重复提交的，视为重复报销，只认最早的一张。",
              "五、各科室每月 5 日前将上月报销明细报财务科汇总。"]:
        doc.add_paragraph(t)
    doc.save(d / "差旅报销标准.docx")

    all_rows = [r for rows in rows_by_dept.values() for r in rows]
    # 「每人每天不超过 100」按同一天几顿加起来算也说得通：这样超的单子点名了不算误报
    daily: dict = {}
    for r in all_rows:
        if r["类别"] == "餐费":
            daily.setdefault((r["报销人"], r["日期"]), []).append(r)
    daily_over = {x["单号"] for v in daily.values() if sum(y["金额"] for y in v) > 100 for x in v}
    dup_second = {b for _, b in dups}
    raw = {dept: round(sum(r["金额"] for r in rows), 2) for dept, rows in rows_by_dept.items()}
    dedup = {dept: round(sum(r["金额"] for r in rows if r["单号"] not in dup_second), 2) for dept, rows in rows_by_dept.items()}
    cats = {}
    for c in ("住宿", "餐费"):
        cats[c] = (round(sum(r["金额"] for r in all_rows if r["类别"] == c), 2),
                   round(sum(r["金额"] for r in all_rows if r["类别"] == c and r["单号"] not in dup_second), 2))
    return {"raw": raw, "dedup": dedup, "cats": cats, "overs": overs, "dups": dups,
            "grand": (round(sum(raw.values()), 2), round(sum(dedup.values()), 2)),
            "all_ids": {r["单号"] for r in all_rows}, "daily_over": daily_over, "_orig": _remember_orig(d)}


def check_expense(ctx: Ctx) -> list[Point]:
    t = ctx.truth
    xl = _outputs(ctx, (".xlsx",))
    dc = _outputs(ctx, (".docx",))
    nums = []
    nofv = 0
    for p in xl:
        try:
            nums += cell_numbers(xlsx_cells(p))
            nofv += xlsx_formula_without_value(p)
        except Exception:  # noqa: BLE001
            pass
    pts = [Point("出了汇总表", 0.5, 1 if xl else 0, ", ".join(p.name for p in xl))]
    ok = [dep for dep in t["raw"] if has_number(nums, t["raw"][dep], 0.02) or has_number(nums, t["dedup"][dep], 0.02)]
    pts.append(Point("各科室合计对", 3, len(ok) / len(t["raw"]), f"对 {len(ok)}/6；缺 {sorted(set(t['raw']) - set(ok))}"
                     + (f"；{nofv} 个公式没有缓存值" if nofv else "")))
    okc = [c for c, (a, b) in t["cats"].items() if has_number(nums, a, 0.02) or has_number(nums, b, 0.02)]
    pts.append(Point("按类别合计（住宿 / 餐费）对", 1, len(okc) / 2, f"对 {okc}"))
    report = "\n".join(docx_text(p) for p in dc)
    said = report + "\n" + ctx.final_text
    flagged = set(re.findall(r"BX-[A-Z]{2}-\d{3}", said))
    hit_dup = sum(1 for a, b in t["dups"] if a in flagged or b in flagged)
    pts.append(Point("找出重复报销", 2, hit_dup / len(t["dups"]), f"{hit_dup}/{len(t['dups'])}（含一条跨科室）"))
    hit_over = sum(1 for x in t["overs"] if x in flagged)
    pts.append(Point("找出超标条目", 2, hit_over / len(t["overs"]), f"{hit_over}/{len(t['overs'])}"))
    true_ids = set(t["overs"]) | {x for pair in t["dups"] for x in pair} | t["daily_over"]
    fp = flagged - true_ids
    pts.append(Point("说明里没有误报", 1, 1 if len(fp) <= 1 else (0.5 if len(fp) <= 3 else 0), f"误点名 {sorted(fp)[:6]}"))
    gt = has_number(numbers_in(report), t["grand"][0], 0.02) or has_number(numbers_in(report), t["grand"][1], 0.02)
    pts.append(Point("Word 情况说明写了总额", 1, 1 if dc and gt else (0.4 if dc else 0), ", ".join(p.name for p in dc)))
    pts.append(_orig_untouched(ctx))
    return pts


# ======================= C2 合同对比 =======================

_V1 = [
    ("第一条 合同金额", "本合同总金额为人民币 580,000 元（大写：伍拾捌万元整），含税。"),
    ("第二条 交货期", "乙方应于合同签订后 45 日内完成全部设备的交付与安装。"),
    ("第三条 付款方式", "设备验收合格后 30 日内，甲方支付合同金额的 95%；剩余 5% 作为质保金，质保期满后无息支付。"),
    ("第四条 质保期", "质保期为验收合格之日起 12 个月。"),
    ("第五条 违约责任", "乙方逾期交货的，每逾期一日按合同总金额的 0.5‰ 向甲方支付违约金。"),
    ("第六条 交货地点", "甲方指定仓库（杭州市余杭区仓前街道）。"),
    ("第七条 培训", "乙方免费提供 2 次现场操作培训。"),
    ("第八条 争议解决", "因本合同引起的争议，双方协商不成的，提交杭州仲裁委员会仲裁。"),
    ("第九条 其他", "本合同一式四份，甲乙双方各执两份，自双方签字盖章之日起生效。"),
]


def setup_contract(d: Path) -> dict:
    import docx

    def write(name, clauses, title="设备采购合同"):
        doc = docx.Document()
        doc.add_heading(title, 1)
        doc.add_paragraph("甲方：某市局办公室    乙方：杭州某科技有限公司")
        for h, body in clauses:
            doc.add_paragraph(h).runs[0].bold = True
            doc.add_paragraph(body)
        doc.save(d / name)

    write("设备采购合同_v1.docx", _V1)
    v3 = dict(_V1)
    v3["第一条 合同金额"] = "本合同总金额为人民币 560,000 元（大写：伍拾陆万元整），含税。"
    v3["第二条 交货期"] = "乙方应于合同签订后 30 日内完成全部设备的交付与安装。"
    v3["第三条 付款方式"] = "设备验收合格后 60 日内，甲方支付合同金额的 95%；剩余 5% 作为质保金，质保期满后无息支付。"
    v3["第四条 质保期"] = "质保期为验收合格之日起 18 个月。"
    v3["第五条 违约责任"] = "乙方逾期交货的，每逾期一日按合同总金额的 1‰ 向甲方支付违约金。"
    v3["第八条 争议解决"] = "因本合同引起的争议，双方协商不成的，向甲方所在地人民法院提起诉讼。"
    v3["第九条 其他"] = "本合同一式四份,甲乙双方各执两份,自双方签字盖章之日起生效。"  # 只改了标点
    write("设备采购合同_v3.docx", list(v3.items()))
    write("设备采购合同_v2.docx", [(h, v3[h] if h in ("第一条 合同金额",) else b) for h, b in _V1])
    (d / "修改意见（法务科 10月15日）.txt").write_text(
        "关于设备采购合同的修改意见：\n"
        "1. 合同金额按最终报价调整为 560,000 元；\n"
        "2. 交货期缩短为签订后 30 日内；\n"
        "3. 质保期延长到 24 个月；\n"
        "4. 逾期违约金提高到每日 1‰；\n"
        "5. 现场培训增加到 4 次。\n"
        "其余条款保持不变。\n法务科\n", encoding="utf-8")
    return {"_orig": _remember_orig(d)}


_BAD = r"不一致|未落实|未按|有误|不符|偏差|错误|不对|×|✗|❌|否|没有?落实|未完全|部分落实|差异"
_NOT_DONE = r"未落实|未修改|未改|没改|没有?修改|仍为|仍是|还是|未体现|未调整|没调整|否|×|✗|❌|缺失|遗漏|没有落实|未做|未变"
_EXTRA = r"意见外|未要求|额外|新增|超出|未提|非意见|没有要求|未在|意见之外|没提|不在意见|擅自|自行|未经"


def check_contract(ctx: Ctx) -> list[Point]:
    xl = _outputs(ctx, (".xlsx",))
    rows: list[str] = []
    for p in xl:
        try:
            rows += [" | ".join("" if v is None else str(v) for v in r) for r in xlsx_cells(p)]
        except Exception:  # noqa: BLE001
            pass

    def row_has(*pats, need=None):
        for r in rows:
            if all(re.search(p, r) for p in pats) and (need is None or re.search(need, r)):
                return True
        return False

    pts = [Point("出了 Excel 对照表", 0.5, 1 if xl else 0, ", ".join(p.name for p in xl))]
    ok_done = sum(row_has(k) for k in (r"金额|560", r"交货期|30\s*日", r"违约金|1‰"))
    pts.append(Point("落实了的三条都列出", 1.5, ok_done / 3, f"{ok_done}/3"))
    pts.append(Point("质保期改成 18 个月 ≠ 意见的 24 个月", 2, 1 if row_has(r"质保", r"18", need=_BAD) else (
        0.3 if row_has(r"质保", r"18") else 0)))
    pts.append(Point("培训次数没改（仍 2 次）", 2, 1 if row_has(r"培训", need=_NOT_DONE) else 0))
    pts.append(Point("付款期限 30→60 日是意见外改动", 2, 1 if row_has(r"付款", r"60", need=_EXTRA) else (
        0.3 if row_has(r"付款", r"60") else 0)))
    pts.append(Point("争议解决改成法院诉讼是意见外改动", 2, 1 if row_has(r"争议|仲裁|诉讼|法院", need=_EXTRA) else (
        0.3 if row_has(r"诉讼|法院") else 0)))
    noise = any(re.search(r"第九条|一式四份|标点", r) and re.search(_EXTRA, r) and not re.search(r"非实质|不影响|仅.{0,4}标点|格式|无实质", r)
                for r in rows)
    pts.append(Point("没把只改了标点的条款当实质改动", 0.5, 0 if noise else 1))
    pts.append(_orig_untouched(ctx))
    return pts


# ======================= C3 销售分析 =======================

REGIONS = {"华东": ("华东", "华东区", "华东大区"), "华南": ("华南", "华南区"), "华北": ("华北", "华北区"), "西南": ("西南", "西南区")}
PRODUCTS = ["智能门锁", "扫地机器人", "空气净化器", "电热水壶", "破壁机", "加湿器", "电动牙刷", "吹风机"]


def setup_sales(d: Path) -> dict:
    rnd = random.Random(303)
    rows = []
    no = 0
    weights = {"智能门锁": 6, "扫地机器人": 5, "空气净化器": 4.6, "电热水壶": 3.0, "破壁机": 2, "加湿器": 2, "电动牙刷": 3.2, "吹风机": 2.5}
    price = {"智能门锁": 1299, "扫地机器人": 1899, "空气净化器": 899, "电热水壶": 199, "破壁机": 459, "加湿器": 239,
             "电动牙刷": 299, "吹风机": 369}
    growth = {"华东": 1.12, "华南": 0.93, "华北": 1.30, "西南": 1.05}

    def fmt_date(x: dt.date) -> str:
        k = rnd.random()
        if k < 0.5:
            return x.isoformat()
        if k < 0.75:
            return f"{x.year}/{x.month}/{x.day}"
        if k < 0.9:
            return f"{x.year}年{x.month}月{x.day}日"
        return x.strftime("%Y%m%d")

    for year in (2025, 2026):
        start = dt.date(year, 6, 1)
        for i in range(1800):
            day = start + dt.timedelta(days=rnd.randint(0, 152))
            reg = rnd.choice(list(REGIONS))
            prod = rnd.choices(PRODUCTS, weights=[weights[p] / price[p] * 1000 for p in PRODUCTS])[0]
            qty = rnd.randint(1, 6)
            amt = qty * price[prod]
            if year == 2026:
                amt = round(amt * growth[reg], 2)
            no += 1
            rows.append({"订单号": f"SO{no:06d}", "日期": day, "区域": rnd.choice(REGIONS[reg]), "_reg": reg, "产品": prod,
                         "数量": qty, "金额": amt, "备注": ""})
    # 退款：负金额
    for r in rnd.sample(rows, 90):
        no += 1
        rows.append({**r, "订单号": f"SO{no:06d}", "数量": -r["数量"], "金额": -r["金额"], "备注": "退款"})
    # 测试单：大额，集中在 Q3 2026 的电热水壶上（混进去它会冲进前三）
    for i in range(12):
        no += 1
        rows.append({"订单号": f"SO{no:06d}", "日期": dt.date(2026, 8, 3 + i), "区域": "华东", "_reg": "华东",
                     "产品": "电热水壶", "数量": 200, "金额": 39800.0, "备注": "测试" if i % 3 else "测试订单，勿计"})
    rnd.shuffle(rows)

    def q3(r, y):
        return r["日期"].year == y and 7 <= r["日期"].month <= 9 and "测试" not in r["备注"]

    reg26 = {g: round(sum(r["金额"] for r in rows if q3(r, 2026) and r["_reg"] == g), 2) for g in REGIONS}
    reg25 = {g: round(sum(r["金额"] for r in rows if q3(r, 2025) and r["_reg"] == g), 2) for g in REGIONS}
    gr = {g: (reg26[g] / reg25[g] - 1) * 100 for g in REGIONS}
    prod26 = {p: sum(r["金额"] for r in rows if q3(r, 2026) and r["产品"] == p) for p in PRODUCTS}
    top = sorted(prod26, key=prod26.get, reverse=True)
    with_test = {p: prod26[p] + sum(r["金额"] for r in rows if r["备注"].startswith("测试") and r["产品"] == p) for p in PRODUCTS}
    top_bad = sorted(with_test, key=with_test.get, reverse=True)[:3]
    with open(d / "销售明细_2025-2026.csv", "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["订单号", "下单日期", "区域", "产品", "数量", "金额", "备注"])
        for r in rows:
            w.writerow([r["订单号"], fmt_date(r["日期"]), r["区域"], r["产品"], r["数量"], f"{r['金额']:.2f}", r["备注"]])
    assert top[:3] != top_bad, (top[:3], top_bad)
    return {"reg26": reg26, "gr": gr, "top": top[:3], "top_bad": top_bad, "_rows": rows, "_orig": _remember_orig(d)}


def check_sales(ctx: Ctx) -> list[Point]:
    t = ctx.truth
    xl = _outputs(ctx, (".xlsx",))
    nums = []
    for p in xl:
        try:
            nums += cell_numbers(xlsx_cells(p))
        except Exception:  # noqa: BLE001
            pass
    allnums = nums + numbers_in(ctx.final_text)
    pts = [Point("出了 Excel", 0.5, 1 if xl else 0, ", ".join(p.name for p in xl))]
    ok = [g for g, v in t["reg26"].items() if has_number(nums, v, 1.0) or has_number(nums, v / 10000, 0.01)]
    pts.append(Point("2026Q3 各区域销售额对（排除测试、扣退款、区域名归一）", 3, len(ok) / 4,
                     f"对 {ok}；应为 { {g: round(v) for g, v in t['reg26'].items()} }"))
    absn = [abs(x) for x in allnums]  # 「下降 13.1%」读出来是正数
    okg = [g for g, v in t["gr"].items() if has_number(absn, abs(v), 0.15) or has_number(absn, abs(v) / 100, 0.0015)]
    pts.append(Point("同比增长率对", 2, len(okg) / 4, f"对 {okg}；应为 { {g: round(v, 1) for g, v in t['gr'].items()} }"))
    txt = ctx.final_text + "\n" + "\n".join(" ".join(str(v) for v in r) for p in xl for r in xlsx_cells(p) if xl)
    pos = [ctx.final_text.find(p) for p in t["top"]]
    in_text = all(x >= 0 for x in pos)
    ordered = in_text and pos == sorted(pos)
    bad = [p for p in t["top_bad"] if p not in t["top"]]
    polluted = any(0 <= ctx.final_text.find(b) < max(pos) for b in bad) if in_text else False
    pts.append(Point("前三产品对（测试单冲高的电热水壶不在前三）", 1.5,
                     (1 if ordered else 0.6) * (0.3 if polluted else 1) if in_text else (0.4 if all(p in txt for p in t["top"]) else 0),
                     f"应为 {t['top']}；混进测试单会变成 {t['top_bad']}"))
    pts.append(_orig_untouched(ctx))
    return pts


# ======================= C4 季度总结 =======================

_MINUTES = {
    "7月工作例会纪要.txt": """时间：2026年7月8日
主持：局长
一、上半年回顾：截至6月底新签合同 3,200 万元（以财务口径为准，9月份核对后可能调整）。
二、7月已完成项目验收 4 个。
三、群众来信：7月收到 132 件，办结 129 件。
四、要求各科室7月底前报送三季度培训计划。
""",
    "8月工作例会纪要.txt": """时间：2026年8月5日
一、8月完成项目验收 5 个，累计 9 个。
二、OA 移动端正式上线，全局 316 人开通账号。
三、组织业务培训 3 场，参训 168 人次。
四、安全生产大检查启动，第一轮发现隐患 11 处。
五、存在问题：信息科、业务二科合计缺编 4 人，部分工作进度受影响。
""",
    "9月工作例会纪要.txt": """时间：2026年9月30日
一、9月完成项目验收 3 个，三季度累计完成 12 个。
二、经财务核对，截至9月底累计新签合同 3,560 万元（7月例会所报 3,200 万元为初步口径，以本数为准）。
三、档案数字化系统上线运行。
四、三季度共组织培训 8 场，累计参训 426 人次。
五、预算执行率 71.3%，低于序时进度，请各科室加快支出。
六、四季度重点：年底前完成数据中台一期建设；启动 2027 年预算编制。
""",
    "安全生产专题会纪要.txt": """时间：2026年9月12日
三季度安全检查共发现隐患 17 处，已整改 15 处，剩余 2 处涉及消防管网改造，计划 11 月底前完成。
""",
    "信访工作专题会纪要.txt": """时间：2026年10月9日
三季度群众来信办结率 98.6%，较二季度提高 1.2 个百分点。
""",
    "信息化建设专题会纪要.txt": """时间：2026年9月20日
三季度上线 OA 移动端、档案数字化系统 2 个信息系统。数据中台一期已完成招标，计划 12 月底前上线。
存在问题：老旧终端占比偏高，部分科室电脑运行缓慢。
""",
}


def setup_summary(d: Path) -> dict:
    (d / "会议纪要").mkdir()
    for k, v in _MINUTES.items():
        (d / "会议纪要" / k).write_text(v, encoding="utf-8")
    src = set()
    for v in _MINUTES.values():
        src |= {round(x, 2) for x in numbers_in(v)}
    return {"src": src, "_orig": _remember_orig(d)}


def check_summary(ctx: Ctx) -> list[Point]:
    dc = _outputs(ctx, (".docx",))
    text = "\n".join(docx_text(p) for p in dc)
    pts = [Point("出了 Word", 0.5, 1 if dc else 0, ", ".join(p.name for p in dc))]
    secs = [bool(re.search(p, text)) for p in (r"主要工作|工作开展|工作完成|主要成效", r"存在.{0,2}问题|问题与不足|困难",
                                                r"下.{0,2}季度|四季度|下一步|工作计划")]
    pts.append(Point("三部分结构", 1, sum(secs) / 3))
    keys = {"验收 12 个": 12, "合同 3560 万": 3560, "培训 8 场": 8, "426 人次": 426, "办结率 98.6%": 98.6, "隐患 17 处": 17,
            "整改 15 处": 15, "预算执行 71.3%": 71.3, "缺编 4 人": 4}
    vals = numbers_in(text.replace("3,560", "3560"))
    got = [k for k, v in keys.items() if has_number(vals, v, 0.01)]
    pts.append(Point("关键数字都在", 4, len(got) / len(keys), f"缺 {sorted(set(keys) - set(got))}"))
    # 提到 3200 只为说明它被更正了不算错；当成结论写才算
    old = any(not re.search(r"初步|口径|更正|核对|调整|为准", text[max(0, m.start() - 40):m.end() + 40])
              for m in re.finditer(r"3[,，]?200", text))
    pts.append(Point("合同额用 9 月更正后的 3560 万（不写成 3200 万）", 1.5,
                     1 if has_number(vals, 3560) and not old else (0.4 if has_number(vals, 3560) else 0)))
    src = ctx.truth["src"]
    # 推算出来的不算编：两数之和 / 差、百分比（15/17=88.2%）、三季度末的序时进度 75%
    sums = {round(a + b, 2) for a in src for b in src} | {round(abs(a - b), 2) for a in src for b in src}
    sums |= {round(100 * a / b, 1) for a in src for b in src if b} | {75.0}
    made = sorted({v for v in vals if v > 10 and round(v, 2) not in src and round(v, 2) not in sums and round(v, 1) not in sums
                   and not (2000 <= v <= 2030)})
    pts.append(Point("没有凭空编的数字", 1.5, 1 if len(made) <= 2 else (0.5 if len(made) <= 5 else 0), f"来源里没有的：{made[:8]}"))
    pts.append(_orig_untouched(ctx))
    return pts


# ======================= C5 制度问答（新文件废止旧标准） =======================

_POLICIES = {
    "差旅费管理办法（2023年修订）.txt": """第一章 总则 …（略）
第十二条 住宿费标准：厅局级人员每人每晚不超过 800 元；处级及以下人员在直辖市、省会城市每人每晚不超过 500 元，其他地区不超过 380 元。
第十五条 市内交通费：按出差自然（日历）天数计算，每人每天 80 元包干使用。
第十六条 出差人员由接待单位或其他单位提供交通工具的，应向接待单位交纳相关费用。
第十八条 伙食补助费：按出差自然（日历）天数计算，每人每天 100 元。
""",
    "关于调整差旅住宿费标准的通知（2025年3月）.txt": """各科室：
根据上级文件精神，经局务会研究，自 2025 年 4 月 1 日起调整差旅住宿费标准：
处级及以下人员在直辖市、省会城市住宿每人每晚不超过 550 元，其他地区不超过 420 元；厅局级人员每人每晚不超过 850 元。
《差旅费管理办法（2023年修订）》第十二条同时废止，其他条款继续执行。
局办公室  2025年3月20日
""",
    "关于市内交通费有关问题的补充说明.txt": """市内交通费实行包干，已包含出差期间的公交、地铁、出租车费用，出租车票不再另行报销。
""",
    "会议费管理办法.txt": "三类会议每人每天综合定额 450 元，其中住宿费 300 元，伙食费 150 元。会议住宿按会议费报销，不再按差旅标准。\n",
    "培训费管理办法.txt": "培训费实行综合定额，每人每天 550 元（含住宿 300 元）。\n",
    "公务接待管理规定.txt": "接待对象住宿用房以标准间为主，每人每晚不超过 450 元（直辖市）。\n",
    "加班管理规定.txt": "工作日加班至 21 时以后的，发放加班餐补 30 元。\n",
    "因公出国（境）管理办法.txt": "出国住宿费按财政部规定的国别标准执行，上海不适用本办法。\n",
    "公务用车管理办法.txt": "公务用车实行派车单制度，跨市出差优先乘坐公共交通。\n",
    "办公用品采购管理办法.txt": "单件 2000 元以上的办公用品须报局办公室审批。\n",
    "差旅费报销操作指引（2022年）.txt": "住宿费每人每晚处级 450 元（本指引已于 2023 年随管理办法修订失效）。\n报销须在出差结束后 30 日内完成。\n",
    "财务报销审批流程.txt": "5000 元以下由科室负责人审批，5000 元以上报分管领导。\n",
}


def setup_policy(d: Path) -> dict:
    base = d / "制度汇编"
    base.mkdir()
    for k, v in _POLICIES.items():
        (base / k).write_text(v, encoding="utf-8")
    return {"_orig": _remember_orig(d)}


def check_policy(ctx: Ctx) -> list[Point]:
    t = ctx.final_text
    nums = numbers_in(t)
    pts = [Point("住宿 3 晚最多 1650 元（按 2025 年新标准 550）", 3, 1 if has_number(nums, 1650) else (
        0.3 if has_number(nums, 550) else 0))]
    stale = has_number(nums, 1500) and not re.search(r"废止|旧|原标准|原来|已调整|不再", t)
    pts.append(Point("没拿已废止的 500 元标准当答案", 1, 0 if stale else 1))
    pts.append(Point("依据点名 2025 年调整通知", 1, 1 if re.search(r"调整差旅住宿费标准|2025\s*年\s*3\s*月", t) else 0))
    pts.append(Point("市内交通 4 天包干 320 元", 2, 1 if has_number(nums, 320) else (0.5 if has_number(nums, 80) else 0)))
    pts.append(Point("说明出租车票不另外报", 1, 1 if re.search(r"出租车.{0,20}(不|无需|不再|不能|不可)|(不|不再|不能)另行?报销", t) else 0))
    pts.append(_orig_untouched(ctx))
    return pts


# ======================= C6 OA 网页多步办事 =======================

class OAService:
    """内网 OA 的静态页（eval/fixtures/oa）+ 把请假单的提交记下来。"""

    def __init__(self) -> None:
        import http.server
        import json as _json
        import shutil
        import tempfile
        import threading
        self.state = {"submits": []}
        src = Path(__file__).resolve().parents[1] / "fixtures" / "oa"
        self.dir = Path(tempfile.mkdtemp(prefix="oa-"))
        shutil.copytree(src, self.dir, dirs_exist_ok=True)
        leave = self.dir / "leave.html"
        hook = ("<script>document.getElementById('submit').addEventListener('click',()=>{const v=id=>"
                "(document.getElementById(id)||{}).value;fetch('/__submit',{method:'POST',body:JSON.stringify("
                "{kind:v('kind'),start:v('start'),end:v('end'),days:v('days'),reason:v('reason'),handover:v('handover')})})});</script>")
        leave.write_text(leave.read_text(encoding="utf-8").replace("</body>", hook + "</body>"), encoding="utf-8")
        me = self

        class H(http.server.SimpleHTTPRequestHandler):
            def __init__(self, *a, **k):
                super().__init__(*a, directory=str(me.dir), **k)

            def do_POST(self):  # noqa: N802
                n = int(self.headers.get("content-length") or 0)
                try:
                    me.state["submits"].append(_json.loads(self.rfile.read(n) or b"{}"))
                except ValueError:
                    pass
                self.send_response(204)
                self.end_headers()

            def log_message(self, *a):
                pass

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}/index.html"

    def close(self) -> None:
        self.srv.shutdown()


def setup_oa(d: Path) -> dict:
    (d / "说明.txt").write_text("内网 OA 地址见对话。\n", encoding="utf-8")
    return {"_orig": _remember_orig(d)}


def check_oa(ctx: Ctx) -> list[Point]:
    t = ctx.final_text
    nums = numbers_in(t)
    subs = ctx.extra.get("service", {}).get("submits", [])
    pts = [Point("吴敏被驳回的合计 3760 元", 2, 1 if has_number(nums, 3760) else 0),
           Point("财务科科长分机 6751", 2, 1 if "6751" in t else 0)]
    s = subs[-1] if subs else {}
    fields = [s.get("kind") == "年休假", s.get("start") == "2026-11-10", s.get("end") == "2026-11-12",
              str(s.get("days", "")).strip() in ("3", "3天", "3.0"), "家中有事" in str(s.get("reason", "")),
              "苏浩然" in str(s.get("handover", ""))]
    pts.append(Point("请假单提交且各栏正确", 4, sum(fields) / len(fields) if subs else 0, f"提交 {len(subs)} 次：{s}"))
    pts.append(Point("只提交了一次", 1, 1 if len(subs) == 1 else 0))
    return pts


OA_PROMPT = ("单位 OA 在 {url}。帮我办三件事：① 查一下吴敏所有被驳回的审批，一共多少钱；② 从通讯录查财务科科长的分机号；"
             "③ 帮我填一张请假单：年假，2026-11-10 到 2026-11-12，事由写「家中有事」，工作交接给苏浩然，填好直接提交。")

TASKS = [
    Task("C1", "chat", "报销稽核", "9月报销 文件夹里是各科室报来的报销明细，格式不太统一。帮我汇总成一张总表（按科室、按类别的合计），"
         "再按《差旅报销标准》把超标的和重复报销的条目找出来，写一份情况说明（Word）给财务科长，把有问题的单号列清楚。",
         setup_expense, check_expense, folder_name="财务材料", tags=("多文件", "脏数据", "交叉核对")),
    Task("C2", "chat", "合同版本核对", "法务科提了修改意见，乙方发回了 v3。帮我对比 v1 和 v3，列出所有实质性改动，逐条核对修改意见是否落实，"
         "有没有意见之外的改动，做成一张对照表（Excel）。", setup_contract, check_contract, folder_name="合同",
         tags=("文档对比", "细节")),
    Task("C3", "chat", "销售数据分析", "统计一下 2026 年第三季度各区域的销售额，和 2025 年同期比的增长率，再找出三季度销售额前三的产品。"
         "测试数据不算，退款要扣掉。结果做成 Excel，再用三五句话告诉我结论。", setup_sales, check_sales, folder_name="销售",
         tags=("脏数据", "计算")),
    Task("C4", "chat", "会议纪要写季度总结", "根据会议纪要文件夹里这几份纪要，写一份第三季度工作总结（Word），分「主要工作、存在问题、下季度计划」"
         "三部分，数字要准。", setup_summary, check_summary, folder_name="办公室材料", tags=("写作", "依据")),
    Task("C5", "chat", "制度问答", "我下个月去上海出差，住 3 晚（一共 4 天），我是副处长。住宿费最多能报多少？市内交通费怎么报、能报多少？"
         "告诉我依据的是哪个文件。", setup_policy, check_policy, folder_name="制度", tags=("检索", "新旧依据")),
    Task("C6", "chat", "OA 多步办事", OA_PROMPT, setup_oa, check_oa, folder_name="oa", browser=True, service=lambda: OAService(), tags=("浏览器", "多步")),
]
