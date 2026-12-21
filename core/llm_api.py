"""第 0 周的模型调用最小闭环（来自原 core/llm_api.py）。

这一版只保证"传一句人话，拿一句人话"，让窗口先跑起来。
第 2 周它会被 llm/client.py 取代，届时才需要：tool_calls 解析与回填、
usage 统计、流式回调、超时重试。现在不写，是为了让第一次改动有对照。
"""

from __future__ import annotations

import json
import os
import time

import requests
from dotenv import load_dotenv

from core.logging_setup import logger
from crawler import search

load_dotenv(
    os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config.env")
)


def _env(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip().strip('"')


API_KEY = _env("ARK_API_KEY")
API_URL = _env("API_URL", "https://ark.cn-beijing.volces.com/api/v3/chat/completions")
MODEL_NAME = _env("LLM_MODEL_NAME")
TEMPERATURE = float(_env("TEMPERATURE", "0.3"))
MAX_TOKENS = int(_env("MAX_TOKENS", "1500"))
LLM_TIMEOUT = float(_env("LLM_TIMEOUT", "45"))

HEADERS = {
    "Content-Type": "application/json",
    "Authorization": f"Bearer {API_KEY}",
}

# 历史超过这么多轮就砍掉最旧的；第 3 周交给 memory/short_term.py 按 token 预算裁剪
HISTORY_TURNS = 8
# 外部资讯注入后的用户消息上限，防止把上下文吃满
RAW_PROMPT_LIMIT = 1600


def llm(user_input: str, system_prompt: str, history: list | None = None) -> tuple[str, list]:
    """同步调用一次模型，返回 (回答, 更新后的历史)。"""
    if history is None:
        history = []
    if len(history) > HISTORY_TURNS:
        history = history[-HISTORY_TURNS:]

    # 原实现把 search() 调了两次（先判断再取值），这里只调一次
    fresh = search(user_input)
    if fresh.startswith("无时效性实时资讯"):
        full_user_msg = user_input
    else:
        full_user_msg = f"""
用户提问：{user_input}
---实时网络资讯---
{fresh}
回答要求：以薇尔莉特温柔、文雅、细腻的语气回复，优先参考上方资料，资料不足依靠自身知识正常回答。
""".strip()[:RAW_PROMPT_LIMIT]

    messages = [{"role": "system", "content": system_prompt}]
    messages.extend(history)
    messages.append({"role": "user", "content": full_user_msg})

    payload = {
        "model": MODEL_NAME,
        "messages": messages,
        "temperature": TEMPERATURE,
        "max_tokens": MAX_TOKENS,
    }

    started = time.perf_counter()
    try:
        response = requests.post(
            url=API_URL,
            headers=HEADERS,
            json=payload,
            timeout=LLM_TIMEOUT,
        )
        response.raise_for_status()
        result = response.json()
        answer = result["choices"][0]["message"]["content"]

        usage = result.get("usage") or {}
        logger.info(
            f"[LLM] ok {time.perf_counter() - started:.2f}s "
            f"model={MODEL_NAME} tokens={usage.get('total_tokens', '?')} "
            f"prompt={len(full_user_msg)}"
        )

        history.append({"role": "user", "content": user_input})
        history.append({"role": "assistant", "content": answer})
    except Exception as err:  # 网络、鉴权、限流、返回体结构变化都走这里
        logger.error(f"[LLM] 调用失败: {err}")
        if isinstance(err, requests.HTTPError) and err.response is not None:
            logger.debug(f"[LLM] 响应体: {err.response.text[:500]}")
        return f"API调用失败:{err}", history

    return answer, history


def probe() -> bool:
    """第 0 周验收入口：不碰 UI，直接确认 key / 模型名 / 网络这三件事都通。

    用法：python -m core.llm_api
    """
    if not API_KEY or API_KEY == "?":
        logger.error("ARK_API_KEY 未配置，请先填 config.env")
        return False
    answer, _ = llm("用一句话确认你在线", "你是一个测试助手，回答不超过 20 字。")
    if answer.startswith("API调用失败"):
        logger.error(f"探针失败：{answer}")
        return False
    logger.info(f"探针通过：{answer}")
    return True


if __name__ == "__main__":
    from core.logging_setup import setup_logging

    setup_logging()  # 单独跑探针时也要落文件，方便对照 data/logs/
    raise SystemExit(0 if probe() else 1)