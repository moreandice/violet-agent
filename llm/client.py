"""统一的大模型客户端：封装 Chat Completions（火山方舟 Ark / 任意 OpenAI 兼容网关）。

对应指导书 3.5 与第 2 周 · 里程碑 M2。``AgentLoop`` 只认一个鸭子类型::

    chat(messages, tools=None) -> {"content", "tool_calls", "finish_reason", "usage"}

离线测试塞 ``eval.mock_llm.ScriptedLLM``，上线塞本模块的 ``LLMClient``，循环代码一行不改。

这一层解决什么
--------------
- **换模型只改一处**：key / url / model / 温度 / 上限都在 ``config.env``，工具与循环里不出现 HTTP；
- **超时与重试**：连接 10s、读 60s；超时 / 连接错误 / 5xx / 429 **重试 1 次**，仍失败抛 ``LLMClientError``；
- **契约归一**：网关返回的 ``content: null``、缺 ``id`` 的 tool_call、dict 形式的 ``arguments``、
  缺字段的 ``usage`` 都在这里修成统一形状，``agent/loop.py`` 不用到处写「但是」；
- **不泄密**：key 只出现在请求头里；日志、异常信息、返回体片段都不带 key。

设计要点（面试可讲）
--------------------
- 用 ``requests.Session`` 而不是每次 ``requests.post``：连接复用（HTTP keep-alive），多轮任务省掉重复握手；
- 重试是**白名单**：只有「换个时间再试可能就好了」的错才重试——超时、连接失败、5xx、408、429。
  4xx（401 key 错 / 400 报文错 / 404 地址错）重试一万次也一样，立刻抛；
- 重试用**同一个 payload**（请求体只序列化一次），并退避 ``retry_backoff`` 秒，不紧贴着打网关；
- ``tools`` 为空（``None`` 或 ``[]``）时**整个字段都不传**：有的网关见 ``tools: []`` 直接 400；
- ``finish_reason`` 必须带出来：``length`` 意味着输出被截断，``loop`` 会据此在解析错误的提示里加一句「被截断」；
- ``usage`` 必须带出来：trace 要记 token 成本，评测要算平均消耗；
- ``tool_call.function.arguments`` **原样透传字符串**，不在这里 ``json.loads``：解析 + 报错话术是 loop 的
  ``_parse_arguments`` 的事（它要把错误回填给模型让它改），这里替它解析反而丢了原文。

用法::

    from llm.client import LLMClient
    client = LLMClient.from_config()                      # 读 config.env
    resp = client.chat(messages, tools=registry.schemas() or None)

验收探针（两条消息：纯文本 + 带 tools）::

    .\\.venv\\Scripts\\python.exe -m llm.client
"""

from __future__ import annotations

import copy
import itertools
import json
import os
import time
from typing import Any, Callable, Mapping, Sequence

import requests

import app_config
from core.logging_setup import logger

__all__ = [
    "LLMClient",
    "LLMClientError",
    "LLMConfigError",
    "LLMNetworkError",
    "LLMHTTPError",
    "LLMResponseError",
    "DEFAULT_API_URL",
    "RETRYABLE_STATUS",
]

DEFAULT_API_URL = "https://ark.cn-beijing.volces.com/api/v3/chat/completions"
#: 除 5xx 之外还值得再试一次的状态码：408 请求超时、429 被限流
RETRYABLE_STATUS = frozenset({408, 429})
#: 报错信息里带多少字的响应体片段（够定位，又不至于刷屏 / 泄露整页 HTML）
_SNIPPET_LIMIT = 200


# ------------------------------------------------------------------ 异常家族


class LLMClientError(RuntimeError):
    """客户端所有错误的基类。``AgentLoop.run`` 捕到它就回填「模型调用失败，请稍后重试。」"""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class LLMConfigError(LLMClientError):
    """配置不完整：key 没填 / 还是占位符 ``?`` / 模型名为空。"""


class LLMNetworkError(LLMClientError):
    """连不上 / 超时（已经重试过仍失败）。"""


