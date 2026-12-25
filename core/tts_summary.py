"""TTS 摘要播报：把长回答压成"最多两句、最多 80 字"的口播稿。

只影响送 TTS 的文本：回复区 / 侧栏仍显示全文（否则一份带路径、表格的长报告要念 3 分钟）。
纯文本工具、零第三方依赖，所以单独成模块（core/tts.py 一 import 就要加载 m2m100 翻译模型，
把这几行纯函数放它旁边，单测就得陪着等十几秒）。
"""

from __future__ import annotations

import re

_FENCE_RE = re.compile(r"```.*?```", re.S)
_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_TABLE_SEP_RE = re.compile(r"^\s*\|?[\s:|-]+\|?\s*$", re.M)
_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s*", re.M)
_LIST_RE = re.compile(r"^\s*(?:[-*+•]|\d+[.)])\s+", re.M)
_EMPH_RE = re.compile(r"\*\*|__|~~|`")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[。！？!?])")


def _strip_markdown(text: str) -> str:
    """去掉代码块/表格线/标题井号/列表符号/粗体等 markdown 记号，只留念得出来的文字。"""
    s = _FENCE_RE.sub(" ", text)  # 代码块念出来没意义，整体丢
    s = _IMAGE_RE.sub(" ", s)
    s = _LINK_RE.sub(r"\1", s)  # 链接只留可见文字
    s = _TABLE_SEP_RE.sub(" ", s)
    s = _HEADING_RE.sub("", s)
    s = _LIST_RE.sub("", s)
    s = s.replace("|", " ").replace(">", " ")
    s = _EMPH_RE.sub("", s)
    s = re.sub(r"[ \t]+", " ", s)
    s = re.sub(r"\n{2,}", "\n", s)
    return s.strip()


def summarize_for_tts(text: str, max_sentences: int = 2, max_chars: int = 80) -> str:
    """把回答压成"最多 max_sentences 句、最多 max_chars 字"的口播稿（纯函数，好单测）。

    规则：去 markdown → 按 。！？!? 与换行断句 → 取前两句 → 超长截断补 "…"。
    空文本返回 ""；本来就短的回答原样返回。
    """
    if not text:
        return ""
    cleaned = _strip_markdown(text)
    if not cleaned:
        return ""
    sentences = []
    for line in cleaned.split("\n"):
        line = line.strip()
        if not line:
            continue
        for piece in _SENTENCE_SPLIT_RE.split(line):
            piece = piece.strip()
            if piece:
                sentences.append(piece)
    picked = "".join(sentences[: max(1, max_sentences)]).strip()
    if len(picked) > max_chars:
        picked = picked[:max_chars].rstrip("，、,;；:： ") + "…"
    return picked
