"""泛用：不预设客户有信息科，不拿「单位电脑」拒绝用户；网页下载落到下载文件夹、重名不覆盖。"""
from pathlib import Path

from vela_core import prompts
from vela_core.browser import _unique

ROOT = Path(__file__).resolve().parents[2]


def test_no_it_department_assumed():
    files = [ROOT / "core/vela_core/prompts.py", ROOT / "core/vela_core/llm.py", ROOT / "app/renderer/index.html"]
    for f in files:
        assert "信息科" not in f.read_text(encoding="utf-8"), f


def test_prompt_does_not_license_refusal():
    for desktop in (False, True):
        s = prompts.system(desktop)
        assert "不要拿「单位电脑」" in s
        assert "下载可以" in s and "「下载」文件夹" in s
    assert "这台电脑是" in prompts.dynamic_context(prompts.Scope())


def test_unique_download_name(tmp_path):
    p = tmp_path / "a.dmg"
    assert _unique(p) == p
    p.write_text("x")
    assert _unique(p).name == "a (1).dmg"


def test_base_url_typed_by_hand_is_normalized():
    from vela_core.config import normalize_base_url as n
    assert n(" 10.0.0.8:8000/v1/ ") == "http://10.0.0.8:8000/v1"
    assert n("https://x.cn/v1/chat/completions") == "https://x.cn/v1"
    assert n("HTTPS://x.cn") == "HTTPS://x.cn"
    assert n("") == ""


def test_search_ignores_usage_numbers(tmp_path):
    from vela_core.store import Store
    st = Store(tmp_path / "db.sqlite")
    sid = st.create_session()["id"]
    t = st.create_turn(sid, "打开知乎", "")
    st.finish_turn(t["id"], display={"text": "好的", "usage": {"prompt": 10512}}, changes={}, status="done")
    assert st.search("105") == []
    assert [x["id"] for x in st.search("好的")] == [sid]
