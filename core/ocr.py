r"""本地 OCR 兜底（M4-2）：RapidOCR（onnxruntime）逐字提取图片里的文字。

定位（指导书 3.7 / 10.3）
----------------------
- 视觉模型 ``describe_image`` 为主：强在理解布局与语义；
- 本模块是**兜底**：小字、几十行日志、报错堆栈这类需要「逐字准确」的文本，视觉模型容易看漏看错，
  这时由模型调 ``ocr_image`` 工具，用 RapidOCR 把文字逐行抠出来；
- **惰性加载**：import 本模块不 import rapidocr_onnxruntime、不建引擎；第一次真正识别才加载模型；
- **不装也能跑**：没装 rapidocr_onnxruntime 时抛 ``OcrNotInstalledError``（带安装命令），
  工具层把它转成 ok=False 的一句话，不影响其它工具；
- **引擎单例 + 锁**：RapidOCR() 加载模型要几秒，进程内只建一次；多线程同时首调时不会重复加载。

RapidOCR 的返回形状（rapidocr_onnxruntime 1.x）::

    result, elapse = RapidOCR()(image_path)
    # result: [[box, text, score], ...]；没有文字时是 None / []
    # box   : 四个角点坐标；text: 识别出的字符串；score: 置信度 0~1

用法::

    from core.ocr import recognize
    for text, score in recognize("data/screenshots/shot_20261224_181500.png"):
        print(score, text)

验收探针（默认取截图目录里最新的一张）::

    .\.venv\Scripts\python.exe -m core.ocr
    .\.venv\Scripts\python.exe -m core.ocr 某张图.png
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any, Iterable

from core.logging_setup import logger

__all__ = [
    "OcrError",
    "OcrNotInstalledError",
    "INSTALL_HINT",
    "ocr_available",
    "recognize",
    "format_lines",
    "reset_engine",
    "probe",
]

#: 没装依赖时给用户/模型看的安装命令（和 requirements.txt 里的索引一致：清华源 403，华为云可用）
INSTALL_HINT = (
    "未安装 RapidOCR（ocr_image 依赖 rapidocr_onnxruntime）。如需 OCR 兜底，请在项目根目录执行："
    'uv pip install --python ".venv\\Scripts\\python.exe" rapidocr_onnxruntime '
    "--index-url https://repo.huaweicloud.com/repository/pypi/simple"
)


class OcrError(RuntimeError):
    """可预期的 OCR 错误（文件问题 / 引擎加载失败 / 识别异常）。消息写给人看。"""


class OcrNotInstalledError(OcrError):
    """没装 rapidocr_onnxruntime：消息里带上安装命令。"""


#: 进程内单例：RapidOCR() 加载模型贵，只建一次
_engine: Any | None = None
_engine_lock = threading.Lock()


def ocr_available() -> bool:
    """rapidocr_onnxruntime 装了没（只查说明，不 import、不加载模型）。"""
    try:
        import importlib.util

        return importlib.util.find_spec("rapidocr_onnxruntime") is not None
    except Exception:
        return False


def _load_engine() -> Any:
    """第一次调用才真正 import + 建 RapidOCR 引擎（加锁防并发重复加载）。"""
    global _engine
    if _engine is not None:
        return _engine
    with _engine_lock:
        if _engine is None:
            try:
                from rapidocr_onnxruntime import RapidOCR
            except ImportError as err:  # 没装（或依赖坏了）
                raise OcrNotInstalledError(INSTALL_HINT) from err
            try:
                _engine = RapidOCR()
            except Exception as err:  # 模型文件缺失 / onnxruntime 不兼容等
                raise OcrError(f"OCR 引擎加载失败：{type(err).__name__}: {err}") from err
    return _engine


def reset_engine() -> None:
    """清掉单例（测试用；生产不调用）。"""
    global _engine
    with _engine_lock:
        _engine = None


def _parse_result(raw: Any) -> list[tuple[str, float]]:
    """把 RapidOCR 的返回解析成 ``[(文字, 置信度)]``，容忍 (result, elapse) 或裸 result。"""
    items: Any = raw
    if isinstance(raw, tuple) and len(raw) == 2:
        items = raw[0]  # (result, elapse) → 只取 result
    lines: list[tuple[str, float]] = []
    for item in items or []:
        try:
            text = str(item[1]).strip()
            score = float(item[2]) if len(item) > 2 else 1.0
        except (TypeError, IndexError, ValueError):
            continue  # 个别怪条目直接跳过，不让整次识别失败
        if text:
            lines.append((text, score))
    return lines


def recognize(image_path: str | Path, *, engine: Any | None = None) -> list[tuple[str, float]]:
    """对一张图片跑 OCR，返回按阅读顺序的 ``[(文字, 置信度)]``；没有文字返回空列表。

    ``engine`` 可注入（测试用假引擎：接收路径字符串、返回 (result, elapse)）；
    不传就用进程内单例，首次调用才加载模型。
    """
    path = Path(image_path)
    if not path.is_file():
        raise OcrError(f"图片不存在：{path}")
    runner = engine if engine is not None else _load_engine()
    try:
        raw = runner(str(path))
    except OcrError:
        raise
    except Exception as err:
        raise OcrError(f"OCR 识别失败：{type(err).__name__}: {err}") from err
    return _parse_result(raw)


def format_lines(lines: Iterable[tuple[str, float]]) -> str:
    """把 ``[(文字, 置信度)]`` 拼成一行一段的纯文本（回填给模型的观察）。"""
    return "\n".join(text for text, _ in lines)


# ------------------------------------------------------------------ 验收探针


def _latest_screenshot() -> Path | None:
    import app_config

    directory = Path(app_config.SCREENSHOT_DIR)
    if not directory.is_dir():
        return None
    files = [p for p in directory.glob("shot_*.png") if p.is_file()]
    return max(files, key=lambda p: p.stat().st_mtime) if files else None


def probe(image_path: str | None = None) -> bool:
    """不碰 UI，单测「图片 → RapidOCR → 逐行文字」这一段（默认用截图目录里最新的一张）。"""
    path = Path(image_path) if image_path else _latest_screenshot()
    if path is None:
        logger.error("[ocr] 截图目录里没有 shot_*.png：先启动程序按一次截图热键，或传一张图片路径。")
        return False
    if not path.is_file():
        logger.error(f"[ocr] 图片不存在：{path}")
        return False
    started = time.perf_counter()
    try:
        lines = recognize(path)
    except OcrError as err:
        logger.error(f"[ocr] 识别失败：{err}")
        return False
    elapsed = time.perf_counter() - started
    logger.info(f"[ocr] OK {elapsed:.2f}s image={path.name} lines={len(lines)}")
    for text, score in lines[:20]:
        logger.info(f"[ocr] {score:.2f}  {text}")
    if not lines:
        logger.warning("[ocr] 没有识别到文字（图片里可能没有字，或字太小）。")
    return True


if __name__ == "__main__":
    import argparse

    from core.logging_setup import setup_logging

    setup_logging()
    parser = argparse.ArgumentParser(description="RapidOCR 探针：对一张图片逐行识别文字")
    parser.add_argument("image", nargs="?", default=None, help="图片路径（不传则用截图目录里最新的一张）")
    args = parser.parse_args()
    raise SystemExit(0 if probe(args.image) else 1)
