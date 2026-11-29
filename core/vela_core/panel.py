"""代码模式右侧的改动面板：这个对话改过的文件逐行增删、跑过的命令输出、全部撤销、提交。

改动的基准是「这个对话动它之前的样子」，取自每轮的改前副本（changes.py），不是 git HEAD：
用户自己没提交的改动不算这个对话的，不该出现在这里，也不该被「全部撤销」退掉。
提交过之后，基准往后挪：只看提交之后的轮次（那些轮次的改前副本就是提交时的内容）。
"""

from __future__ import annotations

import difflib
import shutil
import time
from pathlib import Path

from . import gitinfo
from .changes import Change, TurnChanges, file_hash, undo
from .scope import Scope

MAX_DIFF_LINES = 1500  # 每个文件最多给界面这么多行
MAX_FILE_BYTES = 2_000_000


def _since(sess: dict) -> float:
    return float((sess.get("meta") or {}).get("commit", {}).get("at") or 0)


def _turns_in_play(store, sess: dict) -> list[dict]:
    """还算数的轮次：没撤销、在上次提交之后、已经结束（进行中那一轮另外从内存里取）。"""
    since = _since(sess)
    return [t for t in store.list_turns(sess["id"])
            if not t["undone"] and t["started_at"] > since and t["status"] != "running"]


def _read(p: str | None) -> bytes | None:
    if not p:
        return None
    try:
        path = Path(p)
        if path.stat().st_size > MAX_FILE_BYTES:
            return b"\x00big"
        return path.read_bytes()
    except OSError:
        return None


def _text(b: bytes) -> str | None:
    if b"\x00" in b[:8192]:
        return None
    try:
        return b.decode("utf-8")
    except UnicodeDecodeError:
        try:
            return b.decode("gbk")
        except UnicodeDecodeError:
            return None


def _hunks(old: str, new: str) -> tuple[list[dict], int, int]:
    a, b = old.splitlines(), new.splitlines()
    hunks, add, rem, shown = [], 0, 0, 0
    for group in difflib.SequenceMatcher(None, a, b, autojunk=False).get_grouped_opcodes(3):
        lines = []
        for tag, i1, i2, j1, j2 in group:
            if tag == "equal":
                lines += [{"t": " ", "o": i + 1, "n": j1 + k + 1, "s": a[i]} for k, i in enumerate(range(i1, i2))]
                continue
            if tag in ("replace", "delete"):
                lines += [{"t": "-", "o": i + 1, "s": a[i]} for i in range(i1, i2)]
                rem += i2 - i1
            if tag in ("replace", "insert"):
                lines += [{"t": "+", "n": j + 1, "s": b[j]} for j in range(j1, j2)]
                add += j2 - j1
        if shown < MAX_DIFF_LINES:
            hunks.append({"lines": lines[: MAX_DIFF_LINES - shown]})
            shown += len(lines)
    return hunks, add, rem


def session_changes(store, sess: dict, live: TurnChanges | None = None) -> dict:
    folder = Scope.from_json(sess.get("scope")).work_dir()
    # 每个文件取最早那一轮的改前副本当基准
    base: dict[str, Change] = {}
    undoable = True
    for t in _turns_in_play(store, sess):
        tc = t.get("changes") or {}
        if tc.get("items") and not tc.get("undoable", True):
            undoable = False
        for it in tc.get("items", []):
            base.setdefault(it["path"], Change.from_json(it))
    if live:
        if not live.undoable:
            undoable = False
        for ch in list(live.items.values()):
            base.setdefault(ch.path, ch)

    files, add_total, rem_total = [], 0, 0
    for path, ch in base.items():
        p = Path(path)
        cur_h = file_hash(p)
        if ch.created and cur_h is None:
            continue  # 新建了又删掉
        if not ch.created and ch.backup and file_hash(Path(ch.backup)) == cur_h:
            continue  # 改了又改回去
        cur = _read(path) if cur_h else None
        old = None if ch.created else _read(ch.backup)
        rel = _rel(p, folder)
        f = {"path": path, "rel": rel, "status": "created" if ch.created else ("deleted" if cur is None else "modified"),
             "add": 0, "rem": 0, "hunks": [], "note": ""}
        if not ch.created and ch.backup is None:
            f["note"] = "改动前的内容没留副本（文件夹太大），这里看不到逐行对比"
        else:
            ot, nt = _text(old or b""), _text(cur or b"")
            if ot is None or nt is None or old == b"\x00big" or cur == b"\x00big":
                f["note"] = "不是文本文件，或者太大，不逐行对比"
            else:
                f["hunks"], f["add"], f["rem"] = _hunks(ot, nt)
        add_total += f["add"]
        rem_total += f["rem"]
        files.append(f)
    files.sort(key=lambda f: f["rel"])
    commit = (sess.get("meta") or {}).get("commit")
    return {"folder": str(folder) if folder else "", "files": files, "add": add_total, "rem": rem_total,
            "undoable": undoable and bool(files), "last_commit": commit,
            "git": _git_info(folder)}


