"""人机验证页：认得出、先等它自己过、过不去交给用户；Bing 结果链接还原成真实网址。"""
from vela_core import web_tools
from vela_core.web_tools import _challenge, _snapshot


def test_recognizes_the_pages_from_the_10_31_session():
    # fandom 的 Cloudflare：先是标题 + 带 __cf_chl 的网址、页面只有一个 main，过一会儿标题变成中文
    assert _challenge("Just a moment...", "https://honkai-star-rail.fandom.com/zh/wiki/x?__cf_chl_rt_tk=abc", "- main")
    tree = '- main:\n  - heading "honkai-star-rail.fandom.com" [level=1]\n  - heading "正在进行安全验证" [level=2]'
    assert _challenge("请稍候…", "https://honkai-star-rail.fandom.com/zh/wiki/x", tree)
    assert _challenge("百度安全验证", "https://wappass.baidu.com/static/captcha/tuxing.html", "")
    # 第二次会话里漏掉的 CSDN：标题不以「安全验证」开头，正文的「安全验证」在单独的 strong 里
    csdn = '- main:\n  - text: 很抱歉，您访问的网站已开启安全防御，请完成\n  - strong: “安全验证”'
    assert _challenge("请进行安全验证(Security Verification)", "https://blog.csdn.net/x/article/details/1", csdn)
    assert _challenge("请进行安全验证(Security Verification)", "https://blog.csdn.net/x/article/details/1", "")


def test_ordinary_pages_are_not_challenges():
    assert not _challenge("遗器 - 崩坏：星穹铁道WIKI_BWIKI_哔哩哔哩", "https://wiki.biligame.com/sr/x", "- navigation")
    body = "- navigation\n" + "- text: 正文\n" * 200 + "- paragraph: 登录时要拖动滑块完成安全验证"  # 文章里讲验证码
    assert not _challenge("如何关闭滑块验证 - 知乎", "https://zhuanlan.zhihu.com/p/1", body)
    assert not _challenge("安全验证码绕过原理 - CSDN博客", "https://blog.csdn.net/x/article/details/2", "- main")
    assert not _challenge("人机验证的发展史", "https://example.com/a", "- main")


class _Page:
    def __init__(self, titles):
        self.titles = list(titles)
        self.url = "https://example.com/a"

    def wait_for_load_state(self, *a, **k):
        pass

    def wait_for_timeout(self, ms):
        if len(self.titles) > 1:
            self.titles.pop(0)

    def title(self):
        return self.titles[0]

    def locator(self, sel):
        page = self

        class L:
            def aria_snapshot(self, timeout=0):
                return "- main" if page.titles[0] == "Just a moment..." else "- heading \"文章\""
        return L()


class _Svc:
    def __init__(self, page):
        self._p, self.last_title = page, ""

    def page(self):
        return self._p

    def take_dialogs(self):
        return []

    def save_downloads(self):
        return []


def test_waits_for_a_challenge_that_passes_by_itself():
    out = _snapshot(_Svc(_Page(["Just a moment...", "Just a moment...", "文章标题"])))
    assert "人机验证" not in out and "文章标题" in out


def test_challenge_that_stays_points_to_handoff():
    out = _snapshot(_Svc(_Page(["Just a moment..."])))
    assert "人机验证页" in out and "browser_login" in out and "reason 填 verify" in out
    assert "没看成" in out  # 换来源也得跟用户说
    assert "可有可无" not in out  # 交不交给用户不让模型挑


def test_verify_handoff_card_and_label():
    tool = next(t for t in web_tools.web_tools() if t.name == "browser_login")
    card = tool.confirm({"site": "fandom", "reason": "verify"}, None)
    assert "验证" in card["title"] and card["always"]
    assert tool.label({"site": "fandom", "reason": "verify"}).startswith("交给你验证")
    assert "登录" in tool.confirm({"site": "OA"}, None)["title"]


def test_bing_result_links_become_real_urls():
    line = "        - /url: https://www.bing.com/ck/a?!&&p=fe26ec30337a5647cc20fcc8d1051e21c4056f73c712606c29f53ec1af478fa3JmltdHM9MTc5MzQwNDgwMA&ptn=3&ver=2&hsh=4&fclid=0932ef43-8fc0-6e7c-0e2e-f7408e036fd5&u=a1aHR0cHM6Ly9ha2EubXMvM3JkcGFydHljb29raWVz&ntb=1"
    out = web_tools._BING_CK.sub(web_tools._unwrap_bing, line)
    assert "bing.com/ck" not in out and out.strip().startswith("- /url: http") and len(out) < len(line) / 3
    rel = "- /url: https://www.bing.com/ck/a?!&&p=1&u=a1L3ZpZGVvcy9zZWFyY2g_cT0x&ntb=1"
    assert web_tools._BING_CK.sub(web_tools._unwrap_bing, rel) == "- /url: https://www.bing.com/videos/search?q=1"
    bad = "- /url: https://www.bing.com/ck/a?!&&p=1&u=a1%%%&ntb=1"
    assert web_tools._BING_CK.sub(web_tools._unwrap_bing, bad) == bad


def test_embedded_pane_cards_say_do_it_in_the_pane():
    class C:
        class browser:
            embedded = True
    tool = next(t for t in web_tools.web_tools() if t.name == "browser_login")
    v = tool.confirm({"site": "fandom", "reason": "verify"}, C)
    assert "右边的浏览器" in v["body"] and "重新打开" not in v["body"] and v["allow_label"] == "好了"
    lg = tool.confirm({"site": "OA"}, C)
    assert "登录" in lg["title"] and "右边" in lg["title"]


def test_recognizes_wechat_captcha_and_hints_bilibili_video():
    assert _challenge("微信公众平台", "https://mp.weixin.qq.com/mp/wappoc_appmsgcaptcha?poc_token=abc", "")
    assert _challenge("微信公众平台", "https://mp.weixin.qq.com/s?src=11", "环境异常\n当前环境异常，完成验证后即可继续访问。\n去验证")
    assert not _challenge("环境异常排查指南", "https://mp.weixin.qq.com/s?__biz=123", "如何排查生产环境异常日志")

    p = _Page(["十分钟揭秘DeepSeek原理_哔哩哔哩_bilibili"])
    p.url = "https://www.bilibili.com/video/BV1SHNzefEMn/"
    out = _snapshot(_Svc(p))
    assert "web_read" in out and "B 站视频页" in out
