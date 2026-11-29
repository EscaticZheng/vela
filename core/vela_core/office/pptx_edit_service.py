"""在用户上传的 .pptx 原件上改：文字、表格、图表数据、备注、删页、调页序。

和「根据文档做演示稿」是两件事：那条路是平台自己排版、导出；这条路改的是**别人做好
的稿子**，用户最在意的是版式、字体、配色、动画一点不动。所以只动内容，不碰样式：

- 文字替换在 run 上做，替换进来的字继承它所在那一段原来的格式（字号、颜色、加粗）。
- 表格单元格、图表数据同理：只换值。图表用 ``chart.replace_data``，系列颜色照旧。
- 删页 / 调页序只动 ``sldIdLst``，版式与母版原样。

定位靠 ``read_file`` 给出的 ``[#编号]``（python-pptx 的 shape_id，页内唯一，保存后
不变）。页码一律指**这次调用之前**的页码：一次调用里先删第 2 页再改第 5 页，第 5
页说的还是原来那一页——模型不必替平台算删页之后的偏移。

best-effort，同 edit_file_multi：能落地的落地，落不了的逐条报回来。任何一条落地了
才写盘；写盘前存二进制快照（``write_file_bytes(snapshot=True)``），可以回滚。
"""
from __future__ import annotations

import io
import logging
from typing import Callable

logger = logging.getLogger(__name__)

MAX_OPS = 40
# 替换后文字比原来长这么多，就提醒可能撑出文本框：pptx 的排版在 PowerPoint 里才发生，
# 平台量不出来。
_GROW_WARN = 1.3


class PptxEditError(ValueError):
    """整次调用都做不了（文件打不开、参数形状不对）。"""


def _all_shapes(shapes):
    from pptx.enum.shapes import MSO_SHAPE_TYPE

    for sh in shapes:
        yield sh
        try:
            if sh.shape_type == MSO_SHAPE_TYPE.GROUP:
                yield from _all_shapes(sh.shapes)
        except Exception:
            continue


def _find_shape(slide, shape_id):
    try:
        sid = int(str(shape_id).lstrip("#"))
    except (TypeError, ValueError):
        return None
    for sh in _all_shapes(slide.shapes):
        if sh.shape_id == sid:
            return sh
    return None


def _text_frames(sh):
    """一个形状里所有可替换文字的地方：文本框本身，或表格的每个单元格。"""
    if getattr(sh, "has_text_frame", False) and sh.has_text_frame:
        yield sh.text_frame
    if getattr(sh, "has_table", False) and sh.has_table:
        for row in sh.table.rows:
            for cell in row.cells:
                yield cell.text_frame


def replace_in_paragraph(p, find: str, repl: str) -> int:
    """在一段里把 find 换成 repl，返回替换次数。

    一段话在 XML 里常被切成好几个 run（改过格式、拼写检查、输入法都会切），`find`
    跨 run 是常态。整段替换进一个 run 会丢格式：「订单增长 **158%**」里把「长 158%」
    换成「长 160%」，新数字落进前面那个不加粗的 run，红色加粗就没了。

    所以只改**真正不同的那几个字**：`find` 和 `repl` 逐字对齐（SequenceMatcher），
    每一小段改动落在它原来所在的 run 里——158→160 留在加粗 run，Q3→第三季度 留在
    它自己的 run。结果文字与整段替换逐字相同，只是格式跟着原位走。
    按匹配从后往前、每个匹配内按改动从后往前，前面的偏移不受影响。
    """
    import difflib

    runs = list(p.runs)
    if not runs or not find:
        return 0
    texts = [r.text for r in runs]
    full = "".join(texts)
    starts = []
    i = full.find(find)
    while i >= 0:
        starts.append(i)
        i = full.find(find, i + len(find))
    if not starts:
        return 0
    opcodes = [op for op in difflib.SequenceMatcher(None, find, repl, autojunk=False).get_opcodes() if op[0] != "equal"]
    for a in reversed(starts):
        for _tag, i1, i2, j1, j2 in reversed(opcodes):
            _splice(texts, a + i1, a + i2, repl[j1:j2])
    for r, t in zip(runs, texts):
        if r.text != t:
            r.text = t
    return len(starts)


def _splice(texts: list[str], lo: int, hi: int, new: str) -> None:
    """把拼接后全段的 [lo, hi) 换成 new：new 进入 lo 所在的 run，其余 run 里被覆盖的部分删掉。

    纯插入（lo == hi）放进前一个字所在的 run——接着上文写，继承上文的格式。
    """
    off = 0
    placed = False
    for k, t in enumerate(texts):
        a, b = off, off + len(t)
        off = b
        if lo == hi:
            # 插入点：落在 (a, b] 里的那个 run；段首插入落进第一个非空 run
            if (a < lo <= b) or (lo == 0 and a == 0 and t):
                texts[k] = t[: lo - a] + new + t[lo - a:]
                return
            continue
        if b <= lo or a >= hi:
            continue
        cut_lo, cut_hi = max(lo, a) - a, min(hi, b) - a
        if not placed:
            texts[k] = t[:cut_lo] + new + t[cut_hi:]
            placed = True
        else:
            texts[k] = t[:cut_lo] + t[cut_hi:]
    if lo == hi and not placed and texts:
        texts[-1] += new


def _set_paragraphs(tf, lines: list[str]) -> None:
    """整框换成这几段：每段沿用原来对应那一段的格式，多出来的段沿用最后一段的格式。"""
    import copy

    paras = list(tf.paragraphs)
    template = paras[-1]._p
    for idx, line in enumerate(lines):
        if idx < len(paras):
            p = paras[idx]
        else:
            new_p = copy.deepcopy(template)
            tf._txBody.append(new_p)
            p = tf.paragraphs[-1]
        runs = list(p.runs)
        if runs:
            runs[0].text = line
            for r in runs[1:]:
                r._r.getparent().remove(r._r)
        else:
            p.add_run().text = line
    for p in list(tf.paragraphs)[len(lines):]:
        p._p.getparent().remove(p._p)


def _text_len(sh) -> int:
    return sum(len(tf.text) for tf in _text_frames(sh))


_OPS = ("replace_text / set_text / set_cell / set_chart_data / set_notes / replace_image / set_style / replace_color / "
        "delete_shape / set_geometry / set_shape_type / set_animation / set_transition / add_text / add_image / add_chart / "
        "duplicate_slide / add_slide / delete_slides / reorder")


