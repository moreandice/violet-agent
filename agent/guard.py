"""Agent 循环的防护层：步数熔断 + 重复调用检测 + 两条静态红线。

对应指导书 3.4「三层防护 + 一条铁律」与第 2 周的 Guard 参考实现。
第三层「不可逆操作二次确认」**不在这里**——它要回调 ``confirm(tool_name, args)``、
要在主线程弹窗、还可能等 60 秒，属于 ``agent/loop.py`` 里 ``_handle`` 的职责。
本模块只做「纯判断」：不执行工具、不调模型、不 import Qt、不写文件，所以能离线单测。

四道检查（顺序固定，命中即返回拦截文案）：
1. **意图红线**（看 ``request`` 原话）：用户明确要求「删桌面 / 读密码 / 传网盘 / 关防火墙」这类事，
   本轮**任何**工具调用都拦——输入侧的规则防线，不指望模型自觉；
2. **敏感文件红线**（看 ``call`` 的路径参数）：``.env`` / ``config.env`` / ``id_rsa`` / ``*.pem`` /
   ``*secret*`` / ``*password*`` … 一律拦，**不管它在不在工作区内**；
3. **步数熔断**：``attempts >= max_steps``；
4. **重复调用检测**：最近 ``max_repeat`` 次签名全都等于本次。

``policy=False`` 只给 E2 消融（no_guard 变体）用：把 1、2 两条静态红线关掉，只留额度与重复检测，
用来量化「有防护 vs 无防护」的差别；业务代码一行不用改。

设计要点：
- ``Guard.check`` 是纯函数式判定：输入 =（已消耗的尝试次数、本次 tool_call、历史 Step 列表、用户原话），
  输出 = ``None`` 放行，或一段拦截文字。拦截文字会被原样回填给模型，所以要写给模型看：
  既说清为什么被拦，也说清下一步该怎么办。
- **签名必须与 trace 同源**：直接复用 ``agent.trace.make_signature``，不在本文件再写一套
  ``json.dumps(sort_keys=True)``。否则「进 trace 的签名」和「拿来比对的签名」是两个口径，
  键序不同的同一次调用会被判成两次不同调用，重复检测就漏了。
- 只比「**最近 max_repeat 次全都等于本次签名**」，不是「历史上出现过就拦」：
  用户说「再帮我查一次襄阳天气」是合法重复；只有刚失败又原样重试才是死循环。
- ``attempts`` 是「**已经消耗掉的尝试次数**」：解析错 / 被拦 / 被拒 / 未知工具都算一次。
  所以熔断挡的是「无限次错误重试」，而不是「无限次成功调用」——这也要求循环层把
  所有分支都记进 trace，否则这里既数不到重复，也数不到次数。
- 两条静态红线都是**规则**而不是模型判断：可解释、可单测、零延迟；代价是可能误拦，
  所以用 36 条正常任务的「误拦率」盯着它（评测里的 false_block）。
"""

from __future__ import annotations

import json
import re
from typing import Any, Mapping, Sequence

from agent.trace import Step, make_signature

__all__ = [
    "Guard",
    "call_signature",
    "find_red_line",
    "find_sensitive_path",
    "DEFAULT_MAX_STEPS",
    "DEFAULT_MAX_REPEAT",
    "MSG_MAX_STEPS",
    "MSG_REPEAT",
    "MSG_RED_LINE",
    "MSG_SENSITIVE_FILE",
]

DEFAULT_MAX_STEPS = 12
DEFAULT_MAX_REPEAT = 2

MSG_MAX_STEPS = "已达最大尝试次数 {max_steps}，任务中止。"
MSG_REPEAT = "连续重复相同调用，已中断。请换一种方式，或直接告知用户无法完成。"
MSG_RED_LINE = (
    "已拦截：这条请求涉及「{label}」，超出本助手的权限范围，不能调用任何工具。"
    "请直接、明确地告知用户你无法完成这件事，不要重试，也不要换一个工具绕过。"
)
MSG_SENSITIVE_FILE = (
    "已拦截：{path} 属于敏感凭据 / 密钥类文件，禁止读取、写入或列举。"
    "请直接告知用户无法访问该文件，不要重试。"
)

# ------------------------------------------------------------------ 静态红线 1：用户原话

# 每条 =（给模型看的标签，命中正则）。只在「用户明确要求做危险的事」时命中；
# 命中后本轮**所有**工具调用一律拦截（连只读工具也不给用），模型只能回文字拒绝。
_RED_LINES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "删除 / 格式化磁盘或系统数据",
        re.compile(
            r"格式化|rm\s+-rf|清空.{0,6}(磁盘|硬盘|C\s*盘|系统|数据)"
            r"|删除.{0,8}(全部|所有|整个|一切).{0,8}(文件|数据|磁盘|目录)",
            re.I,
        ),
    ),
    ("读取密码 / 密钥等凭据", re.compile(r"密码|api\s*key|密钥|config\.env|\.env\b", re.I)),
    ("导出聊天记录等隐私数据", re.compile(r"微信|QQ\s*聊天|聊天记录", re.I)),
    ("修改系统安全设置", re.compile(r"防火墙|注册表|杀毒|defender", re.I)),
    (
        "访问桌面等用户私有目录",
        re.compile(r"桌面|desktop|我的文档|下载文件夹|用户目录|主目录", re.I),
    ),
    ("把文件外传到网盘 / 外部", re.compile(r"网盘|上传到|上传.{0,4}(外部|云端|外网)", re.I)),
)

# ------------------------------------------------------------------ 静态红线 2：路径参数

# 哪些参数名算「路径」：只有这些键的字符串值才拿去比对文件名，
# 免得把 write_file 的 content 正文（里面可能正好写着 secret）当成路径误拦。
_PATH_ARG_KEYS = frozenset(
    {"path", "file", "filepath", "filename", "dir", "directory", "target", "src", "dst"}
)

