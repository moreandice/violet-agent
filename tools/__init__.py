"""工具层（第 1 周开始写，当前是空壳）。

计划中的文件（对应指导书 3.3 与 10.1）：
    base.py      BaseTool / ToolResult / safe_run（含强制超时）
    registry.py  ToolRegistry：注册 + 去重校验 + schemas() / names()
    impl/        内置工具：web.py（get_weather / hot_news / market_quote，包 crawler 的三个函数）
                 files.py（list_dir / read_file / write_file / search_files）
    demo.py      手动联调：打印 schema + 试调 正常 / 缺参 / 类型错 三类输入

现在这个包里没有任何实现。它和 crawler.py 的关系是：
crawler.py 是"能拿到数据的老函数"，tools/ 是"给模型看的规范接口"，两者之间隔着你的封装。
"""