"""eval/mock_llm.py 的单元测试：响应形状、顺序回放、快照深拷贝、剧本放完的报错。"""

from __future__ import annotations

import json
import time

import pytest

from eval.mock_llm import (
    ScriptedLLM,
    ScriptedLLMError,
    reply,
    reply_text,
    reply_tool,
    tool_call,
)

MESSAGES = [{"role": "system", "content": "你是助手"}, {"role": "user", "content": "襄阳天气如何？"}]


# ------------------------------------------------------------------ 响应形状（必须与 llm/client.py 一致）


def test_chat_returns_the_same_four_keys_as_the_real_client():
    llm = ScriptedLLM([reply_text("你好")])
    resp = llm.chat(MESSAGES, tools=[])
    assert set(resp) == {"content", "tool_calls", "finish_reason", "usage"}
    assert resp["content"] == "你好"
    assert resp["tool_calls"] == []
    assert resp["finish_reason"] == "stop"
    assert resp["usage"] == {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}


def test_reply_tool_normalizes_into_openai_style_tool_call():
    llm = ScriptedLLM([reply_tool("get_weather", {"city": "襄阳"})])
    resp = llm.chat(MESSAGES, tools=None)
    assert resp["finish_reason"] == "tool_calls"
    assert len(resp["tool_calls"]) == 1

    call = resp["tool_calls"][0]
    assert call["id"] == "call_0_1"  # 第 0 回合第 1 个，自动编号、确定性
    assert call["type"] == "function"
    assert call["function"]["name"] == "get_weather"
    assert json.loads(call["function"]["arguments"]) == {"city": "襄阳"}
    assert "襄阳" in call["function"]["arguments"]  # ensure_ascii=False：日志里肉眼可读


def test_multiple_tool_calls_in_one_turn_get_distinct_ids():
    llm = ScriptedLLM(
        [reply(tool_calls=[tool_call("get_weather", {"city": "襄阳"}), tool_call("hot_news", {})])]
    )
    resp = llm.chat(MESSAGES)
    assert [c["function"]["name"] for c in resp["tool_calls"]] == ["get_weather", "hot_news"]
    assert [c["id"] for c in resp["tool_calls"]] == ["call_0_1", "call_0_2"]
    assert resp["tool_calls"][1]["function"]["arguments"] == "{}"


def test_explicit_call_id_and_raw_string_arguments_pass_through():
    """传 str 的 arguments 原样输出：这就是演「坏 JSON」「被截断的 JSON」「空串」的手段。"""
    broken = '{"path": "a.md", "content": "没写完'
    llm = ScriptedLLM([reply_tool("write_file", broken, call_id="call_x")])
    call = llm.chat(MESSAGES)["tool_calls"][0]
    assert call["id"] == "call_x"
    assert call["function"]["arguments"] == broken

    empty = ScriptedLLM([reply_tool("get_time", "")]).chat(MESSAGES)["tool_calls"][0]
    assert empty["function"]["arguments"] == ""


def test_finish_reason_and_usage_can_be_scripted():
    llm = ScriptedLLM(
        [
            reply(content='{"a": 1}', finish_reason="length", usage={"prompt_tokens": 120, "completion_tokens": 1500, "total_tokens": 1620}),
        ]
    )
    resp = llm.chat(MESSAGES)
    assert resp["finish_reason"] == "length"  # 演「输出被 max_tokens 截断」
    assert resp["usage"]["total_tokens"] == 1620


def test_string_shorthand_is_a_text_turn():
    llm = ScriptedLLM(["直接给结论"])
    assert llm.chat(MESSAGES)["content"] == "直接给结论"
    assert llm.remaining == 0


def test_empty_script_is_rejected():
    with pytest.raises(ValueError, match="剧本不能是空的"):
        ScriptedLLM([])


def test_tool_call_without_name_is_a_script_bug():
    with pytest.raises(ScriptedLLMError, match="function.name"):
        ScriptedLLM([reply(tool_calls=[{"function": {"arguments": "{}"}}])])


# ------------------------------------------------------------------ 顺序回放


def test_script_plays_in_order_and_counts_calls():
    llm = ScriptedLLM(
        [
            reply_tool("get_weather", {"city": "襄阳"}),
            reply_text("襄阳今天晴。"),
        ]
    )
    assert llm.remaining == 2
    first = llm.chat(MESSAGES, tools=[{"type": "function"}])
    assert first["finish_reason"] == "tool_calls"
    assert llm.remaining == 1
    second = llm.chat(MESSAGES + [{"role": "tool", "tool_call_id": "call_0_1", "content": "晴"}])
    assert second["content"] == "襄阳今天晴。"
    assert (llm.call_count, llm.remaining) == (2, 0)


def test_requests_record_messages_and_tools_exactly():
    tools = [{"type": "function", "function": {"name": "get_weather"}}]
    llm = ScriptedLLM([reply_text("ok"), reply_text("ok")])
    llm.chat(MESSAGES, tools=tools)
    assert llm.requests[0]["messages"] == MESSAGES
    assert llm.requests[0]["tools"] == tools

    llm.chat(MESSAGES)  # 第二回合没传 tools
    assert llm.requests[1]["tools"] is None


def test_requests_are_snapshots_not_live_references():
    """循环之后会继续往 messages 里 append；记录里必须保留「当时那一刻」的样子。"""
    llm = ScriptedLLM([reply_tool("get_weather", {"city": "襄阳"}), reply_text("晴")])
    messages = list(MESSAGES)
    llm.chat(messages, tools=None)
    messages.append({"role": "assistant", "content": "后来才加的"})
    assert len(llm.requests[0]["messages"]) == len(MESSAGES)
    assert "后来才加的" not in json.dumps(llm.requests[0], ensure_ascii=False)

    # chat 返回的响应也是副本：改它不会污染剧本里的原始数据
    llm.chat(messages, tools=None)
    llm.requests.clear()


def test_mutating_a_returned_response_does_not_corrupt_the_script():
    llm = ScriptedLLM([reply_tool("get_weather", {"city": "襄阳"})])
    resp = llm.chat(MESSAGES)
    resp["tool_calls"].clear()
    resp["content"] = "被测试改掉了"
    assert llm.remaining == 0  # 剧本本身不受影响

    probe = ScriptedLLM([reply_tool("get_weather", {"city": "襄阳"})])
    again = probe.chat(MESSAGES)
    assert len(again["tool_calls"]) == 1 and again["content"] == ""


# ------------------------------------------------------------------ 剧本放完


def test_running_out_of_script_raises_a_helpful_error():
    llm = ScriptedLLM([reply_text("只有一回合")])
    llm.chat(MESSAGES)
    with pytest.raises(ScriptedLLMError, match="剧本已放完"):
        llm.chat(MESSAGES + [{"role": "tool", "tool_call_id": "call_0_1", "content": "晴"}])

    message = str(pytest.raises(ScriptedLLMError, llm.chat, MESSAGES).value)
    assert "共 1 回合" in message and "第 3 次" in message
    assert "role='user'" in message  # 报错里带最后一条消息的角色，方便定位卡在哪
    assert llm.call_count == 3  # 失败的那次也算「发起过请求」，方便定位


# ------------------------------------------------------------------ 慢模型


def test_delay_actually_sleeps():
    llm = ScriptedLLM([reply(content="慢", delay=0.05), reply_text("快")])
    started = time.perf_counter()
    llm.chat(MESSAGES)
    assert time.perf_counter() - started >= 0.04