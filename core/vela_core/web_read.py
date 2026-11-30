"""查资料的两个工具：web_search 只给结果列表，web_read 只给网页正文；读过的网页编号记成来源。

为什么另做：查资料原来只有 browser_ 那一套，每一步都是整页的无障碍树。Bing 结果页的树有两三万字（上限只给前
12000 字，开头常常是日历、天气这类挂件，真正的结果排在后面被截掉）；文章页的树里导航、侧栏、页脚和正文混在一起，
长文章读到一半就截断，也没法接着往后读。这两个工具底下还是同一个浏览器（登录状态、人机验证、下载照旧），
只是从页面里直接取要的那部分。取不出来（版面变了、页面是一串链接、要登录、要验证）就退回整页结构，
不会比原来差。

垂直渠道与富媒体页：
- web_search 支持 source=weixin（搜狗微信垂直搜索，直出 mp.weixin.qq.com 推文链接、公众号与发布日期）和
  source=bilibili（B 站站内视频搜索，过滤推广卡片）；Bing 自身不收录公众号文章，查询里写了
  site:mp.weixin.qq.com 时也会自动改走微信搜索。
- web_read 对微信公众号（mp.weixin.qq.com）直接锁定 #js_content 并带上标题、公众号、发布时间；对 B 站视频页
  （bilibili.com/video/…）不再退回空荡荡的页面结构，而是提取完整简介、分P目录、章节看点、AI 视频总结、完整字幕
  文本以及置顶/热门评论，并支持 start / find 翻阅长字幕。

来源：web_read 每读成一页就给它一个编号（一次对话里同一个网址编号不变），模型在回答里标 [1]，
界面把编号变成能点的、在回复下面列出来源。编号和网址是程序记的，模型编不出一个不存在的来源。
"""

from __future__ import annotations

import datetime as dt
import hashlib
import re
import time
from urllib.parse import parse_qs, quote, unquote, urldefrag, urlencode, urlparse

from .browser import BrowserService
from .tools import Tool, ToolContext, ToolResult, _fn
from .web_tools import _BING_CK, _challenge, _host, _snapshot, _unwrap_bing, _wrap, goto

READ_CAP = 12_000  # 一次给多少字的正文（和整页结构的上限一样，但全是正文）；更长的用 start 接着读
MIN_TEXT = 200  # 正文不到这么多字：多半是链接页、登录页、还没渲染出来，退回整页结构
LINK_SHARE = 0.5  # 取出来的字里链接上的字超过这个比例：是目录 / 列表页，同样退回整页结构（那里有每条链接的网址）
MAX_SOURCES = 300
WEIXIN_PAGE_SIZE = 10
BILI_PAGE_SIZE = 15

# 回答里的来源标注：[1]、[1][2]、[1, 2]、【1】、[来源 1] 都认；后面跟着 ( 的是 markdown 链接，不算
CITE_RE = re.compile(r"[\[【](?:来源\s*)?(\d{1,3}(?:\s*[,，、]\s*\d{1,3})*)[\]】](?!\()")
_WEIXIN_SITE_RE = re.compile(r"(?:^|\s)site:mp\.weixin\.qq\.com(?=\s|$)", re.I)
_BILI_VIDEO_RE = re.compile(r"^https?://(?:www\.|m\.)?bilibili\.com/(?:video/(?:BV[0-9A-Za-z]+|av\d+)|list/)", re.I)
_BILI_BVID_RE = re.compile(r"/(BV[0-9A-Za-z]+)", re.I)
_BILI_AVID_RE = re.compile(r"/av(\d+)", re.I)

_SOURCE_ALIASES = {
    "": "web",
    "web": "web",
    "bing": "web",
    "weixin": "weixin",
    "wechat": "weixin",
    "mp": "weixin",
    "bilibili": "bilibili",
    "bili": "bilibili",
}

# B 站 WBI 签名重排表（公开固定常量）
_WBI_MIXIN_TAB = (
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
)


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


def _normalize_search(query: str, source: str = "") -> tuple[str, str]:
    """规范化搜索关键词与渠道；Bing 搜不到公众号，显式带 site:mp.weixin.qq.com 时自动改走微信搜索。"""
    q = " ".join(str(query or "").split())
    src = _SOURCE_ALIASES.get(str(source or "").strip().lower(), "web")
    if src == "web" and _WEIXIN_SITE_RE.search(q):
        cleaned = " ".join(_WEIXIN_SITE_RE.sub(" ", q).split())
        if cleaned:
            return cleaned, "weixin"
    return q, src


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

# 搜狗微信垂直搜索（www.sogou.com/iweixin）：直接给出 mp.weixin.qq.com 文章链接、公众号名与发布日期；
# 兼容旧版 weixin.sogou.com 的 ul.news-list > li 结构。
_WEIXIN_RESULTS_JS = r"""
() => {
  const txt = (el) => (el ? el.textContent : '').replace(/\s+/g, ' ').trim();
  const out = [];
  const cards = document.querySelectorAll('li.result-card-wrap');
  if (cards.length) {
    for (const li of cards) {
      const a = li.querySelector('a[data-log*="title"]') || li.querySelector('a[href*="mp.weixin.qq.com"]');
      if (!a || !a.href) continue;
      const sum = li.querySelector('a[data-log*="summary"] p, a[data-log*="summary"]');
      const meta = li.querySelector('a[data-log*="metainfo"]');
      const spans = meta ? [...meta.querySelectorAll('span')].map(txt).filter(Boolean) : [];
      out.push({
        title: txt(a),
        url: a.href,
        site: spans[0] || '',
        date: spans[1] || '',
        snippet: txt(sum),
      });
    }
    return out;
  }
  for (const li of document.querySelectorAll('ul.news-list > li')) {
    const a = li.querySelector('h3 a');
    if (!a || !a.href) continue;
    out.push({
      title: txt(a),
      url: a.href,
      site: txt(li.querySelector('.s-p .all-time-y2, .s-p a.account')),
      date: txt(li.querySelector('.s-p span.s2')),
      snippet: txt(li.querySelector('p.txt-info')),
    });
  }
  return out;
}
"""

