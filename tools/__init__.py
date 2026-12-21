"""工具层（第 1 周开始写，当前是空壳）。

计划中的文件（对应指导书 3.3 与 10.1）：
    base.py      BaseTool：name / description / parameters(JSON Schema) / run()
    registry.py  装饰器注册表 @register_tool，导出 OpenAI tools 格式
    weather.py   天气：把 crawler.weather 包成 ToolResult
    news.py      B 站热榜 / 汇率金价：把 crawler 里另外两个函数包成工具
    files.py     文件读写（L2/L3 权限，必须走确认）

现在这个包里没有任何实现。它和 crawler.py 的关系是：
crawler.py 是"能拿到数据的老函数"，tools/ 是"给模型看的规范接口"，两者之间隔着你的封装。
"""