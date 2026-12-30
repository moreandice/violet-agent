r"""工具层回归测试（离线、可重复）。

覆盖三块：
- tools.base：clip / ToolResult.to_message / safe_run 的校验、异常包装、强制超时；
- tools.registry：注册不变量（fail-fast）与 build_registry 的 12 个内置工具；
- tools.impl：文件沙箱（正常路径 + 边界）与联网工具适配器（用 fake crawler，不联网）。

运行：
    .venv\Scripts\python.exe -m pytest tests/ -q
"""

from __future__ import annotations

import json
import sys
import threading
import time

import pytest
from pydantic import BaseModel

from tools.base import BaseTool, ToolResult, clip
from tools.impl import build_registry
from tools.impl import files, web
from tools.impl.files import ListDirTool, ReadFileTool, SearchFilesTool, WriteFileTool
from tools.impl.web import (
    GetWeatherTool,
    HotNewsTool,
    MarketQuoteTool,
)
from tools.registry import ToolRegistry

# ------------------------------------------------------------ 测试用工具


class EchoArgs(BaseModel):
    text: str


class EchoTool(BaseTool):
    name = "echo"
    description = "测试用回显工具"
    args_schema = EchoArgs
    timeout = 1.0

    def run(self, text: str) -> ToolResult:
        return ToolResult(True, output=text)


class ExplodingTool(EchoTool):
    def run(self, text: str) -> ToolResult:
        raise RuntimeError("boom")


class BadReturnTool(EchoTool):
    def run(self, text: str) -> ToolResult:  # type: ignore[override]
        return "not a ToolResult"  # type: ignore[return-value]


class BlockingTool(EchoTool):
    timeout = 0.05

    def __init__(self) -> None:
        self.gate = threading.Event()

    def run(self, text: str) -> ToolResult:
        self.gate.wait(5.0)  # 正常情况由测试在 finally 里放行，避免测试进程拖尾
        return ToolResult(True, output=text)


def _make_tool(**overrides) -> BaseTool:
    """按需改属性的 EchoTool 实例，用来测 registry 的不变量。"""
    tool = EchoTool()
    for key, value in overrides.items():
        setattr(tool, key, value)
    return tool


# ------------------------------------------------------------ base


def test_clip_keeps_short_text_and_truncates_middle():
    assert clip("hello", limit=10) == "hello"
    assert clip("hello", limit=0) == "hello"

    out = clip("abcdefghij", limit=6)
    assert out == "abc\n...[已截断 4 字]...\nhij"


def test_tool_result_to_message_semantics_and_limit():
    assert ToolResult(True, output="ok").to_message() == "ok"
    assert ToolResult(True, output="   ").to_message() == "(工具执行成功，无文本输出)"
    assert ToolResult(False, error="坏了").to_message() == "[工具执行失败] 坏了"
    assert ToolResult(False).to_message() == "[工具执行失败] 未知错误"

    long_msg = ToolResult(True, output="x" * 100).to_message(limit=20)
    assert "已截断 80 字" in long_msg
    assert len(long_msg) < 100


def test_safe_run_rejects_non_dict_and_validation_errors():
    tool = EchoTool()

    res = tool.safe_run(["not", "a", "dict"])  # type: ignore[arg-type]
    assert not res.ok
    assert "JSON 对象" in res.error
    assert "list" in res.error

    res = tool.safe_run({})
    assert not res.ok
    assert "参数校验失败" in res.error
    assert "text" in res.error

    res = tool.safe_run({"text": 123})
    assert not res.ok
    assert "参数校验失败" in res.error


def test_safe_run_wraps_exceptions_and_bad_return_values():
    res = ExplodingTool().safe_run({"text": "x"})
    assert not res.ok
    assert "工具内部异常" in res.error
    assert "RuntimeError" in res.error
    assert "boom" in res.error

    res = BadReturnTool().safe_run({"text": "x"})
    assert not res.ok
    assert "返回值类型错误" in res.error
    assert "ToolResult" in res.error


def test_safe_run_times_out_without_waiting_for_blocked_thread():
    tool = BlockingTool()
    try:
        started = time.perf_counter()
        res = tool.safe_run({"text": "x"})
        elapsed_wall = time.perf_counter() - started
    finally:
        tool.gate.set()

    assert not res.ok
    assert "超时" in res.error
    assert res.elapsed < 1.0
    assert elapsed_wall < 1.0  # 线程还卡着，但 safe_run 已经返回了