class LLMHTTPError(LLMClientError):
    """网关返回了 4xx / 5xx（重试后仍失败），或 200 里包了个 ``error`` 对象。"""


class LLMResponseError(LLMClientError):
    """响应不是合法 JSON，或缺了 ``choices[0].message`` 这类必需结构。"""


# ------------------------------------------------------------------ 小工具


def _snippet(resp: Any) -> str:
    """响应体前 200 个字符（压成一行）；空响应体给个占位，别让报错看起来像没头没尾。"""
    try:
        text = getattr(resp, "text", "") or ""
    except Exception:  # 极端情况：流式响应 / 没解码的响应，读 text 会抛
        text = ""
    text = " ".join(str(text).split())[:_SNIPPET_LIMIT]
    return text or "（空响应体）"


def _normalize_content(raw: Any) -> str:
    """把 ``message.content`` 归一成字符串。

    - ``None`` → ""（模型只调工具不答话时很常见）；
    - 字符串 → 原样；
    - 分段数组（多模态 / 个别网关会把回答回成 ``[{"type": "text", "text": "..."}]``）→ 把 text 拼起来，
      而不是 ``str(list)`` 把 Python 的括号引号原样甩给界面。
    """
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw
    if isinstance(raw, (list, tuple)):
        parts: list[str] = []
        for item in raw:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, Mapping) and isinstance(item.get("text"), str):
                parts.append(item["text"])
        return "".join(parts)
    return str(raw)


def _normalize_usage(raw: Any) -> dict[str, int]:
    """把 usage 归一成三个整数键；网关缺字段补 0，缺 total 就用 prompt+completion 算。"""
    keys = ("prompt_tokens", "completion_tokens", "total_tokens")
    usage = {key: 0 for key in keys}
    if isinstance(raw, Mapping):
        for key in keys:
            value = raw.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                usage[key] = int(value)
    if not usage["total_tokens"]:
        usage["total_tokens"] = usage["prompt_tokens"] + usage["completion_tokens"]
    return usage


