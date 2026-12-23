"""memory/reflection.py：失败反思（LLM 自评）→ failure_case 表（不进提示词）。"""

from __future__ import annotations

import json

from agent.trace import AgentResult, Step
from eval.mock_llm import ScriptedLLM, reply_text
from memory.long_term import LongTermMemory
from memory.reflection import (
    REFLECTION_CATEGORIES,
    FailureReflector,
    ReflectionStore,
)


def failed_result(answer: str = "任务未完成", error: str = "步数熔断") -> AgentResult:
    trace = [
        Step(
            idx=0,
            tool="get_weather",
            args={"city": ""},
            status="error",
            result="[参数错误] city 不能为空",
        ),
        Step(
            idx=1,
            tool="get_weather",
            args={"city": ""},
            status="blocked",
            result="连续重复相同调用，已中断。",
        ),
    ]
    return AgentResult(
        answer=answer, ok=False, trace=trace, attempts=2, elapsed=0.3, error=error
    )


class BoomLLM:
    def chat(self, *args, **kwargs):
        raise RuntimeError("network down")


class BoomStore:
    def add(self, *args, **kwargs):
        raise RuntimeError("disk full")


# ------------------------------------------------------------------ ReflectionStore


def test_store_add_recent_count_and_category_counts(tmp_path):
    with ReflectionStore(tmp_path / "memory.db") as store:
        first = store.add("查天气", "wrong_args", "city 为空", attempts=2, steps="0. get_weather({}) → error")
        second = store.add("写周报", "missing_capability", "没有写文档工具")
        third = store.add("乱分类", "not_a_real_category", "??")

        assert (first, second, third) == (1, 2, 3)
        assert store.count() == 3

        rows = store.recent(limit=2)
        assert [r["id"] for r in rows] == [3, 2]  # 新的在前
        assert rows[0]["category"] == "other"  # 未知分类归 other
        assert store.recent(limit=10)[-1]["task"] == "查天气"

        assert store.category_counts() == {"wrong_args": 1, "missing_capability": 1, "other": 1}
        # 每条都带时间戳（UTC ISO）
        assert store.recent(limit=1)[0]["created_at"]

        store.clear()
        assert store.count() == 0 and store.recent() == []


def test_store_persists_across_connections(tmp_path):
    db = tmp_path / "memory.db"
    with ReflectionStore(db) as store:
        store.add("查天气", "wrong_args", "city 为空")
    with ReflectionStore(db) as reopened:
        assert reopened.count() == 1
        assert reopened.recent()[0]["task"] == "查天气"


# ------------------------------------------------------------------ FailureReflector


def test_reflect_parses_category_and_reason_and_writes_row(tmp_path):
    payload = {"category": "wrong_args", "reason": "city 为空就调用工具，应在 description 写明必填"}
    llm = ScriptedLLM([reply_text(json.dumps(payload, ensure_ascii=False))])
    with ReflectionStore(tmp_path / "memory.db") as store:
        reflection = FailureReflector(llm, store).reflect("查襄阳天气", failed_result())

        assert reflection is not None
        assert reflection.id == 1
        assert reflection.category == "wrong_args"
        assert reflection.label == "参数错误"
        assert "city 为空" in reflection.reason
        assert reflection.attempts == 2
        assert 'get_weather({"city":""}) → error' in reflection.steps
        assert reflection.to_dict()["label"] == "参数错误"

        assert store.count() == 1
        row = store.recent()[0]
        assert row["task"] == "查襄阳天气"
        assert row["category"] == "wrong_args"

        # 复盘请求：system 是复盘提示词，user 里有任务与轨迹，不带工具
        req = llm.requests[0]
        assert req["tools"] is None
        assert req["messages"][0]["role"] == "system"
        user = req["messages"][1]["content"]
        assert "【任务】查襄阳天气" in user
        assert "get_weather" in user and "error" in user and "blocked" in user


