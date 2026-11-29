"""演示稿（`.slides.html`）导出成可编辑的 .pptx。

做法是「浏览器排版、这里搬运」：Chromium 把每页按 960×540 排好，`_EXTRACT_JS`
逐元素量出位置和计算样式，python-pptx 按量到的结果生成**原生**的文本框、形状、
图片。不走「每页截一张图塞进 pptx」：那样收件人打开后一个字都改不了，而要 .pptx
而不是 PDF 的唯一理由就是要改。

三类东西，搬法不同：

| 源 | 目标 |
|----|------|
| 文字（按块级元素分组，一块一个文本框） | 文本框，逐 run 带字号/颜色/粗细/字间距 |
| 有底色/边框/圆角的盒子、渐变、背景图 | 矩形 / 圆角矩形 / 椭圆，线性渐变原样转过去 |
| `<img>` | 图片，`object-fit: cover/contain` 换算成裁剪 |
| 带 `data-chart` 的元素 | 原生图表（数据在属性里，见 ``parse_chart_spec``） |
| 旋转过的元素（含带字的） | 在未旋转的版面里量，导出成正的形状 + rotation，绕原来的 transform-origin 转回去 |
| SVG / canvas / 斜切或缩放过的元素 | 截成图片（不可编辑），报告里逐条列出 |

⚠️ **字体**：浏览器里量的是苹方 / Noto CJK，收件人电脑上是微软雅黑。中文字形都是
1em 宽，两者逐字等宽，所以换行位置基本不变；拉丁字母宽度略有出入，所以多行文本框
留 3% 余量、**单行文本框关掉自动换行**——浏览器里一行的标题，到 PowerPoint 里多出
半个字也不该折成两行。
"""
from __future__ import annotations

import asyncio
import base64
import io
import logging
import pathlib
import re
import urllib.parse

from ._absent import slides_service

logger = logging.getLogger(__name__)

_EMU_PER_PX = 9525            # 96 dpi：960×540 px = 10in × 5.625in，正好是 PowerPoint 的 16:9
_PT_PER_PX = 0.75
_RENDER_TIMEOUT_S = 120
_MAX_SLIDES = 80
_WRAP_SLACK = 0.03
_FONT = "Microsoft YaHei"
_MONO_FONT = "Consolas"


class PptxExportUnavailable(RuntimeError):
    """Playwright / Chromium / python-pptx 缺失。"""


# ── 浏览器侧：量 ───────────────────────────────────────────────────────────────

