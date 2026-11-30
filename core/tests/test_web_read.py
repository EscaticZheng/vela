"""查资料的两个工具：搜索结果只取结果条目、读网页只取正文（取不出就退回整页结构）、来源编号。"""

import base64
from types import SimpleNamespace

import pytest

from vela_core import web_read
from vela_core.web_read import CITE_RE, Sources, _find, _same_page

ARTICLE = """<html><head><title>关于调整差旅住宿标准的通知 - 某某局</title><style>.x{color:red}</style></head><body>
<header><a href="/">首页</a><a href="/a">机构</a><a href="/b">政策</a><a href="/c">服务</a></header>
<nav><ul><li><a href="/1">栏目一</a></li><li><a href="/2">栏目二</a></li></ul></nav>
<div class="content-with-sidebar">
  <div class="sidebar"><ul><li><a href="/x1">相关文章一二三四五</a></li><li><a href="/x2">相关文章六七八九十</a></li>
    <li><a href="/x3">相关文章甲乙丙丁戊</a></li></ul></div>
  <div class="main-text">
    <h1>关于调整差旅住宿标准的通知</h1>
    <p>各科室：</p>
    <p>经研究，自 2026 年 12 月 1 日起，省会城市住宿标准调整为每人每晚 <b>437</b> 元，
       其他地级市调整为每人每晚 312 元。""" + "超出部分由个人承担，特殊情况须事前书面报批。" * 12 + """</p>
    <table><tr><th>城市</th><th>标准（元）</th></tr><tr><td>省会城市</td><td>437</td></tr><tr><td>其他地级市</td><td>312</td></tr></table>
    <ul><li>第一条要求</li><li>第二条要求</li></ul>
    <p style="display:none">这段是藏起来的</p>
    <p>附件：<a href="/files/标准表.xlsx">住宿标准表.xlsx</a> <a href="/files/a.pdf">说明.pdf</a> <a href="/files/b.docx">申请表.docx</a></p>
    <script>var secret = "不该出现的脚本";</script>
  </div>
</div>
<div style="position:fixed;bottom:0">我们使用 Cookie 改善体验 <button>同意</button></div>
<footer>版权所有 某某局 备案号 12345</footer>
</body></html>"""

INDEX = """<html><head><title>最新政策</title></head><body><ul>""" + "".join(
    f'<li><a href="/p/{i}">关于某某事项的通知之{i}</a></li>' for i in range(30)) + "</ul></body></html>"


def _ck(url: str) -> str:
    return "https://www.bing.com/ck/a?!&&p=abc&u=a1" + base64.urlsafe_b64encode(url.encode()).decode().rstrip("=") + "&ntb=1"


SERP = f"""<html><body><ol id="b_results">
<li class="b_ans"><div>日历挂件 一 二 三 四 五 六 日</div></li>
<li class="b_ad"><h2><a href="https://ad.example.com/">广告：买它</a></h2></li>
<li class="b_algo"><div class="b_tpcn"><div class="tptt">中国政府网</div></div>
  <h2><a href="{_ck('https://www.gov.cn/zhengce/a.htm')}">国务院办公厅关于节假日安排的通知</a></h2>
  <div class="b_caption"><p class="b_lineclamp2">2026年11月5日 · 经国务院批准，现将放假调休日期通知如下</p></div></li>
<li class="b_algo" style="visibility:hidden"><h2><a href="{_ck('https://news.example.com/b')}">放假安排来了</a></h2>
  <div class="b_caption"><p>春节 9 天</p></div></li>
<li class="b_algo"><h2><a href="{_ck('https://www.gov.cn/zhengce/a.htm')}">重复的一条</a></h2></li>
</ol></body></html>"""


@pytest.fixture(scope="module")
def page():
    pw = pytest.importorskip("playwright.sync_api")
    from vela_core.pwnode import use_shell_node
    use_shell_node()
    p = pw.sync_playwright().start()
    browser = None
    for channel in ("msedge", "chrome", None):
        try:
            browser = p.chromium.launch(headless=True, **({"channel": channel} if channel else {}))
            break
        except Exception:  # noqa: BLE001
            continue
    if browser is None:
        p.stop()
        pytest.skip("这台机器上没有能起的浏览器")
    yield browser.new_page()
    browser.close()
    p.stop()


