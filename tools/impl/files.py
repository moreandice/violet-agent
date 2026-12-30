"""文件工具：list_dir / read_file / search_files（L1）与 write_file（L3）。

三条设计主线（面试可讲）：

1. **沙箱边界**：默认边界是「工作区根目录」（app_config.WORKSPACE_DIR）。
   write_file 只碰工作区；list_dir / read_file / search_files 的相对路径也按工作区解析，
   只有显式传入 D 盘绝对路径（如 ``D:/Downloads``）才放行到 D 盘（只读）。
   路径统一经 ``_resolve()`` / ``_resolve_readable()``：先 ``Path.resolve()`` 消掉 ``..``、符号链接
   与目录联接点，再确认最终落点仍在允许范围内；越界路径一律拒绝并回一句人话。
   只靠「提示词里叫模型别乱来」不叫安全边界。

2. **读要有上限，写要留后路**：
   - list_dir 最多列 200 项，read_file 文本单文件 2 MB（.docx / .xlsx 放宽到 20 MB）、
     默认 120 行、约 6000 字；超了就「截断 + 告诉模型怎么接着读（start_line=…）」，
     而不是把上下文撑爆；
   - read_file 按**后缀分派**（10.15）：文本走「解码 → 按行编号」；`.docx` 用 python-docx 按正文
     顺序取「段落一行 / 表格一行（单元格用 ` | ` 拼）」；`.xlsx` 用 openpyxl 每个工作表逐行取；
     解析库**惰性导入**（没装 → 可读的 ok=False，不是 import 期炸）；PDF / PPT 等暂不支持，
     直接告诉模型「先转成 docx / txt」；
   - write_file 默认 mode="create"（文件已存在就失败），追加用 append、覆盖用 overwrite，
     不默认覆盖别人的文件；单次最多 10 万字符。

3. **失败/空结果的语义**：路径越界、文件不存在、是目录、二进制、编码不认识 —— 都是
   ``ok=False`` + 「哪里错 + 下一步怎么办」；search_files 查不到命中是 ``ok=True``
   （搜索成功，只是没结果），这两件事不能混。search_files 只按文件名匹配、只返回路径，
   不读文件正文，因此扫 D 盘这类大目录也快，也不会把文件内容带进上下文。

write_file 的 permission 是 L3：``BaseTool.requires_confirmation`` 会自动为 True，
由 Agent 循环在执行前弹确认（本文件不弹窗、不判断确认，那是循环层的职责）。
"""

from __future__ import annotations

import io
import os
import stat
import time
from collections import deque
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from tools.base import BaseTool, ToolResult

# ------------------------------------------------------------ 上限常量

_ENTRY_LIMIT = 200                     # list_dir 最多列多少项
_MAX_READ_BYTES = 2 * 1024 * 1024      # read_file 单文件最大字节数
_CHAR_BUDGET = 6000                    # read_file 单次回填给模型的字数上限
_MAX_WRITE_CHARS = 100_000             # write_file 单次最多写多少字符
_MAX_SCAN_FILES = 200_000              # search_files 最多扫描多少个文件（太大时还会被时间预算截停）
_SEARCH_TIME_BUDGET = 12.0             # search_files 内部时间预算（秒），保证在工具 20s 超时前返回部分结果
_ALLOWED_DRIVE = "D"                   # 工作区之外只开放这个盘（只读，仅绝对路径）
_BINARY_SNIFF = 4096                   # 取前 4 KB 判断是不是二进制（含 NUL 字节）
_SKIP_DIR_NAMES = frozenset({"$recycle.bin", "system volume information"})
_MAX_OFFICE_BYTES = 20 * 1024 * 1024   # .docx / .xlsx 是 zip 包，原文件上限放宽到 20 MB
_OFFICE_SUFFIXES = (".docx", ".xlsx")  # read_file 能解析的 Office 文档后缀
# 能识别出「是什么格式」但暂时读不了的二进制：给一句「先转成 docx / txt」而不是干巴巴的「二进制」
_UNSUPPORTED_BINARY_HINT = {
    ".pdf": "PDF",
    ".pptx": "PowerPoint 文件（.pptx）",
    ".doc": "旧版 Word 文件（.doc）",
    ".xls": "旧版 Excel 文件（.xls）",
}


