"""读别人发来的 .pptx / .potx：每页的标题、文字、表格、图表数据、备注 → Markdown。

两个入口共用这一份实现：

- **上传**（`routers/upload.py`）：原件照存（它可能要被当成导出母版用），另存一份
  同名 `.md` 进记忆索引和文件树预览，内嵌图片落 `assets/`——与 docx 同一个形状。
- **`read_file`** 读工作区里的 pptx：不落图片，只报张数。以前这条路把 zip 字节按
  文本解码，模型拿到一屏乱码。

⚠️ **按页、按视觉顺序排**：幻灯片没有「文档顺序」这回事，shape 的 XML 顺序是
插入顺序（后加的标题排在正文后面很常见），所以每页按 (top, left) 排；组合形状
递归展开后同样排序。

⚠️ **图表读数据不读图**：`shape.has_chart` 的数据就在 pptx 里（类目 × 系列），转成
Markdown 表格。汇报稿里真正要被引用的数字多半在图表里，截图给视觉模型只会读个大概。
"""
from __future__ import annotations

import io
import logging
import zipfile
from typing import Callable

logger = logging.getLogger(__name__)

_MAX_SLIDES = 200

# .potx / .potm 的主部件类型不是 presentation，python-pptx 按内容类型拒收。
# 两者部件结构完全相同，只差 [Content_Types].xml 里这一个字符串。
_TEMPLATE_CT = (
    b"application/vnd.openxmlformats-officedocument.presentationml.template.main+xml",
    b"application/vnd.ms-powerpoint.template.macroEnabled.main+xml",
    b"application/vnd.ms-powerpoint.presentation.macroEnabled.main+xml",
)
_PRESENTATION_CT = b"application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"


def main_content_type(raw: bytes) -> bytes | None:
    """[Content_Types].xml 里主部件的内容类型（区分 pptx / pptm / potx）。"""
    try:
        ct = zipfile.ZipFile(io.BytesIO(raw)).read("[Content_Types].xml")
    except Exception:
        return None
    for t in (_PRESENTATION_CT, *_TEMPLATE_CT):
        if t in ct:
            return t
    return None


def has_macros(raw: bytes) -> bool:
    try:
        return any(n.lower().endswith("vbaproject.bin") for n in zipfile.ZipFile(io.BytesIO(raw)).namelist())
    except Exception:
        return False


def restore_content_type(original: bytes, saved: bytes) -> bytes:
    """``open_presentation`` 为了让 python-pptx 收下 .pptm / .potx，在内存里把主部件类型改成了
    presentation；保存出来的字节也就带着 presentation 类型。存回 .pptm 前要改回去——扩展名是
    .pptm、内容类型却是 .pptx，PowerPoint 会拒绝打开（「文件格式或扩展名无效」）。
    vbaProject.bin 本身 python-pptx 按未知部件原样带着，不用管。"""
    want = main_content_type(original)
    if want in (None, _PRESENTATION_CT):
        return saved
    zin = zipfile.ZipFile(io.BytesIO(saved))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zout:
        for info in zin.infolist():
            data = zin.read(info.filename)
            if info.filename == "[Content_Types].xml":
                data = data.replace(_PRESENTATION_CT, want)
            zout.writestr(info, data)
    return out.getvalue()


def open_presentation(raw: bytes):
    """python-pptx 打开 .pptx / .potx / .pptm（后两者先把主部件类型改成 presentation）。"""
    from pptx import Presentation

    try:
        return Presentation(io.BytesIO(raw))
    except Exception as first:
        try:
            zin = zipfile.ZipFile(io.BytesIO(raw))
        except zipfile.BadZipFile:
            raise first
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zout:
            for info in zin.infolist():
                data = zin.read(info.filename)
                if info.filename == "[Content_Types].xml":
                    for ct in _TEMPLATE_CT:
                        data = data.replace(ct, _PRESENTATION_CT)
                zout.writestr(info, data)
        out.seek(0)
        return Presentation(out)


