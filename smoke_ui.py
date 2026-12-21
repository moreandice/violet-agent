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

    import runtime

    print("is_sick:", runtime.is_sick, "| tts_lang:", runtime.tts_lang, "| paused:", runtime.paused)
    print("history_len:", len(runtime.history))

    chat.history_win.close()
    chat.close()
    mascot.close()
    print("CLOSED OK")

    ok = all(not v.isNull() for v in pixmaps.values())
    return 0 if ok else 2


if __name__ == "__main__":
    sys.exit(main())