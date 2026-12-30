"""agent/loop.py 的剧本测试（零网络、零 API Key）。

对应指导书 3.4 的 10 条剧本：正常单步 / 多步 / 解析错 / 未知工具 / 重复调用 /
被拦截 / 被拒绝 / 超时 / 步数耗尽 / 空回复，外加回填协议、回调、落盘、用量等约定。
"""

from __future__ import annotations

import json
import threading
import time

import pytest
from pydantic import BaseModel

from agent.context import estimate_messages_tokens
from agent.guard import MSG_MAX_STEPS, MSG_REPEAT, Guard
from agent.loop import (
    EMPTY_REPLY_TEXT,
    LLM_ERROR_TEXT,
    MEMORY_SECTION_TITLE,
    REJECTED_TEXT,
    AgentLoop,
)
from agent.trace import AgentResult, JsonlTrace, Step
from memory.long_term import LongTermMemory
from memory.reflection import SYSTEM_PROMPT, FailureReflector, ReflectionStore
from eval.mock_llm import ScriptedLLM, reply, reply_text, reply_tool, tool_call
from tools.base import BaseTool, ToolResult
from tools.registry import ToolRegistry


# ------------------------------------------------------------------ 测试用假工具


class EchoArgs(BaseModel):
    text: str = ""


class EchoTool(BaseTool):
    name = "echo"
    description = "测试用回显工具：把 text 原样返回"
    args_schema = EchoArgs
    timeout = 5.0

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def run(self, text: str = "") -> ToolResult:
        self.calls.append({"text": text})
        return ToolResult(ok=True, output=f"echo:{text}")


class NoteArgs(BaseModel):
    note: str = ""


class WriteNoteTool(BaseTool):
    """L3：不可逆写操作，必须先经用户确认。"""

    name = "write_note"
    description = "测试用 L3 写入工具"
    args_schema = NoteArgs
    permission = "L3"
    timeout = 5.0

    def __init__(self) -> None:
        self.writes: list[dict] = []

    def run(self, note: str = "") -> ToolResult:
        self.writes.append({"note": note})
        return ToolResult(ok=True, output=f"已写入：{note}")


class NoticeNoteTool(BaseTool):
    """L2：可撤销写，执行前只告知、不弹确认。"""

    name = "notice_note"
    description = "测试用 L2 写入工具"
    args_schema = NoteArgs
    permission = "L2"
    timeout = 5.0

    def __init__(self) -> None:
        self.writes: list[dict] = []

    def run(self, note: str = "") -> ToolResult:
        self.writes.append({"note": note})
        return ToolResult(ok=True, output=f"已写入：{note}")


class ArtifactNoteTool(NoticeNoteTool):
    """执行成功时把产物路径填进 ToolResult.artifacts（模拟 write_file / document_writer）。"""

    name = "artifact_note"
    description = "测试用产出文件工具"

    def run(self, note: str = "") -> ToolResult:
        self.writes.append({"note": note})
        return ToolResult(
            ok=True,
            output="已生成文件",
            artifacts=[f"D:/out/{note or 'a'}.txt"],
        )


class SlowTool(BaseTool):
    """会挂住的工具：safe_run 的 timeout=0.05 到点必须强制返回。"""

    name = "slow"
    description = "测试用慢工具"
    args_schema = EchoArgs
    timeout = 0.05

    def run(self, text: str = "") -> ToolResult:
        time.sleep(0.4)
        return ToolResult(ok=True, output="睡醒了")


def make_registry(*tools: BaseTool) -> ToolRegistry:
    registry = ToolRegistry()
    for tool in tools or (EchoTool(),):
        registry.register(tool)
    return registry


def make_loop(script, *tools: BaseTool, **kwargs):
    llm = ScriptedLLM(script)
    registry = make_registry(*tools)
    return AgentLoop(llm, registry, **kwargs), llm, registry


# ================================================================== 1. 正常单步


