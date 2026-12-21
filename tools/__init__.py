"""工具层（第 1 周开始写）。

已实现：
    base.py        BaseTool / ToolResult / safe_run（含强制超时）
    registry.py    ToolRegistry：注册校验 + schemas() / names() / get()
    impl/web.py    get_weather / hot_news / market_quote（适配器：把 crawler 的三个老函数
                   包成 BaseTool；crawler 失败时返回的中文话术/HTML 错误页会转成 ok=False）
    impl/files.py  list_dir / read_file / search_files（L1）、write_file（L3，自动需确认）
                   —— 路径沙箱：只能访问 app_config.WORKSPACE_DIR（项目下 workspace/）
    impl.build_registry()  一次 new 出全部 7 个内置工具并登记
    demo.py        手动联调（离线、不碰真实 workspace/）：打印 7 个工具的 schema +
                   试调 正常 / 缺参 / 类型错 / 越界；全过打印 DEMO OK、退出码 0
                   用法：.\.venv\Scripts\python.exe -X utf8 tools\demo.py   （加 --live 才联网）

接下来（第 1 周第 6 步「工程化三件套」，对应指导书 10.1）：
    tests/test_tools.py   单元测试：每个工具 正常 / 缺参 / 类型错 / 超时 4 类用例（pytest）
    agent/trace.py        Step / AgentResult / JsonlTrace（字段含 git_commit、usage）
    eval/mock_llm.py      ScriptedLLM：剧本回放，循环测试不联网

它和 crawler.py 的关系是：
crawler.py 是"能拿到数据的老函数"，tools/ 是"给模型看的规范接口"，两者之间隔着你的封装。
"""