class _PathError(Exception):
    """可预期的路径错误：消息是写给模型/用户看的，直接进 ToolResult.error。"""


def _default_root() -> Path:
    """工作区根：懒加载 app_config（只 import tools 时不碰配置、不建目录）。"""
    import app_config

    return app_config.WORKSPACE_DIR


def _resolve(root: Path, raw: str) -> Path:
    """把模型给的相对路径解析成工作区内的绝对路径；越界/绝对路径抛 _PathError。

    为什么不能只做字符串检查（比如 ".." in raw）：模型可能写 ``notes/../..``、
    ``./a/../../b``，还可能通过工作区里的符号链接跳出去；``resolve()`` 会展开它们，
    再 ``relative_to(base)`` 判断最终落点是否仍在沙箱内 —— 只看最终落点最可靠。
    """
    text = (raw or "").strip()
    if not text:
        raise _PathError('path 不能为空；工作区根目录请写 "."。')
    if "\x00" in text:
        raise _PathError("path 含有非法字符（NUL）。")
    normalized = text.replace("\\", "/")
    candidate = Path(normalized)
    if candidate.is_absolute() or candidate.drive or normalized.startswith("/"):
        raise _PathError(
            f"只接受相对工作区根的路径（如 notes/todo.md），不接受绝对路径：{text!r}。"
        )
    base = root.resolve()
    target = (base / candidate).resolve()
    try:
        target.relative_to(base)
    except ValueError:
        raise _PathError(
            f"路径越出工作区边界，已拒绝：{text!r}。只能访问工作区内的文件。"
        ) from None
    return target


def _resolve_readable(root: Path, raw: str) -> tuple[Path, bool]:
    """解析「可读」路径：相对路径=工作区；绝对路径=工作区或允许的 D 盘。

    返回 ``(target, is_absolute)``。相对路径仍走 ``_resolve``，所以 ``..`` / 符号链接
    逃出工作区照旧拒绝；绝对路径先 ``resolve()`` 消掉 ``..``、符号链接和 Windows
    目录联接点，再判断最终落点是「在工作区内」还是「在允许的盘内」—— 只看最终落点，
    防止 D 盘里的联接点悄悄跳到别的盘。write_file 不走这里。
    """
    text = (raw or "").strip()
    if not text:
        raise _PathError('path 不能为空；工作区根目录请写 "."。')
    if "\x00" in text:
        raise _PathError("path 含有非法字符（NUL）。")
    normalized = text.replace("\\", "/")
    candidate = Path(normalized)
    if not (candidate.is_absolute() or candidate.drive or normalized.startswith("/")):
        return _resolve(root, text), False
    if not candidate.is_absolute():
        raise _PathError(
            f"绝对路径必须写完整（如 {_ALLOWED_DRIVE}:/Downloads）：{text!r}。"
        )
    try:
        target = candidate.resolve()
    except OSError as err:
        raise _PathError(f"无法解析路径 {text!r}：{err}") from None

    inside_workspace = False
    try:
        target.relative_to(root.resolve())
        inside_workspace = True
    except ValueError:
        pass
    drive_ok = bool(_ALLOWED_DRIVE) and target.drive.rstrip(":").upper() == _ALLOWED_DRIVE.upper()
    if inside_workspace or drive_ok:
        return target, True
    raise _PathError(
        f"只允许工作区内的路径，或 {_ALLOWED_DRIVE} 盘内的绝对路径（如 {_ALLOWED_DRIVE}:/Downloads）："
        f"已拒绝 {text!r}。"
    )


def _display_path(root: Path, target: Path, *, force_absolute: bool = False) -> str:
    """展示路径：工作区内给相对路径，工作区外（D 盘）给 D:/... 这种绝对路径。"""
    if force_absolute:
        return target.as_posix()
    try:
        rel = target.relative_to(root.resolve()).as_posix()
    except ValueError:
        return target.as_posix()
    return rel if rel and rel != "." else "."


