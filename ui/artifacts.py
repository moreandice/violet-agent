"""产物卡片：把 Step.artifacts 里的文件路径渲染成可点击的卡片，点击用系统默认程序打开。

链路：write_file / document_writer 成功 → ``ToolResult.artifacts`` → ``Step.artifacts``
→ ``step.to_dict()`` → ``ChatHistoryWindow.append_step()`` 渲染成卡片 → 用户点击
→ ``open_artifact()`` 交给 ``QDesktopServices.openUrl``，由系统按后缀找默认程序打开。

设计要点（面试可讲）
--------------------
- **渲染与打开分离**：``human_size`` / ``artifact_uri`` / ``artifact_card_html`` 是纯函数，
  不碰 Qt 也不碰磁盘以外的状态，能直接单测；只有 ``open_artifact`` 才真的调系统。
- **文件名要转义、href 要编码**：文件名走 ``html.escape``（防止文件名里的 ``<`` 破坏富文本），
  href 走 ``Path.as_uri()`` 做百分号编码——路径里的空格、``#``、中文不编码会在 href 里被截断，点了没反应。
- **点击时才检查文件还在不在**：trace 可能是几小时前渲染的，文件可能已被用户删除/移动。
  不存在就返回一句人话提示（侧栏显示），而不是抛 ``FileNotFoundError`` 把 Qt 槽函数打崩。
- **只认本地文件**：href 是本地生成的 ``file://`` URI，点击后用 ``QUrl.toLocalFile()`` 还原成
  本地路径再检查 ``exists()``，不渲染 http(s) 等其它 scheme 的外链。
"""

from __future__ import annotations

import html
from pathlib import Path
from urllib.parse import quote

from PyQt6.QtCore import QUrl
from PyQt6.QtGui import QDesktopServices

from core.logging_setup import logger

__all__ = [
    "human_size",
    "artifact_uri",
    "artifact_card_html",
    "open_artifact",
]

#: 卡片里文件名最多显示多少个字符，超了保留头尾、中间省略（保住扩展名）
_MAX_NAME_CHARS = 48


def human_size(size: int) -> str:
    """字节数转人话：0 B / 512 B / 1.5 KB / 2.3 MB。"""
    value = float(max(int(size), 0))
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{int(value)} B" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{int(size)} B"  # 理论到不了这里


def artifact_uri(path: str) -> str:
    """本地路径 → ``file://`` URI（中文、空格、``#`` 都会做百分号编码，富文本里才点得动）。"""
    p = Path(path)
    try:
        return (p if p.is_absolute() else p.resolve()).as_uri()
    except (OSError, ValueError):  # 极少见：盘符/UNC 解析失败时退回手工拼
        return "file:///" + quote(str(path).replace("\\", "/"), safe="/:")


def _short_name(name: str, limit: int = _MAX_NAME_CHARS) -> str:
    """太长的文件名保留头尾、中间省略：``很长的周报…1204.docx``。"""
    if len(name) <= limit:
        return name
    keep = limit - 1
    head = keep // 2
    return name[:head] + "…" + name[-(keep - head):]


def artifact_card_html(path: str) -> str:
    """渲染一个产物卡片（Qt 富文本表格）：📄 可点文件名 · 大小 · 完整路径。

    - 文件还在：文件名是 ``<a href="file:///...">``，点击后由 ``ChatHistoryWindow`` 接住；
    - 文件没了：不渲染链接，直接说明「已不存在」，免得用户点了没反应。
    """
    raw = str(path or "").strip()
    if not raw:
        return (
            '<table width="100%" cellspacing="0" cellpadding="5">'
            '<tr><td bgcolor="#f3ece0"><span style="color:#8a7f70;">📄 （空产物路径）</span></td></tr></table>'
        )

    p = Path(raw)
    shown = html.escape(_short_name(p.name or raw))
    exists = False
    size_text = ""
    try:
        exists = p.exists()
        if exists and p.is_file():
            size_text = " · " + human_size(p.stat().st_size)
    except OSError:
        exists = False

    if exists:
        href = html.escape(artifact_uri(raw), quote=True)
        title = (
            f'<a href="{href}" style="color:#2f4f6f;text-decoration:none;">📄 <b>{shown}</b></a>'
            f'<span style="color:#8a7f70;">{size_text} · 点击用默认程序打开</span>'
        )
    else:
        title = (
            '<span style="color:#8a7f70;">📄 <b>' + shown + '</b>'
            '（文件已不存在，可能被移动或删除）</span>'
        )

    return (
        '<table width="100%" cellspacing="0" cellpadding="5">'
        f'<tr><td bgcolor="#f7f1e3">{title}<br>'
        f'<span style="color:#8a7f70;">{html.escape(raw)}</span></td></tr></table>'
    )


def open_artifact(path: str) -> tuple[bool, str]:
    """用系统默认程序打开产物文件；返回 ``(是否成功, 给侧栏显示的一句话)``，永不抛异常。"""
    raw = str(path or "").strip()
    if not raw:
        return False, "产物路径为空，无法打开。"

    p = Path(raw)
    try:
        if not p.exists():
            return False, f"产物已不存在（可能被移动或删除）：{p}"
    except OSError as err:
        return False, f"无法访问产物：{p}（{err}）"

    try:
        opened = bool(QDesktopServices.openUrl(QUrl.fromLocalFile(str(p))))
    except Exception as err:
        logger.exception("[artifacts] 打开产物失败")
        return False, f"打开产物失败：{p}（{type(err).__name__}: {err}）"
    if not opened:
        return False, f"系统里没有能打开它的程序：{p.name}"
    return True, f"已用系统默认程序打开：{p.name}"
