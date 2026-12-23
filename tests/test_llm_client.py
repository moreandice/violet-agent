"""llm/client.py 的离线测试（零网络、零 API Key）。

做法：给 ``LLMClient`` 注入一个 ``FakeSession``（带 ``.post`` 的替身）当传输层，
它按顺序「放回」我们写好的响应或抛出指定异常——就像 ``ScriptedLLM`` 给循环放剧本一样，
只不过这次剧本是「网关这一轮回什么 HTTP」。

覆盖：
- 请求体契约：tools 为空不传 / 非空才带 tool_choice / 超时元组 (10, 60) / Bearer 头 / messages 深拷贝；
- 响应归一：content=None、finish_reason 缺失、usage 缺字段、tool_calls 补 id / 补 type / arguments 原样透传；
- 重试白名单：超时 / 连接错 / 5xx / 408 / 429 重试 1 次；400 / 401 / 404 立刻抛、不重试；
- 失败要会说话：非 JSON 响应体、200 里包 error、缺 choices、缺 message、tool_calls 结构不对；
- 配置：key 为空 / 占位符 ? → LLMConfigError；from_config 读 app_config；key 不进报错信息；
- 端到端：真 ``LLMClient`` + ``FakeSession`` 驱动 ``AgentLoop`` 跑完一次「调工具 → 给答复」。
"""

from __future__ import annotations

import copy
import json

import pytest
import requests
from pydantic import BaseModel

from agent.loop import LLM_ERROR_TEXT, AgentLoop
from llm.client import (
    DEFAULT_API_URL,
    LLMClient,
    LLMClientError,
    LLMConfigError,
    LLMHTTPError,
    LLMNetworkError,
    LLMResponseError,
)
from tools.base import BaseTool, ToolResult
from tools.registry import ToolRegistry


# ------------------------------------------------------------------ 传输层替身


class FakeResponse:
    """够 LLMClient 用的最小响应：status_code / text / json()。"""

    def __init__(self, status_code: int = 200, json_data=None, text: str | None = None) -> None:
        self.status_code = status_code
        self._json_data = json_data
        if text is None:
            text = "" if json_data is None else json.dumps(json_data, ensure_ascii=False)
        self.text = text

    def json(self):
        if self._json_data is _NO_JSON:
            raise ValueError("response is not json")
        return copy.deepcopy(self._json_data)


class _NoJson:
    pass


_NO_JSON = _NoJson()


class FakeSession:
    """按顺序放回「响应或异常」；记下每次 post 的入参，供断言。"""

    def __init__(self, *outcomes) -> None:
        self.outcomes = list(outcomes)
        self.calls: list[dict] = []

    def post(self, url, headers=None, json=None, timeout=None):  # noqa: A002 - 模仿 requests 的参数名
        self.calls.append({"url": url, "headers": dict(headers or {}), "json": copy.deepcopy(json), "timeout": timeout})
        if not self.outcomes:
            raise AssertionError(f"FakeSession 没剧本了，却收到第 {len(self.calls)} 次请求")
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def make_client(*outcomes, **overrides):
    """造一个注入 FakeSession 的客户端，返回 (client, session, slept)。"""
    session = FakeSession(*outcomes)
    slept: list[float] = []
    kwargs = dict(
        api_key="test-key",
        model="test-model",
        api_url="http://fake.local/chat",
        session=session,
        sleep=slept.append,
    )
    kwargs.update(overrides)
    return LLMClient(**kwargs), session, slept


def completion(
    content="",
    tool_calls=None,
    finish_reason="stop",
    usage=None,
    **message_extra,
):
    """造一个 OpenAI 风格的 200 返回体。"""
    message = {"role": "assistant", "content": content}
    if tool_calls is not None:
        message["tool_calls"] = tool_calls
    message.update(message_extra)
    data = {"choices": [{"index": 0, "message": message, "finish_reason": finish_reason}]}
    if usage is not None:
        data["usage"] = usage
    return data


def ok(data) -> FakeResponse:
    return FakeResponse(200, data)


MESSAGES = [{"role": "user", "content": "你好"}]
TOOLS = [
    {
        "type": "function",
        "function": {"name": "echo", "description": "回显", "parameters": {"type": "object", "properties": {}}},
    }
]


# ================================================================== 1. 请求体契约