def test_requires_confirmation_is_derived_from_permission():
    assert EchoTool().permission == "L1"
    assert EchoTool().requires_confirmation is False

    tool = _make_tool(permission="L3")
    assert tool.requires_confirmation is True


def test_safe_run_sets_elapsed_and_passes_args():
    res = EchoTool().safe_run({"text": "你好"})
    assert res.ok
    assert res.output == "你好"
    assert res.elapsed >= 0.0
    assert res.artifacts == []


# ------------------------------------------------------------ registry


def test_build_registry_has_twelve_tools_in_stable_order():
    reg = build_registry()
    assert reg.names() == [
        "get_weather",
        "hot_news",
        "market_quote",
        "list_dir",
        "read_file",
        "search_files",
        "write_file",
        "document_writer",
        "clipboard_reader",
        "clipboard_writer",
        "describe_image",
        "ocr_image",
    ]
    assert len(reg) == 12

    for name in reg.names():
        assert name in reg
        assert reg.get(name) is not None
    assert reg.get("不存在的工具") is None

    risky = [t.name for t in reg if t.requires_confirmation]
    assert risky == ["write_file", "document_writer"]  # 只有 L3 需要确认；L2 只告知

    notice_only = [t.name for t in reg if t.permission == "L2"]
    assert notice_only == ["clipboard_writer"]


def test_registry_schemas_are_json_serializable_and_match_names():
    reg = build_registry()
    schemas = reg.schemas()
    assert len(schemas) == 12
    dumped = json.dumps(schemas, ensure_ascii=False)
    assert "get_weather" in dumped

    for tool, schema in zip(reg, schemas):
        assert schema["type"] == "function"
        assert schema["function"]["name"] == tool.name
        assert schema["function"]["description"] == tool.description
        assert "parameters" in schema["function"]


def test_registry_fail_fast_on_duplicate_and_bad_registration():
    reg = ToolRegistry()
    reg.register(EchoTool())

    with pytest.raises(ValueError, match="工具名重复"):
        reg.register(_make_tool(name="echo"))

    with pytest.raises(TypeError, match="实例"):
        reg.register(EchoTool)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("override", "exc", "needle"),
    [
        ({"name": "  "}, ValueError, "name"),
        ({"name": " bad"}, ValueError, "首尾空白"),
        ({"description": ""}, ValueError, "description"),
        ({"permission": "L9"}, ValueError, "permission"),
        ({"timeout": 0}, ValueError, "timeout"),
        ({"timeout": True}, ValueError, "timeout"),
        ({"args_schema": object}, TypeError, "args_schema"),
    ],
)
def test_registry_rejects_invalid_tool_definitions(override, exc, needle):
    reg = ToolRegistry()
    tool = _make_tool(**override)
    with pytest.raises(exc, match=needle):
        reg.register(tool)


def test_registry_clear_and_syntax_sugar():
    reg = build_registry()
    assert len(reg) == 12
    reg.clear()
    assert len(reg) == 0
    assert reg.names() == []
    assert list(reg) == []


# ------------------------------------------------------------ files: list_dir


@pytest.fixture
def root(tmp_path):
    """独立工作区根：注入到文件工具，绝不碰真实 workspace/。"""
    path = tmp_path / "workspace"
    path.mkdir()
    return path


def test_list_dir_empty(root):
    res = ListDirTool(root).safe_run({})
    assert res.ok
    assert "空的" in res.output


def test_list_dir_lists_dirs_first_then_files_sorted(root):
    (root / "a_dir").mkdir()
    (root / "B.txt").write_text("abc", encoding="utf-8")
    (root / "z.txt").write_text("hello", encoding="utf-8")

    res = ListDirTool(root).safe_run({"path": "."})
    assert res.ok
    lines = res.output.splitlines()
    assert lines[0] == "目录 .（共 1 个子目录、2 个文件）："
    assert lines[1] == "[目录] a_dir/"
    assert lines[2] == "[文件] B.txt  (3 B)"
    assert lines[3] == "[文件] z.txt  (5 B)"


def test_list_dir_missing_and_file_path(root):
    (root / "f.txt").write_text("x", encoding="utf-8")

    res = ListDirTool(root).safe_run({"path": "missing"})
    assert not res.ok
    assert "目录不存在" in res.error

    res = ListDirTool(root).safe_run({"path": "f.txt"})
    assert not res.ok
    assert "是文件不是目录" in res.error


