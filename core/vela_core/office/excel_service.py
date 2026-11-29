"""Excel：read_excel / write_excel / edit_excel 三个工具的实现（tool_runtime 只做分发与闸）。

三件事各自修一个真实缺口：

- **读**（`read_sheet`）原来是 `data_only=True` + 只读模式 + 第一行当表头。于是
  ① 没有缓存值的公式格（openpyxl / write_excel 生成的文件、各种系统导出、以及
  edit_excel 改过的文件——openpyxl 保存时不写计算结果）整格读成空；② 合并单元格
  只有左上角有值，「分组列合并」读出来像缺数据；③ 第一行是合并大标题的中文报表
  整张错位；④ 没法翻页，32K 截断还切在行中间，第 5000 行以后永远读不到。
  现在：公式没缓存值就显示公式本身；合并区域的值填进它覆盖的每一格；表头自动
  探测（可显式指定）；输出带 **Excel 行号**和列字母——edit_excel 按这个坐标改，
  同 read_file 的行号之于 replace_lines。按整行截断并给出下一页的 start_row。

- **写**（`build_workbook`）原来只有数据。现在默认表头加粗 + 冻结首行 + 按内容
  估列宽（中文按两个字符宽），可选合并单元格 / 列宽 / 筛选。`=` 开头的串本来就会被
  openpyxl 当公式写——`=== 分隔线 ===` 这种会写出一个坏公式，Excel 打开就报修复，
  所以 `==` / `= ` 开头的按文本写。

- **改原件**（`apply_ops`）是新的：之前唯一的写法是整份重建，用户上传的模板（列宽、
  颜色、下拉、公式、合并）写一次就全没了，QA 回填「实际结果」只能整表重写。
  ⚠️ openpyxl 往返会**静默丢掉**它不认识的东西（形状 / 文本框、切片器、x14 扩展
  格式的下拉校验与条件格式、ActiveX…）。所以改前改后各清点一次包内部件，少了
  任何一类就**不写盘**，报出会丢什么，要求先问用户（`accept_loss=true` 才放行）。
  机械地清点而不是维护一份「openpyxl 支持什么」的清单：清单会过期，清点不会。
"""
from __future__ import annotations

import datetime as _dt
import io
import math
import re
import zipfile
from dataclasses import dataclass, field

XLSX_EXTS = (".xlsx", ".xlsm")
DEFAULT_MAX_ROWS = 200
MAX_ROWS_CAP = 5000
OUTPUT_CHAR_BUDGET = 30_000      # 与 read_file 的 32K 上限对齐，留出抬头与脚注
CELL_DISPLAY_CAP = 800           # 单格显示上限：一格 5000 字的备注不该吃掉半页预算
MAX_CELL_CHARS = 32_000          # Excel 单格硬上限 32767
FULL_MODE_MAX_BYTES = 2 * 1024 * 1024        # 压缩包超 2 MB 就流式读：合并/隐藏行列不处理，换内存与速度
FULL_MODE_MAX_XML_BYTES = 16 * 1024 * 1024   # 或解压后 sheet/sharedStrings XML 合计超 16 MB 也走流式
MAX_EMPTY_STREAK = 5000                      # 流式模式下连续这么多空行即止步，防百万空格式行卡死
MAX_READ_COLS = 500                          # 单行最多展示列数：防 XFD(16384) 处一个误填空格撑爆表格
_OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
HEADER_SCAN_ROWS = 10
MAX_OPS = 40


class ExcelError(Exception):
    """给模型看的错误（文案就是工具结果）。"""


def is_excel_path(path: str) -> bool:
    return (path or "").lower().endswith(XLSX_EXTS)


# ── 单元格 ↔ 文本 ────────────────────────────────────────────────────────────

def fmt_value(v) -> str:
    """单元格值 → 给模型看的文本。日期不带 00:00:00、整数型浮点不带 .0。"""
    if v is None:
        return ""
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, _dt.datetime):
        if v.time() == _dt.time(0, 0):
            return v.date().isoformat()
        return v.strftime("%Y-%m-%d %H:%M:%S" if v.second else "%Y-%m-%d %H:%M")
    if isinstance(v, _dt.date):
        return v.isoformat()
    if isinstance(v, _dt.time):
        return v.strftime("%H:%M:%S" if v.second else "%H:%M")
    if isinstance(v, float):
        if math.isfinite(v) and v.is_integer() and abs(v) < 1e15:
            return str(int(v))
        return f"{v:.15g}"
    text = getattr(v, "text", None)          # openpyxl 的 ArrayFormula
    if isinstance(text, str):
        return text if text.startswith("=") else "=" + text
    return str(v)


def _md_cell(text: str) -> str:
    if len(text) > CELL_DISPLAY_CAP:
        text = text[:CELL_DISPLAY_CAP] + f"…（共 {len(text)} 字）"
    return text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "<br>").replace("|", "\\|")


_ILLEGAL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def to_cell_value(v):
    """模型给的值 → 写进单元格的值。

    `<br>` 还原成换行（read_sheet 把换行显示成 `<br>`，模型照抄回来是常态）；
    控制字符去掉（openpyxl 遇到会抛 IllegalCharacterError，整份写不出来）。
    """
    if v is None or isinstance(v, (bool, int, float)):
        return v
    if isinstance(v, (list, dict)):
        v = str(v)
    s = str(v)
    s = re.sub(r"<br\s*/?>", "\n", s, flags=re.IGNORECASE)
    s = _ILLEGAL_RE.sub("", s)
    if len(s) > MAX_CELL_CHARS:
        s = s[:MAX_CELL_CHARS]
    return s


def _looks_like_formula(s) -> bool:
    return isinstance(s, str) and len(s) > 1 and s[0] == "=" and s[1] not in "= "


def _assign(cell, value) -> None:
    """写一格。`=` 开头但不像公式的串按文本写，含换行的打开自动换行。"""
    from copy import copy

    value = to_cell_value(value)
    cell.value = value
    if isinstance(value, str) and value.startswith("=") and not _looks_like_formula(value):
        cell.data_type = "s"
    if isinstance(value, str) and "\n" in value and not cell.alignment.wrap_text:
        a = copy(cell.alignment)
        a.wrap_text = True
        a.vertical = a.vertical or "top"
        cell.alignment = a