def _is_reparse_dir(entry: os.DirEntry[str]) -> bool:
    """Windows 目录联接点（junction）等 reparse point 不能当普通目录跟进去。

    Python 3.10 里 ``entry.is_dir(follow_symlinks=False)`` 对 junction 仍返回 True，
    ``is_symlink()`` 也返回 False；必须再看文件属性里的 REPARSE_POINT 位，否则
    D 盘里的 junction 可能把搜索带到 C 盘。
    """
    try:
        st = entry.stat(follow_symlinks=False)
    except OSError:
        return True
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return bool(getattr(st, "st_file_attributes", 0) & reparse_flag)


def _label(root: Path, target: Path) -> str:
    """给模型看的相对路径（永远用 / 分隔，与平台无关）。"""
    rel = target.relative_to(root.resolve()).as_posix()
    return rel if rel and rel != "." else "."


def _human_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{int(value)} B" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{size} B"  # 理论到不了这里


def _decode_text(data: bytes) -> str:
    """先按 UTF-8（带 BOM 也行）解，失败再按 GB18030（兼容 GBK）；都不行抛 UnicodeDecodeError。"""
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("gb18030")


def _docx_lines(data: bytes) -> list[str]:
    """把 .docx 的字节解析成「一行 = 一段 / 表格一行」的纯文本，按正文顺序输出。

    为什么不是只看 ``doc.paragraphs``：段落和表格在 OOXML 里是 ``<w:body>`` 下并列的两种子元素，
    分开拿会把表格全甩到文末、丢掉原来的阅读顺序；这里沿 body 的子元素顺序走，
    遇到 ``<w:p>`` 取段落文字、遇到 ``<w:tbl>`` 把每行单元格用 `` | `` 拼成一行。
    标题样式（Heading 1 等）不特殊处理 —— 读出来只要「文字在、顺序对」，样式不影响理解。
    第三方库 python-docx 在函数里惰性导入：没装时抛 ImportError，由 run() 转成可读的 ok=False。
    """
    from docx import Document
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    doc = Document(io.BytesIO(data))
    lines: list[str] = []
    for child in doc.element.body.iterchildren():
        tag = child.tag.rsplit("}", 1)[-1]          # {..}p / {..}tbl / {..}sectPr
        if tag == "p":
            text = Paragraph(child, doc).text.strip()
            if text:
                lines.append(text)
        elif tag == "tbl":
            for row in Table(child, doc).rows:
                cells = [" ".join(cell.text.split()) for cell in row.cells]  # 单元格内换行压成空格
                if any(cells):
                    lines.append(" | ".join(cells))
    return lines


def _xlsx_lines(data: bytes) -> list[str]:
    """把 .xlsx 的字节解析成逐行文本：每个工作表先来一行 ``[Sheet: 名称]``，行内单元格用 `` | `` 拼。

    ``read_only=True``：只读流式打开，大表不整本进内存；``data_only=True``：取公式的缓存结果
    （公式本身对「读内容」没意义）。末尾的空单元格剪掉，整行为空则跳过；``wb.close()`` 放 finally。
    """
    from openpyxl import load_workbook

    wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    lines: list[str] = []
    try:
        for ws in wb.worksheets:
            lines.append(f"[Sheet: {ws.title}]")
            for row in ws.iter_rows(values_only=True):
                cells = ["" if value is None else str(value).strip() for value in row]
                while cells and not cells[-1]:
                    cells.pop()
                if any(cells):
                    lines.append(" | ".join(cells))
    finally:
        wb.close()
    return lines


class _WorkspaceTool(BaseTool):
    """文件工具的公共部分：持有工作区根，默认取 app_config.WORKSPACE_DIR。

    构造时可注入 root（测试用临时目录，不碰真实工作区）—— 依赖注入，不搞全局单例。
    """

    permission: Literal["L1", "L2", "L3"] = "L1"
    timeout = 5.0

    def __init__(self, root: str | Path | None = None) -> None:
        self._root: Path | None = Path(root) if root is not None else None

    @property
    def root(self) -> Path:
        if self._root is None:
            self._root = _default_root()
        self._root.mkdir(parents=True, exist_ok=True)
        return self._root


# ------------------------------------------------------------ list_dir


class ListDirArgs(BaseModel):
    path: str = Field(
        default=".",
        max_length=260,
        description='相对工作区根的目录路径（默认 "."），或 D 盘绝对路径（如 D:/、D:/Downloads）。',
    )


