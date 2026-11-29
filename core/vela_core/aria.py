"""网页快照：Playwright 的 ai 模式无障碍树（每个能操作的元素带 [ref=eN]），压掉不带信息的部分。

为什么要 ref：只按「角色 + 名字」定位时，网页里用 div + onclick 做的东西（文件树的一行、可点的卡片、
就地编辑的段落）没有角色，快照里只是一行文字，模型看得见却点不到。实测在常见富文本 Web 应用里
打开一份 .md：把 button / link / treeitem / generic / img 挨个试了 30 多次，最后只能 ask_user 让用户自己点。
ai 模式会给这类元素也发一个 ref（Playwright 认 cursor:pointer），`aria-ref=eN` 直接定位。

压缩只删从来不是信息的东西：正文叶子节点的 ref、
`generic` 这个角色词、真控件上多余的 [cursor=pointer]。每一行页面文字、每个能点的元素、树的层级都保留。
⚠️ 不拍平 generic 容器：拍平会把仪表盘上「哪个数字属于哪张卡片」一起丢掉。
"""

from __future__ import annotations

import re

INTERACTIVE = frozenset({
    "button", "link", "textbox", "combobox", "checkbox", "radio", "option", "tab", "menuitem",
    "menuitemcheckbox", "menuitemradio", "searchbox", "slider", "spinbutton", "switch", "treeitem", "listbox",
})

_NODE_RE = re.compile(r'^(?P<indent>\s*)- (?P<role>[a-zA-Z][a-zA-Z0-9]*)(?P<name>\s+"(?:[^"\\]|\\.)*")?'
                      r'(?P<attrs>(?:\s+\[[^\]]*\])*)(?P<rest>.*)$')
_REF_RE = re.compile(r'\[ref=([^\]]*)\]')
_CURSOR = "[cursor=pointer]"


def _label(name: str, rest: str) -> str:
    if name:
        return name[1:-1]
    return rest[2:].strip().strip('"') if rest.startswith(": ") else ""


def compact(tree: str) -> tuple[str, dict[str, str]]:
    """返回（压缩后的树, {ref: 名字}）。名字给确认卡用：模型按 ref 点的时候，按钮真名是什么由这里说了算。"""
    lines = tree.splitlines()
    out: list[str] = []
    names: dict[str, str] = {}
    for i, line in enumerate(lines):
        m = _NODE_RE.match(line)
        if not m:
            out.append(line)
            continue
        indent, role = m.group("indent"), m.group("role")
        name = (m.group("name") or "").strip()
        attrs, rest = m.group("attrs") or "", m.group("rest") or ""
        interactive = role in INTERACTIVE
        clickable = _CURSOR in attrs
        if not (interactive or clickable or name):
            attrs = _REF_RE.sub("", attrs)  # 没名字的正文、容器、图标：留着字，去掉用不上的把手
        else:
            ref = _REF_RE.search(attrs)
            if ref:
                label = _label(name, rest)
                if not label:  # 没名字的可点容器（卡片、文件树的一行）：取它下面第一行文字当名字
                    for nxt in lines[i + 1:i + 8]:
                        n2 = _NODE_RE.match(nxt)
                        label = _label((n2.group("name") or "").strip(), n2.group("rest") or "") if n2 else ""
                        if label:
                            break
                names[ref.group(1)] = label
            if interactive:
                attrs = attrs.replace(_CURSOR, "")
        attrs = " ".join(attrs.split())
        shown = "" if role == "generic" else role
        head = " ".join(p for p in (shown, name, attrs) if p)
        if not head and rest.startswith(": "):
            out.append(f"{indent}- {rest[2:]}")
        elif not head and not rest.strip(":").strip():
            # 没名字、没 ref 的纯容器行：只剩「-:」。保留这一行（它撑着下面的层级），写成「- …」免得读着像解析错
            out.append(f"{indent}- …:" if rest.startswith(":") else f"{indent}- …")
        else:
            out.append(f"{indent}- {head}{rest}")
    return "\n".join(out), names
