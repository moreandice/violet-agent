"""ui/workers.py 的离屏测试：确认桥超时/弹窗映射、AgentWorker 信号与依赖注入。"""

from __future__ import annotations

import os
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pydantic import BaseModel
from PyQt6.QtCore import (
    QEventLoop,
    QObject,
    QThread,
    QTimer,
    pyqtSlot,
)
from PyQt6.QtWidgets import QApplication, QMessageBox

from agent.trace import AgentResult
from eval.mock_llm import ScriptedLLM, reply_text, reply_tool
from memory.long_term import LongTermMemory
from memory.reflection import ReflectionStore
from memory.short_term import ShortTermMemory
from tools.base import BaseTool, ToolResult
from tools.registry import ToolRegistry
from ui.workers import AgentWorker, ConfirmBridge, _ConfirmEvent


class EchoArgs(BaseModel):
    text: str = ""


class EchoTool(BaseTool):
    name = "echo"
    description = "测试用回显工具"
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


class NoticeNoteTool(WriteNoteTool):
    """L2：可撤销写，应该发 notice_ready 而不是走确认框。"""

    name = "notice_note"
    description = "测试用 L2 写入工具"
    permission = "L2"


def make_registry(*tools: BaseTool) -> ToolRegistry:
    registry = ToolRegistry()
    for tool in tools:
        registry.register(tool)
    return registry


# ------------------------------------------------------------------ ConfirmBridge


def test_confirm_bridge_timeout_is_reject():
    bridge = ConfirmBridge()
    bridge.asked.disconnect()  # 主线程不接槽：模拟 UI 没响应
    started = time.perf_counter()
    assert bridge.ask("write_file", {"path": "a.txt"}, timeout=0.05) is False
    assert time.perf_counter() - started < 1.0


def test_confirm_bridge_show_maps_yes_and_no(monkeypatch):
    bridge = ConfirmBridge()
    captured: dict = {}

    def fake_question(parent, title, text, buttons, default):
        captured["text"] = text
        captured["default"] = default
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QMessageBox, "question", fake_question)
    ev = _ConfirmEvent()
    bridge._show("write_file", {"path": "a.txt"}, ev)
    assert ev.done.is_set() is True
    assert ev.result is True
    assert captured["default"] == QMessageBox.StandardButton.No
    assert "write_file" in captured["text"] and "a.txt" in captured["text"]

    monkeypatch.setattr(
        QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.No
    )
    ev2 = _ConfirmEvent()
    bridge._show("write_file", {"path": "a.txt"}, ev2)
    assert ev2.done.is_set() and ev2.result is False


def test_confirm_bridge_show_exception_still_releases_waiter(monkeypatch):
    bridge = ConfirmBridge()

    def boom(*args, **kwargs):
        raise RuntimeError("弹窗失败")

    monkeypatch.setattr(QMessageBox, "question", boom)
    ev = _ConfirmEvent()
    bridge._show("write_file", {}, ev)  # 不抛：异常被吞，按拒绝
    assert ev.done.is_set() and ev.result is False


# ------------------------------------------------------------------ AgentWorker


def test_agent_worker_emits_step_and_result():
    echo = EchoTool()
    llm = ScriptedLLM(
        [reply_tool("echo", {"text": "hi"}), reply_text("回显完成")]
    )
    worker = AgentWorker(
        "请回显 hi",
        system_prompt="你是测试助手",
        llm=llm,
        registry=make_registry(echo),
        max_steps=4,
    )
    steps: list[dict] = []
    results: list[AgentResult] = []
    errors: list[str] = []
    worker.step_ready.connect(steps.append)
    worker.result_ready.connect(results.append)
    worker.error_ready.connect(errors.append)

    worker.run()

    assert errors == []
    assert len(steps) == 1
    assert steps[0]["idx"] == 0
    assert steps[0]["tool"] == "echo"
    assert steps[0]["args"] == {"text": "hi"}
    assert steps[0]["status"] == "ok"
    assert len(results) == 1
    res = results[0]
    assert isinstance(res, AgentResult)
    assert res.ok is True
    assert res.answer == "回显完成"
    assert res.attempts == 1
    assert res.temperature is None
    assert echo.calls == [{"text": "hi"}]
    # system prompt 与 tools 都传到了模型
    first_req = llm.requests[0]
    assert first_req["messages"][0] == {"role": "system", "content": "你是测试助手"}
    assert {t["function"]["name"] for t in first_req["tools"]} == {"echo"}