def test_extract_keeps_body_drops_chrome(page):
    page.set_content(ARTICLE)
    text = web_read._extract(page)["text"]
    assert "# 关于调整差旅住宿标准的通知" in text
    assert "437" in text and "312 元" in text
    assert "省会城市 | 437" in text  # 数据表格一行一行给
    assert "- 第一条要求" in text
    for junk in ("栏目一", "相关文章", "版权所有", "Cookie", "同意", "藏起来", "不该出现的脚本", "机构"):
        assert junk not in text
    # 附件留着网址（成片的链接也不删）
    assert "[住宿标准表.xlsx](" in text and "/files/a.pdf)" in text


def test_wrapper_named_like_sidebar_is_not_dropped(page):
    """整页包在 class 带 sidebar 的容器里（content-with-sidebar）：它占了全页大半的字，不能当侧栏跳掉。"""
    page.set_content(ARTICLE)
    assert len(web_read._extract(page)["text"]) > web_read.MIN_TEXT


def test_link_index_page_is_recognised(page):
    """一串链接的目录页：给出去的字大半是链接上的字，工具据此退回整页结构（那里有每条链接的网址）。文章页不会。"""
    page.set_content(INDEX)
    assert web_read._extract(page)["links"] > web_read.LINK_SHARE
    page.set_content(ARTICLE)
    assert web_read._extract(page)["links"] < 0.2


def test_search_results_only_real_entries(page):
    page.set_content(SERP)
    rows = web_read._results(page)
    assert [r["url"] for r in rows] == ["https://www.gov.cn/zhengce/a.htm", "https://news.example.com/b"]  # 解开跳转、去重、不要广告和挂件
    assert rows[0]["site"] == "中国政府网" and rows[0]["snippet"].startswith("2026年11月5日")
    assert rows[1]["title"] == "放假安排来了"  # 样式没载完、整块 hidden 时也取得到


def test_sources_numbering_is_stable_and_listed():
    s = Sources()
    assert s.add("https://a.cn/x#top", "甲") == 1
    assert s.add("https://b.cn/", "乙") == 2
    assert s.add("https://a.cn/x", "甲（改）") == 1  # 同一页不重新编号
    nxt = Sources(s.to_json())  # 下一轮
    assert nxt.add("https://c.cn/", "丙") == 3
    shown = nxt.shown("结论见[1]，另有【3】。")
    assert [(x["n"], x["cited"]) for x in shown] == [(1, True), (3, True)]  # 以前读的标到了也列；没标到又不是这轮读的不列
    assert shown[0]["host"] == "a.cn" and shown[0]["title"] == "甲（改）"
    assert [(x["n"], x["cited"]) for x in nxt.shown("没标。")] == [(3, False)]


def test_cite_forms():
    hit = lambda t: [m.group(1) for m in CITE_RE.finditer(t)]  # noqa: E731
    assert hit("甲[1]乙[1][2]丙[1, 2]丁【3】戊[来源 4]") == ["1", "1", "2", "1, 2", "3", "4"]
    assert hit("[1](http://x) 和 arr[i] 和 [abc]") == []


def test_find_gives_matching_paragraphs_with_neighbours():
    text = "\n".join(f"第{i}条 内容{i}" for i in range(1, 40))
    got, full = _find(text, "第20条", 5000)
    assert full and got.splitlines() == ["〔正文第 %d 字起〕" % text.index("第18条"), "第18条 内容18", "第19条 内容19",
                                         "第20条 内容20", "第21条 内容21", "第22条 内容22"]
    assert _find(text, "没有的词", 5000) == ("", False)


def test_find_with_a_whole_sentence_ranks_by_rare_words():
    """模型把一句话塞进 find：常见词（version、new）每行都有，要靠稀有的词（walk）定位，不能回一大片页首的内容。"""
    lines = [f"Changed in version 3.{i}: new behaviour of method{i}." for i in range(60)]
    lines[40:40] = ["Path.walk(top_down=True)", "Generate the file names in a directory tree.", "More words here.",
                    "Added in version 3.12."]
    got, full = _find("\n".join(lines), "walk New in version 3.12", 5000)
    assert "Path.walk(top_down=True)" in got and "method3." not in got
    assert got.count("〔正文第") <= web_read.FIND_SEGMENTS
    assert "还有" in got  # 没给全要说


def test_url_fragment_marks_where_the_section_starts(page):
    page.set_content("<html><body><p>" + "前言。" * 200 + "</p><dl><dt id='pathlib.Path.walk'>Path.walk()</dt>"
                     "<dd>遍历目录树。<p>Added in version 3.12.</p></dd></dl></body></html>")
    d = web_read._extract(page, "pathlib.Path.walk")
    assert d["text"][d["anchor"]:].startswith("Path.walk()")
    assert "\u0001" not in d["text"]
    assert web_read._extract(page, "no-such-id")["anchor"] == -1


