"""任务定义的公共部分：Task 结构、生成测试文件的小工具、判分用的文本工具。"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import docx
import openpyxl


@dataclass
class Task:
    id: str
    scenario: str  # 文档整理汇总 / 表格处理 / 公文撰写 / 内网网页系统 / 桌面软件 / 电脑诊断
    channels: tuple[str, ...]  # files / browser / screen / diag
    prompt: str
    setup: Callable[[Path, dict], None]
    check: Callable[[Path, dict, object], tuple[bool, str]]
    start_url: str = ""  # 浏览器 / 屏幕通道开局停在哪个页面
    diag: dict = field(default_factory=dict)


# ---------------------------------------------------------------- 生成文件

def make_docx(path: Path, paras: list, *, table: list[list[str]] | None = None, header_text: str | None = None) -> None:
    """paras 里的元素：字符串 = 普通段落；("h", 文字) = 标题；[(文字, 是否加粗), …] = 多个 run 的段落。"""
    d = docx.Document()
    if header_text:
        d.sections[0].header.paragraphs[0].text = header_text
    for p in paras:
        if isinstance(p, tuple) and p[0] == "h":
            d.add_heading(p[1], level=1)
        elif isinstance(p, list):
            para = d.add_paragraph()
            for text, bold in p:
                para.add_run(text).bold = bold
        else:
            d.add_paragraph(p)
    if table:
        t = d.add_table(rows=len(table), cols=len(table[0]))
        for i, row in enumerate(table):
            for j, v in enumerate(row):
                t.cell(i, j).text = str(v)
    path.parent.mkdir(parents=True, exist_ok=True)
    d.save(path)


def make_xlsx(path: Path, sheets: dict[str, list[list]], *, title_rows: dict[str, str] | None = None,
              header_fill: str | None = None) -> None:
    from openpyxl.styles import Font, PatternFill

    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    for name, rows in sheets.items():
        ws = wb.create_sheet(name)
        off = 0
        if title_rows and name in title_rows:
            ws.append([title_rows[name]])
            ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=max(len(rows[0]), 1))
            ws["A1"].font = Font(bold=True, size=14)
            off = 1
        for r in rows:
            ws.append(r)
        if header_fill:
            for c in ws[off + 1]:
                c.fill = PatternFill("solid", fgColor=header_fill)
                c.font = Font(bold=True)
        from openpyxl.utils import get_column_letter

        for j in range(1, ws.max_column + 1):  # 合并的标题行里是 MergedCell，没有 column_letter
            ws.column_dimensions[get_column_letter(j)].width = 16
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)


# ---------------------------------------------------------------- 判分

def find_out(w: Path, name: str) -> Path:
    """产出文件优先在根目录找，找不到再去子文件夹找：题目只说了文件名，放在源文件旁边也算对。"""
    p = w / name
    if p.exists():
        return p
    hits = sorted(w.rglob(name))
    return hits[0] if hits else p


def docx_text(path: Path) -> str:
    d = docx.Document(path)
    parts = [p.text for p in d.paragraphs]
    for t in d.tables:
        for row in t.rows:
            parts.append(" | ".join(c.text for c in row.cells))
    return "\n".join(parts)


def sheets_rows(path: Path) -> dict[str, list[list]]:
    wb = openpyxl.load_workbook(path, data_only=True)
    return {ws.title: [[c for c in row] for row in ws.iter_rows(values_only=True)] for ws in wb.worksheets}


_CN = "零一二三四五六七八九"


def cn_num(n: int) -> str:
    if n < 10:
        return _CN[n]
    if n < 20:
        return "十" + (_CN[n % 10] if n % 10 else "")
    return _CN[n // 10] + "十" + (_CN[n % 10] if n % 10 else "")


def has_num(text: str, n: int) -> bool:
    """数字以阿拉伯或中文写法出现都算；阿拉伯数字要求两侧不是数字，免得 8 命中 80。"""
    return bool(re.search(rf"(?<!\d){n}(?!\d)", text)) or cn_num(n) in text


def md_of(text: str) -> tuple[int, int] | None:
    """从「10月31日」「2026-10-31」「10.31」「10/31」里取出 (月, 日)。"""
    m = re.search(r"(\d{1,2})\s*月\s*(\d{1,2})\s*日?", text) or re.search(r"\d{4}[-/.年](\d{1,2})[-/.月](\d{1,2})", text) \
        or re.search(r"(?<!\d)(\d{1,2})[./](\d{1,2})(?!\d)", text)
    return (int(m.group(1)), int(m.group(2))) if m else None


def all_md(text: str) -> set[tuple[int, int]]:
    """一行里所有日期的 (月, 日)。表里可能多出一列「来源会议（10月8日）」，只取第一个会取错。"""
    out = {(int(a), int(b)) for a, b in re.findall(r"(\d{1,2})\s*月\s*(\d{1,2})", text)}
    out |= {(int(a), int(b)) for a, b in re.findall(r"\d{4}[-/.年](\d{1,2})[-/.月](\d{1,2})", text)}
    return out


def cell_str(v) -> str:
    import datetime as dt

    if isinstance(v, (dt.datetime, dt.date)):
        return f"{v.year}-{v.month:02d}-{v.day:02d}"
    return "" if v is None else str(v).strip()


def header_index(rows: list[list], *names: str) -> tuple[int, dict[str, int]] | None:
    """找出包含所有列名的那一行（前 5 行内），返回 (行号, {列名: 列号})。"""
    for i, row in enumerate(rows[:5]):
        cells = [cell_str(c) for c in row]
        idx = {}
        for n in names:
            j = next((k for k, c in enumerate(cells) if n in c), None)
            if j is None:
                break
            idx[n] = j
        else:
            return i, idx
    return None
