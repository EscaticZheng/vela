"""收口对账：只拦几条硬冲突，正常收尾一律放行。"""
from vela_core import agent
from vela_core.closing import Call, check
from vela_core.llm import StepResult

from test_agent_loop import call, run

W_OK = Call("write_file", "write", "/d/a.xlsx", True)
W_BAD = Call("write_file", "write", "/d/a.xlsx", False)
R = Call("read_file", "read", "/d/a.xlsx", True)


def c(text, calls=(), user="帮我整理一下"):
    return check(last_content=text, calls=list(calls), user_text=user)


def test_normal_endings_pass():
    assert c("已保存到 汇总.xlsx，共 12 行。", [W_OK]) is None
    assert c("这份表格一共 3 张表，主要是销售数据。", [R]) is None  # 只读任务，没说做了什么
    assert c("已完成分析：A 部门最多。", [R]) is None  # 「完成分析」不是改动类的说法
    assert c("你好！有什么可以帮你？", []) is None
    assert c("", []) is None  # 一个字没说也没调工具：催也没用


def test_empty_reply_after_work():
    assert "没有给用户任何回复" in c("", [W_OK])


def test_trailing_colon():
    assert "停在" in c("我看完了，现在开始逐个修改：", [R])
    assert c("步骤如下：\n1. 打开文件\n2. 点保存", [R]) is None  # 冒号后面有内容


def test_claim_without_any_side_effect():
    assert "没有成功执行" in c("已帮你保存到桌面。", [R])
    assert c("已帮你保存到桌面。", [R], user="刚才那份保存了吗？") is None  # 问以前的事
    assert c("文件里写着「已提交审批」。", [R]) is None  # 引号里是原文
    assert c("```\n已删除 3 个文件\n```\n这是命令的输出。", [R]) is None


def test_claim_with_unresolved_failure():
    assert "a.xlsx" in c("全部改好了。", [W_OK, W_BAD])
    assert c("全部改好了。", [W_BAD, W_OK]) is None  # 后来同一个文件写成功了
    assert c("改好了，不过 a.xlsx 没能写入，文件被占用。", [W_BAD]) is None  # 已经交代
    run_bad = Call("run_command", "exec", "npm test", False)
    run_ok = Call("run_command", "exec", "npm test", True)
    assert "npm test" in c("已修复，搞定了。", [W_OK, run_bad])
    # 中途试探的命令失败、最后一次成功：不算
    assert c("已修复，搞定了。", [Call("run_command", "exec", "python --version", False), W_OK, run_ok]) is None
    # 被用户拒绝的不算失败
    assert c("已保存。", [W_OK, Call("write_file", "write", "/d/b.txt", False, denied=True)]) is None


def test_loop_nudges_once(tmp_path):
    d = tmp_path / "w"
    d.mkdir()
    script = [
        StepResult(tool_calls=[call("list_directory", {"path": str(d)})]),
        StepResult(content="已帮你保存好了。"),
        StepResult(content="还是已帮你保存好了。"),  # 第二次不再拦
    ]
    store, sid, events, llm = run(tmp_path, script, folder=d)
    assert any(e.get("kind") == "check" for e in events if e["type"] == "tool_start")
    last_req = llm.seen[-1]
    assert last_req[-1]["role"] == "user" and "核对结果" in last_req[-1]["content"]
    done = [e for e in events if e["type"] == "done"][0]
    assert done["display"]["text"] == "还是已帮你保存好了。"
    assert not llm.script


def test_claimed_calculation_after_every_script_failed():
    py_bad = Call("run_python", "write", "", False)
    py_ok = Call("run_python", "write", "", True)
    assert "run_python" in c("算好了，概率约 4.76%。", [R, py_bad, py_bad])
    assert c("算好了，概率约 4.76%。", [py_bad, py_ok]) is None  # 最后一次跑通了
    assert c("算好了，概率约 4.76%。", [R]) is None  # 没跑脚本：不在这里管


# ---- 改 Office 文件没写成 / 只写成一部分（11-06 27B 压测：find 多了空格，一处没改，界面「✓ 改了」、回复「改好了」）----

def _docx(path, text):
    import docx
    d = docx.Document()
    d.add_paragraph(text)
    d.save(path)


def test_partial_write_is_unresolved():
    part = Call("edit_docx", "write", "/d/a.docx", True, partial=True)
    assert "只改成了一部分" in c("已改好：第 22 条改成 15 天。", [part])
    assert c("已改好第 22 条；第 30 条没找到原文，没改成。", [part]) is None  # 回复里交代了
    full = Call("edit_docx", "write", "/d/a.docx", True)
    assert c("已改好。", [part, full]) is None  # 后来同一个文件完整改成了


def test_edit_docx_nothing_written_is_failure(tmp_path):
    from vela_core.tools import all_tools, ToolContext
    from vela_core.scope import Scope
    from vela_core.changes import TurnChanges
    p = tmp_path / "退货管理办法.docx"
    _docx(p, "第22条 退货期限为购买之日起7天内。")
    ctx = ToolContext(Scope(folders=[str(tmp_path)]), TurnChanges(tmp_path / "snap"))
    tool = all_tools(False, False)["edit_docx"]
    bad = tool.run({"path": str(p), "ops": [{"op": "replace_text", "find": "购买之日起 7 天内", "replace": "购买之日起 15 天内"}]}, ctx)
    assert bad.failed and "一处都没改成" in bad.text
    both = tool.run({"path": str(p), "ops": [{"op": "replace_text", "find": "7天内", "replace": "15天内"},
                                             {"op": "replace_text", "find": "不存在的话", "replace": "x"}]}, ctx)
    assert not both.failed and both.partial
    good = tool.run({"path": str(p), "ops": [{"op": "replace_text", "find": "15天内", "replace": "20天内"}]}, ctx)
    assert not good.failed and not good.partial


def test_claimed_edit_that_wrote_nothing_gets_checked(tmp_path):
    d = tmp_path / "w"
    d.mkdir()
    p = d / "退货管理办法.docx"
    _docx(p, "第22条 退货期限为购买之日起7天内。")
    script = [StepResult(tool_calls=[call("edit_docx", {"path": str(p), "ops": [
                  {"op": "replace_text", "find": "购买之日起 7 天内", "replace": "购买之日起 15 天内"}]})]),
              StepResult(content="改好了：第 22 条已改成 15 天。"),
              StepResult(content="刚才那处没改成：原文里没有带空格的「7 天」。")]
    store, sid, events, llm = run(tmp_path, script, folder=d, perm="auto")
    assert len(llm.seen) == 3
    assert "核对结果" in llm.seen[2][-1]["content"]
    steps = [e for e in events if e["type"] == "tool_end" and e["id"].startswith("c")]
    assert steps and steps[0]["ok"] is False  # 界面上不再是「✓ 改了」
