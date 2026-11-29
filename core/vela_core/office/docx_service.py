"""Convert Markdown to DOCX using python-docx.

Mermaid code blocks are replaced with pre-rendered PNG images (base64-encoded)
passed in from the frontend.
"""

import io
import re
import sys
import base64
import colorsys
import copy
from typing import Callable, Optional

from docx import Document
from docx.oxml.ns import qn
from docx.shared import Pt, Inches, RGBColor
from docx.enum.text import WD_ALIGN_PARAGRAPH

ImageLoader = Callable[[str], Optional[bytes]]

_IMAGE_LINE_RE = re.compile(r'^\s*!\[([^\]]*)\]\(([^)\s]+)(?:\s+"[^"]*")?\)\s*$')
_DATA_URL_RE = re.compile(r'^data:image/[\w+.-]+;base64,(.+)$', re.DOTALL)


def _load_image_bytes(src: str, image_loader: Optional[ImageLoader]) -> Optional[bytes]:
    """Resolve a markdown image src to raw bytes.

    Supports data: URLs inline; relative workspace paths via *image_loader*.
    Returns None for http(s):// (python-docx can't fetch remote urls reliably).
    """
    m = _DATA_URL_RE.match(src)
    if m:
        try:
            return base64.b64decode(m.group(1))
        except Exception:
            return None
    if src.startswith(("http://", "https://")):
        return None
    if image_loader is None:
        return None
    rel = src.lstrip("./").lstrip("/")
    try:
        return image_loader(rel)
    except Exception:
        return None


_HSL_COLOR_RE = re.compile(
    r'hsla?\(\s*([\d.]+)\s*,\s*([\d.]+)%\s*,\s*([\d.]+)%\s*(?:,\s*([\d.]+)\s*)?\)'
)


def _hsl_to_rgb_in_svg(svg_str: str) -> str:
    """Rewrite every ``hsl()`` / ``hsla()`` color to ``#rrggbb`` / ``rgba()``.

    cairosvg (≤ 2.9.x) does not parse ``hsl()`` colors in presentation
    attributes (e.g. ``fill="hsl(240,100%,100%)"``) and falls back to solid
    **black** — which is exactly how mermaid 11's ER-diagram attribute-row
    backgrounds turned into black blobs after export. mermaid emits hsl() for
    those fills while headers use hex, so only the table bodies went black.
    Converting to hex/rgba up front makes cairosvg render them correctly.
    """

    def _sub(m: re.Match) -> str:
        h = float(m.group(1)) / 360.0
        s = float(m.group(2)) / 100.0
        l = float(m.group(3)) / 100.0
        r, g, b = colorsys.hls_to_rgb(h, l, s)
        a = m.group(4)
        if a is not None:
            return f"rgba({int(round(r*255))},{int(round(g*255))},{int(round(b*255))},{a})"
        return f"#{int(round(r*255)):02x}{int(round(g*255)):02x}{int(round(b*255)):02x}"

    return _HSL_COLOR_RE.sub(_sub, svg_str)


def _svg_foreignobject_to_text(svg_str: str) -> str:
    """Replace <foreignObject> HTML labels with native SVG <text> elements
    so that cairosvg (which ignores foreignObject) can render the text."""

    def _replace(m: re.Match) -> str:
        block = m.group(0)
        # Only parse attributes from the opening tag to avoid false matches inside child HTML
        open_tag_m = re.match(r'<foreignObject([^>]*>)', block)
        attrs = open_tag_m.group(1) if open_tag_m else ""
        wm = re.search(r'\bwidth="([\d.]+)"', attrs)
        hm = re.search(r'\bheight="([\d.]+)"', attrs)
        xm = re.search(r'\bx="([-\d.]+)"', attrs)
        ym = re.search(r'\by="([-\d.]+)"', attrs)
        w   = float(wm.group(1)) if wm else 100.0
        h   = float(hm.group(1)) if hm else 20.0
        fo_x = float(xm.group(1)) if xm else 0.0
        fo_y = float(ym.group(1)) if ym else 0.0

        # Strip all HTML tags to get plain text
        text = re.sub(r'<[^>]+>', '', block)
        text = re.sub(r'\s+', ' ', text).strip()
        if not text:
            return ''
        # Escape XML special characters
        text = text.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
        # Position accounts for foreignObject's own x/y offset:
        #   center horizontally within the box, ~65% down vertically (font baseline)
        x = fo_x + w / 2
        y = fo_y + h * 0.65
        return (
            f'<text x="{x}" y="{y}" text-anchor="middle" '
            f'dominant-baseline="auto">{text}</text>'
        )

    return re.sub(r'<foreignObject[\s\S]*?</foreignObject>', _replace, svg_str)


