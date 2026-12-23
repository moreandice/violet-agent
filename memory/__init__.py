"""记忆层。

当前实现：
    short_term.py  最近 N 轮最终问答的短期对话记忆（会话内 list + trim_by_budget）
    long_term.py   SQLite 用户画像 + FTS5 成功经验库（bigram + bm25）

后续计划：
    profile.py     用户偏好：称呼、常用目录、格式习惯（长期记忆已预留 user_profile 表）
"""

from memory.long_term import DEFAULT_DB_PATH, MIN_OK_STEPS, LongTermMemory, bigrams
from memory.short_term import DEFAULT_MAX_TURNS, ShortTermMemory

__all__ = [
    "DEFAULT_MAX_TURNS",
    "ShortTermMemory",
    "DEFAULT_DB_PATH",
    "MIN_OK_STEPS",
    "LongTermMemory",
    "bigrams",
]
