"""桌面立绘窗口：无边框、置顶、可拖拽、按天气切换状态。

逻辑与原来的 main.py:71-199 一致，只做了两件事：
1. 立绘路径和 is_sick 从 runtime 读，不再在窗口里改模块全局变量；
2. 天气判定的重复赋值收成 use_sick_images() / use_normal_images()。
"""

from __future__ import annotations

from PyQt6.QtCore import Qt, QTimer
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
    def __init__(self) -> None:
        super().__init__()
        self._drag_offset = None
        self._was_dragged = False
        self._talk_timer: QTimer | None = None
        self.chat_win = None  # 由 main.py 反向注入，避免两个窗口互相构造
        self.is_sleep = False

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

        self.weather_timer = QTimer(self)
        self.weather_timer.setInterval(WEATHER_INTERVAL_MS)
        self.weather_timer.timeout.connect(self.check_weather)
        self.weather_timer.start()
        self.check_weather()

    # ------------------------------------------------------------ 立绘

    def reload_all_pixmap(self) -> None:
        self.pix_idle = _scaled(runtime.IMG_IDLE)
        self.pix_talk = _scaled(runtime.IMG_TALK)
        self.pix_exit = _scaled(runtime.IMG_SLEEP)
        self.pix_think = _scaled(runtime.IMG_THINK)
        self.reset_idle()

    def check_weather(self) -> None:
        """下雨切病弱版并改人设；天晴换回来。失败一律按晴天处理。"""
        try:
            report = weather(app_config.HOME_CITY)
            raining = any(tag in report for tag in RAIN_TAGS)
            was_sick = runtime.is_sick

            if raining:
                runtime.use_sick_images()
                if not was_sick:
                    logger.info("[天气] 下雨天，切换病弱立绘")
                    self._log(runtime.SICK_NOTE)
            else:
                runtime.use_normal_images()
                if was_sick:
                    logger.info("[天气] 晴天，恢复正常立绘")
                    self._log(runtime.RECOVER_NOTE)
            self.reload_all_pixmap()
        except Exception as err:
            logger.warning(f"[天气检测失败] {err}，使用默认立绘")
            runtime.use_normal_images()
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

    def switch_talk(self, text: str = "") -> None:
        self._stop_timer()
        self.img_label.setPixmap(self.pix_talk)
        self._talk_timer = QTimer(self)
        self._talk_timer.setSingleShot(True)
        self._talk_timer.timeout.connect(self.reset_idle)
        self._talk_timer.start(TALK_HOLD_MS)

    def switch_exit(self) -> None:
        self._stop_timer()
        self.is_sleep = True
        self.img_label.setPixmap(self.pix_exit)

    def switch_think(self) -> None:
        self._stop_timer()
        self.is_sleep = False
        self.img_label.setPixmap(self.pix_think)

    def reset_idle(self) -> None:
        if self.is_sleep:
            return
        self.img_label.setPixmap(self.pix_idle)