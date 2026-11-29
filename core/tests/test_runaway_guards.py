"""防空转与视觉打磨死循环护栏（2026-11-19 鹈鹕 SVG 实测 42 分钟 / 1780 万 token 未收尾复盘）。"""
import asyncio
import json
import sys

from vela_core import agent, context
from vela_core.code_tools import code_tools
from vela_core.llm import StepResult, Usage
from vela_core.page_check import PageChecker
from vela_core.scope import Scope
from vela_core.store import Store
from vela_core.tools import ToolContext, ToolResult

from test_agent_loop import FakeLLM, call
from test_context_fit import DigestLLM, ZH
from test_dev_tools import _ctx


class _ScriptLLM(FakeLLM):
    """记录每次调用的 (has_tools, tool_choice)，方便核对收尾传参和 DSML 清洗。"""

    def __init__(self, script, wrap_reply="已完成当前版本，请打开 `index.html` 查看。"):
        super().__init__(script)
        self.wrap_reply = wrap_reply
        self.tools_flags = []
        self.tool_choices = []

    async def stream(self, messages, tools, *, tool_choice=None):
        self.tools_flags.append(tools is not None)
        self.tool_choices.append(tool_choice)
        if tool_choice == "none" or tools is None:
            self.seen.append([dict(m) for m in messages])
            if self.wrap_reply:
                yield "text", self.wrap_reply
            yield "done", StepResult(content=self.wrap_reply)
            return
        async for item in super().stream(messages, tools):
            yield item


def _run_code(tmp_path, folder, llm, pages=None, text="画个动态 SVG", window=128_000):
    store = Store(tmp_path / "db.sqlite")
    s = store.create_session("code")
    sc = Scope()
    sc.add(str(folder))
    store.update_session(s["id"], scope=sc.to_json(), auto_allow=1)
    t = store.create_turn(s["id"], text, "")
    events = []
    ctl = agent.TurnControl(emit=events.append)
    asyncio.run(agent.run_turn(llm=llm, store=store, session_id=s["id"], turn_id=t["id"], user_text=text,
                               ctl=ctl, data_dir=tmp_path, vision=True, pages=pages, context_window=window))
    return store, s["id"], store.get_turn(t["id"]), events


class _FakePages:
    def __init__(self, *, error=False):
        self.n = 0
        self.error = error

    def check(self, url, actions, viewport, shot, timeout=90, root=None):
        self.n += 1
        return {
            "url": url,
            "final_url": url,
            "status": 200,
            "title": "测试页",
            "steps": [],
            "console": [],
            "errors": ["ReferenceError: x is not defined"] if self.error else [],
            "failed": [],
            "dialogs": [],
            "tree": '- img "鹈鹕" [ref=e2]',
            "png": f"fake-jpeg-frame-{self.n}".encode() if shot else None,
        }


def test_loop_guard_distinguishes_changed_screenshots():
    g = agent._LoopGuard()
    args = '{"url": "/a/index.html"}'
    base = "页面：测试\n\n没有脚本报错、控制台错误或失败的请求。\n\n截图见随后的图片。"
    # 每次截图内容不同：连续 5 次都不该误报「一模一样的结果」
    for i in range(5):
        assert g.check("check_page", args, ToolResult(base, images=[f"img-{i}".encode()])) == ""
    # 截图和文字真的完全一致连续 3 次：照常提醒
    same = ToolResult(base, images=[b"identical"])
    assert g.check("check_page", args, same) == ""
    assert g.check("check_page", args, same) == ""
    assert "连续 3 次得到一模一样的结果" in g.check("check_page", args, same)


def test_clean_visual_check_warns_and_forces_delivery(tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "VISUAL_WARN_AT", 2)
    monkeypatch.setattr(agent, "VISUAL_CAP", 4)
    d = tmp_path / "proj"
    d.mkdir()
    page = d / "index.html"
    page.write_text("<p>ok</p>", encoding="utf-8")
    pages = _FakePages()
    # 模型试图无限看页面：第 2 次给提醒，第 4 次禁用工具强制收尾交付
    script = [StepResult(tool_calls=[call("check_page", {"url": str(page)}, i)]) for i in range(10)]
    llm = _ScriptLLM(script, wrap_reply="已经画好并保存，请点开 `index.html` 看效果。")
    store, sid, turn, _ = _run_code(tmp_path, d, llm, pages=pages)
    assert turn["status"] == "done"
    assert pages.n == 4
    assert llm.tools_flags == [True, True, True, True, True]  # 收尾也保留 tools，靠 tool_choice="none" 禁调工具防 DSML 泄漏
    assert llm.tool_choices == [None, None, None, None, "none"]
    assert "index.html" in turn["display"]["text"]
    tool_msgs = [m["content"] for m in store.get_session(sid)["history"] if m.get("role") == "tool"]
    assert "不要再继续微调细节" in tool_msgs[1]  # 第 2 次收到提醒
    assert "连续 3 次得到一模一样的结果" not in "\n".join(tool_msgs)  # 截图在变，没有误报