class ListDirTool(_WorkspaceTool):
    name = "list_dir"
    description = (
        "列出工作区或 D 盘某个目录下的子目录和文件（带文件大小）。"
        "当用户问“文件夹里有什么 / 列一下文件 / 有哪些笔记”或不确定文件路径时使用。"
        '限制：默认看工作区，也可传 D 盘绝对路径（如 D:/）；不能访问其他盘；'
        f"一次最多列出 {_ENTRY_LIMIT} 项，超出会提示还有多少项没列出。"
    )
    args_schema = ListDirArgs

    def run(self, path: str = ".") -> ToolResult:
        root = self.root
        try:
            target, absolute_input = _resolve_readable(root, path or ".")
        except _PathError as err:
            return ToolResult(False, error=str(err))
        if not target.exists():
            return ToolResult(
                False,
                error=f'目录不存在：{path!r}。可先用 list_dir 传 path="." 看看工作区根里有什么。',
            )
        if not target.is_dir():
            return ToolResult(
                False, error=f"{path!r} 是文件不是目录；读内容请用 read_file。"
            )
        try:
            children = list(target.iterdir())
        except OSError as err:
            return ToolResult(False, error=f"读取目录 {path!r} 失败：{err}")

        label = _display_path(root, target, force_absolute=absolute_input)
        if not children:
            return ToolResult(True, output=f"目录 {label} 是空的（没有子目录也没有文件）。")

        dirs: list[Path] = []
        files: list[Path] = []
        for item in children:
            try:
                (dirs if item.is_dir() else files).append(item)
            except OSError:  # 坏掉的符号链接等
                files.append(item)
        dirs.sort(key=lambda p: p.name.lower())
        files.sort(key=lambda p: p.name.lower())
        ordered = dirs + files

        lines = [f"目录 {label}（共 {len(dirs)} 个子目录、{len(files)} 个文件）："]
        for item in ordered[:_ENTRY_LIMIT]:
            if item in dirs:
                lines.append(f"[目录] {item.name}/")
                continue
            try:
                size = _human_size(item.stat().st_size)
                lines.append(f"[文件] {item.name}  ({size})")
            except OSError:
                lines.append(f"[文件] {item.name}")
        hidden = len(ordered) - _ENTRY_LIMIT
        if hidden > 0:
            lines.append(f"… 还有 {hidden} 项未列出：可用 search_files 按关键词找，或进入子目录查看。")
        return ToolResult(True, output="\n".join(lines))


# ------------------------------------------------------------ read_file


class ReadFileArgs(BaseModel):
    path: str = Field(
        min_length=1,
        max_length=260,
        description="相对工作区根的文件路径（如 notes/todo.md），或 D 盘绝对路径（如 D:/Downloads/a.txt）。",
    )
    start_line: int = Field(
        default=1,
        ge=1,
        description="从第几行开始读（1 起），默认 1。上次被截断时按提示传 start_line 接着读。",
    )
    max_lines: int = Field(
        default=120,
        ge=1,
        le=500,
        description="最多读多少行，默认 120，上限 500。",
    )