_EXTRACT_JS = r"""
({maxSlides}) => {
  const px = (v) => parseFloat(v) || 0;
  const slides = [...document.querySelectorAll('body > section.slide')].slice(0, maxSlides);
  // inline-block / inline-flex 是自带盒子的「小块」（标签、徽章），单独成一个文本框
  // 才放得准；只有纯 inline 才并进父级段落。
  const inlineish = (d) => d === 'inline' || d === 'contents';
  const RASTER_TAGS = new Set(['svg', 'canvas', 'video', 'iframe', 'object', 'embed', 'math']);
  let rasterSeq = 0;

  const opacityOf = (el, root) => {
    let o = 1;
    for (let a = el; a; a = a.parentElement) {
      o *= parseFloat(getComputedStyle(a).opacity);
      if (a === root) break;
    }
    return o;
  };
  const rotated = (cs) => {
    const t = cs.transform;
    if (!t || t === 'none') return false;
    const m = /matrix\(([^)]+)\)/.exec(t);
    if (!m) return true;                      // matrix3d 等：别猜
    const v = m[1].split(',').map(Number);
    return Math.abs(v[1]) > 1e-3 || Math.abs(v[2]) > 1e-3;
  };
  // 纯旋转 + 平移（不缩放、不斜切、不镜像）才能还原成「正的框 + rotation」
  const rigidOf = (cs) => {
    const m = /matrix\(([^)]+)\)/.exec(cs.transform);
    if (!m) return null;
    const [a, b, c, d, e, f] = m[1].split(',').map(Number);
    const ok = Math.abs(Math.hypot(a, b) - 1) < 1e-3 && Math.abs(Math.hypot(c, d) - 1) < 1e-3
      && Math.abs(a * c + b * d) < 1e-3 && a * d - b * c > 0;
    if (!ok) return null;
    const [ox, oy] = cs.transformOrigin.split(' ').map(px);
    return {a, b, c, d, e, f, ox, oy, deg: Math.atan2(b, a) * 180 / Math.PI};
  };
  // 一串刚体变换（内层在前）作用到一个点上
  const applyXf = (chain, x, y) => {
    for (const t of chain) {
      const dx = x - t.Ox, dy = y - t.Oy;
      [x, y] = [t.Ox + t.a * dx + t.c * dy + t.e, t.Oy + t.b * dx + t.d * dy + t.f];
    }
    return [x, y];
  };

  return slides.map((s) => {
    const sr = s.getBoundingClientRect();
    const rel = (r) => ({x: r.left - sr.left, y: r.top - sr.top, w: r.width, h: r.height});
    const scs = getComputedStyle(s);
    const items = [];
    // 放映动画：元素（或它的祖先）带 data-anim 的，它导出的每个形状都挂同一个动画组
    const animIds = new Map();
    const animOf = (el) => {
      for (let a = el; a && a !== s; a = a.parentElement) {
        if (a.hasAttribute('data-anim')) {
          if (!animIds.has(a)) animIds.set(a, animIds.size);
          return animIds.get(a);
        }
      }
      return null;
    };
    const xfStack = [];             // 外层在前；条目里存的是内层在前
    const pushI = (el, it) => {
      it.anim = animOf(el);
      if (xfStack.length) {
        const chain = xfStack.slice().reverse();
        if (it.type === 'raster') {
          // 截图是在 transform 复原之后截的（就是旋转后的样子），位置取旋转后的外接框
          const q = it.rect, pts = [[q.x, q.y], [q.x + q.w, q.y], [q.x, q.y + q.h], [q.x + q.w, q.y + q.h]]
            .map(([x, y]) => applyXf(chain, x, y));
          const xs = pts.map(p => p[0]), ys = pts.map(p => p[1]);
          it.rect = {x: Math.min(...xs), y: Math.min(...ys), w: Math.max(...xs) - Math.min(...xs), h: Math.max(...ys) - Math.min(...ys)};
        } else {
          it.xf = chain.map(t => ({Ox: t.Ox, Oy: t.Oy, a: t.a, b: t.b, c: t.c, d: t.d, e: t.e, f: t.f, deg: t.deg}));
        }
      }
      items.push(it);
    };
    const blocks = new Map();       // 块级元素 -> 文本框条目
    const textItem = (el) => {
      if (!blocks.has(el)) {
        const cs = getComputedStyle(el);
        const r = el.getBoundingClientRect();
        const item = {
          type: 'text', runs: [], rects: [],
          align: cs.textAlign, lineHeight: cs.lineHeight, fontSize: px(cs.fontSize),
          content: rel({
            left: r.left + px(cs.borderLeftWidth) + px(cs.paddingLeft),
            top: r.top + px(cs.borderTopWidth) + px(cs.paddingTop),
            width: r.width - px(cs.borderLeftWidth) - px(cs.borderRightWidth) - px(cs.paddingLeft) - px(cs.paddingRight),
            height: r.height - px(cs.borderTopWidth) - px(cs.borderBottomWidth) - px(cs.paddingTop) - px(cs.paddingBottom),
          }),
          listIndex: 0,
        };
        blocks.set(el, item);
        pushI(el, item);
      }
      return blocks.get(el);
    };
    const blockOf = (el) => {
      let b = el;
      while (b && b !== s && inlineish(getComputedStyle(b).display)) b = b.parentElement;
      return b || s;
    };
    const runStyle = (el) => {
      const cs = getComputedStyle(el);
      return {
        size: px(cs.fontSize), weight: parseInt(cs.fontWeight) || 400,
        italic: cs.fontStyle === 'italic', color: cs.color,
        alpha: opacityOf(el, s), family: cs.fontFamily,
        underline: cs.textDecorationLine.includes('underline'),
        strike: cs.textDecorationLine.includes('line-through'),
        spacing: cs.letterSpacing === 'normal' ? 0 : px(cs.letterSpacing),
        transform: cs.textTransform,
      };
    };

    const visit = (el) => {
      const cs = getComputedStyle(el);
      if (cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity) === 0) return;
      if (el.matches('aside.notes, script, style, template, noscript')) return;
      const tag = el.tagName.toLowerCase();
      // 纯旋转（可带平移）的元素：先把它的 transform 摘掉，在未旋转的版面里量整棵子树
      // （底色、文字、图片都量成正的框），每个条目记下这次刚体变换，导出时再把形状绕
      // transform-origin 转回去——带字的旋转标签因此是可编辑的文本框，不再是一张截图。
      // 斜切 / 缩放 / 3D 还原不了，仍按图片。
      const isRot = el !== s && rotated(cs);       // cs 是活的：摘掉 transform 之后再读就是 none
      let pushedXf = null;
      if (isRot && !RASTER_TAGS.has(tag)) {
        const xf = rigidOf(cs);
        if (xf) {
          pushedXf = {el, value: el.style.getPropertyValue('transform'), prio: el.style.getPropertyPriority('transform')};
          el.style.setProperty('transform', 'none', 'important');
          const r0 = rel(el.getBoundingClientRect());
          xf.Ox = r0.x + xf.ox;
          xf.Oy = r0.y + xf.oy;
          xfStack.push(xf);
        }
      }
      const r = el.getBoundingClientRect();
      const pushR = (it) => pushI(el, it);
      // 带 data-chart 的元素：导出成原生图表（数据在属性里）。仍然打一个截图标记，
      // 数据写坏了就退回按图片导出。
      if (el !== s && el.hasAttribute('data-chart') && !xfStack.length) {
        if (r.width > 0 && r.height > 0) {
          const id = String(++rasterSeq);
          el.setAttribute('data-nx-raster', id);
          // 稿子自己在图旁边写了图例（每个类目名都已经作为文字出现在同一个容器里）：
          // 原生图表就别再生成一份，否则导出后图例出现两遍。
          let extLegend = false;
          try {
            const spec = JSON.parse(el.getAttribute('data-chart'));
            const names = (spec.type === 'pie' || spec.type === 'doughnut')
              ? (spec.categories || []) : (spec.series || []).map(x => x.name);
            const host = el.parentElement && el.parentElement.parentElement || el.parentElement;
            if (host && names.length) {
              const outside = [...host.querySelectorAll('*')].filter(n => !el.contains(n) && !n.contains(el))
                .map(n => n.textContent || '').join(' ');
              extLegend = names.every(n => outside.includes(String(n)));
            }
          } catch (e) {}
          pushI(el, {type: 'chart', id, rect: rel(r), spec: el.getAttribute('data-chart'),
            fontSize: px(cs.fontSize), color: cs.color, extLegend});
        }
        return;
      }
      if (el !== s && (RASTER_TAGS.has(tag) || (isRot && !pushedXf) || el.hasAttribute('data-chart') ||
          (tag === 'img' && /\.svg(?:[?#]|$)|^data:image\/svg/i.test(el.currentSrc || el.src || '')))) {
        if (r.width > 0 && r.height > 0) {
          const id = String(++rasterSeq);
          el.setAttribute('data-nx-raster', id);
          const why = RASTER_TAGS.has(tag) ? tag : el.hasAttribute('data-chart') ? '旋转的图表'
            : (tag === 'img' && !isRot) ? 'svg 图片' : '斜切/缩放变形';
          pushI(el, {type: 'raster', id, rect: rel(r), why});
        }
        if (pushedXf) unXf(pushedXf);
        return;
      }
      if (el !== s) {
        const radius = cs.borderTopLeftRadius;
        const box = {
          type: 'box', rect: rel(r), shape: el.getAttribute('data-shape'),
          bg: cs.backgroundColor, image: cs.backgroundImage,
          bgSize: cs.backgroundSize, bgPos: cs.backgroundPosition,
          radius: radius.endsWith('%') ? px(radius) / 100 * Math.min(r.width, r.height) : px(radius),
          opacity: opacityOf(el, s),
          borders: ['Top', 'Right', 'Bottom', 'Left'].map(side => ({
            w: cs['border' + side + 'Style'] === 'none' ? 0 : px(cs['border' + side + 'Width']),
            color: cs['border' + side + 'Color'], style: cs['border' + side + 'Style'],
          })),
        };
        const hasBg = !/rgba\(0, 0, 0, 0\)|transparent/.test(box.bg) || (box.image && box.image !== 'none');
        const hasBorder = box.borders.some(b => b.w > 0);
        if ((hasBg || hasBorder) && r.width > 0 && r.height > 0) pushR(box);
        // 伪元素做的小色块（自定义列表圆点、装饰条）。只认绝对定位 + px 尺寸的那种
        for (const which of ['::before', '::after']) {
          const ps = getComputedStyle(el, which);
          if (!ps.content || ps.content === 'none' || ps.content === 'normal') continue;
          if (ps.position === 'absolute' && !/rgba\(0, 0, 0, 0\)/.test(ps.backgroundColor)) {
            const w = px(ps.width), h = px(ps.height);
            if (w > 0 && h > 0 && ps.left !== 'auto' && ps.top !== 'auto') {
              const x = r.left + px(cs.borderLeftWidth) + px(ps.left);
              const y = r.top + px(cs.borderTopWidth) + px(ps.top);
              const pr = px(ps.borderTopLeftRadius);
              pushI(el, {type: 'box', rect: rel({left: x, top: y, width: w, height: h}), bg: ps.backgroundColor,
                image: 'none', radius: ps.borderTopLeftRadius.endsWith('%') ? pr / 100 * Math.min(w, h) : pr,
                opacity: opacityOf(el, s), borders: []});
            }
          }
          if (which === '::before') {
            const m = /^"(.*)"$/.exec(ps.content);
            if (m && m[1].trim()) textItem(blockOf(el)).runs.push({text: m[1], style: runStyle(el)});
          }
        }
      }
      // 沿弧排字的艺术字（pptx 转来的稿子带 data-warp）：写回原生文本框 + 同一个 prstTxWarp，
      // 不把里面那段 SVG 截成图
      if (el !== s && el.hasAttribute('data-warp')) {
        const spans = [...el.querySelectorAll('svg.warp tspan')];
        if (spans.length) {
          pushR({type: 'warp', rect: rel(r), prst: el.getAttribute('data-warp'), runs: spans.map(t => {
            const ts = getComputedStyle(t);
            return {text: t.textContent, style: {size: px(ts.fontSize), weight: parseInt(ts.fontWeight) || 400,
              italic: ts.fontStyle === 'italic', color: t.getAttribute('fill') || ts.color, alpha: opacityOf(el, s),
              family: ts.fontFamily}};
          })});
          if (pushedXf) unXf(pushedXf);
          return;
        }
      }
      if (tag === 'img') {
        if (!el.complete || !el.naturalWidth) {
          pushI(el, {type: 'missing', src: el.getAttribute('src') || ''});
        } else {
          pushR({type: 'img', rect: rel(r), src: el.currentSrc || el.src, fit: cs.objectFit,
            nw: el.naturalWidth, nh: el.naturalHeight, radius: px(cs.borderTopLeftRadius),
            round: cs.borderTopLeftRadius.endsWith('%') && px(cs.borderTopLeftRadius) >= 50});
        }
        if (pushedXf) unXf(pushedXf);
        return;
      }
      // 文字块先占位：它的 run 在下面遍历子节点时才收集，但 z 序要跟着这个元素走
      if (!inlineish(cs.display)) {
        const t = textItem(el);
        if (cs.display === 'list-item' && cs.listStyleType !== 'none') {
          const ol = el.parentElement && el.parentElement.tagName === 'OL';
          const n = [...el.parentElement.children].filter(c => c.tagName === 'LI').indexOf(el) + 1;
          t.runs.push({text: ol ? `${n}. ` : '• ', style: runStyle(el)});
        }
      }
      for (const node of el.childNodes) {
        if (node.nodeType === Node.TEXT_NODE) {
          let txt = (node.textContent || '').replace(/\s+/g, ' ');
          if (!txt) continue;
          const rg = document.createRange();
          rg.selectNodeContents(node);
          const rects = [...rg.getClientRects()].filter(x => x.width > 0 && x.height > 0).map(rel);
          if (!rects.length) continue;
          const st = runStyle(el);
          if (st.transform === 'uppercase') txt = txt.toUpperCase();
          const t = textItem(blockOf(el));
          t.runs.push({text: txt, style: st});
          t.rects.push(...rects);
        } else if (node.nodeType === Node.ELEMENT_NODE) {
          if (node.tagName === 'BR') { textItem(blockOf(el)).runs.push({br: true}); continue; }
          visit(node);
        }
      }
      // 这一块的字要画在它自己子孙的底色之上：段内 <code>、<mark> 这类行内元素的
      // 灰底块是在遍历子节点时才加进来的，文本框留在进入时的位置就会被它们盖住。
      if (blocks.has(el)) {
        const t = blocks.get(el);
        const at = items.indexOf(t);
        if (at >= 0 && at !== items.length - 1) { items.splice(at, 1); items.push(t); }
      }
      if (pushedXf) unXf(pushedXf);
    };
    // 量完把 transform 还回去：后面按元素截图（SVG、斜切的元素）要的是用户看到的样子
    const unXf = (p) => {
      if (p.value) p.el.style.setProperty('transform', p.value, p.prio);
      else p.el.style.removeProperty('transform');
      xfStack.pop();
    };
    visit(s);

    const notes = s.querySelector('aside.notes');
    return {
      bg: scs.backgroundColor, image: scs.backgroundImage,
      bgSize: scs.backgroundSize, bgPos: scs.backgroundPosition,
      notes: notes ? (notes.innerText || notes.textContent || '').trim() : '',
      transition: s.getAttribute('data-transition'),
      anims: [...animIds.entries()].map(([el, id]) => ({id, effect: el.getAttribute('data-anim'),
        start: el.getAttribute('data-anim-start') || '', order: el.getAttribute('data-anim-order'),
        duration: el.getAttribute('data-anim-duration')})),
      items: items.filter(it => it.type !== 'text' || it.runs.some(r => r.text && r.text.trim())),
    };
  });
}
"""


