"""入口：初始化日志 → 拉起 TTS 服务 → 建窗口 → 进事件循环。

第 0 周验收就三件事：
1. 双击/命令行能起窗口，立绘能拖、能说话、能切状态；
2. 输入一句话能拿到模型回复（说明 key/模型名/网络都通）；
3. data/logs/app_YYYYMMDD.log 里有这次的请求记录。
"""

from __future__ import annotations

import subprocess
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:  # 保证从任意工作目录运行都能 import 到本地包
    sys.path.insert(0, str(ROOT))

import app_config  # noqa: E402
from core.logging_setup import logger, setup_logging  # noqa: E402


def _start_tts_service() -> subprocess.Popen | None:
    """config.env 里配了 TTS_BAT_PATH 就在后台拉起 GPT-SoVITS；关掉 ENABLE_TTS 则不起。"""
    bat_path = app_config.TTS_BAT_PATH
    if not app_config.ENABLE_TTS or not bat_path:
        return None
    if not Path(bat_path).exists():
        logger.warning(f"[TTS] 未找到启动脚本：{bat_path}")
        return None
    logger.info(f"[TTS] 拉起服务：{bat_path}")
    return subprocess.Popen(bat_path, shell=True)


def main() -> int:
    setup_logging(app_config.LOG_LEVEL)
    logger.info("启动 agent-assistant（第 0 周骨架）")

    # 延迟导入：把这些重量级模块放到日志配好之后，
    # 这样 tts / crawler 初始化时的报错也能落进日志文件。
    from PyQt6.QtWidgets import QApplication

    from core.tts import clear_history_audio, local_zh2ja
    from ui.chat_window import ChatWindow
    from ui.mascot_window import DesktopMascot

    clear_history_audio()  # 清上一次的临时音频，保留 cache

    tts_proc = _start_tts_service()

    # 提前把中日翻译模型跑一遍，避免第一次回复时卡住界面
    threading.Thread(target=lambda: local_zh2ja("テスト用の文章です"), daemon=True).start()

    app = QApplication(sys.argv)
    mascot = DesktopMascot()
    mascot.show()
    chat_win = ChatWindow(mascot)
    mascot.chat_win = chat_win
    chat_win.show()

    try:
        exit_code = app.exec()
    finally:
        if tts_proc is not None:
            tts_proc.kill()
        logger.info("退出 agent-assistant")

    return exit_code


if __name__ == "__main__":
    sys.exit(main())