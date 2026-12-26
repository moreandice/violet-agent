"""文档生成工具 document_writer：模板法生成 Word 周报 / 书信 / 文案 与 Excel 待办清单（L3，需确认）。

为什么是「模板法」而不是让模型直接吐 docx 字节或自由排版（面试可讲）：

1. **可控**：模型只负责填结构化内容（小节标题 + 要点 / 待办条目），
   版式（标题层级、项目符号、表头样式、列宽、冻结首行）由代码固定写死。
   同一模板每次生成长得一样，不会出现「这次字体 9 号、下次 14 号」。
2. **可校验**：入参先过 pydantic（``DocumentWriterArgs``）——模板名、后缀、小节数、优先级取值
   都在调用前就拦住，错误信息直接回填给模型让它改参数重试。
3. **可测试**：渲染函数只吃参数、吐 bytes（``_render_sections_docx`` / ``_render_todo_list``），
   写盘统一走 ``os.replace`` 原子替换；单测打开产物逐段 / 逐格断言。

「版式」和「内容」解耦：文档类模板共用同一份入参结构 ``sections``（小节标题 + 若干条内容），
要不要打项目符号、heading 能不能留空、空小节写不写「（暂无）」，由模板（kind）决定：

- ``weekly_report`` → .docx：Heading 1 小节 + List Bullet 要点，空小节写「（暂无）」；
- ``letter``        → .docx：书信（感谢信 / 求职信 / 情书…），heading 可留空，每条 bullet 是一段正文；
- ``copywriting``   → .docx：文案（宣传文案 / 朋友圈文案 / 演讲稿…），heading 写版本或渠道，每条 bullet 是一条文案；
- ``todo_list``     → .xlsx：待办清单（openpyxl，表头 / 优先级配色 / 冻结 / 筛选在 ``_render_todo_list``）。

新增一种 Word 文档 = 加一个模板名 + 一处默认标题 / 文案 + 在 ``_render_sections_docx`` 里定版式，
模型侧只是换个 template 字符串 —— 不用改循环、不用改工具协议（10.15 从「只会写周报」泛化）。

第三方库都在 run() 里**惰性导入**：没装 python-docx 时整个项目照常启动、注册表照常构建，
只有真去生成 Word 时才返回一句「需要安装 python-docx」的 ok=False，而不是 import 期直接炸。

写文件与 write_file 同样属于 L3（不可逆写）：``permission = "L3"`` →
``requires_confirmation`` 自动为 True，由 Agent 循环在执行前弹确认框；
路径沙箱复用 files.py 的 ``_resolve``（只能落在 WORKSPACE_DIR 内）。
成功时把文件的真实绝对路径放进 ``ToolResult.artifacts``，供侧栏产物卡片 / trace 使用。
"""

from __future__ import annotations

import io
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from tools.base import ToolResult
from tools.impl.files import _PathError, _WorkspaceTool, _human_size, _label, _resolve

# ------------------------------------------------------------ 常量

_TEMPLATE_SUFFIX: dict[str, str] = {
    "weekly_report": ".docx",
    "letter": ".docx",
    "copywriting": ".docx",
    "todo_list": ".xlsx",
}

# Word 文档类模板（共用 _render_sections_docx）：默认标题 + 结果文案里的称呼 / 量词
_DOCX_DEFAULT_TITLES: dict[str, str] = {
    "weekly_report": "工作周报",
    "letter": "书信",
    "copywriting": "文案",
}
_DOCX_KIND_LABEL: dict[str, tuple[str, str]] = {
    "weekly_report": ("Word 周报", "条要点"),
    "letter": ("Word 书信", "段正文"),
    "copywriting": ("Word 文案", "条内容"),
}

_MAX_SECTIONS = 20                # 最多几个小节
_MAX_BULLETS_PER_SECTION = 50     # 每个小节最多几条内容
_MAX_ITEMS = 200                  # 待办清单最多几条

# Excel 待办清单的表头与列宽（列顺序即写入顺序）
_XLSX_HEADERS = ("序号", "待办事项", "负责人", "截止时间", "优先级", "状态")
_XLSX_WIDTHS = (6, 46, 10, 14, 8, 10)
# 优先级的 Excel 经典「红黄绿」配色：(底色, 字色)
_PRIORITY_COLORS = {"高": ("FFC7CE", "9C0006"), "中": ("FFEB9C", "9C6500"), "低": ("C6EFCE", "006100")}


# ------------------------------------------------------------ 参数模型


