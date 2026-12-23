"""模型调用层（第 2 周开始写）。

已实现：
    client.py   ``LLMClient``：封装 Chat Completions —— tools 透传（空就不传）、tool_calls 归一、
                usage 统计、finish_reason、超时（连接 10s / 读 60s）、可重试错误（超时 / 连接 / 5xx / 429）
                重试 1 次；``LLMClient.from_config()`` 读 config.env。
                接口与 ``eval/mock_llm.py`` 的 ``ScriptedLLM`` 完全一致：
                ``chat(messages, tools=None) -> {"content", "tool_calls", "finish_reason", "usage"}``。
                验收探针：``.\\.venv\\Scripts\\python.exe -m llm.client``

计划中（对应指导书 10.2）：
    prompts.py  系统提示词模板（人设 / 工具说明 / 输出格式约束）

第 0 周的 ``core/llm_api.py`` 只支持"传一句话、拿一句话"，不支持工具调用；
第 2 周起由本包接管，旧文件只作对照（还在被 main.py 的老聊天窗口用着）。

本包的导出是**按需导入**（PEP 562）：``from llm import LLMClient`` 可用，而包初始化本身不 import
``llm.client``——这样 ``python -m llm.client`` 跑探针时不会被 runpy 警告「模块已在 sys.modules 里」。
"""

from __future__ import annotations

from typing import Any

__all__ = [
    "LLMClient",
    "LLMClientError",
    "LLMConfigError",
    "LLMHTTPError",
    "LLMNetworkError",
    "LLMResponseError",
]


def __getattr__(name: str) -> Any:
    if name in __all__:
        from llm import client

        return getattr(client, name)
    raise AttributeError(f"module 'llm' has no attribute {name!r}")