async def export_pptx(
    src: pathlib.Path, root: pathlib.Path, template: pathlib.Path | None = None,
) -> tuple[bytes, dict]:
    """把一份演示稿转成 .pptx。返回 (字节, 报告)。``root`` 是工程目录：图片只从这里面取。

    ``template``：公司母版（.potx / .pptx），给了就在它上面生成（见 ``build_pptx``）。
    """
    try:
        import pptx  # noqa: F401
    except ImportError as exc:
        raise PptxExportUnavailable("PPTX 导出不可用：未安装 python-pptx（pip install python-pptx）") from exc

    from ._absent import _render_sem

    with slides_service.prepared_target(src) as target:
        async with _render_sem:
            spec = await asyncio.wait_for(_extract(target), timeout=_RENDER_TIMEOUT_S)
    tpl = await asyncio.to_thread(template.read_bytes) if template else None
    return await asyncio.to_thread(build_pptx, spec, root, tpl, template.name if template else "")


async def _extract(target: pathlib.Path) -> dict:
    try:
        from playwright.async_api import async_playwright
    except ImportError as exc:
        raise PptxExportUnavailable("PPTX 导出不可用：未安装 playwright") from exc
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(
                headless=True, args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"],
            )
            try:
                page = await browser.new_page(
                    viewport={"width": slides_service.SLIDE_W + 80, "height": slides_service.SLIDE_H + 80},
                    device_scale_factor=2,
                )
                try:
                    await page.goto(target.resolve().as_uri(), wait_until="networkidle", timeout=15_000)
                except Exception:
                    pass
                try:
                    await page.evaluate("document.fonts && document.fonts.ready")
                except Exception:
                    pass
                await page.add_style_tag(content="aside.notes{display:none !important}")
                await page.wait_for_timeout(200)
                slides = await page.evaluate(_EXTRACT_JS, {"maxSlides": _MAX_SLIDES})
                rasters: dict[str, bytes] = {}
                for sl in slides:
                    for it in sl["items"]:
                        if it["type"] not in ("raster", "chart"):
                            continue
                        el = await page.query_selector(f'[data-nx-raster="{it["id"]}"]')
                        if el is not None:
                            try:
                                rasters[it["id"]] = await el.screenshot(omit_background=True)
                            except Exception as exc:
                                logger.info("pptx 导出：截图失败 %s", exc)
                return {"slides": slides, "rasters": rasters}
            finally:
                await browser.close()
    except PptxExportUnavailable:
        raise
    except Exception as exc:
        msg = str(exc)
        if "Executable doesn't exist" in msg or "playwright install" in msg:
            raise PptxExportUnavailable("PPTX 导出不可用：Chromium 未安装（playwright install chromium）") from exc
        raise


# ── python-pptx 侧：搬 ────────────────────────────────────────────────────────

_RGBA_RE = re.compile(r"rgba?\(\s*([\d.]+)[,\s]+([\d.]+)[,\s]+([\d.]+)(?:\s*[,/]\s*([\d.]+%?))?\s*\)")


def _rgba(value: str | None) -> tuple[tuple[int, int, int], float] | None:
    m = _RGBA_RE.search(value or "")
    if not m:
        return None
    a = m.group(4)
    alpha = 1.0 if a is None else (float(a[:-1]) / 100 if a.endswith("%") else float(a))
    return (int(float(m.group(1))), int(float(m.group(2))), int(float(m.group(3)))), alpha


def _split_top(s: str) -> list[str]:
    """按顶层逗号切（括号里的逗号不算）。"""
    out, depth, cur = [], 0, []
    for ch in s:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == "," and depth == 0:
            out.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
    if cur:
        out.append("".join(cur).strip())
    return out


_DIRS = {
    "to top": 0, "to right": 90, "to bottom": 180, "to left": 270,
    "to top right": 45, "to right top": 45, "to bottom right": 135, "to right bottom": 135,
    "to bottom left": 225, "to left bottom": 225, "to top left": 315, "to left top": 315,
}


def parse_gradient(image: str) -> dict | None:
    """单层线性 / 径向渐变 → ``{kind, angle | center, stops:[(位置0-1, rgb, alpha)]}``。

    `linear-gradient(135deg, rgb(..) 0%, rgb(..) 100%)`、
    `radial-gradient(circle at 20% 20%, rgb(..), rgb(..))`。多层背景、重复渐变、
    conic 返回 None，由调用方退化成纯色（取 `first_color`）。
    """
    m = re.match(r"\s*(linear|radial)-gradient\((.*)\)\s*$", image or "", re.S)
    if not m or "gradient(" in m.group(2):
        return None
    kind = m.group(1)
    parts = _split_top(m.group(2))
    angle, center = 180.0, (50.0, 50.0)
    if parts and not _rgba(parts[0]):
        head = parts.pop(0).strip()
        if kind == "linear":
            if head.endswith("deg"):
                angle = float(head[:-3])
            elif head.endswith("turn"):
                angle = float(head[:-4]) * 360
            elif head in _DIRS:
                angle = _DIRS[head]
        else:
            cm = re.search(r"at\s+([\d.]+)%\s+([\d.]+)%", head)
            if cm:
                center = (float(cm.group(1)), float(cm.group(2)))
    stops = []
    for i, part in enumerate(parts):
        c = _rgba(part)
        if not c:
            return None
        pm = re.search(r"([\d.]+)%\s*$", part)
        pos = float(pm.group(1)) / 100 if pm else (i / max(1, len(parts) - 1))
        stops.append((min(1.0, max(0.0, pos)), c[0], c[1]))
    if len(stops) < 2:
        return None
    return {"kind": kind, "angle": angle, "center": center, "stops": stops}


def parse_linear_gradient(image: str):
    """兼容旧接口：只要线性的 (角度, stops)。"""
    g = parse_gradient(image)
    return (g["angle"], g["stops"]) if g and g["kind"] == "linear" else None


def first_color(image: str) -> tuple[tuple[int, int, int], float] | None:
    """转不了的渐变至少取它的第一个颜色当底色——留白的话，渐变上的白字就全看不见了。"""
    return _rgba(image)


def _hex(rgb: tuple[int, int, int]) -> str:
    return "%02X%02X%02X" % rgb


def _set_gradient(fill_parent_el, grad: dict, alpha_mul: float = 1.0) -> None:
    """在 spPr / bgPr 上写 `a:gradFill`。

    线性：DrawingML 的 `lin ang` 从 x 轴正向顺时针量；CSS 的 0deg 是「朝上」、顺时针，
    所以 CSS 90deg（朝右）= DML 0。
    径向：`path="circle"` + `fillToRect` 定圆心。DrawingML 的径向是从圆心向外画第一个
    stop 到最后一个，和 CSS 同向。
    """
    from lxml import etree
    from pptx.oxml.ns import qn

    for tag in ("a:noFill", "a:solidFill", "a:gradFill", "a:blipFill", "a:pattFill", "a:grpFill"):
        for old in fill_parent_el.findall(qn(tag)):
            fill_parent_el.remove(old)
    grad_node = etree.Element(qn("a:gradFill"), rotWithShape="1")
    gs_lst = etree.SubElement(grad_node, qn("a:gsLst"))
    for pos, rgb, alpha in grad["stops"]:
        gs = etree.SubElement(gs_lst, qn("a:gs"), pos=str(int(pos * 100000)))
        clr = etree.SubElement(gs, qn("a:srgbClr"), val=_hex(rgb))
        a = alpha * alpha_mul
        if a < 0.999:
            etree.SubElement(clr, qn("a:alpha"), val=str(int(max(0.0, a) * 100000)))
    if grad["kind"] == "radial":
        cx, cy = grad["center"]
        path = etree.SubElement(grad_node, qn("a:path"), path="circle")
        etree.SubElement(path, qn("a:fillToRect"), l=str(int(cx * 1000)), t=str(int(cy * 1000)),
                         r=str(int((100 - cx) * 1000)), b=str(int((100 - cy) * 1000)))
    else:
        etree.SubElement(grad_node, qn("a:lin"), ang=str(int(((grad["angle"] - 90) % 360) * 60000)), scaled="0")
    # spPr 里 fill 必须紧跟几何（xfrm/prstGeom）之后、ln 之前
    geom = fill_parent_el.find(qn("a:prstGeom"))
    if geom is None:
        geom = fill_parent_el.find(qn("a:custGeom"))
    if geom is not None:
        geom.addnext(grad_node)
    else:
        fill_parent_el.insert(0, grad_node)