def test_plain_text_chat_returns_the_four_key_contract():
    data = completion(
        content="我在线。",
        finish_reason="stop",
        usage={"prompt_tokens": 9, "completion_tokens": 4, "total_tokens": 13},
    )
    client, session, slept = make_client(ok(data))

    resp = client.chat(MESSAGES)

    assert resp == {
        "content": "我在线。",
        "tool_calls": [],
        "finish_reason": "stop",
        "usage": {"prompt_tokens": 9, "completion_tokens": 4, "total_tokens": 13},
    }
    assert slept == [] and len(session.calls) == 1


def test_payload_has_model_messages_temperature_and_max_tokens():
    client, session, _ = make_client(ok(completion(content="ok")))
    client.chat(MESSAGES)

    sent = session.calls[0]["json"]
    assert sent["model"] == "test-model"
    assert sent["messages"] == [{"role": "user", "content": "你好"}]
    assert sent["temperature"] == 0.3
    assert sent["max_tokens"] == 1500
    assert "stream" not in sent and "tool_choice" not in sent


def test_tools_none_or_empty_are_not_sent_at_all():
    for tools in (None, []):
        client, session, _ = make_client(ok(completion(content="ok")))
        client.chat(MESSAGES, tools=tools)
        sent = session.calls[0]["json"]
        assert "tools" not in sent, f"tools={tools!r} 不应该出现在请求体里"
        assert "tool_choice" not in sent


def test_tools_present_are_sent_with_tool_choice_auto():
    client, session, _ = make_client(ok(completion(content="ok")))
    client.chat(MESSAGES, tools=TOOLS)

    sent = session.calls[0]["json"]
    assert sent["tools"] == TOOLS
    assert sent["tool_choice"] == "auto"


def test_tool_choice_can_be_overridden():
    client, session, _ = make_client(ok(completion(content="ok")))
    client.chat(MESSAGES, tools=TOOLS, tool_choice="required")
    assert session.calls[0]["json"]["tool_choice"] == "required"


def test_temperature_or_max_tokens_none_omits_the_field():
    client, session, _ = make_client(ok(completion(content="ok")), temperature=0.0, max_tokens=None)
    client.chat(MESSAGES)
    sent = session.calls[0]["json"]
    assert sent["temperature"] == 0.0  # 0.0 是合法取值，不能被当成「没填」吞掉
    assert "max_tokens" not in sent


def test_headers_carry_bearer_token_and_json_content_type():
    client, session, _ = make_client(ok(completion(content="ok")))
    client.chat(MESSAGES)

    call = session.calls[0]
    assert call["url"] == "http://fake.local/chat"
    assert call["headers"]["Authorization"] == "Bearer test-key"
    assert call["headers"]["Content-Type"] == "application/json"


def test_default_timeouts_are_connect_10_read_60():
    client, session, _ = make_client(ok(completion(content="ok")))
    client.chat(MESSAGES)
    assert session.calls[0]["timeout"] == (10.0, 60.0)


def test_timeouts_can_be_configured():
    client, session, _ = make_client(ok(completion(content="ok")), connect_timeout=3, read_timeout=20)
    client.chat(MESSAGES)
    assert session.calls[0]["timeout"] == (3.0, 20.0)


def test_messages_are_deep_copied_before_sending():
    client, session, _ = make_client(ok(completion(content="ok")))
    messages = [{"role": "user", "content": "原始"}]
    client.chat(messages)
    messages[0]["content"] = "事后改的"
    assert session.calls[0]["json"]["messages"] == [{"role": "user", "content": "原始"}]


def test_empty_messages_raise_value_error_before_any_network():
    client, session, _ = make_client(ok(completion(content="ok")))
    with pytest.raises(ValueError):
        client.chat([])
    assert session.calls == []


def test_model_is_exposed_as_attribute_for_the_loop():
    client, _, _ = make_client(ok(completion(content="ok")))
    assert client.model == "test-model"


# ================================================================== 2. 响应归一


def test_null_content_becomes_empty_string_and_missing_finish_reason_becomes_blank():
    data = {"choices": [{"message": {"role": "assistant", "content": None}}]}
    client, _, _ = make_client(ok(data))

    resp = client.chat(MESSAGES)

    assert resp["content"] == ""
    assert resp["finish_reason"] == ""
    assert resp["tool_calls"] == []
    assert resp["usage"] == {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}


