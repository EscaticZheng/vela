"""PowerPoint 版面示意图：让模型「看见」一页上每个形状在哪、多大，再去移动、缩放、插入。

容器里没有 LibreOffice，渲染不了真正的 pptx。但移动 / 缩放 / 往空白处插东西要的不是像素级
还原，而是**位置和大小是真的**——那两样 python-pptx 能精确读出来。所以这里把每个形状按真实
坐标摆成 HTML（底色、文字按字号、图片、表格），叠上 `#编号` 和 10% 网格，用平台已有的
Chromium 截图，交给视觉模型。

⚠️ **这是示意图，不是渲染**：主题色、主题字体（字体装在本机才生效）、图片填充、阴影、
艺术字的描边 / 渐变字 / 发光、常见形状轮廓都按 CSS 近似画；艺术字的弯曲变形、3D、动画不还原，
继承下来的字号按继承链算。图上和结果文字里都写明这一点——模型拿它判断「右下角空着吗」「这张
图压没压到标题」够了，但不能拿它给用户保证「排版完全没问题」。

``slide_spec`` 同时是「pptx 反向生成 .slides.html」（``pptx_slides_import_service``）的
数据源：位置、文字、样式同一套解析，两边不会各长一份。它把图片交给 ``img_sink``，示意图
存成缩略 data URI，反向生成时落成工作区文件。
"""
from __future__ import annotations

import asyncio
import base64
import html as _html
import io
import logging
import math

logger = logging.getLogger(__name__)

CANVAS_W = 960
# 主题字体本机没装时的退路（中文落到雅黑 / 苹方）
FONT_FALLBACK = '"Microsoft YaHei","PingFang SC","Noto Sans CJK SC",sans-serif'
MAX_PAGES = 6
_RENDER_TIMEOUT_S = 60
# 继承字号估值（pt）：占位符的真实字号藏在版式 / 母版的 lstStyle 里，这里不追
_DEFAULT_PT = {"title": 36, "body": 20, "other": 18}


class PreviewUnavailable(RuntimeError):
    pass


def _rgb(color) -> str | None:
    try:
        return "#" + str(color.rgb)
    except Exception:
        return None


def _fill_css(fill) -> str | None:
    from pptx.enum.dml import MSO_FILL

    try:
        t = fill.type
    except Exception:
        return None
    try:
        if t == MSO_FILL.SOLID:
            c = _rgb(fill.fore_color) or "#CBD5E1"     # 主题色解析不了：给个中性灰，至少看得出这里有块底色
            # 半透明底（白色 25% 的胶囊标签）当实色画会整块盖住下面的东西
            try:
                A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
                a = fill._xPr.find(A + "solidFill").find(".//" + A + "alpha")
                if a is not None:
                    return f"rgba({int(c[1:3], 16)},{int(c[3:5], 16)},{int(c[5:7], 16)},{int(a.get('val')) / 100000:.2f})"
            except Exception:
                pass
            return c
        if t == MSO_FILL.GRADIENT:
            stops = [(_rgb(s.color) or "#CBD5E1") for s in fill.gradient_stops]
            return f"linear-gradient(135deg,{','.join(stops)})" if len(stops) > 1 else (stops[0] if stops else None)
    except Exception:
        return "#CBD5E1"
    return None


# ── 主题色与继承：企业模板里的字色、底色几乎全是主题色（accent1 / tx1…），字号几乎全是
#    继承来的（占位符 → 版式 → 母版 → txStyles）。不解析的话示意图一片灰、字号全靠猜，
#    溢出检查也就无从谈起。

_A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_P = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
_PRESET = {"black": "000000", "white": "FFFFFF", "red": "FF0000", "green": "008000", "blue": "0000FF",
           "yellow": "FFFF00", "gray": "808080", "darkGray": "A9A9A9", "lightGray": "D3D3D3"}


class _Theme:
    """一个母版的配色方案 + clrMap。`css(color_el)` 把 a:solidFill 等的颜色子元素解析成 css。"""

    def __init__(self, master):
        from lxml import etree
        from pptx.opc.constants import RELATIONSHIP_TYPE as RT

        self.scheme: dict[str, str] = {}
        try:
            root = etree.fromstring(master.part.part_related_by(RT.THEME).blob)
            cs = root.find(f".//{_A}clrScheme")
            for el in cs:
                name = el.tag.rsplit("}", 1)[-1]
                c = el[0]
                self.scheme[name] = (c.get("val") if c.tag.endswith("srgbClr") else c.get("lastClr") or "000000").upper()
        except Exception:
            pass
        try:
            self.clrmap = dict(master._element.find(f"{_P}clrMap").attrib)
        except Exception:
            self.clrmap = {"bg1": "lt1", "tx1": "dk1", "bg2": "lt2", "tx2": "dk2"}
        # 主题字体：+mj-lt / +mj-ea（标题）、+mn-lt / +mn-ea（正文）引用的就是它们
        self.fonts: dict[str, str] = {}
        try:
            fs = root.find(f".//{_A}fontScheme")
            for key, tag in (("mj", "majorFont"), ("mn", "minorFont")):
                f = fs.find(f"{_A}{tag}")
                for sub, short in (("latin", "lt"), ("ea", "ea")):
                    el = f.find(f"{_A}{sub}") if f is not None else None
                    if el is not None and el.get("typeface"):
                        self.fonts[f"+{key}-{short}"] = el.get("typeface")
        except Exception:
            pass
        self.part = master.part
        self.img_sink = None           # slide_spec 设：(blob, max_px) -> url

    def typeface(self, name: str | None) -> str | None:
        if not name:
            return None
        if name.startswith("+"):
            return self.fonts.get(name)
        return name

    def blip_url(self, blip_fill, part) -> str | None:
        """a:blipFill 引用的图片 → url（交给 img_sink）。"""
        try:
            blip = blip_fill.find(f"{_A}blip")
            rid = blip.get("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}embed")
            blob = part.related_part(rid).blob
        except Exception:
            return None
        sink = self.img_sink or (lambda b, m: _img_uri(b, m))
        return sink(blob, 960)

    def hex_of(self, c) -> tuple[str, float] | None:
        """颜色元素（srgbClr / schemeClr / sysClr / prstClr）→ (RRGGBB, alpha)，带 lumMod/lumOff/tint/shade。"""
        if c is None:
            return None
        tag = c.tag.rsplit("}", 1)[-1]
        if tag == "srgbClr":
            base = (c.get("val") or "000000").upper()
        elif tag == "schemeClr":
            name = c.get("val") or "tx1"
            name = self.clrmap.get(name, name)
            base = self.scheme.get(name)
            if base is None:
                return None
        elif tag == "sysClr":
            base = (c.get("lastClr") or "000000").upper()
        elif tag == "prstClr":
            base = _PRESET.get(c.get("val") or "", "000000")
        else:
            return None
        r, g, b = (int(base[i:i + 2], 16) / 255 for i in (0, 2, 4))
        alpha = 1.0
        import colorsys

        for m in c:
            mt, v = m.tag.rsplit("}", 1)[-1], int(m.get("val") or 0) / 100000
            if mt == "alpha":
                alpha = v
            elif mt in ("lumMod", "lumOff"):
                h, l, s_ = colorsys.rgb_to_hls(r, g, b)
                l = l * v if mt == "lumMod" else min(1.0, l + v)
                r, g, b = colorsys.hls_to_rgb(h, max(0.0, min(1.0, l)), s_)
            elif mt == "tint":
                r, g, b = (x + (1 - x) * (1 - v) for x in (r, g, b))
            elif mt == "shade":
                r, g, b = (x * v for x in (r, g, b))
        return "%02X%02X%02X" % tuple(int(round(max(0, min(1, x)) * 255)) for x in (r, g, b)), alpha

    def css(self, c) -> str | None:
        hv = self.hex_of(c)
        if not hv:
            return None
        h, a = hv
        if a >= 0.999:
            return "#" + h
        return f"rgba({int(h[0:2], 16)},{int(h[2:4], 16)},{int(h[4:6], 16)},{a:.2f})"

    def fill_css(self, holder, style=None, part=None) -> str | None:
        """形状（spPr / bgPr）的填充；没写填充时看 p:style 的 fillRef（默认形状的蓝底就是它）。

        图片填充（blipFill）画成 background 图（拉伸 / 平铺），图案填充画成两色斜纹。"""
        if holder is not None:
            if holder.find(f"{_A}noFill") is not None:
                return None
            sf = holder.find(f"{_A}solidFill")
            if sf is not None and len(sf):
                return self.css(sf[0])
            gf = holder.find(f"{_A}gradFill")
            if gf is not None:
                stops = [self.css(gs[0]) for gs in gf.iter(f"{_A}gs") if len(gs)]
                stops = [x for x in stops if x]
                if len(stops) > 1:
                    return f"linear-gradient(135deg,{','.join(stops)})"
                return stops[0] if stops else None
            bf = holder.find(f"{_A}blipFill")
            if bf is not None:
                url = self.blip_url(bf, part) if part is not None else None
                if not url:
                    return "#E2E8F0"
                how = "repeat" if bf.find(f"{_A}tile") is not None else "center / 100% 100% no-repeat"
                return f"url('{url}') {how}"
            pf = holder.find(f"{_A}pattFill")
            if pf is not None:
                fg = pf.find(f"{_A}fgClr")
                bgc = pf.find(f"{_A}bgClr")
                c1 = self.css(fg[0]) if fg is not None and len(fg) else "#94A3B8"
                c2 = self.css(bgc[0]) if bgc is not None and len(bgc) else "#FFFFFF"
                return f"repeating-linear-gradient(45deg,{c1} 0 2px,{c2} 2px 6px)"
        if style is not None:
            ref = style.find(f"{_A}fillRef")
            if ref is not None and ref.get("idx") not in (None, "0") and len(ref):
                return self.css(ref[0])
        return None


