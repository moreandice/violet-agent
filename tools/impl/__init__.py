"""内置工具实现（tools/impl）。

已实现：
    web.py        get_weather / hot_news / market_quote（L1，包 crawler 的三个老函数）
    files.py      list_dir / read_file / search_files（L1）、write_file（L3，需确认）
                  —— write_file 只碰 app_config.WORKSPACE_DIR（工作区沙箱）；
                     list_dir / read_file / search_files 的相对路径仍限工作区，另可只读访问 D 盘绝对路径；
                     search_files 只按文件名匹配、只返回路径；read_file 除文本外还支持
                     .docx / .xlsx（按后缀分派，python-docx / openpyxl 惰性导入）
    documents.py  document_writer（L3，需确认）：模板法生成 Word 周报 / 书信 / 文案（.docx）、
                  Excel 待办清单（.xlsx）
    clipboard.py  clipboard_reader（L1）、clipboard_writer（L2，执行前告知）
                  —— Win32 ctypes 实现，后端可注入；不引入额外依赖
    vision.py     describe_image（L1）：用视觉模型直读一张截图 / 图片 → 文字描述
                  —— 允许的目录 = 截图目录 + 工作区；没配 VISION_MODEL_NAME 时回一句「怎么配」
    ocr.py        ocr_image（L1）：本地 RapidOCR 逐字提取图片文字（describe_image 的兜底）
                  —— 惰性加载、依赖可选（没装返回安装命令）；路径沙箱与 describe_image 同一套


统一入口：``build_registry()`` —— 新建一个注册表并登记全部内置工具。
每次调用都 new 一份新注册表（不搞全局单例），测试里可以随便造独立实例。
"""

from __future__ import annotations


def build_registry():
    """新建 ToolRegistry 并登记全部内置工具（共 12 个），返回它。"""
    from tools.impl.clipboard import ClipboardReaderTool, ClipboardWriterTool
    from tools.impl.documents import DocumentWriterTool
    from tools.impl.files import ListDirTool, ReadFileTool, SearchFilesTool, WriteFileTool
    from tools.impl.ocr import OcrImageTool
    from tools.impl.vision import DescribeImageTool
    from tools.impl.web import GetWeatherTool, HotNewsTool, MarketQuoteTool
    from tools.registry import ToolRegistry

    registry = ToolRegistry()
    for tool in (
        # 联网抓取（L1）
        GetWeatherTool(),
        HotNewsTool(),
        MarketQuoteTool(),
        # 文件（L1 读 / L3 写）
        ListDirTool(),
        ReadFileTool(),
        SearchFilesTool(),
        WriteFileTool(),
        # 文档生成（L3：模板法写 docx：weekly_report / letter / copywriting；xlsx：todo_list）
        DocumentWriterTool(),
        # 剪贴板（L1 读 / L2 可撤销写）
        ClipboardReaderTool(),
        ClipboardWriterTool(),
        # 多模态看图（L1：截图/图片 → 视觉模型描述）
        DescribeImageTool(),
        # 多模态 OCR 兜底（L1：截图/图片 → RapidOCR 逐字文本）
        OcrImageTool(),
    ):
        registry.register(tool)
    return registry


__all__ = ["build_registry"]