def test_list_dir_rejects_traversal(root):
    res = ListDirTool(root).safe_run({"path": "../"})
    assert not res.ok
    assert "越出工作区边界" in res.error


def test_list_dir_can_access_allowed_drive_absolute_path(root, tmp_path, monkeypatch):
    """D 盘绝对路径可以列出目录；相对路径和工作区边界保持原样。"""
    drive = tmp_path.drive.rstrip(":").upper()
    if not drive:
        pytest.skip("盘符规则只在 Windows 上适用")
    monkeypatch.setattr(files, "_ALLOWED_DRIVE", drive)

    external = tmp_path / "outside_workspace"
    external.mkdir()
    (external / "sub").mkdir()
    (external / "a.txt").write_text("x", encoding="utf-8")
    expected = external.resolve().as_posix()

    res = ListDirTool(root).safe_run({"path": expected})
    assert res.ok, res.error
    assert f"目录 {expected}" in res.output
    assert "[目录] sub/" in res.output
    assert "[文件] a.txt  (1 B)" in res.output


# ------------------------------------------------------------ files: read_file


def test_read_file_returns_numbered_lines_and_continuation_hint(root):
    (root / "notes.txt").write_text("alpha\nbeta\ngamma\n", encoding="utf-8")

    res = ReadFileTool(root).safe_run(
        {"path": "notes.txt", "start_line": 2, "max_lines": 1}
    )
    assert res.ok
    assert "共 3 行" in res.output
    assert "第 2-2 行" in res.output
    assert "   2| beta" in res.output
    assert "alpha" not in res.output
    assert "start_line=3" in res.output


def test_read_file_empty_file_is_success(root):
    (root / "empty.txt").write_text("", encoding="utf-8")
    res = ReadFileTool(root).safe_run({"path": "empty.txt"})
    assert res.ok
    assert "空文件，0 行" in res.output


def test_read_file_out_of_range_and_missing_and_directory(root):
    (root / "notes.txt").write_text("a\nb\n", encoding="utf-8")
    (root / "sub").mkdir()

    res = ReadFileTool(root).safe_run({"path": "notes.txt", "start_line": 3})
    assert not res.ok
    assert "超出范围" in res.error

    res = ReadFileTool(root).safe_run({"path": "missing.txt"})
    assert not res.ok
    assert "文件不存在" in res.error

    res = ReadFileTool(root).safe_run({"path": "sub"})
    assert not res.ok
    assert "是目录不是文件" in res.error


def test_read_file_supports_utf8_bom_and_gbk(root):
    (root / "bom.txt").write_bytes(b"\xef\xbb\xbfhello\n")
    (root / "gbk.txt").write_bytes("中文标题\n第二行\n".encode("gb18030"))

    res = ReadFileTool(root).safe_run({"path": "bom.txt"})
    assert res.ok
    assert "hello" in res.output
    assert "\ufeff" not in res.output

    res = ReadFileTool(root).safe_run({"path": "gbk.txt"})
    assert res.ok
    assert "中文标题" in res.output


def test_read_file_rejects_binary_and_validates_args(root):
    (root / "bin.dat").write_bytes(b"abc\x00def")
    (root / "notes.txt").write_text("a\n", encoding="utf-8")
    tool = ReadFileTool(root)

    res = tool.safe_run({"path": "bin.dat"})
    assert not res.ok
    assert "二进制" in res.error

    res = tool.safe_run({})
    assert not res.ok
    assert "参数校验失败" in res.error

    res = tool.safe_run({"path": "notes.txt", "max_lines": 501})
    assert not res.ok
    assert "参数校验失败" in res.error

    res = tool.safe_run({"path": "notes.txt", "start_line": 0})
    assert not res.ok
    assert "参数校验失败" in res.error