class ReadFileTool(_WorkspaceTool):
    name = "read_file"
    description = (
        "读取一个文件的指定行范围，每行带行号返回（工作区用相对路径，D 盘可用绝对路径）。"
        "支持纯文本（.txt / .md / .py / .json 等，UTF-8 或 GBK）和 Office 文档："
        ".docx 按正文顺序读段落与表格行，.xlsx 按工作表逐行读单元格。"
        "当需要查看某个文件的具体内容（笔记、配置、代码、清单，或用户放进工作区的 Word / Excel 文档）时使用。"
        "限制：相对路径只读工作区；绝对路径只接受工作区或 D 盘内（只读）；文本最大 2 MB，.docx / .xlsx 最大 20 MB；"
        "默认最多返回 120 行，文件更长时会提示用 start_line 接着读；"
        "图片 / PDF / PPT 等暂不支持，可先转成 .docx / .txt。"
    )
    args_schema = ReadFileArgs

    def run(self, path: str, start_line: int = 1, max_lines: int = 120) -> ToolResult:
        root = self.root
        try:
            target, _ = _resolve_readable(root, path)
        except _PathError as err:
            return ToolResult(False, error=str(err))
        if not target.exists():
            return ToolResult(
                False,
                error=f"文件不存在：{path!r}。可先用 list_dir 或 search_files 确认路径。",
            )
        if target.is_dir():
            return ToolResult(
                False, error=f"{path!r} 是目录不是文件；工作区里的目录可用 list_dir 查看。"
            )
        try:
            size = target.stat().st_size
        except OSError as err:
            return ToolResult(False, error=f"访问 {path!r} 失败：{err}")
        suffix = target.suffix.lower()
        size_limit = _MAX_OFFICE_BYTES if suffix in _OFFICE_SUFFIXES else _MAX_READ_BYTES
        if size > size_limit:
            return ToolResult(
                False,
                error=(
                    f"文件过大（{size:,} 字节，上限 {size_limit // 1048576} MB），"
                    "read_file 不读这么大的文件；可先用 search_files 按文件名定位，或换一个更小的文件。"
                ),
            )
        try:
            data = target.read_bytes()
        except OSError as err:
            return ToolResult(False, error=f"读取 {path!r} 失败：{err}")

        if suffix in _OFFICE_SUFFIXES:
            # 按后缀分派到对应的解析函数；解析库惰性导入 —— 没装时给「怎么装」，而不是崩
            lines = None
            try:
                lines = _docx_lines(data) if suffix == ".docx" else _xlsx_lines(data)
            except ImportError as err:
                package = "python-docx" if suffix == ".docx" else "openpyxl"
                return ToolResult(
                    False,
                    error=(
                        f"读取 {suffix} 文件需要第三方库 {package}，当前环境未安装（{err}）。"
                        f"请先安装 {package} 后重试；或把内容另存为 .txt 再读。"
                    ),
                )
            except Exception as err:  # 不是合法 zip / 缺 document.xml / 文件损坏：给可读错误，不让异常炸循环
                return ToolResult(
                    False,
                    error=(
                        f"解析 {path!r} 失败：它可能不是有效的 {suffix} 文件或已损坏"
                        f"（{type(err).__name__}: {err}）。"
                    ),
                )
        else:
            if b"\x00" in data[:_BINARY_SNIFF]:
                hint = _UNSUPPORTED_BINARY_HINT.get(suffix)
                if hint:
                    return ToolResult(
                        False,
                        error=(
                            f"read_file 暂不支持直接读取 {hint}：{path!r}。"
                            "可先把它转成 .docx / .txt，或把要读的文字复制到工作区的文本文件里再读。"
                        ),
                    )
                return ToolResult(
                    False,
                    error=(
                        f"{path!r} 看起来是二进制文件（含 NUL 字节），"
                        "read_file 只能读文本或 .docx / .xlsx。"
                    ),
                )
            try:
                text = _decode_text(data)
            except UnicodeDecodeError:
                return ToolResult(
                    False, error=f"{path!r} 不是 UTF-8 / GBK 文本，无法按文本读取。"
                )
            lines = text.splitlines()
        total = len(lines)
        label = _display_path(root, target)
        if total == 0:
            return ToolResult(True, output=f"{label}（空文件，0 行）。")
        if start_line > total:
            return ToolResult(
                False, error=f"start_line={start_line} 超出范围：{label} 一共只有 {total} 行。"
            )

        end = min(total, start_line + max_lines - 1)
        out: list[str] = []
        used = 0
        last = start_line - 1
        for number in range(start_line, end + 1):
            row = f"{number:>4}| {lines[number - 1]}"
            if out and used + len(row) > _CHAR_BUDGET:  # 至少显示一行，哪怕这行本身超长
                break
            out.append(row)
            used += len(row) + 1
            last = number

        footer = ""
        if last < total:
            footer = f"\n… 已截断，还有 {total - last} 行未显示；接着读请传 start_line={last + 1}。"
        header = f"{label}（共 {total} 行，以下为第 {start_line}-{last} 行）："
        return ToolResult(True, output=header + "\n" + "\n".join(out) + footer)


# ------------------------------------------------------------ write_file


class WriteFileArgs(BaseModel):
    path: str = Field(
        min_length=1,
        max_length=260,
        description="相对工作区根的文件路径，如 notes/todo.md；父目录不存在会自动创建。",
    )
    content: str = Field(description="要写入的完整文本内容（UTF-8）。")
    mode: Literal["create", "append", "overwrite"] = Field(
        default="create",
        description=(
            "create=新建（默认，文件已存在则失败）；append=追加到末尾；"
            "overwrite=清空原内容后重写（危险，会丢原内容）。"
        ),
    )