class LLMClient:
    """Chat Completions 客户端。**无跨请求状态**（除了一个自增 id 计数器），可在工作线程里一直复用。"""

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        api_url: str = DEFAULT_API_URL,
        temperature: float | None = 0.3,
        max_tokens: int | None = 1500,
        connect_timeout: float = 10.0,
        read_timeout: float = 60.0,
        max_retries: int = 1,
        retry_backoff: float = 0.8,
        session: Any | None = None,
        sleep: Callable[[float], None] | None = None,
    ) -> None:
        """
        Args:
            api_key: ``ARK_API_KEY``；空 / 占位符 ``?`` → ``LLMConfigError``（fail fast，不等第一次请求才 401）。
            model: ``LLM_MODEL_NAME``（方舟的接入点 id 或模型名）。
            api_url: Chat Completions 完整地址。
            temperature: 开发 0.3；**正式评测固定 0**（可复现）；传 ``None`` 则整个字段不传（用网关默认）。
            max_tokens: 单次回答上限；``None`` 则不传。太小会把 arguments JSON 拦腰截断（本项目踩过 150 的坑）。
            connect_timeout / read_timeout: 分别对应 requests 的 ``(连接, 读)`` 超时。
            max_retries: 可重试错误的额外尝试次数，默认 1（总共最多 2 次请求）。
            retry_backoff: 重试前等几秒。
            session: 注入 ``requests.Session`` 的替身（测试用）；不传就自己 new 一个。
            sleep: 注入 ``time.sleep`` 的替身（测试用，别真睡）。
        """
        key = str(api_key or "").strip()
        if not key or key == "?":
            raise LLMConfigError("ARK_API_KEY 未配置：请在 config.env 里填好 key（不要把 key 提交到 git）。")
        name = str(model or "").strip()
        if not name:
            raise LLMConfigError("LLM_MODEL_NAME 未配置：请在 config.env 里填好模型名 / 接入点 id。")
        if not isinstance(max_retries, int) or isinstance(max_retries, bool) or max_retries < 0:
            raise ValueError(f"max_retries 必须是非负整数，收到 {max_retries!r}")
        if connect_timeout <= 0 or read_timeout <= 0:
            raise ValueError(f"超时必须为正数，收到 connect={connect_timeout!r} read={read_timeout!r}")

        self.api_key = key
        self.model = name
        self.api_url = str(api_url or "").strip() or DEFAULT_API_URL
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.timeout: tuple[float, float] = (float(connect_timeout), float(read_timeout))
        self.max_retries = max_retries
        self.retry_backoff = float(retry_backoff)

        self._session = session if session is not None else requests.Session()
        self._sleep = sleep if sleep is not None else time.sleep
        #: 网关没给 tool_call.id 时的兜底：自增、跨回合不重复，保证 assistant 的 tool_calls 与回填的 tool 能对上
        self._auto_id = itertools.count(1)

    # ------------------------------------------------------------ 配置入口

    @classmethod
    def from_config(cls, **overrides: Any) -> "LLMClient":
        """从 ``config.env``（经 ``app_config`` 读取）构造；``overrides`` 里非 None 的项覆盖配置。

        典型用法：``LLMClient.from_config()``；评测时：``LLMClient.from_config(temperature=0.0)``。
        """
        settings: dict[str, Any] = {
            "api_key": app_config.LLM_API_KEY,
            "api_url": app_config.LLM_API_URL,
            "model": app_config.LLM_MODEL_NAME,
            "temperature": app_config.LLM_TEMPERATURE,
            "max_tokens": app_config.LLM_MAX_TOKENS,
            "read_timeout": app_config.LLM_TIMEOUT_SECONDS,
        }
        settings.update({key: value for key, value in overrides.items() if value is not None})
        return cls(**settings)

    # ------------------------------------------------------------ 对外唯一入口

    def chat(
        self,
        messages: Sequence[Mapping[str, Any]],
        tools: Sequence[Mapping[str, Any]] | None = None,
        *,
        tool_choice: str | None = None,
    ) -> dict[str, Any]:
        """发一轮 Chat Completions，返回归一后的响应。

        Returns:
            ``{"content": str, "tool_calls": list[dict], "finish_reason": str, "usage": {...}}``
            （若网关给了 ``reasoning_content``，额外多一个同名键，见 ``_parse_response``）。
        Raises:
            LLMClientError 的各子类：配置 / 网络 / HTTP / 响应结构问题；``AgentLoop.run`` 会接住。
        """
        started = time.perf_counter()
        payload = self._build_payload(messages, tools, tool_choice)
        data = self._post_with_retry(payload)
        result = self._parse_response(data)
        logger.info(
            f"[LLM] ok {time.perf_counter() - started:.2f}s model={self.model} "
            f"finish={result['finish_reason'] or '?'} tool_calls={len(result['tool_calls'])} "
            f"tokens={result['usage'].get('total_tokens', 0)}"
        )
        return result

    # ------------------------------------------------------------ 拼请求

    def _headers(self) -> dict[str, str]:
        return {"Content-Type": "application/json", "Authorization": f"Bearer {self.api_key}"}

    def _build_payload(
        self,
        messages: Sequence[Mapping[str, Any]],
        tools: Sequence[Mapping[str, Any]] | None,
        tool_choice: str | None,
    ) -> dict[str, Any]:
        """拼请求体。``messages`` 深拷贝：重试复用同一份，调用方之后改列表也不影响这轮请求。"""
        if not messages:
            raise ValueError("messages 不能为空：至少要有 user 消息")
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": copy.deepcopy(list(messages)),
        }
        if self.temperature is not None:
            payload["temperature"] = self.temperature
        if self.max_tokens is not None:
            payload["max_tokens"] = self.max_tokens
        if tools:  # None / [] 都不传：有的网关见 tools: [] 直接 400
            payload["tools"] = copy.deepcopy(list(tools))
            payload["tool_choice"] = tool_choice or "auto"
        return payload

    # ------------------------------------------------------------ 发送 + 重试

    def _post_with_retry(self, payload: dict[str, Any]) -> Any:
        """POST 一次；可重试错误（超时 / 连接失败 / 5xx / 408 / 429）最多再试 ``max_retries`` 次。"""
        total_attempts = 1 + self.max_retries
        last_error: LLMClientError | None = None

        for attempt in range(1, total_attempts + 1):
            tail = f"第 {attempt}/{total_attempts} 次"
            try:
                resp = self._session.post(
                    self.api_url, headers=self._headers(), json=payload, timeout=self.timeout
                )
            except (requests.Timeout, requests.ConnectionError) as err:
                last_error = LLMNetworkError(f"网络失败（{tail}）：{type(err).__name__}: {err}")
            except requests.RequestException as err:  # 其它 requests 异常（地址非法等）：重试没意义
                raise LLMNetworkError(f"请求异常：{type(err).__name__}: {err}") from err
            else:
                status = int(getattr(resp, "status_code", 0) or 0)
                if status < 400:
                    return self._parse_json(resp)
                snippet = _snippet(resp)
                retryable = status >= 500 or status in RETRYABLE_STATUS
                if not retryable:
                    raise LLMHTTPError(f"HTTP {status}：{snippet}", status_code=status)
                if attempt >= total_attempts:
                    raise LLMHTTPError(
                        f"HTTP {status}（重试 {self.max_retries} 次后仍失败）：{snippet}", status_code=status
                    )
                last_error = LLMHTTPError(f"HTTP {status}（{tail}）：{snippet}", status_code=status)

            if attempt < total_attempts:  # 最后一次失败不睡，直接让循环末尾抛出
                logger.warning(f"[LLM] {last_error}；{self.retry_backoff:.1f}s 后重试")
                self._sleep(self.retry_backoff)

        # 只有「最后一次尝试也失败」才会走到这（循环里最后一次失败是直接 raise 的，这里是兜底）
        raise last_error if last_error is not None else LLMNetworkError("未知错误：重试循环意外结束")

    @staticmethod
    def _parse_json(resp: Any) -> Any:
        try:
            return resp.json()
        except ValueError as err:  # 网关偶尔吐 HTML（502 页 / 网关限流页）
            raise LLMResponseError(f"响应不是合法 JSON：{_snippet(resp)}") from err

    # ------------------------------------------------------------ 归一响应

    def _parse_response(self, data: Any) -> dict[str, Any]:
        """把网关的原始返回体归一成 ``AgentLoop`` 认识的四个键（+ 可选 reasoning_content）。"""
        if not isinstance(data, Mapping):
            raise LLMResponseError(f"返回体不是 JSON 对象，收到 {type(data).__name__}")

        choices = data.get("choices")
        if data.get("error") and not choices:  # 有的网关 200 里包了个 error 对象
            error = data["error"]
            message = error.get("message") if isinstance(error, Mapping) else str(error)
            raise LLMHTTPError(f"网关返回 error：{message}")

        if not isinstance(choices, list) or not choices:
            raise LLMResponseError(f"返回体缺少 choices（或为空）：{self._dump(data)}")
        choice = choices[0]
        if not isinstance(choice, Mapping):
            raise LLMResponseError(f"choices[0] 不是对象，收到 {type(choice).__name__}")

        message = choice.get("message")
        if not isinstance(message, Mapping):
            raise LLMResponseError(f"choices[0].message 缺失或不是对象：{self._dump(data)}")

        content = _normalize_content(message.get("content"))

        result: dict[str, Any] = {
            "content": content,
            "tool_calls": self._normalize_tool_calls(message.get("tool_calls")),
            "finish_reason": str(choice.get("finish_reason") or ""),
            "usage": _normalize_usage(data.get("usage")),
        }
        # 思考型模型可能给 reasoning_content：带出来供 trace / 排查用；
        # 是否要把它原样回传到下一轮 assistant 消息，按网关实测结果再决定（指导书 3.5 的待验证点）。
        reasoning = message.get("reasoning_content")
        if isinstance(reasoning, str) and reasoning:
            result["reasoning_content"] = reasoning
        return result

    def _normalize_tool_calls(self, raw: Any) -> list[dict[str, Any]]:
        """归一 ``tool_calls``：补齐 type / id，arguments 统一成字符串；结构不对就抛 ``LLMResponseError``。"""
        if not raw:
            return []
        if not isinstance(raw, (list, tuple)):
            raise LLMResponseError(f"message.tool_calls 应为列表，收到 {type(raw).__name__}")

        calls: list[dict[str, Any]] = []
        for index, item in enumerate(raw, start=1):
            if not isinstance(item, Mapping):
                raise LLMResponseError(f"tool_calls[{index - 1}] 不是对象，收到 {type(item).__name__}")
            function = item.get("function")
            if not isinstance(function, Mapping):
                raise LLMResponseError(f"tool_calls[{index - 1}] 缺少 function 对象")
            name = function.get("name")
            if not isinstance(name, str) or not name.strip():
                raise LLMResponseError(f"tool_calls[{index - 1}] 缺少 function.name")

            arguments = function.get("arguments")
            if arguments is None:
                arguments_text = ""  # 无参工具在协议里常给空串 / null → loop 解析成 {}
            elif isinstance(arguments, str):
                arguments_text = arguments  # 原样透传：坏 JSON 由 loop 报错并回填给模型改
            else:
                arguments_text = json.dumps(arguments, ensure_ascii=False)  # 个别网关直接给对象

            call_id = item.get("id")
            if not isinstance(call_id, str) or not call_id.strip():
                call_id = f"call_auto_{next(self._auto_id)}"  # 缺 id → 自己补一个，回填才对得上
            calls.append(
                {
                    "id": call_id,
                    "type": str(item.get("type") or "function"),
                    "function": {"name": name, "arguments": arguments_text},
                }
            )
        return calls

    @staticmethod
    def _dump(data: Any) -> str:
        try:
            text = json.dumps(data, ensure_ascii=False)
        except (TypeError, ValueError):
            text = str(data)
        return text[:300]


