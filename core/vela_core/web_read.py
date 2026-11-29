"""查资料的两个工具：web_search 只给结果列表，web_read 只给网页正文；读过的网页编号记成来源。

为什么另做：查资料原来只有 browser_ 那一套，每一步都是整页的无障碍树。Bing 结果页的树有两三万字（上限只给前
12000 字，开头常常是日历、天气这类挂件，真正的结果排在后面被截掉）；文章页的树里导航、侧栏、页脚和正文混在一起，
长文章读到一半就截断，也没法接着往后读。这两个工具底下还是同一个浏览器（登录状态、人机验证、下载照旧），
只是从页面里直接取要的那部分。取不出来（版面变了、页面是一串链接、要登录、要验证）就退回整页结构，
不会比原来差。

来源：web_read 每读成一页就给它一个编号（一次对话里同一个网址编号不变），模型在回答里标 [1]，
界面把编号变成能点的、在回复下面列出来源。编号和网址是程序记的，模型编不出一个不存在的来源。
"""

from __future__ import annotations

import re
from urllib.parse import quote, unquote, urldefrag

from .browser import BrowserService
from .tools import Tool, ToolContext, ToolResult, _fn
from .web_tools import _BING_CK, _challenge, _host, _snapshot, _unwrap_bing, _wrap, goto

READ_CAP = 12_000  # 一次给多少字的正文（和整页结构的上限一样，但全是正文）；更长的用 start 接着读
MIN_TEXT = 200  # 正文不到这么多字：多半是链接页、登录页、还没渲染出来，退回整页结构
LINK_SHARE = 0.5  # 取出来的字里链接上的字超过这个比例：是目录 / 列表页，同样退回整页结构（那里有每条链接的网址）
MAX_SOURCES = 300

# 回答里的来源标注：[1]、[1][2]、[1, 2]、【1】、[来源 1] 都认；后面跟着 ( 的是 markdown 链接，不算
CITE_RE = re.compile(r"[\[【](?:来源\s*)?(\d{1,3}(?:\s*[,，、]\s*\d{1,3})*)[\]】](?!\()")


class Sources:
    """这次对话里读过的网页：[{n, url, title}]，跨轮存在对话的 meta 里。"""

    def __init__(self, saved: list | None = None) -> None:
        self.items: list[dict] = [dict(x) for x in (saved or []) if isinstance(x, dict) and x.get("url")]
        self.read_now: list[int] = []  # 这一轮读过的编号

    def add(self, url: str, title: str) -> int:
        key = urldefrag(url)[0]
        hit = next((x for x in self.items if x["url"] == key), None)
        if hit is None:
            hit = {"n": max((x["n"] for x in self.items), default=0) + 1, "url": key, "title": ""}
            self.items.append(hit)
        if title.strip():
            hit["title"] = title.strip()[:120]
        if hit["n"] not in self.read_now:
            self.read_now.append(hit["n"])
        return hit["n"]

    def shown(self, text: str) -> list[dict]:
        """这一轮回复下面要列的：正文里标到的（含以前几轮读的），加上这一轮读过的。"""
        cited = {int(n) for m in CITE_RE.finditer(text or "") for n in re.findall(r"\d+", m.group(1))}
        out = [{**x, "host": _host(x["url"]), "cited": x["n"] in cited}
               for x in self.items if x["n"] in cited or x["n"] in self.read_now]
        return sorted(out, key=lambda x: x["n"])

    def to_json(self) -> list[dict]:
        return self.items[-MAX_SOURCES:]


def _sources(ctx: ToolContext) -> Sources:
    if getattr(ctx, "sources", None) is None:
        ctx.sources = Sources()
    return ctx.sources  # type: ignore[return-value]


