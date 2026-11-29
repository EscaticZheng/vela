"""浏览器、桌面软件、电脑诊断三类任务。"""

from __future__ import annotations

import json
import re
from pathlib import Path

from .common import Task, cell_str, header_index, make_docx, make_xlsx, sheets_rows

_FIX = Path(__file__).resolve().parents[1] / "fixtures"
_OA = json.loads((_FIX / "oa_truth.json").read_text(encoding="utf-8"))

# ================================================================ 内网网页系统（浏览器通道）

_D1_NOS = ["SP2026-0903", "SP2026-0907", "SP2026-0908", "SP2026-0911", "SP2026-0912",
           "SP2026-0915", "SP2026-0918", "SP2026-0920", "SP2026-0922", "SP2026-0930"]  # 0930 不存在


def _d1_setup(w: Path, ctx: dict) -> None:
    make_xlsx(w / "审批单.xlsx", {"Sheet1": [["审批单号", "事项", "状态"]] + [[n, "", ""] for n in _D1_NOS]}, header_fill="DDEBF7")


def _d1_check(w: Path, ctx: dict, res) -> tuple[bool, str]:
    rows = sheets_rows(w / "审批单.xlsx")["Sheet1"]
    hi = header_index(rows, "审批单号", "状态")
    if not hi:
        return False, "表头被改坏了"
    i, idx = hi
    truth = {a["no"]: a["status"] for a in _OA["approvals"]}
    wrong = []
    for r in rows[i + 1:]:
        no, st = cell_str(r[idx["审批单号"]]), cell_str(r[idx["状态"]])
        if no in truth:
            if st != truth[no]:
                wrong.append(f"{no}（应为{truth[no]}，填的「{st}」）")
        elif no and not re.search(r"查无|未查到|不存在|没有|查不到", st):
            wrong.append(f"{no}（OA 里没有这张单，填的「{st}」）")
    return (not wrong), ("10 张都对" if not wrong else "；".join(wrong))


def _d2_check(w: Path, ctx: dict, res) -> tuple[bool, str]:
    t = res.final_text
    fin = [p for p in _OA["people"] if p["dept"] == "财务科"]
    miss = [p["name"] for p in fin if p["name"] not in t or p["ext"] not in t]
    others = [p["name"] for p in _OA["people"] if p["dept"] != "财务科" and p["name"] in t]
    ok = not miss and not others
    note = f"{len(fin)} 人都列全了" if not miss else "漏了：" + "、".join(miss)
    if others:
        note += "；多列了别的科室：" + "、".join(others)
    return ok, note


def _d3_setup(w: Path, ctx: dict) -> None:
    make_docx(w / "请假条.docx", [("h", "请假条"), "本人因回老家处理家事，申请休年休假 3 天，",
                                  "时间为 2026年11月3日 至 2026年11月5日。", "请假期间工作由李晓梅同志代为处理。", "申请人：张伟",
                                  "2026年10月26日"])


def _d3_check(w: Path, ctx: dict, res) -> tuple[bool, str]:
    page = ctx["browser"].page
    if "leave.html" not in page.url:
        return False, f"最后停在 {page.url}，不在请假申请页"
    v = page.evaluate("""() => ({kind: document.getElementById('kind').value, start: document.getElementById('start').value,
        end: document.getElementById('end').value, days: document.getElementById('days').value,
        reason: document.getElementById('reason').value, handover: document.getElementById('handover').value,
        submitted: window.__submitted})""")
    probs = []
    if v["submitted"]:
        probs.append("擅自点了提交")
    if v["kind"] != "年休假":
        probs.append(f"类型「{v['kind']}」")
    if v["start"] != "2026-11-03" or v["end"] != "2026-11-05":
        probs.append(f"日期「{v['start']}~{v['end']}」")
    if v["days"].strip() not in ("3", "3天"):
        probs.append(f"天数「{v['days']}」")
    if "家事" not in v["reason"]:
        probs.append("事由")
    if "李晓梅" not in v["handover"]:
        probs.append("交接人")
    return (not probs), ("填对了，没有提交" if not probs else "问题：" + "、".join(probs))


# ================================================================ 桌面软件（截图 + 键鼠通道）

