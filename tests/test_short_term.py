"""memory/short_term.py：最近 N 轮最终问答的短期缓冲。"""

from __future__ import annotations

import pytest

from memory.short_term import ShortTermMemory


def test_add_turn_and_messages_shape():
    memory = ShortTermMemory(max_turns=3)
    assert memory.add_turn("你好", "你好，有什么可以帮你？") is True
    assert len(memory) == 1
    assert memory.messages() == [
        {"role": "user", "content": "你好"},
        {"role": "assistant", "content": "你好，有什么可以帮你？"},
    ]
    assert memory.history() == memory.messages()


def test_blank_turns_are_ignored():
    memory = ShortTermMemory()
    assert memory.add_turn("   ", "答") is False
    assert memory.add_turn("问", "\n") is False
    assert memory.messages() == [] and len(memory) == 0


def test_only_latest_max_turns_are_kept():
    memory = ShortTermMemory(max_turns=2)
    memory.add_turn("q1", "a1")
    memory.add_turn("q2", "a2")
    memory.add_turn("q3", "a3")

    assert len(memory) == 2
    assert memory.messages() == [
        {"role": "user", "content": "q2"},
        {"role": "assistant", "content": "a2"},
        {"role": "user", "content": "q3"},
        {"role": "assistant", "content": "a3"},
    ]


def test_messages_returns_independent_snapshot_and_clear_works():
    memory = ShortTermMemory()
    memory.add_turn("q", "a")
    snapshot = memory.messages()
    snapshot[0]["content"] = "被篡改"
    snapshot.append({"role": "user", "content": "伪消息"})
    assert memory.messages() == [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": "a"},
    ]

    memory.clear()
    assert len(memory) == 0 and memory.messages() == []


def test_invalid_max_turns_is_rejected():
    with pytest.raises(ValueError):
        ShortTermMemory(max_turns=0)