def _shadow(eff_holder, theme, k: float, text: bool = False) -> str | None:
    """effectLst 里的外阴影 / 发光 → box-shadow 或 text-shadow 的值。"""
    import math

    if eff_holder is None:
        return None
    eff = eff_holder.find(f"{_A}effectLst")
    if eff is None:
        return None
    out = []
    sh = eff.find(f"{_A}outerShdw")
    if sh is not None:
        c = theme.css(sh[0]) if len(sh) else "rgba(0,0,0,.35)"
        dist = int(sh.get("dist") or 0) * k
        ang = int(sh.get("dir") or 0) / 60000
        blur = int(sh.get("blurRad") or 0) * k
        dx, dy = dist * math.cos(math.radians(ang)), dist * math.sin(math.radians(ang))
        out.append(f"{dx:.1f}px {dy:.1f}px {blur:.1f}px {c or 'rgba(0,0,0,.35)'}")
    gl = eff.find(f"{_A}glow")
    if gl is not None:
        c = theme.css(gl[0]) if len(gl) else "rgba(255,215,0,.6)"
        r = max(2.0, int(gl.get("rad") or 0) * k)
        out.append(f"0 0 {r:.1f}px {c}")
    return ",".join(out) or None


# 常见预设形状的轮廓（示意图不画 custGeom；没列出的一律按矩形画——位置大小仍然是准的）
_CLIP = {
    "triangle": "polygon(50% 0,100% 100%,0 100%)",
    "rtTriangle": "polygon(0 0,100% 100%,0 100%)",
    "diamond": "polygon(50% 0,100% 50%,50% 100%,0 50%)",
    "parallelogram": "polygon(25% 0,100% 0,75% 100%,0 100%)",
    "trapezoid": "polygon(25% 0,75% 0,100% 100%,0 100%)",
    "pentagon": "polygon(50% 0,100% 38%,82% 100%,18% 100%,0 38%)",
    "hexagon": "polygon(25% 0,75% 0,100% 50%,75% 100%,25% 100%,0 50%)",
    "octagon": "polygon(29% 0,71% 0,100% 29%,100% 71%,71% 100%,29% 100%,0 71%,0 29%)",
    "homePlate": "polygon(0 0,80% 0,100% 50%,80% 100%,0 100%)",
    "chevron": "polygon(0 0,80% 0,100% 50%,80% 100%,0 100%,20% 50%)",
    "rightArrow": "polygon(0 25%,70% 25%,70% 0,100% 50%,70% 100%,70% 75%,0 75%)",
    "leftArrow": "polygon(100% 25%,30% 25%,30% 0,0 50%,30% 100%,30% 75%,100% 75%)",
    "upArrow": "polygon(25% 100%,25% 30%,0 30%,50% 0,100% 30%,75% 30%,75% 100%)",
    "downArrow": "polygon(25% 0,75% 0,75% 70%,100% 70%,50% 100%,0 70%,25% 70%)",
    "star5": "polygon(50% 0,61% 35%,98% 35%,68% 57%,79% 91%,50% 70%,21% 91%,32% 57%,2% 35%,39% 35%)",
    "plus": "polygon(33% 0,67% 0,67% 33%,100% 33%,100% 67%,67% 67%,67% 100%,33% 100%,33% 67%,0 67%,0 33%,33% 33%)",
}


def _geometry(el, box: dict) -> dict:
    """prstGeom → {radius | clip}，flipH/flipV → flip。"""
    out: dict = {}
    spPr = el.find(f"{_P}spPr")
    if spPr is None:
        return out
    geom = spPr.find(f"{_A}prstGeom")
    prst = geom.get("prst") if geom is not None else None
    if prst:
        out["prst"] = prst
    if prst in ("ellipse", "flowChartConnector"):
        out["radius"] = "50%"
    elif prst in ("roundRect", "flowChartAlternateProcess", "round2SameRect"):
        adj = 16667
        gd = geom.find(f"{_A}avLst/{_A}gd") if geom is not None else None
        if gd is not None and (gd.get("fmla") or "").startswith("val "):
            try:
                adj = int(gd.get("fmla")[4:])
            except ValueError:
                pass
        out["radius"] = f"{min(box['w'], box['h']) * adj / 100000:.1f}px"
    elif prst in _CLIP:
        out["clip"] = _CLIP[prst]
    xfrm = spPr.find(f"{_A}xfrm")
    if xfrm is not None and (xfrm.get("flipH") == "1" or xfrm.get("flipV") == "1"):
        out["flip"] = (xfrm.get("flipH") == "1", xfrm.get("flipV") == "1")
    return out


def _line_css(sh, theme) -> str | None:
    """线条 / 连接线的颜色（母版上的页脚分隔线就是它们：没有填充，只有线）。"""
    el = sh._element
    spPr = el.find(f"{_P}spPr")
    ln = spPr.find(f"{_A}ln") if spPr is not None else None
    if ln is not None and ln.find(f"{_A}noFill") is not None:
        return None
    if ln is not None:
        sf = ln.find(f"{_A}solidFill")
        if sf is not None and len(sf):
            return theme.css(sf[0])
    style = el.find(f"{_P}style")
    ref = style.find(f"{_A}lnRef") if style is not None else None
    if ref is not None and ref.get("idx") not in (None, "0") and len(ref):
        return theme.css(ref[0])
    return None


def _lvl_defrpr(container, level: int):
    if container is None:
        return None
    lp = container.find(f"{_A}lvl{level + 1}pPr")
    return lp.find(f"{_A}defRPr") if lp is not None else None


