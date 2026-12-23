"""memory/long_term.py：SQLite 用户画像 + FTS5 成功经验库。"""

from __future__ import annotations

import threading

import pytest

from agent.trace import Step
from memory import long_term
from memory.long_term import MAX_CONTEXT_CHARS, LongTermMemory, bigrams


def ok_step(idx: int, tool: str, args: dict | None = None) -> Step:
    return Step(idx=idx, tool=tool, args=args or {}, status="ok", result="ok")


def two_step_trace() -> list[Step]:
    return [
        ok_step(0, "get_weather", {"city": "襄阳"}),
        ok_step(1, "format_answer", {"style": "short"}),
    ]


# ------------------------------------------------------------------ bigrams


def test_bigrams_splits_chinese_into_overlapping_pairs():
    assert bigrams("襄阳天气") == ["襄阳", "阳天", "天气"]
    assert bigrams("晴") == ["晴"]  # 单字不丢
    assert bigrams("") == [] and bigrams("   ，。!") == []


def test_bigrams_keeps_ascii_words_and_mixes_with_chinese():
    tokens = bigrams("读取 Report.pdf 与 read_file")
    assert "读取" in tokens and "report.pdf" in tokens and "read_file" in tokens
    assert all(t == t.lower() for t in tokens)


# ------------------------------------------------------------------ 经验库：写 / 查


def test_remember_then_search_chinese_task_hits(tmp_path):
    mem = LongTermMemory(tmp_path / "memory.db")
    try:
        assert mem.remember("查一下襄阳今天的天气", two_step_trace(), True) is True
        assert mem.count() == 1

        hits = mem.search("襄阳天气怎么样")
        assert len(hits) == 1
        hit = hits[0]
        assert hit["task"] == "查一下襄阳今天的天气"  # 返回的是 task_raw 原文，不是 bigram 串
        assert hit["steps"] == (
            'get_weather({"city":"襄阳"}) -> format_answer({"style":"short"})'
        )
        assert hit["score"] < 0  # FTS5 的 bm25 是负值，越负越相关
    finally:
        mem.close()


def test_remember_only_accepts_successful_multi_step_tasks(tmp_path):
    mem = LongTermMemory(tmp_path / "memory.db")
    try:
        # 任务失败 → 不写
        assert mem.remember("查天气", two_step_trace(), False) is False
        # 只有 1 个成功步骤 → 不写
        assert mem.remember("查天气", [ok_step(0, "get_weather", {"city": "襄阳"})], True) is False
        # 两次尝试里只有 1 次成功（另一次是 error）→ 不算多步成功
        trace = [
            ok_step(0, "get_weather", {"city": "襄阳"}),
            Step(idx=1, tool="get_weather", args={"city": "襄阳"}, status="error", result="超时"),
        ]
        assert mem.remember("查天气", trace, True) is False
        # 空白任务 → 不写
        assert mem.remember("   ", two_step_trace(), True) is False
        assert mem.count() == 0
    finally:
        mem.close()


def test_remember_deduplicates_identical_task_and_steps(tmp_path):
    mem = LongTermMemory(tmp_path / "memory.db")
    try:
        assert mem.remember("查襄阳天气", two_step_trace(), True) is True
        assert mem.remember("查襄阳天气", two_step_trace(), True) is False
        assert mem.count() == 1
        # 同样的任务但步骤不同：算一条新经验
        other = [ok_step(0, "search_web", {"q": "襄阳天气"}), ok_step(1, "get_weather", {"city": "襄阳"})]
        assert mem.remember("查襄阳天气", other, True) is True
        assert mem.count() == 2
    finally:
        mem.close()


def test_error_steps_are_not_part_of_the_recorded_success_path(tmp_path):
    mem = LongTermMemory(tmp_path / "memory.db")
    try:
        trace = [
            Step(idx=0, tool="search_web", args={"q": "x"}, status="error", result="超时"),
            ok_step(1, "get_weather", {"city": "襄阳"}),
            ok_step(2, "format_answer", {"style": "short"}),
        ]
        assert mem.remember("查襄阳天气", trace, True) is True
        hit = mem.search("襄阳天气")[0]
        assert hit["steps"].startswith("get_weather(")
        assert "search_web" not in hit["steps"]
    finally:
        mem.close()


def test_search_returns_empty_when_no_token_matches(tmp_path):
    mem = LongTermMemory(tmp_path / "memory.db")
    try:
        mem.remember("查襄阳天气", two_step_trace(), True)
        assert mem.search("帮我写一首关于春天的诗") == []
        assert mem.search("") == []
        assert mem.search("   ") == []
        assert mem.search("襄阳天气", limit=0) == []
    finally:
        mem.close()


