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

import subprocess
import threading
import time
from urllib.parse import urlsplit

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


def api_port() -> int:
    """语音服务端口（从 config.env 的 TTS_API_URL 解析，默认 9880）。"""
    parts = urlsplit(api_url())
    if parts.port is not None:
        return parts.port
    return 443 if parts.scheme == "https" else 80


def listener_pid(port: int | None = None) -> int | None:
    """谁在监听语音服务端口？返回那个进程的 pid；查不到返回 None。

    解析 Windows 自带的 ``netstat -ano``（不引入 psutil：项目依赖按需安装）。一行长这样::

        TCP    127.0.0.1:9880    0.0.0.0:0    LISTENING    12864

    尾列就是 pid。退出时拿它 ``taskkill /PID <pid> /T /F``，把“复用的既有实例”一起收掉。
    只认 LISTENING 行、只比「本地地址」那一列的端口（对端端口 0 不算数）。
    """
    port = api_port() if port is None else int(port)
    try:
        done = subprocess.run(
            ["netstat", "-ano"],
            capture_output=True,
            text=True,
            errors="ignore",
            timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:
        return None
    for line in (done.stdout or "").splitlines():
        parts = line.split()
        if len(parts) < 5 or not parts[0].upper().startswith("TCP"):
            continue
        if parts[3].upper() != "LISTENING":
            continue
        if parts[1].rsplit(":", 1)[-1] != str(port):
            continue
        try:
            return int(parts[4])
        except ValueError:
            continue
    return None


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


# ------------------------------------------------------------ 「有人在等语音」计数
# core.tts 的播报工人在「合成循环」期间 ±1；看门线程的 warm_up() 看到 >0 就让位。
# 放这里（而不是 core.tts）是因为 main.py 的看门线程和 tts.py 都够得着，且本模块是毫秒级 import。

_USER_WAITING_LOCK = threading.Lock()
_USER_WAITING = 0


def notify_user_waiting(delta: int) -> int:
    """「有人在等合成」计数 ±1（不会小于 0），返回计数的新值。"""
    global _USER_WAITING
    with _USER_WAITING_LOCK:
        _USER_WAITING = max(0, _USER_WAITING + int(delta))
        return _USER_WAITING


def user_waiting() -> int:
    """现在有几条语音任务正在等合成（>0 → warm_up() 让位，别抢单 worker）。"""
    with _USER_WAITING_LOCK:
        return _USER_WAITING


def reset_user_waiting() -> None:
    """计数清零（测试用，避免用例之间串状态）。"""
    global _USER_WAITING
    with _USER_WAITING_LOCK:
        _USER_WAITING = 0


# ------------------------------------------------------------ 状态通知（给界面记录窗看）
# 看门线程在后台跑：就绪 / 预热完成 / 开机播报这些状态，除了写应用日志，
# 还要「打印给用户看」（ui/chat_window.py 的记录窗）。界面还没建好时先攒在
# _BACKLOG 里，ChatWindow 起来 subscribe() 时一次性补发。

_LISTENERS: list = []
_BACKLOG: list[str] = []
_BACKLOG_MAX = 20
_LISTEN_LOCK = threading.Lock()


def subscribe(listener) -> None:
    """订阅语音状态文本：listener(message: str)。可能在任意线程被调用（UI 自己转 Qt 信号）。"""
    with _LISTEN_LOCK:
        _LISTENERS.append(listener)
        pending = list(_BACKLOG)
        _BACKLOG.clear()
    for message in pending:  # 窗口起来之前（拉起服务那几句）攒下的，一起补发
        _deliver(listener, message)


def notify(message: str) -> None:
    """广播一条语音状态文本；还没有订阅者（窗口没起来）就先攒着，等 UI 来了补发。"""
    with _LISTEN_LOCK:
        listeners = list(_LISTENERS)
        if not listeners:
            _BACKLOG.append(message)
            del _BACKLOG[:-_BACKLOG_MAX]
            return
    for listener in listeners:
        _deliver(listener, message)


def _deliver(listener, message: str) -> None:
    """单个订阅者出错不能把状态通知链路带崩（最多丢这一条）。"""
    try:
        listener(message)
    except Exception:
        pass


def reset_listeners() -> None:
    """清空订阅者与积压（测试用，避免用例之间互相串状态）。"""
    with _LISTEN_LOCK:
        _LISTENERS.clear()
        _BACKLOG.clear()
    reset_user_waiting()
