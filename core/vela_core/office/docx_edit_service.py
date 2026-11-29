"""Word 原件：带坐标的读视图 + edit_docx 在原件上改（格式、样式、页眉页脚、图片、批注都不动）。

与 edit_excel / edit_pptx 同一个形状：读出来的每一段带 `¶N`、每张表带 `表K` 与行列号，
改动按这套坐标定位（同 read_file 行号之于 replace_lines）。

几条不显然的选择：

- **坐标一律指调用前**：一次调用里先插后删时，后面那条的 `¶N` 仍是读视图里的 N。
  开工前把所有段落 / 表格 / 表格行解析成元素引用，执行时拿元素而不是重新数——
  否则「在 ¶5 后插两段，再删 ¶9」删掉的会是另一段。
- **只改 `w:t` 的文字，不删 run**：一段话常被 Word 拆成好几个 run（改过格式、拼写检查、
  修订过），`replace_text` 跨 run 匹配，且先剥掉 find/replace 的公共前后缀，只动真正
  不同的那几个字——「2025 年」改「2026 年」只碰数字所在的 run，加粗 / 颜色 / 字体留在原处。
  制表符和换行是 run 里的独立元素，替换跨过它们的那一处报失败而不是吞掉。
- **删段要说清连带删了什么**（图片、批注锚点、书签、域）：删是用户要的，但书签被删会让
  目录 / 交叉引用变成「错误！未找到引用源」，这得写进回执。
- **包内部件少了就不写盘**（同 edit_excel 的清点）：python-docx 往返理应保留所有部件，
  真少了说明碰到了它处理不了的东西，宁可不写。
- 只支持 `.docx`：python-docx 打不开 `.docm`（宏）和 `.doc`（老二进制格式）。
"""
from __future__ import annotations

import copy
import io
import re
import zipfile

import docx  # type: ignore
from docx.oxml.ns import qn
from docx.table import Table
from docx.text.paragraph import Paragraph

MAX_OPS = 40
_XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"

OPS = ("replace_text", "set_paragraph", "insert_paragraphs", "delete_paragraphs",
       "set_cell", "add_table_rows", "delete_table_rows")
# 按坐标寻址的 op：别人插一段，¶12 就指向别人的正文了（过期写严格判定用）
COORDINATE_OPS = frozenset(OPS) - {"replace_text"}


class DocxEditError(Exception):
    pass


def is_docx_path(path: str) -> bool:
    return (path or "").lower().endswith(".docx")


def _open(raw: bytes):
    try:
        return docx.Document(io.BytesIO(raw))
    except Exception as e:
        raise DocxEditError(f"不是能解析的 Word（.docx）文件（{type(e).__name__}: {e}）。")


# ── 结构：正文段落 / 表格（含内容控件里的） ──────────────────────────────────


def _body_blocks(doc) -> list:
    """正文顶层的 w:p / w:tbl，按文档顺序；内容控件（w:sdt）里的展开。"""
    out = []

    def walk(parent):
        for ch in parent:
            if ch.tag == qn("w:p") or ch.tag == qn("w:tbl"):
                out.append(ch)
            elif ch.tag == qn("w:sdt"):
                content = ch.find(qn("w:sdtContent"))
                if content is not None:
                    walk(content)

    walk(doc.element.body)
    return out


def _nearest_p(el):
    cur = el.getparent()
    while cur is not None and cur.tag != qn("w:p"):
        cur = cur.getparent()
    return cur


def _segments(p) -> list[tuple[str, object, str]]:
    """段落自己的文字片段：("t", w:t, 文字) 可改；("x", 元素, "\\t"/"\\n") 不可改。
    文本框里嵌套的段落不算这一段的。"""
    segs = []
    for el in p.iter(qn("w:t"), qn("w:tab"), qn("w:br"), qn("w:cr")):
        if _nearest_p(el) is not p:
            continue
        if el.tag == qn("w:t"):
            segs.append(("t", el, el.text or ""))
        elif el.tag == qn("w:tab"):
            if el.getparent() is not None and el.getparent().tag == qn("w:r"):
                segs.append(("x", el, "\t"))
        else:
            segs.append(("x", el, "\n"))
    return segs


