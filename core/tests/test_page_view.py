"""对话里点文件名看网页、check_page 在没有 Edge / Chrome 的电脑上改用应用里的浏览器窗格（11-09）。

窗格只开 http，所以文件夹里的 .html 经 page_server 给一个本机地址：只读、只给登记过的文件夹、地址带随机令牌。
"""
import os
import sys
import threading
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from vela_core import agent
from vela_core.code_tools import code_tools
from vela_core.page_check import PageChecker, PageCheckUnavailable
from vela_core.page_server import PageServer, root_of
from vela_core.scope import Scope
from vela_core.server import create_app

from test_dev_tools import _ctx

_NOPROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _get_raw(url):
    try:
        with _NOPROXY.open(url, timeout=5) as r:
            return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read()
    except urllib.error.HTTPError as e:
        return e.code, {}, b""


def _get(url):
    st, hdrs, raw = _get_raw(url)
    return st, hdrs.get("content-type", ""), raw.decode("utf-8", errors="replace")


def _site(tmp_path):
    root = tmp_path / "lvyou"
    (root / "prototype" / "去哪搭子").mkdir(parents=True)
    (root / "assets").mkdir()
    (root / "prototype" / "去哪搭子" / "登录.html").write_text("<p>登录页</p><a href='记账.html'>记账</a>", encoding="utf-8")
    (root / "prototype" / "去哪搭子" / "记账.html").write_text("<title>记账</title><p>记账页</p>", encoding="utf-8")
    (root / "assets" / "a.css").write_text("p{color:red}")
    (tmp_path / "秘密.txt").write_text("不该被读到")
    return root


def test_serves_folder_pages_readonly_and_keeps_relative_links(tmp_path):
    root = _site(tmp_path)
    srv = PageServer()
    try:
        url = srv.url_for(root / "prototype" / "去哪搭子" / "登录.html", root)
        st, ctype, body = _get(url)
        assert st == 200 and "登录页" in body and ctype.startswith("text/html") and "utf-8" in ctype
        base = url.rsplit("/", 1)[0]
        assert _get(base + "/" + urllib.request.quote("记账.html") + "?hid=2")[0] == 200  # 相对链接、带查询参数
        assert _get(base + "/../../assets/a.css")[0] == 200  # 文件夹里的 ../ 照常
        # 跑出文件夹、猜令牌、没登记的根：都没有
        tok, rid = url.split("/")[3:5]
        assert _get(f"http://127.0.0.1:{srv.port}/{tok}/{rid}/%2E%2E/%E7%A7%98%E5%AF%86.txt")[0] == 404
        assert _get(url.replace(tok, "0" * len(tok)))[0] == 404
        assert _get(f"http://127.0.0.1:{srv.port}/{tok}/nope/x.html")[0] == 404
    finally:
        srv.close()


@pytest.mark.skipif(sys.platform == "win32", reason="建符号链接要权限")
def test_symlink_out_of_folder_is_refused(tmp_path):
    root = _site(tmp_path)
    os.symlink(tmp_path / "秘密.txt", root / "link.txt")
    srv = PageServer()
    try:
        url = srv.url_for(root / "prototype" / "去哪搭子" / "登录.html", root)
        tok, rid = url.split("/")[3:5]
        assert _get(f"http://127.0.0.1:{srv.port}/{tok}/{rid}/link.txt")[0] == 404
    finally:
        srv.close()


def test_root_of_picks_deepest_folder(tmp_path):
    root = _site(tmp_path)
    f = root / "prototype" / "去哪搭子" / "登录.html"
    assert root_of(f, [str(tmp_path), str(root)]) == root.resolve()
    assert root_of(f, [str(tmp_path / "别处")]) is None


def test_view_url_endpoint(tmp_path):
    root = _site(tmp_path)
    (root / "文档.docx").write_bytes(b"PK\x03\x04fake")
    c = TestClient(create_app(tmp_path / "data", "tk"), headers={"x-vela-token": "tk"})
    c.post("/api/folders", json={"path": str(root)})
    r = c.post("/api/view-url", json={"path": "prototype/去哪搭子/登录.html", "base": str(root)})
    assert r.status_code == 200, r.text
    assert r.json()["kind"] == "html"
    assert "登录页" in _get(r.json()["url"])[2]
    assert _get(r.json()["url"].rsplit("/prototype/", 1)[0] + "/assets/a.css")[0] == 200  # 根是打开的文件夹
    assert c.post("/api/view-url", json={"path": str(root / "没有.html")}).status_code == 404
    r_css = c.post("/api/view-url", json={"path": str(root / "assets" / "a.css")})
    assert r_css.status_code == 200 and r_css.json()["kind"] == "text"
    assert c.post("/api/view-url", json={"path": str(root / "文档.docx")}).status_code == 400
    assert c.post("/api/view-url", json={"path": "登录.html"}).status_code == 400  # 相对路径又没给文件夹
    # 没带核心令牌的不给地址
    assert TestClient(create_app(tmp_path / "data2", "tk")).post("/api/view-url", json={"path": "x"}).status_code == 401


