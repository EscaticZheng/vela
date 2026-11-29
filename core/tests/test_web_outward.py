import pytest

from vela_core.web_tools import is_outward


@pytest.mark.parametrize("name", ["提交审批", "提交", "保存", "删除", "批量删除", "确认提交", "发送", "同意", "驳回", "Submit"])
def test_outward_actions_ask(name):
    assert is_outward(name)


@pytest.mark.parametrize("name", ["审批查询", "我的审批", "通讯录", "请假申请", "查看详情", "删除记录查询", "保存的草稿列表",
                                  "审核中心", "确定", "下一页", ""])
def test_navigation_does_not_ask(name):
    assert not is_outward(name)
