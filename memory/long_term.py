"""长期记忆：SQLite 用户画像 + FTS5 成功经验库（对应指导书 3.6 / 10.2）。

两张表同库（默认 ``data/memory.db``）：

- ``user_profile(key TEXT PRIMARY KEY, value TEXT)``：**固定 4 个 key** 的用户画像——
  ``用户`` / ``常用城市`` / ``常用目录`` / ``回答偏好``；``set_profile`` 有白名单，写别的
  key 直接 ``ValueError``（``PROFILE_KEYS``）。第 4 个槽位以前叫「常调用工具」，现在已废弃：
  打开旧库时会把那一行删掉，表里只留这 4 个槽位（``LEGACY_PROFILE_KEYS``）。
- ``experience USING fts5(task, steps, task_raw UNINDEXED, tokenize='unicode61')``：
  多步且成功的任务才写入；``task`` 存 bigram 串（给 FTS5 分词用），``steps`` 存
  ``tool(args) -> tool(args)``，``task_raw UNINDEXED`` 存任务原文——不参与索引，只用于
  ``build_context`` 时给人/模型看（bigram 串人读不懂）。UNINDEXED 是指导书两列基础上
  加的一列，不加也能跑，只是召回后拿不到原文。

为什么是 FTS5 而不是向量库（面试可讲）：
- ``sqlite3`` 是标准库、FTS5 自带，零额外依赖、零模型下载；
- 没有「距离阈值玄学」：词不命中就是空结果，不会硬塞一条「最相似」的经验进 prompt；
- 中文召回靠写入/查询前统一切 bigram（``unicode61`` 不切中文），再用 ``OR`` 连接；
- ``bm25()`` 返回**负值**，越负越相关，所以按它升序排就是最相关在前；
- ``max_bm25`` 阈值默认 ``None``（不标定就不过滤，第 5 周用实测数据标定）。

写入纪律：只有 ``ok=True`` 且成功步数 ≥ 2 才写成功路径；单步查询没有提炼价值，
失败路径不值得学（失败案例另存，不进提示词）。
"""

from __future__ import annotations

import re
import sqlite3
import threading
from pathlib import Path
from typing import Any, Sequence

import app_config
from agent.trace import Step, normalize_args
from core.logging_setup import logger

__all__ = [
    "LongTermMemory",
    "bigrams",
    "DEFAULT_DB_PATH",
    "MIN_OK_STEPS",
    "MAX_CONTEXT_CHARS",
    "PROFILE_KEYS",
    "MAX_PREFERENCE_CHARS",
    "LEGACY_PROFILE_KEYS",
]

#: 默认数据库路径：data/memory.db（.gitignore 已忽略 data/*.db）
DEFAULT_DB_PATH: Path = app_config.DATA_DIR / "memory.db"

#: 至少这么多步「成功」的 trace 才值得写入经验库（指导书：多步且成功）
MIN_OK_STEPS = 2

#: 注入 system prompt 的经验文本上限（字符）：经验块挂在 system 里不会被 trim，
#: 必须在源头截断，别让一条超长历史经验把预算吃光。
MAX_CONTEXT_CHARS = 600

#: 用户画像允许的 4 个固定 key（白名单，顺序就是拼进 prompt 的顺序）。
#: 画像不是自由 KV 表：``set_profile`` 只认这 4 个，写别的 key 直接 ``ValueError``，
#: 免得模型 / 旧代码随手加字段把这张只该有 4 行的表撑乱。
PROFILE_KEYS: tuple[str, ...] = ("用户", "常用城市", "常用目录", "回答偏好")

#: 「回答偏好」最多写多少个字：它是一句话的输出习惯（如「先给结论再展开讲」），
#: 不是小作文也不是自由 KV；写太长 ``set_profile`` 直接 ``ValueError``，别让画像把 system 预算吃光。
MAX_PREFERENCE_CHARS = 50

#: 旧版画像的废弃槽位：第 4 个 key 曾经是「常调用工具」，现在已经换成「回答偏好」。
#: 初始化时会把表里这个旧 key 的行删掉，保证画像表只剩固定 4 个槽位。
LEGACY_PROFILE_KEYS: tuple[str, ...] = ("常调用工具",)

_ASCII_TOKEN = re.compile(r"[\u4e00-\u9fff]+|[a-z0-9_.\-]+")


