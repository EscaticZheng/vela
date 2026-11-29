"""代码模式的工具：在用户打开的那个文件夹里读、搜、改文件，运行命令。

和聊天模式的区别只在给谁用：这边的用户会写脚本，看得懂命令和代码，所以确认卡上直接给命令原文和改动片段，
回复里也可以贴代码。范围、改前副本、撤销、确认卡这几条规矩和聊天模式是同一套（scope / changes / agent._gate）。
"""

from __future__ import annotations

import dataclasses
import difflib
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable

from .changes import _SKIP_DIRS
from . import cmd_risk, cmd_sandbox, pylib
from .tools import Tool, ToolContext, ToolResult, _child_env, _fn, _name, ask_user_tool, file_tools, search_tree

IS_WIN = sys.platform == "win32"
CMD_TIMEOUT, CMD_TIMEOUT_MIN, CMD_TIMEOUT_MAX = 180, 5, 600
WAIT_MAX = 600  # process_output 一次最多等多久（等转到后台的命令跑完）
OUT_TO_MODEL = 8000  # 头 5K + 尾 2.5K
OUT_TO_PANEL = 20_000
LIVE_TAIL = 4000  # 跑着的命令每秒报给界面的输出末尾（字节）

# 这些命令即使选了「直接改」也照样先问：删一片、推到别人那里、改历史，撤销兜不住
_DANGER = re.compile(
    r"(\brm\s+(-[a-zA-Z]*[rRf]|--recursive|--force)|\brmdir\s+/s|\brd\s+/s|\bdel\s+/[sqf]|\berase\s+/[sqf]"
    r"|Remove-Item\b[^\n]*-Recurse|\bgit\s+(push|reset\s+--hard|clean\b|checkout\s+--\s|restore\b|rebase\b|filter-branch)"
    r"|\bformat\s+[a-zA-Z]:|\bshutdown\b|\bmkfs\b|\bdd\s+if=|\bdrop\s+(table|database)\b|\btruncate\s+table\b"
    r"|\bnpm\s+publish\b|\bpip\s+uninstall\b|\bchmod\s+-R|\bchown\s+-R)",
    re.IGNORECASE)
# 明显只读的命令：不拍文件夹快照（代码仓库里每条命令都拷一遍文件太慢）
_READONLY = re.compile(
    r"^\s*(ls|dir|cat|type|head|tail|pwd|wc|tree|where|which|whoami|echo|findstr|grep|rg|"
    r"git\s+(status|diff|log|show|branch|remote|rev-parse|blame|ls-files)|"
    r"(python|python3|node|java|npm|pip|git|mvn|go|dotnet)\s+(--version|-v|-V|version))\b")
_SHELL_OPS = re.compile(r"[>|;&`]|\$\(")
# 放到后台的写法：run_command 等不到它结束，起的进程还会在对话之外一直活着（评测里占住端口的 node 就是这么来的）
# cmd.exe 里 a & b 是「先 a 再 b」，不是放到后台，所以 & 只在 bash 下算
_BACKGROUND = re.compile(r"(?<![&>|])&(?![&>])|\bnohup\b|\bdisown\b|\bsetsid\b")
_QUOTED = re.compile(r"'[^']*'|\"(?:\\.|[^\"\\])*\"")  # 引号里的 & 是网址参数之类，不算
# 在用户屏幕上开浏览器窗口的命令：open 网址 / .html、open -a 浏览器、xdg-open；Windows 的 start 网址、explorer 网址
_BROWSER = r"(Safari|Google Chrome|Chrome|Chromium|Microsoft Edge|Edge|Firefox|Arc|Brave Browser|Opera)"
# 只认命令位置上的 open（行首、; && || | ( 之后、then / do 之后），grep -n open x.html 这类参数里的不算
_CMD_POS = r"(?:^|[;&|(`])\s*(?:(?:then|do|else|exec|xargs|sudo)\s+)?"
_POPUP = re.compile(
    _CMD_POS + r"(?:open|xdg-open|gio\s+open)\s+(?:-[a-zA-Z]+\s+)*[\"']?(?:https?://|file:|[^\s\"';&|]+\.html?\b)"
    r"|" + _CMD_POS + r"open\s+(?:-[a-zA-Z]+\s+)*-(?:a\s+[\"']?" + _BROWSER
    + r"|b\s+[\"']?com\.(?:apple\.Safari|google\.Chrome|microsoft\.edgemac))"
    r"|\bosascript\b[^\n]*tell\s+application\s+\\?[\"']?" + _BROWSER,
    re.IGNORECASE | re.MULTILINE)
