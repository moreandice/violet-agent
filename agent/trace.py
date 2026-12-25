"""Trace 数据模型与 JSONL 落盘。

三个对象（对应指导书 3.4 / 附录 B）：
- ``Step``：一次工具调用的尝试记录。**所有尝试都要进 trace**（成功、工具报错、被防护拦截、
  被用户拒绝、参数 JSON 解析失败），否则「最近 2 次签名相同」的重复检测看不到失败历史。
- ``AgentResult``：一次任务的结果（答复、是否成功、完整 trace、尝试次数、耗时、模型元数据）。
- ``JsonlTrace``：把一次任务追加成一行 JSONL；每行带 git_commit / model / temperature /
  usage / attempts / steps / elapsed，保证评测数字能指回具体代码版本。

设计要点（面试可讲）：
- ``signature`` 不手写：由 ``make_signature(tool, args)`` 用「工具名 + 规范化 JSON」生成。
  ``sort_keys=True`` + 压缩分隔符，所以 ``{"a":1,"b":2}`` 和 ``{"b":2,"a":1}`` 是同一个签名。
- ``status`` 是固定集合，写错立即 ``ValueError``：状态是统计指标（成功率 / 拦截率 / 拒绝率）
  的口径，不能靠写字符串的人自觉。
- ``artifacts`` 是工具写出的产物文件绝对路径（只有 write_file / document_writer 这类写工具会填）：
  ``ToolResult.artifacts`` → ``Step.artifacts`` → ``to_dict()`` → UI 侧栏产物卡片 / trace JSONL 一路带下去。
  旧 trace 记录里没有这个键，读的时候用 ``.get("artifacts") or []`` 兼容。
- JSONL 用二进制追加并显式 ``encode("utf-8")``：Windows 不会把 ``\n`` 变成 ``\r\n``，
  ``json.dumps`` 会把消息里的换行转义掉，保证「一条记录 = 一行」。
"""

from __future__ import annotations

import json
import subprocess
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

__all__ = [
    "StepStatus",
    "STEP_STATUSES",
    "Step",
    "AgentResult",
    "JsonlTrace",
    "normalize_args",
    "make_signature",
]

StepStatus = Literal["ok", "error", "blocked", "rejected", "parse_error"]
STEP_STATUSES: frozenset[str] = frozenset({"ok", "error", "blocked", "rejected", "parse_error"})


def normalize_args(args: Any) -> str:
    """把参数变成稳定的 JSON 文本：键排序、无多余空格、保留中文。"""
    return json.dumps(
        args,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )


def make_signature(tool: str, args: Any) -> str:
    """重复调用检测用的签名：``工具名|规范化参数``。

    只归一化参数写法（键顺序 / 空白），不替模型改参数内容——把 city 从「襄阳」改成「武汉」
    应当被算作不同调用；改键顺序或缩进则算同一调用。
    """
    return f"{tool}|{normalize_args(args)}"


@dataclass
class Step:
    """一次工具尝试。idx 由循环层按尝试顺序从 0 开始编号。"""

    idx: int
    call_id: str = ""
    tool: str = ""
    args: dict[str, Any] = field(default_factory=dict)
    status: StepStatus = "ok"
    output: str = ""
    elapsed: float = 0.0
    signature: str = ""
    result: str = ""
    artifacts: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.status not in STEP_STATUSES:
            raise ValueError(
                f"非法 Step.status={self.status!r}，必须是 {sorted(STEP_STATUSES)} 之一"
            )
        if self.args is None:
            self.args = {}
        if not self.signature:
            self.signature = make_signature(self.tool, self.args)
        # 产物路径统一成 str 列表（None / 空都归一成 []），下游 UI / JSONL 不用再做空值判断
        self.artifacts = [str(p) for p in (self.artifacts or []) if str(p)]

    def to_dict(self) -> dict[str, Any]:
        """转成可 JSON 序列化的字典（键顺序即肉眼阅读顺序）。"""
        return {
            "idx": self.idx,
            "call_id": self.call_id,
            "tool": self.tool,
            "args": self.args,
            "status": self.status,
            "output": self.output,
            "elapsed": round(float(self.elapsed), 3),
            "signature": self.signature,
            "result": self.result,
            "artifacts": list(self.artifacts),
        }


@dataclass
class AgentResult:
    """一次任务的最终结果。

    ``attempts`` 是「尝试次数」，包含被拦截、被拒绝、参数解析失败——不是成功步数。
    它应该等于 ``len(trace)``；循环层每处理一个 tool_call 就 +1 并 append 一条 Step。
    """

    answer: str
    ok: bool
    trace: list[Step] = field(default_factory=list)
    attempts: int = 0
    elapsed: float = 0.0
    model: str = ""
    temperature: float | None = None
    usage: dict[str, Any] = field(default_factory=dict)
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "answer": self.answer,
            "ok": self.ok,
            "attempts": self.attempts,
            "elapsed": round(float(self.elapsed), 3),
            "model": self.model,
            "temperature": self.temperature,
            "usage": self.usage,
            "error": self.error,
            "steps": [step.to_dict() for step in self.trace],
        }


def _detect_git_commit(timeout: float = 2.0) -> str:
    """取当前仓库短 commit；任何失败都返回 ``"unknown"``，不让日志拖垮主流程。"""
    try:
        import app_config

        root = app_config.ROOT
    except Exception:
        root = Path(__file__).resolve().parents[1]

    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"

    commit = (proc.stdout or "").strip()
    return commit if proc.returncode == 0 and commit else "unknown"


class JsonlTrace:
    """JSONL 归档器：一次任务追加一行，进程内加锁避免多线程写串行。"""

    def __init__(
        self,
        path: str | Path | None = None,
        *,
        git_commit: str | None = None,
    ) -> None:
        if path is None:
            import app_config

            path = app_config.DATA_DIR / "trace.jsonl"
        self.path = Path(path)
        self._git_commit = git_commit
        self._lock = threading.Lock()

    @property
    def git_commit(self) -> str:
        if self._git_commit is None:
            self._git_commit = _detect_git_commit()
        return self._git_commit

    def build_record(self, task: str, res: AgentResult) -> dict[str, Any]:
        """组装单行记录（不写盘，方便测试与评测 harness 复用）。"""
        return {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "git_commit": self.git_commit,
            "model": res.model,
            "temperature": res.temperature,
            "usage": res.usage,
            "task": task,
            "ok": res.ok,
            "answer": res.answer,
            "error": res.error,
            "attempts": res.attempts,
            "steps": [step.to_dict() for step in res.trace],
            "elapsed": round(float(res.elapsed), 3),
        }

    def write(self, task: str, res: AgentResult) -> dict[str, Any]:
        """追加一行 JSONL 并返回写入的记录。写盘失败会抛 OSError（不能静默丢实验数据）。"""
        record = self.build_record(task, res)
        payload = (json.dumps(record, ensure_ascii=False, default=str) + "\n").encode("utf-8")

        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path, "ab") as fh:
                fh.write(payload)
        return record