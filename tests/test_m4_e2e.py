"""M4「30 秒演示链路」的固定剧本端到端验证（零网络、零 API Key）。

它守住的是一条完整的业务链，而不是某一个函数::

    用户任务（截图报错 → 整理成排障记录 docx）
      │
      ├─ 第 1 回合  ScriptedLLM 要求调 describe_image
      │             → 路径沙箱校验 → QImage 缩放/PNG 编码 → base64 data URI
      │             → FakeVision 返回文字观察 → 作为 role=tool 回填
      ├─ 第 2 回合  ScriptedLLM 要求调 document_writer（L3）
      │             → Guard 放行 → confirm 回调确认 → python-docx 原子写盘
      │             → ToolResult.artifacts → Step.artifacts → on_step(step.to_dict())
      └─ 第 3 回合  ScriptedLLM 给出长回复
                    → answer 保留全文；summarize_for_tts() 整句截断（默认 ≤2 句 / ≤100 字）给 TTS

真正跑的代码：AgentLoop、Guard、ToolRegistry、DescribeImageTool、DocumentWriterTool、
Step / AgentResult、summarize_for_tts。
替身只有两处外部模型：ScriptedLLM（文本决策）与 _FakeVisionClient（看图）。
所以它能在没网、没 Key 的机器上秒级回归，也能在答辩现场当「演示链路是否断」的保险丝。

运行：
    .venv\\Scripts\\python.exe -m pytest tests/test_m4_e2e.py -q
"""

from __future__ import annotations

import base64
import zipfile
from pathlib import Path
from typing import Any

import pytest
from PyQt6.QtGui import QColor, QImage

from agent.guard import Guard
from agent.loop import AgentLoop, REJECTED_TEXT
from core.tts_summary import summarize_for_tts
from eval.mock_llm import ScriptedLLM, reply_text, reply_tool
from tools.impl.documents import DocumentWriterTool
from tools.impl.vision import DescribeImageTool
from tools.registry import ToolRegistry

_TASK = "看看我刚截的报错图，把原因和解决办法整理成一份排障记录 docx。"
_VISION_TEXT = (
    "截图里是 Python 终端报错：ModuleNotFoundError: No module named 'requests'。"
    "当前虚拟环境缺少 requests 库。"
)
_FINAL_ANSWER = (
    "已根据截图生成排障记录《排障记录.docx》。"
    "原因是缺少 requests 依赖，在虚拟环境里安装后重启即可。"
    "详细步骤和验证命令都写在文档里。"
    "需要我顺便帮你安装吗？"
)


class _FakeVisionClient:
    """视觉模型替身：只记录入参并回固定文本，用来验多模态协议与回填。"""

    def __init__(self, content: str = _VISION_TEXT) -> None:
        self.content = content
        self.calls: list[dict[str, Any]] = []

    def chat(self, messages, tools=None):
        self.calls.append({"messages": messages, "tools": tools})
        return {"content": self.content, "tool_calls": [], "finish_reason": "stop", "usage": {}}


def _write_png(path: Path, width: int = 120, height: int = 60) -> Path:
    image = QImage(width, height, QImage.Format.Format_RGB32)
    image.fill(QColor("#336699"))
    assert image.save(str(path), "PNG")
    return path


def _make_env(tmp_path: Path):
    """建一套和线上同构的小环境：截图目录 + 工作区 + 两个真工具（视觉模型用替身）。"""
    shots = tmp_path / "data" / "screenshots"
    shots.mkdir(parents=True)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    shot = _write_png(shots / "error_shot.png")

    vision = _FakeVisionClient()
    registry = ToolRegistry()
    registry.register(
        DescribeImageTool(screenshot_dir=shots, workspace_dir=workspace, client=vision)
    )
    registry.register(DocumentWriterTool(workspace))
    return workspace, shot, vision, registry


