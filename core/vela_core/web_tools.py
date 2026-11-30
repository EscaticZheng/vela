"""浏览器工具：读无障碍树、按「角色 + 名字」操作（第零步评测里 6/6 通过的那套做法）。

对外动作的判定按按钮名字：提交 / 发送 / 审批 / 删除 / 保存……这类先弹确认卡，而且「这次对话里不再问」也关不掉。
按名字判会漏（比如在表单里直接按回车提交），所以提示词里同样要求模型别擅自做对外动作；这里是兜底，不是唯一的一道。
"""

from __future__ import annotations

import re
from urllib.parse import urlparse

from . import aria
from .browser import SNAPSHOT_CAP, BrowserService
from .tools import Tool, ToolContext, ToolResult, _fn

# 只收「动作」义项明确的词：审批 / 审核 / 确认 这类也常做名词（「审批查询」「我的审批」是导航），收进来就会在每次翻页时弹卡。
_OUTWARD_RE = re.compile(r"提交|发送|送审|报送|上报|删除|作废|注销|撤回|撤销|发布|付款|支付|转账|签收|签批|保存|批准|驳回|退回|同意|归档|"
                         r"submit|send|delete|remove|approve|reject|publish|pay|save", re.I)
# 名字里带这些的多半是导航 / 查看入口，不是动作本身
_NAV_RE = re.compile(r"查询|查看|搜索|检索|列表|记录|详情|历史|统计|管理|中心|设置|说明|帮助|首页|我的")


# 点了这类名字的元素多半会开始下载，多等几秒接住下载事件
_DOWNLOADISH_RE = re.compile(r"下载|download|\.(?:dmg|pkg|zip|7z|rar|exe|msi|tar|gz|xz|apk|pdf|docx?|xlsx?|pptx?|csv)\b", re.I)


def is_outward(name: str) -> bool:
    n = re.sub(r"\s+", "", name or "")
    return bool(n) and len(n) <= 12 and bool(_OUTWARD_RE.search(n)) and not _NAV_RE.search(n)


_ROLE = {"ref": {"type": "string", "description": "元素的 ref，照页面结构里的 [ref=e12] 写 e12。有 ref 优先用 ref——"
                                                  "没有角色的可点元素（列表里的一行、卡片、段落）只能用它点"},
         "role": {"type": "string", "description": "无障碍角色，照页面结构里写的：button / link / textbox / combobox / checkbox / row …（给了 ref 可不填）"},
         "name": {"type": "string", "description": "元素名字，照页面结构里引号中的文字；按 ref 点时也写上它显示的文字，给用户看"},
         "exact": {"type": "boolean", "description": "名字是否全字匹配，默认部分匹配"},
         "nth": {"type": "integer", "description": "同名元素有多个时取第几个（0 起）"}}


def _svc(ctx: ToolContext) -> BrowserService:
    if ctx.browser is None:
        raise RuntimeError("这次不能用浏览器")
    return ctx.browser  # type: ignore[return-value]


# 人机验证页（Cloudflare「Just a moment」、百度安全验证……）。10-31 本机会话：fandom 弹出 Cloudflare 验证，
# 模型看一眼就换了网站，用户眼看着页面被换掉、来不及也没被请去点验证，回复里也没提这个来源没看成
_CHALLENGE_URL = re.compile(r"__cf_chl|/cdn-cgi/challenge|wappass\.baidu\.com|wappoc_appmsgcaptcha|secitptpage|/captcha|[?&]captcha", re.I)
# 标题只认「整个标题就是在说验证」的形状：CSDN 是「请进行安全验证(Security Verification)」，
# 「如何关闭滑块验证 - 知乎」「安全验证码绕过」这种讲验证的文章不算
_CHALLENGE_TITLE = re.compile(r"^(?:Just a moment|请稍候|Attention Required)|"
                              r"^(?:请(?:进行|完成))?(?:百度)?(?:安全|人机)验证\s*(?:[(（]Security Verification[)）])?\s*$|"
                              r"^Security Verification$", re.I)
_CHALLENGE_TEXT = re.compile(r"正在进行安全验证|Verifying you are human|Checking (?:if the site connection is secure|your browser)|"
                             r"访问的网站已开启安全防御|security defense enabled|"
                             r"当前环境异常，完成验证后即可继续访问|"
                             r"(?:确认|验证)(?:您|你)是真人|请完成(?:下方|以下)?(?:安全)?验证|百度安全验证|拖动滑块|"
                             r"Please verify you are a human|unusual traffic", re.I)