def _cell(text: str) -> str:
    return (text or "").strip().replace("|", "\\|").replace("\n", " ") or " "


def _table_md(rows: list[list[str]]) -> str:
    if not rows:
        return ""
    width = max(len(r) for r in rows)
    rows = [r + [""] * (width - len(r)) for r in rows]
    out = ["| " + " | ".join(_cell(c) for c in rows[0]) + " |", "| " + " | ".join(["---"] * width) + " |"]
    out += ["| " + " | ".join(_cell(c) for c in r) + " |" for r in rows[1:]]
    return "\n".join(out)


def _chart_md(chart) -> str:
    raw = str(getattr(chart, "chart_type", "") or "").upper()
    if raw.startswith(("XY_SCATTER", "BUBBLE")):
        # 散点 / 气泡图没有类目：逐个系列列出 (x, y[, 大小]) 点
        from .pptx_preview_service import scatter_points

        try:
            bubble = raw.startswith("BUBBLE")
            rows = [["系列", "x", "y"] + (["大小"] if bubble else [])]
            for i, se in enumerate(chart.plots[0].series):
                rows += [[se.name or f"系列{i + 1}"] + [_num(v) for v in pt] for pt in scatter_points(se)]
        except Exception:
            return "（图表：数据读不出来）"
        return f"图表（{'气泡图' if bubble else '散点图'}）\n\n" + _table_md(rows)
    try:
        plot = chart.plots[0]
        cats = [str(c) for c in plot.categories]
        series = [(s.name or f"系列{i + 1}", list(s.values)) for i, s in enumerate(plot.series)]
    except Exception:
        return "（图表：数据读不出来）"
    raw_kind = str(getattr(chart, "chart_type", "") or "").split(" ")[0].split(".")[-1].upper()
    kind = next((zh for key, zh in _CHART_KINDS if key in raw_kind), raw_kind.lower())
    title = ""
    try:
        if chart.has_title and chart.chart_title.has_text_frame:
            title = chart.chart_title.text_frame.text.strip()
    except Exception:
        pass
    head = f"图表（{kind or '未知类型'}）" + (f"：{title}" if title else "")
    if not cats and not series:
        return head
    rows = [["类目"] + [n for n, _ in series]]
    for i, c in enumerate(cats):
        rows.append([c] + [_num(v[i]) if i < len(v) else "" for _, v in series])
    return head + "\n\n" + _table_md(rows)


# 按前缀归类：COLUMN_CLUSTERED / COLUMN_STACKED_100 → 柱状图……顺序有讲究（DOUGHNUT 先于 PIE 无关，BAR_OF_PIE 归饼图）
_CHART_KINDS = (
    ("COLUMN", "柱状图"), ("BAR_OF_PIE", "饼图"), ("PIE", "饼图"), ("DOUGHNUT", "环形图"), ("BAR", "条形图"),
    ("LINE", "折线图"), ("AREA", "面积图"), ("XY_SCATTER", "散点图"), ("BUBBLE", "气泡图"), ("RADAR", "雷达图"),
)


def _where(sh, prs) -> str:
    """图片在页面上的大致位置和大小——模型看不见图，只能靠「右上角那张小图」来认。"""
    W, H = int(prs.slide_width or 1), int(prs.slide_height or 1)
    l, t, w, h = int(sh.left or 0), int(sh.top or 0), int(sh.width or 0), int(sh.height or 0)
    cx, cy = (l + w / 2) / W, (t + h / 2) / H
    col = "左" if cx < 0.36 else ("右" if cx > 0.64 else "中")
    row = "上" if cy < 0.36 else ("下" if cy > 0.64 else "中")
    pos = {"中中": "正中", "左中": "左侧", "右中": "右侧", "中上": "上方", "中下": "下方"}.get(col + row, col + row)
    if w > W * 0.9 and h > H * 0.9:
        pos = "铺满整页"
    name = (getattr(sh, "name", "") or "").strip()
    try:
        px = sh.image.size
        size = f"原图 {px[0]}×{px[1]}"
    except Exception:
        size = ""
    parts = [pos, f"宽 {w / W:.0%} 高 {h / H:.0%}", size, f"名称「{name}」" if name else ""]
    return " · ".join(x for x in parts if x)