def test_interactive_or_error_check_page_does_not_trip_visual_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "VISUAL_CAP", 2)
    d = tmp_path / "proj"
    d.mkdir()
    page = d / "index.html"
    page.write_text("<p>ok</p>", encoding="utf-8")
    # 1) 带交互操作（click）的 check_page 不算纯视觉打磨
    pages = _FakePages()
    script = [StepResult(tool_calls=[call("check_page", {"url": str(page), "actions": [{"do": "click", "text": f"按钮{i}"}]}, i)])
              for i in range(3)] + [StepResult(content="交互全过")]
    llm = _ScriptLLM(script)
    _, _, turn, _ = _run_code(tmp_path / "a", d, llm, pages=pages)
    assert turn["status"] == "done" and turn["display"]["text"] == "交互全过" and pages.n == 3
    # 2) 页面真的有脚本报错也不算纯视觉打磨
    err_pages = _FakePages(error=True)
    script = [StepResult(tool_calls=[call("check_page", {"url": str(page)}, i)]) for i in range(3)] + [StepResult(content="修好了")]
    llm = _ScriptLLM(script)
    _, _, turn, _ = _run_code(tmp_path / "b", d, llm, pages=err_pages)
    assert turn["status"] == "done" and turn["display"]["text"] == "修好了" and err_pages.n == 3


def test_same_file_write_refund_is_capped_and_step_cap_wraps_up(tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "MAX_STEPS_CODE", 3)
    monkeypatch.setattr(agent, "WRITE_REFUND_PER_FILE", 2)
    monkeypatch.setattr(agent, "FILE_CHURN_WARN", 4)
    d = tmp_path / "proj"
    d.mkdir()
    target = d / "pelican.svg"
    # 一直反复改同一个文件：只退 2 次步数，共执行 3 + 2 = 5 步后撞步数上限，并做一次无工具总结
    script = [StepResult(tool_calls=[call("write_file", {"path": str(target), "content": f"<svg>{i}</svg>"}, i)])
              for i in range(10)]
    llm = _ScriptLLM(script, wrap_reply="目前已经生成 `pelican.svg`。")
    store, sid, turn, _ = _run_code(tmp_path, d, llm)
    assert turn["status"] == "step_cap"
    assert llm.tools_flags == [True, True, True, True, True, True]
    assert llm.tool_choices == [None, None, None, None, None, "none"]
    assert "pelican.svg" in turn["display"]["text"] and agent.STEP_CAP_NOTE in turn["display"]["text"]
    tool_msgs = [m["content"] for m in store.get_session(sid)["history"] if m.get("role") == "tool"]
    assert any("已经在 4 个步骤里反复修改 pelican.svg" in c for c in tool_msgs)


def test_run_command_file_churn_triggers_warning(tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "FILE_CHURN_WARN", 3)
    d = tmp_path / "proj"
    d.mkdir()
    py = sys.executable
    script = [StepResult(tool_calls=[call("run_command", {"command": f'"{py}" -c "open(\'a.svg\',\'w\').write(\'{i}\')"'}, i)])
              for i in range(3)] + [StepResult(content="完")]
    llm = _ScriptLLM(script)
    store, sid, turn, _ = _run_code(tmp_path, d, llm)
    assert turn["status"] == "done"
    tool_msgs = [m["content"] for m in store.get_session(sid)["history"] if m.get("role") == "tool"]
    assert "已经在 3 个步骤里反复修改 a.svg" in tool_msgs[-1]


def test_budget_soft_nudge_triggers_once(tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "BUDGET_WARN_PROMPT", 100)
    d = tmp_path / "proj"
    d.mkdir()
    (d / "a.txt").write_text("hi", encoding="utf-8")
    # 第 10 步之后检测到用量超线，在请求里注入一次预算提醒，且不落盘
    script = [StepResult(tool_calls=[call("read_file", {"path": str(d / "a.txt")}, i)],
                         usage=Usage(prompt=50, completion=10))
              for i in range(12)] + [StepResult(content="收尾")]
    llm = _ScriptLLM(script)
    store, sid, turn, _ = _run_code(tmp_path, d, llm)
    assert turn["status"] == "done"
    sent_texts = [json.dumps(req, ensure_ascii=False) for req in llm.seen]
    nudged = [i for i, s in enumerate(sent_texts) if "预算提醒" in s]
    assert len(nudged) >= 1 and nudged[0] == 10
    assert "预算提醒" not in json.dumps(store.get_session(sid)["history"], ensure_ascii=False)


