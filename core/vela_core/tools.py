"""文件通道的工具：读写用户这次给的文件 / 文件夹。

每个工具除了实现，还带两样给人看的东西：
- `label(args)`：步骤行上的一句话（「读了 办公室.xlsx」），不出现工具名和参数；
- `confirm(args, ctx)`：要不要先问用户、问的话怎么说（「要改《三季度合并.xlsx》，可以吗？」）。
改文件的工具在执行前由 agent 循环先过确认卡；工具自己只管做事和记改动。
"""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import longdoc, pylib
from .changes import Change, TurnChanges
from .office import docx_edit_service, docx_service, excel_service, pptx_edit_service, pptx_import_service
from .scope import OutOfScope, Scope, label_of

READ_CAP = 32_000
_OFFICE_SCHEMAS = json.loads((Path(__file__).parent / "office" / "schemas.json").read_text(encoding="utf-8"))
_PATH_DESC = "文件的完整路径（用户给你的文件 / 文件夹里的，或你自己的目录里的）。"


@dataclass
class ToolResult:
    text: str
    images: list[bytes] = field(default_factory=list)
    ends_turn: bool = False
    question: dict | None = None  # ask_user 的结构化问题，给界面画按钮
    term: dict | None = None  # 代码模式的命令输出，给右侧「终端」
    proc: dict | None = None  # 代码模式的后台程序状态，给右侧「运行中」
    plan: list[dict] | None = None  # update_plan 的清单，给界面画进度
    subs: list[dict] | None = None  # explore 派出去的子任务各自的结果，给界面画在这一步下面
    label: str = ""  # 做完之后才知道的步骤行说法（read_file 实际给到了第几页），空 = 用工具的 label(args)
    partial: bool = False  # 改动类操作只落地了一部分（edit_docx / edit_excel / edit_pptx 有「没落地的」）：收尾核对要看
    changed: list[str] = field(default_factory=list)  # 本次调用实际改过的文件绝对路径（run_command 填，供空转/高频翻修统计）

    @property
    def failed(self) -> bool:
        return self.text.startswith("错误")


def _edit_result(text: str, data: bytes | None, report: dict) -> ToolResult:
    """改 Office 文件的结果：一处都没写成就是失败（前面加「错误：」，界面打 ✗、收尾核对认得出）；
    写了但有没落地的，标成 partial。以前 edit_docx / edit_excel 没写成也算成功：
    11-06 27B 压测里 find 多了个空格「7 天」，一处没改，界面照样「✓ 改了」，模型回「改好了」也没被核对出来。"""
    if data is None:
        return ToolResult("错误：" + text)
    return ToolResult(text, partial=bool(report.get("failed")))


@dataclass
class ToolContext:
    scope: Scope
    changes: TurnChanges
    python: str = sys.executable
    browser: object | None = None  # BrowserService，没有就是这次不能用浏览器
    confirmed: bool = False  # 这次调用刚被用户点头放行（网页上的确认框据此决定点确定还是取消）
    should_stop: Callable[[], bool] = lambda: False  # 用户点了停止：跑着的命令据此结束
    moves: dict = field(default_factory=dict)  # 这一轮挪过的文件 {新位置: 原位置}，文件卡片据此写「挪自…」
    session_id: str = ""
    procs: object | None = None  # ProcessManager，代码模式的后台程序
    pages: object | None = None  # PageChecker，代码模式打开本机页面看效果
    vision: bool = True
    desktop: object | None = None  # DesktopService，只在 Windows 上有：操作桌面软件
    call_id: str = ""  # 正在跑的这个工具调用的 id（explore 据此把子任务进度挂到这一步下面）
    scripts: list[str] = field(default_factory=list)  # 这一轮跑成功、改动了文件的 run_python 脚本，save_procedure 默认存最后一段
    read_cap: int = READ_CAP  # 一次读文件最多给多少字：按模型上下文窗口定（context.result_cap），小窗口模型少给、分段读
    routine: str = ""  # 这一轮是例行任务（routines.py）时它的名字：用户多半不在，要人的卡片说法不一样
    emit: Callable[[dict], None] = lambda ev: None  # 工具跑着时给界面报进度（run_command 的实时输出）；线程里调也安全
    reading: longdoc.Ledger = field(default_factory=longdoc.Ledger)  # 这次对话里长文档读到哪了（跨轮存在对话的 meta 里）
    cache_dir: Path | None = None  # 解析过的文档存这里（数据目录下）；没给就只在内存里留最近几份
    digest_at: int = 0  # 有 digest_document 时：文档超过这么多字，文档卡就让模型用它通读（0 = 这次没有这个工具）
    sources: object | None = None  # web_read.Sources：这次对话里读过的网页和它们的来源编号

    def created(self, p: Path) -> None:
        """新建在原件旁边的文件，之后这次对话里也能读改。"""
        self.scope.add_created(p)


SAVE_DIR_SCAN_MAX = 5000


def _top_listing(d: Path) -> dict[Path, tuple[float, int]] | None:
    """存放处顶层的 {条目: (mtime, size)}。只看顶层：桌面 / 下载可能很大，脚本新建的子文件夹整个当新的看。"""
    out: dict[Path, tuple[float, int]] = {}
    try:
        with os.scandir(d) as it:
            for i, e in enumerate(it):
                if i > SAVE_DIR_SCAN_MAX:
                    return None
                try:
                    st = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                out[Path(e.path)] = (st.st_mtime, st.st_size)
    except OSError:
        return None
    return out


def _save_dir_diff(d: Path, before, saved: list[Path]) -> tuple[list[Path], list[Path]]:
    """(脚本新建的文件, 被改动的原有文件)。新建的子文件夹里的文件都算新建；这次对话自己建的文件改了不算「原有」。"""
    after = _top_listing(d)
    if before is None or after is None:
        return [], []
    new, mod = [], []
    for p, sig in after.items():
        if p not in before:
            if p.is_dir() and not p.is_symlink():
                new += [Path(dp) / f for dp, _, fs in os.walk(p) for f in fs][:500]
            elif p.is_file():
                new.append(p)
        elif sig != before[p] and p.is_file() and p not in saved:
            mod.append(p)
    return new, mod


def _inside(p: Path, root: Path) -> bool:
    try:
        p.relative_to(root)
        return True
    except ValueError:
        return False


@dataclass
class Tool:
    schema: dict
    run: Callable[[dict, ToolContext], ToolResult]
    kind: str  # read | write | exec（运行命令）| web（网页上的操作）| desktop（桌面软件上的键鼠操作）| ask | memory | schedule（设例行任务，要确认）
    label: Callable[[dict], str]
    confirm: Callable[[dict, ToolContext], dict | None] = lambda a, c: None
    # 弹确认卡之前先查一遍参数：查出问题直接把错误交回模型，不让用户对一个做不成的操作点头
    precheck: Callable[[dict, ToolContext], str | None] | None = None
    # 把一样东西交给用户去做、等他做完（目前只有浏览器登录）：弹卡之前 start，卡片等着的时候 is_open 为假
    # 也算做完（用户直接关了窗口），卡片有了结果之后 end。见 web_tools.browser_login
    handoff: object | None = None

    @property
    def name(self) -> str:
        return self.schema["function"]["name"]


def _fn(name: str, desc: str, props: dict, required: list[str]) -> dict:
    return {"type": "function", "function": {"name": name, "description": desc,
                                             "parameters": {"type": "object", "properties": props, "required": required}}}


def _office(name: str) -> dict:
    s = json.loads(json.dumps(_OFFICE_SCHEMAS[name]))
    s["function"]["parameters"]["properties"]["path"]["description"] = _PATH_DESC
    s["function"]["description"] = s["function"]["description"].replace("工作区", "文件夹")
    return s


def _name(a: dict, key: str = "path") -> str:
    return Path(str(a.get(key) or "")).name or "文件"


def _where(p: Path, ctx: ToolContext) -> str:
    """新文件存到哪，用户看得懂的说法：存放处说「桌面」，其余说「xx」文件夹。"""
    d = p.parent
    saved = next((x for x in ctx.scope.save_dirs if Path(os.path.abspath(x)) == d), None)
    return label_of(saved) if saved else f"「{d.name}」文件夹"


