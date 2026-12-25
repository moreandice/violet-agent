"""ocr_image 工具（M4-2）：本地 RapidOCR 逐字提取图片文字，``describe_image`` 的兜底。

定位（指导书 3.7 / 10.3）
------------------------
- **默认先用 describe_image**（视觉模型直读）：它懂布局和语义；
- 只有「小字 / 长日志 / 报错堆栈读不准」时，才轮到本工具：它不懂语义，但逐字抠得准；
- 沙箱边界跟 describe_image 完全一样：只认截图目录 ``app_config.SCREENSHOT_DIR`` 与工作区
  ``app_config.WORKSPACE_DIR``（复用 tools.impl.vision 的路径校验，越界一律拒绝）；
- **依赖可选**：没装 rapidocr_onnxruntime 时返回 ok=False + 安装命令（一句话，不崩）。

在循环里的样子::

    Step 1  describe_image {"path": "...shot_xxx.png", "question": "这个报错什么意思"}
            → "图片是一张 Python 报错窗口，部分小字看不清……"
    Step 2  ocr_image      {"path": "...shot_xxx.png"}
            → "Traceback (most recent call last):\n  File \"main.py\", line 12 ...\nModuleNotFoundError: ..."
    Step 3  模型结合两段观察给出结论
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from core.ocr import OcrError, OcrNotInstalledError, recognize
from llm.vision import IMAGE_SUFFIXES, MAX_IMAGE_BYTES
from tools.base import BaseTool, ToolResult
from tools.impl.vision import _ImagePathError, allowed_image_roots, resolve_image_path

__all__ = ["OcrImageTool", "OcrArgs"]


class OcrArgs(BaseModel):
    path: str = Field(
        min_length=1,
        max_length=400,
        description=(
            "要识别文字的图片路径：截图热键给出的完整路径（如 D:\\agent-assistant\\data\\screenshots\\shot_20261224_181500.png），"
            "或工作区内的相对路径。"
        ),
    )


def _check_image_file(target: Path) -> str | None:
    """后缀 / 大小 / 空文件三道检查；通过返回 None，否则返回给模型看的错误文案。"""
    suffix = target.suffix.lower()
    if suffix not in IMAGE_SUFFIXES:
        return f"不支持的图片格式：{suffix or '（无后缀）'}；只支持 png / jpg / jpeg / bmp / webp。"
    try:
        size = target.stat().st_size
    except OSError as err:
        return f"读不了图片信息：{target.name}（{err}）"
    if size <= 0:
        return f"图片是空文件：{target.name}"
    if size > MAX_IMAGE_BYTES:
        return (
            f"图片太大（{size / 1024 / 1024:.1f} MB > {MAX_IMAGE_BYTES // 1024 // 1024} MB）："
            f"{target.name}，请先压缩或裁剪。"
        )
    return None


class OcrImageTool(BaseTool):
    name = "ocr_image"
    description = (
        "本地 OCR（RapidOCR）逐字提取图片 / 截图里的文字，返回按行排列的识别结果（不含语义理解）。"
        "兜底用：默认先用 describe_image 让视觉模型看图；仅当截图里是小字、长日志、报错堆栈等需要逐字准确文本，"
        "或视觉模型说看不清时才调用本工具。限制：只能识别截图目录（data/screenshots）与工作区里的图片"
        "（png/jpg/jpeg/bmp/webp，≤20MB）；只读，不修改任何文件。"
    )
    args_schema = OcrArgs
    permission = "L1"
    timeout = 30.0  # 首次要加载 RapidOCR 模型（几秒）+ CPU 推理，给 30s 别被默认 10s 砍掉

    def __init__(
        self,
        screenshot_dir: str | Path | None = None,
        workspace_dir: str | Path | None = None,
        engine: Any | None = None,
    ) -> None:
        self._screenshot_dir = Path(screenshot_dir) if screenshot_dir is not None else None
        self._workspace_dir = Path(workspace_dir) if workspace_dir is not None else None
        # 注入的假引擎（测试用）；None → core.ocr 的进程内单例（第一次真识别才加载模型）
        self._engine = engine

    def run(self, path: str) -> ToolResult:
        roots = allowed_image_roots(self._screenshot_dir, self._workspace_dir)
        try:
            target = resolve_image_path(path, roots)
        except _ImagePathError as err:
            return ToolResult(False, error=str(err))

        problem = _check_image_file(target)
        if problem:
            return ToolResult(False, error=problem)

        try:
            lines = recognize(target, engine=self._engine)
        except OcrNotInstalledError as err:
            return ToolResult(False, error=str(err))
        except OcrError as err:
            return ToolResult(False, error=f"OCR 失败：{err}")

        if not lines:
            return ToolResult(
                False,
                error="未识别到文字：图里可能没有文字，或字太小 / 太模糊。可以先用 describe_image 看整张图的内容。",
            )

        text = "\n".join(line for line, _ in lines)
        return ToolResult(True, output=f"OCR 识别结果（共 {len(lines)} 行）：\n{text}", artifacts=[str(target)])
