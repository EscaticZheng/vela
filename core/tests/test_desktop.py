"""桌面工具：编号、确认卡（每个对话先问一次 + 对外按钮每次问）、界面没变的提示、跟着弹窗走、坐标换算。"""
from PIL import Image

from vela_core import agent
from vela_core.desktop.backend import Control, Rect, Window
from vela_core.desktop.service import DesktopService
from vela_core.desktop.tools import desktop_tools
from vela_core.llm import StepResult
from vela_core.store import Store
from vela_core.tools import ToolContext
from vela_core.changes import TurnChanges
from vela_core.scope import Scope

from test_agent_loop import call
from vela_core.desktop import tools as _dt

_dt.SETTLE = 0

MAIN = Window(handle=10, title="财务报销系统", process="finance.exe", pid=5)
DLG = Window(handle=11, title="确认提交", process="finance.exe", pid=5)


class Fake:
    def __init__(self):
        self.fg = MAIN
        self.log = []
        self.ctrls = {10: [Control("文字", "报销单列表", Rect(110, 60, 200, 20), interactive=False),
                           Control("按钮", "新建", Rect(110, 100, 60, 24)),
                           Control("按钮", "提交", Rect(180, 100, 60, 24)),
                           Control("输入框", "金额", Rect(110, 140, 120, 24), value="100")],
                      11: [Control("按钮", "确定", Rect(400, 300, 60, 24))]}

    def windows(self): return [MAIN, Window(handle=12, title="记事本", process="notepad.exe")]
    def activate(self, w): self.log.append(("activate", w.handle))
    def alive(self, w): return True
    def foreground(self): return self.fg
    def window_rect(self, w): return Rect(100, 50, 800, 600)
    def controls(self, w, limit): return self.ctrls[w.handle]
    def control_rect(self, c): return c.rect
    def focus(self, c): self.log.append(("focus", c.name)); return True
    def screenshot(self, r): return Image.new("RGB", (r.w, r.h), "white")
    def click(self, x, y, button="left", double=False):
        self.log.append(("click", x, y))
        if (x, y) == (210, 112):  # 点「提交」弹出确认框
            self.fg = DLG
    def type_text(self, t): self.log.append(("type", t))
    def key(self, k): self.log.append(("key", k))
    def scroll(self, x, y, n): self.log.append(("scroll", n))


def ctx_for(svc, tmp_path, vision=True):
    return ToolContext(Scope.from_json(None), TurnChanges(tmp_path / "snap"), desktop=svc, session_id="s1", vision=vision)


def tools():
    return {t.name: t for t in desktop_tools()}


def test_look_numbers_and_listing(tmp_path):
    fake = Fake()
    svc = DesktopService(lambda: fake)
    ctx = ctx_for(svc, tmp_path)
    T = tools()
    r = T["desktop_windows"].run({}, ctx)
    assert "[1] 财务报销系统（finance.exe）" in r.text
    r = T["desktop_look"].run({"window": "报销"}, ctx)
    assert "[1] 按钮「新建」" in r.text and "[3] 输入框「金额」 = 100" in r.text
    assert "文字「报销单列表」" in r.text and r.images
    # 坐标：窗口不宽于 1280，截图 1:1，截图上的 (110, 62) = 屏幕 (210, 112)
    assert svc.to_screen(110, 62) == (210, 112)


def test_first_action_asks_once_per_session_and_outward_always(tmp_path):
    fake = Fake()
    svc = DesktopService(lambda: fake)
    ctx = ctx_for(svc, tmp_path)
    T = tools()
    T["desktop_look"].run({"window": "1"}, ctx)
    card = T["desktop_click"].confirm({"n": 1}, ctx)
    assert card and card["always"] and "开始操作" in card["title"]
    ctx.confirmed = True
    T["desktop_click"].run({"n": 1}, ctx)
    ctx.confirmed = False
    assert T["desktop_click"].confirm({"n": 1}, ctx) is None  # 同一个对话不再问
    assert T["desktop_type"].confirm({"n": 3, "text": "x"}, ctx) is None
    card = T["desktop_click"].confirm({"n": 2}, ctx)
    assert card and card["always"] and "「提交」" in card["title"]
    # 按坐标点到「提交」上也认得出来
    assert "「提交」" in T["desktop_click"].confirm({"x": 110, "y": 62}, ctx)["title"]
    assert "保存" in T["desktop_key"].confirm({"key": "Ctrl+S"}, ctx)["title"]
    assert T["desktop_key"].confirm({"key": "Tab"}, ctx) is None