# ── 读 ──────────────────────────────────────────────────────────────────────

def _load(raw: bytes, *, data_only: bool, read_only: bool, keep_vba: bool = False):
    from openpyxl import load_workbook
    import warnings

    with warnings.catch_warnings():
        # 「Data Validation extension is not supported and will be removed」之类：
        # 读路径无所谓，写路径由部件清点负责（见 apply_ops）
        warnings.simplefilter("ignore")
        return load_workbook(io.BytesIO(raw), data_only=data_only, read_only=read_only, keep_vba=keep_vba)


def _sheet_hidden(ws) -> bool:
    return getattr(ws, "sheet_state", "visible") in ("hidden", "veryHidden")


def _resolve_sheet(wb, name: str | None, *, required: bool = False):
    names = list(wb.sheetnames)
    if name:
        lower = {n.lower(): n for n in names}
        key = str(name).strip().lower()
        if key not in lower:
            raise ExcelError(f"sheet '{name}' 不存在。该文件包含：{'、'.join(names)}。")
        return wb[lower[key]]
    if required and len(names) > 1:
        raise ExcelError(f"这个文件有 {len(names)} 个 sheet（{'、'.join(names)}），要指明 sheet。")
    for n in names:
        if not _sheet_hidden(wb[n]):
            return wb[n]
    return wb[names[0]]


@dataclass
class _ReadCtx:
    merged_from: dict = field(default_factory=dict)   # (r, c) → (r0, c0)
    merged_ranges: int = 0
    hidden_rows: set = field(default_factory=set)
    hidden_cols: set = field(default_factory=set)
    uncached_formulas: int = 0


def _merged_map(ws) -> tuple[dict, int]:
    out: dict = {}
    n = 0
    for rng in ws.merged_cells.ranges:
        n += 1
        r0, c0 = rng.min_row, rng.min_col
        # 巨大的合并区（整列合并）只按实际会扫到的范围填：上限 20 万格
        if (rng.max_row - rng.min_row + 1) * (rng.max_col - rng.min_col + 1) > 200_000:
            continue
        for r in range(rng.min_row, rng.max_row + 1):
            for c in range(rng.min_col, rng.max_col + 1):
                if (r, c) != (r0, c0):
                    out[(r, c)] = (r0, c0)
    return out, n


def _hidden_dims(ws) -> tuple[set, set]:
    rows, cols = set(), set()
    for idx, dim in getattr(ws, "row_dimensions", {}).items():
        if getattr(dim, "hidden", False):
            rows.add(idx)
    for dim in getattr(ws, "column_dimensions", {}).values():
        if getattr(dim, "hidden", False) and dim.min and dim.max:
            cols.update(range(dim.min, dim.max + 1))
    return rows, cols


def _inspect_package(raw: bytes) -> tuple[bool, bool]:
    """一次检查 zip 包元信息：(是否走全量模式, 是否含公式)。

    - 全量模式不只看压缩包大小，也看解压后 sheet/sharedStrings XML 体积：压缩比高的订单表 3MB 解压后可达上百 MB；
    - 顺手流式扫描 worksheet XML 是否有 <f>/<f > 标签，纯数据表省掉整次 wb_f 加载（耗时与内存减半）。
    """
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile:
        return True, True
    with zf:
        xml_bytes = 0
        sheet_names: list[str] = []
        for info in zf.infolist():
            nm = info.filename
            if nm.startswith("xl/worksheets/") and nm.endswith(".xml"):
                xml_bytes += info.file_size
                sheet_names.append(nm)
            elif nm == "xl/sharedStrings.xml":
                xml_bytes += info.file_size
        full = len(raw) <= FULL_MODE_MAX_BYTES and xml_bytes <= FULL_MODE_MAX_XML_BYTES
        has_formula = False
        for nm in sheet_names:
            try:
                with zf.open(nm) as fp:
                    tail = b""
                    while True:
                        chunk = fp.read(65536)
                        if not chunk:
                            break
                        buf = tail + chunk
                        if b"<f>" in buf or b"<f " in buf:
                            has_formula = True
                            break
                        tail = buf[-3:]
            except Exception:
                has_formula = True
            if has_formula:
                break
        return full, has_formula


def _real_bounds(ws_v, ws_f=None) -> tuple[int, int]:
    """非只读模式的真实最大行/列。

    Excel/WPS 对整列设格式或筛选后，<dimension> 常膨胀到 XFD1048576；直接按 ws.max_row 调 iter_rows
    会强行遍历上百万空行把线程卡死。只按实际有值的单元格与合理合并区定界。
    """
    max_r, max_c = 0, 0
    for ws in (ws_v, ws_f):
        if ws is None:
            continue
        cells = getattr(ws, "_cells", None)
        if isinstance(cells, dict):
            for (r, c), cell in cells.items():
                v = cell.value
                if v is not None and (not isinstance(v, str) or v.strip() != ""):
                    if r > max_r:
                        max_r = r
                    if c > max_c:
                        max_c = c
    if ws_v is not None and hasattr(ws_v, "merged_cells"):
        cells_v = getattr(ws_v, "_cells", {}) or {}
        cells_f = getattr(ws_f, "_cells", {}) or {} if ws_f is not None else {}
        for rng in ws_v.merged_cells.ranges:
            if (rng.max_row - rng.min_row + 1) * (rng.max_col - rng.min_col + 1) > 200_000:
                continue
            av = cells_v.get((rng.min_row, rng.min_col))
            af = cells_f.get((rng.min_row, rng.min_col))
            if (av is not None and av.value is not None) or (af is not None and af.value is not None):
                if rng.max_row > max_r:
                    max_r = rng.max_row
                if rng.max_col > max_c:
                    max_c = rng.max_col
    return max_r, max_c


