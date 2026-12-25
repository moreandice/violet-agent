"""入口：初始化日志 → 拉起 TTS 服务 → 建窗口 → 进事件循环。

启动顺序是性能设计过的（实测 RTX 4060 Laptop）：
    t=0.0s  拉起 GPT-SoVITS（冷启动 ~34s）
    t=0.0s  ~34s 之间：import core.tts（m2m100 ~19s）、建窗口，全部与它并行
    t≈2s   窗口一建好就播开机问候「客人您好，有什么可以帮助您？」：音频早就永久存在
           tts_output/permanent/ 里 → **立即播放**，不等服务、不等预热
           （改之前要等 就绪 34s + 预热 13s = 进门 47s 才听见问候）
    t≈34s  服务就绪 → 预热合成一句（~15s，垫掉"进程内首句"的固定开销）
    t≈50s  语音完全可用：之后合成约 0.25 秒/字（20 字一句 ≈ 5 秒）；
           界面从 t≈1s 起就能打字提问（第一次提问的合成会撞上冷启动，会自动等它就绪再重试）
"""

from __future__ import annotations

import atexit
import subprocess
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:  # 保证从任意工作目录运行都能 import 到本地包
    sys.path.insert(0, str(ROOT))

import app_config  # noqa: E402
from core import tts_service  # noqa: E402
from core.logging_setup import logger, setup_logging  # noqa: E402


def _notify(message: str, level: str = "info") -> None:
    """语音状态：写应用日志（控制台 + 文件），并推给界面的记录窗（用户看得见）。"""
    getattr(logger, level)(message)
    tts_service.notify(message)


# ------------------------------------------------------------ 开机问候 → 立绘
# 看门线程比窗口更早起步，播问候时窗口可能还没建好：回调先留空，main() 建好窗口再填。
# 填进去的是 ChatWindow 的 pyqtSignal.emit —— 信号跨线程安全，会自动排队回主线程槽，
# 所以播报线程（tts-greeting）只管 emit，绝不直接碰 Qt 控件。
_greeting_hooks: dict[str, object] = {"on_play": None, "on_audio_finish": None}

# 「窗口 + 事件循环就绪」事件：看门线程播问候前等它（最多 UI_READY_WAIT_S 秒）。
# 不等的话服务复用得快时，声音先出来了、窗口还差一步 —— 立绘就切不了「说话」。
_UI_READY = threading.Event()
UI_READY_WAIT_S = 20.0


def _fire_greeting_hook(name: str) -> None:
    """播报线程里调 UI 回调（本质是 Qt 信号 emit）；窗口还没建好 / 已销毁都安静跳过。"""
    cb = _greeting_hooks.get(name)
    if cb is None:
        return
    try:
        cb()
    except RuntimeError:  # 窗口在退出瞬间已被销毁
        pass


def _start_tts_service() -> subprocess.Popen | int | None:
    """config.env 里配了 TTS_BAT_PATH 就在后台拉起 GPT-SoVITS；关掉 ENABLE_TTS 则不起。

    - 9880 已经有人在听（上次没退干净的残留 / 演示前手动预热过）：不再拉第二个（会端口冲突），
      直接复用；同时记下监听者的 pid —— 退出时一并收掉（"退出 = 不用了，下次启动重新预热"）
    - 真拉起来了：mark_started() 记下冷启动起点，其它模块据此知道
      "现在连不上 = 还在启动，不是坏了"

    返回值就是退出时要收掉的目标：自己拉起的 → ``Popen``（cmd.exe 外壳，杀它要 /T 连树）；
    复用的 → ``int``（9880 监听者的 pid）；不复用也不拉起 → ``None``。
    """
    if not app_config.ENABLE_TTS:
        return None
    if tts_service.is_ready(timeout=0.3):
        pid = tts_service.listener_pid()
        if pid is None or not app_config.TTS_KILL_ON_EXIT:
            _notify(f"[TTS] {tts_service.api_url()} 已有语音服务在跑，直接复用（不再拉起第二个）")
            return None
        _notify(
            f"[TTS] {tts_service.api_url()} 已有语音服务在跑（pid {pid}），直接复用"
            "（不再拉起第二个）；退出时会一并结束它"
        )
        return pid
    bat_path = app_config.TTS_BAT_PATH
    if not bat_path:
        return None
    if not Path(bat_path).exists():
        _notify(f"[TTS] 未找到启动脚本：{bat_path}", "warning")
        return None
    _notify(f"[TTS] 拉起服务：{bat_path}（冷启动约 30 秒，先打字提问不受影响）")
    proc = subprocess.Popen(bat_path, shell=True)
    tts_service.mark_started()
    return proc


