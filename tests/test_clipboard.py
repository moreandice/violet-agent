"""剪贴板工具测试（离线、零依赖、不碰真实系统剪贴板）。

覆盖：
- 注册表里的权限分级：clipboard_reader=L1、clipboard_writer=L2（不需要 L3 确认）；
- 读：正常文本 / 空剪贴板 / 超长截断 / 后端可预期错误 / 后端意外异常；
- 写：成功覆盖 / 参数校验（空、纯空白、超长）/ 后端可预期错误；
- Windows 后端在非 Windows 平台给出可读错误（不调用真实 Win32）。
"""

from __future__ import annotations

import pytest

import tools.impl.clipboard as clipboard_mod
from tools.impl import build_registry
from tools.impl.clipboard import (
    ClipboardError,
    ClipboardReaderTool,
    ClipboardWriterTool,
    WindowsClipboardBackend,
    _to_crlf,
    _to_lf,
)


class FakeClipboard:
    def __init__(self, text: str = "") -> None:
        self.text = text
        self.reads = 0
        self.writes: list[str] = []

    def read_text(self) -> str:
        self.reads += 1
        return self.text

    def write_text(self, text: str) -> None:
        self.writes.append(text)
        self.text = text


class BrokenClipboard:
    def __init__(self, error: BaseException) -> None:
        self.error = error
        self.calls = 0

    def read_text(self) -> str:
        self.calls += 1
        raise self.error

    def write_text(self, text: str) -> None:
        self.calls += 1
        raise self.error


def test_registry_permissions_are_l1_read_and_l2_notice_only():
    reg = build_registry()
    reader = reg.get("clipboard_reader")
    writer = reg.get("clipboard_writer")
    assert reader is not None and writer is not None
    assert reader.permission == "L1" and reader.requires_confirmation is False
    assert writer.permission == "L2" and writer.requires_confirmation is False


def test_clipboard_reader_returns_text_and_calls_backend():
    backend = FakeClipboard("第一行\n第二行")
    res = ClipboardReaderTool(backend).safe_run({})

    assert res.ok is True
    assert "共 7 字" in res.output
    assert "第一行\n第二行" in res.output
    assert backend.reads == 1


def test_clipboard_reader_empty_is_success_with_explanation():
    backend = FakeClipboard("")
    res = ClipboardReaderTool(backend).safe_run({})

    assert res.ok is True
    assert "没有纯文本内容" in res.output
    assert backend.reads == 1


def test_clipboard_reader_clips_long_text_with_head_and_tail():
    text = "头" + ("中" * 7000) + "尾"
    res = ClipboardReaderTool(FakeClipboard(text)).safe_run({})

    assert res.ok is True
    assert f"共 {len(text)} 字" in res.output
    assert "已截断" in res.output
    assert res.output.count("中") < 7000


def test_clipboard_reader_reports_expected_and_unexpected_backend_errors():
    res = ClipboardReaderTool(BrokenClipboard(ClipboardError("剪贴板被占用"))).safe_run({})
    assert res.ok is False and "剪贴板被占用" in res.error

    res = ClipboardReaderTool(BrokenClipboard(RuntimeError("后端崩了"))).safe_run({})
    assert res.ok is False
    assert "工具内部异常" in res.error and "后端崩了" in res.error


def test_clipboard_writer_overwrites_and_reports_preview():
    backend = FakeClipboard("旧内容")
    res = ClipboardWriterTool(backend).safe_run({"text": "新的剪贴板内容"})

    assert res.ok is True
    assert backend.writes == ["新的剪贴板内容"]
    assert backend.text == "新的剪贴板内容"
    assert "已写入剪贴板" in res.output and "7 字" in res.output
    assert res.artifacts == []


@pytest.mark.parametrize(
    "args",
    [
        {},
        {"text": ""},
        {"text": "   \n\t  "},
        {"text": "x" * 100_001},
    ],
)
def test_clipboard_writer_validation_failures_never_call_backend(args):
    backend = FakeClipboard("旧内容")
    res = ClipboardWriterTool(backend).safe_run(args)

    assert res.ok is False
    assert "参数校验失败" in res.error
    assert backend.writes == []
    assert backend.text == "旧内容"


def test_clipboard_writer_reports_backend_errors():
    res = ClipboardWriterTool(BrokenClipboard(ClipboardError("剪贴板被占用"))).safe_run(
        {"text": "abc"}
    )
    assert res.ok is False and "剪贴板被占用" in res.error

    res = ClipboardWriterTool(BrokenClipboard(RuntimeError("写失败"))).safe_run({"text": "abc"})
    assert res.ok is False
    assert "工具内部异常" in res.error and "写失败" in res.error


def test_line_endings_are_normalized_for_windows_clipboard():
    assert _to_lf("a\r\nb\rc\nd") == "a\nb\nc\nd"
    assert _to_crlf("a\r\nb\rc\nd") == "a\r\nb\r\nc\r\nd"


def test_windows_backend_refuses_other_platforms_with_readable_error(monkeypatch):
    monkeypatch.setattr(clipboard_mod.sys, "platform", "linux")
    with pytest.raises(ClipboardError, match="只支持 Windows"):
        WindowsClipboardBackend()
