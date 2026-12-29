"""对话窗口 + 聊天记录窗。

交互逻辑与原来的 main.py:200-449 一致：空格说话、/ja /zh 切朗读语言、
"再见"暂停、"退出"关窗、回复逐字打出来。拆分后只把全局变量换成 runtime。
"""

from __future__ import annotations

import html
import json
import threading
from pathlib import Path

from PyQt6.QtCore import Qt, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import QAction, QFont
from PyQt6.QtWidgets import (
    QHBoxLayout,
    QLineEdit,
    QMainWindow,
    QMenu,
    QPushButton,
    QTextBrowser,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

import app_config
import runtime
from agent.trace import AgentResult, JsonlTrace
from core import tts_service
from core.logging_setup import logger
from core.tts import (
    check_api,
    full_text_for_tts,
    is_read_aloud_request,
    speak,
    summarize_for_tts,
)
import core.tts as tts_mod
from memory.long_term import LongTermMemory
from memory.reflection import ReflectionStore
from memory.short_term import ShortTermMemory
from ui.artifacts import artifact_card_html, open_artifact
from ui.hotkey import GlobalHotkey
from ui.screenshot import (
    DEFAULT_SCREENSHOT_QUESTION,
    ScreenshotError,
    build_screenshot_task,
    capture_screen_image,
    cleanup_screenshots,
    clipboard_image,
    save_screenshot,
)
from ui.workers import AgentWorker, ConfirmBridge
from voice_input import cancel_listening, start_listening, stop_listening

TYPEWRITER_INTERVAL_MS = 50  # 每 50ms 打一个字
GREETING_IDLE_DELAY_MS = 2000  # 问候播完后保持说话立绘 2s，再回待机，避免尾音一停就跳图
SCREENSHOT_DELAY_MS = 200  # 先藏窗口，等桌面合成器重绘完再抓屏（太短可能把助手自己截进去）
IDLE_INPUT_PLACEHOLDER = "输入对话，空格语音 | /ja日语 /zh汉语 | 截图 Ctrl+Alt+S / Ctrl+V贴图"
SCREENSHOT_READY_PLACEHOLDER = "截图已就绪：输入问题后回车（空着直接回车用默认问题）"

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
    """右侧半透明记录窗：Step 尝试记录 + L2 告知 + 产物卡片（点击打开文件）。"""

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

        # 用 QTextBrowser 而不是 QTextEdit：它独有 anchorClicked 信号，产物卡片才能点
        self.text_display = QTextBrowser()
        self.text_display.setReadOnly(True)
        self.text_display.setOpenLinks(False)  # 点了别自己跳转（否则记录内容会被清掉）
        self.text_display.setOpenExternalLinks(False)
        self.text_display.anchorClicked.connect(self._on_anchor_clicked)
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
        # 产物卡片：工具写出了哪些文件（write_file / document_writer），点文件名用默认程序打开
        for path in step.get("artifacts") or []:
            self.text_display.append(artifact_card_html(str(path)))

    def _on_anchor_clicked(self, url: QUrl) -> None:
        """主线程槽：产物卡片被点 → 用系统默认程序打开；打不开就把原因写在侧栏。"""
        ok, message = open_artifact(url.toLocalFile())
        if ok:
            logger.info(f"[chat] {message}")
            return
        self.append(f'<span style="color:#c62828;">【产物】{html.escape(message)}</span>')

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
    voice_partial = pyqtSignal(str)  # 流式增量文本（边说边出字；后台线程 emit → 主线程槽）
    tts_status = pyqtSignal(str)  # 语音状态文本（服务就绪 / 预热完成 / 播报进度）
    # 开机问候：播报线程（main 的看门线程 → core.tts.announce_greeting）只 emit 这两个信号，
    # 由主线程槽切立绘（控件只能在主线程碰）。与回答播报共用同一套「说话 / 待机」立绘。
    greeting_started = pyqtSignal()
    greeting_finished = pyqtSignal()

    def __init__(self, mascot_window) -> None:
        super().__init__()
        self.mascot_win = mascot_window
        self.history_win = ChatHistoryWindow()
        self.history_win.show()

        self.play_started.connect(self._on_play_started)
        self.voice_result.connect(self._on_voice_result)
        self.voice_partial.connect(self._on_voice_partial)
        self.tts_status.connect(self._on_tts_status)
        self.greeting_started.connect(self._on_greeting_started)
        self.greeting_finished.connect(self._on_greeting_finished)
        self._bind_tts_log()

        self._worker: AgentWorker | None = None
        self._pending_task = ""
        # 截图链路：待发送截图路径 / 是否正在“隐藏→截屏→恢复”中
        self._pending_screenshot: str | None = None
        self._screenshot_in_progress = False
        self._hotkey: GlobalHotkey | None = None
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
        # 语音会话状态机（见 _begin_voice_input / _cancel_voice_input / _on_voice_result）：
        #   _voice_active      一次语音输入还没收尾（按住空格的「收音中」或松键后的「识别中」）——ESC 只看它，
        #                      所以两个阶段都能取消；取消 / 出终稿 / 失败 / 关闭窗口都归 False；
        #   _voice_final_seen  本次是否已出过终稿（静音端点先出终稿的话，松键就不必再 stop 一次）；
        #   _voice_partial_text 已经推进输入框的半截草稿（取消时只清自己的，不动用户手打的字）。
        self._voice_active = False
        self._voice_partial_text = ""
        self._voice_final_seen = False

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
        self.input_box.setPlaceholderText(IDLE_INPUT_PLACEHOLDER)
        self.input_box.setStyleSheet(
            "QLineEdit{background:rgba(255,255,255,0.88);"
            "border:1px solid rgba(200,190,210,0.6);border-radius:10px;"
            "padding:10px 14px;color:#3a3a3a;font-size:13px;}"
            "QLineEdit:focus{border:1px solid rgba(160,140,190,0.8);"
            "background:rgba(255,255,255,0.96);}"
        )
        self.input_box.returnPressed.connect(self.send_message)
        # Ctrl+V 贴图：剪贴板里是图片就接成待发截图（否则照常粘贴文字），见 eventFilter
        self.input_box.installEventFilter(self)
        layout.addWidget(self.input_box)

        # 启动时探一次 GPT-SoVITS：连不上要等满 3s 超时，放后台线程，别卡窗口第一次绘制
        # （探到没有也没关系：看门线程会等它真就绪再预热 + 播问候）
        threading.Thread(target=check_api, name="tts-api-check", daemon=True).start()
        self._setup_hotkey()
        self.setFocus()

    # ------------------------------------------------------------ 焦点

    def mousePressEvent(self, event) -> None:
        self.setFocus()
        super().mousePressEvent(event)

    def keyPressEvent(self, event) -> None:
        if event.isAutoRepeat():
            return
        key = event.key()
        # ESC 取消放在最前面：收音中 / 松键后的「识别中」都算一次没结束的语音会话（_voice_active），
        # 不受下面「输入框有焦点就不拦键」的影响——否则点过输入框（如截图后自动聚焦）ESC 就失灵了。
        if key == Qt.Key.Key_Escape and self._voice_active:
            self._cancel_voice_input()
            event.accept()
            return
        if self.input_box.hasFocus():
            # 正在打字：输入框是「打字区」，空格就是打空格，绝不收音（QLineEdit 自己会吃掉空格，
            # 事件本就不会冒到这里的 keyPressEvent；这条 return 是兜底，别让空格分支有机会跑到）
            super().keyPressEvent(event)
            return

        if key == Qt.Key.Key_Space and not self.is_recording:
            # 输入框不可用（「薇尔莉特正在书写中...」/ 上一条还在跑）时也不收音：说了也发不出去
            # （send_message 开头会因 worker 还在跑把消息丢掉），不如别开这次会话。
            if not self.input_box.isEnabled():
                event.accept()
                return
            # 空格只在「没按着」时开新会话；若此刻还在上一次的「识别中」（还没出终稿），
            # 这一次空格等于放弃那一句、重新收音（和旧行为一致：不能让上一句的终稿顶着新会话发出去）
            if self._voice_active:
                cancel_listening()
                self._clear_voice_partial()
            self._begin_voice_input()
            event.accept()
            return

        super().keyPressEvent(event)

    def keyReleaseEvent(self, event) -> None:
        if event.isAutoRepeat():
            return
        # 收音会话的松键收尾先判：哪怕焦点此刻跑到了输入框，也要把这次会话收掉。
        if event.key() == Qt.Key.Key_Space and self.is_recording:
            self.is_recording = False
            if not self._voice_final_seen:
                # 还没出终稿（静音端点没触发）：让收音线程收尾，终稿经 voice_result 送回。
                # 从这里到终稿到达之前是「识别中」：_voice_active 仍为 True，按 ESC 照样能取消。
                self.reply_display.setPlainText("正在识别语音...（ESC 取消）")
                self._log_history("【语音】停止收音，识别中...\n")
                stop_listening()
            # 终稿若已在按住期间由静音端点自动送达并发送，松开按键就不再重复处理
            event.accept()
            return

        super().keyReleaseEvent(event)

    # -------------------------------------------------------- 语音会话状态机

    def _begin_voice_input(self) -> None:
        """空格按下：开一次语音会话（收音中）。"""
        self.is_recording = True
        self._voice_active = True
        self._voice_final_seen = False
        self._voice_partial_text = ""
        start_listening(
            on_partial=self._voice_partial_callback,
            on_final=self._voice_callback,
        )
        self.reply_display.setPlainText(
            "按住空格说话，说完停顿 0.8 秒或松开发送 | ESC 取消"
        )
        self._log_history("【语音】开始收音...\n")

    def _cancel_voice_input(self) -> None:
        """ESC：作废本次语音输入（收音中 / 识别中都行）。

        两件事都要做才算真取消：
        - cancel_listening()：作废 voice_input 那边的会话，录音线程退出且终稿不再回调；
        - UI 状态复位：_voice_active=False 之后，取消前已经 emit、还排在 Qt 队列里的迟到终稿
          会在 _on_voice_result 开头被直接丢掉——不会「取消了还是把话发出去」。
        """
        self.is_recording = False
        self._voice_active = False
        self._voice_final_seen = True
        cancel_listening()  # 作废本次会话：录音线程退出，终稿不再回调
        self._clear_voice_partial()
        self.reply_display.setPlainText("已取消语音输入")
        self._log_history("【语音】已取消本次语音输入\n")

    # -------------------------------------------------------- 语音回调

    def _voice_partial_callback(self, text: str) -> None:
        """收音线程的增量回调：只转成 Qt 信号（跨线程不能直接碰控件）。"""
        self.voice_partial.emit(text)

    def _voice_callback(self, text: str) -> None:
        """收音线程的终稿回调（静音断句 / 松开空格 / 识别失败都走这里）。"""
        self.voice_result.emit(text)

    def _on_voice_partial(self, text: str) -> None:
        """主线程槽：边说边把增量文本推进输入框（只显示，不发送）。"""
        if not self.is_recording:
            return
        self._voice_partial_text = text
        self.input_box.setText(text)

    def _clear_voice_partial(self) -> None:
        """清掉流式识别留在输入框里的半截草稿（用户自己打的字不动）。"""
        if self._voice_partial_text and self.input_box.text() == self._voice_partial_text:
            self.input_box.clear()
        self._voice_partial_text = ""

    def _on_voice_result(self, text: str) -> None:
        if not self._voice_active:
            return  # 已取消 / 已收尾之后才到的终稿：丢弃，不发消息也不改界面
        # 到终稿 = 这次会话结束。静音端点可能在空格还按着的时候就送终稿，这里一并把「收音中」复位
        # （否则 _voice_active 一直是 True：之后按 ESC 会误显示「已取消」，空格也开不了下一次会话）
        self.is_recording = False
        self._voice_active = False
        self._voice_final_seen = True
        fail_words = ["未检测到", "无法识别", "网络异常", "出错", "未找到"]
        if any(word in text for word in fail_words):
            self.reply_display.setPlainText(f"语音识别失败：{text}")
            self._log_history(f"【语音失败】{text}\n")
            self._clear_voice_partial()
            return
        self._voice_partial_text = ""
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

        # 第二个截图入口：系统截图（Win+Shift+S）→ 回输入框 Ctrl+V 贴图（等价于菜单这一项）
        paste_action = QAction("贴入剪贴板图片", self)
        paste_action.triggered.connect(lambda: self._attach_clipboard_image())
        menu.addAction(paste_action)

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
        # 语音相关的两路文本都倒进记录窗（用户看得见）：
        #   ① core.tts 自己的日志（合成/播放进度）→ 接管 tts_mod._log
        #   ② main 看门线程的语音状态（服务就绪 / 预热完成 / 开机播报）→ tts_service.subscribe
        # 两路都来自后台线程：统一 emit tts_status 信号（队列连接 → 主线程槽写控件），
        # 不直接碰 QTextEdit（Qt 控件不是线程安全的）。
        tts_mod._log = lambda *a: self.tts_status.emit(" ".join(str(x) for x in a))
        tts_service.subscribe(self.tts_status.emit)

    def _on_tts_status(self, msg: str) -> None:
        """主线程槽：语音状态文本进记录窗。"""
        if not msg.endswith("\n"):
            msg += "\n"
        self._log_history(msg)

    def _log_history(self, msg: str) -> None:
        self.history_win.append(msg)

    # -------------------------------------------------------- 全局截图热键

    def _setup_hotkey(self) -> None:
        """在窗口初始化时注册全局截图热键；失败只提示，不影响聊天主链路。"""
        hotkey = GlobalHotkey(app_config.SCREENSHOT_HOTKEY, self)
        # 信号从热键后台线程发出；Qt 会把槽排队到主线程，trigger_screenshot 才能碰窗口/QScreen
        hotkey.activated.connect(self.trigger_screenshot)
        ok, reason = hotkey.start()
        if ok:
            self._hotkey = hotkey
            self._log_history(
                f"【热键】{app_config.SCREENSHOT_HOTKEY} 已就绪：按一下截图，再输入问题或直接回车。\n"
            )
            return
        logger.warning(f"[chat] 全局截图热键不可用: {reason}")
        self._log_history(f"【热键】不可用：{reason}\n")
        hotkey.deleteLater()

    def trigger_screenshot(self) -> None:
        """主线程入口：藏起助手 → 等一帧 → 抓主屏 → 落盘 → 恢复窗口并记住待发截图。

        这是热键槽，也可以从菜单/测试直接调用。真正的抓屏放在 ``_finish_screenshot``，
        由 ``QTimer.singleShot`` 延后一点执行，给系统时间把“立绘 / 对话框 / 侧栏”从画面上擦掉。
        """
        if self._screenshot_in_progress:
            return
        if self._worker is not None and self._worker.isRunning():
            self.reply_display.setPlainText("截图前请先等当前任务完成。")
            self._log_history("【截图】当前 Agent 任务还在执行，本次不截屏。\n")
            logger.info("[chat] 截图热键触发，但当前任务还在执行：本次不截屏")
            return

        logger.info("[chat] 截图热键触发：先隐藏窗口，稍后抓主屏")
        self._screenshot_in_progress = True
        history_was_visible = self.history_win.isVisible()
        mascot_was_visible = self.mascot_win.isVisible()

        # 助手几个窗口都是置顶窗，不藏起来一定会挡住要截的报错/网页
        self.hide()
        self.history_win.hide()
        self.mascot_win.hide()

        QTimer.singleShot(
            SCREENSHOT_DELAY_MS,
            lambda: self._finish_screenshot(history_was_visible, mascot_was_visible),
        )

    def _finish_screenshot(self, history_was_visible: bool, mascot_was_visible: bool) -> None:
        """延迟后的主线程真正抓屏；无论成功失败都恢复窗口。"""
        error_message = ""
        saved_path: Path | None = None
        try:
            image = capture_screen_image()
            saved_path = save_screenshot(image)
            cleanup_screenshots()
        except (ScreenshotError, OSError) as err:
            error_message = str(err)
        except Exception as err:  # 极端情况（显卡驱动/Qt 异常）也不能让窗口一直隐身
            logger.exception("[chat] 截屏出现未预期异常")
            error_message = f"截屏失败：{type(err).__name__}: {err}"
        finally:
            # 截图完成后用户要接着提问，所以聊天框始终恢复显示（哪怕原本是隐藏的）；
            # 侧栏和立绘恢复成截图前的可见状态，不擅自改用户设置。
            self.show()
            self.raise_()
            self.activateWindow()
            if history_was_visible:
                self.history_win.show()
            if mascot_was_visible:
                self.mascot_win.show()
            self._screenshot_in_progress = False

        if saved_path is not None:
            self._pending_screenshot = str(saved_path)
            logger.info(f"[chat] 截图已保存并挂为待发截图：{saved_path}")
            self.input_box.setEnabled(True)
            self.input_box.setPlaceholderText(SCREENSHOT_READY_PLACEHOLDER)
            self.input_box.setFocus()
            self._log_history(
                f"【截图】已保存：{saved_path.name}，等待发送；输入问题后回车即可（直接回车用默认问题）。\n"
            )
            return

        logger.warning(f"[chat] 截图失败：{error_message}")
        self._log_history(f"【截图失败】{error_message}\n")
        self.reply_display.setPlainText(f"截图失败：{error_message}")
        if self._pending_screenshot is None:
            self.input_box.setPlaceholderText(IDLE_INPUT_PLACEHOLDER)
        self.input_box.setFocus()

    # -------------------------------------------------------- 剪贴板贴图

    def eventFilter(self, obj, event) -> bool:
        """输入框上的按键（在 QLineEdit 处理之前先看一眼）：

        - 语音会话进行中按 ESC：取消本次语音输入（焦点在输入框里也生效——QLineEdit 会先吃掉部分按键，
          不能指望事件再冒泡到 keyPressEvent；吞掉事件后 QLineEdit 也不会再处理这个 ESC）；
        - Ctrl+V：剪贴板里是图片就接成待发截图；是文字就放行默认粘贴。
          这样系统截图（Win+Shift+S，框选/窗口/标注都比抓主屏顺手）也能一键进同一条
          describe_image 链路：截完回输入框按 Ctrl+V → 输入框提示「截图已就绪」→ 回车发送。
        """
        if obj is self.input_box and event.type() == event.Type.KeyPress:
            if (
                event.key() == Qt.Key.Key_Escape
                and not event.isAutoRepeat()
                and self._voice_active
            ):
                self._cancel_voice_input()
                return True  # 已取消：吞掉 ESC，别让 QLineEdit 再处理
            if (
                event.key() == Qt.Key.Key_V
                and event.modifiers() & Qt.KeyboardModifier.ControlModifier
                and self._attach_clipboard_image()
            ):
                return True  # 已按图片处理：吞掉事件，别让 QLineEdit 再把图片当文本粘贴
        return super().eventFilter(obj, event)

    def _attach_clipboard_image(self) -> bool:
        """把剪贴板里的图片接成「待发截图」，返回是否真的接上了（没图返回 False）。"""
        if self._worker is not None and self._worker.isRunning():
            self._log_history("【截图】当前 Agent 任务还在执行，本次不贴图。\n")
            return False

        image = clipboard_image()
        if image is None:
            return False  # 剪贴板里没有图片：让 Ctrl+V 照常粘贴文字

        try:
            saved_path = save_screenshot(image)
            cleanup_screenshots()
        except (ScreenshotError, OSError) as err:
            logger.warning(f"[chat] 剪贴板贴图失败：{err}")
            self._log_history(f"【截图失败】{err}\n")
            self.reply_display.setPlainText(f"贴图失败：{err}")
            return True

        self._pending_screenshot = str(saved_path)
        logger.info(f"[chat] 剪贴板图片已存为待发截图：{saved_path}")
        self.input_box.setEnabled(True)
        self.input_box.setPlaceholderText(SCREENSHOT_READY_PLACEHOLDER)
        self.input_box.setFocus()
        self._log_history(
            f"【截图】已从剪贴板读取图片：{saved_path.name}，等待发送；输入问题后回车即可（直接回车用默认问题）。\n"
        )
        return True

    # -------------------------------------------------------- 发送消息

    def send_message(self) -> None:
        """把输入框内容（或待发截图）送进 AgentWorker；纯命令仍走原逻辑。"""
        if self._worker is not None and self._worker.isRunning():
            # 语音输入不经过被禁用的输入框，可能在上一条还没跑完时送进来：挡在这里
            self._log_history("【提示】上一条任务还在执行，本次消息未发送。\n")
            return
        user_text = self.input_box.text().strip()
        pending = self._pending_screenshot
        if not user_text and not pending:
            return

        # 有截图但没文字时，回车用默认问题；记忆里存用户的问题，不存内部附件提示
        display_text = user_text or DEFAULT_SCREENSHOT_QUESTION
        self._log_history(f"你：{display_text}")
        self.input_box.clear()

        # 指令：退出（有截图时也按指令处理，不把“退出”当成看图问题）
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

        # 文本模型看不到图片本身：把路径和“先调 describe_image”的提示拼进 task。
        # 这一步只发生在 UI → AgentWorker 的边界；短期记忆仍只保存用户问题（display_text）。
        agent_task = user_text
        if pending:
            agent_task = build_screenshot_task(user_text, pending)
            self._pending_screenshot = None
            self._log_history(f"【截图】已随本条消息发送：{Path(pending).name}\n")

        # 第 2 周：切到 ReAct 主循环；循环在 QThread 里跑，不阻塞 UI。
        self.input_box.setEnabled(False)
        self.input_box.setPlaceholderText("薇尔莉特正在书写中...")
        self.mascot_win.switch_think()
        self._pending_task = display_text if pending else user_text
        self._worker = AgentWorker(
            agent_task,
            system_prompt=runtime.get_full_prompt(),
            history=self._memory.messages(),
            memory=self._long_term,
            reflection=self._reflection,
            bridge=self._bridge,
            tracer=self._tracer,
        )
        self._worker.step_ready.connect(self._on_step)
        self._worker.notice_ready.connect(self._on_notice)
        self._worker.result_ready.connect(self._on_result)
        self._worker.error_ready.connect(self._on_error)
        self._worker.start()

    # ------------------------------------------------------------ Agent 执行过程

    def _on_step(self, step: dict) -> None:
        """主线程槽：每完成一次工具尝试，侧栏追加一条带状态的记录。"""
        self.history_win.append_step(step)

    def _on_notice(self, tool_name: str, args: dict) -> None:
        """主线程槽：L2 可撤销写工具执行前，在侧栏发一条告知。"""
        try:
            args_text = json.dumps(args, ensure_ascii=False, sort_keys=True, default=str)
        except (TypeError, ValueError):
            args_text = str(args)
        self._log_history(
            f"【告知】即将执行 L2 可撤销操作：{tool_name}｜参数：{_one_line(args_text)}\n"
        )

    def _on_result(self, result: AgentResult) -> None:
        """主线程槽：Agent 任务结束（成功走回复；失败显示兜底文案并留技术日志）。"""
        if result.ok:
            question = self._pending_task
            if question:
                self._memory.add_turn(question, result.answer)
            self._pending_task = ""
            self._on_reply(result.answer, question)
            return

        self._pending_task = ""
        detail = result.error or result.answer or "任务未完成"
        logger.warning(f"[chat] Agent 任务失败: {detail}")
        self._log_history(f"【异常】{detail}\n")
        self.reply_display.setPlainText(f"薇尔莉特：{result.answer or detail}")
        self._restore_input()

    # ------------------------------------------------------------ 回复

    def _on_reply(self, answer: str, question: str = "") -> None:
        """回复上屏 + 朗读。`question` 是用户刚才那句话（判断是不是点名「朗读」→ 全文通道，见 10.14）。"""
        self._log_history(f"薇尔莉特：{answer}\n")

        # 回复区开始打字只允许启动一次（打字机 + 立绘切「说话」）；可能从后台线程被调，
        # play_started 是 Qt 信号 → 自动排队回主线程，控件只在主线程碰。
        started = {"done": False}

        def _start_text_once() -> None:
            if started["done"]:
                return
            started["done"] = True
            self.play_started.emit(answer)

        if not app_config.ENABLE_TTS:
            _start_text_once()
            return

        # 口播稿（回复区 / 侧栏仍显示全文）：
        #   - 默认（10.15 方案②）：短回答（≤2 句 或 ≤300 字，12.28 调高）整篇全念；长回答只念「首句 + 尾句
        #     （优先带小节标签的句子）+ 中间内容请查看回复区。」，整句边界切、绝不切半句；
        #   - 用户点名「朗读 / 读一下 / 念一遍」：念全文（10.14，去 markdown 后的正文，不摘要）。
        if is_read_aloud_request(question):
            spoken = full_text_for_tts(answer)
        else:
            spoken = summarize_for_tts(answer)
        if not spoken:
            _start_text_once()
            return

        # 「音频能播了，回复框才打字」：speak() 在第一段音频合成完、马上要开播的那一刻回调
        # on_play（后台线程 → play_started 信号 → 主线程 _on_play_started）。
        # 最新一条说了算（docs 10.13）：新问题一来，speak() 立刻打断上一段的朗读（旧的那条仍会
        # 回调 on_audio_finish → _start_text_once，所以它的文字照样会打出来，不会丢）。
        # 合成失败 / 抛异常 → on_audio_finish 兜底把文字打出来，回复区不能空着。
        # 中→日翻译交给 speak() 的后台线程做（内部 translate_for_tts），别在 UI 线程里卡。
        try:
            speak(
                spoken,
                lang=runtime.tts_lang,
                on_play=_start_text_once,
                on_audio_finish=_start_text_once,
            )
        except Exception:
            logger.exception("[chat] TTS 启动异常，本条只显示文字")
            _start_text_once()

    def _on_play_started(self, text: str) -> None:
        self.mascot_win.switch_talk(text)
        self._typewriter("薇尔莉特：", text, 0)

    # -------------------------------------------------------- 开机问候的立绘

    def _on_greeting_started(self) -> None:
        """主线程槽：开机问候要出声了 → 切「说话」立绘（和回答朗读同一个状态）。"""
        self.mascot_win.switch_talk()

    def _on_greeting_finished(self) -> None:
        """主线程槽：问候播完 → 先保留一小段说话立绘，再回「待机」。"""
        self.mascot_win.hold_talk(GREETING_IDLE_DELAY_MS)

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
        # 用户可能在回复期间又截了图：有待发截图时占位符要保留「截图已就绪」，别被待机文案盖掉
        placeholder = (
            SCREENSHOT_READY_PLACEHOLDER
            if self._pending_screenshot is not None
            else IDLE_INPUT_PLACEHOLDER
        )
        self.input_box.setPlaceholderText(placeholder)
        self.setFocus()

    def closeEvent(self, event) -> None:
        """窗口关闭时收尾：注销全局热键、作废录音会话、等 Agent 线程退出。

        进程里的东西分两类：
        - 子进程（main.py 拉起的 GPT-SoVITS）：由 main.py 的 finally 杀整棵进程树，不归这里管；
        - 进程内的线程，归这里管：
          * 热键线程阻塞在 GetMessageW 里，必须 PostThreadMessageW(WM_QUIT) 才会退出（否则泄漏）；
          * 录音线程是 daemon，作废会话后它不再回调（窗口都关了，别往控件发信号）；
          * AgentWorker 是 QThread（不是 daemon）：跑到一半就退出进程会触发 Qt 的
            “QThread: Destroyed while thread is still running” 直接 abort，所以先等它收尾。
        """
        if self._hotkey is not None:
            self._hotkey.stop()
            self._hotkey = None
        cancel_listening()
        worker = self._worker
        if worker is not None and worker.isRunning():
            worker.requestInterruption()
            if not worker.wait(3000):
                logger.warning("[chat] 关闭窗口时 AgentWorker 仍在运行（等 3s 未结束）")
        super().closeEvent(event)
