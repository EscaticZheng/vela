"""代码模式里「把做出来的东西跑起来看看」的两样工具：后台程序、打开本机页面检查。

run_command 等命令结束才返回，起一个开发服务器就是干等到超时、再被杀掉；而做网页应用最要紧的一步
正是跑起来看看。后台程序的进程管理在 processes.py，页面检查在 page_check.py，这里只是给模型的工具外形。
"""

from __future__ import annotations

import re

from . import cmd_sandbox
from .code_tools import WAIT_MAX, _clip, code_env, fmt_secs, writable_roots
from .tools import Tool, ToolContext, ToolResult, _fn


def _proc_view(p, lines: int = 40) -> str:
    took = fmt_secs(p.elapsed())
    st = (f"运行中，已运行 {took}" if p.running
          else f"已退出，退出码 {p.exit_code}，共运行 {took}" if p.exit_code is not None else f"已退出，共运行 {took}")
    head = f"[{p.id}] {st}：{p.command}"
    if p.urls:
        head += "\n本机地址：" + "、".join(p.urls)
    log = list(p.lines)[-lines:]
    return head + "\n--- 最近的输出 ---\n" + ("\n".join(log) if log else "（还没有输出）")


def _mine(ctx: ToolContext, pid) -> object | None:
    p = ctx.procs.get(str(pid or "")) if ctx.procs else None
    return p if p and p.session_id == ctx.session_id else None