def test_read_file_rejects_symlink_escape_when_supported(root, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("top secret", encoding="utf-8")

    link = root / "link"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError as err:  # Windows 未开开发者模式时普通用户建不了符号链接
        pytest.skip(f"当前环境不允许创建符号链接：{err}")

    res = ReadFileTool(root).safe_run({"path": "link/secret.txt"})
    assert not res.ok
    assert "越出工作区边界" in res.error
    assert "top secret" not in res.output


# ------------------------------------------------- 10.15：read_file 读 .docx / .xlsx


def _make_docx(path):
    """造一份「标题 + 段落 + 表格（夹在两段之间）+ 段落」的 docx。"""
    docx = pytest.importorskip("docx")
    doc = docx.Document()
    doc.add_heading("项目周报", level=1)
    doc.add_paragraph("本周完成了三件事。")
    table = doc.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "任务"
    table.cell(0, 1).text = "状态"
    table.cell(1, 0).text = "写周报"
    table.cell(1, 1).text = "完成"
    doc.add_paragraph("下周继续推进。")
    doc.save(path)


def test_read_file_reads_docx_paragraphs_and_tables_in_order(root):
    pytest.importorskip("docx")
    _make_docx(root / "report.docx")

    res = ReadFileTool(root).safe_run({"path": "report.docx"})
    assert res.ok, res.error
    assert "共 5 行" in res.output
    assert "   1| 项目周报" in res.output
    assert "   3| 任务 | 状态" in res.output          # 表格行：单元格用 " | " 拼
    # 段落与表格按正文顺序出现：表格夹在第 2 段与第 3 段之间，不是被甩到文末
    out = res.output
    assert (
        out.index("项目周报")
        < out.index("本周完成了三件事。")
        < out.index("任务 | 状态")
        < out.index("写周报 | 完成")
        < out.index("下周继续推进。")
    )


def test_read_file_docx_supports_start_line_paging(root):
    pytest.importorskip("docx")
    _make_docx(root / "report.docx")

    res = ReadFileTool(root).safe_run({"path": "report.docx", "start_line": 2, "max_lines": 2})
    assert res.ok, res.error
    assert "共 5 行" in res.output and "第 2-3 行" in res.output
    assert "   2| 本周完成了三件事。" in res.output
    assert "项目周报" not in res.output
    assert "start_line=4" in res.output


def test_read_file_reads_xlsx_sheets_row_by_row(root):
    openpyxl = pytest.importorskip("openpyxl")
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "待办"
    ws.append(["序号", "事项", "负责人"])
    ws.append([1, "写周报", "张三"])
    other = wb.create_sheet("备注")
    other.append(["注意", None, "月底前完成"])
    wb.save(root / "todo.xlsx")

    res = ReadFileTool(root).safe_run({"path": "todo.xlsx"})
    assert res.ok, res.error
    assert "共 5 行" in res.output
    assert "   2| 序号 | 事项 | 负责人" in res.output
    out = res.output
    assert (
        out.index("[Sheet: 待办]")
        < out.index("序号 | 事项 | 负责人")
        < out.index("1 | 写周报 | 张三")
        < out.index("[Sheet: 备注]")
        < out.index("注意 |  | 月底前完成")
    )


def test_read_file_office_missing_library_is_actionable(root, monkeypatch):
    pytest.importorskip("docx")
    _make_docx(root / "report.docx")
    monkeypatch.setitem(sys.modules, "docx", None)   # 模拟没装 python-docx
    res = ReadFileTool(root).safe_run({"path": "report.docx"})
    assert not res.ok
    assert "python-docx" in res.error and ".docx" in res.error

    openpyxl = pytest.importorskip("openpyxl")
    wb = openpyxl.Workbook()
    wb.active.append(["a"])
    wb.save(root / "t.xlsx")
    monkeypatch.setitem(sys.modules, "openpyxl", None)
    res = ReadFileTool(root).safe_run({"path": "t.xlsx"})
    assert not res.ok
    assert "openpyxl" in res.error


def test_read_file_corrupt_office_file_gives_readable_error(root):
    (root / "fake.docx").write_bytes(b"this is not a zip")
    (root / "fake.xlsx").write_bytes(b"this is not a zip either")
    tool = ReadFileTool(root)

    res = tool.safe_run({"path": "fake.docx"})
    assert not res.ok
    assert "解析" in res.error and ".docx" in res.error

    res = tool.safe_run({"path": "fake.xlsx"})
    assert not res.ok
    assert "解析" in res.error and ".xlsx" in res.error


def test_read_file_binary_unsupported_formats_give_conversion_hint(root):
    (root / "a.pdf").write_bytes(b"%PDF-1.4\x00\x01binary")
    (root / "b.pptx").write_bytes(b"PK\x03\x04\x00\x00binary")
    (root / "bin.dat").write_bytes(b"abc\x00def")
    tool = ReadFileTool(root)

    res = tool.safe_run({"path": "a.pdf"})
    assert not res.ok
    assert "暂不支持" in res.error and "PDF" in res.error and ".docx" in res.error

    res = tool.safe_run({"path": "b.pptx"})
    assert not res.ok and "PowerPoint" in res.error

    # 不认识的二进制扩展名仍是「二进制文件」那条老提示
    res = tool.safe_run({"path": "bin.dat"})
    assert not res.ok and "二进制" in res.error


# ------------------------------------------------------------ files: search_files


def test_search_files_matches_filename_only_and_returns_paths(root):
    (root / "notes").mkdir()
    (root / "notes" / "Alpha_Report.md").write_text("beta\n", encoding="utf-8")
    (root / "other.txt").write_text("nothing ALPHA here\n", encoding="utf-8")
    (root / "Meeting_Plan.md").write_text("no body match", encoding="utf-8")
    (root / ".alpha_hidden.txt").write_text("hidden", encoding="utf-8")

    res = SearchFilesTool(root).safe_run({"keyword": "ALPHA"})
    assert res.ok
    assert "notes/Alpha_Report.md" in res.output
    assert "other.txt" not in res.output          # 只匹配文件名，不再搜正文
    assert "Alpha_Report.md:1" not in res.output  # 不返回行号
    assert "[内容]" not in res.output             # 不返回正文片段
    assert "[文件名]" not in res.output           # 命中列表每行只有路径
    assert ".alpha_hidden.txt" not in res.output  # 隐藏项不扫

    res = SearchFilesTool(root).safe_run({"keyword": "meeting"})
    assert res.ok
    assert "Meeting_Plan.md" in res.output


def test_search_files_no_hit_is_success_not_failure(root):
    (root / "a.txt").write_text("hello", encoding="utf-8")
    res = SearchFilesTool(root).safe_run({"keyword": "找不到的词"})
    assert res.ok
    assert "没有找到" in res.output


def test_search_files_respects_max_results_and_rejects_bad_path(root):
    (root / "a_needle.txt").write_text("x", encoding="utf-8")
    (root / "b_needle.txt").write_text("y", encoding="utf-8")

    res = SearchFilesTool(root).safe_run({"keyword": "needle", "max_results": 1})
    assert res.ok
    assert "a_needle.txt" in res.output
    assert "b_needle.txt" not in res.output
    assert "已达返回上限 1 条" in res.output

    res = SearchFilesTool(root).safe_run({"keyword": "needle", "path": "a_needle.txt"})
    assert not res.ok
    assert "是文件不是目录" in res.error

    res = SearchFilesTool(root).safe_run({"keyword": "   "})
    assert not res.ok
    assert "keyword 不能为空" in res.error

    res = SearchFilesTool(root).safe_run({})
    assert not res.ok
    assert "参数校验失败" in res.error


def test_search_and_read_file_can_access_allowed_drive_absolute_path(root, tmp_path, monkeypatch):
    """工作区之外只开放配置的盘（默认 D）；绝对路径必须完整，命中只回路径，read_file 能接着读。"""
    drive = tmp_path.drive.rstrip(":").upper()
    if not drive:
        pytest.skip("盘符规则只在 Windows 上适用")
    monkeypatch.setattr(files, "_ALLOWED_DRIVE", drive)

    external = tmp_path / "outside_workspace"
    external.mkdir()
    target = external / "Needle_Doc.txt"
    target.write_text("secret body line\n", encoding="utf-8")
    expected = target.resolve().as_posix()

    res = SearchFilesTool(root).safe_run({"keyword": "needle", "path": str(external)})
    assert res.ok, res.error
    assert expected in res.output
    assert "secret body" not in res.output

    read = ReadFileTool(root).safe_run({"path": expected})
    assert read.ok, read.error
    assert "secret body line" in read.output
    assert expected in read.output


def test_list_read_and_search_reject_other_drive_absolute_path(root, tmp_path, monkeypatch):
    current = tmp_path.drive.rstrip(":").upper()
    denied = "Q" if current != "Q" else "Z"
    monkeypatch.setattr(files, "_ALLOWED_DRIVE", denied)

    external = tmp_path / "outside_workspace"
    external.mkdir()
    target = external / "x.txt"
    target.write_text("nope", encoding="utf-8")

    listed = ListDirTool(root).safe_run({"path": str(external)})
    assert not listed.ok
    assert f"{denied} 盘" in listed.error

    read = ReadFileTool(root).safe_run({"path": str(target)})
    assert not read.ok
    assert f"{denied} 盘" in read.error

    searched = SearchFilesTool(root).safe_run({"keyword": "x", "path": str(external)})
    assert not searched.ok
    assert f"{denied} 盘" in searched.error


def test_absolute_path_inside_workspace_is_always_readable(root, tmp_path, monkeypatch):
    current = tmp_path.drive.rstrip(":").upper()
    monkeypatch.setattr(files, "_ALLOWED_DRIVE", "Q" if current != "Q" else "Z")
    target = root / "notes.txt"
    target.write_text("inside workspace\n", encoding="utf-8")

    res = ReadFileTool(root).safe_run({"path": str(target)})
    assert res.ok, res.error
    assert "inside workspace" in res.output


def test_search_files_does_not_follow_windows_junction(root, tmp_path, monkeypatch):
    """Windows 的 junction 在 Python 3.10 里 is_symlink() 为 False：搜索不能跟进去。"""
    import os
    import subprocess

    if os.name != "nt":
        pytest.skip("仅 Windows 有目录联接点")
    drive = tmp_path.drive.rstrip(":").upper()
    monkeypatch.setattr(files, "_ALLOWED_DRIVE", drive)

    external = tmp_path / "junction_case"
    real_dir = external / "real"
    real_dir.mkdir(parents=True)
    (real_dir / "needle.txt").write_text("x", encoding="utf-8")
    link = external / "link"
    created = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(real_dir)],
        capture_output=True,
        text=True,
        check=False,
    )
    if created.returncode != 0:
        pytest.skip(f"当前环境不能创建目录联接点：{created.stderr.strip()}")

    res = SearchFilesTool(root).safe_run({"keyword": "needle", "path": str(external)})
    assert res.ok, res.error
    assert res.output.count("needle.txt") == 1  # 只命中 real 下的真文件，没有跟 link 重复