def _set_alpha(solid_fill_el, alpha: float) -> None:
    from lxml import etree
    from pptx.oxml.ns import qn

    if alpha >= 0.999 or solid_fill_el is None:
        return
    clr = solid_fill_el.find(qn("a:srgbClr"))
    if clr is not None:
        etree.SubElement(clr, qn("a:alpha"), val=str(int(max(0.0, alpha) * 100000)))


def _local_file(src: str, root: pathlib.Path) -> bytes | None:
    if src.startswith("data:"):
        try:
            return base64.b64decode(src.split(",", 1)[1])
        except Exception:
            return None
    if src.startswith("file://"):
        path = pathlib.Path(urllib.parse.unquote(urllib.parse.urlparse(src).path)).resolve()
        # 只读这个工程里的文件：一个写着 file:///etc/passwd 或 ../../别人的工作区 的
        # <img> 不该被打进一份要发给客户的 pptx
        if not path.is_relative_to(root.resolve()):
            return None
        return path.read_bytes() if path.is_file() else None
    return None


def _image_stream(data: bytes) -> io.BytesIO | None:
    """python-pptx 认 png/jpg/gif/bmp/tiff；webp 之类先转成 png。"""
    try:
        from PIL import Image

        im = Image.open(io.BytesIO(data))
        if (im.format or "").upper() in ("PNG", "JPEG", "GIF", "BMP", "TIFF"):
            return io.BytesIO(data)
        buf = io.BytesIO()
        im.convert("RGBA").save(buf, format="PNG")
        buf.seek(0)
        return buf
    except Exception:
        return None


def build_pptx(spec: dict, root: pathlib.Path, template: bytes | None = None,
               template_name: str = "") -> tuple[bytes, dict]:
    from pptx import Presentation
    from pptx.dml.color import RGBColor
    from pptx.enum.shapes import MSO_SHAPE
    from pptx.enum.text import MSO_ANCHOR, MSO_AUTO_SIZE, PP_ALIGN
    from pptx.oxml.ns import qn
    from pptx.util import Emu, Pt

    report = {"slides": 0, "rasterized": [], "missing_images": [], "approximated": [], "charts": [],
              "template": None}
    W, H = slides_service.SLIDE_W, slides_service.SLIDE_H

    zones = []
    if template:
        prs, layout = _open_template(template)
        try:
            from .pptx_import_service import template_brand

            zones = slides_service.template_zones(template_brand(template))
        except Exception as exc:
            logger.info("导出：读模板固定元素失败 %s", exc)
        tw, th = int(prs.slide_width), int(prs.slide_height)
        # 母版的画布不一定是 10in×5.625in（新版 PowerPoint 的 16:9 是 13.333in×7.5in，
        # 老母版还有 4:3）：等比缩放，比例不同就居中留边。字号跟着缩，版面才不变形。
        k = min(tw / W, th / H)
        ox, oy = (tw - W * k) / 2, (th - H * k) / 2
        report["template"] = {
            "name": template_name, "layout": layout.name,
            "letterbox": abs(tw / th - W / H) > 0.02,
        }
    else:
        prs = Presentation()
        prs.slide_width = Emu(W * _EMU_PER_PX)
        prs.slide_height = Emu(H * _EMU_PER_PX)
        layout = prs.slide_layouts[6]   # 空白版式
        k, ox, oy = float(_EMU_PER_PX), 0.0, 0.0
    scale = k / _EMU_PER_PX

    E = lambda v: Emu(int(round(v * k)))  # noqa: E731
    SPt = lambda v: Pt(v * scale)         # noqa: E731  字号、线宽跟着画布一起缩
    rasters = spec.get("rasters", {})

    for n, sl in enumerate(spec.get("slides", []), start=1):
        slide = prs.slides.add_slide(layout)
        report["slides"] += 1
        if template:
            # 版式自带的占位符（「单击此处添加标题」）在放映时不显示，但编辑时满屏都是
            for ph in list(slide.placeholders):
                ph._element.getparent().remove(ph._element)

        # 背景
        image = sl.get("image") or "none"
        grad = parse_gradient(image)
        c = _rgba(sl.get("bg"))
        # 套母版时，白底内容页不设背景，让母版自己的底（底纹、角标、页脚条）透出来；
        # 封面这种满版色块的页照原样设——那是稿子的设计，不是默认值。
        default_bg = bool(template) and image == "none" and (not c or c[1] <= 0.05 or min(c[0]) >= 240)
        if default_bg:
            pass
        elif grad:
            slide.background.fill.gradient()
            _set_gradient(slide.background._cSld.bg.bgPr, grad)
        else:
            if image != "none" and "gradient(" in image:
                report["approximated"].append(f"第 {n} 页背景（{image[:40]}…）按它的第一个颜色导出成纯色")
                if not c or c[1] <= 0.05:
                    c = first_color(image)
            if c and c[1] > 0.05:
                slide.background.fill.solid()
                slide.background.fill.fore_color.rgb = RGBColor(*c[0])

        first_new = len(slide.shapes)
        anim_shapes: dict[int, list[int]] = {}
        for it in sl.get("items", []):
            kind = it["type"]
            before_ids = {sh.shape_id for sh in slide.shapes}
            if kind == "box":
                _add_box(slide, it, n, root, report, E, MSO_SHAPE, RGBColor, SPt, qn)
            elif kind == "img":
                _add_image(slide, it, n, root, report, E, MSO_SHAPE)
            elif kind == "chart":
                _add_chart(slide, it, n, rasters, report, E, SPt, font=None if template else _FONT)
            elif kind == "raster":
                data = rasters.get(it["id"])
                r = it["rect"]
                if data:
                    slide.shapes.add_picture(io.BytesIO(data), E(r["x"]), E(r["y"]), E(r["w"]), E(r["h"]))
                    report["rasterized"].append(f"第 {n} 页的 {it['why']}（{round(r['w'])}×{round(r['h'])}）按图片导出，不可编辑")
            elif kind == "missing":
                report["missing_images"].append(f"第 {n} 页：{it['src']}")
            elif kind == "text":
                _add_text(slide, it, E, SPt, RGBColor, MSO_ANCHOR, MSO_AUTO_SIZE, PP_ALIGN, qn,
                          theme_fonts=bool(template))
            elif kind == "warp":
                _add_warp(slide, it, E, SPt, RGBColor, qn, theme_fonts=bool(template))
            if it.get("xf"):
                _apply_rigid([sh for sh in slide.shapes if sh.shape_id not in before_ids], it["xf"], k)
            if it.get("anim") is not None:
                anim_shapes.setdefault(it["anim"], []).extend(
                    sh.shape_id for sh in slide.shapes if sh.shape_id not in before_ids)
        if sl.get("anims"):
            _add_animations(slide, n, sl["anims"], anim_shapes, report)
        if sl.get("transition"):
            from . import pptx_edit_service

            if sl["transition"] in pptx_edit_service._TRANS_XML:
                pptx_edit_service._set_transition(slide, {"effect": sl["transition"]})
                report.setdefault("transitions", 0)
                report["transitions"] += 1
            elif sl["transition"] != "none":
                report["approximated"].append(f"第 {n} 页 data-transition=\"{sl['transition']}\" 不认识，没导出切换")

        if ox or oy:
            for shp in list(slide.shapes)[first_new:]:
                shp.left = Emu(int(shp.left + ox))
                shp.top = Emu(int(shp.top + oy))

        if sl.get("notes"):
            slide.notes_slide.notes_text_frame.text = sl["notes"]
        for z in zones:
            if any(_hits(it, z) for it in sl.get("items", [])):
                report.setdefault("zone_hits", []).append(f"第 {n} 页压到了{z['label']}")

    buf = io.BytesIO()
    prs.save(buf)
    return buf.getvalue(), report