def _p_text(p) -> str:
    return "".join(s[2] for s in _segments(p))


def _style_name(doc, p) -> str:
    try:
        st = Paragraph(p, doc._body).style
        return st.name if st is not None else ""
    except Exception:
        return ""


def _is_heading(name: str) -> bool:
    n = (name or "").lower()
    return n.startswith("heading") or n == "title" or n.startswith("标题")


def _tc_vmerge(tc) -> str | None:
    tcPr = tc.find(qn("w:tcPr"))
    if tcPr is None:
        return None
    vm = tcPr.find(qn("w:vMerge"))
    if vm is None:
        return None
    return vm.get(qn("w:val")) or "continue"


def _rows(tbl) -> list:
    return tbl.findall(qn("w:tr"))


def _cells(tr) -> list:
    return tr.findall(qn("w:tc"))


def _cell_text(tc) -> str:
    return " / ".join(_p_text(p) for p in tc.findall(qn("w:p")) if _p_text(p).strip())


# ── 读视图 ─────────────────────────────────────────────────────────────────


def render(raw: bytes) -> str:
    doc = _open(raw)
    lines: list[str] = []
    pi = ti = 0
    for el in _body_blocks(doc):
        if el.tag == qn("w:p"):
            pi += 1
            text = _p_text(el)
            style = _style_name(doc, el)
            tag = f" [{style}]" if style and style.lower() not in ("normal", "正文") else ""
            pPr = el.find(qn("w:pPr"))
            if pPr is not None and pPr.find(qn("w:numPr")) is not None and "list" not in style.lower():
                tag += "（编号/项目符号）"
            extras = []
            if any(True for _ in el.iter(qn("w:drawing"))) or any(True for _ in el.iter("{urn:schemas-microsoft-com:vml}imagedata")):
                extras.append("含图片")
            if pPr is not None and pPr.find(qn("w:sectPr")) is not None:
                extras.append("分节符")
            ex = f"（{'、'.join(extras)}）" if extras else ""
            shown = text.replace("\n", "↵").replace("\t", "⇥") if text.strip() else "（空段）"
            lines.append(f"¶{pi}{tag}{ex} {shown}")
        else:
            ti += 1
            rows = _rows(el)
            width = max((len(_cells(r)) for r in rows), default=0)
            lines.append(f"\n[表{ti}] {len(rows)} 行 × {width} 列（edit_docx 按 表{ti} + 行号 + 列号 改）")
            lines.append("| 行 | " + " | ".join(str(i) for i in range(1, width + 1)) + " |")
            lines.append("|---|" + "---|" * width)
            for ri, tr in enumerate(rows, 1):
                cells = []
                for tc in _cells(tr):
                    if _tc_vmerge(tc) == "continue":
                        cells.append("〃（与上格合并）")
                    else:
                        cells.append(_cell_text(tc).replace("|", "\\|").replace("\n", " ") or " ")
                cells += [" "] * (width - len(cells))
                lines.append(f"| {ri} | " + " | ".join(cells) + " |")
            lines.append("")
    tracked = _count(doc.element.body, ("w:ins", "w:del"))
    head = []
    if tracked:
        head.append(f"ℹ️ 文档里有 {tracked} 处修订痕迹（未接受的修改）；上面显示的是含插入、不含删除的文字。")
    hf = _header_footer_texts(doc)
    if hf:
        head.append("页眉页脚（只能用 replace_text 改）：" + "；".join(hf[:6]))
    return ("\n".join(head) + "\n\n" if head else "") + "\n".join(lines).strip() + "\n"


def _header_footer_paragraphs(doc) -> list:
    seen = set()
    out = []
    for sec in doc.sections:
        for part in (sec.header, sec.footer, sec.first_page_header, sec.first_page_footer,
                     sec.even_page_header, sec.even_page_footer):
            try:
                if part.is_linked_to_previous:
                    continue
                el = part._element
            except Exception:
                continue
            if id(el) in seen:
                continue
            seen.add(id(el))
            out.extend(el.iter(qn("w:p")))
    return out


def _header_footer_texts(doc) -> list[str]:
    return [t for t in (_p_text(p).strip() for p in _header_footer_paragraphs(doc)) if t]