def _num(v) -> str:
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v)


def _is_title(shape) -> bool:
    try:
        if not shape.is_placeholder:
            return False
        from pptx.enum.shapes import PP_PLACEHOLDER

        return shape.placeholder_format.type in (
            PP_PLACEHOLDER.TITLE, PP_PLACEHOLDER.CENTER_TITLE, PP_PLACEHOLDER.VERTICAL_TITLE,
        )
    except Exception:
        return False


def _is_body_placeholder(shape) -> bool:
    try:
        from pptx.enum.shapes import PP_PLACEHOLDER

        return bool(shape.is_placeholder) and shape.placeholder_format.type in (
            PP_PLACEHOLDER.BODY, PP_PLACEHOLDER.OBJECT, PP_PLACEHOLDER.SUBTITLE,
        )
    except Exception:
        return False


def _flatten(shapes) -> list:
    """组合形状展开；按视觉顺序（上→下、左→右）排。"""
    from pptx.enum.shapes import MSO_SHAPE_TYPE

    out = []
    for sh in shapes:
        try:
            if sh.shape_type == MSO_SHAPE_TYPE.GROUP:
                out.extend(_flatten(sh.shapes))
                continue
        except Exception:
            pass
        out.append(sh)

    def key(sh):
        # 行容差 8pt：同一行的两个文本框 top 差几个像素，不该排成上下
        top = (sh.top or 0) // 101600
        return (top, sh.left or 0)

    return sorted(out, key=key)


def _text_lines(shape, bulleted: bool) -> list[str]:
    lines = []
    for p in shape.text_frame.paragraphs:
        t = "".join(r.text for r in p.runs).strip() or (p.text or "").strip()
        if not t:
            continue
        lvl = p.level or 0
        if bulleted or lvl > 0:
            lines.append("  " * lvl + "- " + t)
        else:
            lines.append(t)
    return lines