def _iter_full_rows(
    ws_v, ws_f, ctx: _ReadCtx, min_row: int, fill_merged: bool = True, max_row: int | None = None,
):
    """非只读模式的稀疏行迭代：直接按 _cells 与合并区里实际有数据的行号排序遍历，
    完全绕开 openpyxl 的 dense iter_rows——即使有幽灵 <dimension> 或第 1048576 行误填了一格，
    中间一百万空行也是零迭代。"""
    cells_v = getattr(ws_v, "_cells", {}) or {}
    cells_f = getattr(ws_f, "_cells", {}) or {} if ws_f is not None else {}
    row_cols: dict[int, set[int]] = {}
    for cells in (cells_v, cells_f):
        for (r, c), cell in cells.items():
            if r < min_row or (max_row is not None and r > max_row) or c > MAX_READ_COLS:
                continue
            if cell.value is not None:
                row_cols.setdefault(r, set()).add(c)
    if fill_merged and ctx.merged_from:
        for (r, c) in ctx.merged_from:
            if r < min_row or (max_row is not None and r > max_row) or c > MAX_READ_COLS:
                continue
            row_cols.setdefault(r, set()).add(c)
    for r in sorted(row_cols):
        cols = row_cols[r]
        width = max(cols)
        row = [""] * width
        for ci in sorted(cols):
            cv = cells_v.get((r, ci))
            v = cv.value if cv is not None else None
            if v is None and (r, ci) in ctx.merged_from:
                if not fill_merged:
                    continue
                r0, c0 = ctx.merged_from[(r, ci)]
                av = cells_v.get((r0, c0))
                v = av.value if av is not None else None
                if v is None and ws_f is not None:
                    af = cells_f.get((r0, c0))
                    fv = af.value if af is not None else None
                    v = fv if fmt_value(fv).startswith("=") else None
            elif v is None and ws_f is not None:
                cf = cells_f.get((r, ci))
                fv = cf.value if cf is not None else None
                ft = fmt_value(fv) if fv is not None else ""
                if ft.startswith("=") and len(ft) > 1:
                    v = ft
                    ctx.uncached_formulas += 1
            row[ci - 1] = fmt_value(v)
        yield r, row


def _iter_text_rows(
    ws_v, ws_f, ctx: _ReadCtx, min_row: int, full: bool, fill_merged: bool = True,
    max_row: int | None = None, max_col: int | None = None,
):
    """(行号, [每格文本]) 从 min_row 起到表尾（或 max_row）。公式没缓存值时用公式本身。

    `fill_merged=False` 给表头探测用：横向合并的大标题填满一整行之后，看上去和
    表头一样「满」，探测就会把标题当表头。
    """
    if max_row is not None and min_row > max_row:
        return
    if full:
        yield from _iter_full_rows(ws_v, ws_f, ctx, min_row, fill_merged=fill_merged, max_row=max_row)
        return
    kw: dict = {"min_row": min_row, "values_only": True}
    if max_row is not None:
        kw["max_row"] = max_row
    cap_col = min(max_col, MAX_READ_COLS) if (max_col is not None and max_col > 0) else MAX_READ_COLS
    kw["max_col"] = cap_col
    it_v = ws_v.iter_rows(**kw)
    it_f = ws_f.iter_rows(**kw) if ws_f is not None else None
    r = min_row
    for vals in it_v:
        fvals = next(it_f, None) if it_f is not None else None
        limit = len(vals)
        # 跳过行尾空格式列
        while limit > 0 and vals[limit - 1] is None and (fvals is None or limit > len(fvals) or fvals[limit - 1] is None):
            limit -= 1
        row = []
        for ci in range(1, limit + 1):
            v = vals[ci - 1]
            if v is None and fvals is not None and ci <= len(fvals):
                fv = fvals[ci - 1]
                ft = fmt_value(fv) if fv is not None else ""
                if ft.startswith("=") and len(ft) > 1:
                    v = ft
                    ctx.uncached_formulas += 1
            row.append(fmt_value(v))
        yield r, row
        r += 1


def _nonempty(row: list[str]) -> int:
    return sum(1 for c in row if c.strip())


def _detect_header(rows: list[tuple[int, list[str]]]) -> int | None:
    """前 10 行里第一行「填得够满」的当表头。大标题行只有一格，会被跳过。"""
    counts = [(r, _nonempty(cells)) for r, cells in rows]
    counts = [(r, n) for r, n in counts if n]
    if not counts:
        return None
    if len(counts) == 1:
        return None          # 只有一行有内容：那是数据，不是表头
    peak = max(n for _, n in counts)
    if peak <= 1:
        return counts[0][0]
    # 0.5 而不是更高：表头列数常比最宽的数据行少（数据行尾巴上多一列备注），
    # 门槛高了会把表头跳过、拿第一条数据当表头；标题行通常只有一两格，照样挡得住
    need = max(2, math.ceil(peak * 0.5))
    for r, n in counts:
        if n >= need:
            return r
    return counts[0][0]


def _col_letter(c: int) -> str:
    from openpyxl.utils import get_column_letter
    return get_column_letter(c)