def test_agent_worker_uses_injected_confirm_for_l3():
    note = WriteNoteTool()
    llm = ScriptedLLM(
        [reply_tool("write_note", {"note": "hello"}), reply_text("已取消，没有写入。")]
    )
    worker = AgentWorker(
        "写一条笔记",
        llm=llm,
        registry=make_registry(note),
        confirm=lambda name, args: False,
    )
    steps: list[dict] = []
    results: list[AgentResult] = []
    worker.step_ready.connect(steps.append)
    worker.result_ready.connect(results.append)

    worker.run()

    assert len(steps) == 1 and steps[0]["status"] == "rejected"
    assert note.writes == []
    assert len(results) == 1 and results[0].ok is True
    assert results[0].answer == "已取消，没有写入。"


def test_agent_worker_emits_notice_for_l2_tool_before_step():
    note = NoticeNoteTool()
    llm = ScriptedLLM(
        [reply_tool("notice_note", {"note": "hello"}), reply_text("已写入剪贴板类工具。")]
    )
    worker = AgentWorker(
        "写一条 L2 备注",
        llm=llm,
        registry=make_registry(note),
    )
    notices: list[tuple[str, dict, int]] = []
    steps: list[dict] = []
    results: list[AgentResult] = []
    worker.notice_ready.connect(
        lambda name, args: notices.append((name, args, len(steps)))
    )
    worker.step_ready.connect(steps.append)
    worker.result_ready.connect(results.append)

    worker.run()

    assert notices == [("notice_note", {"note": "hello"}, 0)]  # 告知发生在 Step 之前
    assert note.writes == [{"note": "hello"}]
    assert len(steps) == 1 and steps[0]["status"] == "ok"
    assert len(results) == 1 and results[0].ok is True


class ArtifactTool(EchoTool):
    name = "artifact_echo"
    description = "测试用带产物的工具"

    def run(self, text: str = "") -> ToolResult:
        self.calls.append({"text": text})
        return ToolResult(ok=True, output="已写文件", artifacts=["D:/out/周报.docx"])


def test_agent_worker_emits_step_payload_with_artifacts():
    llm = ScriptedLLM([reply_tool("artifact_echo", {"text": "hi"}), reply_text("完成")])
    worker = AgentWorker("写周报", llm=llm, registry=make_registry(ArtifactTool()))
    steps: list[dict] = []
    worker.step_ready.connect(steps.append)

    worker.run()

    assert len(steps) == 1
    assert steps[0]["artifacts"] == ["D:/out/周报.docx"]


def test_agent_worker_catches_construction_errors_into_error_ready():
    worker = AgentWorker(
        "x",
        llm=ScriptedLLM([reply_text("不会被调用")]),
        registry=object(),  # 缺 schemas()，故意让循环外层抛异常
    )
    results: list[AgentResult] = []
    errors: list[str] = []
    worker.result_ready.connect(results.append)
    worker.error_ready.connect(errors.append)

    worker.run()  # 不让异常逃出线程

    assert results == []
    assert len(errors) == 1 and "schemas" in errors[0]


def test_agent_worker_thread_delivers_signals_on_main_thread():
    """真实 QThread：工作线程 emit，主线程槽收到（QueuedConnection）。"""
    # 用 QApplication（QCoreApplication 子类）：其他 UI 测试要建窗口控件，全局只能有一个应用对象
    app = QApplication.instance() or QApplication([])
    main_thread = QThread.currentThread()

    class Receiver(QObject):
        def __init__(self) -> None:
            super().__init__()
            self.steps: list[dict] = []
            self.result: AgentResult | None = None
            self.on_main: list[bool] = []
            self.loop = QEventLoop()

        @pyqtSlot(dict)
        def on_step(self, step: dict) -> None:
            self.on_main.append(QThread.currentThread() is main_thread)
            self.steps.append(step)

        @pyqtSlot(object)
        def on_result(self, result: AgentResult) -> None:
            self.on_main.append(QThread.currentThread() is main_thread)
            self.result = result
            self.loop.quit()

    llm = ScriptedLLM([reply_tool("echo", {"text": "hi"}), reply_text("完成")])
    worker = AgentWorker("回显", llm=llm, registry=make_registry(EchoTool()))
    receiver = Receiver()
    worker.step_ready.connect(receiver.on_step)
    worker.result_ready.connect(receiver.on_result)

    QTimer.singleShot(5000, receiver.loop.quit)  # 防挂死
    worker.start()
    receiver.loop.exec()
    worker.wait(5000)

    assert not worker.isRunning()
    assert len(receiver.steps) == 1 and receiver.steps[0]["status"] == "ok"
    assert receiver.result is not None and receiver.result.ok is True
    assert receiver.on_main == [True, True]
    assert app is not None