def _write_confirm(verb_new: str, detail: Callable[[dict], str]) -> Callable[[dict, ToolContext], dict]:
    def confirm(a: dict, ctx: ToolContext) -> dict:
        n = _name(a)
        p = Path(os.path.abspath(str(a.get("path") or "")))
        exists = p.exists()
        body = detail(a)
        tail = "改之前会留一份副本，随时能撤回。" if exists else f"存到{_where(p, ctx)}，原有文件都不动。"
        d = {"title": f"要改《{n}》，可以吗？" if exists else f"要{verb_new}《{n}》，可以吗？",
             "body": " ".join(x for x in (body, tail) if x)}
        if not exists:  # 问的是「要新建…」，按钮别写「改吧」
            d["allow_label"] = "可以，建吧"
        return d
    return confirm


_EXCEL_OPS = {"set_cells": "改 {n} 个单元格", "update_rows": "改 {n} 行", "append_rows": "追加 {n} 行",
              "delete_rows": "删掉 {n} 行", "add_sheet": "新建「{s}」表", "rename_sheet": "给「{s}」表改名",
              "delete_sheet": "删掉「{s}」表"}
_DOCX_OPS = {"replace_text": "替换 {n} 处文字", "set_paragraph": "改写 {n} 段", "insert_paragraphs": "插入 {n} 段",
             "delete_paragraphs": "删掉 {n} 段", "set_cell": "改 {n} 个表格单元格", "add_table_rows": "表格加 {n} 行",
             "delete_table_rows": "表格删 {n} 行"}


_PPTX_OPS = {"replace_text": "替换文字", "set_text": "改写文本框", "set_cell": "改表格", "set_chart_data": "换图表数据",
             "set_notes": "改备注", "replace_image": "换图", "set_style": "改字体样式", "replace_color": "换颜色",
             "delete_shape": "删掉形状", "set_geometry": "挪位置 / 改大小", "set_shape_type": "换形状",
             "set_animation": "改动画", "set_transition": "改切换效果", "add_text": "加文本框", "add_image": "加图片",
             "add_chart": "加图表", "add_slide": "加一页", "duplicate_slide": "复制一页", "delete_slides": "删页",
             "reorder": "调页序"}

# 过滤 edit_pptx 描述和回执里桌面端不提供的网页渲染工具表述，避免提示词残留不可用工具名
_PPTX_DESC_FIX = [
    (r"，\*\*不要\*\*重做一份 \.slides\.html", ""),
    (r"\*\*例外\*\*：这份 pptx 已经用 pptx_to_slides[^\n]*\n", ""),
    (r"每次改完会自动量改过的页有没有字撑出框[^\n]*\n", ""),
    (r"（坐标都是占页面的百分比，和 view_pptx 的网格一致[^）]*）", "（坐标都是占页面的百分比，0–100）"),
    (r"src 是工作区里新图片的路径", "src 是新图片的完整路径（用户给的文件夹里的）"),
    (r"改前自动存快照（可 rollback_file）。", "改前自动留副本，用户随时能撤回。"),
    (r"平台没法渲染 pptx，", ""),
    (r"要保留原稿版面地重做，用 `pptx_to_slides` 先转成演示稿再改。", ""),
    (r"（type 与数据格式同演示稿 data-chart：", "（type："),
]
_PPTX_RESULT_FIX = [
    ("改之前的版本已存快照，可 rollback_file 回滚", "改之前留了副本，用户可以撤销"),
    ("要核对位置用 view_pptx，", ""),
    ("用 view_pptx 看一眼再挪", "核对一下坐标再挪"),
    ("先 view_pptx 看空白在哪", "先按 read_file 里的版面估一下空白在哪"),
    ("要写工作区里图片的路径", "要写图片的完整路径"),
]


def _pptx_schema() -> dict:
    import re

    s = _office("edit_pptx")
    d = s["function"]["description"]
    for pat, new in _PPTX_DESC_FIX:
        d = re.sub(pat, new, d)
    s["function"]["description"] = d
    s["function"]["parameters"]["properties"]["path"]["description"] = "要改的 .pptx / .pptm 完整路径（.pptm 的宏原样保留）。"
    return s


def _pptx_text(t: str) -> str:
    import re

    # 去掉面向模板演示稿生成的「品牌规范」附加段
    t = re.sub(r"^> \*\*品牌规范\*\*.*\n(?:> .*\n?)*", "", t, flags=re.M)
    for old, new in _PPTX_RESULT_FIX:
        t = t.replace(old, new)
    return t


def _pages(nums: list[int]) -> str:
    nums = sorted(set(nums))
    if len(nums) > 2 and nums == list(range(nums[0], nums[-1] + 1)):
        return f"第 {nums[0]}–{nums[-1]} 页"
    return "第 " + "、".join(map(str, nums[:8])) + (" 等" if len(nums) > 8 else "") + " 页"


# 不给 slide 就是整份生效的操作
_PPTX_WHOLE = {"replace_text", "replace_color", "set_transition"}


def _pptx_summary(a: dict) -> str:
    """确认卡正文：每种动作写清在哪几页（「替换文字（整份）、删页（第 5 页）」），删页一定点出页码。"""
    where: dict[str, list] = {}
    for o in a.get("ops") or []:
        if not isinstance(o, dict):
            continue
        kind = str(o.get("op"))
        pages = where.setdefault(_PPTX_OPS.get(kind, kind), [])
        refs = o.get("slides") if kind == "delete_slides" else [o.get("slide")]
        for r in refs or []:
            if str(r).isdigit():
                pages.append(int(r))
            elif r in (None, "") and kind in _PPTX_WHOLE:
                pages.append(0)
    parts = []
    for what, pages in where.items():
        if 0 in pages:
            parts.append(f"{what}（整份）")
        elif pages:
            parts.append(f"{what}（{_pages(pages)}）")
        else:
            parts.append(what)
    return ("、".join(parts) + "。") if parts else ""


def _count(op: dict) -> int:
    for v in op.values():
        if isinstance(v, (list, dict)) and v:
            return len(v)
    return 1


def _ops_summary(ops, table: dict) -> str:
    agg: dict[str, int] = {}
    names: dict[str, str] = {}
    for op in ops or []:
        if not isinstance(op, dict):
            continue
        k = str(op.get("op"))
        agg[k] = agg.get(k, 0) + (1 if k in ("set_paragraph", "set_cell", "replace_text") else _count(op))
        names[k] = str(op.get("sheet") or op.get("name") or op.get("new_name") or "")
    parts = [table.get(k, k).format(n=n, s=names.get(k, "")) for k, n in agg.items()]
    return "、".join(parts) + "。" if parts else ""


# ---- 文档：解析一次（longdoc 缓存），读和搜都走这里 ----
_DOC_KINDS = {".pdf": "pdf", ".docx": "docx", ".pptx": "pptx", ".pptm": "pptx", ".potx": "pptx"}
_READ_TAIL = 400  # 读取结果末尾留给「续读提示 + 阅读进度」的字数：加上它也不能超过 read_cap，否则被 agent 循环截掉
SKILL_MD_CAP = 80_000  # 自己目录里的技能说明（SKILL.md / agent 定义）尽量一次给全，省得连读七八次再被摘要压掉
SEARCH_MAX = 100
SEARCH_DOC_BYTES = 60_000_000  # 搜文件夹时，比这大的文档不解析（单独点名这个文件照样搜）
SEARCH_PARSE_SECS = 90  # 搜文件夹时花在「第一次解析文档」上的时间上限：超了剩下的文档先不搜，告诉模型
SEARCH_TOTAL_SECS = 60  # 搜整个大文件夹时的总耗时上限：防止几十个仓库全盘扫文本把线程拖住
LIST_DIR_WALK_MAX = 5000  # list_directory 最多遍历的子目录数，防 depth 过大钻进巨型依赖树


