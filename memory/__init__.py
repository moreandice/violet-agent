"""记忆层。

当前实现（第 3 周第一步）：
    short_term.py  最近 N 轮最终问答的短期对话记忆

后续计划：
    long_term.py   SQLite FTS5 成功经验库
    profile.py     用户偏好：称呼、常用目录、格式习惯
"""

from memory.short_term import DEFAULT_MAX_TURNS, ShortTermMemory

__all__ = ["DEFAULT_MAX_TURNS", "ShortTermMemory"]
