"""agent/guard.py 的单元测试：步数熔断、重复调用检测、签名与 trace 同源。

全部离线、纯内存：不需要网络、不需要 API Key、不 import PyQt。
"""

from __future__ import annotations

import pytest

from agent.guard import (
    DEFAULT_MAX_REPEAT,
    DEFAULT_MAX_STEPS,
    MSG_REPEAT,
    Guard,
    call_signature,
)
from agent.trace import Step, make_signature


def tool_call(name: str = "get_weather", arguments: str | None = '{"city": "襄阳"}') -> dict:
    """造一个 OpenAI 风格的 tool_call。"""
    return {
        "id": "call_1",
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }


def weather_step(idx: int, status: str = "ok", city: str = "襄阳") -> Step:
    """造一条「查过襄阳天气」的 Step，签名由 Step 自己按 trace 的规则生成。"""
    return Step(idx=idx, call_id=f"call_{idx}", tool="get_weather", args={"city": city}, status=status)  # type: ignore[arg-type]


# ------------------------------------------------------------------ 签名


def test_call_signature_is_identical_to_trace_signature():
    call = tool_call("get_weather", '{"city": "襄阳"}')
    assert call_signature(call) == make_signature("get_weather", {"city": "襄阳"})


def test_call_signature_ignores_key_order_and_whitespace():
    a = tool_call("read_file", '{"path": "notes.md", "start_line": 2}')
    b = tool_call("read_file", '{\n  "start_line":2,\n  "path":"notes.md"\n}')
    assert call_signature(a) == call_signature(b) == 'read_file|{"path":"notes.md","start_line":2}'


def test_empty_arguments_mean_empty_object():
    """无参工具在协议里常传 "" 或 None，必须与 args={} 生成的签名一致，否则重复检测对不上。"""
    for raw in ("", "   ", None):
        assert call_signature(tool_call("get_time", raw)) == make_signature("get_time", {})  # type: ignore[arg-type]
    assert call_signature(tool_call("get_time", "")) == Step(idx=0, tool="get_time").signature


def test_unparsable_arguments_fall_back_to_raw_text():
    """解析不了的按原文比较：原文相同 = 同一次调用，原文不同 = 不同调用。"""
    broken = tool_call("write_file", '{"path": "a.md", "content": "没写完')
    assert call_signature(broken) == make_signature("write_file", '{"path": "a.md", "content": "没写完')

    same = tool_call("write_file", '{"path": "a.md", "content": "没写完')
    other = tool_call("write_file", '{"path": "b.md", "content": "没写完')
    assert call_signature(broken) == call_signature(same)
    assert call_signature(broken) != call_signature(other)


def test_value_or_tool_change_is_a_different_signature():
    assert call_signature(tool_call("get_weather", '{"city": "襄阳"}')) != call_signature(
        tool_call("get_weather", '{"city": "武汉"}')
    )
    assert call_signature(tool_call("get_weather", '{"city": "襄阳"}')) != call_signature(
        tool_call("hot_news", '{"city": "襄阳"}')
    )


def test_call_signature_is_lenient_about_broken_structure():
    """结构不完整不抛异常（结构校验是循环层解析的活），但签名要稳定。"""
    assert call_signature({}) == call_signature({"function": {}}) == make_signature("", {})


# ------------------------------------------------------------------ 步数熔断


def test_defaults_match_the_spec():
    guard = Guard()
    assert (guard.max_steps, guard.max_repeat) == (DEFAULT_MAX_STEPS, DEFAULT_MAX_REPEAT) == (12, 2)


def test_allows_while_under_the_limit():
    guard = Guard(max_steps=3)
    for attempts in (0, 1, 2):  # 第 1、2、3 次尝试之前
        assert guard.check(attempts, tool_call(), []) is None


def test_blocks_at_exact_boundary():
    guard = Guard(max_steps=3)
    msg = guard.check(3, tool_call(), [])  # 已经消耗完 3 次尝试，第 4 次不再放行
    assert msg is not None
    assert "最大尝试次数" in msg and "3" in msg
    # 边界是 >= 而不是 > ：超限了当然也不放行
    assert guard.check(4, tool_call(), []) is not None


def test_default_limit_message_mentions_12():
    assert "12" in (Guard().check(DEFAULT_MAX_STEPS, tool_call(), []) or "")