def test_usage_missing_total_is_computed_from_prompt_and_completion():
    client, _, _ = make_client(ok(completion(content="ok", usage={"prompt_tokens": 12, "completion_tokens": 8})))
    assert client.chat(MESSAGES)["usage"] == {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20}


def test_usage_with_string_values_falls_back_to_zero():
    data = completion(content="ok", usage={"prompt_tokens": "12", "total_tokens": None})
    client, _, _ = make_client(ok(data))
    assert client.chat(MESSAGES)["usage"] == {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}


def test_tool_calls_are_normalized_and_arguments_travel_verbatim():
    raw_calls = [
        {"id": "call_1", "type": "function", "function": {"name": "echo", "arguments": '{"text": "hi"}'}},
        {"id": "call_2", "function": {"name": "echo", "arguments": '{"text": "hi'}},  # 坏 JSON：原样透传
        {"id": "call_3", "function": {"name": "echo", "arguments": {"text": "dict"}}},  # 网关给了对象
        {"id": "call_4", "function": {"name": "echo", "arguments": None}},  # 无参
    ]
    client, _, _ = make_client(ok(completion(content=None, tool_calls=raw_calls, finish_reason="tool_calls")))

    resp = client.chat(MESSAGES, tools=TOOLS)

    assert resp["finish_reason"] == "tool_calls"
    assert [c["id"] for c in resp["tool_calls"]] == ["call_1", "call_2", "call_3", "call_4"]
    assert all(c["type"] == "function" for c in resp["tool_calls"])
    assert [c["function"]["arguments"] for c in resp["tool_calls"]] == [
        '{"text": "hi"}',
        '{"text": "hi',
        '{"text": "dict"}',
        "",
    ]
    assert all(c["function"]["name"] == "echo" for c in resp["tool_calls"])


def test_missing_tool_call_id_gets_a_unique_generated_id_across_calls():
    calls = [{"function": {"name": "echo", "arguments": "{}"}}] * 2
    client, _, _ = make_client(
        ok(completion(tool_calls=calls, finish_reason="tool_calls")),
        ok(completion(tool_calls=calls, finish_reason="tool_calls")),
    )

    first = client.chat(MESSAGES, tools=TOOLS)["tool_calls"]
    second = client.chat(MESSAGES, tools=TOOLS)["tool_calls"]

    assert [c["id"] for c in first] == ["call_auto_1", "call_auto_2"]
    assert [c["id"] for c in second] == ["call_auto_3", "call_auto_4"]  # 跨请求也不重号


def test_reasoning_content_is_passed_through_only_when_present():
    client, _, _ = make_client(
        ok(completion(content="a", reasoning_content="我想了想")),
        ok(completion(content="b")),
    )
    assert client.chat(MESSAGES)["reasoning_content"] == "我想了想"
    assert "reasoning_content" not in client.chat(MESSAGES)


# ================================================================== 3. 重试白名单


def test_timeout_is_retried_once_then_succeeds():
    client, session, slept = make_client(requests.Timeout("read timed out"), ok(completion(content="第二次成功")))

    resp = client.chat(MESSAGES)

    assert resp["content"] == "第二次成功"
    assert len(session.calls) == 2 and slept == [0.8]


def test_connection_error_twice_raises_network_error_without_extra_sleep():
    client, session, slept = make_client(
        requests.ConnectionError("dns fail"), requests.ConnectionError("dns fail")
    )

    with pytest.raises(LLMNetworkError) as info:
        client.chat(MESSAGES)

    assert isinstance(info.value, LLMClientError)
    assert "ConnectionError" in str(info.value) and "dns fail" in str(info.value)
    assert len(session.calls) == 2 and slept == [0.8]  # 只睡两次尝试之间的那一次


@pytest.mark.parametrize("status", [500, 502, 503, 504, 429, 408])
def test_retryable_status_is_retried_once_then_succeeds(status):
    client, session, slept = make_client(
        FakeResponse(status, text="upstream is busy"), ok(completion(content="恢复了"))
    )

    assert client.chat(MESSAGES)["content"] == "恢复了"
    assert len(session.calls) == 2 and slept == [0.8]


def test_retry_reuses_the_same_payload():
    client, session, _ = make_client(FakeResponse(503, text="busy"), ok(completion(content="ok")))
    client.chat(MESSAGES, tools=TOOLS)
    assert session.calls[0]["json"] == session.calls[1]["json"]


