"""UI 层：立绘窗口、对话窗口、后台工作线程。

第 0 周只做拆分，不改交互：
- mascot_window.py  桌面立绘，负责拖拽、状态切换、天气联动
- chat_window.py    输入框 + 回复区 + 聊天记录窗
- workers.py        把阻塞的模型调用丢到 QThread，结果用信号回主线程
"""

from ui.chat_window import ChatHistoryWindow, ChatWindow
from ui.mascot_window import DesktopMascot
from ui.workers import AIWorker

__all__ = ["DesktopMascot", "ChatWindow", "ChatHistoryWindow", "AIWorker"]