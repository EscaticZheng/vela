"""复杂任务评测的公共部分：题目、分项打分、读产出文件的小工具。

判分只看产出（文件、隐藏测试、系统状态、最终回答里点名的数字），不信模型的自述。
每道题拆成若干个得分点，按点给分：一道 70 分的题和一道 0 分的题在「通过 / 没过」里看起来一样，改进时要的是前者。
"""

from __future__ import annotations

import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable


@dataclass
class Point:
    name: str
    weight: float
    got: float  # 0..1
    note: str = ""


@dataclass
class Ctx:
    """判分时能拿到的东西。truth 由 setup 返回，只在内存里——代码模式能读文件夹外的文件，答案不能落盘。"""
    folder: Path
    desktop: Path
    truth: dict
    final_text: str  # 所有轮次的最终回答拼起来（最后一轮在最后）
    turns: list[dict]
    extra: dict = field(default_factory=dict)  # 题目自己的运行时状态（如 OA 收到的提交）


@dataclass
class Phase:
    """题目的后续阶段：同一个对话里接着说（new_session=False），或新开一个对话做同类的事（看越用越快）。"""
    prompt: str
    new_session: bool = False
    prepare: Callable[[Path, dict], None] | None = None  # 开始前改文件夹（换成下个月的数据），可往 truth 里存东西


@dataclass
class Task:
    id: str
    mode: str  # chat | code
    title: str
    prompt: str
    setup: Callable[[Path], dict]  # 在 folder 里铺数据，返回 truth
    check: Callable[[Ctx], list[Point]]
    folder_name: str = "工作"
    browser: bool = False
    tags: tuple[str, ...] = ()
    # 拖进来的是整个文件夹（默认），还是文件夹里的某些文件
    scope_items: Callable[[Path], list[Path]] | None = None
    phases: list[Phase] = field(default_factory=list)
    # 题目要的本机服务（OA 之类）：返回带 .url / .close() / .state 的对象，prompt 里的 {url} 换成它的地址
    service: Callable[[], object] | None = None
    writable_repos: list[str] | None = None  # 代码模式、文件夹里有好几个仓库时用户勾了哪几个（None = 不分）


def score(points: list[Point]) -> float:
    tot = sum(p.weight for p in points) or 1
    return round(100 * sum(p.weight * max(0.0, min(1.0, p.got)) for p in points) / tot, 1)


# ---------------- 读产出 ----------------

def new_files(root: Path, before: set[Path], suffixes: tuple[str, ...]) -> list[Path]:
    out = [p for p in root.rglob("*") if p.is_file() and p.suffix.lower() in suffixes and p not in before
           and not any(x.startswith(".") for x in p.relative_to(root).parts)]
    return sorted(out, key=lambda p: p.stat().st_mtime)


def snapshot(root: Path) -> dict[Path, bytes]:
    return {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}


def xlsx_cells(p: Path) -> list[list]:
    """所有 sheet 的所有行（值），公式没缓存值时给公式本身——那就判不出数字，算模型的锅：给人看的表要有值。"""
    import openpyxl
    rows: list[list] = []
    for data_only in (True,):
        wb = openpyxl.load_workbook(p, data_only=data_only)
        for ws in wb.worksheets:
            for r in ws.iter_rows(values_only=True):
                rows.append(list(r))
    return rows


def xlsx_formula_without_value(p: Path) -> int:
    import openpyxl
    wb_f = openpyxl.load_workbook(p)
    wb_v = openpyxl.load_workbook(p, data_only=True)
    n = 0
    for ws_f, ws_v in zip(wb_f.worksheets, wb_v.worksheets):
        for row_f, row_v in zip(ws_f.iter_rows(), ws_v.iter_rows()):
            for cf, cv in zip(row_f, row_v):
                if isinstance(cf.value, str) and cf.value.startswith("=") and cv.value is None:
                    n += 1
    return n


def docx_text(p: Path) -> str:
    import docx
    d = docx.Document(str(p))
    parts = [para.text for para in d.paragraphs]
    for t in d.tables:
        for row in t.rows:
            parts.append(" | ".join(c.text for c in row.cells))
    return "\n".join(parts)


def any_text(p: Path) -> str:
    s = p.suffix.lower()
    try:
        if s == ".docx":
            return docx_text(p)
        if s in (".xlsx", ".xlsm"):
            return "\n".join(" | ".join("" if v is None else str(v) for v in r) for r in xlsx_cells(p))
        return p.read_text(encoding="utf-8", errors="replace")
    except Exception as e:  # noqa: BLE001
        return f"<读不了 {p.name}: {e}>"


_NUM = re.compile(r"-?\d[\d,]*(?:\.\d+)?")


def numbers_in(text: str) -> list[float]:
    out = []
    for m in _NUM.findall(text or ""):
        try:
            out.append(float(m.replace(",", "")))
        except ValueError:
            pass
    return out


def has_number(text_or_vals, target: float, tol: float = 0.01) -> bool:
    vals = numbers_in(text_or_vals) if isinstance(text_or_vals, str) else text_or_vals
    return any(abs(v - target) <= tol for v in vals)


def cell_numbers(rows: list[list]) -> list[float]:
    out = []
    for r in rows:
        for v in r:
            if isinstance(v, bool):
                continue
            if isinstance(v, (int, float)):
                out.append(float(v))
            elif isinstance(v, str):
                out += numbers_in(v)
    return out


def run_pytest(cwd: Path, args: list[str], py: str | None = None, timeout: int = 300) -> tuple[int, str]:
    r = subprocess.run([py or sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *args], cwd=cwd,
                       capture_output=True, text=True, timeout=timeout)
    return r.returncode, (r.stdout + r.stderr)


def pytest_counts(out: str) -> tuple[int, int]:
    """(passed, failed+errors) from pytest -q 尾行。"""
    p = sum(int(x) for x in re.findall(r"(\d+) passed", out))
    f = sum(int(x) for x in re.findall(r"(\d+) (?:failed|error)", out))
    return p, f