def test_script01_single_tool_call_then_final_answer():
    loop, llm, _ = make_loop([reply_tool("echo", {"text": "hi"}), reply_text("结果是 echo:hi")])
    res = loop.run("跑一下 echo")

    assert res.ok is True and res.answer == "结果是 echo:hi"
    assert res.error == ""
    assert res.attempts == 1 == len(res.trace)

    step = res.trace[0]
    assert (step.idx, step.call_id, step.tool, step.status) == (0, "call_0_1", "echo", "ok")
    assert step.args == {"text": "hi"}
    assert step.output == "echo:hi" and step.result == "echo:hi"
    assert step.signature == 'echo|{"text":"hi"}'
    assert step.elapsed >= 0

    # 第二次请求的历史：user → assistant(带 tool_calls) → tool（id 严格一致）
    msgs = llm.requests[1]["messages"]
    assert [m["role"] for m in msgs] == ["user", "assistant", "tool"]
    assert msgs[0] == {"role": "user", "content": "跑一下 echo"}
    assert msgs[1]["content"] == ""
    assert msgs[1]["tool_calls"][0]["id"] == "call_0_1"
    assert msgs[1]["tool_calls"][0]["function"]["name"] == "echo"
    assert msgs[2] == {"role": "tool", "tool_call_id": "call_0_1", "content": "echo:hi"}

    assert (llm.call_count, llm.remaining) == (2, 0)


# ================================================================== 2. 多步


def test_script02_multi_step_chain():
    loop, llm, _ = make_loop(
        [
            reply_tool("echo", {"text": "a"}),
            reply_tool("echo", {"text": "b"}),
            reply_text("两步都做完了"),
        ]
    )
    res = loop.run("链式两跳")

    assert res.ok is True and res.answer == "两步都做完了"
    assert res.attempts == 2
    assert [s.status for s in res.trace] == ["ok", "ok"]
    assert [s.idx for s in res.trace] == [0, 1]
    assert [s.call_id for s in res.trace] == ["call_0_1", "call_1_1"]
    assert [s.output for s in res.trace] == ["echo:a", "echo:b"]

    # 第 3 次请求把两条工具往返都带上了
    msgs = llm.requests[2]["messages"]
    assert [m["role"] for m in msgs] == ["user", "assistant", "tool", "assistant", "tool"]
    assert [m["tool_call_id"] for m in msgs if m["role"] == "tool"] == ["call_0_1", "call_1_1"]
    assert llm.call_count == 3 and llm.remaining == 0


def test_one_round_with_multiple_tool_calls_backfills_every_id_in_order():
    calls = [tool_call("echo", {"text": "a"}), tool_call("echo", {"text": "b"})]
    loop, llm, _ = make_loop([reply(tool_calls=calls), reply_text("一次调了两个")])
    res = loop.run("并行")

    assert res.ok is True and res.attempts == 2
    assert [s.call_id for s in res.trace] == ["call_0_1", "call_0_2"]
    assert [s.status for s in res.trace] == ["ok", "ok"]

    msgs = llm.requests[1]["messages"]
    assert [m["role"] for m in msgs] == ["user", "assistant", "tool", "tool"]
    assert [m["tool_call_id"] for m in msgs[2:]] == ["call_0_1", "call_0_2"]  # 顺序也不能乱
    assert [m["content"] for m in msgs[2:]] == ["echo:a", "echo:b"]


# ================================================================== 3. 解析错


def test_script03_broken_json_is_backfilled_with_the_same_call_id():
    loop, llm, _ = make_loop(
        [reply_tool("echo", '{"text": "hi"'), reply_text("抱歉，刚才参数没写完整。")]
    )
    res = loop.run("跑一下 echo")

    assert res.ok is True and res.answer == "抱歉，刚才参数没写完整。"
    assert res.attempts == 1  # 解析错也算一次尝试

    step = res.trace[0]
    assert step.status == "parse_error"
    assert step.call_id == "call_0_1" and step.args == {}
    assert step.result.startswith("[参数解析错误]") and "JSON 解析失败" in step.result
    assert "重新输出完整、合法的 JSON" in step.result
    assert "finish_reason=length" not in step.result  # 这一轮不是截断

    tool_msgs = [m for m in llm.requests[1]["messages"] if m["role"] == "tool"]
    assert [(m["tool_call_id"], m["content"]) for m in tool_msgs] == [("call_0_1", step.result)]
    assert llm.remaining == 0