_POPUP_WIN = re.compile(
    r"(?:^|[&|(])\s*(?:start|explorer(?:\.exe)?)\s+(?:\"[^\"]*\"\s+)?[\"']?(?:https?://|file:|[^\s\"'&|/][^\s\"'&|]*\.html?\b)"
    r"|(?:^|[&|(])\s*start\s+(?:\"[^\"]*\"\s+)?(?:msedge|chrome|firefox)\b"
    r"|\bStart-Process\s+[\"']?(?:https?://|msedge|chrome)",
    re.IGNORECASE | re.MULTILINE)
POPUP_HINT = ("不要从命令里打开浏览器窗口（open / start 网址、open -a 浏览器）：会弹到用户屏幕上，打断他手上的事。"
              "你要看页面用 check_page（看不见的浏览器，给截图和报错）；要给用户看，文件夹里的页面在回复里"
              "用反引号写出路径（如 `prototype/登录.html`，用户点一下就开在应用里的浏览器窗格），本机服务的地址用户在右侧「运行中」点开。")
_BACKGROUND_WIN = re.compile(r"(^|&|\|)\s*start\s+(/b\b|\"|\w)", re.IGNORECASE | re.MULTILINE)


def code_env() -> dict:
    """命令的环境：比聊天模式的脚本宽一些（npm.cmd 要 PATHEXT、git 要 HOME），但不带 1.env 里那类密钥。"""
    env = _child_env()
    for k in ("PATHEXT", "COMSPEC", "SystemDrive", "ProgramFiles", "ProgramFiles(x86)", "ProgramData",
              "USERNAME", "USER", "HOMEDRIVE", "HOMEPATH", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "OS",
              "JAVA_HOME", "MAVEN_HOME", "M2_HOME", "GRADLE_HOME", "GOPATH", "NODE_PATH", "TERM", "SHELL"):
        if k in os.environ:
            env[k] = os.environ[k]
    # 自带的 Python 排在 PATH 最后：用户自己装了 Python 就用他的，没装也有一个能用
    py_dir = str(Path(sys.executable).parent)
    env["PATH"] = env.get("PATH", "") + os.pathsep + py_dir
    # PYTHONUNBUFFERED：后台跑的 Python 服务（http.server、flask）不是终端时会攒着输出，启动行和报错迟迟看不到
    env.update({"PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1", "PYTHONUNBUFFERED": "1", "GIT_TERMINAL_PROMPT": "0"})
    # 不弹浏览器窗口：命令里起的 Python 经 PYTHONPATH 载入 nopopup/sitecustomize.py（webbrowser 不开窗、
    # Playwright 强制无头）；BROWSER=none 管 vite / create-react-app 这类启动时自动开浏览器的开发服务器
    env["PYTHONPATH"] = str(pylib.NOPOPUP_DIR)
    env["BROWSER"] = "none"
    # git 默认把中文路径写成 "\344\270\255…"，模型照着这串去找文件找不到。用环境变量设，不改用户自己的 git 配置
    if "GIT_CONFIG_COUNT" not in os.environ:
        env.update({"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.quotepath", "GIT_CONFIG_VALUE_0": "false"})
    return env


def shell_name() -> str:
    return "cmd.exe（Windows 命令提示符；可以用 && 连接，PowerShell 命令要写成 powershell -Command \"…\"）" if IS_WIN else "bash"


def fmt_secs(s: float) -> str:
    """12.3 秒 / 3 分 05 秒：告诉模型命令跑了多久，下次照着估 timeout。"""
    if s < 60:
        return f"{s:.1f} 秒"
    m, sec = divmod(int(round(s)), 60)
    return f"{m} 分 {sec:02d} 秒"


def _decode(b: bytes) -> str:
    try:
        return b.decode("utf-8")
    except UnicodeDecodeError:
        return b.decode("gbk" if IS_WIN else "utf-8", "replace")


def _kill_tree(proc: subprocess.Popen) -> None:
    from .processes import _kill_tree as _kill

    _kill(proc, grace=0.0)


# 输出里出现本机地址之后又安静了这么久、进程还没结束：它是一个服务，不是会跑完的命令
SERVER_QUIET_S = 8
REASON_SERVER = "它起了一个服务、不会自己结束"
REASON_BG = "到了设定的时间还没跑完，转到后台继续运行"


