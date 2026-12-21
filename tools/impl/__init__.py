"""内置工具实现（tools/impl）。

已实现：
    web.py    get_weather / hot_news / market_quote（L1，包 crawler 的三个老函数）
    files.py  list_dir / read_file / search_files（L1）、write_file（L3，需确认）
              —— 全部限制在 app_config.WORKSPACE_DIR（工作区沙箱）内

统一入口：``build_registry()`` —— 新建一个注册表并登记全部内置工具。
每次调用都 new 一份新注册表（不搞全局单例），测试里可以随便造独立实例。
"""

from __future__ import annotations


def build_registry():
    """新建 ToolRegistry 并登记全部内置工具（共 7 个），返回它。"""
    from tools.impl.files import ListDirTool, ReadFileTool, SearchFilesTool, WriteFileTool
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
    ):
        registry.register(tool)
    return registry


__all__ = ["build_registry"]
