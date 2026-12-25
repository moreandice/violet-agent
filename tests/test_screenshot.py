"""M4-1 截图链路（ui/screenshot.py）的离线回归测试，不抓真实屏幕。"""

from __future__ import annotations

import os
from datetime import datetime

import pytest
from PyQt6.QtGui import QColor, QImage

from ui.screenshot import (
    DEFAULT_SCREENSHOT_QUESTION,
    ScreenshotError,
    build_screenshot_task,
    capture_screen_image,
    cleanup_screenshots,
    clipboard_image,
    save_screenshot,
    scale_image,
    screenshot_name,
)


def _image(width: int = 200, height: int = 100) -> QImage:
    image = QImage(width, height, QImage.Format.Format_RGB32)
    image.fill(QColor("#224466"))
    return image


def test_screenshot_name_has_millisecond_stamp():
    name = screenshot_name(datetime(2026, 12, 24, 18, 15, 0, 123000))
    assert name == "shot_20261224_181500_123.png"


def test_scale_image_keeps_aspect_ratio_and_does_not_upscale():
    scaled = scale_image(_image(200, 100), 100)
    assert (scaled.width(), scaled.height()) == (100, 50)

    same = scale_image(_image(80, 60), 100)
    assert (same.width(), same.height()) == (80, 60)


def test_save_screenshot_writes_scaled_png_to_target_directory(tmp_path):
    path = save_screenshot(_image(200, 100), directory=tmp_path, name="shot_test.png", max_width=100)
    assert path == tmp_path / "shot_test.png"
    assert path.is_file()
    decoded = QImage(str(path))
    assert (decoded.width(), decoded.height()) == (100, 50)


def test_save_screenshot_rejects_empty_image(tmp_path):
    with pytest.raises(ScreenshotError, match="图像为空"):
        save_screenshot(QImage(), directory=tmp_path)


def test_cleanup_keeps_newest_shots_and_never_touches_other_files(tmp_path):
    names = [
        "shot_20260101_000001_000.png",
        "shot_20260101_000002_000.png",
        "shot_20260101_000003_000.png",
    ]
    for index, name in enumerate(names):
        target = tmp_path / name
        target.write_bytes(b"x")
        os.utime(target, (1_000 + index, 1_000 + index))
    other = tmp_path / "user_photo.png"
    other.write_bytes(b"keep me")

    removed = cleanup_screenshots(tmp_path, keep=2)

    assert [p.name for p in removed] == [names[0]]
    assert not (tmp_path / names[0]).exists()
    assert (tmp_path / names[1]).exists() and (tmp_path / names[2]).exists()
    assert other.exists()


def test_cleanup_keep_nonpositive_means_disabled(tmp_path):
    shot = tmp_path / "shot_20260101_000001_000.png"
    shot.write_bytes(b"x")
    assert cleanup_screenshots(tmp_path, keep=0) == []
    assert shot.exists()


def test_capture_screen_image_uses_grab_window_zero_and_converts_to_image():
    expected = _image(64, 32)

    class _Pixmap:
        def isNull(self):
            return False

        def toImage(self):
            return expected

    class _Screen:
        def __init__(self):
            self.calls = []

        def grabWindow(self, window_id):
            self.calls.append(window_id)
            return _Pixmap()

    screen = _Screen()
    image = capture_screen_image(screen)
    assert screen.calls == [0]
    assert image is expected


def test_capture_screen_image_reports_null_pixmap():
    class _NullPixmap:
        def isNull(self):
            return True

    class _Screen:
        def grabWindow(self, window_id):
            return _NullPixmap()

    with pytest.raises(ScreenshotError, match="空图像"):
        capture_screen_image(_Screen())


def test_build_screenshot_task_includes_default_question_path_and_tool_hint(tmp_path):
    image = tmp_path / "shot.png"
    task = build_screenshot_task("   ", image)
    assert task.startswith(DEFAULT_SCREENSHOT_QUESTION)
    assert "【截图附件】" in task
    assert str(image) in task
    assert "describe_image" in task

    asked = build_screenshot_task("这个报错怎么修？", image)
    assert asked.startswith("这个报错怎么修？")


def test_clipboard_image_returns_image_from_clipboard():
    expected = _image(320, 180)

    class _Clipboard:
        def image(self):
            return expected

    assert clipboard_image(_Clipboard()) is expected


def test_clipboard_image_returns_none_when_clipboard_has_no_image():
    class _NullImage:
        def isNull(self):
            return True

    class _TextOnlyClipboard:
        def image(self):
            return _NullImage()

    assert clipboard_image(_TextOnlyClipboard()) is None
    assert clipboard_image(object()) is None  # 连 image() 都没有的替身 → 当作没有图


def test_clipboard_image_survives_clipboard_exception():
    class _BrokenClipboard:
        def image(self):
            raise RuntimeError("剪贴板被别的程序锁住")

    assert clipboard_image(_BrokenClipboard()) is None


def test_clipboard_image_can_be_roundtripped_through_save_screenshot(tmp_path):
    """剪贴板图 → save_screenshot → 能重新解码读回的 PNG（贴图落盘链路的核心）。"""

    class _Clipboard:
        def image(self):
            return _image(400, 200)

    path = save_screenshot(
        clipboard_image(_Clipboard()), directory=tmp_path, name="shot_paste.png", max_width=200
    )
    decoded = QImage(str(path))
    assert (decoded.width(), decoded.height()) == (200, 100)