def bigrams(text: str) -> list[str]:
    """中文按二字切分、英文数字按单词：不装分词库也能被 FTS5 的 unicode61 命中。

    - 连续汉字按滑动窗口切成 bigram：``"襄阳天气" -> ["襄阳", "阳天", "天气"]``；
    - 单字中文原样保留（``"晴" -> ["晴"]``）；
    - 英文/数字/下划线/点/连字符按整词保留：``"Read_file" -> ["read_file"]``；
    - 其余字符（标点、空白、emoji）当分隔符丢弃。
    """
    tokens: list[str] = []
    for chunk in _ASCII_TOKEN.findall(str(text or "").lower()):
        if "\u4e00" <= chunk[0] <= "\u9fff":
            tokens += [chunk[i : i + 2] for i in range(len(chunk) - 1)] or [chunk]
        else:
            tokens.append(chunk)
    return tokens


class LongTermMemory:
    """SQLite 长期记忆：用户画像 + FTS5 经验库。

    线程模型：一条连接 + ``RLock``（``check_same_thread=False``）。UI 主线程创建、
    ``AgentWorker`` 工作线程读写都安全；所有 SQL 都在锁内执行。
    """

    def __init__(
        self,
        db_path: str | Path | None = None,
        *,
        max_bm25: float | None = None,
    ) -> None:
        """
        Args:
            db_path: 数据库文件路径；默认 ``data/memory.db``，测试传 ``tmp_path / "m.db"``。
            max_bm25: bm25 可接受上限（越负越相关）。``None`` = 不按分数过滤（未标定前不过滤）。
        """
        self.db_path = Path(db_path) if db_path is not None else DEFAULT_DB_PATH
        self.max_bm25 = max_bm25
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    # ------------------------------------------------------------ 建表

    def _init_schema(self) -> None:
        with self._lock:
            try:
                # WAL：读写不互斥，UI 线程读的同时工作线程可写；失败（如内存库）不影响功能
                self._conn.execute("PRAGMA journal_mode=WAL")
                self._conn.execute("PRAGMA busy_timeout=5000")
            except sqlite3.Error:
                logger.warning("[memory] 设置 WAL/busy_timeout 失败，按默认日志模式继续")
            self._conn.executescript(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS experience USING fts5(
                    task,
                    steps,
                    task_raw UNINDEXED,
                    tokenize='unicode61'
                );
                CREATE TABLE IF NOT EXISTS user_profile (
                    key   TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )
            # 旧库迁移：第 4 个画像槽位由「常调用工具」改成「回答偏好」，旧 key 的行直接删掉
            for old_key in LEGACY_PROFILE_KEYS:
                self._conn.execute("DELETE FROM user_profile WHERE key = ?", (old_key,))
            self._conn.commit()

    # ------------------------------------------------------------ 经验库：写

    def remember(self, task: str, trace: Sequence[Step], ok: bool) -> bool:
        """把「多步且成功」的任务写入经验库；返回是否真的新增了一条。

        不写的情况：任务本身失败、成功步骤 < 2、任务为空、同样的（任务, 步骤）已存在。
        任何 SQL 异常都记日志并返回 False——记忆是加分项，不能让主流程崩。
        """
        if not ok:
            return False
        task_text = str(task or "").strip()
        if not task_text:
            return False
        ok_steps = [
            s for s in (trace or ())
            if getattr(s, "status", "") == "ok" and getattr(s, "tool", "")
        ]
        if len(ok_steps) < MIN_OK_STEPS:
            return False
        tokens = bigrams(task_text)
        if not tokens:
            return False

        task_bigram = " ".join(tokens)
        steps_text = " -> ".join(
            f"{s.tool}({normalize_args(getattr(s, 'args', {}))})" for s in ok_steps
        )
        with self._lock:
            try:
                exists = self._conn.execute(
                    "SELECT 1 FROM experience WHERE task = ? AND steps = ? LIMIT 1",
                    (task_bigram, steps_text),
                ).fetchone()
                if exists:
                    return False
                self._conn.execute(
                    "INSERT INTO experience(task, steps, task_raw) VALUES (?, ?, ?)",
                    (task_bigram, steps_text, task_text),
                )
                self._conn.commit()
            except sqlite3.Error:
                logger.exception("[memory] 写入经验库失败")
                return False
        return True

    # ------------------------------------------------------------ 经验库：查

    def search(self, query: str, limit: int = 1) -> list[dict[str, Any]]:
        """按 bigram 召回经验，bm25 升序（越负越相关），默认只取 top1。

        返回 ``[{"task": 原文, "steps": ..., "score": bm25}]``；没有词命中返回 ``[]``
        （不会「硬凑一条」）；``max_bm25`` 非空时只保留 ``score <= max_bm25`` 的行。
        """
        tokens = list(dict.fromkeys(bigrams(query)))  # 去重但保持出现顺序
        if not tokens or limit < 1:
            return []
        match_expr = " OR ".join(f'"{t}"' for t in tokens)
        sql = (
            "SELECT task, steps, task_raw, score FROM ("
            "  SELECT task, steps, task_raw, bm25(experience) AS score"
            "  FROM experience WHERE experience MATCH ?"
            ")"
        )
        params: list[Any] = [match_expr]
        if self.max_bm25 is not None:
            sql += " WHERE score <= ?"
            params.append(float(self.max_bm25))
        sql += " ORDER BY score LIMIT ?"
        params.append(int(limit))

        with self._lock:
            try:
                rows = self._conn.execute(sql, params).fetchall()
            except sqlite3.Error:
                logger.exception("[memory] 检索经验库失败")
                return []
        return [
            {
                "task": row["task_raw"] or row["task"],
                "steps": row["steps"],
                "score": float(row["score"]),
            }
            for row in rows
        ]

    def count(self) -> int:
        """经验库条数（评测/自检用）。"""
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) AS n FROM experience").fetchone()
        return int(row["n"])

    def clear_experience(self) -> None:
        """清空经验库（评测做 E1 消融时重置用）。"""
        with self._lock:
            self._conn.execute("DELETE FROM experience")
            self._conn.commit()

    # ------------------------------------------------------------ 用户画像

    def set_profile(self, key: str, value: str) -> None:
        """写一条画像键值（存在则覆盖）。

        key 只允许 ``PROFILE_KEYS`` 里的 4 个固定槽位（用户 / 常用城市 / 常用目录 /
        回答偏好），其它一律 ``ValueError``：画像表不接受自由 key；已经废弃的旧 key
        （``LEGACY_PROFILE_KEYS``）同样不认。``回答偏好`` 最多 ``MAX_PREFERENCE_CHARS``
        个字，写空串表示清掉这条偏好。
        """
        k = str(key or "").strip()
        if not k:
            raise ValueError("profile key 不能为空")
        if k not in PROFILE_KEYS:
            raise ValueError(
                f"未知的画像 key {k!r}：只允许 {' / '.join(PROFILE_KEYS)} 这 {len(PROFILE_KEYS)} 个"
            )
        v = str(value if value is not None else "").strip()
        if k == "回答偏好" and len(v) > MAX_PREFERENCE_CHARS:
            raise ValueError(
                f"回答偏好 最多只能写 {MAX_PREFERENCE_CHARS} 个字（一句话说清即可），"
                f"收到 {len(v)} 个字"
            )
        with self._lock:
            self._conn.execute(
                "INSERT INTO user_profile(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (k, v),
            )
            self._conn.commit()

    def get_profile(self, key: str, default: str = "") -> str:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM user_profile WHERE key = ?", (str(key),)
            ).fetchone()
        return str(row["value"]) if row is not None else default

    def profile(self) -> dict[str, str]:
        """全部画像键值，按 ``PROFILE_KEYS`` 的固定顺序输出（只列库里真有的 key）。

        只认白名单里的 4 个槽位：就算有人绕过 ``set_profile`` 直接往表里塞了别的 key，
        这里也不会读出来、更不会拼进 prompt——画像永远最多 4 行。旧库里的废弃 key
        （``LEGACY_PROFILE_KEYS``）在初始化时已经被删掉了。
        """
        with self._lock:
            rows = self._conn.execute("SELECT key, value FROM user_profile").fetchall()
        data = {str(r["key"]): str(r["value"]) for r in rows}
        return {k: data[k] for k in PROFILE_KEYS if k in data}

    def delete_profile(self, key: str) -> None:
        """删一条画像（不受白名单限制：清理旧库里残留的自由 key 用）。"""
        with self._lock:
            self._conn.execute("DELETE FROM user_profile WHERE key = ?", (str(key),))
            self._conn.commit()

    # ------------------------------------------------------------ 拼提示词

    def build_context(self, query: str) -> str:
        """拼一段可挂进 system prompt 的中文文本：画像 + top1 相关经验。

        没有画像也没有命中就返回 ``""``（调用方据此决定不注入）；总长截断到
        ``MAX_CONTEXT_CHARS``，避免经验块撑爆上下文预算。
        """
        parts: list[str] = []
        prefs = self.profile()
        if prefs:
            parts.append("【用户画像】" + "；".join(f"{k}={v}" for k, v in prefs.items()))
        for hit in self.search(query, limit=1):
            parts.append(
                "【相关历史经验（仅供参考，与当前任务无关请忽略）】\n"
                f"历史任务：{hit['task']}\n"
                f"成功步骤：{hit['steps']}"
            )
        text = "\n".join(parts)
        if len(text) > MAX_CONTEXT_CHARS:
            text = text[: MAX_CONTEXT_CHARS - 1] + "…"
        return text

    # ------------------------------------------------------------ 生命周期

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except sqlite3.Error:
                logger.exception("[memory] 关闭连接失败")

    def __enter__(self) -> "LongTermMemory":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()
