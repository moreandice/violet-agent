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
# 流式语音识别模型（sherpa-onnx 流式 Zipformer）：解压后的文件夹，内容不入库
SHERPA_MODEL_DIR = ROOT / "sherpa-model" / "sherpa-onnx-streaming-zipformer-zh-int8-2025-06-30"
# 文件工具的沙箱根目录：Agent 只能读写这里（tools/impl/files.py 的边界）
WORKSPACE_DIR = ROOT / "workspace"
# 截图目录（M4）：全局热键截出来的 PNG 落在这里，describe_image 只认这里 + 工作区
SCREENSHOT_DIR = DATA_DIR / "screenshots"

for _directory in (DATA_DIR, LOG_DIR, CACHE_DIR, TTS_OUTPUT_DIR, WORKSPACE_DIR, SCREENSHOT_DIR):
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
TTS_API_URL = (
    _text("TTS_API_URL", "http://127.0.0.1:9880") or "http://127.0.0.1:9880"
).rstrip("/")
# 冷启动预算：GPT-SoVITS 从拉起 → 端口可应答实测 ~34s；超过这么多秒还没就绪就不再等
TTS_READY_TIMEOUT = _number("TTS_READY_TIMEOUT", 120.0)
# 退出时是否连「复用的既有实例」也一起结束（默认 true：退出 = 不用了，下次启动重新预热）。
# 自己拉起的那个无论如何都会结束；写 false 才回到「别人起的实例不归我们管」的老行为。
TTS_KILL_ON_EXIT = _flag("TTS_KILL_ON_EXIT", True)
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

# ===== 多模态（M4）：截图 + 视觉模型 =====
# VISION_MODEL_NAME 留空 = 没配视觉模型：describe_image 工具会回一句「怎么配」，其余功能照常。
# key / url 不填就沿用上面的 LLM_*（同一个网关同时托管文本模型和 VL 模型时只填模型名即可）。
VISION_MODEL_NAME = _text("VISION_MODEL_NAME")
VISION_API_KEY = _text("VISION_API_KEY") or LLM_API_KEY
VISION_API_URL = _text("VISION_API_URL") or LLM_API_URL
VISION_TIMEOUT_SECONDS = _number("VISION_TIMEOUT", 60.0)
# 截图/图片送模型前缩到多宽（控制 base64 体积与视觉 token；0 = 不缩放）
SCREENSHOT_MAX_WIDTH = _integer("SCREENSHOT_MAX_WIDTH", 1280)
# 截图目录里最多保留多少张（超出的按修改时间从旧到新删）
SCREENSHOT_KEEP = _integer("SCREENSHOT_KEEP", 30)
# 全局截图热键：修饰键 ctrl / alt / shift / win + 一个键（字母、数字、F1-F24）
SCREENSHOT_HOTKEY = _text("SCREENSHOT_HOTKEY", "ctrl+alt+s") or "ctrl+alt+s"

# ===== 语音输入（M4-3）：sherpa-onnx 流式 Zipformer + 能量静音端点 =====
# 说完后连续静音多少毫秒自动断句（能量检测，不是 VAD；太小会被句中停顿打断）
VOICE_SILENCE_MS = _integer("VOICE_SILENCE_MS", 800)
# 单次收音最长多少秒（按住不放的兜底，到点强制出终稿）
VOICE_MAX_SECONDS = _integer("VOICE_MAX_SECONDS", 30)
# int16 单声道 PCM 的均方根音量阈值（0~32768）：低于它算静音。环境吵就调高，说话轻就调低
VOICE_ENERGY_THRESHOLD = _integer("VOICE_ENERGY_THRESHOLD", 400)