def _doc_args() -> dict[str, Any]:
    """document_writer 的周报模板参数：内容直接取自截图观察（固定剧本里预先写好）。"""
    return {
        "template": "weekly_report",
        "path": "reports/排障记录.docx",
        "title": "排障记录：ModuleNotFoundError",
        "subtitle": "由截图自动整理",
        "sections": [
            {
                "heading": "问题现象",
                "bullets": ["运行程序时报错：ModuleNotFoundError: No module named 'requests'"],
            },
            {
                "heading": "解决办法",
                "bullets": ["在项目虚拟环境中安装 requests", "重新运行程序并确认不再报错"],
            },
        ],
    }


def test_m4_demo_chain_screenshot_to_docx_with_confirm_and_artifact(tmp_path):
    """正链：截图 → describe_image → document_writer（L3 确认）→ docx 产物 → 摘要播报。"""
    pytest.importorskip("docx")  # document_writer 的 weekly_report 依赖 python-docx
    workspace, shot, vision, registry = _make_env(tmp_path)
    docx_path = workspace / "reports" / "排障记录.docx"

    llm = ScriptedLLM(
        [
            reply_tool(
                "describe_image",
                {"path": str(shot), "question": "这个报错是什么意思，怎么解决？"},
            ),
            reply_tool("document_writer", _doc_args()),
            reply_text(_FINAL_ANSWER),
        ]
    )
    confirmations: list[tuple[str, dict[str, Any]]] = []

    def confirm(tool_name: str, args: dict[str, Any]) -> bool:
        confirmations.append((tool_name, args))
        return True

    emitted: list[dict[str, Any]] = []
    loop = AgentLoop(
        llm,
        registry,
        guard=Guard(max_steps=6),
        confirm=confirm,
        on_step=lambda step: emitted.append(step.to_dict()),
        system_prompt="你是桌面助手。",
        model="scripted-m4-e2e",
        temperature=0.0,
    )
    result = loop.run(_TASK)

    # 1) 循环正常收尾：两回合工具调用 + 一回合最终答复
    assert result.ok is True, result.error
    assert result.error == ""
    assert result.answer == _FINAL_ANSWER
    assert result.attempts == len(result.trace) == 2
    assert llm.call_count == 3 and llm.remaining == 0
    assert [s.tool for s in result.trace] == ["describe_image", "document_writer"]
    assert [s.status for s in result.trace] == ["ok", "ok"]

    # 2) 模型拿到的 tools schema 来自注册表，不是写死在提示词里的
    assert [t["function"]["name"] for t in llm.requests[0]["tools"]] == [
        "describe_image",
        "document_writer",
    ]

    # 3) describe_image：真的把 PNG 编成 data URI 发给了视觉模型
    assert len(vision.calls) == 1
    parts = vision.calls[0]["messages"][-1]["content"]
    assert parts[0] == {"type": "text", "text": "这个报错是什么意思，怎么解决？"}
    uri = parts[1]["image_url"]["url"]
    assert uri.startswith("data:image/png;base64,")
    assert base64.b64decode(uri.split(",", 1)[1])[:8] == b"\x89PNG\r\n\x1a\n"

    # 4) 观察回填：第 2 次 chat 的 role=tool 带着视觉模型的文字结论，id 严格对齐
    second_tool_messages = [m for m in llm.requests[1]["messages"] if m["role"] == "tool"]
    assert len(second_tool_messages) == 1
    assert second_tool_messages[0]["tool_call_id"] == "call_0_1"
    assert "ModuleNotFoundError" in second_tool_messages[0]["content"]

    # 5) L1 不确认；L3 的 document_writer 恰好确认 1 次，且拿到的是模型传来的参数
    assert [name for name, _ in confirmations] == ["document_writer"]
    assert confirmations[0][1]["path"] == "reports/排障记录.docx"

    # 6) 真正落盘的是可打开的 OOXML docx，内容来自截图结论（不是空文件）
    assert docx_path.is_file() and docx_path.stat().st_size > 0
    assert zipfile.is_zipfile(docx_path)
    import docx

    texts = [p.text for p in docx.Document(str(docx_path)).paragraphs]
    assert texts[0] == "排障记录：ModuleNotFoundError"
    assert "问题现象" in texts and "解决办法" in texts
    assert any("ModuleNotFoundError: No module named 'requests'" in t for t in texts)
    assert "在项目虚拟环境中安装 requests" in texts

    # 7) 产物路径沿 ToolResult → Step → to_dict() 一路传到 UI（侧栏卡片读的就是 artifacts）
    assert result.trace[0].artifacts == [str(shot.resolve())]
    assert result.trace[1].artifacts == [str(docx_path.resolve())]
    assert [s["status"] for s in emitted] == ["ok", "ok"]
    assert emitted[1]["artifacts"] == [str(docx_path.resolve())]
    assert "reports/排障记录.docx" in result.trace[1].result  # 模型也看得到生成了什么

    # 8) 收尾时模型已经看到两条 tool 观察，上下文完整
    final_tool_ids = [
        m["tool_call_id"] for m in llm.requests[2]["messages"] if m["role"] == "tool"
    ]
    assert final_tool_ids == ["call_0_1", "call_1_1"]

    # 9) 口播稿：界面拿全文，TTS 拿的是「整句截断」的摘要（默认 ≤2 句 / ≤100 字，绝不切半句）。
    #    这条回答 4 句 79 字：默认预算只念前两句（50 字，约 10 秒语音），
    #    后两句仍在回复区全文里；旧版砍到 80 字会把它切成 `…` 残句。
    spoken = summarize_for_tts(result.answer)
    assert spoken == (
        "已根据截图生成排障记录《排障记录.docx》。"
        "原因是缺少 requests 依赖，在虚拟环境里安装后重启即可。"
    )
    assert result.answer.startswith(spoken) and result.answer != spoken  # answer 仍是全文
    assert len(spoken) <= 100 and spoken.endswith("。") and not spoken.endswith("…")
    assert "详细步骤" not in spoken and "详细步骤" in result.answer  # 第 3 句整句不念


