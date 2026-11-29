"""浏览器通道和截图 + 键鼠通道。两者都跑在 headless Chromium 里：

- 浏览器通道：模型读无障碍树（role + 名字）、按 role + 名字操作，对应产品里的 CDP / @playwright/mcp。
- 截图通道：把一个模拟的桌面软件画在 1366×768 的页面上，模型只能看截图、按坐标点、打字，
  对应产品里的「截图 + 键鼠」。marks=True 时截图上叠控件编号并附一份控件清单，对应「UIA 控件树 + 编号」。
"""

from __future__ import annotations

import io
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import Page, sync_playwright

from .agent import ToolResult, Toolbox
from .tools_files import _fn

SNAPSHOT_CAP = 8000
SCREEN = {"width": 1366, "height": 768}  # 第一台实机就是这个分辨率


class StaticSite:
    """把 fixtures 目录当成内网网站起在 127.0.0.1 上。"""

    def __init__(self, root: Path) -> None:
        handler = partial(_QuietHandler, directory=str(root))
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.httpd.shutdown()


class _QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *a) -> None:  # noqa: D401
        pass


class Browser:
    def __init__(self) -> None:
        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.launch()
        self.page: Page = self._browser.new_page(viewport=SCREEN, locale="zh-CN")

    def close(self) -> None:
        self._browser.close()
        self._pw.stop()


def _win_key(key: str) -> str:
    """模型按 Windows 习惯写 Control+A；在 Mac 上跑评测时 Chromium 的全选 / 复制是 Meta，统一成 ControlOrMeta。"""
    return key.replace("Control+", "ControlOrMeta+").replace("Ctrl+", "ControlOrMeta+")


def _jpeg(png: bytes) -> bytes:
    from PIL import Image

    im = Image.open(io.BytesIO(png)).convert("RGB")
    out = io.BytesIO()
    im.save(out, "JPEG", quality=80)
    return out.getvalue()


# ---------------------------------------------------------------- 浏览器通道

def browser_tools(br: Browser, home: str) -> Toolbox:
    page = br.page
    tb = Toolbox()

    def snap(prefix: str = "") -> ToolResult:
        page.wait_for_load_state()
        tree = page.locator("body").aria_snapshot()
        if len(tree) > SNAPSHOT_CAP:
            tree = tree[:SNAPSHOT_CAP] + "\n…[页面太长，已截断]"
        return ToolResult(f"{prefix}当前页面：{page.title()}  {page.url}\n{tree}")

    def target(a: dict):
        loc = page.get_by_role(a["role"], name=a["name"], exact=bool(a.get("exact", False)))
        n = loc.count()
        if n == 0:
            raise LookupError(f"页面上没有 role={a['role']} 名为「{a['name']}」的元素，先看 browser_snapshot")
        return loc.nth(int(a.get("nth") or 0)), n

    role_props = {"role": {"type": "string", "description": "无障碍角色，照 browser_snapshot 里写的：button / link / textbox / combobox / checkbox / row …"},
                  "name": {"type": "string", "description": "元素名字，照 browser_snapshot 里引号中的文字"},
                  "exact": {"type": "boolean", "description": "名字是否全字匹配，默认部分匹配"},
                  "nth": {"type": "integer", "description": "同名元素有多个时取第几个（0 起）"}}

    def navigate(a: dict) -> ToolResult:
        url = a["url"]
        if url.startswith("/"):
            url = home + url
        page.goto(url)
        return snap()

    tb.add(_fn("browser_navigate", f"在浏览器里打开网址。单位 OA 的首页是 {home}/oa/index.html。返回页面的无障碍树。",
               {"url": {"type": "string"}}, ["url"]), navigate)
    tb.add(_fn("browser_snapshot", "看当前页面：返回无障碍树（每个元素的角色和名字）。", {}, []), lambda a: snap())

    def click(a: dict) -> ToolResult:
        el, n = target(a)
        el.click(timeout=5000)
        page.wait_for_timeout(300)
        return snap(f"已点击（同名 {n} 个，点的第 {int(a.get('nth') or 0)} 个）。\n" if n > 1 else "已点击。\n")

    tb.add(_fn("browser_click", "点击页面元素，按角色 + 名字定位。返回点击后的页面。", role_props, ["role", "name"]), click)

    def fill(a: dict) -> ToolResult:
        el, _ = target(a)
        el.fill(str(a["text"]), timeout=5000)
        return ToolResult(f"已在「{a['name']}」里填入「{a['text']}」")

    tb.add(_fn("browser_fill", "在输入框里填文字（先清空）。", {**role_props, "text": {"type": "string"}},
               ["role", "name", "text"]), fill)

    def select(a: dict) -> ToolResult:
        el, _ = target(a)
        el.select_option(label=str(a["option"]), timeout=5000)
        return ToolResult(f"已在「{a['name']}」里选择「{a['option']}」")

    tb.add(_fn("browser_select", "在下拉框里选一项，option 写选项的文字。", {**role_props, "option": {"type": "string"}},
               ["role", "name", "option"]), select)

    def press(a: dict) -> ToolResult:
        page.keyboard.press(_win_key(a["key"]))
        page.wait_for_timeout(300)
        return snap(f"已按 {a['key']}。\n")

    tb.add(_fn("browser_press", "按键，如 Enter、Tab。", {"key": {"type": "string"}}, ["key"]), press)
    return tb


# ---------------------------------------------------------------- 截图 + 键鼠通道