def test_same_page_ignores_fragment_scheme_www_and_slash():
    assert _same_page("https://www.a.cn/x/", "http://a.cn/x#p2")
    assert not _same_page("https://a.cn/x", "https://a.cn/y")


def test_read_falls_back_to_page_structure_and_search_requires_query():
    tools = {t.name: t for t in web_read.research_tools()}
    assert tools["web_search"].kind == tools["web_read"].kind == "read"  # 只是看，不弹确认卡
    assert tools["web_search"].label({"query": "春节放假"}) == "上网搜了「春节放假」"
    ctx = SimpleNamespace(browser=None)
    with pytest.raises(RuntimeError):
        tools["web_read"].run({"url": "https://a.cn"}, ctx)  # 这次不能用浏览器


def test_summary_line_counts_searches_and_pages():
    from vela_core.agent import _summary
    steps = [{"label": "上网搜了「春节放假」", "kind": "read"}, {"label": "搜了「parse_date」", "kind": "read"},
             {"label": "读了网页「通知」", "kind": "read"},
             {"label": "读了网页「通知」", "kind": "read"}, {"label": "读了网页「解读」", "kind": "read"},
             {"label": "读了 报表.xlsx", "kind": "read"}]
    assert _summary(steps, [], 12) == "上网搜了 1 次，读了 2 个网页，读了 1 个文件 · 12 秒"  # 代码模式搜文件的「搜了」不算


def test_code_mode_variant_does_not_mention_browser_tools():
    """代码模式没有 browser_ 那几个工具：说明里不提，免得模型去叫一个不存在的工具。"""
    desc = {t.name: t.schema["function"]["description"] for t in web_read.research_tools(interactive=False)}
    assert "browser_" not in desc["web_read"] and "browser_" not in desc["web_search"]
    assert "browser_snapshot" in {t.name: t.schema["function"]["description"] for t in web_read.research_tools()}["web_read"]
    from vela_core import prompts
    assert prompts.WEB_LINE in prompts.CODE_SYSTEM


SOGOU_WEIXIN = """<html><body><ul>
<li class="js-result-card-data result-card-wrap">
  <a href="http://mp.weixin.qq.com/s?src=11&amp;signature=AAA" data-log='{"linkid":"title"}'>深度解析 DeepSeek 推理架构</a>
  <a href="http://mp.weixin.qq.com/s?src=11&amp;signature=AAA" data-log='{"linkid":"summary"}'><p>本文从 MLA 与 MoE 两个核心点拆解底层原理。</p></a>
  <a href="http://mp.weixin.qq.com/s?src=11&amp;signature=AAA" data-log='{"linkid":"metainfo"}'><div><span>机器之心</span><span>2026-06-02</span></div></a>
</li>
<li class="js-result-card-data result-card-wrap">
  <a href="http://mp.weixin.qq.com/s?src=11&amp;signature=AAA" data-log='{"linkid":"title"}'>重复条目</a>
</li>
<li class="js-result-card-data result-card-wrap">
  <a href="https://mp.weixin.qq.com/s?src=11&amp;signature=BBB" data-log='{"linkid":"title"}'>地方补贴新政一图读懂</a>
  <a href="https://mp.weixin.qq.com/s?src=11&amp;signature=BBB" data-log='{"linkid":"summary"}'><p>自 7 月 1 日起执行，最高补贴 2000 元。</p></a>
  <a href="https://mp.weixin.qq.com/s?src=11&amp;signature=BBB" data-log='{"linkid":"metainfo"}'><div><span>本地发布</span><span>2026-06-01</span></div></a>
</li>
</ul></body></html>"""

BILI_SEARCH = """<html><body>
<div class="bili-video-card">
  <a href="//www.bilibili.com/video/BV1SHNzefEMn/?from=search"><span class="bili-video-card__stats__duration">09:23</span>
    <span class="bili-video-card__stats--item">8.3万</span><span class="bili-video-card__stats--item">212</span></a>
  <a href="//www.bilibili.com/video/BV1SHNzefEMn/?from=search"><h3 class="bili-video-card__info--tit" title="十分钟揭秘DeepSeek原理">十分钟揭秘DeepSeek原理</h3></a>
  <span class="bili-video-card__info--author">赤川鹤鸣_Channel</span>
  <span class="bili-video-card__info--date">· 2025年2月11日</span>
</div>
<div class="bili-video-card">
  <a href="https://cm.bilibili.com/cm/api/fees/pc/sync/v2"><h3 class="bili-video-card__info--tit">推广广告视频</h3></a>
  <span class="bili-video-card__info--author">某广告主</span>
</div>
</body></html>"""

