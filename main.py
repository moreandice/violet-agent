"""入口：初始化日志 → 拉起 TTS 服务 → 建窗口 → 进事件循环。

启动顺序是性能设计过的（实测 RTX 4060 Laptop）：
    t=0.0s  拉起 GPT-SoVITS（冷启动 ~34s）
    t=0.0s  ~34s 之间：import core.tts（m2m100 ~19s）、建窗口，全部与它并行
    t≈34s  服务就绪 → 预热合成一句（~15s，垫掉"进程内首句"的固定开销）
    t≈50s  语音完全可用：就绪后顺手把「客人您好，有什么可以帮助您？」播出来（音频在盘上，0 延迟）；
           之后每句 ~3.5s，界面从 t≈1s 起就能打字提问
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
    """config.env 里配了 TTS_BAT_PATH 就在后台拉起 GPT-SoVITS；关掉 ENABLE_TTS 则不起。

    - 9880 已经有人在听（比如演示前手动预热过）：直接复用，不再拉第二个（会端口冲突）
    - 真拉起来了：mark_started() 记下冷启动起点，其它模块据此知道
      "现在连不上 = 还在启动，不是坏了"
    """
    from core import tts_service

    if not app_config.ENABLE_TTS:
        return None
    if tts_service.is_ready(timeout=0.3):
        logger.info(f"[TTS] {tts_service.api_url()} 已有语音服务在跑，直接复用（不再拉起第二个）")
        return None
    bat_path = app_config.TTS_BAT_PATH
    if not bat_path:
        return None
    if not Path(bat_path).exists():
        logger.warning(f"[TTS] 未找到启动脚本：{bat_path}")
        return None
    logger.info(f"[TTS] 拉起服务：{bat_path}")
    proc = subprocess.Popen(bat_path, shell=True)
    tts_service.mark_started()
    return proc


def _watch_tts_ready() -> None:
    """看门线程：等 GPT-SoVITS 就绪 → 写日志 → 做一次预热合成 → 播报固定问候语。

    两段固定开销都在启动阶段垫掉：
      ① 冷启动（拉起 → 端口可应答）实测 ~34s：torch/uvicorn 起来 + 加载 4 个模型
      ② 进程内第一句 ~15s：cuDNN 自动调优 + 参考音频特征提取；之后 ~3.5s/句
    """
    from core import tts_service

    timeout = app_config.TTS_READY_TIMEOUT
    if not tts_service.wait_until_ready(timeout):
        logger.warning(
            f"[TTS] 等了 {timeout:.0f}s 仍未就绪：看看 GPT-SoVITS 的窗口有没有报错"
            "（不影响文字回复，只是没有朗读）"
        )
        return
    elapsed = tts_service.elapsed_since_start()
    if elapsed is None:
        logger.info("[TTS] 语音服务已在运行（复用既有实例）")
    else:
        logger.info(f"[TTS] 语音服务已就绪，冷启动用时 {elapsed:.1f}s")

    from core.tts import announce_greeting, warm_up  # 到这里才 import core.tts（torch/transformers 首次导入）

    cost = warm_up()
    if cost is None:
        logger.warning("[TTS] 预热未完成：跳过开机问候播报（不影响文字回复）")
        return
    logger.info(
        f"[TTS] 预热完成：首句固定开销 {cost:.1f}s 已垫掉，之后每句约 3~4s —— 可以开始演示了"
    )

    # 合成完就播：音频已经在 tts_output/permanent/ 里，这里只负责播 → 0 延迟。
    # 语言读 runtime.tts_lang（每次启动都是 zh；/ja 只在当次会话内切换，不落盘）。
    import runtime

    if announce_greeting(runtime.tts_lang):
        logger.info(f"[TTS] 开机问候已开始播报（{runtime.tts_lang}）")


def main() -> int:
    setup_logging(app_config.LOG_LEVEL)
    logger.info("启动 agent-assistant（第 0 周骨架）")

    # ① 最先拉起 GPT-SoVITS：冷启动要 ~34s，越早越好。必须抢在 `import core.tts` 之前 ——
    #    那里有 torch/transformers 的导入（实测 ~19s），以前是等它导完才拉起服务，白等 19s。
    tts_proc = _start_tts_service()
    if app_config.ENABLE_TTS:
        threading.Thread(target=_watch_tts_ready, daemon=True, name="tts-ready-watch").start()

    # 延迟导入：把这些重量级模块放到日志配好之后，
    # 这样 tts / crawler 初始化时的报错也能落进日志文件。
    from PyQt6.QtWidgets import QApplication

    from core.tts import clear_history_audio, local_zh2ja
    from ui.chat_window import ChatWindow
    from ui.mascot_window import DesktopMascot

    clear_history_audio()  # 清上一次的临时音频，保留 cache

    # 提前把中日翻译模型跑一遍（惰性加载，~19s），避免第一次 /ja 回复时卡住界面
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