def test_follows_popup_and_reports_no_change(tmp_path):
    fake = Fake()
    svc = DesktopService(lambda: fake)
    svc.allowed.add("s1")
    ctx = ctx_for(svc, tmp_path)
    T = tools()
    T["desktop_look"].run({"window": "1"}, ctx)
    r = T["desktop_click"].run({"n": 1}, ctx)  # 点「新建」，界面没变
    assert r.text.startswith("已点了 [1]") and "界面看起来没有变化" in r.text
    r = T["desktop_click"].run({"n": 2}, ctx)  # 点「提交」弹出确认框
    assert "确认提交" in r.text and "[1] 按钮「确定」" in r.text and "没有变化" not in r.text
    assert svc.win is DLG


def test_type_replace_and_bad_number(tmp_path):
    fake = Fake()
    svc = DesktopService(lambda: fake)
    svc.allowed.add("s1")
    ctx = ctx_for(svc, tmp_path)
    T = tools()
    T["desktop_look"].run({"window": "1"}, ctx)
    T["desktop_type"].run({"n": 3, "text": "1280", "replace": True}, ctx)
    assert ("focus", "金额") in fake.log and fake.log[-3:] == [("key", "ctrl+a"), ("key", "backspace"), ("type", "1280")]
    r = T["desktop_click"].run({"n": 9}, ctx)
    assert r.failed and "没有编号 [9]" in r.text


def test_type_into_button_is_refused(tmp_path):
    """拿着旧编号往按钮里打字：字会丢、空格还会按下按钮（10-27 Win11 实机打进了「向右翻页」）。"""
    fake = Fake()
    svc = DesktopService(lambda: fake)
    svc.allowed.add("s1")
    ctx = ctx_for(svc, tmp_path)
    T = tools()
    T["desktop_look"].run({"window": "1"}, ctx)
    r = T["desktop_type"].run({"n": 1, "text": "x"}, ctx)
    assert r.failed and "按钮「新建」" in r.text and "不能往里打字" in r.text
    assert not any(e[0] in ("type", "focus", "click") for e in fake.log)


def test_no_controls_falls_back_to_coordinates(tmp_path):
    fake = Fake()
    fake.ctrls[10] = []
    svc = DesktopService(lambda: fake)
    ctx = ctx_for(svc, tmp_path)
    r = tools()["desktop_look"].run({"window": "1"}, ctx)
    assert "读不到可操作的控件" in r.text and "x、y" in r.text
    r = tools()["desktop_look"].run({}, ctx_for(svc, tmp_path, vision=False))
    assert "看不了图片" in r.text and not r.images


def test_agent_gate_denies_first_card_and_stops(tmp_path):
    fake = Fake()
    svc = DesktopService(lambda: fake)
    store = Store(tmp_path / "db.sqlite")
    s = store.create_session()
    t = store.create_turn(s["id"], "帮我新建一张单子", "")
    import asyncio

    class LLM:
        def __init__(self):
            self.script = [StepResult(tool_calls=[call("desktop_look", {"window": "1"})]),
                           StepResult(tool_calls=[call("desktop_click", {"n": 1})])]

        async def stream(self, m, t):
            yield "done", self.script.pop(0)

    events = []

    async def go():
        ctl = agent.TurnControl(emit=events.append)

        def emit(ev):
            events.append(ev)
            if ev["type"] == "confirm":
                ctl.resolve_confirm(ev["id"], False, False)
        ctl.emit = emit
        await agent.run_turn(llm=LLM(), store=store, session_id=s["id"], turn_id=t["id"], user_text="帮我新建一张单子",
                             ctl=ctl, data_dir=tmp_path, vision=True, desktop=svc)

    asyncio.run(go())
    assert not any(x[0] == "click" for x in fake.log)
    assert [e for e in events if e["type"] == "done"][0]["status"] == "denied"


