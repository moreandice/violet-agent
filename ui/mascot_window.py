"""桌面立绘窗口：无边框、置顶、可拖拽、按天气切换状态。

逻辑与原来的 main.py:71-199 一致，只做了两件事：
1. 立绘路径和 is_sick 从 runtime 读，不再在窗口里改模块全局变量；
2. 天气判定的重复赋值收成 use_sick_images() / use_normal_images()。
"""

from __future__ import annotations

import threading

from PyQt6.QtCore import Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QPixmap
from PyQt6.QtWidgets import QLabel, QMainWindow

import app_config
import runtime
from core.logging_setup import logger
from crawler import weather

# 立绘统一按 420x620 承载，再由窗口尺寸决定显示区域
PIXMAP_WIDTH = 420
PIXMAP_HEIGHT = 620

# wttr.in 返回里出现这些图标就认为在下雨
RAIN_TAGS = {"🌦️", "🌧️", "⛈️"}

WEATHER_INTERVAL_MS = 30 * 60 * 1000  # 原实现 1800*1000，半小时一次
TALK_HOLD_MS = 60 * 1000  # 说完话后停 1 分钟再回待机


def _scaled(path: str) -> QPixmap:
    return QPixmap(path).scaled(
        PIXMAP_WIDTH,
        PIXMAP_HEIGHT,
        Qt.AspectRatioMode.KeepAspectRatio,
        Qt.TransformationMode.SmoothTransformation,
    )


