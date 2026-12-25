"""Agent 主循环（ReAct）：思考 → 选工具 → 执行 → 观察 → 再思考，直到模型不再要工具。

对应指导书 3.4 / 第 2 周 · 里程碑 M2。整条链路：

    messages = [system?, ...short_term_history..., user(task)]
    while attempts < guard.max_steps:
        messages = trim_by_budget(messages, budget=context_budget)  # 每次请求前成组裁剪
        resp = llm.chat(messages, tools=registry.schemas() or None)
        if not resp["tool_calls"]:                  → 出口 1：模型给出最终答复（正常收尾）
        messages.append(assistant 带 tool_calls)    # 必须原样入历史，否则下一轮 400
        for call in resp["tool_calls"]:             # 一轮可能多个工具调用，逐个处理、逐个回填
            step = _handle(call)                    # 五步：防护 → 解析 → 查工具 → 告知/确认 → safe_run
            attempts += 1 ; steps.append(step) ; messages.append(tool 消息，id 与 call.id 严格一致)
    else:                                           → 出口 2：attempts 到顶，任务中止

设计要点（面试可讲）
--------------------
- **attempts 计「尝试」**：解析错 / 被拦 / 被拒 / 未知工具 / 超时都 +1 并记 Step，
  所以 ``attempts == len(steps)`` 恒成立，熔断不会被「一直失败」绕过。
- **每个分支都必须回填同一条 tool_call_id**：绝不 ``continue`` 跳过。OpenAI 协议要求
  assistant 的每个 ``tool_call`` 都有且仅有一条 ``tool`` 消息回应，少一条下一轮直接 400；
  这也是重复检测能「看到失败历史」的前提。
- **防护放在解析之前**：被拦的调用连参数都不解析（省事，也避免被坏 JSON 干扰判定）。
- **确认默认拒绝**：``confirm=None`` 时等价于 ``lambda t, a: False``（fail-safe）。
  没接 UI 就是拒绝，绝不会静默放行 L3 写操作。
- **L2 只告知、不拦截**：``permission == "L2"`` 的工具执行前调用 ``on_notice``（UI 侧栏显示）；
  回调异常只记日志，不影响执行；只有 L3 才走 ``confirm`` 确认。
- **产物路径随 Step 回传**：成功执行后把 ``ToolResult.artifacts`` 抄进 ``Step.artifacts``，
  这条 Step 经 ``on_step`` / trace 流到 UI，侧栏才能把「写出了哪个文件」渲染成可点击的产物卡片。
- **循环不碰 Qt、不碰网络细节**：llm 与 confirm 都是注入进来的可调用对象（鸭子类型），
  测试时注入 ``ScriptedLLM`` 与 ``lambda n, a: False``，上线注入真 client 与 ConfirmBridge。
- **run() 不向外抛异常**：模型调用失败 / 空回复 / 步数耗尽都折成 ``AgentResult(ok=False, error=...)``；
  工具异常早在 ``safe_run`` 就变成了文本。唯一的例外是 ``confirm`` 与 ``on_step`` 回调抛异常，
  也被就地吞掉并记日志（UI 出错不该让任务崩）。
"""

from __future__ import annotations

import copy
import json
import time
from typing import Any, Callable, Mapping, Sequence

from agent.context import DEFAULT_CONTEXT_BUDGET, trim_by_budget
from agent.guard import DEFAULT_MAX_STEPS, MSG_MAX_STEPS, Guard, call_signature
from agent.trace import AgentResult, JsonlTrace, Step, StepStatus
from core.logging_setup import logger
from tools.base import DEFAULT_MESSAGE_LIMIT
from tools.registry import ToolRegistry

__all__ = [
    "AgentLoop",
    "EMPTY_REPLY_TEXT",
    "LLM_ERROR_TEXT",
    "REJECTED_TEXT",
    "ConfirmCallback",
    "NoticeCallback",
    "StepCallback",
]