class ReportSection(BaseModel):
    """周报 / 书信 / 文案 里的一个小节：小标题 + 若干条内容。

    heading 不在这里卡 min_length：*书信* 允许小节没有标题（正文直接写），
    「哪个模板必须有什么」统一交给 DocumentWriterArgs._check_template_fields 按模板校验。
    """

    heading: str = Field(
        default="",
        max_length=60,
        description=(
            "小节标题：周报写「本周完成 / 下周计划」，文案写版本或渠道（「朋友圈版 / 小红书版」）；"
            "书信的 heading 可以留空（整封信一个正文小节时）。"
        ),
    )
    bullets: list[str] = Field(
        default_factory=list,
        max_length=_MAX_BULLETS_PER_SECTION,
        description=(
            "该小节下的内容，每条一句：周报里是一条要点（空小节写“（暂无）”）；"
            "书信里是一段正文（称呼 / 正文 / 落款各一条）；文案里是一条文案。"
        ),
    )


class TodoItem(BaseModel):
    """待办清单里的一行。"""

    task: str = Field(min_length=1, max_length=200, description="待办事项内容。")
    owner: str = Field(default="", max_length=40, description="负责人，可留空。")
    due: str = Field(
        default="", max_length=40, description="截止时间（自由文本，如 周五 / 2026-12-31），可留空。"
    )
    priority: Literal["高", "中", "低"] = Field(default="中", description="优先级：高 / 中 / 低，默认中。")
    done: bool = Field(default=False, description="是否已完成，默认 false（未完成）。")


class DocumentWriterArgs(BaseModel):
    """document_writer 的入参。template 决定用哪个模板、哪些字段必填。"""

    template: Literal["weekly_report", "letter", "copywriting", "todo_list"] = Field(
        description=(
            "模板：weekly_report=Word 周报（.docx，用 sections）；"
            "letter=Word 书信（.docx，感谢信 / 求职信 / 情书等，用 sections，heading 可留空）；"
            "copywriting=Word 文案（.docx，宣传文案 / 朋友圈文案 / 演讲稿等，用 sections）；"
            "todo_list=Excel 待办清单（.xlsx，用 items）。"
        )
    )
    path: str = Field(
        min_length=1,
        max_length=260,
        description=(
            "相对工作区根的输出路径，后缀必须与模板一致：weekly_report / letter / copywriting 用 .docx，"
            "todo_list 用 .xlsx。父目录不存在会自动创建。例：reports/周报-2026-12-24.docx、letters/感谢信.docx"
        ),
    )
    title: str = Field(
        default="",
        max_length=80,
        description="文档标题；留空用模板默认标题（工作周报 / 书信 / 文案 / 待办清单）。",
    )
    subtitle: str = Field(
        default="",
        max_length=120,
        description=(
            "副标题或说明，如周报的“2026-12-14 ~ 2026-12-20 · 张三”、"
            "书信的“致王老师”、文案的“平台：朋友圈”；可留空。"
        ),
    )
    sections: list[ReportSection] = Field(
        default_factory=list,
        max_length=_MAX_SECTIONS,
        description=(
            "weekly_report / letter / copywriting 共用：正文小节列表，至少 1 个。"
            '周报例：[{"heading": "本周完成", "bullets": ["完成 Agent 循环联调"]}]；'
            '书信例：[{"heading": "", "bullets": ["尊敬的王老师：", "……", "学生：张三"]}]；'
            '文案例：[{"heading": "朋友圈版", "bullets": ["一杯热咖啡，暖你一整个冬天。"]}]'
        ),
    )
    items: list[TodoItem] = Field(
        default_factory=list,
        max_length=_MAX_ITEMS,
        description=(
            "todo_list 专用：待办条目列表，至少 1 条。"
            '例：[{"task": "写周报", "owner": "我", "due": "周五", "priority": "高", "done": false}]'
        ),
    )
    mode: Literal["create", "overwrite"] = Field(
        default="create",
        description="create=新建（默认，同名文件已存在则失败）；overwrite=覆盖同名文件（会丢原内容）。",
    )

    @model_validator(mode="after")
    def _check_template_fields(self) -> "DocumentWriterArgs":
        """按模板检查必填内容（错误信息直接回填给模型，让它改参数重试）。

        - weekly_report：sections 至少 1 个；每节 heading 必填，bullets 可空（渲染成「（暂无）」）；
        - letter：sections 至少 1 个；heading 可留空，但每节至少要有一段正文（bullets 非空）；
        - copywriting：sections 至少 1 个；每节 heading 必填（版本 / 渠道），且至少有一条内容；
        - todo_list：items 至少 1 条；每条 task 非空白。
        """
        if self.template == "todo_list":
            if not self.items:
                raise ValueError(
                    "template='todo_list' 需要至少 1 条 item，"
                    '例如 [{"task": "写周报", "due": "周五", "priority": "高"}]。'
                )
            for index, item in enumerate(self.items, 1):
                if not item.task.strip():
                    raise ValueError(f"第 {index} 条 item 的 task 是空白，请写待办内容。")
            return self

        if not self.sections:
            examples = {
                "weekly_report": '例如 [{"heading": "本周完成", "bullets": ["…"]}]',
                "letter": '例如 [{"heading": "正文", "bullets": ["尊敬的王老师：", "…"]}]',
                "copywriting": '例如 [{"heading": "朋友圈版", "bullets": ["…"]}]',
            }
            raise ValueError(
                f"template={self.template!r} 需要至少 1 个 section，{examples[self.template]}。"
            )
        for index, section in enumerate(self.sections, 1):
            if self.template != "letter" and not section.heading.strip():
                raise ValueError(f"第 {index} 个 section 的 heading 是空白，请写一个小节标题。")
            if self.template != "weekly_report" and not any(b.strip() for b in section.bullets):
                what = "一段正文" if self.template == "letter" else "一条内容"
                raise ValueError(
                    f"第 {index} 个 section 的 bullets 是空的；"
                    f"template={self.template!r} 每节至少要写{what}。"
                )
        return self