def _taskkill(pid: int) -> bool:
    r"""``taskkill /PID <pid> /T /F``：连子进程树一起强制结束。成功 True；失败/超时 False（不往外抛）。

    ``/T`` = 连同子进程树（``cmd.exe`` 外壳底下的 ``runtime\python.exe api_v2.py``）；
    ``/F`` = 强制结束（不加是发关闭请求，无窗口或卡住的进程不理会）。
    """
    try:
        done = subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            capture_output=True,
            timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:
        return False
    return getattr(done, "returncode", 0) == 0


_KILLED_PIDS: set[int] = set()  # 复用路径按 pid 杀：atexit + finally 会各调一次，只杀一次


def _kill_tts_tree(target: subprocess.Popen | int | None) -> None:
    r"""把这次会话用到的 GPT-SoVITS 进程树杀掉（幂等：已经退出了就什么也不做）。

    ``target`` 就是 ``_start_tts_service()`` 的返回值，两种形态：

    - ``Popen``（自己拉起的）：它其实是 ``shell=True`` 的 ``cmd.exe /c api_v2.bat`` 这层外壳。
      只 ``proc.kill()`` 会把 ``api_v2.bat`` 里的 ``runtime\python.exe api_v2.py`` 留成孤儿，
      继续占着 9880 端口和几 G 显存（2026-12-25 实测：python pid 12864 的父进程 33760 早已不在，
      9880 仍在 Listen）。所以用 ``taskkill /PID <pid> /T /F`` 连树杀。
    - ``int``（复用的既有实例）：只知道监听 9880 的那个 pid（``netstat -ano`` 查来的），
      按 pid 杀，同样 ``/T /F``。想保留「别人起的实例不归我们管」的老行为，
      在 config.env 里写 ``TTS_KILL_ON_EXIT=false``（那时 ``_start_tts_service`` 返回 None）。
    """
    if target is None:
        return
    if isinstance(target, int):
        if target in _KILLED_PIDS:
            return
        _KILLED_PIDS.add(target)
        if _taskkill(target):
            logger.info(f"[TTS] 已结束复用的语音服务（pid {target}）")
        else:
            logger.warning(f"[TTS] 结束复用的语音服务失败（pid {target}）")
        return

    proc = target
    if proc.poll() is not None:  # 已经自己退了（例如用户关掉了那个黑框）
        return
    if not _taskkill(proc.pid):  # 没有 taskkill / 超时：退回只杀外壳，至少不留 cmd.exe
        logger.warning(f"[TTS] taskkill 进程树失败（pid {proc.pid}），退回 proc.kill()")
        try:
            proc.kill()
        except Exception:
            pass
    try:
        proc.wait(timeout=5)  # 回收句柄，别在 Python 里留一个僵尸 Popen
    except Exception:
        pass


# 「开机问候已经播过了」：main() 建完窗口立刻播（正常路径，0 延迟）。
# 万一是首次运行、还没有永久存档音频：那一下播不了，就由看门线程 warm_up() 补上存档后补播一次。
_greeting_played = False


def _announce_greeting() -> bool:
    """播开机问候（只播盘上已有的音频：不现场合成、不等服务）→ 返回有没有真的开播。

    两处调用：
      - main() 建完窗口立刻调（正常路径）：音频早在 tts_output/permanent/ 里 → 立即播放
      - 看门线程 warm_up() 之后补播（只有上次没播成才走到）
    """
    global _greeting_played
    import runtime
    from core.tts import announce_greeting

    lang = runtime.tts_lang  # 每次启动都是 zh；/ja 只在当次会话内切换，不落盘
    ok = announce_greeting(
        lang,
        on_play=lambda: _fire_greeting_hook("on_play"),
        on_audio_finish=lambda: _fire_greeting_hook("on_audio_finish"),
        # 不在这里现合成：服务可能还在冷启动（35s+），在 UI 线程上等 = 界面卡死
        synth_if_missing=False,
    )
    if ok:
        _greeting_played = True
        _notify(f"[TTS] 开机问候已开始播报（{lang}）")
    else:
        _notify(f"[TTS] 开机问候未播报（{lang}）：还没有存档音频或正在播报", "warning")
    return ok