# Bing 结果页：每条结果是 #b_results > li.b_algo（广告是 li.b_ad，答案框是 li.b_ans，都不取）。
# 用 textContent 不用 innerText：样式没载完时结果是 visibility:hidden，innerText 是空的
_RESULTS_JS = r"""
() => {
  const txt = (el) => (el ? el.textContent : '').replace(/\s+/g, ' ').trim();
  const out = [];
  for (const li of document.querySelectorAll('#b_results > li.b_algo')) {
    const a = li.querySelector('h2 a');
    if (!a || !a.href) continue;
    const cap = li.querySelector('.b_caption p, p[class*="b_lineclamp"], .b_caption, .b_snippet');
    out.push({ title: txt(a), url: a.href, site: txt(li.querySelector('.tptt')), snippet: txt(cap) });
  }
  return out;
}
"""

# 取正文。宁可多带一点，不要挑错块把答案丢了：不去猜「哪一块是文章」，而是从整页（有且只有一个够大的
# main / article 时从它）往下走，跳过肯定不是正文的（导航、页脚、侧栏、隐藏的、浮层、成片的链接）。
# 「够小才跳」：类名像 sidebar / footer 的块、position:fixed 的块、成片链接，只有字数不到全页三成才跳——
# 有的站把整页包在 class="content-with-sidebar" 或一个 fixed 的滚动容器里。
# 指向文件的链接（附件）留着网址，成片也不跳：用户常常就是要下载附件。
_EXTRACT_JS = r"""
(anchor) => {
  const DROP = new Set(['SCRIPT','STYLE','NOSCRIPT','TEMPLATE','SVG','CANVAS','IFRAME','VIDEO','AUDIO','OBJECT','EMBED',
    'NAV','ASIDE','FOOTER','BUTTON','INPUT','SELECT','TEXTAREA','OPTION','DATALIST','DIALOG','IMG','PICTURE','MAP','HEAD','LINK','META']);
  const ROLES = new Set(['navigation','banner','contentinfo','complementary','search','dialog','alertdialog','menu','menubar','toolbar','tablist']);
  const BLOCK = new Set(['P','DIV','SECTION','ARTICLE','MAIN','HEADER','UL','OL','DL','DT','DD','BLOCKQUOTE','FIGURE','FIGCAPTION',
    'TABLE','THEAD','TBODY','TFOOT','TR','ADDRESS','DETAILS','SUMMARY','FORM','FIELDSET','CENTER','HR']);
  const JUNK = /(^|[\s_-])(nav|navbar|menu|sidebar|side|footer|foot|breadcrumb|crumbs?|share|social|related|recommend|advert|ads?|popup|modal|cookie|toolbar|pager|pagination|copyright|toc)([\s_-]|$)/i;
  const FILE = /\.(pdf|docx?|xlsx?|pptx?|wps|et|ofd|csv|txt|zip|rar|7z|tar|gz|exe|msi|dmg|pkg|apk)([?#]|$)/i;
  const len = (el) => (el.textContent || '').replace(/\s+/g, '').length;
  const total = Math.max(1, len(document.body));
  const minor = (el) => len(el) < total * 0.3;
  const fileLink = (a) => FILE.test(a.getAttribute('href') || '') && !!a.textContent.trim();  // 只包着一张图的不算
  const hasFile = (el) => [...el.querySelectorAll('a[href]')].some(fileLink);

  let root = document.body;
  const mains = document.querySelectorAll('main, [role="main"]');
  const arts = document.querySelectorAll('article');
  if (mains.length === 1 && len(mains[0]) >= total * 0.4) root = mains[0];
  else if (arts.length === 1 && len(arts[0]) >= total * 0.4) root = arts[0];

  const out = [];
  const push = (s) => out.push(s);
  let all = 0, linked = 0;  // 给出去的字里有多少是链接上的字：大半都是链接的是目录页，不是正文
  const count = (node) => {
    const k = node.nodeValue.replace(/\s+/g, '').length;
    all += k;
    if (node.parentElement && node.parentElement.closest('a[href]')) linked += k;
  };
  const skip = (el) => {
    const tag = el.tagName;
    if (DROP.has(tag)) return true;
    if (el.getAttribute('aria-hidden') === 'true' || el.hidden) return true;
    const role = el.getAttribute('role');
    if (role && ROLES.has(role)) return true;
    if (tag === 'HEADER' && !el.closest('article, main, [role="main"]')) return true;
    const cs = getComputedStyle(el);
    if (cs.display === 'none' || cs.visibility === 'hidden') return true;
    if ((cs.position === 'fixed' || cs.position === 'sticky') && minor(el)) return true;
    if (el === root) return false;
    const mark = (typeof el.className === 'string' ? el.className : '') + ' ' + (el.id || '');
    if (mark.trim() && JUNK.test(mark) && minor(el) && !hasFile(el)) return true;
    if (BLOCK.has(tag) || tag === 'LI' || tag === 'TD') {
      const links = el.querySelectorAll('a[href]');
      if (links.length >= 3 && minor(el) && !hasFile(el)) {
        let lt = 0;
        for (const a of links) lt += len(a);
        const t = len(el);
        if (t && lt / t > 0.65) return true;
      }
    }
    return false;
  };
  const inline = (el) => {  // 一格 / 一行里的字，压成一行
    let s = '';
    const go = (n) => {
      if (n.nodeType === 3) { s += n.nodeValue; count(n); return; }
      if (n.nodeType !== 1 || skip(n)) return;
      if (n.tagName === 'BR') { s += ' '; return; }
      if (n.tagName === 'A' && fileLink(n)) { s += '[' + n.textContent.trim() + '](' + n.href + ')'; return; }
      for (const c of n.childNodes) go(c);
      if (BLOCK.has(n.tagName) || n.tagName === 'LI') s += ' ';
    };
    go(el);
    return s.replace(/\s+/g, ' ').trim();
  };
  const dataTable = (t) => !t.querySelector('td table, td p, td div, td ul, td ol, td h1, td h2, td h3, td h4');
  const walk = (n) => {
    if (n.nodeType === 3) { push(n.nodeValue.replace(/\s+/g, ' ')); count(n); return; }
    if (n.nodeType !== 1 || skip(n)) return;
    const tag = n.tagName;
    if (anchor && (n.id === anchor || n.getAttribute('name') === anchor)) {
      push('\n\u0001'); anchor = '';  // 网址里 # 指到的那一节从这里开始
    }
    if (tag === 'BR') { push('\n'); return; }
    if (/^H[1-6]$/.test(tag)) { const t = inline(n); if (t) push('\n\n' + '#'.repeat(+tag[1]) + ' ' + t + '\n\n'); return; }
    if (tag === 'PRE') { push('\n```\n' + n.textContent.replace(/\s+$/, '') + '\n```\n'); return; }
    if (tag === 'A' && fileLink(n)) { push('[' + n.textContent.trim() + '](' + n.href + ')'); return; }
    if (tag === 'TABLE' && dataTable(n)) {
      push('\n');
      for (const tr of n.querySelectorAll('tr')) {
        const cells = [...tr.children].filter((c) => c.tagName === 'TD' || c.tagName === 'TH').map(inline);
        if (cells.some(Boolean)) push(cells.join(' | ') + '\n');
      }
      push('\n');
      return;
    }
    if (tag === 'LI') { push('\n- '); for (const c of n.childNodes) walk(c); return; }
    const block = BLOCK.has(tag) || tag === 'TD' || tag === 'TH';
    if (block) push('\n');
    for (const c of n.childNodes) walk(c);
    if (block) push('\n');
    if (tag === 'P' || tag === 'BLOCKQUOTE') push('\n');
  };
  walk(root);
  const lines = out.join('').split('\n').map((l) => l.replace(/[ \t ]+/g, ' ').trim());
  const kept = [];
  let prev = '';  // 上一行有字的
  for (const l of lines) {
    if (l === '-') continue;
    if (!l && (!kept.length || !kept[kept.length - 1])) continue;  // 连着的空行只留一行
    if (l && l === prev) continue;  // 连着重复的行（轮播、响应式的两份标题）
    if (l) prev = l;
    kept.push(l);
  }
  let text = kept.join('\n').trim();
  const mark = text.indexOf('\u0001');
  text = text.replace(/\u0001\n*/g, '');
  return { title: (document.title || '').trim(), url: location.href, text, links: all ? linked / all : 0, anchor: mark };
}
"""