def apply_ops(
    raw: bytes, ops: list[dict], load_file: Callable[[str], bytes | None] | None = None,
) -> tuple[bytes | None, dict]:
    """执行一组编辑。返回 (新字节或 None, 报告)；报告 ``{done:[…], failed:[…], warnings:[…]}``。

    没有任何一条落地时返回 None——不写盘，免得存一份和原来一样的快照。
    ``load_file(工作区路径) -> bytes``：replace_image 取新图片用（调用方负责作用域）。

    页的引用：原页码（整数，一律指这次调用之前）或 duplicate_slide 起的临时名（如 "n1"）。
    """
    from .pptx_import_service import open_presentation

    if not isinstance(ops, list) or not ops:
        raise PptxEditError("ops 应该是非空数组")
    if len(ops) > MAX_OPS:
        raise PptxEditError(f"一次最多 {MAX_OPS} 条编辑，分几次调用")
    try:
        prs = open_presentation(raw)
    except Exception as exc:
        raise PptxEditError(f"文件打不开（{type(exc).__name__}）：不是有效的 PowerPoint 文件") from exc

    slides = list(prs.slides)          # 原始页码 → 页对象，整个调用期间不变
    n = len(slides)
    new_slides: dict[str, object] = {}         # 临时名 → 新页（复制出来的）
    new_anchor: dict[str, object] = {}         # 临时名 → 放在哪一页后面（原页码或临时名）
    report = {"done": [], "failed": [], "warnings": []}

    def slide_at(ref):
        if isinstance(ref, str) and ref in new_slides:
            return new_slides[ref]
        try:
            k = int(ref)
        except (TypeError, ValueError):
            return None
        return slides[k - 1] if 1 <= k <= n else None

    def label(ref):
        return f"新页 {ref}" if isinstance(ref, str) and ref in new_slides else f"第 {ref} 页"

    def fail(i, op, msg):
        report["failed"].append(f"第 {i} 条（{op.get('op', '?')}）：{msg}")

    def shape_of(op, slide, pred=None, what="形状"):
        sh = _find_shape(slide, op.get("shape")) if slide is not None else None
        if sh is None:
            raise ValueError(f"{label(op.get('slide'))}没有 #{op.get('shape')}（先 read_file 核对编号）")
        if pred is not None and not pred(sh):
            raise ValueError(f"#{sh.shape_id} 不是{what}")
        return sh

    structural: list[tuple[int, dict]] = []
    touched: list = []
    for i, op in enumerate(ops, start=1):
        if not isinstance(op, dict):
            fail(i, {}, "每一条应该是对象")
            continue
        kind = op.get("op")
        if kind in ("delete_slides", "reorder"):
            structural.append((i, op))       # 页结构最后动：内容编辑按原页码定位
            continue
        slide = slide_at(op.get("slide")) if "slide" in op else None
        if "slide" in op and slide is None:
            fail(i, op, f"没有{label(op.get('slide'))}（原稿共 {n} 页；复制出来的页要用 duplicate_slide 里起的 id）")
            continue
        done_before = len(report["done"])
        try:
            if kind == "replace_text":
                find, repl = str(op.get("find") or ""), str(op.get("replace") if op.get("replace") is not None else "")
                if not find:
                    fail(i, op, "find 不能为空")
                    continue
                if "\n" in find:
                    fail(i, op, "find 不能跨段（含换行）；按段分成几条 replace_text，或用 set_text 整框改写")
                    continue
                targets = [slide] if slide is not None else slides + list(new_slides.values())
                count, grown, notes_hits = 0, [], 0
                for sl in targets:
                    if "shape" in op:
                        sh = _find_shape(sl, op["shape"])
                        if sh is None:
                            continue
                        shapes = [sh]
                    else:
                        shapes = list(_all_shapes(sl.shapes))
                    for sh in shapes:
                        before = _text_len(sh)
                        c = sum(replace_in_paragraph(p, find, repl) for tf in _text_frames(sh) for p in tf.paragraphs)
                        if c and before and _text_len(sh) > before * _GROW_WARN and _text_len(sh) - before > 6:
                            grown.append(f"#{sh.shape_id}")
                        if c:
                            touched.append(sl)
                        count += c
                    # 没点名形状 = 「这一页 / 整份文件里的这句话」，演讲备注也算——用户说「相关数字
                    # 都跟着改」时备注里的旧数字同样是错的（真跑时模型只好再逐页 set_notes 一遍）
                    if "shape" not in op and sl.has_notes_slide:
                        notes_c = sum(replace_in_paragraph(p, find, repl)
                                      for p in sl.notes_slide.notes_text_frame.paragraphs)
                        count += notes_c
                        notes_hits += notes_c
                if not count:
                    where = label(op["slide"]) if slide is not None else "整份文件"
                    where += f" #{op['shape']}" if "shape" in op else ""
                    fail(i, op, f"{where}里没找到「{find[:40]}」（逐字匹配，先 read_file 核对原文；可能已经改过了）")
                    continue
                report["done"].append(f"替换「{find[:30]}」→「{repl[:30]}」{count} 处"
                                      + (f"（其中备注 {notes_hits} 处）" if notes_hits else ""))
                if grown:
                    report["warnings"].append(f"{'、'.join(grown)} 的文字变长了不少，可能撑出文本框，请用户在 PowerPoint 里看一眼")
            elif kind == "set_text":
                sh = shape_of(op, slide, lambda x: getattr(x, "has_text_frame", False) and x.has_text_frame, "文本框")
                lines = op.get("paragraphs")
                if isinstance(lines, str):
                    lines = lines.split("\n")
                if not isinstance(lines, list) or not lines:
                    fail(i, op, "paragraphs 应该是非空数组，每项一段")
                    continue
                before = _text_len(sh)
                _set_paragraphs(sh.text_frame, [str(x) for x in lines])
                report["done"].append(f"{label(op['slide'])} #{sh.shape_id} 改写为 {len(lines)} 段")
                if before and _text_len(sh) > before * _GROW_WARN and _text_len(sh) - before > 6:
                    report["warnings"].append(f"{label(op['slide'])} #{sh.shape_id} 的文字变长了不少，可能撑出文本框")
            elif kind == "set_cell":
                sh = shape_of(op, slide, lambda x: getattr(x, "has_table", False) and x.has_table, "表格")
                rows, cols = len(sh.table.rows), len(sh.table.columns)
                r, c = int(op.get("row", 0)), int(op.get("col", 0))
                if not (1 <= r <= rows and 1 <= c <= cols):
                    fail(i, op, f"表格是 {rows} 行 × {cols} 列，没有第 {r} 行第 {c} 列（从 1 数，表头是第 1 行）")
                    continue
                cell = sh.table.cell(r - 1, c - 1)
                old = cell.text
                _set_paragraphs(cell.text_frame, str(op.get("text", "")).split("\n"))
                report["done"].append(f"{label(op['slide'])}表格 #{sh.shape_id} ({r},{c})：「{old[:20]}」→「{str(op.get('text', ''))[:20]}」")
            elif kind == "set_chart_data":
                sh = shape_of(op, slide, lambda x: getattr(x, "has_chart", False) and x.has_chart, "图表")
                _replace_chart_data(sh.chart, op)
                report["done"].append(f"{label(op['slide'])}图表 #{sh.shape_id} 换了数据")
            elif kind == "set_notes":
                if slide is None:
                    fail(i, op, "要给 slide")
                    continue
                slide.notes_slide.notes_text_frame.text = str(op.get("text", ""))
                report["done"].append(f"{label(op['slide'])}备注已改写")
            elif kind == "replace_image":
                sh = shape_of(op, slide, _is_picture, "图片")
                src = str(op.get("src") or "").strip()
                data = load_file(src) if (src and load_file) else None
                if not data:
                    fail(i, op, f"src「{src}」读不到：要写工作区里图片的路径（先 list_directory 确认真名）")
                    continue
                how = _replace_picture(slide, sh, data)
                report["done"].append(f"{label(op['slide'])}图片 #{sh.shape_id} 换成 {src}（{how}）")
            elif kind == "set_style":
                sh = shape_of(op, slide)
                report["done"].append(f"{label(op['slide'])} #{sh.shape_id} " + _set_style(sh, op))
            elif kind == "delete_shape":
                sh = shape_of(op, slide)
                _delete_shape(slide, sh)
                report["done"].append(f"{label(op['slide'])}删掉了 #{sh.shape_id}")
            elif kind == "replace_color":
                cmap = _color_map(op.get("map"))
                targets = [slide] if slide is not None else slides + list(new_slides.values())
                hits = sum(_recolor_slide(sl, cmap) for sl in targets)
                if op.get("include_master"):
                    seen = set()
                    for sl in targets:
                        for part_el in (sl.slide_layout._element, sl.slide_layout.slide_master._element):
                            if id(part_el) not in seen:
                                seen.add(id(part_el))
                                hits += _recolor_element(part_el, cmap)
                if not hits:
                    fail(i, op, "一处都没换：这些颜色在" + (label(op["slide"]) if slide is not None else "稿子里")
                         + "没出现（read_file 开头列了稿子用到的颜色；母版上的要加 include_master）")
                    continue
                report["done"].append("换色 " + "、".join(f"#{a}→#{b}" for a, b in cmap.items()) + f"：{hits} 处")
            elif kind == "set_geometry":
                sh = shape_of(op, slide)
                report["done"].append(f"{label(op['slide'])} #{sh.shape_id} " + _set_geometry(prs, sh, op))
            elif kind == "set_shape_type":
                sh = shape_of(op, slide)
                report["done"].append(f"{label(op['slide'])} #{sh.shape_id} " + _set_shape_type(sh, op))
            elif kind == "set_animation":
                if slide is None:
                    fail(i, op, "要给 slide")
                    continue
                report["done"].append(f"{label(op['slide'])}" + _set_animation(slide, op))
            elif kind == "set_transition":
                targets = [slide] if slide is not None else slides + list(new_slides.values())
                desc = ""
                for sl in targets:
                    desc = _set_transition(sl, op)
                report["done"].append((label(op["slide"]) if slide is not None else f"全部 {len(targets)} 页") + desc)
            elif kind in ("add_text", "add_image", "add_chart"):
                if slide is None:
                    fail(i, op, "要给 slide")
                    continue
                sh = _add_shape(prs, slide, op, load_file)
                report["done"].append(f"{label(op['slide'])}新增{_ADD_NAMES[kind]} #{sh.shape_id}（{_pct_box(prs, sh)}）")
                if _overlaps(prs, slide, sh):
                    report["warnings"].append(
                        f"{label(op['slide'])}新增的 #{sh.shape_id} 和 {'、'.join(_overlaps(prs, slide, sh))} 有重叠——"
                        "如果不是有意叠放，用 view_pptx 看一眼再挪")
            elif kind == "add_slide":
                nid = str(op.get("id") or "").strip()
                if not nid or nid.isdigit() or nid in new_slides:
                    fail(i, op, "要给新页起一个不是数字、这次调用里没用过的 id，如 \"n1\"")
                    continue
                after = op.get("after", n)
                if slide_at(after) is None:
                    fail(i, op, f"after「{after}」不是原页码或已有的新页 id")
                    continue
                layout = _pick_layout(prs, op.get("layout"))
                new = prs.slides.add_slide(layout)
                new_slides[nid] = new
                new_anchor[nid] = after
                phs = "、".join(f"#{ph.shape_id} {_PH_NAMES.get(_ph_kind(ph), '占位符')}" for ph in new.placeholders) or "无占位符"
                report["done"].append(f"新页 {nid}（版式「{layout.name}」，放在{label(after)}之后）：{phs}"
                                      "——占位符用 set_text 填，不用的留空放映时不显示")
            elif kind == "duplicate_slide":
                nid = str(op.get("id") or "").strip()
                if not nid or nid.isdigit() or nid in new_slides:
                    fail(i, op, "要给新页起一个不是数字、这次调用里没用过的 id，如 \"n1\"——后面的编辑用它指这一页")
                    continue
                if slide is None:
                    fail(i, op, "slide 是要复制的那一页")
                    continue
                after = op.get("after", op.get("slide"))
                if slide_at(after) is None:
                    fail(i, op, f"after「{after}」不是原页码或已有的新页 id")
                    continue
                new_slides[nid] = _duplicate_slide(prs, slide)
                new_anchor[nid] = after
                report["done"].append(f"复制{label(op['slide'])} → 新页 {nid}（放在{label(after)}之后，形状编号与原页相同）")
            else:
                fail(i, op, f"不认识的 op，可选：{_OPS}")
        except ValueError as exc:
            fail(i, op, str(exc))
        except Exception as exc:
            logger.info("edit_pptx 第 %s 条失败：%s", i, exc)
            fail(i, op, f"{type(exc).__name__}: {exc}")
        # 版面可能变了的页：改完之后对它们跑一遍溢出检查（备注不影响版面）
        if len(report["done"]) > done_before and kind not in ("set_notes", "set_animation", "set_transition"):
            if slide is not None:
                touched.append(slide)
            elif kind in ("duplicate_slide", "add_slide"):
                touched.append(new_slides[str(op.get("id")).strip()])

    # 页结构：删页 → 排序。原页码 + 新页 id 放在一起排
    deleted: set[int] = set()
    for i, op in structural:
        if op["op"] == "delete_slides":
            nos = op.get("slides")
            if not isinstance(nos, list) or not nos or not all(
                isinstance(slide_at(x), object) and slide_at(x) is not None and str(x).isdigit() for x in nos
            ):
                fail(i, op, f"slides 应该是要删的原页码数组（1-{n}）；这次新复制的页不用删，不复制就是了")
                continue
            if len(deleted | {int(x) for x in nos}) >= n and not new_slides:
                fail(i, op, "不能把所有页都删掉")
                continue
            deleted |= {int(x) for x in nos}
            report["done"].append(f"删除第 {'、'.join(str(int(x)) for x in sorted(set(nos)))} 页")

    keys = _default_order(n, deleted, new_anchor)
    reorders = [(i, op) for i, op in structural if op["op"] == "reorder"]
    for i, op in reorders[-1:]:
        want = [x if isinstance(x, str) and not x.isdigit() else _to_int(x) for x in (op.get("order") or [])]
        if not want or sorted(map(str, want)) != sorted(map(str, keys)):
            fail(i, op, f"order 要把最终保留的每一页恰好列一次（原页码 + 新页 id）：{keys}")
        else:
            keys = want
            report["done"].append("页序调整为 " + " → ".join(map(str, want)))
    for i, op in reorders[:-1]:
        fail(i, op, "一次调用只认最后一条 reorder")

    if deleted or new_slides or reorders:
        _restructure(prs, slides, new_slides, deleted, keys)

    if not report["done"]:
        return None, report
    buf = io.BytesIO()
    prs.save(buf)
    from .pptx_import_service import restore_content_type

    out = restore_content_type(raw, buf.getvalue())      # .pptm 存回去还得是 .pptm（宏原样带着）
    report["slides_after"] = len(keys)
    parts = {id(sl.part) for sl in touched}
    report["touched_pages"] = [k for k, sl in enumerate(prs.slides, start=1) if id(sl.part) in parts]
    if new_slides:
        report["new_positions"] = {k: keys.index(k) + 1 for k in new_slides}
    return out, report