def test_pdf_preview_headers_and_content(tmp_path):
    pdf = tmp_path / "报告.pdf"
    pdf_bytes = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF"
    pdf.write_bytes(pdf_bytes)
    srv = PageServer()
    try:
        url = srv.preview_url_for(pdf, tmp_path)
        assert "/__preview__/" not in url
        st, hdrs, raw = _get_raw(url)
        assert st == 200
        assert hdrs.get("content-type", "").startswith("application/pdf")
        assert hdrs.get("content-disposition") == "inline"
        assert raw == pdf_bytes
    finally:
        srv.close()


def test_image_preview_png_and_svg_safe(tmp_path):
    root = _site(tmp_path)
    png_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
    (root / "assets" / "图.png").write_bytes(png_bytes)
    (root / "assets" / "矢量.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>', encoding="utf-8")
    (root / "报告.docx").write_bytes(b"PK\x03\x04")
    srv = PageServer()
    try:
        for name, mime in (("图.png", "image/png"), ("矢量.svg", "image/svg+xml")):
            url = srv.preview_url_for(root / "assets" / name, root)
            assert "/__preview__/" in url
            st, hdrs, raw = _get_raw(url)
            body = raw.decode("utf-8")
            assert st == 200
            assert "img-src 'self'" in hdrs.get("content-security-policy", "")
            assert "<img " in body and "<script>alert(1)</script>" not in body
            src = body.split('src="', 1)[1].split('"', 1)[0]
            st_img, hdrs_img, raw_img = _get_raw(f"http://127.0.0.1:{srv.port}{src}")
            assert st_img == 200 and hdrs_img.get("content-type", "").startswith(mime)
            if name == "图.png":
                assert raw_img == png_bytes
        # 非法令牌、路径穿越、非预览类型走 __preview__ 一律 404
        tok, _, rid, _ = url.split("/")[3:7]
        assert _get(url.replace(tok, "0" * len(tok)))[0] == 404
        assert _get(f"http://127.0.0.1:{srv.port}/{tok}/__preview__/{rid}/%2E%2E/%E7%A7%98%E5%AF%86.txt")[0] == 404
        assert _get(f"http://127.0.0.1:{srv.port}/{tok}/__preview__/{rid}/%E6%8A%A5%E5%91%8A.docx")[0] == 404
    finally:
        srv.close()


def test_markdown_preview_features_and_gb18030(tmp_path):
    root = _site(tmp_path)
    (root / "assets" / "示例.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (root / "prototype" / "其他.md").write_text("# 附表\n说明", encoding="utf-8")
    md_path = root / "prototype" / "说明.md"
    md_text = (
        "# 年度总结\n\n"
        "姓名 | 金额\n"
        "--- | ---:\n"
        "张三 | 100\n\n"
        "```python\nprint('<script>x</script>')\n```\n\n"
        "正文 <script>alert(1)</script> [点我](javascript:alert(1)) "
        "[`子页`](去哪搭子/登录.html) [另见](其他.md) ![附图](../assets/示例.png)\n"
    )
    md_path.write_bytes(md_text.encode("gb18030"))
    srv = PageServer()
    try:
        url = srv.preview_url_for(md_path, root)
        st, hdrs, raw = _get_raw(url)
        body = raw.decode("utf-8")
        assert st == 200
        assert "default-src 'none'" in hdrs.get("content-security-policy", "")
        assert "<h1>年度总结</h1>" in body
        assert "<table><thead>" in body and "张三" in body
        assert "<pre><code" in body
        assert "<script>alert(1)</script>" not in body and "&lt;script&gt;alert(1)&lt;/script&gt;" in body
        assert "javascript:" not in body
        other_href = body.split(">另见</a>", 1)[0].rsplit('href="', 1)[1].split('"', 1)[0]
        assert "/__preview__/" in other_href
        st_other, _, body_other = _get(f"http://127.0.0.1:{srv.port}{other_href}")
        assert st_other == 200 and "<h1>附表</h1>" in body_other
        img_src = body.split('<img src="', 1)[1].split('"', 1)[0]
        assert img_src.endswith("/assets/%E7%A4%BA%E4%BE%8B.png")
        assert _get_raw(f"http://127.0.0.1:{srv.port}{img_src}")[0] == 200
    finally:
        srv.close()


def test_csv_tsv_preview_gb18030_and_row_limit(tmp_path):
    csv_path = tmp_path / "台账.csv"
    lines = ["部门,金额"] + [f"业务部{i},{i * 10}" for i in range(2005)]
    csv_path.write_bytes("\n".join(lines).encode("gb18030"))
    tsv_path = tmp_path / "明细.tsv"
    tsv_path.write_text("项目\t状态\n核对\t完成\n", encoding="utf-8")
    srv = PageServer()
    try:
        st, _, body = _get(srv.preview_url_for(csv_path, tmp_path))
        assert st == 200 and "业务部0" in body and "仅展示前 2000 行" in body and "业务部2004" not in body
        st2, _, body2 = _get(srv.preview_url_for(tsv_path, tmp_path))
        assert st2 == 200 and ">项目</th>" in body2 and ">核对</td>" in body2
    finally:
        srv.close()


def test_json_and_text_preview(tmp_path):
    js_path = tmp_path / "配置.json"
    js_path.write_text('{"名称":"测试","数量":3}', encoding="utf-8")
    big_txt = tmp_path / "大日志.log"
    big_txt.write_text("行内容\n" * 100_000, encoding="utf-8")
    srv = PageServer()
    try:
        st, _, body = _get(srv.preview_url_for(js_path, tmp_path))
        assert st == 200 and "&quot;名称&quot;: &quot;测试&quot;" in body
        st2, _, body2 = _get(srv.preview_url_for(big_txt, tmp_path))
        assert st2 == 200 and "超过 512 KB" in body2
    finally:
        srv.close()


def test_resolve_file_endpoint_and_chat_lookup(tmp_path, monkeypatch):
    from vela_core import scope as scope_mod

    data_dir = tmp_path / "data"
    app = create_app(data_dir, "tk")
    c = TestClient(app, headers={"x-vela-token": "tk"})

    work = tmp_path / "work"
    work.mkdir()
    md_f = work / "纪要.md"
    md_f.write_text("# 纪要\n内容", encoding="utf-8")
    sib_xlsx = work / "同级汇总.xlsx"
    sib_xlsx.write_bytes(b"PK\x03\x04")
    zip_f = work / "归档.zip"
    zip_f.write_bytes(b"PK\x05\x06")

    save_dir = tmp_path / "fake_desktop"
    save_dir.mkdir()
    desk_pdf = save_dir / "桌面报告.pdf"
    desk_pdf.write_bytes(b"%PDF-1.4")
    monkeypatch.setattr(scope_mod, "default_save_dirs", lambda: [save_dir])

    out_dir = tmp_path / "outputs"
    out_dir.mkdir()
    turn_docx = out_dir / "轮次产出.docx"
    turn_docx.write_bytes(b"PK\x03\x04")
    step_png = out_dir / "步骤截图.png"
    step_png.write_bytes(b"\x89PNG\r\n\x1a\n")
    saved_csv = out_dir / "保存表.csv"
    saved_csv.write_text("a,b\n1,2\n", encoding="utf-8")

    # 1. 绝对路径：可预览 vs 不可预览
    r1 = c.post("/api/resolve-file", json={"path": str(md_f)})
    assert r1.status_code == 200 and r1.json()["previewable"] is True and r1.json()["kind"] == "markdown"
    assert "/__preview__/" in r1.json()["url"]

    r2 = c.post("/api/resolve-file", json={"path": str(zip_f)})
    assert r2.status_code == 200 and r2.json() == {"path": str(zip_f), "previewable": False, "kind": "", "url": ""}

    # 2. 相对路径 + base
    r3 = c.post("/api/resolve-file", json={"path": "纪要.md", "base": str(work)})
    assert r3.status_code == 200 and r3.json()["path"] == str(md_f)

    # 3. 聊天模式无 base：按 session_id 反查 scope.files / 同级目录 / scope.saved / turns / default_save_dirs
    sess = c.post("/api/sessions", json={"mode": "chat"}).json()
    sid = sess["id"]
    c.post(f"/api/sessions/{sid}/scope", json={"add": [str(md_f)]})

    # 造一轮已完成对话记录（含 display.files 与 display.steps）和一笔 scope.saved
    store = app.state.store if hasattr(app.state, "store") else None
    assert store is None or True  # 直接通过 Store 访问同个 sqlite 库验证落盘轮次
    from vela_core.store import Store
    st = Store(data_dir / "vela.db")
    t = st.create_turn(sid, "帮我整理", "")
    st.finish_turn(
        t["id"],
        display={
            "text": "做好了",
            "files": [{"name": turn_docx.name, "path": str(turn_docx), "meta": "1 KB"}],
            "steps": [{"kind": "tool", "label": "读 步骤截图.png", "path": str(step_png)}],
        },
        changes={},
        status="done",
    )
    sc_now = st.get_session(sid)["scope"]
    sc_now["saved"] = [str(saved_csv)]
    st.update_session(sid, scope=sc_now)

    assert c.post("/api/resolve-file", json={"path": "纪要.md", "session_id": sid}).json()["path"] == str(md_f)
    assert c.post("/api/resolve-file", json={"path": "同级汇总.xlsx", "session_id": sid}).json()["path"] == str(sib_xlsx)
    assert c.post("/api/resolve-file", json={"path": "保存表.csv", "session_id": sid}).json()["path"] == str(saved_csv)
    r_docx = c.post("/api/resolve-file", json={"path": "轮次产出.docx", "session_id": sid})
    assert r_docx.status_code == 200 and r_docx.json()["path"] == str(turn_docx) and r_docx.json()["previewable"] is False
    r_png = c.post("/api/resolve-file", json={"path": "步骤截图.png", "session_id": sid})
    assert r_png.status_code == 200 and r_png.json()["path"] == str(step_png) and r_png.json()["previewable"] is True
    r_desk = c.post("/api/resolve-file", json={"path": "桌面报告.pdf", "session_id": sid})
    assert r_desk.status_code == 200 and r_desk.json()["path"] == str(desk_pdf) and r_desk.json()["kind"] == "pdf"

    # 4. 缺失 base 与 session_id 传相对路径 -> 400；找不到文件 -> 404
    assert c.post("/api/resolve-file", json={"path": "纪要.md"}).status_code == 400
    assert c.post("/api/resolve-file", json={"path": "不存在的文件.xlsx", "session_id": sid}).status_code == 404


def test_resolve_file_nested_subdirs_and_hints(tmp_path):
    c = TestClient(create_app(tmp_path / "data", "tk"), headers={"x-vela-token": "tk"})
    proj = tmp_path / "proj"
    (proj / "app" / "dist" / "installer").mkdir(parents=True)
    (proj / "app" / "dist" / "Vela-win32-x64").mkdir(parents=True)
    (proj / "core" / "vela_core").mkdir(parents=True)
    (proj / "dir_a").mkdir()
    (proj / "dir_b").mkdir()
    (proj / ".git").mkdir()
    (proj / "node_modules").mkdir()

    exe_setup = proj / "app" / "dist" / "installer" / "Vela-Setup-0.8.9-internal.exe"
    exe_setup.write_bytes(b"MZ")
    exe_green = proj / "app" / "dist" / "Vela-win32-x64" / "Vela.exe"
    exe_green.write_bytes(b"MZ")
    py_file = proj / "core" / "vela_core" / "page_server.py"
    py_file.write_text("# ok", encoding="utf-8")
    dup_a = proj / "dir_a" / "Vela.exe"
    dup_a.write_bytes(b"A")
    dup_b = proj / "dir_b" / "Vela.exe"
    dup_b.write_bytes(b"B")
    (proj / ".git" / "ignored.txt").write_text("x", encoding="utf-8")
    (proj / "node_modules" / "ignored.js").write_text("x", encoding="utf-8")

    # 1. 仅传裸文件名 + base（无 hints）：能跨子目录定位并返回正确的 previewable 状态
    r_exe = c.post("/api/resolve-file", json={"path": "Vela-Setup-0.8.9-internal.exe", "base": str(proj)})
    assert r_exe.status_code == 200
    assert r_exe.json() == {"path": str(exe_setup), "previewable": False, "kind": "", "url": ""}

    r_py = c.post("/api/resolve-file", json={"path": "page_server.py", "base": str(proj)})
    assert r_py.status_code == 200
    assert r_py.json()["path"] == str(py_file) and r_py.json()["previewable"] is True and r_py.json()["kind"] == "text"

    # 2. 带部分子路径也能匹配
    r_sub = c.post("/api/resolve-file", json={"path": "installer/Vela-Setup-0.8.9-internal.exe", "base": str(proj)})
    assert r_sub.status_code == 200 and r_sub.json()["path"] == str(exe_setup)

    # 3. 同名文件共存于多个目录：按 hints 精确命中同行提示的目录
    r_b = c.post("/api/resolve-file", json={"path": "Vela.exe", "base": str(proj), "hints": ["dir_b/"]})
    assert r_b.status_code == 200 and r_b.json()["path"] == str(dup_b)
    r_a = c.post("/api/resolve-file", json={"path": "Vela.exe", "base": str(proj), "hints": ["dir_a/"]})
    assert r_a.status_code == 200 and r_a.json()["path"] == str(dup_a)
    r_green = c.post(
        "/api/resolve-file",
        json={"path": "Vela.exe", "base": str(proj), "hints": ["Vela-win32-x64/", "app/dist/Vela-win32-x64/"]},
    )
    assert r_green.status_code == 200 and r_green.json()["path"] == str(exe_green)

    # 4. .git / node_modules 内的同名文件跳过不误命中
    assert c.post("/api/resolve-file", json={"path": "ignored.txt", "base": str(proj)}).status_code == 404
    assert c.post("/api/resolve-file", json={"path": "ignored.js", "base": str(proj)}).status_code == 404


def test_step_records_file_path(tmp_path):
    s = Scope()
    s.add(str(tmp_path))
    assert agent._step_path({"path": "a/登录.html"}, "write", s) == str(tmp_path / "a" / "登录.html")
    assert agent._step_path({"path": str(tmp_path / "b.md")}, "read", s) == str(tmp_path / "b.md")
    assert agent._step_path({"path": str(tmp_path)}, "read", s) == ""  # 目录（list_directory）不算
    assert agent._step_path({"command": "ls"}, "exec", s) == ""


class _FakePane:
    """装作 BrowserService 的嵌入模式：一个专用线程、一张一直在的页（用无头 Chromium 代替应用里的窗格）。"""
    embedded = True

    def __init__(self):
        self._ex = ThreadPoolExecutor(1)
        self._pw = self._b = self._page = None
        self.dialogs = []

    def call(self, fn, *a, timeout=120):
        return self._ex.submit(fn, *a).result(timeout=timeout)

    def page(self):
        if self._page is None:
            from vela_core.pwnode import use_shell_node
            use_shell_node()
            from playwright.sync_api import sync_playwright
            self._pw = sync_playwright().start()
            self._b = self._pw.chromium.launch(headless=True)
            self._page = self._b.new_page()
        return self._page

    def take_dialogs(self):
        out, self.dialogs = self.dialogs, []
        return out

    def close(self):
        def _c():
            if self._b:
                self._b.close()
                self._pw.stop()
        self.call(_c)


def test_check_page_falls_back_to_the_pane_and_serves_files_over_http(tmp_path, monkeypatch):
    pytest.importorskip("playwright")
    root = _site(tmp_path)
    pane = _FakePane()
    pages = PageChecker(pane)

    def no_browser(*a, **k):
        raise PageCheckUnavailable("打不开浏览器：这台电脑上没找到 Edge 或 Chrome。")

    monkeypatch.setattr(pages, "_check", no_browser)
    try:
        try:
            pane.call(pane.page)
        except Exception as e:  # noqa: BLE001 — 这台机器连无头 Chromium 都没有：测不了窗格这条路
            pytest.skip(f"没有 Chromium：{e}")
        ctx = _ctx(root, tmp_path, pages=pages)
        r = code_tools()["check_page"].run({"url": str(root / "prototype" / "去哪搭子" / "登录.html"),
                                            "actions": [{"do": "click", "text": "记账"}]}, ctx)
        assert not r.failed, r.text
        assert "应用右边的浏览器窗格" in r.text and "页面：记账" in r.text and "http://127.0.0.1:" in r.text
        assert pages.via_pane
    finally:
        pane.close()


def test_without_pane_the_unavailable_error_stands(tmp_path, monkeypatch):
    pages = PageChecker(None)
    monkeypatch.setattr(pages, "_check", lambda *a, **k: (_ for _ in ()).throw(PageCheckUnavailable("没浏览器")))
    r = code_tools()["check_page"].run({"url": str(_site(tmp_path) / "assets" / "a.css")}, _ctx(tmp_path, tmp_path, pages=pages))
    assert r.failed and "没浏览器" in r.text and "反引号" in r.text
