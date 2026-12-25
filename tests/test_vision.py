"""M4-1 多模态：llm/vision.py + tools/impl/vision.py 的离线回归测试。"""

from __future__ import annotations

import base64
from pathlib import Path

import pytest
from PyQt6.QtGui import QColor, QImage

from llm.client import LLMConfigError, _normalize_content
from llm.vision import (
    VisionError,
    build_vision_content,
    describe_image,
    encode_image_data_uri,
)
from tools.impl.vision import DescribeImageTool


def _write_png(path: Path, width: int = 120, height: int = 60) -> Path:
    image = QImage(width, height, QImage.Format.Format_RGB32)
    image.fill(QColor("#336699"))
    assert image.save(str(path), "PNG")
    return path


class _FakeClient:
    def __init__(self, content: str = "图里是一个 Python 报错窗口") -> None:
        self.content = content
        self.calls: list[dict] = []

    def chat(self, messages, tools=None):
        self.calls.append({"messages": messages, "tools": tools})
        return {"content": self.content, "tool_calls": [], "finish_reason": "stop", "usage": {}}


# ------------------------------------------------------------ data URI / 协议


def test_encode_image_scales_to_max_width_and_builds_png_data_uri(tmp_path):
    source = _write_png(tmp_path / "wide.png", width=240, height=120)

    uri = encode_image_data_uri(source, max_width=120)

    assert uri.startswith("data:image/png;base64,")
    raw = base64.b64decode(uri.split(",", 1)[1])
    decoded = QImage.fromData(raw)
    assert not decoded.isNull()
    assert (decoded.width(), decoded.height()) == (120, 60)  # 等比缩放，不拉伸


def test_encode_image_zero_width_means_no_scaling(tmp_path):
    source = _write_png(tmp_path / "wide.png", width=240, height=120)
    raw = base64.b64decode(encode_image_data_uri(source, max_width=0).split(",", 1)[1])
    decoded = QImage.fromData(raw)
    assert (decoded.width(), decoded.height()) == (240, 120)


def test_encode_image_rejects_missing_bad_suffix_and_corrupt_content(tmp_path):
    with pytest.raises(VisionError, match="不存在"):
        encode_image_data_uri(tmp_path / "nope.png")

    txt = tmp_path / "a.txt"
    txt.write_text("x", encoding="utf-8")
    with pytest.raises(VisionError, match="不支持"):
        encode_image_data_uri(txt)

    broken = tmp_path / "broken.png"
    broken.write_bytes(b"not a png")
    with pytest.raises(VisionError, match="解码失败"):
        encode_image_data_uri(broken)


