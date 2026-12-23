"""零网络的「剧本 LLM」：给 Agent 主循环做离线测试用。

为什么需要它
------------
``agent/loop.py`` 要对 10 条剧本全部通过才允许接真实模型（指导书 3.4 / 第 2 周验收）。
没有它，每写一行循环逻辑都要烧一次 API 额度、都要等网络，而且失败不可复现：
模型这次吐了个合法 JSON，下次吐了个坏 JSON，你根本分不清是循环的 bug 还是模型的抖动。

``ScriptedLLM`` 把「模型这一轮要说什么」提前写成列表（剧本），``chat()`` 每调一次
就按顺序放一条，返回结构与将来 ``llm/client.py`` 完全一致：

    {"content": str, "tool_calls": [...], "finish_reason": str, "usage": {...}}

所以循环层只依赖 ``chat(messages, tools=None) -> dict`` 这个鸭子类型：测试时塞 ScriptedLLM，
上线时塞真实 client，循环代码一行都不用改（依赖注入）。

设计要点（面试可讲）
--------------------
- **剧本放完还来要 = 失败，而且报错要会说话**：说明循环多调了一次模型、或者某个出口
  忘了提前 return。抛出 ``ScriptedLLMError`` 并告诉他剧本几条、第几次请求、最后一条
  消息是什么角色，比 IndexError 好查一百倍。
- **进出一律深拷贝**：``chat`` 记下的 messages 是当时那一刻的快照（否则循环之后往
  messages 里 append，你回看记录会发现「第 1 次请求里就已经有了第 3 轮的 tool 消息」）；
  返回的响应也是副本，测试里手改返回值不会污染剧本。
- **call_id 自动补**：没写 id 的 tool_call 按「第几回合_第几个」编成 ``call_0_1``，
  确定性、可断言；也可以显式传 ``call_id`` 演「id 对不上」的反例。
- 参数传 dict 自动 ``json.dumps``；传 str 原样输出——想演「坏 JSON / 被截断的 JSON」
  就传半截字符串，想演「arguments 是空串」就传 ``""``。
"""

from __future__ import annotations

import copy
import json
import time
from typing import Any, Mapping, Sequence

__all__ = [
    "ScriptedLLM",
    "ScriptedLLMError",
    "tool_call",
    "reply",
    "reply_text",
    "reply_tool",
]


class ScriptedLLMError(RuntimeError):
    """剧本放完了但循环还在要响应，或者剧本本身写错了。"""


# ------------------------------------------------------------------ 剧本构件


def tool_call(name: str, arguments: Any = None, *, call_id: str | None = None) -> dict[str, Any]:
    """造一个 OpenAI 风格的 tool_call（放进 ``reply(tool_calls=[...])`` 里）。

    ``arguments``:
      - ``dict`` / ``None`` → 自动序列化成 JSON 文本（``None`` 当空参数 ``{}``）；
      - ``str``              → **原样**当作文本，用来演坏 JSON、被截断的 JSON、空串。
    """
    if arguments is None:
        raw = "{}"
    elif isinstance(arguments, str):
        raw = arguments
    else:
        raw = json.dumps(arguments, ensure_ascii=False)

    call: dict[str, Any] = {"type": "function", "function": {"name": name, "arguments": raw}}
    if call_id is not None:
        call["id"] = call_id
    return call


def reply(
    content: str = "",
    tool_calls: Sequence[Mapping[str, Any]] | None = None,
    *,
    finish_reason: str | None = None,
    usage: Mapping[str, int] | None = None,
    delay: float = 0.0,
) -> dict[str, Any]:
    """造一回合模型回复。

    - ``finish_reason`` 不填就自动判：有 ``tool_calls`` → ``"tool_calls"``，否则 ``"stop"``；
      想演「输出被截断」就显式写 ``finish_reason="length"``。
    - ``usage`` 不填给全 0（循环 / trace 只做累加，不关心真实值）。
    - ``delay`` 让这一回合睡一会儿，用来演慢模型（接真的超时逻辑时才有用，单测别用大值）。
    """
    return {
        "content": content,
        "tool_calls": list(tool_calls or []),
        "finish_reason": finish_reason,
        "usage": dict(usage) if usage is not None else None,
        "delay": delay,
    }


def reply_text(content: str = "") -> dict[str, Any]:
    """最简单的「只用嘴回答」的一回合。"""
    return reply(content)