class WriteFileTool(_WorkspaceTool):
    name = "write_file"
    description = (
        "在工作区内新建、追加或覆盖一个文本文件（UTF-8 编码）。"
        "当用户明确要求“把这段内容保存成文件 / 记到 notes.md / 把结果写到 xxx.txt / 追加到…”时使用。"
        "这是需要用户确认的高风险操作（L3）。"
        "限制：只能写工作区内的相对路径；默认 mode='create'，文件已存在会失败，"
        "追加用 mode='append'，覆盖用 mode='overwrite'；单次最多 10 万字符；"
        "只能写文本，不能写图片 / Word / PDF 等二进制内容。"
    )
    args_schema = WriteFileArgs
    permission = "L3"   # requires_confirmation 自动为 True：写文件不可撤销，必须先经用户确认
    timeout = 10.0

    def run(self, path: str, content: str, mode: str = "create") -> ToolResult:
        root = self.root
        try:
            target = _resolve(root, path)
        except _PathError as err:
            return ToolResult(False, error=str(err))
        if target == root.resolve():
            return ToolResult(False, error="path 指向了工作区根目录本身，请给出文件名（如 notes/todo.md）。")
        if target.is_dir():
            return ToolResult(False, error=f"{path!r} 是一个已存在的目录，不能当文件写；请换一个文件名。")
        if len(content) > _MAX_WRITE_CHARS:
            return ToolResult(
                False,
                error=(
                    f"content 太长（{len(content)} 字符，上限 {_MAX_WRITE_CHARS}）。"
                    "请拆成多个文件，或分多次用 mode='append' 写入。"
                ),
            )
        if mode == "create" and target.exists():
            return ToolResult(
                False,
                error=(
                    f"文件已存在：{path!r}。如需追加请用 mode='append'，"
                    "如需覆盖请用 mode='overwrite'（会清空原内容）。"
                ),
            )

        flag = {"create": "x", "append": "a", "overwrite": "w"}[mode]
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            # newline="\n"：统一成 LF，避免 Windows 下 \r\n 把后续 diff / 行号搞乱
            with open(target, flag, encoding="utf-8", newline="\n") as fh:
                fh.write(content)
            size = target.stat().st_size
        except FileExistsError:  # create 用 "x"：检查和打开之间被别的进程抢先创建了
            return ToolResult(
                False,
                error=(
                    f"文件已存在：{path!r}。追加请用 mode='append'，覆盖请用 mode='overwrite'。"
                ),
            )
        except OSError as err:
            return ToolResult(False, error=f"写入 {path!r} 失败：{err}")

        verb = {"create": "新建", "append": "追加", "overwrite": "覆盖"}[mode]
        return ToolResult(
            True,
            output=f"已{verb} {_label(root, target)}（写入 {len(content)} 字符，文件现有 {size} 字节）。",
            artifacts=[str(target)],  # 产物真实路径：循环层 / trace 以后要记录「动了哪个文件」
        )


# ------------------------------------------------------------ search_files


class SearchFilesArgs(BaseModel):
    keyword: str = Field(
        min_length=1,
        max_length=50,
        description="要匹配的文件名关键词（不区分大小写，只匹配文件名、不搜正文），如 周报、预算。不支持正则。",
    )
    path: str = Field(
        default=".",
        max_length=260,
        description='从哪个目录开始搜：工作区相对路径（默认 "."），或 D 盘绝对路径（如 D:/、D:/Downloads）。',
    )
    max_results: int = Field(
        default=20,
        ge=1,
        le=50,
        description="最多返回多少条命中路径，默认 20，上限 50。",
    )