def open_doc(p: Path, ctx: ToolContext) -> "longdoc.Doc | None":
    """Word / PDF / PPT 渲染成带页码的文本（和 read_file 给模型的一样）。不是这几种返回 None；打不开抛 DocError。"""
    kind = _DOC_KINDS.get(p.suffix.lower())
    if kind is None:
        return None
    if kind == "pdf":
        call_id, told = ctx.call_id, []

        def progress(i: int, n: int) -> None:
            if call_id:  # 几百页的 PDF 第一次要解析几十秒：让用户看得见在动
                told.append(1)
                ctx.emit({"type": "tool_progress", "id": call_id, "status": f"正在解析 {p.name}：{i} / {n} 页",
                          "subs": [{"title": f"解析 {p.name}", "line": f"{i} / {n} 页", "done": False, "ok": True}]})

        def parse(raw: bytes):
            try:
                return longdoc.parse_pdf(raw, progress, ctx.should_stop)
            finally:
                if told:
                    ctx.emit({"type": "tool_progress", "id": call_id, "subs": []})
    elif kind == "docx":
        parse = docx_edit_service.render
    else:
        def parse(raw: bytes):
            try:
                text, _ = pptx_import_service.convert_pptx_to_md(raw, p.name, None, True)
            except Exception as e:  # noqa: BLE001 — 坏文件 / 加密的
                raise longdoc.DocError(f"不是能解析的 PowerPoint 文件（{type(e).__name__}: {e}）") from e
            return ("PowerPoint 按页提取。`[#编号]` 是形状编号，要改原件用 edit_pptx 按「页码 + 编号」定位。\n\n"
                    + _pptx_text(text))
    return longdoc.load(p, kind, parse, ctx.cache_dir)


def _read_doc(doc: "longdoc.Doc", p: Path, a: dict, ctx: ToolContext) -> ToolResult:
    """按行号 / 页码给一段，带行号。一次读不完的文档：第一次先给文档卡（多大、目录、怎么读），
    整页整页地给，末尾写清续读怎么调、这份文档到现在读过哪些。"""
    lines, n = doc.lines, len(doc.lines)
    read_cap = max(ctx.read_cap, SKILL_MD_CAP) if (ctx.scope.owned(p) and p.suffix.lower() == ".md") else ctx.read_cap
    cap = read_cap - _READ_TAIL
    long = doc.chars + n * (len(str(n)) + 1) > cap
    pages = a.get("pages")
    whole = pages in (None, "") and not a.get("start_line") and not a.get("end_line")
    end_page = 0
    if pages not in (None, ""):
        if not doc.pages:
            return ToolResult(f"错误：{doc.name} 没有固定的页码（Word 的页是排版时才分出来的），用 start_line / end_line 按行读；"
                              "要找某处内容先用 search_files 搜出行号。")
        try:
            pa, end_page = longdoc.parse_pages(pages, len(doc.pages))
        except longdoc.DocError as e:
            return ToolResult(f"错误：{e}")
        s, e = doc.page_lines(pa, end_page)
    else:
        s = max(int(a.get("start_line") or 1), 1)
        e = min(int(a.get("end_line") or n), n)
    head = longdoc.card(doc, str(p), read_cap, ctx.digest_at, ctx.vision) if long and whole else ""
    budget = cap - len(head)
    out, size, nxt = [], 0, 0
    for i, ln in enumerate(lines[s - 1:e], start=s):
        row = f"{i}\t{ln}"
        if size + len(row) + 1 > budget and out:
            nxt = i
            break
        out.append(row)
        size += len(row) + 1
    mid_page = False
    if nxt and doc.pages:  # 尽量整页整页给：退到最后一页的开头
        cut = doc.pages[doc.page_of(nxt) - 1] if doc.page_of(nxt) else nxt
        if s < cut < nxt:
            del out[cut - s:]
            nxt = cut
        mid_page = nxt != cut
    if not out:
        return ToolResult("（空文件）" if n == 0 else f"错误：{doc.name} 只有 {n} 行，没有第 {s} 行。")
    last = s + len(out) - 1
    tail = ""
    if nxt:
        if doc.pages and not mid_page:
            more = f'pages="{doc.page_of(nxt)}-{end_page if end_page else ""}"'
            tail = f"\n…[这次给了{doc.span(s, last)}；后面还有，用 {more} 续读]"
            # 点名的范围还要读很多次：界面实测要 14–40 页、一次只装得下 2 页，模型读了 5 页就凭抽样回答了
            left = sum(len(ln) + 1 for ln in lines[nxt - 1:e])
            if ctx.digest_at and end_page and left > 3 * ctx.read_cap:
                tail = (tail[:-1] + f"。这个范围剩下的还要读约 {left // cap + 1} 次：要把它看全，"
                        f"用 digest_document({more}) 让程序分段摘记，不要只抽几页就下结论]")
        elif doc.pages:
            tail = f"\n…[第 {doc.page_of(nxt)} 页太长，没给完；用 start_line={nxt} 续读]"
        else:
            tail = f"\n…[后面还有，用 start_line={nxt} 续读]"
    if long:
        ctx.reading.mark(str(p), doc, s, last)
        prog = ctx.reading.line(str(p))
        tail += "\n[这份文档的阅读进度：" + (prog if len(prog) <= 260 else prog[:260] + "…") + "]"
    res = ToolResult(head + "\n".join(out) + tail)
    if doc.pages and (pages not in (None, "") or nxt):
        # 步骤行写实际给到的页：模型要 14–40 页、一次只装得下 14–19 页时，界面上别写成读了 14–40 页
        res.label = f"读了 {doc.name} {doc.span(max(s, doc.pages[0]), last)}"
    return res


def search_tree(root: Path, a: dict, ctx: ToolContext, *, files: Callable[[Path], "object"],
                rel: Callable[[Path], str], decode: Callable[[bytes], str]) -> ToolResult:
    """按内容搜一个文件或文件夹。文本文件逐行搜；Word / PDF / PPT 搜解析出来的文本，命中带页码。"""
    pat = str(a.get("pattern") or "")
    if not pat:
        return ToolResult("错误：pattern 不能为空")
    flags = 0 if a.get("case_sensitive") else re.IGNORECASE
    try:
        rx = re.compile(pat if a.get("regex") else re.escape(pat), flags)
    except re.error as e:
        return ToolResult(f"错误：正则写错了：{e}")
    glob = str(a.get("glob") or "")
    single = root.is_file()
    hits: list[str] = []
    notes: list[str] = []
    skipped: list[str] = []
    parse_secs = 0.0
    total_t0 = time.monotonic()
    timed_out = False
    for fp in ([root] if single else files(root)):
        if ctx.should_stop():
            return ToolResult("错误：用户已停下这一轮，搜索已中止")
        if not single and time.monotonic() - total_t0 > SEARCH_TOTAL_SECS:
            timed_out = True
            break
        if glob and not fp.match(glob):
            continue
        if fp.name.startswith("~$"):
            continue
        left = SEARCH_MAX - len(hits)
        if fp.suffix.lower() in _DOC_KINDS:
            try:
                if not single and (fp.stat().st_size > SEARCH_DOC_BYTES or parse_secs > SEARCH_PARSE_SECS):
                    skipped.append(fp.name)
                    continue
                t0 = time.monotonic()
                doc = open_doc(fp, ctx)
                parse_secs += time.monotonic() - t0
            except longdoc.DocError as e:
                if single:
                    return ToolResult(f"错误：{fp.name}：{e}")
                continue
            except Exception:  # noqa: BLE001 — 文件夹里一份坏文档不拖垮整次搜索
                if single:
                    raise
                continue
            left_before = len(hits)
            for i, ln in longdoc.grep(doc, rx, left):
                where = doc.where(i)
                hits.append(f"{rel(fp)}:{i}{f'（{where}）' if where else ''}: {ln.strip()[:200]}")
            if doc.scanned:
                notes.append(f"{fp.name} 的第 {longdoc._ranges(doc.scanned)} 页是扫描件，里面的字搜不到")
            # 用中文词搜英文文档：32K 评测里模型连搜四个中文词都没有，转头去写脚本、装 pypdf
            if single and len(hits) == left_before and re.search(r"[一-鿿]", pat) and doc.chars and \
                    sum(len(re.findall(r"[一-鿿]", ln)) for ln in doc.lines[:400]
                        if ln != longdoc.SCANNED_LINE and not longdoc._PDF_PAGE.match(ln)) < 20:
                notes.append(f"{fp.name} 基本是外文的，中文词搜不到：换成原文里会用的词再搜")
        else:
            try:
                if fp.stat().st_size > 2_000_000:
                    continue
                raw = fp.read_bytes()
            except OSError:
                continue
            if b"\x00" in raw[:4096]:
                continue
            for i, ln in enumerate(decode(raw).splitlines(), 1):
                if rx.search(ln):
                    hits.append(f"{rel(fp)}:{i}: {ln.strip()[:200]}")
                    if len(hits) >= SEARCH_MAX:
                        break
        if len(hits) >= SEARCH_MAX:
            break
    if timed_out:
        notes.append(f"文件夹太大，搜索超过 {SEARCH_TOTAL_SECS} 秒提前停下了：把 path 指到具体的子文件夹或加 glob 再搜")
    if skipped:
        notes.append(f"还有 {len(skipped)} 份文档太大或太多、这次没搜（{'、'.join(skipped[:5])}{' 等' if len(skipped) > 5 else ''}）："
                     "要搜就把 path 指到那个文件")
    note = ("\n[" + "；".join(notes) + "]") if notes else ""
    if not hits:
        return ToolResult(f"没有找到「{pat}」（{'区分' if flags == 0 else '不区分'}大小写）。" + note)
    head = f"[只列了前 {SEARCH_MAX} 处，范围收窄一点再搜]\n" if len(hits) >= SEARCH_MAX else ""
    return ToolResult(head + "\n".join(hits) + note)


