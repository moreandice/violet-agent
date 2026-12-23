"""进程内共享的可变状态。

第 0 周只做搬运：原来散在 `main.py` 顶部的全局变量集中到这里，
语义保持不变，方便 `ui/` 下的窗口模块互相引用而不产生循环导入。

第 1 周之后的归宿：
- `history`      -> 旧链路 AIWorker 兼容保留；新 Agent 链路已改用 memory.short_term.ShortTermMemory，二者不混用
- `is_sick`      -> Agent 状态机里的一个布尔位，由工具结果驱动
- `IMG_*`        -> ui 层自己持有，不再让状态模块知道图片长什么样
"""

from __future__ import annotations

import app_config

# ------------------------------------------------------------ 人格

SYSTEM_PROMPT = app_config.PROMPT_FILE.read_text(encoding="utf-8")

SICK_NOTE = (
    "薇尔莉特得了普通感冒，身体虚弱、容易乏力、声音略带沙哑，说话轻柔无力，\n"
    "        偶尔会轻微咳嗽、怕冷，情绪偏安静慵懒"
)

SICK_PROMPT_SUFFIX = """

额外设定：当前薇尔莉特得了普通感冒，身体虚弱、容易乏力、声音略带沙哑，说话轻柔无力，
偶尔会轻微咳嗽、怕冷，情绪偏安静慵懒，回答时贴合感冒生病的状态，不要过于活泼。
"""

RECOVER_NOTE = "薇尔莉特的感冒已经好转，身体恢复正常。"

# ------------------------------------------------------- 对话与开关

is_sick = False
history: list[dict] = []
tts_lang = "zh"
paused = False

# ------------------------------------------------------------ 立绘

_IDLE = "BgSub_站姿2.png"
_TALK = "BgSub_speak.png"
_SLEEP = "BgSub_sleep.png"
_THINK = "BgSub_think.png"

_SICK_IDLE = "BgSub_sick_idle.png"
_SICK_TALK = "BgSub_sick_speak.png"
_SICK_SLEEP = "BgSub_sick_sleep.png"
_SICK_THINK = "BgSub_sick_think.png"


def _img(name: str) -> str:
    return str(app_config.IMAGE_DIR / name)


IMG_IDLE = _img(_IDLE)
IMG_TALK = _img(_TALK)
IMG_SLEEP = _img(_SLEEP)
IMG_THINK = _img(_THINK)


def use_sick_images() -> None:
    """切到病弱版立绘（下雨天）。原来是 main.py 里重复写了 4 遍的赋值。"""
    global IMG_IDLE, IMG_TALK, IMG_SLEEP, IMG_THINK, is_sick
    IMG_IDLE, IMG_TALK = _img(_SICK_IDLE), _img(_SICK_TALK)
    IMG_SLEEP, IMG_THINK = _img(_SICK_SLEEP), _img(_SICK_THINK)
    is_sick = True


def use_normal_images() -> None:
    global IMG_IDLE, IMG_TALK, IMG_SLEEP, IMG_THINK, is_sick
    IMG_IDLE, IMG_TALK = _img(_IDLE), _img(_TALK)
    IMG_SLEEP, IMG_THINK = _img(_SLEEP), _img(_THINK)
    is_sick = False


def get_full_prompt() -> str:
    """人设 + 当日状态。第 3 周起这里会变成"人设 + 记忆摘要 + 工具清单"。"""
    if is_sick:
        return SYSTEM_PROMPT + "\n" + SICK_PROMPT_SUFFIX
    return SYSTEM_PROMPT