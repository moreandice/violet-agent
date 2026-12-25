"""voice_input.py 的离线测试：纯函数 / 静音端点 / 会话状态机 / 摘要播报。

不碰真麦克风、不加载真 Vosk 模型、不联网：模型与音频流都用假货注入。
"""

from __future__ import annotations

import json
import struct
import sys
import threading
import time
import types

import pytest

import app_config
import voice_input
from core.tts_summary import summarize_for_tts


def _pcm(value: int, n: int = 1600) -> bytes:
    """造一块 n 个 int16 采样、幅度恒为 value 的 PCM（value=0 即静音）。"""
    return struct.pack(f"<{n}h", *([value] * n))


SILENCE = _pcm(0)
VOICED = _pcm(2000)


def _wait_until(predicate, timeout: float = 3.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


@pytest.fixture(autouse=True)
def _clean_state():
    voice_input.reset_state()
    yield
    voice_input.reset_state()


class FakeStream:
    """假麦克风：按列表吐音频块，吐完返回 b""（模拟流断开）。"""

    def __init__(self, chunks):
        self.chunks = list(chunks)
        self.closed = False
        self.reads = 0

    def read(self, frames):
        self.reads += 1
        return self.chunks.pop(0) if self.chunks else b""

    def close(self):
        self.closed = True


class RepeatingStream(FakeStream):
    """一直有声的假麦克风（模拟"用户还按着空格"：永远等不到静音端点）。"""

    def __init__(self, chunk: bytes = VOICED):
        super().__init__([])
        self.chunk = chunk

    def read(self, frames):
        self.reads += 1
        time.sleep(0.005)  # 别空转太凶
        return self.chunk


class FakeRecognizer:
    """假识别器：PartialResult 依次给 partials 里的文本，FinalResult 给终稿。"""

    def __init__(self, partials=("今天", "今天襄阳", "今天襄阳天气"), final="今天 襄阳 天气 怎么样"):
        self.partials = list(partials)
        self.final = final
        self.accepts = 0

    def AcceptWaveform(self, chunk):
        self.accepts += 1
        return False

    def PartialResult(self):
        if not self.partials:
            return json.dumps({"partial": ""})
        return json.dumps({"partial": self.partials[min(self.accepts - 1, len(self.partials) - 1)]})

    def Result(self):
        return json.dumps({"text": ""})

    def FinalResult(self):
        return json.dumps({"text": self.final})


def _install(monkeypatch, streams, recognizer=None):
    """把模型 / 麦克风流 / 识别器换成假货。

    streams 是列表：每开一次会话取下一个（只剩一个时重复用）。
    """
    recognizer = recognizer or FakeRecognizer()
    queue = list(streams)
    monkeypatch.setattr(voice_input, "_get_model", lambda: "fake-model")
    monkeypatch.setattr(voice_input, "_make_recognizer", lambda model: recognizer)
    monkeypatch.setattr(voice_input, "_open_stream", lambda: queue.pop(0) if len(queue) > 1 else queue[0])
    return recognizer


# ---------------------------------------------------------------- 纯函数


def test_parse_partial_and_final_tolerate_bad_payload():
    assert voice_input.parse_partial('{"partial": "今天 襄阳"}') == "今天襄阳"
    assert voice_input.parse_partial('{"partial": null}') == ""
    assert voice_input.parse_partial("不是 json") == ""
    assert voice_input.parse_partial("") == ""
    assert voice_input.parse_partial("[1, 2]") == ""
    assert voice_input.parse_final('{"text": "今天 晴"}') == "今天晴"
    assert voice_input.parse_final("") == ""
    assert voice_input.parse_final("{") == ""


def test_audio_rms_tells_silence_from_speech():
    assert voice_input.audio_rms(SILENCE) == 0.0
    assert voice_input.audio_rms(b"") == 0.0
    assert voice_input.audio_rms(b"\x01") == 0.0  # 不足一个采样，当静音
    assert voice_input.audio_rms(VOICED) == pytest.approx(2000.0)


def test_endpoint_needs_full_silence_only_after_voice():
    det = voice_input.EndpointDetector(silence_ms=800, threshold=400)
    assert det.silence_chunks == 8  # 800ms / 100ms 一块
    # 一开始全是静音（用户还没开口）：永远不算"说完"
    for _ in range(50):
        assert det.feed(SILENCE) is False
    assert det.feed(VOICED) is False
    assert det.voiced is True
    for _ in range(7):
        assert det.feed(SILENCE) is False
    assert det.feed(SILENCE) is True  # 第 8 块静音 → 断句
    assert det.total_ms == 59 * 100


def test_endpoint_voice_in_the_middle_resets_silence_run():
    det = voice_input.EndpointDetector(silence_ms=800, threshold=400)
    det.feed(VOICED)
    for _ in range(5):
        assert det.feed(SILENCE) is False
    assert det.feed(VOICED) is False
    assert det.silence_run == 0
    for _ in range(7):
        assert det.feed(SILENCE) is False
    assert det.feed(SILENCE) is True


# ---------------------------------------------------------------- 模型加载


def test_get_model_is_lazy_singleton(monkeypatch, tmp_path):
    created = []

    class FakeVoskModel:
        def __init__(self, path):
            created.append(path)

    monkeypatch.setitem(sys.modules, "vosk", types.SimpleNamespace(Model=FakeVoskModel))
    monkeypatch.setattr(app_config, "VOSK_MODEL_DIR", tmp_path)

    first = voice_input._get_model()
    second = voice_input._get_model()
    assert first is second
    assert created == [str(tmp_path)]  # 只加载一次


def test_missing_model_gives_readable_error(monkeypatch, tmp_path):
    monkeypatch.setattr(app_config, "VOSK_MODEL_DIR", tmp_path / "not-there")
    with pytest.raises(FileNotFoundError) as err:
        voice_input._get_model()
    assert "无法识别" in str(err.value)
    assert "Vosk 模型未找到" in str(err.value)


def test_missing_model_is_reported_through_on_final(monkeypatch, tmp_path):
    monkeypatch.setattr(app_config, "VOSK_MODEL_DIR", tmp_path / "not-there")
    finals = []
    voice_input.start_listening(on_final=finals.append)
    assert _wait_until(lambda: finals)
    assert finals[0].startswith("无法识别")
    assert "Vosk 模型未找到" in finals[0]


def test_microphone_error_is_reported_through_on_final(monkeypatch):
    def boom():
        raise OSError("PortAudio: device unavailable")

    monkeypatch.setattr(voice_input, "_get_model", lambda: "fake-model")
    monkeypatch.setattr(voice_input, "_make_recognizer", lambda model: FakeRecognizer())
    monkeypatch.setattr(voice_input, "_open_stream", boom)
    finals = []
    voice_input.start_listening(on_final=finals.append)
    assert _wait_until(lambda: finals)
    assert finals[0] == "无法识别：OSError: PortAudio: device unavailable"


# ---------------------------------------------------------------- 会话状态机


def test_partials_then_silence_endpoint_delivers_final_once(monkeypatch):
    stream = FakeStream([VOICED, VOICED] + [SILENCE] * 8 + [VOICED])
    _install(monkeypatch, [stream])
    partials, finals = [], []

    voice_input.start_listening(on_partial=partials.append, on_final=finals.append)

    assert _wait_until(lambda: finals)
    assert partials == ["今天", "今天襄阳", "今天襄阳天气"]
    assert finals == ["今天襄阳天气怎么样"]  # 终稿：去掉了 Vosk 的拼音间空格
    assert stream.closed is True
    assert len(stream.chunks) == 1  # 静音端点就跳出循环了：最后那块没再读
    assert voice_input.stop_and_recognize() == "今天襄阳天气怎么样"


def test_stop_listening_finalizes_when_endpoint_never_fires(monkeypatch):
    stream = RepeatingStream()
    _install(monkeypatch, [stream], FakeRecognizer(partials=("你", "你好")))
    partials, finals = [], []

    voice_input.start_listening(on_partial=partials.append, on_final=finals.append)
    assert _wait_until(lambda: len(partials) >= 2)
    assert finals == []  # 一直在说话：没有静音端点

    voice_input.stop_listening()  # 松开空格
    assert _wait_until(lambda: finals)
    assert finals == ["今天襄阳天气怎么样"]
    assert stream.closed is True


def test_stop_and_recognize_returns_final_text(monkeypatch):
    stream = RepeatingStream()
    _install(monkeypatch, [stream], FakeRecognizer(partials=("你",)))

    voice_input.start_listening()  # 不传回调：终稿只能从返回值拿
    assert voice_input.stop_and_recognize() == "今天襄阳天气怎么样"


def test_voice_input_async_calls_back_once(monkeypatch):
    stream = RepeatingStream()
    _install(monkeypatch, [stream], FakeRecognizer(partials=("你",)))
    got, done = [], threading.Event()

    voice_input.start_listening()
    voice_input.voice_input_async(lambda text: (got.append(text), done.set()))

    assert done.wait(3.0)
    assert got == ["今天襄阳天气怎么样"]


def test_cancel_listening_suppresses_final(monkeypatch):
    stream = RepeatingStream()
    _install(monkeypatch, [stream])
    partials, finals = [], []

    voice_input.start_listening(on_partial=partials.append, on_final=finals.append)
    assert _wait_until(lambda: partials)

    voice_input.cancel_listening()  # ESC
    assert _wait_until(lambda: stream.closed)
    time.sleep(0.05)
    assert finals == []  # 作废的会话不再回调终稿
    assert voice_input.stop_and_recognize() == voice_input.NO_SPEECH_TEXT


def test_no_speech_ends_with_readable_text(monkeypatch):
    stream = FakeStream([SILENCE] * 5)  # 一直静音，然后流断开
    _install(monkeypatch, [stream], FakeRecognizer(partials=(), final=""))
    finals = []

    voice_input.start_listening(on_final=finals.append)

    assert _wait_until(lambda: finals)
    assert finals == [voice_input.NO_SPEECH_TEXT]


def test_start_again_cancels_previous_session(monkeypatch):
    old_stream, new_stream = RepeatingStream(), FakeStream([VOICED] + [SILENCE] * 8)
    _install(monkeypatch, [old_stream, new_stream])
    old_finals, new_finals = [], []

    voice_input.start_listening(on_final=old_finals.append)
    time.sleep(0.05)  # 让旧会话先跑起来
    voice_input.start_listening(on_final=new_finals.append)

    assert _wait_until(lambda: new_finals)
    time.sleep(0.05)
    assert old_finals == []  # 旧会话被作废：不回调，免得串台
    assert new_finals == ["今天襄阳天气怎么样"]


# ---------------------------------------------------------------- 摘要播报


def test_summarize_keeps_short_answer_as_is():
    assert summarize_for_tts("好的，已为你生成周报。") == "好的，已为你生成周报。"
    assert summarize_for_tts("好") == "好"
    assert summarize_for_tts("") == ""
    assert summarize_for_tts(None) == ""


def test_summarize_keeps_at_most_max_sentences():
    text = "已生成报错记录。文件在 workspace 目录里。第三句话不该被念。第四句也不念。"
    assert summarize_for_tts(text, max_sentences=2) == "已生成报错记录。文件在 workspace 目录里。"
    # 默认预算就是 2 句 / 100 字（约 15 秒语音）：4 句回复只念前两句
    assert summarize_for_tts(text) == "已生成报错记录。文件在 workspace 目录里。"
    # 预算放宽才整篇念完
    assert summarize_for_tts(text, max_sentences=4) == text


def test_summarize_default_budget_is_100_chars():
    """默认 100 字：第 2 句放不下就整句不念（不切半句）。"""
    text = "甲" * 60 + "。" + "乙" * 60 + "。"
    got = summarize_for_tts(text)
    assert got == "甲" * 60 + "。"
    assert len(got) <= 100 and "…" not in got


def test_summarize_strips_markdown_and_code_block():
    text = (
        "## 已生成周报\n\n"
        "**文件**：`workspace/周报.docx`\n\n"
        "- 大小：2 KB\n"
        "- 页数：3\n\n"
        "```python\nprint(1)\n```\n\n"
        "如需修改请告诉我。"
    )
    got = summarize_for_tts(text, max_sentences=2)
    assert got == "已生成周报文件：workspace/周报.docx"
    for mark in ("#", "*", "`", "print(1)"):
        assert mark not in got


def test_summarize_cuts_at_sentence_boundary_never_mid_sentence():
    """超预算只整句截断：下一句放不下就整句不念，绝不把一句话切成半句。"""
    text = "第一句话说完了。第二句话也不短。第三句话就超预算了。"
    got = summarize_for_tts(text, max_chars=10)          # 只放得下第 1 句（8 字）
    assert got == "第一句话说完了。"
    assert not got.endswith("…") and "第二句" not in got


def test_summarize_keeps_first_sentence_even_if_over_budget():
    """第 1 句本身就超预算（没有更小的整句可念）→ 整句保留，不截半句、不补「…」。"""
    text = "这是一句特别长的话" * 20 + "。第二句不该被念。"
    got = summarize_for_tts(text, max_chars=80)
    assert got == "这是一句特别长的话" * 20 + "。"
    assert "…" not in got and "第二句" not in got