def _count(el, tags) -> int:
    return sum(1 for _ in el.iter(*[qn(t) for t in tags]))


# ── 文字替换（跨 run，只动不同的字） ─────────────────────────────────────────


def _locate(segs, pos: int, *, end: bool) -> tuple[int, int] | None:
    """全文偏移 → (可改片段下标, 片段内偏移)。end=True 时 pos 是开区间右端。"""
    start = 0
    for i, (kind, _el, text) in enumerate(segs):
        stop = start + len(text)
        if kind == "t":
            if (not end and start <= pos < stop) or (end and start < pos <= stop):
                return i, pos - start
        start = stop
    return None


def _set_t(t, text: str) -> None:
    t.text = text
    if text != text.strip() or "  " in text:
        t.set(_XML_SPACE, "preserve")


def _replace_in_paragraph(p, find: str, replace: str, limit: int | None) -> tuple[int, int]:
    """返回 (替换成功数, 跨过制表符/换行而放弃的处数)。从右往左做，偏移不失效。"""
    segs = _segments(p)
    full = "".join(s[2] for s in segs)
    hits = [m.start() for m in re.finditer(re.escape(find), full)]
    if limit is not None:
        hits = hits[:limit]
    done = skipped = 0
    pre = 0
    while pre < min(len(find), len(replace)) and find[pre] == replace[pre]:
        pre += 1
    suf = 0
    while suf < min(len(find), len(replace)) - pre and find[-1 - suf] == replace[-1 - suf]:
        suf += 1
    mid = replace[pre:len(replace) - suf]
    for s in reversed(hits):
        a, b = s + pre, s + len(find) - suf          # 真正要换掉的 [a, b)
        # 跨过不可改片段（制表符 / 换行）的放弃
        cur = 0
        crosses = False
        for kind, _el, text in segs:
            if kind == "x" and a <= cur < b:
                crosses = True
            cur += len(text)
        if crosses:
            skipped += 1
            continue
        if a == b:                                   # 纯插入：贴在前一个字所在的片段末尾
            loc = _locate(segs, a, end=True) if a > 0 else _locate(segs, a, end=False)
            if loc is None:
                loc = _locate(segs, a, end=False)
            if loc is None:
                skipped += 1
                continue
            i, off = loc
            t = segs[i][1]
            old = t.text or ""
            _set_t(t, old[:off] + mid + old[off:])
        else:
            la, lb = _locate(segs, a, end=False), _locate(segs, b, end=True)
            if la is None or lb is None:
                skipped += 1
                continue
            (i, oa), (j, ob) = la, lb
            if i == j:
                t = segs[i][1]
                old = t.text or ""
                _set_t(t, old[:oa] + mid + old[ob:])
            else:
                ti = segs[i][1]
                _set_t(ti, (ti.text or "")[:oa] + mid)
                for k in range(i + 1, j):
                    if segs[k][0] == "t":
                        _set_t(segs[k][1], "")
                tj = segs[j][1]
                _set_t(tj, (tj.text or "")[ob:])
        done += 1
        segs = _segments(p)                          # 片段文字已变，重取
    return done, skipped


# ── 整段改写 / 新段落 ────────────────────────────────────────────────────────


def _first_rpr(p):
    """参照段的主体字符格式：取**字数最多**的那个 run，不是第一个——段首常是一处加粗
    强调（「注意：」），照抄它新段落就整段加粗了。"""
    best, best_len = None, -1
    for r in p.iter(qn("w:r")):
        if _nearest_p(r) is not p:
            continue
        n = sum(len(t.text or "") for t in r.findall(qn("w:t")))
        if n > best_len and r.find(qn("w:t")) is not None:
            best, best_len = r, n
    if best is None:
        return None
    rpr = best.find(qn("w:rPr"))
    return copy.deepcopy(rpr) if rpr is not None else None


def _set_paragraph_text(p, text: str) -> None:
    segs = _segments(p)
    ts = [s[1] for s in segs if s[0] == "t"]
    # 制表符 / 普通换行属于旧文字的排版，整段换掉时一起去掉；分页符留着
    for kind, el, _ in segs:
        if kind == "x" and not (el.tag == qn("w:br") and el.get(qn("w:type")) == "page"):
            el.getparent().remove(el)
    if ts:
        _set_t(ts[0], text)
        for t in ts[1:]:
            _set_t(t, "")
        return
    r = p.makeelement(qn("w:r"), {})
    t = r.makeelement(qn("w:t"), {})
    _set_t(t, text)
    r.append(t)
    p.append(r)