def read_sheet(
    raw: bytes, path: str, *, sheet: str | None = None, start_row: int | None = None,
    max_rows: int = DEFAULT_MAX_ROWS, header_row: int | None = None,
) -> str:
    """把一个 sheet 渲染成带行号与列字母的 Markdown 表格（工具结果全文）。"""
    max_rows = max(1, min(int(max_rows or DEFAULT_MAX_ROWS), MAX_ROWS_CAP))
    if (path or "").lower().endswith(".xls") or raw.startswith(_OLE2_MAGIC):
        raise ExcelError(f"'{path}' 是老版本 .xls 格式（或已加密），暂时读不了；请用 Excel / WPS 另存为 .xlsx 后再读取。")
    full, need_formulas = _inspect_package(raw)
    wb_v = wb_f = None
    try:
        wb_v = _load(raw, data_only=True, read_only=not full)
        if need_formulas:
            wb_f = _load(raw, data_only=False, read_only=not full)
    except Exception as e:
        for wb in (wb_v, wb_f):
            if wb is not None:
                try:
                    wb.close()
                except Exception:
                    pass
        raise ExcelError(f"解析 Excel '{path}' 失败：{e}") from e
    try:
        names = list(wb_v.sheetnames)
        if not names:
            return f"'{path}' 没有任何 sheet。"
        ws_v = _resolve_sheet(wb_v, sheet)
        ws_f = wb_f[ws_v.title] if wb_f is not None else None

        ctx = _ReadCtx()
        real_max_r: int | None = None
        real_max_c: int | None = None
        if full:
            ctx.merged_from, ctx.merged_ranges = _merged_map(ws_v)
            ctx.hidden_rows, ctx.hidden_cols = _hidden_dims(ws_v)
            real_max_r, real_max_c = _real_bounds(ws_v, ws_f)

        listing = []
        for n in names:
            w = wb_v[n]
            tag = "（隐藏）" if _sheet_hidden(w) else ""
            dim = ""
            if full:
                mr, mc = (real_max_r, real_max_c) if n == ws_v.title else _real_bounds(w, wb_f[n] if wb_f is not None else None)
                if mr and mc:
                    dim = f" {mr}行×{mc}列"
            listing.append(f"{n}{tag}{dim}")

        # 表头
        head_rows, probe_rows = [], []
        head_max_r = min(HEADER_SCAN_ROWS, real_max_r) if real_max_r is not None else HEADER_SCAN_ROWS
        for r, cells in _iter_text_rows(ws_v, ws_f, ctx, 1, full, max_row=head_max_r, max_col=real_max_c):
            head_rows.append((r, cells))
            if r >= HEADER_SCAN_ROWS:
                break
        if full and ctx.merged_from:
            for r, cells in _iter_text_rows(ws_v, ws_f, ctx, 1, full, fill_merged=False, max_row=head_max_r, max_col=real_max_c):
                probe_rows.append((r, cells))
                if r >= HEADER_SCAN_ROWS:
                    break
        else:
            probe_rows = head_rows
        if header_row is None:
            hdr = _detect_header(probe_rows)
        elif int(header_row) <= 0:
            hdr = None
        else:
            hdr = int(header_row)
        header_cells: list[str] = []
        if hdr is not None:
            for r, cells in head_rows:
                if r == hdr:
                    header_cells = cells
                    break
            else:
                for r, cells in _iter_text_rows(ws_v, ws_f, ctx, hdr, full, max_row=hdr, max_col=real_max_c):
                    header_cells = cells
                    break
        ctx.uncached_formulas = 0      # 表头扫描里的不算，正文里再数

        first_body = (hdr + 1) if hdr else 1
        begin = max(first_body, int(start_row)) if start_row else first_body

        body: list[tuple[int, list[str]]] = []
        used_chars = 0
        next_row = None          # 有下一页时的 start_row
        empty_streak = 0
        for r, cells in _iter_text_rows(ws_v, ws_f, ctx, begin, full, max_row=real_max_r, max_col=real_max_c):
            if not _nonempty(cells):
                empty_streak += 1
                if not full and empty_streak >= MAX_EMPTY_STREAK:
                    break
                continue
            empty_streak = 0
            if len(body) >= max_rows:
                next_row = r
                break
            line_len = sum(len(c) for c in cells) + 4 * len(cells) + 8
            if body and used_chars + line_len > OUTPUT_CHAR_BUDGET:
                next_row = r
                break
            body.append((r, cells))
            used_chars += line_len

        ncols = 0
        for cells in [header_cells] + [c for _, c in body]:
            for i in range(len(cells) - 1, -1, -1):
                if cells[i].strip():
                    ncols = max(ncols, i + 1)
                    break

        out = [f"📊 `{path}` —— 共 {len(names)} 个 sheet：{'、'.join(listing)}"]
        where = f"当前：**{ws_v.title}**"
        where += f"（表头在第 {hdr} 行）" if hdr else "（未识别出表头，列名用列字母）"
        if body:
            where += f"；本次返回第 {body[0][0]}-{body[-1][0]} 行中有内容的 {len(body)} 行"
        out.append(where)

        if hdr and hdr > 1 and begin == first_body:
            above = [f"第 {r} 行：{' · '.join(c for c in cells if c.strip())}"
                     for r, cells in probe_rows if r < hdr and _nonempty(cells)]
            if above:
                out.append("表头上方：" + "；".join(above))
        out.append("")

        if not body and not header_cells:
            out.append("（sheet 为空）" if begin == first_body else f"（第 {begin} 行之后没有内容）")
        else:
            ncols = max(ncols, 1)
            heads = []
            for c in range(1, ncols + 1):
                name = header_cells[c - 1].strip() if c - 1 < len(header_cells) else ""
                label = f"{name}（{_col_letter(c)}）" if name else _col_letter(c)
                if c in ctx.hidden_cols:
                    label += "（隐藏列）"
                heads.append(_md_cell(label))
            out.append("| 行 | " + " | ".join(heads) + " |")
            out.append("|---" * (ncols + 1) + "|")
            for r, cells in body:
                cells = (cells + [""] * ncols)[:ncols]
                rn = f"{r}（隐藏）" if r in ctx.hidden_rows else str(r)
                out.append(f"| {rn} | " + " | ".join(_md_cell(c) for c in cells) + " |")
            if not body:
                out.append(f"\n（表头之后{'第 ' + str(begin) + ' 行起' if start_row else ''}没有数据行）")

        notes = []
        if next_row is not None:
            end_hint = None
            if real_max_r is not None and real_max_r >= next_row:
                end_hint = real_max_r
            elif not full and isinstance(ws_v.max_row, int) and next_row <= ws_v.max_row < 1_000_000:
                end_hint = ws_v.max_row
            span = f"第 {next_row}-{end_hint} 行" if end_hint else f"第 {next_row} 行起"
            notes.append(
                f"⚠️ 还有未读：{span} → "
                f"read_excel(path='{path}', sheet='{ws_v.title}', start_row={next_row})"
            )
        if ctx.merged_ranges:
            notes.append(f"ℹ️ 有 {ctx.merged_ranges} 处合并单元格：值已填进它覆盖的每一格（改的时候只改左上角那格）。")
        if ctx.uncached_formulas:
            notes.append(
                f"ℹ️ {ctx.uncached_formulas} 个公式格没有保存计算结果（文件不是用 Excel 保存的，或刚被程序改过），"
                "显示的是公式本身；Excel 打开时会重算。"
            )
        if ctx.hidden_rows & {r for r, _ in body}:
            notes.append("ℹ️ 标了（隐藏）的行在 Excel 里是隐藏的，用户平时看不到。")
        if not full:
            notes.append(f"ℹ️ 文件较大（{len(raw) / 1048576:.1f} MB），按流式读取：合并单元格、隐藏行列没有处理。")
        if notes:
            out.append("")
            out.extend(notes)
        return "\n".join(out)
    finally:
        for wb in (wb_v, wb_f):
            if wb is not None:
                try:
                    wb.close()
                except Exception:
                    pass