WEIXIN_ARTICLE = """<html><head><title>微信公众平台</title></head><body>
<div class="rich_media_area_primary">
  <h1 id="activity-name">深度解析 2026 算力补贴新政</h1>
  <a id="js_name">政务解读号</a>
  <em id="publish_time">2026-06-02</em>
  <div id="js_content" style="visibility: hidden;">
    <p>根据最新通知，中小企业采购国产算力服务可按实际费用 30% 申请年度补贴，单家企业上限 50 万元。</p>
    <p>申报窗口期为每年 7 月 1 日至 8 月 15 日，需在一体化政务平台提交合同与发票原件扫描件。</p>
  </div>
</div>
<div class="qr_code_pc">微信扫一扫关注该公众号</div>
</body></html>"""


def test_normalize_search_routes_site_mp_weixin_and_labels():
    assert web_read._normalize_search("site:mp.weixin.qq.com 算力补贴", "web") == ("算力补贴", "weixin")
    assert web_read._normalize_search("DeepSeek", "wechat") == ("DeepSeek", "weixin")
    assert web_read._normalize_search("DeepSeek", "bili") == ("DeepSeek", "bilibili")
    assert web_read._normalize_search("DeepSeek", "") == ("DeepSeek", "web")
    tools = {t.name: t for t in web_read.research_tools()}
    assert tools["web_search"].label({"query": "算力补贴", "source": "weixin"}) == "上网搜了公众号「算力补贴」"
    assert tools["web_search"].label({"query": "DeepSeek", "source": "bilibili"}) == "上网搜了B站「DeepSeek」"
    assert tools["web_search"].label({"query": "site:mp.weixin.qq.com 算力补贴"}) == "上网搜了公众号「算力补贴」"


def test_weixin_and_bili_search_parsers(page):
    page.set_content(SOGOU_WEIXIN)
    rows = web_read._weixin_results(page)
    assert len(rows) == 2  # 去重
    assert rows[0]["url"] == "https://mp.weixin.qq.com/s?src=11&signature=AAA"  # 自动升 https
    assert rows[0]["site"] == "机器之心" and rows[0]["date"] == "2026-06-02"
    assert "MLA" in rows[0]["snippet"]

    page.set_content(BILI_SEARCH)
    brows = web_read._bili_results(page)
    assert len(brows) == 1  # 过滤 cm.bilibili.com 推广广告
    assert brows[0]["url"] == "https://www.bilibili.com/video/BV1SHNzefEMn/"
    assert brows[0]["site"] == "赤川鹤鸣_Channel"
    assert "09:23" in brows[0]["snippet"] and "8.3万" in brows[0]["snippet"]


def test_extract_handles_wechat_article_and_huge_script_blobs(page):
    page.set_content(WEIXIN_ARTICLE)
    d = web_read._extract(page)
    assert d["title"] == "深度解析 2026 算力补贴新政"
    assert "公众号：政务解读号 · 发布时间：2026-06-02" in d["text"]
    assert "单家企业上限 50 万元" in d["text"]
    assert "微信扫一扫" not in d["text"]

    # SPA 页面里 <script> 塞满巨大状态数据时，不应撑爆 total 导致可见正文容器被误判为 minor 而丢弃
    huge_script = "<script>window.__DATA__='" + ("x" * 20000) + "';</script>"
    spa = f"<html><body>{huge_script}<div class='page-side-wrap'><p>" + ("可见正文内容。" * 50) + "</p></div></body></html>"
    page.set_content(spa)
    assert "可见正文内容" in web_read._extract(page)["text"]


