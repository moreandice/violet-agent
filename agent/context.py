"""上下文预算管理：按估算 token 从最近消息向前回填，不拆散协议组。

为什么不能直接 ``messages[-N:]``
--------------------------------
ReAct 轨迹里，一条 ``assistant(tool_calls=...)`` 后面必须跟着它发起的所有
``tool`` 回复。只截一半会破坏 OpenAI 的 tool-call 协议，下一次请求直接 400。
因此这里以「组」为单位裁剪：

- ``assistant(tool_calls) + 紧随其后的全部 tool 消息`` 是不可拆的一组；
- 多轮对话中的 ``user + assistant`` 也成对保留，避免只留下回答却不知道问题；
- system 和当前任务（最后一条 user）永远保留；如果二者本身就超预算，也仍然返回，
  因为缺掉它们请求会失去约束或丢掉用户真正要问的事。

token 成本采用与指导书一致的粗估：``len(json.dumps(m, ensure_ascii=False)) // 2``。
不引入 tiktoken：它只用于决定裁剪顺序，不用于计费，零依赖且跨模型稳定。
"""

from __future__ import annotations

import json
from typing import Any, Mapping, Sequence

__all__ = [
    "DEFAULT_CONTEXT_BUDGET",
    "estimate_tokens",
    "estimate_messages_tokens",
    "trim_by_budget",
]

#: 单次模型请求的默认上下文预算（粗估 token）。system 与当前任务也计入其中。
DEFAULT_CONTEXT_BUDGET = 6000


def estimate_tokens(message: Mapping[str, Any]) -> int:
    """粗估一条消息的 token 数；无法 JSON 序列化时退化为 ``str``，永不抛异常。"""
    try:
        raw = json.dumps(message, ensure_ascii=False, default=str)
    except (TypeError, ValueError, RecursionError):
        raw = str(message)
    return max(1, len(raw) // 2)


def estimate_messages_tokens(messages: Sequence[Mapping[str, Any]]) -> int:
    """粗估一组消息的总 token 数。"""
    return sum(estimate_tokens(m) for m in messages)


def _group_messages(messages: Sequence[Mapping[str, Any]]) -> list[list[Mapping[str, Any]]]:
    """把消息切成不可拆的组。

    - 一个 user 后紧跟的 assistant（以及它若带 tool_calls 时的全部 tool 回复）成组；
    - 独立的 assistant(tool_calls) + 后续 tool 回复成组；
    - 其他零散消息各自成组，保证一条都不丢。
    """
    groups: list[list[Mapping[str, Any]]] = []
    i = 0
    total = len(messages)
    while i < total:
        current = messages[i]
        role = current.get("role")

        if role == "assistant" and current.get("tool_calls"):
            group = [current]
            i += 1
            while i < total and messages[i].get("role") == "tool":
                group.append(messages[i])
                i += 1
            groups.append(group)
            continue

        if role == "user":
            group = [current]
            i += 1
            if i < total and messages[i].get("role") == "assistant":
                assistant = messages[i]
                group.append(assistant)
                i += 1
                if assistant.get("tool_calls"):
                    while i < total and messages[i].get("role") == "tool":
                        group.append(messages[i])
                        i += 1
            groups.append(group)
            continue

        # 独立的 assistant 文本、孤立 tool 或其他消息：自身成组，不进一步拆分
        groups.append([current])
        i += 1
    return groups


def trim_by_budget(
    messages: Sequence[Mapping[str, Any]],
    budget: int = DEFAULT_CONTEXT_BUDGET,
) -> list[dict[str, Any]]:
    """按预算保留 system、当前任务与最近若干完整消息组。

    参数:
        messages: OpenAI 风格消息列表，不要求是 dict 子类；函数不会修改入参。
        budget: 粗估 token 预算。预算很小时仍保证返回 system 与最后一条 user。

    返回:
        新的 list[dict]，元素是原消息的浅拷贝（只读使用；需要深拷贝时可自行处理）。
        当 ``messages`` 为空时返回空列表。
    """
    source = [dict(m) for m in messages]
    if not source:
        return []

    # system 固定在开头；即使输入里夹在中间，也归并到头部，避免破坏消息顺序。
    pinned_system = [m for m in source if m.get("role") == "system"]
    body = [m for m in source if m.get("role") != "system"]

    # 当前任务是最后一条 user；它之前是历史对话，之后是本轮工具调用轨迹。
    task_index = -1
    for idx in range(len(body) - 1, -1, -1):
        if body[idx].get("role") == "user":
            task_index = idx
            break

    if task_index < 0:
        history_groups: list[list[dict[str, Any]]] = []
        task_part: list[dict[str, Any]] = []
        tail_groups = _group_messages(body)
    else:
        history_groups = _group_messages(body[:task_index])
        task_part = [body[task_index]]
        tail_groups = _group_messages(body[task_index + 1 :])

    all_groups = history_groups + tail_groups
    used = estimate_messages_tokens(pinned_system) + estimate_messages_tokens(task_part)

    # 从最近向前回填；只要有一组放不下就停止，保证保留的是连续的新近上下文。
    kept_indices: list[int] = []
    for idx in range(len(all_groups) - 1, -1, -1):
        cost = estimate_messages_tokens(all_groups[idx])
        if used + cost > max(0, int(budget)):
            break
        used += cost
        kept_indices.append(idx)
    kept_indices.reverse()

    history_count = len(history_groups)
    kept_history = [
        m for idx in kept_indices if idx < history_count for m in all_groups[idx]
    ]
    kept_tail = [
        m for idx in kept_indices if idx >= history_count for m in all_groups[idx]
    ]
    return [
        *pinned_system,
        *kept_history,
        *task_part,
        *kept_tail,
    ]