# ------------------------------------------------------------ 渲染（纯函数：参数 → 文件字节）


def _use_cjk_font(doc: Any, font_name: str = "微软雅黑") -> None:
    """把默认模板里常用样式的中文字体换成微软雅黑（python-docx 默认主题在中文 Word 里偏旧）。"""
    from docx.oxml.ns import qn

    for style_name in ("Normal", "Title", "Heading 1", "List Bullet"):
        try:
            style = doc.styles[style_name]
        except KeyError:  # 模板里没有这个样式就跳过，不让字体问题拖垮整个生成
            continue
        style.font.name = font_name          # 会创建/设置 rFonts 的 w:ascii / w:hAnsi
        style.element.rPr.rFonts.set(qn("w:eastAsia"), font_name)


def _render_sections_docx(args: DocumentWriterArgs, now: datetime, kind: str) -> bytes:
    """按 sections 生成 Word 文档，返回 .docx 文件字节（周报 / 书信 / 文案 共用骨架）。

    骨架：Title 大标题（可带居中斜体副标题）→ 逐节「Heading 1 小节标题 + 内容」→ 右下角生成时间。
    差别只在版式（kind）：
      - weekly_report：内容打项目符号（List Bullet），空小节写「（暂无）」；
      - letter：小节标题可留空（空了就不打标题）；每条 bullet 是一段正文（普通段落，不打项目符号），
        空小节不写占位（书信里写「（暂无）」很怪）；
      - copywriting：小节标题必填（版本 / 渠道）；每条 bullet 是一段文案（普通段落，方便整段复制）。
    """
    from docx import Document
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import Pt

    doc = Document()
    _use_cjk_font(doc)

    title = args.title.strip() or _DOCX_DEFAULT_TITLES[kind]
    doc.core_properties.title = title

    doc.add_heading(title, level=0)          # Title 样式：大标题
    subtitle = args.subtitle.strip()
    if subtitle:
        para = doc.add_paragraph()
        para.alignment = WD_ALIGN_PARAGRAPH.CENTER
        run = para.add_run(subtitle)
        run.italic = True
        run.font.size = Pt(10.5)

    for section in args.sections:
        heading = section.heading.strip()
        if heading:
            doc.add_heading(heading, level=1)   # Heading 1 样式：小节标题（书信可留空）
        bullets = [bullet.strip() for bullet in section.bullets if bullet.strip()]
        if kind == "weekly_report":
            if bullets:
                for bullet in bullets:
                    doc.add_paragraph(bullet, style="List Bullet")   # 项目符号列表
            else:
                doc.add_paragraph("（暂无）")
        else:
            for bullet in bullets:
                doc.add_paragraph(bullet)       # 书信 / 文案：正文段落，不打项目符号

    note = doc.add_paragraph()
    note.alignment = WD_ALIGN_PARAGRAPH.RIGHT
    stamp = note.add_run(f"由桌面助手自动生成 · {now:%Y-%m-%d %H:%M}")
    stamp.italic = True
    stamp.font.size = Pt(9)

    buf = io.BytesIO()
    doc.save(buf)          # 先写内存，落盘统一由 run() 做原子替换
    return buf.getvalue()