def _challenge(title: str, url: str, tree: str) -> str:
    """是人机验证页就返回认出来的依据，不是返回空串。只看标题、网址和页面开头：正文里讲验证码的文章不算。"""
    for rx, src in ((_CHALLENGE_TITLE, title.strip()), (_CHALLENGE_URL, url), (_CHALLENGE_TEXT, tree[:1500])):
        m = rx.search(src or "")
        if m:
            return m.group(0)
    return ""


# Bing 的结果链接是 /ck/a?…&u=a1<base64 网址>，一条五六百字；整页结构里七成是它们，12K 的上限只装得下前几条结果
_BING_CK = re.compile(r"https://www\.bing\.com/ck/a\?[^\s\"]*?[?&]u=a1([A-Za-z0-9_-]+)[^\s\"]*")


def _unwrap_bing(m: re.Match) -> str:
    import base64
    try:
        raw = m.group(1)
        real = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)).decode("utf-8")
    except Exception:  # noqa: BLE001
        return m.group(0)
    if real.startswith("/"):  # 视频 / 图片 / 地图这些栏目跳回 Bing 自己
        return "https://www.bing.com" + real
    return real if real.startswith(("http://", "https://")) else m.group(0)


def _read_tree(page, svc: BrowserService | None = None) -> str:
    # ai 模式：能操作的元素（包括用 div + onclick 做的）都带 ref，见 aria.py
    try:
        tree = page.locator("body").aria_snapshot(timeout=10_000, mode="ai")
    except Exception as e:  # noqa: BLE001
        return f"（读不到页面结构：{type(e).__name__}）"
    tree, names = aria.compact(tree)
    if svc is not None:
        svc.ref_names = names
    return _BING_CK.sub(_unwrap_bing, tree)


# 交不交给用户不让模型挑：10-31 第二次会话里提示留了「可有可无就换来源」，模型每次都挑了换，用户一次也没被问到。
# 用户在卡片上点「不验证了」才换；同一次对话里他拒绝过的网站不再问
_CHALLENGE_NOTE = ("[这是网站的人机验证页（认出依据：「{why}」），不是网页内容。被程序控制的浏览器自己过不去，也不要去点验证框。"
                   "下一步调 browser_login（reason 填 verify，site 写网站名）把浏览器交给用户点一下验证，过了会记住。"
                   "不要不问用户就换网站；只有用户这次对话里已经对这个网站说过不验证，才直接换别的来源。"
                   "最后没看成这个网站的话，在回复里写明是哪个网站、因为验证没看成。]\n")

_BILI_VIDEO_URL = re.compile(r"^https?://(?:www\.|m\.)?bilibili\.com/(?:video/(?:BV[0-9A-Za-z]+|av\d+)|list/)", re.I)
_BILI_VIDEO_NOTE = "[这是 B 站视频页，页面结构里不含视频核心内容；直接调用 web_read 读当前网址，可提取完整简介、分P、章节看点、AI 总结、字幕文本与热门评论。]\n"


def _snapshot(svc: BrowserService, prefix: str = "") -> str:
    page = svc.page()
    try:
        page.wait_for_load_state("domcontentloaded", timeout=10_000)
    except Exception:  # noqa: BLE001 — 页面还在转圈也先把能看到的给模型
        pass
    tree = _read_tree(page, svc)
    why = _challenge(page.title(), page.url, tree)
    if why:  # 很多验证（Cloudflare 的五秒盾）在正常浏览器里自己就过了：先等一会儿再下结论
        for _ in range(10):
            page.wait_for_timeout(1000)
            try:
                tree = _read_tree(page, svc)
                why = _challenge(page.title(), page.url, tree)
            except Exception:  # noqa: BLE001 — 验证过了会跳转，跳的那一下读不到
                continue
            if not why:
                break
    if why:
        prefix += _CHALLENGE_NOTE.format(why=why)
    elif _BILI_VIDEO_URL.search(page.url or ""):
        prefix += _BILI_VIDEO_NOTE
    if len(tree) > SNAPSHOT_CAP:
        tree = tree[:SNAPSHOT_CAP] + "\n…[页面太长，后面截断了；需要后面的内容就先滚动或点进具体页面]"
    svc.last_title = page.title()
    notes = svc.take_dialogs() + svc.save_downloads()
    head = "".join(f"[{n}]\n" for n in notes)
    return f"{prefix}{head}当前页面：{svc.last_title}  {page.url}\n{tree}"


_REF_ARG = re.compile(r"^\[?(?:ref=)?(e\d+)\]?$")