def _new_paragraph(like_p, text: str, ppr=None, rpr=None, style_id: str | None = None):
    p = like_p.makeelement(qn("w:p"), {})
    if ppr is not None:
        ppr = copy.deepcopy(ppr)
        sect = ppr.find(qn("w:sectPr"))
        if sect is not None:
            ppr.remove(sect)
        p.append(ppr)
    if style_id:
        ppr = p.find(qn("w:pPr"))
        if ppr is None:
            ppr = p.makeelement(qn("w:pPr"), {})
            p.insert(0, ppr)
        for old in ppr.findall(qn("w:pStyle")):
            ppr.remove(old)
        for old in ppr.findall(qn("w:numPr")):   # 换了样式就别带着原段的编号
            ppr.remove(old)
        st = ppr.makeelement(qn("w:pStyle"), {qn("w:val"): style_id})
        ppr.insert(0, st)
    if text:
        r = p.makeelement(qn("w:r"), {})
        if rpr is not None:
            r.append(copy.deepcopy(rpr))
        t = r.makeelement(qn("w:t"), {})
        _set_t(t, text)
        r.append(t)
        p.append(r)
    return p


_CN_STYLE = {"正文": "Normal", "标题": "Title"}


def _resolve_style(doc, name: str) -> tuple[str | None, str | None]:
    """样式名 → (style_id, 报错)。认英文名、中文「标题 N」、style_id，大小写不敏感。"""
    n = (name or "").strip()
    if not n:
        return None, None
    m = re.fullmatch(r"标题\s*(\d)", n)
    cand = {n.lower(), _CN_STYLE.get(n, n).lower()}
    if m:
        cand.add(f"heading {m.group(1)}")
    from docx.enum.style import WD_STYLE_TYPE
    paras = [s for s in doc.styles if getattr(s, "type", None) == WD_STYLE_TYPE.PARAGRAPH]
    for s in paras:
        if (s.name or "").lower() in cand or (s.style_id or "").lower() in cand:
            return s.style_id, None
    used = []
    for el in _body_blocks(doc):
        if el.tag == qn("w:p"):
            sn = _style_name(doc, el)
            if sn and sn not in used:
                used.append(sn)
    return None, f"样式 '{n}' 在这份文档里不存在；文档里用到的段落样式：{'、'.join(used[:15]) or '（无）'}"


def _lines(text) -> list[str]:
    return str(text if text is not None else "").replace("\r\n", "\n").split("\n")


# ── 主入口 ─────────────────────────────────────────────────────────────────


_DOC_COUNTS = (
    ("图片", ("w:drawing",)),
    ("批注锚点", ("w:commentRangeStart",)),
    ("书签", ("w:bookmarkStart",)),
    ("域（目录/页码/交叉引用）", ("w:fldChar", "w:fldSimple")),
    ("脚注引用", ("w:footnoteReference",)),
)


def _int(v, what: str) -> int:
    try:
        n = int(v)
    except (TypeError, ValueError):
        raise DocxEditError(f"{what} 要是整数，收到 {v!r}。")
    return n


