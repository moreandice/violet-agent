"""离屏自检：不起真实窗口，验证 PyQt6 / 立绘 / m2m100 都能加载。

用法（项目根目录下）：
    .\.venv\Scripts\python.exe smoke_ui.py

退出码 0 且打印 CLOSED OK 即为通过。真机上的置顶、透明、拖拽仍需人工确认。
"""

import os
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
os.chdir(ROOT)
sys.path.insert(0, ROOT)

# 必须在 import PyQt6 之前设置，否则会去连真实显示器
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.argv = ["smoke_ui"]


def main() -> int:
    from PyQt6.QtWidgets import QApplication

    app = QApplication(sys.argv)

    from ui.mascot_window import DesktopMascot
    from ui.chat_window import ChatWindow, GREETING_IDLE_DELAY_MS

    mascot = DesktopMascot()
    mascot.show()

    chat = ChatWindow(mascot)
    mascot.chat_win = chat
    chat.show()

    pixmaps = {
        "idle": mascot.pix_idle,
        "talk": mascot.pix_talk,
        "think": mascot.pix_think,
        "sleep": mascot.pix_exit,
    }
    print("WINDOW OK  " + "  ".join(f"{k}_null={v.isNull()}" for k, v in pixmaps.items()))
    print("placeholder:", chat.input_box.placeholderText())
    print("history_visible:", chat.history_win.isVisible())

    # 开机问候 → 立绘（走 ChatWindow 的信号，验证 main 里挂上去的那条链）：
    #   greeting_started → 主线程槽 switch_talk() → 贴 pix_talk；
    #   greeting_finished → 先多保持一小段说话立绘，延迟结束后再贴回 pix_idle；
    #   而且「说话期间天气查回来了（reload_all_pixmap）」不能把立绘闪回待机。
    from PyQt6.QtTest import QTest

    def _shown() -> int:
        return mascot.img_label.pixmap().cacheKey()      # 同一份图 copy 出来 cacheKey 不变

    chat.greeting_started.emit()
    QTest.qWait(50)
    greet_talk_ok = _shown() == mascot.pix_talk.cacheKey()
    mascot.reload_all_pixmap()                          # 模拟天气结果回来（真机在主线程槽 _apply_weather 里调）
    QTest.qWait(50)
    greet_hold_ok = _shown() == mascot.pix_talk.cacheKey()   # 说话中重载立绘 → 仍是「说话」
    chat.greeting_finished.emit()
    QTest.qWait(50)
    greet_linger_ok = _shown() == mascot.pix_talk.cacheKey()   # 刚播完不能立刻跳回待机
    QTest.qWait(GREETING_IDLE_DELAY_MS + 150)
    greet_idle_ok = _shown() == mascot.pix_idle.cacheKey()
    print(
        "greeting_sprite:",
        "OK" if (greet_talk_ok and greet_hold_ok and greet_linger_ok and greet_idle_ok) else "FAIL",
    )

    # 侧栏渲染验收：五种 Step 状态都必须能显示（走 ChatWindow 的槽，验证路由）
    demo_steps = [
        {"idx": 0, "tool": "get_weather", "args": {"city": "襄阳"}, "status": "ok", "elapsed": 0.12, "result": "襄阳今天晴"},
        {"idx": 1, "tool": "read_file", "args": {"path": "a.txt"}, "status": "error", "elapsed": 0.01, "result": "[工具执行失败] 文件不存在"},
        {"idx": 2, "tool": "echo", "args": {}, "status": "blocked", "result": "连续重复相同调用，已中断。"},
        {"idx": 3, "tool": "write_file", "args": {"path": "a.txt"}, "status": "rejected", "result": "[已取消] 用户拒绝了此操作"},
        {"idx": 4, "tool": "read_file", "args": {}, "status": "parse_error", "result": "[参数解析错误] arguments 不是合法 JSON"},
    ]
    for step in demo_steps:
        chat._on_step(step)
    plain = chat.history_win.text_display.toPlainText()
    missing = [s for s in ("ok", "error", "blocked", "rejected", "parse_error") if s not in plain]
    print("step_statuses:", "OK" if not missing else f"MISSING {missing}")

    # 产物卡片验收：造一个临时文件当产物，点击卡片应把 path 交给 open_artifact（这里打桩，不真开程序）
    import shutil
    import tempfile

    from PyQt6.QtCore import Qt, QUrl

    import ui.chat_window as chat_mod

    tmp_dir = tempfile.mkdtemp(prefix="smoke_artifact_")
    try:
        art = os.path.join(tmp_dir, "周报 示例.docx")
        with open(art, "wb") as f:
            f.write(b"x" * 2048)
        chat._on_step(
            {
                "idx": 5,
                "tool": "document_writer",
                "args": {"template": "weekly_report"},
                "status": "ok",
                "elapsed": 0.2,
                "result": "已生成周报",
                "artifacts": [art],
            }
        )
        opened: list = []
        original_open = chat_mod.open_artifact
        chat_mod.open_artifact = lambda path: (opened.append(path) or (True, "ok"))
        try:
            chat.history_win._on_anchor_clicked(QUrl.fromLocalFile(art))
        finally:
            chat_mod.open_artifact = original_open
        artifact_ok = (
            "周报 示例.docx" in chat.history_win.text_display.toPlainText()
            and len(opened) == 1
            and os.path.normpath(opened[0]) == os.path.normpath(art)  # toLocalFile() 是正斜杠
        )
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
    print("artifact_card:", "OK" if artifact_ok else "FAIL")

    # 截图链路（离线替身）：trigger_screenshot 应藏窗→抓图→落盘→记下待发路径并恢复窗口
    from pathlib import Path

    from PyQt6.QtGui import QColor, QImage
    from PyQt6.QtTest import QTest

    import app_config

    shot_dir = tempfile.mkdtemp(prefix="smoke_shot_")
    original_shot_dir = app_config.SCREENSHOT_DIR
    original_capture = chat_mod.capture_screen_image
    fake_image = QImage(320, 180, QImage.Format.Format_RGB32)
    fake_image.fill(QColor("#336699"))
    app_config.SCREENSHOT_DIR = Path(shot_dir)
    chat_mod.capture_screen_image = lambda: fake_image
    try:
        chat.trigger_screenshot()
        QTest.qWait(350)
        pending = chat._pending_screenshot or ""
        screenshot_ok = (
            bool(pending)
            and Path(pending).is_file()
            and "截图已就绪" in chat.input_box.placeholderText()
            and chat._screenshot_in_progress is False
            and chat.isVisible()
        )
    finally:
        app_config.SCREENSHOT_DIR = original_shot_dir
        chat_mod.capture_screen_image = original_capture
        shutil.rmtree(shot_dir, ignore_errors=True)
    print("screenshot_roundtrip:", "OK" if screenshot_ok else "FAIL")

    # 发送接线（AgentWorker 替身，不联网）：task 里应有路径和 describe_image 提示，记忆存用户问题
    class _SignalStub:
        def connect(self, slot):
            return None

    class _WorkerStub:
        last_task: str | None = None

        def __init__(self, task, **kwargs):
            type(self).last_task = task
            self.step_ready = _SignalStub()
            self.notice_ready = _SignalStub()
            self.result_ready = _SignalStub()
            self.error_ready = _SignalStub()

        def start(self):
            return None

        def isRunning(self):
            return False

    original_worker = chat_mod.AgentWorker
    chat_mod.AgentWorker = _WorkerStub
    chat._pending_screenshot = str(Path(shot_dir) / "placeholder.png")
    chat.input_box.setEnabled(True)
    chat.input_box.setText("这个报错怎么解决？")
    try:
        chat.send_message()
        send_ok = (
            bool(_WorkerStub.last_task)
            and "【截图附件】" in (_WorkerStub.last_task or "")
            and "describe_image" in (_WorkerStub.last_task or "")
            and chat._pending_screenshot is None
            and chat._pending_task == "这个报错怎么解决？"
        )
    finally:
        chat_mod.AgentWorker = original_worker
        chat.input_box.setEnabled(True)
        chat._pending_task = ""
        chat._worker = None
    print("screenshot_send_wiring:", "OK" if send_ok else "FAIL")

    # 剪贴板贴图（离线替身）：输入框 Ctrl+V 且剪贴板是图片 → 落盘 + 记待发截图；
    # 剪贴板不是图片 → 不接截图，放行默认文本粘贴
    from PyQt6.QtCore import QEvent
    from PyQt6.QtGui import QKeyEvent

    shot_dir2 = tempfile.mkdtemp(prefix="smoke_paste_")
    original_shot_dir = app_config.SCREENSHOT_DIR
    original_clip_image = chat_mod.clipboard_image
    app_config.SCREENSHOT_DIR = Path(shot_dir2)
    chat_mod.clipboard_image = lambda: fake_image
    chat._pending_screenshot = None
    chat.input_box.setEnabled(True)
    chat.input_box.setPlaceholderText(chat_mod.IDLE_INPUT_PLACEHOLDER)
    try:
        key_v = QKeyEvent(
            QEvent.Type.KeyPress, Qt.Key.Key_V, Qt.KeyboardModifier.ControlModifier
        )
        app.sendEvent(chat.input_box, key_v)  # 走 QApplication.notify → 才会触发 eventFilter
        pasted = chat._pending_screenshot or ""
        paste_ok = (
            bool(pasted)
            and Path(pasted).is_file()
            and "截图已就绪" in chat.input_box.placeholderText()
            and "已从剪贴板读取图片" in chat.history_win.text_display.toPlainText()
        )
        chat_mod.clipboard_image = lambda: None
        chat._pending_screenshot = None
        app.sendEvent(
            chat.input_box,
            QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_V, Qt.KeyboardModifier.ControlModifier),
        )
        paste_text_ok = chat._pending_screenshot is None
    finally:
        app_config.SCREENSHOT_DIR = original_shot_dir
        chat_mod.clipboard_image = original_clip_image
        shutil.rmtree(shot_dir2, ignore_errors=True)
        chat._pending_screenshot = None
        chat.input_box.setPlaceholderText(chat_mod.IDLE_INPUT_PLACEHOLDER)
    print("clipboard_paste:", "OK" if (paste_ok and paste_text_ok) else "FAIL")

    # TTS 离线降级：合成服务没开时必须回退到纯文字并恢复输入框
    import app_config
    import ui.chat_window as chat_mod

    original_tts, original_speak = app_config.ENABLE_TTS, chat_mod.speak
    app_config.ENABLE_TTS = True
    chat_mod.speak = lambda text, lang="zh", on_play=None, on_audio_finish=None: (
        on_audio_finish() if on_audio_finish else None
    )
    try:
        chat._on_reply("好")
        QTest.qWait(250)
        fallback_ok = "好" in chat.reply_display.toPlainText() and chat.input_box.isEnabled()
    finally:
        app_config.ENABLE_TTS, chat_mod.speak = original_tts, original_speak
    print("tts_fallback:", "OK" if fallback_ok else "FAIL")

    # 摘要播报 + 「音频能播了回复框才打字」：
    #   ① 口播稿（summarize_for_tts）10.15 规则：短回答（≤2 句或≤300 字，12.28 把字数线 100→300）整篇照念；
    #      长回答「首句 + 尾句 + 中间内容请查看回复区。」——只做整句抽取、不切半句（不补「…」）
    #   ② 回复区打字由 speak 的 on_play 触发（音频可播那一刻）；on_audio_finish 只兜底不重复打字
    captured: list[str] = []
    shown: list[str] = []
    app_config.ENABLE_TTS = True
    original_interval = chat_mod.TYPEWRITER_INTERVAL_MS
    chat_mod.TYPEWRITER_INTERVAL_MS = 0  # 打字机不等待：300ms 内把全文打完，方便断言
    chat.play_started.connect(shown.append)

    def _auto_play_speak(text, lang="zh", on_play=None, on_audio_finish=None):
        """替身：模拟「音频合成好了、马上开播」→ on_play；播完 → on_audio_finish。"""
        captured.append(text)
        if on_play:
            on_play()
        if on_audio_finish:
            on_audio_finish()

    short_answer = (
        "已根据截图生成排障记录《报错记录.docx》。"
        "文件在 workspace 目录里，点产物卡片即可打开。"
    )
    # 16 句 ≈ 407 字 > 300 字线 → 走「首句 + 尾句」摘要分支（12.28 前 8 句 ≈ 200 字就够撑爆 100 字线）
    long_answer = "".join(f"第{i}句用来把预算撑爆，让摘要必须在句子边界停下来。" for i in range(1, 17))
    chat_mod.speak = _auto_play_speak
    try:
        chat._on_reply(short_answer)
        QTest.qWait(300)
        spoken = captured[0] if captured else ""
        full_ok = (
            len(captured) == 1
            and spoken == short_answer          # 2 句 42 字在预算内 → 整篇照念，不截
            and shown == [short_answer]
            and chat.reply_display.toPlainText() == "薇尔莉特：" + short_answer
        )

        captured.clear()
        shown.clear()
        chat._on_reply(long_answer)
        QTest.qWait(300)
        spoken = captured[0] if captured else ""
        trunc_ok = (
            len(captured) == 1
            and spoken.startswith("第1句")              # 首句：主题
            and "第16句" in spoken                      # 尾句：没有小节标签 → 取最后一句
            and "中间内容请查看回复区。" in spoken       # 有省略 → 提示去回复区看全文
            and "第4句" not in spoken                   # 中间句不念
            and "…" not in spoken                       # 不补省略号
            and 0 < len(spoken) < len(long_answer)
            and shown == [long_answer]
            and chat.reply_display.toPlainText() == "薇尔莉特：" + long_answer
        )
        # 10.14：用户点名「朗读」→ 不走摘要，整篇照念（回复区仍是全文）
        captured.clear()
        shown.clear()
        chat._on_reply(long_answer, "请把这段话朗读一遍")
        QTest.qWait(300)
        spoken = captured[0] if captured else ""
        read_aloud_ok = (
            len(captured) == 1
            and spoken == long_answer
            and shown == [long_answer]
            and chat.reply_display.toPlainText() == "薇尔莉特：" + long_answer
        )
        tts_summary_ok = full_ok and trunc_ok and read_aloud_ok

        # 音频未就绪 → 回复框先不打字；on_play 才打字；on_audio_finish 不重复触发
        captured.clear()
        shown.clear()
        gate = {"on_play": None, "on_audio_finish": None}

        def _pending_speak(text, lang="zh", on_play=None, on_audio_finish=None):
            captured.append(text)
            gate["on_play"], gate["on_audio_finish"] = on_play, on_audio_finish

        chat_mod.speak = _pending_speak
        gate_answer = "音频还没合成好，回复框先别打字。"
        chat._on_reply(gate_answer)
        QTest.qWait(150)
        before_ok = shown == [] and len(captured) == 1      # 合成中：回复框没开始打
        if gate["on_play"]:
            gate["on_play"]()                               # 第一段音频可播 → 开始打字
        QTest.qWait(300)
        after_ok = shown == [gate_answer] and chat.reply_display.toPlainText() == "薇尔莉特：" + gate_answer
        if gate["on_audio_finish"]:
            gate["on_audio_finish"]()                       # 播完再回调一次：不能重复打字
        QTest.qWait(150)
        tts_gate_ok = before_ok and after_ok and shown == [gate_answer]
    finally:
        chat_mod.TYPEWRITER_INTERVAL_MS = original_interval
        app_config.ENABLE_TTS, chat_mod.speak = original_tts, original_speak
    print("tts_summary:", "OK" if tts_summary_ok else "FAIL")
    print("tts_gate:", "OK" if tts_gate_ok else "FAIL")

    # 语音状态进记录窗：main._notify → tts_service.notify → tts_status 信号 → _on_tts_status
    from core import tts_service

    tts_service.notify("[TTS] 测试状态：语音服务已就绪")
    tts_status_ok = "[TTS] 测试状态：语音服务已就绪" in chat.history_win.text_display.toPlainText()
    print("tts_status_ui:", "OK" if tts_status_ok else "FAIL")

    # 语音流式接线（离线替身）：空格按下 → start_listening(on_partial/on_final) →
    # 增量只推输入框不发送 → 松键 stop_listening → 终稿 voice_result →
    # 失败文案不发送 / 正常文案走 send_message / ESC 取消并清掉草稿。
    # ESC 取消要覆盖三处（2026-12-26 补）：① 收音中；② 松开空格后的「识别中」（_voice_active 仍为 True）；
    # ③ 焦点在输入框里（eventFilter 兜底）；「识别中」再按空格则作废上一次重录。
    # 取消后迟到的终稿必须被丢掉，不能「取消了还是发出去」。
    # 输入框是「打字区」（2026-12-26 补）：焦点在输入框里按空格 = 打空格、绝不收音；
    # 输入框被禁用（「薇尔莉特正在书写中...」）时按空格也不开新会话。
    from PyQt6.QtCore import QEvent
    from PyQt6.QtGui import QKeyEvent

    calls = {"start": [], "stop": 0, "cancel": 0}
    original_start, original_stop, original_cancel = (
        chat_mod.start_listening,
        chat_mod.stop_listening,
        chat_mod.cancel_listening,
    )
    chat_mod.start_listening = lambda on_partial=None, on_final=None: calls["start"].append(
        (on_partial, on_final)
    )
    chat_mod.stop_listening = lambda: calls.__setitem__("stop", calls["stop"] + 1)
    chat_mod.cancel_listening = lambda: calls.__setitem__("cancel", calls["cancel"] + 1)
    chat_mod.AgentWorker = _WorkerStub
    chat.setFocus()
    chat.input_box.clearFocus()
    chat._pending_screenshot = None
    chat._worker = None
    voice_ok = False
    try:
        press = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Space, Qt.KeyboardModifier.NoModifier)
        release = QKeyEvent(QEvent.Type.KeyRelease, Qt.Key.Key_Space, Qt.KeyboardModifier.NoModifier)
        esc = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier)

        # ① 空格按下 → 开会话；增量只进输入框，不发送
        chat.keyPressEvent(press)
        started = (
            len(calls["start"]) == 1
            and all(callback is not None for callback in calls["start"][0])
            and chat.is_recording
            and chat._voice_active
        )
        chat._voice_partial_callback("今天襄阳")
        QTest.qWait(50)
        partial_ok = chat.input_box.text() == "今天襄阳" and chat._worker is None

        # ② 收音中按 ESC：调 cancel、恢复空闲、清掉草稿；之后松键不再 stop，迟到终稿不发送
        chat.keyPressEvent(esc)
        cancel_ok = (
            calls["cancel"] == 1
            and chat.is_recording is False
            and chat._voice_active is False
            and chat.input_box.text() == ""
            and "已取消语音输入" in chat.reply_display.toPlainText()
        )
        chat.keyReleaseEvent(release)
        chat.voice_result.emit("取消之后才到的终稿")
        QTest.qWait(50)
        cancel_late_ok = calls["stop"] == 0 and chat._worker is None

        # ③ 再按一次：松键 → stop_listening → 提示「识别中」（会话还没结束）；
        #    这时按 ESC 同样取消，迟到的终稿也不发送
        chat.keyPressEvent(press)
        chat._voice_partial_callback("你好")
        QTest.qWait(30)
        chat.keyReleaseEvent(release)
        release_ok = (
            calls["stop"] == 1
            and chat.is_recording is False
            and chat._voice_active is True
            and "正在识别语音" in chat.reply_display.toPlainText()
        )
        chat.keyPressEvent(esc)
        recognizing_esc_ok = (
            calls["cancel"] == 2
            and chat._voice_active is False
            and "已取消语音输入" in chat.reply_display.toPlainText()
        )
        chat.voice_result.emit("识别中取消之后才到的终稿")
        QTest.qWait(50)
        recognizing_late_ok = chat._worker is None and chat.input_box.text() == ""

        # ④ 焦点在输入框里时按 ESC（走 eventFilter）：正在收音照样能取消
        chat.setFocus()
        chat.input_box.clearFocus()
        chat.keyPressEvent(press)
        chat.input_box.setFocus()
        QTest.qWait(20)
        QTest.keyPress(chat.input_box, Qt.Key.Key_Escape)
        QTest.qWait(30)
        focus_esc_ok = calls["cancel"] == 3 and chat._voice_active is False
        chat.setFocus()
        chat.input_box.clearFocus()
        QTest.qWait(20)

        # ④b 「识别中」又按空格：上一次还没出终稿 → 先作废那一句，再重新收音（不能被上一句的终稿顶上）
        chat.keyPressEvent(press)
        chat._voice_partial_callback("重说一遍")
        QTest.qWait(30)
        chat.keyReleaseEvent(release)
        cancel_before = calls["cancel"]
        start_before = len(calls["start"])
        chat.keyPressEvent(press)
        re_record_ok = (
            calls["cancel"] == cancel_before + 1
            and len(calls["start"]) == start_before + 1
            and chat.is_recording is True
            and chat._voice_active is True
        )
        chat.keyPressEvent(esc)     # 收掉这次重录，后面从干净的空闲态继续
        chat.keyReleaseEvent(release)

        # ④c 焦点在输入框里（正在打字）：空格只是打字，绝不收音
        #     （QLineEdit 自己吃掉空格，事件冒不到窗口 keyPressEvent；这里用真键盘事件走一遍）
        chat.input_box.clear()
        chat.input_box.setFocus()
        QTest.qWait(20)
        start_before = len(calls["start"])
        QTest.keyPress(chat.input_box, Qt.Key.Key_Space)
        QTest.keyRelease(chat.input_box, Qt.Key.Key_Space)
        QTest.qWait(20)
        typing_space_ok = (
            len(calls["start"]) == start_before
            and chat.is_recording is False
            and chat._voice_active is False
            and chat.input_box.text() == " "
        )
        chat.input_box.clear()
        chat.input_box.clearFocus()
        chat.setFocus()
        QTest.qWait(20)

        # ④d 输入框不可用（「薇尔莉特正在书写中...」）：按空格也不开新会话
        chat.input_box.setEnabled(False)
        start_before = len(calls["start"])
        chat.keyPressEvent(press)
        busy_space_ok = (
            len(calls["start"]) == start_before
            and chat.is_recording is False
            and chat._voice_active is False
        )
        chat.keyReleaseEvent(release)
        chat.input_box.setEnabled(True)
        chat.setFocus()
        QTest.qWait(20)

        # ⑤ 终稿是失败文案：不发送、清掉草稿；会话随之收尾（可以开下一次）
        chat.keyPressEvent(press)
        chat._voice_partial_callback("你好")
        QTest.qWait(30)
        chat.keyReleaseEvent(release)
        chat.voice_result.emit("未检测到语音，请重试")
        QTest.qWait(50)
        fail_ok = (
            "语音识别失败" in chat.reply_display.toPlainText()
            and chat.input_box.text() == ""
            and chat._voice_active is False
            and chat.is_recording is False
        )

        # ⑥ 终稿是正常文本：走 send_message（AgentWorker 替身，不联网、不调模型）。
        #    这条是「空格还按着、静音端点就出终稿」的路径：终稿后状态复位，再松键不能多 stop 一次
        chat.input_box.setEnabled(True)
        chat.keyPressEvent(press)
        chat.voice_result.emit("这份周报帮我存成 docx")
        QTest.qWait(50)
        send_voice_ok = (
            _WorkerStub.last_task == "这份周报帮我存成 docx"
            and chat.is_recording is False
            and chat._voice_active is False
        )
        stop_before_auto = calls["stop"]
        chat.keyReleaseEvent(release)
        auto_end_ok = calls["stop"] == stop_before_auto  # 终稿已到：这次松键不能再 stop 一次

        voice_ok = all(
            [
                started,
                partial_ok,
                cancel_ok,
                cancel_late_ok,
                release_ok,
                recognizing_esc_ok,
                recognizing_late_ok,
                focus_esc_ok,
                re_record_ok,
                fail_ok,
                send_voice_ok,
                auto_end_ok,
                typing_space_ok,
                busy_space_ok,
            ]
        )
    finally:
        chat_mod.start_listening, chat_mod.stop_listening, chat_mod.cancel_listening = (
            original_start,
            original_stop,
            original_cancel,
        )
        chat_mod.AgentWorker = original_worker
        chat._worker = None
        chat._pending_task = ""
        chat.is_recording = False
        chat._voice_active = False
        chat._voice_partial_text = ""
        chat.input_box.setEnabled(True)
        chat.input_box.clear()
        chat.input_box.setPlaceholderText(chat_mod.IDLE_INPUT_PLACEHOLDER)
    print("voice_partial_wiring:", "OK" if voice_ok else "FAIL")

    import runtime

    print("is_sick:", runtime.is_sick, "| tts_lang:", runtime.tts_lang, "| paused:", runtime.paused)
    print("history_len:", len(runtime.history))

    chat.history_win.close()
    chat.close()
    mascot.close()
    print("CLOSED OK")

    ok = (
        all(not v.isNull() for v in pixmaps.values())
        and not missing
        and fallback_ok
        and tts_summary_ok
        and tts_gate_ok
        and tts_status_ok
        and voice_ok
        and artifact_ok
        and screenshot_ok
        and send_ok
    )
    return 0 if ok else 2


if __name__ == "__main__":
    sys.exit(main())