# ---------------------------------------------------------------------------
# Inline markdown formatter
# ---------------------------------------------------------------------------

_INLINE_RE = re.compile(
    r'\*\*\*(.+?)\*\*\*'          # ***bold-italic***
    r'|\*\*(.+?)\*\*'             # **bold**
    r'|(?<!\w)__(.+?)__(?!\w)'    # __bold__ (not intra-word: keeps snake_case)
    r'|\*(.+?)\*'                 # *italic*
    r'|(?<!\w)_(.+?)_(?!\w)'      # _italic_ (not intra-word: keeps snake_case)
    r'|`(.+?)`'                   # `code`
    r'|\[([^\]]+)\]\([^)]+\)'     # [link text](url)  — keep text, drop URL
)


def _add_inline(paragraph, text: str):
    """Parse inline markdown and add formatted runs to *paragraph*."""
    last = 0
    for m in _INLINE_RE.finditer(text):
        if m.start() > last:
            paragraph.add_run(text[last:m.start()])
        g = m.groups()
        if g[0]:  # ***bold-italic***
            run = paragraph.add_run(g[0])
            run.bold = run.italic = True
        elif g[1]:  # **bold**
            paragraph.add_run(g[1]).bold = True
        elif g[2]:  # __bold__
            paragraph.add_run(g[2]).bold = True
        elif g[3]:  # *italic*
            paragraph.add_run(g[3]).italic = True
        elif g[4]:  # _italic_
            paragraph.add_run(g[4]).italic = True
        elif g[5]:  # `code`
            run = paragraph.add_run(g[5])
            run.font.name = "Courier New"
            run.font.size = Pt(10)
        elif g[6]:  # [link](url)
            paragraph.add_run(g[6])
        last = m.end()
    if last < len(text):
        paragraph.add_run(text[last:])


def _plain(text: str) -> str:
    """Strip inline markdown to plain text (for headings / table cells)."""
    text = _INLINE_RE.sub(lambda m: next(g for g in m.groups() if g is not None), text)
    return text.strip()


# ---------------------------------------------------------------------------
# Table parser
# ---------------------------------------------------------------------------

_BR_RE = re.compile(r'<br\s*/?>', re.IGNORECASE)


def _set_cell(cell, raw_text: str, bold: bool = False):
    """Write *raw_text* into a Word table cell, splitting on <br> into
    multiple paragraphs so the cell renders as multi-line instead of leaking
    literal `<br>` text."""
    parts = _BR_RE.split(raw_text)
    cell.text = ""
    for idx, part in enumerate(parts):
        p = cell.paragraphs[0] if idx == 0 else cell.add_paragraph()
        run = p.add_run(_plain(part))
        if bold:
            run.bold = True


def _add_table(doc: Document, table_lines: list, grid: bool = True):
    if len(table_lines) < 2:
        return
    header_cells = [c.strip() for c in table_lines[0].strip().strip("|").split("|")]
    data_rows = []
    for line in table_lines[2:]:
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if cells:
            data_rows.append(cells)

    cols = len(header_cells)
    table = doc.add_table(rows=1 + len(data_rows), cols=cols)
    if grid:
        table.style = "Table Grid"

    for i, cell_text in enumerate(header_cells[:cols]):
        _set_cell(table.rows[0].cells[i], cell_text, bold=True)

    for r, row_cells in enumerate(data_rows):
        for c, cell_text in enumerate(row_cells[:cols]):
            if c < cols:
                _set_cell(table.rows[r + 1].cells[c], cell_text)