@pytest.mark.parametrize("status", [500, 429])
def test_retryable_status_twice_raises_http_error_with_status_and_snippet(status):
    client, session, slept = make_client(
        FakeResponse(status, text='{"error": "first"}'), FakeResponse(status, text='{"error": "still bad"}')
    )

    with pytest.raises(LLMHTTPError) as info:
        client.chat(MESSAGES)

    err = info.value
    assert err.status_code == status
    assert "重试 1 次后仍失败" in str(err) and "still bad" in str(err)
    assert len(session.calls) == 2 and slept == [0.8]


@pytest.mark.parametrize("status", [400, 401, 403, 404])
def test_client_errors_are_not_retried(status):
    client, session, slept = make_client(FakeResponse(status, text='{"error": {"message": "bad request"}}'))

    with pytest.raises(LLMHTTPError) as info:
        client.chat(MESSAGES)

    assert info.value.status_code == status
    assert "bad request" in str(info.value)
    assert len(session.calls) == 1 and slept == []  # 立刻放弃


def test_other_requests_exceptions_are_wrapped_and_not_retried():
    client, session, slept = make_client(requests.exceptions.InvalidURL("bad url"))

    with pytest.raises(LLMNetworkError) as info:
        client.chat(MESSAGES)

    assert "InvalidURL" in str(info.value)
    assert len(session.calls) == 1 and slept == []


def test_max_retries_zero_means_single_attempt():
    client, session, slept = make_client(requests.Timeout("t"), max_retries=0)
    with pytest.raises(LLMNetworkError):
        client.chat(MESSAGES)
    assert len(session.calls) == 1 and slept == []


def test_retry_backoff_can_be_configured():
    client, _, slept = make_client(requests.Timeout("t"), ok(completion(content="ok")), retry_backoff=0.01)
    client.chat(MESSAGES)
    assert slept == [0.01]


# ================================================================== 4. 失败要会说话


def test_non_json_body_raises_response_error_with_snippet():
    client, _, _ = make_client(FakeResponse(200, json_data=_NO_JSON, text="<html><body>Gateway Timeout</body></html>"))

    with pytest.raises(LLMResponseError) as info:
        client.chat(MESSAGES)

    assert "不是合法 JSON" in str(info.value) and "Gateway Timeout" in str(info.value)


def test_error_object_inside_200_raises_http_error():
    client, _, _ = make_client(ok({"error": {"message": "quota exceeded", "code": "QuotaExceeded"}}))

    with pytest.raises(LLMHTTPError) as info:
        client.chat(MESSAGES)

    assert "quota exceeded" in str(info.value)


@pytest.mark.parametrize(
    "body",
    [
        [],
        {},
        {"choices": []},
        {"choices": "nope"},
        {"choices": [{"finish_reason": "stop"}]},  # 缺 message
        {"choices": ["not a dict"]},
    ],
)
def test_malformed_bodies_raise_response_error(body):
    client, _, _ = make_client(ok(body))
    with pytest.raises(LLMResponseError):
        client.chat(MESSAGES)


@pytest.mark.parametrize(
    "raw_calls",
    [
        "not a list",
        [1],
        [{"function": "not a dict"}],
        [{"function": {"arguments": "{}"}}],  # 缺 name
        [{"function": {"name": "  ", "arguments": "{}"}}],  # name 是空白
    ],
)
def test_malformed_tool_calls_raise_response_error(raw_calls):
    client, _, _ = make_client(ok(completion(tool_calls=raw_calls, finish_reason="tool_calls")))
    with pytest.raises(LLMResponseError):
        client.chat(MESSAGES, tools=TOOLS)


def test_api_key_never_appears_in_error_messages():
    client, _, _ = make_client(FakeResponse(401, text='{"error": "invalid api key"}'))
    with pytest.raises(LLMHTTPError) as info:
        client.chat(MESSAGES)
    assert "test-key" not in str(info.value)


def test_snippet_is_truncated_to_keep_logs_small():
    body = "x" * 5000
    client, _, _ = make_client(FakeResponse(400, text=body))
    with pytest.raises(LLMHTTPError) as info:
        client.chat(MESSAGES)
    assert len(str(info.value)) < 400


# ================================================================== 5. 配置


@pytest.mark.parametrize("key", ["", "   ", "?", None])
def test_missing_or_placeholder_api_key_raises_config_error(key):
    with pytest.raises(LLMConfigError):
        LLMClient(api_key=key, model="test-model")


