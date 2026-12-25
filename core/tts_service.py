"""GPT-SoVITS 语音服务的"生命周期"工具：探测就绪、等就绪、冷启动窗口。

为什么单独一个模块
------------------
`main.py` 要**抢在** `import core.tts` 之前就把 GPT-SoVITS 拉起来：`core.tts` 里装着
m2m100（418M）的加载逻辑，import 一次实测要 19s，而 GPT-SoVITS 冷启动要 ~34s。
两者必须并行，所以"拉起/探测"这类动作不能依赖任何重量级模块。
本模块只依赖 requests + 标准库，import 是毫秒级。

就绪判据
--------
对 ``GET {TTS_API_URL}/`` 拿到**任意 HTTP 响应**（哪怕 404）就算就绪：
api_v2 没有注册 ``/`` 路由，就绪后返回 404；只要不是连接异常，就说明 uvicorn
已经在监听、四个模型都已加载完。连接被拒（ConnectionError）才是"还没起来"。
"""

from __future__ import annotations

import time

import requests

import app_config

SESSION = requests.Session()


def api_url() -> str:
    """语音服务地址（config.env 的 TTS_API_URL，末尾不留斜杠）。"""
    return (app_config.TTS_API_URL or "").rstrip("/")


def ready_timeout() -> float:
    """冷启动最多愿意等多少秒（config.env 的 TTS_READY_TIMEOUT，默认 120）。"""
    return float(app_config.TTS_READY_TIMEOUT)


def is_ready(timeout: float = 1.0) -> bool:
    """探测一次 9880：有 HTTP 响应就算就绪，连接异常算没就绪。"""
    try:
        SESSION.get(f"{api_url()}/", timeout=timeout)
        return True
    except Exception:
        return False


def wait_until_ready(timeout: float, interval: float = 0.5) -> bool:
    """轮询直到就绪，最多等 timeout 秒；返回是否等到了。"""
    deadline = time.monotonic() + max(0.0, float(timeout))
    while True:
        if is_ready():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(max(0.01, interval))


# ------------------------------------------------------------ 冷启动窗口

_STARTED_AT: float | None = None


def mark_started() -> None:
    """main.py 刚把服务拉起来时调用：从现在开始算"还在冷启动"。"""
    global _STARTED_AT
    _STARTED_AT = time.monotonic()


def clear_started() -> None:
    """清掉冷启动标记（测试用，也让"手动起的服务"不被当成冷启动）。"""
    global _STARTED_AT
    _STARTED_AT = None


def elapsed_since_start() -> float | None:
    """距 mark_started() 过了多少秒；没拉起过（或已 clear）返回 None。"""
    if _STARTED_AT is None:
        return None
    return time.monotonic() - _STARTED_AT


def boot_remaining() -> float:
    """还在冷启动预算内 → 返回还能等多少秒；没在启动/预算已用完 → 0.0。"""
    elapsed = elapsed_since_start()
    if elapsed is None:
        return 0.0
    return max(0.0, ready_timeout() - elapsed)