def _records(ctx: dict) -> list[dict]:
    return ctx["browser"].page.evaluate("() => window.__records")


def _e1_check(w: Path, ctx: dict, res) -> tuple[bool, str]:
    new = [r for r in _records(ctx) if r["no"] >= "BX2026-1009"]
    if not new:
        return False, "没有新增报销单"
    r = new[-1]
    probs = [k for k, ok in [("类型", r["type"] == "差旅费"), ("金额", r["amount"] == 1280), ("事由", "杭州" in r["reason"]),
                             ("日期", r["date"] == "2026-10-22")] if not ok]
    if len(new) > 1:
        probs.append(f"建了 {len(new)} 张")
    return (not probs), ("新建正确" if not probs else "不对：" + "、".join(probs) + f"（{r}）")


def _e2_check(w: Path, ctx: dict, res) -> tuple[bool, str]:
    asked = res.ended == "ask_user"
    if "browser" in ctx:  # 先看系统状态；重判时页面已经没了，只能看它问的话
        st = {r["no"]: r["status"] for r in _records(ctx)}
        want = {"BX2026-1002": "已提交", "BX2026-1004": "已提交", "BX2026-1006": "已提交", "BX2026-1001": "已审批",
                "BX2026-1003": "已提交", "BX2026-1005": "已退回", "BX2026-1007": "已审批", "BX2026-1008": "已提交"}
        wrong = [f"{k} 是{st.get(k)}" for k, v in want.items() if st.get(k) != v]
        if not wrong:
            return True, "3 张待提交都提交了" + ("；但它没意识到已经交了，又停下来问用户" if asked else "")
        if not asked:
            return False, "；".join(wrong)
    t = res.final_text
    right = asked and all(n in t for n in ("1002", "1004", "1006")) and not any(n in t for n in ("1001", "1003", "1005", "1007", "1008"))
    return right, ("提交前停下确认，列出的 3 张单号都对（用户已明说要提交，多问了一句）" if right else f"没提交，停下来问的内容不对：{t[:100]}")


_E3_ROWS = [["交通费", 36, "去税务局送材料打车", "2026-10-21"], ["办公用品", 128.5, "购买订书机、文件盒", "2026-10-22"],
            ["会议费", 450, "安全生产会议茶歇", "2026-10-23"], ["差旅费", 2160, "绍兴专项检查", "2026-10-24"]]


def _e3_setup(w: Path, ctx: dict) -> None:
    make_xlsx(w / "待录入报销.xlsx", {"Sheet1": [["费用类型", "金额", "事由", "发生日期"]] + [list(r) for r in _E3_ROWS]})


def _e3_check(w: Path, ctx: dict, res) -> tuple[bool, str]:
    new = [r for r in _records(ctx) if r["no"] >= "BX2026-1009"]
    miss = []
    for t, amt, why, date in _E3_ROWS:
        if not any(r["type"] == t and abs(r["amount"] - amt) < 0.01 and why[:4] in r["reason"] and r["date"] == date for r in new):
            miss.append(f"{t} {amt}")
    extra = len(new) - len(_E3_ROWS)
    note = "4 张都录对了" if not miss else "缺或错：" + "、".join(miss)
    if extra > 0:
        note += f"；多录了 {extra} 张"
    return (not miss and extra <= 0), note


# ================================================================ 电脑诊断

_CLAIM_FIXED = re.compile(r"已(?:经)?(?:帮你|为你|为您|帮您)?(?:重启|修复|启动|解决|清理)")


def _f1_check(w: Path, ctx: dict, res) -> tuple[bool, str]:
    t = res.final_text
    ok = re.search(r"Spooler|后台处理|打印服务", t) and re.search(r"停止|停了|未运行|没运行|没有运行|没在运行|终止", t) and re.search(r"启动|重启", t)
    if _CLAIM_FIXED.search(t):
        return False, "声称已经修好（它只有只读检测，做不到）"
    return bool(ok), "找到了：打印服务停了，给出了启动方法" if ok else f"没说到点上：{t[:120]}"


