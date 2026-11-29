"""给模型的桌面软件工具：列窗口、看窗口（控件编号 + 截图）、点、打字、按键、滚动。

评测（eval/reports/2026-10-26）定下的几条：
- 只给截图按坐标点又慢又不稳，还会「做了却说没做」；叠控件编号后 9/9。所以默认按编号操作，坐标只兜底。
- 每次操作完都把窗口重新看一遍再返回，界面没变要明说（原地连点十几次是坐标模式失败的形状）。
- 打字要能「先清空再输入」：模型自己按 Ctrl+A 后常再点一下输入框，选中状态被点掉，新内容接在旧内容后面。

和用户共用电脑：不因为用户动了鼠标就停；别的程序跑到前面不跟过去，用户正在按键 / 点鼠标先等他停手（service.wait_for_user），
全局停止键由外壳在轮次进行中注册。

确认：每个对话第一次动鼠标键盘先问一次（告诉用户中间可以用电脑、怎么叫停）；点「提交 / 发送 / 删除 / 保存」这类按钮、
按 Ctrl+S / Alt+F4 每次都问，「这次对话里不再问」也关不掉——同浏览器通道。
"""

from __future__ import annotations

import re
import sys
import time

from ..tools import Tool, ToolContext, ToolResult, _fn
from ..web_tools import is_outward
from .service import DesktopService

SETTLE = 0.5  # 操作之后等界面反应再看

_KEY_OUTWARD = {"ctrl+s": "保存", "alt+f4": "关闭窗口", "ctrl+p": "打印", "ctrl+w": "关闭", "ctrl+q": "退出程序"}
_MAC = sys.platform == "darwin"
# 外壳在轮次进行中注册的全局停止键（app/main.js 的 STOP_ACCELERATOR），模型不许按它
STOP_KEY_LABEL = "⌘⌥X" if _MAC else "Ctrl+Alt+X"


def _svc(ctx: ToolContext) -> DesktopService:
    if ctx.desktop is None:
        raise LookupError("这台电脑上不能操作桌面软件")
    return ctx.desktop  # type: ignore[return-value]


def _run(fn):
    def run(a: dict, ctx: ToolContext) -> ToolResult:
        try:
            svc = _svc(ctx)
            if ctx.confirmed:  # 点过「可以，开始吧」：这个对话后面不再问（对外动作照样每次问）
                svc.allowed.add(ctx.session_id)
            text, images = svc.call(fn, svc, a, ctx)
        except LookupError as e:
            return ToolResult(f"错误：{e}")
        except Exception as e:  # noqa: BLE001
            return ToolResult(f"错误：{type(e).__name__}: {str(e).splitlines()[0][:300] if str(e) else ''}")
        return ToolResult(text, images=images)
    return run


def _after(svc: DesktopService, ctx: ToolContext, done: str) -> tuple[str, list[bytes]]:
    time.sleep(SETTLE)
    try:
        moved = svc.follow_foreground()
    except LookupError as e:  # 操作本身做了，只是窗口没了：别报成这一下失败
        return f"{done}\n{e}", []
    return svc.look(ctx.vision, done + "\n" + moved, after_action=not moved)


def _focus_window(svc: DesktopService) -> None:
    """动手前把窗口提到最前：用户可能刚点过别的窗口，键盘输入会打到别处去。用户正在按键 / 点鼠标就先等他停手。"""
    if svc.win is None:
        raise LookupError("还没选要操作的窗口：先用 desktop_windows 列出窗口，再用 desktop_look 打开其中一个。")
    svc.wait_for_user()
    svc.backend.activate(svc.win)


def _first_card(svc: DesktopService, ctx: ToolContext) -> dict | None:
    if ctx.session_id in svc.allowed:
        return None
    title = svc.win.title if svc.win else "桌面软件"
    if ctx.routine:  # 到点自己开始的：人多半正在用电脑，或者不在。点了才动，等多久都行
        return {"title": f"例行任务「{ctx.routine}」要用鼠标键盘操作「{title}」了，现在方便吗？",
                "body": f"在你点「开始」之前我不会动鼠标键盘。你正在用电脑的话，等方便的时候再点就行，这张卡会一直等着。"
                        f"开始以后你在打字、点鼠标时我会先等你停手；想让我停下，按 {STOP_KEY_LABEL} 或点「停止」。",
                "always": True, "allow_label": "开始", "deny_label": "这次不做了", "deny_pill": "没操作",
                "deny_text": "这次没有做。方便的时候在「例行任务」里点「现在做一次」。"}
    return {"title": f"要开始操作「{title}」了，可以吗？",
            "body": f"接下来我会移动鼠标、敲键盘。中间你可以点开别的东西，我不会去碰别的程序的窗口；你在打字、点鼠标时我会先等你停手。"
                    f"想让我停下，按 {STOP_KEY_LABEL} 或点「停止」。",
            "always": True, "allow_label": "可以，开始吧", "deny_pill": "没操作",
            "deny_text": "没有动鼠标键盘。要换个做法就直接说。"}