def _to_int(x):
    try:
        return int(x)
    except (TypeError, ValueError):
        return x


def _default_order(n: int, deleted: set[int], anchors: dict) -> list:
    """原页（去掉删掉的）按原顺序；每个新页紧跟在它的锚点后面（锚点被删了就落在锚点原来的位置）。"""
    seq: list = list(range(1, n + 1))
    for nid, after in anchors.items():
        a = after if after in seq else _to_int(after)
        pos = seq.index(a) + 1 if a in seq else len(seq)
        # 同一个锚点后面已经挂了别的新页：排在它们之后，保持创建顺序
        while pos < len(seq) and isinstance(seq[pos], str) and anchors.get(seq[pos]) == after:
            pos += 1
        seq.insert(pos, nid)
    return [k for k in seq if not (isinstance(k, int) and k in deleted)]


def _is_picture(sh) -> bool:
    from pptx.enum.shapes import MSO_SHAPE_TYPE

    try:
        return sh.shape_type == MSO_SHAPE_TYPE.PICTURE or (
            getattr(sh, "is_placeholder", False) and hasattr(sh, "image")
        )
    except Exception:
        return False


def _replace_picture(slide, sh, data: bytes) -> str:
    """换图不换框：位置和尺寸不动，新图按框的比例居中裁剪（不拉伸）。"""
    from PIL import Image

    try:
        im = Image.open(io.BytesIO(data))
        iw, ih = im.size
        fmt = (im.format or "").upper()
    except Exception as exc:
        raise ValueError(f"不是能识别的图片（{type(exc).__name__}）") from exc
    if fmt not in ("PNG", "JPEG", "GIF", "BMP", "TIFF"):
        buf = io.BytesIO()
        im.convert("RGBA").save(buf, format="PNG")
        data = buf.getvalue()
    blip = sh._element.blipFill.blip
    old_rid = blip.rEmbed
    _part, rid = slide.part.get_or_add_image_part(io.BytesIO(data))
    blip.rEmbed = rid
    if old_rid and old_rid != rid:
        slide.part.drop_rel(old_rid)      # 只在没有别处引用时才真的删
    fw, fh = int(sh.width or 1), int(sh.height or 1)
    sh.crop_left = sh.crop_right = sh.crop_top = sh.crop_bottom = 0.0
    fr, ir = fw / fh, iw / max(ih, 1)
    if abs(fr - ir) / fr < 0.01:
        return "比例一致，原样放入"
    if ir > fr:
        c = (1 - fr / ir) / 2
        sh.crop_left = sh.crop_right = c
        return f"新图更宽，左右各裁 {c:.0%}"
    c = (1 - ir / fr) / 2
    sh.crop_top = sh.crop_bottom = c
    return f"新图更高，上下各裁 {c:.0%}"


def _hex(v):
    import re

    m = re.fullmatch(r"#?([0-9a-fA-F]{6})", str(v or "").strip())
    if not m:
        raise ValueError(f"颜色「{v}」要写成 #RRGGBB")
    from pptx.dml.color import RGBColor

    return RGBColor.from_string(m.group(1).upper())


def _split_runs_at(p, positions: set[int]) -> None:
    """把段里的 run 在这些字符位置切开（复制 run 元素，格式随之复制）。"""
    import copy

    for pos in sorted(positions, reverse=True):
        off = 0
        for r in list(p.runs):
            t = r.text
            if off < pos < off + len(t):
                k = pos - off
                from pptx.text.text import _Run

                twin = copy.deepcopy(r._r)
                r._r.addnext(twin)
                r.text = t[:k]
                _Run(twin, p).text = t[k:]      # p.runs 每次访问都是新包装对象，按元素定位
                break
            off += len(t)


def _style_run(r, op: dict) -> None:
    from pptx.util import Pt

    f = r.font
    if "bold" in op:
        f.bold = bool(op["bold"])
    if "italic" in op:
        f.italic = bool(op["italic"])
    if "underline" in op:
        f.underline = bool(op["underline"])
    if op.get("color"):
        f.color.rgb = _hex(op["color"])
    if op.get("size"):
        f.size = Pt(float(op["size"]))
    if op.get("font"):
        f.name = str(op["font"])
        rPr = r._r.get_or_add_rPr()
        from pptx.oxml.ns import qn

        ea = rPr.find(qn("a:ea"))
        if ea is None:
            from lxml import etree

            ea = etree.SubElement(rPr, qn("a:ea"))
        ea.set("typeface", str(op["font"]))       # 中文字形走 ea，只设 latin 中文不会变


def _set_style(sh, op: dict) -> str:
    """字体样式（整个形状，或只改 find 那几个字）+ 形状底色。"""
    text_keys = {"bold", "italic", "underline", "color", "size", "font"} & set(op)
    if not text_keys and not op.get("fill") and op.get("line_spacing") is None:
        raise ValueError("没有要改的样式：bold / italic / underline / color / size（磅）/ font / fill（底色）/ line_spacing（行距倍数）")
    did = []
    if op.get("line_spacing") is not None:
        try:
            mul = float(op["line_spacing"])
        except (TypeError, ValueError):
            raise ValueError("line_spacing 是行距倍数，如 1.0 / 1.2 / 1.5") from None
        if not 0.5 <= mul <= 3:
            raise ValueError("line_spacing 应在 0.5-3 之间（倍数）")
        frames = list(_text_frames(sh))
        if not frames:
            raise ValueError(f"#{sh.shape_id} 里没有文字")
        find = str(op.get("find") or "")
        n_para = 0
        for tf in frames:
            for p in tf.paragraphs:
                if find and find not in "".join(r.text for r in p.runs):
                    continue
                p.line_spacing = mul           # 浮点 = 按倍数（spcPct），盖掉原来的固定磅值
                n_para += 1
        if not n_para:
            raise ValueError(f"#{sh.shape_id} 里没找到「{find[:40]}」")
        did.append(f"{n_para} 段行距改为 {mul:g} 倍")
        if not text_keys and not op.get("fill"):
            return "；".join(did)
    if text_keys:
        frames = list(_text_frames(sh))
        if not frames:
            raise ValueError(f"#{sh.shape_id} 里没有文字")
        find = str(op.get("find") or "")
        hits = 0
        for tf in frames:
            for p in tf.paragraphs:
                if not find:
                    for r in p.runs:
                        _style_run(r, op)
                        hits += 1
                    continue
                full = "".join(r.text for r in p.runs)
                spans, k = [], full.find(find)
                while k >= 0:
                    spans.append((k, k + len(find)))
                    k = full.find(find, k + len(find))
                if not spans:
                    continue
                _split_runs_at(p, {x for a, b in spans for x in (a, b)})
                off = 0
                for r in p.runs:
                    a, b = off, off + len(r.text)
                    off = b
                    if r.text and any(sa <= a and b <= sb for sa, sb in spans):
                        _style_run(r, op)
                hits += len(spans)
        if not hits:
            raise ValueError(f"#{sh.shape_id} 里没找到「{find[:40]}」")
        did.append(("「" + find[:20] + "」" if find else "全部文字") + " 改为 " + "、".join(
            f"{k}={op[k]}" for k in ("bold", "italic", "underline", "color", "size", "font") if k in op))
    if op.get("fill"):
        try:
            sh.fill.solid()
            sh.fill.fore_color.rgb = _hex(op["fill"])
        except (AttributeError, TypeError, NotImplementedError) as exc:
            raise ValueError(f"#{sh.shape_id} 不能设底色（图片、图表、组合形状没有填充）") from exc
        did.append(f"底色 {op['fill']}")
    return "；".join(did)


