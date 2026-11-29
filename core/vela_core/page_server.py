"""把文件夹里的网页和常见文件给应用里的浏览器窗格预览：一个只读、只听 127.0.0.1 的小服务。

窗格（app/pane.js）只开 http(s)，不开 file:（file: 能读整台电脑，窗格又不在核心的文件范围管控里）。用户在对话里
点「登录.html」「报告.md」「统计.pdf」、check_page 在没有 Chrome / Edge 的电脑上改用窗格看页面，都要一个 http 地址：
    原始文件：http://127.0.0.1:<端口>/<令牌>/<根编号>/<相对路径>
    预览包装：http://127.0.0.1:<端口>/<令牌>/__preview__/<根编号>/<相对路径>
- 只给登记过的根（打开的文件夹；不在任何文件夹里的单个文件就是它所在的那一层）里的文件，../ 和符号链接出不去；
- 令牌每次启动随机生成：同一台电脑上别的程序猜不到地址，就读不到文件；
- 页面里的相对链接（location.href='记账.html'、../assets/a.css）照常能用，因为地址保持了文件夹结构；
- 不缓存：模型刚改完，用户点刷新就是新的。
核心 API 那个端口要带令牌头，窗格的会话带不上，所以单开一个，第一次用到时才起。
"""

from __future__ import annotations

import csv
import hashlib
import html
import io
import json
import mimetypes
import re
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, unquote, urljoin, urlsplit