def _text_sources(prs, slide, sh, kind: str) -> list:
    """一个形状里文字样式的继承链（由近到远）：自己的 lstStyle → 版式占位符 → 母版占位符 → 母版 txStyles
    （标题/正文/其它）；非占位符的文本框接 presentation 的 defaultTextStyle。"""
    out = []
    try:
        out.append(sh._element.txBody.find(f"{_A}lstStyle"))
    except Exception:
        pass
    base = sh
    for _ in range(2):
        base = getattr(base, "_base_placeholder", None)
        if base is None:
            break
        try:
            out.append(base._element.txBody.find(f"{_A}lstStyle"))
        except Exception:
            pass
    master = slide.slide_layout.slide_master
    tx = master._element.find(f"{_P}txStyles")
    if getattr(sh, "is_placeholder", False) and tx is not None:
        out.append(tx.find(f"{_P}{'titleStyle' if kind == 'title' else ('bodyStyle' if kind == 'body' else 'otherStyle')}"))
    else:
        out.append(prs.part._element.find(f"{_P}defaultTextStyle"))
        if tx is not None:
            out.append(tx.find(f"{_P}otherStyle"))
    return [x for x in out if x is not None]


def _para_layout(sources, pPr, level: int, k: float) -> dict:
    """段落的左缩进、首行缩进、项目符号——同样沿继承链取，段落自己写了的优先。"""
    out = {"mar": None, "ind": None, "bullet": None}
    for el in [pPr] + [(src.find(f"{_A}lvl{level + 1}pPr") if src is not None else None) for src in sources]:
        if el is None:
            continue
        if out["mar"] is None and el.get("marL") is not None:
            out["mar"] = int(el.get("marL")) * k
        if out["ind"] is None and el.get("indent") is not None:
            out["ind"] = int(el.get("indent")) * k
        if out["bullet"] is None:
            if el.find(f"{_A}buNone") is not None:
                out["bullet"] = ""
            else:
                bc = el.find(f"{_A}buChar")
                if bc is not None:
                    out["bullet"] = bc.get("char") or "•"
                elif el.find(f"{_A}buAutoNum") is not None:
                    out["bullet"] = "1."
    return {"mar": out["mar"] or 0.0, "ind": out["ind"] or 0.0, "bullet": out["bullet"] or ""}


def _inherited(sources, level: int):
    """(字号 pt, 颜色元素, 粗体, {latin, ea} 字体) —— 继承链上第一个写了的。"""
    size = color = bold = None
    fonts: dict[str, str] = {}
    for src in sources:
        d = _lvl_defrpr(src, level)
        if d is None:
            continue
        if size is None and d.get("sz"):
            size = int(d.get("sz")) / 100
        if bold is None and d.get("b") is not None:
            bold = d.get("b") in ("1", "true")
        if color is None:
            sf = d.find(f"{_A}solidFill")
            if sf is not None and len(sf):
                color = sf[0]
        for sub in ("latin", "ea"):
            el = d.find(f"{_A}{sub}")
            if sub not in fonts and el is not None and el.get("typeface"):
                fonts[sub] = el.get("typeface")
    return size, color, bold, fonts


def _font_css(theme, latin: str | None, ea: str | None) -> str | None:
    """主题字体解析后的 font-family：拉丁字体在前（它多半没有汉字，汉字自然落到 ea 字体）。"""
    names = []
    for n in (theme.typeface(latin), theme.typeface(ea)):
        if n and n not in names:
            names.append(n)
    if not names:
        return None
    return ",".join('"' + n.replace('"', "") + '"' for n in names)


def _placeholder_kind(sh) -> str:
    try:
        if not sh.is_placeholder:
            return "other"
        from pptx.enum.shapes import PP_PLACEHOLDER

        t = sh.placeholder_format.type
        if t in (PP_PLACEHOLDER.TITLE, PP_PLACEHOLDER.CENTER_TITLE, PP_PLACEHOLDER.VERTICAL_TITLE):
            return "title"
        return "body"
    except Exception:
        return "other"


def _img_uri(blob: bytes, max_px: int = 640) -> str | None:
    try:
        from PIL import Image

        im = Image.open(io.BytesIO(blob))
        im.thumbnail((max_px, max_px))
        buf = io.BytesIO()
        im.convert("RGBA").save(buf, format="PNG")
        return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()
    except Exception:
        return None


def _walk(shapes, xf):
    """展开组合形状，子形状坐标换算到页面坐标（组合的 chOff/chExt → off/ext）。"""
    from pptx.enum.shapes import MSO_SHAPE_TYPE

    for sh in shapes:
        try:
            is_group = sh.shape_type == MSO_SHAPE_TYPE.GROUP
        except Exception:
            is_group = False
        if is_group:
            try:
                x = sh._element.grpSpPr.find(
                    "{http://schemas.openxmlformats.org/drawingml/2006/main}xfrm")
                A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
                off, ext = x.find(A + "off"), x.find(A + "ext")
                coff, cext = x.find(A + "chOff"), x.find(A + "chExt")
                ox, oy = int(off.get("x")), int(off.get("y"))
                ex, ey = int(ext.get("cx")) or 1, int(ext.get("cy")) or 1
                cx, cy = int(coff.get("x")), int(coff.get("y"))
                cex, cey = int(cext.get("cx")) or 1, int(cext.get("cy")) or 1
                sx, sy = ex / cex, ey / cey

                def child(l, t, w, h, _p=xf, ox=ox, oy=oy, cx=cx, cy=cy, sx=sx, sy=sy):
                    return _p(ox + (l - cx) * sx, oy + (t - cy) * sy, w * sx, h * sy)
                yield from _walk(sh.shapes, child)
            except Exception:
                continue
            continue
        yield sh, xf


# pptx 图表类型 → 演示稿 data-chart 的 type（反向生成时让平台按数据重画，导出又回到原生图表）
_CHART_MAP = (
    ("DOUGHNUT", "doughnut"), ("PIE", "pie"),
    ("BAR_STACKED_100", "percent_bar"), ("COLUMN_STACKED_100", "percent_column"),
    ("BAR_STACKED", "stacked_bar"), ("COLUMN_STACKED", "stacked_column"),
    ("BAR", "bar"), ("COLUMN", "column"), ("LINE", "line"), ("AREA", "area"),
    ("RADAR", "radar"), ("XY_SCATTER", "scatter"), ("BUBBLE", "bubble"),
)


def scatter_points(se) -> list[list[float]]:
    """散点系列的 [x, y] 点（气泡系列是 [x, y, 大小]）。python-pptx 只给 y（``values``），
    x 和气泡大小从 ``c:xVal`` / ``c:bubbleSize`` 的缓存里按 idx 取。"""
    def cache(tag):
        out = {}
        for pt in se._element.iter(f"{{http://schemas.openxmlformats.org/drawingml/2006/chart}}{tag}"):
            for c in pt.iter("{http://schemas.openxmlformats.org/drawingml/2006/chart}pt"):
                v = c.find("{http://schemas.openxmlformats.org/drawingml/2006/chart}v")
                try:
                    out[int(c.get("idx"))] = float(v.text)
                except (TypeError, ValueError, AttributeError):
                    pass
        return out
    xs, ys = cache("xVal"), cache("yVal")
    if se._element.find("{http://schemas.openxmlformats.org/drawingml/2006/chart}bubbleSize") is not None:
        sizes = cache("bubbleSize")
        return [[xs[i], ys[i], sizes.get(i, 0.0)] for i in sorted(ys) if i in xs]
    return [[xs[i], ys[i]] for i in sorted(ys) if i in xs]