def _walk_files(root: Path):
    seen = 0
    for d, dirs, fs in os.walk(root):
        dirs[:] = sorted(x for x in dirs if not x.startswith(".") and x not in ("node_modules", "__pycache__"))
        for f in sorted(fs):
            if f.startswith("."):
                continue
            seen += 1
            if seen > 5000:
                return
            yield Path(d) / f


def file_tools() -> list[Tool]:
    tools: list[Tool] = []

    # ---- 读 ----
    def list_directory(a: dict, ctx: ToolContext) -> ToolResult:
        base = ctx.scope.readable(a.get("path") or str(ctx.scope.work_dir() or ""))
        if not base.is_dir():
            return ToolResult(f"错误：{base} 不是文件夹")
        depth = int(a.get("depth") or 2)
        lines = []
        found: list[Path] = []
        walked_dirs = 0
        truncated = False
        for dirpath, dirs, files in os.walk(base):
            if ctx.should_stop():
                return ToolResult("错误：用户已停下这一轮，列出文件已中止")
            walked_dirs += 1
            if walked_dirs > LIST_DIR_WALK_MAX:
                truncated = True
                break
            d = Path(dirpath)
            dirs[:] = sorted(x for x in dirs if not x.startswith("."))
            if len(d.relative_to(base).parts) + 1 >= depth:
                dirs[:] = []
            for f in sorted(files):
                if f.startswith(".") or f.startswith("~$"):
                    continue
                found.append(d / f)
            if len(found) > 300:
                truncated = True
                break
        same = _same_content(found, should_stop=ctx.should_stop)
        if ctx.should_stop():
            return ToolResult("错误：用户已停下这一轮，列出文件已中止")
        for fp in found[:300]:
            try:
                size = fp.stat().st_size
            except OSError:
                continue
            note = "空文件" if size == 0 else f"{size // 1024 + 1} KB"
            if str(fp) in same:
                note += f"，和 {same[str(fp)]} 内容完全相同"
            lines.append(f"{fp}  ({note})")
        if truncated or len(found) > 300:
            lines.append("…（太多，已截断；要看某个子文件夹就把它的路径传进来）")
        return ToolResult("\n".join(lines) or "（空文件夹）")

    tools.append(Tool(_fn("list_directory", "列出文件夹里的文件（含子文件夹），带大小；内容一模一样的文件会标出来，判断重复不用再写脚本。",
                          {"path": {"type": "string", "description": "文件夹完整路径，默认用户给的第一个文件夹"},
                           "depth": {"type": "integer", "description": "往下看几层，默认 2"}}, []),
                      list_directory, "read", lambda a: f"看了 {_name(a) if a.get('path') else '文件夹'} 里的文件"))

    def read_file(a: dict, ctx: ToolContext) -> ToolResult:
        p = ctx.scope.readable(a["path"])
        if not p.is_file():
            return ToolResult(f"错误：{p} 不存在或不是文件")
        ext = p.suffix.lower()
        if ext in (".xlsx", ".xlsm"):
            try:
                return ToolResult(excel_service.read_sheet(p.read_bytes(), p.name))
            except excel_service.ExcelError as e:
                return ToolResult(f"错误：{e}")
        if ext in (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"):
            raw = p.read_bytes()
            if not _image_ok(raw):  # 坏图进了请求，模型服务会 400 掉整轮
                return ToolResult(f"错误：{p.name} 打不开，文件可能损坏或不是真正的图片。")
            return ToolResult(f"图片 {p.name}，内容见随后的图片。", images=[raw])
        if ext in (".doc", ".xls", ".ppt", ".wps", ".et"):
            return ToolResult(f"错误：{p.name} 是老版本格式，暂时读不了。请用户另存为 .docx / .xlsx / .pptx 后再拖进来。")
        if ext in _DOC_KINDS:
            try:
                doc = open_doc(p, ctx)
            except longdoc.DocError as e:
                return ToolResult(f"错误：{p.name} {e}")
            if doc.kind == "pdf" and not any(
                    ln.strip() and ln != longdoc.SCANNED_LINE and not longdoc._PDF_PAGE.match(ln) for ln in doc.lines):
                return ToolResult(f"{p.name} 是扫描件（图片），读不出文字。")
        else:
            raw = p.read_bytes()
            if not raw:
                return ToolResult(f"{p.name} 是空文件（0 字节），里面什么都没有。")
            text = raw.decode("utf-8", errors="replace") if b"\x00" not in raw[:4096] else ""
            if not text:
                return ToolResult(f"错误：{p.name} 不是文本文件，读不了。")
            doc = longdoc.from_text(p.name, text)
        res = _read_doc(doc, p, a, ctx)
        if doc.kind == "pdf" and doc.scanned and a.get("pages") not in (None, "") and not res.failed and ctx.vision:
            # 点名要读的页里有扫描件：渲染成图片给模型看（只在按页读时给，整份读不塞图）
            pa, pb = longdoc.parse_pages(a["pages"], len(doc.pages))
            want = [x for x in doc.scanned if pa <= x <= pb]
            imgs = longdoc.render_pages(p, want[:longdoc.SCAN_IMAGES])
            if imgs:
                res.images = imgs
                shown = want[:len(imgs)]
                res.text += (f"\n[第 {longdoc._ranges(shown)} 页是扫描件：页面的图片附在后面，直接看图。看图认出来的字可能有错，"
                             "关键的数字、名称在回复里提醒用户对一下原件。"
                             + (f"第 {longdoc._ranges(want[len(imgs):])} 页也是扫描件，这次没给图，要看再按页读。" if len(want) > len(imgs) else "") + "]")
        return res

    def _read_label(a: dict) -> str:
        pg = str(a.get("pages") or "").strip()
        return f"读了 {_name(a)}" + (f" 第 {pg.replace('-', '–').rstrip('–')}{' 页起' if pg.endswith('-') else ' 页'}" if pg else "")

    tools.append(Tool(_fn("read_file", "读文件内容，带行号。Word（.docx）给出 ¶段落号 和 [表K] 行列号；Excel 给出真实行号和列字母；"
                                       "PowerPoint 按页给出每个形状的 [#编号]、表格、图表数据、备注；PDF 按页给文字；图片直接给你看。"
                                       "一次读不完的长文档会先给页数和目录，之后按页 / 按行一段一段读；只找某处内容先用 search_files。",
                          {"path": {"type": "string", "description": _PATH_DESC},
                           "start_line": {"type": "integer"}, "end_line": {"type": "integer"},
                           "pages": {"type": "string", "description": "可选，PDF / PPT 按页读：\"12-30\"、\"84-\"（到末尾）、\"7\"。给了它就不用行号"}},
                          ["path"]),
                      read_file, "read", _read_label))

    def search_files(a: dict, ctx: ToolContext) -> ToolResult:
        target = a.get("path") or str(ctx.scope.work_dir() or "")
        if not target:
            return ToolResult("错误：要搜哪个文件或文件夹？把完整路径填进 path。")
        root = ctx.scope.readable(target)
        if not root.exists():
            return ToolResult(f"错误：{root} 不存在")
        return search_tree(root, a, ctx, files=_walk_files, rel=str, decode=lambda b: b.decode("utf-8", "replace"))

    tools.append(Tool(_fn("search_files", "在一个文件或文件夹里按内容搜文字（Word / PDF / PPT 和文本文件都能搜），返回「路径:行号（第几页）: 那一行」。"
                                          "默认按字面、不区分大小写。在长文档里找某一条、某个词、某个数，先用它定位，再用 read_file 只读那几页，不要整份读。"
                                          "Excel 里找内容用 read_excel。",
                          {"pattern": {"type": "string", "description": "要找的文字；搜不到就换个更短的说法（PDF 里一句话可能被换行拆开）"},
                           "path": {"type": "string", "description": "要搜的文件或文件夹的完整路径，默认用户给的第一个文件夹"},
                           "regex": {"type": "boolean"}, "case_sensitive": {"type": "boolean"}}, ["pattern"]),
                      search_files, "read", lambda a: f"在 {_name(a) if a.get('path') else '文件夹'} 里搜了「{str(a.get('pattern') or '')[:40]}」"))

    def read_excel(a: dict, ctx: ToolContext) -> ToolResult:
        p = ctx.scope.readable(a["path"])
        if not p.is_file():
            return ToolResult(f"错误：{p} 不存在或不是文件")
        try:
            return ToolResult(excel_service.read_sheet(p.read_bytes(), p.name, sheet=a.get("sheet"), start_row=a.get("start_row"),
                                                       max_rows=int(a.get("max_rows") or 200), header_row=a.get("header_row")))
        except excel_service.ExcelError as e:
            return ToolResult(f"错误：{e}")

    tools.append(Tool(_office("read_excel"), read_excel, "read", lambda a: f"读了 {_name(a)}"))

    # ---- 写 ----
    def _guard_write(a: dict, ctx: ToolContext) -> Path:
        p = ctx.scope.writable(a["path"])
        if not ctx.scope.owned(p):  # 自己目录里的不留副本、不进「本轮改动」
            ctx.changes.before_write(p)
        p.parent.mkdir(parents=True, exist_ok=True)
        return p

    def write_file(a: dict, ctx: ToolContext) -> ToolResult:
        if "content" not in a:
            return ToolResult("错误：缺少 content（参数可能被截断了，分几次写）")
        if Path(a["path"]).suffix.lower() in (".docx", ".xlsx", ".pptx"):
            return ToolResult("错误：这不是文本文件。Word 用 write_docx，Excel 用 write_excel，改现有 PPT 用 edit_pptx")
        existed = Path(a["path"]).exists()
        p = _guard_write(a, ctx)
        p.write_text(a["content"], encoding="utf-8")
        ctx.created(p)
        return ToolResult(f"已{'覆盖' if existed else '新建'} {p}")

    tools.append(Tool(_fn("write_file", "写入或覆盖一个文本文件（.txt / .md / .csv 等）。",
                          {"path": {"type": "string", "description": _PATH_DESC}, "content": {"type": "string"}},
                          ["path", "content"]),
                      write_file, "write", lambda a: f"写入 {_name(a)}",
                      _write_confirm("新建", lambda a: f"约 {len(str(a.get('content') or ''))} 字。")))

    def write_docx(a: dict, ctx: ToolContext) -> ToolResult:
        tpl = ctx.scope.readable(a["template"]).read_bytes() if a.get("template") else None
        data = docx_service.convert_md_to_docx(a["markdown"], {}, template=tpl)
        existed = Path(a["path"]).exists()
        p = _guard_write(a, ctx)
        p.write_bytes(data)
        ctx.created(p)
        return ToolResult(f"已{'覆盖' if existed else '新建'} {p}" + ("（套用了模板的样式、页眉页脚）" if tpl else ""))

    tools.append(Tool(_fn("write_docx", "用 Markdown 生成一份新的 Word 文档。# 标题、段落、列表、表格都会转成 Word 原生格式。"
                                        "给 template（一份现有 .docx）时套用它的样式和页眉页脚、正文换成你写的。改现有文档的局部用 edit_docx。",
                          {"path": {"type": "string", "description": "要生成的 .docx 完整路径"},
                           "markdown": {"type": "string"},
                           "template": {"type": "string", "description": "可选，作模板的 .docx 完整路径"}},
                          ["path", "markdown"]),
                      write_docx, "write", lambda a: f"写入 {_name(a)}",
                      _write_confirm("新建", lambda a: "套用《" + _name(a, "template") + "》的格式。" if a.get("template") else "")))

    def write_excel(a: dict, ctx: ToolContext) -> ToolResult:
        data, names, *_ = excel_service.build_workbook(a["sheets"], style=a.get("style", True))
        existed = Path(a["path"]).exists()
        p = _guard_write(a, ctx)
        p.write_bytes(data)
        ctx.created(p)
        return ToolResult(f"已{'覆盖' if existed else '新建'} {p}：{len(names)} 张表（{'、'.join(names)}）")

    def _sheets_detail(a: dict) -> str:
        sh = [s for s in a.get("sheets") or [] if isinstance(s, dict)]
        rows = sum(len(s.get("rows") or []) for s in sh)
        return f"{len(sh)} 张表，共 {rows} 行。" if sh else ""

    tools.append(Tool(_office("write_excel"), write_excel, "write", lambda a: f"写入 {_name(a)}",
                      _write_confirm("新建", _sheets_detail)))

    def edit_excel(a: dict, ctx: ToolContext) -> ToolResult:
        p = _guard_write(a, ctx)
        data, report = excel_service.apply_ops(p.read_bytes(), a.get("ops") or [], keep_vba=p.suffix.lower() == ".xlsm",
                                               accept_loss=bool(a.get("accept_loss")))
        if data is not None:
            p.write_bytes(data)
        return _edit_result(excel_service.format_edit_report(p.name, report, written=data is not None), data, report)

    tools.append(Tool(_office("edit_excel"), edit_excel, "write", lambda a: f"改了 {_name(a)}",
                      _write_confirm("改", lambda a: _ops_summary(a.get("ops"), _EXCEL_OPS))))

    def edit_docx(a: dict, ctx: ToolContext) -> ToolResult:
        p = _guard_write(a, ctx)
        data, report = docx_edit_service.apply_ops(p.read_bytes(), a.get("ops") or [], accept_loss=bool(a.get("accept_loss")))
        if data is not None:
            p.write_bytes(data)
        return _edit_result(docx_edit_service.format_report(p.name, report, written=data is not None), data, report)

    tools.append(Tool(_office("edit_docx"), edit_docx, "write", lambda a: f"改了 {_name(a)}",
                      _write_confirm("改", lambda a: _ops_summary(a.get("ops"), _DOCX_OPS))))

    def edit_pptx(a: dict, ctx: ToolContext) -> ToolResult:
        if Path(str(a.get("path") or "")).suffix.lower() not in (".pptx", ".pptm"):
            return ToolResult("错误：edit_pptx 只改 .pptx / .pptm")

        def load_image(src: str) -> bytes | None:
            try:
                f = ctx.scope.readable(src)
            except OutOfScope:
                return None
            return f.read_bytes() if f.is_file() else None

        p = _guard_write(a, ctx)
        try:
            data, report = pptx_edit_service.apply_ops(p.read_bytes(), a.get("ops"), load_image)
        except pptx_edit_service.PptxEditError as e:
            return ToolResult(f"错误：{e}")
        if data is not None:
            p.write_bytes(data)
            # 桌面端不渲染 pptx 量溢出：回执里那句「没能自动量」照实说，交付时提醒用户打开看一眼
        return _edit_result(_pptx_text(pptx_edit_service.format_report(p.name, report)), data, report)

    tools.append(Tool(_pptx_schema(), edit_pptx, "write", lambda a: f"改了 {_name(a)}",
                      _write_confirm("改", _pptx_summary)))

    def run_python(a: dict, ctx: ToolContext) -> ToolResult:
        if a.get("cwd"):
            try:
                own_cwd = ctx.scope.readable(str(a["cwd"]))
            except OutOfScope as e:
                return ToolResult(f"错误：{e}")
            if not own_cwd.is_dir():
                return ToolResult(f"错误：{own_cwd} 不是文件夹")
            return _run_py(a, ctx, own_cwd)
        cwd = ctx.scope.work_dir()
        scratch = None
        if cwd is None:  # 没给文件也要能算数（网页上抄下来的金额求和、比价）：在一个用完就删的临时目录里跑
            import tempfile
            scratch = Path(tempfile.mkdtemp(prefix="vela-calc-"))
            cwd = scratch
        roots = ctx.scope.folders or ([] if scratch else [cwd])
        befores = [(r, ctx.changes.snapshot_folder(r)) for r in roots]
        # 桌面 / 文稿 / 下载：脚本常把产出直接写到那里（「放桌面」）。不在上面的快照里，不单独看的话
        # 新建的文件既进不了「本轮改动」、撤销不了，模型也读不回自己刚写的那份（评测 H2：只好另存一份「(1)」）
        saved_before = {}
        for d in ctx.scope.save_dirs:
            saved_before[d] = _top_listing(d)
        for f in ctx.scope.saved:  # 这次对话早先建在那里的文件，脚本可能接着改：先留副本，改了也撤得回
            if f.is_file():
                ctx.changes.before_write(f)
        try:
            # -X utf8 不能换成环境变量：-I 连 PYTHONUTF8 / PYTHONIOENCODING 一起忽略，中文 Windows 上
            # 输出按 GBK 写、这边按 UTF-8 解成乱码（KeyError: '����'），open() 不写 encoding 也按 GBK 读写用户的 csv
            r = _run_script(a, ctx, cwd)
        finally:
            changed = [c for root, before in befores for c in ctx.changes.diff_folder(root, before)]
            for c in changed:
                ctx.created(Path(c))
            touched_existing = []
            for d, before in saved_before.items():
                new, mod = _save_dir_diff(d, before, ctx.scope.saved)
                for p in new:
                    ctx.changes.items.setdefault(str(p), Change(str(p), True, None))
                    ctx.scope.add_created(p)
                    changed.append(str(p))
                touched_existing += mod
        if scratch:
            shutil.rmtree(scratch, ignore_errors=True)
        if r.stopped:
            return ToolResult(_stopped_text(r, changed))
        out = r.stdout.decode("utf-8", "replace")
        err = r.stderr.decode("utf-8", "replace")
        if r.returncode == 0 and changed:  # 只看不改的核对脚本不算做法
            ctx.scripts.append(a.get("code") or "")
        text = f"退出码 {r.returncode}\n{out[-6000:]}" + (f"\n[stderr]\n{err[-3000:]}" if err.strip() else "")
        if changed:
            text += "\n[脚本改动 / 新建了这些文件] " + "、".join(Path(c).name for c in changed[:20])
        if touched_existing:
            text += ("\n[注意：脚本改动了存放处里原来就有的文件 " + "、".join(p.name for p in touched_existing[:10]) +
                     "。那里只能新建、不能改已有的文件，这些改动撤销不了；如实告诉用户改了哪些。]")
        return ToolResult(("错误：" if r.returncode else "") + text)

    def _run_py(a: dict, ctx: ToolContext, cwd: Path) -> ToolResult:
        """带 cwd 跑：多半在自己的目录里（下载、解压、跑装好的技能）。用户给的文件夹照样留副本，脚本顺手改了那里也撤得回。"""
        roots = [] if ctx.scope.owned(cwd) else list(ctx.scope.folders)
        befores = [(r, ctx.changes.snapshot_folder(r)) for r in roots]
        try:
            r = _run_script(a, ctx, cwd)
        finally:
            changed = [c for root, before in befores for c in ctx.changes.diff_folder(root, before)]
            for c in changed:
                ctx.created(Path(c))
        if r.stopped:
            return ToolResult(_stopped_text(r, changed))
        out = r.stdout.decode("utf-8", "replace")
        err = r.stderr.decode("utf-8", "replace")
        if r.returncode == 0 and changed:
            ctx.scripts.append(a.get("code") or "")
        text = f"退出码 {r.returncode}\n{out[-6000:]}" + (f"\n[stderr]\n{err[-3000:]}" if err.strip() else "")
        if changed:
            text += "\n[脚本改动 / 新建了这些文件] " + "、".join(Path(c).name for c in changed[:20])
        return ToolResult(("错误：" if r.returncode else "") + text)

    def _plan(a: dict) -> list[str]:
        return [str(x).strip() for x in (a.get("plan") or []) if str(x).strip()]

    def _run_confirm(a: dict, ctx: ToolContext) -> dict:
        if a.get("cwd") and ctx.scope.owned(str(a["cwd"])):
            return {"title": "要在 轻舟 自己的目录里运行一段脚本，可以吗？", "items": _plan(a), "allow_label": "可以，照这样做",
                    "body": "常用来下载、安装或运行它装好的工具。不碰你的文件。", "detail": a.get("code") or ""}
        where = ctx.scope.work_dir()
        if where is None:
            return {"title": "要运行一段计算脚本，可以吗？", "items": _plan(a), "allow_label": "可以，照这样做",
                    "body": "你这次没给文件，脚本在一个临时文件夹里跑，跑完就删。", "detail": a.get("code") or ""}
        return {"title": f"要这样处理「{where.name}」里的文件，可以吗？",
                "items": _plan(a), "allow_label": "可以，照这样做",
                "body": "运行前会给文件夹里的文件留副本，随时能撤回。",
                "detail": a.get("code") or ""}

    def _run_precheck(a: dict, ctx: ToolContext) -> str | None:
        if not _plan(a):
            return "缺少 plan：先逐条说清这段脚本会对哪些文件做什么（用户要看着它决定同不同意），再发起"
        if pylib.SELF_INSTALL.search(a.get("code") or ""):
            # 11-09 评测：没有 pip 时它 ensurepip 装进程序自己的 Python、用系统的 /usr/bin/python3 装进用户目录、
            # 或者每个对话新建一个虚拟环境——装在哪不受管，还越装越多
            return ("不要在脚本里装 Python 包（pip / ensurepip / venv / uv / conda）。要用第三方包就调 install_python_packages，"
                    "装进你自己的目录，run_python 里直接 import，以后的对话也能用")
        return None

    tools.append(Tool(_fn("run_python", "在用户给的文件夹里运行一段 Python 脚本（当前目录就是那个文件夹；没给文件时在临时目录里跑，用来算数、整理从网页上抄下来的数据）。可用 openpyxl、pandas、python-docx。"
                                        "适合批量处理表格：合并、去重、汇总、比对。挪文件、改名、归类用 move_files，不要用脚本。"
                                        "不要用它删除用户文件，也不要访问用户没给你的位置（你自己的目录除外）。"
                                        "能联网：下载东西、装技能就带 cwd 在你自己的目录里跑。缺第三方包用 install_python_packages 装，不要在脚本里 pip install。",
                          {"plan": {"type": "array", "items": {"type": "string"},
                                    "description": "这段脚本会做什么，按文件逐条说人话，如「把 12 张科室表合并成 汇总.xlsx」"
                                                   "「去掉 汇总.xlsx 里重复的行」。会原样给用户看，不要写代码"},
                           "code": {"type": "string"},
                           "timeout_seconds": {"type": "integer",
                                               "description": f"可选，最多跑多久（秒），默认 {SCRIPT_TIMEOUT}、最多 {SCRIPT_TIMEOUT_MAX}。"
                                                              "转码长视频这类要跑很久的才设大，按素材时长估；到时间会连同脚本启动的程序一起结束"},
                           "cwd": {"type": "string", "description": "可选，脚本的当前目录（完整路径）：你自己的目录或其中的子文件夹，"
                                                                  "或用户给的文件夹。不填就是用户给的第一个文件夹"}}, ["plan", "code"]),
                      run_python, "write", lambda a: "运行了一段处理脚本", _run_confirm, _run_precheck))

    def install_packages(a: dict, ctx: ToolContext) -> ToolResult:
        home = ctx.scope.own
        if home is None:
            return ToolResult("错误：没有你自己的目录，装不了")
        text = pylib.install(ctx.python, home, [str(x) for x in (a.get("packages") or [])])
        return ToolResult(text)

    def _install_confirm(a: dict, ctx: ToolContext) -> dict | None:
        specs = [str(x).strip() for x in (a.get("packages") or []) if str(x).strip()]
        have = pylib.installed(ctx.scope.own)
        if specs and all(pylib._req_name(s) in have and not re.search(r"[<>=!~]", s) for s in specs):
            return None  # 都装过了，什么也不下载
        return {"title": f"要从网上下载 Python 包 {'、'.join(specs)}，可以吗？", "allow_label": "可以，下载安装",
                "items": [str(a.get("why") or "").strip()] if str(a.get("why") or "").strip() else [],
                "body": "装在 轻舟 自己的目录里，不碰你的文件，也不改电脑上别的程序。装一次以后都能用。"}

    tools.append(Tool(_fn("install_python_packages",
                          "下载安装 Python 第三方包（如 imageio-ffmpeg、PyAV、opencv-python-headless），装进你自己的目录，"
                          "之后 run_python 里直接 import，以后的对话也能用。装过的会跳过；上下文里「你装过的 Python 包」那行就是已经有的，有就别再装。"
                          "只装这件事要用的。不要在 run_python 里自己 pip install、ensurepip 或新建虚拟环境，也不要用电脑上别的 Python 装。",
                          {"packages": {"type": "array", "items": {"type": "string"},
                                        "description": "包名，可带版本要求，如 [\"imageio-ffmpeg\"]、[\"av>=12\"]"},
                           "why": {"type": "string", "description": "装来做什么，一句人话，会给用户看，如「电脑上没有 ffmpeg，剪视频要用」"}},
                          ["packages", "why"]),
                      install_packages, "write", lambda a: "安装了 " + "、".join(str(x) for x in (a.get("packages") or [])),
                      _install_confirm))

    # ---- 整理：挪位置 / 改名 ----
    def _moves(a: dict, ctx: ToolContext) -> tuple[list[tuple[Path, Path]], list[str]]:
        out, problems, seen, srcs = [], [], set(), set()
        for m in a.get("moves") or []:
            if not isinstance(m, dict):
                continue
            src_raw, dst_raw = str(m.get("from") or ""), str(m.get("to") or "")
            try:
                src = ctx.scope.readable(src_raw)
                ctx.scope.writable(src_raw)  # 挪走 = 原位置没了，只读的仓库里也不行
                dst = ctx.scope.writable(dst_raw)
            except OutOfScope as e:
                problems.append(str(e))
                continue
            if not src.is_file():
                problems.append(f"{src} 不存在或不是文件")
            elif src in srcs:  # 同一个文件写了两条：第二条挪的时候文件已经不在了，会挪到一半报错
                problems.append(f"{src} 在清单里出现了两次，一个文件只能挪到一个地方")
            elif dst.exists() or dst in seen:
                problems.append(f"{dst} 已经有同名文件了，换个名字")
            elif src == dst:
                problems.append(f"{src} 挪到原位置，不用挪")
            else:
                out.append((src, dst))
                seen.add(dst)
                srcs.add(src)
        if not out and not problems:
            problems.append("moves 是空的")
        return out, problems

    def _move_precheck(a: dict, ctx: ToolContext) -> str | None:
        _, problems = _moves(a, ctx)
        return "这些挪不了，一个都没动，改好再发起：\n" + "\n".join(problems[:20]) if problems else None

    def _rel(p: Path, ctx: ToolContext) -> str:
        root = ctx.scope.work_dir()
        try:
            return str(p.relative_to(root)) if root else p.name
        except ValueError:
            return str(p)

    def _move_confirm(a: dict, ctx: ToolContext) -> dict:
        moves, _ = _moves(a, ctx)
        renamed = sum(1 for s, d in moves if s.parent == d.parent)
        where = ctx.scope.work_dir()
        parts = [f"{len(moves) - renamed} 个挪进别的文件夹" if len(moves) - renamed else "", f"{renamed} 个改名" if renamed else ""]
        return {"title": f"要这样整理「{where.name if where else '文件夹'}」里的 {len(moves)} 个文件，可以吗？",
                "items": [f"{_rel(s, ctx)} → {_rel(d, ctx)}" for s, d in moves], "allow_label": "可以，照这样整理",
                "body": "，".join(x for x in parts if x) + "。不删任何文件，原来的位置都记着，随时能撤回。",
                "deny_text": "文件都没动。要换个整理法就直接说。"}

    def move_files(a: dict, ctx: ToolContext) -> ToolResult:
        moves, problems = _moves(a, ctx)
        if problems:
            return ToolResult("错误：" + "；".join(problems[:20]))
        for src, dst in moves:
            ctx.changes.before_write(src)  # 原位置：撤销时从副本放回
            ctx.changes.before_write(dst)  # 新位置：撤销时挪进回收区
            fresh, up = [], dst.parent
            while not up.exists():
                fresh.append(up)
                up = up.parent
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(dst))
            ctx.changes.record_move(src, dst, fresh)
            ctx.created(dst)
            ctx.moves[str(dst)] = str(src)
        return ToolResult(f"已挪好 {len(moves)} 个文件")

    tools.append(Tool(_fn("move_files", "整理文件：挪到子文件夹、改名、归类（重复的挪进一个子文件夹，不要删）。"
                                        "一次把整个整理方案都放进 moves，用户会在确认卡上看到逐条清单再决定；目标位置已有同名文件会整个拒绝。"
                                        "子文件夹不存在会自动建。",
                          {"moves": {"type": "array", "items": {"type": "object", "properties": {
                              "from": {"type": "string", "description": "原文件完整路径"},
                              "to": {"type": "string", "description": "新的完整路径（含文件名）"}}, "required": ["from", "to"]}}},
                          ["moves"]),
                      move_files, "write", lambda a: f"整理了 {len(a.get('moves') or [])} 个文件", _move_confirm, _move_precheck))
    return tools


