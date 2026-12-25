"""屏幕截图（M4-1）：抓主屏一整屏 → 缩到 1280 宽 → 存 PNG 到 data/screenshots。

链路（全局热键在 ui/hotkey.py）::

    Ctrl+Alt+S → ChatWindow.trigger_screenshot()      （先把助手自己藏起来，别把它截进去）
    （另一条入口）Ctrl+V → ChatWindow.eventFilter → 剪贴板里是图片就 clipboard_image() 接成待发截图：
      配合系统截图 Win+Shift+S（框选/窗口/标注更顺手）→ 回助手输入框 Ctrl+V 即可
      → capture_screen_image()   QGuiApplication.primaryScreen().grabWindow(0) → QImage
      → save_screenshot()        → data/screenshots/shot_YYYYMMDD_HHMMSS_fff.png
      → cleanup_screenshots()    只留最近 SCREENSHOT_KEEP 张
      → ChatWindow 记为「待发截图」→ 用户回车 → build_screenshot_task() 把路径写进任务
      → ReAct 循环里模型调 describe_image（llm/vision.py）看这张图

设计要点（面试可讲）
--------------------
- **零新依赖**：抓屏用 PyQt6 自带的 ``QScreen.grabWindow(0)``（mss 是可选的另一种实现）；不引 Pillow。
- **截图要「干净」**：助手窗口自己是 WindowStaysOnTop 的，不先藏起来就会把对话框一并截进去，
  所以热键处理是「藏 → 等一帧重绘 → 抓 → 恢复」，等待用 ``QTimer.singleShot``（不 sleep 阻塞 UI）。
- **抓屏只在主线程做**：QScreen / QPixmap 是 GUI 线程对象；工具线程里只做 QImage 解码和 HTTP（llm/vision.py）。
- **存盘 + 限量**：截图是临时产物，按时间命名、只留最近 N 张，避免 data/ 无限长胖。
- **纯函数可单测**：命名 / 缩放 / 保存 / 清理 / 任务文案都不依赖真实屏幕，测试里传一张 QImage 就能测。
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QGuiApplication, QImage

__all__ = [
    "ScreenshotError",
    "DEFAULT_SCREENSHOT_QUESTION",
    "screenshots_dir",
    "screenshot_name",
    "capture_screen_image",
    "clipboard_image",
    "scale_image",
    "save_screenshot",
    "cleanup_screenshots",
    "build_screenshot_task",
]

#: 用户截了图但什么都没打就直接回车时，替用户问的那句话
DEFAULT_SCREENSHOT_QUESTION = "这张截图里是什么问题？请帮我看看，并给出解决办法。"


class ScreenshotError(RuntimeError):
    """截屏 / 保存失败。消息写给人看（侧栏会原样显示），由 ChatWindow 接住，不往上抛。"""


def screenshots_dir() -> Path:
    """截图目录（懒加载 app_config，顺便建目录）。"""
    import app_config

    directory = Path(app_config.SCREENSHOT_DIR)
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def screenshot_name(now: datetime | None = None) -> str:
    """按时间命名：shot_20261224_181500_123.png（毫秒后缀避免同一秒连按重名）。"""
    stamp = (now or datetime.now()).strftime("%Y%m%d_%H%M%S_%f")[:-3]
    return f"shot_{stamp}.png"


def capture_screen_image(screen: Any | None = None) -> QImage:
    """抓一整屏（主屏）；``screen`` 可注入（测试用带 ``grabWindow`` 的替身）。

    ``grabWindow(0)`` 的 0 是 WinId：0 在 Qt 里表示「屏幕本身」而不是某个窗口。
    """
    target = screen if screen is not None else QGuiApplication.primaryScreen()
    if target is None:
        raise ScreenshotError("没有可用的显示器（QGuiApplication.primaryScreen() 为空）。")
    pixmap = target.grabWindow(0)
    if pixmap is None or pixmap.isNull():
        raise ScreenshotError("截屏失败：系统返回了空图像（远程桌面 / 锁屏时可能出现）。")
    image = pixmap.toImage()
    if image.isNull():
        raise ScreenshotError("截屏失败：图像转换失败。")
    return image


def clipboard_image(clipboard: Any | None = None) -> QImage | None:
    """读剪贴板里的图片（系统截图 Win+Shift+S 框选完，图就躺在剪贴板里）。

    返回 ``None`` 表示剪贴板里没有图片（只有文字或为空）——调用方应放行默认的文本粘贴。
    ``clipboard`` 可注入（测试用带 ``image()`` 的替身）；默认取 ``QGuiApplication.clipboard()``。

    注意：QClipboard 是 GUI 线程对象，只能在主线程调用（Ctrl+V 事件本来就在主线程）。
    """
    board = clipboard if clipboard is not None else QGuiApplication.clipboard()
    if board is None:
        return None
    try:
        image = board.image()
    except Exception:  # 远程桌面 / 剪贴板被别的程序锁住时可能抛异常，按“没有图”处理
        return None
    if image is None or image.isNull():
        return None
    return image


def scale_image(image: QImage, max_width: int) -> QImage:
    """等比缩到不超过 ``max_width`` 宽；``max_width <= 0`` 或本就不超宽则原样返回。"""
    if max_width <= 0 or image.width() <= max_width:
        return image
    return image.scaledToWidth(int(max_width), Qt.TransformationMode.SmoothTransformation)


def save_screenshot(
    image: QImage,
    directory: str | Path | None = None,
    *,
    name: str | None = None,
    max_width: int | None = None,
) -> Path:
    """把一帧 QImage 缩放后存成 PNG，返回落盘路径。"""
    if image is None or image.isNull():
        raise ScreenshotError("截屏失败：图像为空，无法保存。")
    import app_config

    limit = int(app_config.SCREENSHOT_MAX_WIDTH) if max_width is None else int(max_width)
    scaled = scale_image(image, limit)
    target_dir = Path(directory) if directory is not None else screenshots_dir()
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
    except OSError as err:
        raise ScreenshotError(f"建不了截图目录：{target_dir}（{err}）") from err
    target = target_dir / (name or screenshot_name())
    if not scaled.save(str(target), "PNG"):
        raise ScreenshotError(f"截图保存失败（磁盘满或没有写权限）：{target}")
    return target


def cleanup_screenshots(directory: str | Path | None = None, keep: int | None = None) -> list[Path]:
    """截图目录里只留最新 ``keep`` 张 ``shot_*.png``，返回被删掉的文件列表。

    只认 ``shot_*.png``：用户自己放进来的其它文件一律不碰。
    """
    import app_config

    target_dir = Path(directory) if directory is not None else screenshots_dir()
    limit = int(app_config.SCREENSHOT_KEEP) if keep is None else int(keep)
    if limit <= 0 or not target_dir.is_dir():
        return []
    files: list[tuple[float, str, Path]] = []
    for path in target_dir.glob("shot_*.png"):
        try:
            if path.is_file():
                files.append((path.stat().st_mtime, path.name, path))
        except OSError:
            continue
    files.sort(reverse=True)  # 新的在前（同 mtime 用文件名兜底，名字里就是时间戳）
    removed: list[Path] = []
    for _, _, path in files[limit:]:
        try:
            path.unlink()
            removed.append(path)
        except OSError:
            continue
    return removed


def build_screenshot_task(question: str, image_path: str | Path) -> str:
    """把「用户的问题 + 截图路径」拼成喂给 AgentLoop 的任务文本。

    为什么要写那句「请先调用 describe_image」：文本模型只看到 task，看不到图片本身；
    不告诉它附件在哪、用什么工具看，它只能凭空猜。
    """
    text = (question or "").strip() or DEFAULT_SCREENSHOT_QUESTION
    return (
        f"{text}\n\n"
        f"【截图附件】用户刚用截图热键截了一张屏幕，图片保存在：{Path(image_path)}\n"
        "请先调用 describe_image 工具查看这张截图（path 直接传上面的完整路径，question 传用户的问题），"
        "再根据看到的内容回答或继续处理。"
    )
