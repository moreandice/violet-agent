r"""工具层手动联调脚本：打印 12 个工具的 schema，并试调 正常 / 缺参 / 类型错 三类输入。

用法（项目根目录下）：
    .\.venv\Scripts\python.exe -X utf8 tools\demo.py
    .\.venv\Scripts\python.exe -X utf8 tools\demo.py --live    # 额外真联网调一次 3 个抓取工具

定位（和 smoke_ui.py 的 CLOSED OK 一个路数）：
- **给人看的**，不是测试：断言留给 tests/test_tools.py，这里是为了用眼睛确认
  「模型看到的工具长什么样」「失败时回填给模型的那段文字顺不顺」；
- **默认完全离线、不碰真实工作区**：试调在 tempfile 临时目录里跑（root 由构造函数注入），
  只有最后一段对真实工作区 workspace/ 做一次只读的 list_dir；
- 全部检查符合预期时打印 ``DEMO OK`` 且退出码 0，否则打印不符预期的条数、退出码 1。

``safe_run()`` 永远不抛异常：所以这里每一次试调都只可能是 ok=True / ok=False 两种结果，
这正是模型调用工具时看到的全部。
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _force_utf8_stdout() -> None:
    """Windows 控制台默认 cp936，不加 -X utf8 也不该因中文/符号炸掉。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        except Exception:
            pass


def _open_sandbox() -> Path | None:
    """建一个「本次 demo 专用的临时沙箱根」，返回 .../tools_demo_<pid>_<随机>/；失败返回 None。

    优先用系统临时目录；某些受限环境（只读临时目录、沙箱策略）写不进去时，
    退到项目下的 data/tmp/（data/ 已在 .gitignore 里，用完即删）。
    这里不用 tempfile.mkdtemp：它在 Windows 上把目录权限设成 0o700（只读 ACL 的变体），
    个别受限环境里会导致「目录建出来了、但里面再建子目录被拒」；普通 mkdir 没有这个问题。
    """
    for parent in (Path(tempfile.gettempdir()), ROOT / "data" / "tmp"):
        try:
            parent.mkdir(parents=True, exist_ok=True)
            sandbox = parent / f"tools_demo_{os.getpid()}_{uuid.uuid4().hex[:8]}"
            (sandbox / "workspace").mkdir(parents=True)
            return sandbox
        except OSError:
            continue
    return None

def _fields(tool) -> str:
    """参数列：取自 args_schema.model_fields（pydantic 模型是唯一事实来源），* 表示必填。"""
    fields = tool.args_schema.model_fields
    if not fields:
        return "（无参数）"
    return ", ".join(f"{name}*" if field.is_required() else name for name, field in fields.items())


