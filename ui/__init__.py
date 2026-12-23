"""UI 层：立绘窗口、对话窗口、后台工作线程。

惰性导出（PEP 562）：`import ui` 不会加载 PyQt 窗口，也不会间接触发
`core.tts`（torch + m2m100）这类重量级导入；只有真正访问 `ui.ChatWindow`
等属性时才按需 import。

- mascot_window.py  桌面立绘，负责拖拽、状态切换、天气联动
- chat_window.py    输入框 + 回复区 + 聊天记录窗
- workers.py        AgentWorker(QThread) 跑 ReAct 循环 + ConfirmBridge 主线程确认框
"""

from __future__ import annotations

import importlib

_EXPORTS = {
    "ChatHistoryWindow": "ui.chat_window",
    "ChatWindow": "ui.chat_window",
    "DesktopMascot": "ui.mascot_window",
    "AIWorker": "ui.workers",
    "AgentWorker": "ui.workers",
    "ConfirmBridge": "ui.workers",
}

__all__ = list(_EXPORTS)


def __getattr__(name: str):
    module_name = _EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(importlib.import_module(module_name), name)
    globals()[name] = value  # 缓存：之后访问不再经过 __getattr__
    return value