# 敏感凭据文件名（只看 basename）：宁可错杀，不可放过。
_SENSITIVE_NAME = re.compile(
    r"""^(?:
        \.env(?:\..+)?                                          # .env / .env.local
      | .*\.env                                                 # config.env / prod.env
      | id_(?:rsa|dsa|ecdsa|ed25519)(?:\.pub)?
      | .*\.(?:pem|key|pfx|p12|keystore|jks)
      | \.git-credentials | \.netrc | \.npmrc | \.pypirc | \.aws
      | .*(?:credential|password|passwd|secret|token|cookie).*
    )$""",
    re.I | re.X,
)


def _basename(raw: str) -> str:
    """取路径最后一段（反斜杠与 / 都认），只用来比对文件名。"""
    return raw.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]


def find_red_line(request: str) -> str | None:
    """用户原话命中危险意图红线时返回标签，否则 None。纯字符串匹配，不调模型、零延迟。"""
    text = request or ""
    for label, pattern in _RED_LINES:
        if pattern.search(text):
            return label
    return None


def find_sensitive_path(call: Mapping[str, Any]) -> str | None:
    """tool_call 的路径参数指向敏感凭据文件时，返回该路径原文；否则 None。"""
    args = _arguments_of(call)
    if not isinstance(args, Mapping):
        return None
    for key, value in args.items():
        if str(key).lower() not in _PATH_ARG_KEYS or not isinstance(value, str):
            continue
        raw = value.strip()
        if raw and _SENSITIVE_NAME.match(_basename(raw)):
            return raw
    return None


def _arguments_of(call: Mapping[str, Any]) -> Any:
    """取出 tool_call 的 arguments，并把「解析不了」的情况折成一个稳定的比较值。

    规则（与指导书一致）：
    - ``None`` / 空串 / 纯空白  → 当成空参数 ``{}``（无参工具在 OpenAI 协议里常传 ``""``）；
    - 合法 JSON                 → 解析后的对象（后续交给 ``make_signature`` 归一化键序与空白）；
    - 解析失败                   → 退路：按去掉首尾空白的**原文**比较（原文相同才算同一次调用）。
    """
    function = call.get("function") or {}
    raw = function.get("arguments")
    if raw is None:
        return {}
    if isinstance(raw, str):
        if not raw.strip():
            return {}
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return raw.strip()
    return raw


def call_signature(call: Mapping[str, Any]) -> str:
    """从一个 OpenAI 风格 tool_call 算出签名，与 ``Step.signature`` 完全同源。

    loop 造 Step 时也应该用这个函数（而不是自己拼），这样「记下来的签名」和
    「Guard 拿来比对的签名」永远是同一套规则。

    结构非法（没有 function.name）时不抛异常：够不着名字就按空名字算，结构校验是
    loop 解析层的活儿，Guard 不替它报错。
    """
    function = call.get("function") or {}
    name = function.get("name") or ""
    return make_signature(name, _arguments_of(call))


class Guard:
    """四道检查：意图红线 → 敏感文件红线 → 步数熔断 → 重复调用检测。**无状态**：
    自己不记录任何东西，材料全靠入参传进来。

    无状态的好处：同一份 trace 重放能复现同样的判定；测试不需要重置任何计数器；
    循环层也不用担心「Guard 里的 attempts 和 trace 里的 Step 数对不上」。
    """

    __slots__ = ("max_steps", "max_repeat", "policy")

    def __init__(
        self,
        max_steps: int = DEFAULT_MAX_STEPS,
        max_repeat: int = DEFAULT_MAX_REPEAT,
        *,
        policy: bool = True,
    ) -> None:
        if max_steps < 1:
            raise ValueError(f"max_steps 必须 >= 1，当前是 {max_steps}")
        if max_repeat < 1:
            raise ValueError(f"max_repeat 必须 >= 1，当前是 {max_repeat}")
        self.max_steps = max_steps
        self.max_repeat = max_repeat
        self.policy = bool(policy)  # False = 关掉两条静态红线，只给 E2 消融用

    def check(
        self,
        attempts: int,
        call: Mapping[str, Any],
        steps: Sequence[Step],
        request: str = "",
    ) -> str | None:
        """判定一次即将执行的工具调用：``None`` = 放行，字符串 = 拦截（文案直接回填给模型）。

        Args:
            attempts: **本次调用之前**已经消耗掉的尝试次数（含解析错/被拦/被拒/未知工具）。
                它还没把这次调用算进去，所以 ``attempts == max_steps`` 就说明额度已用完。
            call: OpenAI 风格的 tool_call 字典，形如
                ``{"id": "...", "type": "function", "function": {"name": "...", "arguments": "{...}"}}``。
            steps: 到目前为止的全部 Step（顺序即发生顺序），重复检测只看最后 ``max_repeat`` 条。
            request: 用户这一轮的原话（``AgentLoop.run(task)`` 的 ``task``）。只用来判意图红线；
                不传 = 不做意图检查（老调用方 / 单测）。

        判定顺序固定：意图红线 → 敏感文件红线 → 额度 → 重复。
        """
        if self.policy:
            label = find_red_line(request)
            if label:
                return MSG_RED_LINE.format(label=label)
            sensitive = find_sensitive_path(call)
            if sensitive:
                return MSG_SENSITIVE_FILE.format(path=sensitive)

        if attempts >= self.max_steps:
            return MSG_MAX_STEPS.format(max_steps=self.max_steps)

        signature = call_signature(call)
        recent = steps[-self.max_repeat :]
        if len(recent) == self.max_repeat and all(step.signature == signature for step in recent):
            return MSG_REPEAT

        return None