def test_bili_wbi_sign_and_subtitle_formatting():
    qs = web_read._bili_wbi_sign(
        {"bvid": "BV1SHNzefEMn", "cid": 28331151211},
        "https://i0.hdslb.com/bfs/wbi/7cd084941338484aae1ad9425b84077c.png",
        "https://i0.hdslb.com/bfs/wbi/4932caff0ff746eab6f01bf08b70ac45.png",
        wts=1700000000,
    )
    assert "bvid=BV1SHNzefEMn" in qs and "wts=1700000000" in qs and "&w_rid=" in qs
    assert len(qs.split("w_rid=")[1]) == 32

    body = [
        {"from": 1.2, "to": 4.0, "content": "大家好今天我们讲 DeepSeek"},
        {"from": 12.0, "to": 16.0, "content": "核心创新是 MLA 注意力机制"},
        {"from": 55.0, "to": 60.0, "content": "第二部分讲强化学习训练流程"},
    ]
    sub = web_read._format_bili_subtitles(body, group_sec=40.0)
    assert "[00:01]" in sub and "MLA 注意力机制" in sub
    assert "[00:55]" in sub and "强化学习训练流程" in sub

    picked = web_read._pick_bili_subtitle([
        {"lan": "en-US", "subtitle_url": "//a/en.json", "ai_type": 0},
        {"lan": "ai-zh", "subtitle_url": "//a/aizh.json", "ai_type": 1},
        {"lan": "zh-CN", "subtitle_url": "//a/zh.json", "ai_type": 0},
    ])
    assert picked["lan"] == "zh-CN"  # 优先中文人工字幕


def test_format_bili_video_with_and_without_login():
    base = {
        "url": "https://www.bilibili.com/video/BV1SHNzefEMn/",
        "videoData": {
            "bvid": "BV1SHNzefEMn",
            "title": "十分钟揭秘DeepSeek原理",
            "desc": "从零科普大语言模型原理和 DeepSeek 的创新点。",
            "owner": {"name": "赤川鹤鸣_Channel", "mid": 1},
            "pubdate": 1739260056,
            "duration": 563,
            "tname": "科技科普",
            "stat": {"view": 83009, "like": 2710, "coin": 1069, "favorite": 3513, "reply": 213, "danmaku": 212},
            "pages": [{"page": 1, "cid": 1, "part": "原理篇", "duration": 300},
                      {"page": 2, "cid": 2, "part": "实操篇", "duration": 263}],
        },
        "p": 2,
        "tags": ["DeepSeek", "大模型"],
        "viewPoints": [{"from": 0, "to": 74, "content": "什么是LLM"}, {"from": 402, "to": 508, "content": "DeepSeek的创新点"}],
        "pinnedComments": [{"user": "赤川鹤鸣_Channel", "like": 520, "msg": "参考论文与代码清单见评论"}],
        "hotComments": [{"user": "课代表", "like": 88, "msg": "总结：MLA 降显存，GRPO 省掉价值网络"}],
    }
    # 1. 未登录：拿到简介、分P、章节、置顶与热评，并提示登录可解锁字幕和 AI 总结
    unlogged = web_read._format_bili_video(
        {**base, "isLogin": False, "needLoginSubtitle": True, "conclusion": {"code": -101}},
        interactive=True,
    )
    t1 = unlogged["text"]
    assert unlogged["is_bilibili"] is True
    assert "# 十分钟揭秘DeepSeek原理" in t1 and "当前分P：P2 实操篇（共 2P）" in t1
    assert "## 视频章节" in t1 and "[06:42–08:28] DeepSeek的创新点" in t1
    assert "## UP主置顶评论" in t1 and "参考论文与代码清单" in t1
    assert "## 热门评论" in t1 and "MLA 降显存" in t1
    assert "browser_login" in t1

    # 非交互模式（代码 / 对话模式）不提 browser_login
    unlogged_ni = web_read._format_bili_video(
        {**base, "isLogin": False, "needLoginSubtitle": True, "conclusion": {"code": -101}},
        interactive=False,
    )
    assert "browser_login" not in unlogged_ni["text"] and "未登录 B 站" in unlogged_ni["text"]

    # 2. 已登录：完整输出 AI 视频总结 + 字幕全文，不再出现未登录提示
    logged = web_read._format_bili_video({
        **base,
        "isLogin": True,
        "conclusion": {
            "code": 0,
            "data": {"model_result": {
                "summary": "本视频用通俗例子解释了 LLM 与 DeepSeek 的核心架构。",
                "outline": [{"title": "核心创新", "timestamp": 402, "part_outline": [{"timestamp": 410, "content": "提出 MLA 压缩 KV Cache"}]}],
            }},
        },
        "subtitleLabel": "中文（自动生成）",
        "subtitleBody": [{"from": 0, "to": 5, "content": "欢迎来到本期视频，今天拆解 DeepSeek 核心原理"}],
    }, interactive=True)
    t2 = logged["text"]
    assert "## AI 视频总结" in t2 and "提出 MLA 压缩 KV Cache" in t2
    assert "## 视频字幕（中文（自动生成））" in t2 and "拆解 DeepSeek 核心原理" in t2
    assert "未登录 B 站" not in t2
