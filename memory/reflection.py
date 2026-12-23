"""失败反思：任务失败后让 LLM 自评原因，写入失败案例表（对应指导书 3.6 / 第 5 周）。

纪律（面试可讲）
----------------
- **只进失败案例表，不进提示词**：``build_context`` 只读画像与 FTS5 经验库，永远不读
  ``failure_case``；失败案例只用于「改进工具 description」和「补评测集」，以及论文里的
  失败案例分析一节（按 category 聚合正好是一张表）。
- **只在 ``result.ok is False`` 时触发**：成功任务有经验库可写，失败任务才需要复盘。
- **复盘不是主流程**：LLM 调用失败、返回垃圾文本、写库失败——一律记日志并返回 ``None``，
  绝不把一次已经失败的任务再弄崩一次。
- **分类收敛成固定代码**：模型的自由文本不可统计；``category`` 限定在
  ``REFLECTION_CATEGORIES`` 里，模型给错代码就归到 ``other``，保证论文里能按类别聚合。

表结构（与 ``memory.db`` 同库）::

    failure_case(id, task, category, reason, attempts, steps, created_at)

``steps`` 是 trace 摘要（``idx. tool(args) → status：结果``），供人翻看；``reason`` 是
模型给出的一句话原因 + 改进建议。
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import app_config
from agent.trace import AgentResult, Step, normalize_args
from core.logging_setup import logger

__all__ = [
    "REFLECTION_CATEGORIES",
    "Reflection",
    "ReflectionStore",
    "FailureReflector",
    "SYSTEM_PROMPT",
]

#: 反思分类：代码 → 中文标签（论文/报告里按这张表聚合失败案例）
REFLECTION_CATEGORIES: dict[str, str] = {
    "bad_tool_description": "工具描述不清",
    "wrong_args": "参数错误",
    "missing_capability": "能力缺失",
    "loop_or_limit": "循环/步数耗尽",
    "other": "其他",
}

#: 复盘时给模型看的 system 提示词：要求只输出一个 JSON 对象
SYSTEM_PROMPT = (
    "你是桌面 Agent 的失败复盘助手。给你一条执行失败的任务和它的工具调用轨迹。\n"
    "请判断这次失败最主要的原因，并给出不超过 80 字的改进建议。\n"
    '只输出一个 JSON 对象，不要输出其它任何文字：{"category": "...", "reason": "..."}\n'
    "category 只能从下列代码里选一个：\n"
    "- bad_tool_description：工具描述不清，模型选错工具或误用\n"
    "- wrong_args：参数错误（缺参、类型不对、JSON 不合法、路径写错）\n"
    "- missing_capability：现有工具做不到 / 缺少能力\n"
    "- loop_or_limit：重复调用被拦、步数耗尽、空回复、反复重试\n"
    "- other：其它原因\n"
)

DEFAULT_MAX_REASON_CHARS = 400
DEFAULT_MAX_TASK_CHARS = 300
DEFAULT_MAX_STEP_CHARS = 200
DEFAULT_MAX_PROMPT_CHARS = 2000


def _clip(text: str, limit: int) -> str:
    """压成一行并截断（提示词里的每条内容都要有上限，别让 trace 把复盘请求撑爆）。"""
    flat = " ".join(str(text or "").split())
    if limit <= 0 or len(flat) <= limit:
        return flat
    return flat[: limit - 1] + "…"


def _summarize_trace(trace: Sequence[Step] | None, limit_chars: int) -> str:
    """把 trace 压成给人/模型看的几行：``idx. tool(args) → status：结果``。"""
    lines: list[str] = []
    for i, step in enumerate(trace or ()):
        idx = getattr(step, "idx", i)
        tool = getattr(step, "tool", "") or "?"
        args_text = _clip(normalize_args(getattr(step, "args", {}) or {}), limit_chars)
        status = getattr(step, "status", "") or "?"
        result_text = _clip(getattr(step, "result", "") or getattr(step, "output", ""), limit_chars)
        lines.append(f"{idx}. {tool}({args_text}) → {status}：{result_text}")
    return "\n".join(lines) if lines else "（没有任何工具调用）"


def _build_user_prompt(
    task: str,
    result: AgentResult,
    *,
    max_task_chars: int,
    max_step_chars: int,
    max_prompt_chars: int = DEFAULT_MAX_PROMPT_CHARS,
) -> str:
    parts = [
        f"【任务】{_clip(task, max_task_chars)}",
        f"【结果】ok={bool(result.ok)}，attempts={result.attempts}，耗时 {float(result.elapsed):.2f}s",
    ]
    if result.error:
        parts.append(f"【错误信息】{_clip(result.error, 200)}")
    if result.answer:
        parts.append(f"【最后的答复】{_clip(result.answer, 200)}")
    parts.append("【工具调用轨迹】")
    parts.append(_summarize_trace(result.trace, max_step_chars))
    text = "\n".join(parts)
    if max_prompt_chars and len(text) > max_prompt_chars:
        # 兜底：每项都有上限，但步数多时总和仍可能过大，整段再截一刀
        text = text[: max_prompt_chars - 1] + "…"
    return text


def _parse_reflection(content: str, *, max_reason_chars: int) -> tuple[str, str]:
    """解析模型输出 → ``(category, reason)``；解析不了就归到 ``other``，原文当原因。"""
    text = str(content or "").strip()
    if not text:
        return "other", "（模型没有返回反思内容）"

    candidate = text
    if candidate.startswith("```"):  # 容忍 ```json ... ``` 围栏
        candidate = candidate.strip("`").strip()
        if candidate.lower().startswith("json"):
            candidate = candidate[4:].strip()

    start, end = candidate.find("{"), candidate.rfind("}")
    if start != -1 and end > start:
        try:
            data = json.loads(candidate[start : end + 1])
        except (TypeError, ValueError):
            data = None
        if isinstance(data, Mapping):
            category = str(data.get("category") or "").strip()
            reason = str(data.get("reason") or "").strip()
            if category not in REFLECTION_CATEGORIES:
                category = "other"
            if reason:
                return category, _clip(reason, max_reason_chars)
    return "other", _clip(text, max_reason_chars)


@dataclass(frozen=True)
class Reflection:
    """一次失败复盘的产物（已写入 failure_case 表）。"""

    id: int
    task: str
    category: str
    reason: str
    attempts: int = 0
    steps: str = ""

    @property
    def label(self) -> str:
        return REFLECTION_CATEGORIES.get(self.category, REFLECTION_CATEGORIES["other"])

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "task": self.task,
            "category": self.category,
            "label": self.label,
            "reason": self.reason,
            "attempts": self.attempts,
            "steps": self.steps,
        }


class ReflectionStore:
    """失败案例表的读写（SQLite；默认与长期记忆同库 ``data/memory.db``）。

    线程模型与 ``LongTermMemory`` 一致：一条连接 + ``RLock`` + ``check_same_thread=False``。
    """

    def __init__(self, db_path: str | Path | None = None) -> None:
        self.db_path = Path(db_path) if db_path is not None else app_config.DATA_DIR / "memory.db"
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            try:
                self._conn.execute("PRAGMA journal_mode=WAL")
                self._conn.execute("PRAGMA busy_timeout=5000")
            except sqlite3.Error:
                logger.warning("[reflection] 设置 WAL/busy_timeout 失败，按默认日志模式继续")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS failure_case (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    task       TEXT NOT NULL,
                    category   TEXT NOT NULL,
                    reason     TEXT NOT NULL,
                    attempts   INTEGER NOT NULL DEFAULT 0,
                    steps      TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                )
                """
            )
            self._conn.commit()

    def add(
        self,
        task: str,
        category: str,
        reason: str,
        *,
        attempts: int = 0,
        steps: str = "",
        created_at: str | None = None,
    ) -> int:
        """写一条失败案例，返回自增 id；未知 category 归到 ``other``。"""
        cat = category if category in REFLECTION_CATEGORIES else "other"
        when = created_at or datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO failure_case(task, category, reason, attempts, steps, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (str(task), cat, str(reason), int(attempts), str(steps), when),
            )
            self._conn.commit()
            return int(cur.lastrowid or 0)

    def recent(self, limit: int = 20) -> list[dict[str, Any]]:
        """最近 ``limit`` 条失败案例（新的在前）。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, task, category, reason, attempts, steps, created_at "
                "FROM failure_case ORDER BY id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        return [dict(row) for row in rows]

    def count(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) AS n FROM failure_case").fetchone()
        return int(row["n"])

    def category_counts(self) -> dict[str, int]:
        """按分类聚合（论文失败案例表直接用）。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT category, COUNT(*) AS n FROM failure_case GROUP BY category ORDER BY n DESC"
            ).fetchall()
        return {str(row["category"]): int(row["n"]) for row in rows}

    def clear(self) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM failure_case")
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except sqlite3.Error:
                logger.exception("[reflection] 关闭连接失败")

    def __enter__(self) -> "ReflectionStore":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