def _apply_rigid(shapes, chain: list[dict], k: float) -> None:
    """把在「未旋转」版面里量出来的形状绕 transform-origin 转回去（``chain`` 内层在前）。

    PowerPoint 的 rotation 是绕形状自己的中心转的，所以同一个旋转元素导出的几个形状
    （底色块 + 文本框 + 图标）要各自把中心按同一个刚体变换搬过去，再加上同一个角度——
    合起来就是整块一起转，而不是各转各的。
    """
    from pptx.util import Emu

    for sh in shapes:
        w, h = sh.width / k, sh.height / k
        x, y = sh.left / k + w / 2, sh.top / k + h / 2
        deg = 0.0
        for t in chain:
            dx, dy = x - t["Ox"], y - t["Oy"]
            x, y = t["Ox"] + t["a"] * dx + t["c"] * dy + t["e"], t["Oy"] + t["b"] * dx + t["d"] * dy + t["f"]
            deg += t["deg"]
        sh.left = Emu(int(round((x - w / 2) * k)))
        sh.top = Emu(int(round((y - h / 2) * k)))
        sh.rotation = (sh.rotation + deg) % 360


def _add_animations(slide, n: int, anims: list[dict], shapes: dict[int, list[int]], report: dict) -> None:
    """演示稿的 data-anim → 原生动画。一个带动画的元素导出成几个形状（底色块 + 文本框…）时，
    第一个按它自己的触发方式，其余「与上一项同时」——放映时它们是一起动的。"""
    from . import pptx_edit_service

    def key(a):
        try:
            return (float(a.get("order")), a["id"])
        except (TypeError, ValueError):
            return (float("inf"), a["id"])

    start_map = {"click": "on_click", "with": "with_previous", "after": "after_previous"}
    seq, skipped, total = [], 0, 0
    effects = [e for a in anims for e in slides_service.split_anim(a)]
    for a in sorted(effects, key=lambda e: (*key(e), e["index"])):
        total += 1
        ids = shapes.get(a["id"]) or []
        if a.get("effect") not in pptx_edit_service.ANIM_EFFECTS or not ids:
            skipped += 1
            continue
        try:
            dur = float(a.get("duration") or 0.5)
        except (TypeError, ValueError):
            dur = 0.5
        for k, sid in enumerate(ids):
            seq.append({"shape": sid, "effect": a["effect"], "duration": dur,
                        "start": start_map.get(a.get("start") or "click", "on_click") if k == 0 else "with_previous"})
    if seq:
        try:
            pptx_edit_service._set_animation(slide, {"sequence": seq})
            report.setdefault("animated", []).append(f"第 {n} 页 {total - skipped} 个")
        except ValueError as exc:
            report["approximated"].append(f"第 {n} 页的动画没导出：{exc}")
            return
    if skipped:
        report["approximated"].append(f"第 {n} 页有 {skipped} 个 data-anim 没导出（效果名不认识，或元素没有可见内容）")


def _hits(it: dict, z: dict) -> bool:
    """这个元素（960×540 画布坐标）有没有压到模板的固定区域。"""
    if it.get("type") == "text":
        rs = it.get("rects") or []
        boxes = [(r["x"], r["y"], r["x"] + r["w"], r["y"] + r["h"]) for r in rs]
    elif it.get("rect"):
        r = it["rect"]
        boxes = [(r["x"], r["y"], r["x"] + r["w"], r["y"] + r["h"])]
    else:
        return False
    zl, zt, zr, zb = z["x"], z["y"], z["x"] + z["w"], z["y"] + z["h"]
    return any(min(b[2], zr) - max(b[0], zl) > 3 and min(b[3], zb) - max(b[1], zt) > 1 for b in boxes)


class TemplateError(ValueError):
    """母版文件打不开 / 不是 PowerPoint。"""


def _open_template(raw: bytes):
    """打开母版并清空它自带的幻灯片，返回 (Presentation, 用来生成每页的版式)。

    版式选「空白」：名字里带 Blank / 空白 的优先，否则挑占位符最少的那个——稿子的
    内容是自己画的，版式只用来继承母版上的 logo、页脚条、底纹。
    """
    from . import pptx_import_service

    try:
        prs = pptx_import_service.open_presentation(raw)
    except Exception as exc:
        raise TemplateError(f"母版打不开（{type(exc).__name__}）：请确认是 .potx 或 .pptx 文件") from exc
    # 母版自己带的示例页删掉：只留母版和版式
    sld_ids = prs.slides._sldIdLst
    for sld_id in list(sld_ids):
        prs.part.drop_rel(sld_id.rId)
        sld_ids.remove(sld_id)
    layouts = list(prs.slide_layouts)
    if not layouts:
        raise TemplateError("母版里没有任何版式")
    return prs, choose_content_layout(prs)


# 版式名五花八门：英文 / 中文 / 德文 / 西语……真实模板实测（2026-09-30，从 GitHub 下的四份）：
# GBIF 按「名字带 blank」挑中了「Blank - green background」（整页绿底），ETH 的德文版式一个都
# 不带 blank，按「占位符最少」挑中了「Titelfolie D (Hintergrundbild)」（带背景图的封面）。
# 所以改成打分：空白类加分、标题页 / 封面 / 章节 / 图片类减分、自带背景减分。
_LAYOUT_SCORES = (
    (r"blank|空白|\bleer\b|en blanco|\bblanco\b|\bvide\b|vierge|vuoto|branco|白紙|freifläche|empty", 6),
    (r"title only|仅标题|只有标题|nur titel|solo el t[ií]tulo|titre seul|solo titolo|タイトルのみ", 3),
    (r"content|内容|inhalt|contenido|contenu|contenuto", 1),
    (r"title slide|titelfolie|封面|标题幻灯片|diapositiva de t[ií]tulo|divider|section|abschnitt|kapitel|章节|"
     r"quote|zitat|thank|danke|gracias|merci|谢谢|image|picture|photo|bild|foto|imagen|图片|team|contact|agenda", -4),
    (r"background|hintergrund|fondo|dark|dunkel|oscuro|\bgreen\b|\bblue\b|\bred\b|yellow|purple|grey|gray", -2),
)


def choose_content_layout(prs):
    """给「内容页」挑版式：导出套模板时每一页都用它，所以要最朴素的那个。"""
    def score(lay):
        name = (lay.name or "").lower()
        sc = sum(w for pat, w in _LAYOUT_SCORES if re.search(pat, name, re.I))
        if lay._element.cSld.bg is not None:
            sc -= 3
        return sc - 0.2 * len(lay.placeholders)
    layouts = list(prs.slide_layouts)
    return max(layouts, key=lambda l: (score(l), -layouts.index(l)))


def _plain(shape) -> None:
    """去掉 add_shape 默认挂上的 `p:style`。

    它引用主题的 effect 样式，而默认主题的那一档带阴影——每张卡片都多出一圈 CSS 里
    没有的投影。填充和线条这里都显式设置，用不着它；形状里也没有字，fontRef 同样用不着。
    """
    from pptx.oxml.ns import qn

    style = shape._element.find(qn("p:style"))
    if style is not None:
        shape._element.remove(style)