def flatten_text(raw: bytes, max_rows_per_sheet: int = 2000) -> tuple[str, int]:
    """上传时给向量记忆用的纯文本：每个 sheet 一节，空行跳过。"""
    wb = _load(raw, data_only=True, read_only=True)
    try:
        parts: list[str] = []
        for name in wb.sheetnames:
            ws = wb[name]
            parts.append(f"# Sheet: {name}")
            kept = 0
            for row in ws.iter_rows(values_only=True):
                cells = [fmt_value(c) for c in row]
                if not any(c.strip() for c in cells):
                    continue
                if kept >= max_rows_per_sheet:
                    parts.append("...（行数过多已截断）")
                    break
                parts.append(" | ".join(cells))
                kept += 1
        return "\n".join(parts), len(wb.sheetnames)
    finally:
        wb.close()


# ── 写（整份新建） ──────────────────────────────────────────────────────────

_HEADER_FILL = "F2F2F2"


def sanitize_sheet_name(n) -> str:
    return re.sub(r"[:\\/?*\[\]]", "_", str(n or "Sheet")).strip("'")[:31] or "Sheet"


def _display_width(s: str) -> int:
    return max((sum(2 if ord(ch) > 0x2E7F else 1 for ch in line) for line in s.split("\n")), default=0)


def _style_header_row(ws, row: int, ncols: int) -> None:
    from openpyxl.styles import Alignment, Font, PatternFill

    for c in range(1, ncols + 1):
        cell = ws.cell(row, c)
        cell.font = Font(bold=True)
        cell.fill = PatternFill("solid", fgColor=_HEADER_FILL)
        cell.alignment = Alignment(vertical="center", wrap_text=True)


def _auto_width(ws, ncols: int, sample_rows: int = 500) -> None:
    widths = [0] * (ncols + 1)
    for r, row in enumerate(ws.iter_rows(max_col=ncols, values_only=True), start=1):
        if r > sample_rows:
            break
        for c, v in enumerate(row, start=1):
            if v is not None:
                widths[c] = max(widths[c], _display_width(fmt_value(v)))
    for c in range(1, ncols + 1):
        if widths[c]:
            ws.column_dimensions[_col_letter(c)].width = min(60, max(8, widths[c] + 2))


def _fill_sheet(ws, spec: dict, *, style: bool) -> int:
    """按 {headers, rows, merges, col_widths, freeze, auto_filter} 填一个 sheet，返回单元格数。"""
    headers = spec.get("headers")
    rows = spec.get("rows") or []
    if not isinstance(rows, list):
        raise ExcelError(f"sheet '{ws.title}' 的 rows 必须是二维数组。")
    cells = 0
    r = 1
    ncols = 0
    has_header = isinstance(headers, list) and bool(headers)
    if has_header:
        for c, h in enumerate(headers, start=1):
            _assign(ws.cell(r, c), "" if h is None else h)
        ncols = len(headers)
        cells += len(headers)
        r += 1
    for row in rows:
        if not isinstance(row, list):
            raise ExcelError(f"sheet '{ws.title}' 的每一行必须是数组。")
        for c, v in enumerate(row, start=1):
            if v is not None and v != "":
                _assign(ws.cell(r, c), v)
        ncols = max(ncols, len(row))
        cells += len(row)
        r += 1

    for rng in spec.get("merges") or []:
        try:
            ws.merge_cells(str(rng))
        except Exception as e:
            raise ExcelError(f"sheet '{ws.title}' 的合并区域 '{rng}' 不合法：{e}") from e
    if style and has_header:
        _style_header_row(ws, 1, ncols)
    freeze = spec.get("freeze")
    if freeze is None and style and has_header:
        freeze = "A2"
    if freeze:
        ws.freeze_panes = str(freeze)
    if spec.get("auto_filter") and has_header and ncols:
        ws.auto_filter.ref = f"A1:{_col_letter(ncols)}{max(r - 1, 1)}"
    if style and ncols:
        _auto_width(ws, ncols)
    for col, w in (spec.get("col_widths") or {}).items():
        try:
            ws.column_dimensions[str(col).upper()].width = float(w)
        except (TypeError, ValueError):
            raise ExcelError(f"sheet '{ws.title}' 的列宽 {col}={w!r} 不是数字。")
    return cells


def _unique_name(name: str, used: set[str]) -> str:
    base, i = name, 2
    while name.lower() in {u.lower() for u in used}:
        suffix = f"_{i}"
        name = base[: 31 - len(suffix)] + suffix
        i += 1
    used.add(name)
    return name


def build_workbook(sheets: list, *, style: bool = True) -> tuple[bytes, list[str], int, int]:
    """整份新建。返回 (字节, sheet 名列表, 单元格数, 公式数)。"""
    from openpyxl import Workbook

    if not isinstance(sheets, list) or not sheets:
        raise ExcelError("sheets 参数不能为空，至少给一个 sheet。")
    wb = Workbook()
    wb.remove(wb.active)
    used: set[str] = set()
    cells = 0
    for i, sh in enumerate(sheets, start=1):
        if not isinstance(sh, dict):
            raise ExcelError("sheets 中的每一项必须是对象 {name, rows[, headers]}。")
        name = _unique_name(sanitize_sheet_name(sh.get("name") or f"Sheet{i}"), used)
        ws = wb.create_sheet(title=name)
        cells += _fill_sheet(ws, sh, style=style)
    formulas = _count_formulas(wb)
    if formulas:
        wb.calculation.fullCalcOnLoad = True
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue(), list(wb.sheetnames), cells, formulas


def _count_formulas(wb) -> int:
    n = 0
    for ws in wb.worksheets:
        for row in ws.iter_rows():
            for cell in row:
                if cell.data_type == "f":
                    n += 1
    return n


def styled_original(raw: bytes) -> bool:
    """这份已有文件像不像「人做过格式的原件」——覆盖它会丢掉东西。"""
    try:
        wb = _load(raw, data_only=False, read_only=False)
    except Exception:
        return False
    try:
        for ws in wb.worksheets:
            if ws.merged_cells.ranges or ws.data_validations.dataValidation or ws.conditional_formatting:
                return True
            for row in ws.iter_rows(max_row=50):
                for cell in row:
                    if cell.data_type == "f":
                        return True
        return False
    finally:
        wb.close()


