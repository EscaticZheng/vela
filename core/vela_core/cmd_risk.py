"""命令命中「危险」之后再细分：删的东西到底撤不撤得回。

_DANGER 只看命令长什么样，于是模型跑完测试 `rm -f todo.json`、清 `__pycache__` 也被当成「撤销兜不住」，
每次都问、点了「直接改」也跳不过（eval 里命中的 28 次全是这种）。可文件夹里的东西运行前已经拍了快照，删了照样撤得回。
所以删除类命令按目标分三档，其余危险命令（推送、改历史、删库…）不在这里放宽：

  regen     临时目录、可再生目录（__pycache__、node_modules…）——和普通命令一样处理
  undoable  打开的文件夹里、且这次快照拍得成——普通确认卡，「直接改」能跳过
  always    文件夹以外、快照拍不成、.git、看不出删的是什么（通配符、变量、子 shell）——每次都问

拿不准一律 always：放宽错了是删掉撤不回的东西，收紧错了只是多问一次。
"""

from __future__ import annotations

import os
import re
import shlex
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from .changes import SNAPSHOT_MAX_BYTES, SNAPSHOT_MAX_FILES, _SKIP_DIRS, _walk

# 快照不拍、删了能重新生成的目录。.git 不在里面（删了就没了），.idea 是 IDE 配置也不算
REGEN_DIRS = _SKIP_DIRS - {".git", ".idea"}
_RANK = {"regen": 0, "undoable": 1, "always": 2}
_SEPS = {"&&", "||", ";", "|", "&", ";;"}
_GLOB = re.compile(r"[*?\[\]{}]")


@dataclass
class Risk:
    level: str  # regen / undoable / always
    kind: str = ""  # always 时：delete / push / history / other
    reason: str = ""  # always 且 kind=delete 时：为什么撤不回
    targets: list[str] = field(default_factory=list)  # 删除类命令删的东西（给确认卡看）


def _real(p: Path) -> Path:
    return Path(os.path.realpath(p))


def _inside(p: Path, root: Path) -> bool:
    try:
        p.relative_to(root)
        return True
    except ValueError:
        return False


def _tmp_roots() -> list[Path]:
    roots = {_real(Path(tempfile.gettempdir()))}
    if os.name != "nt":
        roots.add(_real(Path("/tmp")))
    return list(roots)


def fits_snapshot(root: Path) -> bool:
    """与 changes.snapshot_folder 同一个上限：超过了那次运行就不拍快照，删掉的撤不回。"""
    n = total = 0
    for fp in _walk(root):
        try:
            total += fp.stat().st_size
        except OSError:
            continue
        n += 1
        if n > SNAPSHOT_MAX_FILES or total > SNAPSHOT_MAX_BYTES:
            return False
    return True


_HEREDOC = re.compile(r"<<-?\s*(['\"]?)(\w+)\1")
SUBSHELL = "\0subshell"  # 括号 / 花括号：之后 cd 到了哪不再可信


def _strip_heredocs(cmd: str) -> tuple[str, str]:
    """把 heredoc 正文拿出来（它是喂给 python / cat 的数据，不是 shell 命令），返回 (剩下的命令, 正文)。"""
    lines, bodies, out = cmd.split("\n"), [], []
    i = 0
    while i < len(lines):
        line = lines[i]
        m = _HEREDOC.search(line)
        out.append(_HEREDOC.sub(" ", line))
        i += 1
        if m:
            while i < len(lines) and lines[i].strip() != m.group(2):
                bodies.append(lines[i])
                i += 1
            i += 1
    return "\n".join(out), "\n".join(bodies)


def _unquoted_newlines(cmd: str, win: bool) -> str:
    """引号外的换行就是命令分隔；引号里的（跨行的 python -c "..."）原样留着。"""
    out, q, esc = [], "", False
    for ch in cmd:
        if esc:
            esc = False
        elif ch == "\\" and q != "'" and not win:
            esc = True
        elif q:
            if ch == q:
                q = ""
        elif ch == '"' or ch == "'" and not win:
            q = ch
        elif ch == "\n":
            ch = " ; "
        out.append(ch)
    return "".join(out)


def _segments(cmd: str, win: bool, danger: re.Pattern) -> list[list[str]] | None:
    """按 && ; | 换行切成一段段命令；切不动（引号没配对、heredoc 正文里有危险命令）返回 None。"""
    cmd, body = _strip_heredocs(cmd)
    if danger.search(body):
        return None
    lx = shlex.shlex(_unquoted_newlines(cmd, win), posix=not win, punctuation_chars=True)
    lx.whitespace_split = True
    try:
        toks = list(lx)
    except ValueError:
        return None
    segs: list[list[str]] = []
    cur: list[str] = []
    skip = False
    for t in toks:
        if skip:  # 重定向的目标（2>/dev/null 里的 /dev/null）不是要删的东西
            skip = False
        elif t in _SEPS:
            segs.append(cur)
            cur = []
        elif set(t) <= set("<>&") and set(t) & set("<>"):
            if cur and cur[-1].isdigit():
                cur.pop()
            skip = True
        elif set(t) <= set("(){}"):
            segs += [cur, [SUBSHELL]]
            cur = []
        else:
            cur.append(t[1:-1] if win and len(t) >= 2 and t[0] == t[-1] == '"' else t)
    segs.append(cur)
    return [s for s in segs if s]