def _image_ok(raw: bytes) -> bool:
    try:
        from PIL import Image

        with Image.open(io.BytesIO(raw)) as im:
            im.load()
        return True
    except Exception:  # noqa: BLE001
        return False


def _same_content(files: list[Path], should_stop: Callable[[], bool] = lambda: False) -> dict[str, str]:
    """内容完全相同的文件 {后出现的: 先出现的文件名}。只给大小相同的算哈希，空文件不算重复。"""
    import hashlib

    by_size: dict[int, list[Path]] = {}
    for fp in files:
        if should_stop():
            return {}
        try:
            size = fp.stat().st_size
        except OSError:
            continue
        if 0 < size <= 50 * 1024 * 1024:
            by_size.setdefault(size, []).append(fp)
    out: dict[str, str] = {}
    for group in by_size.values():
        if len(group) < 2:
            continue
        first: dict[str, Path] = {}
        for fp in group:
            if should_stop():
                return out
            try:
                h = hashlib.sha1(fp.read_bytes()).hexdigest()
            except OSError:
                continue
            if h in first:
                out[str(fp)] = first[h].name
            else:
                first[h] = fp
    return out


SCRIPT_TIMEOUT = 180
SCRIPT_TIMEOUT_MAX = 1800


@dataclass
class _Ran:
    returncode: int | None
    stdout: bytes
    stderr: bytes
    stopped: str = ""  # 超时 / 用户停下：进程树已结束
    secs: int = 0


