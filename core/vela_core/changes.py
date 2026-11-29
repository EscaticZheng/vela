"""每一轮改过哪些文件 + 改前的副本，撑起「撤销这次」。

规则：只有磁盘现状仍等于这一轮写完的样子才退回；之后又被人改过就跳过并说出来，
绝不覆盖用户后来的改动。新建的文件撤销时挪进回收区，不直接删。
"""

from __future__ import annotations

import hashlib
import os
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path

# 运行脚本前给整个文件夹拍快照的上限：超过就不拍，确认卡上直说「这次撤销不了」
SNAPSHOT_MAX_FILES = 2000
SNAPSHOT_MAX_BYTES = 200 * 1024 * 1024
# 版本库、依赖、构建产物：不拍快照也不搜（代码仓库里它们占了文件数的大头，且都能重新生成）
_SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", "target", "dist", ".gradle", ".idea",
              ".pytest_cache", ".mypy_cache", ".tox"}


def file_hash(p: Path) -> str | None:
    try:
        h = hashlib.sha1()
        with p.open("rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()
    except (FileNotFoundError, IsADirectoryError):
        return None


@dataclass
class Change:
    path: str
    created: bool
    backup: str | None  # 改前副本；新建的没有
    post_hash: str | None = None

    def to_json(self) -> dict:
        return {"path": self.path, "created": self.created, "backup": self.backup, "post_hash": self.post_hash}

    @classmethod
    def from_json(cls, d: dict) -> "Change":
        return cls(d["path"], d["created"], d.get("backup"), d.get("post_hash"))


def _walk(root: Path):
    for dirpath, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in _SKIP_DIRS]
        for f in files:
            yield Path(dirpath) / f


@dataclass
class TurnChanges:
    dir: Path  # data/snapshots/<turn_id>/
    items: dict[str, Change] = field(default_factory=dict)
    undoable: bool = True  # 有一次脚本运行没拍成快照就置 False
    # 整理文件挪过的 {新位置: 原位置} 和因此新建的文件夹：撤销时原样挪回去、删掉空了的文件夹，
    # 而不是「从副本放回原件 + 新位置那份扔回收区」（那样回收区里平白多一份，提示也读成「新建了 N 个」）
    moves: dict = field(default_factory=dict)
    new_dirs: list = field(default_factory=list)
    # 运行脚本前的预备份 {路径: ((mtime, size), 副本)}。整轮复用：下一次运行时没变的文件不再拷一遍，
    # 一轮里连跑十几条命令（代码模式的常态）也只拷一次；被改动的那份副本转给 items，其余轮末删掉
    _pristine: dict = field(default_factory=dict, repr=False)
    _seq: int = 0
    _run_started: float = 0.0

    def _bak(self, p: Path, prefix: str = "") -> Path:
        # 序号整轮递增：按「本次第几个」起名的话，第二次运行会覆盖第一次运行已经转给 items 的副本
        self.dir.mkdir(parents=True, exist_ok=True)
        self._seq += 1
        return self.dir / f"{prefix}{self._seq:05d}{p.suffix}"

    def before_write(self, p: Path) -> None:
        key = str(p)
        if key in self.items:
            return  # 同一轮第二次写：副本仍是这一轮最开始的样子
        if p.exists():
            bak = self._bak(p)
            shutil.copy2(p, bak)
            self.items[key] = Change(key, False, str(bak))
        else:
            self.items[key] = Change(key, True, None)

    def finalize(self) -> None:
        """轮末统一取一次哈希：脚本写的文件也在这里定格。"""
        for ch in list(self.items.values()):
            ch.post_hash = file_hash(Path(ch.path))
            if ch.created and ch.post_hash is None:
                del self.items[ch.path]  # 新建了又删掉，等于没动
        for _, bak in self._pristine.values():
            try:
                os.unlink(bak)
            except OSError:
                pass
        self._pristine = {}

    # ---- 运行脚本：前后对比整个文件夹 ----
    def snapshot_folder(self, root: Path) -> dict[str, tuple[float, int]] | None:
        """返回运行前的 {路径: (mtime, size)}；文件夹太大返回 None（不备份，这一轮撤销不了）。"""
        self._run_started = time.time()
        listing: dict[str, tuple[float, int]] = {}
        total = 0
        for fp in _walk(root):
            try:
                st = fp.stat()
            except OSError:
                continue
            listing[str(fp)] = (st.st_mtime, st.st_size)
            total += st.st_size
            if len(listing) > SNAPSHOT_MAX_FILES or total > SNAPSHOT_MAX_BYTES:
                return None
        # 脚本可能原地改任何一个文件，先都备份；没动过的留到下一次运行复用，轮末删掉
        for key, sig in listing.items():
            if key in self.items:
                continue
            old = self._pristine.get(key)
            if old and old[0] == sig:
                continue
            bak = self._bak(Path(key), "pre_")
            try:
                shutil.copy2(key, bak)
            except OSError:
                continue
            if old:
                try:
                    os.unlink(old[1])
                except OSError:
                    pass
            self._pristine[key] = (sig, str(bak))
        return listing

    def diff_folder(self, root: Path, before: dict[str, tuple[float, int]] | None) -> list[str]:
        """返回脚本改动 / 新建 / 删掉的文件。before 为 None 时按修改时间认，记下改动但撤销不了。"""
        changed: list[str] = []
        seen: set[str] = set()
        for fp in _walk(root):
            key = str(fp)
            seen.add(key)
            try:
                st = fp.stat()
            except OSError:
                continue
            if before is None:
                if st.st_mtime < self._run_started - 1:
                    continue
                old = None
            else:
                old = before.get(key)
                if old == (st.st_mtime, st.st_size):
                    continue
            changed.append(key)
            if key not in self.items:
                created = before is not None and old is None
                pre = self._pristine.pop(key, None)
                self.items[key] = Change(key, created, pre[1] if pre else None)
        # 删掉的文件：撤销时从副本放回去（undo 认 post_hash 为 None == 文件不在）
        for key in (before or {}):
            if key in seen:
                continue
            changed.append(key)
            if key not in self.items:
                pre = self._pristine.pop(key, None)
                self.items[key] = Change(key, False, pre[1] if pre else None)
        if before is None:
            self.undoable = False
        return changed

    def record_move(self, src: Path, dst: Path, new_dirs: list[Path]) -> None:
        self.moves[str(dst)] = str(src)
        self.new_dirs += [str(x) for x in new_dirs if str(x) not in self.new_dirs]

    def to_json(self) -> dict:
        return {"undoable": self.undoable, "items": [c.to_json() for c in self.items.values()],
                "moves": self.moves, "new_dirs": self.new_dirs}

    @classmethod
    def from_json(cls, d: Path, data: dict | None) -> "TurnChanges":
        data = data or {}
        tc = cls(d, undoable=data.get("undoable", True), moves=dict(data.get("moves") or {}),
                 new_dirs=list(data.get("new_dirs") or []))
        for it in data.get("items", []):
            ch = Change.from_json(it)
            tc.items[ch.path] = ch
        return tc