def _chart_data(ch, raw_kind: str) -> dict | None:
    """原生图表的数据 → data-chart 规格；股价图、曲面图这类演示稿画不了的返回 None。"""
    kind = next((v for key, v in _CHART_MAP if raw_kind.startswith(key)), None)
    if kind is None or ("100" in raw_kind and not kind.startswith("percent")):
        return None
    try:
        plot = ch.plots[0]
        if kind in ("scatter", "bubble"):
            series = []
            for se in plot.series:
                pts = scatter_points(se)
                if pts:
                    series.append({"name": str(se.name or f"系列{len(series) + 1}"), "points": pts})
            if not series:
                return None
            spec = {"type": kind, "series": series}
            try:
                if ch.has_title and ch.chart_title.has_text_frame and ch.chart_title.text_frame.text.strip():
                    spec["title"] = ch.chart_title.text_frame.text.strip()
            except Exception:
                pass
            return spec
        cats = [str(c) for c in plot.categories]
        series, colors = [], []
        for se in plot.series:
            vals = [None if v is None else float(v) for v in se.values]
            series.append({"name": str(se.name or f"系列{len(series) + 1}"), "values": vals[: len(cats)]})
            try:
                colors.append("#" + str(se.format.fill.fore_color.rgb))
            except Exception:
                pass
        if not cats or not series:
            return None
        spec = {"type": kind, "categories": cats, "series": series}
        if colors and len(colors) == len(series) and kind not in ("pie", "doughnut"):
            spec["colors"] = colors
        try:
            if ch.has_title and ch.chart_title.has_text_frame and ch.chart_title.text_frame.text.strip():
                spec["title"] = ch.chart_title.text_frame.text.strip()
        except Exception:
            pass
        try:
            spec["labels"] = bool(plot.has_data_labels)
        except Exception:
            pass
        return spec
    except Exception:
        return None


def slide_spec(prs, slide, img_sink=None) -> dict:
    """一页的示意数据：背景 + 母版装饰 + 每个形状（真实坐标，单位 px@960 宽）。

    ``img_sink(blob, max_px) -> url``：图片（图片形状、图片填充、母版 logo）交给它；不给就是
    缩略 data URI（示意图用）。反向生成 .slides.html 时它把原图落成工作区文件。"""
    sink = img_sink or (lambda blob, max_px: _img_uri(blob, max_px))
    W, H = int(prs.slide_width), int(prs.slide_height)
    k = CANVAS_W / W
    pt_px = CANVAS_W / (W / 12700)
    ident = lambda l, t, w, h: (l, t, w, h)  # noqa: E731
    master = slide.slide_layout.slide_master
    theme = _Theme(master)
    theme.img_sink = sink

    def box(sh, xf):
        l, t, w, h = xf(int(sh.left or 0), int(sh.top or 0), int(sh.width or 0), int(sh.height or 0))
        return {"x": l * k, "y": t * k, "w": w * k, "h": h * k,
                "pct": (l / W * 100, t / H * 100, w / W * 100, h / H * 100)}

    def sp_fill(sh, part):
        el = sh._element
        spPr = el.find(f"{_P}spPr")
        return theme.fill_css(spPr, el.find(f"{_P}style"), part)

    bg = None
    for src in (slide, slide.slide_layout, master):
        try:
            b = src._element.cSld.bg
            if b is None:
                continue
            pr = b.find(f"{_P}bgPr")
            if pr is not None:
                bg = theme.fill_css(pr, part=src.part)
            else:
                ref = b.find(f"{_P}bgRef")
                bg = theme.css(ref[0]) if ref is not None and len(ref) else None
            if bg:
                break
        except Exception:
            continue

    deco = []
    for src in (master, slide.slide_layout):
        for sh, xf in _walk(src.shapes, ident):
            if getattr(sh, "is_placeholder", False):
                continue
            item = {"box": box(sh, xf)}
            if hasattr(sh, "image"):
                try:
                    item["img"] = sink(sh.image.blob, 320)
                except Exception:
                    pass
                if not item.get("img"):
                    item["fill"] = "repeating-linear-gradient(45deg,#CBD5E1 0 4px,#F1F5F9 4px 8px)"   # 解不开的 logo
            else:
                try:
                    item["fill"] = sp_fill(sh, src.part)
                except Exception:
                    pass
                try:
                    item.update(_geometry(sh._element, item["box"]))
                except Exception:
                    pass
                if not item.get("fill"):
                    ln = _line_css(sh, theme)
                    if ln:
                        item["fill"] = ln
                        b = item["box"]
                        b["h"], b["w"] = max(b["h"], 1.5), max(b["w"], 1.5)
            if item.get("img") or item.get("fill"):
                deco.append(item)

    shapes = []
    for sh, xf in _walk(slide.shapes, ident):
        kind = _placeholder_kind(sh)
        it = {"id": sh.shape_id, "name": sh.name or "", "box": box(sh, xf), "type": "shape"}
        try:
            rot = float(getattr(sh, "rotation", 0) or 0)
            if abs(rot) > 0.1:
                it["rot"] = rot
        except Exception:
            pass
        try:
            if getattr(sh, "has_chart", False) and sh.has_chart:
                ch = sh.chart
                it["type"] = "chart"
                from .pptx_import_service import _CHART_KINDS

                raw_kind = str(getattr(ch, "chart_type", "") or "").split(" ")[0].upper()
                kind_name = next((zh for key, zh in _CHART_KINDS if key in raw_kind), "")
                cats = [str(c) for c in ch.plots[0].categories][:6]
                it["label"] = f"图表 {kind_name} · {'、'.join(cats)}"
                it["chart"] = _chart_data(ch, raw_kind)
            elif getattr(sh, "has_table", False) and sh.has_table:
                it["type"] = "table"
                it["rows"] = [[c.text for c in r.cells] for r in list(sh.table.rows)[:60]]
            elif sh._element.tag == f"{_P}graphicFrame":
                # SmartArt / 嵌入的 Excel / OLE 对象：内容不在这一层，画个占位框写明是什么
                it["type"] = "object"
                uri = ""
                gd = sh._element.find(f".//{_A}graphicData")
                if gd is not None:
                    uri = gd.get("uri") or ""
                it["label"] = "SmartArt 图形" if "diagram" in uri else "嵌入对象"
            elif hasattr(sh, "image"):
                it["type"] = "picture"
                try:
                    it["img"] = sink(sh.image.blob, 640)
                    it["fmt"] = (sh.image.ext or "").upper()
                except Exception:
                    it["img"], it["fmt"] = None, "?"
                it["crop"] = (sh.crop_left, sh.crop_top, sh.crop_right, sh.crop_bottom)
                try:
                    it.update(_geometry(sh._element, it["box"]))       # 裁成圆形的头像
                    sd = _shadow(sh._element.find(f"{_P}spPr"), theme, k)
                    if sd:
                        it["shadow"] = sd
                except Exception:
                    pass
            else:
                try:
                    it["fill"] = sp_fill(sh, slide.part)
                except Exception:
                    pass
                try:
                    it.update(_geometry(sh._element, it["box"]))
                    sd = _shadow(sh._element.find(f"{_P}spPr"), theme, k)
                    if sd:
                        it["shadow"] = sd
                except Exception:
                    pass
                try:
                    ln = sh._element.find(f"{_P}spPr").find(f"{_A}ln")
                    style = sh._element.find(f"{_P}style")
                    color = None
                    if ln is not None and ln.find(f"{_A}noFill") is None:
                        sf = ln.find(f"{_A}solidFill")
                        color = theme.css(sf[0]) if sf is not None and len(sf) else None
                    if color is None and (ln is None or ln.find(f"{_A}noFill") is None) and style is not None:
                        ref = style.find(f"{_A}lnRef")
                        if ref is not None and ref.get("idx") not in (None, "0") and len(ref):
                            color = theme.css(ref[0])
                    if color:
                        it["line"] = color
                except Exception:
                    pass
            if getattr(sh, "has_text_frame", False) and sh.has_text_frame and it["type"] == "shape":
                _text_spec(prs, slide, sh, kind, it, theme, pt_px, k)
        except Exception as exc:
            logger.info("示意图跳过形状 #%s：%s", sh.shape_id, exc)
        shapes.append(it)
    return {"w": CANVAS_W, "h": H * k, "bg": bg, "deco": deco, "shapes": shapes}


