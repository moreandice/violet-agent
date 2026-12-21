"""工具注册表：集中登记 BaseTool 实例，统一导出 schema。

设计要点（指导书 3.3 / 附录 B）：
- 注册时做「不变量校验」（fail fast）：类型、name 唯一且非空、description 必填、
  args_schema 是 BaseModel 子类、permission 合法、timeout > 0、schema 可 JSON 序列化；
  不合法的工具在第一刻就报错，而不是等模型调用时才炸。
- ``schemas()`` 一次性导出全部工具（直接作为 ``llm.chat(messages, tools=...)`` 的入参）；
- ``names()`` 给「模型幻觉出不存在的工具名」时回填可用清单；
- 没有全局单例：谁用谁 new 一个（依赖注入），测试里可以随便造独立注册表。
"""

from __future__ import annotations

import json
from typing import Any, Iterator

from pydantic import BaseModel

from tools.base import BaseTool

_VALID_PERMISSIONS = ("L1", "L2", "L3")

__all__ = ["ToolRegistry"]


class ToolRegistry:
    """工具注册表：name -> BaseTool 实例，保持注册顺序。"""

    def __init__(self) -> None:
        self._tools: dict[str, BaseTool] = {}

    # ------------------------------------------------------------ 注册

    def register(self, tool: BaseTool) -> BaseTool:
        """登记一个工具**实例**并返回它本身。不合法就抛 TypeError / ValueError。"""
        if isinstance(tool, type) or not isinstance(tool, BaseTool):
            got = f"类 {tool.__name__} 本身" if isinstance(tool, type) else type(tool).__name__
            raise TypeError(
                f"registry.register() 需要 BaseTool 的实例（不是类），收到 {got}。"
                " 例：registry.register(GetWeatherTool())"
            )

        name = tool.name if isinstance(tool.name, str) else ""
        if not name.strip():
            raise ValueError(f"工具 {type(tool).__name__} 缺少 name（不能为空）")
        if name != name.strip():
            raise ValueError(f"工具 name 不允许首尾空白: {name!r}")
        if name in self._tools:
            raise ValueError(f"工具名重复: {name!r} 已注册（每个工具必须唯一）")

        if not isinstance(tool.description, str) or not tool.description.strip():
            raise ValueError(
                f"工具 {name!r} 缺少 description：模型只能靠这段文字决定什么时候调用它"
            )

        schema_cls = getattr(tool, "args_schema", None)
        if not (isinstance(schema_cls, type) and issubclass(schema_cls, BaseModel)):
            raise TypeError(
                f"工具 {name!r} 的 args_schema 必须是 pydantic.BaseModel 的子类，收到 {schema_cls!r}"
            )

        if tool.permission not in _VALID_PERMISSIONS:
            raise ValueError(
                f"工具 {name!r} 的 permission 必须是 {_VALID_PERMISSIONS} 之一，收到 {tool.permission!r}"
            )

        if isinstance(tool.timeout, bool) or not isinstance(tool.timeout, (int, float)) or tool.timeout <= 0:
            raise ValueError(f"工具 {name!r} 的 timeout 必须是正数（秒），收到 {tool.timeout!r}")

        try:
            json.dumps(tool.to_schema(), ensure_ascii=False)
        except (TypeError, ValueError) as err:
            raise ValueError(f"工具 {name!r} 的 schema 无法被 JSON 序列化: {err}") from err

        self._tools[name] = tool
        return tool

    # ------------------------------------------------------------ 查询

    def get(self, name: str) -> BaseTool | None:
        """按名字取工具；查不到返回 None（由调用方回填「未知工具 + 可用清单」）。"""
        return self._tools.get(name)

    def names(self) -> list[str]:
        """已注册工具名（注册顺序）。"""
        return list(self._tools)

    def schemas(self) -> list[dict[str, Any]]:
        """全部工具的 OpenAI tools 条目，一次导完，顺序同注册顺序。"""
        return [tool.to_schema() for tool in self._tools.values()]

    def clear(self) -> None:
        """清空注册表（测试用）。"""
        self._tools.clear()

    # ------------------------------------------------------------ 语法糖

    def __len__(self) -> int:
        return len(self._tools)

    def __contains__(self, name: object) -> bool:
        return name in self._tools

    def __iter__(self) -> Iterator[BaseTool]:
        return iter(self._tools.values())