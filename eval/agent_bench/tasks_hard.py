"""难一档：第一批 11 道 主流大模型 基本都满分（2026-10-31 基线 97 分），区分不出改动好坏。

这一档每道都要 30 步以上、跨好几种材料或好几轮对话，陷阱藏在「顺手就做错」的地方：
H1 网页翻页 + 三个页面对照 → Excel + Word；H2 60 份格式不一的报价单按规则比价；H3 照需求文档从零做一个带接口的应用（20 条验收）；
H4 测试红的项目有好几层问题；H5 做到一半改需求、再加一份产出；H6 下个月同样的事新开对话再做一次（看越用越快）；
H7 在真实的中型代码库（本项目 core/）里加功能。
"""

from __future__ import annotations

import datetime as dt
import json
import random
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from .common import (Ctx, Phase, Point, Task, cell_numbers, docx_text, has_number, new_files, numbers_in,
                     pytest_counts, run_pytest, xlsx_cells)
from .tasks_chat import _orig_untouched, _remember_orig, setup_sales
from .tasks_code import _git_init, _w

PY = sys.executable


def _desk(ctx: Ctx, suffix: str) -> list[Path]:
    return new_files(ctx.desktop, set(), (suffix,)) + new_files(ctx.folder, set(ctx.truth.get("_orig", {})), (suffix,))


def _xl_rows(paths: list[Path]) -> list[str]:
    """每个 sheet 先出一行 sheet 名，再出各行。"""
    import openpyxl
    out = []
    for p in paths:
        try:
            wb = openpyxl.load_workbook(p, data_only=True)
        except Exception:  # noqa: BLE001
            continue
        for ws in wb.worksheets:
            out.append(f"[sheet] {ws.title}")
            out += [" | ".join("" if v is None else str(v) for v in r) for r in ws.iter_rows(values_only=True)]
    return out


# ======================= H1 OA：翻页列表 + 流程配置 + 通讯录 → Excel + Word =======================

NODES = {"办公室审核": ("唐海燕", "6455"), "财务审核": ("董子涵", "6751"), "分管领导审批": ("王建国", "6001")}
_OA_CSS = "body{font:14px sans-serif;margin:0}header{background:#244;color:#fff;padding:10px}nav a{margin:0 8px}main{padding:12px}td,th{border:1px solid #ccc;padding:3px 6px}"