def test_agent_worker_injects_short_term_history_as_a_snapshot():
    memory = ShortTermMemory()
    memory.add_turn("上一问", "上一答")
    history = memory.messages()

    llm = ScriptedLLM([reply_text("继续回答")])
    worker = AgentWorker(
        "继续追问",
        system_prompt="你是测试助手",
        history=history,
        llm=llm,
        registry=make_registry(EchoTool()),
    )
    # worker 构造时已做快照；调用方之后改原列表不应污染后台任务
    history.clear()
    history.append({"role": "user", "content": "脏数据"})

    results: list[AgentResult] = []
    worker.result_ready.connect(results.append)
    worker.run()

    assert len(results) == 1 and results[0].ok is True
    assert llm.requests[0]["messages"] == [
        {"role": "system", "content": "你是测试助手"},
        {"role": "user", "content": "上一问"},
        {"role": "assistant", "content": "上一答"},
        {"role": "user", "content": "继续追问"},
    ]

def test_agent_worker_forwards_long_term_memory_to_the_loop(tmp_path):
    mem = LongTermMemory(tmp_path / "memory.db")
    try:
        mem.set_profile("用户", "小明")
        llm = ScriptedLLM([reply_text("收到")])
        worker = AgentWorker(
            "你好",
            system_prompt="你是测试助手",
            memory=mem,
            llm=llm,
            registry=make_registry(EchoTool()),
        )
        results: list[AgentResult] = []
        worker.result_ready.connect(results.append)

        worker.run()

        assert len(results) == 1 and results[0].ok is True
        system = llm.requests[0]["messages"][0]["content"]
        assert system.startswith("你是测试助手")
        assert "用户=小明" in system
    finally:
        mem.close()


def test_agent_worker_reflects_a_failed_task_into_the_reflection_store(tmp_path):
    with ReflectionStore(tmp_path / "memory.db") as store:
        llm = ScriptedLLM(
            [
                reply_text(""),  # 第 1 回合（主流程）：空回复 → 任务失败
                reply_text('{"category": "loop_or_limit", "reason": "模型空回复"}'),  # 第 2 回合（复盘）
            ]
        )
        worker = AgentWorker(
            "说点什么",
            system_prompt="你是测试助手",
            reflection=store,
            llm=llm,
            registry=make_registry(EchoTool()),
        )
        results: list[AgentResult] = []
        worker.result_ready.connect(results.append)

        worker.run()

        assert len(results) == 1 and results[0].ok is False
        assert llm.call_count == 2  # 主流程 1 次 + 复盘 1 次
        assert store.count() == 1
        row = store.recent()[0]
        assert row["task"] == "说点什么"
        assert row["category"] == "loop_or_limit"
        # 复盘请求不带工具：它不是在替用户干活，只是在写事故报告
        assert llm.requests[1]["tools"] is None


def test_agent_worker_does_not_reflect_successful_tasks(tmp_path):
    with ReflectionStore(tmp_path / "memory.db") as store:
        llm = ScriptedLLM([reply_tool("echo", {"text": "hi"}), reply_text("回显完成")])
        worker = AgentWorker(
            "回显 hi",
            reflection=store,
            llm=llm,
            registry=make_registry(EchoTool()),
        )
        results: list[AgentResult] = []
        worker.result_ready.connect(results.append)

        worker.run()

        assert len(results) == 1 and results[0].ok is True
        assert llm.call_count == 2  # 只有主流程的两回合，没有额外复盘调用
        assert store.count() == 0


def test_agent_worker_without_reflection_store_never_calls_back_for_review():
    llm = ScriptedLLM([reply_text("")])  # 只备了 1 回合：若还有第 2 次 chat 会直接报错
    worker = AgentWorker("说点什么", llm=llm, registry=make_registry(EchoTool()))
    results: list[AgentResult] = []
    worker.result_ready.connect(results.append)

    worker.run()

    assert len(results) == 1 and results[0].ok is False
    assert llm.call_count == 1  # 默认不接失败案例表 = 不复盘
