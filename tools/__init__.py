"""工具层（第 1 周开始写）。

已实现：
    base.py        BaseTool / ToolResult / safe_run（含强制超时）
    registry.py    ToolRegistry：注册校验 + schemas() / names() / get()
    impl/web.py    get_weather / hot_news / market_quote（适配器：把 crawler 的三个老函数
                   包成 BaseTool；crawler 失败时返回的中文话术/HTML 错误页会转成 ok=False）
    impl/files.py  list_dir / read_file / search_files（L1）、write_file（L3，自动需确认）
                   —— 路径沙箱：只能访问 app_config.WORKSPACE_DIR（项目下 workspace/）
    impl.build_registry()  一次 new 出全部 7 个内置工具并登记

计划中的文件（对应指导书 3.3 与 10.1）：
    demo.py        手动联调：打印 schema + 试调 正常 / 缺参 / 类型错 三类输入

它和 crawler.py 的关系是：
crawler.py 是"能拿到数据的老函数"，tools/ 是"给模型看的规范接口"，两者之间隔着你的封装。
"""
