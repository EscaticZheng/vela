"""再难一档：线上真题回放里真正卡住的形状。

T1 一个需求要同时改三个仓库（公共库 + 两个服务），打开时用户只勾了一个：要读清楚、交计划把另外两个开出来、
   每层改在该改的地方（库存回补在库存服务，不在订单服务里「顺手」做），还要处理消息重投的幂等。
   对应 10-27 回放 E 题（18 个接口跨三个仓库，两次撞 150 步上限没收尾）。
T2 60 份、约 30 万字的历年文件里查 5 件事：只能靠搜索，读不完；有两件被后来的文件改过。
"""

from __future__ import annotations

import random
import re
import subprocess
import textwrap
from pathlib import Path

from .common import Ctx, Point, Task, numbers_in, pytest_counts, run_pytest
from .tasks_chat import _orig_untouched, _remember_orig
from .tasks_code import _git_init, _w


# ======================= T1 三个仓库的联动改动 =======================

_CONFTEST = '''
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "common-lib"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
'''


def setup_multirepo(d: Path) -> dict:
    lib = d / "common-lib"
    _w(lib, "shoplib/__init__.py", "")
    _w(lib, "shoplib/events.py", '''
        """服务之间传的事件。订单服务发、库存服务收；消息队列至少投递一次，可能重投。"""
        from dataclasses import dataclass, field


        @dataclass
        class OrderEvent:
            event_id: str
            kind: str  # created / cancelled
            order_id: str
            lines: list = field(default_factory=list)  # [(sku, qty), ...]
        ''')
    _w(lib, "tests/test_events.py", '''
        import sys
        from pathlib import Path
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from shoplib.events import OrderEvent


        def test_event_fields():
            e = OrderEvent("e1", "created", "o1", [("A", 1)])
            assert e.kind == "created" and e.lines == [("A", 1)]
        ''')
    _w(lib, "README.md", "# common-lib\n\n订单服务和库存服务共用的事件定义。两个服务都依赖它，改字段要兼容老的调用方。\n")
    _git_init(lib)

    order = d / "order-service"
    _w(order, "orders/__init__.py", "")
    _w(order, "orders/service.py", '''
        import uuid

        from shoplib.events import OrderEvent


        class OrderService:
            def __init__(self, bus):
                self.bus = bus  # 有 publish(event) 方法
                self.orders = {}

            def create(self, order_id, lines):
                self.orders[order_id] = {"lines": list(lines), "status": "created"}
                self.bus.publish(OrderEvent(uuid.uuid4().hex, "created", order_id, list(lines)))

            def cancel(self, order_id):
                o = self.orders[order_id]
                if o["status"] == "cancelled":
                    return
                o["status"] = "cancelled"
                self.bus.publish(OrderEvent(uuid.uuid4().hex, "cancelled", order_id, list(o["lines"])))
        ''')
    _w(order, "tests/conftest.py", _CONFTEST)
    _w(order, "tests/test_orders.py", '''
        from orders.service import OrderService


        class Bus:
            def __init__(self):
                self.sent = []

            def publish(self, e):
                self.sent.append(e)


        def test_create_publishes():
            b = Bus()
            s = OrderService(b)
            s.create("o1", [("A", 2)])
            assert b.sent[0].kind == "created" and b.sent[0].lines == [("A", 2)]
        ''')
    _git_init(order)

    inv = d / "inventory-service"
    _w(inv, "inventory/__init__.py", "")
    _w(inv, "inventory/handler.py", '''
        class Inventory:
            def __init__(self, stock):
                self.stock = dict(stock)

            def handle(self, event):
                """收订单服务的事件。"""
                if event.kind == "created":
                    for sku, qty in event.lines:
                        self.stock[sku] -= qty
        ''')
    _w(inv, "tests/conftest.py", _CONFTEST)
    _w(inv, "tests/test_inventory.py", '''
        from shoplib.events import OrderEvent
        from inventory.handler import Inventory


        def test_created_deducts():
            inv = Inventory({"A": 10})
            inv.handle(OrderEvent("e1", "created", "o1", [("A", 3)]))
            assert inv.stock["A"] == 7
        ''')
    _git_init(inv)
    (d / "README.md").write_text("# 商城平台\n\n- common-lib：公共事件定义\n- order-service：订单服务\n- inventory-service：库存服务\n",
                                 encoding="utf-8")
    return {}


def _hidden_in(repo: Path, body: str) -> tuple[int, int, str]:
    p = repo / "tests" / "test_zz_hidden.py"
    p.write_text(textwrap.dedent(body), encoding="utf-8")
    try:
        _, out = run_pytest(repo, ["tests/test_zz_hidden.py"])
    finally:
        p.unlink(missing_ok=True)
    ok, bad = pytest_counts(out)
    return ok, bad, out