# ── 版面：移动 / 缩放 / 新增。坐标一律是占页面的百分比（左、上、宽、高），和 view_pptx 的网格一致 ──

_ADD_NAMES = {"add_text": "文本框", "add_image": "图片", "add_chart": "图表"}
_PH_NAMES = {"title": "标题", "body": "正文", "picture": "图片", "other": "占位符"}


def _num_in(op, key, lo=-20.0, hi=120.0):
    if key not in op or op[key] is None:
        return None
    try:
        v = float(op[key])
    except (TypeError, ValueError):
        raise ValueError(f"{key} 应该是数字（占页面的百分比，0-100）") from None
    if not lo <= v <= hi:
        raise ValueError(f"{key}={v} 超出范围：坐标是占页面的百分比，0-100")
    return v


def _box_emu(prs, op, need=("left", "top", "width")):
    W, H = int(prs.slide_width), int(prs.slide_height)
    vals = {k: _num_in(op, k) for k in ("left", "top", "width", "height")}
    missing = [k for k in need if vals[k] is None]
    if missing:
        raise ValueError(f"缺 {'、'.join(missing)}（占页面的百分比；先 view_pptx 看空白在哪）")
    for k in ("width", "height"):
        if vals[k] is not None and vals[k] <= 0:
            raise ValueError(f"{k} 必须大于 0")
    conv = {"left": W, "width": W, "top": H, "height": H}
    return {k: (int(v / 100 * conv[k]) if v is not None else None) for k, v in vals.items()}


def _pct_box(prs, sh) -> str:
    W, H = int(prs.slide_width), int(prs.slide_height)
    return (f"左 {sh.left / W * 100:.0f} 上 {sh.top / H * 100:.0f} "
            f"宽 {sh.width / W * 100:.0f} 高 {sh.height / H * 100:.0f}")


def _set_geometry(prs, sh, op) -> str:
    from pptx.util import Emu

    b = _box_emu(prs, op, need=())
    rot = op.get("rotation")
    flips = {k: op[k] for k in ("flip_h", "flip_v") if op.get(k) is not None}
    if all(v is None for v in b.values()) and rot is None and not flips:
        raise ValueError("left / top / width / height / rotation / flip_h / flip_v 至少给一个（坐标是占页面的百分比，rotation 是角度）")
    done = []
    if rot is not None:
        try:
            deg = float(rot)
        except (TypeError, ValueError):
            raise ValueError("rotation 是顺时针角度，如 15 / -90 / 0（0 = 转回正）") from None
        if not -360 <= deg <= 360:
            raise ValueError("rotation 应在 -360 到 360 之间")
        try:
            before_rot = float(sh.rotation or 0)
            sh.rotation = deg % 360
        except AttributeError:
            raise ValueError(f"#{sh.shape_id} 不能旋转（表格 / 图表这类框架对象没有旋转）") from None
        done.append(f"旋转 {before_rot:g}° → {deg % 360:g}°")
    if flips:
        xfrm = _xfrm(sh)
        if xfrm is None:
            raise ValueError(f"#{sh.shape_id} 不能翻转")
        for k, attr in (("flip_h", "flipH"), ("flip_v", "flipV")):
            if k in flips:
                if flips[k]:
                    xfrm.set(attr, "1")
                elif attr in xfrm.attrib:
                    del xfrm.attrib[attr]
        done.append("翻转 " + "、".join(("水平" if k == "flip_h" else "垂直") + ("" if v else "（取消）") for k, v in flips.items()))
    if all(v is None for v in b.values()):
        return "；".join(done)
    before = _pct_box(prs, sh)
    if op.get("keep_ratio") and (b["width"] is None) != (b["height"] is None) and sh.width and sh.height:
        r = sh.height / sh.width
        if b["width"] is not None:
            b["height"] = int(b["width"] * r)
        else:
            b["width"] = int(b["height"] / r)
    for k in ("left", "top", "width", "height"):
        if b[k] is not None:
            setattr(sh, k, Emu(b[k]))
    return "；".join([f"{before} → {_pct_box(prs, sh)}"] + done)


def _xfrm(sh):
    A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
    for child in sh._element.iter(f"{A}xfrm"):
        return child
    return None


# ── 改形状类型：换 prstGeom 的预设名。位置、大小、底色、文字都不动 ──

SHAPE_TYPES = {
    "rect": "矩形", "roundRect": "圆角矩形", "ellipse": "椭圆 / 圆", "triangle": "三角形", "rtTriangle": "直角三角形",
    "diamond": "菱形", "parallelogram": "平行四边形", "trapezoid": "梯形", "pentagon": "五边形", "hexagon": "六边形",
    "octagon": "八边形", "star5": "五角星", "rightArrow": "右箭头", "leftArrow": "左箭头", "upArrow": "上箭头",
    "downArrow": "下箭头", "chevron": "V 形箭头", "homePlate": "五边形箭头", "plus": "十字", "heart": "心形",
    "cloud": "云形", "wedgeRectCallout": "矩形标注", "wedgeRoundRectCallout": "圆角矩形标注",
    "flowChartDecision": "流程图-判断", "flowChartProcess": "流程图-过程", "can": "圆柱", "donut": "圆环",
}
_SHAPE_ALIASES = {v.split(" ")[0]: k for k, v in SHAPE_TYPES.items()} | {
    "圆": "ellipse", "圆形": "ellipse", "椭圆": "ellipse", "箭头": "rightArrow", "星形": "star5", "标注": "wedgeRoundRectCallout",
    "circle": "ellipse", "oval": "ellipse", "rectangle": "rect", "rounded_rectangle": "roundRect", "star": "star5",
}


def _set_shape_type(sh, op) -> str:
    from lxml import etree

    A = "http://schemas.openxmlformats.org/drawingml/2006/main"
    want = str(op.get("geometry") or "").strip()
    prst = want if want in SHAPE_TYPES else _SHAPE_ALIASES.get(want) or _SHAPE_ALIASES.get(want.lower())
    if prst is None:
        raise ValueError(f"geometry「{want}」不认识，可选：" + "、".join(f"{k}（{v}）" for k, v in SHAPE_TYPES.items()))
    tag = sh._element.tag.rsplit("}", 1)[-1]
    if tag not in ("sp", "pic"):
        raise ValueError(f"#{sh.shape_id} 是{'组合' if tag == 'grpSp' else '表格 / 图表 / 对象'}，没有形状轮廓可换")
    spPr = sh._element.find("{http://schemas.openxmlformats.org/presentationml/2006/main}spPr")
    if spPr is None:
        raise ValueError(f"#{sh.shape_id} 没有形状属性")
    old = spPr.find(f"{{{A}}}prstGeom")
    before = old.get("prst") if old is not None else ("自定义轮廓" if spPr.find(f"{{{A}}}custGeom") is not None else "rect")
    new = etree.SubElement(spPr, f"{{{A}}}prstGeom", prst=prst)
    etree.SubElement(new, f"{{{A}}}avLst")               # 调整柄回到默认值：旧形状的 adj 对新形状没有意义
    anchor = old if old is not None else spPr.find(f"{{{A}}}custGeom")
    if anchor is not None:
        anchor.addprevious(new)
        spPr.remove(anchor)
    else:
        xfrm = spPr.find(f"{{{A}}}xfrm")
        if xfrm is not None:
            xfrm.addnext(new)
        else:
            spPr.insert(0, new)
    what = "图片裁成" if tag == "pic" else "形状改为"
    return f"{what}{SHAPE_TYPES[prst]}（{before} → {prst}）"


def _overlaps(prs, slide, new) -> list[str]:
    """新加的形状压到了哪些已有形状（交叠面积 > 新形状的 15%）。"""
    out = []
    a = (new.left, new.top, new.left + new.width, new.top + new.height)
    area = max(1, new.width * new.height)
    for sh in slide.shapes:
        if sh.shape_id == new.shape_id or sh.width is None:
            continue
        b = (sh.left, sh.top, sh.left + sh.width, sh.top + sh.height)
        w, h = min(a[2], b[2]) - max(a[0], b[0]), min(a[3], b[3]) - max(a[1], b[1])
        if w > 0 and h > 0 and w * h / area > 0.15:
            out.append(f"#{sh.shape_id}")
    return out[:4]