def _render_weekly_report(args: DocumentWriterArgs, now: datetime) -> bytes:
    """周报：sections 每节「小节标题 + 项目符号要点」，空小节写「（暂无）」。"""
    return _render_sections_docx(args, now, "weekly_report")


def _render_letter(args: DocumentWriterArgs, now: datetime) -> bytes:
    """书信：sections 的 heading 可留空，每条 bullet 是一段正文（称呼 / 正文 / 落款）。"""
    return _render_sections_docx(args, now, "letter")


def _render_copywriting(args: DocumentWriterArgs, now: datetime) -> bytes:
    """文案：sections 每节 heading 是版本 / 渠道，每条 bullet 是一段文案。"""
    return _render_sections_docx(args, now, "copywriting")


def _render_todo_list(args: DocumentWriterArgs, now: datetime) -> bytes:
    """按 items 生成 Excel 待办清单，返回 .xlsx 文件字节。

    版式：第 1 行合并大标题，第 2 行副标题/生成时间，第 3 行表头，第 4 行起是数据；
    表头深蓝白字、全表细边框、优先级红黄绿、冻结表头（A4）、启用自动筛选。
    """
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    ws = wb.active
    ws.title = "待办清单"

    title = args.title.strip() or "待办清单"
    thin = Side(style="thin", color="BFBFBF")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    last_col = len(_XLSX_HEADERS)

    # ---- 第 1 行：大标题（合并 A1:F1）
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=last_col)
    head = ws.cell(row=1, column=1, value=title)
    head.font = Font(size=16, bold=True)
    head.alignment = Alignment(horizontal="center", vertical="center")
    ws.row_dimensions[1].height = 28

    # ---- 第 2 行：副标题 + 生成时间（合并 A2:F2）
    ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=last_col)
    meta = ws.cell(row=2, column=1, value=f"{args.subtitle.strip() or '待办清单'} · 生成于 {now:%Y-%m-%d %H:%M}")
    meta.font = Font(size=9, color="808080")
    meta.alignment = Alignment(horizontal="center", vertical="center")

    # ---- 第 3 行：表头
    header_row = 3
    header_fill = PatternFill("solid", fgColor="2F5597")
    for col, text in enumerate(_XLSX_HEADERS, 1):
        cell = ws.cell(row=header_row, column=col, value=text)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center", vertical="center")
        cell.border = border
    ws.row_dimensions[header_row].height = 20

    # ---- 第 4 行起：数据行
    for seq, item in enumerate(args.items, 1):
        row = header_row + seq
        values = (
            seq,
            item.task.strip(),
            item.owner.strip(),
            item.due.strip(),
            item.priority,
            "已完成" if item.done else "未完成",
        )
        for col, value in enumerate(values, 1):
            cell = ws.cell(row=row, column=col, value=value)
            cell.border = border
            if col == 2:
                cell.alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)
            else:
                cell.alignment = Alignment(horizontal="center", vertical="center")

        priority_cell = ws.cell(row=row, column=5)
        background, foreground = _PRIORITY_COLORS[item.priority]
        priority_cell.fill = PatternFill("solid", fgColor=background)
        priority_cell.font = Font(color=foreground, bold=True)

        if item.done:
            ws.cell(row=row, column=6).font = Font(color="006100")

    # ---- 收尾：列宽 / 冻结表头 / 自动筛选
    for col, width in enumerate(_XLSX_WIDTHS, 1):
        ws.column_dimensions[get_column_letter(col)].width = width
    ws.freeze_panes = f"A{header_row + 1}"
    ws.auto_filter.ref = f"A{header_row}:{get_column_letter(last_col)}{header_row + len(args.items)}"

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ------------------------------------------------------------ 工具