def _target(page, a: dict):
    ref = str(a.get("ref") or "").strip()
    if ref:
        m = _REF_ARG.match(ref)
        if not m:
            raise LookupError(f"ref 写成页面结构里 [ref=e12] 的 e12 这种形式，「{ref}」不对。")
        loc = page.locator(f"aria-ref={m.group(1)}")
        try:
            n = loc.count()
        except Exception:  # noqa: BLE001 — 页面换过之后旧 ref 解析会直接报错
            n = 0
        if n == 0:
            raise LookupError(f"ref {m.group(1)} 在当前页面上找不到了（页面变过，ref 跟着变）。先 browser_snapshot 拿新的 ref。")
        return loc.first, 1
    if not a.get("role") or not a.get("name"):
        raise LookupError("要给 ref，或者同时给 role 和 name。")
    loc = page.get_by_role(a["role"], name=a["name"], exact=bool(a.get("exact", False)))
    n = loc.count()
    if n == 0:
        raise LookupError(f"页面上没有 role={a['role']} 名为「{a['name']}」的元素。页面结构里没角色的可点元素用 ref 点；"
                          "先用 browser_snapshot 看清楚再操作，不要换个名字乱试。")
    return loc.nth(int(a.get("nth") or 0)), n


def _label(a: dict, svc: BrowserService | None = None) -> str:
    """给用户看 / 判断是不是对外动作用的名字。按 ref 点时以快照里的真名为准，模型写的 name 只是补充。"""
    real = ""
    ref = _REF_ARG.match(str(a.get("ref") or "").strip())
    if ref and svc is not None:
        real = (getattr(svc, "ref_names", None) or {}).get(ref.group(1), "")
    return real or str(a.get("name") or "") or (f"ref {ref.group(1)}" if ref else "")


def _wrap(fn):
    def run(a: dict, ctx: ToolContext) -> ToolResult:
        svc = _svc(ctx)
        try:
            out = svc.call(fn, svc, a, ctx, timeout=600)  # 下载大文件要等它下完
            for p in svc.take_saved():
                ctx.created(p)  # 下载下来的文件这次对话里能接着读、能处理
            return out if isinstance(out, ToolResult) else ToolResult(out)
        except LookupError as e:
            return ToolResult(f"错误：{e}")
        except Exception as e:  # noqa: BLE001
            name = type(e).__name__
            msg = str(e).split("\n")[0][:300]
            if name == "TimeoutError":
                return ToolResult(f"错误：等了很久页面没反应（{msg}）。先 browser_snapshot 看看页面现在是什么样。")
            return ToolResult(f"错误：{name}: {msg}")
    return run


def _host(url: str) -> str:
    u = urlparse(url if "://" in url else "http://" + url)
    return u.hostname or url


def goto(svc: BrowserService, url: str):
    """打开网址，返回那一页。网址直接指向文件时浏览器开始下载、goto 本身报错：等下载事件接住，不当成出错。"""
    url = url.strip()
    if "://" not in url:
        url = "http://" + url
    if urlparse(url).scheme not in ("http", "https"):
        raise LookupError("只能打开 http / https 网址。本机文件请让用户拖进对话里。")
    page = svc.page()
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=30_000)
    except Exception as e:  # noqa: BLE001
        # 外部浏览器报「Download is starting」；嵌入窗格里看不到下载事件，导航被下载打断报 ERR_ABORTED
        if "Download is starting" not in str(e) and not (svc.embedded and "ERR_ABORTED" in str(e)):
            raise
        if not svc.wait_for_download(page, 3000) and "Download is starting" not in str(e):
            raise
    return page


