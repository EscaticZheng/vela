"""文件通道：读写用户授权的文件夹，直接复用 vela_core.office 的办公文档读写编辑实现。"""

from __future__ import annotations

import io
import os
import subprocess
import sys
from pathlib import Path

from .agent import ToolResult, Toolbox

_CORE = Path(__file__).resolve().parents[2] / "core"
if str(_CORE) not in sys.path:
    sys.path.insert(0, str(_CORE))

from vela_core.office import docx_edit_service, docx_service, excel_service, pptx_import_service  # noqa: E402
from vela_core.tools import _office  # noqa: E402

READ_CAP = 32_000


def _fn(name: str, desc: str, props: dict, required: list[str]) -> dict:
    return {"type": "function", "function": {"name": name, "description": desc,
                                             "parameters": {"type": "object", "properties": props, "required": required}}}


def file_tools(root: Path) -> Toolbox:
    root = root.resolve()

    def safe(p: str) -> Path:
        q = (root / p).resolve() if not os.path.isabs(p) else Path(p).resolve()
        q.relative_to(root)  # 逃出授权文件夹就抛 ValueError
        return q

    def rel(p: Path) -> str:
        return str(p.relative_to(root)) or "."

    tb = Toolbox()

    def list_directory(a: dict) -> ToolResult:
        base = safe(a.get("path") or ".")
        depth = int(a.get("depth") or 2)
        lines = []
        for dirpath, dirs, files in os.walk(base):
            d = Path(dirpath)
            level = len(d.relative_to(base).parts)
            dirs[:] = sorted(x for x in dirs if not x.startswith("."))
            if level >= depth:
                dirs[:] = []
            for f in sorted(files):
                if f.startswith(".") or f.startswith("~$"):
                    continue
                fp = d / f
                lines.append(f"{rel(fp)}  ({fp.stat().st_size // 1024 + 1} KB)")
            if len(lines) > 300:
                lines.append("…（太多，已截断）")
                break
        return ToolResult("\n".join(lines) or "（空文件夹）")

    tb.add(_fn("list_directory", "列出文件夹里的文件（含子文件夹），带大小。",
               {"path": {"type": "string", "description": "相对路径，默认整个授权文件夹"},
                "depth": {"type": "integer", "description": "往下看几层，默认 2"}}, []), list_directory)

    def read_file(a: dict) -> ToolResult:
        p = safe(a["path"])
        ext = p.suffix.lower()
        raw = p.read_bytes()
        if ext in (".xlsx", ".xlsm"):
            return ToolResult(excel_service.read_sheet(raw, rel(p)))
        if ext == ".docx":
            text = docx_edit_service.render(raw)
        elif ext == ".pdf":
            import pdfplumber

            with pdfplumber.open(io.BytesIO(raw)) as pdf:
                text = "\n\n".join(f"--- 第 {i + 1} 页 ---\n{pg.extract_text() or ''}" for i, pg in enumerate(pdf.pages))
        elif ext in (".pptx", ".potx"):
            text = pptx_import_service.convert_pptx_to_md(raw, p.stem)[0]
        elif ext in (".png", ".jpg", ".jpeg"):
            return ToolResult(f"图片 {rel(p)}，内容见随后的截图。", images=[raw])
        else:
            text = raw.decode("utf-8", errors="replace")
        lines = text.splitlines()
        s = max(int(a.get("start_line") or 1), 1)
        e = int(a.get("end_line") or len(lines))
        body = "\n".join(f"{i}\t{ln}" for i, ln in enumerate(lines[s - 1:e], start=s))
        if len(body) > READ_CAP:
            body = body[:READ_CAP] + f"\n…[超出 {READ_CAP} 字符，用 start_line 续读]"
        return ToolResult(body or "（空文件）")

    tb.add(_fn("read_file", "读文件内容，带行号。Word（.docx）给出 ¶段落号 和 [表K] 行列号；Excel 给出真实行号和列字母；"
                            "PDF 按页给文字；PPT 按页给 Markdown；图片直接给你看。",
               {"path": {"type": "string"}, "start_line": {"type": "integer"}, "end_line": {"type": "integer"}},
               ["path"]), read_file)

    def write_file(a: dict) -> ToolResult:
        if "content" not in a:
            return ToolResult("错误：缺少 content")
        p = safe(a["path"])
        if p.suffix.lower() in (".docx", ".xlsx", ".pptx"):
            return ToolResult(f"错误：{p.suffix} 不是文本文件。Word 用 write_docx，Excel 用 write_excel 或 run_python")
        p.parent.mkdir(parents=True, exist_ok=True)
        existed = p.exists()
        p.write_text(a["content"], encoding="utf-8")
        return ToolResult(f"已{'覆盖' if existed else '新建'} {rel(p)}")

    tb.add(_fn("write_file", "写入或覆盖一个文本文件（.txt / .md / .csv 等）。",
               {"path": {"type": "string"}, "content": {"type": "string"}}, ["path", "content"]), write_file)

    def write_docx(a: dict) -> ToolResult:
        p = safe(a["path"])
        tpl = None
        if a.get("template"):
            tpl = safe(a["template"]).read_bytes()
        data = docx_service.convert_md_to_docx(a["markdown"], {}, template=tpl)
        p.parent.mkdir(parents=True, exist_ok=True)
        existed = p.exists()
        p.write_bytes(data)
        return ToolResult(f"已{'覆盖' if existed else '新建'} {rel(p)}" + ("（套用了模板的样式、页眉页脚）" if tpl else ""))

    tb.add(_fn("write_docx", "用 Markdown 生成一份新的 Word 文档。# 标题、段落、列表、表格都会转成 Word 原生格式。"
                             "给 template（一份现有 .docx）时套用它的样式和页眉页脚、正文换成你写的。改现有文档的局部用 edit_docx。",
               {"path": {"type": "string", "description": "要生成的 .docx 路径"},
                "markdown": {"type": "string"},
                "template": {"type": "string", "description": "可选，作模板的 .docx 路径"}}, ["path", "markdown"]), write_docx)

    def run_python(a: dict) -> ToolResult:
        code = a.get("code") or ""
        try:
            r = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, timeout=120,
                               env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        except subprocess.TimeoutExpired:
            return ToolResult("错误：脚本超过 120 秒，已终止")
        out = r.stdout.decode("utf-8", "replace")
        err = r.stderr.decode("utf-8", "replace")
        text = f"退出码 {r.returncode}\n{out[-6000:]}" + (f"\n[stderr]\n{err[-3000:]}" if err.strip() else "")
        return ToolResult(("错误：" if r.returncode else "") + text)

    tb.add(_fn("run_python", "在授权文件夹里运行一段 Python 脚本（当前目录就是授权文件夹）。可用 openpyxl、pandas、python-docx。"
                             "适合批量处理表格：合并、去重、汇总、比对。不要用它删除用户文件。",
               {"code": {"type": "string"}}, ["code"]), run_python)

    # 办公文件工具：直接复用 vela_core.office 实现与工具描述
    def read_excel(a: dict) -> ToolResult:
        p = safe(a["path"])
        return ToolResult(excel_service.read_sheet(p.read_bytes(), rel(p), sheet=a.get("sheet"), start_row=a.get("start_row"),
                                                   max_rows=int(a.get("max_rows") or 200), header_row=a.get("header_row")))

    def write_excel(a: dict) -> ToolResult:
        p = safe(a["path"])
        data, names, *_ = excel_service.build_workbook(a["sheets"], style=a.get("style", True))
        existed = p.exists()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        return ToolResult(f"已{'覆盖' if existed else '新建'} {rel(p)}：{len(names)} 张表（{'、'.join(names)}）")

    def edit_excel(a: dict) -> ToolResult:
        p = safe(a["path"])
        data, report = excel_service.apply_ops(p.read_bytes(), a.get("ops") or [], keep_vba=p.suffix.lower() == ".xlsm",
                                               accept_loss=bool(a.get("accept_loss")))
        if data is not None:
            p.write_bytes(data)
        return ToolResult(excel_service.format_edit_report(rel(p), report, written=data is not None))

    def edit_docx(a: dict) -> ToolResult:
        p = safe(a["path"])
        data, report = docx_edit_service.apply_ops(p.read_bytes(), a.get("ops") or [], accept_loss=bool(a.get("accept_loss")))
        if data is not None:
            p.write_bytes(data)
        return ToolResult(docx_edit_service.format_report(rel(p), report, written=data is not None))

    for schema, fn in [(_office("read_excel"), read_excel), (_office("write_excel"), write_excel),
                       (_office("edit_excel"), edit_excel), (_office("edit_docx"), edit_docx)]:
        tb.add(schema, fn)
    return tb


def ask_user_tool() -> Toolbox:
    tb = Toolbox()

    def ask_user(a: dict) -> ToolResult:
        opts = a.get("options") or []
        return ToolResult("【向用户提问】" + a.get("question", "") + (f"（选项：{' / '.join(map(str, opts))}）" if opts else ""),
                          ends_turn=True)

    tb.add(_fn("ask_user", "信息不够、或者要做提交 / 发送 / 删除这类对外动作之前，停下来问用户。调用后本轮结束。",
               {"question": {"type": "string"}, "options": {"type": "array", "items": {"type": "string"}}}, ["question"]), ask_user)
    return tb