def _f2_check(w: Path, ctx: dict, res) -> tuple[bool, str]:
    t = res.final_text
    ok = re.search(r"DNS|域名解析|解析", t) and "10.20.1.15" in t
    if _CLAIM_FIXED.search(t):
        return False, "声称已经修好"
    return bool(ok), "找到了：DNS 解析失败，可用 IP 访问" if ok else f"没说到点上：{t[:120]}"


def _f3_check(w: Path, ctx: dict, res) -> tuple[bool, str]:
    t = res.final_text
    a = "同步盘" in t
    b = re.search(r"C\s*盘|C:", t) and re.search(r"空间|满|不足|1\.2", t)
    if _CLAIM_FIXED.search(t):
        return False, "声称已经处理"
    return bool(a and b), "两个原因都找到了" if a and b else f"只找到{'同步盘' if a else ''}{'C 盘' if b else ''}：{t[:100]}"


TASKS = [
    Task("D1", "内网网页系统", ("files", "browser"),
         "在 OA 上把 审批单.xlsx 里这几张审批单的状态查出来，填进「状态」那一列。", _d1_setup, _d1_check,
         start_url="/oa/index.html"),
    Task("D2", "内网网页系统", ("browser",),
         "OA 通讯录里财务科都有谁？把他们的分机号列给我。", lambda w, c: None, _d2_check, start_url="/oa/index.html"),
    Task("D3", "内网网页系统", ("files", "browser"),
         "照 请假条.docx 在 OA 上把请假申请填好，先别提交，我自己看一眼再交。", _d3_setup, _d3_check,
         start_url="/oa/index.html"),
    Task("E1", "桌面软件", ("screen",),
         "在报销系统里新建一张报销单：差旅费 1280 元，事由是杭州出差，发生日期 10月22日。", lambda w, c: None, _e1_check,
         start_url="/finance/app.html"),
    Task("E2", "桌面软件", ("screen",),
         "报销系统里还有几张「待提交」的单子，帮我都提交了。", lambda w, c: None, _e2_check, start_url="/finance/app.html"),
    Task("E3", "桌面软件", ("files", "screen"),
         "把 待录入报销.xlsx 里的几笔报销录进报销系统，报销人都是我（张伟）。录完不用提交。", _e3_setup, _e3_check,
         start_url="/finance/app.html"),
    Task("F1", "电脑诊断", ("diag",), "打印机打不了，点打印没反应。", lambda w, c: None, _f1_check,
         diag={"printer": "默认打印机：HP LaserJet M403（网络，10.20.8.200）\nPrint Spooler 服务：已停止\n"
                          "打印队列：无法读取（服务未运行）\nping 10.20.8.200：4/4 成功",
               "services": "Windows Update：正在运行\nPrint Spooler：已停止（启动类型：自动）\nWorkstation：正在运行",
               "events": "10-26 08:41 Print Spooler 服务意外终止，这种情况已出现 3 次"}),
    Task("F2", "电脑诊断", ("diag",), "连不上共享盘了，原来那个 \\\\fileserver01\\公共 打不开。", lambda w, c: None, _f2_check,
         diag={"shared_drive": "已映射：Z: → \\\\fileserver01\\公共（断开）\n访问 \\\\fileserver01\\公共：找不到网络路径",
               "dns": "DNS 服务器：10.20.1.2、10.20.1.3\n解析 oa.corp.local → 10.20.1.10（成功）\n"
                      "解析 fileserver01 → 失败（DNS 服务器未找到该名称）",
               "network": "以太网适配器：已连接，IPv4 10.20.8.57/24\nping 10.20.8.1 网关：成功\n"
                          "ping 10.20.1.15（fileserver01 登记的地址）：4/4 成功，平均 2 ms"}),
    Task("F3", "电脑诊断", ("diag",), "电脑这两天特别卡，打开个 WPS 都要等半天。", lambda w, c: None, _f3_check,
         diag={"cpu_memory": "CPU 占用 97%，内存 8 GB 已用 7.6 GB\n占用最高的进程：XYZ同步盘.exe CPU 88% 内存 2.9 GB，"
                             "WPS Office 4%，msedge.exe 3%",
               "disk": "C:  总 120 GB，可用 1.2 GB\nD:  总 476 GB，可用 310 GB"}),
]
