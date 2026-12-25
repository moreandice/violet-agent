"""M4-2 多模态 OCR 兜底：core/ocr.py + tools/impl/ocr.py 的离线回归测试。

不装 rapidocr_onnxruntime 也能全绿：引擎一律用假替身注入；「没装依赖」的分支用
monkeypatch 把 sys.modules["rapidocr_onnxruntime"] 打成 None（导入必抛 ImportError）。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

import core.ocr as ocr_core
from core.ocr import (
    INSTALL_HINT,
    OcrError,
    OcrNotInstalledError,
    format_lines,
    ocr_available,
    recognize,
    reset_engine,
)
from tools.impl.ocr import OcrImageTool


def _write_png(path: Path, payload: bytes = b"\x89PNG\r\n\x1a\n" + b"0" * 64) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    return path


class _FakeEngine:
    """仿 rapidocr_onnxruntime 的 RapidOCR：接收路径，返回 (result, elapse)。"""

    def __init__(self, result, elapse: float = 0.02) -> None:
        self.result = result
        self.elapse = elapse
        self.paths: list[str] = []

    def __call__(self, image_path: str):
        self.paths.append(image_path)
        return self.result, self.elapse


def _box_item(text: str, score: float = 0.98):
    return [[[0, 0], [10, 0], [10, 10], [0, 10]], text, score]


@pytest.fixture(autouse=True)
def _clean_singleton():
    """每个用例前后都清掉进程内引擎单例，避免互相污染。"""
    reset_engine()
    yield
    reset_engine()


# ------------------------------------------------------------ core/ocr.py：识别与解析


def test_recognize_parses_rapidocr_tuple_into_text_and_scores(tmp_path):
    shot = _write_png(tmp_path / "shot.png")
    engine = _FakeEngine([_box_item("ModuleNotFoundError: No module named 'requests'", 0.97), _box_item("  ", 0.5), _box_item("File main.py, line 3", 0.91)])

    lines = recognize(shot, engine=engine)

    assert engine.paths == [str(shot)]
    assert lines == [("ModuleNotFoundError: No module named 'requests'", 0.97), ("File main.py, line 3", 0.91)]


def test_recognize_tolerates_none_and_bare_list_and_bad_items(tmp_path):
    shot = _write_png(tmp_path / "shot.png")
    assert recognize(shot, engine=_FakeEngine(None)) == []
    assert recognize(shot, engine=_FakeEngine([])) == []
    # 没有 (result, elapse) 包装、直接返回 result 的实现也能解析；怪条目跳过不炸
    assert recognize(shot, engine=_FakeEngine([_box_item("只有一行")])) == [("只有一行", 0.98)]
    assert recognize(shot, engine=_FakeEngine([object(), _box_item("幸存者", 0.8)])) == [("幸存者", 0.8)]


def test_recognize_formats_lines_one_per_row():
    assert format_lines([("第一行", 0.9), ("第二行", 0.8)]) == "第一行\n第二行"


def test_recognize_rejects_missing_file_before_touching_engine(tmp_path):
    engine = _FakeEngine([])
    with pytest.raises(OcrError, match="图片不存在"):
        recognize(tmp_path / "nope.png", engine=engine)
    assert engine.paths == []


def test_recognize_wraps_engine_crash_as_readable_ocr_error(tmp_path):
    shot = _write_png(tmp_path / "shot.png")

    class _Boom:
        def __call__(self, image_path: str):
            raise ValueError("onnxruntime 崩了")

    with pytest.raises(OcrError, match="OCR 识别失败.*onnxruntime 崩了"):
        recognize(shot, engine=_Boom())


def test_recognize_without_rapidocr_installed_raises_install_hint(tmp_path, monkeypatch):
    """没装 rapidocr_onnxruntime：抛 OcrNotInstalledError，消息里有安装命令（不是裸 ImportError）。"""
    shot = _write_png(tmp_path / "shot.png")
    monkeypatch.setitem(sys.modules, "rapidocr_onnxruntime", None)  # 导入必抛 ImportError

    with pytest.raises(OcrNotInstalledError) as excinfo:
        recognize(shot)

    message = str(excinfo.value)
    assert "rapidocr_onnxruntime" in message
    assert "uv pip install" in message
    assert message == INSTALL_HINT


def test_ocr_available_reflects_find_spec(monkeypatch):
    monkeypatch.setitem(sys.modules, "rapidocr_onnxruntime", None)
    import importlib.util

    real_find_spec = importlib.util.find_spec
    monkeypatch.setattr(
        importlib.util, "find_spec", lambda name, *a, **k: None if name == "rapidocr_onnxruntime" else real_find_spec(name, *a, **k)
    )
    assert ocr_available() is False


# ------------------------------------------------------------ ocr_image 工具


def test_ocr_image_tool_reads_screenshot_returns_lines_and_artifact(tmp_path):
    shots = tmp_path / "shots"
    work = tmp_path / "workspace"
    shot = _write_png(shots / "shot_20261224_181500.png")
    engine = _FakeEngine([_box_item("Traceback (most recent call last):", 0.99), _box_item("ModuleNotFoundError: No module named 'requests'", 0.96)])

    result = OcrImageTool(shots, work, engine=engine).safe_run({"path": str(shot)})

    assert result.ok
    assert "Traceback (most recent call last):" in result.output
    assert "ModuleNotFoundError: No module named 'requests'" in result.output
    assert "共 2 行" in result.output
    assert result.artifacts == [str(shot.resolve())]


def test_ocr_image_tool_resolves_relative_paths_in_both_roots(tmp_path):
    shots = tmp_path / "shots"
    work = tmp_path / "workspace"
    _write_png(shots / "a.png")
    _write_png(work / "notes" / "b.png")
    engine = _FakeEngine([_box_item("文字", 0.9)])
    tool = OcrImageTool(shots, work, engine=engine)

    assert tool.safe_run({"path": "a.png"}).ok
    assert tool.safe_run({"path": "notes/b.png"}).ok
    assert len(engine.paths) == 2


def test_ocr_image_tool_rejects_path_outside_roots_and_missing_file(tmp_path):
    shots = tmp_path / "shots"
    work = tmp_path / "workspace"
    shots.mkdir()
    work.mkdir()
    outside = _write_png(tmp_path / "outside.png")
    engine = _FakeEngine([_box_item("文字")])
    tool = OcrImageTool(shots, work, engine=engine)

    escaped = tool.safe_run({"path": str(outside)})
    assert not escaped.ok
    assert "只能查看截图目录" in escaped.error

    traversal = tool.safe_run({"path": "../outside.png"})
    assert not traversal.ok
    assert "只能查看截图目录" in traversal.error

    missing = tool.safe_run({"path": "nope.png"})
    assert not missing.ok
    assert "图片不存在" in missing.error
    assert engine.paths == []  # 越界 / 不存在都不会碰引擎


def test_ocr_image_tool_rejects_bad_suffix_empty_and_oversized_and_missing_arg(tmp_path, monkeypatch):
    shots = tmp_path / "shots"
    work = tmp_path / "workspace"
    (shots).mkdir()
    work.mkdir()
    (work / "notes.txt").write_text("不是图片", encoding="utf-8")
    _write_png(work / "empty.png", payload=b"")
    _write_png(work / "big.png", payload=b"0" * 4096)
    engine = _FakeEngine([_box_item("文字")])
    tool = OcrImageTool(shots, work, engine=engine)

    bad_suffix = tool.safe_run({"path": "notes.txt"})
    assert not bad_suffix.ok and "不支持的图片格式" in bad_suffix.error

    empty = tool.safe_run({"path": "empty.png"})
    assert not empty.ok and "空文件" in empty.error

    monkeypatch.setattr("tools.impl.ocr.MAX_IMAGE_BYTES", 1024)
    too_big = tool.safe_run({"path": "big.png"})
    assert not too_big.ok and "图片太大" in too_big.error

    missing_arg = tool.safe_run({})
    assert not missing_arg.ok and "参数校验失败" in missing_arg.error

    assert engine.paths == []


def test_ocr_image_tool_no_text_is_failure_with_hint(tmp_path):
    shots = tmp_path / "shots"
    work = tmp_path / "workspace"
    _write_png(shots / "shot.png")
    result = OcrImageTool(shots, work, engine=_FakeEngine(None)).safe_run({"path": "shot.png"})
    assert not result.ok
    assert "未识别到文字" in result.error
    assert "describe_image" in result.error


def test_ocr_image_tool_without_rapidocr_returns_install_hint_not_crash(tmp_path, monkeypatch):
    shots = tmp_path / "shots"
    work = tmp_path / "workspace"
    _write_png(shots / "shot.png")
    monkeypatch.setitem(sys.modules, "rapidocr_onnxruntime", None)

    result = OcrImageTool(shots, work).safe_run({"path": "shot.png"})

    assert not result.ok
    assert "rapidocr_onnxruntime" in result.error
    assert "uv pip install" in result.error


def test_ocr_image_tool_wraps_ocr_error(tmp_path):
    shots = tmp_path / "shots"
    work = tmp_path / "workspace"
    _write_png(shots / "shot.png")

    class _Boom:
        def __call__(self, image_path: str):
            raise RuntimeError("模型文件缺失")

    result = OcrImageTool(shots, work, engine=_Boom()).safe_run({"path": "shot.png"})
    assert not result.ok
    assert "OCR 失败" in result.error and "模型文件缺失" in result.error


def test_ocr_image_tool_is_l1_readonly_with_30s_timeout():
    from tools.impl import build_registry

    tool = build_registry().get("ocr_image")
    assert tool is not None
    assert tool.permission == "L1"
    assert tool.requires_confirmation is False
    assert tool.timeout == 30.0
    assert "仅当" in tool.description or "兜底" in tool.description