# ---------------------------------------------------------------------------
# 套用上传的 Word 原件当模板（见 docx_template_service）
# ---------------------------------------------------------------------------
# 用原件打开、清空正文、保留最后那个 sectPr（页眉页脚、纸张、页边距都挂在它上面），
# 再往里写。样式按名字取原件里的——原件的「标题 1」长什么样，导出的标题就长什么样。

_default_styles_doc = None

# 标题样式自带自动编号时，md 标题里手写的「1.」「2.1」「一、」要剥掉，否则导出成
# 「1 1. 项目背景」。只认标题开头的编号，标题中间的数字不动。
_HEADING_NUM_PREFIX_RE = re.compile(
    r"^(?:\d+(?:\.\d+)*[.、．]?|[一二三四五六七八九十]+[、.．]|第[一二三四五六七八九十百\d]+[章节部分篇])\s*"
)


def _clear_body(doc) -> None:
    body = doc.element.body
    for child in list(body):
        if child.tag != qn("w:sectPr"):
            body.remove(child)
    # 批注的锚点随正文一起没了，批注部件留着会让 Word 列出一串无主批注
    for rid, rel in list(doc.part.rels.items()):
        if "comments" in (rel.reltype or "").lower():
            doc.part.drop_rel(rid)


def _has_style(doc, name: str) -> bool:
    try:
        doc.styles[name]
        return True
    except KeyError:
        return False


def _ensure_style(doc, name: str) -> str:
    """原件有这个样式 → "own"；没有就从 python-docx 默认模板抄一份 → "copied"；抄不了 → ""。

    Word 只把**用过的**样式写进 styles.xml，所以一份只用到「标题 1」的原件里根本没有
    「标题 3」，python-docx 按名字取会 KeyError。列表样式不抄：它们挂着默认模板的
    编号定义（numId），抄进来会指向原件里同号的另一套编号。
    """
    global _default_styles_doc
    if _has_style(doc, name):
        return "own"
    if name.startswith("List"):
        return ""
    if _default_styles_doc is None:
        _default_styles_doc = Document()
    try:
        src = _default_styles_doc.styles[name]
    except KeyError:
        return ""
    doc.styles.element.append(copy.deepcopy(src.element))
    return "copied"


def _style_numbered(doc, name: str) -> bool:
    try:
        s = doc.styles[name]
    except KeyError:
        return False
    seen = 0
    while s is not None and seen < 10:
        pPr = s.element.pPr
        if pPr is not None and pPr.numPr is not None:
            return True
        s = s.base_style
        seen += 1
    return False

# ---------------------------------------------------------------------------
# Main converter
# ---------------------------------------------------------------------------