def _add_box(slide, it, n, root, report, E, MSO_SHAPE, RGBColor, Pt, qn) -> None:
    r = it["rect"]
    w, h = r["w"], r["h"]
    radius = it.get("radius") or 0
    shape_type = MSO_SHAPE.RECTANGLE
    if radius >= min(w, h) / 2 - 0.5 and abs(w - h) < 1:
        shape_type = MSO_SHAPE.OVAL
    elif radius > 0.5:
        shape_type = MSO_SHAPE.ROUNDED_RECTANGLE
    opacity = it.get("opacity", 1.0)

    image = it.get("image") or "none"
    url_m = re.search(r'url\("?([^")]+)"?\)', image)
    if url_m:
        data = _local_file(url_m.group(1), root)
        stream = _image_stream(data) if data else None
        if stream:
            slide.shapes.add_picture(stream, E(r["x"]), E(r["y"]), E(w), E(h))
        else:
            report["missing_images"].append(f"第 {n} 页背景图：{url_m.group(1)[-60:]}")

    grad = None if url_m else parse_gradient(image)
    bg = _rgba(it.get("bg"))
    if not grad and not url_m and "gradient(" in image and (not bg or bg[1] <= 0.05):
        bg = first_color(image)
        report["approximated"].append(f"第 {n} 页一个色块的渐变（{image[:30]}…）按第一个颜色导出成纯色")
    borders = it.get("borders") or []
    uniform = (
        len(borders) == 4 and borders[0]["w"] > 0
        and all(abs(b["w"] - borders[0]["w"]) < 0.01 and b["color"] == borders[0]["color"] for b in borders)
    )
    has_fill = bool(grad) or (bg and bg[1] * opacity > 0.02 and not url_m)
    if not has_fill and not uniform and not any(b["w"] > 0 for b in borders):
        return

    if has_fill or uniform:
        shp = slide.shapes.add_shape(shape_type, E(r["x"]), E(r["y"]), E(w), E(h))
        _plain(shp)
        if shape_type == MSO_SHAPE.ROUNDED_RECTANGLE:
            shp.adjustments[0] = max(0.0, min(0.5, radius / max(1.0, min(w, h))))
        spPr = shp._element.spPr
        prst = it.get("shape")
        if prst:
            # data-shape：稿子里用 clip-path 画的箭头 / 星形……导出成同一个预设形状，而不是矩形
            from .pptx_edit_service import SHAPE_TYPES

            geom = spPr.find(qn("a:prstGeom"))
            if prst in SHAPE_TYPES and geom is not None:
                geom.set("prst", prst)
                for av in list(geom):
                    geom.remove(av)
                geom.append(geom.makeelement(qn("a:avLst"), {}))
            else:
                report["approximated"].append(f"第 {n} 页 data-shape=\"{prst}\" 不认识，按矩形导出")
        if grad:
            _set_gradient(spPr, grad, opacity)
        elif has_fill:
            shp.fill.solid()
            shp.fill.fore_color.rgb = RGBColor(*bg[0])
            _set_alpha(spPr.find(qn("a:solidFill")), bg[1] * opacity)
        else:
            shp.fill.background()
        if uniform:
            b = borders[0]
            c = _rgba(b["color"])
            if c:
                shp.line.color.rgb = RGBColor(*c[0])
                shp.line.width = Pt(b["w"] * _PT_PER_PX)
                if b["style"] in ("dashed", "dotted"):
                    from pptx.enum.dml import MSO_LINE
                    shp.line.dash_style = MSO_LINE.DASH if b["style"] == "dashed" else MSO_LINE.ROUND_DOT
        else:
            shp.line.fill.background()
        if shp.has_text_frame:
            shp.text_frame.text = ""

    if not uniform:
        # 单边边框（左侧强调条、底部分隔线）画成细长矩形
        sides = [
            (r["x"], r["y"], w, borders[0]["w"]) if len(borders) > 0 else None,
            (r["x"] + w - borders[1]["w"], r["y"], borders[1]["w"], h) if len(borders) > 1 else None,
            (r["x"], r["y"] + h - borders[2]["w"], w, borders[2]["w"]) if len(borders) > 2 else None,
            (r["x"], r["y"], borders[3]["w"], h) if len(borders) > 3 else None,
        ]
        for b, geo in zip(borders, sides):
            if not geo or b["w"] <= 0:
                continue
            c = _rgba(b["color"])
            if not c or c[1] * opacity < 0.02:
                continue
            line = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, E(geo[0]), E(geo[1]), E(max(geo[2], 0.5)), E(max(geo[3], 0.5)))
            _plain(line)
            line.fill.solid()
            line.fill.fore_color.rgb = RGBColor(*c[0])
            _set_alpha(line._element.spPr.find(qn("a:solidFill")), c[1] * opacity)
            line.line.fill.background()


def _add_image(slide, it, n, root, report, E, MSO_SHAPE) -> None:
    data = _local_file(it["src"], root)
    stream = _image_stream(data) if data else None
    if not stream:
        report["missing_images"].append(f"第 {n} 页：{it['src'][-60:]}（不是工作区里的本地图片，没法打进 pptx）")
        return
    r = it["rect"]
    x, y, w, h = r["x"], r["y"], r["w"], r["h"]
    nw, nh = it.get("nw") or w, it.get("nh") or h
    fit = it.get("fit") or "fill"
    crop = None
    if fit == "cover" and nw and nh:
        scale = max(w / nw, h / nh)
        vw, vh = w / scale, h / scale
        crop = ((nw - vw) / 2 / nw, (nh - vh) / 2 / nh)
    elif fit in ("contain", "scale-down") and nw and nh:
        scale = min(w / nw, h / nh, 1.0 if fit == "scale-down" else 1e9)
        dw, dh = nw * scale, nh * scale
        x, y, w, h = x + (w - dw) / 2, y + (h - dh) / 2, dw, dh
    pic = slide.shapes.add_picture(stream, E(x), E(y), E(w), E(h))
    if crop:
        pic.crop_left = pic.crop_right = crop[0]
        pic.crop_top = pic.crop_bottom = crop[1]
    if it.get("round"):
        pic.auto_shape_type = MSO_SHAPE.OVAL
    elif (it.get("radius") or 0) > 0.5:
        pic.auto_shape_type = MSO_SHAPE.ROUNDED_RECTANGLE


# ── 图表：data-chart → 原生图表 ─────────────────────────────────────────────
#
# 稿子里的图表是模型手画的 SVG，浏览器里好看，搬进 pptx 只能是一张图——收件人
# 想把 Q3 的数改一下就得重画。所以约定：画图的那个元素上写
# `data-chart='{"type":"column","categories":[…],"series":[{"name":…,"values":[…]}]}'`，
# 导出时按数据生成 PowerPoint 原生图表（右键「编辑数据」就是一张 Excel 表）。
# 浏览器里显示的仍是 SVG，data-chart 只给导出和检查用。

CHART_TYPES = ("column", "bar", "stacked_column", "stacked_bar", "percent_column", "percent_bar",
               "line", "area", "pie", "doughnut", "radar", "scatter", "bubble")
_PALETTE = ("#4F46E5", "#0EA5E9", "#F59E0B", "#10B981", "#EF4444", "#8B5CF6", "#64748B", "#EC4899")


def parse_chart_spec(raw: str) -> dict:
    """校验并归一 data-chart。写得不对抛 ValueError（消息给人看，也给模型看）。"""
    import json

    try:
        d = json.loads(raw or "")
    except ValueError as exc:
        raise ValueError(f"不是合法 JSON（{exc.msg}，第 {exc.pos} 个字符附近）") from exc
    if not isinstance(d, dict):
        raise ValueError("应该是一个对象 {type, categories, series}")
    kind = str(d.get("type", "")).strip().lower()
    if kind not in CHART_TYPES:
        raise ValueError(f"type「{kind or '空'}」不支持，可选：{' / '.join(CHART_TYPES)}")
    series = d.get("series")
    if not isinstance(series, list) or not series:
        raise ValueError("series 应该是非空数组：[{\"name\": \"…\", \"values\": [数字…]}]")

    def num(v, i):
        try:
            return float(v)
        except (TypeError, ValueError):
            raise ValueError(f"第 {i} 个系列里有不是数字的值：{v!r}（单位写到 unit 里，别写进数字）") from None

    norm = []
    if kind in ("scatter", "bubble"):
        # 散点 / 气泡图没有类目：每个系列是一组 [x, y]（气泡多一个大小：[x, y, 大小]）点
        zh, dim = ("散点图", 2) if kind == "scatter" else ("气泡图", 3)
        shape = "[x, y]" if dim == 2 else "[x, y, 大小]"
        for i, se in enumerate(series, start=1):
            pts = se.get("points") if isinstance(se, dict) else None
            if not isinstance(pts, list) or not pts:
                raise ValueError(f"{zh}第 {i} 个系列缺 points 数组：[{shape}, …]")
            xs, ys, sizes = [], [], []
            for pt in pts:
                if not isinstance(pt, (list, tuple)) or len(pt) != dim:
                    raise ValueError(f"{zh}第 {i} 个系列的点应该写成 {shape}，看到 {pt!r}")
                xs.append(num(pt[0], i))
                ys.append(num(pt[1], i))
                if dim == 3:
                    sz = num(pt[2], i)
                    if sz < 0:
                        raise ValueError(f"气泡图第 {i} 个系列有负的大小 {pt[2]!r}：大小是面积，不能小于 0")
                    sizes.append(sz)
            item = {"name": str(se.get("name") or f"系列{i}"), "values": ys, "xs": xs, "color": se.get("color")}
            if dim == 3:
                item["sizes"] = sizes
            norm.append(item)
        cats: list[str] = []
    else:
        cats = d.get("categories")
        if not isinstance(cats, list) or not cats:
            raise ValueError("categories 应该是非空数组（横轴的类目，饼图是各扇区名，雷达图是各个维度）")
        cats = [str(c) for c in cats]
        for i, se in enumerate(series, start=1):
            if not isinstance(se, dict) or not isinstance(se.get("values"), list):
                raise ValueError(f"第 {i} 个系列缺 values 数组")
            vals = [None if v is None else num(v, i) for v in se["values"]]
            if len(vals) != len(cats):
                raise ValueError(f"第 {i} 个系列有 {len(vals)} 个值，但 categories 有 {len(cats)} 个")
            norm.append({"name": str(se.get("name") or f"系列{i}"), "values": vals, "color": se.get("color")})
    if kind == "radar" and len(cats) < 3:
        raise ValueError("雷达图至少要 3 个维度（categories）")
    if kind in ("pie", "doughnut") and len(norm) > 1:
        raise ValueError("饼图/环形图只能有一个系列")
    colors = d.get("colors") if isinstance(d.get("colors"), list) else []
    return {
        "type": kind, "categories": cats, "series": norm,
        "title": str(d.get("title") or ""), "unit": str(d.get("unit") or ""),
        "labels": bool(d.get("labels")), "colors": [str(c) for c in colors],
    }


