"""对话窗口 + 聊天记录窗。

交互逻辑与原来的 main.py:200-449 一致：空格说话、/ja /zh 切朗读语言、
"再见"暂停、"退出"关窗、回复逐字打出来。拆分后只把全局变量换成 runtime。
"""

from __future__ import annotations

import html
import json
import threading

from PyQt6.QtCore import Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QAction, QFont
from PyQt6.QtWidgets import (
    QHBoxLayout,
    QLineEdit,
    QMainWindow,
    QMenu,
    QPushButton,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

import app_config
import runtime
from agent.trace import AgentResult, JsonlTrace
from core.logging_setup import logger
from core.tts import check_api, speak, translate_for_tts
import core.tts as tts_mod
from memory.long_term import LongTermMemory
from memory.reflection import ReflectionStore
from memory.short_term import ShortTermMemory
from ui.workers import AgentWorker, ConfirmBridge
from voice_input import start_listening, voice_input_async

TYPEWRITER_INTERVAL_MS = 50  # 每 50ms 打一个字

# Step 状态 → (图标, 中文标签, 颜色)；status 原文也一并显示，方便验收与排查
_STEP_DISPLAY = {
    "ok": ("✓", "成功", "#2e7d32"),
    "error": ("✗", "出错", "#c62828"),
    "blocked": ("⛔", "已拦截", "#ad5d00"),
    "rejected": ("🚫", "用户拒绝", "#6a1b9a"),
    "parse_error": ("⚠", "参数解析失败", "#b26a00"),
}
_STEP_TEXT_LIMIT = 160


def _one_line(text: str, limit: int = _STEP_TEXT_LIMIT) -> str:
    """侧栏里每条 Step 只占有限高度：压成一行，超长截断。"""
    flat = " ".join(str(text).split())
    if len(flat) > limit:
        return flat[: limit - 1] + "…"
    return flat


class ChatHistoryWindow(QMainWindow):
    """右侧半透明记录窗，用来观察系统在后台做了什么。"""

    def __init__(self) -> None:
        super().__init__()
        self._drag_offset = None
        self.resize(400, 400)
        self.move(1060, 550)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)

        central = QWidget()
        self.setCentralWidget(central)
        central.installEventFilter(self)
        layout = QVBoxLayout(central)
        layout.setContentsMargins(8, 8, 8, 8)

        self.text_display = QTextEdit()
        self.text_display.setReadOnly(True)
        self.text_display.setFont(QFont("微软雅黑", 11))
        self.text_display.setStyleSheet(
            "QTextEdit{background:qlineargradient(x1:0,y1:0,x2:0,y2:1,"
            "stop:0 rgba(255,252,245,0.95),stop:1 rgba(240,235,225,0.88));"
            "border:1px solid rgba(180,170,140,0.4);border-radius:10px;"
            "padding:8px;color:#4a4038;}"
        )
        layout.addWidget(self.text_display)

    def append(self, msg: str) -> None:
        self.text_display.append(msg)

    def append_step(self, step: dict) -> None:
        """把一条 Step 渲染成带状态色的侧栏记录（只在主线程调用）。"""
        status = str(step.get("status") or "error")
        icon, label, color = _STEP_DISPLAY.get(status, ("•", status, "#4a4038"))
        idx = int(step.get("idx", 0)) + 1
        tool = str(step.get("tool") or "（未知工具）")
        elapsed = float(step.get("elapsed") or 0.0)
        elapsed_html = f" · {elapsed:.2f}s" if elapsed > 0 else ""

        args = step.get("args") or {}
        try:
            args_text = json.dumps(args, ensure_ascii=False, sort_keys=True, default=str)
        except (TypeError, ValueError):
            args_text = str(args)
        result_text = step.get("result") or step.get("output") or "（无输出）"

        head = (
            f'<span style="color:{color};font-weight:600;">'
            f"[Step {idx}] {icon} {html.escape(status)} · {html.escape(label)}</span>"
            f' <span style="color:#7a6f60;">{html.escape(tool)}{elapsed_html}</span>'
        )
        body = (
            f'<span style="color:#8a7f70;">参数：</span>'
            f'<span style="color:#4a4038;">{html.escape(_one_line(args_text))}</span><br>'
            f'<span style="color:{color};">结果：</span>'
            f'<span style="color:#4a4038;">{html.escape(_one_line(str(result_text)))}</span>'
        )
        self.text_display.append(f"{head}<br>{body}")

    def eventFilter(self, obj, event) -> bool:
        if (
            event.type() == event.Type.MouseButtonPress
            and event.button() == Qt.MouseButton.LeftButton
        ):
            self.windowHandle().startSystemMove()
            return True
        return super().eventFilter(obj, event)