# ── 改原件 ─────────────────────────────────────────────────────────────────

# 包内部件清点：改前改后各数一次，少了的就是 openpyxl 往返丢掉的。
_PART_KINDS: tuple[tuple[str, str], ...] = (
    ("图表", r"^xl/charts/chart\d+\.xml$"),
    ("图片", r"^xl/media/"),
    # Excel 写 xl/comments1.xml，openpyxl 写 xl/comments/comment1.xml——两种都要认，否则误报丢失
    ("批注", r"^xl/comments(?:\d+\.xml|/comment\d+\.xml)$"),
    ("新版批注（会话式）", r"^xl/threadedComments/"),
    ("数据透视表", r"^xl/pivotTables/"),
    ("表格（Ctrl+T 套用的表）", r"^xl/tables/"),
    ("宏（VBA）", r"^xl/vbaProject\.bin$"),
    ("外部链接", r"^xl/externalLinks/"),
    ("切片器", r"^xl/slicers?"),
    ("日程表", r"^xl/timelines?"),
    ("ActiveX 控件", r"^xl/activeX/"),
    ("表单控件", r"^xl/ctrlProps/"),
    ("嵌入对象（OLE）", r"^xl/embeddings/"),
)
_XML_KINDS: tuple[tuple[str, str, str], ...] = (
    ("形状 / 文本框", r"^xl/drawings/drawing\d+\.xml$", r"<xdr:sp[ >]"),
    ("下拉校验（扩展格式，引用别的 sheet 的那种）", r"^xl/worksheets/sheet\d+\.xml$", r"<x14:dataValidation[ >]"),
    ("条件格式（扩展格式：数据条 / 图标集）", r"^xl/worksheets/sheet\d+\.xml$", r"<x14:conditionalFormatting[ >]"),
    ("迷你图", r"^xl/worksheets/sheet\d+\.xml$", r"<x14:sparklineGroup[ >]"),
)


def inventory(raw: bytes) -> dict[str, int]:
    out: dict[str, int] = {}
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile:
        return out
    with zf:
        names = zf.namelist()
        for label, pat in _PART_KINDS:
            n = sum(1 for nm in names if re.search(pat, nm))
            if n:
                out[label] = n
        for label, part_pat, xml_pat in _XML_KINDS:
            n = 0
            for nm in names:
                if re.search(part_pat, nm):
                    try:
                        n += len(re.findall(xml_pat, zf.read(nm).decode("utf-8", "ignore")))
                    except Exception:
                        pass
            if n:
                out[label] = n
    return out


def losses(before: dict[str, int], after: dict[str, int]) -> list[str]:
    return [
        f"{label} {n - after.get(label, 0)} 个" if n - after.get(label, 0) < n else f"{label}（全部 {n} 个）"
        for label, n in before.items() if after.get(label, 0) < n
    ]


def _cell_ref(ref: str) -> tuple[int, int]:
    from openpyxl.utils.cell import coordinate_from_string, column_index_from_string

    try:
        col, row = coordinate_from_string(str(ref).strip().upper())
        return row, column_index_from_string(col)
    except Exception:
        raise ExcelError(f"单元格地址 '{ref}' 不合法（要 B3 这种形式）。")


def _merged_anchor(ws, r: int, c: int):
    for rng in ws.merged_cells.ranges:
        if rng.min_row <= r <= rng.max_row and rng.min_col <= c <= rng.max_col:
            if (r, c) != (rng.min_row, rng.min_col):
                return rng
    return None


def _last_content_row(ws) -> int:
    for r in range(ws.max_row, 0, -1):
        for c in range(1, ws.max_column + 1):
            v = ws.cell(r, c).value
            if v is not None and str(v).strip() != "":
                return r
    return 0


def _header_map(ws_vals, header_row: int | None) -> tuple[int | None, dict[str, int]]:
    rows = []
    for r, row in enumerate(ws_vals.iter_rows(max_row=HEADER_SCAN_ROWS, values_only=True), start=1):
        rows.append((r, [fmt_value(v) for v in row]))
    hdr = int(header_row) if header_row else _detect_header(rows)
    if not hdr:
        return None, {}
    cells = [fmt_value(v) for v in next(ws_vals.iter_rows(min_row=hdr, max_row=hdr, values_only=True), ())]
    return hdr, {c.strip(): i for i, c in enumerate(cells, start=1) if c.strip()}


def _col_of(key, headers: dict[str, int]) -> int | None:
    """列：表头名，或者列字母。"""
    from openpyxl.utils.cell import column_index_from_string

    k = str(key).strip()
    if k in headers:
        return headers[k]
    lower = {h.lower(): i for h, i in headers.items()}
    if k.lower() in lower:
        return lower[k.lower()]
    if re.fullmatch(r"[A-Za-z]{1,3}", k):
        try:
            return column_index_from_string(k.upper())
        except ValueError:
            return None
    return None


def _formula_refs_sheet(wb, title: str) -> list[str]:
    """哪些格的公式引用了这个 sheet（改名 / 删除前要知道：openpyxl 不会跟着改引用）。"""
    pat = re.compile(r"(?:'" + re.escape(title.replace("'", "''")) + r"'|\b" + re.escape(title) + r")!", re.IGNORECASE)
    hits = []
    for ws in wb.worksheets:
        for row in ws.iter_rows():
            for cell in row:
                if cell.data_type == "f" and isinstance(cell.value, str) and pat.search(cell.value):
                    hits.append(f"{ws.title}!{cell.coordinate}")
                    if len(hits) >= 5:
                        return hits
    for dn in wb.defined_names.values():
        if pat.search(str(getattr(dn, "attr_text", "") or "")):
            hits.append(f"名称 {dn.name}")
    return hits


def _has_any_formula(wb) -> bool:
    for ws in wb.worksheets:
        for row in ws.iter_rows():
            for cell in row:
                if cell.data_type == "f":
                    return True
    return False


