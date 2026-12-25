"""离屏自检：不起真实窗口，验证 PyQt6 / 立绘 / Vosk / m2m100 都能加载。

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
    from ui.chat_window import ChatWindow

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

    # 摘要播报：长回答只把前两句送 TTS，回复区仍把全文打完
    captured: list[str] = []
    shown: list[str] = []
    app_config.ENABLE_TTS = True
    original_interval = chat_mod.TYPEWRITER_INTERVAL_MS
    chat_mod.TYPEWRITER_INTERVAL_MS = 0  # 打字机不等待：250ms 内把全文打完，方便断言

    def _capture_speak(text, lang="zh", on_play=None, on_audio_finish=None):
        captured.append(text)
        if on_audio_finish:
            on_audio_finish()

    chat_mod.speak = _capture_speak
    chat.play_started.connect(shown.append)
    long_answer = (
        "已根据截图生成排障记录《报错记录.docx》。"
        "文件在 workspace 目录里，点产物卡片即可打开。"
        "第三句话不该被念出来。第四句话也不该被念出来。"
    )
    try:
        chat._on_reply(long_answer)
        QTest.qWait(300)
        spoken = captured[0] if captured else ""
        tts_summary_ok = (
            len(captured) == 1
            and spoken.endswith("即可打开。")
            and "第三句话" not in spoken
            and shown == [long_answer]
            and chat.reply_display.toPlainText() == "薇尔莉特：" + long_answer
        )
    finally:
        chat_mod.TYPEWRITER_INTERVAL_MS = original_interval
        app_config.ENABLE_TTS, chat_mod.speak = original_tts, original_speak
    print("tts_summary:", "OK" if tts_summary_ok else "FAIL")

    # 语音伪流式接线（离线替身）：空格按下 → start_listening(on_partial/on_final) →
    # 增量只推输入框不发送 → 松键 stop_listening → 终稿 voice_result →
    # 失败文案不发送 / 正常文案走 send_message / ESC 取消并清掉草稿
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
        chat.keyPressEvent(press)
        started = (
            len(calls["start"]) == 1
            and all(callback is not None for callback in calls["start"][0])
            and chat.is_recording
        )
        # 边说边出字：增量只进输入框，不触发发送
        chat._voice_partial_callback("今天襄阳")
        QTest.qWait(50)
        partial_ok = chat.input_box.text() == "今天襄阳" and chat._worker is None
        # ESC 取消：调 cancel、恢复空闲、清掉草稿
        chat.keyPressEvent(
            QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier)
        )
        cancel_ok = (
            calls["cancel"] == 1
            and chat.is_recording is False
            and chat.input_box.text() == ""
            and "已取消语音输入" in chat.reply_display.toPlainText()
        )
        # 再按一次：松键 → stop_listening（没出终稿才会等识别）
        chat.keyPressEvent(press)
        chat._voice_partial_callback("你好")
        QTest.qWait(50)
        chat.keyReleaseEvent(
            QKeyEvent(QEvent.Type.KeyRelease, Qt.Key.Key_Space, Qt.KeyboardModifier.NoModifier)
        )
        release_ok = calls["stop"] == 1 and chat.is_recording is False
        # 终稿是失败文案：不发送、清掉草稿
        chat.voice_result.emit("未检测到语音，请重试")
        QTest.qWait(50)
        fail_ok = "语音识别失败" in chat.reply_display.toPlainText() and chat.input_box.text() == ""
        # 终稿是正常文本：走 send_message（AgentWorker 替身，不联网、不调模型）
        chat.input_box.setEnabled(True)
        chat.voice_result.emit("这份周报帮我存成 docx")
        QTest.qWait(50)
        send_voice_ok = _WorkerStub.last_task == "这份周报帮我存成 docx"
        voice_ok = started and partial_ok and cancel_ok and release_ok and fail_ok and send_voice_ok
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
        and voice_ok
        and artifact_ok
        and screenshot_ok
        and send_ok
    )
    return 0 if ok else 2


if __name__ == "__main__":
    sys.exit(main())