def convert_pptx_to_md(
    raw: bytes,
    stem: str,
    image_writer: Callable[[str, bytes], str] | None = None,
    with_ids: bool = False,
) -> tuple[str, list[tuple[bytes, str, str]]]:
    """pptx 字节 → (Markdown, 图片列表)。

    ``image_writer(建议文件名, 字节) -> Markdown 引用`` 与 docx 导入同一个约定；
    不给则图片只计数不落盘（read_file 的用法）。返回的图片是 ``(bytes, mime, ref)``。

    ``with_ids``：每个形状前标 `[#编号]`（python-pptx 的 shape_id，页内唯一、保存后不变），
    给 `edit_pptx` 定位用。标题也单列一行带编号——不然模型改不了标题。上传时落盘的
    那份 .md 不带：那是给人和记忆检索看的。
    """
    from pptx.enum.shapes import MSO_SHAPE_TYPE

    prs = open_presentation(raw)
    images: list[tuple[bytes, str, str]] = []
    img_idx = 0
    skipped_imgs = 0
    md: list[str] = []
    n_slides = len(prs.slides)
    md.append(f"# {stem}\n")
    md.append(
        f"> 从 PowerPoint 提取：共 {n_slides} 页。每页按版面从上到下排；图表给的是数据表，"
        + ("动画与切换列在每页末尾。\n" if with_ids else "版式、配色和动画没有保留。\n")
    )
    if with_ids and has_macros(raw):
        md.append("> 这份文件带宏（VBA 工程）：平台不会执行它；edit_pptx 改文件时宏原样保留，文件仍是 .pptm。\n")
    if with_ids:
        try:
            md.append("> 可用版式（edit_pptx 的 add_slide 用）：" + "、".join(l.name for l in prs.slide_layouts) + "\n")
        except Exception:
            pass
        # 稿子用到的颜色：「把橙色都换成蓝色」这类要求，模型得先知道橙色是哪几个色值、用在哪。
        # 线上它为此解包了 pptx 跑了 6 条 run_command 去数（2026-09-30 admin/kongbai）
        try:
            from .pptx_edit_service import color_inventory

            inv = color_inventory(prs)[:14]
            if inv:
                md.append("> 稿子里用到的颜色（edit_pptx 的 replace_color 按这些色值换）："
                          + "；".join(f"#{c} ×{n}（" + "、".join(f"{k}{v}" for k, v in r.items()) + "）" for c, n, r in inv)
                          + "\n")
        except Exception as exc:
            logger.info("颜色统计失败：%s", exc)
        # 模板（或几乎空白的稿子）：把品牌规范摆出来——做演示稿之前读一遍模板就该知道这些
        if n_slides <= 2 or stem.lower().endswith((".potx", ".potm")):
            try:
                md.append(format_brand(template_brand(raw)))
            except Exception as exc:
                logger.info("读品牌规范失败：%s", exc)
    if n_slides == 0:
        try:
            names = [l.name for l in prs.slide_layouts]
        except Exception:
            names = []
        md.append("（没有幻灯片——这多半是一份母版/模板" + (f"，版式：{'、'.join(names)}" if names else "") + "）")
        return "\n".join(md), images

    for n, slide in enumerate(prs.slides, start=1):
        if n > _MAX_SLIDES:
            md.append(f"\n（后面还有 {n_slides - _MAX_SLIDES} 页，未提取）")
            break
        shapes = _flatten(slide.shapes)
        title = ""
        for sh in shapes:
            if _is_title(sh) and sh.has_text_frame and sh.text_frame.text.strip():
                title = " ".join(sh.text_frame.text.split())
                break
        md.append(f"\n## 第 {n} 页" + (f"：{title}" if title else ""))
        body: list[str] = []
        for sh in shapes:
            tag = f"[#{sh.shape_id}] " if with_ids else ""
            try:
                if _is_title(sh):
                    if with_ids and sh.has_text_frame and sh.text_frame.text.strip():
                        body.append(f"[#{sh.shape_id} 标题] " + " ".join(sh.text_frame.text.split()))
                    continue
                if getattr(sh, "has_chart", False) and sh.has_chart:
                    body.append((f"[#{sh.shape_id}] " if with_ids else "") + _chart_md(sh.chart))
                elif getattr(sh, "has_table", False) and sh.has_table:
                    rows = [[c.text for c in r.cells] for r in sh.table.rows]
                    body.append((f"[#{sh.shape_id} 表格，行列从 1 数，第 1 行是表头]\n" if with_ids else "") + _table_md(rows))
                elif sh.shape_type == MSO_SHAPE_TYPE.PICTURE:
                    if image_writer is None:
                        skipped_imgs += 1
                        if with_ids:
                            body.append(f"[#{sh.shape_id} 图片 · {_where(sh, prs)}]")
                        continue
                    img = sh.image
                    from .image_normalize import normalize_image_bytes

                    data, ext, mime = normalize_image_bytes(img.blob, img.content_type or "image/png")
                    img_idx += 1
                    ref = image_writer(f"{stem}_p{n}_img{img_idx}.{ext}", data)
                    images.append((data, mime, ref))
                    alt = (getattr(sh, "name", "") or "").strip()
                    body.append(f"![{alt or f'第{n}页图{img_idx}'}]({ref})")
                elif sh.has_text_frame:
                    lines = _text_lines(sh, bulleted=_is_body_placeholder(sh))
                    if lines:
                        body.append(tag + "\n".join(lines) if len(lines) == 1 or not tag
                                    else tag.strip() + "\n" + "\n".join(lines))
            except Exception as exc:
                logger.info("pptx 提取跳过一个形状（第 %s 页）：%s", n, exc)
        md.extend(["", "\n\n".join(body) if body else "（本页没有文字）"])
        try:
            if slide.has_notes_slide:
                notes = slide.notes_slide.notes_text_frame.text.strip()
                if notes:
                    md.append("\n> 备注：" + notes.replace("\n", "\n> "))
                elif with_ids:
                    md.append("\n> 备注：（空）")
        except Exception:
            pass
        if with_ids:
            try:
                from .pptx_edit_service import animation_summary, transition_summary

                anim, trans = animation_summary(slide), transition_summary(slide)
                if anim:
                    md.append("> 动画（按播放顺序）：" + anim)
                if trans:
                    md.append("> 切换效果：" + trans)
            except Exception as exc:
                logger.info("读动画失败（第 %s 页）：%s", n, exc)
    if skipped_imgs:
        md.append(f"\n（共 {skipped_imgs} 张图片未展开；上传原件时会自动提取到 assets/）")
    return "\n".join(md) + "\n", images