def test_shrink_old_calls_skips_digest_when_script_args_dominate(tmp_path):
    """鹈鹕场景：历史被大量内联 Python 脚本参数撑满时，先截旧参数即可回落到目标以内，不再触发耗时的轮内 _digest。"""
    d = tmp_path / "proj"
    d.mkdir()
    (d / "note.txt").write_text(ZH * 2, encoding="utf-8")  # 2600 字，达到 DIGEST_MIN
    script = [
        StepResult(tool_calls=[call("read_file", {"path": str(d / "note.txt")}, 0)]),
        *[StepResult(tool_calls=[call("run_command", {"command": f"echo {i}; # " + ("x" * 7000)}, i + 1)]) for i in range(6)],
        StepResult(content="好了"),
    ]
    llm = DigestLLM(script)
    _, _, turn, events = _run_code(tmp_path, d, llm, window=25_000)
    assert turn["status"] == "done"
    assert llm.digest_calls == []  # 截旧参数已够用，跳过 _digest 模型调用
    assert any(e["type"] == "compacted" for e in events)
    # 读过的文件原文没有被截掉
    last_tools = [m["content"] for m in llm.seen[-1] if m.get("role") == "tool"]
    assert any("销售流水数据" in c and context.SHRUNK_MARK not in c for c in last_tools)
    # 较早的长命令参数被截短且保持合法 JSON
    old_calls = [tc["function"]["arguments"] for m in llm.seen[-1][:-4] for tc in (m.get("tool_calls") or [])
                 if tc["function"]["name"] == "run_command"]
    assert any(context.SHRUNK_MARK in a for a in old_calls)
    for a in old_calls:
        json.loads(a)


def test_wrap_up_strips_leaked_dsml_and_falls_back_with_file_links(tmp_path, monkeypatch):
    """复现 e3d5ac5b2d49：收尾时模型试图删临时文件吐出原始 <｜｜DSML｜｜ ...>，不能漏到界面，并回落到带文件路径的交付话术。"""
    monkeypatch.setattr(agent, "VISUAL_CAP", 2)
    d = tmp_path / "proj"
    d.mkdir()
    page = d / "pelican-bike.html"
    dsml = (
        '<｜｜DSML｜｜ calls>\n'
        '<｜｜DSML｜｜ invoke name="run_command">\n'
        '<｜｜DSML｜｜ parameter name="command" string="true">rm -f /tmp/x.html</｜｜DSML｜｜ parameter>\n'
        '</｜｜DSML｜｜ invoke>\n'
        '</｜｜DSML｜｜ calls>'
    )
    pages = _FakePages()
    script = [
        StepResult(tool_calls=[call("write_file", {"path": str(page), "content": "<svg/>"}, 0)]),
        StepResult(tool_calls=[call("check_page", {"url": str(page)}, 1)]),
        StepResult(tool_calls=[call("check_page", {"url": str(page)}, 2)]),
    ]
    llm = _ScriptLLM(script, wrap_reply=dsml)
    store, sid, turn, events = _run_code(tmp_path, d, llm, pages=pages)
    assert turn["status"] == "done"
    assert "DSML" not in turn["display"]["text"]
    assert "`pelican-bike.html`" in turn["display"]["text"]
    emitted = "".join(e.get("delta", "") for e in events if e.get("type") == "text")
    assert "DSML" not in emitted and "`pelican-bike.html`" in emitted
    assert "DSML" not in json.dumps(store.get_session(sid)["history"], ensure_ascii=False)
    # 混合正文 + 末尾 DSML：保留干净正文，去掉 DSML
    assert agent._strip_dsml("已做好 `pelican-bike.html`。\n" + dsml) == "已做好 `pelican-bike.html`。"


def test_check_page_handles_standalone_animated_svg(tmp_path):
    d = tmp_path / "proj"
    d.mkdir()
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 240 160" width="240" height="160">'
        '<title>动态鹈鹕</title>'
        '<circle cx="120" cy="80" r="40" fill="#f90">'
        '<animateTransform attributeName="transform" type="rotate" from="0 120 80" to="360 120 80" dur="1.5s" repeatCount="indefinite"/>'
        '</circle></svg>'
    )
    p = d / "pelican.svg"
    p.write_text(svg, encoding="utf-8")
    sc = Scope()
    sc.add(str(d))
    pages = PageChecker()
    ctx = ToolContext(sc, _ctx(d, tmp_path).changes, session_id="s1", pages=pages, vision=True)
    try:
        r = code_tools()["check_page"].run({"url": str(p)}, ctx)
        assert not r.failed, r.text
        assert "Selector \"body\"" not in r.text
        assert "动态鹈鹕" in r.text
        assert r.images and len(r.images[0]) > 500
    finally:
        pages.close()