def run_shell(command: str, cwd: Path, timeout: int, should_stop=lambda: False,
              sandbox: tuple[list[Path], list[Path]] | None = None,
              progress: Callable[[float, str], None] | None = None,
              handoff: Callable[[subprocess.Popen, float, bytes], Callable[[bytes], None] | None] | None = None,
              ) -> tuple[int | None, str, str]:
    """返回 (退出码, 输出, 停下的原因)。退出码 None = 超时、被停下或认出是服务，进程树已结束。
    sandbox = (可写的文件夹, 其中只读的)：Mac 上命令只能写这些地方（见 cmd_sandbox）。
    progress(已跑秒数, 输出末尾)：跑着的时候每秒报一次。不报的话界面上一条跑半分钟的命令只有「正在运行…」，
    用户当它卡死点了停止（复现：18 页截图跑了 17 页、离跑完差 2 秒被停）。
    handoff(进程, 开始时间, 到目前的输出)：到了 timeout 还没跑完时先问它要不要接走（同 Claude Code 的转后台）。
    返回 feed 函数就是接走了：不杀进程，之后读到的输出都交给 feed（读到头交 b""），原因记 REASON_BG；
    返回 None（后台满了之类）就照旧杀掉。模型按预计耗时定 timeout，估短了也不白跑。

    输出由单独的线程读，不用 communicate：命令起的子进程如果另开了进程组（playwright 下载浏览器的子进程、
    自己 daemon 化的服务），杀掉进程组之后它还握着输出管道，communicate 会一直等到它退出，停止键也叫不醒。"""
    if IS_WIN:
        args, kw = f"chcp 65001>nul & {command}", {"shell": True, "creationflags": 0x00000200 | 0x08000000}
    else:
        bash = "/bin/bash" if Path("/bin/bash").exists() else "/bin/sh"
        # pipefail：模型爱写 `pytest | tail -20`，不加的话退出码是 tail 的 0，失败的测试看起来像通过了
        pre = "set -o pipefail; " if bash.endswith("bash") else ""
        args, kw = [bash, "-c", pre + command], {"start_new_session": True}
        if sandbox:
            args = cmd_sandbox.wrap(args, *sandbox)
    from .processes import _URL, track_popen, untrack_popen  # processes 不 import 这里，没有环

    proc = subprocess.Popen(args, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, env=code_env(), **kw)
    track_popen(proc)
    handed_off = False
    try:
        chunks: list[bytes] = []
        last_out = [time.time()]
        sink: list[Callable[[bytes], None] | None] = [None]  # 转到后台之后，读到的输出交给它
        lock = threading.Lock()

        def _pump() -> None:
            while True:
                b = proc.stdout.read1(65536)
                with lock:
                    feed = sink[0]
                    if b and feed is None:
                        chunks.append(b)
                        last_out[0] = time.time()
                if feed is not None:
                    try:
                        feed(b)
                    except Exception:  # noqa: BLE001 — 后台那边出错也要接着排空管道，不然命令写满管道就卡住
                        pass
                if not b:
                    return

        reader = threading.Thread(target=_pump, daemon=True)
        reader.start()

        t0 = time.time()
        reason = ""
        next_tick = t0 + 1
        while proc.poll() is None:
            try:  # 不用 sleep 轮询：命令一结束就醒，不白等最多 0.2 秒（基准里每条命令固定多花 0.4 秒）
                proc.wait(timeout=0.2)
                break
            except subprocess.TimeoutExpired:
                pass
            now = time.time()
            if progress and now >= next_tick:
                next_tick = now + 1
                try:
                    progress(now - t0, _tail(chunks))
                except Exception:  # noqa: BLE001 — 报进度出错不能把命令拖垮
                    pass
            if should_stop():
                reason = "用户停下了这一轮"
            elif now - t0 > timeout:
                reason = f"超过 {timeout} 秒"
                if handoff:
                    with lock:
                        try:
                            feed = handoff(proc, t0, b"".join(chunks))
                        except Exception:  # noqa: BLE001 — 接不走就照旧杀掉
                            feed = None
                        sink[0] = feed
                    if feed is not None:
                        handed_off = True
                        return None, _decode(b"".join(chunks)), REASON_BG
            elif now - last_out[0] > SERVER_QUIET_S and _URL.search(_decode(b"".join(chunks[-50:]))):
                # python -m http.server 这类：第一行就打出地址，然后一声不吭地挂到超时（默认 180 秒、最多 600）
                reason = REASON_SERVER
            if reason:
                _kill_tree(proc)
                break
        # bash 已经结束；还握着管道的只剩脱离了进程组的子进程，等一下就不等了（线程是 daemon，不拦退出）
        reader.join(3)
        out = _decode(b"".join(chunks))
        if reader.is_alive() and not reason:
            out += "\n[命令本身已结束，但它起的后台进程还在运行（另开了进程组）；要一直运行的程序请用 start_process]"
        if reason:
            proc.wait()
        return (None if reason else proc.returncode), out, reason
    finally:
        if not handed_off and proc.poll() is None:
            _kill_tree(proc)
        untrack_popen(proc)