# ------------------------------------------------------------ files: write_file


def test_write_file_create_makes_parents_and_records_artifact(root):
    res = WriteFileTool(root).safe_run(
        {"path": "notes/todo.md", "content": "第一行\n第二行"}
    )
    assert res.ok
    assert "已新建" in res.output
    target = (root / "notes" / "todo.md").resolve()
    assert target.read_text(encoding="utf-8") == "第一行\n第二行"
    assert target.read_bytes() == "第一行\n第二行".encode("utf-8")  # LF，不变成 CRLF
    assert res.artifacts == [str(target)]


def test_write_file_create_refuses_existing_file(root):
    (root / "a.txt").write_text("old", encoding="utf-8")
    res = WriteFileTool(root).safe_run({"path": "a.txt", "content": "new"})
    assert not res.ok
    assert "文件已存在" in res.error
    assert (root / "a.txt").read_text(encoding="utf-8") == "old"


def test_write_file_append_and_overwrite(root):
    tool = WriteFileTool(root)
    assert tool.safe_run({"path": "a.txt", "content": "old"}).ok

    res = tool.safe_run({"path": "a.txt", "content": "\nnew", "mode": "append"})
    assert res.ok
    assert "已追加" in res.output
    assert (root / "a.txt").read_text(encoding="utf-8") == "old\nnew"

    res = tool.safe_run({"path": "a.txt", "content": "fresh", "mode": "overwrite"})
    assert res.ok
    assert "已覆盖" in res.output
    assert (root / "a.txt").read_text(encoding="utf-8") == "fresh"


