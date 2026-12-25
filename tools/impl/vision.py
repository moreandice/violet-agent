"""describe_image 工具：让视觉模型「看」一张本地图片（截图）并返回文字描述（L1 只读，M4-1）。

定位（指导书 3.7）：
- 默认**视觉模型直读**，不要求先 OCR；OCR（RapidOCR）是「小字 / 长日志读不准」时的可选兜底；
- **沙箱边界**：只认两处目录 —— 截图目录 ``app_config.SCREENSHOT_DIR``（热键截出来的 PNG）
  和 ``app_config.WORKSPACE_DIR``（和文件工具同一套边界）。模型给绝对路径也行、给工作区相对路径也行，
  统一 ``resolve()`` 后判断最终落点是否在允许目录里，越界就拒绝；
- **没配视觉模型不是崩溃**：返回 ``ok=False`` + 一句「在 config.env 填 VISION_MODEL_NAME」；
- 成功时把图片路径放进 ``artifacts``：侧栏会出现可点击的卡片，点开就能看原图。

在循环里的样子::

    Step 1  describe_image  {"path": "D:\\...\\data\\screenshots\\shot_20261224_181500.png", "question": "这个报错什么意思"}
            → 结果："图片是一张 Python 报错窗口，关键信息：ModuleNotFoundError: No module named 'requests'…"
    Step 2  …模型基于这段文字回答，或继续调 write_file / document_writer 产出排障记录…
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Sequence

from pydantic import BaseModel, Field

from llm.client import LLMClientError, LLMConfigError
from llm.vision import VisionError, describe_image, vision_client_from_config
from tools.base import BaseTool, ToolResult

__all__ = ["DescribeImageTool", "DescribeImageArgs", "resolve_image_path", "allowed_image_roots"]


class _ImagePathError(ValueError):
    """可预期的路径错误：消息写给模型/用户看，直接进 ToolResult.error。"""


def allowed_image_roots(
    screenshot_dir: str | Path | None = None, workspace_dir: str | Path | None = None
) -> list[Path]:
    """允许看图的根目录：截图目录 + 工作区（懒加载 app_config）；describe_image 与 ocr_image 共用。"""
    import app_config

    shots = Path(screenshot_dir) if screenshot_dir is not None else Path(app_config.SCREENSHOT_DIR)
    work = Path(workspace_dir) if workspace_dir is not None else Path(app_config.WORKSPACE_DIR)
    return [shots.resolve(), work.resolve()]


def _inside(target: Path, roots: Sequence[Path]) -> bool:
    for root in roots:
        try:
            target.relative_to(root)
            return True
        except ValueError:
            continue
    return False


def resolve_image_path(raw: str, roots: Sequence[Path]) -> Path:
    """把模型给的 path 解析成允许目录内的图片路径；越界 / 不存在都抛 ``_ImagePathError``。

    绝对路径：只看最终落点是否在允许目录里；相对路径：分别拼到截图目录、工作区根下找，
    哪个存在用哪个（都不存在就报「图片不存在」）。
    """
    text = (raw or "").strip().strip('"').strip("'")
    if not text:
        raise _ImagePathError("path 不能为空：请传图片的完整路径（截图热键给出的那个）。")
    if "\x00" in text:
        raise _ImagePathError("path 含有非法字符（NUL）。")

    candidate = Path(text.replace("\\", "/"))
    if candidate.is_absolute() or candidate.drive:
        targets = [candidate.resolve()]
    else:
        targets = [(root / candidate).resolve() for root in roots]

    allowed = [target for target in targets if _inside(target, roots)]
    if not allowed:
        raise _ImagePathError(
            f"只能查看截图目录（data/screenshots）或工作区里的图片，已拒绝：{text!r}。"
        )
    for target in allowed:
        if target.is_file():
            return target
    raise _ImagePathError(
        f"图片不存在：{text!r}。请核对路径（截图热键会给出完整路径），或先用 list_dir 看看工作区里有什么。"
    )


class DescribeImageArgs(BaseModel):
    path: str = Field(
        min_length=1,
        max_length=400,
        description=(
            "图片路径：截图热键给出的完整路径（如 D:\\agent-assistant\\data\\screenshots\\shot_20261224_181500.png），"
            "或工作区内的相对路径（如 notes/screen.png）。"
        ),
    )
    question: str = Field(
        default="",
        max_length=500,
        description="想问这张图的问题，如「这个报错是什么意思」。留空则让模型描述整张图。",
    )


class DescribeImageTool(BaseTool):
    name = "describe_image"
    description = (
        "用视觉模型查看一张本地图片（屏幕截图 / 照片），返回图片内容的文字描述；传了 question 就按问题回答。"
        "当任务里出现【截图附件】并给出图片路径、或用户让你看某张截图 / 图片时使用。"
        "如果图里是小字、长日志或报错堆栈、需要逐字准确的文本，或你看不清，可再用 ocr_image 工具逐字提取。"
        "限制：只能查看截图目录（data/screenshots）与工作区里的图片（png/jpg/jpeg/bmp/webp，≤20MB）；"
        "只读，不修改任何文件。"
    )
    args_schema = DescribeImageArgs
    permission = "L1"
    timeout = 90.0  # 视觉模型比文本模型慢：给足 90s，别让工具的强制超时先把它砍了

    def __init__(
        self,
        screenshot_dir: str | Path | None = None,
        workspace_dir: str | Path | None = None,
        client: Any | None = None,
    ) -> None:
        self._screenshot_dir = Path(screenshot_dir) if screenshot_dir is not None else None
        self._workspace_dir = Path(workspace_dir) if workspace_dir is not None else None
        # 注入的假客户端（测试用）；None → 每次按 VISION_* 配置现建 LLMClient
        self._client = client

    def run(self, path: str, question: str = "") -> ToolResult:
        roots = allowed_image_roots(self._screenshot_dir, self._workspace_dir)
        try:
            target = resolve_image_path(path, roots)
        except _ImagePathError as err:
            return ToolResult(False, error=str(err))

        client = self._client
        if client is None:
            try:
                client = vision_client_from_config()
            except LLMConfigError as err:
                return ToolResult(False, error=f"未配置视觉模型：{err}")

        try:
            text = describe_image(target, question, client=client)
        except (VisionError, LLMClientError) as err:
            return ToolResult(False, error=f"看图失败：{err}")
        return ToolResult(True, output=text, artifacts=[str(target)])