def _results(page) -> list[dict]:
    rows: list[dict] = []
    for _ in range(6):  # 结果有时晚一点才插进页面
        try:
            rows = page.evaluate(_RESULTS_JS) or []
        except Exception:  # noqa: BLE001 — 页面正在跳转
            rows = []
        if rows:
            break
        page.wait_for_timeout(500)
    seen: set[str] = set()
    out = []
    for r in rows:
        url = _BING_CK.sub(_unwrap_bing, str(r.get("url") or ""))
        if not url.startswith("http") or url in seen or not str(r.get("title") or "").strip():
            continue
        seen.add(url)
        out.append({"title": r["title"].strip(), "url": url, "site": str(r.get("site") or "").strip(),
                    "snippet": str(r.get("snippet") or "").strip()[:240]})
    return out


def _extract(page, anchor: str = "") -> dict:
    data: dict = {"title": "", "url": page.url, "text": ""}
    for i in range(4):  # 页面是脚本画出来的：正文晚一点才有
        try:
            data = page.evaluate(_EXTRACT_JS, anchor) or data
        except Exception:  # noqa: BLE001 — 页面正在跳转
            pass
        if len(data.get("text") or "") >= MIN_TEXT:
            break
        if i < 3:
            page.wait_for_timeout(700)
    return data