def _watch_tts_ready() -> None:
    """看门线程：等 GPT-SoVITS 就绪 → 写日志 → 做一次预热合成（→ 上次没播成才补播问候）。

    两段固定开销都在启动阶段垫掉：
      ① 冷启动（拉起 → 端口可应答）实测 ~34s：torch/uvicorn 起来 + 加载 4 个模型
      ② 进程内第一句 ~15s：cuDNN 自动调优 + 参考音频特征提取；之后合成 ≈ 0.25s/字（≈ 音频时长 ×1.3）

    开机问候**不在这里等**：main() 建完窗口就播了（音频在盘上 → 立即播放）。
    只有那一下没播成（首次运行还没有存档音频）才在这里补播 —— 预热刚好把它补上了。
    """
    timeout = app_config.TTS_READY_TIMEOUT
    if not tts_service.wait_until_ready(timeout):
        _notify(
            f"[TTS] 等了 {timeout:.0f}s 仍未就绪：看看 GPT-SoVITS 的窗口有没有报错"
            "（不影响文字回复，只是没有朗读）",
            "warning",
        )
        return
    elapsed = tts_service.elapsed_since_start()
    if elapsed is None:
        _notify("[TTS] 语音服务已就绪（复用既有实例）")
    else:
        _notify(f"[TTS] 语音服务已就绪，冷启动用时 {elapsed:.1f}s")

    from core.tts import warm_up  # 到这里才 import core.tts（torch/transformers 首次导入）

    cost = warm_up()
    if cost is None:
        _notify("[TTS] 预热未完成：跳过开机问候播报（不影响文字回复）", "warning")
        return
    if cost > 0:
        _notify(
            f"[TTS] 预热完成：首句固定开销 {cost:.1f}s 已垫掉，之后合成约 0.25 秒/字 —— 可以开始演示了"
        )
    else:
        # warm_up() 返回 0.0 = 让位（用户首句正在等合成，这次没垫）—— 不是失败，照常往下走
        _notify("[TTS] 预热让位：本次没垫首句（先让你在等的那句合成），之后合成约 0.25 秒/字")

    if _greeting_played:
        return  # 开机那一刻已经播过了（正常路径），不重复播

    # 走到这里 = 开机时还没有存档音频（首次运行 / 被删过）→ warm_up() 刚把它补上 → 补播一次。
    # 等窗口建好再播：问候要顺带把立绘切「说话」，UI 没就绪就切不过去。
    # 等超时不拦着播 —— 声音比立绘重要，照播，只是这次立绘来不及切。
    if not _UI_READY.wait(UI_READY_WAIT_S):
        _notify(
            f"[TTS] UI 等了 {UI_READY_WAIT_S:.0f}s 还没就绪：开机问候照播，立绘可能来不及切",
            "warning",
        )
    _announce_greeting()


def main() -> int:
    setup_logging(app_config.LOG_LEVEL)
    logger.info("启动 agent-assistant（第 0 周骨架）")

    # ① 最先拉起 GPT-SoVITS：冷启动要 ~34s，越早越好。必须抢在 `import core.tts` 之前 ——
    #    那里有 torch/transformers 的导入（实测 ~19s），以前是等它导完才拉起服务，白等 19s。
    tts_target = _start_tts_service()  # Popen（自己拉起的）/ int（复用的监听 pid）/ None
    if tts_target is not None:
        # 兜底：万一在 app.exec() 之前就有地方抛异常（import PyQt、建窗口…），
        # 那时的 finally 还没包到，atexit 保证 GPT-SoVITS 不会被留成孤儿。
        atexit.register(_kill_tts_tree, tts_target)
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

    # 开机问候播报 → 立绘切「说话」；播完 → 回「待机」（两个回调都走 Qt 信号排队回主线程）。
    # 填完之后才 set(_UI_READY)：看门线程等到这里，才开始播问候。
    _greeting_hooks["on_play"] = chat_win.greeting_started.emit
    _greeting_hooks["on_audio_finish"] = chat_win.greeting_finished.emit
    _UI_READY.set()

    # 开机问候「立即播放」：音频早就停在 tts_output/permanent/ 里（上次开机存的），
    # 这里只读盘、不等 GPT-SoVITS（冷启动 35s+）、不等预热（13s）→ 窗口一出来就出声。
    # 万一还没有存档音频（首次运行）：_announce_greeting() 返回 False，看门线程预热完补播。
    _announce_greeting()

    try:
        exit_code = app.exec()
    finally:
        _kill_tts_tree(tts_target)  # 自己拉起的杀整棵树（cmd.exe + runtime\python.exe api_v2.py）；复用的按 pid 杀
        logger.info("退出 agent-assistant")

    return exit_code


if __name__ == "__main__":
    sys.exit(main())