# ------------------------------------------------------------------ 验收探针


def probe(client: LLMClient | None = None) -> bool:
    """第 2 周验收入口：不碰 UI，两条消息验证 key / 模型 / 网络 / tool_calls 四件事。

    1) 纯文本：能拿到 content / finish_reason / usage；
    2) 带 tools（真实的 12 个内置工具）问「襄阳天气」：模型应当吐 ``get_weather`` 的 tool_calls
       ——**只验证模型会不会要工具，不真的执行工具**。

    用法：``.\\.venv\\Scripts\\python.exe -m llm.client``（退出码 0 = 两项都通）
    """
    try:
        client = client or LLMClient.from_config()
    except LLMConfigError as err:
        logger.error(f"[probe] 配置不完整：{err}")
        return False

    try:
        plain = client.chat([{"role": "user", "content": "用一句话（不超过 20 字）确认你在线。"}])
    except LLMClientError as err:
        logger.error(f"[probe] 纯文本调用失败：{err}")
        return False
    logger.info(
        f"[probe] 纯文本 OK：finish={plain['finish_reason']} tokens={plain['usage']['total_tokens']} "
        f"content={plain['content'][:40]!r}"
    )

    from tools.impl import build_registry

    registry = build_registry()
    try:
        resp = client.chat(
            [{"role": "user", "content": "襄阳今天天气怎么样，需要带伞吗？"}],
            tools=registry.schemas(),
        )
    except LLMClientError as err:
        logger.error(f"[probe] 带 tools 调用失败：{err}")
        return False

    names = [call["function"]["name"] for call in resp["tool_calls"]]
    logger.info(
        f"[probe] 带 tools OK：finish={resp['finish_reason']} "
        f"tool_calls={names or '（模型没调工具，直接回答了：' + resp['content'][:40] + '）'}"
    )
    if resp["usage"]:
        logger.info(f"[probe] usage={resp['usage']}")
    return True


if __name__ == "__main__":
    from core.logging_setup import setup_logging

    setup_logging()  # 单独跑探针也要落 data/logs/，方便对照
    raise SystemExit(0 if probe() else 1)