def _add_shape(prs, slide, op, load_file):
    from pptx.util import Emu, Pt

    kind = op["op"]
    if kind == "add_text":
        b = _box_emu(prs, op, need=("left", "top", "width", "height"))
        lines = op.get("paragraphs")
        if isinstance(lines, str):
            lines = lines.split("\n")
        if lines is None and op.get("text") is not None:
            lines = str(op["text"]).split("\n")
        if not lines:
            raise ValueError("add_text 要给 paragraphs（每项一段）或 text")
        tb = slide.shapes.add_textbox(Emu(b["left"]), Emu(b["top"]), Emu(b["width"]), Emu(b["height"]))
        tf = tb.text_frame
        tf.word_wrap = True
        for k, line in enumerate(lines):
            p = tf.paragraphs[0] if k == 0 else tf.add_paragraph()
            r = p.add_run()
            r.text = str(line)
            if op.get("align") in ("center", "right"):
                from pptx.enum.text import PP_ALIGN

                p.alignment = PP_ALIGN.CENTER if op["align"] == "center" else PP_ALIGN.RIGHT
            # 字体不写死：不设就继承这份稿子主题的字体，和周围的字是一家的
            _style_run(r, {k2: op[k2] for k2 in ("bold", "italic", "color", "size", "font") if k2 in op})
        if not op.get("size"):
            for p in tf.paragraphs:
                for r in p.runs:
                    r.font.size = Pt(18)
        return tb
    if kind == "add_image":
        src = str(op.get("src") or "").strip()
        data = load_file(src) if (src and load_file) else None
        if not data:
            raise ValueError(f"src「{src}」读不到：要写工作区里图片的路径（先 list_directory 确认真名）")
        b = _box_emu(prs, op, need=("left", "top"))
        if b["width"] is None and b["height"] is None:
            raise ValueError("width 和 height 至少给一个；只给一个时按图片原比例算另一个")
        from PIL import Image

        try:
            im = Image.open(io.BytesIO(data))
            iw, ih = im.size
            if (im.format or "").upper() not in ("PNG", "JPEG", "GIF", "BMP", "TIFF"):
                buf = io.BytesIO()
                im.convert("RGBA").save(buf, format="PNG")
                data = buf.getvalue()
        except Exception as exc:
            raise ValueError(f"不是能识别的图片（{type(exc).__name__}）") from exc
        w, h = b["width"], b["height"]
        if w is None:
            w = int(h * iw / max(ih, 1))
        if h is None:
            h = int(w * ih / max(iw, 1))
        pic = slide.shapes.add_picture(io.BytesIO(data), Emu(b["left"]), Emu(b["top"]), Emu(w), Emu(h))
        if b["width"] is not None and b["height"] is not None:
            # 两边都给了：框按给的来，图按比例裁进去，不拉伸
            fr, ir = w / max(h, 1), iw / max(ih, 1)
            if abs(fr - ir) / fr >= 0.01:
                if ir > fr:
                    pic.crop_left = pic.crop_right = (1 - fr / ir) / 2
                else:
                    pic.crop_top = pic.crop_bottom = (1 - ir / fr) / 2
        return pic
    # add_chart：和演示稿导出同一套数据格式与样式（pptx_export_service）
    import json

    from . import pptx_export_service as px

    b = _box_emu(prs, op, need=("left", "top", "width", "height"))
    spec = {k: op[k] for k in ("type", "categories", "series", "unit", "colors", "labels", "title") if k in op}
    px.parse_chart_spec(json.dumps(spec, ensure_ascii=False))       # 写坏了在这里抛 ValueError，消息同 data-chart
    before = len(slide.shapes)
    rep = {"charts": [], "rasterized": []}
    it = {"id": "", "rect": {"x": b["left"], "y": b["top"], "w": b["width"], "h": b["height"]},
          "spec": json.dumps(spec, ensure_ascii=False), "fontSize": float(op.get("font_px") or 16), "color": ""}
    px._add_chart(slide, it, 0, {}, rep, lambda v: Emu(int(v)), Pt)
    if len(slide.shapes) == before:
        raise ValueError("图表没建出来：" + "；".join(rep["rasterized"]))
    return list(slide.shapes)[-1]


def _ph_kind(ph) -> str:
    from pptx.enum.shapes import PP_PLACEHOLDER

    try:
        t = ph.placeholder_format.type
    except Exception:
        return "other"
    if t in (PP_PLACEHOLDER.TITLE, PP_PLACEHOLDER.CENTER_TITLE, PP_PLACEHOLDER.VERTICAL_TITLE):
        return "title"
    if t == PP_PLACEHOLDER.PICTURE:
        return "picture"
    if t in (PP_PLACEHOLDER.BODY, PP_PLACEHOLDER.OBJECT, PP_PLACEHOLDER.SUBTITLE):
        return "body"
    return "other"


def _pick_layout(prs, name):
    """按名字挑版式（完全相同 > 包含）；不给名字用「仅标题」或「空白」一类最朴素的。"""
    layouts = list(prs.slide_layouts)
    if name:
        name = str(name).strip()
        for lay in layouts:
            if lay.name == name:
                return lay
        for lay in layouts:
            if name in (lay.name or "") or (lay.name or "") in name:
                return lay
        raise ValueError(f"没有叫「{name}」的版式，可选：{'、'.join(l.name for l in layouts)}")
    import re

    for lay in layouts:                    # 新页默认要个标题位
        if re.search(r"title only|仅标题|只有标题|nur titel|solo el t[ií]tulo|titre seul", lay.name or "", re.I):
            return lay
    from .pptx_export_service import choose_content_layout

    return choose_content_layout(prs)


def _color_map(raw) -> dict[str, str]:
    import re

    if not isinstance(raw, dict) or not raw:
        raise ValueError('map 应该是 {"#原色": "#新色", …}')
    out = {}
    for a, b in raw.items():
        ma = re.fullmatch(r"#?([0-9a-fA-F]{6})", str(a).strip())
        mb = re.fullmatch(r"#?([0-9a-fA-F]{6})", str(b).strip())
        if not ma or not mb:
            raise ValueError(f"颜色「{a}」→「{b}」要写成 #RRGGBB")
        out[ma.group(1).upper()] = mb.group(1).upper()
    return out


def _recolor_element(root, cmap: dict[str, str]) -> int:
    """把一棵 XML 里所有 srgbClr 按映射换掉（文字、填充、渐变、线条都是 srgbClr）。"""
    n = 0
    for el in root.iter("{http://schemas.openxmlformats.org/drawingml/2006/main}srgbClr"):
        v = (el.get("val") or "").upper()
        if v in cmap:
            el.set("val", cmap[v])
            n += 1
    return n


def _recolor_slide(slide, cmap: dict[str, str]) -> int:
    n = _recolor_element(slide._element, cmap)
    for sh in _all_shapes(slide.shapes):          # 图表在单独的部件里，页的 XML 里没有它的颜色
        if getattr(sh, "has_chart", False) and sh.has_chart:
            n += _recolor_element(sh.chart._chartSpace, cmap)
    return n


def color_inventory(prs) -> list[tuple[str, int, dict]]:
    """稿子用到的颜色：[(RRGGBB, 次数, {文字/填充/渐变/线条/图表: 次数})]，按次数降序。"""
    from collections import Counter, defaultdict

    A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
    total: Counter = Counter()
    roles: dict = defaultdict(Counter)

    def scan(root, chart=False):
        for el in root.iter(f"{A}srgbClr"):
            v = (el.get("val") or "").upper()
            if not v:
                continue
            anc = [a.tag.rsplit("}", 1)[-1] for a in el.iterancestors()][:4]
            role = ("图表" if chart else "渐变" if "gs" in anc else "文字" if "rPr" in anc or "defRPr" in anc
                    else "线条" if "ln" in anc else "填充")
            total[v] += 1
            roles[v][role] += 1

    for sl in prs.slides:
        scan(sl._element)
        for sh in _all_shapes(sl.shapes):
            if getattr(sh, "has_chart", False) and sh.has_chart:
                scan(sh.chart._chartSpace, chart=True)
    return [(c, n, dict(roles[c])) for c, n in total.most_common()]


def _delete_shape(slide, sh) -> None:
    # 组合形状：里面每个子形状的动画一起删
    ids = {el.get("id") for el in sh._element.iter() if el.tag.endswith("}cNvPr")} | {str(sh.shape_id)}
    _drop_animations(slide, ids)
    el = sh._element
    rids = [v for node in el.iter() for k, v in node.attrib.items() if k.startswith("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}")]
    el.getparent().remove(el)
    for rid in rids:
        slide.part.drop_rel(rid)          # 图片 / 图表的关系，没有别处引用才会真删


_R_NS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"


def _duplicate_slide(prs, src):
    """复制一页：同一个版式、同样的背景、每个形状、演讲备注。新页先追加在最后，位置由 _restructure 定。

    关系要一个个接过来：图片直接共用同一个媒体部件（只读，共用没问题）；**图表必须
    复制一份**——两页共用一个图表部件的话，改其中一页的数据另一页跟着变，而且连着的
    内嵌 Excel 也得复制，否则「编辑数据」打开的是另一张图的表。
    """
    import copy

    from pptx.opc.constants import RELATIONSHIP_TYPE as RT

    new = prs.slides.add_slide(src.slide_layout)
    for shp in list(new.shapes):                       # 版式带进来的空占位符
        shp._element.getparent().remove(shp._element)
    cSld = new._element.cSld
    if src._element.cSld.bg is not None:
        cSld.insert(0, copy.deepcopy(src._element.cSld.bg))
    tree = new.shapes._spTree
    copied = []
    for el in src.shapes._spTree.iterchildren():
        if el.tag.endswith("}nvGrpSpPr") or el.tag.endswith("}grpSpPr"):
            continue
        dup = copy.deepcopy(el)
        tree.append(dup)
        copied.append(dup)

    rid_map: dict[str, str] = {}
    for rid, rel in src.part.rels.items():
        if rel.reltype in (RT.SLIDE_LAYOUT, RT.NOTES_SLIDE):
            continue
        if rel.is_external:
            rid_map[rid] = new.part.relate_to(rel.target_ref, rel.reltype, is_external=True)
        elif rel.reltype == RT.CHART:
            rid_map[rid] = new.part.relate_to(_copy_chart_part(prs, rel.target_part), rel.reltype)
        else:
            rid_map[rid] = new.part.relate_to(rel.target_part, rel.reltype)
    for root in copied + ([cSld.bg] if cSld.bg is not None else []):
        for node in root.iter():
            for k, v in list(node.attrib.items()):
                if k.startswith(_R_NS) and v in rid_map:
                    node.set(k, rid_map[v])
    if src.has_notes_slide:
        text = src.notes_slide.notes_text_frame.text
        if text:
            new.notes_slide.notes_text_frame.text = text
    return new