def _copy_row_style(ws, src_row: int, dst_row: int, ncols: int) -> None:
    from copy import copy

    if src_row < 1:
        return
    for c in range(1, ncols + 1):
        s, d = ws.cell(src_row, c), ws.cell(dst_row, c)
        if s.has_style:
            d.font, d.fill, d.border = copy(s.font), copy(s.fill), copy(s.border)
            d.alignment, d.number_format, d.protection = copy(s.alignment), s.number_format, copy(s.protection)
    if src_row in ws.row_dimensions and ws.row_dimensions[src_row].height:
        ws.row_dimensions[dst_row].height = ws.row_dimensions[src_row].height


def _op_set_cells(wb, wb_vals, op) -> str:
    ws = _resolve_sheet(wb, op.get("sheet"), required=True)
    cells = op.get("cells")
    if not isinstance(cells, dict) or not cells:
        raise ExcelError("set_cells 要给 cells：{\"B3\": 值, …}。")
    done, notes = [], []
    for ref, val in cells.items():
        r, c = _cell_ref(ref)
        rng = _merged_anchor(ws, r, c)
        if rng is not None:
            notes.append(f"{ref} 在合并区域 {rng.coord} 里，已写到左上角 {_col_letter(rng.min_col)}{rng.min_row}")
            r, c = rng.min_row, rng.min_col
        _assign(ws.cell(r, c), val)
        done.append(f"{_col_letter(c)}{r}")
    msg = f"{ws.title}!{'、'.join(done[:12])}{'…' if len(done) > 12 else ''}（{len(done)} 格）"
    return msg + ("；" + "；".join(notes) if notes else "")


def _op_update_rows(wb, wb_vals, op) -> str:
    ws = _resolve_sheet(wb, op.get("sheet"), required=True)
    wsv = wb_vals[ws.title]
    hdr, headers = _header_map(wsv, op.get("header_row"))
    if not hdr:
        raise ExcelError(f"sheet '{ws.title}' 没识别出表头，传 header_row 指明表头在第几行，或改用 set_cells。")
    key_col = _col_of(op.get("key") or "", headers)
    if not key_col:
        raise ExcelError(f"找不到键列 '{op.get('key')}'。表头有：{'、'.join(headers) or '（空）'}。")
    updates = op.get("updates")
    if not isinstance(updates, list) or not updates:
        raise ExcelError("update_rows 要给 updates：[{\"match\": 键值, \"set\": {列名: 值}}]。")
    index: dict[str, list[int]] = {}
    for r, row in enumerate(wsv.iter_rows(min_row=hdr + 1, values_only=True), start=hdr + 1):
        if key_col - 1 < len(row):
            k = fmt_value(row[key_col - 1]).strip()
            if k:
                index.setdefault(k, []).append(r)
    ok, bad = [], []
    for u in updates:
        if not isinstance(u, dict):
            bad.append(f"{u!r}：每项要是 {{match, set}}")
            continue
        m = fmt_value(u.get("match")).strip()
        sets = u.get("set") or {}
        rows = index.get(m, [])
        if not rows:
            bad.append(f"「{m}」：键列里没有这个值")
            continue
        if len(rows) > 1:
            bad.append(f"「{m}」：匹配到多行（第 {'、'.join(map(str, rows[:6]))} 行），没改；用 set_cells 按行号改")
            continue
        unknown = [k for k in sets if not _col_of(k, headers)]
        if unknown or not isinstance(sets, dict) or not sets:
            bad.append(f"「{m}」：列 {'、'.join(map(str, unknown)) or '（set 为空）'} 不存在")
            continue
        for k, v in sets.items():
            _assign(ws.cell(rows[0], _col_of(k, headers)), v)
        ok.append(f"「{m}」→第 {rows[0]} 行")
    if not ok:
        raise ExcelError("一行都没改成：" + "；".join(bad))
    msg = f"{ws.title}：改了 {len(ok)} 行（{'、'.join(ok[:10])}{'…' if len(ok) > 10 else ''}）"
    if bad:
        msg += "。没落地的：" + "；".join(bad)
    return msg


def _op_append_rows(wb, wb_vals, op) -> str:
    ws = _resolve_sheet(wb, op.get("sheet"), required=True)
    rows = op.get("rows")
    if not isinstance(rows, list) or not rows:
        raise ExcelError("append_rows 要给 rows：二维数组，或 [{列名: 值}] 。")
    hdr, headers = _header_map(wb_vals[ws.title], op.get("header_row"))
    last = _last_content_row(ws)
    ncols = max(ws.max_column, 1)
    style_src = last if last and last != hdr else 0
    start = last + 1
    for i, row in enumerate(rows):
        r = start + i
        _copy_row_style(ws, style_src, r, ncols)
        if isinstance(row, dict):
            for k, v in row.items():
                c = _col_of(k, headers)
                if not c:
                    raise ExcelError(f"列 '{k}' 不存在。表头有：{'、'.join(headers) or '（没识别出表头）'}。")
                _assign(ws.cell(r, c), v)
        elif isinstance(row, list):
            for c, v in enumerate(row, start=1):
                if v is not None and v != "":
                    _assign(ws.cell(r, c), v)
        else:
            raise ExcelError("rows 的每一项要是数组或对象。")
    return f"{ws.title}：追加 {len(rows)} 行（第 {start}-{start + len(rows) - 1} 行，格式照抄第 {style_src or '—'} 行）"


def _op_delete_rows(wb, wb_vals, op) -> str:
    ws = _resolve_sheet(wb, op.get("sheet"), required=True)
    rows = sorted({int(r) for r in (op.get("rows") or []) if str(r).strip().isdigit() and int(r) > 0}, reverse=True)
    if not rows:
        raise ExcelError("delete_rows 要给 rows：要删的行号列表（read_excel 结果里的「行」列）。")
    lo = min(rows)
    # openpyxl 删行只挪单元格：公式引用、合并区域、下拉校验、条件格式、表格范围全都不跟着挪。
    # 删完不报错、打开也不报错，只是这些东西静默错位——所以有就不删。
    blockers = []
    if _has_any_formula(wb):
        blockers.append("工作簿里有公式（引用不会跟着上移）")
    if any(rng.max_row >= lo for rng in ws.merged_cells.ranges):
        blockers.append("第 %d 行及以下有合并单元格" % lo)
    if ws.data_validations.dataValidation:
        blockers.append("有下拉校验")
    if ws.conditional_formatting:
        blockers.append("有条件格式")
    if ws.tables:
        blockers.append("有套用表格")
    if blockers:
        raise ExcelError(
            "这个 sheet 不能安全删行：" + "、".join(blockers) + "——删了会静默错位。"
            "可以改成清空这些行（set_cells 写 null），或者请用户在 Excel 里删。"
        )
    for r in rows:
        ws.delete_rows(r, 1)
    return f"{ws.title}：删了第 {'、'.join(map(str, sorted(rows)))} 行（下面的行已上移，行号变了，再改前重新 read_excel）"


