"""后台工作线程：把阻塞的网络请求挪出 UI 线程。

Qt 的规矩是"UI 只能在主线程动"，所以模型调用放在 QThread 里跑，
结果通过 pyqtSignal 回主线程——这是后面 Agent 循环要复用的同一套模式
（第 3 周的 loop.py 每走一步都会 emit 一次，让界面能实时刷出"正在查天气…"）。
"""

from __future__ import annotations

from PyQt6.QtCore import QThread, pyqtSignal

import runtime
from core.llm_api import llm
from core.logging_setup import logger


class AIWorker(QThread):
    reply_ready = pyqtSignal(str)
    error_ready = pyqtSignal(str)
    # TODO(第3周)：在这里加 step_ready = pyqtSignal(dict)，
    # 让循环里每一次"思考/调工具/观察"都能推到界面。

    def __init__(self, user_text: str) -> None:
        super().__init__()
        self.user_text = user_text

    def run(self) -> None:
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