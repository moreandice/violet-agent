"""截图 / 图片理解：把一张本地图片变成视觉模型能读的 ``data:`` URI，再要一句文字描述（M4-1）。

对应指导书 3.7「技术主线五：多模态（对应 M4）」。

在整条链路里的位置::

    全局热键 → 截图落盘 data/screenshots/shot_*.png
      → 用户的问题 + 图片路径拼成任务（ui/screenshot.build_screenshot_task）
      → ReAct 循环：模型调用 describe_image 工具（tools/impl/vision.py）
      → 本模块：读图 → 缩放 → base64 → content 数组 → 视觉模型 → 文字描述
      → 描述作为 role=tool 的结果回填进上下文，模型据此回答 / 继续调别的工具

设计要点（面试可讲）
--------------------
- **多模态协议长什么样**：OpenAI 兼容的 Chat Completions 里，带图消息的 ``content`` 不是字符串而是
  数组：``[{"type": "text", "text": "..."}, {"type": "image_url", "image_url": {"url": "data:image/png;base64,..."}}]``。
  图片走 base64 data URI，整张图内联在请求体里，不依赖公网可访问的图片 URL。
- **为什么先缩放**：视觉 token 与像素数正相关。屏截图往往 1920~3840 宽，先缩到 1280 宽再编码，
  base64 体积明显变小、首字延迟也下降，小字仍够看（``SCREENSHOT_MAX_WIDTH`` 可调）。
- **为什么不引入 Pillow**：解码 / 缩放 / 重新编码 PNG 全用 PyQt6 的 ``QImage``（项目本来就依赖 Qt）；
  ``QImage`` 不依赖 QApplication，可以在工具自己的线程（ThreadPoolExecutor）里跑。
- **视觉模型单独配**：``VISION_MODEL_NAME``（如 qwen3-vl-plus / qwen-vl-plus），key / url 缺省沿用文本模型；
  没配就抛 ``LLMConfigError``，由工具层转成一句「怎么配」的 ok=False，而不是让整个程序起不来。
- **感知与决策解耦**：视觉模型只负责「看图 → 文字观察」，ReAct 循环保持纯文本协议。
  好处：换 VL 模型不影响循环；不要求 VL 模型支持 function calling；trace / 评测里留下的是可读的文本。

用法::

    from llm.vision import describe_image
    print(describe_image("data/screenshots/shot_20261224_181500.png", "这个报错是什么意思？"))

验收探针（默认取截图目录里最新的一张）::

    .\\.venv\\Scripts\\python.exe -m llm.vision
    .\\.venv\\Scripts\\python.exe -m llm.vision 某张图.png "图里写了什么"
"""

from __future__ import annotations

import base64
import time
from pathlib import Path
from typing import Any, Mapping, Sequence

from PyQt6.QtCore import QBuffer, QIODevice, Qt
from PyQt6.QtGui import QImage

import app_config
from core.logging_setup import logger
from llm.client import LLMClient, LLMClientError, LLMConfigError

__all__ = [
    "VisionError",
    "IMAGE_SUFFIXES",
    "MAX_IMAGE_BYTES",
    "DEFAULT_QUESTION",
    "encode_image_data_uri",
    "build_vision_content",
    "describe_image",
    "vision_client_from_config",
    "probe",
]

#: 视觉模型能读的图片后缀（解码仍由 Qt 做，这里只做第一道白名单）
IMAGE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".bmp", ".webp"})
#: 单张图片上限：超过就不往请求体里塞了（base64 还会再胖 1/3）
MAX_IMAGE_BYTES = 20 * 1024 * 1024
#: 调用方没给 question 时的默认问法
DEFAULT_QUESTION = "请用中文详细描述这张图片的内容；如果是报错或弹窗，请把关键信息指出来。"


class VisionError(RuntimeError):
    """图片读不了 / 编码失败 / 模型没给文字。消息写给人看，由工具层转成 ok=False。"""


# ------------------------------------------------------------------ 配置


def vision_client_from_config(**overrides: Any) -> LLMClient:
    """按 config.env 的 VISION_* 构造客户端；没配 ``VISION_MODEL_NAME`` 抛 ``LLMConfigError``。"""
    model = str(app_config.VISION_MODEL_NAME or "").strip()
    if not model:
        raise LLMConfigError(
            "VISION_MODEL_NAME 未配置：请在 config.env 里填视觉模型名（如 qwen3-vl-plus / qwen-vl-plus），"
            "key / API_URL 不填则沿用文本模型的配置。"
        )
    settings: dict[str, Any] = {
        "api_key": app_config.VISION_API_KEY or app_config.LLM_API_KEY,
        "api_url": app_config.VISION_API_URL or app_config.LLM_API_URL,
        "model": model,
        "temperature": app_config.LLM_TEMPERATURE,
        "max_tokens": app_config.LLM_MAX_TOKENS,
        "read_timeout": app_config.VISION_TIMEOUT_SECONDS,
    }
    settings.update({key: value for key, value in overrides.items() if value is not None})
    return LLMClient(**settings)


# ------------------------------------------------------------------ 图片 → data URI