#: 模型既没给 content 也没给 tool_calls 时，给用户看的兜底话
EMPTY_REPLY_TEXT = "（模型没有返回任何内容。请重试，或把问题说得更具体一些。）"
#: llm.chat 抛异常（断网 / 401 / 重试后仍失败）时给用户看的兜底话
LLM_ERROR_TEXT = "模型调用失败，请稍后重试。"
#: L3 被拒后回填给模型的固定文本（「不要重试」是写给模型看的）
REJECTED_TEXT = "[已取消] 用户拒绝了此操作，不要重试，直接向用户说明已取消。"
PARSE_ERROR_TEXT = (
    "[参数解析错误] {detail}。请重新输出完整、合法的 JSON 参数：arguments 必须是一个 JSON 对象。{hint}"
)
TRUNCATED_HINT = "（本轮 finish_reason=length，输出被截断，请把参数写短一些。）"
UNKNOWN_TOOL_TEXT = "[未知工具] 没有名为「{name}」的工具。可用工具：{available}。请只从这些工具里选择。"
#: 长期记忆召回块挂在 system 末尾时的标题（让模型知道这只是一份参考）
MEMORY_SECTION_TITLE = "## 长期记忆（自动召回，仅供参考；与当前任务无关请忽略）"

ConfirmCallback = Callable[[str, dict[str, Any]], bool]
NoticeCallback = Callable[[str, dict[str, Any]], None]
StepCallback = Callable[[Step], None]


def _reject_all(tool_name: str, args: dict[str, Any]) -> bool:
    """默认 confirm：没接线就是拒绝（fail-safe），绝不静默放行 L3。"""
    return False


def _parse_arguments(raw: Any) -> dict[str, Any]:
    """把 ``tool_call.function.arguments`` 解析成 dict；不合法一律抛 ValueError（带人话原因）。"""
    if raw is None:
        return {}
    if isinstance(raw, str):
        if not raw.strip():
            return {}  # 无参工具在协议里常传 "" / 空白
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as err:
            raise ValueError(f"JSON 解析失败（{err.msg}，第 {err.pos} 个字符附近）") from err
    else:
        parsed = raw
    if not isinstance(parsed, dict):
        raise ValueError(f"arguments 必须是 JSON 对象（形如 {{\"city\": \"襄阳\"}}），收到 {type(parsed).__name__}")
    return parsed


def _assistant_message(resp: Mapping[str, Any], tool_calls: Sequence[Any]) -> dict[str, Any]:
    """把「要调工具」的那条 assistant 回复原样放回历史（协议要求，缺了下一轮直接 400）。"""
    return {
        "role": "assistant",
        "content": resp.get("content") or "",
        "tool_calls": copy.deepcopy(list(tool_calls)),
    }


def _tool_message(call: Mapping[str, Any], step: Step) -> dict[str, Any]:
    """回填 tool 消息：``tool_call_id`` 必须与原始 ``call["id"]`` 严格一致。"""
    return {"role": "tool", "tool_call_id": str(call.get("id") or ""), "content": step.result}


def _normalize_history(history: Sequence[Mapping[str, Any]] | None) -> list[dict[str, str]]:
    """只接收文本版 user/assistant 历史，过滤掉 system / tool 轨迹 / 空消息。

    短期记忆只保存最终问答；万一调用方传入中间 tool 轨迹，也不能直接拼进新任务，
    否则可能缺少配对的 ``tool`` 消息而破坏协议。这里做一道入口净化。
    """
    cleaned: list[dict[str, str]] = []
    for item in history or ():
        if not isinstance(item, Mapping):
            continue
        role = item.get("role")
        content = item.get("content")
        if role not in ("user", "assistant") or not isinstance(content, str):
            continue
        if role == "assistant" and item.get("tool_calls"):
            continue
        text = content.strip()
        if not text:
            continue
        cleaned.append({"role": role, "content": text})
    return cleaned


def _merge_usage(total: dict[str, Any], part: Any) -> dict[str, Any]:
    """把这一轮的 usage 累加进总数（缺字段 / 非数值一律忽略，不让脏数据带崩循环）。"""
    if not isinstance(part, Mapping):
        return total
    merged = dict(total)
    for key, value in part.items():
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            base = merged.get(key, 0)
            merged[key] = (base if isinstance(base, (int, float)) else 0) + value
    return merged