def _same_page(a: str, b: str) -> bool:
    def norm(u: str) -> str:
        u = urldefrag(u.strip())[0]
        return re.sub(r"^https?://(www\.)?", "", u).rstrip("/")
    return norm(a) == norm(b)


FIND_SEGMENTS = 8


def _find(text: str, words: str, cap: int) -> tuple[str, bool]:
    """在正文里找词：返回（命中的几段, 是不是每个词都对上了）。每段是命中的那行带前后两行，开头写它在正文第几个字
    （要看完整的上下文就从那里接着读）。

    模型常把一句话整个塞进来（「walk New in version 3.12」）。按「含任一个词」找，in / version 这种词几乎每行都有，
    回来的是从页首开始的一大片，模型换着说法再找，停不下来（11-14 评测 W3：同一页找了 105 次）。所以按稀有程度算分：
    一个词出现的行越少越值钱，一处附近对上的词越值钱越靠前，只给最靠前的几处。"""
    keys = list(dict.fromkeys(w.lower() for w in re.split(r"[\s,，、]+", words.strip()) if w))
    solid = [k for k in keys if len(k) >= 3 or not k.isascii()]  # in / of / 3 这种短词不单独算
    keys = solid or keys
    lines, at, pos = [], [], 0
    for l in text.split("\n"):
        if l:
            lines.append(l)
            at.append(pos)
        pos += len(l) + 1
    low = [l.lower() for l in lines]
    weight = {k: 1 / n for k in keys if (n := sum(k in l for l in low))}
    if not weight:
        return "", False
    phrase = " ".join(words.lower().split())
    scored = []
    for i, l in enumerate(low):
        if not any(k in l for k in weight):
            continue
        near = " ".join(low[max(0, i - 2):i + 3])
        scored.append((sum(w for k, w in weight.items() if k in near) + (10 if len(keys) > 1 and phrase in l else 0), i))
    top = sorted(scored, reverse=True)[:FIND_SEGMENTS]
    keep: set[int] = set()
    for _, i in top:
        keep.update(range(max(0, i - 2), min(len(lines), i + 3)))
    out, last, size = [], -2, 0
    for j in sorted(keep):
        if j != last + 1:
            out.append(f"〔正文第 {at[j]} 字起〕")
        out.append(lines[j])
        size += len(lines[j])
        last = j
        if size > cap:
            break
    if len(scored) > len(top):
        out.append(f"…[还有 {len(scored) - len(top)} 处也含这些词，只给了最对得上的 {len(top)} 处]")
    return "\n".join(out), len(weight) == len(keys)