class ChatWindow(QMainWindow):
    play_started = pyqtSignal(str)
    voice_result = pyqtSignal(str)

    def __init__(self, mascot_window) -> None:
        super().__init__()
        self.mascot_win = mascot_window
        self.history_win = ChatHistoryWindow()
        self.history_win.show()

        self.play_started.connect(self._on_play_started)
        self.voice_result.connect(self._on_voice_result)
        self._bind_tts_log()

        self._worker: AgentWorker | None = None
        self._pending_task = ""
        # 新 Agent 链路自己的短期记忆：只保存最近成功的最终问答，不与 runtime.history 混用
        self._memory = ShortTermMemory()
        # 长期记忆（SQLite 画像 + FTS5 经验库）：默认 data/memory.db；初始化失败就按无记忆运行
        try:
            self._long_term: LongTermMemory | None = LongTermMemory()
        except Exception as err:  # 库文件损坏 / 无权限：不能让主窗口起不来
            logger.warning(f"[chat] 长期记忆初始化失败，本次按无记忆运行: {err}")
            self._long_term = None
        # 失败案例表（与长期记忆同库 data/memory.db）：任务失败后复盘用，不进提示词
        try:
            self._reflection: ReflectionStore | None = ReflectionStore()
        except Exception as err:
            logger.warning(f"[chat] 失败案例表初始化失败，本次不做失败复盘: {err}")
            self._reflection = None
        # 两者都必须在主线程创建：bridge 的槽要在主线程弹窗
        self._bridge = ConfirmBridge(self)
        self._tracer = JsonlTrace()
        self.is_recording = False

        # 让主窗口能接收键盘事件，否则 "按住空格说话" 不会触发
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.resize(434, 280)
        self.move(600, 550)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)

        central_widget = QWidget()
        self.setCentralWidget(central_widget)
        layout = QVBoxLayout(central_widget)
        layout.setContentsMargins(20, 8, 20, 20)

        top_bar = QHBoxLayout()
        top_bar.addStretch()
        self.menu_btn = QPushButton("☰")
        self.menu_btn.setFixedSize(28, 28)
        # 按钮不抢键盘焦点，否则点完菜单就没法按空格说话了
        self.menu_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.menu_btn.setStyleSheet(
            "QPushButton{background:rgba(255,255,255,0.7);border-radius:6px;font-size:14px;}"
            "QPushButton:hover{background:rgba(255,255,255,0.95);}"
        )
        self.menu_btn.clicked.connect(self.show_menu)
        top_bar.addWidget(self.menu_btn)
        layout.addLayout(top_bar)

        self.reply_display = QTextEdit()
        self.reply_display.setReadOnly(True)
        self.reply_display.setFont(QFont("微软雅黑", 12))
        self.reply_display.setStyleSheet(
            "QTextEdit{background:rgba(255,255,255,0.82);"
            "border:1px solid rgba(255,255,255,0.5);"
            "border-radius:14px;padding:14px;color:#3a3a3a;font-size:13px;}"
        )
        self.reply_display.mousePressEvent = lambda e: self.setFocus()
        layout.addWidget(self.reply_display)

        self.input_box = QLineEdit()
        self.input_box.setPlaceholderText("输入对话，/ja切换日语 /zh切换汉语")
        self.input_box.setStyleSheet(
            "QLineEdit{background:rgba(255,255,255,0.88);"
            "border:1px solid rgba(200,190,210,0.6);border-radius:10px;"
            "padding:10px 14px;color:#3a3a3a;font-size:13px;}"
            "QLineEdit:focus{border:1px solid rgba(160,140,190,0.8);"
            "background:rgba(255,255,255,0.96);}"
        )
        self.input_box.returnPressed.connect(self.send_message)
        layout.addWidget(self.input_box)

        check_api()  # 启动时探一次 GPT-SoVITS 服务，日志里能看到连没连上
        self.setFocus()

    # ------------------------------------------------------------ 焦点

    def mousePressEvent(self, event) -> None:
        self.setFocus()
        super().mousePressEvent(event)

    def keyPressEvent(self, event) -> None:
        if event.isAutoRepeat():
            return
        if self.input_box.hasFocus():  # 正在打字时不拦截按键
            super().keyPressEvent(event)
            return

        if event.key() == Qt.Key.Key_Escape and self.is_recording:
            self.is_recording = False
            self.reply_display.setPlainText("已取消语音输入")
            self._log_history("【语音】已取消本次语音输入\n")
            event.accept()
            return

        if event.key() == Qt.Key.Key_Space and not self.is_recording:
            self.is_recording = True
            start_listening()
            self.reply_display.setPlainText("按住空格说话，松开发送 | ESC取消")
            self._log_history("【语音】开始收音...\n")
            event.accept()
            return

        super().keyPressEvent(event)

    def keyReleaseEvent(self, event) -> None:
        if event.isAutoRepeat():
            return
        if self.input_box.hasFocus():
            super().keyReleaseEvent(event)
            return

        if event.key() == Qt.Key.Key_Space and self.is_recording:
            self.reply_display.setPlainText("正在识别语音...")
            self._log_history("【语音】停止收音，识别中...\n")
            voice_input_async(self._voice_callback)
            self.is_recording = False
            event.accept()
            return

        super().keyReleaseEvent(event)

    # -------------------------------------------------------- 语音回调

    def _voice_callback(self, text: str) -> None:
        self.voice_result.emit(text)

    def _on_voice_result(self, text: str) -> None:
        fail_words = ["未检测到", "无法识别", "网络异常", "出错"]
        if any(word in text for word in fail_words):
            self.reply_display.setPlainText(f"语音识别失败：{text}")
            self._log_history(f"【语音失败】{text}\n")
            return
        self.input_box.setText(text)
        self.send_message()

    # ------------------------------------------------------------ 菜单

    def show_menu(self) -> None:
        menu = QMenu(self)
        history_action = QAction("隐藏聊天记录", self)
        history_action.setCheckable(True)
        history_action.setChecked(not self.history_win.isVisible())
        history_action.triggered.connect(self.toggle_history)
        menu.addAction(history_action)

        chat_action = QAction("隐藏聊天框", self)
        chat_action.setCheckable(True)
        chat_action.setChecked(not self.isVisible())
        chat_action.triggered.connect(self.toggle_chat)
        menu.addAction(chat_action)

        menu.exec(self.menu_btn.mapToGlobal(self.menu_btn.rect().bottomLeft()))

    def toggle_history(self, hide: bool) -> None:
        if hide:
            self.history_win.hide()
        else:
            self.history_win.show()

    def toggle_chat(self, hide: bool) -> None:
        if hide:
            self.hide()
        else:
            self.show()

    # ------------------------------------------------------------ 日志

    def _bind_tts_log(self) -> None:
        # TTS 模块自己的日志也倒进记录窗，方便看合成/播放进度
        win = self.history_win
        tts_mod._log = lambda *a: win.append(" ".join(str(x) for x in a))

    def _log_history(self, msg: str) -> None:
        self.history_win.append(msg)

    # -------------------------------------------------------- 发送消息

    def send_message(self) -> None:
        user_text = self.input_box.text().strip()
        if not user_text:
            return

        self._log_history(f"你：{user_text}")
        self.input_box.clear()

        # 指令：退出
        if user_text == "退出":
            self.history_win.close()
            self.mascot_win.close()
            self.close()
            return

        # 指令：再见
        if user_text == "再见":
            self.mascot_win.switch_exit()
            self.reply_display.setPlainText(
                "薇尔莉特：纸墨暂且收置一旁，愿思念伴你左右，再会。"
            )
            self._log_history(
                "【系统】AI 对话已暂停，窗口保留。随时可继续输入对话唤醒薇尔莉特。\n"
            )
            runtime.paused = True
            if len(runtime.history) > 8:
                runtime.history = runtime.history[-8:]
            return

        if runtime.paused:
            self._log_history("【系统】薇尔莉特已唤醒，对话恢复。\n")
            runtime.paused = False

        if user_text == "/ja":
            runtime.tts_lang = "ja"
            self._log_history("【系统】朗读切换为日语\n")
            return

        if user_text == "/zh":
            runtime.tts_lang = "zh"
            self._log_history("【系统】朗读切换为汉语\n")
            return

        # 第 2 周：切到 ReAct 主循环；循环在 QThread 里跑，不阻塞 UI。
        self.input_box.setEnabled(False)
        self.input_box.setPlaceholderText("薇尔莉特正在书写中...")
        self.mascot_win.switch_think()
        self._pending_task = user_text
        self._worker = AgentWorker(
            user_text,
            system_prompt=runtime.get_full_prompt(),
            history=self._memory.messages(),
            memory=self._long_term,
            reflection=self._reflection,
            bridge=self._bridge,
            tracer=self._tracer,
        )
        self._worker.step_ready.connect(self._on_step)
        self._worker.result_ready.connect(self._on_result)
        self._worker.error_ready.connect(self._on_error)
        self._worker.start()

    # ------------------------------------------------------------ Agent 执行过程

    def _on_step(self, step: dict) -> None:
        """主线程槽：每完成一次工具尝试，侧栏追加一条带状态的记录。"""
        self.history_win.append_step(step)

    def _on_result(self, result: AgentResult) -> None:
        """主线程槽：Agent 任务结束（成功走回复；失败显示兜底文案并留技术日志）。"""
        if result.ok:
            if self._pending_task:
                self._memory.add_turn(self._pending_task, result.answer)
            self._pending_task = ""
            self._on_reply(result.answer)
            return

        self._pending_task = ""
        detail = result.error or result.answer or "任务未完成"
        logger.warning(f"[chat] Agent 任务失败: {detail}")
        self._log_history(f"【异常】{detail}\n")
        self.reply_display.setPlainText(f"薇尔莉特：{result.answer or detail}")
        self._restore_input()

    # ------------------------------------------------------------ 回复

    def _on_reply(self, answer: str) -> None:
        self._log_history(f"薇尔莉特：{answer}\n")

        if app_config.ENABLE_TTS:
            if runtime.tts_lang == "ja" and not any(
                "\u3040" <= c <= "\u30ff" for c in answer
            ):
                text_speak, actual_lang = translate_for_tts(answer, runtime.tts_lang)
            else:
                text_speak, actual_lang = answer, runtime.tts_lang

            played = threading.Event()

            def _on_play() -> None:
                played.set()
                self.play_started.emit(answer)

            def _on_finish() -> None:
                # TTS 服务没开 / 没有有效句子 / 全部合成失败时，降级为纯文字显示
                if not played.is_set():
                    self.play_started.emit(answer)

            # 立绘回待机由 mascot 自己的 60s 计时器负责，这里只管触发"开始说话"
            try:
                speak(
                    text_speak,
                    lang=actual_lang,
                    on_play=_on_play,
                    on_audio_finish=_on_finish,
                )
            except Exception:
                logger.exception("[chat] TTS 启动异常，降级为纯文字回复")
                self.play_started.emit(answer)
        else:
            self.reply_display.setPlainText(f"薇尔莉特：{answer}")
            self._restore_input()

    def _on_play_started(self, text: str) -> None:
        self.mascot_win.switch_talk(text)
        self._typewriter("薇尔莉特：", text, 0)

    def _typewriter(self, prefix: str, full: str, idx: int) -> None:
        if idx == 0:
            self.reply_display.setPlainText(prefix)
        else:
            self.reply_display.setPlainText(f"{prefix}{full[:idx]}")
        if idx <= len(full):
            QTimer.singleShot(
                TYPEWRITER_INTERVAL_MS, lambda: self._typewriter(prefix, full, idx + 1)
            )
        else:
            self._restore_input()

    def _on_error(self, error_msg: str) -> None:
        self._pending_task = ""
        logger.warning(f"[chat] {error_msg}")
        self.reply_display.setPlainText(f"【异常】{error_msg}")
        self._log_history(f"【异常】{error_msg}\n")
        self._restore_input()

    def _restore_input(self) -> None:
        self.input_box.setEnabled(True)
        self.input_box.setPlaceholderText("输入对话，空格语音 | /ja日语 /zh汉语")
        self.setFocus()