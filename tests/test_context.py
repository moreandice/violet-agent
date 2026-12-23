"""agent/context.py：预算估算与成组裁剪。"""

from __future__ import annotations

from agent.context import estimate_messages_tokens, estimate_tokens, trim_by_budget


def _call(call_id: str = "call_1") -> dict:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": "echo", "arguments": '{"text":"hi"}'},
    }


def test_empty_messages_return_empty_and_input_is_not_mutated():
    assert trim_by_budget([], budget=100) == []

    original = [
        {"role": "system", "content": "S"},
        {"role": "user", "content": "U"},
    ]
    result = trim_by_budget(original, budget=1000)
    assert result == original and result is not original
    result[0]["content"] = "changed"
    assert original[0]["content"] == "S"


def test_under_budget_keeps_all_messages_in_order():
    messages = [
        {"role": "system", "content": "S"},
        {"role": "user", "content": "上一问"},
        {"role": "assistant", "content": "上一答"},
        {"role": "user", "content": "当前任务"},
        {"role": "assistant", "content": "最终答复"},
    ]
    assert trim_by_budget(messages, budget=10_000) == messages


def test_system_and_current_task_are_always_pinned_even_with_zero_budget():
    messages = [
        {"role": "system", "content": "系统规则"},
        {"role": "user", "content": "旧问题"},
        {"role": "assistant", "content": "旧回答"},
        {"role": "user", "content": "现在的问题"},
        {"role": "assistant", "content": "", "tool_calls": [_call()]},
        {"role": "tool", "tool_call_id": "call_1", "content": "结果"},
    ]
    result = trim_by_budget(messages, budget=0)
    assert result == [
        {"role": "system", "content": "系统规则"},
        {"role": "user", "content": "现在的问题"},
    ]


def test_tool_group_is_never_split():
    messages = [
        {"role": "system", "content": "S"},
        {"role": "user", "content": "执行工具"},
        {"role": "assistant", "content": "", "tool_calls": [_call("c1"), _call("c2")]},
        {"role": "tool", "tool_call_id": "c1", "content": "一"},
        {"role": "tool", "tool_call_id": "c2", "content": "二"},
    ]
    pinned_cost = estimate_messages_tokens(messages[:2])
    group = messages[2:]
    group_cost = estimate_messages_tokens(group)

    # 预算够放 assistant 和第一条 tool，但不够放整组 → 必须整组舍弃
    partial_budget = pinned_cost + estimate_tokens(group[0]) + estimate_tokens(group[1])
    trimmed = trim_by_budget(messages, budget=partial_budget)
    assert trimmed == messages[:2]

    # 刚好够整组 → 全部保留，不能只剩一半
    full = trim_by_budget(messages, budget=pinned_cost + group_cost)
    assert full == messages


def test_backfills_newest_turn_first_and_keeps_user_assistant_pairs_atomic():
    system = {"role": "system", "content": "S"}
    old_turn = [
        {"role": "user", "content": "旧问题" * 20},
        {"role": "assistant", "content": "旧回答" * 20},
    ]
    recent_turn = [
        {"role": "user", "content": "最近问题" * 5},
        {"role": "assistant", "content": "最近回答" * 5},
    ]
    current = {"role": "user", "content": "当前任务"}
    messages = [system, *old_turn, *recent_turn, current]

    base = estimate_messages_tokens([system, current])
    recent_pair_cost = estimate_messages_tokens(recent_turn)
    budget = base + recent_pair_cost

    # 只够放最近完整一问一答；旧的一对整体丢弃，顺序仍是 旧→新
    trimmed = trim_by_budget(messages, budget=budget)
    assert trimmed == [system, *recent_turn, current]

    # 预算只够最近那对的一半时，user 和 assistant 都不能留
    half_budget = base + max(
        estimate_tokens(recent_turn[0]), estimate_tokens(recent_turn[1])
    )
    assert trim_by_budget(messages, budget=half_budget) == [system, current]


def test_new_tool_group_is_kept_while_old_history_is_dropped():
    messages = [
        {"role": "system", "content": "S"},
        {"role": "user", "content": "旧问题" * 100},
        {"role": "assistant", "content": "旧回答" * 100},
        {"role": "user", "content": "当前任务"},
        {"role": "assistant", "content": "", "tool_calls": [_call()]},
        {"role": "tool", "tool_call_id": "call_1", "content": "结果"},
    ]
    base = estimate_messages_tokens(messages[:1] + [messages[3]])
    tail = messages[4:]
    budget = base + estimate_messages_tokens(tail)

    trimmed = trim_by_budget(messages, budget=budget)
    assert trimmed == [messages[0], messages[3], *tail]


def test_estimate_tokens_is_positive_and_handles_unserializable_values():
    assert estimate_tokens({}) >= 1
    assert estimate_tokens({"role": "user", "content": object()}) >= 1
    assert estimate_messages_tokens([]) == 0
