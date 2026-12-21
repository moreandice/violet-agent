"""统一日志：控制台 + data/logs/app_YYYYMMDD.log。

用 loguru 是为了少写样板（自动带时间、级别、文件名行号、异常回溯），
但项目在没装 loguru 的机器上也要能起来，所以这里留了一层标准库兜底。
注意兜底路径**同样会落文件**——"日志在 data/logs 里"这句承诺不能因为缺个包就失效。
"""

from __future__ import annotations

import sys
from datetime import datetime

import app_config

try:  # 首选 loguru
    from loguru import logger as _logger

    _HAS_LOGURU = True
except ImportError:  # 兜底：标准库 logging，接口保持同名（info/warning/error/debug）
    import logging
    from logging.handlers import RotatingFileHandler

    _logger = logging.getLogger("assistant")
    _HAS_LOGURU = False


def setup_logging(level: str = "INFO") -> None:
    """在 main.py 的第一行调用，保证后续所有模块拿到的 logger 已经配好。"""
    level_name = (level or "INFO").upper()
    app_config.LOG_DIR.mkdir(parents=True, exist_ok=True)

    if _HAS_LOGURU:
        _logger.remove()  # 去掉 loguru 默认的 stderr handler，换成带格式的
        _logger.add(
            sys.stderr,
            level=level_name,
            format="<green>{time:HH:mm:ss}</green> | <level>{level: <7}</level> | {message}",
            colorize=True,
        )
        _logger.add(
            app_config.LOG_DIR / "app_{time:YYYYMMDD}.log",
            level="DEBUG",  # 文件里留全量，控制台只看到 level 以上的
            encoding="utf-8",
            rotation="10 MB",
            retention="14 days",
            enqueue=True,  # 多线程（UI/工作线程/TTS 线程）写同一文件时避免交错
            format="{time:YYYY-MM-DD HH:mm:ss.SSS} | {level: <7} | {name}:{line} | {message}",
        )
        return

    if _logger.handlers:  # 标准库重复调用时不要叠加 handler
        return

    _logger.setLevel(logging.DEBUG)
    _logger.propagate = False

    console = logging.StreamHandler(sys.stderr)
    console.setLevel(level_name)
    console.setFormatter(
        logging.Formatter("%(asctime)s | %(levelname)-7s | %(message)s", "%H:%M:%S")
    )

    file_handler = RotatingFileHandler(
        app_config.LOG_DIR / f"app_{datetime.now():%Y%m%d}.log",
        maxBytes=10 * 1024 * 1024,
        backupCount=14,
        encoding="utf-8",
    )
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(
        logging.Formatter(
            "%(asctime)s.%(msecs)03d | %(levelname)-7s | %(name)s:%(lineno)d | %(message)s",
            "%Y-%m-%d %H:%M:%S",
        )
    )

    _logger.addHandler(console)
    _logger.addHandler(file_handler)


logger = _logger