def _encode_png(image: QImage) -> bytes:
    """QImage → PNG 字节串（走内存 QBuffer，不落临时文件）。"""
    buffer = QBuffer()
    if not buffer.open(QIODevice.OpenModeFlag.WriteOnly):
        raise VisionError("图片编码失败：打不开内存缓冲区。")
    try:
        if not image.save(buffer, "PNG"):
            raise VisionError("图片编码失败：QImage 写不出 PNG。")
        return bytes(buffer.data())
    finally:
        buffer.close()


def encode_image_data_uri(image_path: str | Path, max_width: int | None = None) -> str:
    """读一张本地图片 → 必要时等比缩到 ``max_width`` 宽 → 编码成 ``data:image/png;base64,...``。

    Args:
        image_path: 图片文件路径。
        max_width: 最宽多少像素；``None`` 读 ``app_config.SCREENSHOT_MAX_WIDTH``（默认 1280）；
            ``<= 0`` 表示不缩放。
    """
    path = Path(image_path)
    if not path.is_file():
        raise VisionError(f"图片不存在：{path}")
    suffix = path.suffix.lower()
    if suffix not in IMAGE_SUFFIXES:
        raise VisionError(f"不支持的图片格式：{suffix or '（无后缀）'}；只支持 png / jpg / jpeg / bmp / webp。")
    try:
        size = path.stat().st_size
    except OSError as err:
        raise VisionError(f"读不了图片信息：{path}（{err}）") from err
    if size <= 0:
        raise VisionError(f"图片是空文件：{path.name}")
    if size > MAX_IMAGE_BYTES:
        raise VisionError(
            f"图片太大（{size / 1024 / 1024:.1f} MB > {MAX_IMAGE_BYTES // 1024 // 1024} MB）：{path.name}，请先压缩或裁剪。"
        )

    image = QImage(str(path))
    if image.isNull():
        raise VisionError(f"图片解码失败（文件损坏或后缀与内容不符）：{path.name}")
    limit = app_config.SCREENSHOT_MAX_WIDTH if max_width is None else int(max_width)
    if limit > 0 and image.width() > limit:
        image = image.scaledToWidth(limit, Qt.TransformationMode.SmoothTransformation)
    data = _encode_png(image)
    return "data:image/png;base64," + base64.b64encode(data).decode("ascii")


def build_vision_content(prompt: str, image_uris: Sequence[str]) -> list[dict[str, Any]]:
    """拼一条多模态 user 消息的 ``content`` 数组：先文字、后若干张图。"""
    parts: list[dict[str, Any]] = [{"type": "text", "text": str(prompt)}]
    for uri in image_uris:
        parts.append({"type": "image_url", "image_url": {"url": str(uri)}})
    return parts


# ------------------------------------------------------------------ 看图


def describe_image(
    image_path: str | Path,
    question: str = "",
    *,
    client: Any | None = None,
    max_width: int | None = None,
) -> str:
    """让视觉模型看一张图并返回文字描述（失败抛 ``VisionError`` / ``LLMClientError``）。

    ``client`` 可注入（测试用假客户端；不传就按 VISION_* 配置现建一个 ``LLMClient``）。
    """
    uri = encode_image_data_uri(image_path, max_width=max_width)
    prompt = (question or "").strip() or DEFAULT_QUESTION
    if client is None:
        client = vision_client_from_config()
    messages = [{"role": "user", "content": build_vision_content(prompt, [uri])}]
    resp = client.chat(messages)
    text = ""
    if isinstance(resp, Mapping):
        text = str(resp.get("content") or "").strip()
    if not text:
        raise VisionError("视觉模型没有返回文字描述（content 为空）；可以重试一次，或改用 ocr_image（如已安装）。")
    return text


# ------------------------------------------------------------------ 验收探针


def _latest_screenshot() -> Path | None:
    directory = Path(app_config.SCREENSHOT_DIR)
    if not directory.is_dir():
        return None
    files = [p for p in directory.glob("shot_*.png") if p.is_file()]
    return max(files, key=lambda p: p.stat().st_mtime) if files else None


def probe(image_path: str | None = None, question: str = "") -> bool:
    """不碰 UI，单测「图片 → 视觉模型 → 文字」这一段（默认用截图目录里最新的一张）。"""
    path = Path(image_path) if image_path else _latest_screenshot()
    if path is None:
        logger.error("[vision] 截图目录里没有 shot_*.png：先启动程序按一次截图热键，或传一张图片路径。")
        return False
    try:
        client = vision_client_from_config()
    except LLMConfigError as err:
        logger.error(f"[vision] 配置不完整：{err}")
        return False
    started = time.perf_counter()
    try:
        text = describe_image(path, question, client=client)
    except (VisionError, LLMClientError) as err:
        logger.error(f"[vision] 调用失败：{err}")
        return False
    logger.info(
        f"[vision] OK {time.perf_counter() - started:.2f}s model={client.model} image={path.name} "
        f"chars={len(text)}"
    )
    logger.info(f"[vision] 描述：{text[:300]}")
    return True


if __name__ == "__main__":
    import argparse

    from core.logging_setup import setup_logging

    setup_logging()
    parser = argparse.ArgumentParser(description="视觉模型探针：看一张图并打印描述")
    parser.add_argument("image", nargs="?", default=None, help="图片路径（不传则用截图目录里最新的一张）")
    parser.add_argument("question", nargs="?", default="", help="想问的问题（可空）")
    args = parser.parse_args()
    raise SystemExit(0 if probe(args.image, args.question) else 1)