def _run_script(a: dict, ctx: ToolContext, cwd: Path) -> _Ran:
    """跑 run_python 的脚本。和 subprocess.run(timeout=…) 的区别（11-09 Windows 视频评测）：
    - 超时 / 点停止时结束整棵进程树。原来只杀 Python，它起的 ffmpeg 留在后台接着编码：文件一直被占着删不掉
      （WinError 32），几个孤儿 ffmpeg 抢 CPU，模型重试一次超时一次，一轮 15 分钟什么也没做出来。
    - stdin 接空：ffmpeg 输出文件已存在又没写 -y 时会问「Overwrite? [y/N]」，原来就一直等着。
    - 能等得更久（timeout_seconds），等的时候用户点停止马上停。"""
    from .code_tools import _kill_tree
    from .processes import track_popen, untrack_popen

    try:
        limit = int(a.get("timeout_seconds") or SCRIPT_TIMEOUT)
    except (TypeError, ValueError):
        limit = SCRIPT_TIMEOUT
    limit = max(5, min(limit, SCRIPT_TIMEOUT_MAX))
    kw = {"creationflags": 0x00000200} if sys.platform == "win32" else {"start_new_session": True}  # NEW_PROCESS_GROUP
    proc = subprocess.Popen([ctx.python, "-I", "-X", "utf8", "-c", pylib.boot(ctx.scope.own), a.get("code") or ""],
                            cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            env={**_child_env(), "PYTHONIOENCODING": "utf-8"}, **kw)
    track_popen(proc)
    t0 = time.monotonic()
    try:
        while True:
            try:
                out, err = proc.communicate(timeout=0.5)  # 超时后再调用不会丢输出（文档写明可以重试）
                return _Ran(proc.returncode, out, err, secs=int(time.monotonic() - t0))
            except subprocess.TimeoutExpired:
                pass
            why = "用户点了停止" if ctx.should_stop() else (f"超过 {limit} 秒" if time.monotonic() - t0 > limit else "")
            if why:
                _kill_tree(proc)
                try:  # 子进程另开了进程组还握着管道时，别在这里一直等
                    out, err = proc.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    out, err = b"", b""
                return _Ran(None, out or b"", err or b"", why, int(time.monotonic() - t0))
    finally:
        if proc.poll() is None:
            _kill_tree(proc)
        untrack_popen(proc)