def _text_spec(prs, slide, sh, kind, it, theme, pt_px, k) -> None:
    """文字：字号 / 颜色 / 粗体沿继承链取；内边距、自动调整、段前段后都算上——溢出检查靠它们准。"""
    from pptx.text.text import _Run

    tf = sh.text_frame
    body = tf._txBody.find(f"{_A}bodyPr")
    # bodyPr 同样继承：真实模板（Turing）把内边距 0、noAutofit、靠上对齐写在母版的标题占位符上，
    # 页上的 bodyPr 是空的。只看页上那一层，内边距按 PowerPoint 默认值算，量出来凭空多 14 磅。
    bodies = [body]
    base = sh
    for _ in range(2):
        base = getattr(base, "_base_placeholder", None)
        if base is None:
            break
        try:
            bodies.append(base._element.txBody.find(f"{_A}bodyPr"))
        except Exception:
            pass
    bodies = [b for b in bodies if b is not None]

    def body_attr(name):
        for b in bodies:
            if b.get(name) is not None:
                return b.get(name)
        return None
    sources = _text_sources(prs, slide, sh, kind)
    style = sh._element.find(f"{_P}style")
    font_ref = None
    # 没写字体时：标题占位符用主题标题字体，其余用正文字体；p:style 的 fontRef 可以改成 major
    font_key = "mj" if kind == "title" else "mn"
    if style is not None:
        fr = style.find(f"{_A}fontRef")
        if fr is not None and len(fr):
            font_ref = fr[0]
        if fr is not None and fr.get("idx") == "major":
            font_key = "mj"
    # 没有底色的形状：形状阴影在 PowerPoint 里落在字上
    if it.get("shadow") and not it.get("fill"):
        it["tshadow"] = it.pop("shadow")
    warp = body.find(f"{_A}prstTxWarp") if body is not None else None
    if warp is not None and warp.get("prst") not in (None, "textNoShape"):
        it["warp"] = warp.get("prst")
    scale, fit = 1.0, "none"
    for b in bodies:                        # 自动调整：离得最近的那一层写了哪种就是哪种
        na, sp_, no = b.find(f"{_A}normAutofit"), b.find(f"{_A}spAutoFit"), b.find(f"{_A}noAutofit")
        if na is not None:
            fit = "shrink"
            if na.get("fontScale"):
                scale = int(na.get("fontScale")) / 100000
            break
        if sp_ is not None:
            fit = "grow"
            break
        if no is not None:
            break
    ins = {}
    for side, attr, dflt in (("l", "lIns", 91440), ("t", "tIns", 45720), ("r", "rIns", 91440), ("b", "bIns", 45720)):
        v = body_attr(attr)
        ins[side] = (int(v) if v is not None else dflt) * k
    wrap = body_attr("wrap") != "none"

    paras = []
    for p in tf.paragraphs:
        pPr = p._p.find(f"{_A}pPr")
        level = int(pPr.get("lvl") or 0) if pPr is not None else 0
        isz, icolor, ibold, ifonts = _inherited(sources, level)
        if isz is None:
            isz = _DEFAULT_PT[kind]
        runs = []
        last = None
        for child in p._p.iterchildren():
            tag = child.tag.rsplit("}", 1)[-1]
            if tag == "br":                     # 段内换行：p.runs 不含它，直接丢会把两行拼成一行
                runs.append({**(last or {"px": isz * scale * pt_px, "b": False, "i": False, "c": None}), "t": "\n"})
                continue
            if tag != "r":
                continue
            r = _Run(child, p)
            rPr = child.find(f"{_A}rPr")
            size = int(rPr.get("sz")) / 100 if rPr is not None and rPr.get("sz") else isz
            color = None
            if rPr is not None:
                sf = rPr.find(f"{_A}solidFill")
                if sf is not None and len(sf):
                    color = theme.css(sf[0])
            if color is None and font_ref is not None and not getattr(sh, "is_placeholder", False):
                color = theme.css(font_ref)
            if color is None and icolor is not None:
                color = theme.css(icolor)
            if color is None and font_ref is not None:
                color = theme.css(font_ref)
            b = rPr.get("b") if rPr is not None else None
            fnt = {}
            for sub in ("latin", "ea"):
                el = rPr.find(f"{_A}{sub}") if rPr is not None else None
                fnt[sub] = (el.get("typeface") if el is not None and el.get("typeface") else None) \
                    or ifonts.get(sub) or f"+{font_key}-{'lt' if sub == 'latin' else 'ea'}"
            fx, grad = [], None
            if rPr is not None:
                # 艺术字的三样：渐变字、描边、阴影 / 发光
                gf = rPr.find(f"{_A}gradFill")
                if gf is not None:
                    stops = [theme.css(gs[0]) for gs in gf.iter(f"{_A}gs") if len(gs)]
                    stops = [x for x in stops if x]
                    if len(stops) > 1:
                        grad = (stops, f"background:linear-gradient(90deg,{','.join(stops)});"
                                       "-webkit-background-clip:text;background-clip:text;color:transparent;")
                        fx.append(grad[1])
                    elif stops and color is None:
                        color = stops[0]
                ln = rPr.find(f"{_A}ln")
                if ln is not None and ln.find(f"{_A}noFill") is None:
                    sf = ln.find(f"{_A}solidFill")
                    lc = theme.css(sf[0]) if sf is not None and len(sf) else None
                    if lc:
                        w = max(0.5, int(ln.get("w") or 9525) * k)
                        fx.append(f"-webkit-text-stroke:{w:.1f}px {lc};")
                ts = _shadow(rPr, theme, k, text=True)
                if ts:
                    fx.append(f"text-shadow:{ts};")
            if not any(x.startswith("text-shadow") for x in fx) and it.get("tshadow"):
                fx.append(f"text-shadow:{it['tshadow']};")
            last = {"t": r.text, "px": size * scale * pt_px,
                    "b": (b in ("1", "true")) if b is not None else bool(ibold),
                    "i": bool(r.font.italic), "c": color,
                    "f": _font_css(theme, fnt["latin"], fnt["ea"]), "fx": "".join(fx), "grad": grad}
            runs.append(last)
        spc = {}
        # 行距：lnSpc 的 spcPts（固定磅值）或 spcPct（倍数）。导出的稿子全是固定磅值，
        # 按 CSS 默认 1.2 排的话每个多行框都高出三分之一，全被误报成溢出。
        for el in [pPr] + [(src.find(f"{_A}lvl{level + 1}pPr") if src is not None else None) for src in sources]:
            ln = el.find(f"{_A}lnSpc") if el is not None else None
            if ln is None:
                continue
            pts, pct = ln.find(f"{_A}spcPts"), ln.find(f"{_A}spcPct")
            if pts is not None and pts.get("val"):
                spc["line_px"] = int(pts.get("val")) / 100 * pt_px
            elif pct is not None and pct.get("val"):
                spc["line_mul"] = int(pct.get("val")) / 100000 * 1.2    # 100% ≈ 单倍行距 ≈ 1.2em
            break
        if pPr is not None:
            for key, tagn in (("before", "spcBef"), ("after", "spcAft")):
                el = pPr.find(f"{_A}{tagn}")
                pts = el.find(f"{_A}spcPts") if el is not None else None
                if pts is not None and pts.get("val"):
                    spc[key] = int(pts.get("val")) / 100 * pt_px
        align = str(p.alignment or "").split(".")[-1].split(" ")[0].lower()
        lay = _para_layout(sources, pPr, level, k)
        if not any((r.get("t") or "").strip() for r in runs):
            lay["bullet"] = ""                      # 空段不画项目符号（PowerPoint 也不画）
        paras.append({"runs": runs, "align": {"center": "center", "right": "right"}.get(align, "left"),
                      "spc": spc, **lay})
    it["paras"] = paras
    it["kind"] = kind
    it["fit"] = fit
    it["ins"] = ins
    it["wrap"] = wrap
    anchor = body_attr("anchor")
    # 没写：普通形状默认居中、文本框和占位符默认靠上
    if anchor is None and not getattr(sh, "is_placeholder", False) and \
            sh._element.find(f"{_P}nvSpPr/{_P}cNvSpPr[@txBox='1']") is None and style is not None:
        anchor = "ctr"
    it["valign"] = {"ctr": "center", "b": "flex-end"}.get(anchor or "t", "flex-start")