@pytest.mark.parametrize("model", ["", "   ", None])
def test_missing_model_raises_config_error(model):
    with pytest.raises(LLMConfigError):
        LLMClient(api_key="test-key", model=model)


def test_invalid_retries_or_timeouts_raise_value_error():
    with pytest.raises(ValueError):
        LLMClient(api_key="k", model="m", max_retries=-1)
    with pytest.raises(ValueError):
        LLMClient(api_key="k", model="m", read_timeout=0)


def test_blank_api_url_falls_back_to_default():
    client = LLMClient(api_key="k", model="m", api_url="  ")
    assert client.api_url == DEFAULT_API_URL


def test_from_config_reads_app_config_and_honours_overrides(monkeypatch):
    import app_config

    monkeypatch.setattr(app_config, "LLM_API_KEY", "env-key")
    monkeypatch.setattr(app_config, "LLM_API_URL", "http://env.local/chat")
    monkeypatch.setattr(app_config, "LLM_MODEL_NAME", "env-model")
    monkeypatch.setattr(app_config, "LLM_TEMPERATURE", 0.3)
    monkeypatch.setattr(app_config, "LLM_MAX_TOKENS", 1500)
    monkeypatch.setattr(app_config, "LLM_TIMEOUT_SECONDS", 45.0)

    client = LLMClient.from_config()
    assert (client.api_key, client.model, client.api_url) == ("env-key", "env-model", "http://env.local/chat")
    assert (client.temperature, client.max_tokens) == (0.3, 1500)
    assert client.timeout == (10.0, 45.0)

    frozen = LLMClient.from_config(temperature=0.0, max_tokens=2000)
    assert (frozen.temperature, frozen.max_tokens) == (0.0, 2000)


# ================================================================== 6. 端到端：真 client + AgentLoop


class EchoArgs(BaseModel):
    text: str = ""


class EchoTool(BaseTool):
    name = "echo"
    description = "测试用回显"
    args_schema = EchoArgs

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def run(self, text: str = "") -> ToolResult:
        self.calls.append({"text": text})
        return ToolResult(ok=True, output=f"echo:{text}")


def _registry_with_echo() -> tuple[ToolRegistry, EchoTool]:
    echo = EchoTool()
    registry = ToolRegistry()
    registry.register(echo)
    return registry, echo


def test_real_client_drives_the_agent_loop_through_a_tool_round_trip():
    first = completion(
        content=None,
        tool_calls=[{"id": "call_x1", "type": "function", "function": {"name": "echo", "arguments": '{"text": "hi"}'}}],
        finish_reason="tool_calls",
        usage={"prompt_tokens": 10, "completion_tokens": 3, "total_tokens": 13},
    )
    second = completion(
        content="结果是 echo:hi",
        finish_reason="stop",
        usage={"prompt_tokens": 20, "completion_tokens": 5, "total_tokens": 25},
    )
    client, session, _ = make_client(ok(first), ok(second))
    registry, echo = _registry_with_echo()

    res = AgentLoop(client, registry).run("跑一下 echo")

    assert res.ok is True and res.answer == "结果是 echo:hi"
    assert res.attempts == 1 and res.model == "test-model"
    assert echo.calls == [{"text": "hi"}]
    assert res.usage == {"prompt_tokens": 30, "completion_tokens": 8, "total_tokens": 38}

    # 第 1 次请求：带 tools；第 2 次请求：带 assistant(tool_calls) + tool(call_x1) 回填
    assert session.calls[0]["json"]["tools"] == registry.schemas()
    msgs = session.calls[1]["json"]["messages"]
    assert [m["role"] for m in msgs] == ["user", "assistant", "tool"]
    assert msgs[1]["tool_calls"][0]["id"] == "call_x1"
    assert msgs[2] == {"role": "tool", "tool_call_id": "call_x1", "content": "echo:hi"}


def test_loop_turns_exhausted_client_retries_into_an_error_answer():
    client, session, _ = make_client(requests.Timeout("t1"), requests.Timeout("t2"))
    registry, echo = _registry_with_echo()

    res = AgentLoop(client, registry).run("这轮模型挂了")

    assert res.ok is False and res.answer == LLM_ERROR_TEXT
    assert "LLMNetworkError" in res.error
    assert res.attempts == 0 and res.trace == []
    assert echo.calls == []
    assert len(session.calls) == 2  # 客户端内部重试了一次，循环层只调了一次 chat