def process_tools() -> list[Tool]:
    def start_process(a: dict, ctx: ToolContext) -> ToolResult:
        if ctx.procs is None:
            return ToolResult("错误：这里不能启动后台程序")
        cmd = str(a.get("command") or "").strip()
        if not cmd:
            return ToolResult("错误：command 不能为空")
        cwd = ctx.scope.readable(a["cwd"]) if a.get("cwd") else ctx.scope.work_dir()
        same = ctx.procs.find_same(ctx.session_id, cmd, str(cwd))
        if same and not a.get("restart"):
            return ToolResult("这条命令已经在后台运行了，没有再起一份。改了代码要它重新加载就加 restart=true。\n"
                              + _clip(_proc_view(same)))
        if same:
            ctx.procs.stop(same.id, "模型")
            ctx.procs.wait(same, 5, None)
        try:
            pat = re.compile(a["wait_for"], re.IGNORECASE) if a.get("wait_for") else None
        except re.error as e:
            return ToolResult(f"错误：wait_for 不是合法的正则：{e}")
        try:
            p = ctx.procs.start(ctx.session_id, cmd, cwd, code_env(),
                                lambda args: cmd_sandbox.wrap(args, writable_roots(ctx), ctx.scope.readonly))
        except (RuntimeError, OSError) as e:
            return ToolResult(f"错误：{e}")
        secs = max(2, min(int(a.get("wait_seconds") or 20), 120))
        got = ctx.procs.wait(p, secs, pat, should_stop=ctx.should_stop)
        view = _proc_view(p)
        if got == "exited":
            return ToolResult("错误：程序启动后很快就退出了（启动失败，或者它本来就会自己结束——那种用 run_command）。"
                              "看输出找原因。\n" + _clip(view))
        note = {"url": "输出里已经出现本机地址。要看页面效果用 check_page 打开它。",
                "matched": "已经等到 wait_for 指定的输出。",
                "timeout": f"等了 {secs} 秒，还没看到本机地址{'或 wait_for 的输出' if pat else ''}，可能还在启动；"
                           "过一会儿用 process_output 再看。"}[got]
        return ToolResult(f"已在后台启动。{note}\n{_clip(view)}", proc=p.public())

    def _start_confirm(a: dict, ctx: ToolContext) -> dict:
        return {"title": "要在后台启动一个程序，可以吗？", "allow_label": "可以，启动",
                "body": "它会一直运行，直到你在右侧「运行中」里停掉它，或者删掉这个对话、退出程序。",
                "detail": str(a.get("command") or "").strip(),
                "deny_pill": "没启动", "deny_text": "程序没有启动。要换个做法就直接说。"}

    def process_output(a: dict, ctx: ToolContext) -> ToolResult:
        p = _mine(ctx, a.get("id"))
        if not p:
            ids = [x.id for x in (ctx.procs.for_session(ctx.session_id) if ctx.procs else [])]
            return ToolResult(f"错误：没有这个后台程序。这个对话里的有：{'、'.join(ids) or '没有'}")
        note = ""
        if a.get("wait_for") and p.running:
            try:
                pat = re.compile(a["wait_for"], re.IGNORECASE)
            except re.error as e:
                return ToolResult(f"错误：wait_for 不是合法的正则：{e}")
            ctx.procs.wait(p, max(1, min(int(a.get("wait_seconds") or 15), WAIT_MAX)), pat, since=p.total_lines,
                           should_stop=ctx.should_stop)
        elif a.get("wait_seconds") and p.running:
            # 没给 wait_for：一直等到它退出（跑完马上返回），最多 wait_seconds 秒——等转到后台的命令跑完用
            secs = max(1, min(int(a["wait_seconds"]), WAIT_MAX))
            if ctx.procs.wait(p, secs, None, should_stop=ctx.should_stop, until_exit=True) == "timeout" and p.running:
                note = (f"\n[又等了 {secs} 秒，还没跑完。"
                        + ("看输出还在往前走就接着等（再调一次 process_output）；卡住不动了就 stop_process 停掉找原因]"
                           if p.from_command else "]"))
        r = ToolResult(_clip(_proc_view(p, max(5, min(int(a.get("lines") or 60), 300)))) + note)
        if p.from_command and not p.running:
            r.proc = p.public()  # 界面「运行中」里那条跟着变成已退出
            if p.exit_code not in (0, None) and not p.stopped_by:
                r.text = "错误：" + r.text
        return r

    def stop_process(a: dict, ctx: ToolContext) -> ToolResult:
        p = _mine(ctx, a.get("id"))
        if not p:
            return ToolResult("错误：没有这个后台程序")
        ctx.procs.stop(p.id, "模型")
        ctx.procs.wait(p, 5, None)
        return ToolResult(f"已停止 [{p.id}] {p.command}", proc=p.public())

    return [
        Tool(_fn("start_process",
                 "在后台启动一个会一直运行的程序（开发服务器 npm run dev、python app.py、node server.js、watch 模式），马上返回。"
                 "会等到输出里出现本机地址（或 wait_for）、最多 wait_seconds 秒，返回编号、最近的输出和地址。"
                 "同一条命令已经在运行就不会再起一份；改了后端代码要它重新加载就加 restart=true。"
                 "会自己结束的命令（测试、构建、安装依赖）用 run_command。",
                 {"command": {"type": "string"},
                  "cwd": {"type": "string", "description": "可选，在这个子文件夹里运行（完整路径）"},
                  "wait_for": {"type": "string", "description": "可选，等输出里出现这段（正则，不区分大小写），如 ready|listening"},
                  "wait_seconds": {"type": "integer", "description": "最多等几秒，默认 20，最多 120"},
                  "restart": {"type": "boolean"}}, ["command"]),
             start_process, "exec", lambda a: f"后台启动 {str(a.get('command') or '').strip()[:80]}", _start_confirm),
        Tool(_fn("process_output", "看后台程序现在的状态、已运行多久和最近的输出（服务端报错多半在这里）。"
                                   "给 wait_for 就等之后的新输出里出现这段再返回；只给 wait_seconds 就等它跑完"
                                   "（run_command 转到后台的命令用这个，跑完马上返回，最多等 wait_seconds 秒）。",
                 {"id": {"type": "string", "description": "start_process / run_command 返回的编号，如 p1"},
                  "lines": {"type": "integer", "description": "看最后几行，默认 60"},
                  "wait_for": {"type": "string", "description": "可选，等之后的新输出里出现这段（正则）"},
                  "wait_seconds": {"type": "integer", "description": f"可选，最多等几秒（最多 {WAIT_MAX}），按还要多久估"}}, ["id"]),
             process_output, "read", lambda a: f"看了后台程序 {a.get('id') or ''} 的输出"),
        Tool(_fn("stop_process", "停掉一个后台程序（连同它起的子进程）。", {"id": {"type": "string"}}, ["id"]),
             stop_process, "proc", lambda a: f"停了后台程序 {a.get('id') or ''}"),
    ]


