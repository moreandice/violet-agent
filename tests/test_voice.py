"""voice_input.py 的离线测试：纯函数 / 静音端点 / 会话状态机 / 摘要播报。

不碰真麦克风、不加载真语音模型、不联网：模型与音频流都用假货注入。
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
from core.tts_summary import full_text_for_tts, is_read_aloud_request, summarize_for_tts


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


def _make_model_dir(tmp_path, names=("tokens.txt", "encoder.int8.onnx", "decoder.onnx", "joiner.int8.onnx")):
    """在 tmp_path 里造几个假模型文件（只建空文件，_get_model 只看文件名）。"""
    for name in names:
        (tmp_path / name).write_bytes(b"x")
    return tmp_path


def test_locate_model_files_prefers_int8_and_names_the_missing_one(tmp_path):
    _make_model_dir(tmp_path, ("tokens.txt", "encoder.onnx", "encoder.int8.onnx",
                               "decoder.onnx", "joiner.int8.onnx"))

    tokens, encoder, decoder, joiner = voice_input.locate_model_files(tmp_path)
    assert tokens == str(tmp_path / "tokens.txt")
    assert encoder.endswith("encoder.int8.onnx")  # 同类多个时优先 int8
    assert decoder.endswith("decoder.onnx")
    assert joiner.endswith("joiner.int8.onnx")

    (tmp_path / "joiner.int8.onnx").unlink()
    with pytest.raises(FileNotFoundError) as err:
        voice_input.locate_model_files(tmp_path)
    assert "无法识别" in str(err.value)
    assert "joiner" in str(err.value)

    with pytest.raises(FileNotFoundError) as err2:
        voice_input.locate_model_files(tmp_path / "empty")
    assert "无法识别" in str(err2.value)


def test_get_model_is_lazy_singleton(monkeypatch, tmp_path):
    created = []

    class FakeOnlineRecognizer:
        @staticmethod
        def from_transducer(**kwargs):
            created.append(kwargs)
            return "识别器"

    _make_model_dir(tmp_path)
    monkeypatch.setitem(
        sys.modules,
        "sherpa_onnx",
        types.SimpleNamespace(OnlineRecognizer=FakeOnlineRecognizer),
    )
    monkeypatch.setattr(app_config, "SHERPA_MODEL_DIR", tmp_path)

    first = voice_input._get_model()
    second = voice_input._get_model()
    assert first is second == "识别器"
    assert len(created) == 1  # 只加载一次
    assert created[0]["tokens"].endswith("tokens.txt")
    assert created[0]["encoder"].endswith("encoder.int8.onnx")
    assert created[0]["sample_rate"] == 16000
    assert created[0]["enable_endpoint_detection"] is True


def test_missing_model_gives_readable_error(monkeypatch, tmp_path):
    monkeypatch.setattr(app_config, "SHERPA_MODEL_DIR", tmp_path / "not-there")
    with pytest.raises(FileNotFoundError) as err:
        voice_input._get_model()
    assert "无法识别" in str(err.value)
    assert "Sherpa 模型未找到" in str(err.value)


def test_missing_model_is_reported_through_on_final(monkeypatch, tmp_path):
    monkeypatch.setattr(app_config, "SHERPA_MODEL_DIR", tmp_path / "not-there")
    finals = []
    voice_input.start_listening(on_final=finals.append)
    assert _wait_until(lambda: finals)
    assert finals[0].startswith("无法识别")
    assert "Sherpa 模型未找到" in finals[0]


# ---------------------------------------------------------------- sherpa-onnx 适配器


class FakeSherpaStream:
    """假 sherpa stream：记下喂进来的音频（采样率、采样点数）并通知假识别器。"""

    def __init__(self, recognizer):
        self.rec = recognizer
        self.audio = []

    def accept_waveform(self, sample_rate, samples):
        self.audio.append((sample_rate, len(samples)))
        self.rec._on_waveform(sample_rate, samples)


class FakeSherpaRecognizer:
    """假 OnlineRecognizer：每喂一块音频，解出来的文本按 texts 依次推进；可在第 endpoint_at 块报句尾。"""

    def __init__(self, texts=("今天", "今天襄阳"), endpoint_at=None):
        self.texts = list(texts)
        self.endpoint_at = endpoint_at
        self.fed = 0
        self.pending = 0  # 还要解几轮码
        self.text = ""
        self.endpoint = False
        self.decode_calls = 0
        self.resets = 0

    def create_stream(self):
        return FakeSherpaStream(self)

    def _on_waveform(self, sample_rate, samples):
        self.fed += 1
        self.pending += 1
        self.text = self.texts[min(self.fed - 1, len(self.texts) - 1)]
        self.endpoint = self.fed == self.endpoint_at

    def is_ready(self, stream):
        return self.pending > 0

    def decode_stream(self, stream):
        self.pending -= 1
        self.decode_calls += 1

    def is_endpoint(self, stream):
        return self.endpoint

    def get_result(self, stream):
        return self.text

    def reset(self, stream):
        self.resets += 1
        self.text = ""


def test_pcm16_to_float_scales_to_unit_range():
    assert voice_input.pcm16_to_float(b"") == []
    assert voice_input.pcm16_to_float(b"\x01") == []  # 不足一个采样
    assert voice_input.pcm16_to_float(_pcm(16384, 2)) == pytest.approx([0.5, 0.5])
    assert voice_input.pcm16_to_float(_pcm(-32768, 1)) == pytest.approx([-1.0])


def test_sherpa_adapter_partial_then_endpoint_piece():
    fake = FakeSherpaRecognizer(texts=("今天", "今天襄阳"), endpoint_at=2)
    adapter = voice_input.SherpaStreamRecognizer(fake)

    assert adapter.AcceptWaveform(_pcm(0, 1600)) is False  # 第 1 块：还没到句尾
    assert json.loads(adapter.PartialResult()) == {"partial": "今天"}

    assert adapter.AcceptWaveform(_pcm(0, 1600)) is True  # 第 2 块：识别器自己断出句尾
    assert json.loads(adapter.Result()) == {"text": "今天襄阳"}
    assert fake.resets == 1  # 断句后内部已 reset，接着识别下一句
    assert fake.decode_calls == 2

    # 音频按 16k、float 采样点喂给 sherpa：100ms 一块 = 1600 个采样
    assert adapter._stream.audio == [(16000, 1600), (16000, 1600)]


def test_sherpa_adapter_final_result_takes_remaining_text():
    fake = FakeSherpaRecognizer(texts=("今天襄阳天气怎么样",), endpoint_at=None)
    adapter = voice_input.SherpaStreamRecognizer(fake)

    assert adapter.AcceptWaveform(_pcm(0, 1600)) is False
    assert json.loads(adapter.FinalResult()) == {"text": "今天襄阳天气怎么样"}
    assert json.loads(adapter.FinalResult()) == {"text": ""}  # 取过就 reset 了


def test_record_loop_works_with_sherpa_adapter(monkeypatch):
    """_record_loop 不认 Vosk/sherpa，只认四个方法：接上真适配器 + 假 sherpa 也能跑通。"""
    fake = FakeSherpaRecognizer(texts=("今天", "今天襄阳天气"), endpoint_at=None)
    monkeypatch.setattr(voice_input, "_get_model", lambda: fake)
    monkeypatch.setattr(voice_input, "_open_stream", lambda: FakeStream([VOICED, VOICED] + [SILENCE] * 8))

    partials, finals = [], []
    voice_input.start_listening(on_partial=partials.append, on_final=finals.append)
    assert _wait_until(lambda: finals)
    assert partials == ["今天", "今天襄阳天气"]
    assert finals == ["今天襄阳天气"]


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
    assert finals == ["今天襄阳天气怎么样"]  # 终稿：去掉了词间空格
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


def test_summarize_reads_short_answer_in_full():
    """10.15：短回答（句数 ≤ max_sentences 或 总字数 ≤ max_chars）整篇全念，不再「只念前 2 句」。"""
    text = "已生成报错记录。文件在 workspace 目录里。第三句也念。第四句也念。"
    assert len(text) <= 100
    assert summarize_for_tts(text) == text             # 4 句但只有 38 字 → 全念
    assert summarize_for_tts(text, max_sentences=2) == text
    # 2 句各 60 字（总 122 字 ≤ 300）→ 全念
    two_long = "甲" * 60 + "。" + "乙" * 60 + "。"
    assert summarize_for_tts(two_long) == two_long
    # 把句数上限调到 1、字数阈值也调小 → 才进入「首句 + 省略提示」
    assert (
        summarize_for_tts("第一句。第二句。", max_sentences=1, max_chars=5)
        == "第一句。中间内容请查看回复区。"
    )


def test_summarize_long_answer_keeps_first_and_tail_with_hint():
    """10.15：长回答（>2 句且 >300 字）→ 首句 + 尾句 + 「中间内容请查看回复区。」"""
    text = "".join(f"第{i}句话凑字数，把总字数撑过三百的预算。" for i in range(1, 17))
    assert len(text) > 300                      # 12.28 起字数线是 300（旧线 100）
    got = summarize_for_tts(text)
    assert got == (
        "第1句话凑字数，把总字数撑过三百的预算。"
        "第16句话凑字数，把总字数撑过三百的预算。"
        "中间内容请查看回复区。"
    )
    assert "第4句" not in got and "第5句" not in got
    assert "…" not in got and len(got) < len(text)


def test_summarize_default_threshold_raised_to_300_chars():
    """12.28：整篇全念的字数线 100 → 300（150~250 字的热点 / 天气回答不再被砍成首尾两句）。"""
    from core.tts_summary import FULL_READ_MAX_CHARS, FULL_READ_MAX_SENTENCES

    assert (FULL_READ_MAX_SENTENCES, FULL_READ_MAX_CHARS) == (2, 300)

    # 8 句 240 字：> 2 句，但 ≤ 300 字 → 整篇全念（换算成旧线 100 字时会被摘要）
    text = "".join(
        f"第{i}句话凑字数，把总字数撑到二百五十左右看看能不能全念出来。" for i in range(1, 9)
    )
    assert 200 < len(text) <= FULL_READ_MAX_CHARS
    assert summarize_for_tts(text) == text

    # 11 句 332 字：过线 → 回到「首句 + 尾句 + 提示」
    many = "".join(
        f"第{i}句话凑字数，把总字数撑到二百五十左右看看能不能全念出来。" for i in range(1, 12)
    )
    assert len(many) > FULL_READ_MAX_CHARS
    got = summarize_for_tts(many)
    assert got.startswith("第1句话") and "第11句话" in got
    assert "第5句话" not in got and got.endswith("中间内容请查看回复区。")


def test_summarize_tail_prefers_labeled_section_sentence():
    """尾句优先取「带小节标签」的口播句（下周计划，…）——比孤立的最后一条 bullet 更像结论。"""
    report = (
        "# 周报\n\n"
        "## 一、本周完成\n"
        "- 完成 Agent 工具注册表重构，支持动态发现工具\n"
        "- 修复 TTS 长回复播报中断的问题\n"
        "- 补齐 45 条离线评测用例，覆盖单工具、多工具、文件产出和危险请求\n\n"
        "## 二、存在问题\n"
        "1. 语音合成冷启动耗时约 15 秒\n"
        "- 评测集覆盖面仍然不足，需要继续补充更多真实场景的样本\n\n"
        "## 三、下周计划\n"
        "- 补充危险请求拦截用例\n"
        "- 整理答辩材料\n"
    )
    # 12.28 字数线 100 → 300 后，这份 150 字的周报默认会全念；测「尾句怎么挑」要显式压预算
    got = summarize_for_tts(report, max_chars=100)
    assert got == (
        "周报，本周完成，完成 Agent 工具注册表重构，支持动态发现工具。"
        "下周计划，补充危险请求拦截用例。"
        "中间内容请查看回复区。"
    )
    assert "存在问题" not in got
    assert "修复 TTS 长回复播报中断的问题" not in got
    assert "整理答辩材料" not in got


def test_summarize_strips_markdown_and_code_block():
    """去 markdown 记号与代码块；4 句 46 字 ≤ 100 → 全念（10.15 起短回答不再截前两句）。"""
    text = (
        "## 已生成周报\n\n"
        "**文件**：`workspace/周报.docx`\n\n"
        "- 大小：2 KB\n"
        "- 页数：3\n\n"
        "```python\nprint(1)\n```\n\n"
        "如需修改请告诉我。"
    )
    got = summarize_for_tts(text, max_sentences=2)
    assert got == "已生成周报，文件：workspace/周报.docx。大小：2 KB。页数：3。如需修改请告诉我。"
    for mark in ("#", "*", "`", "print(1)"):
        assert mark not in got


def test_summarize_never_cuts_mid_sentence():
    """长回答只在整句边界抽取：不切半句、不补「…」；中间句整句省掉。"""
    text = "第一句话说完了。第二句话也不短。第三句话就超预算了。第四句话也超预算了。"
    got = summarize_for_tts(text, max_chars=10)      # 字数阈值压到 10：4 句 36 字 → 走首尾抽取
    assert got == "第一句话说完了。第四句话也超预算了。中间内容请查看回复区。"
    assert "第二句" not in got and "第三句" not in got
    assert "…" not in got and "第一句话说完了。" in got


def test_summarize_keeps_first_sentence_even_if_over_budget():
    """第 1 句本身就超预算 → 首句整句保留（不截半句、不补「…」），尾句照取。"""
    text = "这是一句特别长的话" * 20 + "。第二句。第三句结尾。第四句结尾。"
    got = summarize_for_tts(text, max_chars=80)
    assert got == "这是一句特别长的话" * 20 + "。第四句结尾。中间内容请查看回复区。"
    assert "第二句" not in got and "第三句" not in got
    assert "…" not in got


# ------------------------------------------------- 10.14 / 10.15：口播句断句 + 首尾摘要 + 朗读全文


def test_summarize_heading_does_not_eat_sentence_budget():
    """旧版：周报的 `# 标题` + `## 一、本周完成` 两行就把 2 句预算吃光 → 正文一句没念。"""
    report = (
        "# 本周工作周报（12.15-12.21）\n\n"
        "## 一、本周完成\n"
        "- 完成 Agent 工具注册表重构，支持动态发现工具\n"
        "- 修复 TTS 长回复播报中断的问题\n"
        "- 补齐 45 条离线评测用例，覆盖单工具、多工具、文件产出和危险请求\n\n"
        "## 二、存在问题\n"
        "1. 语音合成冷启动耗时约 15 秒\n"
        "- 评测集覆盖面仍然不足，需要继续补充更多真实场景的样本\n\n"
        "## 三、下周计划\n"
        "- 补充危险请求拦截用例\n"
        "- 整理答辩材料\n"
    )
    # 这份周报 150 字，默认（300 字线）会整篇全念 → 显式压预算，验的才是「标题不占句数」
    got = summarize_for_tts(report, max_chars=100)
    # 标题 + 小节名贴在第 1 句正文前面（序号「一、」剥掉），不单独占名额
    assert got.startswith("本周工作周报（12.15-12.21），本周完成，完成 Agent 工具注册表重构")
    assert "存在问题" not in got                      # 中间的小节整段被省掉
    assert "修复 TTS 长回复播报中断的问题" not in got
    assert got.endswith("下周计划，补充危险请求拦截用例。中间内容请查看回复区。")


def test_split_units_tagged_marks_section_labels():
    """`_split_units_tagged` 的第二个值：这句是不是由标题 / 小节名带出来的（选尾句时优先）。"""
    from core.tts_summary import _split_units_tagged

    assert _split_units_tagged("## 一、本周完成\n完成了三件事。\n## 二、下周计划\n继续写测试。") == [
        ("本周完成，完成了三件事。", True),
        ("下周计划，继续写测试。", True),
    ]
    assert _split_units_tagged("第一句。第二句。") == [("第一句。", False), ("第二句。", False)]


def test_summarize_section_label_attaches_to_next_sentence():
    text = "## 一、本周完成\n完成了三件事。\n## 二、下周计划\n继续写测试。"
    assert summarize_for_tts(text, max_sentences=4) == "本周完成，完成了三件事。下周计划，继续写测试。"


def test_summarize_heading_only_text_still_spoken():
    """只有标题没有正文（全是 pending）→ 也要念得出来，不能拼成空串。"""
    assert summarize_for_tts("## 本周完成", max_sentences=2) == "本周完成"


def test_full_text_for_tts_has_no_budget_and_strips_markdown():
    report = (
        "# 周报\n\n"
        "## 一、本周完成\n"
        "- 完成注册表重构，把工具注册表改成了动态发现，新增工具不用再改循环代码，插件式接入\n"
        "- 修复播报中断\n"
        "- 补齐四十五条离线评测用例并跑通全量回归测试，覆盖率明显提升，为答辩做好准备\n\n"
        "## 二、下周计划\n"
        "- 补评测用例\n"
        "- 整理答辩材料与演示脚本\n"
    )
    got = full_text_for_tts(report)
    assert got == (
        "周报，本周完成，完成注册表重构，把工具注册表改成了动态发现，新增工具不用再改循环代码，插件式接入。"
        "修复播报中断。"
        "补齐四十五条离线评测用例并跑通全量回归测试，覆盖率明显提升，为答辩做好准备。"
        "下周计划，补评测用例。"
        "整理答辩材料与演示脚本"
    )
    assert "#" not in got and "-" not in got
    # 默认预算下这份 112 字的周报现在也是全念（300 字线）；压到 100 字才看得出全文通道「不设预算」
    brief = summarize_for_tts(report, max_chars=100)
    assert got != brief and len(got) > len(brief)
    assert full_text_for_tts("") == "" and full_text_for_tts(None) == ""


def test_read_aloud_request_detection():
    assert is_read_aloud_request("朗读")
    assert is_read_aloud_request("把周报读一下")
    assert is_read_aloud_request("念一遍给我听")
    assert is_read_aloud_request("请读全文")
    assert not is_read_aloud_request("读取 D 盘的周报.docx")   # 单字「读」不算（那是让 Agent 去读文件）
    assert not is_read_aloud_request("不用朗读了")             # 否定优先
    assert not is_read_aloud_request("别念了")
    assert not is_read_aloud_request("周报写好了吗")
    assert not is_read_aloud_request("") and not is_read_aloud_request(None)