def _hex_rgb(value: str | None):
    m = re.fullmatch(r"#?([0-9a-fA-F]{6}|[0-9a-fA-F]{3})", (value or "").strip())
    if not m:
        return None
    h = m.group(1)
    if len(h) == 3:
        h = "".join(ch * 2 for ch in h)
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def _add_chart(slide, it, n, rasters, report, E, Pt, font: str | None = _FONT) -> None:
    from pptx.chart.data import BubbleChartData, CategoryChartData, XyChartData
    from pptx.dml.color import RGBColor
    from pptx.enum.chart import XL_CHART_TYPE, XL_LEGEND_POSITION

    r = it["rect"]
    try:
        spec = parse_chart_spec(it.get("spec") or "")
    except ValueError as exc:
        data = rasters.get(it["id"])
        if data:
            slide.shapes.add_picture(io.BytesIO(data), E(r["x"]), E(r["y"]), E(r["w"]), E(r["h"]))
        report["rasterized"].append(f"第 {n} 页的图表 data-chart 写得不对（{exc}），按图片导出，不可编辑")
        return

    kind = spec["type"]
    ct = {
        "column": XL_CHART_TYPE.COLUMN_CLUSTERED, "bar": XL_CHART_TYPE.BAR_CLUSTERED,
        "stacked_column": XL_CHART_TYPE.COLUMN_STACKED, "stacked_bar": XL_CHART_TYPE.BAR_STACKED,
        "percent_column": XL_CHART_TYPE.COLUMN_STACKED_100, "percent_bar": XL_CHART_TYPE.BAR_STACKED_100,
        "line": XL_CHART_TYPE.LINE_MARKERS, "area": XL_CHART_TYPE.AREA,
        "pie": XL_CHART_TYPE.PIE, "doughnut": XL_CHART_TYPE.DOUGHNUT,
        "radar": XL_CHART_TYPE.RADAR_MARKERS, "scatter": XL_CHART_TYPE.XY_SCATTER,
        "bubble": XL_CHART_TYPE.BUBBLE,
    }[kind]
    unit_name = lambda se: (f"{se['name']}（{spec['unit']}）"  # noqa: E731
                            if spec["unit"] and spec["unit"] not in se["name"] else se["name"])
    if kind == "scatter":
        cd = XyChartData()
        for se in spec["series"]:
            xs = cd.add_series(unit_name(se))
            for x, y in zip(se["xs"], se["values"]):
                xs.add_data_point(x, y)
    elif kind == "bubble":
        cd = BubbleChartData()
        for se in spec["series"]:
            bs = cd.add_series(unit_name(se))
            for x, y, sz in zip(se["xs"], se["values"], se["sizes"]):
                bs.add_data_point(x, y, sz)
    else:
        cd = CategoryChartData()
        cd.categories = spec["categories"]
        for se in spec["series"]:
            cd.add_series(unit_name(se), se["values"])
    gf = slide.shapes.add_chart(ct, E(r["x"]), E(r["y"]), E(r["w"]), E(r["h"]), cd)
    chart = gf.chart
    fs = max(10.0, min(18.0, it.get("fontSize") or 14))
    chart.font.size = Pt(fs * _PT_PER_PX)
    if font:
        chart.font.name = font
    ink = _rgba(it.get("color"))
    if ink:
        chart.font.color.rgb = RGBColor(*ink[0])

    if spec["title"]:
        chart.has_title = True
        chart.chart_title.text_frame.text = spec["title"]
        chart.chart_title.text_frame.paragraphs[0].runs[0].font.size = Pt((fs + 2) * _PT_PER_PX)
    else:
        chart.has_title = False
    pie = kind in ("pie", "doughnut")
    chart.has_legend = (pie or len(spec["series"]) > 1) and not it.get("extLegend")
    if chart.has_legend:
        chart.legend.position = XL_LEGEND_POSITION.BOTTOM
        chart.legend.include_in_layout = False

    palette = [c for c in (_hex_rgb(x) for x in spec["colors"]) if c] or [_hex_rgb(x) for x in _PALETTE]
    plot = chart.plots[0]
    if pie:
        for i, point in enumerate(plot.series[0].points):
            point.format.fill.solid()
            point.format.fill.fore_color.rgb = RGBColor(*palette[i % len(palette)])
    else:
        for i, (series, se) in enumerate(zip(plot.series, spec["series"])):
            rgb = _hex_rgb(se.get("color")) or palette[i % len(palette)]
            if kind == "scatter":
                series.format.line.fill.background()     # 只要点，不连线
                series.marker.format.fill.solid()
                series.marker.format.fill.fore_color.rgb = RGBColor(*rgb)
                series.marker.format.line.fill.background()
                series.marker.size = 8
            elif kind == "bubble":
                series.format.fill.solid()
                series.format.fill.fore_color.rgb = RGBColor(*rgb)
                from pptx.oxml.ns import qn

                _set_alpha(series._element.spPr.find(qn("a:solidFill")), 0.75)   # 半透明：重叠的气泡看得见
            elif kind in ("line", "radar"):
                series.format.line.color.rgb = RGBColor(*rgb)
                series.format.line.width = Pt(2.25)
                if kind == "line":
                    series.smooth = False
                series.marker.format.fill.solid()
                series.marker.format.fill.fore_color.rgb = RGBColor(*rgb)
            else:
                series.format.fill.solid()
                series.format.fill.fore_color.rgb = RGBColor(*rgb)
        if kind in ("column", "bar", "stacked_column", "stacked_bar", "percent_column", "percent_bar"):
            plot.gap_width = 80
            if kind.startswith(("stacked", "percent")):
                plot.overlap = 100
        va = chart.value_axis
        va.has_major_gridlines = True
        va.major_gridlines.format.line.color.rgb = RGBColor(0xE5, 0xE7, 0xEB)
        va.format.line.fill.background()
        # unit 不做成纵轴标题：稿子几乎总有一句「每周客单价（元）」这样的图注，再加一个
        # 竖排的「元」是重复；unit 留在数据里（编辑数据时的表头看得到）
        chart.category_axis.format.line.color.rgb = RGBColor(0xD1, 0xD5, 0xDB)
        chart.category_axis.has_major_gridlines = False
    if spec["labels"]:
        plot.has_data_labels = True
        dl = plot.data_labels
        dl.font.size = Pt(max(9.0, fs - 2) * _PT_PER_PX)
        if pie:
            dl.show_percentage = True
            dl.show_value = False
        else:
            dl.show_value = True
    size = (f"{sum(len(se['xs']) for se in spec['series'])} 个点" if kind in ("scatter", "bubble")
            else f"{len(spec['categories'])} 个类目")
    report["charts"].append(f"第 {n} 页：{_CHART_NAMES[kind]}（{size} × {len(spec['series'])} 个系列）")


_CHART_NAMES = {
    "column": "柱状图", "bar": "条形图", "stacked_column": "堆积柱状图", "stacked_bar": "堆积条形图",
    "percent_column": "百分比堆积柱状图", "percent_bar": "百分比堆积条形图",
    "line": "折线图", "area": "面积图", "pie": "饼图", "doughnut": "环形图", "radar": "雷达图", "scatter": "散点图", "bubble": "气泡图",
}


def _font_for(family: str) -> str:
    low = (family or "").lower()
    first = low.split(",")[0]
    if "mono" in first or "consolas" in first or "courier" in first or "menlo" in first:
        return _MONO_FONT
    return _FONT


_HEADING_PX = 28     # 这么大以上的字算标题，用主题的标题字体


