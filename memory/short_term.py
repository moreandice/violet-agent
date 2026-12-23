"""短期对话记忆：只保存最近若干轮「用户问题 → 最终答复」。

边界划清
--------
- 只存最终问答，不存中间 ``assistant(tool_calls)`` / ``tool`` 消息：工具往返只对当前
  任务有意义，跨任务回放既占上下文，也容易把过期的工具观察误导给模型。
- 只记录成功完成的任务；失败任务的半成品答复不进入历史（调用方按 ``result.ok`` 决定）。
- 默认保存最近 8 轮，与旧的 ``runtime.history[-8:]`` 行为习惯一致；本对象是新链路
  自己的状态，不再与旧链路的全局列表混用。
- 读写都加锁，`messages()` 返回快照，后台线程拿到后不会被主线程下一轮修改影响。
"""

from __future__ import annotations

import copy
import threading
from typing import Any

__all__ = ["DEFAULT_MAX_TURNS", "ShortTermMemory"]

DEFAULT_MAX_TURNS = 8


class ShortTermMemory:
    """内存中的最近 N 轮对话缓冲。"""

    def __init__(self, max_turns: int = DEFAULT_MAX_TURNS) -> None:
        if max_turns < 1:
            raise ValueError("max_turns 必须 >= 1")
        self._max_turns = int(max_turns)
        self._turns: list[tuple[str, str]] = []
        self._lock = threading.RLock()

    @property
    def max_turns(self) -> int:
        return self._max_turns

    def __len__(self) -> int:
        with self._lock:
            return len(self._turns)

    def add_turn(self, user: str, assistant: str) -> bool:
        """追加一轮；空白内容忽略。返回是否真的写入。"""
        user_text = str(user).strip()
        answer_text = str(assistant).strip()
        if not user_text or not answer_text:
            return False
        with self._lock:
            self._turns.append((user_text, answer_text))
            if len(self._turns) > self._max_turns:
                del self._turns[: len(self._turns) - self._max_turns]
        return True

    def messages(self) -> list[dict[str, Any]]:
        """返回可直接拼到消息列表的 user/assistant 快照（深拷贝、顺序由旧到新）。"""
        with self._lock:
            snapshot = list(self._turns)
        result: list[dict[str, Any]] = []
        for user, assistant in snapshot:
            result.append({"role": "user", "content": user})
            result.append({"role": "assistant", "content": assistant})
        return result

    def history(self) -> list[dict[str, Any]]:
        """`messages()` 的语义化别名，方便调用方表达“取历史”。"""
        return self.messages()

    def clear(self) -> None:
        with self._lock:
            self._turns.clear()

    def snapshot(self) -> list[dict[str, str]]:
        """调试用：返回 ``[{"user": ..., "assistant": ...}]`` 的纯数据快照。"""
        with self._lock:
            return [
                {"user": user, "assistant": assistant}
                for user, assistant in copy.deepcopy(self._turns)
            ]
