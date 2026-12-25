"""ui/artifacts.py 的单元测试 + 侧栏产物卡片的离屏 UI 测试。

不碰真剪贴板、不真开程序：``QDesktopServices.openUrl`` 用 monkeypatch 打桩。
"""

from __future__ import annotations

import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QUrl
from PyQt6.QtGui import QDesktopServices
from PyQt6.QtWidgets import QApplication

from ui.artifacts import artifact_card_html, artifact_uri, human_size, open_artifact


#: 全局唯一的 QApplication：必须用模块级变量托住引用，只在函数里临时建一个会被 GC 掉，
#: 后面的窗口操作就成了 use-after-free（Windows 上直接 0xC0000409 崩掉，没有 traceback）。
_APP: QApplication | None = None


def _qapp() -> QApplication:
    # test_workers.py 里建的也是 QApplication：谁先建都行，全局只能有一个
    global _APP
    if _APP is None:
        _APP = QApplication.instance() or QApplication([])
    return _APP


# ------------------------------------------------------------------ 纯函数


def test_human_size_handles_bytes_and_units():
    assert human_size(0) == "0 B"
    assert human_size(1023) == "1023 B"
    assert human_size(1024) == "1.0 KB"
    assert human_size(1536) == "1.5 KB"
    assert human_size(5 * 1024 * 1024) == "5.0 MB"
    assert human_size(-1) == "0 B"  # 脏数据不抛，当 0 处理


def test_artifact_uri_percent_encodes_spaces_chinese_and_hash(tmp_path):
    target = tmp_path / "周报 示例#1.docx"
    uri = artifact_uri(str(target))
    assert uri.startswith("file:///")
    assert " " not in uri and "#" not in uri
    assert "%E5%91%A8%E6%8A%A5" in uri  # 「周报」的 UTF-8 百分号编码
    assert QUrl(uri).toLocalFile().endswith("周报 示例#1.docx")  # 能还原回原路径

    # 相对路径先 resolve 成绝对路径，不会生成 file:///相对路径 这种打不开的 URI
    rel = artifact_uri("some/relative file.txt")
    assert rel.startswith("file:///") and " " not in rel


def test_card_for_existing_file_is_a_link_with_size_and_full_path(tmp_path):
    target = tmp_path / "周报 示例#1.docx"
    target.write_bytes(b"x" * 1536)

    card = artifact_card_html(str(target))

    assert "href=\"file:///" in card
    assert "%E5%91%A8%E6%8A%A5" in card  # href 里中文做了编码
    assert "周报 示例#1.docx" in card
    assert "1.5 KB" in card
    assert "点击用默认程序打开" in card
    assert str(target).replace("&", "&amp;") in card  # 完整路径也显示出来


def test_card_for_missing_file_has_no_link_and_says_so(tmp_path):
    missing = tmp_path / "已被删掉.docx"
    card = artifact_card_html(str(missing))
    assert "href=" not in card
    assert "已不存在" in card
    assert "已被删掉.docx" in card

    assert "空产物路径" in artifact_card_html("")
    assert "空产物路径" in artifact_card_html("   ")


def test_card_escapes_html_in_file_name(tmp_path):
    # Windows 文件名不能含 < >，用合法的 & 验证转义（& 不转义会被富文本当成实体开头）
    target = tmp_path / "a&b.txt"
    target.write_text("x", encoding="utf-8")
    card = artifact_card_html(str(target))
    assert "a&amp;b.txt" in card
    assert "a&b.txt" not in card.replace("&amp;", "")


# ------------------------------------------------------------------ open_artifact


def test_open_artifact_hands_a_local_file_url_to_the_system(tmp_path, monkeypatch):
    target = tmp_path / "笔记 #1.txt"
    target.write_text("hi", encoding="utf-8")
    seen: list[QUrl] = []
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda url: seen.append(url) or True)

    ok, message = open_artifact(str(target))

    assert ok is True and "笔记 #1.txt" in message
    assert len(seen) == 1
    assert Path(seen[0].toLocalFile()) == target  # 交给系统的是本地文件 URL


def test_open_artifact_missing_file_never_calls_the_system(tmp_path, monkeypatch):
    called: list[QUrl] = []
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda url: called.append(url) or True)

    ok, message = open_artifact(str(tmp_path / "nope.docx"))

    assert ok is False and "不存在" in message
    assert called == []


def test_open_artifact_empty_path_and_system_refusal(tmp_path, monkeypatch):
    ok, message = open_artifact("   ")
    assert ok is False and "为空" in message

    target = tmp_path / "a.txt"
    target.write_text("x", encoding="utf-8")
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda url: False)
    ok, message = open_artifact(str(target))
    assert ok is False and "没有能打开" in message and "a.txt" in message


def test_open_artifact_turns_system_exception_into_a_message(tmp_path, monkeypatch):
    target = tmp_path / "a.txt"
    target.write_text("x", encoding="utf-8")

    def boom(url):
        raise RuntimeError("shell 挂了")

    monkeypatch.setattr(QDesktopServices, "openUrl", boom)

    ok, message = open_artifact(str(target))  # 不抛异常
    assert ok is False and "RuntimeError" in message and "shell 挂了" in message


# ------------------------------------------------------------------ 侧栏 UI（离屏）


def test_history_window_renders_artifact_card_and_click_opens_it(tmp_path, monkeypatch):
    _qapp()
    import ui.chat_window as chat_mod
    from ui.chat_window import ChatHistoryWindow

    target = tmp_path / "周报 示例.docx"
    target.write_bytes(b"x" * 2048)

    win = ChatHistoryWindow()
    try:
        win.append_step(
            {
                "idx": 0,
                "tool": "document_writer",
                "args": {"template": "weekly_report"},
                "status": "ok",
                "elapsed": 0.2,
                "result": "已生成周报",
                "artifacts": [str(target)],
            }
        )
        plain = win.text_display.toPlainText()
        assert "周报 示例.docx" in plain
        assert "2.0 KB" in plain
        assert "点击用默认程序打开" in plain

        opened: list[str] = []
        monkeypatch.setattr(
            chat_mod, "open_artifact", lambda path: (opened.append(path) or (True, "已打开"))
        )
        win._on_anchor_clicked(QUrl.fromLocalFile(str(target)))
        assert [Path(path) for path in opened] == [target]  # toLocalFile() 是正斜杠，按 Path 比

        # 打不开时：不抛异常，把原因写进侧栏
        monkeypatch.setattr(chat_mod, "open_artifact", lambda path: (False, "产物已不存在：x"))
        win._on_anchor_clicked(QUrl.fromLocalFile(str(target)))
        assert "【产物】产物已不存在：x" in win.text_display.toPlainText()
    finally:
        win.close()


def test_history_window_step_without_artifacts_renders_no_card():
    _qapp()
    from ui.chat_window import ChatHistoryWindow

    win = ChatHistoryWindow()
    try:
        win.append_step({"idx": 0, "tool": "get_weather", "args": {}, "status": "ok", "result": "晴"})
        plain = win.text_display.toPlainText()
        assert "get_weather" in plain
        assert "点击用默认程序打开" not in plain
    finally:
        win.close()
