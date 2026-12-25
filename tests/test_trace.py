"""agent/trace.py 的单元测试：签名归一化、Step/AgentResult、JSONL 追加。"""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor

import pytest

import agent.trace as trace_module
from agent.trace import AgentResult, JsonlTrace, Step, make_signature, normalize_args


def test_signature_normalizes_key_order_and_whitespace():
    a = make_signature("read_file", {"path": "notes.md", "start_line": 2})
    b = make_signature("read_file", {"start_line": 2, "path": "notes.md"})
    assert a == b
    assert a == 'read_file|{"path":"notes.md","start_line":2}'

    nested_a = make_signature("x", {"opts": {"b": 2, "a": 1}})
    nested_b = make_signature("x", {"opts": {"a": 1, "b": 2}})
    assert nested_a == nested_b


def test_signature_keeps_value_changes_and_tool_name():
    assert make_signature("get_weather", {"city": "襄阳"}) != make_signature(
        "get_weather", {"city": "武汉"}
    )
    assert make_signature("get_weather", {"city": "襄阳"}) != make_signature(
        "hot_news", {"city": "襄阳"}
    )
    assert "襄阳" in normalize_args({"city": "襄阳"})  # ensure_ascii=False，便于肉眼读日志


def test_step_autofills_signature_and_validates_status():
    step = Step(idx=0, call_id="call_1", tool="read_file", args={"path": "a.txt"}, status="ok")
    assert step.signature == 'read_file|{"path":"a.txt"}'

    explicit = Step(idx=1, tool="t", signature="custom")
    assert explicit.signature == "custom"

    with pytest.raises(ValueError, match="Step.status"):
        Step(idx=0, tool="t", status="unknown")  # type: ignore[arg-type]

    for status in ("ok", "error", "blocked", "rejected", "parse_error"):
        assert Step(idx=0, tool="t", status=status).status == status  # type: ignore[arg-type]


def test_step_to_dict_has_all_contract_fields():
    step = Step(
        idx=2,
        call_id="call_x",
        tool="write_file",
        args={"path": "notes/a.md", "content": "hi"},
        status="rejected",
        output="",
        elapsed=0.12345,
        result="[已取消] 用户拒绝了操作",
    )
    data = step.to_dict()
    assert list(data) == [
        "idx",
        "call_id",
        "tool",
        "args",
        "status",
        "output",
        "elapsed",
        "signature",
        "result",
        "artifacts",
    ]
    assert data["elapsed"] == 0.123
    assert data["signature"].startswith("write_file|")
    json.dumps(data, ensure_ascii=False)  # 必须能直接序列化


def test_step_artifacts_default_empty_normalize_and_round_trip():
    assert Step(idx=0, tool="t").artifacts == []
    assert Step(idx=0, tool="t", artifacts=None).artifacts == []  # type: ignore[arg-type]

    step = Step(idx=0, tool="write_file", artifacts=["D:/out/a.txt", "D:/out/b.md"])
    data = step.to_dict()
    assert data["artifacts"] == ["D:/out/a.txt", "D:/out/b.md"]
    assert data["artifacts"] is not step.artifacts  # 拷贝：改 dict 不会污染 Step

    # 旧 trace 记录里没有 artifacts 键：按字段重建 Step 时给默认空列表
    old_record = {k: v for k, v in data.items() if k != "artifacts"}
    assert Step(**old_record).artifacts == []


def test_agent_result_to_dict_serializes_trace():
    step = Step(idx=0, call_id="c1", tool="get_weather", args={"city": "襄阳"}, output="晴")
    res = AgentResult(
        answer="今天晴",
        ok=True,
        trace=[step],
        attempts=1,
        elapsed=1.23456,
        model="mock",
        temperature=0.0,
        usage={"total_tokens": 42},
    )
    data = res.to_dict()
    assert data["answer"] == "今天晴"
    assert data["attempts"] == 1
    assert data["elapsed"] == 1.235
    assert data["steps"][0]["tool"] == "get_weather"
    json.dumps(data, ensure_ascii=False)


def test_jsonl_write_appends_one_line_per_task_with_required_fields(tmp_path):
    path = tmp_path / "nested" / "trace.jsonl"
    writer = JsonlTrace(path, git_commit="abc1234")

    step1 = Step(idx=0, call_id="c1", tool="read_file", args={"path": "a.txt"}, status="ok", elapsed=0.01)
    res1 = AgentResult(
        answer="第一行\n第二行",  # 消息里的换行不能被写成两条 JSONL
        ok=True,
        trace=[step1],
        attempts=1,
        elapsed=0.5,
        model="test-model",
        temperature=0.0,
        usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    )
    step2 = Step(idx=0, call_id="c2", tool="write_file", args={"path": "b.txt"}, status="rejected")
    res2 = AgentResult(answer="已取消", ok=False, trace=[step2], attempts=1, error="用户拒绝")

    record1 = writer.write("读取文件", res1)
    writer.write("写文件", res2)

    raw = path.read_bytes()
    assert raw.count(b"\n") == 2  # 两条记录、两行
    assert b"\r" not in raw  # 二进制追加，Windows 也不产生 CRLF
    assert "读取文件".encode("utf-8") in raw  # ensure_ascii=False

    lines = raw.decode("utf-8").splitlines()
    parsed = [json.loads(line) for line in lines]
    assert [p["task"] for p in parsed] == ["读取文件", "写文件"]

    required = {
        "ts",
        "git_commit",
        "model",
        "temperature",
        "usage",
        "task",
        "ok",
        "answer",
        "error",
        "attempts",
        "steps",
        "elapsed",
    }
    assert required <= set(parsed[0])
    assert parsed[0] == record1
    assert parsed[0]["git_commit"] == "abc1234"
    assert parsed[0]["model"] == "test-model"
    assert parsed[0]["temperature"] == 0.0
    assert parsed[0]["usage"]["total_tokens"] == 15
    assert parsed[0]["attempts"] == 1
    assert parsed[0]["steps"][0]["signature"] == step1.signature
    assert parsed[0]["answer"] == "第一行\n第二行"
    assert parsed[1]["steps"][0]["status"] == "rejected"


def test_jsonl_uses_detected_commit_when_not_injected(tmp_path, monkeypatch):
    monkeypatch.setattr(trace_module, "_detect_git_commit", lambda: "deadbeef")
    writer = JsonlTrace(tmp_path / "trace.jsonl")
    res = AgentResult(answer="ok", ok=True)
    assert writer.write("t", res)["git_commit"] == "deadbeef"
    # 探测一次后缓存，不再重复起子进程
    writer._git_commit = "cached"
    assert writer.build_record("t", res)["git_commit"] == "cached"


def test_jsonl_write_raises_when_target_is_not_writable(tmp_path):
    bad_path = tmp_path / "a_directory"
    bad_path.mkdir()
    with pytest.raises(OSError):
        JsonlTrace(bad_path, git_commit="x").write("t", AgentResult(answer="", ok=False))


def test_jsonl_write_is_thread_safe_in_process(tmp_path):
    path = tmp_path / "trace.jsonl"
    writer = JsonlTrace(path, git_commit="x")

    def one(i: int) -> None:
        writer.write(f"task-{i}", AgentResult(answer=str(i), ok=True, attempts=0))

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(one, range(20)))

    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 20
    parsed = [json.loads(line) for line in lines]
    assert sorted(p["task"] for p in parsed) == sorted(f"task-{i}" for i in range(20))