def convert_md_to_docx(
    md_text: str,
    mermaid_images: dict,
    image_loader: Optional[ImageLoader] = None,
    template: Optional[bytes] = None,
) -> bytes:
    """Convert *md_text* to DOCX bytes.

    *mermaid_images* maps ``"0"``, ``"1"`` … (mermaid block index) to
    base64-encoded PNG strings provided by the frontend renderer.

    *image_loader* resolves ``![](relative/path.png)`` references — given a
    workspace-relative path, returns the file's bytes or None.

    *template*：上传的 Word 原件。给了就套用它的样式、页眉页脚和页面设置
    （正文清空后重写）；打不开就退回默认样式，不让导出失败。
    """
    doc = None
    if template:
        try:
            doc = Document(io.BytesIO(template))
            _clear_body(doc)
        except Exception:
            doc = None
    use_template = doc is not None
    if not use_template:
        doc = Document()
        # Default body font
        normal = doc.styles["Normal"]
        normal.font.name = "Arial"
        normal.font.size = Pt(11)
    # 原件里有这几个样式就用，没有的列表退回「• / 1.」纯文本前缀
    list_styles = {
        "ul": not use_template or _has_style(doc, "List Bullet"),
        "ol": not use_template or _has_style(doc, "List Number"),
    }
    table_grid = not use_template or bool(_ensure_style(doc, "Table Grid"))

    lines = md_text.splitlines()
    i = 0
    mermaid_idx = 0
    table_buf: list = []
    list_buf: list = []
    list_type: str | None = None  # 'ul' | 'ol'

    def flush_list():
        nonlocal list_buf, list_type
        if not list_buf:
            return
        for n, item_text in enumerate(list_buf, 1):
            style = "List Bullet" if list_type == "ul" else "List Number"
            if list_styles.get(list_type):
                try:
                    p = doc.add_paragraph(style=style)
                except Exception:
                    p = doc.add_paragraph()
            else:
                p = doc.add_paragraph()
                p.add_run("• " if list_type == "ul" else f"{n}. ")
            _add_inline(p, item_text)
        list_buf = []
        list_type = None

    def flush_table():
        nonlocal table_buf
        if table_buf:
            _add_table(doc, table_buf, grid=table_grid)
        table_buf = []

    while i < len(lines):
        line = lines[i]

        # ── Fenced code / mermaid block ─────────────────────────────────────
        if line.strip().startswith("```"):
            flush_list()
            flush_table()
            lang = line.strip()[3:].strip().lower()
            code_lines = []
            i += 1
            while i < len(lines) and not lines[i].strip().startswith("```"):
                code_lines.append(lines[i])
                i += 1
            i += 1  # closing ```

            if lang == "mermaid":
                img_b64 = mermaid_images.get(str(mermaid_idx))
                mermaid_idx += 1
                if img_b64:
                    try:
                        import cairosvg
                        svg_str = base64.b64decode(img_b64).decode("utf-8")
                        # Inject a <style> block to force CJK font on all text elements.
                        # Doing this at the SVG level is more reliable than regex-replacing
                        # individual font-family declarations.
                        #
                        # `!important` is load-bearing ⚠️: mermaid ships its own <style>
                        # with id+class selectors (`#d_pie .pieTitleText{font-family:"trebuchet ms"…}`)
                        # which outrank a bare element selector, so without it the override
                        # silently loses and CJK text renders as tofu boxes (□□□□) — the glyph
                        # isn't in Trebuchet/DejaVu and cairosvg does no glyph fallback.
                        # flowcharts never exposed this because their labels are foreignObject
                        # HTML that _svg_foreignobject_to_text rewrites into fresh <text> nodes;
                        # pie / legend / xychart text is authored as <text> and hits the rule.
                        cjk_stack = (
                            '"PingFang SC","Heiti SC","STHeiti",Arial,sans-serif'
                            if sys.platform == "darwin"
                            else '"Noto Sans CJK SC","WenQuanYi Micro Hei","Droid Sans Fallback",Arial,sans-serif'
                        )
                        font_override = (
                            f'<style>text,tspan,foreignObject'
                            f'{{font-family:{cjk_stack} !important;}}</style>'
                        )
                        svg_str = svg_str.replace("<svg", "<svg", 1)
                        # Insert after the opening <svg ...> tag
                        svg_str = re.sub(
                            r'(<svg[^>]*>)',
                            rf'\1{font_override}',
                            svg_str,
                            count=1,
                        )
                        # Convert <foreignObject> HTML labels to native SVG <text>
                        svg_str = _svg_foreignobject_to_text(svg_str)
                        # cairosvg can't parse hsl() colors (renders them black) —
                        # mermaid 11 uses hsl() for ER attribute-row fills.
                        svg_str = _hsl_to_rgb_in_svg(svg_str)
                        png_bytes = cairosvg.svg2png(bytestring=svg_str.encode("utf-8"), scale=2)
                        p = doc.add_paragraph()
                        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
                        p.add_run().add_picture(io.BytesIO(png_bytes), width=Inches(5.5))
                    except Exception:
                        doc.add_paragraph("[图表]")
                else:
                    doc.add_paragraph("[图表]")
            else:
                code_text = "\n".join(code_lines)
                if code_text.strip():
                    p = doc.add_paragraph()
                    run = p.add_run(code_text)
                    run.font.name = "Courier New"
                    run.font.size = Pt(9)
            continue

        # ── Standalone image line: ![alt](path) ──────────────────────────────
        img_m = _IMAGE_LINE_RE.match(line)
        if img_m:
            flush_list()
            flush_table()
            alt, src = img_m.group(1), img_m.group(2)
            data = _load_image_bytes(src, image_loader)
            if data:
                try:
                    p = doc.add_paragraph()
                    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
                    p.add_run().add_picture(io.BytesIO(data), width=Inches(5.5))
                except Exception:
                    doc.add_paragraph(f"[图片：{alt or src}]")
            else:
                doc.add_paragraph(f"[图片：{alt or src}]")
            i += 1
            continue

        # ── Heading ──────────────────────────────────────────────────────────
        m = re.match(r"^(#{1,6})\s+(.*)", line)
        if m:
            flush_list()
            flush_table()
            level = min(len(m.group(1)), 9)
            text = _plain(m.group(2))
            if use_template:
                origin = _ensure_style(doc, f"Heading {level}")
                if not origin:
                    p = doc.add_paragraph()
                    p.add_run(text).bold = True
                    i += 1
                    continue
                if origin == "own" and _style_numbered(doc, f"Heading {level}"):
                    text = _HEADING_NUM_PREFIX_RE.sub("", text, count=1) or text
                heading = doc.add_heading(text, level=level)
                recolor = origin == "copied"   # 原件自己的标题样式（含颜色）原样保留
            else:
                heading = doc.add_heading(text, level=level)
                recolor = True
            if recolor:
                for run in heading.runs:
                    run.font.color.rgb = RGBColor(0x00, 0x00, 0x00)
            i += 1
            continue

        # ── Table row ────────────────────────────────────────────────────────
        # GFM strictly requires `|` on both ends, but LLMs (and humans) often
        # drop the trailing `|`. Be lenient: starts with `|` + has at least one
        # more `|` = treat as a table row. _add_table's split logic already
        # tolerates the missing trailing pipe.
        stripped = line.strip()
        if stripped.startswith("|") and stripped.count("|") >= 2:
            flush_list()
            table_buf.append(line)
            i += 1
            continue
        if table_buf:
            # A blank line normally ends a table. But some Markdown generators
            # (and this project's own docs) emit a blank line between *every*
            # table row; naively flushing here leaves each row buffered alone,
            # and _add_table drops any buffer with < 2 lines — so the whole
            # table silently vanishes. If this is a blank line and the next
            # non-blank line is still a table row, skip it as intra-table
            # padding instead of flushing.
            if not stripped:
                j = i + 1
                while j < len(lines) and not lines[j].strip():
                    j += 1
                if j < len(lines):
                    nxt = lines[j].strip()
                    if nxt.startswith("|") and nxt.count("|") >= 2:
                        i += 1
                        continue
            flush_table()

        # ── Unordered list ───────────────────────────────────────────────────
        m = re.match(r"^\s*[-*+]\s+(.*)", line)
        if m:
            flush_table()
            if list_type and list_type != "ul":
                flush_list()
            list_type = "ul"
            list_buf.append(m.group(1))
            i += 1
            continue

        # ── Ordered list ─────────────────────────────────────────────────────
        m = re.match(r"^\s*\d+\.\s+(.*)", line)
        if m:
            flush_table()
            if list_type and list_type != "ol":
                flush_list()
            list_type = "ol"
            list_buf.append(m.group(1))
            i += 1
            continue

        # ── Blockquote ───────────────────────────────────────────────────────
        m = re.match(r"^>\s*(.*)", line)
        if m:
            flush_list()
            flush_table()
            p = doc.add_paragraph()
            p.paragraph_format.left_indent = Inches(0.4)
            run = p.add_run(m.group(1))
            run.italic = True
            run.font.color.rgb = RGBColor(0x6B, 0x72, 0x80)
            i += 1
            continue

        # ── Horizontal rule ──────────────────────────────────────────────────
        if re.match(r"^[-*_]{3,}\s*$", line):
            flush_list()
            flush_table()
            i += 1
            continue

        # ── Blank line ───────────────────────────────────────────────────────
        if not line.strip():
            flush_list()
            flush_table()
            i += 1
            continue

        # ── Regular paragraph ────────────────────────────────────────────────
        flush_list()
        flush_table()
        p = doc.add_paragraph()
        _add_inline(p, line.strip())
        i += 1

    flush_list()
    flush_table()

    buf = io.BytesIO()
    doc.save(buf)
    buf.seek(0)
    return buf.read()