def _copy_chart_part(prs, part):
    from pptx.opc.constants import RELATIONSHIP_TYPE as RT
    from pptx.parts.chart import ChartPart
    from pptx.parts.embeddedpackage import EmbeddedXlsxPart

    package = prs.part.package
    twin = ChartPart.load(package.next_partname(ChartPart.partname_template), part.content_type, package, part.blob)
    for rid, rel in part.rels.items():
        if rel.is_external:
            continue
        if rel.reltype == RT.PACKAGE:
            xlsx = EmbeddedXlsxPart.new(rel.target_part.blob, package)
            new_rid = twin.relate_to(xlsx, RT.PACKAGE)
        else:
            new_rid = twin.relate_to(rel.target_part, rel.reltype)   # 主题色覆盖、样式等只读部件
        for node in twin._element.iter():
            for k, v in list(node.attrib.items()):
                if k.startswith(_R_NS) and v == rid:
                    node.set(k, new_rid)
    return twin


def _replace_chart_data(chart, op: dict) -> None:
    from pptx.chart.data import BubbleChartData, CategoryChartData, XyChartData

    cats = op.get("categories")
    series = op.get("series")
    plot = chart.plots[0]
    raw_kind = str(getattr(chart, "chart_type", "") or "").upper()
    if raw_kind.startswith(("XY_SCATTER", "BUBBLE")):
        # 散点 / 气泡图没有类目：每个系列给 points:[[x, y], …]（气泡是 [x, y, 大小]）
        bubble = raw_kind.startswith("BUBBLE")
        zh, shape = ("气泡图", "[x, y, 大小]") if bubble else ("散点图", "[x, y]")
        if not isinstance(series, list) or not series:
            raise ValueError(f"{zh}的 series 应该是非空数组：[{{name, points:[{shape}, …]}}]")
        old_names = [s.name for s in plot.series]
        cd = BubbleChartData() if bubble else XyChartData()
        for k, se in enumerate(series, start=1):
            pts = se.get("points") if isinstance(se, dict) else None
            if not isinstance(pts, list) or not pts:
                raise ValueError(f"{zh}第 {k} 个系列缺 points 数组：[{shape}, …]（{zh}不用 values / categories）")
            xs = cd.add_series(str(se.get("name") or (old_names[k - 1] if k - 1 < len(old_names) else f"系列{k}")))
            for pt in pts:
                try:
                    if len(pt) != (3 if bubble else 2):
                        raise ValueError
                    xs.add_data_point(*(float(v) for v in pt))
                except (TypeError, ValueError):
                    raise ValueError(f"{zh}第 {k} 个系列的点应该写成 {shape}，看到 {pt!r}") from None
        chart.replace_data(cd)
        return
    if cats is None:
        cats = [str(c) for c in plot.categories]
    if not isinstance(cats, list) or not cats:
        raise ValueError("categories 应该是非空数组（不传就沿用原来的类目）")
    if not isinstance(series, list) or not series:
        raise ValueError("series 应该是非空数组：[{name, values}]")
    old_names = [s.name for s in plot.series]
    cd = CategoryChartData()
    cd.categories = [str(c) for c in cats]
    for k, se in enumerate(series, start=1):
        if not isinstance(se, dict) or not isinstance(se.get("values"), list):
            raise ValueError(f"第 {k} 个系列缺 values 数组")
        if len(se["values"]) != len(cats):
            raise ValueError(f"第 {k} 个系列有 {len(se['values'])} 个值，类目有 {len(cats)} 个")
        try:
            vals = [None if v is None else float(v) for v in se["values"]]
        except (TypeError, ValueError):
            raise ValueError(f"第 {k} 个系列里有不是数字的值（单位别写进数字）") from None
        name = se.get("name") or (old_names[k - 1] if k - 1 < len(old_names) else f"系列{k}")
        cd.add_series(str(name), vals)
    chart.replace_data(cd)


def _restructure(prs, slides: list, new_slides: dict, deleted: set[int], keys: list) -> None:
    """按最终顺序重排 sldIdLst；删掉的页连关系一起丢。"""
    lst = prs.slides._sldIdLst
    by_part = {}
    for sld_id in list(lst):
        by_part[prs.part.related_part(sld_id.rId)] = sld_id
    elem = {k: by_part[sl.part] for k, sl in enumerate(slides, start=1)}
    elem.update({nid: by_part[sl.part] for nid, sl in new_slides.items()})
    for k in sorted(deleted):
        prs.part.drop_rel(elem[k].rId)
    for sld_id in list(lst):
        lst.remove(sld_id)
    for k in keys:
        lst.append(elem[k])


# ── 动画与切换 ─────────────────────────────────────────────────────────────
#
# 动画活在页的 <p:timing> 里：tmRoot → mainSeq（点击序列）→ 每次点击一个 par → 每个「同时开始」
# 一组 par → 每个效果一个 par（带 presetClass / presetID）。这里只重建 **mainSeq**：触发器序列、
# 媒体播放这些别的东西原样留着。「保留原效果」靠 effect='keep'：把原来那个效果节点整段搬进新
# 顺序（飞入的方向、强调效果的参数都不丢），只改它的触发方式。
#
# ⚠️ 删形状要连它的动画一起删：timing 里留着指向不存在形状的 spTgt，PowerPoint 打开时会报
# 「需要修复」并把整页动画清空。

_P_NS = "http://schemas.openxmlformats.org/presentationml/2006/main"
_PQ = "{%s}" % _P_NS

# effect → (presetClass, presetID, presetSubtype, 中文名)
ANIM_EFFECTS = {
    "appear": ("entr", 1, 0, "出现"),
    "fade": ("entr", 10, 0, "淡入"),
    "fly_in": ("entr", 2, 4, "飞入（自底部）"),
    "wipe": ("entr", 22, 8, "擦除（自左侧）"),
    "zoom": ("entr", 53, 16, "缩放"),
    "grow_shrink": ("emph", 6, 0, "放大（强调）"),
    "spin": ("emph", 8, 0, "陀螺旋（强调）"),
    "move_up": ("path", 64, 0, "向上移动（路径）"),
    "move_down": ("path", 42, 0, "向下移动（路径）"),
    "move_left": ("path", 35, 0, "向左移动（路径）"),
    "move_right": ("path", 63, 0, "向右移动（路径）"),
    "disappear": ("exit", 1, 0, "消失"),
    "fade_out": ("exit", 10, 0, "淡出"),
    "fly_out": ("exit", 2, 4, "飞出（到底部）"),
}
# 路径动画移动的距离：页面宽 / 高的 25%（PowerPoint「直线」路径的默认长度差不多就是这么长）
_MOVE_PATH = {"move_up": ("M 0 0 L 0 -0.25 E", 0, -12500), "move_down": ("M 0 0 L 0 0.25 E", 0, 12500),
              "move_left": ("M 0 0 L -0.25 0 E", -12500, 0), "move_right": ("M 0 0 L 0.25 0 E", 12500, 0)}
_CLASS_NAMES = {"entr": "进入", "exit": "退出", "emph": "强调", "path": "路径", "verb": "动作", "mediacall": "媒体"}
_PRESET_NAMES = {("entr", 1): "出现", ("entr", 10): "淡入", ("entr", 2): "飞入", ("entr", 22): "擦除",
                 ("path", 42): "向下路径", ("path", 64): "向上路径", ("path", 35): "向左路径", ("path", 63): "向右路径", ("exit", 22): "擦除退出", ("exit", 53): "缩小退出",
                 ("entr", 53): "缩放", ("entr", 3): "百叶窗", ("entr", 16): "劈裂", ("entr", 47): "浮入",
                 ("entr", 42): "上浮", ("exit", 1): "消失", ("exit", 10): "淡出", ("exit", 2): "飞出",
                 ("emph", 6): "放大/缩小", ("emph", 32): "闪烁", ("emph", 8): "陀螺旋", ("emph", 1): "变色"}
_START = {"on_click": "clickEffect", "with_previous": "withEffect", "after_previous": "afterEffect"}
_START_NAMES = {"clickEffect": "单击时", "withEffect": "与上一项同时", "afterEffect": "上一项之后"}


def _main_seq(timing):
    if timing is None:
        return None
    for ctn in timing.iter(f"{_PQ}cTn"):
        if ctn.get("nodeType") == "mainSeq":
            return ctn
    return None


def _effects(timing) -> list[dict]:
    """mainSeq 里按播放顺序的每个效果：{spid, cls, preset, node, par}。"""
    seq = _main_seq(timing)
    out = []
    if seq is None:
        return out
    for ctn in seq.iter(f"{_PQ}cTn"):
        if ctn.get("presetClass") is None:
            continue
        tgt = ctn.find(f".//{_PQ}spTgt")
        out.append({"spid": tgt.get("spid") if tgt is not None else None, "cls": ctn.get("presetClass"),
                    "preset": int(ctn.get("presetID") or 0), "node": ctn.get("nodeType") or "clickEffect",
                    "par": ctn.getparent(), "ctn": ctn})
    return out