def test_arguments_that_are_valid_json_but_not_an_object_are_parse_errors():
    loop, _, _ = make_loop([reply_tool("echo", "[1, 2]"), reply_text("收到")])
    res = loop.run("x")

    step = res.trace[0]
    assert step.status == "parse_error"
    assert "arguments 必须是 JSON 对象" in step.result and "list" in step.result


def test_truncated_output_gets_a_length_hint():
    script = [
        reply(content="", tool_calls=[tool_call("echo", '{"text": "hi')], finish_reason="length"),
        reply_text("重新来"),
    ]
    loop, llm, _ = make_loop(script)
    step = loop.run("x").trace[0]

    assert step.status == "parse_error"
    assert "finish_reason=length" in step.result and "被截断" in step.result
    assert llm.remaining == 0


# ================================================================== 4. 未知工具


def test_script04_unknown_tool_lists_available_names():
    loop, llm, _ = make_loop([reply_tool("ghost_tool", {}), reply_text("没有那个工具，换个办法。")])
    res = loop.run("用不存在的工具")

    assert res.ok is True and res.attempts == 1
    step = res.trace[0]
    assert step.status == "error" and step.args == {}
    assert step.tool == "ghost_tool" and step.call_id == "call_0_1"
    assert "[未知工具]" in step.result and "ghost_tool" in step.result
    assert "echo" in step.result  # 把可用的工具清单回给模型，它才知道往哪改

    # 真工具一次都没被执行
    echo = loop.registry.get("echo")
    assert echo.calls == []


# ================================================================== 5. 重复调用


def test_script05_repeating_the_same_call_twice_gets_blocked_on_the_third():
    loop, llm, _ = make_loop(
        [
            reply_tool("echo", {"text": "x"}),
            reply_tool("echo", {"text": "x"}),
            reply_tool("echo", {"text": "x"}),
            reply_text("换个方式完成了。"),
        ]
    )
    res = loop.run("一直重试同一个调用")

    assert res.ok is True and res.answer == "换个方式完成了。"
    assert res.attempts == 3
    assert [s.status for s in res.trace] == ["ok", "ok", "blocked"]

    blocked = res.trace[2]
    assert blocked.result == MSG_REPEAT and blocked.args == {}
    assert blocked.call_id == "call_2_1" and blocked.tool == "echo"

    # 被拦的调用没有真的执行；前两次各执行了一次
    assert loop.registry.get("echo").calls == [{"text": "x"}, {"text": "x"}]
    # 拦截文案回填给了模型（否则它不知道自己被拦、更不会换方式）
    tool_msgs = [m for m in llm.requests[3]["messages"] if m["role"] == "tool"]
    assert tool_msgs[-1] == {"role": "tool", "tool_call_id": "call_2_1", "content": MSG_REPEAT}
    assert llm.remaining == 0


# ================================================================== 6. 被拒绝（L3）


def test_script06_l3_tool_is_rejected_when_confirm_is_not_wired():
    note = WriteNoteTool()
    loop, llm, _ = make_loop(
        [reply_tool("write_note", {"note": "hi"}), reply_text("已取消，不写了。")], note
    )  # 故意不传 confirm → 默认拒绝（fail-safe）
    res = loop.run("写个备注")

    assert res.ok is True and res.answer == "已取消，不写了。"
    step = res.trace[0]
    assert step.status == "rejected"
    assert step.result == REJECTED_TEXT and "不要重试" in step.result
    assert step.args == {"note": "hi"}
    assert note.writes == []  # 没有被执行

    tool_msgs = [m for m in llm.requests[1]["messages"] if m["role"] == "tool"]
    assert tool_msgs == [{"role": "tool", "tool_call_id": "call_0_1", "content": REJECTED_TEXT}]


def test_l3_tool_runs_only_after_confirm_returns_true():
    note = WriteNoteTool()
    asked: list[tuple[str, dict]] = []

    def confirm(name: str, args: dict) -> bool:
        asked.append((name, args))
        return True

    loop, _, _ = make_loop(
        [reply_tool("write_note", {"note": "hi"}), reply_text("写好了")], note, confirm=confirm
    )
    res = loop.run("写个备注")

    assert asked == [("write_note", {"note": "hi"})]
    assert note.writes == [{"note": "hi"}]
    assert res.trace[0].status == "ok" and res.trace[0].result == "已写入：hi"