def template_summary(raw: bytes) -> dict:
    """母版/模板概况：尺寸、版式名。给上传回执和导出选项用。"""
    prs = open_presentation(raw)
    w, h = int(prs.slide_width), int(prs.slide_height)
    ratio = w / h if h else 0
    return {
        "width_in": round(w / 914400, 2), "height_in": round(h / 914400, 2),
        "aspect": "16:9" if abs(ratio - 16 / 9) < 0.02 else ("4:3" if abs(ratio - 4 / 3) < 0.02 else f"{ratio:.2f}"),
        "layouts": [l.name for l in prs.slide_layouts],
        "slides": len(prs.slides),
    }


def template_brand(raw: bytes) -> dict:
    """公司母版的品牌规范：主题色、主题字体、母版上的固定元素（logo / 页脚条 / 装饰）占哪块。

    给「套公司模板做稿子」用：模型写稿前就知道该用哪几个颜色、哪种字体、哪些区域不能放内容；
    `check_slides(template=…)` 用 `zones` 查内容有没有压到它们。以前模板只在最后导出那一步
    起作用，模型按自己的靛蓝写完，报告里再补一句「logo 可能和内容重叠」。

    区域坐标是占页面的百分比；取的是导出时真正会用的那个版式（与 `_open_template` 同一个挑法）
    + 母版上非占位符的形状（占位符只在填了字时才显示）。
    """
    import re as _re

    from .pptx_preview_service import _A, _P, _Theme, _walk

    prs = open_presentation(raw)
    master = prs.slide_masters[0]
    theme = _Theme(master)
    W, H = int(prs.slide_width) or 1, int(prs.slide_height) or 1
    colors = {}
    for name in ("accent1", "accent2", "accent3", "accent4", "accent5", "accent6", "dk1", "lt1", "dk2", "lt2"):
        if name in theme.scheme:
            colors[name] = "#" + theme.scheme[name]
    fonts = {}
    try:
        from lxml import etree
        from pptx.opc.constants import RELATIONSHIP_TYPE as RT

        root = etree.fromstring(master.part.part_related_by(RT.THEME).blob)
        for key, tag in (("heading", "majorFont"), ("body", "minorFont")):
            f = root.find(f".//{_A}{tag}")
            if f is not None:
                latin = f.find(f"{_A}latin")
                ea = f.find(f"{_A}ea")
                fonts[key] = {"latin": latin.get("typeface") if latin is not None else "",
                              "ea": (ea.get("typeface") if ea is not None else "") or ""}
    except Exception:
        pass

    from .pptx_export_service import choose_content_layout

    layout = choose_content_layout(prs) if len(prs.slide_layouts) else None
    ident = lambda l, t, w, h: (l, t, w, h)  # noqa: E731
    zones = []
    for src, where in ((master, "母版"), (layout, "版式")):
        if src is None:
            continue
        for sh, xf in _walk(src.shapes, ident):
            if getattr(sh, "is_placeholder", False):
                continue
            l, t, w, h = xf(int(sh.left or 0), int(sh.top or 0), int(sh.width or 0), int(sh.height or 0))
            if w <= 0 and h <= 0:        # 横线 / 竖线的高或宽是 0，照样是母版上的固定元素
                continue
            box = [round(l / W * 100, 1), round(t / H * 100, 1), round(w / W * 100, 1), round(h / H * 100, 1)]
            if box[2] > 95 and box[3] > 95:
                continue                                    # 满版底图：它是背景，不是禁区
            if hasattr(sh, "image"):
                kind = "logo" if box[2] * box[3] < 400 else "图片"
            else:
                from .pptx_preview_service import _line_css

                has_fill = theme.fill_css(sh._element.find(f"{_P}spPr"), sh._element.find(f"{_P}style"))
                has_text = getattr(sh, "has_text_frame", False) and sh.has_text_frame and sh.text_frame.text.strip()
                is_line = not has_fill and not has_text and _line_css(sh, theme)
                if not has_fill and not has_text and not is_line:
                    continue
                kind = "文字" if has_text else ("线条" if is_line else ("色条" if min(box[2], box[3]) < 8 else "色块"))
                if is_line:
                    box = [box[0], box[1], max(box[2], 0.3), max(box[3], 0.3)]
            zones.append({"kind": kind, "where": where, "name": sh.name or "", "box": box,
                          "text": (sh.text_frame.text.strip()[:20] if getattr(sh, "has_text_frame", False) and sh.has_text_frame else "")})
    ratio = W / H
    return {
        "aspect": "16:9" if abs(ratio - 16 / 9) < 0.02 else ("4:3" if abs(ratio - 4 / 3) < 0.02 else f"{ratio:.2f}"),
        "ratio": ratio, "colors": colors, "fonts": fonts, "zones": zones,
        "layout": layout.name if layout is not None else "",
    }


