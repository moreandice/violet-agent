"""集中式配置：路径、环境变量、运行时开关。

第 0 周的唯一职责是"把'东西在哪'和'开关是什么'收拢到一个地方"，
让其余模块不再出现 `open("prompt.txt")` 这类依赖当前工作目录的相对路径。

约定：
- 这里只放**启动时读一次、运行期不再改**的东西。
- 会变的运行期状态（是否生病、对话历史、立绘路径）在 runtime.py。
"""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

# ---------------------------------------------------------------- 路径

ROOT = Path(__file__).resolve().parent
CONFIG_FILE = ROOT / "config.env"
PROMPT_FILE = ROOT / "prompt.txt"

DATA_DIR = ROOT / "data"
LOG_DIR = DATA_DIR / "logs"
CACHE_DIR = DATA_DIR / "cache"
IMAGE_DIR = ROOT / "static" / "prep_png"
TTS_OUTPUT_DIR = ROOT / "tts_output"
VOSK_MODEL_DIR = ROOT / "vosk-model" / "vosk-model-small-cn-0.22"
# 文件工具的沙箱根目录：Agent 只能读写这里（tools/impl/files.py 的边界）
WORKSPACE_DIR = ROOT / "workspace"

for _directory in (DATA_DIR, LOG_DIR, CACHE_DIR, TTS_OUTPUT_DIR, WORKSPACE_DIR):
    _directory.mkdir(parents=True, exist_ok=True)

# ------------------------------------------------------------ 环境变量

# override=True：config.env 是本项目配置的唯一真相源。默认的 override=False 会让
# 系统里残留的同名环境变量（如早先为火山方舟设置的 ARK_API_KEY）悄悄盖住 config.env，
# 出现「明明改了 config.env 却还走旧 key/旧地址」的假象。
load_dotenv(CONFIG_FILE, override=True)


def _text(name: str, default: str = "") -> str:
    """读字符串型配置，顺带去掉手写 config.env 时容易残留的引号与空格。"""
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().strip('"').strip("'")


def _flag(name: str, default: bool = False) -> bool:
    value = _text(name, "true" if default else "false").lower()
    return value in {"1", "true", "yes", "on"}


def _number(name: str, default: float) -> float:
    """读数值型配置；没填或填坏了都退回默认值（别让一个手滑的小数点把启动弄崩）。"""
    raw = _text(name)
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _integer(name: str, default: int) -> int:
    raw = _text(name)
    if not raw:
        return default
    try:
        return int(float(raw))
    except ValueError:
        return default


ENABLE_TTS = _flag("ENABLE_TTS", False)
HOME_CITY = _text("HOME_CITY", "襄阳") or "襄阳"
TTS_BAT_PATH = _text("TTS_BAT_PATH")
LOG_LEVEL = _text("LOG_LEVEL", "INFO") or "INFO"

# ===== 大模型（第 0 周用来确认"模型能通"；第 2 周起由 llm/client.py 的 LLMClient.from_config() 读取）=====
LLM_API_KEY = _text("ARK_API_KEY")
LLM_API_URL = (
    _text("API_URL", "https://ark.cn-beijing.volces.com/api/v3/chat/completions")
    or "https://ark.cn-beijing.volces.com/api/v3/chat/completions"
)
LLM_MODEL_NAME = _text("LLM_MODEL_NAME")
LLM_TEMPERATURE = _number("TEMPERATURE", 0.3)
LLM_MAX_TOKENS = _integer("MAX_TOKENS", 1500)
LLM_TIMEOUT_SECONDS = _number("LLM_TIMEOUT", 60.0)