"""后台工作线程：把阻塞的模型调用与 Agent 循环挪出 UI 线程。

Qt 的规矩是「控件只能在主线程动」。因此这里分两块：

- ``AgentWorker(QThread)``：在工作线程里跑 ``AgentLoop.run(task)``，每记一条 Step
  就 ``step_ready.emit(step.to_dict())``，L2 工具执行前发 ``notice_ready``，
  任务结束再 ``result_ready.emit(result)``。
  ``on_step`` / ``on_notice`` 回调里**只 emit，不碰控件**；真正的追加文本发生在主线程槽函数里。
- ``ConfirmBridge(QObject)``：工作线程不能弹 QMessageBox，于是子线程用
  ``threading.Event`` 阻塞等待，信号 ``asked`` 排队到主线程弹窗；超时或异常
  一律按「拒绝」处理（fail-safe）。

``AIWorker`` 是第 2 周之前的旧链路（core/llm_api.py），保留作对照；
``ChatWindow`` 已切到 ``AgentWorker``。
"""

from __future__ import annotations

import copy
import json
import threading
from typing import Any, Mapping, Sequence

from PyQt6.QtCore import QObject, QThread, pyqtSignal
from PyQt6.QtWidgets import QMessageBox, QWidget

import runtime
from agent.context import DEFAULT_CONTEXT_BUDGET
from agent.guard import DEFAULT_MAX_STEPS, Guard
from agent.loop import AgentLoop, ConfirmCallback
from agent.trace import AgentResult, JsonlTrace, Step
from core.logging_setup import logger
from llm.client import LLMClient
from memory.reflection import FailureReflector
from tools.impl import build_registry
from tools.registry import ToolRegistry

__all__ = ["AgentWorker", "ConfirmBridge", "AIWorker"]


# ------------------------------------------------------------------ 确认桥


class _ConfirmEvent:
    """一次待确认请求的共享状态：工作线程等 done，主线程写 result。"""

    __slots__ = ("done", "result")

    def __init__(self) -> None:
        self.done = threading.Event()
        self.result = False


class ConfirmBridge(QObject):
    """工作线程（AgentWorker）→ 主线程（QMessageBox）的确认桥。

    子线程: ``ok = bridge.ask("write_file", {"path": "a.docx"})``（阻塞等待）
    主线程: 收到 ``asked`` 信号 → 弹窗 → 写回 event.result → event.set()

    注意：bridge 必须在主线程创建（例如 ChatWindow.__init__）。这样 ``_show``
    的线程亲和性才是主线程，跨线程的 ``asked.emit`` 会自动走 QueuedConnection。
    """

    asked = pyqtSignal(str, object, object)  # tool_name, args, _ConfirmEvent

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.asked.connect(self._show)

    def ask(
        self,
        tool_name: str,
        args: dict[str, Any] | None = None,
        timeout: float = 60.0,
    ) -> bool:
        """在工作线程调用：发信号让主线程弹窗，并阻塞等待用户选择。"""
        ev = _ConfirmEvent()
        self.asked.emit(str(tool_name), dict(args or {}), ev)
        if not ev.done.wait(timeout):
            logger.warning(f"[confirm] 等待用户确认超时（{timeout:.1f}s），按拒绝处理：{tool_name}")
            return False
        return bool(ev.result)

    def _show(self, tool_name: str, args: dict[str, Any], ev: _ConfirmEvent) -> None:
        """主线程槽：弹模态确认框；无论发生什么都必须 set()，否则工作线程卡死。"""
        try:
            ret = QMessageBox.question(
                self._dialog_parent(),
                "需要确认",
                self._message(tool_name, args),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,  # 默认按钮是「否」
            )
            ev.result = ret == QMessageBox.StandardButton.Yes
        except Exception:
            logger.exception("[confirm] 确认弹窗异常，按拒绝处理")
            ev.result = False
        finally:
            ev.done.set()

    def _dialog_parent(self) -> QWidget | None:
        parent = self.parent()
        return parent if isinstance(parent, QWidget) else None

    @staticmethod
    def _message(tool_name: str, args: dict[str, Any]) -> str:
        try:
            args_text = json.dumps(args, ensure_ascii=False, indent=2, sort_keys=True, default=str)
        except (TypeError, ValueError):
            args_text = str(args)
        if len(args_text) > 1200:
            args_text = args_text[:1200] + "\n…（参数过长，已截断）"
        name = tool_name or "（未知工具）"
        return f"助手请求执行需要确认的操作：{name}\n\n参数：\n{args_text}\n\n是否允许本次操作？"


# ------------------------------------------------------------------ Agent 工作线程