def _first_shadow(v: str) -> str:
    """多个阴影里的第一个（按顶层逗号切：rgba(…) 里的逗号不算）。"""
    depth = 0
    for i, ch in enumerate(v):
        depth += ch == "("
        depth -= ch == ")"
        if ch == "," and depth == 0:
            return v[:i]
    return v


def _shape_css(it: dict) -> str:
    """形状轮廓里能用 border-radius 表达的（椭圆、圆角矩形）。"""
    return f"border-radius:{it['radius']};" if it.get("radius") else ""


def _page_html(spec: dict, n: int) -> str:
    e = _html.escape
    parts = []
    for d in spec["deco"]:
        b = d["box"]
        style = f"left:{b['x']:.1f}px;top:{b['y']:.1f}px;width:{b['w']:.1f}px;height:{b['h']:.1f}px;opacity:.55;"
        if d.get("img"):
            parts.append(f'<img class="d" style="{style}object-fit:fill" src="{d["img"]}">')
        else:
            parts.append(f'<div class="d" style="{style}{_shape_css(d)}background:{d["fill"]}"></div>')
    for it in spec["shapes"]:
        b = it["box"]
        style = f"left:{b['x']:.1f}px;top:{b['y']:.1f}px;width:{max(b['w'], 2):.1f}px;height:{max(b['h'], 2):.1f}px;"
        inner = ""
        if it["type"] == "picture" and not it.get("img"):
            # WMF / EMF：Office 模板里的 logo 常是这两种，Pillow 在 macOS / Linux 上解不开。
            # 不画就等于告诉模型这里是空的——画个占位框，写明是什么
            style += "background:repeating-linear-gradient(45deg,#E2E8F0 0 6px,#F8FAFC 6px 12px);"
            inner = f'<div class="ph">🖼 图片（{e(it.get("fmt") or "?")}，无法预览）</div>'
        elif it["type"] == "picture" and it.get("img"):
            style += _shape_css(it)
            if it.get("shadow"):
                style += f"box-shadow:{it['shadow']};"
            cl, ct, cr, cb = it.get("crop") or (0, 0, 0, 0)
            vw, vh = max(1e-3, 1 - cl - cr), max(1e-3, 1 - ct - cb)
            inner = (f'<img src="{it["img"]}" style="position:absolute;left:{-cl / vw * 100:.2f}%;top:{-ct / vh * 100:.2f}%;'
                     f'width:{100 / vw:.2f}%;height:{100 / vh:.2f}%">')
        elif it["type"] == "table":
            rows = "".join("<tr>" + "".join(f"<td>{e(c[:24])}</td>" for c in r) + "</tr>" for r in it.get("rows", [])[:12])
            inner = f'<table>{rows}</table>'
        elif it["type"] in ("chart", "object"):
            style += "background:#F1F5F9;"
            icon = "📊" if it["type"] == "chart" else "🧩"
            inner = f'<div class="ph">{icon} {e(it.get("label", "图表"))}</div>'
        else:
            if it.get("clip"):
                # 三角、箭头、星形……：底色画在一层裁成那个形状的衬底上，#编号和文字不被裁掉
                layer = f"background:{it['fill']};" if it.get("fill") else (
                    f"background:{it['line']};opacity:.35;" if it.get("line") else "")
                if it.get("shadow"):
                    layer += f"filter:drop-shadow({_first_shadow(it['shadow'])});"
                if layer:
                    inner += f'<i class="bgl" style="{layer}clip-path:{it["clip"]}"></i>'
            else:
                style += _shape_css(it)
                if it.get("fill"):
                    style += f"background:{it['fill']};"
                shadows = ([f"inset 0 0 0 1px {it['line']}"] if it.get("line") else []) + (
                    [it["shadow"]] if it.get("shadow") else [])
                if shadows:
                    style += f"box-shadow:{','.join(shadows)};"
            warped = warp_svg(it, max(b["w"], 2), max(b["h"], 2)) if it.get("warp") and it.get("paras") else None
            if warped:
                inner += warped
            elif it.get("paras"):
                ps = []
                for p in it["paras"]:
                    rs = "".join(
                        f'<span style="font-size:{r["px"]:.1f}px;{"font-weight:700;" if r["b"] else ""}'
                        f'{"font-style:italic;" if r["i"] else ""}{"color:" + r["c"] + ";" if r["c"] else ""}'
                        f'{"font-family:" + e(r["f"] + "," + FONT_FALLBACK) + ";" if r.get("f") else ""}{r.get("fx") or ""}">{e(r["t"])}</span>'
                        for r in p["runs"]
                    ) or "&nbsp;"
                    sp = p.get("spc") or {}
                    first_px = p["runs"][0]["px"] if p.get("runs") else 16
                    bullet = (f'<span class="bu" style="font-size:{first_px:.1f}px">{e(p["bullet"])}</span>'
                              if p.get("bullet") else "")
                    lh = (f"line-height:{sp['line_px']:.1f}px;" if sp.get("line_px")
                          else (f"line-height:{sp['line_mul']:.2f};" if sp.get("line_mul") else ""))
                    ps.append(
                        f'<p style="font-size:{first_px:.1f}px;{lh}text-align:{p["align"]};margin:{sp.get("before", 0):.1f}px 0 {sp.get("after", 0):.1f}px;'
                        f'padding-left:{p.get("mar", 0):.1f}px;text-indent:{p.get("ind", 0):.1f}px">{bullet}{rs}</p>')
                ins = it.get("ins") or {}
                pad = f"padding:{ins.get('t', 3):.1f}px {ins.get('r', 6):.1f}px {ins.get('b', 3):.1f}px {ins.get('l', 6):.1f}px;"
                cls = "tx" if it.get("wrap", True) else "tx nw"     # 不换行的框：字往右边伸出去，不是往下
                inner += (f'<div class="{cls}" style="justify-content:{it.get("valign", "flex-start")};{pad}">'
                          f'{"".join(ps)}</div>')
        tf = []
        if it.get("rot"):
            tf.append(f"rotate({it['rot']:.1f}deg)")
        if it.get("flip") and it["type"] == "picture":
            fh, fv = it["flip"]
            tf.append(f"scale({-1 if fh else 1},{-1 if fv else 1})")
        if tf:
            style += f"transform:{' '.join(tf)};"
        if it.get("fit") == "grow":
            # 「根据文字调整形状大小」：PowerPoint 里框会长高，示意图也让它长，压没压到下面一眼能看出
            style = style.replace(f"height:{max(b['h'], 2):.1f}px;", f"min-height:{max(b['h'], 2):.1f}px;") + "overflow:visible;"
        attrs = f' data-id="{it["id"]}"'
        has_text = any((r.get("t") or "").strip() for p in it.get("paras") or [] for r in p["runs"])
        if has_text:
            attrs += f' data-fit="{it.get("fit", "none")}"'
        parts.append(f'<div class="s" style="{style}"{attrs}>{inner}<b class="id">#{it["id"]}</b></div>')
    grid = "".join(
        f'<div class="gx" style="left:{i * 10}%"><i>{i * 10}</i></div><div class="gy" style="top:{i * 10}%"><i>{i * 10}</i></div>'
        for i in range(1, 10)
    )
    return f"""<section class="page" style="width:{spec['w']}px;height:{spec['h']:.0f}px;background:{spec['bg'] or '#fff'}">
{''.join(parts)}{grid}<div class="tag">第 {n} 页 · 示意图（位置大小准确；字体、颜色、特效为近似）</div></section>"""


