"""代码模式：一个文件夹里放着好几个仓库时，这次改哪几个由用户勾，其余只读。

每个仓库通常是一个单独的服务。线上真题回放里，提示词写了「修在出问题的那个服务」，长任务照样去别的服务
加接口、加兜底；后来按「第一个改的仓库就是用户要的」去猜，模型一上来就改错仓库时又猜错。
所以写入范围不猜，由人声明（同 Claude Code 的 --add-dir、Codex 的 writable_roots）：
- 打开文件夹时用户勾这次要改的仓库，没勾的进 Scope.readonly：能读能搜，写工具直接拒绝；
- 要改只读的仓库，模型用 propose_plan 把仓库列进计划，用户点「按计划执行」时界面把它们加进可改范围；
- 命令（run_command）绕得过写工具，跑完按改动记录查一遍，改到只读仓库的在结果里说出来。

只认文件夹下面那一层带 .git 的目录；文件夹本身就是仓库时不分（只有一个服务）。
"""

from __future__ import annotations

import os
from pathlib import Path

from .scope import Scope


def list_repos(folder: Path | str | None) -> list[Path]:
    if not folder:
        return []
    root = Path(folder)
    if not root.is_dir() or (root / ".git").exists():
        return []
    try:
        entries = sorted(os.scandir(root), key=lambda e: e.name.lower())
    except OSError:
        return []
    return [Path(e.path) for e in entries if e.is_dir() and not e.name.startswith(".") and (Path(e.path) / ".git").exists()]


def set_writable(scope: Scope, writable: list[str] | None) -> list[str]:
    """按仓库名设可改范围；返回认不出的名字。writable=None 等于一个都不勾。"""
    repos = list_repos(scope.work_dir())
    names = {r.name for r in repos}
    want = set(writable or [])
    scope.readonly = [r for r in repos if r.name not in want]
    return sorted(want - names)


def add_writable(scope: Scope, names: list[str]) -> list[str]:
    want = set(names)
    scope.readonly = [r for r in scope.readonly if r.name not in want]
    return [r.name for r in scope.readonly]


def summary(scope: Scope) -> list[dict]:
    ro = {str(p) for p in scope.readonly}
    return [{"name": r.name, "path": str(r), "writable": str(r) not in ro} for r in list_repos(scope.work_dir())]


def context_line(scope: Scope) -> str:
    """每轮给模型的那一行：哪些能改、哪些只读。"""
    rows = summary(scope)
    if len(rows) < 2:
        return ""
    can = [r["name"] for r in rows if r["writable"]]
    ro = [r["name"] for r in rows if not r["writable"]]
    s = f"[仓库] 这个文件夹里有 {len(rows)} 个仓库，每个通常是一个单独的服务。"
    s += f"这次可以改：{'、'.join(can)}。" if can else "用户这次一个都没勾，全部只读。"
    if ro:
        s += f"只读（能读能搜，不能改）：{'、'.join(ro)}。要改只读的仓库，先用 propose_plan 把它列进计划，用户批准后才能改。"
    return s


def readonly_of(scope: Scope, path: str | Path) -> Path | None:
    p = Path(os.path.abspath(str(path)))
    for r in scope.readonly:
        try:
            p.relative_to(r)
            return r
        except ValueError:
            continue
    return None


# ---- 文件夹记住的勾选 ----
# 勾哪几个仓库是对这个文件夹的判断（这个项目平时改前端还是后端），不是对某一次对话的：记在文件夹上，
# 新对话沿用，不再每次弹窗。计划被批准时临时放开的仓库只算那个对话，不改这里。

def writable_names(scope: Scope) -> list[str] | None:
    """这个对话现在可改的仓库名；文件夹里不足两个仓库时不分，返回 None。"""
    rows = summary(scope)
    return [r["name"] for r in rows if r["writable"]] if len(rows) >= 2 else None


def backfill_folders(store) -> None:
    """早于文件夹列表的库：从代码模式的对话里补一份，勾选取每个文件夹最近那个对话的。只在表空时跑一次。"""
    if store._q("SELECT 1 FROM folders LIMIT 1"):  # 藏起来的也算：表里有过东西就不再补
        return
    for s in sorted(store.list_sessions("code"), key=lambda x: x["updated_at"]):
        scope = Scope.from_json(s.get("scope"))
        if not scope.folders:
            continue
        folder = str(scope.folders[0])
        store.folder_touch(folder, s["updated_at"])
        names = writable_names(scope)
        if names is not None:
            store.folder_set_writable(folder, names)