def test_retina_screenshot_maps_back_to_screen_points(tmp_path):
    """Mac 的截图是窗口点数的 2 倍：坐标换算按截图宽 / 窗口宽，不能当成 1:1。"""
    fake = Fake()
    fake.screenshot = lambda r: Image.new("RGB", (r.w * 2, r.h * 2), "white")
    svc = DesktopService(lambda: fake)
    ctx = ctx_for(svc, tmp_path)
    tools()["desktop_look"].run({"window": "报销"}, ctx)
    # 1600 宽压到 1280：截图像素 / 屏幕点 = 1.6
    assert svc.scale == 1280 / 800
    assert svc.to_screen(110 * 1.6, 62 * 1.6) == (210, 112)


def test_no_screen_permission_still_lists_numbers(tmp_path):
    fake = Fake()

    def denied(r):
        raise PermissionError("（没有「屏幕录制」权限）")

    fake.screenshot = denied
    svc = DesktopService(lambda: fake)
    r = tools()["desktop_look"].run({"window": "报销"}, ctx_for(svc, tmp_path))
    assert not r.images and "[2] 按钮「提交」" in r.text
    assert "屏幕录制" in r.text and "截图见随后的图片" not in r.text


def test_mac_shortcuts_ask_like_their_windows_counterparts(tmp_path, monkeypatch):
    monkeypatch.setattr(_dt, "_MAC", True)
    fake = Fake()
    svc = DesktopService(lambda: fake)
    ctx = ctx_for(svc, tmp_path)
    svc.allowed.add("s1")
    T = tools()
    T["desktop_look"].run({"window": "报销"}, ctx)
    confirm = T["desktop_key"].confirm
    for k in ("Cmd+S", "⌘+W", "Command+Q", "Cmd+Backspace"):
        assert confirm({"key": k}, ctx) is not None, k
    assert confirm({"key": "Cmd+A"}, ctx) is None


def test_mac_key_parsing():
    import sys

    import pytest

    if sys.platform != "darwin":
        pytest.skip("只在 Mac 上有 mac.py 的依赖")
    from vela_core.desktop.mac import parse_combo

    code, flags, mods = parse_combo("Ctrl+Shift+S")  # Ctrl 按 ⌘
    assert code == 1 and flags == 0x100000 | 0x20000 and [m[1] for m in mods] == [55, 56]
    assert parse_combo("cmd+a")[:2] == parse_combo("Ctrl+A")[:2] == (0, 0x100000)
    assert parse_combo("Enter")[0] == 36 and parse_combo("Backspace")[0] == 51 and parse_combo("Delete")[0] == 117
    with pytest.raises(LookupError):
        parse_combo("Hyper+X")


# ---- 和用户共用一台电脑：用户趁间隙点开别的东西、挪窗口、正在打字（10-28） ----
WECHAT = Window(handle=20, title="微信", process="WeChat.exe", pid=9)


def _ready(tmp_path, fake=None):
    fake = fake or Fake()
    svc = DesktopService(lambda: fake)
    svc.allowed.add("s1")
    ctx = ctx_for(svc, tmp_path)
    T = tools()
    T["desktop_look"].run({"window": "1"}, ctx)
    return fake, svc, ctx, T


