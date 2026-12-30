r"""工具层（第 1 周开始写）。

已实现：
    base.py        BaseTool / ToolResult / safe_run（含强制超时）
    registry.py    ToolRegistry：注册校验 + schemas() / names() / get()
    impl/web.py    get_weather / hot_news / market_quote（适配器：把 crawler 的三个老函数
                   包成 BaseTool；crawler 失败时返回的中文话术/HTML 错误页会转成 ok=False）
    impl/files.py  list_dir / read_file / search_files（L1）、write_file（L3，自动需确认）
                   —— 路径沙箱：write_file 只能在 app_config.WORKSPACE_DIR（项目下 workspace/）；
                      list_dir / read_file / search_files 相对路径仍在工作区，另可只读访问 D 盘绝对路径；
                      search_files 只按文件名匹配、只返回路径；read_file 支持 .txt/.md/.py 等文本
                      以及 .docx / .xlsx（惰性导入解析库）
    impl/documents.py  document_writer（L3，自动需确认）：模板法生成 Word 周报 / 书信 / 文案（.docx）、
                   Excel 待办清单（.xlsx）；python-docx / openpyxl 惰性导入，缺库时返回 ok=False
    impl.clipboard.py  clipboard_reader（L1）/ clipboard_writer（L2，执行前告知）
                   —— Win32 ctypes 直接读写剪贴板纯文本，后端可注入
    impl.build_registry()  一次 new 出全部 12 个内置工具并登记
    demo.py        手动联调（离线、不碰真实 workspace/）：打印 12 个工具的 schema +
                   试调 正常 / 缺参 / 类型错 / 越界；全过打印 DEMO OK、退出码 0
                   用法：.\.venv\Scripts\python.exe -X utf8 tools\demo.py   （加 --live 才联网）

接下来（第 3 周「生产力工具」，对应指导书 M3）：
    产物卡片已完成：Step.artifacts → trace → ui/artifacts.py → ChatHistoryWindow 卡片点击打开；
    schedule 可砍；然后进第 4 周 M4 多模态（全局热键 / 截图 / OCR / 语音）

它和 crawler.py 的关系是：
crawler.py 是"能拿到数据的老函数"，tools/ 是"给模型看的规范接口"，两者之间隔着你的封装。
"""