_CSS = """
*{box-sizing:border-box;margin:0;padding:0}
body{background:#94A3B8;font-family:"Microsoft YaHei","PingFang SC","Noto Sans CJK SC",sans-serif;color:#1F2937}
.page{position:relative;overflow:hidden}
.d,.s{position:absolute}
.s{outline:1px dashed rgba(79,70,229,.55);overflow:hidden}\n.s.ov{outline:2px solid #DC2626}
.tx{display:flex;flex-direction:column;width:100%;height:100%;line-height:1.2}
.tx p{white-space:pre-wrap;word-break:break-word}
.bu{display:inline-block;min-width:1em}
.tx.nw p{white-space:pre}
.bgl{position:absolute;inset:0;z-index:0}
.s>.tx{position:relative;z-index:1}
.ph{display:flex;align-items:center;justify-content:center;height:100%;font-size:13px;color:#475569;text-align:center;padding:4px}
table{border-collapse:collapse;width:100%;height:100%;font-size:11px}
td{border:1px solid #CBD5E1;padding:1px 3px}
.id{position:absolute;left:0;top:0;background:#4F46E5;color:#fff;font:700 11px/1.3 sans-serif;padding:0 4px;border-radius:0 0 4px 0;z-index:5}
.gx,.gy{position:absolute;pointer-events:none;border-color:rgba(239,68,68,.22);border-style:solid;border-width:0;z-index:4}
.gx{top:0;bottom:0;border-left-width:1px}.gy{left:0;right:0;border-top-width:1px}
.gx i,.gy i{position:absolute;font:10px sans-serif;color:rgba(220,38,38,.75);font-style:normal}
.gx i{top:1px;left:2px}.gy i{left:2px;top:1px}
.tag{position:absolute;right:4px;bottom:3px;font:11px sans-serif;color:#64748B;background:rgba(255,255,255,.8);padding:0 4px;z-index:6}
"""


def shape_table(prs, slide, n: int) -> str:
    """文字版：每个形状的编号 / 类型 / 位置大小（占页面的百分比）/ 文字开头。"""
    spec = slide_spec(prs, slide)
    lines = [f"第 {n} 页（左/上/宽/高，占页面的百分比）："]
    names = {"picture": "图片", "table": "表格", "chart": "图表", "shape": "形状", "object": "SmartArt/嵌入对象"}
    for it in spec["shapes"]:
        l, t, w, h = it["box"]["pct"]
        text = ""
        if it.get("paras"):
            text = "".join(r["t"] for p in it["paras"] for r in p["runs"]).strip()
        kind = "文本框" if text and it["type"] == "shape" else names[it["type"]]
        extra = ""
        if it.get("warp"):
            arc = WARP_ARCS.get(it["warp"])
            extra += (f"（艺术字{WARP_NAMES[arc]}，示意图沿弧画）" if arc
                      else f"（艺术字变形 {it['warp']}，示意图按平直文字画）")
        if it.get("prst") and it["prst"] not in ("rect", "") and it["type"] == "shape":
            extra += f"〔{it['prst']}〕"
        if it.get("rot"):
            extra += f"〔旋转 {it['rot']:.0f}°〕"
        lines.append(f"  #{it['id']} {kind} 左 {l:.0f} 上 {t:.0f} 宽 {w:.0f} 高 {h:.0f}"
                     + (f"「{text[:24]}」" if text else "") + extra)
    return "\n".join(lines)


# 字比框大：按继承链算出的字号排出来，内容高（或不换行时的宽）超过框。标红框，报回去。
# 自动缩字号（normAutofit）的框 PowerPoint 会自己缩，单独说；自动长高（spAutoFit）的不算。
_OVERFLOW_JS = r"""
() => [...document.querySelectorAll('.s[data-fit]')].flatMap(s => {
  const tx = s.querySelector('.tx');
  if (!tx) return [];
  if (s.dataset.fit === 'grow') {
    // 自动长高的框：不算溢出，但长出去多少要说——它会压到下面的东西
    const h0 = parseFloat(s.style.minHeight) || 0, h1 = s.getBoundingClientRect().height;
    return h1 > h0 + 4 ? [{id: Number(s.dataset.id), fit: 'grow', pct: Math.round(100 * h1 / Math.max(1, h0)),
                           bottom: Math.round(100 * s.getBoundingClientRect().bottom / document.querySelector('.page').clientHeight)}] : [];
  }
  // 容差 5%：字体是近似的（雅黑 vs 苹方），差这么一点不值得让模型去删字
  const over = tx.scrollHeight - tx.clientHeight, wide = tx.scrollWidth - tx.clientWidth;
  if (over <= Math.max(2, tx.clientHeight * 0.05) && wide <= Math.max(2, tx.clientWidth * 0.05)) return [];
  s.classList.add('ov');
  return [{id: Number(s.dataset.id), fit: s.dataset.fit,
           pct: Math.round(100 * tx.scrollHeight / Math.max(1, tx.clientHeight)), wide: wide > 2}];
})
"""


# 艺术字弯曲变形（bodyPr/prstTxWarp）：只还原沿弧排字的几种——拱形、圆形是企业稿里最常见的
# （印章、徽标、封面标题），用 SVG textPath 沿椭圆弧排；波浪、膨胀这类要逐字变形的照旧按平直画
# 并说出来，不假装画对了。
WARP_ARCS = {
    "textArchUp": "up", "textArchUpPour": "up", "textArchDown": "down", "textArchDownPour": "down",
    "textCircle": "circle", "textCirclePour": "circle",
}
WARP_NAMES = {"up": "上拱形", "down": "下拱形", "circle": "圆形"}


