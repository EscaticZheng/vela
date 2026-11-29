"""代码模式用到的几条 git：分支名、HEAD 里的原文、提交这次对话改过的文件。

客户机上不一定装了 git：找不到就当不是仓库，界面不出「提交」，其余照常。
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path


def _git(root: Path, *args: str, timeout: int = 20, inp: bytes | None = None) -> subprocess.CompletedProcess | None:
    exe = shutil.which("git")
    if not exe:
        return None
    from .code_tools import _kill_tree

    kw: dict = {"creationflags": 0x08000000 | 0x00000200} if sys.platform == "win32" else {"start_new_session": True}
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C.UTF-8"}
    try:
        proc = subprocess.Popen(
            [exe, *args], cwd=root, stdin=subprocess.PIPE if inp is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, **kw,
        )
    except OSError:
        return None
    try:
        out, err = proc.communicate(input=inp, timeout=timeout)
        return subprocess.CompletedProcess([exe, *args], proc.returncode, out, err)
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        try:
            proc.communicate(timeout=0.5)
        except Exception:  # noqa: BLE001
            for pipe in (proc.stdout, proc.stderr):
                try:
                    if pipe:
                        pipe.close()
                except OSError:
                    pass
        return None
    except OSError:
        return None


def _find_git_dir(folder: Path) -> Path | None:
    """向上查找 .git 目录（支持普通仓库及 worktree / submodule 的 .git 文件）。找不到直接返回 None，不用起 git.exe。"""
    try:
        cur = folder.resolve()
    except OSError:
        cur = folder
    for p in (cur, *cur.parents):
        g = p / ".git"
        if g.is_dir():
            return g
        if g.is_file():
            try:
                first = g.read_text(encoding="utf-8", errors="replace").splitlines()[0].strip()
            except (OSError, IndexError):
                return None
            if first.lower().startswith("gitdir:"):
                target = Path(first.split(":", 1)[1].strip())
                return target if target.is_absolute() else (p / target).resolve()
            return None
    return None


def repo_root(folder: Path) -> Path | None:
    if _find_git_dir(folder) is None:
        return None
    r = _git(folder, "rev-parse", "--show-toplevel")
    if not r or r.returncode:
        return None
    return Path(r.stdout.decode("utf-8", "replace").strip())


def branch(folder: Path) -> str:
    """优先直接读 .git/HEAD（零进程启动，避免 Windows 上首次起 git.exe 被杀软扫描卡住）。"""
    gdir = _find_git_dir(folder)
    if gdir is None:
        return ""
    head = gdir / "HEAD"
    try:
        line = head.read_text(encoding="utf-8", errors="replace").strip()
        if line.startswith("ref:"):
            ref = line.split(":", 1)[1].strip()
            return ref.removeprefix("refs/heads/")
        if re.fullmatch(r"[0-9a-fA-F]{7,40}", line):
            return line[:7]
    except OSError:
        pass
    r = _git(folder, "rev-parse", "--abbrev-ref", "HEAD", timeout=5)
    if not r or r.returncode:
        return ""
    b = r.stdout.decode("utf-8", "replace").strip()
    if b == "HEAD":  # 游离 HEAD：给短哈希
        r = _git(folder, "rev-parse", "--short", "HEAD", timeout=5)
        b = r.stdout.decode().strip() if r and not r.returncode else ""
    return b


_GITIGNORE = "node_modules/\n.venv/\nvenv/\n__pycache__/\n*.pyc\ndist/\nbuild/\n*.log\n.DS_Store\nThumbs.db\n"


def init(folder: Path) -> bool:
    """新项目：git init + 一份常见的 .gitignore。没装 git 就算了，返回 False。"""
    if repo_root(folder):
        return True
    r = _git(folder, "init", "-q")
    if not r or r.returncode:
        return False
    gi = folder / ".gitignore"
    if not gi.exists():
        gi.write_text(_GITIGNORE, encoding="utf-8")
        # 先有一个提交：之后「提交」按钮按文件提交时不用处理「还没有任何提交」这种特例
        _git(folder, "add", ".gitignore")
        _git(folder, *_identity(folder), "commit", "-qm", "新建项目")
    return True


def _identity(root: Path) -> list[str]:
    """没设置过提交人的电脑（业务人员的办公机几乎都是）用系统用户名顶上，不让第一次提交卡在 git config 上。"""
    name = _git(root, "config", "user.name")
    email = _git(root, "config", "user.email")
    if name and not name.returncode and email and not email.returncode:
        return []
    user = os.environ.get("USERNAME") or os.environ.get("USER") or "vela"
    return ["-c", f"user.name={user}", "-c", f"user.email={user}@localhost"]


def commit(folder: Path, paths: list[Path], message: str) -> tuple[bool, str]:
    """只提交这些文件（删掉的也算）。返回 (成功, 短哈希或原因)。"""
    root = repo_root(folder)
    if not root:
        return False, "这个文件夹不是 git 仓库"
    rels = []
    real_root = os.path.realpath(root)
    for p in paths:
        rel = os.path.relpath(os.path.realpath(p), real_root)  # realpath 对已删掉的文件也能用
        if not rel.startswith(".."):
            rels.append(rel)
    if not rels:
        return False, "没有可提交的文件"
    r = _git(root, "add", "-A", "--", *rels)
    if not r or r.returncode:
        return False, _err(r)
    r = _git(root, *_identity(root), "commit", "-F", "-", "--", *rels, inp=message.encode("utf-8"), timeout=60)
    if not r or r.returncode:
        out = _err(r)
        if "user.email" in out or "Please tell me who you are" in out:
            return False, "git 还没设置提交人。先在命令行运行 git config --global user.name / user.email。"
        return False, out
    r = _git(root, "rev-parse", "--short", "HEAD")
    return True, r.stdout.decode().strip() if r and not r.returncode else ""


def _err(r: subprocess.CompletedProcess | None) -> str:
    if r is None:
        return "git 运行不了"
    return (r.stderr or r.stdout).decode("utf-8", "replace").strip()[-600:] or f"git 退出码 {r.returncode}"