class AgentLoop:
    """ReAct 主循环。每次 ``run(task)`` 的 messages/steps/attempts 都是局部变量；
    跨任务上下文只来自构造时传入的 ``history`` 快照，不在实例里偷偷累积状态。
    """

    def __init__(
        self,
        llm: Any,
        registry: ToolRegistry,
        *,
        guard: Guard | None = None,
        confirm: ConfirmCallback | None = None,
        on_notice: NoticeCallback | None = None,
        on_step: StepCallback | None = None,
        tracer: JsonlTrace | None = None,
        system_prompt: str = "",
        history: Sequence[Mapping[str, Any]] | None = None,
        context_budget: int = DEFAULT_CONTEXT_BUDGET,
        memory: Any | None = None,
        reflector: Any | None = None,
        model: str = "",
        temperature: float | None = None,
        max_steps: int = DEFAULT_MAX_STEPS,
        message_limit: int = DEFAULT_MESSAGE_LIMIT,
    ) -> None:
        """
        Args:
            llm: 任何实现了 ``chat(messages, tools=None) -> dict`` 的对象（``llm/client.py`` 或 ScriptedLLM）。
            registry: ``ToolRegistry``；每次 chat 前用它的 ``schemas()`` 当 tools 参数。
            guard: 防护器，默认 ``Guard(max_steps=max_steps)``。
            confirm: ``confirm(tool_name, args) -> bool``；**不传 = 一律拒绝**（fail-safe）。
            on_notice: L2 工具执行前的告知回调 ``on_notice(tool_name, args)``；不传只写日志，
                回调抛异常会被吞掉，不影响执行（L2 是告知，不是确认）。
            on_step: 每记完一条 Step 就回调一次（给 UI 侧栏用）；回调里抛异常会被吞掉并记日志。
            tracer: ``JsonlTrace``；传了才落盘（测试里不传 → 不写文件、不碰磁盘）。
            system_prompt: 非空时作为第一条 system 消息；空串则消息列表直接从 user 开始。
            history: 短期记忆快照（仅最终 user/assistant 文本）；插在 system 与当前任务之间。
            context_budget: 每次调用模型前的上下文粗估 token 预算，裁剪时工具调用组不拆开。
            memory: 长期记忆（鸭子类型，如 ``memory.long_term.LongTermMemory``）：任务开始前
                ``build_context(task)`` 拼进 system，任务结束后 ``remember(task, trace, ok)``；
                不传则行为与没有记忆时完全一致。记忆读写抛异常只会记日志，不影响任务本身。
            reflector: 失败反思器（鸭子类型，如 ``memory.reflection.FailureReflector``）：仅在
                ``result.ok is False`` 时调一次 ``reflect(task, result)`` 写入失败案例表
                （只用于改进工具描述与评测集，不进提示词）；异常同样只记日志。
            model / temperature: 原样写进 ``AgentResult``，给 trace / 评测做对照。
            max_steps: 仅在 ``guard`` 为 None 时用来构造默认 Guard。
            message_limit: 回填给模型的单条工具结果字数上限（``ToolResult.to_message`` 的 clip）。
        """
        self.llm = llm
        self.registry = registry
        self.guard = guard if guard is not None else Guard(max_steps=max_steps)
        self.confirm: ConfirmCallback = confirm if confirm is not None else _reject_all
        self.on_notice = on_notice
        self.on_step = on_step
        self.tracer = tracer
        self.system_prompt = system_prompt
        self.history = _normalize_history(history)
        self.context_budget = int(context_budget)
        self.model = model or str(getattr(llm, "model", "") or "")
        self.temperature = temperature
        self.message_limit = message_limit
        self.memory = memory
        self.reflector = reflector

    # ------------------------------------------------------------ 主循环

    def run(self, task: str) -> AgentResult:
        """跑一次任务，阻塞直到任务结束；**永不抛异常**，任何失败都折成 ``AgentResult(ok=False)``。"""
        started = time.perf_counter()

        messages: list[dict[str, Any]] = []
        system_content = self._system_content(task)
        if system_content:
            messages.append({"role": "system", "content": system_content})
        for item in self.history:
            messages.append(dict(item))
        messages.append({"role": "user", "content": task})

        steps: list[Step] = []
        attempts = 0
        usage: dict[str, Any] = {}
        answer, ok, error = "", False, ""
        # 空列表就不要传：有的网关 tools=[] 直接 400
        tools = self.registry.schemas() or None

        while attempts < self.guard.max_steps:
            # 每轮请求前都裁剪：历史轮次和本轮 tool 轨迹都可能把上下文撑爆
            messages = trim_by_budget(messages, budget=self.context_budget)
            try:
                resp = self.llm.chat(messages, tools=tools)
            except Exception as err:  # 断网 / 超时重试后仍失败 / 网关报错
                logger.exception("[loop] llm.chat 调用失败")
                answer, ok = LLM_ERROR_TEXT, False
                error = f"llm.chat 调用失败：{type(err).__name__}: {err}"
                break

            if not isinstance(resp, Mapping):
                answer, ok = LLM_ERROR_TEXT, False
                error = f"llm.chat 返回了 {type(resp).__name__}，期望 dict"
                logger.error(f"[loop] {error}")
                break

            usage = _merge_usage(usage, resp.get("usage"))
            tool_calls = resp.get("tool_calls") or []

            if not tool_calls:
                content = (resp.get("content") or "").strip()
                if content:
                    answer, ok = content, True  # 出口 1：模型不再要工具，给出最终答复
                else:
                    answer, ok = EMPTY_REPLY_TEXT, False
                    error = "模型返回空回复：content 为空且没有 tool_calls"
                break

            # 有工具调用：先把 assistant 那条「要调工具」的消息原样放回历史
            messages.append(_assistant_message(resp, tool_calls))
            finish_reason = str(resp.get("finish_reason") or "")

            for call in tool_calls:
                # 注意传的是「本次之前已消耗的尝试次数」= 已记的 Step 数 = 本条的 idx
                step = self._handle(
                    call,
                    idx=attempts,
                    attempts=attempts,
                    steps=steps,
                    finish_reason=finish_reason,
                    request=task,
                )
                attempts += 1
                steps.append(step)
                self._emit(step)
                messages.append(_tool_message(call, step))
        else:
            # while 条件自然走到头（attempts 到顶）→ 出口 2：强制终止，返回「未完成」
            answer, ok = MSG_MAX_STEPS.format(max_steps=self.guard.max_steps), False
            error = f"步数熔断：已达最大尝试次数 {self.guard.max_steps}"

        result = AgentResult(
            answer=answer,
            ok=ok,
            trace=steps,
            attempts=attempts,
            elapsed=round(time.perf_counter() - started, 3),
            model=self.model,
            temperature=self.temperature,
            usage=usage,
            error=error,
        )
        self._write_trace(task, result)
        if self.memory is not None:
            try:
                self.memory.remember(task, result.trace, result.ok)
            except Exception:  # 记忆是加分项：写失败不能把已经跑完的任务变成失败
                logger.exception("[loop] 写入长期记忆失败，已忽略")
        if self.reflector is not None and not result.ok:
            try:
                self.reflector.reflect(task, result)
            except Exception:  # 反思只是改进材料：再失败也不能影响本次结果
                logger.exception("[loop] 失败反思异常，已忽略")
        return result

    def _system_content(self, task: str) -> str:
        """system = 原 system_prompt + 长期记忆召回块（画像 + 相关经验，可能为空）。

        记忆块挂 system 而不是伪造一条 user 消息：system 会被 trim_by_budget 钉住，
        也不会打乱「最后一条 user 就是当前任务」的约定。
        """
        memory_block = ""
        if self.memory is not None:
            try:
                memory_block = str(self.memory.build_context(task) or "").strip()
            except Exception:  # 库损坏 / 权限问题等：记日志并当作没有记忆，任务照常跑
                logger.exception("[loop] 长期记忆召回失败，已忽略")
        if not memory_block:
            return self.system_prompt
        if self.system_prompt:
            return f"{self.system_prompt}\n\n{MEMORY_SECTION_TITLE}\n{memory_block}"
        return f"{MEMORY_SECTION_TITLE}\n{memory_block}"

    # ------------------------------------------------------------ 单次工具尝试

    def _handle(
        self,
        call: Mapping[str, Any],
        *,
        idx: int,
        attempts: int,
        steps: Sequence[Step],
        finish_reason: str = "",
        request: str = "",
    ) -> Step:
        """处理一个 tool_call，**每个分支都 return 一个 Step**（绝不抛、绝不跳过）。

        五步顺序：防护（意图红线 / 敏感文件 / 步数熔断 / 重复检测）→ 解析 JSON → 查工具 → L3 确认 → safe_run。
        无论走到哪个分支，``step.result`` 就是回填给模型的那段文字。
        """
        call_id = str(call.get("id") or "")
        function = call.get("function")
        function = function if isinstance(function, Mapping) else {}
        name = str(function.get("name") or "")
        raw = function.get("arguments")
        signature = call_signature(call)  # 与 Guard 比对的签名同源

        # 第 1 步：防护。被拦的调用连参数都不用解析
        reason = self.guard.check(attempts, call, steps, request=request)
        if reason:
            return Step(
                idx=idx,
                call_id=call_id,
                tool=name,
                args={},
                status="blocked",
                signature=signature,
                result=reason,
            )

        # 第 2 步：解析参数（必须包 try/except：模型吐半截 JSON 是最常见的翻车方式）
        try:
            args = _parse_arguments(raw)
        except ValueError as err:
            hint = TRUNCATED_HINT if finish_reason == "length" else ""
            return Step(
                idx=idx,
                call_id=call_id,
                tool=name,
                args={},
                status="parse_error",
                signature=signature,
                result=PARSE_ERROR_TEXT.format(detail=err, hint=hint),
            )

        # 第 3 步：查工具（模型会幻觉出不存在的工具名）
        tool = self.registry.get(name)
        if tool is None:
            available = "、".join(self.registry.names()) or "（注册表为空）"
            return Step(
                idx=idx,
                call_id=call_id,
                tool=name,
                args=args,
                status="error",
                signature=signature,
                result=UNKNOWN_TOOL_TEXT.format(name=name, available=available),
            )

        # 第 4 步：L2 执行前告知（不拦截）；L3 不可逆操作必须经用户确认
        if tool.permission == "L2":
            self._notify(name, args)
        if tool.requires_confirmation and not self._ask_confirm(name, args):
            return Step(
                idx=idx,
                call_id=call_id,
                tool=name,
                args=args,
                status="rejected",
                signature=signature,
                result=REJECTED_TEXT,
            )

        # 第 5 步：执行（safe_run 内部：校验 → 强制超时 → 异常包装 → 计时，永不抛异常）
        tr = tool.safe_run(args)
        status: StepStatus = "ok" if tr.ok else "error"
        return Step(
            idx=idx,
            call_id=call_id,
            tool=name,
            args=args,
            status=status,
            output=tr.output if tr.ok else "",
            elapsed=tr.elapsed,
            signature=signature,
            result=tr.to_message(self.message_limit),
            artifacts=list(tr.artifacts),
        )

    # ------------------------------------------------------------ 回调 / 落盘

    def _notify(self, tool_name: str, args: dict[str, Any]) -> None:
        """L2 执行前告知：有回调就调，没有就记日志；回调异常不影响执行。"""
        if self.on_notice is None:
            logger.info(f"[loop] L2 操作告知：{tool_name} {args}")
            return
        try:
            self.on_notice(tool_name, dict(args))
        except Exception:
            logger.exception(f"[loop] on_notice 回调异常（已忽略，继续执行）：{tool_name}")

    def _ask_confirm(self, tool_name: str, args: dict[str, Any]) -> bool:
        """问用户；回调抛异常 / 返回非布尔 → 一律按拒绝（fail-safe）。"""
        try:
            return bool(self.confirm(tool_name, dict(args)))
        except Exception:
            logger.exception(f"[loop] confirm 回调异常，按拒绝处理：{tool_name}")
            return False

    def _emit(self, step: Step) -> None:
        if self.on_step is None:
            return
        try:
            self.on_step(step)
        except Exception:
            logger.exception("[loop] on_step 回调异常（已忽略，不影响任务）")

    def _write_trace(self, task: str, result: AgentResult) -> None:
        if self.tracer is None:
            return
        try:
            self.tracer.write(task, result)
        except Exception:  # 落盘失败不该让用户的任务崩掉，但必须留下日志
            logger.exception("[loop] trace 落盘失败")