def _git_info(folder: Path | None) -> dict | None:
    if not folder or not gitinfo.repo_root(folder):
        return None
    return {"branch": gitinfo.branch(folder)}


def _rel(p: Path, folder: Path | None) -> str:
    try:
        return str(p.relative_to(folder)) if folder else str(p)
    except ValueError:
        return str(p)


def terminal(store, sess: dict, live_events: list[dict] | None = None) -> list[dict]:
    """这个对话跑过的命令，按时间先后。"""
    out = []
    for t in store.list_turns(sess["id"]):
        for s in (t.get("display") or {}).get("steps", []):
            if s.get("term"):
                out.append(s["term"])
    for ev in live_events or []:
        if ev.get("type") == "tool_end" and ev.get("term"):
            out.append(ev["term"])
    return out[-50:]


def undo_all(store, sess: dict, data_dir: Path) -> dict:
    """倒着一轮一轮退回。每个文件仍按「现状 == 那一轮写完的样子」判断，后来被人改过的不动。"""
    agg: dict = {"restored": [], "removed": [], "moved_back": [], "skipped": []}
    # 单个撤销过的文件：现状已经是基准，待会儿不算「又被改过」。要在下面把轮次标成已撤销之前算
    paths = {it["path"] for t in _turns_in_play(store, sess) for it in (t.get("changes") or {}).get("items", [])}
    already = {p for p in paths if (h := _history(store, sess, p)[0]) and _at_base(h)}
    for t in reversed(_turns_in_play(store, sess)):
        tc = TurnChanges.from_json(data_dir / "snapshots" / t["id"], t["changes"])
        if not tc.items:
            continue
        if not tc.undoable:
            agg["skipped"] += [{"path": c.path, "reason": "那一轮动的文件太多，没有留副本"} for c in tc.items.values()]
            continue
        res = undo(tc, data_dir / "trash")
        for k in agg:
            agg[k] += res[k]
        if res["restored"] or res["removed"] or res["moved_back"]:
            store.mark_undone(t["id"])
    # 同一个文件被好几轮改过：只报一次
    for k in ("restored", "removed", "moved_back"):
        agg[k] = list(dict.fromkeys(agg[k]))
    done = set(agg["restored"]) | set(agg["removed"]) | set(agg["moved_back"])
    agg["skipped"] = [s for s in {s["path"]: s for s in agg["skipped"]}.values() if s["path"] not in done | already]
    return agg


def _history(store, sess: dict, path: str) -> tuple[Change | None, Change | None, bool]:
    """这个文件在还算数的轮次里：最早那次（改前副本 = 基准）、最晚那次（写完的样子）、有没有被挪过。"""
    first = last = None
    moved = False
    for t in _turns_in_play(store, sess):
        tc = t.get("changes") or {}
        if path in (tc.get("moves") or {}) or path in (tc.get("moves") or {}).values():
            moved = True
        for it in tc.get("items", []):
            if it["path"] == path:
                ch = Change.from_json(it)
                first = first or ch
                last = ch
    return first, last, moved


def _at_base(ch: Change) -> bool:
    """已经是对话动它之前的样子了（单个撤销过、或者模型自己改回去了）。"""
    cur = file_hash(Path(ch.path))
    return cur is None if ch.created else bool(ch.backup) and file_hash(Path(ch.backup)) == cur


def undo_file(store, sess: dict, path: str, data_dir: Path) -> dict:
    """只退回一个文件，退到这个对话动它之前。和全部撤销同一条规则：之后被人改过的不动。"""
    first, last, moved = _history(store, sess, path)
    if first is None:
        return {"ok": False, "message": "这个对话没改过这个文件"}
    if moved:
        return {"ok": False, "message": "这个文件被挪过位置，单个撤销不了，用「全部撤销」"}
    p = Path(path)
    if file_hash(p) != last.post_hash:
        return {"ok": False, "message": "它改完之后这个文件又被改过，没动它"}
    if first.created:
        trash = data_dir / "trash"
        trash.mkdir(parents=True, exist_ok=True)
        shutil.move(str(p), trash / f"{time.strftime('%Y%m%d-%H%M%S')}__{p.name}")
        return {"ok": True, "removed": True}
    if not first.backup or not Path(first.backup).exists():
        return {"ok": False, "message": "改前的副本没留（文件夹太大），撤销不了"}
    shutil.copy2(first.backup, p)
    return {"ok": True, "removed": False}


def commit(store, sess: dict, message: str) -> dict:
    data = session_changes(store, sess)
    folder = Scope.from_json(sess.get("scope")).work_dir()
    if not data["files"]:
        return {"ok": False, "message": "这个对话没有要提交的改动"}
    ok, out = gitinfo.commit(folder, [Path(f["path"]) for f in data["files"]], message)
    if not ok:
        return {"ok": False, "message": out}
    meta = dict(sess.get("meta") or {})
    meta["commit"] = {"at": time.time(), "hash": out, "files": len(data["files"])}
    store.update_session(sess["id"], meta=meta)
    return {"ok": True, "hash": out, "files": len(data["files"])}
