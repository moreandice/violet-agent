"""工具基类：ToolResult / BaseTool。

设计要点（指导书 3.3 / 附录 B）：
- 子类只实现 ``run(**kwargs) -> ToolResult``，入参是已通过 args_schema 校验的字段；
- ``safe_run(args)`` 是对外唯一入口：校验 → 强制超时 → 异常包装 → 计时，
  **永不向调用方抛异常**，任何失败都变成 ``ToolResult(ok=False, error=...)`` 文本回填给模型；
- ``requires_confirmation`` 由 ``permission == "L3"`` 推导（只读属性），工具里不许再自己写字段；
- 超时用 ``ThreadPoolExecutor(max_workers=1)`` + ``wait(..., timeout=...)`` 强制返回；
  不能用 ``with ThreadPoolExecutor(...)``：``__exit__`` 会 ``shutdown(wait=True)`` 等那个卡死的线程，
  超时就白设了；所以 ``finally`` 里 ``shutdown(wait=False)`` 放弃等待。
"""

from __future__ import annotations

import time
from abc import ABC, abstractmethod
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, ValidationError

from core.logging_setup import logger

Permission = Literal["L1", "L2", "L3"]

DEFAULT_MESSAGE_LIMIT = 2000

__all__ = ["BaseTool", "ToolResult", "Permission", "clip", "DEFAULT_MESSAGE_LIMIT"]


def clip(text: str, limit: int = DEFAULT_MESSAGE_LIMIT) -> str:
    """超长文本头尾各留一半，中间用一行说明被截掉了多少字。"""
    if limit <= 0 or len(text) <= limit:
        return text
    head = limit // 2
    tail = limit - head
    cut = len(text) - limit
    return f"{text[:head]}\n...[已截断 {cut} 字]...\n{text[-tail:]}"


@dataclass
class ToolResult:
    """一次工具执行的结果。ok=False 时 error 写清「哪里错 + 怎么办」。"""

    ok: bool
    output: str = ""
    error: str = ""
    elapsed: float = 0.0
    artifacts: list[str] = field(default_factory=list)

    def to_message(self, limit: int = DEFAULT_MESSAGE_LIMIT) -> str:
        """转成回填给模型的文本（即 role=tool 那条消息的 content）。"""
        if self.ok:
            text = self.output if self.output.strip() else "(工具执行成功，无文本输出)"
        else:
            text = f"[工具执行失败] {self.error or '未知错误'}"
        return clip(text, limit)


def _format_validation_error(err: ValidationError) -> str:
    parts: list[str] = []
    for item in err.errors():
        loc = ".".join(str(x) for x in item.get("loc", ())) or "(整体)"
        parts.append(f"{loc}: {item.get('msg', '')}")
    return "；".join(parts) or str(err)


class BaseTool(ABC):
    """所有工具的基类。子类只需声明类属性并实现 run()。"""

    name: str = ""
    description: str = ""
    args_schema: type[BaseModel]
    permission: Permission = "L1"   # L1 只读 / L2 可撤销写 / L3 不可逆
    timeout: float = 10.0           # 秒

    @property
    def requires_confirmation(self) -> bool:
        """唯一的确认来源：权限为 L3 就必须先经用户确认。"""
        return self.permission == "L3"

    @abstractmethod
    def run(self, **kwargs: Any) -> ToolResult:
        """同步执行。入参已通过 args_schema 校验；不要自己处理超时/异常（safe_run 统一兜底）。"""
        raise NotImplementedError

    def to_schema(self) -> dict[str, Any]:
        """导出 OpenAI function-calling 的 tools 条目。"""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.args_schema.model_json_schema(),
            },
        }

    def safe_run(self, args: dict[str, Any] | None) -> ToolResult:
        """对外唯一入口：参数校验 → 强制超时 → 异常包装 → 计时。永不抛异常。"""
        started = time.perf_counter()

        if args is None:
            args = {}
        if not isinstance(args, dict):
            return self._fail(
                f"参数必须是 JSON 对象（dict），收到 {type(args).__name__}。请按 schema 传参数。",
                started,
            )

        try:
            parsed = self.args_schema.model_validate(args)
        except ValidationError as err:
            return self._fail(
                f"参数校验失败：{_format_validation_error(err)}。请修正参数后重试。", started
            )
        except Exception as err:  # 极少见：schema 自身写坏了
            logger.exception(f"[tool:{self.name}] 参数校验异常")
            return self._fail(f"参数校验异常：{type(err).__name__}: {err}", started)

        pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"tool-{self.name}")
        future = pool.submit(self.run, **parsed.model_dump())
        try:
            done, _ = wait({future}, timeout=self.timeout)
            if not done:
                return self._fail(
                    f"超时（>{self.timeout:g}s），已放弃等待。请缩小查询范围、简化参数，或换一种方式。",
                    started,
                )
            try:
                result = future.result()
            except Exception as err:
                logger.exception(f"[tool:{self.name}] run() 未捕获异常")
                return self._fail(
                    f"工具内部异常：{type(err).__name__}: {err}。可换一种方式重试，或直接告知用户失败原因。",
                    started,
                )
        finally:
            # 不能 wait=True：超时后线程杀不掉，等待它就等于没设超时
            pool.shutdown(wait=False, cancel_futures=True)

        if not isinstance(result, ToolResult):
            return self._fail(
                f"工具返回值类型错误：期望 ToolResult，收到 {type(result).__name__}。", started
            )
        result.elapsed = round(time.perf_counter() - started, 3)
        return result

    def _fail(self, error: str, started: float) -> ToolResult:
        return ToolResult(ok=False, error=error, elapsed=round(time.perf_counter() - started, 3))