def test_l1_tool_never_asks_for_confirmation():
    def confirm(name: str, args: dict) -> bool:  # L1 若敢问，这里直接炸
        raise AssertionError("L1 工具不应该触发确认")

    loop, _, _ = make_loop([reply_tool("echo", {"text": "hi"}), reply_text("ok")], confirm=confirm)
    assert loop.run("x").trace[0].status == "ok"


def test_l2_tool_sends_notice_before_running_and_never_asks_confirm():
    note = NoticeNoteTool()
    notices: list[tuple[str, dict, int]] = []

    def confirm(name: str, args: dict) -> bool:  # L2 不应该走确认
        raise AssertionError("L2 工具不应该触发 L3 确认")

    def on_notice(name: str, args: dict) -> None:
        # 记录「告知发生时工具还没执行」，确保是执行前告知
        notices.append((name, args, len(note.writes)))

    loop, _, _ = make_loop(
        [reply_tool("notice_note", {"note": "hi"}), reply_text("已复制")],
        note,
        confirm=confirm,
        on_notice=on_notice,
    )
    res = loop.run("写个备注")

    assert notices == [("notice_note", {"note": "hi"}, 0)]
    assert note.writes == [{"note": "hi"}]
    assert res.trace[0].status == "ok" and res.trace[0].result == "已写入：hi"


def test_broken_notice_callback_does_not_block_l2_tool():
    note = NoticeNoteTool()

    def broken_notice(name: str, args: dict) -> None:
        raise RuntimeError("侧栏通知坏了")

    loop, _, _ = make_loop(
        [reply_tool("notice_note", {"note": "hi"}), reply_text("已复制")],
        note,
        on_notice=broken_notice,
    )
    res = loop.run("写个备注")

    assert note.writes == [{"note": "hi"}]
    assert res.trace[0].status == "ok"


def test_tool_artifacts_are_carried_into_step_callback_and_trace():
    tool = ArtifactNoteTool()
    seen: list[Step] = []
    loop, _, _ = make_loop(
        [reply_tool("artifact_note", {"note": "周报"}), reply_text("已生成")],
        tool,
        on_step=seen.append,
    )
    res = loop.run("生成周报")

    expected = ["D:/out/周报.txt"]
    assert res.ok is True
    assert res.trace[0].artifacts == expected          # trace 里带路径
    assert seen[0].artifacts == expected               # on_step 回调拿到的 Step 也带
    assert res.to_dict()["steps"][0]["artifacts"] == expected  # 落 JSONL 的 dict 也带
    # 产物只走「数据通道」：回填给模型的 tool 消息里不出现 artifact 路径
    assert "D:/out/" not in res.trace[0].result


def test_steps_without_artifacts_default_to_empty_list():
    loop, _, _ = make_loop([reply_tool("echo", {"text": "hi"}), reply_text("ok")])
    res = loop.run("x")
    assert res.trace[0].artifacts == []
    assert res.to_dict()["steps"][0]["artifacts"] == []


def test_confirm_callback_exception_counts_as_rejection():
    note = WriteNoteTool()

    def confirm(name: str, args: dict) -> bool:
        raise RuntimeError("弹窗桥接坏了")

    loop, _, _ = make_loop(
        [reply_tool("write_note", {"note": "hi"}), reply_text("已取消")], note, confirm=confirm
    )
    res = loop.run("写个备注")

    assert res.trace[0].status == "rejected" and note.writes == []


# ================================================================== 7. 超时


def test_script07_tool_timeout_becomes_an_error_step_not_a_crash():
    slow = SlowTool()
    loop, llm, _ = make_loop([reply_tool("slow", {"text": "x"}), reply_text("查得太慢，先这样。")], slow)
    res = loop.run("跑个慢工具")

    assert res.ok is True and res.attempts == 1
    step = res.trace[0]
    assert step.status == "error"
    assert step.result.startswith("[工具执行失败]") and "超时" in step.result
    assert step.elapsed >= 0.04  # 真的等到了 timeout=0.05 才放弃
    assert step.output == ""
    assert llm.remaining == 0


# ================================================================== 8. 步数耗尽（出口 2）