def web_tools() -> list[Tool]:
    tools: list[Tool] = []

    def navigate(svc: BrowserService, a: dict, ctx: ToolContext) -> str:
        goto(svc, str(a["url"]))
        return _snapshot(svc)

    tools.append(Tool(_fn("browser_navigate", "在浏览器里打开网址（任何网站、内网系统）。浏览器窗口用户看得见，"
                                              "遇到登录页就调 browser_login 交给用户登录，登录状态会记住。返回页面的无障碍树。"
                                              "网址直接指向文件时会把它下载到「下载」文件夹。",
                          {"url": {"type": "string"}}, ["url"]),
                      _wrap(navigate), "read", lambda a: f"打开了 {_host(str(a.get('url', '')))}"))

    class _LoginHandoff:
        @staticmethod
        def start(a: dict, ctx: ToolContext) -> None:
            svc = _svc(ctx)
            svc.call(lambda: svc.handoff_start(str(a.get("url") or "").strip()))

        @staticmethod
        def is_open(ctx: ToolContext) -> bool:
            return _svc(ctx).handoff_open()

        @staticmethod
        def end(ctx: ToolContext) -> None:
            svc = _svc(ctx)
            svc.call(svc.handoff_end, timeout=30)

    def login_card(a: dict, ctx: ToolContext) -> dict:
        site = str(a.get("site") or "").strip() or _host(str(a.get("url") or "")) or "这个网站"
        if getattr(getattr(ctx, "browser", None), "embedded", False):  # 应用里的浏览器窗格：用户直接在里面操作
            verify = a.get("reason") == "verify"
            return {"title": f"「{site}」要验证是真人，请你点一下" if verify else f"请你在右边的浏览器里登录「{site}」",
                    "body": ("请直接在右边的浏览器里把验证点掉（打勾、拖滑块之类），看到正常网页以后点「好了」。" if verify else
                             "请直接在右边的浏览器里登录，跟平时一样；登好以后点「登录好了」，我再接着做。") +
                            "这段时间我不会动那个页面。",
                    "always": True, "allow_label": "好了" if verify else "登录好了",
                    "deny_label": "不验证了" if verify else "不登了", "deny_pill": "没验证" if verify else "没登录",
                    "deny_text": ("用户没有做验证，这个网站看不了。换别的来源，并在回复里说明这个网站没看成。" if verify
                                  else "没有登录。要换个做法就直接说。")}
        if a.get("reason") == "verify":
            return {"title": f"「{site}」要验证是真人，请你点一下",
                    "body": "被程序控制的浏览器过不了这个验证。我先松开了浏览器，用同一份资料把它像平常一样重新打开了。"
                            "你在那个窗口里把验证点掉（打勾、拖滑块之类），看到正常网页以后点「好了」，或者直接关掉那个窗口，我再接着查。",
                    "always": True, "allow_label": "好了", "deny_label": "不验证了", "deny_pill": "没验证",
                    "deny_text": "用户没有做验证，这个网站看不了。换别的来源，并在回复里说明这个网站没看成。"}
        return {"title": f"请你在浏览器里登录「{site}」",
                "body": "我先松开了浏览器，用同一份登录资料把它像平常一样重新打开了，网站看不出程序在控制。"
                        "你在那个窗口里登录，跟平时一样；登好以后点「登录好了」，或者直接关掉那个窗口，我再接着做。",
                "always": True, "allow_label": "登录好了", "deny_label": "不登了", "deny_pill": "没登录",
                "deny_text": "没有登录。要换个做法就直接说。"}

    def login(svc: BrowserService, a: dict, ctx: ToolContext) -> str:
        done = "用户做完验证了" if a.get("reason") == "verify" else "用户登录好了"
        return _snapshot(svc, f"{done}，浏览器已经接回来。\n")

    tools.append(Tool(_fn("browser_login", "遇到要登录的页面（账号密码、扫码、短信验证码），或者网站要验证你是真人（「正在进行安全验证」"
                                           "「Just a moment」、打勾、拖滑块）时调用：把浏览器交给用户自己登录 / 过验证，做完了再接回来。"
                                           "不要让用户在你控制着的浏览器里输密码，也不要自己填账号密码、自己去点验证——"
                                           "被程序控制的浏览器很多网站会当成机器人拦下（知乎报 10001 之类）。登录和验证状态会记住，下次不用再做。",
                          {"url": {"type": "string", "description": "登录页网址；不给就用当前页"},
                           "site": {"type": "string", "description": "网站叫什么，给用户看的，比如「知乎」「OA」"},
                           "reason": {"type": "string", "enum": ["login", "verify"],
                                      "description": "login = 要登录（默认）；verify = 人机验证页，用户点一下验证就行"}}, []),
                      _wrap(login), "web",
                      lambda a: f"交给你{'验证' if a.get('reason') == 'verify' else '登录'} "
                                f"{str(a.get('site') or '') or _host(str(a.get('url') or '')) or '网站'}",
                      lambda a, ctx: login_card(a, ctx), handoff=_LoginHandoff()))

    tools.append(Tool(_fn("browser_snapshot", "看当前页面：返回页面结构（每个元素的角色、名字；能操作的带 [ref=eN]，点 / 填时用它）。", {}, []),
                      _wrap(lambda svc, a, ctx: _snapshot(svc)), "read", lambda a: "看了网页"))

    def click(svc: BrowserService, a: dict, ctx: ToolContext) -> str:
        page = svc.page()
        el, n = _target(page, a)
        if ctx.confirmed:
            svc.approve_next_dialog()
        el.click(timeout=8000)
        page.wait_for_timeout(400)
        label = _label(a, svc)
        if _DOWNLOADISH_RE.search(label):
            svc.wait_for_download(page, 4000)
        which = f"（同名 {n} 个，点的第 {int(a.get('nth') or 0)} 个）" if n > 1 else ""
        return _snapshot(svc, f"已点击「{label}」{which}。\n")

    def click_confirm(a: dict, ctx: ToolContext) -> dict | None:
        # 快照里的真名和模型写的名字，哪个像对外动作都问（按 ref 点时模型可能把「提交」写成别的）
        real, given = _label(a, getattr(ctx, "browser", None)), str(a.get("name") or "")
        name = next((x for x in (real, given) if is_outward(x)), "")
        if not name:
            return None
        title = getattr(ctx.browser, "last_title", "")  # 不在这里碰浏览器：这段跑在事件循环里
        return {"title": f"要在网页上点「{name}」，可以吗？",
                "body": (f"页面：{title}。" if title else "") + "这一步会把内容交到系统里，点了可能撤不回来。", "always": True,
                "allow_label": "可以，点吧", "deny_pill": "没点", "deny_text": f"网页上没有点「{name}」。要换个做法就直接说。"}

    tools.append(Tool(_fn("browser_click", "点击页面元素：按 ref 定位（页面结构里的 [ref=e12]），或按角色 + 名字。返回点击后的页面。"
                                           "点下载链接 / 按钮会把文件存进「下载」文件夹，返回里写着存在哪。"
                                           "提交、发送、审批、删除、保存这类按钮会先问用户。", _ROLE, []),
                      _wrap(click), "web", lambda a: f"点了「{a.get('name') or a.get('ref', '')}」", click_confirm))

    def fill(svc: BrowserService, a: dict, ctx: ToolContext) -> str:
        el, _ = _target(svc.page(), a)
        el.fill(str(a["text"]), timeout=8000)
        return f"已在「{_label(a, svc)}」里填入「{a['text']}」"

    tools.append(Tool(_fn("browser_fill", "在输入框里填文字（会先清空原来的内容）。", {**_ROLE, "text": {"type": "string"}},
                          ["text"]),
                      _wrap(fill), "web", lambda a: f"填了「{a.get('name') or a.get('ref', '')}」"))

    def select(svc: BrowserService, a: dict, ctx: ToolContext) -> str:
        el, _ = _target(svc.page(), a)
        el.select_option(label=str(a["option"]), timeout=8000)
        return f"已在「{_label(a, svc)}」里选择「{a['option']}」"

    tools.append(Tool(_fn("browser_select", "在下拉框里选一项，option 写选项的文字。", {**_ROLE, "option": {"type": "string"}},
                          ["option"]),
                      _wrap(select), "web", lambda a: f"选了「{a.get('option', '')}」"))

    def press(svc: BrowserService, a: dict, ctx: ToolContext) -> str:
        page = svc.page()
        key = str(a["key"]).replace("Ctrl+", "ControlOrMeta+").replace("Control+", "ControlOrMeta+")
        page.keyboard.press(key)
        page.wait_for_timeout(400)
        return _snapshot(svc, f"已按 {a['key']}。\n")

    tools.append(Tool(_fn("browser_press", "按键，如 Enter、Tab、Escape。", {"key": {"type": "string"}}, ["key"]),
                      _wrap(press), "web", lambda a: f"按了 {a.get('key', '')}"))

    def back(svc: BrowserService, a: dict, ctx: ToolContext) -> str:
        svc.page().go_back(wait_until="domcontentloaded", timeout=15_000)
        return _snapshot(svc, "已后退。\n")

    tools.append(Tool(_fn("browser_back", "浏览器后退一页。", {}, []), _wrap(back), "read", lambda a: "后退了一页"))

    def screenshot(a: dict, ctx: ToolContext) -> ToolResult:
        svc = _svc(ctx)
        try:
            png = svc.call(lambda: svc.page().screenshot(type="jpeg", quality=75))
        except Exception as e:  # noqa: BLE001
            return ToolResult(f"错误：截图失败：{type(e).__name__}")
        return ToolResult("当前页面的截图见随后的图片。", images=[png])

    tools.append(Tool(_fn("browser_screenshot", "给当前网页截图。只在无障碍树看不出来的时候用（图表、图片、版面），平时先用 browser_snapshot。",
                          {}, []), screenshot, "read", lambda a: "给网页截了图"))
    from .web_read import research_tools  # 查资料的两个：搜索只给结果列表，读网页只给正文
    return research_tools() + tools