def test_other_program_in_front_is_not_adopted(tmp_path):
    """点完之后最前面是别的程序（用户自己点开了微信）：不跟过去，下一步仍操作原窗口。"""
    fake, svc, ctx, T = _ready(tmp_path)
    fake.fg = WECHAT
    r = T["desktop_click"].run({"n": 1}, ctx)
    assert r.text.startswith("已点了 [1]") and "另一个程序的窗口「微信」" in r.text and "没有去操作它" in r.text
    assert svc.win is MAIN and "[1] 按钮「新建」" in r.text
    T["desktop_click"].run({"n": 1}, ctx)
    assert fake.log.count(("activate", 10)) >= 2 and ("activate", 20) not in fake.log


def test_closed_window_with_other_program_in_front(tmp_path):
    """原窗口关了、最前面是别的程序：报操作已做、窗口没了，不把这一下报成失败，也不接管别的程序。"""
    fake, svc, ctx, T = _ready(tmp_path)
    fake.alive = lambda w: w.handle != 10
    fake.fg = WECHAT
    r = T["desktop_click"].run({"n": 1}, ctx)
    assert not r.failed and r.text.startswith("已点了 [1]") and "已经关掉了" in r.text and "微信" in r.text
    assert svc.win is None


def test_closed_window_same_program_follows(tmp_path):
    fake, svc, ctx, T = _ready(tmp_path)
    fake.alive = lambda w: w.handle != 10
    fake.fg = DLG
    r = T["desktop_click"].run({"n": 1}, ctx)
    assert "同一个程序的「确认提交」" in r.text and svc.win is DLG


def test_coordinate_click_follows_move_refuses_resize(tmp_path):
    fake, svc, ctx, T = _ready(tmp_path)
    fake.window_rect = lambda w: Rect(300, 150, 800, 600)  # 用户把窗口往右下拖了 (200, 100)
    T["desktop_click"].run({"x": 10, "y": 10}, ctx)
    assert ("click", 310, 160) in fake.log
    fake.log.clear()
    fake.window_rect = lambda w: Rect(300, 150, 1000, 700)  # 再被拉大
    r = T["desktop_click"].run({"x": 10, "y": 10}, ctx)
    assert r.text.startswith("没点") and "800×600 → 1000×700" in r.text and r.images
    assert not any(e[0] == "click" for e in fake.log)
    r = T["desktop_click"].run({"x": 10, "y": 10}, ctx)  # 按新截图再点就行
    assert ("click", 310, 160) in fake.log


def test_waits_while_user_is_typing(tmp_path, monkeypatch):
    from vela_core.desktop import service as S
    slept = []
    monkeypatch.setattr(S.time, "sleep", lambda s: slept.append(s))
    fake, svc, ctx, T = _ready(tmp_path)
    ages = iter([0.2, 0.6, None])
    fake.user_input_age = lambda: next(ages)
    slept.clear()
    T["desktop_type"].run({"n": 3, "text": "5"}, ctx)
    waits = [s for s in slept if s]  # time 是同一个模块，SETTLE 的 sleep(0) 也记进来了
    assert len(waits) == 2 and abs(waits[0] - 0.85) < 1e-6  # 等到他停手 1 秒
    assert ("type", "5") in fake.log


def test_wait_is_capped(tmp_path, monkeypatch):
    from vela_core.desktop import service as S
    now = [0.0]
    monkeypatch.setattr(S.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(S.time, "sleep", lambda s: now.__setitem__(0, now[0] + s))
    fake = Fake()
    fake.user_input_age = lambda: 0.0  # 一直在用
    svc = DesktopService(lambda: fake)
    assert svc.call(svc.wait_for_user) >= S.USER_WAIT_CAP


def test_stop_key_is_not_pressable_and_card_mentions_it(tmp_path):
    fake, svc, ctx, T = _ready(tmp_path)
    r = T["desktop_key"].run({"key": "Ctrl+Alt+X"}, ctx)
    assert r.failed and "停止键" in r.text and not any(e[0] == "key" for e in fake.log)
    svc.allowed.clear()
    card = T["desktop_click"].confirm({"n": 1}, ctx)
    assert "停止" in card["body"] and ("Ctrl+Alt+X" in card["body"] or "⌘⌥X" in card["body"])