# B 站站内搜索（search.bilibili.com/all）：提取视频卡片，跳过 cm.bilibili.com 广告与推广卡片。
_BILI_RESULTS_JS = r"""
() => {
  const txt = (el) => (el ? el.textContent : '').replace(/\s+/g, ' ').trim();
  const out = [];
  for (const card of document.querySelectorAll('.bili-video-card')) {
    if (card.querySelector('.bili-video-card__info--ad, .ad-icon')) continue;
    const tit = card.querySelector('.bili-video-card__info--tit');
    const a = (tit && tit.closest('a')) || card.querySelector('a[href*="/video/"], a[href*="/bangumi/"]');
    if (!a || !a.href) continue;
    const title = ((tit && (tit.getAttribute('title') || tit.textContent)) || a.textContent || '').replace(/\s+/g, ' ').trim();
    const author = txt(card.querySelector('.bili-video-card__info--author'));
    const date = txt(card.querySelector('.bili-video-card__info--date')).replace(/^[·•\s]+/, '');
    const duration = txt(card.querySelector('.bili-video-card__stats__duration'));
    const stats = [...card.querySelectorAll('.bili-video-card__stats--item')].map(txt).filter(Boolean);
    out.push({
      title,
      url: a.href,
      site: author,
      date,
      duration,
      views: stats[0] || '',
    });
  }
  return out;
}
"""

