"""记忆层。

当前实现：
    short_term.py  最近 N 轮最终问答的短期对话记忆（会话内 list + trim_by_budget）
    long_term.py   SQLite 用户画像 + FTS5 成功经验库（bigram + bm25）
    reflection.py  失败反思：LLM 自评原因写入 failure_case 表（只用于改描述/评测，不进提示词）
    embeddings.py  可选向量召回后端接口（默认 NullEmbeddings，不启用）
"""

from memory.embeddings import EmbeddingHit, NullEmbeddings, VectorBackend, cosine_similarity
from memory.long_term import DEFAULT_DB_PATH, MIN_OK_STEPS, LongTermMemory, bigrams
from memory.reflection import (
    REFLECTION_CATEGORIES,
    FailureReflector,
    Reflection,
    ReflectionStore,
)
from memory.short_term import DEFAULT_MAX_TURNS, ShortTermMemory

__all__ = [
    "DEFAULT_MAX_TURNS",
    "ShortTermMemory",
    "DEFAULT_DB_PATH",
    "MIN_OK_STEPS",
    "LongTermMemory",
    "bigrams",
    "REFLECTION_CATEGORIES",
    "Reflection",
    "ReflectionStore",
    "FailureReflector",
    "EmbeddingHit",
    "VectorBackend",
    "NullEmbeddings",
    "cosine_similarity",
]