class FailureReflector:
    """用 LLM 给失败任务做一次复盘并落库；**任何意外都只记日志，不向外抛异常**。"""

    def __init__(
        self,
        llm: Any,
        store: ReflectionStore,
        *,
        max_reason_chars: int = DEFAULT_MAX_REASON_CHARS,
        max_task_chars: int = DEFAULT_MAX_TASK_CHARS,
        max_step_chars: int = DEFAULT_MAX_STEP_CHARS,
        max_prompt_chars: int = DEFAULT_MAX_PROMPT_CHARS,
    ) -> None:
        self.llm = llm
        self.store = store
        self.max_reason_chars = max_reason_chars
        self.max_task_chars = max_task_chars
        self.max_step_chars = max_step_chars
        self.max_prompt_chars = max_prompt_chars

    def reflect(self, task: str, result: AgentResult) -> Reflection | None:
        """失败 → 调一次 LLM 自评 → 写 ``failure_case`` → 返回 ``Reflection``。

        成功任务（``result.ok is True``）直接返回 ``None``，不调用模型、不写库。
        """
        if getattr(result, "ok", True):
            return None

        user_prompt = _build_user_prompt(
            task,
            result,
            max_task_chars=self.max_task_chars,
            max_step_chars=self.max_step_chars,
            max_prompt_chars=self.max_prompt_chars,
        )
        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ]
        try:
            resp = self.llm.chat(messages, tools=None)
        except Exception:  # 断网 / 超时 / 剧本放完：复盘失败不影响主流程
            logger.exception("[reflection] 调用模型复盘失败，已跳过")
            return None

        content = ""
        if isinstance(resp, Mapping):
            content = str(resp.get("content") or "")
        category, reason = _parse_reflection(content, max_reason_chars=self.max_reason_chars)
        steps = _summarize_trace(result.trace, self.max_step_chars)

        try:
            row_id = self.store.add(task, category, reason, attempts=result.attempts, steps=steps)
        except Exception:  # 写库失败同样不能拖垮调用方
            logger.exception("[reflection] 写入失败案例表出错，已跳过")
            return None

        return Reflection(
            id=row_id,
            task=str(task),
            category=category,
            reason=reason,
            attempts=int(result.attempts),
            steps=steps,
        )