class DocumentWriterTool(_WorkspaceTool):
    name = "document_writer"
    description = (
        "按模板生成文档并保存到工作区：Word 周报 / 书信 / 文案（.docx）或 Excel 待办清单（.xlsx），"
        "返回生成的文件路径。"
        "当用户说“写一份周报 / 写一封信 / 写封感谢信 / 求职信 / 情书 / 道歉信 / 写个宣传文案 / "
        "朋友圈文案 / 小红书文案 / 演讲稿 / 祝福语 / 整理成 Word 文档 / 做一个待办清单 / 导出成 Excel 表格”时使用。"
        "四个模板（template）："
        "weekly_report=周报，需要 sections（每节 heading + bullets 要点，空小节写“（暂无）”）；"
        "letter=书信，sections 的 heading 可留空，每条 bullet 是一段正文（称呼 / 正文 / 落款各一条）；"
        "copywriting=文案，sections 每节 heading 写版本或渠道（如“朋友圈版”“小红书版”），bullets 每项是一条文案；"
        "todo_list=待办清单，需要 items（每条 task / owner / due / priority / done）。"
        "这是需要用户确认的高风险操作（L3）。"
        "限制：只能写工作区内的相对路径，path 后缀必须与模板一致（.docx / .xlsx）；"
        "默认 mode='create'，同名文件已存在会失败，覆盖用 mode='overwrite'；只支持这四个模板。"
    )
    args_schema = DocumentWriterArgs
    permission = "L3"   # requires_confirmation 自动为 True：生成文件不可撤销，必须先经用户确认
    timeout = 20.0

    def run(
        self,
        template: str,
        path: str,
        title: str = "",
        subtitle: str = "",
        sections: list[Any] | None = None,
        items: list[Any] | None = None,
        mode: str = "create",
    ) -> ToolResult:
        # safe_run 传进来的是 model_dump() 之后的样子（嵌套对象变成了 dict），
        # 这里再校验一次把它变回 ReportSection / TodoItem 对象，后面就能按属性访问。
        args = DocumentWriterArgs.model_validate(
            {
                "template": template,
                "path": path,
                "title": title,
                "subtitle": subtitle,
                "sections": sections or [],
                "items": items or [],
                "mode": mode,
            }
        )

        root = self.root
        try:
            target = _resolve(root, path)
        except _PathError as err:
            return ToolResult(False, error=str(err))
        if target == root.resolve():
            return ToolResult(
                False, error="path 指向了工作区根目录本身，请给出文件名（如 reports/周报.docx）。"
            )
        if target.is_dir():
            return ToolResult(False, error=f"{path!r} 是一个已存在的目录，不能当文件写；请换一个文件名。")

        suffix = _TEMPLATE_SUFFIX[args.template]
        if target.suffix.lower() != suffix:
            return ToolResult(
                False,
                error=(
                    f"template={args.template!r} 生成的是 {suffix} 文件，path 应以 {suffix} 结尾"
                    f"（收到 {path!r}）。请改 path 的后缀，或换一个匹配的 template。"
                ),
            )
        if args.mode == "create" and target.exists():
            return ToolResult(
                False,
                error=(
                    f"文件已存在：{path!r}。要覆盖请用 mode='overwrite'，"
                    "或换一个带日期的新文件名（如 周报-2026-12-24.docx）。"
                ),
            )

        now = datetime.now()
        try:
            if args.template == "todo_list":
                data = _render_todo_list(args, now)
            else:
                data = _render_sections_docx(args, now, args.template)
        except ImportError as err:
            package = "openpyxl" if args.template == "todo_list" else "python-docx"
            return ToolResult(
                False,
                error=(
                    f"生成该文档需要第三方库 {package}，当前环境未安装（{err}）。"
                    f"请先安装 {package} 后重试；或改用 write_file 写纯文本。"
                ),
            )

        # 先写同目录临时文件再 os.replace：写到一半失败也不会留下半截文件
        tmp = target.with_name(f".{target.name}.tmp")
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_bytes(data)
            os.replace(tmp, target)
            size = target.stat().st_size
        except OSError as err:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            return ToolResult(False, error=f"写入 {_label(root, target)} 失败：{err}")

        label = _label(root, target)
        if args.template == "todo_list":
            done_count = sum(1 for item in args.items if item.done)
            what = f"Excel 待办清单（{len(args.items)} 条待办，已完成 {done_count} 条）"
        else:
            kind_label, unit = _DOCX_KIND_LABEL[args.template]
            bullet_count = sum(len([b for b in s.bullets if b.strip()]) for s in args.sections)
            what = f"{kind_label}（{len(args.sections)} 个小节、{bullet_count} {unit}）"
        return ToolResult(
            True,
            output=f"已生成 {what}：{label}，{_human_size(size)}。",
            artifacts=[str(target)],
        )


__all__ = [
    "ReportSection",
    "TodoItem",
    "DocumentWriterArgs",
    "DocumentWriterTool",
]