# ---- 打开本机页面看效果 ----
# UTF-8 中文按 Latin-1 读出来的样子：「你好」→「ä½ å¥½」
_MOJIBAKE = re.compile(r"(?:[\u00c2-\u00ef][\u0080-\u00bf]{1,2}\s?){2,}")
def page_tools() -> list[Tool]:
    from pathlib import Path

    from .page_check import PageCheckUnavailable, file_url, is_local_url

    def check_page(a: dict, ctx: ToolContext) -> ToolResult:
        if ctx.pages is None:
            return ToolResult("错误：这里不能打开页面")
        target = str(a.get("url") or "").strip()
        if not target:
            return ToolResult("错误：url 不能为空")
        root = None
        if is_local_url(target):
            url = target
        elif target.startswith(("http://", "https://")):
            return ToolResult("错误：只能打开本机地址（localhost / 127.0.0.1）或文件夹里的 .html 文件。")
        else:
            p = ctx.scope.readable(target[7:] if target.startswith("file://") else target)
            if not p.is_file():
                return ToolResult(f"错误：{p} 不存在")
            url = file_url(p)
            from .page_server import root_of
            root = root_of(p, ctx.scope.folders)
        actions = [x for x in (a.get("actions") or []) if isinstance(x, dict)]
        try:
            r = ctx.pages.check(url, actions, str(a.get("viewport") or "desktop"), shot=ctx.vision, root=root)
        except PageCheckUnavailable as e:
            # 不说怎么办，模型就自己另找浏览器：safaridriver、自己编 WKWebView 截图程序，窗口一个个弹到用户屏幕上
            return ToolResult(f"错误：{e}\n[这次没法自己看页面。不要另找办法开浏览器（safaridriver、Playwright 有头、自己编带窗口的程序），"
                              "在回复里如实说页面没看成，把页面路径用反引号写出来（如 `prototype/登录.html`），请用户点一下自己看。]")
        except Exception as e:  # noqa: BLE001
            return ToolResult(f"错误：打开页面出错：{type(e).__name__}: {e}")
        if r.get("load_error"):
            return ToolResult(f"错误：页面打不开：{r['load_error']}\n（服务还没起来？先看 process_output）")
        parts = [f"页面：{r.get('title') or '（无标题）'}  {r.get('final_url')}" + (f"  HTTP {r['status']}" if r.get("status") else "")]
        if r.get("via") == "pane":
            parts.append(f"（这台电脑没有 Edge / Chrome，是在应用右边的浏览器窗格里看的，用户也看得到；"
                         f"窗格宽 {r.get('pane_width') or '?'} 像素，viewport 参数不起作用）")
        if r["steps"]:
            parts.append("操作：\n" + "\n".join(r["steps"]))
        problems = r["errors"] + r["console"] + r["failed"]
        if r["errors"]:
            parts.append("⚠️ 页面脚本报错（多半会让功能整个不能用）：\n" + "\n".join(r["errors"]))
        if r["console"]:
            parts.append("控制台：\n" + "\n".join(r["console"]))
        if r["failed"]:
            parts.append("加载失败的请求：\n" + "\n".join(r["failed"]))
        if r["dialogs"]:
            parts.append("页面弹框（已点确定）：\n" + "\n".join(r["dialogs"]))
        garbled = bool(_MOJIBAKE.search(r.get("tree", "")))
        if garbled:
            parts.append("⚠️ 页面上的中文是乱码（UTF-8 被当成别的编码读了）：HTML 的 <head> 里加 <meta charset=\"utf-8\">，"
                         "服务端返回的 Content-Type 带上 charset=utf-8。")
        if not problems and not garbled:
            parts.append("没有脚本报错、控制台错误或失败的请求。")
        parts.append("页面结构：\n" + r.get("tree", ""))
        if r.get("png"):
            parts.append("截图见随后的图片。")
        elif r.get("shot_error"):
            parts.append(f"（这次没截到图：{r['shot_error']}。上面的结构和报错是完整的）")
        text = "\n\n".join(parts)
        bad = bool(r["errors"]) or garbled or any(s.split(". ", 1)[-1].startswith("失败") for s in r["steps"])
        return ToolResult(("错误：" if bad else "") + text, images=[r["png"]] if r.get("png") else [])

    return [Tool(_fn("check_page",
                     "用看不见的浏览器打开本机页面（开发服务器的地址，或文件夹里的 .html 文件路径），返回页面脚本报错、控制台错误、"
                     "加载失败的请求、页面结构，模型能看图时附截图。可以先按顺序做几步操作再看，用来验证按钮、表单真的能用。"
                     "做完网页、改完页面都应该用它看一眼，不要只凭代码说「已完成」。",
                     {"url": {"type": "string", "description": "http://localhost:端口/路径，或 .html 文件的完整路径"},
                      "actions": {"type": "array", "description": "可选，打开后依次做的操作",
                                  "items": {"type": "object", "properties": {
                                      "do": {"type": "string", "enum": ["click", "fill", "select", "check", "press", "wait", "goto"]},
                                      "ref": {"type": "string", "description": "页面结构里的 [ref=e12] 写 e12。没有角色的可点元素"
                                              "（div + onclick 做的列表行、卡片）用它点。ref 取自上一次 check_page 的结果："
                                              "前面的操作要和那次一模一样，新操作追加在后面"},
                                      "selector": {"type": "string", "description": "CSS 选择器"},
                                      "role": {"type": "string", "description": "或按无障碍角色找，如 button / textbox"},
                                      "name": {"type": "string", "description": "配合 role 的名字"},
                                      "text": {"type": "string", "description": "或按可见文字找"},
                                      "label": {"type": "string", "description": "或按表单标签找"},
                                      "value": {"type": "string", "description": "fill / select 的值"},
                                      "key": {"type": "string", "description": "press 的按键，如 Enter"},
                                      "ms": {"type": "integer"}, "url": {"type": "string"}}, "required": ["do"]}},
                      "viewport": {"type": "string", "enum": ["desktop", "mobile"]}}, ["url"]),
                 check_page, "read", lambda a: f"打开页面看了 {Path(str(a.get('url') or '')).name or a.get('url')}")]