def main(argv: list[str] | None = None) -> int:
    _force_utf8_stdout()
    parser = argparse.ArgumentParser(description="工具层手动联调：打印 schema + 试调三类输入")
    parser.add_argument(
        "--live",
        action="store_true",
        help="额外真联网调用 get_weather / hot_news / market_quote（数据源不稳定，ok=False 也属正常）",
    )
    options = parser.parse_args(argv)

    from tools.impl import build_registry
    from tools.impl.clipboard import ClipboardReaderTool, ClipboardWriterTool
    from tools.impl.documents import DocumentWriterTool
    from tools.impl.files import ListDirTool, ReadFileTool, SearchFilesTool, WriteFileTool
    from tools.impl.ocr import OcrImageTool

    class _MemoryClipboard:
        """demo 用内存剪贴板：不碰真实系统剪贴板，方便重复运行。"""

        def __init__(self, text: str = "") -> None:
            self.text = text

        def read_text(self) -> str:
            return self.text

        def write_text(self, text: str) -> None:
            self.text = text

    registry = build_registry()
    checks = 0
    failures = 0

    def banner(title: str) -> None:
        print()
        print("=" * 78)
        print(title)
        print("=" * 78)

    def trial(title: str, result, expect_ok: bool, hint: str = "") -> None:
        """打印一次试调：结果 + 回填给模型的那段文字（to_message）。"""
        nonlocal checks, failures
        checks += 1
        good = result.ok == expect_ok
        if not good:
            failures += 1
        mark = "✓ 符合预期" if good else "✗ 与预期不符"
        print()
        print(f">>> {title}")
        print(f"    ok={result.ok}  elapsed={result.elapsed:.3f}s  （预期 ok={expect_ok}）  {mark}")
        if hint:
            print(f"    ℹ {hint}")
        for line in result.to_message().splitlines():   # ← 这就是 role=tool 那条消息的 content
            print("    │ " + line)

    # ------------------------------------------------------------------ [1]
    banner(" [1] 注册表：12 个内置工具（名字 / 权限 / 超时 / 是否需要用户确认 / 参数）")
    print(f"  {'#':<4}{'名称':<19}{'权限':<6}{'超时':<8}{'需确认':<7}参数（* = 必填）")
    for index, tool in enumerate(registry, 1):
        confirm = "是" if tool.requires_confirmation else "否"
        print(
            f"  {index:<4}{tool.name:<19}{tool.permission:<7}{tool.timeout:>5.1f}s   "
            f"{confirm:<6}{_fields(tool)}"
        )
    print("  注：requires_confirmation 由 permission == 'L3' 自动推导，工具本身不写这个字段。")

    # ------------------------------------------------------------------ [2]
    banner(" [2] 发给模型的 tools 参数：registry.schemas()（原样就是 llm.chat(messages, tools=...) 的入参）")
    print(json.dumps(registry.schemas(), ensure_ascii=False, indent=2))

    # ------------------------------------------------------------------ [3]
    banner(" [3] 正常调用（在临时沙箱里跑，不碰真实 workspace/）")
    sandbox = _open_sandbox()
    if sandbox is None:
        print("无法创建临时沙箱（系统临时目录与 data/tmp/ 都写不进去），demo 无法继续。")
        return 1
    try:
        base = sandbox / "workspace"
        list_dir = ListDirTool(base)
        read_file = ReadFileTool(base)
        search_files = SearchFilesTool(base)
        write_file = WriteFileTool(base)

        created = write_file.safe_run(
            {"path": "notes/todo.md", "content": "购物清单\n- 牛奶\n- 给导师回邮件 TODO\n"}
        )
        trial(
            'write_file(path="notes/todo.md", content="购物清单…")   ← 新建，父目录自动创建',
            created,
            True,
            "注意它是 L3（requires_confirmation=True），这里直接调 safe_run 绕过了确认；"
            "真实运行时由 Agent 循环先弹窗。artifacts=" + str(created.artifacts),
        )
        trial(
            'write_file(path="notes/todo.md", content="…")   ← 再来一次：mode 默认 create，不覆盖已存在文件',
            write_file.safe_run({"path": "notes/todo.md", "content": "我不想覆盖"}),
            False,
        )
        trial(
            'write_file(path="notes/todo.md", content="- 追加一行\\n", mode="append")',
            write_file.safe_run({"path": "notes/todo.md", "content": "- 追加一行\n", "mode": "append"}),
            True,
        )
        trial('list_dir(path=".")', list_dir.safe_run({"path": "."}), True)
        trial('read_file(path="notes/todo.md")', read_file.safe_run({"path": "notes/todo.md"}), True)
        trial('search_files(keyword="todo")', search_files.safe_run({"keyword": "todo"}), True)
        trial(
            'search_files(keyword="查无此词")   ← 搜索成功但没命中：ok=True，不是错误',
            search_files.safe_run({"keyword": "查无此词"}),
            True,
        )
        document_writer = DocumentWriterTool(base)
        todo_res = document_writer.safe_run(
            {
                "template": "todo_list",
                "path": "docs/待办清单-2026-12-24.xlsx",
                "title": "第 52 周待办清单",
                "items": [
                    {"task": "补齐周报模板单测", "owner": "我", "due": "周五", "priority": "高"},
                    {"task": "整理评测报告", "owner": "我", "due": "周日", "priority": "中", "done": True},
                ],
            }
        )
        trial(
            'document_writer(template="todo_list", path="docs/待办清单-2026-12-24.xlsx", items=[…])',
            todo_res,
            True,
            "L3 写文件；artifacts=" + str(todo_res.artifacts),
        )
        if importlib.util.find_spec("docx") is None:
            print()
            print(">>> weekly_report 试调跳过：还没装 python-docx（装好后重跑 demo 会多测一条 docx）")
        else:
            report_res = document_writer.safe_run(
                {
                    "template": "weekly_report",
                    "path": "docs/周报-2026-12-24.docx",
                    "title": "第 52 周工作周报",
                    "sections": [
                        {"heading": "本周完成", "bullets": ["工具层扩到 12 个", "45 条评测全部通过"]},
                        {"heading": "下周计划", "bullets": ["剪贴板工具", "产物卡片"]},
                    ],
                }
            )
            trial(
                'document_writer(template="weekly_report", path="docs/周报-2026-12-24.docx", sections=[…])',
                report_res,
                True,
                "artifacts=" + str(report_res.artifacts),
            )
            letter_res = document_writer.safe_run(
                {
                    "template": "letter",
                    "path": "docs/感谢信-2026-12-24.docx",
                    "title": "感谢信",
                    "sections": [
                        {"bullets": ["您好！感谢您这段时间的耐心指导。"]},
                        {"heading": "此致", "bullets": ["敬礼"]},
                    ],
                }
            )
            trial(
                'document_writer(template="letter", path="docs/感谢信-2026-12-24.docx", sections=[无标题段落…])',
                letter_res,
                True,
                "同一套 sections 结构，版式换成正文段落（heading 可留空）",
            )

        clipboard = _MemoryClipboard("演示：原来的剪贴板文本")
        trial(
            "clipboard_reader()   ← 注入内存后端，不读真实剪贴板",
            ClipboardReaderTool(clipboard).safe_run({}),
            True,
            "L1 只读，直接执行",
        )
        trial(
            'clipboard_writer(text="整理后的结果")',
            ClipboardWriterTool(clipboard).safe_run({"text": "整理后的结果"}),
            True,
            "L2 可撤销写：不弹确认框，但 Agent 循环会在执行前发 on_notice 告知",
        )
        trial(
            "clipboard_reader()   ← 确认写入后能读回",
            ClipboardReaderTool(clipboard).safe_run({}),
            True,
        )

        # OCR 兜底（M4-2）：引擎一律注入假替身，不加载真模型、不依赖有没有装 rapidocr
        ocr_shot = base / "docs" / "demo_shot.png"
        ocr_shot.parent.mkdir(parents=True, exist_ok=True)
        ocr_shot.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 64)

        def _fake_ocr_engine(image_path: str):
            """仿 rapidocr_onnxruntime：返回 (result, elapse)，result 每项 [box, text, score]。"""
            return (
                [
                    [[[0, 0], [120, 0], [120, 14], [0, 14]], "Traceback (most recent call last):", 0.99],
                    [[[0, 16], [360, 16], [360, 30], [0, 30]], "ModuleNotFoundError: No module named 'requests'", 0.97],
                ],
                0.05,
            )

        installed = importlib.util.find_spec("rapidocr_onnxruntime") is not None
        print()
        print(f"  ℹ rapidocr_onnxruntime 已安装：{'是' if installed else '否（ocr_image 会回安装命令，其余工具不受影响）'}")
        trial(
            'ocr_image(path="docs/demo_shot.png")   ← 注入假引擎，不加载真模型',
            OcrImageTool(screenshot_dir=base, workspace_dir=base, engine=_fake_ocr_engine).safe_run(
                {"path": "docs/demo_shot.png"}
            ),
            True,
            "L1 只读；兜底工具：默认先用 describe_image，小字/长日志才用它；artifacts=图片本身",
        )

        # -------------------------------------------------------------- [4]
        banner(" [4] 缺参 / 类型错 / 越界：一律 ok=False + 说明怎么办，绝不抛异常")
        trial("缺参：read_file({})", read_file.safe_run({}), False,
              "pydantic 参数校验直接拦下，run() 根本没执行")
        trial(
            "类型错：get_weather({'city': 123})",
            registry.get("get_weather").safe_run({"city": 123}),
            False,
            "同样在参数校验阶段失败 → 不会发网络请求",
        )
        trial(
            "取值越界：read_file({'path': 'notes/todo.md', 'start_line': 0})",
            read_file.safe_run({"path": "notes/todo.md", "start_line": 0}),
            False,
        )
        trial("不存在：read_file({'path': 'nope.md'})", read_file.safe_run({"path": "nope.md"}), False)
        trial(
            "不是目录：list_dir({'path': 'notes/todo.md'})",
            list_dir.safe_run({"path": "notes/todo.md"}),
            False,
        )
        trial(
            "路径穿越：write_file({'path': '../evil.txt', ...})",
            write_file.safe_run({"path": "../evil.txt", "content": "x"}),
            False,
            "resolve() 之后看最终落点，不在沙箱根里就拒绝",
        )
        trial("其他盘绝对路径：list_dir({'path': 'C:/Windows'})", list_dir.safe_run({"path": "C:/Windows"}), False)
        trial(
            "缺参：ocr_image({})",
            OcrImageTool(screenshot_dir=base, workspace_dir=base, engine=_fake_ocr_engine).safe_run({}),
            False,
            "同样在 pydantic 参数校验阶段被拦下",
        )
        trial(
            "路径穿越：ocr_image({'path': '../evil.png'})",
            OcrImageTool(screenshot_dir=base, workspace_dir=base, engine=_fake_ocr_engine).safe_run(
                {"path": "../evil.png"}
            ),
            False,
            "和 describe_image 共用同一套白名单：截图目录 + 工作区，越界拒绝",
        )
        trial(
            "空白文本：clipboard_writer({'text': '   \\n'})",
            ClipboardWriterTool(clipboard).safe_run({"text": "   \n"}),
            False,
        )
        trial(
            "模板与后缀不匹配：document_writer({'template': 'weekly_report', 'path': 'docs/周报.xlsx', ...})",
            document_writer.safe_run(
                {
                    "template": "weekly_report",
                    "path": "docs/周报.xlsx",
                    "sections": [{"heading": "本周完成", "bullets": ["…"]}],
                }
            ),
            False,
            "后缀必须跟模板一致：weekly_report / letter / copywriting → .docx，todo_list → .xlsx",
        )
        checks += 1
        escaped = (sandbox / "evil.txt").exists()
        if not escaped:
            print()
            print(">>> 旁证：越界写入的 ../evil.txt 确实没有落地  ✓")
        else:
            failures += 1
            print(">>> 旁证：../evil.txt 竟然被写出来了  ✗")
    finally:
        shutil.rmtree(sandbox, ignore_errors=True)   # 临时沙箱用完即删

    # ------------------------------------------------------------------ [5]
    banner(" [5] L3 标记 + 默认工作区（registry 里的真实实例，只读）")
    write_tool = registry.get("write_file")
    checks += 1
    if write_tool.requires_confirmation is True and write_tool.permission == "L3":
        print(f"  write_file.permission = {write_tool.permission!r} → requires_confirmation = True  ✓")
    else:
        failures += 1
        print("  write_file 的 L3 / requires_confirmation 不对  ✗")
    others = [t.name for t in registry if t.requires_confirmation and t.name != "write_file"]
    print(f"  其余需要确认的工具：{others or '无'}")
    clip_tool = registry.get("clipboard_writer")
    checks += 1
    if clip_tool.permission == "L2" and clip_tool.requires_confirmation is False:
        print("  clipboard_writer.permission = 'L2' → requires_confirmation = False（执行前只告知）  ✓")
    else:
        failures += 1
        print("  clipboard_writer 的 L2 / requires_confirmation 不对  ✗")
    print("  → 声明在工具里、拦截在循环层：Agent 执行前查 requires_confirmation，为 True 就弹确认框，")
    print("    用户拒绝则回填「[已取消] 用户拒绝了此操作，不要重试」；L2 则走 on_notice 告知后执行。")
    real_list_dir = registry.get("list_dir")
    print()
    print(f"  默认工作区根（app_config.WORKSPACE_DIR）：{real_list_dir.root}")
    trial(
        'list_dir(path=".")   ← 真实工作区，只读，不创建/不修改任何文件',
        real_list_dir.safe_run({"path": "."}),
        True,
    )

    # ------------------------------------------------------------------ [6]
    if options.live:
        banner(" [6] 联网试调（--live）：结果取决于数据源状态，ok=False 也属正常")
        for name, arguments in (
            ("get_weather", {"city": "襄阳"}),
            ("hot_news", {}),
            ("market_quote", {}),
        ):
            result = registry.get(name).safe_run(arguments)
            print()
            print(f">>> {name}({json.dumps(arguments, ensure_ascii=False)})")
            print(f"    ok={result.ok}  elapsed={result.elapsed:.3f}s")
            for line in result.to_message().splitlines():
                print("    │ " + line)
    else:
        print()
        print("（3 个联网工具只打印了 schema、没有调用；要真联网试一次：加 --live）")

    # ------------------------------------------------------------------ 汇总
    banner(f" 汇总：检查 {checks} 项，通过 {checks - failures}，不符预期 {failures}")
    print("DEMO OK" if failures == 0 else "DEMO FAILED")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