def warp_svg(it: dict, w: float, h: float, s: float = 1.0, uid: str = "") -> str | None:
    """沿弧排字的艺术字 → 一段内联 SVG（铺满 w×h 的框）。认不出的变形返回 None。

    所有段落并成一行（PowerPoint 的拱形字本来就是一行）；字号 / 颜色 / 粗斜体 / 字体逐 run 保留。
    基线就是弧线：上拱形和圆形的字头朝外，所以弧线往里收一个字高，字才不出框；下拱形字头朝里。"""
    kind = WARP_ARCS.get(it.get("warp") or "")
    runs = [r for p in it.get("paras") or [] for r in p.get("runs") or [] if (r.get("t") or "").strip()]
    if not kind or not runs:
        return None
    fs = max(r["px"] for r in runs) * s
    cx, cy = w / 2, h / 2
    # PowerPoint 的拱形沿框内切椭圆的上 / 下半圈走、并把字铺满整条弧（字距拉开），所以弧线过框的
    # 水平中线，textLength 取弧长的 90%（两端留一点，不贴边）
    if kind == "circle":
        r = max(4.0, min(w, h) / 2 - fs)
        d = f"M{cx:.1f},{cy + r:.1f} A{r:.1f},{r:.1f} 0 1,1 {cx:.1f},{cy - r:.1f} A{r:.1f},{r:.1f} 0 1,1 {cx:.1f},{cy + r:.1f}"
        length = 2 * math.pi * r
    else:
        up = kind == "up"
        rx = max(4.0, w / 2 - fs * 0.5)
        ry = max(4.0, h / 2 - (fs * 0.95 if up else fs * 0.2))
        d = f"M{cx - rx:.1f},{cy:.1f} A{rx:.1f},{ry:.1f} 0 0,{1 if up else 0} {cx + rx:.1f},{cy:.1f}"
        length = math.pi * (3 * (rx + ry) - math.sqrt((3 * rx + ry) * (rx + 3 * ry))) / 2   # 半个椭圆周长
    pid = f"nxw{uid or it.get('id', '')}"
    spans = []
    for r in runs:
        st = f"font-size:{r['px'] * s:.1f}px;"
        if r.get("b"):
            st += "font-weight:700;"
        if r.get("i"):
            st += "font-style:italic;"
        if r.get("f"):
            st += f"font-family:{r['f']},{FONT_FALLBACK};"
        fill = (r.get("grad") or [[None]])[0][0] if r.get("grad") else r.get("c")
        spans.append(f'<tspan style="{_html.escape(st)}" fill="{_html.escape(fill or "#1F2937")}">'
                     f'{_html.escape(r["t"].replace(chr(10), " "))}</tspan>')
    return (f'<svg class="warp" width="{w:.1f}" height="{h:.1f}" viewBox="0 0 {w:.1f} {h:.1f}" '
            f'style="position:absolute;left:0;top:0;overflow:visible">'
            f'<path id="{pid}" d="{d}" fill="none"/>'
            f'<text text-anchor="middle"><textPath href="#{pid}" startOffset="50%" textLength="{length * 0.9:.1f}" '
            f'lengthAdjust="spacing">{"".join(spans)}</textPath></text></svg>')


def _overflow_cause(it: dict | None, pt_px: float) -> str:
    """能机械说清的溢出原因。真跑时模型把大数字拆成两行、第二行改成 12 磅，框还是放不下——
    两段都继承了原来那个 45 磅的**固定行距**，字号变小行距不跟着变。模型看着红框反复缩字号、
    挪框，最后跟用户说「放得下了」。原因说出来，它就知道该动的是行距。"""
    if not it:
        return ""
    worst = None
    for p in it.get("paras") or []:
        lp = (p.get("spc") or {}).get("line_px")
        runs = [r for r in p["runs"] if (r.get("t") or "").strip()]
        if not lp or not runs:
            continue
        big = max(r["px"] for r in runs)
        if lp > big * 1.6 and (worst is None or lp / big > worst[0]):
            worst = (lp / big, lp / pt_px, big / pt_px)
    if worst:
        return (f"段落行距固定为 {worst[1]:.0f} 磅（原稿设定），比 {worst[2]:.0f} 磅的字高出很多——字号改小行距不跟着变，"
                "用 set_style 的 line_spacing（如 1.0）改成按倍数")
    return ""


def format_overflow(overflow: dict) -> str:
    """示意图量出的溢出，给模型看的一段。"""
    lines = []
    for n in sorted(overflow):
        for o in overflow[n]:
            if o["fit"] == "grow":
                lines.append(f"  - 第 {n} 页 #{o['id']}：这个框会随文字自动长高（约原来的 {o['pct']}%，底边到页面 {o['bottom']}% 处）"
                             + ("，超出页面了" if o["bottom"] > 100 else "，看一眼有没有压到下面的东西"))
            elif o["fit"] == "shrink":
                lines.append(f"  - 第 {n} 页 #{o['id']}：字比框多（约 {o['pct']}%），这个框设了「溢出时缩小字号」，"
                             "PowerPoint 会自动缩字——能接受就不用管，缩得太小就删字或把框放大")
            else:
                what = "一行放不下（不换行的框）" if o.get("wide") else f"内容高度约是框的 {o['pct']}%"
                fix = o.get("cause") or "删字、调小字号或用 set_geometry 放大框"
                lines.append(f"  - 第 {n} 页 #{o['id']}：文字可能撑出框（{what}）——{fix}")
    if not lines:
        return ""
    return ("🟥 按继承字号估算，下面这些文本框可能放不下（图上红框；字体按雅黑/苹方近似，差一两行时以 PowerPoint 为准）：\n"
            + "\n".join(lines)
            + "\n  量出来还放不下的，别跟用户说「放得下 / 不会重叠」：要么接着改到不报，要么如实说明哪个框可能溢出。")


async def render(raw: bytes, pages: list[int] | None = None) -> tuple[list[tuple[int, bytes]], str, int, dict]:
    """渲染示意图。返回 ([(页码, png)], 形状文字表, 总页数, {页码: [溢出的文本框]})。"""
    from .pptx_import_service import open_presentation

    prs = open_presentation(raw)
    slides = list(prs.slides)
    total = len(slides)
    wanted = sorted({p for p in (pages or range(1, total + 1)) if 1 <= p <= total})[:MAX_PAGES]
    if not wanted:
        return [], "", total, {}
    overflow: dict[int, list] = {}
    pt_px = CANVAS_W / (int(prs.slide_width) / 12700)
    specs = [(n, slide_spec(prs, slides[n - 1])) for n in wanted]
    text = "\n".join(shape_table(prs, slides[n - 1], n) for n in wanted)
    try:
        from playwright.async_api import async_playwright
    except ImportError as exc:
        raise PreviewUnavailable("示意图不可用：未安装 playwright") from exc
    from ._absent import _render_sem

    async def _shoot():
        async with async_playwright() as p:
            from ._absent import _child_env

            # env 只给最小集合：同 browser_live_service 那条教训——继承应用进程的整份环境时，
            # Chromium 在解码 PNG 时崩（这里每张图都是 PNG data URI），而同样的代码单独跑没事
            browser = await p.chromium.launch(
                headless=True, args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"], env=_child_env(),
            )
            try:
                # ⚠️ 一页一个文档、视口正好一页大，截整个视口。第一版把几页排成一个长文档
                # 再逐个元素截图：元素截图要先滚动到视口里，在服务进程里（完整 app 下，
                # 单独起的 uvicorn 没事）五页一起截必然 "Target crashed"。不滚动就不崩。
                page = await browser.new_page(viewport={"width": CANVAS_W, "height": 540})
                out = []
                for n, sp in specs:
                    await page.set_viewport_size({"width": CANVAS_W, "height": int(round(sp["h"]))})
                    await page.set_content(
                        f"<!doctype html><html><head><meta charset='utf-8'><style>{_CSS}</style></head>"
                        f"<body style='background:#fff'>{_page_html(sp, n)}</body></html>",
                        wait_until="load",
                    )
                    try:
                        await page.evaluate("document.fonts && document.fonts.ready")
                    except Exception:
                        pass
                    ov = await page.evaluate(_OVERFLOW_JS)
                    by_id = {it["id"]: it for it in sp["shapes"]}
                    for o in ov:
                        o["cause"] = _overflow_cause(by_id.get(o["id"]), pt_px)
                    overflow[n] = ov
                    out.append((n, await page.screenshot()))
                return out
            finally:
                await browser.close()

    try:
        async with _render_sem:
            shots = await asyncio.wait_for(_shoot(), timeout=_RENDER_TIMEOUT_S)
    except PreviewUnavailable:
        raise
    except Exception as exc:
        if "Executable doesn't exist" in str(exc):
            raise PreviewUnavailable("示意图不可用：Chromium 未安装") from exc
        raise
    return shots, text, total, overflow
