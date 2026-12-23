"""Agent 循环的防护层：步数熔断 + 重复调用检测。

对应指导书 3.4「三层防护 + 一条铁律」与第 2 周的 Guard 参考实现。
第三层「不可逆操作二次确认」**不在这里**——它要回调 ``confirm(tool_name, args)``、
要在主线程弹窗、还可能等 60 秒，属于 ``agent/loop.py`` 里 ``_handle`` 的职责。
本模块只做「纯判断」：不执行工具、不调模型、不 import Qt、不写文件，所以能离线单测。

设计要点（面试可讲）：
- ``Guard.check`` 是纯函数式判定：输入 =（已消耗的尝试次数、本次 tool_call、历史 Step 列表），
  输出 = ``None`` 放行，或一段拦截文字。拦截文字会被原样回填给模型，所以要写给模型看：
  既说清为什么被拦，也说清下一步该怎么办。
- **签名必须与 trace 同源**：直接复用 ``agent.trace.make_signature``，不在本文件再写一套
  ``json.dumps(sort_keys=True)``。否则「进 trace 的签名」和「拿来比对的签名」是两个口径，
  键序不同的同一次调用会被判成两次不同调用，重复检测就漏了。
- 只比「**最近 max_repeat 次全都等于本次签名**」，不是「历史上出现过就拦」：
  用户说「再帮我查一次襄阳天气」是合法重复；只有刚失败又原样重试才是死循环。
- ``attempts`` 是「**已经消耗掉的尝试次数**」：解析错 / 被拦 / 被拒 / 未知工具都算一次。
  所以熔断挡的是「无限次错误重试」，而不是「无限次成功调用」——这也要求循环层把
  所有分支都记进 trace，否则这里既数不到重复，也数不到次数。
"""

from __future__ import annotations

import json
from typing import Any, Mapping, Sequence

from agent.trace import Step, make_signature

__all__ = [
    "Guard",
    "call_signature",
    "DEFAULT_MAX_STEPS",
    "DEFAULT_MAX_REPEAT",
    "MSG_MAX_STEPS",
    "MSG_REPEAT",
]

DEFAULT_MAX_STEPS = 12
DEFAULT_MAX_REPEAT = 2

MSG_MAX_STEPS = "已达最大尝试次数 {max_steps}，任务中止。"
MSG_REPEAT = "连续重复相同调用，已中断。请换一种方式，或直接告知用户无法完成。"


def _arguments_of(call: Mapping[str, Any]) -> Any:
    """取出 tool_call 的 arguments，并把「解析不了」的情况折成一个稳定的比较值。

    规则（与指导书一致）：
    - ``None`` / 空串 / 纯空白  → 当成空参数 ``{}``（无参工具在 OpenAI 协议里常传 ``""``）；
    - 合法 JSON                 → 解析后的对象（后续交给 ``make_signature`` 归一化键序与空白）；
    - 解析失败                   → 退路：按去掉首尾空白的**原文**比较（原文相同才算同一次调用）。
    """
    function = call.get("function") or {}
    raw = function.get("arguments")
    if raw is None:
        return {}
    if isinstance(raw, str):
        if not raw.strip():
            return {}
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return raw.strip()
    return raw


def call_signature(call: Mapping[str, Any]) -> str:
    """从一个 OpenAI 风格 tool_call 算出签名，与 ``Step.signature`` 完全同源。

    loop 造 Step 时也应该用这个函数（而不是自己拼），这样「记下来的签名」和
    「Guard 拿来比对的签名」永远是同一套规则。

    结构非法（没有 function.name）时不抛异常：够不着名字就按空名字算，结构校验是
    loop 解析层的活儿，Guard 不替它报错。
    """
    function = call.get("function") or {}
    name = function.get("name") or ""
    return make_signature(name, _arguments_of(call))


class Guard:
    """步数熔断 + 重复调用检测。**无状态**：自己不记录任何东西，材料全靠入参传进来。

    无状态的好处：同一份 trace 重放能复现同样的判定；测试不需要重置任何计数器；
    循环层也不用担心「Guard 里的 attempts 和 trace 里的 Step 数对不上」。
    """

    __slots__ = ("max_steps", "max_repeat")

    def __init__(
        self,
        max_steps: int = DEFAULT_MAX_STEPS,
        max_repeat: int = DEFAULT_MAX_REPEAT,
    ) -> None:
        if max_steps < 1:
            raise ValueError(f"max_steps 必须 >= 1，当前是 {max_steps}")
        if max_repeat < 1:
            raise ValueError(f"max_repeat 必须 >= 1，当前是 {max_repeat}")
        self.max_steps = max_steps
        self.max_repeat = max_repeat

    def check(
        self,
        attempts: int,
        call: Mapping[str, Any],
        steps: Sequence[Step],
    ) -> str | None:
        """判定一次即将执行的工具调用：``None`` = 放行，字符串 = 拦截（文案直接回填给模型）。

        Args:
            attempts: **本次调用之前**已经消耗掉的尝试次数（含解析错/被拦/被拒/未知工具）。
                它还没把这次调用算进去，所以 ``attempts == max_steps`` 就说明额度已用完。
            call: OpenAI 风格的 tool_call 字典，形如
                ``{"id": "...", "type": "function", "function": {"name": "...", "arguments": "{...}"}}``。
            steps: 到目前为止的全部 Step（顺序即发生顺序），重复检测只看最后 ``max_repeat`` 条。

        判定顺序固定：先看额度（命中就返回，不再算签名），再看重复。
        """
        if attempts >= self.max_steps:
            return MSG_MAX_STEPS.format(max_steps=self.max_steps)

        signature = call_signature(call)
        recent = steps[-self.max_repeat :]
        if len(recent) == self.max_repeat and all(step.signature == signature for step in recent):
            return MSG_REPEAT

        return None