def _stopped_text(r: _Ran, changed: list[str]) -> str:
    tail = (r.stdout.decode("utf-8", "replace")[-2000:] + "\n" + r.stderr.decode("utf-8", "replace")[-1500:]).strip()
    text = f"错误：脚本{r.stopped}，已结束（连同它启动的程序）"
    if tail:
        text += f"\n已有的输出：\n{tail}"
    if changed:
        text += "\n[已经改动 / 新建了这些文件，可能是半成品] " + "、".join(Path(c).name for c in changed[:20])
    if r.stopped.startswith("超过"):
        text += ("\n先想清楚是真的慢还是卡住了：命令会不会停不下来（比如 ffmpeg 用 -loop 1 循环图片却没写 -shortest 或 -t）、"
                 "在等输入？真是素材大要跑很久，就按时长估一个 timeout_seconds 再跑。")
    return text


def _child_env() -> dict:
    # PATHEXT / COMSPEC：脚本里用 shell 调系统命令（netsh、ipconfig）时 Windows 靠它们找到 .exe 和 cmd
    keep = ("PATH", "PATHEXT", "COMSPEC", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "HOME", "USERPROFILE", "LANG", "LC_ALL", "APPDATA", "LOCALAPPDATA")
    return {k: os.environ[k] for k in keep if k in os.environ}


