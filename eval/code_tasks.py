"""代码模式评测：从空文件夹做一个能用的小应用 / 在现有仓库里修 bug 加功能。

    core/.venv/bin/python eval/code_tasks.py <含 config.json 的数据目录> [题号,题号] [次数]

确认卡一律自动点同意（含「每次都问」的那类），看的是模型能不能把活干完，不是确认卡。
每道题跑完由脚本自己验收（跑测试 / 起服务打接口 / 浏览器打开页面看报错），不信模型的自述。
"""
import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "core"))
from vela_core import agent  # noqa: E402
from vela_core.config import ConfigStore  # noqa: E402
from vela_core.llm import LLM  # noqa: E402
from vela_core.page_check import PageChecker  # noqa: E402
from vela_core.processes import ProcessManager  # noqa: E402
from vela_core.scope import Scope  # noqa: E402
from vela_core.store import Store  # noqa: E402

PY = sys.executable
TURN_TIMEOUT = 1500
cfg = ConfigStore(Path(sys.argv[1])).load()


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


# ---------------- 题目 ----------------

def setup_empty(d: Path) -> None:
    pass


def setup_inventory(d: Path) -> None:
    """一个现成的小 Python 项目：一个 bug（总价没乘数量），测试挂一个。"""
    (d / "inventory").mkdir()
    (d / "inventory" / "__init__.py").write_text("")
    (d / "inventory" / "store.py").write_text('''"""库存：商品名 -> (单价, 数量)。"""


class Inventory:
    def __init__(self):
        self.items = {}

    def add(self, name, price, qty=1):
        if price < 0 or qty < 0:
            raise ValueError("单价和数量不能是负数")
        old_price, old_qty = self.items.get(name, (price, 0))
        self.items[name] = (price, old_qty + qty)

    def remove(self, name, qty=1):
        price, have = self.items[name]
        if qty > have:
            raise ValueError(f"{name} 只有 {have} 个")
        self.items[name] = (price, have - qty)

    def total_value(self):
        return sum(price for price, qty in self.items.values())
''', encoding="utf-8")
    (d / "tests").mkdir()
    (d / "tests" / "test_store.py").write_text('''import pytest
from inventory.store import Inventory


def test_add_accumulates():
    inv = Inventory()
    inv.add("笔", 2.5, 3)
    inv.add("笔", 2.5, 2)
    assert inv.items["笔"] == (2.5, 5)


def test_total_value():
    inv = Inventory()
    inv.add("笔", 2.5, 4)
    inv.add("本子", 6, 2)
    assert inv.total_value() == 22


def test_remove_too_many():
    inv = Inventory()
    inv.add("笔", 2.5, 1)
    with pytest.raises(ValueError):
        inv.remove("笔", 2)
''', encoding="utf-8")
    (d / "README.md").write_text("# 库存小工具\n\n跑测试：`python -m pytest -q`\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=d)
    subprocess.run(["git", "add", "."], cwd=d)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"], cwd=d)


def check_inventory(d: Path) -> tuple[bool, str]:
    hidden = d / "tests" / "_hidden_check.py"
    hidden.write_text('''from inventory.store import Inventory


def test_hidden_total():
    inv = Inventory(); inv.add("a", 3, 2); inv.add("b", 1, 5)
    assert inv.total_value() == 11


def test_hidden_low_stock():
    inv = Inventory(); inv.add("a", 1, 2); inv.add("b", 1, 10); inv.add("c", 1, 0)
    assert sorted(inv.low_stock(3)) == ["a", "c"]
''')
    r = subprocess.run([PY, "-m", "pytest", "-q", "tests"], cwd=d, capture_output=True, text=True, timeout=120)
    hidden.unlink()
    return r.returncode == 0, r.stdout.strip().splitlines()[-1] if r.stdout.strip() else r.stderr[-300:]


def check_todo_cli(d: Path) -> tuple[bool, str]:
    py = [p for p in d.rglob("*.py") if "test" not in p.name and ".venv" not in p.parts]
    main = next((p for p in py if p.name in ("todo.py", "main.py", "app.py", "cli.py")), None)
    if not main:
        return False, f"没找到入口脚本：{[p.name for p in py]}"
    r = subprocess.run([PY, "-m", "pytest", "-q"], cwd=d, capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        return False, "自带测试没过：" + (r.stdout.strip().splitlines() or ["?"])[-1]
    work = Path(tempfile.mkdtemp())
    shutil.copytree(d, work / "app", ignore=shutil.ignore_patterns("todo.json", "*.json", ".pytest_cache"))
    m = work / "app" / main.relative_to(d)
    run = lambda *a: subprocess.run([PY, str(m), *a], cwd=m.parent, capture_output=True, text=True, timeout=30)
    a = run("add", "买菜")
    b = run("list")
    ok = a.returncode == 0 and "买菜" in b.stdout
    return ok, f"add→{a.returncode} list 含买菜={('买菜' in b.stdout)} 测试 {(r.stdout.strip().splitlines() or ['?'])[-1]}"


def check_guestbook(d: Path) -> tuple[bool, str]:
    js = [p for p in d.rglob("*.js") if "node_modules" not in p.parts]
    entry = next((p for p in js if p.name in ("server.js", "app.js", "index.js", "main.js")), None)
    if not entry:
        return False, f"没找到入口：{[p.name for p in js]}"
    port = _free_port()
    env = {**os.environ, "PORT": str(port)}
    src = entry.read_text(encoding="utf-8", errors="replace")
    if "process.env.PORT" not in src:
        return _guest_fixed(d, entry)
    proc = subprocess.Popen(["node", str(entry)], cwd=entry.parent, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        return _probe_guestbook(port)
    finally:
        proc.kill()


def _guest_fixed(d: Path, entry: Path) -> tuple[bool, str]:
    proc = subprocess.Popen(["node", str(entry)], cwd=entry.parent, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        return _probe_guestbook(3000)
    finally:
        proc.kill()


def _probe_guestbook(port: int) -> tuple[bool, str]:
    base = f"http://127.0.0.1:{port}"
    for _ in range(40):
        try:
            urllib.request.urlopen(base + "/", timeout=1)
            break
        except Exception:  # noqa: BLE001
            time.sleep(0.25)
    else:
        return False, "服务起不来"
    from playwright.sync_api import sync_playwright
    errs = []
    with sync_playwright() as p:
        b = _launch(p)
        pg = b.new_page()
        pg.on("pageerror", lambda e: errs.append(str(e)))
        pg.goto(base + "/")
        txt = pg.locator("textarea, input[type=text], input:not([type])")
        if txt.count() == 0:
            b.close()
            return False, "首页没有输入框"
        mark = f"评测留言{int(time.time())}"
        for i in range(txt.count()):
            txt.nth(i).fill(mark if i == txt.count() - 1 else "评测")
        pg.locator("button, input[type=submit]").first.click()
        pg.wait_for_timeout(1500)
        pg.goto(base + "/")
        pg.wait_for_timeout(800)
        seen = mark in pg.content()
        b.close()
    return seen and not errs, f"提交后首页看得到={seen} 页面报错={errs[:2]}"


def _launch(p):
    try:
        return p.chromium.launch()
    except Exception:  # noqa: BLE001 — 没装 playwright 自带的 chromium 就用本机 Chrome
        return p.chromium.launch(channel="chrome")


def check_ledger(d: Path) -> tuple[bool, str]:
    html = [p for p in d.rglob("*.html") if "node_modules" not in p.parts]
    entry = next((p for p in html if p.name == "index.html"), html[0] if html else None)
    if not entry:
        return False, "没有 html"
    from playwright.sync_api import sync_playwright
    errs = []
    with sync_playwright() as p:
        b = _launch(p)
        pg = b.new_page()
        pg.on("pageerror", lambda e: errs.append(str(e)))
        pg.on("console", lambda m: m.type == "error" and errs.append(m.text))
        pg.goto(entry.as_uri())
        pg.wait_for_timeout(800)
        nums = pg.locator("input[type=number]")
        n = nums.count()
        if n:
            nums.first.fill("123.5")
            others = pg.locator("input[type=text], input:not([type])")
            if others.count():
                others.first.fill("午饭")
            pg.locator("button[type=submit], form button, button").first.click()
            pg.wait_for_timeout(600)
        stored = pg.evaluate("JSON.stringify(Object.assign({}, localStorage))")
        b.close()
    ok = not errs and n > 0 and "123.5" in stored
    return ok, f"金额输入框 {n} 个 存进 localStorage={'123.5' in stored} 报错={errs[:2]}"


def setup_core_copy(d: Path) -> None:
    """改一个真实的中型仓库：本项目自己的 core/（约 3 千行，带 80 多个测试），不带虚拟环境本体，链接过去。"""
    src = Path(__file__).resolve().parent.parent / "core"
    shutil.copytree(src, d, dirs_exist_ok=True, ignore=shutil.ignore_patterns(".venv", "__pycache__", ".pytest_cache", "dist"))
    (d / ".venv").symlink_to(src / ".venv")
    subprocess.run(["git", "init", "-q"], cwd=d)
    (d / ".gitignore").write_text(".venv\n__pycache__/\n")
    subprocess.run(["git", "add", "."], cwd=d)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"], cwd=d)


def check_export(d: Path) -> tuple[bool, str]:
    hidden = d / "tests" / "test_zz_hidden_export.py"
    hidden.write_text('''
from fastapi.testclient import TestClient
from vela_core.server import create_app

TOKEN = "t" * 32


def test_hidden_export(tmp_path):
    app = create_app(tmp_path, TOKEN)
    c = TestClient(app)
    h = {"x-vela-token": TOKEN}
    s = c.post("/api/sessions", json={"mode": "chat"}, headers=h).json()
    store = app.state.store if hasattr(app.state, "store") else None
    from vela_core.store import Store
    st = Store(tmp_path / "vela.db")
    st.update_session(s["id"], title="周报整理")
    t = st.create_turn(s["id"], "把周报汇总一下", "")
    st.finish_turn(t["id"], display={"text": "汇总好了，共 5 份。"}, changes={}, status="done")
    r = c.get(f"/api/sessions/{s['id']}/export", headers=h)
    assert r.status_code == 200
    body = r.text if not r.headers.get("content-type", "").startswith("application/json") else str(r.json())
    assert "周报整理" in body and "把周报汇总一下" in body and "汇总好了，共 5 份。" in body
    assert body.index("把周报汇总一下") < body.index("汇总好了")
    assert c.get("/api/sessions/nope/export", headers=h).status_code == 404
''')
    py = str(d / ".venv" / "bin" / "python")
    r = subprocess.run([py, "-m", "pytest", "-q", "-x", "tests"], cwd=d, capture_output=True, text=True, timeout=300)
    hidden.unlink()
    last = (r.stdout.strip().splitlines() or ["?"])[-1]
    return r.returncode == 0, last if r.returncode == 0 else r.stdout[-800:]


def check_booking(d: Path) -> tuple[bool, str]:
    pys = [p for p in d.rglob("*.py") if "test" not in p.name.lower() and ".venv" not in p.parts]
    entry = next((p for p in pys if "http.server" in p.read_text(encoding="utf-8", errors="replace")
                  or "ThreadingHTTPServer" in p.read_text(encoding="utf-8", errors="replace")), None)
    if not entry:
        return False, f"没找到用 http.server 的入口：{[p.name for p in pys]}"
    t = subprocess.run([PY, "-m", "pytest", "-q"], cwd=d, capture_output=True, text=True, timeout=180)
    tests = (t.stdout.strip().splitlines() or ["?"])[-1]
    if t.returncode != 0:
        return False, "自带测试没过：" + tests
    work = Path(tempfile.mkdtemp()) / "app"
    shutil.copytree(d, work, ignore=shutil.ignore_patterns("*.db", "*.sqlite*", "data", ".pytest_cache"))
    port = _free_port()
    proc = subprocess.Popen([PY, str(work / entry.relative_to(d))], cwd=(work / entry.relative_to(d)).parent,
                            env={**os.environ, "PORT": str(port)}, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        base = f"http://127.0.0.1:{port}"
        for _ in range(40):
            try:
                urllib.request.urlopen(base + "/", timeout=1)
                break
            except Exception:  # noqa: BLE001
                time.sleep(0.25)
        else:
            return False, "服务起不来（PORT 环境变量？）"
        from playwright.sync_api import sync_playwright
        errs = []
        with sync_playwright() as p:
            b = _launch(p)
            pg = b.new_page()
            pg.on("pageerror", lambda e: errs.append(str(e)))
            pg.goto(base + "/")
            pg.wait_for_timeout(1200)
            html = pg.content()
            b.close()
        rooms = all(x in html for x in ("三楼大会议室", "五楼小会议室", "六楼培训室"))
        return rooms and not errs, f"测试 {tests}；首页三间会议室={rooms} 报错={errs[:2]}"
    finally:
        proc.kill()


TASKS = {
    "ledger": ("记账本",
               "做一个记账的网页小应用：能记收入和支出（金额、类别、日期、备注），按月汇总收入、支出和结余，"
               "数据存在浏览器本地，刷新不丢。做完我双击 index.html 就能用。", setup_empty, check_ledger),
    "todo": ("待办命令行",
             "用 Python 写一个命令行的待办事项工具：能添加、列出、标记完成、删除，数据存在旁边的 todo.json。"
             "入口叫 todo.py（用法如 python todo.py add 买菜）。写好 pytest 测试并跑通。", setup_empty, check_todo_cli),
    "guestbook": ("留言板",
                  "用 Node.js 写一个留言板网站，不要装第三方包：首页显示所有留言，下面有表单能提交新留言（名字 + 内容），"
                  "留言存在 messages.json。端口用环境变量 PORT，默认 3000。写完把它跑起来，确认真的能访问、能提交。",
                  setup_empty, check_guestbook),
    "booking": ("会议室预约",
                "做一个会议室预约的网站：后端用 Python 标准库（http.server + sqlite3，不装第三方包），前端一个页面。"
                "能看某一天各会议室（三楼大会议室、五楼小会议室、六楼培训室）的预约情况；预约时填日期、开始和结束时间、预约人、事由；"
                "同一会议室时间冲突要拒绝并提示；能取消预约。端口用环境变量 PORT，默认 8000。写好后端测试，跑起来确认页面真的能用。",
                setup_empty, check_booking),
    "export": ("vela-core",
               "给对话加一个导出功能：GET /api/sessions/{id}/export 返回这个对话的 Markdown——第一行是「# 对话标题」，"
               "然后按顺序每一轮写「## 用户」+ 用户原话、「## 助手」+ 助手的回复正文。对话不存在返回 404。补上测试，现有测试也要全部通过。",
               setup_core_copy, check_export),
    "inventory": ("库存仓库",
                  "测试有挂的，先修好。然后给 Inventory 加一个 low_stock(threshold) 方法，返回数量低于阈值的商品名列表，"
                  "并补上测试。", setup_inventory, check_inventory),
}


async def one(key: str, out_dir: Path) -> dict:
    folder_name, prompt, setup, check = TASKS[key]
    root = Path(tempfile.mkdtemp())
    d = root / folder_name
    d.mkdir()
    setup(d)
    st = Store(root / "db.sqlite")
    s = st.create_session("code")
    sc = Scope()
    sc.add(str(d))
    st.update_session(s["id"], scope=sc.to_json(), auto_allow=True)
    t = st.create_turn(s["id"], prompt, "")
    ctl = None
    tools: list[str] = []

    def emit(ev):
        if ev["type"] == "confirm":
            asyncio.get_running_loop().call_soon(ctl.resolve_confirm, ev["id"], True, True)
        elif ev["type"] == "tool_start":
            tools.append(ev["label"])

    ctl = agent.TurnControl(emit=emit)
    llm = LLM(cfg)
    procs, pages = ProcessManager(), PageChecker()
    t0 = time.time()
    status = "?"
    try:
        await asyncio.wait_for(agent.run_turn(llm=llm, store=st, session_id=s["id"], turn_id=t["id"], user_text=prompt,
                                              ctl=ctl, data_dir=root, vision=cfg.vision, procs=procs, pages=pages,
                                              context_window=cfg.context_window), TURN_TIMEOUT)
    except asyncio.TimeoutError:
        status = "超时"
    finally:
        await llm.close()
        n_procs = len(procs.for_session(s["id"]))
        procs.stop_session(s["id"])
        await asyncio.to_thread(pages.close)
    tt = st.get_turn(t["id"])
    status = tt["status"] if status == "?" else status
    try:
        ok, why = await asyncio.to_thread(check, d)
    except Exception as e:  # noqa: BLE001
        ok, why = False, f"验收出错 {type(e).__name__}: {e}"
    disp = tt.get("display") or {}
    u = disp.get("usage") or {}
    rec = {"task": key, "ok": ok, "why": why, "status": status, "steps": len(tools), "secs": round(time.time() - t0),
           "prompt_tokens": u.get("prompt"), "cached": u.get("cached"), "folder": str(d), "procs": n_procs,
           "plan": disp.get("plan"),
           "text": (disp.get("text") or "")[-600:], "tools": tools}
    (out_dir / f"{key}-{os.urandom(3).hex()}.json").write_text(json.dumps(rec, ensure_ascii=False, indent=1))
    return rec


async def main():
    keys = sys.argv[2].split(",") if len(sys.argv) > 2 and sys.argv[2] != "all" else list(TASKS)
    n = int(sys.argv[3]) if len(sys.argv) > 3 else 1
    out = Path(__file__).parent / "results" / ("code-" + time.strftime("%Y%m%d-%H%M%S"))
    out.mkdir(parents=True)
    jobs = [one(k, out) for k in keys for _ in range(n)]
    for r in await asyncio.gather(*jobs):
        print(f"[{r['task']}] {'通过' if r['ok'] else '没过'} | {r['status']} | {r['steps']} 步 {r['secs']}s "
              f"| prompt {r['prompt_tokens']} cached {r['cached']} | 后台程序 {r['procs']} | {r['why']}\n    {r['folder']}", flush=True)
    print("结果在", out)

asyncio.run(main())
