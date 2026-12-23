"""可选向量召回后端接口（默认不启用）——对应指导书 3.6 / 第 5 周。

默认的经验召回走 FTS5（``memory/long_term.py``，零依赖、无命中就返回空）。
若要做「向量 vs FTS5」的对比实验，只需要实现本模块的 ``VectorBackend``
（``add`` / ``search`` 两个方法），再在长期记忆里换掉查询段——主循环一行不改。

为什么只留接口、默认不启用（面试可讲）
--------------------------------------
- 向量库（Chroma / FAISS / sqlite-vec）要装包、要下 embedding 模型，占 .venv 与磁盘；
- 向量检索「总能召回一条最相似的」，**距离阈值必须用实测数据标定**，拍脑袋设 0.8
  会把毫不相关的经验塞进 prompt；
- 所以抽象成后端接口，默认实现 ``NullEmbeddings`` 永远返回空：不标定就不注入。

接一个真实向量后端时要做的三件事：
1. 在 ``add(text, payload)`` 里对 ``text`` 做 embedding 后写入向量库；
2. 在 ``search(query, limit)`` 里对 ``query`` 做 embedding 后按距离取前 ``limit`` 条，
   **距离阈值（如 ``max_distance``）必须来自第 5/6 周的实测标定**，未标定则传 ``None``；
3. 把返回值统一成 ``EmbeddingHit``（``text`` / ``payload`` / ``score``，score 越大越相关）。
"""

from __future__ import annotations

import math
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Sequence

__all__ = ["EmbeddingHit", "VectorBackend", "NullEmbeddings", "cosine_similarity"]


@dataclass(frozen=True)
class EmbeddingHit:
    """一次向量召回的命中：``text`` 是被召回的原文，``payload`` 是附带数据（如工具步骤）。"""

    text: str
    payload: str = ""
    score: float = 0.0


class VectorBackend(ABC):
    """向量召回后端的最小协议：``add`` 写、``search`` 查。"""

    @abstractmethod
    def add(self, text: str, payload: str = "") -> None:
        """写入一条可被语义检索的记录。"""

    @abstractmethod
    def search(self, query: str, limit: int = 1) -> list[EmbeddingHit]:
        """按相似度返回最多 ``limit`` 条命中（score 越大越相关）；没有命中返回 ``[]``。"""

    def count(self) -> int:
        """已写入条数（诊断用；后端不统计时可保持默认 0）。"""
        return 0


class NullEmbeddings(VectorBackend):
    """默认后端：不启用向量召回——``add`` 是空操作，``search`` 永远返回 ``[]``。"""

    def add(self, text: str, payload: str = "") -> None:
        return None

    def search(self, query: str, limit: int = 1) -> list[EmbeddingHit]:
        return []


def cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    """余弦相似度 = dot(a, b) / (||a|| * ||b||)；任一向量为零向量时返回 0.0（不除零）。"""
    if len(a) != len(b):
        raise ValueError(f"向量维度不一致：{len(a)} != {len(b)}")
    dot = sum(float(x) * float(y) for x, y in zip(a, b))
    norm_a = math.sqrt(sum(float(x) * float(x) for x in a))
    norm_b = math.sqrt(sum(float(y) * float(y) for y in b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)
