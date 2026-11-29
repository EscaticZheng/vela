"""「新文件到了就做」的例行任务看文件夹用的：列一层、比上次、等文件写完。

不用文件系统的变化通知（watchdog 这类）：共享盘、被透明加密的目录上常常收不到，杀软还可能拦；
例行任务本来就每 20 秒看一次，列一层文件夹很便宜。只看顶层，不进子文件夹（下载、日报文件夹一般是平的）。

算「来了」的：新名字，或者同名但大小 / 修改时间变了（不少单位每天覆盖同一个《今日日报.xlsx》）。
不算的：Office 打开时的锁文件（~$开头）、隐藏文件、下载 / 复制到一半的临时文件。
"""

from __future__ import annotations

import fnmatch
import os
from pathlib import Path

MAX_ENTRIES = 5000
_TEMP_SUFFIX = (".tmp", ".crdownload", ".part", ".partial", ".download", ".swp", ".lock")
_SKIP_NAMES = {"thumbs.db", "desktop.ini", ".ds_store"}

Listing = dict[str, list[float]]  # {文件名: [修改时间, 大小]}


def _skip(name: str) -> bool:
    low = name.lower()
    return low.startswith(("~$", ".")) or low.endswith(_TEMP_SUFFIX) or low in _SKIP_NAMES


def matches(name: str, pattern: str) -> bool:
    # Windows 上文件名不分大小写，Mac 默认也不分：一律按不分大小写比
    return not pattern or fnmatch.fnmatch(name.lower(), pattern.lower())


def listing(folder: str | Path, pattern: str = "") -> Listing | None:
    """文件夹顶层对得上的文件；打不开（共享盘没连上、被删了）返回 None。"""
    out: Listing = {}
    try:
        with os.scandir(folder) as it:
            for i, e in enumerate(it):
                if i > MAX_ENTRIES:
                    break
                if _skip(e.name) or not matches(e.name, pattern):
                    continue
                try:
                    if not e.is_file(follow_symlinks=False):
                        continue
                    st = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                out[e.name] = [round(st.st_mtime, 3), st.st_size]
    except OSError:
        return None
    return out


def changed(seen: Listing, now: Listing) -> Listing:
    """新来的或改过的。删掉的不算（删文件不是新数据）。"""
    return {k: v for k, v in now.items() if seen.get(k) != v}
