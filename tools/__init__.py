"""工具层（第 1 周开始写）。

已实现：
    base.py        BaseTool / ToolResult / safe_run（含强制超时）
    registry.py    ToolRegistry：注册校验 + schemas() / names() / get()
    impl/web.py    get_weather / hot_news / market_quote（适配器：把 crawler 的三个老函数
                   包成 BaseTool；crawler 失败时返回的中文话术/HTML 错误页会转成 ok=False）

计划中的文件（对应指导书 3.3 与 10.1）：
    impl/files.py  list_dir / read_file / write_file / search_files（路径边界校验 + 读限制）
    impl/__init__.py 里的 build_registry()：工具齐了之后统一 new + register
    demo.py        手动联调：打印 schema + 试调 正常 / 缺参 / 类型错 三类输入

它和 crawler.py 的关系是：
crawler.py 是"能拿到数据的老函数"，tools/ 是"给模型看的规范接口"，两者之间隔着你的封装。
"""