def test_m4_demo_chain_l3_reject_writes_nothing_and_tells_model(tmp_path):
    """反链：用户在 L3 确认里点「否」→ 不落盘、回填 [已取消]、模型不重试。"""
    pytest.importorskip("docx")
    workspace, shot, _vision, registry = _make_env(tmp_path)
    docx_path = workspace / "reports" / "排障记录.docx"

    llm = ScriptedLLM(
        [
            reply_tool(
                "describe_image",
                {"path": str(shot), "question": "这个报错是什么意思？"},
            ),
            reply_tool("document_writer", _doc_args()),
            reply_text("好的，已取消生成文档；截图里的报错是缺少 requests 依赖。"),
        ]
    )
    confirmations: list[tuple[str, dict[str, Any]]] = []

    def reject(tool_name: str, args: dict[str, Any]) -> bool:
        confirmations.append((tool_name, args))
        return False

    result = AgentLoop(
        llm,
        registry,
        guard=Guard(max_steps=6),
        confirm=reject,
    ).run(_TASK)

    assert result.ok is True
    assert [s.tool for s in result.trace] == ["describe_image", "document_writer"]
    assert [s.status for s in result.trace] == ["ok", "rejected"]
    assert result.trace[1].result == REJECTED_TEXT
    assert result.trace[1].artifacts == []

    # 确认被问到了，但用户说 No → 工具根本没执行：文件与目录都没建
    assert len(confirmations) == 1
    assert confirmations[0][0] == "document_writer"
    assert not docx_path.exists()
    assert not (workspace / "reports").exists()

    # 回填给模型的是固定「[已取消] 不要重试」文本；剧本第 3 回合直接收尾，没有重试
    assert llm.call_count == 3
    last_tool = [m for m in llm.requests[2]["messages"] if m["role"] == "tool"][-1]
    assert last_tool["content"] == REJECTED_TEXT
    assert result.answer == "好的，已取消生成文档；截图里的报错是缺少 requests 依赖。"