def _rm_targets(toks: list[str], win: bool) -> list[str] | None:
    """删除类命令的目标；不是删除命令返回 None。"""
    name = toks[0].lower()
    if name == "sudo":
        return None
    out: list[str] = []
    if name == "rm":
        opts = True
        for t in toks[1:]:
            if opts and t == "--":
                opts = False
            elif opts and t.startswith("-"):
                continue
            else:
                out.append(t)
        return out
    if name in ("del", "erase", "rmdir", "rd"):
        return [t for t in toks[1:] if not re.fullmatch(r"/[a-zA-Z]", t)]
    if name == "remove-item":
        skip = False
        for t in toks[1:]:
            if skip:
                out.append(t)
                skip = False
            elif t.lower() in ("-path", "-literalpath"):
                skip = True
            elif t.startswith("-"):
                continue
            else:
                out.append(t)
        return [t.rstrip(",") for t in out]
    return None


def _cd(toks: list[str], cwd: Path | None) -> Path | None:
    args = [t for t in toks[1:] if t.lower() != "/d"]
    if len(args) != 1 or cwd is None or "$" in args[0] or "%" in args[0] or args[0].startswith("~") or args[0] == "-":
        return None
    return _real(cwd / args[0])


def classify(cmd: str, cwd: Path | None, folders: list[Path], readonly: list[Path], danger: re.Pattern,
             win: bool = os.name == "nt") -> Risk | None:
    """命令不危险返回 None；危险就给出最重的那一档。"""
    if not danger.search(cmd):
        return None
    segs = _segments(cmd, win, danger)
    if segs is None:
        return Risk("always", "delete" if _looks_delete(cmd) else _kind(cmd), "看不出这条命令具体删的是什么")
    roots = [_real(f) for f in folders]
    ro = [_real(r) for r in readonly]
    tmps = _tmp_roots()
    here = _real(cwd) if cwd else None
    worst = Risk("regen")
    fit_cache: dict[Path, bool] = {}

    def bump(r: Risk) -> None:
        nonlocal worst
        if _RANK[r.level] > _RANK[worst.level]:
            r.targets = worst.targets + r.targets
            worst = r
        else:
            worst.targets += r.targets

    for toks in segs:
        if toks[0] == SUBSHELL:
            here = None
            continue
        if toks[0].lower() in ("cd", "pushd"):
            here = _cd(toks, here)
            continue
        text = " ".join(toks)
        if not danger.search(text):
            continue
        targets = _rm_targets(toks, win)
        if targets is None:
            bump(Risk("always", _kind(text)))
            continue
        if not targets:
            bump(Risk("always", "delete", "看不出删的是什么"))
            continue
        for t in targets:
            bump(_target_risk(t, here, roots, ro, tmps, fit_cache))
    return worst


def _target_risk(t: str, here: Path | None, roots: list[Path], ro: list[Path], tmps: list[Path],
                 fit_cache: dict[Path, bool]) -> Risk:
    if _GLOB.search(t) or "$" in t or "%" in t or "`" in t or t.startswith("~"):
        return Risk("always", "delete", "用了通配符或变量，看不出删的是哪些", [t])
    p = Path(t)
    if not p.is_absolute():
        if here is None:
            return Risk("always", "delete", "看不出在哪个文件夹里删", [t])
        p = here / p
    if ".." in Path(t).parts:
        return Risk("always", "delete", "路径里有 ..", [t])
    p = _real(p)
    root = next((r for r in roots if _inside(p, r)), None)
    if root is None:
        if any(_inside(p, r) and p != r for r in tmps):
            return Risk("regen", targets=[t])
        return Risk("always", "delete", "要删的东西在打开的文件夹以外，没有副本", [t])
    if p == root:
        return Risk("always", "delete", "要删的是整个打开的文件夹", [t])
    if any(_inside(p, r) for r in ro):
        return Risk("always", "delete", "要删的东西在只读的仓库里", [t])
    parts = p.relative_to(root).parts
    if ".git" in parts:
        return Risk("always", "delete", ".git 里是版本历史，没有副本", [t])
    if any(x in REGEN_DIRS for x in parts):
        return Risk("regen", targets=[t])
    if root not in fit_cache:
        fit_cache[root] = fits_snapshot(root)
    if not fit_cache[root]:
        return Risk("always", "delete", f"「{root.name}」文件太多，运行前拍不了副本", [t])
    return Risk("undoable", targets=[t])


def _looks_delete(cmd: str) -> bool:
    return bool(re.search(r"\b(rm|del|erase|rmdir|rd|Remove-Item)\b", cmd, re.IGNORECASE))


def _kind(text: str) -> str:
    if re.search(r"\bgit\s+push\b|\bnpm\s+publish\b", text, re.IGNORECASE):
        return "push"
    if re.search(r"\bgit\s+(reset|clean|checkout|restore|rebase|filter-branch)\b", text, re.IGNORECASE):
        return "history"
    if _looks_delete(text):
        return "delete"
    return "other"