class SearchFilesTool(_WorkspaceTool):
    name = "search_files"
    description = (
        "按文件名关键词搜索文件（不区分大小写），只匹配文件名、只返回路径，不读取文件内容。"
        "当用户问“哪个文件名里有 xxx / 帮我找名为 xxx 的文件”、或不知道文件放在哪时使用。"
        "限制：默认只搜工作区；也可传 D 盘绝对路径（如 D:/）搜 D 盘；"
        "跳过隐藏项、符号链接与 Windows 目录联接点；"
        f"最多扫描 {_MAX_SCAN_FILES} 个文件、内部时间预算 {_SEARCH_TIME_BUDGET:g} 秒，"
        "默认最多返回 20 条路径；不支持正则表达式。"
    )
    args_schema = SearchFilesArgs
    timeout = 20.0

    def run(self, keyword: str, path: str = ".", max_results: int = 20) -> ToolResult:
        root = self.root
        needle = keyword.strip().lower()
        if not needle:
            return ToolResult(False, error="keyword 不能为空，请给出要搜的关键词。")
        try:
            start, absolute_input = _resolve_readable(root, path or ".")
        except _PathError as err:
            return ToolResult(False, error=str(err))
        if not start.exists():
            return ToolResult(
                False,
                error=f"目录不存在：{path!r}。工作区路径可先用 list_dir 确认。",
            )
        if not start.is_dir():
            return ToolResult(
                False, error=f"{path!r} 是文件不是目录；请传要搜索的目录（默认 \".\"）。"
            )

        hits: list[str] = []
        scanned = 0
        hit_limit = False
        scan_limit = False
        time_limit = False
        deadline = time.monotonic() + _SEARCH_TIME_BUDGET
        queue: deque[Path] = deque([start])  # 广度优先：先扫完浅层目录，避免一头扎进某个大目录

        while queue and not hit_limit and not scan_limit and not time_limit:
            if time.monotonic() >= deadline:
                time_limit = True
                break
            current = queue.popleft()
            try:
                with os.scandir(current) as iterator:
                    entries = sorted(iterator, key=lambda entry: entry.name.lower())
            except OSError:
                continue  # 无权限 / 目录半路消失：跳过，不中断整次搜索

            child_dirs: list[Path] = []
            for entry in entries:
                if time.monotonic() >= deadline:
                    time_limit = True
                    break
                name = entry.name
                if name.startswith(".") or name.lower() in _SKIP_DIR_NAMES:
                    continue
                try:
                    if entry.is_symlink():
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        if not _is_reparse_dir(entry):  # junction 等 reparse point 不跟
                            child_dirs.append(Path(entry.path))
                        continue
                    if not entry.is_file(follow_symlinks=False):
                        continue
                except OSError:
                    continue

                if scanned >= _MAX_SCAN_FILES:
                    scan_limit = True
                    break
                scanned += 1
                if needle in name.lower():
                    file_path = Path(entry.path)
                    hits.append(file_path.as_posix() if absolute_input else _label(root, file_path))
                    if len(hits) >= max_results:
                        hit_limit = True
                        break

            queue.extend(child_dirs)

        where = _display_path(root, start, force_absolute=absolute_input)
        header = (
            f"在 {where} 下按文件名搜索 {keyword.strip()!r}（不区分大小写）："
            f"扫描 {scanned} 个文件，命中 {len(hits)} 个。"
        )
        notices: list[str] = []
        if scan_limit:
            notices.append(
                f"已达到扫描上限 {_MAX_SCAN_FILES} 个文件，后面的没扫到；可用 path 缩小范围。"
            )
        if time_limit:
            notices.append(
                f"已达到时间预算 {_SEARCH_TIME_BUDGET:g} 秒，扫描未完成；请把 path 缩小到具体目录。"
            )
        if not hits:
            note = "".join("\n注意：" + item for item in notices)
            return ToolResult(
                True,
                output=header
                + "\n没有找到匹配的文件名。可换更短的关键词，或缩小/确认搜索目录。"
                + note,
            )
        tail_parts: list[str] = []
        if hit_limit:
            tail_parts.append(
                f"… 已达返回上限 {max_results} 条，可能还有更多命中；可缩小 path 或换更具体的关键词。"
            )
        for item in notices:
            tail_parts.append("… " + item)
        tail = "".join("\n" + item for item in tail_parts)
        return ToolResult(True, output=header + "\n" + "\n".join(hits) + tail)


__all__ = [
    "ListDirArgs",
    "ListDirTool",
    "ReadFileArgs",
    "ReadFileTool",
    "WriteFileArgs",
    "WriteFileTool",
    "SearchFilesArgs",
    "SearchFilesTool",
]