_MARKS_JS = """
() => {
  document.querySelectorAll('.__nx_mark').forEach(e => e.remove());
  const sel = 'button, input, select, textarea, a[href], [role=combobox], [role=option], [role=button], [role=menuitem], [role=tab], td.cell';
  const out = [];
  let i = 0;
  for (const el of document.querySelectorAll(sel)) {
    const r = el.getBoundingClientRect();
    if (r.width < 4 || r.height < 4 || getComputedStyle(el).visibility === 'hidden') continue;
    const top = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
    if (!top || !(el === top || el.contains(top) || top.contains(el))) continue;  // 被弹窗盖住的不编号
    i += 1;
    const m = document.createElement('div');
    m.className = '__nx_mark';
    m.textContent = i;
    m.style.cssText = `position:fixed;left:${r.left}px;top:${Math.max(r.top - 9, 0)}px;z-index:99999;font:bold 10px/12px Arial;` +
      'background:#e11;color:#fff;padding:0 2px;border-radius:2px;pointer-events:none';
    document.body.appendChild(m);
    const label = (el.getAttribute('aria-label') || el.value && el.tagName === 'BUTTON' && el.value ||
                   el.innerText || el.placeholder || el.title || '').trim().replace(/\\s+/g, ' ').slice(0, 40);
    const role = el.getAttribute('role');
    if (role === 'combobox') {
      out.push({n: i, x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2),
                text: `#${i} 下拉框「${el.getAttribute('aria-label') || ''}」 当前「${el.querySelector('.cv')?.textContent || ''}」`});
      continue;
    }
    if (role === 'option') {
      out.push({n: i, x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2), text: `#${i} 选项「${el.textContent.trim()}」`});
      continue;
    }
    const kind = el.tagName === 'INPUT' ? ('输入框' + (el.type === 'checkbox' ? '(勾选框' + (el.checked ? ' 已勾' : '') + ')' : ''))
      : el.tagName === 'SELECT' ? '下拉框' : el.tagName === 'TEXTAREA' ? '多行输入' : el.tagName === 'TR' ? '行' :
        el.tagName === 'TD' ? '格' : '按钮';
    const val = (el.tagName === 'INPUT' && el.type !== 'checkbox') || el.tagName === 'TEXTAREA' ? ` 当前值「${el.value}」`
      : el.tagName === 'SELECT' ? ` 当前「${el.options[el.selectedIndex]?.text || ''}」` : '';
    out.push({n: i, x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2), text: `#${i} ${kind}「${label}」${val}`});
  }
  return out;
}
"""


def screen_tools(br: Browser, marks: bool) -> Toolbox:
    page = br.page
    tb = Toolbox()
    state: dict = {"marks": []}

    def shot(prefix: str) -> ToolResult:
        page.wait_for_timeout(250)
        listing = ""
        if marks:
            state["marks"] = page.evaluate(_MARKS_JS)
            listing = "\n控件清单（编号与截图上的红色数字对应）：\n" + "\n".join(m["text"] for m in state["marks"])
        img = _jpeg(page.screenshot())
        if marks:
            page.evaluate("() => document.querySelectorAll('.__nx_mark').forEach(e => e.remove())")
        return ToolResult(f"{prefix}屏幕 {SCREEN['width']}×{SCREEN['height']}，截图见随后的图片。{listing}", images=[img])

    tb.add(_fn("screen_screenshot", "截一张当前屏幕。", {}, []), lambda a: shot(""))

    if marks:
        def click_mark(a: dict) -> ToolResult:
            n = int(a["n"])
            m = next((m for m in state["marks"] if m["n"] == n), None)
            if not m:
                return ToolResult(f"错误：没有编号 #{n}，先 screen_screenshot 拿最新编号")
            page.mouse.click(m["x"], m["y"])
            return shot(f"已点击 #{n}。")

        tb.add(_fn("screen_click_mark", "点击截图上编号为 n 的控件。编号每次截图都会重排，用最近一次截图的编号。",
                   {"n": {"type": "integer"}}, ["n"]), click_mark)

    def click(a: dict) -> ToolResult:
        x, y = int(a["x"]), int(a["y"])
        if not (0 <= x < SCREEN["width"] and 0 <= y < SCREEN["height"]):
            return ToolResult(f"错误：坐标 ({x},{y}) 超出屏幕 {SCREEN['width']}×{SCREEN['height']}")
        if a.get("double"):
            page.mouse.dblclick(x, y)
        else:
            page.mouse.click(x, y)
        return shot(f"已在 ({x},{y}) {'双击' if a.get('double') else '点击'}。")

    tb.add(_fn("screen_click", "在屏幕坐标 (x, y) 点击鼠标左键。坐标是截图里的像素位置，左上角是 (0,0)。",
               {"x": {"type": "integer"}, "y": {"type": "integer"}, "double": {"type": "boolean"}}, ["x", "y"]), click)

    def type_text(a: dict) -> ToolResult:
        if a.get("replace"):
            # 先全选再删：模型自己按 Ctrl+A 之后常再点一下输入框，把选中状态点掉，新内容就接在旧内容后面
            page.keyboard.press(_win_key("Control+A"))
            page.keyboard.press("Backspace")
        page.keyboard.insert_text(str(a["text"]))
        return shot(f"已{'清空后' if a.get('replace') else ''}输入「{a['text']}」。")

    tb.add(_fn("screen_type", "在当前有焦点的输入框里输入文字（支持中文）。先点一下输入框让它获得焦点。"
                              "输入框里已经有内容、要换成新内容时传 replace=true，会先清空再输入。",
               {"text": {"type": "string"}, "replace": {"type": "boolean", "description": "先清空输入框里原有的内容"}},
               ["text"]), type_text)

    def key(a: dict) -> ToolResult:
        page.keyboard.press(_win_key(a["key"]))
        return shot(f"已按 {a['key']}。")

    tb.add(_fn("screen_key", "按键或组合键，如 Enter、Tab、Backspace、Control+A。",
               {"key": {"type": "string"}}, ["key"]), key)
    return tb