def research_tools(interactive: bool = True) -> list[Tool]:
    """interactive=False：代码模式。那里没有 browser_ 那几个工具（不能点、不能把登录 / 验证交给用户），
    所以不让结果和说明里提它们；要验证是真人的网站直接说看不了、换来源。"""
    def blocked(svc: BrowserService, why: str) -> str:
        svc.last_title = ""
        return (f"错误：这个网站要先验证是真人（「{why}」），这里过不了。换一个来源；最后也没查到的话，"
                "在答复里说明这个网站因为验证没看成。")

    def search(svc: BrowserService, a: dict, ctx: ToolContext) -> str:
        q = " ".join(str(a.get("query") or "").split())
        if not q:
            raise LookupError("query 不能为空：写要搜的关键词。")
        n = max(1, int(a.get("page") or 1))
        page = goto(svc, "https://www.bing.com/search?q=" + quote(q) + (f"&first={(n - 1) * 10 + 1}" if n > 1 else ""))
        rows = _results(page)
        if not rows:  # 版面变了、被拦了、要验证：照原来的办法给整页结构（人机验证的提示也在里面）
            why = "" if interactive else _challenge(page.title(), page.url, "")
            if why:
                return blocked(svc, why)
            return _snapshot(svc, f"没能把「{q}」的搜索结果整理成列表，下面是搜索页的页面结构。\n")
        svc.last_title = page.title()
        head = "".join(f"[{x}]\n" for x in svc.take_dialogs())
        lines = [f"{head}搜索「{q}」的结果" + (f"（第 {n} 页）" if n > 1 else "") + "："]
        for i, r in enumerate(rows, 1):
            site = f"　— {r['site']}" if r["site"] and r["site"] not in r["title"] else ""
            lines.append(f"{i}. {r['title']}{site}\n   {r['url']}" + (f"\n   {r['snippet']}" if r["snippet"] else ""))
        lines.append("[以上只是搜索引擎给的摘要，可能过时、不全。挑最相关的用 web_read 读原文再回答；"
                     f"都不相关就换关键词再搜，或看第 {n + 1} 页（page={n + 1}）。]")
        return "\n".join(lines)

    def read(svc: BrowserService, a: dict, ctx: ToolContext) -> ToolResult | str:
        url = str(a.get("url") or "").strip()
        if not url:
            raise LookupError("url 不能为空：写要读的网址。")
        start = max(0, int(a.get("start") or 0))
        words = str(a.get("find") or "").strip()
        page = svc.page()
        if not _same_page(page.url, url):  # 接着读同一页（start / find）不用重新打开
            page = goto(svc, url)
        notes = svc.take_dialogs() + svc.save_downloads()
        head = "".join(f"[{x}]\n" for x in notes)
        if any(x.startswith("已下载") for x in notes) and not _same_page(page.url, url):
            return head + "这个网址是一个文件，已经下载下来了，用读文件的工具读它。"
        frag = unquote(urldefrag(url)[1])
        data = _extract(page, frag)
        text, title = data.get("text") or "", data.get("title") or page.title()
        why = _challenge(title, page.url, text[:1500])
        if why and not interactive:
            return blocked(svc, why)
        if why:
            return _snapshot(svc, head)  # 人机验证页：_snapshot 会先等它自己过，过不了带上交给用户的提示
        if len(text) < MIN_TEXT or float(data.get("links") or 0) > LINK_SHARE:
            # 一串链接的目录页、登录页、脚本画的页面：正文取不出来（或者全是链接上的字，没有网址读了也没法往下走），
            # 给整页结构（里面有链接的网址和能点的 ref）
            n = _sources(ctx).add(page.url, title)
            return _snapshot(svc, f"{head}[来源 {n}] 这一页取不出成段的正文（多半是目录页、登录页或要操作的页面），下面是它的页面结构"
                                  + ("。\n" if interactive else "（链接的网址在 /url 那几行，要看哪一条就 web_read 它）。\n"))
        n = _sources(ctx).add(page.url, title)
        svc.last_title = title
        top = f"{head}[来源 {n}] {title}\n网址：{page.url}\n"
        label = f"读了网页「{title[:28] or _host(page.url)}」"
        if words:
            # 同一页、同一个词刚找过又来：结果只会一样，不再给一遍（给了它还会换个说法接着找）
            seen: list = ctx.__dict__.setdefault("web_finds", [])
            key = (urldefrag(page.url)[0], " ".join(words.lower().split()))
            again = key in seen[-3:]
            seen.append(key)
            got, full = _find(text, words, READ_CAP)
            if not got:
                return ToolResult(f"{top}这一页的正文（共 {len(text)} 字）里没有「{words}」。find 只认页面上原样出现的词："
                                  "换一个更短、更确定会出现的词，或者不带 find 从头读。", label=label)
            if again:
                return ToolResult(f"{top}这一页刚用「{words}」找过，结果和上次一样，不重复给了。要的内容不在那几段里的话："
                                  "用 start 从最接近的那一段标的字数接着往下读，或者换一个页面上原样出现的短词；不要换个说法再找同样的东西。",
                                  label=label)
            head2 = (f"正文里和「{words}」最对得上的几处" if full else
                     f"正文里没有哪一处同时含「{words}」这几个词，下面是含得最多的几处")
            return ToolResult(f"{top}{head2}（全文共 {len(text)} 字；要看某一处完整的上下文，用 start 从它标的字数接着读）：\n\n{got}",
                              label=label)
        note = ""
        mark = int(data.get("anchor") if data.get("anchor") is not None else -1)
        if not start and mark > 0:  # 网址带着 #某一节：从那一节开始给，不让模型从页首一段段翻过去
            start = mark
            note = f"网址指到的是「#{frag}」这一节，从这里开始给。"
        if start >= len(text):
            return ToolResult(f"{top}这一页的正文一共 {len(text)} 字，已经读完了。", label=label)
        part = text[start:start + READ_CAP]
        end = start + len(part)
        if start or end < len(text):
            top += f"（{note}正文第 {start + 1}–{end} 字，共 {len(text)} 字）\n"
        tail = ""
        if end < len(text):
            tail = (f"\n…[这一页还有 {len(text) - end} 字没给。要接着读：web_read 同一个网址，start 填 {end}；"
                    "只找某个词：加 find]")
        return ToolResult(f"{top}\n{part}{tail}", label=label)

    return [
        Tool(_fn("web_search", "上网搜索：返回结果列表（标题、网址、摘要），不带页面上别的东西。查资料、找答案、找官网都先用它。"
                               "摘要只用来挑页面，回答要以 web_read 读到的原文为准。",
                 {"query": {"type": "string", "description": "关键词，像平时在搜索引擎里搜那样写；要找某个网站的内容可以带上网站名"},
                  "page": {"type": "integer", "description": "第几页结果，默认 1"}}, ["query"]),
             _wrap(search), "read", lambda a: f"上网搜了「{str(a.get('query') or '')[:40]}」"),
        Tool(_fn("web_read", "读一个网页的正文：去掉导航、侧栏、页脚、广告，只给正文文字（标题、段落、列表、表格），开头带这一页的来源编号。"
                             "长文章一次给一段，用 start 接着读，或用 find 只找含某个词的段落。"
                             + ("页面留在浏览器里：要在上面点按钮、填表、翻页、登录，接着用 browser_snapshot 拿页面结构再操作。" if interactive else "")
                             +                              "网址指向文件（pdf、docx……）时会下载到「下载」文件夹。",
                 {"url": {"type": "string", "description": "网址，照搜索结果或页面里给的原样写，不要自己拼。带着 #某一节 的就从那一节开始给"},
                  "start": {"type": "integer", "description": "从正文第几个字开始，接着读长文章时用；默认 0"},
                  "find": {"type": "string", "description": "只找正文里含这个词的地方。写页面上会原样出现的一两个词（如 Path.walk、第三十八条、违约金），不要写一句话"}}, ["url"]),
             _wrap(read), "read", lambda a: f"读了网页 {_host(str(a.get('url') or ''))}"),
    ]