# ---- 计划：步骤多的活先列出来，做一步勾一步 ----
_PLAN_STATUS = {"todo", "doing", "done"}


def plan_tool() -> Tool:
    def update_plan(a: dict, ctx: ToolContext) -> ToolResult:
        items = []
        for x in a.get("items") or []:
            if isinstance(x, str):
                x = {"text": x}
            if not isinstance(x, dict) or not str(x.get("text") or "").strip():
                continue
            st = x.get("status") if x.get("status") in _PLAN_STATUS else "todo"
            items.append({"text": str(x["text"]).strip()[:120], "status": st})
        if not items:
            return ToolResult("错误：items 不能为空")
        items = items[:20]
        done = sum(1 for x in items if x["status"] == "done")
        doing = next((x["text"] for x in items if x["status"] == "doing"), "")
        return ToolResult(f"计划已更新：{done}/{len(items)} 完成" + (f"，正在做「{doing}」" if doing else ""), plan=items)

    return Tool(_fn("update_plan",
                    "把要做的事列成清单，界面上会显示进度。三步以上的活（从零做一个应用、加一个跨几个文件的功能）先列计划，"
                    "每做完一项就再调一次更新状态（整份清单重发）。一两步就能做完的不用列。",
                    {"items": {"type": "array", "items": {"type": "object", "properties": {
                        "text": {"type": "string", "description": "这一项做什么，一句话"},
                        "status": {"type": "string", "enum": ["todo", "doing", "done"]}}, "required": ["text"]}}},
                    ["items"]),
                update_plan, "plan", lambda a: "更新了计划")