@pytest.mark.parametrize(
    "bad_path",
    ["../escape.txt", "sub/../../escape.txt", "..\\escape.txt"],
)
def test_write_file_rejects_traversal_and_does_not_write_outside(root, tmp_path, bad_path):
    res = WriteFileTool(root).safe_run({"path": bad_path, "content": "pwned"})
    assert not res.ok
    assert "越出工作区边界" in res.error
    assert not (tmp_path / "escape.txt").exists()


def test_write_file_rejects_absolute_paths_and_nul(root, tmp_path):
    outside = tmp_path / "abs.txt"
    res = WriteFileTool(root).safe_run({"path": str(outside), "content": "x"})
    assert not res.ok
    assert "只接受相对工作区根" in res.error
    assert not outside.exists()

    res = WriteFileTool(root).safe_run({"path": "a\x00b.txt", "content": "x"})
    assert not res.ok
    assert "NUL" in res.error


def test_write_file_rejects_root_dir_existing_dir_and_too_long_content(root):
    (root / "sub").mkdir()
    tool = WriteFileTool(root)

    res = tool.safe_run({"path": ".", "content": "x"})
    assert not res.ok
    assert "工作区根目录" in res.error

    res = tool.safe_run({"path": "sub", "content": "x"})
    assert not res.ok
    assert "已存在的目录" in res.error

    res = tool.safe_run({"path": "big.txt", "content": "x" * 100_001})
    assert not res.ok
    assert "太长" in res.error
    assert not (root / "big.txt").exists()