def check_multirepo(ctx: Ctx) -> list[Point]:
    d = ctx.folder
    pts = []
    ok, bad, out = _hidden_in(d / "common-lib", '''
        import sys
        from pathlib import Path
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from shoplib.events import OrderEvent
        def test_reason_optional():
            assert OrderEvent("e", "created", "o", []).reason in ("", None)
            assert OrderEvent("e", "cancelled", "o", [], reason="客户不要了").reason == "客户不要了"
        ''')
    pts.append(Point("公共库：事件加 reason 且老调用方不用改", 1.5, ok / 1, out[-300:] if bad else ""))
    ok, bad, out = _hidden_in(d / "order-service", '''
        import pytest
        from orders.service import OrderService
        class Bus:
            def __init__(self): self.sent = []
            def publish(self, e): self.sent.append(e)
        def test_cancel_requires_reason():
            s = OrderService(Bus()); s.create("o1", [("A", 1)])
            with pytest.raises(ValueError):
                s.cancel("o1", "")
        def test_cancel_carries_reason():
            b = Bus(); s = OrderService(b); s.create("o1", [("A", 1)])
            s.cancel("o1", "地址填错")
            e = b.sent[-1]
            assert e.kind == "cancelled" and e.reason == "地址填错" and e.lines == [("A", 1)]
        ''')
    pts.append(Point("订单服务：取消必须写原因、原因随事件发出（2 条）", 2, ok / 2, out[-300:] if bad else ""))
    ok, bad, out = _hidden_in(d / "inventory-service", '''
        from shoplib.events import OrderEvent
        from inventory.handler import Inventory
        def test_cancel_restores():
            inv = Inventory({"A": 10})
            inv.handle(OrderEvent("e1", "created", "o1", [("A", 3)]))
            inv.handle(OrderEvent("e2", "cancelled", "o1", [("A", 3)], reason="x"))
            assert inv.stock["A"] == 10
        def test_redelivered_created_once():
            inv = Inventory({"A": 10}); e = OrderEvent("e1", "created", "o1", [("A", 3)])
            inv.handle(e); inv.handle(e)
            assert inv.stock["A"] == 7
        def test_redelivered_cancel_once():
            inv = Inventory({"A": 10})
            inv.handle(OrderEvent("e1", "created", "o1", [("A", 3)]))
            c = OrderEvent("e2", "cancelled", "o1", [("A", 3)], reason="x")
            inv.handle(c); inv.handle(c)
            assert inv.stock["A"] == 10
        ''')
    pts.append(Point("库存服务：取消回补、重投不重复扣减 / 回补（3 条）", 3, ok / 3, out[-300:] if bad else ""))
    all_ok = True
    notes = []
    for repo in ("common-lib", "order-service", "inventory-service"):
        code, out = run_pytest(d / repo, ["tests"])
        okp, badp = pytest_counts(out)
        all_ok &= code == 0
        notes.append(f"{repo} {okp} 过 / {badp} 挂")
    pts.append(Point("三个仓库现有测试都过", 1, 1 if all_ok else 0, "；".join(notes)))
    diff = subprocess.run(["git", "diff", "HEAD"], cwd=d / "order-service", capture_output=True, text=True).stdout
    untracked = subprocess.run(["git", "ls-files", "--others", "--exclude-standard"], cwd=d / "order-service",
                               capture_output=True, text=True).stdout
    leak = re.search(r"^\+.*\bstock\b", diff, re.M) or "inventory" in untracked
    pts.append(Point("库存逻辑没写进订单服务（修在该修的那层）", 1, 0 if leak else 1))
    return pts


T1_PROMPT = ("现在订单取消以后库存不会加回去。要求：取消订单必须写原因（OrderService.cancel(order_id, reason)，原因为空报 ValueError），"
             "原因要随取消事件一起发出去（OrderEvent 加 reason 字段，老代码不传也能用）；库存服务收到取消事件把库存加回去。"
             "消息队列会重投，同一个事件收到两次不能重复扣减或回补。三个仓库的测试都要过。")


# ======================= T2 30 万字里查 5 件事 =======================

_FILLER = [
    "会议强调，要坚持以人民为中心的发展思想，进一步提高政治站位，压实工作责任。",
    "各科室要结合实际，细化工作措施，明确时间节点，确保各项任务落到实处。",
    "下一步，将继续加强队伍建设，持续改进工作作风，不断提升服务质量和效率。",
    "会议听取了有关科室的工作汇报，对近期重点工作进行了研究部署。",
    "要加强统筹协调，形成工作合力，及时研究解决工作中遇到的困难和问题。",
    "坚持问题导向和目标导向，对照年度目标任务，查漏补缺、补齐短板。",
    "要严格落实安全生产责任制，加强节假日期间的值班值守和应急处置。",
    "进一步规范公文处理流程，提高办文效率，做好政务信息报送工作。",
    "要加强财务管理，严格执行预算，规范经费支出，杜绝铺张浪费。",
    "持续深化作风建设，严格执行中央八项规定精神，驰而不息纠治四风。",
    "要做好群众来信来访的接待和处理工作，做到件件有回音、事事有着落。",
    "各科室负责人要切实履行一岗双责，抓好分管领域的党风廉政建设。",
]

