"""TTS 摘要播报：把长回答压成「最多 2 句、最多 100 字」的整句口播稿（约 15 秒语音）。

只影响送 TTS 的文本：回复区 / 侧栏仍显示全文（否则一份带路径、表格的长报告要念 3 分钟）。
**只在句子边界截断**：下一句整句放不下就不念它，绝不把一句话切成半句 ——
切半句读出来就是「播到一半没声音了」（旧版 `picked[:80] + "…"` 就栽在这，
残句 "我看到…" 还会被当成一句送进 TTS）。
**为什么预算这么小**：实测 GPT-SoVITS 合成 ≈ 音频时长 × 1.3（约 0.25 秒/字）——
合成比播放慢，口播稿越长，用户等「出声」的时间就越长（300 字 ≈ 70 秒合成 + 55 秒播放）。
2 句 / 100 字 ≈ 15 秒语音 / 合成 20 秒，回复框等语音的时间才在可接受范围；
再长就该让回复区文字承担，而不是让用户干等朗读。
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


def summarize_for_tts(text: str, max_sentences: int = 2, max_chars: int = 100) -> str:
    """把回答压成口播稿（纯函数，好单测）：去 markdown → 断句 → 取整句直到预算用完。

    规则：去代码块 / 图片 / 链接（留文字）/ 表格分隔线 / `#` / 列表符 / 粗体反引号 / `|` / `>`，
    按换行和 ``。！？!?`` 断句 → 逐句累加，最多 max_sentences 句（默认 2）、最多 max_chars 字（默认 100）。
    **只在句子边界截断**：下一句整句放不下就停（不切半句）；第一句本身就超预算时也整句保留。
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
    picked: list[str] = []
    total = 0
    for piece in sentences[: max(1, max_sentences)]:
        if picked and total + len(piece) > max_chars:
            break  # 这一句整句放不下 → 整句不念；绝不切半句
        picked.append(piece)
        total += len(piece)
    return "".join(picked).strip()