def test_build_vision_content_uses_openai_compatible_parts():
    parts = build_vision_content("这个报错什么意思？", ["data:image/png;base64,AAAA"])
    assert parts == [
        {"type": "text", "text": "这个报错什么意思？"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
    ]


def test_describe_image_injects_question_and_data_uri_into_messages(tmp_path):
    source = _write_png(tmp_path / "shot.png")
    client = _FakeClient("图里是 ModuleNotFoundError")

    answer = describe_image(source, "哪里错了？", client=client)

    assert answer == "图里是 ModuleNotFoundError"
    assert len(client.calls) == 1
    assert client.calls[0]["tools"] is None  # 看图请求不需要再传工具 schema
    message = client.calls[0]["messages"][0]
    assert message["role"] == "user"
    content = message["content"]
    assert isinstance(content, list)
    assert content[0] == {"type": "text", "text": "哪里错了？"}
    assert content[1]["type"] == "image_url"
    assert content[1]["image_url"]["url"].startswith("data:image/png;base64,")


def test_describe_image_uses_default_question_when_blank(tmp_path):
    source = _write_png(tmp_path / "shot.png")
    client = _FakeClient("描述")
    describe_image(source, "   ", client=client)
    text = client.calls[0]["messages"][0]["content"][0]["text"]
    assert "请用中文详细描述" in text


def test_describe_image_raises_when_vision_model_returns_no_text(tmp_path):
    source = _write_png(tmp_path / "shot.png")
    with pytest.raises(VisionError, match="没有返回文字"):
        describe_image(source, client=_FakeClient("   "))


def test_normalize_content_joins_multimodal_text_parts():
    assert _normalize_content(None) == ""
    assert _normalize_content("纯文本") == "纯文本"
    assert _normalize_content(
        [{"type": "text", "text": "第一段"}, {"type": "text", "text": "第二段"}]
    ) == "第一段第二段"


# ------------------------------------------------------------ describe_image 工具


def test_describe_image_tool_reads_absolute_screenshot_and_returns_artifact(tmp_path):
    shots = tmp_path / "screenshots"
    work = tmp_path / "workspace"
    shots.mkdir()
    work.mkdir()
    target = _write_png(shots / "shot_20261224_120000_000.png")
    client = _FakeClient("屏幕上是导入报错")

    result = DescribeImageTool(shots, work, client=client).safe_run(
        {"path": str(target), "question": "怎么解决？"}
    )

    assert result.ok
    assert result.output == "屏幕上是导入报错"
    assert result.artifacts == [str(target.resolve())]
    assert client.calls[0]["messages"][0]["content"][0]["text"] == "怎么解决？"


def test_describe_image_tool_resolves_relative_paths_in_both_roots(tmp_path):
    shots = tmp_path / "screenshots"
    work = tmp_path / "workspace"
    (work / "notes").mkdir(parents=True)
    shots.mkdir()
    _write_png(shots / "shot.png")
    _write_png(work / "notes" / "screen.png")
    tool = DescribeImageTool(shots, work, client=_FakeClient("ok"))

    assert tool.safe_run({"path": "shot.png"}).ok
    assert tool.safe_run({"path": "notes/screen.png"}).ok


def test_describe_image_tool_rejects_outside_roots_and_missing_file(tmp_path):
    shots = tmp_path / "screenshots"
    work = tmp_path / "workspace"
    shots.mkdir()
    work.mkdir()
    outside = _write_png(tmp_path / "outside.png")
    tool = DescribeImageTool(shots, work, client=_FakeClient("ok"))

    escaped = tool.safe_run({"path": str(outside)})
    assert not escaped.ok
    assert "已拒绝" in escaped.error

    traversal = tool.safe_run({"path": "../outside.png"})
    assert not traversal.ok
    assert "已拒绝" in traversal.error or "不存在" in traversal.error

    missing = tool.safe_run({"path": "shot_missing.png"})
    assert not missing.ok
    assert "图片不存在" in missing.error


def test_describe_image_tool_without_model_returns_config_hint(tmp_path, monkeypatch):
    shots = tmp_path / "screenshots"
    work = tmp_path / "workspace"
    shots.mkdir()
    work.mkdir()
    _write_png(shots / "shot.png")

    import tools.impl.vision as vision_tool

    def no_model():
        raise LLMConfigError("VISION_MODEL_NAME 未配置")

    monkeypatch.setattr(vision_tool, "vision_client_from_config", no_model)
    result = vision_tool.DescribeImageTool(shots, work).safe_run({"path": "shot.png"})

    assert not result.ok
    assert "未配置视觉模型" in result.error
    assert "VISION_MODEL_NAME" in result.error


def test_describe_image_tool_wraps_vision_failure_as_tool_error(tmp_path):
    shots = tmp_path / "screenshots"
    work = tmp_path / "workspace"
    shots.mkdir()
    work.mkdir()
    _write_png(shots / "shot.png")

    class _BoomClient:
        def chat(self, messages, tools=None):
            raise VisionError("模型返回空")

    result = DescribeImageTool(shots, work, client=_BoomClient()).safe_run({"path": "shot.png"})
    assert not result.ok
    assert "看图失败" in result.error
    assert "模型返回空" in result.error