def format_brand(brand: dict) -> str:
    """给模型看的品牌规范段落（read_file 读模板时附在开头）。"""
    lines = ["> **品牌规范**（从这份模板读出；用它做演示稿时照这个来，export_pptx 带 template 套母版）"]
    c = brand.get("colors") or {}
    if c:
        acc = "、".join(f"{k} {v}" for k, v in c.items() if k.startswith("accent"))
        base = "、".join(f"{k} {v}" for k, v in c.items() if not k.startswith("accent"))
        lines.append(f"> - 主题色：{acc}" + (f"；底色/字色：{base}" if base else "")
                     + "。强调色用 accent1，别再用平台默认的靛蓝。")
    f = brand.get("fonts") or {}
    if f:
        parts = [f"{'标题' if k == 'heading' else '正文'} {v.get('ea') or v.get('latin')}" for k, v in f.items()
                 if v.get("ea") or v.get("latin")]
        if parts:
            lines.append(f"> - 主题字体：{'、'.join(parts)}（演示稿 CSS 的 font-family 把它放在第一位）")
    lines.append(f"> - 比例 {brand.get('aspect')}" + ("" if brand.get("aspect") == "16:9"
                 else "：演示稿画布是 16:9，套这个模板导出时会等比缩放、上下或左右留边"))
    z = brand.get("zones") or []
    if z:
        lines.append("> - 母版上的固定元素（每页都会出现，内容别放进这些区域；坐标是左/上/宽/高，占页面的百分比）：")
        for it in z:
            lab = f"「{it['text']}」" if it.get("text") else (f"（{it['name']}）" if it.get("name") else "")
            b = it["box"]
            lines.append(f">   - {it['kind']}{lab}：左 {b[0]:g} 上 {b[1]:g} 宽 {b[2]:g} 高 {b[3]:g}")
        lines.append("> - check_slides 带上 template 参数会逐页查有没有内容压到这些区域。")
    return "\n".join(lines) + "\n"