def test_reflect_skips_successful_results_without_calling_the_model(tmp_path):
    llm = ScriptedLLM([reply_text("不会被调用")])
    with ReflectionStore(tmp_path / "memory.db") as store:
        ok_result = AgentResult(answer="好了", ok=True, attempts=1)
        assert FailureReflector(llm, store).reflect("查天气", ok_result) is None
        assert llm.call_count == 0
        assert store.count() == 0


def test_reflect_accepts_json_wrapped_in_code_fence(tmp_path):
    content = '```json\n{"category": "missing_capability", "reason": "没有日历工具"}\n```'
    llm = ScriptedLLM([reply_text(content)])
    with ReflectionStore(tmp_path / "memory.db") as store:
        reflection = FailureReflector(llm, store).reflect("看下周日程", failed_result())
        assert reflection is not None
        assert reflection.category == "missing_capability"
        assert reflection.reason == "没有日历工具"


def test_reflect_falls_back_to_other_for_unknown_category_or_non_json(tmp_path):
    with ReflectionStore(tmp_path / "memory.db") as store:
        llm = ScriptedLLM(
            [
                reply_text('{"category": "made_up", "reason": "瞎编的分类"}'),
                reply_text("模型没按 JSON 输出，只是一段普通话"),
                reply_text("   "),
            ]
        )
        reflector = FailureReflector(llm, store)

        first = reflector.reflect("任务A", failed_result())
        assert first is not None and first.category == "other" and first.reason == "瞎编的分类"

        second = reflector.reflect("任务B", failed_result())
        assert second is not None and second.category == "other"
        assert "没按 JSON 输出" in second.reason

        third = reflector.reflect("任务C", failed_result())
        assert third is not None and third.category == "other"
        assert "没有返回反思内容" in third.reason

        assert set(store.category_counts()) == {"other"}
        assert store.count() == 3


def test_reflect_never_raises_when_llm_or_store_fails(tmp_path):
    with ReflectionStore(tmp_path / "memory.db") as store:
        assert FailureReflector(BoomLLM(), store).reflect("查天气", failed_result()) is None
        assert store.count() == 0

    assert FailureReflector(ScriptedLLM([reply_text("{}")]), BoomStore()).reflect(
        "查天气", failed_result()
    ) is None


def test_prompt_is_bounded_even_with_a_huge_task_and_trace(tmp_path):
    huge_trace = [
        Step(idx=i, tool="echo", args={"text": "x" * 500}, status="error", result="结" * 500)
        for i in range(5)
    ]
    result = AgentResult(answer="答" * 500, ok=False, trace=huge_trace, attempts=5, error="错" * 500)
    llm = ScriptedLLM([reply_text('{"category": "other", "reason": "太长"}')])
    with ReflectionStore(tmp_path / "memory.db") as store:
        FailureReflector(llm, store).reflect("任" * 2000, result)

    user = llm.requests[0]["messages"][1]["content"]
    assert "…" in user  # 被截断了
    assert len(user) <= 2000  # 有整段兜底上限（DEFAULT_MAX_PROMPT_CHARS），不会把 trace 原样塞进复盘请求


# ------------------------------------------------------------------ 纪律：失败案例不进提示词


def test_failure_cases_never_leak_into_build_context(tmp_path):
    db = tmp_path / "memory.db"
    with LongTermMemory(db) as memory, ReflectionStore(db) as store:
        store.add("襄阳天气怎么样", "wrong_args", "city 为空")
        assert memory.count() == 0
        assert memory.search("襄阳天气") == []
        assert memory.build_context("襄阳天气怎么样") == ""


def test_categories_are_a_closed_set_with_chinese_labels():
    assert set(REFLECTION_CATEGORIES) == {
        "bad_tool_description",
        "wrong_args",
        "missing_capability",
        "loop_or_limit",
        "other",
    }
    assert all(label for label in REFLECTION_CATEGORIES.values())