def reply_tool(name: str, arguments: Any = None, *, content: str = "", call_id: str | None = None) -> dict[str, Any]:
    """「调用一个工具」的一回合。``content`` 是同回合附带的说明文字（多数模型会带，也可以为空）。"""
    return reply(content, [tool_call(name, arguments, call_id=call_id)])


# ------------------------------------------------------------------ 剧本播放器

_ZERO_USAGE = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}


class ScriptedLLM:
    """按剧本逐回合回放假模型；接口与 ``llm/client.py`` 的 ``chat`` 一致。

    用法::

        llm = ScriptedLLM([
            reply_tool("get_weather", {"city": "襄阳"}),   # 第 1 次 chat：要求调工具
            reply_text("襄阳今天晴，不用带伞。"),            # 第 2 次 chat：给出最终答复
        ])
        resp = llm.chat(messages, tools=registry.schemas())
    """

    def __init__(self, script: Sequence[Mapping[str, Any] | str]) -> None:
        if not script:
            raise ValueError("剧本不能是空的：至少要有一回合")
        self._turns: list[dict[str, Any]] = [self._normalize(i, t) for i, t in enumerate(script)]
        self._cursor = 0
        #: 每一次 chat 的入参快照 ``{"messages": [...], "tools": ...}``，测试用来断言「喂给了模型什么」
        self.requests: list[dict[str, Any]] = []

    # -------------------------------------------------------------- 播放

    def chat(self, messages: Sequence[Mapping[str, Any]], tools: Sequence[Mapping[str, Any]] | None = None) -> dict[str, Any]:
        """回放下一回合。签名与真实 client 一致：``chat(messages, tools=None) -> dict``。"""
        snapshot = {
            "messages": copy.deepcopy(list(messages)),
            "tools": copy.deepcopy(list(tools)) if tools is not None else None,
        }
        self.requests.append(snapshot)

        if self._cursor >= len(self._turns):
            last_role = snapshot["messages"][-1].get("role") if snapshot["messages"] else "<空>"
            raise ScriptedLLMError(
                f"剧本已放完（共 {len(self._turns)} 回合），循环却发起了第 {len(self.requests)} 次 chat 请求。"
                f"通常是循环多要了一次响应，或某个出口忘了提前 return；最后一条消息的 role={last_role!r}。"
            )

        turn = self._turns[self._cursor]
        self._cursor += 1
        if turn["delay"]:
            time.sleep(turn["delay"])
        return copy.deepcopy(turn["response"])

    # -------------------------------------------------------------- 观察

    @property
    def remaining(self) -> int:
        """剧本还剩几回合没放（测试收尾时断言它 == 0：说明剧本与循环真正跑完的回合数对得上）。"""
        return len(self._turns) - self._cursor

    @property
    def call_count(self) -> int:
        """已经被调用了几次 chat。"""
        return len(self.requests)

    # -------------------------------------------------------------- 内部

    @staticmethod
    def _normalize(index: int, spec: Mapping[str, Any] | str) -> dict[str, Any]:
        """把 ``reply()`` 产物（或一行纯文本）整理成可直接 return 的完整响应。"""
        if isinstance(spec, str):
            spec = {"content": spec}
        if not isinstance(spec, Mapping):
            raise TypeError(f"剧本第 {index} 回合必须是 dict 或 str，收到 {type(spec).__name__}")

        calls: list[dict[str, Any]] = []
        for j, raw_call in enumerate(spec.get("tool_calls") or []):
            call = copy.deepcopy(dict(raw_call))
            function = dict(call.get("function") or {})
            if not isinstance(function.get("name"), str) or not function["name"]:
                raise ScriptedLLMError(f"剧本第 {index} 回合第 {j + 1} 个 tool_call 缺 function.name")
            arguments = function.get("arguments")
            if not isinstance(arguments, str):  # 有人直接塞了 dict / None 进来，补成 JSON 文本
                function["arguments"] = json.dumps(
                    arguments if arguments is not None else {}, ensure_ascii=False
                )
            call["function"] = function
            call.setdefault("type", "function")
            call.setdefault("id", f"call_{index}_{j + 1}")
            calls.append(call)

        content = spec.get("content") or ""
        finish_reason = spec.get("finish_reason") or ("tool_calls" if calls else "stop")
        usage = spec.get("usage")
        response = {
            "content": content,
            "tool_calls": calls,
            "finish_reason": finish_reason,
            "usage": copy.deepcopy(dict(usage)) if usage is not None else dict(_ZERO_USAGE),
        }
        return {"response": response, "delay": float(spec.get("delay") or 0.0)}