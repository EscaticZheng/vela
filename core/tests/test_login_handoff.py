"""登录交给用户：弹卡前先交出去；用户关了窗口 = 登好了；点「不登了」= 不执行；不管哪种，最后都收回来。"""
import asyncio

from vela_core import agent
from vela_core.changes import TurnChanges
from vela_core.scope import Scope
from vela_core.tools import Tool, ToolContext, ToolResult, _fn


class FakeHandoff:
    def __init__(self):
        self.open = False
        self.log = []

    def start(self, a, ctx):
        self.open = True
        self.log.append("start")

    def is_open(self, ctx):
        return self.open

    def end(self, ctx):
        self.open = False
        self.log.append("end")


def _tool(ho):
    return Tool(_fn("browser_login", "", {}, []), lambda a, c: ToolResult("ok"), "web", lambda a: "交给你登录",
                lambda a, c: {"title": "请你登录", "always": True}, handoff=ho)


def _gate(ho, on_card, perm=None):
    events = []

    async def go():
        ctl = None

        def emit(ev):
            events.append(ev)
            if ev["type"] == "confirm":
                on_card(ev, ctl)

        ctl = agent.TurnControl(emit=emit)
        if perm:
            ctl.perm = perm
        ctx = ToolContext(Scope(), TurnChanges(None))
        return await agent._gate(_tool(ho), {}, ctx, ctl, "c1")

    return asyncio.run(go()), events


def test_closing_the_window_counts_as_done():
    ho = FakeHandoff()
    res, events = _gate(ho, lambda ev, ctl: asyncio.get_event_loop().call_later(0.6, lambda: setattr(ho, "open", False)))
    assert res is None and ho.log == ["start", "end"]
    assert [e["allow"] for e in events if e["type"] == "confirm_result"] == [True]


def test_skip_login_runs_nothing_but_still_takes_browser_back():
    ho = FakeHandoff()
    res, _ = _gate(ho, lambda ev, ctl: asyncio.get_event_loop().call_soon(ctl.resolve_confirm, ev["id"], False, False))
    assert res is not None and ho.log == ["start", "end"]


def test_card_shows_only_after_handing_over():
    ho = FakeHandoff()
    seen = []
    _gate(ho, lambda ev, ctl: (seen.append(ho.open), asyncio.get_event_loop().call_soon(ctl.resolve_confirm, ev["id"], True, False)))
    assert seen == [True]


def test_bypass_mode_still_hands_the_browser_over():
    """跳过权限确认时原来直接放行：浏览器没交出去，工具就回「用户登录好了」。"""
    for perm in ("bypass", "auto"):
        ho = FakeHandoff()
        res, events = _gate(ho, lambda ev, ctl: asyncio.get_event_loop().call_later(0.3, lambda: setattr(ho, "open", False)),
                            perm=perm)
        assert ho.log == ["start", "end"] and any(e["type"] == "confirm" for e in events)