def undo(tc: TurnChanges, trash_dir: Path) -> dict:
    """按「现状 == 这一轮写完的样子」逐个退回。返回 {restored, removed, moved_back, skipped:[{path, reason}]}。"""
    out: dict = {"restored": [], "removed": [], "moved_back": [], "skipped": []}
    done: set[str] = set()
    for dst, src in reversed(list(tc.moves.items())):
        d_ch, s_ch = tc.items.get(dst), tc.items.get(src)
        if not d_ch or not s_ch:
            continue
        done |= {dst, src}
        if file_hash(Path(dst)) != d_ch.post_hash or Path(src).exists():
            out["skipped"].append({"path": src, "reason": "挪过去之后又被改过或挪走了，没动它"})
            continue
        Path(src).parent.mkdir(parents=True, exist_ok=True)
        shutil.move(dst, src)
        out["moved_back"].append(src)
    for ch in tc.items.values():
        if ch.path in done:
            continue
        p = Path(ch.path)
        if file_hash(p) != ch.post_hash:
            out["skipped"].append({"path": ch.path, "reason": "这之后文件又被改过，没动它"})
            continue
        if ch.created:
            trash_dir.mkdir(parents=True, exist_ok=True)
            shutil.move(str(p), trash_dir / f"{time.strftime('%Y%m%d-%H%M%S')}__{p.name}")
            out["removed"].append(ch.path)
        elif ch.backup and Path(ch.backup).exists():
            shutil.copy2(ch.backup, p)
            out["restored"].append(ch.path)
        else:
            out["skipped"].append({"path": ch.path, "reason": "改前的副本找不到了"})
    for d in sorted(tc.new_dirs, key=len, reverse=True):  # 先删深的；里面还有东西（别人放的）就留着
        try:
            os.rmdir(d)
        except OSError:
            pass
    return out
