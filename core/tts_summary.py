"""TTS 口播稿：默认「首句 + 尾句」抽取式摘要，点名「朗读」走全文通道。

只影响送 TTS 的文本：回复区 / 侧栏仍显示全文（否则一份带路径、表格的长报告要念 3 分钟）。
**只在句子边界截断**：整句要么念、要么不念，绝不把一句话切成半句 ——
切半句读出来就是「播到一半没声音了」（旧版 `picked[:80] + "…"` 就栽在这，
残句 "我看到…" 还会被当成一句送进 TTS）。

默认口播稿（`summarize_for_tts`，10.15 起；12.28 把字数线 100 → 300）：
  - **短回答整篇全念**：句数 ≤ max_sentences 或 总字数 ≤ max_chars（默认 2 句 / 300 字）
    → 不再出现「3 句 30 字也只念前 2 句」；
  - **长回答「首句 + 尾句」**：首句（开场 / 主题）+ 尾句（结论 / 下一步），中间略去的部分
    补一句「中间内容请查看回复区。」；尾句优先取「带小节标签的口播句」
    （周报里是 `下周计划，补充危险请求拦截用例`，比孤立最后一条 bullet 更像结论），
    没有标签就取最后一句；
  - **字数线为什么从 100 提到 300**（2026-12-28）：100 字时，「一周热点」「天气 + 穿衣建议」
    这类 150~250 字的回答会被砍成「首句 + 尾句 + 中间内容请查看回复区」，用户听完还得回屏上
    看文字，反馈就是「没念完」。调到 300 字后这类回答整篇念完；超过 300 字（周报 / 长文）
    才摘要，或者用户点名「朗读」走全文通道。
    代价（cut1 + batch8 实测）：合成 ≈ 0.04 秒/字（300 字 ≈ 12 秒）、播放 ≈ 0.2 秒/字
    （300 字 ≈ 60 秒）—— 等十几秒、听一分钟，这个长度还等得起；再长就不划算了。

10.14（2026-12-25 晚）修掉两个「读不全」：
  1. **标题行不再白吃句数预算**（`_split_units`）——旧版把每个非空行都当成一个候选「句」，
     周报的 `# 标题`、`## 一、本周完成` 两行就把 2 句预算吃光，正文一句都没念。
     现在标题 / 整行加粗 / 短小节序号行是**下一句的前缀**（`pending`），贴到下一句前面，
     不单独占名额（`一、` 这类序号顺手剥掉，念出来没意义）。
  2. **用户点名「朗读」→ 全文通道**（`full_text_for_tts` + `is_read_aloud_request`）——
     摘要预算只服务于「随口问一句」的默认场景；用户明确说「朗读 / 读一下 / 念一遍」，
     就该把整篇（去 markdown 后的正文）念完。代价是合成更久，但这回是用户自己点的。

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

# —— 标题 / 小节名（10.14）：不是「一句话」，是下一句的前缀 ——
_HEADING_LINE_RE = re.compile(r"^\s{0,3}#{1,6}\s*\S")          # `## 一、本周完成`
_BOLD_LINE_RE = re.compile(r"^\s*(\*\*|__).+\1\s*$")           # 整行加粗 `**本周完成**`
_SECTION_NO_RE = re.compile(
    r"^\s*(?:[（(]?\s*[一二三四五六七八九十百]+\s*[）)、.．]|\d+\s*[、.．)）])\s*"
)                                                               # 开头序号：一、 / （二） / 1. / 3)
_TERMINAL_PUNCT = "。！？!?…"                                   # 句末标点：有它就算完整一句
_LABEL_MAX_CHARS = 16                                          # 小节名最长多短（`一、本周完成` 6 字）

# —— 默认摘要（10.15）：省略了中间内容时补的一句口播提示（不计入正文字数预算）——
_OMIT_HINT = "中间内容请查看回复区。"

# —— 「整篇全念」的两条线（`summarize_for_tts` 的默认预算）——
# 句数 ≤ FULL_READ_MAX_SENTENCES 或 总字数 ≤ FULL_READ_MAX_CHARS → 整篇全念、不摘要。
# 10.15 定的是 2 句 / 100 字；12.28 把字数线调到 300：100 字时，150~250 字的回答
# （一周热点、天气 + 穿衣建议）都会被砍成首尾两句，听着像没念完。
# 实测 cut1 + batch8：合成 ≈ 0.04 秒/字（300 字 ≈ 12 秒），播放 ≈ 0.2 秒/字（≈ 60 秒）。
FULL_READ_MAX_SENTENCES = 2
FULL_READ_MAX_CHARS = 300

# —— 「朗读」指令识别（10.14）——
_READ_ALOUD_RE = re.compile(
    r"(朗读|朗诵|念一下|念一遍|念一念|念出来|念给我听|念全文|读一下|读一遍|读一读|"
    r"读出来|读给我听|读给我|读全文|全文读|全念|全部读|整篇读)"
)
_NO_READ_RE = re.compile(r"(不用|不要|别|无需|不必|先不)\s*(?:再)?\s*(?:朗读|朗诵|念|读)")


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


def _looks_like_section_label(piece: str) -> bool:
    """`一、本周完成` / `1. 背景` 这种「短 + 带序号」的小节名（不是句子，是标题）。"""
    return len(piece) <= _LABEL_MAX_CHARS and bool(_SECTION_NO_RE.match(piece))


def _drop_section_no(piece: str) -> str:
    """把小节名开头的序号剥掉（`一、本周完成` → `本周完成`）：念「一」没有信息量。"""
    out = _SECTION_NO_RE.sub("", piece, count=1).strip()
    return out or piece


def _split_units_tagged(text: str) -> list[tuple[str, bool]]:
    """把原始回答切成「口播句」列表 → ``[(句子, 是否带小节标签), …]``（10.14 的核心，纯函数）。

    规则：
      - 先去围栏代码块（跨行，必须整段先做）→ 再逐行去 markdown 记号；
      - 一行内按 `。！？!?` 断句；
      - **标题行 / 整行加粗 / 短小节名**（句末没标点）不是句子 → 进 `pending`，
        贴到下一句前面一起念（`pending` 不占句数预算）；`一、` 这种序号顺手剥掉；
      - 其余片段（哪怕句末没标点，比如列表项 `- 大小：2 KB`）各算一句；
      - 第二个值标出「这句是标题/小节名带出来的」：`summarize_for_tts` 选尾句时优先挑它
        （`下周计划，补充…` 比孤立一条 bullet 更像「结论 / 下一步」）。
    """
    s = _FENCE_RE.sub("\n", text)  # 代码块整段换成空行
    units: list[tuple[str, bool]] = []
    pending: list[str] = []
    for raw in s.splitlines():
        if not raw.strip():
            continue
        is_heading = bool(_HEADING_LINE_RE.match(raw) or _BOLD_LINE_RE.match(raw))
        line = _strip_markdown(raw)  # 单行清洗：markdown 规则都是行内的（围栏上面已处理）
        if not line:
            continue
        for piece in (p.strip() for p in _SENTENCE_SPLIT_RE.split(line)):
            if not piece:
                continue
            if piece[-1] not in _TERMINAL_PUNCT and (is_heading or _looks_like_section_label(piece)):
                pending.append(_drop_section_no(piece))
                continue
            units.append(("，".join(pending + [piece]) if pending else piece, bool(pending)))
            pending = []
    if pending:  # 末尾只剩标题、后面没有正文 → 就念标题
        units.append(("，".join(pending), True))
    return units


def _split_units(text: str) -> list[str]:
    """只要句子的版本（全文通道 / 测试用）。"""
    return [unit for unit, _ in _split_units_tagged(text)]


def _join_units(units: list[str]) -> str:
    """拼回一段口播稿。上一句没句末标点、后面还有 → 补个「。」隔开（别让两句粘成一个词）。"""
    out: list[str] = []
    for i, u in enumerate(units):
        out.append(u)
        if i < len(units) - 1 and u[-1] not in _TERMINAL_PUNCT:
            out.append("。")
    return "".join(out).strip()


def _pick_tail(tagged: list[tuple[str, bool]]) -> str:
    """尾句：最后一个「带小节标签」的口播句（如 `下周计划，补充…`）；没有就取最后一句。"""
    for unit, labeled in reversed(tagged[1:]):
        if labeled:
            return unit
    return tagged[-1][0]


def summarize_for_tts(
    text: str,
    max_sentences: int = FULL_READ_MAX_SENTENCES,
    max_chars: int = FULL_READ_MAX_CHARS,
) -> str:
    """把回答压成口播稿（纯函数，好单测）：去 markdown → 断句 → 短则全念，长则「首句 + 尾句」。

    规则（10.15 起，抽取式、不调 LLM、0 延迟）：
      1. 去代码块 / 图片 / 链接（留文字）/ 表格分隔线 / `#` / 列表符 / 粗体反引号 / `|` / `>`，
         按行 + ``。！？!?`` 断句（**标题 / 小节名不占句数，贴到下一句前面**，见 `_split_units`）；
      2. **短回答放行**：句数 ≤ max_sentences（默认 2）或 总字数 ≤ max_chars（默认 300）
         → 整篇全念（不再截前两句）；
      3. **长回答 = 首句 + 尾句**：首句（主题 / 开场）+ 尾句（结论 / 下一步，优先取最后一个
         带小节标签的口播句）；有句子被略去 → 末尾补 `_OMIT_HINT` 提示去回复区看；
         `max_sentences=1` 时只念首句；
      4. **整句要么念、要么不念**：不切半句、不补「…」；首句再长也整句保留。

    空文本返回 ""；本来就短的回答（含 3 句 30 字这种）原样返回。
    """
    if not text:
        return ""
    tagged = _split_units_tagged(text)
    units = [unit for unit, _ in tagged]
    if not units:
        return ""

    limit = max(1, max_sentences)
    total = sum(len(unit) for unit in units)
    if len(units) <= limit or total <= max_chars:
        return _join_units(units)  # 短回答：整篇全念，没必要截

    picked = [units[0]]  # 首句：主题 / 开场
    if limit >= 2:
        tail = _pick_tail(tagged)
        if tail and tail != units[0]:
            picked.append(tail)  # 尾句：结论 / 下一步
    if len(picked) < len(units):
        picked.append(_OMIT_HINT)  # 有省略 → 告诉听的人「其余在回复区」
    return _join_units(picked)


def full_text_for_tts(text: str) -> str:
    """「朗读」指令用的全文口播稿：去 markdown + 断句 + 拼回，**不设句数 / 字数预算**。

    只在用户明确要求朗读时用（见 `is_read_aloud_request`）：合成更久是用户自己点的。
    """
    if not text:
        return ""
    return _join_units(_split_units(text))


def is_read_aloud_request(question: str) -> bool:
    """用户这句话是不是在点名「朗读」（→ 走全文通道，不摘要）。

    只认明确的朗读说法（朗读 / 读一下 / 念一遍 / 读给我听 / 读全文…），不认单字「读」
    （「读取 D 盘那个文件」不是要听）；带否定（「不用朗读」「别念了」）一律不算。
    """
    if not question:
        return False
    q = str(question).strip()
    if not q or _NO_READ_RE.search(q):
        return False
    return bool(_READ_ALOUD_RE.search(q))
