"""长文档：解析一次存下来、按页 / 行定位、文档内搜索、记读到哪了。

以前 read_file 每次续读都把 docx / pdf 整份重新解析一遍，只能按行号翻，文档里搜不了，也没人记读过哪些页：
128K 的模型一次只拿得到 1.28 万字，300 页的 PDF 要续读二十多次，中途一压缩，模型就分不清自己读过哪些、
拿前几十页答全文。这里把这几件事放进程序，不靠模型自己记：
- Doc：一份文档渲染成带行号的文本（和 read_file 给模型的一模一样），外加页 → 行的对应、目录、哪些页是扫描件；
- load：按「路径 + 修改时间 + 大小」缓存（内存里留最近几份，数据目录里留 30 天 / 500 MB）；
- grep：在渲染文本里搜，命中带页码；PDF 里被换行拆开的词也搜得到；
- Ledger：这次对话里每份长文档哪些行给过模型。读取结果末尾、压缩提示、下一轮的系统提示里都带上，
  压缩或隔天再问都知道从哪接着读。
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

VERSION = 1  # 渲染格式（行的写法、页标记）变了就加一：旧缓存自动作废
CACHE_DAYS = 30
CACHE_BYTES = 500 * 1024 * 1024
MEM_DOCS = 6
SCANNED_LINE = "（这一页是扫描件 / 图片，没有可读的文字）"
OUTLINE_MAX = 40
SCAN_IMAGES = 4  # 一次最多把几页扫描件渲染成图片给模型看
CARD_MAX = 2400  # 文档卡最多占这么多字（再多就挤掉正文了）
LEDGER_DOCS = 12

_PDF_PAGE = re.compile(r"^--- 第 (\d+) 页 ---$")
_PPT_PAGE = re.compile(r"^## 第 (\d+) 页(?:：(.*))?$")
_DOCX_HEAD = re.compile(r"^¶\d+ \[(?:(?:heading|标题)\s*([1-9])|(title|标题))\]\S*\s+(.+)$", re.I)
_DOCX_PREFIX = re.compile(r"^¶\d+(?: \[[^\]]*\])?(?:（[^）]*）)* ")
_MD_HEAD = re.compile(r"^(#{1,3})\s+(.+)$")
_NUM = "一二三四五六七八九十百零〇两0-9"
_CHAPTER = re.compile(rf"^第[{_NUM}]+(?:[章编篇]|部分)(?:\s|　|$|[^，。；,;]{{0,40}}$)")
_SECTION = re.compile(r"^[一二三四五六七八九十]{1,3}、\S")
_TOC_LINE = re.compile(r"[.．·…]{3,}\s*\d+\s*$")


class DocError(Exception):
    """打不开 / 解析不了：话直接给模型看。"""


@dataclass
class Doc:
    name: str
    kind: str  # pdf | docx | pptx | text
    lines: list[str]
    scanned: list[int] = field(default_factory=list)  # 没有文字层的页码
    sig: str = ""
    pages: list[int] = field(default_factory=list)  # 第 k 页从第几行开始（行号从 1 起）；没有页的概念就是空
    outline: list[tuple[int, int, str]] = field(default_factory=list)  # (行号, 层级, 标题)
    chars: int = 0

    def __post_init__(self) -> None:
        self.chars = sum(len(ln) + 1 for ln in self.lines)
        marker = _PDF_PAGE if self.kind == "pdf" else _PPT_PAGE if self.kind == "pptx" else None
        if marker is not None:
            for i, ln in enumerate(self.lines, 1):
                m = marker.match(ln)
                if m and int(m.group(1)) == len(self.pages) + 1:  # 只认连着编的：正文里碰巧有一行长得像页标记的不算
                    self.pages.append(i)
        self.outline = _outline(self)

    # ---- 页和行 ----
    def page_of(self, line: int) -> int:
        """第 line 行在第几页；没有页的文档返回 0。"""
        lo, hi = 0, len(self.pages)
        while lo < hi:
            mid = (lo + hi) // 2
            if self.pages[mid] <= line:
                lo = mid + 1
            else:
                hi = mid
        return lo

    def page_lines(self, a: int, b: int) -> tuple[int, int]:
        """第 a–b 页对应的行范围（含两头）。"""
        a = max(1, min(a, len(self.pages)))
        b = max(a, min(b, len(self.pages)))
        end = self.pages[b] - 1 if b < len(self.pages) else len(self.lines)
        return self.pages[a - 1], end

    def where(self, line: int) -> str:
        p = self.page_of(line)
        return f"第 {p} 页" if p else ""

    def span(self, s: int, e: int) -> str:
        """一段行范围怎么跟人说：有页说页，没页说行。"""
        if self.pages:
            a, b = max(self.page_of(s), 1), max(self.page_of(e), 1)
            return f"第 {a} 页" if a == b else f"第 {a}–{b} 页"
        return f"第 {s}–{e} 行"


# ---- 目录 ----
def _outline(doc: Doc) -> list[tuple[int, int, str]]:
    out: list[tuple[int, int, str]] = []
    if doc.kind == "pptx":
        for i, ln in enumerate(doc.lines, 1):
            m = _PPT_PAGE.match(ln)
            if m and m.group(2):
                out.append((i, 1, m.group(2).strip()[:60]))
        return out
    if doc.kind == "docx":
        for i, ln in enumerate(doc.lines, 1):
            m = _DOCX_HEAD.match(ln)
            if m and int(m.group(1) or 1) <= 3:
                out.append((i, int(m.group(1) or 1), m.group(3).strip()[:60]))
    elif doc.kind == "text":
        for i, ln in enumerate(doc.lines, 1):
            m = _MD_HEAD.match(ln)
            if m:
                out.append((i, len(m.group(1)), m.group(2).strip()[:60]))
    if len(out) >= 3:
        return out
    # 没用标题样式的公文、PDF：按「第X章」「一、」认
    found: list[tuple[int, int, str]] = []
    for i, ln in enumerate(doc.lines, 1):
        t = _DOCX_PREFIX.sub("", ln).strip() if doc.kind == "docx" else ln.strip()
        if not t or len(t) > 60 or _TOC_LINE.search(t):
            continue
        if _CHAPTER.match(t):
            found.append((i, 1, t))
        elif _SECTION.match(t) and len(t) <= 40 and not t.endswith(("。", "；", "，", ";", ",")):
            found.append((i, 2, t))
    if not any(lv == 1 for _, lv, _ in found):
        found = [(i, 1, t) for i, _, t in found]
    return found if len(found) >= 2 else out


def _ranges(nums: list[int]) -> str:
    """[1,2,3,7,9,10] → 「1–3、7、9–10」"""
    out, i = [], 0
    nums = sorted(set(nums))
    while i < len(nums):
        j = i
        while j + 1 < len(nums) and nums[j + 1] == nums[j] + 1:
            j += 1
        out.append(str(nums[i]) if i == j else f"{nums[i]}–{nums[j]}")
        i = j + 1
    return "、".join(out)


def _wan(n: int) -> str:
    return f"{n / 10000:.1f} 万字" if n >= 10000 else f"{n} 字"


def card(doc: Doc, path: str, read_cap: int, digest_at: int = 0, vision: bool = False) -> str:
    """长文档第一次读时放在最前面：多大、怎么读、目录。digest_at：有分段摘记工具时，超过这么多字就让模型用它。"""
    n_pages = len(doc.pages)
    size = (f"共 {n_pages} 页、" if n_pages else f"共 {len(doc.lines)} 行、") + f"约 {_wan(doc.chars)}"
    per = ""
    if n_pages:
        per = f"（约 {max(1, int(read_cap / max(doc.chars / n_pages, 1)))} 页）"
    eg = min(12, max(n_pages - 1, 1))
    how_range = f'read_file(pages="{eg}-{eg + 1}")（换成搜到的页码）' if n_pages else "read_file(start_line=…, end_line=…)"
    head = [f"[长文档：{doc.name}，{size}；一次最多给约 {_wan(read_cap)}{per}，下面只是开头一段。",
            f"- 找具体内容（某一条、某个词、某个数）：先 search_files(pattern=…, path=\"{path}\") 搜出位置，再 {how_range} 只读那一段，不要整份读。",
            (f"- 要通读 / 总结 / 全文核对：这份文档比你一次装得下的还大，用 digest_document(path=\"{path}\", goal=…) 让程序分段摘记后交给你，"
             "不要自己一段段读到底；没读过的部分不要下结论。") if digest_at and doc.chars > digest_at else
            "- 要通读 / 总结：按目录一段一段往下读，每读完一段先把要点（条款号、数字、页码）写进回复再读下一段；没读过的部分不要下结论。"]
    # 评测里 27B 读了一段之后常转去写脚本、装 pypdf 自己解析：又慢又要用户点确认，读出来的还没有页码
    head.append("- 不要另写脚本、另装库来读这份文档：它已经解析好了，read_file / search_files"
                + (" / digest_document" if digest_at else "") + " 拿到的就是全部文字。")
    if doc.scanned:
        look = (f"用得上就 read_file(pages=…) 单独读那几页，会把页面当图片给你看（一次最多 {SCAN_IMAGES} 页）；没看的" if vision else "")
        head.append(f"- 第 {_ranges(doc.scanned)} 页是扫描件，读不出文字：{look}回复里要说明这些页没看到。")
    items = doc.outline
    if len(items) > OUTLINE_MAX and any(lv > 1 for _, lv, _ in items):
        top = min(lv for _, lv, _ in items)
        items = [x for x in items if x[1] == top]
    body: list[str] = []
    if items:
        body.append("目录（程序按标题认出来的，可能不全）：")
        used = sum(len(x) + 1 for x in head) + len(body[0]) + 60
        for k, (ln, lv, title) in enumerate(items):
            pos = doc.where(ln) or f"第 {ln} 行"
            row = f"{'  ' * (lv - 1)}{pos}  {title}"
            if k >= OUTLINE_MAX or used + len(row) + 1 > CARD_MAX:
                body.append(f"…（还有 {len(items) - k} 项，用 search_files 搜章节名）")
                break
            body.append(row)
            used += len(row) + 1
    return "\n".join(head + body) + "]\n\n"


# ---- 页码参数 ----
def parse_pages(spec, n_pages: int) -> tuple[int, int]:
    """"12" / "12-30" / "84-" → (起, 止)。写错了抛 DocError。"""
    s = str(spec).strip().replace("—", "-").replace("–", "-").replace("~", "-").replace("至", "-").replace("到", "-")
    m = re.fullmatch(r"(\d+)\s*(?:(-)\s*(\d+)?)?", s)
    if not m:
        raise DocError(f"pages 写成「起-止」这样的页码范围，如 \"12-30\"、\"84-\"、\"7\"（收到的是 {spec!r}）")
    a = int(m.group(1))
    b = int(m.group(3)) if m.group(3) else (n_pages if m.group(2) else a)
    if a < 1 or a > n_pages:
        raise DocError(f"这份文档只有 {n_pages} 页，没有第 {a} 页")
    return a, max(a, min(b, n_pages))


# ---- 解析 PDF ----
def parse_pdf(raw: bytes, progress: Callable[[int, int], None] | None = None,
              should_stop: Callable[[], bool] | None = None) -> tuple[str, list[int]]:
    """按页提取文字。返回（文本，没有文字层的页码）。每页开头一行「--- 第 N 页 ---」。"""
    import pdfplumber

    parts: list[str] = []
    scanned: list[int] = []
    last = time.monotonic()
    try:
        pdf = pdfplumber.open(io.BytesIO(raw))
    except Exception as e:  # noqa: BLE001 — 加密的、坏的
        raise DocError(f"这份 PDF 打不开（加密了或者文件坏了：{type(e).__name__}）") from e
    with pdf:
        n = len(pdf.pages)
        for i, pg in enumerate(pdf.pages, 1):
            if should_stop and should_stop():
                raise DocError("用户点了停止，没解析完")
            try:
                text = (pg.extract_text() or "").strip()
                has_image = bool(pg.images)
            except Exception:  # noqa: BLE001 — 个别页坏了不拖垮整份
                text, has_image = "", True
            if len(text) < 10 and has_image:
                scanned.append(i)
                text = SCANNED_LINE
            parts.append(f"--- 第 {i} 页 ---\n{text}")
            try:
                pg.close()  # 不关的话每页的对象都缓存着，几百页能吃掉几个 G
            except Exception:  # noqa: BLE001
                pass
            if progress and time.monotonic() - last > 1.0:
                last = time.monotonic()
                progress(i, n)
    return "\n\n".join(parts), scanned


def render_pages(p: Path, pages: list[int], max_side: int = 1600) -> list[bytes]:
    """把 PDF 的几页渲染成 JPEG（给能看图的模型看扫描页）。渲染不了（缺 pypdfium2、文件坏了）返回已经成的那几张。"""
    out: list[bytes] = []
    try:
        import pdfplumber

        with pdfplumber.open(p) as pdf:
            for k in pages:
                im = pdf.pages[k - 1].to_image(resolution=120).original.convert("RGB")
                im.thumbnail((max_side, max_side))
                buf = io.BytesIO()
                im.save(buf, "JPEG", quality=80)
                out.append(buf.getvalue())
    except Exception:  # noqa: BLE001 — 看不成图不影响读文字
        pass
    return out


# ---- 缓存 ----
_mem: "OrderedDict[str, Doc]" = OrderedDict()
_mem_lock = threading.Lock()
_key_locks: dict[str, threading.Lock] = {}
_pruned: set[str] = set()


def signature(p: Path) -> str:
    st = p.stat()
    return hashlib.sha1(f"{VERSION}|{os.path.abspath(p)}|{st.st_mtime_ns}|{st.st_size}".encode("utf-8", "replace")).hexdigest()[:20]


def _prune(d: Path) -> None:
    """超过 30 天没用的删掉；总量超了从最久没用的删起。一个进程只做一次。"""
    if str(d) in _pruned:
        return
    _pruned.add(str(d))
    try:
        files = [(f, f.stat()) for f in d.glob("*.json")]
    except OSError:
        return
    now, total = time.time(), 0
    for f, st in sorted(files, key=lambda x: -x[1].st_mtime):
        total += st.st_size
        if now - st.st_mtime > CACHE_DAYS * 86400 or total > CACHE_BYTES:
            try:
                f.unlink()
            except OSError:
                pass


def load(p: Path, kind: str, parse: Callable[[bytes], "str | tuple[str, list[int]]"], cache_dir: Path | None = None) -> Doc:
    """读一份要解析的文档（docx / pdf / pptx）。parse(原始字节) → 文本，或（文本，扫描页）。
    同一份文件（路径、修改时间、大小都没变）只解析一次。"""
    sig = signature(p)
    with _mem_lock:
        if sig in _mem:
            _mem.move_to_end(sig)
            return _mem[sig]
        lock = _key_locks.setdefault(sig, threading.Lock())
    with lock:  # 并行读同一份文件：只解析一次，其余的等着拿结果
        with _mem_lock:
            if sig in _mem:
                return _mem[sig]
        doc = None
        f = cache_dir / f"{sig}.json" if cache_dir else None
        if f is not None and f.is_file():
            try:
                d = json.loads(f.read_text(encoding="utf-8"))
                doc = Doc(p.name, kind, d["text"].split("\n"), list(d.get("scanned") or []), sig)
                os.utime(f)  # 记一下最近用过
            except (OSError, ValueError, KeyError, TypeError):
                doc = None
        if doc is None:
            got = parse(p.read_bytes())
            text, scanned = got if isinstance(got, tuple) else (got, [])
            doc = Doc(p.name, kind, text.split("\n"), scanned, sig)
            if f is not None:
                try:
                    f.parent.mkdir(parents=True, exist_ok=True)
                    _prune(f.parent)
                    tmp = f.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
                    tmp.write_text(json.dumps({"name": p.name, "text": text, "scanned": scanned}, ensure_ascii=False), encoding="utf-8")
                    os.replace(tmp, f)
                except OSError:
                    pass  # 缓存写不了不影响这次读
        with _mem_lock:
            _mem[sig] = doc
            while len(_mem) > MEM_DOCS:
                _mem.popitem(last=False)
            _key_locks.pop(sig, None)
        return doc


def from_text(name: str, text: str) -> Doc:
    """纯文本文件：不缓存（读起来本来就快），只为了统一走目录 / 账本。"""
    return Doc(name, "text", text.splitlines())


# ---- 搜 ----
def grep(doc: Doc, rx: "re.Pattern[str]", limit: int) -> list[tuple[int, str]]:
    """返回 [(行号, 那一行)]。PDF 的行是版面上的行，一个词常被换行拆成两半：相邻两行拼起来再搜一次，
    命中跨在行尾的算在前一行上，并把下一行接出来给模型看。"""
    hits: list[tuple[int, str]] = []
    lines = doc.lines
    join = doc.kind == "pdf"

    def following(i: int) -> str:
        """PDF 里接在第 i 行后面的那一行正文：跳过空行和页标记（一句话也会跨页）。"""
        for j in range(i + 1, min(i + 5, len(lines))):
            if lines[j].strip() and not _PDF_PAGE.match(lines[j]):
                return "" if lines[j] == SCANNED_LINE else lines[j]
        return ""

    for i, ln in enumerate(lines):
        if join and _PDF_PAGE.match(ln):
            continue
        nxt = following(i) if join and ln else ""
        if rx.search(ln):
            hits.append((i + 1, ln + "⏎" + nxt if nxt else ln))  # 版面上的一行常常只有半句：把下一行也带上
        elif nxt:
            for sep in ("", " "):  # 中文直接接上；英文两行之间本来有个空格
                m = rx.search(ln + sep + nxt)
                if m and m.start() < len(ln) < m.end():
                    hits.append((i + 1, ln + "⏎" + nxt))
                    break
        if len(hits) >= limit:
            break
    return hits


# ---- 阅读账本 ----
def _merge(rs: list[list[int]]) -> list[list[int]]:
    out: list[list[int]] = []
    for s, e in sorted(rs):
        if out and s <= out[-1][1] + 1:
            out[-1][1] = max(out[-1][1], e)
        else:
            out.append([s, e])
    return out


class Ledger:
    """这次对话里每份长文档读过哪些行。只记长文档（一次读不完的）：短的读一次就是全文，不用记。"""

    def __init__(self, data: dict | None = None) -> None:
        self.docs: dict[str, dict] = {}
        self.touched: set[str] = set()  # 这一轮读过 / 摘记过的（不落盘）：收尾核对只看它们
        for k, v in (data or {}).items():
            if isinstance(v, dict) and isinstance(v.get("read"), list) and v.get("n"):
                self.docs[k] = v

    def to_json(self) -> dict:
        return self.docs

    def mark(self, path: str, doc: Doc, s: int, e: int, digest: bool = False, goal: str = "") -> None:
        """digest：这一段模型看到的是分段摘记的要点（digest.py），不是原文。goal：摘记时用的目标，原样再调能直接拿到缓存。"""
        d = self.docs.get(path)
        if d is None or d.get("sig") != doc.sig:  # 文件改过了：以前读的不算
            d = {"sig": doc.sig, "name": doc.name, "n": len(doc.lines), "pages": list(doc.pages),
                 "scanned": list(doc.scanned), "read": []}
        self.docs.pop(path, None)
        self.docs[path] = d  # 最近读的排最后
        self.touched.add(path)
        key = "digest" if digest else "read"
        d[key] = _merge((d.get(key) or []) + [[s, e]])
        if goal:
            d["goal"] = goal[:300]
        while len(self.docs) > LEDGER_DOCS:
            self.docs.pop(next(iter(self.docs)))

    @staticmethod
    def _pages_read(d: dict, cov: list[list[int]]) -> list[int]:
        """整页都给过的才算读过这一页。"""
        starts, n, out = d["pages"], d["n"], []
        for k, a in enumerate(starts):
            b = starts[k + 1] - 1 if k + 1 < len(starts) else n
            if any(s <= a and b <= e for s, e in cov):
                out.append(k + 1)
        return out

    def line(self, path: str) -> str:
        """一份文档读到哪了，一句话。没记过返回空。"""
        d = self.docs.get(path)
        if not d:
            return ""
        cov = _merge([list(r) for r in d["read"]] + [list(r) for r in d.get("digest") or []])
        if not d.get("digest"):
            return self._line(d, cov)
        again = f"；摘记不在眼前了就用同样的 goal「{d['goal']}」再调 digest_document，会直接拿到上次的结果" if d.get("goal") else ""
        return self._line(d, cov) + f"（其中有分段摘记的部分：看到的是要点不是原文，要原话按位置重读{again}）"

    def _line(self, d: dict, cov: list[list[int]]) -> str:
        if d["pages"]:
            total = len(d["pages"])
            got = self._pages_read(d, cov)
            scanned = [p for p in d.get("scanned") or []]
            rest = [p for p in range(1, total + 1) if p not in set(got)]
            if not rest:
                s = f"共 {total} 页，全部读过"
            else:
                s = f"共 {total} 页，读过第 {_ranges(got)} 页，没读第 {_ranges(rest)} 页" if got else f"共 {total} 页，还没有整页读过的"
            if scanned:
                s += f"（第 {_ranges(scanned)} 页是扫描件，读不出文字）"
            return s
        n = d["n"]
        got = "、".join(f"{s}–{e}" for s, e in cov)
        if len(cov) == 1 and cov[0][0] <= 1 and cov[0][1] >= n:
            return f"共 {n} 行，全部读过"
        rest = []
        prev = 0
        for s, e in cov:
            if s > prev + 1:
                rest.append(f"{prev + 1}–{s - 1}")
            prev = e
        if prev < n:
            rest.append(f"{prev + 1}–{n}")
        return f"共 {n} 行，读过第 {got} 行，没读第 {'、'.join(rest)} 行"

    def unread(self, min_share: float = 0.05) -> list[str]:
        """这一轮碰过、还有不少没读的长文档，每份一句。没读的不到 min_share 不算（差几行不值得追问）。"""
        out = []
        for p in self.docs:
            if p not in self.touched:
                continue
            d = self.docs[p]
            cov = _merge([list(r) for r in d["read"]] + [list(r) for r in d.get("digest") or []])
            got = sum(e - s + 1 for s, e in cov)
            if d["n"] and 1 - got / d["n"] >= min_share:
                out.append(f"{d['name']}：{self._line(d, cov)}")
        return out

    def note(self) -> str:
        """压缩时、下一轮开头告诉模型：哪些长文档读到哪了。没有长文档返回空。"""
        if not self.docs:
            return ""
        rows = [f"- {d['name']}（{p}）：{self.line(p)}" for p, d in self.docs.items()]
        return ("[长文档的阅读进度（程序记的；较早读到的原文可能已经缩短或不在上下文里，要原话就按页码 / 行号只重读那一段）：\n"
                + "\n".join(rows)
                + "\n没读过的部分不要下结论：回答涉及整份文档时，要么接着把没读的读完，要么在回复里写明只看了哪些部分。]")