def test_script08_model_keeps_calling_tools_until_max_steps_then_aborts():
    loop, llm, _ = make_loop(
        [reply_tool("echo", {"text": "a"}), reply_tool("echo", {"text": "b"}), reply_tool("echo", {"text": "c"})],
        max_steps=3,
    )
    res = loop.run("永远要工具")

    assert res.ok is False
    assert res.attempts == 3 == len(res.trace)
    assert [s.status for s in res.trace] == ["ok", "ok", "ok"]
    assert res.answer == MSG_MAX_STEPS.format(max_steps=3) == "已达最大尝试次数 3，任务中止。"
    assert "步数熔断" in res.error
    assert llm.call_count == 3 and llm.remaining == 0  # 到顶之后没有再问模型


def test_script09_calls_beyond_the_budget_in_one_round_are_blocked_and_recorded():
    """一轮里模型一下要了 3 个调用，但额度只剩 2：第 3 个被 Guard 拦成 blocked，照样记账。"""
    calls = [tool_call("echo", {"text": "a"}), tool_call("echo", {"text": "b"}), tool_call("echo", {"text": "c"})]
    loop, llm, _ = make_loop([reply(tool_calls=calls)], max_steps=2)
    res = loop.run("一轮要太多")

    assert res.ok is False
    assert res.attempts == 3
    assert [s.status for s in res.trace] == ["ok", "ok", "blocked"]
    assert res.trace[2].result == MSG_MAX_STEPS.format(max_steps=2)
    assert res.answer == "已达最大尝试次数 2，任务中止。"
    assert loop.registry.get("echo").calls == [{"text": "a"}, {"text": "b"}]  # 第 3 个没执行
    assert llm.remaining == 0


# ================================================================== 10. 空回复


@pytest.mark.parametrize("blank", ["", "   ", "\n"])
def test_script10_empty_reply_gets_a_fallback_answer(blank):
    loop, llm, _ = make_loop([reply(content=blank)])
    res = loop.run("说点什么")

    assert res.ok is False and res.answer == EMPTY_REPLY_TEXT
    assert "空回复" in res.error
    assert res.attempts == 0 and res.trace == []
    assert llm.call_count == 1 and llm.remaining == 0


# ================================================================== 其它约定


class BoomLLM:
    model = "boom-1"

    def chat(self, messages, tools=None):
        raise ConnectionError("断网了")


def test_llm_exception_is_turned_into_an_error_result():
    loop = AgentLoop(BoomLLM(), make_registry())
    res = loop.run("你好")

    assert res.ok is False and res.answer == LLM_ERROR_TEXT
    assert "ConnectionError" in res.error and "断网了" in res.error
    assert res.attempts == 0 and res.model == "boom-1"


def test_system_prompt_goes_first_and_tools_are_the_registry_schemas():
    loop, llm, registry = make_loop([reply_text("ok")], system_prompt="你是桌面助手")
    loop.run("你好")

    msgs = llm.requests[0]["messages"]
    assert msgs[0] == {"role": "system", "content": "你是桌面助手"}
    assert msgs[1] == {"role": "user", "content": "你好"}
    assert llm.requests[0]["tools"] == registry.schemas()


def test_empty_registry_passes_tools_none_not_an_empty_list():
    llm = ScriptedLLM([reply_text("没有工具也能聊")])
    loop = AgentLoop(llm, ToolRegistry())
    res = loop.run("你好")

    assert res.ok is True
    assert llm.requests[0]["tools"] is None


def test_on_step_sees_every_step_in_order_and_broken_callbacks_do_not_break_the_task():
    seen: list = []
    loop, _, _ = make_loop(
        [reply_tool("echo", {"text": "a"}), reply_tool("echo", {"text": "b"}), reply_text("done")],
        on_step=seen.append,
    )
    res = loop.run("x")
    assert [s.to_dict() for s in seen] == [s.to_dict() for s in res.trace]

    def broken(step):
        raise RuntimeError("侧栏崩了")

    loop2, _, _ = make_loop([reply_tool("echo", {"text": "a"}), reply_text("done")], on_step=broken)
    assert loop2.run("x").ok is True