def test_search_orders_by_bm25_and_honours_limit(tmp_path):
    mem = LongTermMemory(tmp_path / "memory.db")
    try:
        mem.remember("打开文件并读取内容", [ok_step(0, "read_file", {"path": "a.txt"}), ok_step(1, "echo", {})], True)
        mem.remember("打开文件并统计行数", [ok_step(0, "read_file", {"path": "b.txt"}), ok_step(1, "count_lines", {})], True)
        hits = mem.search("打开文件", limit=2)
        assert len(hits) == 2
        assert [h["score"] for h in hits] == sorted(h["score"] for h in hits)  # 升序 = 越负越靠前
        assert len(mem.search("打开文件", limit=1)) == 1
    finally:
        mem.close()


def test_max_bm25_threshold_filters_out_everything_when_calibrated_too_strict(tmp_path):
    strict = LongTermMemory(tmp_path / "strict.db", max_bm25=-1e9)
    loose = LongTermMemory(tmp_path / "loose.db", max_bm25=0.0)
    try:
        for mem in (strict, loose):
            mem.remember("查襄阳天气", two_step_trace(), True)
        assert strict.search("襄阳天气") == []  # bm25 都在 -1e9 之上 → 全被过滤
        assert len(loose.search("襄阳天气")) == 1  # bm25 是负值，<= 0 全部保留
    finally:
        strict.close()
        loose.close()


def test_clear_experience_empties_only_the_experience_table(tmp_path):
    mem = LongTermMemory(tmp_path / "memory.db")
    try:
        mem.set_profile("称呼", "小明")
        mem.remember("查襄阳天气", two_step_trace(), True)
        mem.clear_experience()
        assert mem.count() == 0 and mem.search("襄阳天气") == []
        assert mem.get_profile("称呼") == "小明"
    finally:
        mem.close()


# ------------------------------------------------------------------ 用户画像


def test_profile_crud_and_persistence_across_connections(tmp_path):
    db = tmp_path / "memory.db"
    with LongTermMemory(db) as mem:
        mem.set_profile("称呼", "小明")
        mem.set_profile("常用目录", "D:/docs")
        mem.set_profile("称呼", "小明同学")  # 覆盖
        assert mem.get_profile("称呼") == "小明同学"
        assert mem.get_profile("不存在的键", "默认值") == "默认值"
        assert mem.profile() == {"称呼": "小明同学", "常用目录": "D:/docs"}

    # 重新打开同一个文件：画像还在（永久层）
    with LongTermMemory(db) as mem2:
        assert mem2.get_profile("称呼") == "小明同学"
        mem2.delete_profile("常用目录")
        assert mem2.profile() == {"称呼": "小明同学"}

    with pytest.raises(ValueError):
        LongTermMemory(db).set_profile("   ", "x")


# ------------------------------------------------------------------ build_context


def test_build_context_is_empty_without_profile_or_hit(tmp_path):
    with LongTermMemory(tmp_path / "memory.db") as mem:
        assert mem.build_context("随便问点什么") == ""
        assert mem.build_context("") == ""


def test_build_context_contains_profile_and_top1_experience(tmp_path):
    with LongTermMemory(tmp_path / "memory.db") as mem:
        mem.set_profile("称呼", "小明")
        mem.remember("查一下襄阳今天的天气", two_step_trace(), True)
        mem.remember("帮我写一首诗", [ok_step(0, "poem", {}), ok_step(1, "save", {})], True)

        ctx = mem.build_context("襄阳天气怎么样")
        assert "【用户画像】" in ctx and "称呼=小明" in ctx
        assert "历史任务：查一下襄阳今天的天气" in ctx
        assert "get_weather" in ctx and "format_answer" in ctx
        assert "帮我写一首诗" not in ctx  # 只注入 top1


def test_build_context_is_truncated_to_a_fixed_budget(tmp_path):
    with LongTermMemory(tmp_path / "memory.db") as mem:
        mem.set_profile("称呼", "很长的名字" * 200)
        ctx = mem.build_context("你好")
        assert 0 < len(ctx) <= MAX_CONTEXT_CHARS
        assert ctx.endswith("…")
    assert long_term.MAX_CONTEXT_CHARS == MAX_CONTEXT_CHARS


# ------------------------------------------------------------------ 线程安全


def test_concurrent_remember_and_search_do_not_raise(tmp_path):
    mem = LongTermMemory(tmp_path / "memory.db")
    errors: list[BaseException] = []

    def writer(i: int) -> None:
        try:
            for j in range(5):
                mem.remember(f"任务{i}-{j} 查襄阳天气", two_step_trace(), True)
        except BaseException as err:  # pragma: no cover - 失败时才走到
            errors.append(err)

    def reader() -> None:
        try:
            for _ in range(20):
                mem.search("襄阳天气", limit=3)
                mem.build_context("襄阳天气")
        except BaseException as err:  # pragma: no cover
            errors.append(err)

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(3)]
    threads += [threading.Thread(target=reader) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    try:
        assert errors == []
        assert mem.count() == 15
    finally:
        mem.close()