class AgentWorker(QThread):
    """在工作线程里执行一次 ReAct 任务。

    信号（全部由工作线程发出，Qt 自动排队到接收者所在的主线程）：
    - ``step_ready(dict)``：每记完一条 Step 发一次，供侧栏实时刷新；
    - ``notice_ready(str, dict)``：L2 可撤销写工具执行前发一条告知；
    - ``result_ready(object)``：任务结束发 ``AgentResult``（可能是 ok=False）；
    - ``error_ready(str)``：工作线程自身兜底异常（例如配置缺失）。

    依赖注入：``llm`` / ``registry`` / ``confirm`` / ``tracer`` / ``memory`` 都可传入，
    测试时用 ``ScriptedLLM`` + 假注册表，上线时默认 ``LLMClient.from_config()``
    + ``build_registry()`` + ``ConfirmBridge.ask``。
    """

    step_ready = pyqtSignal(dict)
    notice_ready = pyqtSignal(str, dict)
    result_ready = pyqtSignal(object)
    error_ready = pyqtSignal(str)

    def __init__(
        self,
        task: str,
        *,
        system_prompt: str = "",
        history: Sequence[Mapping[str, Any]] | None = None,
        context_budget: int = DEFAULT_CONTEXT_BUDGET,
        memory: Any | None = None,
        reflection: Any | None = None,
        bridge: ConfirmBridge | None = None,
        confirm: ConfirmCallback | None = None,
        llm: Any | None = None,
        registry: ToolRegistry | None = None,
        guard: Guard | None = None,
        tracer: JsonlTrace | None = None,
        max_steps: int = DEFAULT_MAX_STEPS,
        temperature: float | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.task = task
        self._system_prompt = system_prompt
        # 主线程传入后立刻做独立快照，避免工作线程运行期间被下一轮改写
        self._history = copy.deepcopy(list(history or ()))
        self._context_budget = context_budget
        # 长期记忆（SQLite）：连接自带锁且 check_same_thread=False，可在工作线程直接读写
        self._memory = memory
        # 失败案例表（SQLite）：任务失败后由 FailureReflector 用同一个 llm 复盘一次并落库
        self._reflection = reflection
        self._bridge = bridge
        self._confirm = confirm
        self._llm = llm
        self._registry = registry
        self._guard = guard
        self._tracer = tracer
        self._max_steps = max_steps
        self._temperature = temperature

    def run(self) -> None:  # noqa: D401 - QThread 入口
        try:
            llm = self._llm if self._llm is not None else LLMClient.from_config()
            registry = self._registry if self._registry is not None else build_registry()
            temperature = self._temperature
            if temperature is None:
                temperature = getattr(llm, "temperature", None)
            confirm = self._bridge.ask if self._bridge is not None else self._confirm
            reflector = (
                FailureReflector(llm, self._reflection)
                if self._reflection is not None
                else None
            )

            loop = AgentLoop(
                llm,
                registry,
                guard=self._guard,
                confirm=confirm,
                on_notice=self._emit_notice,
                on_step=self._emit_step,
                tracer=self._tracer,
                system_prompt=self._system_prompt,
                history=self._history,
                context_budget=self._context_budget,
                memory=self._memory,
                reflector=reflector,
                temperature=temperature,
                max_steps=self._max_steps,
            )
            result = loop.run(self.task)
        except Exception as err:  # 构造客户端/注册表等循环外的意外，不能静默死在线程里
            logger.exception(f"[agent-worker] 未捕获异常: {err}")
            self.error_ready.emit(str(err) or type(err).__name__)
            return
        self.result_ready.emit(result)

    def _emit_notice(self, tool_name: str, args: dict[str, Any]) -> None:
        # L2 告知：只发信号，由主线程决定怎么显示（不改动执行流程）
        self.notice_ready.emit(str(tool_name), dict(args))

    def _emit_step(self, step: Step) -> None:
        # 只发信号；槽函数在主线程，绝不在这里直接 append 控件
        self.step_ready.emit(step.to_dict())


# ------------------------------------------------------------------ 旧链路（兼容保留）


class AIWorker(QThread):
    """旧版单轮对话线程（core/llm_api.py），保留给仍走旧链路的入口。"""

    reply_ready = pyqtSignal(str)
    error_ready = pyqtSignal(str)

    def __init__(self, user_text: str) -> None:
        super().__init__()
        self.user_text = user_text

    def run(self) -> None:
        # 延迟导入：让只使用 AgentWorker 的路径不加载旧 LLM 客户端与爬虫模块
        from core.llm_api import llm

        try:
            answer, new_history = llm(
                self.user_text, runtime.get_full_prompt(), runtime.history
            )
        except Exception as err:  # 兜底：线程里抛异常不该静默死掉
            logger.exception(f"[worker] 未捕获异常: {err}")
            self.error_ready.emit(str(err))
            return

        if answer.startswith("API调用失败"):
            self.error_ready.emit(answer)
            return

        runtime.history = new_history
        self.reply_ready.emit(answer)