def test_usage_is_summed_across_rounds():
    script = [
        reply(content="", tool_calls=[tool_call("echo", {"text": "a"})], usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}),
        reply(content="done", usage={"prompt_tokens": 20, "completion_tokens": 7, "total_tokens": 27}),
    ]
    loop, _, _ = make_loop(script)
    res = loop.run("x")

    assert res.usage == {"prompt_tokens": 30, "completion_tokens": 12, "total_tokens": 42}


def test_tracer_writes_exactly_one_jsonl_record(tmp_path):
    tracer = JsonlTrace(tmp_path / "trace.jsonl", git_commit="test123")
    loop, _, _ = make_loop(
        [reply_tool("echo", {"text": "hi"}), reply_text("好了")],
        tracer=tracer,
        model="test-model",
        temperature=0.0,
    )
    res = loop.run("任务A")

    lines = (tmp_path / "trace.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record["task"] == "任务A" and record["git_commit"] == "test123"
    assert record["model"] == "test-model" and record["temperature"] == 0.0
    assert record["ok"] is True and record["attempts"] == 1
    assert len(record["steps"]) == 1 and record["steps"][0]["status"] == "ok"
    assert record["answer"] == res.answer


def test_no_tracer_means_no_disk_write(tmp_path):
    loop, _, _ = make_loop([reply_text("ok")])
    res = loop.run("x")
    assert res.ok is True  # 没传 tracer 就是纯内存，测试不会碰磁盘


def test_loop_instance_is_reusable_across_tasks_without_state_leaking():
    loop, llm, _ = make_loop(
        [reply_tool("echo", {"text": "a"}), reply_text("第一次"), reply_tool("echo", {"text": "b"}), reply_text("第二次")]
    )
    first = loop.run("任务1")
    second = loop.run("任务2")

    assert (first.answer, first.attempts) == ("第一次", 1)
    assert (second.answer, second.attempts) == ("第二次", 1)
    # 第二次请求的 messages 从 user("任务2") 重新开始，没带上上一轮的残留
    assert llm.requests[2]["messages"] == [{"role": "user", "content": "任务2"}]


def test_guard_can_be_injected_explicitly():
    captured: list[tuple[int, str]] = []

    class SpyGuard(Guard):
        def check(self, attempts, call, steps, request=""):
            captured.append((attempts, call["function"]["name"]))
            return super().check(attempts, call, steps, request=request)

    loop, _, _ = make_loop(
        [reply_tool("echo", {"text": "a"}), reply_text("ok")], guard=SpyGuard(max_steps=5)
    )
    assert loop.run("x").ok is True
    assert captured == [(0, "echo")]  # 收到的是「本次之前已消耗的次数」，不是 +1 之后的

# ================================================================== 14. 上下文记忆


def test_history_is_injected_between_system_and_current_task():
    history = [
        {"role": "user", "content": "上一问"},
        {"role": "assistant", "content": "上一答"},
        {"role": "system", "content": "不应混进历史"},
        {"role": "tool", "tool_call_id": "x", "content": "不应混进历史"},
        {"role": "assistant", "content": "半截工具轨迹", "tool_calls": [tool_call("echo", {})]},
    ]
    loop, llm, _ = make_loop(
        [reply_text("本轮答复")],
        system_prompt="系统人设",
        history=history,
    )
    res = loop.run("当前任务")

    assert res.ok is True
    assert llm.requests[0]["messages"] == [
        {"role": "system", "content": "系统人设"},
        {"role": "user", "content": "上一问"},
        {"role": "assistant", "content": "上一答"},
        {"role": "user", "content": "当前任务"},
    ]


def test_context_is_trimmed_before_every_llm_call_without_breaking_tool_group():
    history = [
        {"role": "user", "content": "旧问题" * 200},
        {"role": "assistant", "content": "旧回答" * 200},
    ]
    script = [reply_tool("echo", {"text": "hi"}), reply_text("完成")]
    llm = ScriptedLLM(script)

    expected_call = tool_call("echo", {"text": "hi"})
    expected_call["id"] = "call_0_1"
    assistant_with_call = {"role": "assistant", "content": "", "tool_calls": [expected_call]}
    tool_reply = {"role": "tool", "tool_call_id": "call_0_1", "content": "echo:hi"}

    system = {"role": "system", "content": "S"}
    current_task = {"role": "user", "content": "当前任务"}
    # 预算恰好够 system + 当前任务 + 本轮完整工具组，但装不下很长的旧历史
    budget = estimate_messages_tokens(
        [system, current_task, assistant_with_call, tool_reply]
    )
    loop = AgentLoop(
        llm,
        make_registry(),
        system_prompt="S",
        history=history,
        context_budget=budget,
    )

    res = loop.run("当前任务")

    assert res.ok is True and res.attempts == 1
    # 第一次请求前已裁掉旧历史
    assert llm.requests[0]["messages"] == [system, current_task]
    # 第二次请求前再裁一次：本轮 assistant+tool 是完整一组，旧历史仍然不进上下文
    assert llm.requests[1]["messages"] == [
        system,
        current_task,
        assistant_with_call,
        tool_reply,
    ]

# ================================================================== 15. 长期记忆（SQLite FTS5）


class BrokenMemory:
    """模拟数据库坏了：两个方法都抛异常，循环必须当作「没有记忆」继续跑。"""

    def build_context(self, query):
        raise RuntimeError("memory boom")

    def remember(self, task, trace, ok):
        raise RuntimeError("memory boom")


def test_long_term_memory_injects_profile_and_experience_into_system(tmp_path):
    mem = LongTermMemory(tmp_path / "memory.db")
    try:
        mem.set_profile("用户", "小明")
        mem.remember(
            "查一下襄阳今天的天气",
            [
                Step(idx=0, tool="get_weather", args={"city": "襄阳"}, status="ok", result="晴"),
                Step(idx=1, tool="format_answer", args={"style": "short"}, status="ok", result="ok"),
            ],
            True,
        )
        llm = ScriptedLLM(
            [
                reply_tool("echo", {"text": "第一步"}),
                reply_tool("echo", {"text": "第二步"}),
                reply_text("完成"),
            ]
        )
        loop = AgentLoop(llm, make_registry(), system_prompt="你是助手。", memory=mem)

        res = loop.run("襄阳天气怎么样")

        assert res.ok is True and res.attempts == 2
        system = llm.requests[0]["messages"][0]
        assert system["role"] == "system"
        assert system["content"].startswith("你是助手。\n\n" + MEMORY_SECTION_TITLE)
        assert "用户=小明" in system["content"]
        assert "历史任务：查一下襄阳今天的天气" in system["content"]
        assert "get_weather" in system["content"]
        # 记忆块挂在 system 里，不伪造 user 消息：当前任务仍是唯一一条 user
        assert [m["role"] for m in llm.requests[0]["messages"]].count("user") == 1

        # 本次「两步都成功」也写进了经验库：原有 1 条 + 新增 1 条
        assert mem.count() == 2
        hits = mem.search("襄阳天气怎么样", limit=5)
        assert any(h["steps"].startswith('echo({"text":"第一步"})') for h in hits)
    finally:
        mem.close()


def test_memory_block_alone_becomes_the_system_message_when_no_prompt(tmp_path):
    mem = LongTermMemory(tmp_path / "memory.db")
    try:
        mem.set_profile("用户", "小明")
        llm = ScriptedLLM([reply_text("你好，小明")])
        loop = AgentLoop(llm, make_registry(), memory=mem)

        assert loop.run("你好").ok is True

        first = llm.requests[0]["messages"][0]
        assert first["role"] == "system"
        assert first["content"].startswith(MEMORY_SECTION_TITLE)
        assert "用户=小明" in first["content"]
    finally:
        mem.close()


def test_failed_task_is_not_written_to_experience(tmp_path):
    mem = LongTermMemory(tmp_path / "memory.db")
    try:
        loop = AgentLoop(ScriptedLLM([reply_text("")]), make_registry(), memory=mem)
        res = loop.run("你好")
        assert res.ok is False
        assert mem.count() == 0
    finally:
        mem.close()


def test_single_step_success_is_not_written_to_experience(tmp_path):
    mem = LongTermMemory(tmp_path / "memory.db")
    try:
        loop = AgentLoop(
            ScriptedLLM([reply_tool("echo", {"text": "hi"}), reply_text("完成")]),
            make_registry(),
            memory=mem,
        )
        assert loop.run("回显一下").ok is True
        assert mem.count() == 0  # 单步查询没有提炼价值
    finally:
        mem.close()


def test_broken_memory_is_ignored_and_never_breaks_the_task():
    llm = ScriptedLLM(
        [
            reply_tool("echo", {"text": "a"}),
            reply_tool("echo", {"text": "b"}),
            reply_text("照常回答"),
        ]
    )
    loop = AgentLoop(llm, make_registry(), system_prompt="你是助手。", memory=BrokenMemory())

    res = loop.run("你好")

    assert res.ok is True and res.answer == "照常回答"
    # 召回失败 → system 原样，不残留空行或标题
    assert llm.requests[0]["messages"][0] == {"role": "system", "content": "你是助手。"}


# ================================================================== 16. 失败反思（注入 reflector）


class RecordingReflector:
    """假反思器：只记录被调用的 `(task, result)`，不碰模型也不碰数据库。"""

    def __init__(self, boom: bool = False) -> None:
        self.calls: list[tuple[str, AgentResult]] = []
        self.boom = boom

    def reflect(self, task, result):
        self.calls.append((task, result))
        if self.boom:
            raise RuntimeError("reflect boom")
        return None


def test_failed_task_triggers_exactly_one_reflection_with_the_failed_result():
    reflector = RecordingReflector()
    loop, llm, _ = make_loop([reply_text("")], reflector=reflector)

    res = loop.run("说点什么")

    assert res.ok is False and res.answer == EMPTY_REPLY_TEXT
    assert len(reflector.calls) == 1
    task, seen = reflector.calls[0]
    assert task == "说点什么"
    assert seen is res  # 复盘看到的正是最终要返回给用户的那个 AgentResult
    assert llm.call_count == 1  # 假反思器不额外调模型


def test_successful_task_never_triggers_reflection():
    reflector = RecordingReflector()
    loop, _, _ = make_loop(
        [reply_tool("echo", {"text": "hi"}), reply_text("完成")], reflector=reflector
    )

    assert loop.run("回显一下").ok is True
    assert reflector.calls == []  # 成功任务有经验库可写，不需要复盘


def test_broken_reflector_never_changes_the_failed_result():
    reflector = RecordingReflector(boom=True)
    loop, _, _ = make_loop([reply_text("")], reflector=reflector)

    res = loop.run("说点什么")  # 不让异常逃出 run()

    assert res.ok is False and res.answer == EMPTY_REPLY_TEXT
    assert "空回复" in res.error
    assert len(reflector.calls) == 1


def test_no_reflector_means_no_reflection_at_all():
    loop, _, _ = make_loop([reply_text("")])

    assert loop.reflector is None
    assert loop.run("说点什么").ok is False


def test_failure_reflector_end_to_end_writes_a_failure_case(tmp_path):
    db = tmp_path / "memory.db"
    with ReflectionStore(db) as store:
        llm = ScriptedLLM(
            [
                reply_text(""),  # 第 1 回合（主流程）：模型空回复 → 任务失败
                reply_text(
                    '{"category": "loop_or_limit", "reason": "模型空回复，提示词里应强调必须给答复"}'
                ),  # 第 2 回合（复盘）：只回一个 JSON
            ]
        )
        loop = AgentLoop(
            llm, make_registry(), system_prompt="你是助手。", reflector=FailureReflector(llm, store)
        )

        res = loop.run("说点什么")

        assert res.ok is False
        assert llm.call_count == 2  # 主流程 1 次 + 复盘 1 次
        assert store.count() == 1
        row = store.recent()[0]
        assert row["task"] == "说点什么"
        assert row["category"] == "loop_or_limit"
        assert "模型空回复" in row["reason"]

        # 复盘请求：不带工具（不是在做任务），system 是复盘提示词，user 是任务 + 失败轨迹
        review = llm.requests[1]
        assert review["tools"] is None
        assert review["messages"][0] == {"role": "system", "content": SYSTEM_PROMPT}
        assert "【任务】说点什么" in review["messages"][1]["content"]
        # 主流程那次请求才是带工具的
        assert llm.requests[0]["tools"] is not None