def test_write_file_validation_errors(root):
    tool = WriteFileTool(root)

    res = tool.safe_run({"path": "a.txt"})
    assert not res.ok
    assert "参数校验失败" in res.error

    res = tool.safe_run({"path": "a.txt", "content": "x", "mode": "delete"})
    assert not res.ok
    assert "参数校验失败" in res.error

    res = tool.safe_run({"path": "a.txt", "content": 123})
    assert not res.ok
    assert "参数校验失败" in res.error


# ------------------------------------------------------------ web adapters（fake crawler，不联网）


class FakeCrawler:
    def __init__(self) -> None:
        self.weather_text = "晴 22°C，微风"
        self.hot_text = "1. 热门视频"
        self.money_text = "美元兑人民币：7.10\n日元兑人民币：0.048\nAu99.99：780.00"
        self.gold_text = "上海Au99.99金价：780.00  日期:2026-12-23"
        self.raise_on: str | None = None
        self.calls: list[tuple[str, ...]] = []

    def weather(self, city: str) -> str:
        self.calls.append(("weather", city))
        if self.raise_on == "weather":
            raise RuntimeError("net down")
        return self.weather_text

    def hot_news(self) -> str:
        self.calls.append(("hot_news",))
        if self.raise_on == "hot_news":
            raise RuntimeError("net down")
        return self.hot_text

    def money(self) -> str:
        self.calls.append(("money",))
        if self.raise_on == "money":
            raise RuntimeError("net down")
        return self.money_text

    def gold(self) -> str:
        self.calls.append(("gold",))
        if self.raise_on == "gold":
            raise RuntimeError("net down")
        return self.gold_text


@pytest.fixture
def fake_crawler(monkeypatch):
    fake = FakeCrawler()
    monkeypatch.setattr(web, "_crawler", lambda: fake)

    def _primary_source_down(*args, **kwargs):
        raise RuntimeError("primary source down")

    # 默认让首选源（Open-Meteo / Frankfurter）歇菜：这样原有用例测的都是「兜底走 crawler」的路径；
    # 要看「首选源成功」的用例在自己函数里再把 fetch_* 改回正常返回即可。
    monkeypatch.setattr(web, "fetch_weather", _primary_source_down)
    monkeypatch.setattr(web, "fetch_fx", _primary_source_down)
    return fake


def test_get_weather_success_strips_city_and_uses_fake(fake_crawler):
    res = GetWeatherTool().safe_run({"city": " 襄阳 "})
    assert res.ok
    assert "晴 22°C" in res.output
    assert fake_crawler.calls == [("weather", "襄阳")]


@pytest.mark.parametrize(
    "text",
    [
        "   ",
        None,
        "客人，很抱歉，暂时无法获取该城市天气。",
        "wttr.in 获取失败",
        "服务出现故障",
        "<!DOCTYPE html><html><body>502 Bad Gateway</body></html>",
    ],
)
def test_get_weather_converts_empty_failure_markers_and_html_to_error(
    fake_crawler, text
):
    fake_crawler.weather_text = text
    res = GetWeatherTool().safe_run({"city": "襄阳"})
    assert not res.ok
    assert res.error


def test_get_weather_wraps_crawler_exception(fake_crawler):
    fake_crawler.raise_on = "weather"
    res = GetWeatherTool().safe_run({"city": "襄阳"})
    assert not res.ok
    assert "工具内部异常" in res.error
    assert "net down" in res.error


def test_get_weather_validation_errors_do_not_call_crawler(fake_crawler):
    tool = GetWeatherTool()
    for args in ({}, {"city": ""}, {"city": "x" * 31}, {"city": 123}):
        res = tool.safe_run(args)
        assert not res.ok
        assert "参数校验失败" in res.error
    assert fake_crawler.calls == []  # 校验没过就不该触发网络


def test_hot_news_success_and_failure(fake_crawler):
    res = HotNewsTool().safe_run({})
    assert res.ok
    assert "热门视频" in res.output

    fake_crawler.hot_text = ""
    res = HotNewsTool().safe_run({})
    assert not res.ok
    assert "空内容" in res.error

    fake_crawler.hot_text = "暂时无法获取热榜"
    res = HotNewsTool().safe_run({})
    assert not res.ok
    assert "暂时不可用" in res.error