HTML_EXT = (".html", ".htm")
PDF_EXT = (".pdf",)
IMAGE_EXT = (".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".svg", ".ico")
MARKDOWN_EXT = (".md", ".markdown")
CSV_EXT = (".csv", ".tsv")
TEXT_EXT = (
    ".txt", ".log", ".json", ".jsonl", ".xml", ".yaml", ".yml", ".toml", ".ini", ".conf", ".cfg",
    ".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".css", ".scss", ".less", ".sql",
    ".sh", ".bash", ".zsh", ".bat", ".ps1", ".java", ".go", ".rs", ".c", ".h", ".cpp", ".hpp",
    ".cs", ".php", ".rb", ".swift", ".kt", ".vue", ".svelte", ".diff", ".patch",
)

_MIME_TYPES = {
    ".html": "text/html",
    ".htm": "text/html",
    ".pdf": "application/pdf",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
    ".css": "text/css",
    ".js": "application/javascript",
    ".mjs": "application/javascript",
    ".cjs": "application/javascript",
    ".json": "application/json",
    ".jsonl": "application/x-ndjson",
    ".xml": "application/xml",
    ".csv": "text/csv",
    ".tsv": "text/tab-separated-values",
    ".txt": "text/plain",
    ".log": "text/plain",
    ".md": "text/markdown",
    ".markdown": "text/markdown",
}

_MD_MAX_BYTES = 1024 * 1024
_CSV_MAX_BYTES = 2 * 1024 * 1024
_CSV_MAX_ROWS = 2000
_TEXT_MAX_BYTES = 512 * 1024


def is_html(p: Path | str) -> bool:
    return str(p).lower().endswith(HTML_EXT)


def preview_kind(p: Path | str) -> str | None:
    """返回文件在应用内预览的方式；不支持的类型返回 None。"""
    ext = Path(str(p).strip()).suffix.lower()
    if ext in HTML_EXT:
        return "html"
    if ext in PDF_EXT:
        return "pdf"
    if ext in IMAGE_EXT:
        return "image"
    if ext in MARKDOWN_EXT:
        return "markdown"
    if ext in CSV_EXT:
        return "csv"
    if ext in TEXT_EXT:
        return "text"
    return None


def is_previewable(p: Path | str) -> bool:
    return preview_kind(p) is not None


def _fmt_size(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n / (1024 * 1024):.1f} MB"


def _read_text_preview(f: Path, max_bytes: int) -> tuple[str, bool]:
    """按常见编码读取预览文本；最多读取 max_bytes，超出返回 truncated=True。"""
    with f.open("rb") as fp:
        raw = fp.read(max_bytes + 1)
    truncated = len(raw) > max_bytes
    if truncated:
        raw = raw[:max_bytes]
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return raw.decode(enc), truncated
        except UnicodeDecodeError as e:
            if truncated and e.start >= len(raw) - 4:
                for trim in range(1, min(4, len(raw) + 1)):
                    try:
                        return raw[:-trim].decode(enc), truncated
                    except UnicodeDecodeError:
                        continue
            continue
    return raw.decode("utf-8", errors="replace"), truncated


_BASE_CSS = """
:root {
  color-scheme: light dark;
  --bg: #fefdfb;
  --surface: #f7f5f0;
  --ink: #1c1b19;
  --muted: #6b6862;
  --line: #e6e2d8;
  --accent: #0f766e;
  --code-bg: #f3f0e8;
  --warn-bg: #fef3c7;
  --warn-ink: #92400e;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #141413;
    --surface: #1d1c1a;
    --ink: #eceae4;
    --muted: #9b9890;
    --line: #2e2d2a;
    --accent: #2dd4bf;
    --code-bg: #242320;
    --warn-bg: #3b2f13;
    --warn-ink: #fcd34d;
  }
}
* { box-sizing: border-box; }
html, body { margin: 0; padding: 0; background: var(--bg); color: var(--ink);
  font: 14px/1.65 -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif; }
.banner { padding: 8px 16px; background: var(--warn-bg); color: var(--warn-ink); font-size: 12.5px; border-bottom: 1px solid var(--line); }
.meta-bar { display: flex; align-items: center; gap: 12px; padding: 8px 16px; font-size: 12px; color: var(--muted);
  background: var(--surface); border-bottom: 1px solid var(--line); flex-wrap: wrap; }
.meta-bar strong { color: var(--ink); font-weight: 600; }
.mono { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }
"""


def _wrap_doc(title: str, extra_css: str, body: str) -> bytes:
    doc = (
        "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{html.escape(title)}</title>"
        f"<style>{_BASE_CSS}{extra_css}</style></head><body>{body}</body></html>"
    )
    return doc.encode("utf-8")


def _safe_md_url(raw_url: str, parent_raw_url: str, *, is_image: bool) -> tuple[str, bool]:
    """校验并改写 Markdown 里的链接/图片地址；返回 (安全地址, 是否外链)。"""
    u_raw = raw_url.strip()
    if u_raw.startswith("<") and ">" in u_raw:
        u_raw = u_raw[1:u_raw.index(">")].strip()
    else:
        # 去掉可选标题部分："title" / 'title'
        u_raw = re.split(r'\s+(?=["\'])', u_raw, maxsplit=1)[0].strip()
    if not u_raw:
        return "", False
    sp = urlsplit(u_raw)
    scheme = sp.scheme.lower()
    if scheme in ("http", "https"):
        return u_raw, True
    if is_image and scheme == "data":
        # 允许常见位图 data URL，避免内联 SVG data URL 执行脚本风险
        if re.match(r"^data:image/(png|jpe?g|gif|webp|bmp|x-icon);base64,", u_raw, re.I):
            return u_raw, False
        return "", False
    if scheme or sp.netloc:
        return "", False
    if not sp.path and sp.fragment:
        return f"#{sp.fragment}", False
    parts = [p for p in parent_raw_url.strip("/").split("/") if p]
    root_prefix = f"/{parts[0]}/{parts[1]}/" if len(parts) >= 2 else "/"
    enc_path = quote(unquote(sp.path.lstrip("/") if sp.path.startswith("/") else sp.path), safe="/")
    base = root_prefix if sp.path.startswith("/") else (parent_raw_url if parent_raw_url.endswith("/") else parent_raw_url + "/")
    resolved = urljoin(base, enc_path)
    if not resolved.startswith(root_prefix):
        return "", False
    if not is_image and len(parts) >= 2:
        k = preview_kind(sp.path)
        if k and k not in ("html", "pdf"):
            # 让 Markdown 里互链的其他可预览文档继续走预览包装页
            rest = resolved[len(root_prefix):]
            resolved = f"/{parts[0]}/__preview__/{parts[1]}/{rest}"
    if sp.query:
        resolved += f"?{sp.query}"
    if sp.fragment:
        resolved += f"#{sp.fragment}"
    return resolved, False


def _render_inline_md(text: str, parent_raw_url: str) -> str:
    slots: list[str] = []

    def stash(snippet: str) -> str:
        idx = len(slots)
        slots.append(snippet)
        return f"\x00S{idx}\x00"

    # 1. 行内代码先占位，避免里面的星号/下划线/链接被改写
    def _code_repl(m: re.Match[str]) -> str:
        return stash(f"<code>{html.escape(m.group(2))}</code>")

    s = text.replace("\x00", "")
    s = re.sub(r"(?<!`)(`+)([^\n]+?)(?<!`)\1(?!`)", _code_repl, s)

    # 2. 图片 ![alt](url)
    def _img_repl(m: re.Match[str]) -> str:
        alt, raw_target = m.group(1), m.group(2)
        safe, _ = _safe_md_url(raw_target, parent_raw_url, is_image=True)
        if not safe:
            return html.escape(alt or raw_target)
        return stash(f'<img src="{html.escape(safe, quote=True)}" alt="{html.escape(alt, quote=True)}">')

    s = re.sub(r"!\[([^\]]*)\]\(([^)\n]+)\)", _img_repl, s)

    # 3. 链接 [text](url)
    def _link_repl(m: re.Match[str]) -> str:
        label, raw_target = m.group(1), m.group(2)
        safe, ext = _safe_md_url(raw_target, parent_raw_url, is_image=False)
        inner = _render_inline_plain(label)
        if not safe:
            return inner
        extra = ' target="_blank" rel="noopener noreferrer"' if ext else ""
        return stash(f'<a href="{html.escape(safe, quote=True)}"{extra}>{inner}</a>')

    s = re.sub(r"\[([^\]]+)\]\(([^)\n]+)\)", _link_repl, s)

    # 4. 其余文本转义后套用行内强调格式；倒序还原占位符以支持链接内嵌代码或图片
    out = _render_inline_plain(s)
    for i in range(len(slots) - 1, -1, -1):
        out = out.replace(f"\x00S{i}\x00", slots[i])
    return out


def _render_inline_plain(text: str) -> str:
    out = html.escape(text)
    out = re.sub(r"\*\*([^\n*]+?)\*\*", r"<strong>\1</strong>", out)
    out = re.sub(r"__([^\n_]+?)__", r"<strong>\1</strong>", out)
    out = re.sub(r"~~([^\n~]+?)~~", r"<del>\1</del>", out)
    out = re.sub(r"(?<!\*)\*([^\n*]+?)\*(?!\*)", r"<em>\1</em>", out)
    out = re.sub(r"(?<![A-Za-z0-9_])_([^\n_]+?)_(?![A-Za-z0-9_])", r"<em>\1</em>", out)
    return out


def _split_pipe_row(line: str) -> list[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    return [c.strip() for c in re.split(r"(?<!\\)\|", s)]


def _parse_table_sep(line: str) -> list[str] | None:
    if "|" not in line:
        return None
    cells = _split_pipe_row(line)
    if not cells:
        return None
    aligns: list[str] = []
    for c in cells:
        if not re.match(r"^:?-{3,}:?$", c):
            return None
        if c.startswith(":") and c.endswith(":"):
            aligns.append("center")
        elif c.endswith(":"):
            aligns.append("right")
        elif c.startswith(":"):
            aligns.append("left")
        else:
            aligns.append("")
    return aligns


def _md_to_html(text: str, parent_raw_url: str) -> str:
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: list[str] = []
    i = 0
    n = len(lines)

    def _is_block_start(idx: int) -> bool:
        ln = lines[idx]
        s = ln.lstrip()
        if not s:
            return True
        if re.match(r"^(`{3,}|~{3,})", s):
            return True
        if re.match(r"^#{1,6}\s+", s):
            return True
        if re.match(r"^(?:-{3,}|\*{3,}|_{3,})\s*$", s):
            return True
        if s.startswith(">"):
            return True
        if re.match(r"^(?:[-*+]|\d+\.)\s+", s):
            return True
        if idx + 1 < n and "|" in ln and _parse_table_sep(lines[idx + 1]) is not None:
            return True
        return False

    while i < n:
        line = lines[i]
        stripped = line.strip()
        if not stripped:
            i += 1
            continue

        # 围栏代码块
        fence = re.match(r"^(`{3,}|~{3,})(.*)$", stripped)
        if fence:
            mark, lang = fence.group(1), fence.group(2).strip()
            ch = mark[0]
            mlen = len(mark)
            i += 1
            code_lines: list[str] = []
            while i < n and not re.match(rf"^{re.escape(ch)}{{{mlen},}}\s*$", lines[i].strip()):
                code_lines.append(lines[i])
                i += 1
            if i < n:
                i += 1
            cls = f' class="language-{html.escape(lang, quote=True)}"' if lang else ""
            out.append(f"<pre><code{cls}>{html.escape(chr(10).join(code_lines))}</code></pre>")
            continue

        # 标题
        hd = re.match(r"^(#{1,6})\s+(.+?)\s*#*$", stripped)
        if hd:
            lvl = len(hd.group(1))
            out.append(f"<h{lvl}>{_render_inline_md(hd.group(2), parent_raw_url)}</h{lvl}>")
            i += 1
            continue

        # 分割线
        if re.match(r"^(?:-{3,}|\*{3,}|_{3,})\s*$", stripped):
            out.append("<hr>")
            i += 1
            continue

        # 表格
        if i + 1 < n and "|" in line:
            aligns = _parse_table_sep(lines[i + 1])
            if aligns is not None:
                headers = _split_pipe_row(line)
                cols = max(len(headers), len(aligns))
                i += 2
                rows: list[list[str]] = []
                while i < n and lines[i].strip() and "|" in lines[i]:
                    rows.append(_split_pipe_row(lines[i]))
                    i += 1
                ths = []
                for ci in range(cols):
                    al = aligns[ci] if ci < len(aligns) else ""
                    style = f' style="text-align:{al}"' if al else ""
                    val = headers[ci] if ci < len(headers) else ""
                    ths.append(f"<th{style}>{_render_inline_md(val, parent_raw_url)}</th>")
                trs = []
                for row in rows:
                    tds = []
                    for ci in range(cols):
                        al = aligns[ci] if ci < len(aligns) else ""
                        style = f' style="text-align:{al}"' if al else ""
                        val = row[ci] if ci < len(row) else ""
                        tds.append(f"<td{style}>{_render_inline_md(val, parent_raw_url)}</td>")
                    trs.append("<tr>" + "".join(tds) + "</tr>")
                out.append(
                    "<div class='table-wrap'><table><thead><tr>"
                    + "".join(ths)
                    + "</tr></thead><tbody>"
                    + "".join(trs)
                    + "</tbody></table></div>"
                )
                continue

        # 引用块
        if stripped.startswith(">"):
            q_lines: list[str] = []
            while i < n and lines[i].lstrip().startswith(">"):
                q_lines.append(re.sub(r"^\s*>\s?", "", lines[i]))
                i += 1
            out.append(f"<blockquote>{_md_to_html(chr(10).join(q_lines), parent_raw_url)}</blockquote>")
            continue

        # 有序 / 无序列表
        lm = re.match(r"^(\s*)(?:([-*+])|(\d+)\.)\s+(.*)$", line)
        if lm:
            ordered = lm.group(3) is not None
            tag = "ol" if ordered else "ul"
            items: list[str] = []
            pat = r"^\s*\d+\.\s+(.*)$" if ordered else r"^\s*[-*+]\s+(.*)$"
            while i < n:
                cur = re.match(pat, lines[i])
                if not cur:
                    break
                item_text = cur.group(1)
                chk = re.match(r"^\[(x|X| )\]\s+(.*)$", item_text)
                if chk and not ordered:
                    checked = " checked" if chk.group(1).lower() == "x" else ""
                    items.append(
                        f'<li class="task"><input type="checkbox" disabled{checked}> '
                        f'{_render_inline_md(chk.group(2), parent_raw_url)}</li>'
                    )
                else:
                    items.append(f"<li>{_render_inline_md(item_text, parent_raw_url)}</li>")
                i += 1
            out.append(f"<{tag}>" + "".join(items) + f"</{tag}>")
            continue

        # 普通段落
        p_lines = [stripped]
        i += 1
        while i < n and not _is_block_start(i):
            p_lines.append(lines[i].strip())
            i += 1
        out.append(f"<p>{_render_inline_md(' '.join(p_lines), parent_raw_url)}</p>")

    return "\n".join(out)


def _render_image_preview(f: Path, raw_url: str) -> tuple[bytes, str]:
    size_str = _fmt_size(f.stat().st_size)
    css = """
body { display: flex; flex-direction: column; height: 100vh; overflow: hidden; }
.stage { flex: 1; min-height: 0; overflow: auto; display: flex; align-items: center; justify-content: center; padding: 16px;
  background-image: linear-gradient(45deg, var(--surface) 25%, transparent 25%),
    linear-gradient(-45deg, var(--surface) 25%, transparent 25%),
    linear-gradient(45deg, transparent 75%, var(--surface) 75%),
    linear-gradient(-45deg, transparent 75%, var(--surface) 75%);
  background-size: 20px 20px; background-position: 0 0, 0 10px, 10px -10px, -10px 0; }
.stage img { max-width: 100%; max-height: 100%; object-fit: contain; border-radius: 4px; cursor: zoom-in;
  box-shadow: 0 2px 12px rgba(0,0,0,.12); }
.stage.zoom { align-items: flex-start; justify-content: flex-start; }
.stage.zoom img { max-width: none; max-height: none; cursor: zoom-out; }
.err { color: var(--muted); font-size: 13px; }
"""
    body = (
        f'<div class="meta-bar"><strong>{html.escape(f.name)}</strong><span>{size_str}</span>'
        '<span id="dims"></span><span style="margin-left:auto">点击图片切换原尺寸 / 适应窗口</span></div>'
        f'<div class="stage" id="stage"><img id="img" src="{html.escape(raw_url, quote=True)}" '
        f'alt="{html.escape(f.name, quote=True)}"></div>'
        '<script>'
        'const st=document.getElementById("stage"),im=document.getElementById("img"),dm=document.getElementById("dims");'
        'im.addEventListener("load",()=>{if(im.naturalWidth)dm.textContent=im.naturalWidth+" × "+im.naturalHeight+" px";});'
        'im.addEventListener("error",()=>{st.innerHTML="<p class=err>图片加载失败</p>";});'
        'im.addEventListener("click",()=>{st.classList.toggle("zoom");});'
        '</script>'
    )
    csp = "default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'"
    return _wrap_doc(f.name, css, body), csp


def _render_markdown_preview(f: Path, parent_raw_url: str) -> tuple[bytes, str]:
    text, truncated = _read_text_preview(f, _MD_MAX_BYTES)
    css = """
.md { max-width: 820px; margin: 0 auto; padding: 20px 24px 48px; word-wrap: break-word; }
.md h1, .md h2, .md h3, .md h4 { margin: 1.3em 0 .5em; line-height: 1.35; }
.md h1 { font-size: 1.65em; border-bottom: 1px solid var(--line); padding-bottom: .3em; }
.md h2 { font-size: 1.35em; border-bottom: 1px solid var(--line); padding-bottom: .25em; }
.md p, .md ul, .md ol, .md blockquote, .md pre { margin: .75em 0; }
.md ul, .md ol { padding-left: 1.5em; }
.md li.task { list-style: none; margin-left: -1.2em; }
.md blockquote { padding: 4px 12px; border-left: 3px solid var(--accent); color: var(--muted); background: var(--surface); border-radius: 0 6px 6px 0; }
.md code { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: .9em; background: var(--code-bg); padding: 1px 5px; border-radius: 4px; }
.md pre { background: var(--code-bg); border: 1px solid var(--line); border-radius: 8px; padding: 12px 14px; overflow-x: auto; }
.md pre code { background: none; padding: 0; font-size: 13px; line-height: 1.55; }
.md a { color: var(--accent); text-decoration: underline; text-underline-offset: 2px; }
.md img { max-width: 100%; height: auto; border-radius: 6px; }
.md hr { border: 0; border-top: 1px solid var(--line); margin: 1.4em 0; }
.table-wrap { overflow-x: auto; margin: .9em 0; border: 1px solid var(--line); border-radius: 8px; }
.md table { width: 100%; border-collapse: collapse; font-size: 13px; }
.md th, .md td { padding: 7px 11px; border-bottom: 1px solid var(--line); border-right: 1px solid var(--line); text-align: left; }
.md th:last-child, .md td:last-child { border-right: 0; }
.md tr:last-child td { border-bottom: 0; }
.md thead th { background: var(--surface); font-weight: 600; }
"""
    banner = '<div class="banner">文件超过 1 MB，仅显示前面部分内容。</div>' if truncated else ""
    body = f'{banner}<article class="md">{_md_to_html(text, parent_raw_url)}</article>'
    csp = "default-src 'none'; img-src 'self' https: http: data:; style-src 'unsafe-inline'"
    return _wrap_doc(f.name, css, body), csp


def _render_csv_preview(f: Path) -> tuple[bytes, str]:
    text, byte_trunc = _read_text_preview(f, _CSV_MAX_BYTES)
    delim = "\t" if f.suffix.lower() == ".tsv" else ","
    all_rows = list(csv.reader(io.StringIO(text), delimiter=delim))
    row_trunc = len(all_rows) > _CSV_MAX_ROWS
    rows = all_rows[:_CSV_MAX_ROWS]
    cols = max((len(r) for r in rows), default=0)
    css = """
body { display: flex; flex-direction: column; height: 100vh; }
.csv-wrap { flex: 1; min-height: 0; overflow: auto; }
table { border-collapse: collapse; font-size: 13px; width: max-content; min-width: 100%; }
th, td { padding: 6px 10px; border-bottom: 1px solid var(--line); border-right: 1px solid var(--line); text-align: left; white-space: nowrap; max-width: 360px; overflow: hidden; text-overflow: ellipsis; }
thead th { position: sticky; top: 0; z-index: 2; background: var(--surface); font-weight: 600; }
.rn { position: sticky; left: 0; z-index: 1; background: var(--surface); color: var(--muted); text-align: right; min-width: 42px; user-select: none; }
thead .rn { z-index: 3; }
tbody tr:hover td:not(.rn) { background: var(--surface); }
.empty { padding: 24px; color: var(--muted); }
"""
    truncated = byte_trunc or row_trunc
    banner = f'<div class="banner">表格内容较多，仅展示前 {len(rows)} 行。</div>' if truncated else ""
    meta = f'<div class="meta-bar"><strong>{html.escape(f.name)}</strong><span>{_fmt_size(f.stat().st_size)}</span><span>共 {len(rows)} 行 · {cols} 列{"（已截断）" if truncated else ""}</span></div>'
    if not rows:
        content = '<div class="empty">（空表格）</div>'
    else:
        head = rows[0]
        body_rows = rows[1:]
        ths = '<th class="rn">#</th>' + "".join(
            f'<th title="{html.escape(head[c] if c < len(head) else "", quote=True)}">{html.escape(head[c] if c < len(head) else "")}</th>'
            for c in range(cols)
        )
        trs = []
        for r_idx, row in enumerate(body_rows, start=1):
            tds = f'<td class="rn mono">{r_idx}</td>' + "".join(
                f'<td title="{html.escape(row[c] if c < len(row) else "", quote=True)}">{html.escape(row[c] if c < len(row) else "")}</td>'
                for c in range(cols)
            )
            trs.append(f"<tr>{tds}</tr>")
        content = f'<div class="csv-wrap"><table><thead><tr>{ths}</tr></thead><tbody>{"".join(trs)}</tbody></table></div>'
    csp = "default-src 'none'; style-src 'unsafe-inline'"
    return _wrap_doc(f.name, css, banner + meta + content), csp


def _render_text_preview(f: Path) -> tuple[bytes, str]:
    text, truncated = _read_text_preview(f, _TEXT_MAX_BYTES)
    if f.suffix.lower() == ".json" and not truncated:
        try:
            text = json.dumps(json.loads(text), ensure_ascii=False, indent=2)
        except (ValueError, TypeError):
            pass
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    css = """
.code-lines { display: table; width: 100%; border-collapse: collapse; font-size: 13px; line-height: 1.55; padding: 8px 0 24px; }
.ln { display: table-row; }
.ln:hover { background: var(--surface); }
.ln-no { display: table-cell; width: 1%; min-width: 46px; padding: 0 12px 0 10px; text-align: right; color: var(--muted); user-select: none; vertical-align: top; }
.ln-tx { display: table-cell; padding: 0 16px 0 4px; white-space: pre-wrap; word-break: break-word; }
"""
    banner = '<div class="banner">文件超过 512 KB，仅显示前面部分内容。</div>' if truncated else ""
    meta = f'<div class="meta-bar"><strong>{html.escape(f.name)}</strong><span>{_fmt_size(f.stat().st_size)}</span><span>{len(lines)} 行{"（已截断）" if truncated else ""}</span></div>'
    rows = "".join(
        f'<div class="ln"><span class="ln-no">{i}</span><span class="ln-tx">{html.escape(ln)}</span></div>'
        for i, ln in enumerate(lines, start=1)
    )
    csp = "default-src 'none'; style-src 'unsafe-inline'"
    return _wrap_doc(f.name, css, f'{banner}{meta}<div class="code-lines mono">{rows}</div>'), csp


def _render_preview(f: Path, raw_url: str, parent_raw_url: str) -> tuple[bytes, str]:
    """为图片 / Markdown / CSV / 文本生成安全的本机预览 HTML，返回 (html_bytes, csp)。"""
    kind = preview_kind(f)
    if kind == "image":
        return _render_image_preview(f, raw_url)
    if kind == "markdown":
        return _render_markdown_preview(f, parent_raw_url)
    if kind == "csv":
        return _render_csv_preview(f)
    return _render_text_preview(f)


class PageServer:
    def __init__(self) -> None:
        self.token = secrets.token_hex(16)
        self._roots: dict[str, Path] = {}
        self._lock = threading.Lock()
        self._srv: ThreadingHTTPServer | None = None

    @property
    def port(self) -> int:
        return self._srv.server_address[1] if self._srv else 0

    def _register(self, path: Path, root: Path | None = None) -> tuple[str, Path]:
        p = Path(path).resolve()
        r = Path(root).resolve() if root else p.parent
        try:
            rel = p.relative_to(r)
        except ValueError:
            r, rel = p.parent, Path(p.name)
        rid = hashlib.sha1(str(r).encode("utf-8")).hexdigest()[:10]
        with self._lock:
            self._roots[rid] = r
            self._start()
        return rid, rel

    def url_for(self, path: Path, root: Path | None = None) -> str:
        """path 的地址。root 是它所在的打开的文件夹（相对链接要能走到 ../ 的同级目录）；没有就用它自己那一层。"""
        rid, rel = self._register(path, root)
        return f"http://127.0.0.1:{self.port}/{self.token}/{rid}/" + quote(rel.as_posix())

    def preview_url_for(self, path: Path, root: Path | None = None) -> str:
        """可预览文件的应用内地址：HTML 与 PDF 直接走原始文件，其余走安全预览包装页。"""
        kind = preview_kind(path)
        if kind in ("html", "pdf"):
            return self.url_for(path, root)
        rid, rel = self._register(path, root)
        return f"http://127.0.0.1:{self.port}/{self.token}/__preview__/{rid}/" + quote(rel.as_posix())

    def _start(self) -> None:
        if self._srv:
            return
        srv = ThreadingHTTPServer(("127.0.0.1", 0), _handler(self))
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, name="nx-page-server", daemon=True).start()
        self._srv = srv

    def resolve(self, url_path: str) -> Path | None:
        """请求路径 → 文件；不是令牌 / 根 / 跑出根 / 不存在都给 None。"""
        parts = unquote(urlsplit(url_path).path).lstrip("/").split("/", 2)
        if len(parts) < 2 or not secrets.compare_digest(parts[0], self.token):
            return None
        root = self._roots.get(parts[1])
        if root is None:
            return None
        f = (root / (parts[2] if len(parts) > 2 else "")).resolve()
        try:
            f.relative_to(root)
        except ValueError:
            return None
        if f.is_dir():
            f = f / "index.html"
        return f if f.is_file() else None

    def resolve_preview(self, url_path: str) -> tuple[Path, str, str] | None:
        """预览包装页路径 → (文件, 原始文件 URL 路径, 同级目录原始 URL 前缀)。"""
        parts = unquote(urlsplit(url_path).path).lstrip("/").split("/", 3)
        if len(parts) < 4 or parts[1] != "__preview__" or not secrets.compare_digest(parts[0], self.token):
            return None
        rid, rel_part = parts[2], parts[3]
        if not rel_part:
            return None
        root = self._roots.get(rid)
        if root is None:
            return None
        f = (root / rel_part).resolve()
        try:
            rel_actual = f.relative_to(root)
        except ValueError:
            return None
        if not f.is_file() or not is_previewable(f):
            return None
        rel_posix = rel_actual.as_posix()
        raw_url_path = f"/{self.token}/{rid}/{quote(rel_posix)}"
        parent_rel = rel_actual.parent.as_posix()
        if parent_rel and parent_rel != ".":
            raw_parent_url_path = f"/{self.token}/{rid}/{quote(parent_rel)}/"
        else:
            raw_parent_url_path = f"/{self.token}/{rid}/"
        return f, raw_url_path, raw_parent_url_path

    def close(self) -> None:
        if self._srv:
            self._srv.shutdown()
            self._srv.server_close()
            self._srv = None


def _handler(server: PageServer):
    class H(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            self._serve(body=True)

        def do_HEAD(self) -> None:  # noqa: N802
            self._serve(body=False)

        def _serve(self, body: bool) -> None:
            preview = server.resolve_preview(self.path)
            if preview is not None:
                f, raw_url, parent_raw_url = preview
                try:
                    data, csp = _render_preview(f, raw_url, parent_raw_url)
                except OSError:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Security-Policy", csp)
                self.end_headers()
                if body:
                    try:
                        self.wfile.write(data)
                    except (BrokenPipeError, ConnectionResetError):
                        pass
                return

            f = server.resolve(self.path)
            if f is None:
                self.send_error(404)
                return
            try:
                data = f.read_bytes()
            except OSError:
                self.send_error(404)
                return
            ext = f.suffix.lower()
            ctype = _MIME_TYPES.get(ext) or mimetypes.guess_type(f.name)[0] or "application/octet-stream"
            if ctype.startswith("text/") or ctype in ("application/javascript", "application/json", "application/xml"):
                ctype += "; charset=utf-8"  # 原型和源码几乎都是 UTF-8；不写的话没写 <meta charset> 的页面中文成乱码
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            if ext == ".pdf":
                self.send_header("Content-Disposition", "inline")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if body:
                try:
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        def log_message(self, *a) -> None:  # 不往核心日志里刷每个请求
            pass

    return H


SERVER = PageServer()  # 核心里只要一个：界面点文件和 check_page 共用


def root_of(p: Path, folders) -> Path | None:
    """p 落在哪个文件夹里（最深的那个），都不在就 None。"""
    best = None
    rp = Path(p).resolve()
    for f in folders:
        fr = Path(f).resolve()
        try:
            rp.relative_to(fr)
        except ValueError:
            continue
        if best is None or len(fr.parts) > len(best.parts):
            best = fr
    return best