def _op_add_sheet(wb, wb_vals, op) -> str:
    name = sanitize_sheet_name(op.get("name") or "")
    if name.lower() in {n.lower() for n in wb.sheetnames}:
        raise ExcelError(f"sheet '{name}' 已经存在。")
    ws = wb.create_sheet(title=name)
    n = _fill_sheet(ws, op, style=op.get("style", True) is not False)
    return f"新建 sheet '{name}'（{n} 个单元格）"


def _op_rename_sheet(wb, wb_vals, op) -> str:
    ws = _resolve_sheet(wb, op.get("sheet"), required=True)
    new = sanitize_sheet_name(op.get("new_name") or "")
    if new.lower() in {n.lower() for n in wb.sheetnames if n != ws.title}:
        raise ExcelError(f"sheet '{new}' 已经存在。")
    refs = _formula_refs_sheet(wb, ws.title)
    if refs:
        raise ExcelError(f"有公式引用了 '{ws.title}'（{'、'.join(refs)}），改名后它们会变成 #REF!，没改。请用户在 Excel 里改名（Excel 会同步引用）。")
    old = ws.title
    ws.title = new
    return f"sheet '{old}' 改名为 '{new}'"


def _op_delete_sheet(wb, wb_vals, op) -> str:
    ws = _resolve_sheet(wb, op.get("sheet"), required=True)
    visible = [w for w in wb.worksheets if not _sheet_hidden(w)]
    if visible == [ws]:
        raise ExcelError("这是唯一一个可见的 sheet，不能删。")
    refs = _formula_refs_sheet(wb, ws.title)
    if refs:
        raise ExcelError(f"有公式引用了 '{ws.title}'（{'、'.join(refs)}），删了它们会变成 #REF!，没删。")
    title = ws.title
    wb.remove(ws)
    return f"删除了 sheet '{title}'"


_OPS = {
    "set_cells": _op_set_cells,
    "update_rows": _op_update_rows,
    "append_rows": _op_append_rows,
    "delete_rows": _op_delete_rows,
    "add_sheet": _op_add_sheet,
    "rename_sheet": _op_rename_sheet,
    "delete_sheet": _op_delete_sheet,
}


def apply_ops(raw: bytes, ops, *, keep_vba: bool = False, accept_loss: bool = False) -> tuple[bytes | None, dict]:
    """在原件上逐条执行 ops（best-effort：成功的落地，失败的报回来）。

    返回 (新字节或 None, 报告)。None = 一条都没改成，或改完会丢东西而 accept_loss 为假。
    """
    if not isinstance(ops, list) or not ops:
        raise ExcelError("ops 不能为空。")
    if len(ops) > MAX_OPS:
        raise ExcelError(f"一次最多 {MAX_OPS} 条 ops，这次 {len(ops)} 条；分几次调用。")
    try:
        wb = _load(raw, data_only=False, read_only=False, keep_vba=keep_vba)
        wb_vals = _load(raw, data_only=True, read_only=False)
    except Exception as e:
        raise ExcelError(f"解析 Excel 失败：{e}") from e

    report: dict = {"done": [], "failed": [], "lost": [], "formulas": False}
    try:
        for i, op in enumerate(ops, start=1):
            kind = (op or {}).get("op") if isinstance(op, dict) else None
            fn = _OPS.get(kind or "")
            if fn is None:
                report["failed"].append(f"第 {i} 条：不认识的 op '{kind}'（可用：{'、'.join(_OPS)}）")
                continue
            try:
                report["done"].append(f"第 {i} 条 {kind}：{fn(wb, wb_vals, op)}")
            except ExcelError as e:
                report["failed"].append(f"第 {i} 条 {kind}：{e}")
            except Exception as e:      # openpyxl 的各种 ValueError
                report["failed"].append(f"第 {i} 条 {kind}：{type(e).__name__}: {e}")
        if not report["done"]:
            return None, report
        report["formulas"] = _has_any_formula(wb)
        if report["formulas"]:
            # openpyxl 不算公式、保存时也不写结果：让 Excel 打开时全部重算
            wb.calculation.fullCalcOnLoad = True
        buf = io.BytesIO()
        wb.save(buf)
        data = buf.getvalue()
    finally:
        for w in (wb, wb_vals):
            try:
                w.close()
            except Exception:
                pass

    lost = losses(inventory(raw), inventory(data))
    report["lost"] = lost
    if lost and not accept_loss:
        report["blocked_by_loss"] = True
        return None, report
    return data, report


def format_edit_report(path: str, report: dict, *, written: bool) -> str:
    lines = []
    if report.get("blocked_by_loss"):
        lines.append(
            f"⚠️ 没有写入 '{path}'：这份文件里有平台改不动的内容，按这次的改法保存会丢掉——"
            + "、".join(report["lost"]) + "。\n"
            "这些改动本身是能做的，但代价要用户点头：用 ask_user 说清会丢什么，用户同意后带 accept_loss=true 重试"
            "（改前会自动存快照，可 rollback_file 找回）；或者请用户在 Excel 里自己改。"
        )
    elif written:
        lines.append(f"已改 '{path}'（改前的版本已存快照，可 rollback_file 找回）：")
    else:
        lines.append(f"'{path}' 一处都没改成：")
    for d in report.get("done", []):
        lines.append(f"  ✓ {d}")
    if report.get("failed"):
        lines.append("没落地的：")
        lines.extend(f"  ✗ {f}" for f in report["failed"])
    if written and report.get("lost"):
        lines.append("⚠️ 按用户同意，以下内容已丢失：" + "、".join(report["lost"]))
    if written and report.get("formulas"):
        lines.append("ℹ️ 工作簿里有公式：计算结果要等 Excel 打开时重算，在那之前 read_excel 显示的是公式本身。")
    return "\n".join(lines)
