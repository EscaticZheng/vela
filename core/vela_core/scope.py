"""这次对话能碰哪些文件。

聊天模式不绑定文件夹：用户拖进来的就是这次的上下文。
- 拖进来一个文件夹 → 整个文件夹可读、可改、可在里面新建。
- 拖进来一个文件 → 这个文件可读可改；它所在的文件夹里只能**新建**文件（产出放在原件旁边），
  不能读、不能改那里别的已有文件——用户给的是这一份，不是整个桌面。

- 聊天模式另有几处「存放处」（桌面 / 文稿 / 下载）：只能**新建**，不能读、不能改那里已有的文件。
  用户说「存到桌面」、或者没拖任何东西就要一份 Word 时，产出得有地方放；以前只能请用户把桌面文件夹拖进来，
  而拖进来等于把整个桌面交出去读写。新建的文件之后这次对话里能接着读改（ToolContext.created）。

代码模式的文件夹里放着好几个仓库时，没勾的仓库进 readonly：能读能搜，不能改（见 repos.py）。

包含判断一律 relative_to，不用字符串前缀（D:\\工作 是 D:\\工作2 的前缀）。
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from pathlib import Path


class OutOfScope(ValueError):
    pass


def _norm(p: str | Path) -> Path:
    return Path(os.path.abspath(os.path.expanduser(str(p))))


def _inside(p: Path, root: Path) -> bool:
    try:
        p.relative_to(root)
        return True
    except ValueError:
        return False


@dataclass
class Scope:
    folders: list[Path] = field(default_factory=list)
    files: list[Path] = field(default_factory=list)
    readonly: list[Path] = field(default_factory=list)
    save_dirs: list[Path] = field(default_factory=list)  # 只能新建的存放处，不落盘：每轮按模式给
    # 新建在存放处的文件：之后能读改，但不像用户给的文件那样把所在文件夹变成脚本的当前目录
    saved: list[Path] = field(default_factory=list)
    own: Path | None = None  # 模型自己的目录（agent_home.py）：随便读写、不用确认、不算用户文件的改动。不落盘：每轮给

    @classmethod
    def from_json(cls, d: dict | None) -> "Scope":
        d = d or {}
        return cls([Path(x) for x in d.get("folders", [])], [Path(x) for x in d.get("files", [])],
                   [Path(x) for x in d.get("readonly", [])], saved=[Path(x) for x in d.get("saved", [])])

    def to_json(self) -> dict:
        d = {"folders": [str(p) for p in self.folders], "files": [str(p) for p in self.files]}
        if self.readonly:
            d["readonly"] = [str(p) for p in self.readonly]
        if self.saved:
            d["saved"] = [str(p) for p in self.saved]
        return d

    @property
    def empty(self) -> bool:
        return not self.folders and not self.files and not self.saved

    def add(self, raw: str) -> str:
        p = _norm(raw)
        if p.is_dir():
            if any(_inside(p, f) for f in self.folders):
                return "folder"
            self.folders = [f for f in self.folders if not _inside(f, p)] + [p]
            self.files = [f for f in self.files if not _inside(f, p)]
            return "folder"
        if p.is_file():
            if not any(_inside(p, f) for f in self.folders) and p not in self.files:
                self.files.append(p)
            return "file"
        raise FileNotFoundError(raw)

    def remove(self, raw: str) -> None:
        p = _norm(raw)
        self.folders = [f for f in self.folders if f != p]
        self.files = [f for f in self.files if f != p]

    # ---- 判断 ----
    def owned(self, raw: str | Path) -> bool:
        return self.own is not None and _inside(_norm(raw), self.own)

    def _in_folder(self, p: Path) -> bool:
        return any(_inside(p, f) for f in self.folders)

    def readable(self, raw: str) -> Path:
        p = _norm(raw)
        if self._in_folder(p) or p in self.files or p in self.saved or self.owned(p):
            return p
        raise OutOfScope(self._refuse(p))

    def writable(self, raw: str) -> Path:
        """改已有文件或新建文件。"""
        p = _norm(raw)
        ro = next((r for r in self.readonly if _inside(p, r)), None)
        if ro is not None:
            raise OutOfScope(f"{ro.name} 这次是只读的：用户没勾它，能读能搜、不能改。真要改它，先用 propose_plan "
                             "把这个仓库和改法列进计划，用户批准后才能改；不要换路径，也不要用命令去改。")
        if self._in_folder(p) or p in self.files or p in self.saved or self.owned(p):
            return p
        if not p.exists() and any(_inside(p, f.parent) for f in self.files):
            return p
        if not p.exists() and any(_inside(p, d) for d in self.save_dirs):
            return p
        raise OutOfScope(self._refuse(p))

    def add_created(self, p: Path) -> None:
        """这次对话新建的文件，之后也能读改。在原件旁边的算进 files；只因为在存放处才建得了的算进 saved。"""
        p = _norm(p)
        if p in self.files or p in self.saved or self._in_folder(p) or self.owned(p):
            return
        if any(_inside(p, f.parent) for f in self.files) or not any(_inside(p, d) for d in self.save_dirs):
            self.files.append(p)
        else:
            self.saved.append(p)

    def work_dir(self) -> Path | None:
        """脚本的当前目录：第一个文件夹，没有就是第一个文件所在的文件夹。"""
        if self.folders:
            return self.folders[0]
        if self.files:
            return self.files[0].parent
        return None

    def _refuse(self, p: Path) -> str:
        if p.exists() and any(_inside(p, d) for d in self.save_dirs):
            return (f"{p} 已经存在，不能覆盖（{self.describe_save_dirs()}只能新建文件，不能读改已有的）。"
                    f"改用 {unique_path(p)} 存在同一个位置，回复里告诉用户新文件名；"
                    "不要换到别的文件夹。要改原来那份就请用户把它拖进来。")
        if self.empty:
            tail = f"新产出的文件可以新建在 {self.describe_save_dirs()}。" if self.save_dirs else ""
            return (f"用户这次没有给你任何文件或文件夹，碰不了 {p}。{tail}"
                    "需要处理已有的文件就请用户把它拖进来，或点「添加文件 / 选文件夹」。")
        extra = f"；另外可以在 {self.describe_save_dirs()} 新建文件" if self.save_dirs else ""
        return (f"{p} 不在用户这次给你的范围里。能碰的只有：{self.describe()}{extra}。"
                "需要别的文件就请用户拖进来，不要换个路径再试。")

    def describe(self) -> str:
        parts = [f"文件夹 {f}（可读写、可新建）" for f in self.folders]
        if self.readonly:
            parts.append(f"其中只读（能读不能改）：{'、'.join(r.name for r in self.readonly)}")
        parts += [f"文件 {f}（可读写；产出可以新建在同一文件夹里）" for f in self.files]
        parts += [f"这次对话新建的 {f}（可读写）" for f in self.saved]
        return "；".join(parts) or "无"

    def describe_save_dirs(self) -> str:
        return "、".join(f"{label_of(d)}（{d}）" for d in self.save_dirs)


_LABELS = {"desktop": "桌面", "documents": "文稿", "downloads": "下载"}


def label_of(d: Path) -> str:
    for key, path in known_folders().items():
        if path == d:
            return _LABELS[key]
    return d.name


_known: dict[str, Path] | None = None


def known_folders() -> dict[str, Path]:
    """桌面 / 文稿 / 下载的真实位置。Windows 上可能被重定向到 OneDrive 或 D 盘，不能直接拼 home。"""
    global _known
    if _known is None:
        found = _win_known_folders() if os.name == "nt" else {}
        home = Path.home()
        for key, sub in (("desktop", "Desktop"), ("documents", "Documents"), ("downloads", "Downloads")):
            found.setdefault(key, home / sub)
        _known = {k: _norm(v) for k, v in found.items()}
    return _known


def unique_path(p: Path) -> Path:
    """重名加序号：周报.docx → 周报 (1).docx。"""
    if not p.exists():
        return p
    for i in range(1, 1000):
        q = p.with_name(f"{p.stem} ({i}){p.suffix}")
        if not q.exists():
            return q
    return p.with_name(f"{p.stem} ({int(time.time())}){p.suffix}")


def default_save_dirs() -> list[Path]:
    return [p for p in known_folders().values() if p.is_dir()]


def _win_known_folders() -> dict[str, Path]:
    import ctypes
    import uuid
    from ctypes import wintypes

    ids = {"desktop": "B4BFCC3A-DB2C-424C-B029-7FE99A87C641", "documents": "FDD39AD0-238F-46AF-ADB4-6C85480369C7",
           "downloads": "374DE290-123F-4565-9164-39C4925E467B"}
    out: dict[str, Path] = {}
    try:
        shell32, ole32 = ctypes.windll.shell32, ctypes.windll.ole32
        for key, guid in ids.items():
            buf = ctypes.create_string_buffer(uuid.UUID(guid).bytes_le)
            ptr = wintypes.LPWSTR()
            if shell32.SHGetKnownFolderPath(buf, 0, None, ctypes.byref(ptr)) == 0:
                out[key] = Path(ptr.value)
                ole32.CoTaskMemFree(ptr)
    except Exception:  # noqa: BLE001 — 取不到就退回 home 下的默认位置
        pass
    return out
