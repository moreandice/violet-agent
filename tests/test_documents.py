r"""document_writer 的回归测试（离线、可重复）。

覆盖：
- 注册表里是第 8 个内置工具，权限 L3 → requires_confirmation 自动为 True；
- 两个模板的真实产物：docx 打开后逐段查标题/小节/要点/样式，xlsx 打开后逐格查表头/数据/冻结/筛选；
- 模板校验（缺 sections / 缺 items / 空白 heading / 非法优先级）在 pydantic 阶段就被拦下；
- 后缀不匹配、create 不覆盖已有文件、overwrite 才覆盖、路径沙箱越界；
- python-docx 未安装时是 ok=False 的可读提示（不是 import 期崩溃）。

docx 相关用例在没装 python-docx 时自动 skip —— 装好后重跑即可。

运行：
    .venv\Scripts\python.exe -m pytest tests/test_documents.py -q
"""

from __future__ import annotations

import sys
import zipfile

import pytest

from tools.impl import build_registry
from tools.impl.documents import DocumentWriterTool


@pytest.fixture
def root(tmp_path):
    """独立工作区根：注入到 document_writer，绝不碰真实 workspace/。"""
    path = tmp_path / "workspace"
    path.mkdir()
    return path


def _weekly(**overrides):
    data = {
        "template": "weekly_report",
        "path": "reports/周报-2026-12-24.docx",
        "title": "第 52 周工作周报",
        "subtitle": "2026-12-14 ~ 2026-12-20 · 张三",
        "sections": [
            {"heading": "本周完成", "bullets": ["完成 Agent 循环联调", "补齐 45 条评测集"]},
            {"heading": "风险与求助", "bullets": []},
        ],
    }
    data.update(overrides)
    return data


def _todo(**overrides):
    data = {
        "template": "todo_list",
        "path": "lists/待办清单-2026-12-24.xlsx",
        "title": "第 52 周待办清单",
        "subtitle": "2026-12-21 ~ 2026-12-27",
        "items": [
            {"task": "写实习简历", "owner": "我", "due": "周五", "priority": "高"},
            {"task": "整理评测报告", "owner": "我", "due": "周日", "priority": "中", "done": True},
            {"task": "看论文", "priority": "低"},
        ],
    }
    data.update(overrides)
    return data


# ------------------------------------------------------------ 注册表 / 权限


def test_document_writer_is_registered_as_l3():
    reg = build_registry()
    tool = reg.get("document_writer")
    assert tool is not None
    assert isinstance(tool, DocumentWriterTool)
    assert tool.permission == "L3"
    assert tool.requires_confirmation is True   # 由 permission == "L3" 自动推导
    assert "document_writer" in reg.names()


# ------------------------------------------------------------ docx 周报


def test_weekly_report_docx_content(root):
    docx = pytest.importorskip("docx")

    res = DocumentWriterTool(root).safe_run(_weekly())
    assert res.ok, res.error

    target = root / "reports" / "周报-2026-12-24.docx"
    assert target.exists()
    assert res.artifacts == [str(target)]      # 产物路径交给侧栏卡片 / trace
    assert zipfile.is_zipfile(target)           # 是真 zip（OOXML），不是改了后缀的文本
    assert "Word 周报" in res.output and "2 个小节" in res.output and "2 条要点" in res.output

    doc = docx.Document(str(target))
    texts = [p.text for p in doc.paragraphs]
    assert texts[0] == "第 52 周工作周报"
    assert doc.paragraphs[0].style.name == "Title"
    assert "2026-12-14 ~ 2026-12-20 · 张三" in texts
    assert texts.index("本周完成") < texts.index("完成 Agent 循环联调") < texts.index("风险与求助")
    assert "补齐 45 条评测集" in texts
    assert "（暂无）" in texts                   # 空小节不消失，写占位

    styles = {p.text: p.style.name for p in doc.paragraphs}
    assert styles["本周完成"] == "Heading 1"
    assert styles["完成 Agent 循环联调"] == "List Bullet"
    assert doc.core_properties.title == "第 52 周工作周报"


def test_weekly_report_title_falls_back_to_default(root):
    pytest.importorskip("docx")
    res = DocumentWriterTool(root).safe_run(_weekly(title="", subtitle=""))
    assert res.ok, res.error
    import docx

    texts = [p.text for p in docx.Document(str(root / "reports" / "周报-2026-12-24.docx")).paragraphs]
    assert texts[0] == "工作周报"


# ------------------------------------------------------------ xlsx 待办清单


