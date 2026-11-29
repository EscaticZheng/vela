"""嵌入窗格交给用户：先断开 CDP、让外壳松开调试器重新载入（网页看得出调试器，爱企查会弹「请关闭浏览器调试窗口」），
交出去期间不重新连上；用户点「好了」后下次用到再连。"""
import pytest

from vela_core.browser import BrowserService, BrowserUnavailable


class FakePage:
    def __init__(self, url):
        self.url = url
        self.gone = []

    def is_closed(self):
        return False

    def goto(self, url, **_kw):
        self.gone.append(url)
        self.url = url


class FakeBrowser:
    def __init__(self, log):
        self.log = log

    def close(self):
        self.log.append("disconnect")


@pytest.fixture
def svc(tmp_path, monkeypatch):
    monkeypatch.setenv("VELA_PANE", "ws://127.0.0.1:1/tok")
    monkeypatch.delenv("VELA_BROWSER", raising=False)
    s = BrowserService(tmp_path / "profile", downloads_dir=tmp_path)
    s.log = []
    s._browser = FakeBrowser(s.log)
    s._ctx = object()
    s._page = FakePage("https://aiqicha.baidu.com/s?q=x")
    s._pane_get = lambda path, data=None: s.log.append(path) or {}
    yield s
    s._browser = s._ctx = None
    s._ex.shutdown(wait=False)


def test_release_after_disconnect(svc):
    url = svc.handoff_start("")
    assert url == "https://aiqicha.baidu.com/s?q=x"
    assert svc.log == ["disconnect", "release"]  # 先断开自己这头，再让外壳松开调试器、重新载入
    assert svc._browser is None and svc._ctx is None and svc._page is None
    assert svc.handoff_open()


def test_goto_requested_url_before_release(svc):
    page = svc._page
    assert svc.handoff_start("https://aiqicha.baidu.com/login") == "https://aiqicha.baidu.com/login"
    assert page.gone == ["https://aiqicha.baidu.com/login"] and svc.log == ["disconnect", "release"]


def test_no_reconnect_while_handed_off(svc):
    svc.handoff_start("")
    with pytest.raises(BrowserUnavailable):
        svc._ensure()  # 一连调试器又挂回去了
    svc.handoff_end()
    assert not svc.handoff_open()