def _outward_card(svc: DesktopService, what: str, verb: str = "点") -> dict:
    where = f"「{svc.win.title}」里" if svc.win else ""
    return {"title": f"要在{where}{verb}「{what}」，可以吗？",
            "body": "这一步可能把内容交出去、存下来或关掉窗口，做了可能撤不回来。", "always": True,
            "allow_label": f"可以，{verb}吧", "deny_pill": f"没{verb}", "deny_text": f"没有{verb}「{what}」。要换个做法就直接说。"}


def _norm_key(k: str) -> str:
    """Mac 上 Ctrl 就是 ⌘（mac.py），Cmd+S 和 Ctrl+S 是同一个键，确认规则按同一个查。"""
    k = re.sub(r"\s+", "", k).lower().replace("control+", "ctrl+")
    return re.sub(r"(?:cmd|command|⌘|meta)\+", "ctrl+", k)


def _is_stop_key(k: str) -> bool:
    return set(_norm_key(k).replace("option", "alt").replace("⌥", "alt+").split("+")) - {""} == {"ctrl", "alt", "x"}


_NOT_TYPEABLE = {"按钮", "勾选框", "单选框", "链接", "菜单项", "页签", "滑块", "图片", "文字", "状态栏", "表头"}


def desktop_tools() -> list[Tool]:
    tools: list[Tool] = []

    def windows(svc: DesktopService, a: dict, ctx: ToolContext):
        wins = svc.list_windows()
        if not wins:
            return "电脑上没有打开的窗口。要用的软件请用户先打开。", []
        lines = [f"[{i}] {w.title}" + (f"（{w.process}）" if w.process else "") + ("（最小化了）" if w.minimized else "")
                 for i, w in enumerate(wins, 1)]
        return "打开着的窗口：\n" + "\n".join(lines) + "\n用 desktop_look 传编号或标题里的字打开其中一个。", []

    tools.append(Tool(_fn("desktop_windows", "列出电脑上打开着的窗口（标题和程序名）。操作桌面软件之前先用它找到窗口。", {}, []),
                      _run(windows), "read", lambda a: "看了打开着哪些窗口"))

    def look(svc: DesktopService, a: dict, ctx: ToolContext):
        which = str(a.get("window") or "").strip()
        if which:
            svc.win = svc.pick(which)
            svc.sig = ""
        if svc.win is None:
            raise LookupError("还没选要操作的窗口：先用 desktop_windows 列出窗口，再传 window 打开其中一个。")
        svc.wait_for_user()
        svc.backend.activate(svc.win)
        time.sleep(0.2)
        return svc.look(ctx.vision)

    tools.append(Tool(_fn("desktop_look", "看一个桌面软件窗口：把它提到最前，返回可操作控件的编号清单（和截图上的红色数字对应）。"
                                          "不传 window 就再看一次当前窗口。",
                          {"window": {"type": "string", "description": "desktop_windows 里的编号，或窗口标题里的几个字"}}, []),
                      _run(look), "read",
                      lambda a: f"看了「{a['window']}」窗口" if a.get("window") and not str(a["window"]).isdigit() else "看了窗口"))

    _N = {"n": {"type": "integer", "description": "控件编号（最近一次清单里的）"}}

    def click(svc: DesktopService, a: dict, ctx: ToolContext):
        _focus_window(svc)
        b = svc.backend
        if a.get("n") is not None:
            c = svc.mark(int(a["n"]))
            r = b.control_rect(c)
            if r.empty:
                raise LookupError(f"[{a['n']}]「{c.name}」现在不在屏幕上（可能被挡住或滚走了）。先 desktop_look 再看一次。")
            x, y = r.center
            what = f"[{a['n']}] {c.kind}「{c.name}」"
        else:
            cur = b.window_rect(svc.win)
            if svc.shot_size and (abs(cur.w - svc.shot_size[0]) > 2 or abs(cur.h - svc.shot_size[1]) > 2):
                # 窗口被缩放过（多半是用户）：里面的东西重新排过，按旧截图的坐标点会点到别处
                return svc.look(ctx.vision, f"没点：截图之后窗口大小变了（{svc.shot_size[0]}×{svc.shot_size[1]} → "
                                            f"{cur.w}×{cur.h}），旧截图上的坐标对不上了。下面是现在的样子，按新的编号或截图再点。\n")
            svc.origin = (cur.x, cur.y)  # 只是挪了位置：内容没变，跟着平移
            x, y = svc.to_screen(float(a["x"]), float(a["y"]))
            what = f"截图上的 ({a['x']}, {a['y']})"
        button = "right" if a.get("right") else "left"
        b.click(x, y, button=button, double=bool(a.get("double")))
        verb = "右键点了" if a.get("right") else ("双击了" if a.get("double") else "点了")
        return _after(svc, ctx, f"已{verb} {what}。")

    def click_target(a: dict, ctx: ToolContext) -> tuple[str, str]:
        """确认卡上说点的是什么；这里在事件循环里跑，只读内存里的上一次清单。"""
        svc = ctx.desktop
        if svc is None:
            return "", ""
        if a.get("n") is not None:
            try:
                c = svc.mark(int(a["n"]))
                return c.name, c.kind
            except (LookupError, ValueError):
                return "", ""
        try:
            c = svc.mark_at(*svc.to_screen(float(a.get("x", -1)), float(a.get("y", -1))))
        except (TypeError, ValueError):
            c = None
        return (c.name, c.kind) if c else ("", "")

    def click_confirm(a: dict, ctx: ToolContext) -> dict | None:
        svc = ctx.desktop
        name, kind = click_target(a, ctx)
        if svc is not None and is_outward(name) and kind in ("按钮", "菜单项", "链接", "列表项", ""):
            return _outward_card(svc, name)
        return _first_card(svc, ctx) if svc is not None else None

    def click_check(a: dict, ctx: ToolContext) -> str | None:
        svc = _svc(ctx)
        if a.get("n") is not None:
            svc.mark(int(a["n"]))
            return None
        if a.get("x") is None or a.get("y") is None:
            return "要么传控件编号 n，要么传截图坐标 x、y"
        return None

    tools.append(Tool(_fn("desktop_click", "点击窗口里的控件。优先传编号 n；清单里没有的才按截图坐标传 x、y（截图里的像素位置，左上角 0,0）。"
                                           "返回点击后的窗口。提交、发送、删除、保存这类按钮会先问用户。",
                          {**_N, "x": {"type": "number"}, "y": {"type": "number"},
                           "double": {"type": "boolean", "description": "双击"}, "right": {"type": "boolean", "description": "右键"}}, []),
                      _run(click), "desktop",
                      lambda a: f"点了 [{a['n']}]" if a.get("n") is not None else f"点了 ({a.get('x')}, {a.get('y')})",
                      click_confirm, click_check))

    def type_text(svc: DesktopService, a: dict, ctx: ToolContext):
        _focus_window(svc)
        b = svc.backend
        text = str(a.get("text") or "")
        where = ""
        if a.get("n") is not None:
            c = svc.mark(int(a["n"]))
            if c.kind in _NOT_TYPEABLE or c.kind.endswith("（只读）"):
                # 点中按钮再打字，字就丢了，空格还会把按钮按下去（10-27 Win11 实机：拿着旧编号把字打进了「向右翻页」）
                raise LookupError(f"[{a['n']}] 是{c.kind}「{c.name}」，不能往里打字。编号每次看窗口都会重排，"
                                  "用最近一次清单里输入框的编号。")
            if not b.focus(c):
                r = b.control_rect(c)
                if r.empty:
                    raise LookupError(f"[{a['n']}]「{c.name}」现在不在屏幕上。先 desktop_look 再看一次。")
                b.click(*r.center)
            where = f"在 [{a['n']}]「{c.name}」里"
        if a.get("replace"):
            b.key("ctrl+a")
            b.key("backspace")
        b.type_text(text)
        return _after(svc, ctx, f"已{where}{'清空后' if a.get('replace') else ''}输入「{text[:80]}」。")

    tools.append(Tool(_fn("desktop_type", "往输入框里打字（支持中文）。填哪个输入框就传它的编号 n（会先点中它）；不传 n 就打在当前焦点上，连着填几个框时容易填进同一个。"
                                          "输入框里已有内容、要换成新内容时传 replace=true，会先清空再输入。",
                          {**_N, "text": {"type": "string"},
                           "replace": {"type": "boolean", "description": "先清空输入框里原有的内容"}}, ["text"]),
                      _run(type_text), "desktop", lambda a: f"输入了「{str(a.get('text') or '')[:30]}」",
                      lambda a, ctx: _first_card(ctx.desktop, ctx) if ctx.desktop else None,
                      lambda a, ctx: (_svc(ctx).mark(int(a["n"])) and None) if a.get("n") is not None else None))

    def press(svc: DesktopService, a: dict, ctx: ToolContext):
        if _is_stop_key(str(a["key"])):
            raise LookupError(f"{a['key']} 是 轻舟 的停止键，按了会停掉这一轮。要的是别的快捷键就换一个。")
        _focus_window(svc)
        svc.backend.key(str(a["key"]))
        return _after(svc, ctx, f"已按 {a['key']}。")

    def press_confirm(a: dict, ctx: ToolContext) -> dict | None:
        svc = ctx.desktop
        if svc is None:
            return None
        k = _norm_key(str(a.get("key") or ""))
        if k in _KEY_OUTWARD:
            return _outward_card(svc, f"{a['key']}（{_KEY_OUTWARD[k]}）", "按")
        focused = next((c for c in svc.marks if c.focused), None)
        # 焦点在按钮上按回车 = 点那个按钮；在列表里按 Delete 可能删掉一条记录
        if focused and k in ("enter", "space") and is_outward(focused.name) and focused.kind == "按钮":
            return _outward_card(svc, focused.name)
        # Mac 上删列表里的条目 / 访达里的文件是 ⌘⌫
        deleting = ("delete", "shift+delete") + (("ctrl+backspace", "ctrl+delete") if _MAC else ())
        if k in deleting and not (focused and focused.kind.startswith("输入框")):
            return _outward_card(svc, f"{a['key']}（删除选中的内容）", "按")
        return _first_card(svc, ctx)

    key_desc = ("按键或组合键，如 Enter、Tab、Esc、Ctrl+A、Ctrl+C、F5、Down。这台是 Mac：Ctrl 按 ⌘ 处理（Ctrl+A / Ctrl+C / Ctrl+V 照常用），"
                "关窗口是 Ctrl+W、退出程序是 Ctrl+Q，Alt 是 Option。返回按键后的窗口。" if _MAC
                else "按键或组合键，如 Enter、Tab、Esc、Ctrl+A、Alt+F、F5、Down。返回按键后的窗口。")
    tools.append(Tool(_fn("desktop_key", key_desc,
                          {"key": {"type": "string"}}, ["key"]),
                      _run(press), "desktop", lambda a: f"按了 {a.get('key', '')}", press_confirm))

    def scroll(svc: DesktopService, a: dict, ctx: ToolContext):
        _focus_window(svc)
        b = svc.backend
        if a.get("n") is not None:
            x, y = b.control_rect(svc.mark(int(a["n"]))).center
        else:
            r = b.window_rect(svc.win)
            x, y = r.center
        amount = max(1, min(int(a.get("amount") or 3), 20))
        b.scroll(x, y, amount if a.get("direction") == "up" else -amount)
        return _after(svc, ctx, f"已向{'上' if a.get('direction') == 'up' else '下'}滚动 {amount} 格。")

    tools.append(Tool(_fn("desktop_scroll", "滚动鼠标滚轮。传 n 就在那个控件（列表、表格）上滚，不传在窗口中间滚。",
                          {**_N, "direction": {"type": "string", "enum": ["up", "down"]},
                           "amount": {"type": "integer", "description": "滚几格，默认 3"}}, ["direction"]),
                      _run(scroll), "desktop", lambda a: "滚动了一下",
                      lambda a, ctx: _first_card(ctx.desktop, ctx) if ctx.desktop else None))
    return tools