def test_todo_list_xlsx_content(root):
    openpyxl = pytest.importorskip("openpyxl")

    res = DocumentWriterTool(root).safe_run(_todo())
    assert res.ok, res.error

    target = root / "lists" / "待办清单-2026-12-24.xlsx"
    assert target.exists()
    assert res.artifacts == [str(target)]
    assert "Excel 待办清单" in res.output and "3 条待办" in res.output and "已完成 1 条" in res.output

    ws = openpyxl.load_workbook(target).active
    assert ws.title == "待办清单"
    assert ws["A1"].value == "第 52 周待办清单"
    assert "2026-12-21 ~ 2026-12-27" in ws["A2"].value
    assert [ws.cell(row=3, column=c).value for c in range(1, 7)] == [
        "序号", "待办事项", "负责人", "截止时间", "优先级", "状态",
    ]
    assert [ws.cell(row=4, column=c).value for c in range(1, 7)] == [
        1, "写实习简历", "我", "周五", "高", "未完成",
    ]
    assert [ws.cell(row=5, column=c).value for c in range(1, 7)] == [
        2, "整理评测报告", "我", "周日", "中", "已完成",
    ]
    assert [ws.cell(row=6, column=c).value for c in range(1, 7)] == [3, "看论文", None, None, "低", "未完成"]
    # 版式：冻结表头、自动筛选、优先级配色
    assert ws.freeze_panes == "A4"
    assert ws.auto_filter.ref == "A3:F6"
    assert ws.cell(row=4, column=5).fill.fgColor.rgb.endswith("FFC7CE")
    assert ws.cell(row=6, column=5).fill.fgColor.rgb.endswith("C6EFCE")


def test_todo_list_title_falls_back_to_default(root):
    openpyxl = pytest.importorskip("openpyxl")
    res = DocumentWriterTool(root).safe_run(_todo(title=""))
    assert res.ok, res.error
    ws = openpyxl.load_workbook(root / "lists" / "待办清单-2026-12-24.xlsx").active
    assert ws["A1"].value == "待办清单"


# ------------------------------------------------------------ 参数校验（pydantic 阶段）


def test_weekly_report_requires_sections(root):
    res = DocumentWriterTool(root).safe_run(_weekly(sections=[]))
    assert not res.ok
    assert "参数校验失败" in res.error and "section" in res.error
    assert not (root / "reports").exists()        # 没通过校验就绝不落盘


def test_todo_list_requires_items(root):
    res = DocumentWriterTool(root).safe_run(_todo(items=[]))
    assert not res.ok
    assert "参数校验失败" in res.error and "item" in res.error


def test_blank_heading_and_bad_priority_are_rejected(root):
    res = DocumentWriterTool(root).safe_run(_weekly(sections=[{"heading": "   "}]))
    assert not res.ok and "heading" in res.error

    res = DocumentWriterTool(root).safe_run(
        _todo(items=[{"task": "写周报", "priority": "紧急"}])
    )
    assert not res.ok and "priority" in res.error


# ------------------------------------------------------------ 路径 / 覆盖语义


def test_suffix_must_match_template(root):
    res = DocumentWriterTool(root).safe_run(_weekly(path="reports/周报.xlsx"))
    assert not res.ok
    assert ".docx" in res.error and ".xlsx" in res.error
    assert not (root / "reports").exists()

    res = DocumentWriterTool(root).safe_run(_todo(path="lists/待办.docx"))
    assert not res.ok and ".xlsx" in res.error


def test_sandbox_blocks_escape_and_absolute_paths(root):
    tool = DocumentWriterTool(root)
    res = tool.safe_run(_weekly(path="../evil.docx"))
    assert not res.ok and "边界" in res.error
    assert not (root.parent / "evil.docx").exists()

    res = tool.safe_run(_weekly(path="D:/evil.docx"))
    assert not res.ok and "绝对路径" in res.error


def test_create_refuses_existing_file_and_overwrite_replaces_it(root):
    openpyxl = pytest.importorskip("openpyxl")
    tool = DocumentWriterTool(root)

    first = tool.safe_run(_todo())
    assert first.ok, first.error

    again = tool.safe_run(_todo())
    assert not again.ok and "已存在" in again.error and "overwrite" in again.error

    replaced = tool.safe_run(
        _todo(mode="overwrite", items=[{"task": "只剩这一条"}])
    )
    assert replaced.ok, replaced.error
    ws = openpyxl.load_workbook(root / "lists" / "待办清单-2026-12-24.xlsx").active
    assert ws.max_row == 4                       # 标题 2 行 + 表头 1 行 + 1 条数据
    assert ws.cell(row=4, column=2).value == "只剩这一条"


# ------------------------------------------------------------ 依赖缺失


def test_missing_python_docx_gives_actionable_error(root, monkeypatch):
    monkeypatch.setitem(sys.modules, "docx", None)   # 模拟没装 python-docx
    res = DocumentWriterTool(root).safe_run(_weekly())
    assert not res.ok
    assert "python-docx" in res.error
    assert res.artifacts == []
    assert not (root / "reports").exists()