def _add_text(slide, it, E, Pt, RGBColor, MSO_ANCHOR, MSO_AUTO_SIZE, PP_ALIGN, qn, theme_fonts: bool = False) -> None:
    from lxml import etree

    rects = it.get("rects") or []
    if not rects:
        return
    left = min(r["x"] for r in rects)
    top = min(r["y"] for r in rects)
    right = max(r["x"] + r["w"] for r in rects)
    bottom = max(r["y"] + r["h"] for r in rects)
    single_line = max(r["y"] for r in rects) - top < 2
    content = it.get("content") or {}
    fs = it.get("fontSize") or 16
    try:
        line_h = float(str(it.get("lineHeight", "")).replace("px", ""))
    except ValueError:
        line_h = fs * 1.2

    # 横向。居中 / 右对齐：用块的内容框，对齐才有基准（数字圆圈、状态卡里的字都是
    # 靠这个居中的）。左对齐：左边取字真正开始的地方——标题前面常有一个图标方块，
    # 取内容框左边的话字会整段压到图标底下；右边仍取内容框右边，换行位置取决于它。
    align = it.get("align") or "start"
    has_box = content.get("w", 0) > 0
    x, w = left, right - left
    if has_box and align in ("center", "right", "end", "justify") and content["x"] <= left + 1 \
            and content["x"] + content["w"] >= right - 1:
        x, w = content["x"], content["w"]
    elif has_box and content["x"] + content["w"] >= right - 1:
        w = content["x"] + content["w"] - left
    # 纵向：Range 的矩形是字的内容区，比行框矮半个行距；按半行距把框顶往上推回行框
    first_h = min(r["h"] for r in rects)
    half_leading = max(0.0, (line_h - first_h) / 2)
    y = top - half_leading
    h = (bottom - top) + 2 * half_leading

    slack = max(4.0, w * _WRAP_SLACK)
    if single_line:
        slack = max(slack, 24.0)
    if align == "center":
        x -= slack / 2
    elif align in ("right", "end"):
        x -= slack
    w += slack

    tb = slide.shapes.add_textbox(E(x), E(y), E(w), E(max(h, 1)))
    tf = tb.text_frame
    tf.margin_left = tf.margin_right = tf.margin_top = tf.margin_bottom = 0
    tf.word_wrap = not single_line
    tf.auto_size = MSO_AUTO_SIZE.NONE
    tf.vertical_anchor = MSO_ANCHOR.TOP
    p = tf.paragraphs[0]
    p.alignment = {
        "center": PP_ALIGN.CENTER, "right": PP_ALIGN.RIGHT, "end": PP_ALIGN.RIGHT,
        "justify": PP_ALIGN.JUSTIFY,
    }.get(align, PP_ALIGN.LEFT)
    p.line_spacing = Pt(line_h * _PT_PER_PX)

    runs = it.get("runs") or []
    # 块首块尾的折叠空白去掉（HTML 缩进留下的），段内空格保留
    while runs and runs[0].get("text") is not None and not runs[0]["text"].strip():
        runs = runs[1:]
    if runs and runs[0].get("text"):
        runs[0] = {**runs[0], "text": runs[0]["text"].lstrip()}
    if runs and runs[-1].get("text"):
        runs[-1] = {**runs[-1], "text": runs[-1]["text"].rstrip()}

    for run in runs:
        if run.get("br"):
            p.add_line_break()
            continue
        text = run.get("text") or ""
        if not text:
            continue
        st = run.get("style") or {}
        rr = p.add_run()
        rr.text = text
        f = rr.font
        f.size = Pt(max(1.0, st.get("size", fs)) * _PT_PER_PX)
        f.bold = st.get("weight", 400) >= 600
        f.italic = bool(st.get("italic"))
        if st.get("underline"):
            f.underline = True
        c = _rgba(st.get("color"))
        if c:
            f.color.rgb = RGBColor(*c[0])
            rPr = rr._r.get_or_add_rPr()
            _set_alpha(rPr.find(qn("a:solidFill")), c[1] * st.get("alpha", 1.0))
        name = _font_for(st.get("family", ""))
        if theme_fonts and name == _FONT:
            # 套了公司模板：字体跟模板的主题字体走（大字用标题字体，其余用正文字体），
            # 不写死雅黑——否则品牌字体白设了，模型还会跟用户说「字体换成了微软雅黑」
            major = (st.get("size") or fs) >= _HEADING_PX
            name = "+mj-lt" if major else "+mn-lt"
            ea_name = "+mj-ea" if major else "+mn-ea"
        else:
            ea_name = name
        f.name = name
        rPr = rr._r.get_or_add_rPr()
        latin = rPr.find(qn("a:latin"))
        ea = etree.Element(qn("a:ea"), typeface=ea_name)
        if latin is not None:
            latin.addnext(ea)
        else:
            rPr.append(ea)
        if st.get("strike"):
            rPr.set("strike", "sngStrike")
        if st.get("spacing"):
            rPr.set("spc", str(int(Pt(st["spacing"] * _PT_PER_PX).pt * 100)))


def _add_warp(slide, it, E, Pt, RGBColor, qn, theme_fonts: bool = False) -> None:
    """艺术字（拱形 / 圆形）：文本框 + bodyPr/prstTxWarp，PowerPoint 自己沿弧排，字照样能改。"""
    from lxml import etree
    from pptx.enum.text import MSO_ANCHOR, MSO_AUTO_SIZE, PP_ALIGN

    r = it["rect"]
    tb = slide.shapes.add_textbox(E(r["x"]), E(r["y"]), E(max(r["w"], 1)), E(max(r["h"], 1)))
    tf = tb.text_frame
    tf.margin_left = tf.margin_right = tf.margin_top = tf.margin_bottom = 0
    tf.word_wrap = False
    tf.auto_size = MSO_AUTO_SIZE.NONE
    tf.vertical_anchor = MSO_ANCHOR.MIDDLE
    body = tf._txBody.find(qn("a:bodyPr"))
    warp = etree.SubElement(body, qn("a:prstTxWarp"), prst=it.get("prst") or "textArchUp")
    etree.SubElement(warp, qn("a:avLst"))
    body.remove(warp)
    body.insert(0, warp)                      # schema 顺序：prstTxWarp 在自动调整之前
    p = tf.paragraphs[0]
    p.alignment = PP_ALIGN.CENTER
    for run in it.get("runs") or []:
        text = run.get("text") or ""
        if not text:
            continue
        st = run.get("style") or {}
        rr = p.add_run()
        rr.text = text
        f = rr.font
        f.size = Pt(max(1.0, st.get("size", 24)) * _PT_PER_PX)
        f.bold = st.get("weight", 400) >= 600
        f.italic = bool(st.get("italic"))
        c = _rgba(st.get("color")) or (_hex_rgb(st.get("color")), 1.0)
        if c and c[0]:
            f.color.rgb = RGBColor(*c[0])
        name = _font_for(st.get("family", ""))
        f.name = "+mj-lt" if theme_fonts and name == _FONT else name


def format_report(path: str, out_path: str | None, report: dict) -> str:
    lines = [
        f"已导出 PPTX：{report['slides']} 页"
        + (f" → '{out_path}'" if out_path else "")
        + "。文字、色块、卡片、图片都是原生对象，可以直接在 PowerPoint / Keynote / WPS 里改；演讲备注进了备注栏。"
    ]
    tpl = report.get("template")
    if tpl:
        lines.append(
            f"套用了母版「{tpl['name']}」（版式「{tpl['layout']}」）：白底内容页透出母版的背景与 logo，"
            "满版色块页保持稿子自己的底色。"
            + ("母版不是 16:9，版面等比缩放后居中，上下或左右会留边。" if tpl.get("letterbox") else "")
            + "字体跟随模板的主题字体（标题 / 正文）。"
        )
        hits = report.get("zone_hits") or []
        if hits:
            lines.append("⚠️ 逐页量过，这些页的内容压到了模板母版上的固定元素（导出后会重叠）："
                         + "；".join(hits[:8]) + "。用 check_slides 带 template 看具体是哪块，挪开后重新导出。")
        else:
            lines.append("逐页量过，没有内容压到模板母版上的 logo / 页脚等固定元素。")
    if report.get("charts"):
        lines.append("以下图表转成了原生图表（在 PowerPoint 里右键「编辑数据」即可改数）：")
        lines += [f"  - {x}" for x in report["charts"][:10]]
    if report.get("transitions"):
        lines.append(f"{report['transitions']} 页的切换效果转成了 PowerPoint 原生切换。")
    if report.get("animated"):
        lines.append("放映动画转成了 PowerPoint 原生动画（" + "、".join(report["animated"][:10]) + "），在「动画窗格」里可以改。")
    if report["rasterized"]:
        lines.append("以下内容按图片导出（在 PowerPoint 里不能改字）：")
        lines += [f"  - {x}" for x in report["rasterized"][:10]]
    if report["approximated"]:
        lines.append("以下效果做了近似：")
        lines += [f"  - {x}" for x in report["approximated"][:10]]
    if report["missing_images"]:
        lines.append("以下图片没能打进去：")
        lines += [f"  - {x}" for x in report["missing_images"][:10]]
    if not tpl:
        lines.append(
            "字体统一换成了微软雅黑（收件人电脑上一定有）；中文和浏览器里逐字等宽，英文字母宽度略有差异，"
            "个别长行在 PowerPoint 里可能多折一行。"
        )
    return "\n".join(lines)