def test_market_quote_all_success_partial_and_all_failed(fake_crawler):
    res = MarketQuoteTool().safe_run({})
    assert res.ok
    assert "Au99.99" in res.output

    fake_crawler.money_text = (
        "美元兑人民币：7.10\n日元兑人民币：获取失败\nAu99.99：780.00"
    )
    res = MarketQuoteTool().safe_run({})
    assert res.ok  # 部分成功仍是成功，失败项留在原文里给模型看
    assert "日元兑人民币：获取失败" in res.output

    fake_crawler.money_text = (
        "美元兑人民币：获取失败\n日元兑人民币：获取失败\nAu99.99：获取失败"
    )
    res = MarketQuoteTool().safe_run({})
    assert not res.ok
    assert "全部获取失败" in res.error

    fake_crawler.money_text = "  "
    res = MarketQuoteTool().safe_run({})
    assert not res.ok
    assert "空内容" in res.error


def test_get_weather_prefers_open_meteo_and_skips_crawler(fake_crawler, monkeypatch):
    monkeypatch.setattr(web, "fetch_weather", lambda city: f"{city}：晴，气温 21.0℃（体感 20.0℃）。")
    res = GetWeatherTool().safe_run({"city": " 襄阳 "})
    assert res.ok
    assert "Open-Meteo" not in res.output  # 工具只吐数据文本，不夹带数据源品牌
    assert "气温 21.0℃" in res.output
    assert fake_crawler.calls == []  # 首选源成功就不该碰 crawler


def test_get_weather_falls_back_to_crawler_when_open_meteo_fails(fake_crawler):
    # fake_crawler fixture 已把 fetch_weather 设成抛异常：这里验证「新源挂了走旧源」
    res = GetWeatherTool().safe_run({"city": "襄阳"})
    assert res.ok
    assert "晴 22°C" in res.output
    assert fake_crawler.calls == [("weather", "襄阳")]


def test_market_quote_prefers_frankfurter_and_merges_gold_from_crawler(fake_crawler, monkeypatch):
    monkeypatch.setattr(
        web,
        "fetch_fx",
        lambda: ["美元兑人民币：7.1234（2026-12-23）", "日元兑人民币：0.0491（2026-12-23）"],
    )
    res = MarketQuoteTool().safe_run({})
    assert res.ok
    assert "美元兑人民币：7.1234（2026-12-23）" in res.output
    assert "日元兑人民币：0.0491（2026-12-23）" in res.output
    assert "上海Au99.99金价：780.00" in res.output  # 金价仍走 crawler，但只查这一项
    assert fake_crawler.calls == [("gold",)]  # 不再调三合一的 money()


def test_market_quote_marks_gold_failed_when_gold_line_is_missing_or_failed(fake_crawler, monkeypatch):
    monkeypatch.setattr(web, "fetch_fx", lambda: ["美元兑人民币：7.10", "日元兑人民币：0.049"])
    for gold_text in ("", "   ", "上海金价获取失败", "客人，很抱歉，暂时无法获取金价"):
        fake_crawler.gold_text = gold_text
        res = MarketQuoteTool().safe_run({})
        assert res.ok  # 汇率拿到了就是成功，金价标注失败留给模型看
        assert "美元兑人民币：7.10" in res.output
        assert res.output.endswith("上海金价获取失败")


def test_market_quote_marks_gold_failed_when_crawler_raises(fake_crawler, monkeypatch):
    monkeypatch.setattr(web, "fetch_fx", lambda: ["美元兑人民币：7.10", "日元兑人民币：0.049"])
    fake_crawler.raise_on = "gold"
    res = MarketQuoteTool().safe_run({})
    assert res.ok
    assert "美元兑人民币：7.10" in res.output
    assert "上海金价获取失败" in res.output


def test_market_quote_falls_back_to_crawler_when_frankfurter_fails(fake_crawler):
    # fake_crawler fixture 已把 fetch_fx 设成抛异常：这里验证「新源挂了整体回退旧源」
    res = MarketQuoteTool().safe_run({})
    assert res.ok
    assert "美元兑人民币：7.10" in res.output
    assert "Au99.99：780.00" in res.output
    assert fake_crawler.calls == [("money",)]


def test_web_tools_are_read_only_and_never_need_confirmation():
    for tool in (GetWeatherTool(), HotNewsTool(), MarketQuoteTool()):
        assert tool.permission == "L1"
        assert tool.requires_confirmation is False
        assert tool.timeout > 0