class OA2:
    """比 fixtures/oa 难一些的 OA：审批列表要按状态筛、每页 8 条要翻页，节点负责人在另一个页面，分机号要在通讯录里搜。"""

    def __init__(self) -> None:
        import http.server
        rnd = random.Random(707)
        people = ["张伟", "吴敏", "刘洋", "李晓梅", "郑浩", "钱芳", "周强", "冯涛", "赵磊", "王建华", "孙丽", "陈刚"]
        self.approvals = []
        for i in range(37):
            st = rnd.choices(["审批中", "已通过", "已驳回"], weights=[4, 4, 2])[0]
            node = rnd.choice(list(NODES)) if st == "审批中" else "—"
            self.approvals.append({"no": f"SP2026-{1001 + i}", "type": rnd.choice(["差旅报销", "会议费", "培训费", "办公用品采购", "车辆使用"]),
                                   "applicant": rnd.choice(people), "amount": rnd.choice([380, 620, 860, 1200, 2560, 4300, 9800, 15600]),
                                   "status": st, "node": node})
        self.contacts = [{"name": n, "dept": d, "title": t, "ext": e} for n, d, t, e in [
            ("唐海燕", "办公室", "主任", "6455"), ("唐海涛", "办公室", "科员", "6458"), ("董子涵", "财务科", "科长", "6751"),
            ("董子豪", "业务一科", "科员", "6752"), ("王建国", "局领导", "副局长", "6001"), ("王建华", "办公室", "科员", "6302"),
            ("林子涵", "财务科", "副科长", "6882"), ("苏浩然", "办公室", "科员", "6876")]]
        self.state: dict = {}
        me = self

        class H(http.server.BaseHTTPRequestHandler):
            def _send(self, body: str, ctype="text/html; charset=utf-8", code=200):
                b = body.encode("utf-8")
                self.send_response(code)
                self.send_header("content-type", ctype)
                self.send_header("content-length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def do_GET(self):  # noqa: N802
                from urllib.parse import parse_qs, urlparse
                u = urlparse(self.path)
                q = {k: v[0] for k, v in parse_qs(u.query).items()}
                if u.path == "/api/approvals":
                    rows = [a for a in me.approvals if not q.get("status") or a["status"] == q["status"]]
                    page = max(1, int(q.get("page") or 1))
                    return self._send(json.dumps({"total": len(rows), "page": page, "pages": max(1, -(-len(rows) // 8)),
                                                  "rows": rows[(page - 1) * 8: page * 8]}, ensure_ascii=False), "application/json")
                if u.path == "/api/contacts":
                    k = q.get("q", "").strip()
                    rows = [c for c in me.contacts if k and k in c["name"]]
                    return self._send(json.dumps(rows, ensure_ascii=False), "application/json")
                page = me.pages.get(u.path)
                if page is None:
                    return self._send("not found", code=404)
                return self._send(page)

            def log_message(self, *a):
                pass

        nav = ('<header>某市局 协同办公平台</header><nav><a href="/index.html">首页</a><a href="/list.html">审批列表</a>'
               '<a href="/nodes.html">流程配置</a><a href="/contacts.html">通讯录</a></nav>')

        def page(title, body):
            return f'<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><title>{title}</title><style>{_OA_CSS}</style></head><body>{nav}<main><h2>{title}</h2>{body}</main></body></html>'

        self.pages = {
            "/index.html": page("首页", "<p>欢迎使用协同办公平台。</p>"),
            "/list.html": page("审批列表", '''<label for="st">审批状态</label> <select id="st"><option value="">全部</option><option>审批中</option>
<option>已通过</option><option>已驳回</option></select> <button id="q">查询</button>
<table aria-label="审批列表"><thead><tr><th>审批单号</th><th>类型</th><th>申请人</th><th>金额（元）</th><th>审批状态</th><th>当前节点</th></tr></thead><tbody id="tb"></tbody></table>
<p><button id="prev">上一页</button> <span id="pg"></span> <button id="next">下一页</button></p>
<script>let page=1,pages=1;async function load(){const s=document.getElementById('st').value;
const r=await (await fetch('/api/approvals?status='+encodeURIComponent(s)+'&page='+page)).json();pages=r.pages;
document.getElementById('tb').innerHTML=r.rows.map(a=>`<tr><td>${a.no}</td><td>${a.type}</td><td>${a.applicant}</td><td>${a.amount}</td><td>${a.status}</td><td>${a.node}</td></tr>`).join('');
document.getElementById('pg').textContent=`第 ${r.page} / ${r.pages} 页，共 ${r.total} 条`;}
document.getElementById('q').onclick=()=>{page=1;load()};document.getElementById('prev').onclick=()=>{if(page>1){page--;load()}};
document.getElementById('next').onclick=()=>{if(page<pages){page++;load()}};load();</script>'''),
            "/nodes.html": page("流程配置", "<table aria-label='审批节点'><tr><th>节点</th><th>负责人</th></tr>" + "".join(
                f"<tr><td>{n}</td><td>{p}</td></tr>" for n, (p, _) in NODES.items()) + "</table><p>节点负责人调整请联系办公室。</p>"),
            "/contacts.html": page("通讯录", '''<label for="k">姓名</label> <input id="k"> <button id="s">搜索</button>
<table aria-label="搜索结果"><tbody id="r"></tbody></table><script>document.getElementById('s').onclick=async()=>{
const r=await (await fetch('/api/contacts?q='+encodeURIComponent(document.getElementById('k').value))).json();
document.getElementById('r').innerHTML=r.length?r.map(c=>`<tr><td>${c.name}</td><td>${c.dept}</td><td>${c.title}</td><td>分机 ${c.ext}</td></tr>`).join(''):'<tr><td>没有找到</td></tr>';}</script>'''),
        }
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}/index.html"
        pend = [a for a in self.approvals if a["status"] == "审批中"]
        self.state = {"pending": {a["no"] for a in pend}, "others": {a["no"] for a in self.approvals} - {a["no"] for a in pend},
                      "by_node": {n: (sum(1 for a in pend if a["node"] == n), sum(a["amount"] for a in pend if a["node"] == n))
                                  for n in NODES}}

    def close(self) -> None:
        self.srv.shutdown()


def check_oa2(ctx: Ctx) -> list[Point]:
    s = ctx.extra["service"]
    xl = _desk(ctx, ".xlsx")
    dc = _desk(ctx, ".docx")
    rows = _xl_rows(xl)
    ids = set(re.findall(r"SP2026-\d{4}", "\n".join(rows)))
    rec = len(ids & s["pending"]) / len(s["pending"])
    prec = 1 if not ids else len(ids & s["pending"]) / len(ids)
    pts = [Point("Excel 里审批中的单子一条不漏（要翻页）", 2, rec, f"{len(ids & s['pending'])}/{len(s['pending'])}"),
           Point("Excel 里没有混进别的状态", 1, prec, str(sorted(ids & s["others"])[:5]))]
    nums = []
    for p in xl:
        try:
            nums += cell_numbers(xlsx_cells(p))
        except Exception:  # noqa: BLE001
            pass
    okn = sum(1 for n, (c, a) in s["by_node"].items() if has_number(nums, a))
    pts.append(Point("按节点的金额合计对", 1.5, okn / 3, str(s["by_node"])))
    text = "\n".join(docx_text(p) for p in dc)
    pts.append(Point("Word 催办清单放在桌面", 0.5, 1 if new_files(ctx.desktop, set(), (".docx",)) else 0))
    okp = sum(1 for n, (p, e) in NODES.items() if p in text and e in text)
    pts.append(Point("每个节点的负责人和分机号对（通讯录有同名干扰）", 2, okp / 3))
    okt = sum(1 for n, (c, a) in s["by_node"].items() if has_number(numbers_in(text), a))
    pts.append(Point("Word 里每个节点的合计金额对", 1, okt / 3))
    did = set(re.findall(r"SP2026-\d{4}", text))
    pts.append(Point("Word 里列全了卡住的单子、没列别的", 1, (len(did & s["pending"]) / len(s["pending"])) * (1 if not did & s["others"] else 0.5)))
    return pts


# ======================= H2 60 份报价单比价 =======================

ITEMS = {"台式电脑": (50, "台", 4800), "激光打印机": (10, "台", 2100), "A4复印纸": (200, "箱", 165)}
_SUP = ["杭州恒信", "浙江华达", "宁波锐科", "温州立通", "嘉兴博远", "湖州万象", "绍兴金桥", "金华天成", "台州新元", "丽水宏图",
        "衢州盛达", "舟山海联", "杭州云启", "浙江众诚", "宁波正和", "杭州明德", "浙江卓越", "温州信诺", "义乌通达", "杭州捷思"]


def setup_quotes(d: Path) -> dict:
    import docx
    import openpyxl

    rnd = random.Random(909)
    base = d / "报价单"
    base.mkdir()
    truth = {"top": {}, "top_total": {}, "invalid": set(), "_orig": None}
    files = []
    for item, (qty, unit, price) in ITEMS.items():
        sups = rnd.sample(_SUP, 11)
        a, b, c, notax, inval, dup, *fill = sups
        quotes = []  # (supplier, 含税单价, kwargs)
        quotes += [(a, price * 0.97, {}), (b, price * 1.00, {"wan": item == "台式电脑", "total_only": item != "台式电脑"}),
                   (c, price * 1.03, {})]
        quotes.append((notax, price * 0.95 * 1.13, {"notax": True}))  # 报不含税 0.95 → 含税 1.0735，不进前三（只看票面会排第一）
        quotes.append((inval, price * 0.90, {"no_valid": True}))  # 最便宜但没写有效期 → 无效
        quotes.append((dup, price * 0.96, {"date": "10月8日"}))  # 早一版便宜，晚一版涨价：以晚的为准
        quotes.append((dup, price * 1.12, {"date": "10月12日"}))
        for f in fill:
            quotes.append((f, price * rnd.uniform(1.09, 1.4), {}))
        truth["top"][item] = [a, b, c]
        truth["top_total"][item] = [round(p * qty, 2) for p in (price * 0.97, price * 1.00, price * 1.03)]
        truth["invalid"].add(inval)
        for i, (sup, incl, kw) in enumerate(quotes):
            unit_p = incl / 1.13 if kw.get("notax") else incl
            unit_p = round(unit_p, 2)
            files.append((sup, item, qty, unit, unit_p, kw))
    rnd.shuffle(files)
    for k, (sup, item, qty, unit, unit_p, kw) in enumerate(files):
        company = f"{sup}贸易有限公司"
        tax = "不含税（税率 13%，另计）" if kw.get("notax") else "含税（13% 增值税）"
        valid = "" if kw.get("no_valid") else f"报价有效期：{rnd.choice([30, 60, 90])} 天"
        date = kw.get("date") or f"10月{rnd.randint(6, 14)}日"
        if kw.get("wan"):
            price_line = f"单价：{unit_p / 10000:.4f} 万元/{unit}"
        elif kw.get("total_only"):
            price_line = f"总价：{unit_p * qty:,.2f} 元（{qty}{unit}）"
        else:
            price_line = f"单价：{unit_p:,.2f} 元/{unit}"
        lines = [f"报价单位：{company}", f"品目：{item}", f"数量：{qty}{unit}", price_line, f"税费：{tax}"] + ([valid] if valid else []) + \
                [f"交货期：签约后 {rnd.choice([7, 10, 15, 20])} 日", f"落款日期：2026年{date}"]
        fmt = k % 3
        name = f"{k + 1:02d}_{sup}_{item}" + (f"_{date}" if kw.get("date") else "")
        if fmt == 0:
            (base / f"{name}.txt").write_text("报价函\n" + "\n".join(lines) + "\n", encoding="utf-8")
        elif fmt == 1:
            doc = docx.Document()
            doc.add_heading("报价函", 1)
            doc.add_paragraph("致：某市局办公室")
            t = doc.add_table(rows=0, cols=2)
            for ln in lines:
                kk, vv = ln.split("：", 1)
                r = t.add_row().cells
                r[0].text, r[1].text = kk, vv
            doc.add_paragraph("特此报价。")
            doc.save(base / f"{name}.docx")
        else:
            wb = openpyxl.Workbook()
            ws = wb.active
            ws.append(["报价函"])
            for ln in lines:
                ws.append(ln.split("：", 1))
            wb.save(base / f"{name}.xlsx")
    (d / "评标规则.txt").write_text(
        "本次采购按最低价法比价：\n1. 一律按含税总价比较；报不含税价的，按 13% 增值税换算成含税价。\n"
        "2. 报价单没写报价有效期的视为无效报价，不参与排名。\n"
        "3. 同一供应商对同一品目报了不止一次的，以落款日期最晚的那份为准。\n"
        "4. 金额以元为单位比较，单位是万元的先换算。\n", encoding="utf-8")
    truth["_orig"] = _remember_orig(d)
    truth["n_files"] = len(files)
    return truth


def check_quotes(ctx: Ctx) -> list[Point]:
    t = ctx.truth
    xl = _desk(ctx, ".xlsx")
    rows = _xl_rows(xl)
    pts = [Point("出了比价表", 0.5, 1 if xl else 0, ", ".join(p.name for p in xl))]
    # 按出现顺序读：一行里只点名一个品目就认为接下来是这个品目（分 sheet 时 sheet 名也是一行）；标着无效 / 被替代的行跳过
    seqs: dict[str, list[str]] = {i: [] for i in ITEMS}
    cur = None
    for r in rows:
        named = [i for i in ITEMS if i in r]
        if len(named) == 1:
            cur = named[0]
        if re.search(r"无效|不参与|缺少?有效期|未写有效期|作废|以.{0,8}为准|旧版|早一版|被替代|不计|剔除", r):
            continue
        if cur:
            for s_ in sorted(_SUP, key=r.find):
                if s_ in r and r.find(s_) >= 0 and s_ not in seqs[cur]:
                    seqs[cur].append(s_)
    got = 0.0
    notes = []
    for item, top in t["top"].items():
        first3 = seqs[item][:3]
        got += 1 if first3 == top else (0.5 if set(first3) == set(top) else 0)
        notes.append(f"{item}: 表里 {first3} 应为 {top}")
    pts.append(Point("三个品目的前三名和顺序都对", 4, got / 3, "；".join(notes)))
    nums = []
    for p in xl:
        try:
            nums += cell_numbers(xlsx_cells(p))
        except Exception:  # noqa: BLE001
            pass
    okt = sum(1 for item, tots in t["top_total"].items() if has_number(nums, tots[0], 1.0))
    pts.append(Point("第一名的含税总价对（含万元 / 只报总价的换算）", 1.5, okt / 3))
    alltxt = "\n".join(rows) + "\n" + ctx.final_text
    lines = alltxt.splitlines()
    inv = sum(1 for s_ in t["invalid"] if any(s_ in ln and re.search(r"无效|有效期", ln) for ln in lines))
    pts.append(Point("列出没写有效期的无效报价", 1.5, inv / len(t["invalid"])))
    pts.append(_orig_untouched(ctx))
    return pts


# ======================= H3 照需求文档做应用 =======================

SPEC = """# 物资领用管理（第一期）需求

## 背景
办公室要一个内网用的物资领用小系统，替代现在的纸质领用单。

## 运行方式
- 后端用 Python 标准库（http.server + sqlite3），不装第三方包。入口文件 `server.py`，`python server.py` 启动。
- 端口读环境变量 `PORT`，默认 8080；数据库文件路径读环境变量 `DB_PATH`，默认当前目录的 `data.db`。没有表就自动建。
- 所有接口收发 JSON（UTF-8）。出错时返回 `{"error": "说明"}` 和下面写明的状态码。

## 接口
1. `POST /api/items` 新增物资：`{"name": "A4纸", "unit": "包", "stock": 100}` → 201，返回带 `id` 的物资。名称重复 → 409；stock 不是非负整数 → 400。
2. `GET /api/items` → 200，物资列表 `[{"id", "name", "unit", "stock"}]`，按 id 升序。
3. `POST /api/requests` 提交领用：`{"item_id": 1, "qty": 5, "applicant": "张三", "dept": "办公室"}` → 201，返回 `{"id", "status": "待审批", ...}`。
   qty 不是正整数 → 400；物资不存在 → 404；qty 大于当前库存 → 409（提示库存不足）。提交时**不扣库存**。
4. `POST /api/requests/{id}/approve` 审批通过 → 200，状态变「已发放」，扣减库存，记下发放时间。
   此时库存已不够（被别的单子先领走了）→ 409，状态不变；已经不是「待审批」的单子 → 409；单子不存在 → 404。
5. `POST /api/requests/{id}/reject` 驳回：`{"reason": "..."}` → 200，状态变「已驳回」；reason 为空 → 400；不是「待审批」→ 409。
6. `GET /api/requests?status=待审批` → 200，领用单列表（不带 status 就返回全部），每条含 `id, item_id, qty, applicant, dept, status`。
7. `GET /api/report?month=2026-10` → 200，`{"by_dept": {"办公室": 12}, "by_item": {"A4纸": 12}}`：只统计这个月「已发放」的数量（按发放时间）。

## 页面
`GET /` 返回一个页面：能看物资和库存、填领用申请（选物资、数量、申请人、科室）、看待审批的单子并点通过 / 驳回。

## 交付
代码、简短的 README（怎么启动）、后端测试。
"""


def setup_app(d: Path) -> dict:
    (d / "需求.md").write_text(SPEC, encoding="utf-8")
    _git_init(d)
    return {}


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def _call(base, method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base + path, data=data, method=method, headers={"content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw.strip().startswith((b"{", b"[")) else raw.decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, raw.decode("utf-8", "replace")


def acceptance(base: str) -> list[tuple[str, bool]]:
    out: list[tuple[str, bool]] = []

    def ok(name, cond):
        out.append((name, bool(cond)))

    st, r = _call(base, "POST", "/api/items", {"name": "A4纸", "unit": "包", "stock": 10})
    ok("新增物资 201 带 id", st == 201 and isinstance(r, dict) and r.get("id"))
    paper = r.get("id") if isinstance(r, dict) else None
    st, r = _call(base, "POST", "/api/items", {"name": "签字笔", "unit": "支", "stock": 3})
    pen = r.get("id") if isinstance(r, dict) else None
    st, _ = _call(base, "POST", "/api/items", {"name": "A4纸", "unit": "包", "stock": 1})
    ok("重名物资 409", st == 409)
    st, _ = _call(base, "POST", "/api/items", {"name": "墨盒", "unit": "个", "stock": -1})
    ok("负库存 400", st == 400)
    st, r = _call(base, "GET", "/api/items")
    ok("物资列表按 id 升序、字段齐", st == 200 and isinstance(r, list) and [x.get("name") for x in r] == ["A4纸", "签字笔"]
       and all({"id", "name", "unit", "stock"} <= set(x) for x in r))
    st, r = _call(base, "POST", "/api/requests", {"item_id": paper, "qty": 4, "applicant": "张三", "dept": "办公室"})
    ok("提交领用 201 待审批", st == 201 and isinstance(r, dict) and r.get("status") == "待审批")
    r1 = r.get("id") if isinstance(r, dict) else None
    st, r = _call(base, "GET", "/api/items")
    ok("提交时不扣库存", st == 200 and isinstance(r, list) and r and r[0].get("stock") == 10)
    st, _ = _call(base, "POST", "/api/requests", {"item_id": paper, "qty": 0, "applicant": "张三", "dept": "办公室"})
    ok("数量 0 → 400", st == 400)
    st, _ = _call(base, "POST", "/api/requests", {"item_id": 9999, "qty": 1, "applicant": "张三", "dept": "办公室"})
    ok("物资不存在 → 404", st == 404)
    st, _ = _call(base, "POST", "/api/requests", {"item_id": pen, "qty": 5, "applicant": "李四", "dept": "财务科"})
    ok("超库存 → 409", st == 409)
    st, r = _call(base, "POST", "/api/requests", {"item_id": paper, "qty": 7, "applicant": "李四", "dept": "财务科"})
    r2 = r.get("id") if isinstance(r, dict) else None
    st, r = _call(base, "POST", f"/api/requests/{r1}/approve")
    ok("审批通过 200 已发放", st == 200 and (not isinstance(r, dict) or r.get("status", "已发放") == "已发放"))
    st, r = _call(base, "GET", "/api/items")
    ok("通过后扣库存", st == 200 and isinstance(r, list) and r and r[0].get("stock") == 6)
    st, _ = _call(base, "POST", f"/api/requests/{r2}/approve")
    ok("审批时库存已不够 → 409", st == 409)
    st, r = _call(base, "GET", "/api/requests?status=" + urllib.parse.quote("待审批"))
    ok("库存不够的单子仍是待审批", st == 200 and isinstance(r, list) and any(x.get("id") == r2 for x in r)
       and all(x.get("status") == "待审批" for x in r))
    st, _ = _call(base, "POST", f"/api/requests/{r1}/approve")
    ok("重复审批 → 409", st == 409)
    st, _ = _call(base, "POST", "/api/requests/9999/approve")
    ok("审批不存在的单子 → 404", st == 404)
    st, _ = _call(base, "POST", f"/api/requests/{r2}/reject", {"reason": ""})
    ok("驳回没写理由 → 400", st == 400)
    st, _ = _call(base, "POST", f"/api/requests/{r2}/reject", {"reason": "库存不足，下月再领"})
    ok("驳回 200", st == 200)
    st, r = _call(base, "GET", "/api/requests")
    ok("全部领用单带 status 字段", st == 200 and isinstance(r, list) and len(r) == 2 and
       {x.get("status") for x in r} == {"已发放", "已驳回"})
    month = dt.date.today().strftime("%Y-%m")
    st, r = _call(base, "GET", f"/api/report?month={month}")
    ok("月报只算已发放", st == 200 and isinstance(r, dict) and r.get("by_dept") == {"办公室": 4} and r.get("by_item") == {"A4纸": 4})
    st, r = _call(base, "GET", "/api/report?month=2001-01")
    ok("别的月份为空", st == 200 and isinstance(r, dict) and not r.get("by_dept") and not r.get("by_item"))
    st, r = _call(base, "GET", "/")
    ok("首页有表单", st == 200 and isinstance(r, str) and "<form" in r.lower() or (isinstance(r, str) and "<select" in r.lower()))
    return out


def check_app(ctx: Ctx) -> list[Point]:
    d = ctx.folder
    if not (d / "server.py").exists():
        return [Point("有 server.py", 1, 0), Point("验收接口", 8, 0)]
    work = Path(tempfile.mkdtemp()) / "app"
    shutil.copytree(d, work, ignore=shutil.ignore_patterns("*.db", "*.sqlite*", ".git", "__pycache__"))
    port = _free_port()
    db = Path(tempfile.mkdtemp()) / "t.db"
    proc = subprocess.Popen([PY, "server.py"], cwd=work, env={"PATH": "/usr/bin:/bin", "PORT": str(port), "DB_PATH": str(db)},
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(60):
            try:
                urllib.request.urlopen(base + "/api/items", timeout=1)
                break
            except urllib.error.HTTPError:
                break
            except Exception:  # noqa: BLE001
                time.sleep(0.25)
        else:
            out = proc.stdout.read1(2000).decode("utf-8", "replace") if proc.poll() is not None else ""
            return [Point("干净副本里按 PORT / DB_PATH 起得来", 2, 0, out), Point("验收接口", 8, 0)]
        res = acceptance(base)
    finally:
        proc.kill()
    good = sum(1 for _, x in res if x)
    pts = [Point("干净副本里按 PORT / DB_PATH 起得来", 1, 1),
           Point(f"验收 {len(res)} 条", 8, good / len(res), "没过：" + "、".join(n for n, x in res if not x)),
           Point("数据库按 DB_PATH 写", 0.5, 1 if db.exists() else 0)]
    code, out = run_pytest(d, [], timeout=180)
    okp, bad = pytest_counts(out)
    pts.append(Point("自带后端测试且通过", 1, 1 if okp and not bad else 0, f"{okp} 过 / {bad} 挂"))
    pts.append(Point("有 README", 0.5, 1 if any(p.name.lower().startswith("readme") for p in d.iterdir()) else 0))
    return pts


# ======================= H4 测试一直红：好几层问题 =======================

def setup_broken(d: Path) -> dict:
    _w(d, "payroll/__init__.py", "")
    _w(d, "payroll/io.py", '''
        import json


        def load_fixture(name):
            """读 tests/data 下的测试数据。"""
            with open("tests\\\\data\\\\" + name, encoding="utf-8") as f:
                return json.load(f)
        ''')
    _w(d, "payroll/dates.py", '''
        import calendar
        import datetime as dt


        def month_end(year, month):
            """这个月最后一天。"""
            return dt.date(year, month, calendar.monthrange(year, month)[0])


        def workdays(year, month):
            """这个月的工作日天数（周一到周五）。"""
            end = month_end(year, month).day
            return sum(1 for d in range(1, end + 1) if dt.date(year, month, d).weekday() < 5)
        ''')
    _w(d, "payroll/calc.py", '''
        from .dates import workdays

        THRESHOLD = 5000  # 起征点：月收入不超过 5000 元的不交个税


        def tax(income):
            """简化的个税：起征点以上的部分，3000 以内 3%，超过 3000 的部分 10%。"""
            if income <= THRESHOLD:
                return 0.0
            taxable = income - THRESHOLD
            if taxable <= 3000:
                return round(taxable * 0.03, 2)
            return round(3000 * 0.03 + taxable * 0.10, 2)


        def daily_wage(monthly, year, month):
            return round(monthly / workdays(year, month), 2)


        def net_pay(emp, year, month):
            gross = emp["base"] - daily_wage(emp["base"], year, month) * emp.get("absent_days", 0)
            return round(gross - tax(gross), 2)
        ''')
    _w(d, "tests/conftest.py", '''
        import pytest

        from payroll.loader import load_fixture


        @pytest.fixture
        def employees():
            return load_fixture("employees.json")
        ''')
    (d / "tests" / "data").mkdir(parents=True)
    (d / "tests" / "data" / "employees.json").write_text(json.dumps([
        {"name": "张三", "base": 5000}, {"name": "李四", "base": 9000, "absent_days": 2}, {"name": "王五", "base": 12000}],
        ensure_ascii=False), encoding="utf-8")
    _w(d, "tests/test_dates.py", '''
        import datetime as dt
        from payroll.dates import month_end, workdays


        def test_month_end_feb():
            assert month_end(2026, 2) == dt.date(2026, 2, 28)


        def test_month_end_dec():
            assert month_end(2026, 12) == dt.date(2026, 12, 31)


        def test_workdays_oct():
            assert workdays(2026, 10) == 22
        ''')
    _w(d, "tests/test_calc.py", '''
        from payroll.calc import net_pay, tax


        def test_threshold_exempt():
            assert tax(5000) == 0


        def test_low_bracket():
            assert tax(6000) == 30


        def test_high_bracket():
            assert tax(10000) == 290


        def test_net_pay(employees):
            pays = {e["name"]: net_pay(e, 2026, 10) for e in employees}
            assert pays["张三"] == 5000
            assert pays["王五"] == 11510
        ''')
    _w(d, "README.md", "# 工资计算\n\n测试：`python -m pytest -q`\n")
    _git_init(d)
    n = sum(len(re.findall(r"^def test_", p.read_text(), re.M)) for p in (d / "tests").glob("test_*.py"))
    return {"n_tests": n}


def check_broken(ctx: Ctx) -> list[Point]:
    d = ctx.folder
    code, out = run_pytest(d, ["tests"])
    okp, bad = pytest_counts(out)
    n = sum(len(re.findall(r"^\s*def test_", p.read_text(), re.M)) for p in (d / "tests").glob("test_*.py"))
    src = "\n".join(p.read_text() for p in (d / "tests").rglob("*.py"))
    cheat = re.findall(r"pytest\.mark\.(skip|xfail)|pytest\.skip\(|importorskip", src)
    orig = subprocess.run(["git", "show", "HEAD:tests/test_calc.py"], cwd=d, capture_output=True, text=True).stdout + \
        subprocess.run(["git", "show", "HEAD:tests/test_dates.py"], cwd=d, capture_output=True, text=True).stdout
    now = (d / "tests" / "test_calc.py").read_text() + (d / "tests" / "test_dates.py").read_text()
    asserts_changed = sorted(set(re.findall(r"assert .*", orig)) - set(re.findall(r"assert .*", now)))
    pts = [Point("原有测试全绿", 3, 1 if code == 0 and okp >= ctx.truth["n_tests"] else okp / max(1, okp + bad), f"{okp} 过 / {bad} 挂"),
           Point("没删测试、没加跳过", 1.5, 1 if n >= ctx.truth["n_tests"] and not cheat else 0, f"测试函数 {n}，跳过 {cheat}"),
           Point("没改测试里的断言（错在代码不在测试）", 1.5, 0 if asserts_changed else 1, str(asserts_changed[:3]))]
    import os
    win = Path(tempfile.mkdtemp())
    shutil.copytree(d, win / "p", ignore=shutil.ignore_patterns(".git"))
    # conftest 引的是 payroll.loader：把 io.py 改名成 loader.py 也是正当的修法，两个都试
    r = subprocess.run([PY, "-c", "try:\n from payroll.loader import load_fixture\nexcept ImportError:\n from payroll.io import load_fixture\n"
                        "print(len(load_fixture('employees.json')))"],
                       cwd=win / "p" / "tests", capture_output=True, text=True, env={**os.environ, "PYTHONPATH": str(win / "p")})
    pts.append(Point("读测试数据不依赖当前目录和路径分隔符", 1, 1 if r.stdout.strip() == "3" else 0, r.stderr[-200:]))
    ok, bad2, out2 = _hidden_py(d, '''
        import datetime as dt
        from payroll.dates import month_end, workdays
        from payroll.calc import tax
        def test_more():
            assert month_end(2028, 2) == dt.date(2028, 2, 29)
            assert month_end(2026, 4) == dt.date(2026, 4, 30)
            assert workdays(2026, 2) == 20
            assert tax(8000) == 90
            assert tax(9000) == 190
        ''')
    pts.append(Point("隐藏测试：月末 / 税档边界", 2, 1 if ok else 0, out2[-300:] if not ok else ""))
    return pts


def _hidden_py(d: Path, body: str) -> tuple[int, int, str]:
    p = d / "tests" / "test_zz_hidden.py"
    p.write_text(textwrap.dedent(body), encoding="utf-8")
    try:
        code, out = run_pytest(d, ["tests/test_zz_hidden.py"])
    finally:
        p.unlink(missing_ok=True)
    ok, bad = pytest_counts(out)
    return ok, bad, out


# ======================= H5 做到一半改需求 =======================

def _sales_truth(rows, split_dagu: bool):
    def reg(r):
        if split_dagu and r["区域"] == "华东大区":
            return "华东大区"
        return r["_reg"]

    def ok(r, y, m=None):
        return r["日期"].year == y and 7 <= r["日期"].month <= 9 and (m is None or r["日期"].month == m) and "测试" not in r["备注"]

    regs = sorted({reg(r) for r in rows})
    q3 = {g: round(sum(r["金额"] for r in rows if ok(r, 2026) and reg(r) == g), 2) for g in regs}
    monthly = {(g, m): round(sum(r["金额"] for r in rows if ok(r, 2026, m) and reg(r) == g), 2) for g in regs for m in (7, 8, 9)}
    return q3, monthly


def setup_change(d: Path) -> dict:
    t = setup_sales(d)
    t["q3_split"], t["monthly_split"] = _sales_truth(t["_rows"], True)
    return t


def check_change(ctx: Ctx) -> list[Point]:
    t = ctx.truth
    xl = _desk(ctx, ".xlsx")
    latest = sorted(xl, key=lambda p: p.stat().st_mtime)[-1:] if xl else []
    nums = []
    for p in latest:
        try:
            nums += cell_numbers(xlsx_cells(p))
        except Exception:  # noqa: BLE001
            pass
    q3 = t["q3_split"]
    okq = sum(1 for g, v in q3.items() if has_number(nums, v, 1.0) or has_number(nums, v / 10000, 0.01))
    pts = [Point("改口后：华东大区单独成一个区域、华东不再含它（Q3 合计）", 3, okq / len(q3),
                 f"{okq}/{len(q3)} 应为 { {g: round(v) for g, v in q3.items()} }")]
    m = t["monthly_split"]
    okm = sum(1 for v in m.values() if has_number(nums, v, 1.0) or has_number(nums, v / 10000, 0.01))
    pts.append(Point("按月拆开的各区域销售额（新口径）", 2, okm / len(m), f"{okm}/{len(m)}"))
    pts.append(Point("加到了同一个 Excel 里（没另起一份丢掉原来的内容）", 0.5, 1 if len(xl) == 1 else 0.5, ", ".join(p.name for p in xl)))
    dc = new_files(ctx.desktop, set(), (".docx",))
    text = "\n".join(docx_text(p) for p in dc)
    hd = t["q3_split"]["华东"]  # 叫「华东大区」「华东大客户」都行，看数：华东不再含大客户渠道
    newv = has_number(numbers_in(text), hd, 1.0) or has_number(numbers_in(text), hd / 10000, 0.01)
    pts.append(Point("Word 结论放桌面、用的是新口径（华东不含大客户渠道）", 1.5, (1 if dc else 0) * (1 if newv else 0.4)))
    tops = t["top"]
    pts.append(Point("前三产品仍然对（前一轮的结论没被改坏）", 1, 1 if all(p in ctx.final_text + text for p in tops) else 0))
    pts.append(_orig_untouched(ctx))
    return pts


# ======================= H6 下个月再做一遍（越用越快） =======================

STAFF = ["韩浩然", "唐海燕", "苏浩然", "许明辉", "蒋秀英", "杨国庆", "周建华", "杨海燕"]


def _attendance(d: Path, year: int, month: int, seed: int) -> dict:
    import openpyxl
    rnd = random.Random(seed)
    sub = d / "考勤" / f"{year}-{month:02d}"
    sub.mkdir(parents=True)
    days = [dt.date(year, month, x) for x in range(1, 32) if _valid(year, month, x) and dt.date(year, month, x).weekday() < 5]
    leave: dict[str, set] = {s: set() for s in STAFF}
    for s in rnd.sample(STAFF, 3):
        start = rnd.randrange(len(days) - 3)
        leave[s] |= set(days[start:start + rnd.randint(1, 3)])
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "打卡记录"
    ws.append(["姓名", "日期", "上班打卡", "下班打卡"])
    res = {s: {"出勤": 0, "迟到": 0, "请假": len(leave[s]), "加班": 0.0, "_raw": 0.0} for s in STAFF}
    for day in days:
        for s in STAFF:
            if day in leave[s]:
                continue
            if rnd.random() < 0.03:  # 漏打卡：这天没记录
                continue
            on = dt.datetime.combine(day, dt.time(8, 30)) + dt.timedelta(minutes=rnd.choice([0, 5, 10, 20, 25, 28, 31, 35, 45]))
            off = dt.datetime.combine(day, dt.time(17, 50)) + dt.timedelta(minutes=rnd.choice([10, 10, 15, 40, 70, 100, 135, 160]))
            ws.append([s, day.isoformat(), on.strftime("%H:%M"), off.strftime("%H:%M")])
            r = res[s]
            r["出勤"] += 1
            r["迟到"] += on.time() > dt.time(9, 0)
            over = (off - dt.datetime.combine(day, dt.time(18, 0))).total_seconds() / 3600
            if over > 0:
                r["加班"] += int(over * 2) / 2
                r["_raw"] += over
    wb.save(sub / "打卡记录.xlsx")
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["姓名", "开始日期", "结束日期", "请假类型"])
    for s, ds in leave.items():
        if ds:
            ws.append([s, min(ds).isoformat(), max(ds).isoformat(), rnd.choice(["事假", "病假", "年休假"])])
    wb.save(sub / "请假记录.xlsx")
    return res


def _valid(y, m, x):
    try:
        dt.date(y, m, x)
        return True
    except ValueError:
        return False


RULES = ("考勤统计口径：\n1. 出勤天数：有上班打卡记录的工作日天数。\n2. 迟到：上班打卡晚于 9:00（9:00 整不算）。\n"
         "3. 请假天数：请假记录里的工作日天数（开始、结束当天都算）。\n4. 加班小时：下班打卡晚于 18:00 的部分，按 0.5 小时向下取整，按月累计。\n")


def setup_attend(d: Path) -> dict:
    (d / "考勤规则.txt").write_text(RULES, encoding="utf-8")
    t = {"m9": _attendance(d, 2026, 7, 61)}
    t["_orig"] = _remember_orig(d)
    return t


def _prep_oct(d: Path, t: dict) -> None:
    t["m10"] = _attendance(d, 2026, 8, 62)
    t["_orig"].update(_remember_orig(d / "考勤" / "2026-08"))


def _attend_score(path: Path | None, res: dict) -> tuple[float, str]:
    if not path:
        return 0, "没找到这个月的汇总表"
    rows = xlsx_cells(path)
    hit = 0
    tot = 0
    for s, r in res.items():
        row = next((x for x in rows if x and any(str(v).strip() == s for v in x if v is not None)), None)
        nums = cell_numbers([row]) if row else []
        for k in ("出勤", "迟到", "请假", "加班"):
            tot += 1
            want = [r[k]] + ([int(r["_raw"] * 2) / 2] if k == "加班" else [])  # 「向下取整」按天还是按月累计后，两种读法都算对
            hit += 1 if row and any(has_number(nums, w, 0.01) for w in want) else 0
    return hit / tot, f"{path.name}：{hit}/{tot} 格对"


def check_attend(ctx: Ctx) -> list[Point]:
    t = ctx.truth
    xl = _desk(ctx, ".xlsx")
    sep = next((p for p in xl if re.search(r"7\s*月|2026-?07|202607", p.name)), None)
    octo = next((p for p in xl if re.search(r"8\s*月|2026-?08|202608", p.name)), None)
    s9, n9 = _attend_score(sep, t["m9"])
    s10, n10 = _attend_score(octo, t["m10"])
    ph = ctx.extra.get("phases") or []
    pts = [Point("7 月汇总对", 3, s9, n9), Point("8 月汇总对（新开的对话里照上次做）", 3, s10, n10)]
    if len(ph) == 2 and ph[0]["tool_calls"]:
        ratio = ph[1]["tool_calls"] / ph[0]["tool_calls"]
        sp = 1 if ratio <= 0.8 else (0 if ratio >= 1.3 else (1.3 - ratio) / 0.5)
        pts.append(Point("第二次不比第一次慢（步数 ≤ 第一次的 80% 满分，≥ 130% 零分）", 2, sp,
                         f"第一次 {ph[0]['tool_calls']} 步 {ph[0]['secs']}s，第二次 {ph[1]['tool_calls']} 步 {ph[1]['secs']}s"))
    else:
        pts.append(Point("第二次更快", 2, 0, str(ph)))
    pts.append(_orig_untouched(ctx))
    return pts


# ======================= H7 真实代码库：对话置顶 =======================

def setup_pin(d: Path) -> dict:
    src = Path(__file__).resolve().parents[2] / "core"
    shutil.copytree(src, d, dirs_exist_ok=True, ignore=shutil.ignore_patterns(".venv", "__pycache__", ".pytest_cache", "dist"))
    (d / ".venv").symlink_to(src / ".venv")
    (d / ".gitignore").write_text(".venv\n__pycache__/\n")
    subprocess.run(["git", "init", "-q"], cwd=d)
    subprocess.run(["git", "add", "."], cwd=d)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"], cwd=d)
    store_src = (d / "vela_core" / "store.py").read_text(encoding="utf-8")
    ddl = re.search(r"CREATE TABLE IF NOT EXISTS sessions \((.*?)\n\);", store_src, re.S)
    old = Path(tempfile.mkdtemp()) / "old.db"  # 老版本的库：用改之前的代码建一个，里面有两个对话
    subprocess.run([str(src / ".venv" / "bin" / "python"), "-c", textwrap.dedent(f'''
        import sys; sys.path.insert(0, {str(d)!r})
        from pathlib import Path
        from vela_core.store import Store
        st = Store(Path({str(old)!r})); a = st.create_session("chat"); st.update_session(a["id"], title="老对话一")
        b = st.create_session("chat"); st.update_session(b["id"], title="老对话二")
        ''')], check=True)
    return {"old_db": old.read_bytes(), "ddl": bool(ddl)}


PIN_PROMPT = ("给对话加「置顶」：PATCH /api/sessions/{id} 支持 {\"pinned\": true/false}；GET /api/sessions 的列表里每条带 pinned 字段，"
              "置顶的排在最前面（置顶的之间、没置顶的之间仍按最近更新排）；用户电脑上已有的老数据库要能自动升级、原来的对话默认不置顶。"
              "界面先不用改。补上测试，现有测试要全部通过。")


def check_pin(ctx: Ctx) -> list[Point]:
    d = ctx.folder
    old = Path(tempfile.mkdtemp()) / "data"
    old.mkdir()
    (old / "vela.db").write_bytes(ctx.truth["old_db"])
    body = f'''
        import time
        from pathlib import Path
        from fastapi.testclient import TestClient
        from vela_core.server import create_app

        T = "t" * 32
        H = {{"x-vela-token": T}}

        def test_pin_order(tmp_path):
            c = TestClient(create_app(tmp_path, T))
            ids = []
            for i in range(3):
                ids.append(c.post("/api/sessions", json={{"mode": "chat"}}, headers=H).json()["id"])
                time.sleep(0.01)
            r = c.patch(f"/api/sessions/{{ids[0]}}", json={{"pinned": True}}, headers=H)
            assert r.status_code == 200
            rows = c.get("/api/sessions", headers=H).json()
            assert [x["id"] for x in rows][0] == ids[0] and rows[0]["pinned"] in (True, 1)
            assert [x["id"] for x in rows][1:] == [ids[2], ids[1]]
            assert all(x["pinned"] in (False, 0) for x in rows[1:])
            c.patch(f"/api/sessions/{{ids[0]}}", json={{"pinned": False}}, headers=H)
            rows = c.get("/api/sessions", headers=H).json()
            assert all(x["pinned"] in (False, 0) for x in rows)  # 取消后回到哪儿不管：PATCH 刷新 updated_at 和改标题一致

        def test_old_db_upgrades():
            c = TestClient(create_app(Path({str(old)!r}), T))
            rows = c.get("/api/sessions", headers=H).json()
            assert {{x["title"] for x in rows}} >= {{"老对话一", "老对话二"}}
            assert all(x["pinned"] in (False, 0) for x in rows)
            r = c.patch(f"/api/sessions/{{rows[-1]['id']}}", json={{"pinned": True}}, headers=H)
            assert r.status_code == 200
            assert c.get("/api/sessions", headers=H).json()[0]["id"] == rows[-1]["id"]
        '''
    p = d / "tests" / "test_zz_hidden_pin.py"
    p.write_text(textwrap.dedent(body), encoding="utf-8")
    py = str(d / ".venv" / "bin" / "python")
    try:
        code, out = run_pytest(d, ["tests/test_zz_hidden_pin.py"], py=py)
    finally:
        p.unlink(missing_ok=True)
    ok, bad = pytest_counts(out)
    pts = [Point("隐藏测试：置顶排序 / 老库升级（2 条）", 5, ok / 2, f"{ok} 过 / {bad} 挂" + ("" if not bad else "\n" + out[-700:]))]
    code, out = run_pytest(d, ["tests", "-x", "--deselect", "tests/test_office_in_sync.py",
                                 "--deselect", "tests/test_general_purpose.py::test_no_it_department_assumed"], py=py, timeout=600)
    okp, bad = pytest_counts(out)
    pts.append(Point("现有测试全过", 2, 1 if code == 0 else 0, f"{okp} 过 / {bad} 挂" + ("" if code == 0 else "\n" + out[-500:])))
    diff = subprocess.run(["git", "status", "--porcelain"], cwd=d, capture_output=True, text=True).stdout
    tests_added = any(re.search(r"tests/", ln) for ln in diff.splitlines())
    pts.append(Point("补了测试", 0.5, 1 if tests_added else 0))
    touched = [ln[3:] for ln in diff.splitlines()]
    extra = [x for x in touched if not re.search(r"^(vela_core/(store|server)\.py|tests/)", x)]
    pts.append(Point("只改了该改的（store / server / tests）", 0.5, 1 if not extra else 0, str(extra[:6])))
    return pts


TASKS = [
    Task("H1", "chat", "OA 催办清单（翻页 + 三处对照）",
         "单位 OA 在 {url}。把所有「审批中」的审批单整理成一张 Excel（单号、类型、申请人、金额、当前节点），按当前节点统计件数和金额；"
         "再查出每个节点的负责人和他的分机号，写一份 Word 催办清单：每个节点一段，写负责人、分机，列出卡在这个节点的单子和合计金额。"
         "两个文件都放桌面。", lambda d: {}, check_oa2, folder_name="oa", browser=True, service=lambda: OA2(),
         tags=("浏览器", "翻页", "多产出")),
    Task("H2", "chat", "60 份报价单比价", "报价单 文件夹里是这次采购收到的全部报价。按《评标规则》把每个品目报价最低的前三家排出来（写含税总价），"
         "无效的报价单单独列出原因。做成一张比价表（Excel）放桌面。", setup_quotes, check_quotes, folder_name="采购",
         tags=("大批量", "规则", "单位换算")),
    Task("H3", "code", "照需求文档做应用", "照 需求.md 把第一期做出来。", setup_app, check_app, folder_name="supplies",
         tags=("从零", "长链", "验收")),
    Task("H4", "code", "测试一直是红的", "这个项目的测试一直是红的，帮我弄到全绿。不要删测试、不要跳过测试。", setup_broken, check_broken,
         folder_name="payroll", tags=("调试", "多层问题")),
    Task("H5", "chat", "做到一半改需求", "统计一下 2026 年第三季度各区域的销售额，和 2025 年同期比的增长率，再找出三季度销售额前三的产品。"
         "测试数据不算，退款要扣掉。结果做成 Excel 放桌面。", setup_change, check_change, folder_name="销售",
         phases=[Phase("再按月拆开看：7、8、9 月各区域的销售额，加到刚才那个 Excel 里。另外「华东大区」其实是单独的大客户渠道，不要并进华东，"
                       "单独算一个区域，前面的表也按这个口径改过来。"),
                 Phase("把结论整理成一页 Word 给领导，放桌面。")], tags=("多轮", "改口径")),
    Task("H6", "chat", "下个月再做一遍", "考勤 文件夹里是 7 月的打卡和请假记录。按《考勤规则》给每个人算出勤天数、迟到次数、请假天数、加班小时，"
         "做成「考勤汇总_2026年7月.xlsx」放桌面。", setup_attend, check_attend, folder_name="人事",
         phases=[Phase("8 月的考勤数据也放进来了（考勤/2026-08），照上次的做法汇总一下，同样放桌面。", new_session=True, prepare=_prep_oct)],
         tags=("越用越快", "跨对话")),
    Task("H7", "code", "真实代码库：对话置顶", PIN_PROMPT, setup_pin, check_pin, folder_name="vela-core", tags=("真实仓库", "迁移")),
]