def apply_ops(raw: bytes, ops, accept_loss: bool = False) -> tuple[bytes | None, dict]:
    if not isinstance(ops, list) or not ops:
        raise DocxEditError("ops 不能为空。")
    if len(ops) > MAX_OPS:
        raise DocxEditError(f"一次最多 {MAX_OPS} 条 op，收到 {len(ops)} 条；分几次调用。")
    doc = _open(raw)
    blocks = _body_blocks(doc)
    paras = [el for el in blocks if el.tag == qn("w:p")]
    tables = [el for el in blocks if el.tag == qn("w:tbl")]
    table_rows = [list(_rows(t)) for t in tables]
    body = doc.element.body
    before = {label: _count(body, tags) for label, tags in _DOC_COUNTS}
    done: list[str] = []
    failed: list[str] = []

    def para(n, what="paragraph"):
        n = _int(n, what)
        if not 1 <= n <= len(paras):
            raise DocxEditError(f"¶{n} 不存在（正文共 {len(paras)} 段）。")
        p = paras[n - 1]
        if p.getparent() is None:
            raise DocxEditError(f"¶{n} 已被本次前面的 op 删掉了。")
        return n, p

    def table(k):
        k = _int(k, "table")
        if not 1 <= k <= len(tables):
            raise DocxEditError(f"表{k} 不存在（正文共 {len(tables)} 张表）。")
        return k, tables[k - 1]

    def row(k, r):
        r = _int(r, "row")
        rows = table_rows[k - 1]
        if not 1 <= r <= len(rows):
            raise DocxEditError(f"表{k} 没有第 {r} 行（共 {len(rows)} 行）。")
        tr = rows[r - 1]
        if tr.getparent() is None:
            raise DocxEditError(f"表{k} 第 {r} 行已被本次前面的 op 删掉了。")
        return r, tr

    for idx, op in enumerate(ops, 1):
        if not isinstance(op, dict):
            failed.append(f"#{idx}：不是对象")
            continue
        kind = op.get("op")
        try:
            if kind == "replace_text":
                find = op.get("find")
                if not isinstance(find, str) or not find:
                    raise DocxEditError("find 不能为空。")
                repl = op.get("replace")
                repl = "" if repl is None else str(repl)
                if "\n" in find or "\n" in repl:
                    raise DocxEditError("find / replace 不能跨段（含换行）；分段的改动用 set_paragraph / insert_paragraphs。")
                scope = op.get("paragraphs")
                if scope:
                    targets = [para(n)[1] for n in scope]
                else:
                    targets = [el for el in body.iter(qn("w:p"))] + _header_footer_paragraphs(doc)
                limit = 1 if op.get("first_only") else None
                n_done = n_skip = 0
                for p in targets:
                    d, s = _replace_in_paragraph(p, find, repl, None if limit is None else limit - n_done)
                    n_done += d
                    n_skip += s
                    if limit is not None and n_done >= limit:
                        break
                if n_done == 0:
                    hint = ""
                    norm = re.sub(r"\s+", "", find)
                    if n_skip:
                        hint = f"（有 {n_skip} 处匹配但跨过了制表符/换行，改不了：分段改用 set_paragraph）"
                    elif norm != find and any(norm in re.sub(r"\s+", "", _p_text(p)) for p in targets):
                        hint = "（去掉空白后能匹配：原文的空格/换行和 find 不一致，照读视图逐字抄）"
                    raise DocxEditError(f"未找到 '{find[:60]}'{hint}")
                done.append(f"替换 '{find[:40]}' → '{repl[:40]}' {n_done} 处"
                            + (f"（另有 {n_skip} 处跨过制表符/换行没改）" if n_skip else ""))
                if n_skip:
                    failed.append(f"#{idx}：'{find[:40]}' 有 {n_skip} 处跨过制表符/换行没改")

            elif kind == "set_paragraph":
                n, p = para(op.get("paragraph"))
                text = op.get("text")
                if text is None:
                    raise DocxEditError("缺 text。")
                text = str(text)
                if "\n" in text:
                    raise DocxEditError("text 不能含换行（一段就是一段）；要拆成几段，改第一段再 insert_paragraphs。")
                _set_paragraph_text(p, text)
                done.append(f"¶{n} 改写为「{text[:40]}」")

            elif kind == "insert_paragraphs":
                items = op.get("paragraphs")
                if not isinstance(items, list) or not items:
                    raise DocxEditError("paragraphs 不能为空（字符串，或 {text, style}）。")
                if op.get("after") is not None:
                    n, anchor = para(op.get("after"), "after")
                    where = f"¶{n} 之后"
                elif op.get("before") is not None:
                    n, anchor = para(op.get("before"), "before")
                    where = f"¶{n} 之前"
                else:
                    raise DocxEditError("要给 after 或 before（段落号）。")
                # 格式参照：锚点段不是标题就照它；是标题就照它后面那段正文；都不行就用文档默认
                ref = anchor
                if _is_heading(_style_name(doc, anchor)):
                    nxt = paras[n] if n < len(paras) else None
                    ref = nxt if nxt is not None and nxt.getparent() is not None and not _is_heading(_style_name(doc, nxt)) else None
                ref_ppr = ref.find(qn("w:pPr")) if ref is not None else None
                ref_rpr = _first_rpr(ref) if ref is not None else None
                new_ps = []
                for it in items:
                    text, style = (it.get("text"), it.get("style")) if isinstance(it, dict) else (it, None)
                    sid = None
                    if style:
                        sid, err = _resolve_style(doc, str(style))
                        if err:
                            raise DocxEditError(err)
                    for line in _lines(text):
                        new_ps.append(_new_paragraph(
                            anchor, line,
                            ppr=None if sid else ref_ppr, rpr=None if sid else ref_rpr, style_id=sid,
                        ))
                if op.get("after") is not None:
                    cur = anchor
                    for np_ in new_ps:
                        cur.addnext(np_)
                        cur = np_
                else:
                    for np_ in new_ps:
                        anchor.addprevious(np_)
                ref_note = "" if ref is None else (f"，格式照 ¶{paras.index(ref) + 1}" if ref in paras else "")
                done.append(f"在 {where} 插入 {len(new_ps)} 段{ref_note}")

            elif kind == "delete_paragraphs":
                a = _int(op.get("from", op.get("paragraph")), "from")
                b = _int(op.get("to", a), "to")
                if b < a:
                    raise DocxEditError(f"to（{b}）小于 from（{a}）。")
                targets = [para(n) for n in range(a, b + 1)]
                for n, p in targets:
                    pPr = p.find(qn("w:pPr"))
                    if pPr is not None and pPr.find(qn("w:sectPr")) is not None:
                        raise DocxEditError(f"¶{n} 带分节符（页面方向/页眉页脚在这里切换），删了会合并两节——请用户在 Word 里删。")
                for _n, p in targets:
                    p.getparent().remove(p)
                done.append(f"删除 ¶{a}" + (f"–¶{b}" if b > a else "") + f"（{len(targets)} 段）")

            elif kind == "set_cell":
                k, tbl = table(op.get("table"))
                r, tr = row(k, op.get("row"))
                c = _int(op.get("col"), "col")
                tcs = _cells(tr)
                if not 1 <= c <= len(tcs):
                    raise DocxEditError(f"表{k} 第 {r} 行没有第 {c} 列（这一行 {len(tcs)} 格）。")
                tc = tcs[c - 1]
                if _tc_vmerge(tc) == "continue":
                    raise DocxEditError(f"表{k} ({r},{c}) 是纵向合并的延续格，改它上方的起始格。")
                if tc.find(qn("w:tbl")) is not None:
                    raise DocxEditError(f"表{k} ({r},{c}) 里嵌着表格，改不了整格；用 replace_text 改里面的字。")
                ps = tc.findall(qn("w:p"))
                lines = _lines(op.get("text"))
                first = ps[0]
                rpr = _first_rpr(first)
                _set_paragraph_text(first, lines[0])
                for extra in ps[1:]:
                    tc.remove(extra)
                cur = first
                for line in lines[1:]:
                    np_ = _new_paragraph(first, line, ppr=first.find(qn("w:pPr")), rpr=rpr)
                    cur.addnext(np_)
                    cur = np_
                done.append(f"表{k} ({r},{c}) 改为「{' / '.join(lines)[:40]}」")

            elif kind == "add_table_rows":
                k, tbl = table(op.get("table"))
                rows_in = op.get("rows")
                if not isinstance(rows_in, list) or not rows_in or not all(isinstance(x, list) for x in rows_in):
                    raise DocxEditError("rows 要是二维数组 [[…], […]]。")
                if op.get("after_row") is not None:
                    r, tpl = row(k, op.get("after_row"))
                else:
                    live = _rows(tbl)
                    tpl, r = live[-1], len(table_rows[k - 1])
                width = len(_cells(tpl))
                cur = tpl
                for vals in rows_in:
                    if len(vals) > width:
                        raise DocxEditError(f"一行给了 {len(vals)} 个值，参照行只有 {width} 格。")
                    nr = copy.deepcopy(tpl)
                    trPr = nr.find(qn("w:trPr"))
                    if trPr is not None:
                        for h in trPr.findall(qn("w:tblHeader")):
                            trPr.remove(h)
                    for ci, tc in enumerate(_cells(nr)):
                        tcPr = tc.find(qn("w:tcPr"))
                        if tcPr is not None:
                            for vm in tcPr.findall(qn("w:vMerge")):
                                tcPr.remove(vm)
                        ps = tc.findall(qn("w:p"))
                        for extra in ps[1:]:
                            tc.remove(extra)
                        _set_paragraph_text(ps[0], "" if ci >= len(vals) or vals[ci] is None else str(vals[ci]))
                    cur.addnext(nr)
                    cur = nr
                done.append(f"表{k} 在第 {r} 行后加 {len(rows_in)} 行（格式照第 {r} 行）")

            elif kind == "delete_table_rows":
                k, tbl = table(op.get("table"))
                rs = op.get("rows")
                if not isinstance(rs, list) or not rs:
                    raise DocxEditError("rows 要是行号数组。")
                targets = [row(k, x) for x in rs]
                if len(targets) >= len(_rows(tbl)):
                    raise DocxEditError(f"不能删掉表{k} 的全部行。")
                for r, tr in targets:
                    if any(_tc_vmerge(tc) for tc in _cells(tr)):
                        raise DocxEditError(f"表{k} 第 {r} 行有纵向合并的单元格，删了会错位；改成清空，或请用户在 Word 里删。")
                for _r, tr in targets:
                    tr.getparent().remove(tr)
                done.append(f"表{k} 删除第 {'、'.join(str(r) for r, _ in targets)} 行")

            else:
                raise DocxEditError(f"不认识的 op '{kind}'（可用：{'、'.join(OPS)}）。")
        except DocxEditError as e:
            failed.append(f"#{idx} {kind}：{e}")

    report: dict = {"done": done, "failed": failed}
    if not done:
        return None, report

    # 正文最后一个块不能是表格（Word 要求表后有段落），删段删到这一步时补一个空段
    blocks_after = [ch for ch in body if ch.tag in (qn("w:p"), qn("w:tbl"))]
    if blocks_after and blocks_after[-1].tag == qn("w:tbl"):
        blocks_after[-1].addnext(blocks_after[-1].makeelement(qn("w:p"), {}))

    after = {label: _count(body, tags) for label, tags in _DOC_COUNTS}
    removed = [f"{label} {before[label] - after[label]} 个" for label in before if after[label] < before[label]]
    if removed:
        report["removed"] = removed

    buf = io.BytesIO()
    doc.save(buf)
    data = buf.getvalue()
    lost = sorted(set(_part_names(raw)) - set(_part_names(data)))
    if lost:
        report["lost"] = lost
        if not accept_loss:
            report["blocked_by_loss"] = True
            return None, report
    return data, report


