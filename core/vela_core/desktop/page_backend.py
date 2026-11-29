"""开发 / 评测用的后端：无头 Chromium 里的一个页面假装是一个桌面窗口。

Mac 上没有 UIA，桌面工具的那一层（编号、确认卡、界面没变的提示、坐标换算）要在这里走通；
控件从 DOM 里按「看得见、没被挡住」挑出来，形状和 UIA 后端给的一样。比真实的 UIA 干净，评测结论要打折看。
"""

from __future__ import annotations

import io

from .backend import Control, Rect, Window

_CONTROLS_JS = r"""
() => {
  document.querySelectorAll('[data-nx]').forEach(e => e.removeAttribute('data-nx'));  // 上一次的编号不清掉，按编号会点到旧元素
  const sel = 'button, input, select, textarea, a[href], [role=combobox], [role=option], [role=button], [role=menuitem], [role=tab], [role=checkbox], td.cell, label, h1, h2, h3, th, td, .tip, .msg, [role=status], [role=alert]';
  const out = [];
  const seen = new Set();
  for (const el of document.querySelectorAll(sel)) {
    const r = el.getBoundingClientRect();
    if (r.width < 4 || r.height < 4 || getComputedStyle(el).visibility === 'hidden') continue;
    const top = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
    if (!top || !(el === top || el.contains(top) || top.contains(el))) continue;  // 被弹窗盖住的不算
    const tag = el.tagName, role = el.getAttribute('role');
    let kind = null, interactive = true, checked = null, value = '';
    if (tag === 'BUTTON' || role === 'button') kind = '按钮';
    else if (tag === 'INPUT' && (el.type === 'checkbox' || el.type === 'radio')) { kind = el.type === 'checkbox' ? '勾选框' : '单选框'; checked = el.checked; }
    else if (tag === 'INPUT' || tag === 'TEXTAREA') { kind = '输入框'; value = el.value; }
    else if (tag === 'SELECT' || role === 'combobox') { kind = '下拉框'; value = tag === 'SELECT' ? (el.selectedOptions[0]?.text || '') : (el.querySelector('.cv')?.textContent || ''); }
    else if (role === 'option') kind = '选项';
    else if (role === 'menuitem') kind = '菜单项';
    else if (role === 'tab') kind = '页签';
    else if (role === 'checkbox') { kind = '勾选框'; checked = el.getAttribute('aria-checked') === 'true'; }
    else if (tag === 'A') kind = '链接';
    else if (tag === 'TD' && el.classList.contains('cell')) kind = '单元格';
    else { kind = '文字'; interactive = false; }
    if (!interactive && [...seen].some(s => s.contains(el) || el.contains(s))) continue;
    let name = (el.getAttribute('aria-label') || '').trim();
    if (!name && el.id) { const lb = document.querySelector(`label[for="${el.id}"]`); if (lb) name = lb.innerText; }
    if (!name && kind === '输入框') { const lb = el.closest('label'); name = lb ? lb.innerText : (el.placeholder || el.name || ''); }
    if (!name) name = (interactive && tag !== 'SELECT' ? el.innerText : '') || el.title || '';
    if (!interactive) name = el.innerText;
    name = (name || '').trim().replace(/\s+/g, ' ').slice(0, 80);
    if (!interactive && !name) continue;
    if (!interactive) seen.add(el);
    const id = '__nx' + out.length;
    el.setAttribute('data-nx', id);
    out.push({kind, name, value: String(value || ''), checked, interactive, enabled: !el.disabled,
              focused: document.activeElement === el, x: Math.round(r.left), y: Math.round(r.top),
              w: Math.round(r.width), h: Math.round(r.height), ref: id});
  }
  return out;
}
"""


class PageBackend:
    def __init__(self, url: str, title: str = "报销系统", size: tuple[int, int] = (1366, 768)):
        from ..pwnode import use_shell_node
        use_shell_node()
        from playwright.sync_api import sync_playwright

        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.launch()
        self.page = self._browser.new_page(viewport={"width": size[0], "height": size[1]}, locale="zh-CN")
        self.page.goto(url)
        self.win = Window(handle=1, title=title, process="finance.exe", pid=1)

    def windows(self) -> list[Window]:
        return [self.win]

    def activate(self, win: Window) -> None:
        pass

    def alive(self, win: Window) -> bool:
        return True

    def foreground(self) -> Window | None:
        return self.win

    def window_rect(self, win: Window) -> Rect:
        v = self.page.viewport_size
        return Rect(0, 0, v["width"], v["height"])

    def controls(self, win: Window, limit: int) -> list[Control]:
        self.page.wait_for_timeout(150)
        raw = self.page.evaluate(_CONTROLS_JS)[:limit]
        return [Control(kind=r["kind"], name=r["name"], rect=Rect(r["x"], r["y"], r["w"], r["h"]), value=r["value"],
                        enabled=r["enabled"], checked=r["checked"], focused=r["focused"], interactive=r["interactive"],
                        ref=r["ref"]) for r in raw]

    def control_rect(self, c: Control) -> Rect:
        b = self.page.locator(f'[data-nx="{c.ref}"]').first.bounding_box()
        return Rect(round(b["x"]), round(b["y"]), round(b["width"]), round(b["height"])) if b else Rect(0, 0, 0, 0)

    def focus(self, c: Control) -> bool:
        try:
            self.page.locator(f'[data-nx="{c.ref}"]').first.focus(timeout=2000)
            return True
        except Exception:  # noqa: BLE001
            return False

    def screenshot(self, rect: Rect):
        from PIL import Image

        return Image.open(io.BytesIO(self.page.screenshot()))

    def click(self, x: int, y: int, *, button: str = "left", double: bool = False) -> None:
        if double:
            self.page.mouse.dblclick(x, y, button=button)
        else:
            self.page.mouse.click(x, y, button=button)

    def type_text(self, text: str) -> None:
        self.page.keyboard.insert_text(text)

    def key(self, combo: str) -> None:
        names = {"ctrl": "ControlOrMeta", "control": "ControlOrMeta", "shift": "Shift", "alt": "Alt", "enter": "Enter",
                 "esc": "Escape", "escape": "Escape", "tab": "Tab", "backspace": "Backspace", "delete": "Delete",
                 "space": " ", "up": "ArrowUp", "down": "ArrowDown", "left": "ArrowLeft", "right": "ArrowRight",
                 "pageup": "PageUp", "pagedown": "PageDown", "home": "Home", "end": "End"}
        parts = [p.strip() for p in combo.replace(" ", "").split("+") if p.strip()]
        keys = [names.get(p.lower(), p.upper() if len(p) == 1 else p) for p in parts]
        self.page.keyboard.press("+".join(keys))

    def scroll(self, x: int, y: int, clicks: int) -> None:
        self.page.mouse.move(x, y)
        self.page.mouse.wheel(0, -clicks * 100)

    def close(self) -> None:
        self._browser.close()
        self._pw.stop()