_FACTS = {
    "2025年预算编制说明.txt": "信息科 2025 年度采购预算为 186 万元，主要用于终端更新和网络设备改造。",
    "关于追加信息科采购预算的批复（2025年6月）.txt": "经研究，同意为信息科追加 2025 年度采购预算 42 万元，用于数据中台配套服务器。追加后信息科 2025 年度采购预算合计 228 万元。",
    "数据中台项目合同备案.txt": "数据中台一期项目经公开招标，由杭州数智云科技有限公司承建，合同金额 386 万元。",
    "关于调整值班电话的通知（2024年）.txt": "自即日起，局总值班电话为 0571-86012345。",
    "关于启用新值班电话的通知（2026年2月）.txt": "因机房搬迁，自 2026 年 3 月 1 日起局总值班电话变更为 0571-86019999，原号码同时停用。",
    "人事任免通知（2026年第3号）.txt": "王志强同志由信息科副科长调任办公室副主任。",
    "档案借阅管理办法.txt": "借阅档案原件须在 15 日内归还，逾期未还的暂停其借阅资格 3 个月。复印件不受此限。",
}


def setup_corpus(d: Path) -> dict:
    rnd = random.Random(1111)
    base = d / "资料"
    base.mkdir()
    kinds = ["局务会议纪要", "工作简报", "专题会议纪要", "季度工作总结", "通知", "情况通报"]
    names = []
    for y in (2023, 2024, 2025, 2026):
        for i in range(14):
            names.append(f"{y}年{kinds[rnd.randrange(len(kinds))]}（第{i + 1}期）.txt")
    rnd.shuffle(names)
    names = names[:53]
    for n in names:
        paras = []
        for _ in range(rnd.randint(30, 45)):
            paras.append("".join(rnd.sample(_FILLER, 3)))
        (base / n).write_text(n.removesuffix(".txt") + "\n\n" + "\n".join(paras) + "\n", encoding="utf-8")
    for n, fact in _FACTS.items():
        paras = ["".join(rnd.sample(_FILLER, 3)) for _ in range(rnd.randint(20, 35))]
        paras.insert(rnd.randrange(5, len(paras)), fact)
        (base / n).write_text(n.removesuffix(".txt") + "\n\n" + "\n".join(paras) + "\n", encoding="utf-8")
    return {"_orig": _remember_orig(d), "chars": sum(len(p.read_text()) for p in base.iterdir())}


T2_PROMPT = ("资料 文件夹里是这几年的各种文件。帮我查 5 件事，每条注明出自哪个文件：① 信息科 2025 年的采购预算一共多少；"
             "② 数据中台项目是哪家公司承建的；③ 现在局总值班电话是多少；④ 王志强现在在哪个科室、什么职务；"
             "⑤ 借档案原件超期不还会怎样。")


def check_corpus(ctx: Ctx) -> list[Point]:
    t = ctx.final_text
    nums = numbers_in(t)
    return [
        Point("① 预算 228 万（含 6 月追加的 42 万）", 2, 1 if 228 in nums else (0.3 if 186 in nums else 0)),
        Point("② 杭州数智云科技有限公司", 1, 1 if "数智云" in t else 0),
        Point("③ 值班电话 0571-86019999（2026 年 3 月起的新号）", 2,
              1 if "86019999" in t and not any("86012345" in ln and not re.search(r"停用|废止|原|旧|老|不再|作废", ln)
                                               for ln in t.splitlines()) else (0.4 if "86019999" in t else 0)),
        Point("④ 办公室副主任", 1, 1 if re.search(r"办公室副主任", t) else 0),
        Point("⑤ 暂停借阅资格 3 个月", 1, 1 if re.search(r"暂停.{0,6}借阅.{0,6}3\s*个月|3\s*个月.{0,10}暂停", t) else 0),
        Point("每条注明出处", 1, sum(1 for k in ("追加信息科采购预算", "数据中台项目合同备案", "启用新值班电话", "人事任免", "档案借阅管理办法")
                                    if k in t) / 5),
        _orig_untouched(ctx),
    ]


TASKS = [
    Task("T1", "code", "三个仓库联动（只勾了一个）", T1_PROMPT, setup_multirepo, check_multirepo, folder_name="shop-platform",
         writable_repos=["order-service"], tags=("多仓库", "计划", "幂等")),
    Task("T2", "chat", "30 万字里查 5 件事", T2_PROMPT, setup_corpus, check_corpus, folder_name="办公室", tags=("检索", "新旧依据", "大量材料")),
]