def test_attempts_include_failed_attempts():
    """解析错 / 被拦 / 被拒 / 未知工具都算进 attempts —— 这里用「已经消耗 2 次」表示它们。"""
    guard = Guard(max_steps=2)
    history = [
        Step(idx=0, tool="get_weather", args={}, status="parse_error"),
        weather_step(1, status="blocked"),
    ]
    assert guard.check(2, tool_call("get_weather", '{"city": "武汉"}'), history) is not None


@pytest.mark.parametrize("bad", [0, -1])
def test_invalid_limits_are_rejected_at_construction(bad):
    with pytest.raises(ValueError, match="max_steps"):
        Guard(max_steps=bad)
    with pytest.raises(ValueError, match="max_repeat"):
        Guard(max_repeat=bad)


# ------------------------------------------------------------------ 重复调用检测


def test_one_prior_identical_attempt_is_still_allowed():
    """重试一次是合理的（模型纠正参数、网络抖动），第二次尝试必须放行。"""
    guard = Guard()
    assert guard.check(1, tool_call(), [weather_step(0)]) is None


def test_two_consecutive_identical_attempts_block_the_third():
    guard = Guard()
    steps = [weather_step(0), weather_step(1)]
    msg = guard.check(2, tool_call(), steps)
    assert msg == MSG_REPEAT
    assert "换一种方式" in msg  # 拦截文案是给模型看的：要说下一步怎么办


def test_repeat_detection_only_looks_at_the_last_two():
    guard = Guard()
    # 中间夹了一次别的调用 → 最近两次不是「全等」→ 不算死循环
    steps = [weather_step(0), weather_step(1, city="武汉"), weather_step(2)]
    assert guard.check(3, tool_call(), steps) is None
    # 只有一次是相同签名、另一次不同 → 同样不算
    steps = [weather_step(0, city="武汉"), weather_step(1)]
    assert guard.check(2, tool_call(), steps) is None


def test_failed_attempts_still_count_as_repeats():
    """所有尝试都进 trace 的意义：刚失败又原样重试，两次就得拦。"""
    guard = Guard()
    steps = [weather_step(0, status="error"), weather_step(1, status="error")]
    assert guard.check(2, tool_call(), steps) == MSG_REPEAT


def test_parse_error_attempts_sign_identically_to_guard():
    """解析失败的尝试用原文做签名；模型原样再吐一次同样的坏 JSON，也要被认出来。"""
    broken = '{"city": "襄阳",}'
    steps = [
        Step(idx=0, tool="get_weather", args={}, status="parse_error", signature=call_signature(tool_call("get_weather", broken))),
        Step(idx=1, tool="get_weather", args={}, status="parse_error", signature=call_signature(tool_call("get_weather", broken))),
    ]
    assert guard_blocked(tool_call("get_weather", broken), steps) is True
    assert guard_blocked(tool_call("get_weather", '{"city": "襄阳"}'), steps) is False


def test_repeat_detection_ignores_key_order():
    """键序不同但参数相同的两次调用，就是同一次调用。"""
    guard = Guard()
    steps = [
        Step(idx=0, tool="read_file", args={"path": "notes.md", "start_line": 2}),
        Step(idx=1, tool="read_file", args={"start_line": 2, "path": "notes.md"}),
    ]
    call = tool_call("read_file", '{"start_line": 2, "path": "notes.md"}')
    assert guard.check(2, call, steps) == MSG_REPEAT


def test_changing_an_argument_breaks_the_repeat_loop():
    guard = Guard()
    steps = [weather_step(0), weather_step(1)]
    assert guard.check(2, tool_call("get_weather", '{"city": "武汉"}'), steps) is None


def test_step_limit_is_checked_before_repeat():
    guard = Guard(max_steps=2)
    steps = [weather_step(0), weather_step(1)]
    msg = guard.check(2, tool_call(), steps)
    assert msg is not None and "最大尝试次数" in msg


def test_max_repeat_one_blocks_the_first_repeat():
    guard = Guard(max_repeat=1)
    steps = [weather_step(0)]
    assert guard.check(1, tool_call(), steps) == MSG_REPEAT


# ------------------------------------------------------------------ 无状态


def test_guard_is_stateless_and_repeatable():
    guard = Guard()
    steps = [weather_step(0), weather_step(1)]
    first = guard.check(2, tool_call(), steps)
    second = guard.check(2, tool_call(), steps)
    assert first == second == MSG_REPEAT
    # 判定完之后 steps 没被改动过（Guard 只读）
    assert len(steps) == 2


def guard_blocked(call: dict, steps: list[Step]) -> bool:
    """小工具：Guard 返回非空就表示拦了。"""
    return Guard().check(len(steps), call, steps) is not None