# 取正文。宁可多带一点，不要挑错块把答案丢了：不去猜「哪一块是文章」，而是从整页（有且只有一个够大的
# main / article 时从它，微信公众号锁定 #js_content）往下走，跳过肯定不是正文的（导航、页脚、侧栏、隐藏的、
# 浮层、成片的链接）。
# 「够小才跳」：类名像 sidebar / footer 的块、position:fixed 的块、成片链接，只有字数不到全页三成才跳——
# 有的站把整页包在 class="content-with-sidebar" 或一个 fixed 的滚动容器里。
# 统计全页字数时排除 SCRIPT / STYLE 等不可见标签，避免 SPA 页内嵌的巨大 JSON 脚本把 total 撑爆导致正文被误伤。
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
  const txt = (el) => (el ? el.textContent : '').replace(/\s+/g, ' ').trim();
  const len = (el) => {
    if (!el) return 0;
    let n = 0;
    const w = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
    let node;
    while ((node = w.nextNode())) {
      const p = node.parentElement;
      if (p && DROP.has(p.tagName)) continue;
      n += node.nodeValue.replace(/\s+/g, '').length;
    }
    return n;
  };
  const total = Math.max(1, len(document.body));
  const minor = (el) => len(el) < total * 0.3;
  const fileLink = (a) => FILE.test(a.getAttribute('href') || '') && !!a.textContent.trim();  // 只包着一张图的不算
  const hasFile = (el) => [...el.querySelectorAll('a[href]')].some(fileLink);

  let root = document.body;
  let wxTitle = '';
  const wxPrefix = [];
  const jsContent = document.getElementById('js_content');
  const wxHost = location.hostname === 'mp.weixin.qq.com' || (jsContent && document.getElementById('activity-name'));
  if (wxHost && jsContent && len(jsContent) >= 50) {
    root = jsContent;
    wxTitle = txt(document.getElementById('activity-name'));
    const wxAccount = txt(document.getElementById('js_name'));
    const wxTime = txt(document.getElementById('publish_time'));
    if (wxTitle) wxPrefix.push('# ' + wxTitle + '\n');
    const meta = [wxAccount ? '公众号：' + wxAccount : '', wxTime ? '发布时间：' + wxTime : ''].filter(Boolean).join(' · ');
    if (meta) wxPrefix.push(meta + '\n\n');
  } else {
    const mains = document.querySelectorAll('main, [role="main"]');
    const arts = document.querySelectorAll('article');
    if (mains.length === 1 && len(mains[0]) >= total * 0.4) root = mains[0];
    else if (arts.length === 1 && len(arts[0]) >= total * 0.4) root = arts[0];
  }

  const out = [...wxPrefix];
  const push = (s) => out.push(s);
  const rootHidden = getComputedStyle(root).visibility === 'hidden';
  let all = 0, linked = 0;  // 给出去的字里有多少是链接上的字：大半都是链接的是目录页，不是正文
  const count = (node) => {
    const k = node.nodeValue.replace(/\s+/g, '').length;
    all += k;
    if (node.parentElement && node.parentElement.closest('a[href]')) linked += k;
  };
  const skip = (el) => {
    if (el === root) return false;
    const tag = el.tagName;
    if (DROP.has(tag)) return true;
    if (el.getAttribute('aria-hidden') === 'true' || el.hidden) return true;
    const role = el.getAttribute('role');
    if (role && ROLES.has(role)) return true;
    if (tag === 'HEADER' && !el.closest('article, main, [role="main"]')) return true;
    const cs = getComputedStyle(el);
    if (cs.display === 'none' || (cs.visibility === 'hidden' && !rootHidden)) return true;
    if ((cs.position === 'fixed' || cs.position === 'sticky') && minor(el)) return true;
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
  const lines = out.join('').split('\n').map((l) => l.replace(/[ \t\u00a0]+/g, ' ').trim());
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
  return { title: wxTitle || (document.title || '').trim(), url: location.href, text, links: all ? linked / all : 0, anchor: mark };
}
"""


def _poll_eval(page, script: str, tries: int = 6, delay_ms: int = 500) -> list[dict]:
    rows: list[dict] = []
    for i in range(tries):  # 结果有时晚一点才插进页面
        try:
            rows = page.evaluate(script) or []
        except Exception:  # noqa: BLE001 — 页面正在跳转
            rows = []
        if rows:
            break
        try:
            if _challenge(page.title(), page.url, ""):
                break  # 已经跳到人机验证页，不等空结果
        except Exception:  # noqa: BLE001
            pass
        if i < tries - 1:
            page.wait_for_timeout(delay_ms)
    return rows


def _results(page) -> list[dict]:
    rows = _poll_eval(page, _RESULTS_JS)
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


def _weixin_results(page) -> list[dict]:
    rows = _poll_eval(page, _WEIXIN_RESULTS_JS)
    seen: set[str] = set()
    out = []
    for r in rows:
        url = str(r.get("url") or "").strip()
        if url.startswith("http://mp.weixin.qq.com/"):
            url = "https://" + url[len("http://"):]
        title = str(r.get("title") or "").strip()
        if not url.startswith("http") or url in seen or not title:
            continue
        seen.add(url)
        out.append({
            "title": title,
            "url": url,
            "site": str(r.get("site") or "").strip(),
            "date": str(r.get("date") or "").strip(),
            "snippet": str(r.get("snippet") or "").strip()[:240],
        })
    return out


def _bili_results(page) -> list[dict]:
    rows = _poll_eval(page, _BILI_RESULTS_JS)
    seen: set[str] = set()
    out = []
    for r in rows:
        url = str(r.get("url") or "").strip()
        if url.startswith("//"):
            url = "https:" + url
        host = _host(url).lower()
        if not url.startswith("http") or host.startswith("cm.") or host.startswith("ad."):
            continue
        if any(seg in url for seg in ("/video/", "/cheese/", "/bangumi/")):
            url = url.split("?", 1)[0]
        title = str(r.get("title") or "").strip()
        if not title or url in seen:
            continue
        seen.add(url)
        parts = []
        if r.get("duration"):
            parts.append(f"时长 {str(r['duration']).strip()}")
        if r.get("views"):
            parts.append(f"播放 {str(r['views']).strip()}")
        if r.get("date"):
            parts.append(str(r["date"]).strip())
        out.append({
            "title": title,
            "url": url,
            "site": str(r.get("site") or "").strip(),
            "snippet": " · ".join(parts),
        })
    return out[:BILI_PAGE_SIZE]


# ---- B 站视频核心内容提取（简介、分P、章节看点、AI 总结、完整字幕、置顶与热门评论） ----

def _is_bili_video_url(url: str) -> bool:
    return bool(_BILI_VIDEO_RE.search(str(url or "").strip()))


def _bili_mixin_key(img_url: str, sub_url: str) -> str:
    img_key = str(img_url or "").rsplit("/", 1)[-1].split(".")[0]
    sub_key = str(sub_url or "").rsplit("/", 1)[-1].split(".")[0]
    raw = img_key + sub_key
    if len(raw) < 64:
        return ""
    return "".join(raw[i] for i in _WBI_MIXIN_TAB)[:32]


def _bili_wbi_sign(params: dict, img_url: str, sub_url: str, wts: int | None = None) -> str:
    """按 B 站 WBI 规则签名查询参数；拿不到 key 时退回未签名参数串。"""
    clean = {k: "".join(c for c in str(v) if c not in "!'()*") for k, v in params.items() if v is not None}
    mixin = _bili_mixin_key(img_url, sub_url)
    if not mixin:
        return urlencode(sorted(clean.items()))
    clean["wts"] = str(int(time.time()) if wts is None else int(wts))
    qs = urlencode(sorted(clean.items()))
    w_rid = hashlib.md5((qs + mixin).encode("utf-8")).hexdigest()
    return f"{qs}&w_rid={w_rid}"


def _fmt_duration(sec: int | float | None) -> str:
    try:
        s = max(0, int(sec or 0))
    except (TypeError, ValueError):
        return ""
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def _fmt_count(n: int | float | None) -> str:
    try:
        v = int(n or 0)
    except (TypeError, ValueError):
        return ""
    if v >= 100_000_000:
        return f"{v / 100_000_000:.2f}亿"
    if v >= 10_000:
        return f"{v / 10_000:.1f}万"
    return str(v)


def _fmt_date(ts: int | float | None) -> str:
    try:
        v = int(ts or 0)
        if v <= 0:
            return ""
        return dt.datetime.fromtimestamp(v).strftime("%Y-%m-%d")
    except Exception:  # noqa: BLE001
        return ""


def _pick_bili_subtitle(tracks: list[dict]) -> dict | None:
    """挑最合适的一条有下载地址的字幕轨：优先中文（人工 > AI），否则取第一条可用轨道。"""
    usable = [t for t in (tracks or []) if isinstance(t, dict) and str(t.get("subtitle_url") or "").strip()]
    if not usable:
        return None

    def rank(t: dict) -> tuple[int, int]:
        lan = str(t.get("lan") or "").lower()
        is_ai = 1 if (t.get("ai_type") or lan.startswith("ai-")) else 0
        if lan in ("zh-cn", "zh-hans", "zh"):
            return (0, is_ai)
        if "zh" in lan:
            return (1, is_ai)
        if lan.startswith("en") or "en" in lan:
            return (2, is_ai)
        return (3, is_ai)

    return min(usable, key=rank)


def _format_bili_subtitles(body: list[dict], group_sec: float = 40.0) -> str:
    """把逐句字幕按时间段合并成易读段落（约每 40 秒或 260 字一段），既保留定位时间戳又省 token。"""
    paras: list[str] = []
    buf: list[str] = []
    start_ts: float | None = None
    buf_len = 0

    def flush() -> None:
        nonlocal buf, start_ts, buf_len
        if not buf:
            return
        parts = [buf[0]]
        for seg in buf[1:]:
            prev = parts[-1]
            # 只在不同字幕条之间按需补全角逗号，不改单条字幕内部原有的中英文空格
            if prev and prev[-1] not in "，。！？；：、,.!?;:" and (
                ("\u4e00" <= prev[-1] <= "\u9fff") or ("\u4e00" <= seg[0] <= "\u9fff")
            ):
                parts.append("，" + seg)
            else:
                parts.append(" " + seg)
        paras.append(f"[{_fmt_duration(start_ts or 0)}] {''.join(parts)}")
        buf, start_ts, buf_len = [], None, 0

    for item in body or []:
        if not isinstance(item, dict):
            continue
        text = " ".join(str(item.get("content") or "").split())
        if not text:
            continue
        ts = float(item.get("from") or 0)
        if start_ts is None:
            start_ts = ts
        elif (ts - start_ts >= group_sec) or (buf_len + len(text) > 280):
            flush()
            start_ts = ts
        buf.append(text)
        buf_len += len(text)
    flush()
    return "\n".join(paras)


def _format_bili_video(info: dict, *, interactive: bool = True) -> dict:
    """把抓回来的 B 站视频结构化数据整理成清晰的正文文本，供 web_read 直接返回和翻页/检索。"""
    vd = info.get("videoData") or {}
    title = str(vd.get("title") or info.get("docTitle") or "").strip()
    url = str(info.get("url") or "").strip()
    owner = str((vd.get("owner") or {}).get("name") or "").strip()
    tname = str(vd.get("tname") or "").strip()
    pub = _fmt_date(vd.get("pubdate"))
    pages = vd.get("pages") or []
    part_no = max(1, int(info.get("p") or 1))
    cur_page = pages[part_no - 1] if 1 <= part_no <= len(pages) else {}
    dur = _fmt_duration(cur_page.get("duration") or vd.get("duration"))

    lines: list[str] = []
    if title:
        lines.append(f"# {title}")
    meta = [x for x in (
        f"UP主：{owner}" if owner else "",
        f"时长：{dur}" if dur else "",
        f"发布：{pub}" if pub else "",
        f"分区：{tname}" if tname else "",
    ) if x]
    if meta:
        lines.append(" · ".join(meta))

    stat = vd.get("stat") or {}
    stat_parts = [x for x in (
        f"播放 {_fmt_count(stat.get('view'))}" if stat.get("view") else "",
        f"点赞 {_fmt_count(stat.get('like'))}" if stat.get("like") else "",
        f"投币 {_fmt_count(stat.get('coin'))}" if stat.get("coin") else "",
        f"收藏 {_fmt_count(stat.get('favorite'))}" if stat.get("favorite") else "",
        f"评论 {_fmt_count(stat.get('reply'))}" if stat.get("reply") else "",
        f"弹幕 {_fmt_count(stat.get('danmaku'))}" if stat.get("danmaku") else "",
    ) if x]
    if stat_parts:
        lines.append("数据：" + " · ".join(stat_parts))

    tags = [str(t).strip() for t in (info.get("tags") or []) if str(t).strip()]
    if tags:
        lines.append("标签：" + "、".join(tags[:12]))

    season = (vd.get("ugc_season") or {}).get("title")
    if season:
        lines.append(f"所属合集：{str(season).strip()}")

    if len(pages) > 1:
        cur_part = str(cur_page.get("part") or "").strip()
        lines.append(f"当前分P：P{part_no} {cur_part}（共 {len(pages)}P）".strip())

    # 简介：优先 desc_v2 拼接，兜底 desc
    desc_v2 = vd.get("desc_v2") or []
    desc = "\n".join(str(x.get("raw_text") or "").strip() for x in desc_v2 if isinstance(x, dict) and str(x.get("raw_text") or "").strip())
    if not desc:
        desc = str(vd.get("desc") or "").strip()
    if desc and desc != "-":
        lines.append(f"\n## 视频简介\n{desc}")

    # 多P目录
    if len(pages) > 1:
        p_lines = []
        for idx, pg in enumerate(pages[:40], 1):
            pt = str(pg.get("part") or f"第 {idx} 集").strip()
            pd = _fmt_duration(pg.get("duration"))
            mark = "（当前）" if idx == part_no else ""
            p_lines.append(f"- P{idx}. {pt}" + (f" [{pd}]" if pd else "") + mark)
        if len(pages) > 40:
            p_lines.append(f"- …（还有 {len(pages) - 40} 个分P）")
        lines.append("\n## 分P目录\n" + "\n".join(p_lines))

    # 视频章节 / 看点（免登录即可获取）
    vps = [vp for vp in (info.get("viewPoints") or []) if isinstance(vp, dict) and str(vp.get("content") or "").strip()]
    if vps:
        vp_lines = []
        for vp in vps:
            fr = _fmt_duration(vp.get("from"))
            to = _fmt_duration(vp.get("to"))
            span = f"{fr}–{to}" if to and to != fr else fr
            vp_lines.append(f"- [{span}] {str(vp['content']).strip()}")
        lines.append("\n## 视频章节\n" + "\n".join(vp_lines))

    # AI 视频总结与分节要点
    conc = info.get("conclusion") or {}
    mr = ((conc.get("data") or {}).get("model_result") or {}) if isinstance(conc, dict) and conc.get("code") == 0 else {}
    has_summary = False
    if mr and (mr.get("summary") or mr.get("outline")):
        sum_lines = []
        if str(mr.get("summary") or "").strip():
            sum_lines.append(str(mr["summary"]).strip())
        for sec in (mr.get("outline") or []):
            if not isinstance(sec, dict):
                continue
            stitle = str(sec.get("title") or "").strip()
            sts = _fmt_duration(sec.get("timestamp"))
            if stitle:
                sum_lines.append(f"\n### [{sts}] {stitle}" if sts else f"\n### {stitle}")
            for pt in (sec.get("part_outline") or []):
                if not isinstance(pt, dict):
                    continue
                pc = str(pt.get("content") or "").strip()
                pts = _fmt_duration(pt.get("timestamp"))
                if pc:
                    sum_lines.append(f"- [{pts}] {pc}" if pts else f"- {pc}")
        if sum_lines:
            has_summary = True
            lines.append("\n## AI 视频总结\n" + "\n".join(sum_lines))

    # 完整字幕文本（核心口播内容）
    sub_body = info.get("subtitleBody") or []
    sub_text = _format_bili_subtitles(sub_body) if sub_body else ""
    has_sub = bool(sub_text)
    if sub_text:
        sub_label = str(info.get("subtitleLabel") or "字幕").strip()
        lines.append(f"\n## 视频字幕（{sub_label}）\n{sub_text}")

    # UP主置顶评论 & 高赞热评
    pinned = [c for c in (info.get("pinnedComments") or []) if isinstance(c, dict) and str(c.get("msg") or "").strip()]
    if pinned:
        pin_lines = []
        for c in pinned[:2]:
            u = str(c.get("user") or "UP主").strip()
            lk = _fmt_count(c.get("like"))
            msg = str(c["msg"]).strip()[:600]
            pin_lines.append(f"- {u}" + (f"（{lk}赞）" if lk and lk != "0" else "") + f"：{msg}")
        lines.append("\n## UP主置顶评论\n" + "\n".join(pin_lines))

    hots = [c for c in (info.get("hotComments") or []) if isinstance(c, dict) and str(c.get("msg") or "").strip()]
    if hots:
        hot_lines = []
        for c in hots[:8]:
            u = str(c.get("user") or "网友").strip()
            lk = _fmt_count(c.get("like"))
            msg = " ".join(str(c["msg"]).split())[:400]
            hot_lines.append(f"- {u}" + (f"（{lk}赞）" if lk and lk != "0" else "") + f"：{msg}")
        lines.append("\n## 热门评论\n" + "\n".join(hot_lines))

    # 未登录导致没拿到完整字幕 / AI 总结时，给模型和用户一条明确可操作的提示
    is_login = bool(info.get("isLogin"))
    conc_need_login = isinstance(conc, dict) and conc.get("code") == -101
    sub_need_login = bool(info.get("needLoginSubtitle"))
    if not is_login and not has_sub and not has_summary and (sub_need_login or conc_need_login):
        if interactive:
            lines.append(
                "\n[注：当前浏览器未登录 B 站，暂无法读取该视频的完整字幕文本与 AI 总结（以上已提取简介、章节看点与热门评论）。"
                "如果这些信息还不够、需要视频里的逐字讲解与核心观点，可调用 browser_login（site 填「哔哩哔哩」）让用户登录一次，"
                "登录状态会记住，登完后再 web_read 同一网址即可拿到完整字幕与 AI 总结。]"
            )
        else:
            lines.append(
                "\n[注：当前浏览器未登录 B 站，暂无法读取该视频的完整字幕文本与 AI 总结（以上已提取简介、章节看点与热门评论）。"
                "如需视频里的完整口播字幕与 AI 总结，请先在内置浏览器中登录 B 站一次再重试。]"
            )

    text = "\n".join(lines).strip()
    return {"title": title, "url": url, "text": text, "links": 0.0, "anchor": -1, "is_bilibili": True}


_BILI_BOOTSTRAP_JS = r"""
async ([bvidHint, avidHint]) => {
  const fetchJson = async (u) => {
    try {
      const r = await fetch(u, { credentials: 'include', signal: AbortSignal.timeout(8000) });
      return await r.json();
    } catch { return null; }
  };
  const st = window.__INITIAL_STATE__ || {};
  let vd = st.videoData || null;
  const mismatch = bvidHint && vd && vd.bvid && vd.bvid.toLowerCase() !== bvidHint.toLowerCase();
  const tags = Array.isArray(st.tags) ? st.tags.map((t) => t && t.tag_name).filter(Boolean) : [];
  const needView = !vd || !vd.bvid || mismatch;
  const [nav, view] = await Promise.all([
    fetchJson('https://api.bilibili.com/x/web-interface/nav'),
    needView && (bvidHint || avidHint)
      ? fetchJson('https://api.bilibili.com/x/web-interface/view?' + (bvidHint ? ('bvid=' + encodeURIComponent(bvidHint)) : ('aid=' + encodeURIComponent(avidHint))))
      : Promise.resolve(null),
  ]);
  if (view && view.code === 0 && view.data) vd = view.data;
  return {
    url: location.href,
    docTitle: (document.title || '').trim(),
    videoData: vd,
    tags,
    isLogin: !!(nav && nav.data && nav.data.isLogin),
    wbiImg: (nav && nav.data && nav.data.wbi_img) || null,
  };
}
"""

_BILI_FETCH_DETAILS_JS = r"""
async ([qsPlayer, qsConc, qsReply, bvid, cid, aid]) => {
  const fetchJson = async (u, creds = 'include') => {
    try {
      const r = await fetch(u, { credentials: creds, signal: AbortSignal.timeout(8000) });
      return await r.json();
    } catch { return null; }
  };
  const [pWbi, conc, repWbi] = await Promise.all([
    fetchJson('https://api.bilibili.com/x/player/wbi/v2?' + qsPlayer),
    qsConc ? fetchJson('https://api.bilibili.com/x/web-interface/view/conclusion/get?' + qsConc) : Promise.resolve(null),
    qsReply ? fetchJson('https://api.bilibili.com/x/v2/reply/wbi/main?' + qsReply) : Promise.resolve(null),
  ]);
  let player = pWbi;
  if (!player || player.code !== 0) {
    player = await fetchJson(`https://api.bilibili.com/x/player/v2?bvid=${encodeURIComponent(bvid)}&cid=${encodeURIComponent(cid)}`);
  }
  let reply = repWbi;
  if (!reply || reply.code !== 0 || !(reply.data && ((reply.data.replies || []).length || (reply.data.top_replies || []).length))) {
    const r2 = await fetchJson(`https://api.bilibili.com/x/v2/reply?type=1&oid=${encodeURIComponent(aid)}&sort=2&ps=10`);
    if (r2 && r2.code === 0) reply = r2;
  }
  return { player, conclusion: conc, reply };
}
"""

_BILI_SHADOW_COMMENTS_JS = r"""
() => {
  const bc = document.querySelector('bili-comments');
  if (!bc || !bc.shadowRoot) return [];
  const out = [];
  for (const th of bc.shadowRoot.querySelectorAll('bili-comment-thread-renderer')) {
    if (out.length >= 8) break;
    const c = th.shadowRoot && th.shadowRoot.querySelector('bili-comment-renderer');
    const rt = c && c.shadowRoot && c.shadowRoot.querySelector('bili-rich-text');
    const p = rt && rt.shadowRoot && rt.shadowRoot.querySelector('#contents');
    const u = c && c.shadowRoot && c.shadowRoot.querySelector('bili-comment-user-info');
    const uname = u && u.shadowRoot && u.shadowRoot.querySelector('#user-name');
    const msg = p ? p.textContent.replace(/\s+/g, ' ').trim() : '';
    if (msg) out.push({ user: uname ? uname.textContent.trim() : '网友', like: 0, msg });
  }
  return out;
}
"""


def _parse_bili_replies(reply_json: dict | None) -> tuple[list[dict], list[dict]]:
    if not isinstance(reply_json, dict) or reply_json.get("code") != 0:
        return [], []
    data = reply_json.get("data") or {}
    pinned: list[dict] = []
    seen: set[str] = set()

    def _pack(r: dict) -> dict | None:
        if not isinstance(r, dict):
            return None
        msg = str((r.get("content") or {}).get("message") or "").strip()
        if not msg:
            return None
        key = str(r.get("rpid") or msg[:40])
        if key in seen:
            return None
        seen.add(key)
        return {
            "user": str((r.get("member") or {}).get("uname") or "").strip(),
            "like": int(r.get("like") or 0),
            "msg": msg,
        }

    for cand in (
        (data.get("top") or {}).get("upper"),
        (data.get("upper") or {}).get("top"),
        *(data.get("top_replies") or []),
    ):
        item = _pack(cand)
        if item:
            pinned.append(item)

    hots: list[dict] = []
    for cand in (*(data.get("hots") or []), *(data.get("replies") or [])):
        item = _pack(cand)
        if item:
            hots.append(item)
    return pinned, hots


def _extract_bilibili(page, *, interactive: bool = True) -> dict | None:
    """从当前打开的 B 站视频页提取核心内容（简介、分P、章节看点、AI 总结、字幕全文、置顶/热评）。"""
    cur_url = page.url or ""
    bvid_m = _BILI_BVID_RE.search(cur_url)
    avid_m = _BILI_AVID_RE.search(cur_url)
    bvid_hint = bvid_m.group(1) if bvid_m else ""
    avid_hint = avid_m.group(1) if avid_m else ""

    boot: dict = {}
    for i in range(4):
        try:
            boot = page.evaluate(_BILI_BOOTSTRAP_JS, [bvid_hint, avid_hint]) or {}
        except Exception:  # noqa: BLE001 — 页面可能正在跳转
            boot = {}
        if (boot.get("videoData") or {}).get("bvid"):
            break
        if i < 3:
            page.wait_for_timeout(600)

    vd = boot.get("videoData") or {}
    bvid = str(vd.get("bvid") or bvid_hint or "").strip()
    aid = vd.get("aid") or avid_hint or ""
    if not bvid and not aid:
        return None

    # 识别多P参数 ?p=N，拿到当前分P的 cid
    qs = parse_qs(urlparse(boot.get("url") or cur_url).query)
    try:
        part_no = max(1, int((qs.get("p") or ["1"])[0]))
    except ValueError:
        part_no = 1
    pages = vd.get("pages") or []
    cid = (pages[part_no - 1].get("cid") if 1 <= part_no <= len(pages) else None) or vd.get("cid") or ""
    up_mid = (vd.get("owner") or {}).get("mid") or ""

    wbi = boot.get("wbiImg") or {}
    img_url, sub_url = str(wbi.get("img_url") or ""), str(wbi.get("sub_url") or "")
    qs_player = _bili_wbi_sign({"bvid": bvid, "cid": cid}, img_url, sub_url)
    qs_conc = _bili_wbi_sign({"bvid": bvid, "cid": cid, "up_mid": up_mid}, img_url, sub_url) if (img_url and sub_url and up_mid) else ""
    qs_reply = _bili_wbi_sign(
        {"oid": aid, "type": 1, "mode": 3, "pagination_str": '{"offset":""}', "plat": 1, "web_location": 1315875},
        img_url, sub_url,
    ) if (aid and img_url and sub_url) else ""

    try:
        details = page.evaluate(_BILI_FETCH_DETAILS_JS, [qs_player, qs_conc, qs_reply, bvid, str(cid), str(aid)]) or {}
    except Exception:  # noqa: BLE001
        details = {}

    player_data = ((details.get("player") or {}).get("data") or {}) if isinstance(details.get("player"), dict) else {}
    view_points = player_data.get("view_points") or []
    need_login_sub = bool(player_data.get("need_login_subtitle"))
    sub_tracks = list((player_data.get("subtitle") or {}).get("subtitles") or [])
    if not sub_tracks:
        sub_tracks = list((vd.get("subtitle") or {}).get("list") or [])

    picked = _pick_bili_subtitle(sub_tracks)
    sub_body: list[dict] = []
    sub_label = ""
    if picked:
        surl = str(picked.get("subtitle_url") or "").strip()
        if surl.startswith("//"):
            surl = "https:" + surl
        sub_label = str(picked.get("lan_doc") or picked.get("lan") or "字幕").strip()
        if surl.startswith("http"):
            try:
                sub_json = page.evaluate(
                    """async (u) => {
                      try {
                        const r = await fetch(u, { credentials: 'omit', signal: AbortSignal.timeout(8000) });
                        return await r.json();
                      } catch { return null; }
                    }""",
                    surl,
                )
                if isinstance(sub_json, dict) and isinstance(sub_json.get("body"), list):
                    sub_body = sub_json["body"]
            except Exception:  # noqa: BLE001
                pass

    pinned, hots = _parse_bili_replies(details.get("reply"))
    if not pinned and not hots:
        try:
            hots = page.evaluate(_BILI_SHADOW_COMMENTS_JS) or []
        except Exception:  # noqa: BLE001
            hots = []

    info = {
        "url": boot.get("url") or cur_url,
        "docTitle": boot.get("docTitle") or "",
        "videoData": vd,
        "tags": boot.get("tags") or [],
        "p": part_no,
        "isLogin": bool(boot.get("isLogin")),
        "viewPoints": view_points,
        "needLoginSubtitle": need_login_sub,
        "conclusion": details.get("conclusion"),
        "subtitleBody": sub_body,
        "subtitleLabel": sub_label,
        "pinnedComments": pinned,
        "hotComments": hots,
    }
    return _format_bili_video(info, interactive=interactive)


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


def _same_sogou_weixin_query(page_url: str, query: str) -> bool:
    u = urlparse(page_url or "")
    if u.hostname != "www.sogou.com" or not u.path.startswith(("/iweixin", "/isearch")):
        return False
    qs = parse_qs(u.query)
    if (qs.get("tab") or [""])[0] != "weixin_vertical":
        return False
    cur_q = " ".join((qs.get("query") or [""])[0].split())
    return cur_q == query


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


def _search_label(a: dict) -> str:
    q, src = _normalize_search(str(a.get("query") or ""), str(a.get("source") or ""))
    prefix = {"weixin": "上网搜了公众号", "bilibili": "上网搜了B站"}.get(src, "上网搜了")
    return f"{prefix}「{q[:40]}」"


def research_tools(interactive: bool = True) -> list[Tool]:
    """interactive=False：代码模式 / 对话模式。那里没有 browser_ 那几个工具（不能点、不能把登录 / 验证交给用户），
    所以不让结果和说明里提它们；要验证是真人的网站直接说看不了、换来源。"""
    def blocked(svc: BrowserService, why: str) -> str:
        svc.last_title = ""
        return (f"错误：这个网站要先验证是真人（「{why}」），这里过不了。换一个来源；最后也没查到的话，"
                "在答复里说明这个网站因为验证没看成。")

    def search(svc: BrowserService, a: dict, ctx: ToolContext) -> str:
        q, src = _normalize_search(str(a.get("query") or ""), str(a.get("source") or ""))
        if not q:
            raise LookupError("query 不能为空：写要搜的关键词。")
        n = max(1, int(a.get("page") or 1))

        if src == "weixin":
            page = svc.page()
            if not _same_sogou_weixin_query(page.url, q):
                page = goto(svc, "https://www.sogou.com/iweixin?tab=weixin_vertical&query=" + quote(q))
            all_rows = _weixin_results(page)
            if not all_rows:
                why = "" if interactive else _challenge(page.title(), page.url, "")
                if why:
                    return blocked(svc, why)
                return _snapshot(svc, f"没能把微信公众号「{q}」的搜索结果整理成列表，下面是搜索页的页面结构。\n")
            start_i = (n - 1) * WEIXIN_PAGE_SIZE
            rows = all_rows[start_i:start_i + WEIXIN_PAGE_SIZE]
            if not rows:
                return f"微信公众号搜「{q}」第 {n} 页没有更多结果了（共加载了 {len(all_rows)} 篇推文），可以换关键词或改用 source=web 再搜。"
            svc.last_title = page.title()
            head = "".join(f"[{x}]\n" for x in svc.take_dialogs())
            lines = [f"{head}微信公众号搜「{q}」的结果" + (f"（第 {n} 页）" if n > 1 else "") + "："]
            for i, r in enumerate(rows, start_i + 1):
                meta = " · ".join(x for x in (r.get("site"), r.get("date")) if x)
                tail = f"　— {meta}" if meta else ""
                lines.append(f"{i}. {r['title']}{tail}\n   {r['url']}" + (f"\n   {r['snippet']}" if r["snippet"] else ""))
            more = f"或看第 {n + 1} 页（page={n + 1}）" if start_i + len(rows) < len(all_rows) else "或改用 source=web 搜全网"
            lines.append("[以上是微信公众号推文的搜索摘要。挑最相关的用 web_read 读推文原文再回答；"
                         f"都不相关就换关键词再搜，{more}。]")
            return "\n".join(lines)

        if src == "bilibili":
            url = "https://search.bilibili.com/all?keyword=" + quote(q) + (f"&page={n}" if n > 1 else "")
            page = goto(svc, url)
            rows = _bili_results(page)
            if not rows:
                why = "" if interactive else _challenge(page.title(), page.url, "")
                if why:
                    return blocked(svc, why)
                return _snapshot(svc, f"没能把 B 站「{q}」的搜索结果整理成列表，下面是搜索页的页面结构。\n")
            svc.last_title = page.title()
            head = "".join(f"[{x}]\n" for x in svc.take_dialogs())
            lines = [f"{head}B站搜「{q}」的视频结果" + (f"（第 {n} 页）" if n > 1 else "") + "："]
            for i, r in enumerate(rows, 1):
                site = f"　— UP主：{r['site']}" if r["site"] else ""
                lines.append(f"{i}. {r['title']}{site}\n   {r['url']}" + (f"\n   {r['snippet']}" if r["snippet"] else ""))
            lines.append("[挑最相关的视频用 web_read 打开，可直接提取视频简介、分P、章节看点、AI 总结、字幕文本与热门评论；"
                         f"都不相关就换关键词再搜，或看第 {n + 1} 页（page={n + 1}）。]")
            return "\n".join(lines)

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
                     f"都不相关就换关键词再搜，或看第 {n + 1} 页（page={n + 1}）。"
                     "查国内行业分析、政策解读、深度推文也可试 source=weixin；查教程/评测视频可用 source=bilibili。]")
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

        data: dict | None = None
        if _is_bili_video_url(page.url):
            cached = getattr(svc, "_bili_cache", None)
            if (start > 0 or words) and isinstance(cached, tuple) and len(cached) == 2 and _same_page(cached[0], page.url):
                data = cached[1]
            else:
                data = _extract_bilibili(page, interactive=interactive)
                if data and data.get("text"):
                    svc._bili_cache = (page.url, data)  # type: ignore[attr-defined]

        frag = unquote(urldefrag(url)[1])
        if data is None or not (data.get("text") or ""):
            data = _extract(page, frag)

        text, title = data.get("text") or "", data.get("title") or page.title()
        why = _challenge(title, page.url, text[:1500])
        if why and not interactive:
            return blocked(svc, why)
        if why:
            return _snapshot(svc, head)  # 人机验证页：_snapshot 会先等它自己过，过不了带上交给用户的提示
        if not data.get("is_bilibili") and (len(text) < MIN_TEXT or float(data.get("links") or 0) > LINK_SHARE):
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
                               "支持按渠道搜索：默认全网（web），查国内行业深度分析、政策解读、产品评测、地方通知公告或特定推文可用微信公众号（weixin，往往更快更准），"
                               "查教程、实操演示、科普评测视频可用 B 站（bilibili）。摘要只用来挑页面，回答要以 web_read 读到的原文为准。",
                 {"query": {"type": "string", "description": "关键词，像平时在搜索引擎里搜那样写；要找某个网站的内容可以带上网站名"},
                  "source": {"type": "string", "enum": ["web", "weixin", "bilibili"],
                             "description": "搜索渠道：web = 全网网页（默认，适合官网、政策原文、文档、新闻、外文资料）；"
                                            "weixin = 微信公众号推文（查行业解读、深度长文、评测复盘、地方通知或特定公众号推文更快更准）；"
                                            "bilibili = B站视频（查教程、科普、产品评测、实操演示）"},
                  "page": {"type": "integer", "description": "第几页结果，默认 1"}}, ["query"]),
             _wrap(search), "read", _search_label),
        Tool(_fn("web_read", "读一个网页的正文：去掉导航、侧栏、页脚、广告，只给正文文字（标题、段落、列表、表格），开头带这一页的来源编号。"
                             "微信公众号文章会自动提取标题、公众号、发布时间与完整正文；B 站视频页（bilibili.com/video/…）会自动提取简介、分P、章节看点、AI 总结、完整字幕与热门评论。"
                             "长文章或长视频字幕一次给一段，用 start 接着读，或用 find 只找含某个词的段落。"
                             + ("页面留在浏览器里：要在上面点按钮、填表、翻页、登录，接着用 browser_snapshot 拿页面结构再操作。" if interactive else "")
                             + "网址指向文件（pdf、docx……）时会下载到「下载」文件夹。",
                 {"url": {"type": "string", "description": "网址，照搜索结果或页面里给的原样写，不要自己拼。带着 #某一节 的就从那一节开始给"},
                  "start": {"type": "integer", "description": "从正文第几个字开始，接着读长文章或长视频字幕时用；默认 0"},
                  "find": {"type": "string", "description": "只找正文里含这个词的地方。写页面上会原样出现的一两个词（如 Path.walk、第三十八条、违约金），不要写一句话"}}, ["url"]),
             _wrap(read), "read", lambda a: f"读了网页 {_host(str(a.get('url') or ''))}"),
    ]