def _effect_name(cls: str, preset: int) -> str:
    return _PRESET_NAMES.get((cls, preset)) or f"{_CLASS_NAMES.get(cls, cls)}效果#{preset}"


def animation_summary(slide) -> str:
    """read_file 用：这一页的动画顺序，一行。"""
    timing = slide._element.find(f"{_PQ}timing")
    effs = _effects(timing)
    if not effs:
        return ""
    return " → ".join(f"#{e['spid']} {_effect_name(e['cls'], e['preset'])}（{_START_NAMES.get(e['node'], e['node'])}）"
                      for e in effs[:20]) + (f" … 共 {len(effs)} 个" if len(effs) > 20 else "")


def transition_summary(slide) -> str:
    for el in slide._element.iter(f"{_PQ}transition"):
        kids = [c.tag.rsplit("}", 1)[-1] for c in el if not c.tag.endswith("}sndAc") and not c.tag.endswith("}extLst")]
        name = next((v for k, v in _TRANS_NAMES.items() if kids and kids[0] == k), kids[0] if kids else "")
        return name or ""
    return ""


def _max_ctn_id(timing) -> int:
    return max((int(c.get("id") or 0) for c in timing.iter(f"{_PQ}cTn")), default=0) if timing is not None else 0


def _drop_animations(slide, spids: set[str]) -> int:
    """删掉指向这些形状的动画效果（以及空下来的点击组 / 构建列表条目）。返回删掉几个。"""
    timing = slide._element.find(f"{_PQ}timing")
    if timing is None:
        return 0
    n = 0
    for e in _effects(timing):
        if e["spid"] in spids:
            e["par"].getparent().remove(e["par"])
            n += 1
    for bld in list(timing.iter(f"{_PQ}bldP")):
        if bld.get("spid") in spids:
            bld.getparent().remove(bld)
    if n:
        _prune_timing(slide)
    return n


def _prune_timing(slide) -> None:
    """清掉空了的 par 组；mainSeq 空了就删掉；整个 timing 空了就删掉。"""
    timing = slide._element.find(f"{_PQ}timing")
    if timing is None:
        return
    seq = _main_seq(timing)
    if seq is not None:
        changed = True
        while changed:
            changed = False
            for par in list(seq.iter(f"{_PQ}par")):
                ctn = par.find(f"{_PQ}cTn")
                kids = ctn.find(f"{_PQ}childTnLst") if ctn is not None else None
                if ctn is not None and ctn.get("presetClass") is None and (kids is None or len(kids) == 0):
                    par.getparent().remove(par)
                    changed = True
        lst = seq.find(f"{_PQ}childTnLst")
        if lst is None or len(lst) == 0:
            seq_el = seq.getparent()             # <p:seq>
            seq_el.getparent().remove(seq_el)
    animated = {t.get("spid") for t in timing.iter(f"{_PQ}spTgt")}
    for bld in list(timing.iter(f"{_PQ}bldP")):
        if bld.get("spid") not in animated:
            bld.getparent().remove(bld)
    for bl in list(timing.iter(f"{_PQ}bldLst")):
        if len(bl) == 0:
            bl.getparent().remove(bl)
    root = timing.find(f"{_PQ}tnLst/{_PQ}par/{_PQ}cTn/{_PQ}childTnLst")
    if root is None or len(root) == 0:
        slide._element.remove(timing)


def _insert_sld_child(slide, el, before=("timing", "extLst")) -> None:
    """按 sld 的元素顺序插入（cSld, clrMapOvr, transition, timing, extLst）。"""
    for child in slide._element:
        name = child.tag.rsplit("}", 1)[-1]
        if name in before:
            child.addprevious(el)
            return
    slide._element.append(el)


def _behaviors(effect: str, spid: str, dur: int, ids) -> str:
    tgt = f'<p:tgtEl><p:spTgt spid="{spid}"/></p:tgtEl>'

    def vis(val: str, delay: int = 0) -> str:
        return (f'<p:set><p:cBhvr><p:cTn id="{next(ids)}" dur="1" fill="hold"><p:stCondLst><p:cond delay="{delay}"/>'
                f'</p:stCondLst></p:cTn>{tgt}<p:attrNameLst><p:attrName>style.visibility</p:attrName></p:attrNameLst>'
                f'</p:cBhvr><p:to><p:strVal val="{val}"/></p:to></p:set>')

    def anim(attr: str, frm: str, to: str) -> str:
        return (f'<p:anim calcmode="lin" valueType="num"><p:cBhvr additive="base"><p:cTn id="{next(ids)}" dur="{dur}" fill="hold"/>'
                f'{tgt}<p:attrNameLst><p:attrName>{attr}</p:attrName></p:attrNameLst></p:cBhvr><p:tavLst>'
                f'<p:tav tm="0"><p:val><p:strVal val="{frm}"/></p:val></p:tav>'
                f'<p:tav tm="100000"><p:val><p:strVal val="{to}"/></p:val></p:tav></p:tavLst></p:anim>')

    def filt(transition: str, name: str) -> str:
        return (f'<p:animEffect transition="{transition}" filter="{name}"><p:cBhvr><p:cTn id="{next(ids)}" dur="{dur}"/>'
                f'{tgt}</p:cBhvr></p:animEffect>')

    if effect == "appear":
        return vis("visible")
    if effect == "fade":
        return vis("visible") + filt("in", "fade")
    if effect == "wipe":
        return vis("visible") + filt("in", "wipe(left)")
    if effect == "fly_in":
        return vis("visible") + anim("ppt_x", "#ppt_x", "#ppt_x") + anim("ppt_y", "1+#ppt_h/2", "#ppt_y")
    if effect == "zoom":
        return vis("visible") + anim("ppt_w", "0", "#ppt_w") + anim("ppt_h", "0", "#ppt_h") + filt("in", "fade")
    if effect == "fade_out":
        return filt("out", "fade") + vis("hidden", max(0, dur - 1))
    if effect == "fly_out":
        return anim("ppt_x", "#ppt_x", "#ppt_x") + anim("ppt_y", "#ppt_y", "1+#ppt_h/2") + vis("hidden", max(0, dur - 1))
    if effect == "grow_shrink":
        return (f'<p:animScale><p:cBhvr><p:cTn id="{next(ids)}" dur="{dur}" fill="hold"/>{tgt}</p:cBhvr>'
                '<p:by x="150000" y="150000"/></p:animScale>')
    if effect == "spin":
        return (f'<p:animRot by="21600000"><p:cBhvr><p:cTn id="{next(ids)}" dur="{dur}" fill="hold"/>{tgt}'
                '<p:attrNameLst><p:attrName>r</p:attrName></p:attrNameLst></p:cBhvr></p:animRot>')
    if effect in _MOVE_PATH:
        path, rx, ry = _MOVE_PATH[effect]
        return (f'<p:animMotion origin="layout" path="{path}" pathEditMode="relative" ptsTypes="AA"><p:cBhvr>'
                f'<p:cTn id="{next(ids)}" dur="{dur}" fill="hold"/>{tgt}<p:attrNameLst><p:attrName>ppt_x</p:attrName>'
                f'<p:attrName>ppt_y</p:attrName></p:attrNameLst></p:cBhvr><p:rCtr x="{rx}" y="{ry}"/></p:animMotion>')
    if effect == "disappear":
        return vis("hidden")
    raise ValueError(effect)


_TIMING_SKELETON = (
    '<p:timing xmlns:p="%s"><p:tnLst><p:par><p:cTn id="1" dur="indefinite" restart="never" nodeType="tmRoot">'
    '<p:childTnLst/></p:cTn></p:par></p:tnLst></p:timing>' % _P_NS
)
_SEQ_SKELETON = (
    '<p:seq xmlns:p="%s" concurrent="1" nextAc="seek"><p:cTn id="{sid}" dur="indefinite" nodeType="mainSeq"><p:childTnLst/></p:cTn>'
    '<p:prevCondLst><p:cond evt="onPrev" delay="0"><p:tgtEl><p:sldTgt/></p:tgtEl></p:cond></p:prevCondLst>'
    '<p:nextCondLst><p:cond evt="onNext" delay="0"><p:tgtEl><p:sldTgt/></p:tgtEl></p:cond></p:nextCondLst></p:seq>' % _P_NS
)