def _tail(chunks: list[bytes], n: int = LIVE_TAIL) -> str:
    """输出末尾 n 字节：只拼最后几块，输出几 MB 的命令每秒也不整份重拼。"""
    got, size = [], 0
    for b in reversed(chunks[-200:]):
        got.append(b)
        size += len(b)
        if size >= n:
            break
    raw = b"".join(reversed(got))[-n:]
    return raw.decode("utf-8", "replace").lstrip("\ufffd")


def _clip(text: str, cap: int = OUT_TO_MODEL) -> str:
    if len(text) <= cap:
        return text
    head, tail = text[: cap * 5 // 8], text[-cap * 5 // 16:]
    return f"{head}\n…[中间省略 {len(text) - len(head) - len(tail)} 字]…\n{tail}"


def _rel(p: Path, ctx: ToolContext) -> str:
    root = ctx.scope.work_dir()
    try:
        return str(p.relative_to(root)) if root else str(p)
    except ValueError:
        return str(p)


def _mini_diff(old: str, new: str, name: str) -> str:
    lines = list(difflib.unified_diff(old.splitlines(), new.splitlines(), name, name, n=1, lineterm=""))[2:]
    return "\n".join(lines[:60]) + ("\n…" if len(lines) > 60 else "")


def writable_roots(ctx: ToolContext) -> list[Path]:
    """命令能写的：打开的文件夹 + 模型自己的目录（agent_home.py，下载、装技能用）。"""
    return list(ctx.scope.folders) + ([ctx.scope.own] if ctx.scope.own else [])


def code_tools() -> dict[str, Tool]:
    base = {t.name: t for t in file_tools()}
    tools: list[Tool] = [base["list_directory"], base["read_file"], base["read_excel"]]

    # ---- 搜 ----
    def search_files(a: dict, ctx: ToolContext) -> ToolResult:
        root = ctx.scope.readable(a.get("path") or str(ctx.scope.work_dir() or ""))
        return search_tree(root, a, ctx, files=_iter_files, rel=lambda fp: _rel(fp, ctx), decode=_decode)

    tools.append(Tool(_fn("search_files", "在文件夹里按内容搜文本，返回「相对路径:行号: 那一行」（Word / PDF / PPT 也能搜，命中带页码）。默认按字面、不区分大小写。"
                                          "找某个函数 / 变量 / 报错在哪，先用它，不要逐个读文件。",
                          {"pattern": {"type": "string"},
                           "path": {"type": "string", "description": "可选，只搜这个子文件夹或文件（完整路径）"},
                           "glob": {"type": "string", "description": "可选，只搜匹配的文件，如 *.py"},
                           "regex": {"type": "boolean"}, "case_sensitive": {"type": "boolean"}}, ["pattern"]),
                      search_files, "read", lambda a: f"搜了「{str(a.get('pattern') or '')[:40]}」"))

    # ---- 读依赖包里的类 ----
    def read_dependency(a: dict, ctx: ToolContext) -> ToolResult:
        from . import dep_source

        return ToolResult(dep_source.read(str(a.get("class_name") or ""), list(ctx.scope.folders),
                                          group=str(a.get("group") or ""), artifact=str(a.get("artifact") or ""),
                                          version=str(a.get("version") or ""), start_line=a.get("start_line"),
                                          end_line=a.get("end_line")))

    tools.append(Tool(_fn("read_dependency",
                          "读项目依赖包（Maven / Gradle 的 jar）里某个类的源码：项目代码 import 了、文件夹里却搜不到的类，"
                          "比如 com.alibaba.excel.support.ExcelTypeEnum。先找本机缓存，没有就从单位的 Maven 镜像 / 项目 pom 里的仓库下载；"
                          "只有编译后的 jar 时列出字段、方法签名和字符串常量。改动要依赖这种类的行为（返回值格式、方法签名）时，先用它读，不要凭印象。"
                          "结果第一行写着读的是哪个包的哪个版本。",
                          {"class_name": {"type": "string", "description": "完整类名，从 import 那一行抄"},
                           "group": {"type": "string", "description": "可选，pom 里这个依赖的 groupId（找不到时再传）"},
                           "artifact": {"type": "string", "description": "可选，pom 里这个依赖的 artifactId"},
                           "version": {"type": "string", "description": "可选，版本；不传就用项目 pom 里写的，没写用仓库最新版"},
                           "start_line": {"type": "integer"}, "end_line": {"type": "integer"}}, ["class_name"]),
                      read_dependency, "read", lambda a: f"读了依赖 {str(a.get('class_name') or '').rsplit('.', 1)[-1]}"))

    # ---- 改 ----
    def _apply_edit(a: dict, text: str) -> tuple[str, int]:
        find, rep = str(a.get("find") or ""), str(a.get("replace") or "")
        n = text.count(find)
        if not find or n == 0:
            raise ValueError("没找到要替换的原文。先 read_file 看现在的内容，按原样（含缩进）复制 find；不要凭记忆写")
        if n > 1 and not a.get("replace_all"):
            raise ValueError(f"原文在文件里出现了 {n} 次。多带几行上下文让它唯一，或者确实要全部替换就加 replace_all=true")
        return text.replace(find, rep) if a.get("replace_all") else text.replace(find, rep, 1), n

    def edit_file(a: dict, ctx: ToolContext) -> ToolResult:
        p = ctx.scope.writable(a["path"])
        if not p.is_file():
            return ToolResult(f"错误：{p} 不存在。新建文件用 write_file")
        old = p.read_text(encoding="utf-8", errors="surrogateescape")
        try:
            new, n = _apply_edit(a, old)
        except ValueError as e:
            return ToolResult(f"错误：{e}")
        if not ctx.scope.owned(p):
            ctx.changes.before_write(p)
        p.write_text(new, encoding="utf-8", errors="surrogateescape")
        return ToolResult(f"已改 {_rel(p, ctx)}：替换 {n if a.get('replace_all') else 1} 处")

    def _edit_confirm(a: dict, ctx: ToolContext) -> dict:
        p = Path(os.path.abspath(str(a.get("path") or "")))
        body, detail = "改之前会留一份副本，随时能撤回。", ""
        try:
            old = p.read_text(encoding="utf-8", errors="replace")
            new, n = _apply_edit(a, old)
            d = _mini_diff(old, new, p.name)
            add = sum(1 for x in d.splitlines() if x.startswith("+"))
            rem = sum(1 for x in d.splitlines() if x.startswith("-"))
            body = f"{n if a.get('replace_all') else 1} 处替换（+{add} −{rem} 行）。" + body
            detail = d
        except (OSError, ValueError):
            pass  # 找不到原文：执行时会报错回给模型，这里照常问
        return {"title": f"要改 {_rel(p, ctx)}，可以吗？", "body": body, "detail": detail}

    tools.append(Tool(_fn("edit_file", "改文本文件的一处：把 find 原样替换成 replace。find 要从 read_file 的结果里按原样复制"
                                       "（不含行号），带够上下文让它在文件里唯一。同一个文件改几处就调几次。新建或整个重写用 write_file。",
                          {"path": {"type": "string", "description": "文件完整路径"},
                           "find": {"type": "string"}, "replace": {"type": "string"},
                           "replace_all": {"type": "boolean", "description": "find 出现多次时全部替换"}},
                          ["path", "find", "replace"]),
                      edit_file, "write", lambda a: f"改了 {_name(a)}", _edit_confirm))

    def _write_confirm(a: dict, ctx: ToolContext) -> dict:
        p = Path(os.path.abspath(str(a.get("path") or "")))
        content = str(a.get("content") or "")
        if p.exists():
            try:
                detail = _mini_diff(p.read_text(encoding="utf-8", errors="replace"), content, p.name)
            except OSError:
                detail = ""
            return {"title": f"要整个重写 {_rel(p, ctx)}，可以吗？", "body": "改之前会留一份副本，随时能撤回。", "detail": detail}
        lines = content.splitlines()
        return {"title": f"要新建 {_rel(p, ctx)}，可以吗？", "body": f"{len(lines)} 行。", "allow_label": "可以，建吧",
                "detail": "\n".join(lines[:40]) + ("\n…" if len(lines) > 40 else "")}

    tools.append(dataclasses.replace(base["write_file"], confirm=_write_confirm))

    # ---- 运行命令 ----
    def run_command(a: dict, ctx: ToolContext) -> ToolResult:
        cwd = ctx.scope.work_dir()
        if cwd is None:
            return ToolResult("错误：还没有打开文件夹")
        cmd = str(a.get("command") or "").strip()
        if not cmd:
            return ToolResult("错误：command 不能为空")
        if a.get("cwd"):
            cwd = ctx.scope.readable(a["cwd"])
        timeout = max(CMD_TIMEOUT_MIN, min(int(a.get("timeout") or CMD_TIMEOUT), CMD_TIMEOUT_MAX))
        readonly = _is_readonly(cmd)
        befores = [] if readonly else [(r, ctx.changes.snapshot_folder(r)) for r in ctx.scope.folders]
        t0 = time.time()
        outside = bool(a.get("outside_folder"))
        sandbox = None if outside else (writable_roots(ctx), ctx.scope.readonly)
        bg: list = []  # 转到后台时接走它的那个后台程序
        bg_refused: list[str] = []

        def _handoff(proc, started, initial):
            if ctx.procs is None or not ctx.session_id:
                return None
            try:
                p, feed = ctx.procs.adopt(ctx.session_id, cmd, cwd, proc, started, initial)
            except RuntimeError as e:
                bg_refused.append(str(e))
                return None
            bg.append(p)
            return feed

        try:
            call_id = ctx.call_id
            code, out, reason = run_shell(cmd, cwd, timeout, ctx.should_stop, sandbox,
                                          lambda secs, tail: ctx.emit({"type": "tool_output", "id": call_id, "cmd": cmd,
                                                                       "cwd": str(cwd), "elapsed": int(secs), "out": tail}),
                                          handoff=_handoff)
        finally:
            changed = [c for root, before in befores for c in ctx.changes.diff_folder(root, before)]
        elapsed = round(time.time() - t0, 1)
        term = {"cmd": cmd, "cwd": str(cwd), "code": code, "out": out[-OUT_TO_PANEL:], "elapsed": elapsed,
                "stopped": reason}
        if bg:
            term["bg"] = bg[0].id
        took = f"（用时 {fmt_secs(elapsed)}）"
        head = (f"退出码 {code}{took}" if code is not None
                else f"还在运行，已转到后台：[{bg[0].id}]{took}" if bg else f"已终止：{reason}{took}")
        text = f"{head}\n{_clip(out) or '（没有输出）'}"
        if changed:
            text += "\n[这条命令改动 / 新建 / 删掉了这些文件] " + "、".join(_rel(Path(c), ctx) for c in changed[:20])
        if bg:
            text += (f"\n[到了你设的 {timeout} 秒还没跑完，没有杀掉，它在后台 [{bg[0].id}] 接着跑。"
                     f"要等它跑完：process_output id={bg[0].id} 加 wait_seconds（按还要多久估，最多 {WAIT_MAX} 秒，"
                     "跑完马上返回，没跑完可以再等）；用不着了用 stop_process 停掉；等的时候也可以先做别的。"
                     "下次类似的命令把 timeout 按这次的用时估]")
            return ToolResult(text, term=term, proc=bg[0].public())
        if reason == REASON_SERVER:
            text += ("\n[输出里打出了本机地址，之后 %d 秒没有新输出、进程也没结束，按服务处理并停掉了。"
                     "要一直运行的程序用 start_process（会给地址，之后用 check_page 打开）；"
                     "如果它其实只是慢，同样改用 start_process 跑，用 wait_for 等结果]" % SERVER_QUIET_S)
        elif reason == f"超过 {timeout} 秒":
            text += (f"\n[{bg_refused[0]}，转不到后台，只好停掉了。先 stop_process 停掉用不着的，或者把 timeout 调大（最多 {CMD_TIMEOUT_MAX}）]"
                     if bg_refused else
                     f"\n[开发服务器、watch 这类不会自己结束的程序用 start_process 放到后台；真的只是慢就把 timeout 调大，最多 {CMD_TIMEOUT_MAX}]")
        failed = code != 0
        if failed and sandbox and cmd_sandbox.available() and cmd_sandbox.looks_denied(out):
            text += cmd_sandbox.DENIED_HINT
        return ToolResult(("错误：" if failed else "") + text, term=term, changed=changed)

    def _cmd_precheck(a: dict, ctx: ToolContext) -> str | None:
        if (_POPUP_WIN if IS_WIN else _POPUP).search(str(a.get("command") or "")):
            return POPUP_HINT
        if (_BACKGROUND_WIN if IS_WIN else _BACKGROUND).search(_QUOTED.sub("''", str(a.get("command") or ""))):
            return ("不要在 run_command 里用 & / nohup / start 把程序放到后台：要一直运行的程序（开发服务器、后端）用 start_process，"
                    "它会管日志、给地址，对话结束时也能停掉。")
        return None

    def _cmd_confirm(a: dict, ctx: ToolContext) -> dict | None:
        cmd = str(a.get("command") or "").strip()
        where = ctx.scope.work_dir()
        try:
            cwd = ctx.scope.readable(a["cwd"]) if a.get("cwd") else where
        except Exception:  # noqa: BLE001 — 子文件夹不在范围里，run 会报错；这里只当看不出在哪
            cwd = None
        risk = cmd_risk.classify(cmd, cwd, ctx.scope.folders, ctx.scope.readonly, _DANGER, IS_WIN)
        if risk and risk.level == "always":
            title, body = _ALWAYS_CARDS[risk.kind]
            if risk.kind == "delete":
                title = f"这条命令会删除 {_targets(risk)}，删了撤不回，可以运行吗？" if risk.targets else title
                body = f"{risk.reason}，所以每次都会问。" if risk.reason else body
            return {"title": title, "always": True, "allow_label": "可以，运行", "body": body, "detail": cmd,
                    "deny_pill": "没运行", "deny_text": "命令没有运行。要换个做法就直接说。"}
        if a.get("outside_folder"):
            # 同 Claude Code 不套沙箱的重跑：每次都问，「直接改」也不跳过
            return {"title": "这条命令要改打开的文件夹以外的东西，可以运行吗？", "always": True, "allow_label": "可以，运行",
                    "body": "文件夹以外的改动没有副本，撤回不了，所以每次都会问。", "detail": cmd,
                    "deny_pill": "没运行", "deny_text": "命令没有运行。要换个做法就直接说。"}
        if risk and risk.level == "undoable":
            return {"title": f"这条命令会删除 {_targets(risk)}，可以运行吗？", "allow_label": "可以，运行",
                    "body": "都在打开的文件夹里，运行前留了副本，删掉的随时能撤回。", "detail": cmd,
                    "deny_pill": "没运行", "deny_text": "命令没有运行。要换个做法就直接说。"}
        if _is_readonly(cmd):
            return None
        return {"title": "要运行一条命令，可以吗？", "allow_label": "可以，运行",
                "body": f"在「{where.name if where else '文件夹'}」里运行。运行前给文件夹里的文件留了副本，文件夹里的改动随时能撤回。",
                "detail": cmd, "deny_pill": "没运行", "deny_text": "命令没有运行。要换个做法就直接说。"}

    tools.append(Tool(_fn("run_command",
                          f"在打开的文件夹里运行一条命令（shell 是 {'cmd.exe' if IS_WIN else 'bash'}），返回退出码和输出。"
                          "用来跑测试、构建、安装依赖、git 查询、执行脚本。不会自己结束的程序（开发服务器、watch）用 start_process。"
                          "timeout 按这条命令预计要跑多久来定（查询类 30、跑测试 / 装依赖 300 左右），默认 180、最多 600；"
                          "到点还没跑完不会被杀，会转到后台接着跑并返回编号，之后用 process_output 加 wait_seconds 等它跑完。"
                          "结果里有用时，下次照着估。"
                          "不要 git push / 强制重置 / 大范围删除，除非用户明确要求。",
                          {"command": {"type": "string"},
                           "cwd": {"type": "string", "description": "可选，在这个子文件夹里运行（完整路径）"},
                           "outside_folder": {"type": "boolean", "description": "命令只能写打开的文件夹、临时目录和包管理器缓存（读不限）。"
                                              "确实要写文件夹以外（用户让你改他家目录下的配置）才设 true，每次都会先问用户。"},
                           "timeout": {"type": "integer", "description": "秒，按预计耗时估，默认 180，最多 600；"
                                       "到点没跑完转后台，不会白跑"}}, ["command"]),
                      run_command, "exec", lambda a: f"运行 {str(a.get('command') or '').strip()[:80]}", _cmd_confirm,
                      _cmd_precheck))

    from .dev_tools import page_tools, plan_tool, process_tools  # dev_tools 用到这里的 code_env / _clip

    tools += process_tools() + page_tools() + [plan_tool()]
    tools.append(ask_user_tool())
    tools.append(propose_plan_tool())
    return {t.name: t for t in tools}


PLAN_MAX_STEPS = 12


def propose_plan_tool() -> Tool:
    """交一份计划等用户批准，本轮随即结束。计划里点名的只读仓库，用户点「按计划执行」时由界面开成可改。

    和 update_plan 不同：那个是做的过程中更新进度，这个是动手之前请用户拍板。
    """
    from . import repos as _repos

    def propose_plan(a: dict, ctx: ToolContext) -> ToolResult:
        summary = str(a.get("summary") or "").strip()
        steps = []
        for st in (a.get("steps") or [])[:PLAN_MAX_STEPS]:
            if isinstance(st, str):
                st = {"title": st}
            if not isinstance(st, dict) or not str(st.get("title") or "").strip():
                continue
            steps.append({"title": str(st["title"]).strip()[:120], "detail": str(st.get("detail") or "").strip()[:600]})
        if not summary or not steps:
            return ToolResult("错误：计划要有 summary（一两句话说清要做什么）和至少一个 steps")
        known = {r["name"]: r for r in _repos.summary(ctx.scope)}
        want, unknown = [], []
        for n in a.get("repos") or []:
            n = str(n).strip()
            hit = known.get(n) or next((r for k, r in known.items() if k.split("@")[0] == n), None)
            if hit and hit not in want:
                want.append(hit)
            elif not hit and n:
                unknown.append(n)
        if unknown and known:
            return ToolResult(f"错误：没有叫 {'、'.join(unknown)} 的仓库。这个文件夹里的仓库是：{'、'.join(known)}")
        q = {"kind": "plan", "question": summary, "summary": summary, "steps": steps,
             "repos": [{"name": r["name"], "writable": r["writable"]} for r in want]}
        return ToolResult("[计划已交给用户，等用户批准或提修改意见。本轮到此结束]", ends_turn=True, question=q)

    return Tool(_fn("propose_plan", "动手之前交一份计划请用户拍板，本轮随即结束。改动要动好几个文件、要改别的仓库（包括只读的仓库），"
                                    "或者有几种做法、选哪种结果差别大时用：先读清楚相关代码，再写出改哪些仓库、哪些文件、怎么改。"
                                    "用户点「按计划执行」后，计划里列的仓库会开成可改，下一轮照计划做。用户回了别的话，计划就没被批准："
                                    "只改细节就按意见改计划；否定了做法（反问、「为什么要…」「参考已有的就行」）就整份作废、重新查，"
                                    "旧计划里的任何一步都不要先做。用户没点过的选项，不要说成用户选了。"
                                    "一两处的小改动不用交计划，直接改。",
                    {"summary": {"type": "string", "description": "一两句话：要解决什么、整体怎么做"},
                     "steps": {"type": "array", "items": {"type": "object", "properties": {
                         "title": {"type": "string", "description": "这一步改什么，如「CigarBarShopRest 三处后缀判断改用 getFileSuffix」"},
                         "detail": {"type": "string", "description": "可选：具体改法、涉及的文件"}}, "required": ["title"]}},
                     "repos": {"type": "array", "items": {"type": "string"},
                               "description": "这个计划要改的仓库名（文件夹里有多个仓库时必填，含已经能改的）"}},
                    ["summary", "steps"]),
                propose_plan, "ask", lambda a: "交了一份计划")


def _iter_files(root: Path):
    for d, dirs, fs in os.walk(root):
        dirs[:] = [x for x in dirs if x not in _SKIP_DIRS and not x.startswith(".")]
        for f in fs:
            yield Path(d) / f


# 撤不回、每次都问的几类：卡片按命中的那一类说，别让 rm -f todo.json 读起来像要动远端
_ALWAYS_CARDS = {
    "delete": ("这条命令会删除文件，删了撤不回，可以运行吗？", "这类操作撤销兜不住，所以每次都会问。"),
    "push": ("这条命令会推送到远端，可以运行吗？", "推出去的东西别人可能已经拿到了，撤销兜不住，所以每次都会问。"),
    "history": ("这条命令会改动 git 历史或丢掉没提交的改动，可以运行吗？", "这类操作撤销兜不住，所以每次都会问。"),
    "other": ("这条命令的影响撤销兜不住，可以运行吗？", "所以每次都会问。"),
}


def _targets(risk: "cmd_risk.Risk") -> str:
    names = list(dict.fromkeys(risk.targets))
    return "、".join(names[:3]) + (f" 等 {len(names)} 项" if len(names) > 3 else "")


def _is_readonly(cmd: str) -> bool:
    return bool(_READONLY.match(cmd)) and not _SHELL_OPS.search(cmd)
