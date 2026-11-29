"""代码模式每轮带给模型的项目概况：顶层有什么、怎么跑、项目说明文件、这台电脑上装了哪些工具。

这几样模型自己也能查，但每个新对话都要先花三五步 ls / cat package.json / node -v 才知道从哪下手；
更要紧的是「这台电脑上有没有 node」——客户办公机多半没有，不知道这一点，模型会写一个 npm 项目然后装不上。
放在本轮消息前面（不进 system prompt），所以每轮重新算也不打断前缀缓存。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import user_env
from .changes import _SKIP_DIRS

RULE_FILES = ("AGENTS.md", "VELA.md", "CLAUDE.md", ".vela.md")
RULES_CAP = 4000
TOP_CAP = 60
PROBE_TIMEOUT = 3.5
_TOOLS = [("node", ["node", "--version"]), ("npm", ["npm", "--version"]), ("python", None), ("git", ["git", "--version"]),
          ("java", ["java", "-version"]), ("mvn", ["mvn", "-v"]), ("go", ["go", "version"]), ("dotnet", ["dotnet", "--version"])]
_found: dict[str, str] = {}  # 工具名 -> 显示文字（装了的不会自己消失，查到一次就记住）
_missing: list[str] | None = None
_checked_at = 0.0
RECHECK_S = 20
_tc_lock = threading.Lock()


def _log(msg: str) -> None:
    print(f"[vela_env {time.strftime('%H:%M:%S')}] {msg}", file=sys.stderr, flush=True)


def _is_win_store_alias(exe: str) -> bool:
    """Windows 10/11 的 Microsoft Store 应用执行别名（0 字节占位符）：一执行会触发拉起商店或挂起。"""
    if sys.platform != "win32":
        return False
    low = exe.replace("/", "\\").lower()
    return "\\microsoft\\windowsapps\\" in low


def _run_quick(argv: list[str], timeout: float = PROBE_TIMEOUT) -> tuple[int | None, bytes]:
    """限时跑一次短命令（--version 等）。超时杀整棵进程树并限时收管道，避免 Windows 上 .cmd/孙进程握着管道永久死锁。"""
    from .code_tools import _kill_tree

    kw: dict = {"creationflags": 0x08000000 | 0x00000200} if sys.platform == "win32" else {"start_new_session": True}
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kw)
    except OSError:
        return None, b""
    try:
        out, err = proc.communicate(timeout=timeout)
        return proc.returncode, (out or b"") + (err or b"")
    except subprocess.TimeoutExpired:
        _log(f"探测超时（>{timeout:.1f}s），强制结束：{' '.join(argv)}")
        _kill_tree(proc)
        try:
            proc.communicate(timeout=0.5)
        except Exception:  # noqa: BLE001 — 孙进程没放开管道也绝不死等
            for pipe in (proc.stdout, proc.stderr):
                try:
                    if pipe:
                        pipe.close()
                except OSError:
                    pass
        return None, b""
    except OSError:
        return None, b""


def toolchain() -> str:
    """装了哪些开发工具。装了的只查一次（每个 --version 要几百毫秒，java 更慢）；
    没装的每隔一会儿再查：用户照模型说的装好 JDK 之后，不重开程序也要认得出来。"""
    global _missing, _checked_at
    with _tc_lock:
        if _missing is None or (_missing and time.monotonic() - _checked_at > RECHECK_S):
            t0 = time.monotonic()
            user_env.refresh()
            _missing = _probe_toolchain(_missing)
            _checked_at = time.monotonic()
            dt = time.monotonic() - t0
            if dt >= 1.5:
                _log(f"工具链探测完成 {dt:.1f}s（已装 {len(_found)}，未装 {len(_missing)}）")
        have = [_found[n] for n, _ in _TOOLS if n in _found]
        s = "已装：" + "、".join(have)
        if _missing:
            # 写在事实旁边：只在提示词里说一句时，模型照样去下 JDK、拉 Maven（一轮十几分钟）
            s += "。没装：" + "、".join(_missing) + "（没装的不要自己下载安装；要靠它编译、跑测试的，静态核对后告诉用户装好后用哪条命令跑）"
        return s


def _version(cmd: list[str]) -> str | None:
    exe = shutil.which(cmd[0])
    if not exe or _is_win_store_alias(exe):
        return None
    rc, out = _run_quick([exe, *cmd[1:]])
    if rc != 0:  # Mac 没装 JDK 时 /usr/bin/java 是个壳，-version 报「Unable to locate a Java Runtime」
        return None
    m = re.search(rb"\d+\.\d+(\.\d+)?", out)
    return m.group(0).decode() if m else "已安装"


def _probe_one(name: str, cmd: list[str] | None) -> tuple[str, str | None]:
    if name == "python":
        v = _version(["python3", "--version"]) or _version(["python", "--version"])
        if v:
            return name, f"python {v}"
        return name, f"python {sys.version.split()[0]}（本程序自带，命令里写 \"{sys.executable}\"；pip 装不了新包）"
    v = _version(cmd or [])
    return name, (f"{name} {v}" if v else None)


def _probe_toolchain(only: list[str] | None) -> list[str]:
    """并行查一遍（only 给了就只查这几个），查到的记进 _found，返回还没装的。"""
    todo = [(name, cmd) for name, cmd in _TOOLS if only is None or name in only]
    if not todo:
        return []
    missing = []
    # 并行探测：8 个命令同时跑，正常 <0.5s；即使个别命令卡超时也最多等 PROBE_TIMEOUT，不会串行卡几十秒
    with ThreadPoolExecutor(max_workers=min(len(todo), 8), thread_name_prefix="nx-probe") as pool:
        results = list(pool.map(lambda x: _probe_one(x[0], x[1]), todo))
    for name, val in results:
        if val is not None:
            _found[name] = val
        else:
            missing.append(name)
    return missing


def _top_level(root: Path) -> list[str]:
    try:
        entries = sorted(os.scandir(root), key=lambda e: (not e.is_dir(), e.name.lower()))
    except OSError:
        return []
    out = []
    for e in entries:
        if e.name in (".git",) or (e.name.startswith(".") and e.name not in (".env.example", ".gitignore")):
            continue
        if e.is_dir():
            out.append(e.name + "/" + ("（依赖 / 构建产物）" if e.name in _SKIP_DIRS else ""))
        else:
            out.append(e.name)
    return out


def _manifest_hints(root: Path) -> list[str]:
    hints = []
    pkg = root / "package.json"
    if pkg.is_file():
        try:
            d = json.loads(pkg.read_text(encoding="utf-8"))
            scripts = d.get("scripts") or {}
            deps = list((d.get("dependencies") or {}).keys())[:12]
            line = "package.json：scripts " + (", ".join(f"{k}=`{v}`" for k, v in list(scripts.items())[:8]) or "无")
            if deps:
                line += "；依赖 " + "、".join(deps)
            if not (root / "node_modules").is_dir():
                line += "；还没装依赖（node_modules 不存在）"
            hints.append(line)
        except (OSError, ValueError):
            hints.append("package.json（解析不了）")
    for name, what in (("pyproject.toml", "Python 项目"), ("requirements.txt", "Python 依赖清单"), ("pom.xml", "Maven 项目"),
                       ("build.gradle", "Gradle 项目"), ("go.mod", "Go 模块"), ("Cargo.toml", "Rust 项目"),
                       ("Makefile", "有 Makefile"), ("docker-compose.yml", "有 docker-compose")):
        if (root / name).is_file():
            hints.append(f"{name}：{what}")
    for venv in (".venv", "venv"):
        py = root / venv / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
        if py.exists():
            hints.append(f"项目自带虚拟环境，跑 Python 用 \"{py}\"（不要用系统的 python）")
            break
    return hints


def _rules(root: Path) -> str:
    for name in RULE_FILES:
        p = root / name
        if p.is_file():
            try:
                t = p.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                continue
            if len(t) > RULES_CAP:
                t = t[:RULES_CAP] + f"\n…[后面还有 {len(t) - RULES_CAP} 字，需要就 read_file 读 {p}]"
            return f"[项目说明 {name}（项目自己写的约定，照着做）]\n{t}"
    return ""


def describe(root: Path | None) -> str:
    if root is None or not root.is_dir():
        return ""
    top = _top_level(root)
    lines = []
    if not top:
        lines.append("[项目概况] 文件夹是空的：这是一个新项目，从零开始。")
    else:
        more = f"…还有 {len(top) - TOP_CAP} 项" if len(top) > TOP_CAP else ""
        lines.append("[项目概况] 顶层：" + "  ".join(top[:TOP_CAP]) + more)
        lines += [f"- {h}" for h in _manifest_hints(root)]
    lines.append(f"[这台电脑上的开发工具] {toolchain()}")
    rules = _rules(root)
    if rules:
        lines.append(rules)
    return "\n".join(lines)