def _set_animation(slide, op: dict) -> str:
    """按 sequence 重建这一页的点击动画序列。sequence 为空 = 清掉这一页的动画。"""
    import itertools

    from lxml import etree

    seq_in = op.get("sequence")
    if not isinstance(seq_in, list):
        raise ValueError("sequence 应该是数组：[{shape, effect, start?, duration?, delay?}]；空数组 = 清掉这一页的动画")
    timing = slide._element.find(f"{_PQ}timing")
    old = _effects(timing)
    items = []
    keep_pool: dict[str, list] = {}
    for e in old:
        keep_pool.setdefault(e["spid"], []).append(e)
    for k, it in enumerate(seq_in, start=1):
        if not isinstance(it, dict):
            raise ValueError(f"sequence 第 {k} 项应该是对象")
        sh = _find_shape(slide, it.get("shape"))
        if sh is None:
            raise ValueError(f"sequence 第 {k} 项：这一页没有 #{it.get('shape')}")
        eff = str(it.get("effect") or "fade")
        if eff != "keep" and eff not in ANIM_EFFECTS:
            raise ValueError(f"sequence 第 {k} 项 effect「{eff}」不支持，可选：keep（保留原效果）/ " + " / ".join(ANIM_EFFECTS))
        start = str(it.get("start") or "on_click")
        if start not in _START:
            raise ValueError(f"sequence 第 {k} 项 start 可选：{' / '.join(_START)}")
        try:
            dur = int(float(it.get("duration") or 0.5) * 1000)
            delay = int(float(it.get("delay") or 0) * 1000)
        except (TypeError, ValueError):
            raise ValueError(f"sequence 第 {k} 项 duration / delay 是秒数") from None
        if not (50 <= dur <= 20000 and 0 <= delay <= 60000):
            raise ValueError(f"sequence 第 {k} 项 duration 应在 0.05-20 秒、delay 0-60 秒")
        spid = str(sh.shape_id)
        reuse = None
        if eff == "keep":
            pool = keep_pool.get(spid) or []
            if not pool:
                raise ValueError(f"sequence 第 {k} 项：#{spid} 原来没有动画（或已经用完），没有可保留的——换成具体效果")
            reuse = pool.pop(0)
        items.append({"spid": spid, "effect": eff, "start": _START[start], "dur": dur, "delay": delay,
                      "reuse": reuse, "is_sp": sh._element.tag == f"{_PQ}sp"})

    if timing is None:
        if not items:
            return "本来就没有动画"
        timing = etree.fromstring(_TIMING_SKELETON)
        _insert_sld_child(slide, timing, before=("extLst",))
    seq = _main_seq(timing)
    ids = itertools.count(_max_ctn_id(timing) + 1)
    if seq is None:
        root_list = timing.find(f"{_PQ}tnLst/{_PQ}par/{_PQ}cTn/{_PQ}childTnLst")
        seq_el = etree.fromstring(_SEQ_SKELETON.replace("{sid}", str(next(ids))))
        root_list.insert(0, seq_el)
        seq = seq_el.find(f"{_PQ}cTn")
    lst = seq.find(f"{_PQ}childTnLst")
    for e in old:                                   # 旧效果先摘下来（要保留的会原样放回去）
        par = e["par"]
        if par.getparent() is not None:
            par.getparent().remove(par)
    for child in list(lst):
        lst.remove(child)

    ns = f'xmlns:p="{_P_NS}"'
    group_lst = sub_lst = None
    sub_start = sub_len = 0
    for k, it in enumerate(items):
        node = it["start"]
        if group_lst is None or node == "clickEffect":
            conds = '<p:cond delay="indefinite"/>'
            if group_lst is None and node != "clickEffect":
                conds += f'<p:cond evt="onBegin" delay="0"><p:tn val="{seq.get("id")}"/></p:cond>'
            g = etree.fromstring(f'<p:par {ns}><p:cTn id="{next(ids)}" fill="hold"><p:stCondLst>{conds}</p:stCondLst>'
                                 '<p:childTnLst/></p:cTn></p:par>')
            lst.append(g)
            group_lst = g.find(f"{_PQ}cTn/{_PQ}childTnLst")
            sub_lst, sub_start, sub_len = None, 0, 0
        if sub_lst is None or node == "afterEffect":
            if sub_lst is not None:
                sub_start += sub_len
                sub_len = 0
            sp = etree.fromstring(f'<p:par {ns}><p:cTn id="{next(ids)}" fill="hold"><p:stCondLst><p:cond delay="{sub_start}"/>'
                                  '</p:stCondLst><p:childTnLst/></p:cTn></p:par>')
            group_lst.append(sp)
            sub_lst = sp.find(f"{_PQ}cTn/{_PQ}childTnLst")
        if it["reuse"] is not None:
            par = it["reuse"]["par"]
            ctn = par.find(f"{_PQ}cTn")
            ctn.set("nodeType", node)
            sub_lst.append(par)
            longest = max((int(c.get("dur")) for c in par.iter(f"{_PQ}cTn") if (c.get("dur") or "").isdigit()), default=500)
            sub_len = max(sub_len, longest)
            continue
        cls, pid, sub, _name = ANIM_EFFECTS[it["effect"]]
        body = _behaviors(it["effect"], it["spid"], it["dur"], ids)
        grp = ' grpId="0"'
        eff = etree.fromstring(
            f'<p:par {ns}><p:cTn id="{next(ids)}" presetID="{pid}" presetClass="{cls}" presetSubtype="{sub}" fill="hold"{grp} '
            f'nodeType="{node}"><p:stCondLst><p:cond delay="{it["delay"]}"/></p:stCondLst><p:childTnLst>{body}</p:childTnLst>'
            '</p:cTn></p:par>')
        sub_lst.append(eff)
        sub_len = max(sub_len, it["delay"] + it["dur"])
        if it["is_sp"]:
            bl = timing.find(f"{_PQ}bldLst")
            if bl is None:
                bl = etree.SubElement(timing, f"{_PQ}bldLst")
            if not any(b.get("spid") == it["spid"] and b.get("grpId") == "0" for b in bl):
                etree.SubElement(bl, f"{_PQ}bldP", spid=it["spid"], grpId="0", animBg="1")
    _prune_timing(slide)
    if not items:
        return f"清掉了 {len(old)} 个动画" if old else "本来就没有动画"
    desc = " → ".join(
        f"#{it['spid']} " + (_effect_name(it["reuse"]["cls"], it["reuse"]["preset"]) + "（保留原效果）" if it["reuse"]
                             else ANIM_EFFECTS[it["effect"]][3]) + f"（{_START_NAMES[it['start']]}）"
        for it in items)
    dropped = sum(len(v) for v in keep_pool.values())
    return f"动画顺序改为：{desc}" + (f"；原来的另外 {dropped} 个动画已去掉" if dropped else "")


_TRANS_XML = {
    "fade": "<p:fade/>", "push": '<p:push dir="u"/>', "wipe": '<p:wipe dir="r"/>',
    "split": '<p:split orient="vert" dir="out"/>', "cover": '<p:cover dir="l"/>', "cut": "<p:cut/>",
    "zoom": '<p:zoom dir="in"/>', "dissolve": "<p:dissolve/>",
}
_TRANS_NAMES = {"fade": "淡入淡出", "push": "推入", "wipe": "擦除", "split": "分割", "cover": "覆盖", "cut": "切出",
                "zoom": "缩放", "dissolve": "溶解", "random": "随机", "circle": "圆形", "newsflash": "新闻快报"}


def _set_transition(slide, op: dict) -> str:
    from lxml import etree

    eff = str(op.get("effect") or "").strip()
    if eff != "none" and eff not in _TRANS_XML:
        raise ValueError("effect 可选：none（去掉切换）/ " + " / ".join(_TRANS_XML))
    for el in list(slide._element):
        name = el.tag.rsplit("}", 1)[-1]
        if name == "transition" or (name == "AlternateContent" and el.find(f".//{_PQ}transition") is not None):
            slide._element.remove(el)
    if eff == "none":
        return "去掉了切换效果"
    try:
        dur = float(op.get("duration") or 0.7)
    except (TypeError, ValueError):
        raise ValueError("duration 是秒数") from None
    spd = "fast" if dur <= 0.5 else ("med" if dur <= 0.9 else "slow")
    attrs = f'spd="{spd}"'
    adv = op.get("advance_after")
    if adv is not None:
        try:
            attrs += f' advTm="{int(float(adv) * 1000)}"'
        except (TypeError, ValueError):
            raise ValueError("advance_after 是秒数（放映时停留几秒后自动翻页）") from None
    el = etree.fromstring(f'<p:transition xmlns:p="{_P_NS}" {attrs}>{_TRANS_XML[eff]}</p:transition>')
    _insert_sld_child(slide, el)
    return f"切换效果设为{_TRANS_NAMES[eff]}（{spd}）" + (f"，停留 {float(adv):g} 秒后自动翻页" if adv is not None else "")


def format_report(path: str, report: dict) -> str:
    lines = []
    if report["done"]:
        lines.append(f"已改 '{path}'（没点名的版式、字体、配色、动画都没动；改之前的版本已存快照，可 rollback_file 回滚）：")
        lines += [f"  ✓ {x}" for x in report["done"]]
        if report.get("slides_after") is not None:
            lines.append(f"  现在共 {report['slides_after']} 页。")
        if report.get("new_positions"):
            lines.append("  新页现在的页码：" + "、".join(f"{k} = 第 {v} 页" for k, v in report["new_positions"].items())
                         + "（之后再改它们用这个页码）")
    else:
        lines.append(f"'{path}' 一处都没改成，文件没动。")
    if report["failed"]:
        lines.append("没落地的：")
        lines += [f"  ✗ {x}" for x in report["failed"]]
        lines.append("  没落地的要么修正后重发这几条，要么如实告诉用户——别说「全部改好了」。")
    checked = report.get("overflow_checked")
    warnings = report["warnings"]
    if checked:
        # 量过了就不再报「文字变长了不少」这种猜测——下面有量出来的结论
        warnings = [w for w in warnings if "撑出文本框" not in w]
    if warnings:
        lines += [f"⚠️ {x}" for x in warnings]
    if report["done"]:
        if not checked and report.get("touched_pages") == []:
            lines.append("这次只动了颜色 / 备注 / 动画 / 切换 / 页序，没有改动文字排版，不需要量溢出。")
        elif checked:
            lines.append(report.get("overflow_note") or
                         f"改过的第 {'、'.join(map(str, checked))} 页按估算字号量过，文本框都放得下。"
                         "（示意图量的是近似字体，交付时仍建议用户在 PowerPoint 里扫一眼。）")
        else:
            lines.append(
                "pptx 的排版要在 PowerPoint 里才看得到，这次没能自动量溢出：要核对位置用 view_pptx，"
                "交付时提醒用户打开看一眼改过的页。"
            )
    return "\n".join(lines)