class DesktopMascot(QMainWindow):
    # 后台线程查完天气只 emit 这个信号（True=下雨），由主线程槽切立绘
    weather_ready = pyqtSignal(bool)

    def __init__(self) -> None:
        super().__init__()
        self._drag_offset = None
        self._was_dragged = False
        self._talk_timer: QTimer | None = None
        self.chat_win = None  # 由 main.py 反向注入，避免两个窗口互相构造
        self.is_sleep = False
        self._mode = "idle"  # 当前立绘状态：idle / talk / think / exit（重载立绘后按它恢复）
        self._weather_busy = False

        self.resize(294, 434)
        self.move(600, 125)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)

        self.pix_idle = _scaled(runtime.IMG_IDLE)
        self.pix_talk = _scaled(runtime.IMG_TALK)
        self.pix_exit = _scaled(runtime.IMG_SLEEP)
        self.pix_think = _scaled(runtime.IMG_THINK)

        self.img_label = QLabel()
        self.img_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.img_label.setPixmap(self.pix_idle)
        self.setCentralWidget(self.img_label)

        self.weather_ready.connect(self._apply_weather)
        self.weather_timer = QTimer(self)
        self.weather_timer.setInterval(WEATHER_INTERVAL_MS)
        self.weather_timer.timeout.connect(self.check_weather)
        self.weather_timer.start()
        # 开场第一查：check_weather() 只起后台线程，不再在这里同步发网络请求
        # （旧写法在构造函数里直接 requests.get → 主线程卡 2~10s，窗口一片空白「挂起」）
        self.check_weather()

    # ------------------------------------------------------------ 立绘

    def reload_all_pixmap(self) -> None:
        """按 runtime 里当前的立绘路径重新读图，并**保持现在这个状态**。

        不能无脑 reset_idle()：天气结果回来时可能正在说话（问候 / 回答播报中）或思考中，
        一 reset 立绘就闪回待机了。所以重载后按 self._mode 把该贴的那张贴回去。
        """
        self.pix_idle = _scaled(runtime.IMG_IDLE)
        self.pix_talk = _scaled(runtime.IMG_TALK)
        self.pix_exit = _scaled(runtime.IMG_SLEEP)
        self.pix_think = _scaled(runtime.IMG_THINK)
        self._apply_mode()

    def _apply_mode(self) -> None:
        """把 self._mode 对应的立绘贴到标签上（唯一的 setPixmap 出口）。"""
        pixmap = {
            "talk": self.pix_talk,
            "think": self.pix_think,
            "exit": self.pix_exit,
        }.get(self._mode, self.pix_idle)
        self.img_label.setPixmap(pixmap)

    def check_weather(self) -> None:
        """查天气（网络请求）→ 丢后台线程，调用方立刻返回，不阻塞 UI。

        结果经 weather_ready 信号排队回主线程的 _apply_weather() 再切立绘。
        """
        if self._weather_busy:
            return  # 上一轮还没回来（弱网时定时器又到了）→ 不叠请求
        self._weather_busy = True
        threading.Thread(target=self._fetch_weather, name="weather-check", daemon=True).start()

    def _fetch_weather(self) -> None:
        """后台线程：只做网络 + 判断，绝不碰 Qt 控件。"""
        raining = False
        try:
            report = weather(app_config.HOME_CITY)
            raining = any(tag in report for tag in RAIN_TAGS)
        except Exception as err:
            logger.warning(f"[天气检测失败] {err}，使用默认立绘")
        finally:
            self._weather_busy = False
        try:
            self.weather_ready.emit(raining)
        except RuntimeError:  # 窗口在退出瞬间已被销毁
            pass

    def _apply_weather(self, raining: bool) -> None:
        """主线程槽：下雨切病弱版并改人设；天晴换回来。失败一律按晴天处理。"""
        was_sick = runtime.is_sick
        if raining == was_sick:
            # 状态没变（开机第一查通常就是这种）：什么也不用做。
            # 以前这里无条件 reload_all_pixmap()，而重读 4 张立绘要在主线程上花 ~0.26s
            # —— 正好落在窗口刚出现、用户开始点的时候，看起来像"卡了一下"。
            return
        if raining:
            runtime.use_sick_images()
            logger.info("[天气] 下雨天，切换病弱立绘")
            self._log(runtime.SICK_NOTE)
        else:
            runtime.use_normal_images()
            logger.info("[天气] 晴天，恢复正常立绘")
            self._log(runtime.RECOVER_NOTE)
        self.reload_all_pixmap()

    def _log(self, text: str) -> None:
        if self.chat_win is not None:
            self.chat_win._log_history(text)

    # ------------------------------------------------------------ 拖拽

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_offset = event.globalPosition().toPoint()
            self._was_dragged = False
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self._drag_offset is not None:
            self._was_dragged = True
            delta = event.globalPosition().toPoint() - self._drag_offset
            self.move(self.x() + delta.x(), self.y() + delta.y())
            if self.chat_win is not None:
                self.chat_win.move(
                    self.chat_win.x() + delta.x(), self.chat_win.y() + delta.y()
                )
            self._drag_offset = event.globalPosition().toPoint()
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        # 单击（没拖动）等于打开菜单，拖动就只是移动窗口
        if event.button() == Qt.MouseButton.LeftButton and not self._was_dragged:
            if self.chat_win is not None:
                self.chat_win.show_menu()
        self._drag_offset = None
        super().mouseReleaseEvent(event)

    # -------------------------------------------------------- 状态切换

    def _stop_timer(self) -> None:
        if self._talk_timer is not None:
            if self._talk_timer.isActive():
                self._talk_timer.stop()
            try:
                self._talk_timer.timeout.disconnect()
            except Exception:
                pass
        self._talk_timer = None

    def _start_talk_timer(self, hold_ms: int) -> None:
        """重新计时：保持说话立绘 hold_ms 毫秒后再回待机。"""
        self._stop_timer()
        self._talk_timer = QTimer(self)
        self._talk_timer.setSingleShot(True)
        self._talk_timer.timeout.connect(self._on_talk_timer)
        self._talk_timer.start(hold_ms)

    def _on_talk_timer(self) -> None:
        # 防御：计时期间如果已经切到思考 / 退出，不能再被旧计时器拉回待机。
        if self._mode == "talk":
            self.reset_idle()

    def switch_talk(self, text: str = "") -> None:
        self._mode = "talk"
        self._apply_mode()
        self._start_talk_timer(TALK_HOLD_MS)

    def hold_talk(self, hold_ms: int) -> None:
        """说话音频结束后先保持「说话」立绘一小段，再回待机，避免声音一停就跳图。"""
        if self._mode != "talk" or self.is_sleep:
            return
        self._start_talk_timer(hold_ms)

    def switch_exit(self) -> None:
        self._stop_timer()
        self.is_sleep = True
        self._mode = "exit"
        self._apply_mode()

    def switch_think(self) -> None:
        self._stop_timer()
        self.is_sleep = False
        self._mode = "think"
        self._apply_mode()

    def reset_idle(self) -> None:
        if self.is_sleep:
            return
        self._mode = "idle"
        self._apply_mode()