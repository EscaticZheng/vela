from vela_core.llm import _strip_local


def test_bad_tool_args_sent_as_empty_object():
    bad = '{"path": "a.txt" "content": "x"'
    msgs = [{"role": "assistant", "content": None, "tool_calls": [
        {"id": "c1", "type": "function", "function": {"name": "write", "arguments": bad}},
        {"id": "c2", "type": "function", "function": {"name": "read", "arguments": '{"path": "b"}'}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "错误"}]
    out = _strip_local(msgs)
    assert out[0]["tool_calls"][0]["function"]["arguments"] == "{}"
    assert out[0]["tool_calls"][1]["function"]["arguments"] == '{"path": "b"}'
    assert msgs[0]["tool_calls"][0]["function"]["arguments"] == bad  # 本地历史不动
