"""文档生成工具 document_writer：模板法生成 Word 周报 / Excel 待办清单（L3，需确认）。

为什么是「模板法」而不是让模型直接吐 docx 字节或自由排版（面试可讲）：

1. **可控**：模型只负责填结构化内容（小节标题 + 要点 / 待办条目），
   版式（标题层级、项目符号、表头样式、列宽、冻结首行）由代码固定写死。
   同一模板每次生成长得一样，不会出现「这次字体 9 号、下次 14 号」。
2. **可校验**：入参先过 pydantic（``DocumentWriterArgs``）——模板名、后缀、小节数、优先级取值
   都在调用前就拦住，错误信息直接回填给模型让它改参数重试。
3. **可测试**：渲染函数只吃参数、吐 bytes（``_render_weekly_report`` / ``_render_todo_list``），
   写盘统一走 ``os.replace`` 原子替换；单测打开产物逐段 / 逐格断言。

两个模板：``weekly_report`` → .docx（python-docx）；``todo_list`` → .xlsx（openpyxl）。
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

_TEMPLATE_SUFFIX: dict[str, str] = {"weekly_report": ".docx", "todo_list": ".xlsx"}

_MAX_SECTIONS = 20                # 周报最多几个小节
_MAX_BULLETS_PER_SECTION = 50     # 每个小节最多几条要点
_MAX_ITEMS = 200                  # 待办清单最多几条

# Excel 待办清单的表头与列宽（列顺序即写入顺序）
_XLSX_HEADERS = ("序号", "待办事项", "负责人", "截止时间", "优先级", "状态")
_XLSX_WIDTHS = (6, 46, 10, 14, 8, 10)
# 优先级的 Excel 经典「红黄绿」配色：(底色, 字色)
_PRIORITY_COLORS = {"高": ("FFC7CE", "9C0006"), "中": ("FFEB9C", "9C6500"), "低": ("C6EFCE", "006100")}


# ------------------------------------------------------------ 参数模型


class ReportSection(BaseModel):
    """周报里的一个小节：小标题 + 若干条要点。"""

    heading: str = Field(
        min_length=1,
        max_length=60,
        description="小节标题，如：本周完成 / 下周计划 / 问题与风险。",
    )
    bullets: list[str] = Field(
        default_factory=list,
        max_length=_MAX_BULLETS_PER_SECTION,
        description="该小节下的要点，每条一句话；没有要点可留空（会写成“（暂无）”）。",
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

    template: Literal["weekly_report", "todo_list"] = Field(
        description=(
            "模板：weekly_report=Word 周报（生成 .docx，用 sections）；"
            "todo_list=Excel 待办清单（生成 .xlsx，用 items）。"
        )
    )
    path: str = Field(
        min_length=1,
        max_length=260,
        description=(
            "相对工作区根的输出路径，后缀必须与模板一致：weekly_report 用 .docx，"
            "todo_list 用 .xlsx。父目录不存在会自动创建。例：reports/周报-2026-12-24.docx"
        ),
    )
    title: str = Field(
        default="",
        max_length=80,
        description="文档标题；留空用模板默认标题（工作周报 / 待办清单）。",
    )
    subtitle: str = Field(
        default="",
        max_length=120,
        description="副标题或说明，如周报的“2026-12-14 ~ 2026-12-20 · 张三”；可留空。",
    )
    sections: list[ReportSection] = Field(
        default_factory=list,
        max_length=_MAX_SECTIONS,
        description=(
            "weekly_report 专用：正文小节列表，至少 1 个。"
            '例：[{"heading": "本周完成", "bullets": ["完成 Agent 循环联调"]}]'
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
        """按模板检查必填内容：周报要有 sections，待办要有 items，且不能是空白串。"""
        if self.template == "weekly_report":
            if not self.sections:
                raise ValueError(
                    "template='weekly_report' 需要至少 1 个 section，"
                    '例如 [{"heading": "本周完成", "bullets": ["…"]}]。'
                )
            for index, section in enumerate(self.sections, 1):
                if not section.heading.strip():
                    raise ValueError(f"第 {index} 个 section 的 heading 是空白，请写一个小节标题。")
        else:
            if not self.items:
                raise ValueError(
                    "template='todo_list' 需要至少 1 条 item，"
                    '例如 [{"task": "写周报", "due": "周五", "priority": "高"}]。'
                )
            for index, item in enumerate(self.items, 1):
                if not item.task.strip():
                    raise ValueError(f"第 {index} 条 item 的 task 是空白，请写待办内容。")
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


def _render_weekly_report(args: DocumentWriterArgs, now: datetime) -> bytes:
    """按 sections 生成 Word 周报，返回 .docx 文件字节。"""
    from docx import Document
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import Pt

    doc = Document()
    _use_cjk_font(doc)

    title = args.title.strip() or "工作周报"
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
        doc.add_heading(section.heading.strip(), level=1)   # Heading 1 样式：小节标题
        bullets = [bullet.strip() for bullet in section.bullets if bullet.strip()]
        if bullets:
            for bullet in bullets:
                doc.add_paragraph(bullet, style="List Bullet")   # 项目符号列表
        else:
            doc.add_paragraph("（暂无）")

    note = doc.add_paragraph()
    note.alignment = WD_ALIGN_PARAGRAPH.RIGHT
    stamp = note.add_run(f"由桌面助手自动生成 · {now:%Y-%m-%d %H:%M}")
    stamp.italic = True
    stamp.font.size = Pt(9)

    buf = io.BytesIO()
    doc.save(buf)          # 先写内存，落盘统一由 run() 做原子替换
    return buf.getvalue()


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
        "按模板生成文档并保存到工作区：Word 周报（.docx）或 Excel 待办清单（.xlsx），返回生成的文件路径。"
        "当用户说“写一份周报 / 整理成 Word 文档 / 生成周报 / 做一个待办清单 / 导出成 Excel 表格”时使用。"
        "两种模板：template='weekly_report' 生成周报，需要 sections（每节 heading + bullets）；"
        "template='todo_list' 生成待办清单，需要 items（每条 task / owner / due / priority / done）。"
        "这是需要用户确认的高风险操作（L3）。"
        "限制：只能写工作区内的相对路径，path 后缀必须与模板一致（.docx / .xlsx）；"
        "默认 mode='create'，同名文件已存在会失败，覆盖用 mode='overwrite'；只支持这两个模板。"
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
            if args.template == "weekly_report":
                data = _render_weekly_report(args, now)
            else:
                data = _render_todo_list(args, now)
        except ImportError as err:
            package = "python-docx" if args.template == "weekly_report" else "openpyxl"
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
        if args.template == "weekly_report":
            bullet_count = sum(len([b for b in s.bullets if b.strip()]) for s in args.sections)
            what = f"Word 周报（{len(args.sections)} 个小节、{bullet_count} 条要点）"
        else:
            done_count = sum(1 for item in args.items if item.done)
            what = f"Excel 待办清单（{len(args.items)} 条待办，已完成 {done_count} 条）"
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