def ask_user_tool() -> Tool:
    def ask_user(a: dict, ctx: ToolContext) -> ToolResult:
        opts = [str(o) for o in (a.get("options") or []) if str(o).strip()][:6]
        q = str(a.get("question") or "").strip()
        return ToolResult("[已向用户提问，等用户回答。本轮到此结束]", ends_turn=True,
                          question={"question": q, "options": opts if len(opts) >= 2 else []})

    # 提交 / 发送这类对外动作不在这里问：界面的确认卡会让用户最后点头（system prompt 同一条）
    return Tool(_fn("ask_user", "停下来问用户一个问题，本轮随即结束。只在没法开始（要处理的文件没给、要做什么完全没说），"
                                "或几种理解做出来完全不同、做错了要返工改用户文件时用。写文字材料缺细节时不要问，"
                                "按常用写法补或写成【待填】占位，直接写出来。能给选项就给 2–6 个短选项，用户点一下就能回答。",
                    {"question": {"type": "string"},
                     "options": {"type": "array", "items": {"type": "string"}, "description": "可点的选项，每项一句短话"}},
                    ["question"]),
                ask_user, "ask", lambda a: "问了你一个问题")


_DIAG_LABEL = {"network": "网络", "dns": "域名解析", "proxy": "代理设置", "printer": "打印机", "disk": "磁盘空间",
               "cpu_memory": "CPU 和内存", "services": "系统服务", "shared_drive": "共享盘", "events": "系统日志"}


def diag_tool() -> Tool:
    from . import diag

    def run_diagnostic(a: dict, ctx: ToolContext) -> ToolResult:
        item = str(a.get("item") or "")
        try:
            out = diag.run(item, str(a.get("target") or ""))
        except ValueError as e:
            return ToolResult(f"错误：{e}")
        except subprocess.TimeoutExpired:
            return ToolResult("错误：这项检测 60 秒没跑完，可能电脑很卡，换一项或请用户稍后再试")
        return ToolResult(f"[{_DIAG_LABEL.get(item, item)}]\n{out}")

    return Tool(_fn("run_diagnostic", "运行一项只读的电脑检测，只查不改。可选项：\n" +
                    "\n".join(f"- {k}：{v}" for k, v in diag.ITEMS.items()),
                    {"item": {"type": "string", "enum": list(diag.ITEMS)},
                     "target": {"type": "string", "description": "可选。要测的主机名或 IP，如 fileserver01、10.20.1.10"}}, ["item"]),
                run_diagnostic, "read", lambda a: f"检查了{_DIAG_LABEL.get(str(a.get('item')), '电脑')}")


def read_reference_files(paths: list[Path], ctx: ToolContext, *,
                         max_total: int = 24_000, max_per: int = 12_000) -> tuple[str, list[bytes]]:
    """对话模式（talk）的只读参考文件提取：绝不写盘、不挂文件工具，把文本/文档摘进本轮参考上下文。"""
    if not paths:
        return "", []
    blocks: list[str] = []
    images: list[bytes] = []
    used = 0
    for p in paths:
        if ctx.should_stop():
            break
        if not p.is_file():
            blocks.append(f"### 参考文件：{p.name}\n（文件已不存在，无法读取）")
            continue
        ext = p.suffix.lower()
        if ext in (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"):
            try:
                raw = p.read_bytes()
            except OSError as e:
                blocks.append(f"### 参考文件：{p.name}\n（读取失败：{e}）")
                continue
            if _image_ok(raw) and len(images) < 6:
                images.append(raw)
                blocks.append(f"### 参考图片：{p.name}\n（图片已随本轮消息附上，请直接查看）")
            else:
                blocks.append(f"### 参考图片：{p.name}\n（图片损坏或超出数量上限，未附上）")
            continue
        if ext in (".doc", ".xls", ".ppt", ".wps", ".et"):
            blocks.append(f"### 参考文件：{p.name}\n（旧版 Office 格式暂不支持直接提取，请另存为 .docx/.xlsx/.pptx 或切到通用模式处理）")
            continue
        text = ""
        try:
            if ext in (".xlsx", ".xlsm"):
                text = excel_service.read_sheet(p.read_bytes(), p.name)
            elif ext in _DOC_KINDS:
                doc = open_doc(p, ctx)
                if doc is None:
                    text = "（无法解析此文档）"
                elif doc.kind == "pdf" and not any(
                        ln.strip() and ln != longdoc.SCANNED_LINE and not longdoc._PDF_PAGE.match(ln) for ln in doc.lines):
                    text = "（此 PDF 为扫描图片，无法提取文字；如需识别或深入处理，可切到「通用」模式）"
                else:
                    text = "\n".join(doc.lines)
            else:
                raw = p.read_bytes()
                if not raw:
                    text = "（空文件）"
                elif b"\x00" in raw[:4096]:
                    text = "（非文本二进制文件，无法在纯对话模式下直接阅读）"
                else:
                    text = raw.decode("utf-8", errors="replace")
        except Exception as e:  # noqa: BLE001
            text = f"（读取失败：{e}）"
        budget = min(max_per, max(0, max_total - used))
        if budget <= 0:
            blocks.append(f"### 参考文件：{p.name}\n（已达本轮参考字数上限，未展开；如需完整精读多份长文档，可一键转到「通用」模式）")
            continue
        clipped = False
        if len(text) > budget:
            text = text[:budget].rstrip()
            clipped = True
        used += len(text)
        tail = "\n…[内容较长已截断；如需完整精读或修改原件，可切到「通用」模式]" if clipped else ""
        blocks.append(f"### 参考文件：{p.name}\n{text}{tail}")
    if not blocks:
        return "", images
    header = "[以下为用户附带的只读参考文件，仅用于回答问题，不会修改原件]\n\n"
    return header + "\n\n".join(blocks), images


def all_tools(browser: bool = False, desktop: bool = False) -> dict[str, Tool]:
    from .desktop.tools import desktop_tools
    from .web_tools import web_tools

    return {t.name: t for t in [*file_tools(), *(web_tools() if browser else []), *(desktop_tools() if desktop else []),
                                diag_tool(), ask_user_tool()]}


__all__ = ["Tool", "ToolContext", "ToolResult", "OutOfScope", "all_tools", "read_reference_files"]
