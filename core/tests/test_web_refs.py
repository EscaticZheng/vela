"""网页快照的 ref：没角色的可点元素也能点；压缩不丢文字；确认卡按真名判断。"""

from types import SimpleNamespace

from vela_core import aria
from vela_core.web_tools import _label, web_tools

# 典型富文本 Web 应用文件树无障碍快照样例
TREE = """- generic [active] [ref=e1]:
  - banner [ref=e2]:
    - button "新建工程" [ref=e16] [cursor=pointer]:
      - img [ref=e17]
  - textbox "搜索文件…" [ref=e157]: 从这里开始
  - generic [ref=e159] [cursor=pointer]:
    - generic [ref=e160]:
      - generic [ref=e161]:
        - img [ref=e162]
        - generic "从这里开始.md" [ref=e165]
      - generic [ref=e166]: by admin · 10/3 19:11
    - button "删除文件" [ref=e171] [cursor=pointer]:
      - img [ref=e172]
  - generic [ref=e200]: 活跃用户
  - generic [ref=e300] [cursor=pointer]:
    - generic [ref=e301]: 提交
"""


def test_clickable_div_keeps_ref_and_gets_a_name():
    out, names = aria.compact(TREE)
    assert "[ref=e159] [cursor=pointer]" in out  # 文件树那一行：不是控件但可点
    assert names["e159"] == "从这里开始.md"
    assert names["e171"] == "删除文件"


def test_compaction_drops_noise_but_keeps_text_and_shape():
    out, _ = aria.compact(TREE)
    assert "generic" not in out
    assert "[ref=e17]" not in out and "[ref=e166]" not in out  # 图标、正文叶子不要把手
    assert 'button "新建工程" [ref=e16]:' in out  # 真控件上的 cursor=pointer 是多余的
    for text in ("从这里开始", "by admin · 10/3 19:11", "活跃用户", "删除文件"):
        assert text in out
    assert len(out.splitlines()) == len(TREE.strip().splitlines())  # 一行不少，层级不动


def test_label_prefers_snapshot_name_over_model_name():
    svc = SimpleNamespace(ref_names={"e300": "提交"})
    assert _label({"ref": "e300", "name": "那个按钮"}, svc) == "提交"
    assert _label({"ref": "[ref=e300]"}, svc) == "提交"
    assert _label({"role": "button", "name": "查询"}, svc) == "查询"


def test_click_by_ref_still_asks_for_outward_actions():
    click = next(t for t in web_tools() if t.schema["function"]["name"] == "browser_click")
    ctx = SimpleNamespace(browser=SimpleNamespace(ref_names={"e300": "提交", "e159": "从这里开始.md"}, last_title="OA"))
    assert click.confirm({"ref": "e300", "name": "确定"}, ctx)  # 模型写成「确定」，真名是「提交」
    assert click.confirm({"ref": "e159"}, ctx) is None
    assert click.schema["function"]["parameters"]["required"] == []
