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

    # TTS 离线降级：合成服务没开时必须回退到纯文字并恢复输入框
    from PyQt6.QtTest import QTest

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

    import runtime

    print("is_sick:", runtime.is_sick, "| tts_lang:", runtime.tts_lang, "| paused:", runtime.paused)
    print("history_len:", len(runtime.history))

    chat.history_win.close()
    chat.close()
    mascot.close()
    print("CLOSED OK")

    ok = all(not v.isNull() for v in pixmaps.values()) and not missing and fallback_ok
    return 0 if ok else 2


if __name__ == "__main__":
    sys.exit(main())