def _part_names(raw: bytes) -> list[str]:
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            return [n for n in zf.namelist() if not n.endswith("/")]
    except zipfile.BadZipFile:
        return []


def format_report(path: str, report: dict, written: bool) -> str:
    done, failed = report.get("done") or [], report.get("failed") or []
    if report.get("blocked_by_loss"):
        return (
            f"没有写入 '{path}'：改完保存会丢掉这些内部部件：{'、'.join(report.get('lost') or [])}。\n"
            "先 ask_user 说清会丢什么，用户同意再带 accept_loss: true 重试。"
        )
    if not written:
        return f"一处都没改成 '{path}'。\n没落地的：\n" + "\n".join(f"- {f}" for f in failed)
    out = [f"已改 '{path}'（改前已存快照，可 rollback_file）："] + [f"- {d}" for d in done]
    if report.get("removed"):
        out.append(
            "⚠️ 随删除一起没了的：" + "、".join(report["removed"])
            + "。删掉书签 / 域会让目录、交叉引用显示「错误！未找到引用源」，如果是这样要告诉用户在 Word 里更新域（F9）。"
        )
    if failed:
        out.append("没落地的：")
        out += [f"- {f}" for f in failed]
    out.append("段落号以本次调用前为准；接着改的话先 read_file 重新取坐标。")
    return "\n".join(out)
