"""memory/embeddings.py：可选向量召回后端接口（默认 NullEmbeddings，不启用、不标定不注入）。"""

from __future__ import annotations

import pytest

from memory.embeddings import (
    EmbeddingHit,
    NullEmbeddings,
    VectorBackend,
    cosine_similarity,
)


# ------------------------------------------------------------------ NullEmbeddings

def test_null_embeddings_is_a_noop_backend():
    backend = NullEmbeddings()
    assert isinstance(backend, VectorBackend)
    assert backend.add("查襄阳天气", "get_weather(city=襄阳)") is None  # 存了也不生效
    assert backend.search("今天襄阳热吗", limit=5) == []  # 永远召不回任何东西
    assert backend.count() == 0


def test_memory_package_reexports_the_embedding_api():
    import memory

    assert memory.NullEmbeddings is NullEmbeddings
    assert memory.VectorBackend is VectorBackend
    assert memory.EmbeddingHit is EmbeddingHit
    assert memory.cosine_similarity is cosine_similarity


# ------------------------------------------------------------------ VectorBackend 协议

def test_vector_backend_is_abstract_and_cannot_be_instantiated():
    with pytest.raises(TypeError):
        VectorBackend()  # type: ignore[abstract]


def test_subclass_missing_search_still_cannot_be_instantiated():
    class OnlyAdd(VectorBackend):
        def add(self, text, payload=""):
            return None

    with pytest.raises(TypeError):
        OnlyAdd()  # type: ignore[abstract]


def test_count_defaults_to_zero_when_a_backend_does_not_track_it():
    class Minimal(VectorBackend):
        def add(self, text, payload=""):
            return None

        def search(self, query, limit=1):
            return []

    assert Minimal().count() == 0


# ------------------------------------------------------------------ cosine_similarity

def test_cosine_similarity_same_orthogonal_and_opposite():
    assert cosine_similarity([1.0, 2.0, 3.0], [1.0, 2.0, 3.0]) == pytest.approx(1.0)
    assert cosine_similarity([1.0, 0.0], [0.0, 1.0]) == pytest.approx(0.0)
    assert cosine_similarity([1.0, 2.0], [-1.0, -2.0]) == pytest.approx(-1.0)
    # 只看夹角不看长度：同方向、长度不同，相似度仍是 1
    assert cosine_similarity([1.0, 1.0], [2.0, 2.0]) == pytest.approx(1.0)


def test_cosine_similarity_zero_vector_returns_zero_instead_of_dividing_by_zero():
    assert cosine_similarity([0.0, 0.0], [1.0, 2.0]) == 0.0
    assert cosine_similarity([1.0, 2.0], [0.0, 0.0]) == 0.0
    assert cosine_similarity([], []) == 0.0


def test_cosine_similarity_rejects_mismatched_dimensions():
    with pytest.raises(ValueError):
        cosine_similarity([1.0, 2.0], [1.0, 2.0, 3.0])


# ------------------------------------------------------------------ EmbeddingHit

def test_embedding_hit_defaults_and_is_frozen():
    hit = EmbeddingHit("原文")
    assert (hit.text, hit.payload, hit.score) == ("原文", "", 0.0)
    with pytest.raises(AttributeError):
        hit.text = "改不了"  # frozen dataclass


def test_embedding_hit_carries_text_payload_and_score():
    hit = EmbeddingHit(text="襄阳今天晴", payload="get_weather(city=襄阳)", score=0.92)
    assert hit.text == "襄阳今天晴"
    assert hit.payload == "get_weather(city=襄阳)"
    assert hit.score == pytest.approx(0.92)


# ------------------------------------------------------------------ 自定义后端（演示真实接入）

class ToyHashEmbeddings(VectorBackend):
    """玩具后端：把字符映射到 16 维计数向量。用来证明「换后端只改这一个类」。"""

    def __init__(self) -> None:
        self._rows: list[tuple[str, str, list[float]]] = []

    @staticmethod
    def _embed(text: str) -> list[float]:
        vec = [0.0] * 16
        for ch in text:
            vec[ord(ch) % 16] += 1.0
        return vec

    def add(self, text: str, payload: str = "") -> None:
        self._rows.append((text, payload, self._embed(text)))

    def search(self, query: str, limit: int = 1) -> list[EmbeddingHit]:
        q = self._embed(query)
        hits = [
            EmbeddingHit(text=text, payload=payload, score=cosine_similarity(q, vec))
            for text, payload, vec in self._rows
        ]
        hits.sort(key=lambda h: h.score, reverse=True)
        return hits[:limit]

    def count(self) -> int:
        return len(self._rows)


def test_a_custom_backend_plugs_in_behind_the_same_interface():
    backend: VectorBackend = ToyHashEmbeddings()
    backend.add("襄阳今天天气晴朗", payload="get_weather(city=襄阳) → ok：晴")
    backend.add("帮我写一份周报", payload="write_file(path=周报.md) → ok")

    assert backend.count() == 2

    hits = backend.search("襄阳今天天气晴朗", limit=2)
    assert len(hits) == 2  # limit 生效
    assert hits[0].text == "襄阳今天天气晴朗"
    assert hits[0].score == pytest.approx(1.0)  # 和自己比，夹角为 0
    assert hits[0].payload.startswith("get_weather")
    assert hits[0].score >= hits[1].score  # 按 score 从大到小

    assert len(backend.search("任意问题", limit=1)) == 1  # 只要前 1 条
    assert backend.search("任意问题", limit=0) == []  # limit=0 就是不取
    assert ToyHashEmbeddings().search("任何话") == []  # 空库不凭空编造命中
