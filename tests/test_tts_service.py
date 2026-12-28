"""TTS 冷启动优化（core/tts_service.py + core/tts.py 的就绪等待/预热）的离线测试。

不碰真 GPT-SoVITS、不联网、不加载 m2m100：HTTP 全部用假货替换。
"""

from __future__ import annotations

import sys
import threading
import time
import types

import pytest
import requests

import app_config
from core import tts_service


@pytest.fixture(autouse=True)
def _clean_tts_notify():
    """每个用例都从「没有订阅者、没有积压」开始，避免状态通知在用例之间串味。"""
    tts_service.reset_listeners()
    import main as _main

    _main._greeting_played = False   # 「开机问候已播过」的模块级标记：别把上一条用例的状态带进来
    yield
    tts_service.reset_listeners()
    _main._greeting_played = False


# ------------------------------------------------------------ is_ready / api_url


class _FakeResp:
    """任意 HTTP 响应：只要拿到它就算"9880 已经在监听"。"""

    status_code = 404
    content = b"{}"
    headers = {"Content-Type": "application/json"}


def test_api_url_uses_config_and_strips_trailing_slash(monkeypatch):
    monkeypatch.setattr(app_config, "TTS_API_URL", "http://127.0.0.1:9999/")
    assert tts_service.api_url() == "http://127.0.0.1:9999"


def test_is_ready_true_on_any_http_response(monkeypatch):
    """api_v2 没有注册 `/`，就绪后返回 404 —— 404 也算就绪（只要不是连接异常）。"""
    seen = {}

    def fake_get(url, timeout=None):
        seen["url"] = url
        return _FakeResp()

    monkeypatch.setattr(tts_service.SESSION, "get", fake_get)
    assert tts_service.is_ready() is True
    assert seen["url"].endswith("/")


def test_is_ready_false_when_connection_refused(monkeypatch):
    def boom(url, timeout=None):
        raise requests.exceptions.ConnectionError("refused")

    monkeypatch.setattr(tts_service.SESSION, "get", boom)
    assert tts_service.is_ready() is False


# ------------------------------------------------------------ wait_until_ready


def test_wait_until_ready_returns_true_as_soon_as_it_answers(monkeypatch):
    answers = iter([False, False, True])
    calls = {"n": 0}

    def fake_ready(timeout=1.0):
        calls["n"] += 1
        return next(answers)

    monkeypatch.setattr(tts_service, "is_ready", fake_ready)
    assert tts_service.wait_until_ready(5, interval=0.01) is True
    assert calls["n"] == 3


def test_wait_until_ready_gives_up_after_timeout(monkeypatch):
    monkeypatch.setattr(tts_service, "is_ready", lambda timeout=1.0: False)
    t0 = time.monotonic()
    assert tts_service.wait_until_ready(0.15, interval=0.01) is False
    assert time.monotonic() - t0 < 2.0  # 不会把预算当睡眠一次性睡完


# ------------------------------------------------------------ 冷启动窗口


@pytest.fixture(autouse=True)
def _clean_boot_window():
    tts_service.clear_started()
    yield
    tts_service.clear_started()


def test_mark_started_opens_a_boot_window():
    assert tts_service.elapsed_since_start() is None
    assert tts_service.boot_remaining() == 0.0
    tts_service.mark_started()
    assert tts_service.elapsed_since_start() is not None
    assert tts_service.boot_remaining() > 0.0


def test_boot_window_closes_after_budget(monkeypatch):
    monkeypatch.setattr(app_config, "TTS_READY_TIMEOUT", 30.0)
    tts_service.mark_started()
    tts_service._STARTED_AT = time.monotonic() - 31.0  # 假装已经拉起 31 秒
    assert tts_service.boot_remaining() == 0.0


# ------------------------------------------------------------ warm_up / 重试


class _FakeWav:
    status_code = 200
    content = b"RIFF" + b"\x00" * 600
    headers = {"Content-Type": "audio/wav"}


@pytest.fixture()
def tts_mod(monkeypatch, tmp_path):
    """import core.tts（现在是轻量的）+ 把输出目录挪到 tmp，别污染真 tts_output。"""
    import core.tts as tts

    (tmp_path / "cache").mkdir()
    (tmp_path / "permanent").mkdir()
    monkeypatch.setattr(tts, "OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr(tts, "CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(tts, "PERMANENT_DIR", str(tmp_path / "permanent"))
    monkeypatch.setattr(tts, "_WARMED", False)
    # 播报通道复位：排队清空 + 换一把新声音锁 + 丢掉工人线程引用 + 「有人在等」计数清零。
    # 播报是「一个队列 + 一个工人线程」的全局状态，不复位就会把上一条用例的活儿串到这一条。
    tts._reset_playback_state()
    yield tts
    tts._reset_playback_state()


def _fake_synth(tmp_path, calls):
    """假 synthesize：把假 wav 字节写进临时目录并返回路径（ensure_greeting_audio 会去读它）。"""

    def fake(text, lang, use_cache=True):
        calls.append((text, lang, use_cache))
        out = tmp_path / f"fake_{lang}_{len(calls)}.wav"
        out.write_bytes(b"RIFF" + text.encode("utf-8"))
        return str(out)

    return fake


def test_warm_up_generates_fixed_greeting_zh_permanently(tts_mod, tmp_path, monkeypatch):
    """就绪后预热的第一句固定为「客人您好，有什么可以帮助您？」：只合成中文一版并永久落盘。"""
    calls = []
    monkeypatch.setattr(tts_mod, "synthesize", _fake_synth(tmp_path, calls))

    cost = tts_mod.warm_up()
    assert isinstance(cost, float) and cost >= 0.0
    assert calls == [
        ("客人您好，有什么可以帮助您？", "zh", False),   # 必须绕过缓存，否则垫不掉 GPU 首句
    ]
    zh = tmp_path / "permanent" / "greeting_zh.wav"
    assert zh.is_file() and zh.read_bytes().startswith(b"RIFF")
    assert not (tmp_path / "permanent" / "greeting_ja.wav").exists()   # 日文版已删：不再预合成
    assert tts_mod.warm_up() is None   # 只预热一次
    assert len(calls) == 1


def test_greeting_is_chinese_only(tts_mod):
    """开机默认朗读语言就是 zh（/ja 只在当次会话生效），所以问候语只有中文一版。"""
    assert tts_mod.GREETING_TEXTS == {"zh": "客人您好，有什么可以帮助您？"}
    assert tts_mod.ensure_greeting_audio("ja") is None


def test_ensure_greeting_audio_skips_synthesis_when_already_saved(tts_mod, tmp_path, monkeypatch):
    saved = tmp_path / "permanent" / "greeting_zh.wav"
    saved.write_bytes(b"RIFF-saved")
    calls = []
    monkeypatch.setattr(tts_mod, "synthesize", _fake_synth(tmp_path, calls))

    assert tts_mod.ensure_greeting_audio("zh") == str(saved)
    assert calls == []


def test_ensure_greeting_audio_unknown_lang_returns_none(tts_mod):
    assert tts_mod.ensure_greeting_audio("en") is None


def test_warm_up_failure_is_quiet(tts_mod, monkeypatch):
    monkeypatch.setattr(tts_mod, "synthesize", lambda *a, **k: None)
    assert tts_mod.warm_up() is None


def test_warm_up_does_not_overwrite_saved_greeting(tts_mod, tmp_path, monkeypatch):
    """预热只负责「垫 GPU 首句」，不再改写 permanent 里的存档。

    开机问候现在一建好窗口就播（不等预热），预热跑的时候那个文件可能正被 winsound 播着 ——
    Windows 上覆盖被占用的文件会 PermissionError，而且覆盖也没收益（合成已经发生了）。
    """
    saved = tmp_path / "permanent" / "greeting_zh.wav"
    saved.write_bytes(b"RIFF-old-greeting")
    calls = []
    monkeypatch.setattr(tts_mod, "synthesize", _fake_synth(tmp_path, calls))

    assert tts_mod.warm_up() is not None
    assert calls == [("客人您好，有什么可以帮助您？", "zh", False)]   # 真合成照做（垫掉首句开销）
    assert saved.read_bytes() == b"RIFF-old-greeting"                # 但存档原样不动


def test_warm_up_yields_to_a_user_who_is_waiting_for_the_first_sentence(tts_mod, monkeypatch):
    """冷启动窗口里用户在等首句 → 预热让位（不抢单 worker），返回 0.0（= 让位，不是失败 None）。

    实测（2026-12-25 22:53）：用户首句 22:53:36 开始合成，看门线程的 warm_up 22:53:56~22:54:07
    占着同一个单 worker 10.8s —— 首句白等十几秒，这就是「卡住」。
    """
    monkeypatch.setattr(tts_service, "boot_remaining", lambda: 40.0)
    monkeypatch.setattr(tts_service, "is_ready", lambda timeout=1.0: False)
    waited: list = []
    monkeypatch.setattr(tts_service, "wait_until_ready", lambda timeout, interval=0.5: waited.append(timeout) or True)
    tts_service.notify_user_waiting(+1)          # 假装用户首句正在合成
    monkeypatch.setattr(
        tts_mod, "synthesize", lambda *a, **k: (_ for _ in ()).throw(AssertionError("不该抢着预热"))
    )

    assert tts_mod.warm_up() == 0.0
    assert waited == [40.0]                       # 先等就绪（等的时候用户那句也在队列里），再决定让不让
    assert tts_mod._WARMED is True                # 只让这一次：本会话里不会再预热


def test_warm_up_yields_even_when_service_is_already_ready(tts_mod, monkeypatch):
    """看门线程的真实路径是「等就绪 → 再 warm_up()」：这时 is_ready 已经是 True，让位判断照样要生效。

    （第一版把让位写在「还没就绪」的分支里 → 真实路径永远进不去，等于没修。）
    """
    monkeypatch.setattr(tts_service, "boot_remaining", lambda: 40.0)
    monkeypatch.setattr(tts_service, "is_ready", lambda timeout=1.0: True)   # 已经就绪
    monkeypatch.setattr(
        tts_service, "wait_until_ready", lambda *a, **k: (_ for _ in ()).throw(AssertionError("不该再等"))
    )
    tts_service.notify_user_waiting(+1)
    monkeypatch.setattr(
        tts_mod, "synthesize", lambda *a, **k: (_ for _ in ()).throw(AssertionError("不该抢着预热"))
    )

    assert tts_mod.warm_up() == 0.0


def test_warm_up_runs_normally_when_nobody_is_waiting(tts_mod, tmp_path, monkeypatch):
    """没人在等（正常开机路径）→ 照旧真合成一遍，把首句固定开销垫掉。"""
    monkeypatch.setattr(tts_service, "boot_remaining", lambda: 40.0)
    monkeypatch.setattr(tts_service, "is_ready", lambda timeout=1.0: False)
    monkeypatch.setattr(tts_service, "wait_until_ready", lambda timeout, interval=0.5: True)
    calls = []
    monkeypatch.setattr(tts_mod, "synthesize", _fake_synth(tmp_path, calls))

    assert tts_mod.warm_up() is not None          # 真预热：返回耗时（> 0 或者极小的 float），不是 0.0 的让位值
    assert calls == [("客人您好，有什么可以帮助您？", "zh", False)]


def test_clear_history_audio_keeps_permanent_greeting_and_cache(tts_mod, tmp_path):
    """开机清理只删根目录下的临时 wav：permanent/（固定问候）和 cache/ 都不动。"""
    (tmp_path / "tmp_x.wav").write_bytes(b"x")
    (tmp_path / "permanent" / "greeting_zh.wav").write_bytes(b"keep")
    (tmp_path / "cache" / "abc.wav").write_bytes(b"keep2")

    tts_mod.clear_history_audio()

    assert not (tmp_path / "tmp_x.wav").exists()
    assert (tmp_path / "permanent" / "greeting_zh.wav").read_bytes() == b"keep"
    assert (tmp_path / "cache" / "abc.wav").read_bytes() == b"keep2"


def test_synthesize_waits_for_boot_then_retries(tts_mod, monkeypatch):
    calls = {"n": 0}

    def fake_post(url, json=None, timeout=None):
        calls["n"] += 1
        if calls["n"] == 1:
            raise requests.exceptions.ConnectionError("refused")
        return _FakeWav()

    monkeypatch.setattr(tts_mod.TTS_SESSION, "post", fake_post)
    monkeypatch.setattr(tts_mod.tts_service, "boot_remaining", lambda: 30.0)
    monkeypatch.setattr(tts_mod.tts_service, "wait_until_ready", lambda timeout, interval=0.5: True)

    out = tts_mod.synthesize("测试一句。", "zh")
    assert out is not None and calls["n"] == 2


def test_synthesize_does_not_wait_when_not_booting(tts_mod, monkeypatch):
    calls = {"n": 0}

    def fake_post(url, json=None, timeout=None):
        calls["n"] += 1
        raise requests.exceptions.ConnectionError("refused")

    waited = {"called": False}

    def fake_wait(timeout, interval=0.5):
        waited["called"] = True
        return True

    monkeypatch.setattr(tts_mod.TTS_SESSION, "post", fake_post)
    monkeypatch.setattr(tts_mod.tts_service, "boot_remaining", lambda: 0.0)
    monkeypatch.setattr(tts_mod.tts_service, "wait_until_ready", fake_wait)

    assert tts_mod.synthesize("测试一句。", "zh") is None
    assert calls["n"] == 1
    assert waited["called"] is False


# ------------------------------------------------------------ 合成提速（payload 契约，见 docs 10.10）


def test_synthesize_payload_uses_cut1_batch_parallel_for_speed(tts_mod, monkeypatch):
    """合成契约：长句要切块 + 同一个 batch 并行解码；别退回 cut5（切太碎）、cut2（不切）、batch1。

    实测 60 字长句（RTX 4060 Laptop）：cut2 + batch1 = 7.7s；cut5 + batch8 = 2.4~3.0s。
    12.28 换成 cut1（凑 4 句一块）：70 字天气稿 cut5 切 7 块 → 12 个停顿 / 25.1~26.5s，
    cut1 只切 2 块 → 9 个停顿 / 19.2~20.6s（合成 2.4 → 4.8~5.8s，多等 2~3 秒换连贯语调）。
    """
    seen = {}

    def fake_post(url, json=None, timeout=None):
        seen.update(json or {})
        return _FakeWav()

    monkeypatch.setattr(tts_mod.TTS_SESSION, "post", fake_post)
    assert tts_mod.synthesize("今天襄阳多云转晴，气温六到十四度。", "zh") is not None

    assert seen["text_split_method"] == "cut1"      # 凑 4 句一块：cut5 会把「当前气温3.6℃，」这种 9 字碎块单独送合成
    assert seen["batch_size"] >= 4                  # 小句并行解码（实测 batch8 最快，4 是下限）
    assert seen["parallel_infer"] is True           # 关掉就退回逐条解码，切了白切
    assert seen["fragment_interval"] <= 0.1         # 小句之间别补服务端默认的 0.3s 静音
    assert seen["speed_factor"] == 1.1              # 12.28 定在 1.1（1.0 偏慢、1.15 电音明显）；预热与日常共用这一份


# ------------------------------------------------------------ 念得顺：符号清洗 / 短碎片合并 / 缓存版本


def test_clean_for_tts_strips_quotes_and_brackets_but_keeps_the_words(tts_mod):
    """引号 / 括号只删符号、不删里面的字；英文撇号（don't）和句末标点不动。"""
    assert tts_mod._clean_for_tts("他说“今天会下雨”。") == "他说今天会下雨。"
    assert tts_mod._clean_for_tts("「约定」在（附件）里，见《手册》。") == "约定在附件里，见手册。"
    assert tts_mod._clean_for_tts('她答："好的"') == "她答：好的"
    assert tts_mod._clean_for_tts("don't worry") == "don't worry"
    assert tts_mod._clean_for_tts("第一句话。\n\n第二句话。") == "第一句话。 第二句话。"
    assert tts_mod._clean_for_tts("") == ""
    # 幂等：洗过的再洗一遍不变（synthesize 里还会再调一次）
    once = tts_mod._clean_for_tts("他说“好”。")
    assert tts_mod._clean_for_tts(once) == once


def test_merge_short_sentences_glues_fragments_to_neighbours(tts_mod):
    parts = tts_mod._split_sentences("今天天气不错。嗯。我们出去走走吧。好。")
    assert tts_mod._merge_short_sentences(parts) == ["今天天气不错。", "嗯。我们出去走走吧。好。"]

    # 全是长句（≥4 字）：原样不动 —— 「第一句话。第二句话。」仍然逐句合成
    long_parts = tts_mod._split_sentences("第一句话。第二句话。")
    assert tts_mod._merge_short_sentences(long_parts) == ["第一句话。", "第二句话。"]

    # 整段全是 ≤3 字短句：返回 []（调用方跳过合成，不拿碎片去合成）
    assert tts_mod._merge_short_sentences(tts_mod._split_sentences("好。嗯。")) == []


def test_synthesize_cleans_quotes_before_payload_and_cache_key(tts_mod, monkeypatch):
    """直接调 synthesize 也带清洗：payload 的 text 和缓存 key 都是洗过的。"""
    seen = {}

    def fake_post(url, json=None, timeout=None):
        seen.update(json or {})
        return _FakeWav()

    monkeypatch.setattr(tts_mod.TTS_SESSION, "post", fake_post)
    assert tts_mod.synthesize("他说“明天会下雨”。", "zh") is not None
    assert seen["text"] == "他说明天会下雨。"


def test_tts_cache_key_tracks_version_and_synth_params(tts_mod, tmp_path, monkeypatch):
    """缓存 key 带版本号 + 整份合成参数：改参数 / 改清洗不会命中旧参数的音频。"""
    monkeypatch.setattr(tts_mod, "CACHE_DIR", str(tmp_path / "cache"))
    base = tts_mod._tts_cache_path("你好。", "zh")
    assert base == tts_mod._tts_cache_path("你好。", "zh")
    assert base != tts_mod._tts_cache_path("你好。", "ja")

    monkeypatch.setitem(tts_mod.TTS_SYNTH_PARAMS, "speed_factor", 1.3)  # 现值是 1.1，取个不同的
    assert base != tts_mod._tts_cache_path("你好。", "zh")

    monkeypatch.setitem(tts_mod.TTS_SYNTH_PARAMS, "speed_factor", 1.0)
    monkeypatch.setattr(tts_mod, "TTS_CACHE_VERSION", "v3")
    assert base != tts_mod._tts_cache_path("你好。", "zh")


def test_speak_sends_cleaned_text_and_glues_short_fragment(tts_mod, monkeypatch):
    """播报链路先洗符号再断句，短碎片跟着相邻长句一起合成，不单独送。"""
    seen = []
    finished = threading.Event()

    def fake_synth(text, lang, use_cache=True):
        seen.append(text)
        return f"/fake/{len(seen)}.wav"

    monkeypatch.setattr(tts_mod, "translate_for_tts", lambda text, lang: (text, lang))
    monkeypatch.setattr(tts_mod, "synthesize", fake_synth)
    monkeypatch.setattr(tts_mod, "play_audio", lambda path: None)

    tts_mod.speak("他说“今天天气不错”。嗯。我们出去走走吧。", on_audio_finish=finished.set)

    assert finished.wait(3.0), "speak 的后台线程没有回调 on_audio_finish"
    _wait_idle(tts_mod)
    assert seen == ["他说今天天气不错。", "嗯。我们出去走走吧。"]


# ------------------------------------------------------------ 句中静音压缩（长句「念到一半卡住」）


def _wav_bytes(segments, sr: int = 32000) -> bytes:
    """拼一个单声道 16-bit wav：segments = [(秒数, 振幅), ...]；振幅 0 = 静音（RMS「0.01，算静音）。"""
    import io
    import wave

    import numpy as np

    parts = []
    for seconds, amp in segments:
        n = int(sr * seconds)
        t = np.arange(n, dtype=np.float32) / sr
        parts.append((amp * np.sin(2 * np.pi * 220 * t) * 32767).astype("<i2"))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(np.concatenate(parts).tobytes())
    return buf.getvalue()


def _wav_seconds(data: bytes) -> float:
    import io
    import wave

    with wave.open(io.BytesIO(data)) as w:
        return w.getnframes() / w.getframerate()


def _pcm(data: bytes):
    """wav 字节 → 采样数组（跳过文件头，只比声音本身）。"""
    import io
    import wave

    import numpy as np

    with wave.open(io.BytesIO(data)) as w:
        return np.frombuffer(w.readframes(w.getnframes()), dtype="<i2")


def test_compact_silences_caps_long_internal_gap_but_keeps_speech():
    """句中 0.9s 的死寂 → 压到上限 0.3s（剪掉 0.6s）；两头的语音一个采样都不动。"""
    import core.tts as tts

    wav = _wav_bytes([(0.5, 0.3), (0.9, 0.0), (0.6, 0.3)])
    out = tts._compact_silences(wav, cap_s=0.3)

    assert _wav_seconds(wav) == pytest.approx(2.0, abs=0.01)
    assert _wav_seconds(out) == pytest.approx(1.4, abs=0.03)     # 只少了被剪掉的那 0.6s 静音
    a, b = _pcm(wav), _pcm(out)
    assert a[: 32000 // 2].tolist() == b[: 32000 // 2].tolist()      # 前 0.5s 语音原样
    assert a[-32000 * 6 // 10:].tolist() == b[-32000 * 6 // 10:].tolist()   # 后 0.6s 语音原样


def test_compact_silences_leaves_short_gaps_and_edge_silence_alone():
    """自然气口（0.2s）不压；贴在文件头 / 文件尾的静音也不压（句与句之间的停顿靠它）。"""
    import core.tts as tts

    wav = _wav_bytes([(0.4, 0.3), (0.2, 0.0), (0.4, 0.3), (0.9, 0.0)])
    assert tts._compact_silences(wav, cap_s=0.32) == wav     # 没有要压的 → 原样返回（不重编码）


def test_compact_silences_tolerates_non_wav_and_can_be_disabled():
    import core.tts as tts

    assert tts._compact_silences(b"RIFF-not-really-a-wav") == b"RIFF-not-really-a-wav"
    wav = _wav_bytes([(0.4, 0.3), (0.9, 0.0), (0.4, 0.3)])
    assert tts._compact_silences(wav, cap_s=0) == wav        # 0 = 关掉
    assert tts._compact_silences(wav) != wav                 # 默认上限 0.32s：这句有 0.9s → 会压


def test_synthesize_writes_compacted_audio(tts_mod, monkeypatch):
    """合成回来的 wav 先压静音再落盘（临时文件与缓存存的是压过的）。"""
    wav = _wav_bytes([(0.4, 0.3), (0.9, 0.0), (0.4, 0.3)])

    class _Resp:
        status_code = 200
        content = wav
        headers = {"Content-Type": "audio/wav"}

    monkeypatch.setattr(tts_mod.TTS_SESSION, "post", lambda *a, **k: _Resp())
    path = tts_mod.synthesize("测试句子", "zh")
    assert path is not None
    with open(path, "rb") as f:
        assert _wav_seconds(f.read()) == pytest.approx(1.1, abs=0.03)   # 1.7 − 0.6


# ------------------------------------------------------------ announce_greeting（开盘播报）


def _wait_idle(tts_mod, timeout: float = 3.0) -> None:
    """等后台播报线程把 _IS_PLAYING 放掉（play_audio 被打桩成瞬间返回，通常几毫秒）。"""
    t0 = time.monotonic()
    while tts_mod._IS_PLAYING and time.monotonic() - t0 < timeout:
        time.sleep(0.01)


def test_announce_greeting_plays_saved_permanent_audio(tts_mod, tmp_path, monkeypatch):
    """开机问候播的就是 permanent/greeting_zh.wav：存档在盘上 → 不再合成，直接播（0 延迟）。"""
    zh = tmp_path / "permanent" / "greeting_zh.wav"
    zh.write_bytes(b"RIFF-saved-zh")
    played, done = [], threading.Event()

    def fake_play(path):
        played.append(path)
        done.set()

    monkeypatch.setattr(tts_mod, "play_audio", fake_play)
    calls = []
    monkeypatch.setattr(tts_mod, "synthesize", _fake_synth(tmp_path, calls))

    assert tts_mod.announce_greeting("zh") is True
    assert done.wait(3.0), "后台播报线程没有调 play_audio"
    _wait_idle(tts_mod)
    assert played == [str(zh)]
    assert calls == []                      # 复用存档，没有重新合成
    assert tts_mod._IS_PLAYING is False     # 播完把锁还回去，后续 speak() 才不会被当成「忙」


def test_announce_greeting_synth_if_missing_false_never_synthesizes(tts_mod, tmp_path, monkeypatch):
    """main() 在 UI 线程上播问候：只播盘上存档、绝不现合成（服务可能还在冷启动，等它 = 界面卡死）。"""
    monkeypatch.setattr(
        tts_mod, "synthesize", lambda *a, **k: (_ for _ in ()).throw(AssertionError("不该合成"))
    )
    played = []
    monkeypatch.setattr(tts_mod, "play_audio", played.append)

    assert tts_mod.announce_greeting("zh", synth_if_missing=False) is False   # 没存档 → 当场不播
    assert played == [] and tts_mod._IS_PLAYING is False

    saved = tmp_path / "permanent" / "greeting_zh.wav"
    saved.write_bytes(b"RIFF-saved")
    assert tts_mod.announce_greeting("zh", synth_if_missing=False) is True   # 有存档 → 直接播
    _wait_idle(tts_mod)
    assert played == [str(saved)]


def test_announce_greeting_synthesizes_once_when_no_saved_audio(tts_mod, tmp_path, monkeypatch):
    """没存过音频（预热没跑到）→ 先补合成再播；合成失败就安静跳过，不抛异常。"""
    played = []
    monkeypatch.setattr(tts_mod, "play_audio", played.append)
    calls = []
    monkeypatch.setattr(tts_mod, "synthesize", _fake_synth(tmp_path, calls))

    assert tts_mod.announce_greeting("zh") is True
    _wait_idle(tts_mod)
    assert calls == [("客人您好，有什么可以帮助您？", "zh", False)]
    assert len(played) == 1 and played[0].endswith("greeting_zh.wav")

    (tmp_path / "permanent" / "greeting_zh.wav").unlink()   # 假装预热时没合成出来
    monkeypatch.setattr(tts_mod, "synthesize", lambda *a, **k: None)
    assert tts_mod.announce_greeting("zh") is False     # 现场补合成也失败 → 安静跳过
    assert tts_mod._IS_PLAYING is False


def test_announce_greeting_skipped_while_speaking(tts_mod, tmp_path, monkeypatch):
    """正在播报别的语音时不插队：直接返回 False（避免两段声音叠在一起）。"""
    (tmp_path / "permanent" / "greeting_zh.wav").write_bytes(b"RIFF")
    played = []
    monkeypatch.setattr(tts_mod, "play_audio", played.append)
    assert tts_mod._SOUND_LOCK.acquire(blocking=False)   # 假装声音通道正被一条回答占着
    try:
        assert tts_mod.announce_greeting("zh") is False
        assert played == []
    finally:
        tts_mod._SOUND_LOCK.release()


def test_announce_greeting_unknown_lang_is_false(tts_mod, monkeypatch):
    monkeypatch.setattr(tts_mod, "play_audio", lambda p: (_ for _ in ()).throw(AssertionError("不该播")))
    assert tts_mod.announce_greeting("en") is False
    assert tts_mod._IS_PLAYING is False


def test_announce_greeting_callbacks_bracket_playback(tts_mod, tmp_path, monkeypatch):
    """回调契约：on_play 在出声前调一次（UI 切「说话」立绘），on_audio_finish 在播完后调一次。"""
    (tmp_path / "permanent" / "greeting_zh.wav").write_bytes(b"RIFF")
    events: list = []
    done = threading.Event()
    finished = threading.Event()
    monkeypatch.setattr(
        tts_mod, "play_audio", lambda path: (events.append("play"), done.set())
    )

    assert tts_mod.announce_greeting(
        "zh",
        on_play=lambda: events.append("on_play"),
        on_audio_finish=lambda: (events.append("on_audio_finish"), finished.set()),
    ) is True
    assert done.wait(3.0)
    # 注意：_run() 的 finally 里是「先放锁、再调 on_audio_finish」，
    # 所以不能用 _wait_idle() 等回调 —— 要等回调自己 set 的 finished，否则有竞态。
    assert finished.wait(3.0), "announce_greeting 的后台线程没有回调 on_audio_finish"
    assert events == ["on_play", "play", "on_audio_finish"]     # 顺序钉死
    assert tts_mod._IS_PLAYING is False


def test_announce_greeting_callbacks_skipped_when_not_played(tts_mod, monkeypatch):
    """没播（正忙 / 音频不可用）→ 两个回调都不调，UI 不会白切一次「说话」立绘。"""
    calls: list = []
    monkeypatch.setattr(tts_mod, "play_audio", lambda p: (_ for _ in ()).throw(AssertionError("不该播")))
    assert tts_mod._SOUND_LOCK.acquire(blocking=False)   # ① 正忙（声音通道被占）
    try:
        assert tts_mod.announce_greeting("zh", on_play=lambda: calls.append("p"), on_audio_finish=lambda: calls.append("f")) is False
    finally:
        tts_mod._SOUND_LOCK.release()
    # ② 通道空着，但语言不认识（没音频可用）
    assert tts_mod.announce_greeting("en", on_play=lambda: calls.append("p"), on_audio_finish=lambda: calls.append("f")) is False
    assert calls == []


def test_announce_greeting_callback_errors_do_not_break_playback(tts_mod, tmp_path, monkeypatch):
    """回调抛异常不能把播报本身搞没：on_play 炸了照播，on_audio_finish 照样调、锁照样放。"""
    (tmp_path / "permanent" / "greeting_zh.wav").write_bytes(b"RIFF")
    played: list = []
    finished: list = []
    done = threading.Event()
    finished_evt = threading.Event()

    def fake_play(path):
        played.append(path)
        done.set()

    def boom():
        raise RuntimeError("UI 已经关了")

    monkeypatch.setattr(tts_mod, "play_audio", fake_play)
    assert tts_mod.announce_greeting(
        "zh",
        on_play=boom,
        on_audio_finish=lambda: (finished.append(True), finished_evt.set()),
    ) is True
    assert done.wait(3.0)
    assert finished_evt.wait(3.0), "即使 on_play 抛异常，on_audio_finish 也必须被调到"
    assert len(played) == 1 and finished == [True]
    assert tts_mod._IS_PLAYING is False


# ------------------------------------------------------------ main 看门线程把两件事串起来


def test_watch_tts_ready_announces_greeting_after_warm_up(monkeypatch):
    """开机那一刻没播成（_greeting_played=False）→ 看门线程补播：就绪 → warm_up() → 等 UI → 播报。

    正常路径（存档音频在盘上）由 main() 建完窗口就播了，看门线程不再重复 —— 见下面
    test_watch_tts_ready_does_not_repeat_greeting_already_played_at_startup。
    """
    import main
    import core.tts as tts
    import runtime

    events = []
    monkeypatch.setattr(tts_service, "wait_until_ready", lambda timeout, interval=0.5: True)
    monkeypatch.setattr(tts_service, "elapsed_since_start", lambda: 3.2)
    monkeypatch.setattr(tts, "warm_up", lambda: (events.append("warm_up"), 9.1)[1])
    monkeypatch.setattr(
        tts,
        "announce_greeting",
        lambda lang="zh", **kw: (events.append(("announce", lang)), True)[1],
    )
    monkeypatch.setattr(runtime, "tts_lang", "zh")
    monkeypatch.setattr(main, "_UI_READY", threading.Event())
    main._UI_READY.set()          # 窗口已就绪：不卡在等 UI 上

    main._watch_tts_ready()

    assert events == ["warm_up", ("announce", "zh")]


def test_watch_tts_ready_does_not_repeat_greeting_already_played_at_startup(monkeypatch):
    """正常路径：main() 建完窗口就播了问候（_greeting_played=True）→ 预热完不再重复播一遍。"""
    import main
    import core.tts as tts

    monkeypatch.setattr(tts_service, "wait_until_ready", lambda timeout, interval=0.5: True)
    monkeypatch.setattr(tts_service, "elapsed_since_start", lambda: 34.0)
    monkeypatch.setattr(tts, "warm_up", lambda: 13.0)
    monkeypatch.setattr(
        tts,
        "announce_greeting",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("开机已经播过，不该重复播")),
    )
    monkeypatch.setattr(main, "_greeting_played", True)

    main._watch_tts_ready()          # 不抛异常 = 没再调 announce_greeting
    assert main._greeting_played is True


def test_announce_greeting_helper_plays_saved_audio_without_synthesis(monkeypatch):
    """main._announce_greeting：announce_greeting(..., synth_if_missing=False)；播了就立标记。"""
    import main
    import core.tts as tts
    import runtime

    seen = {}

    def fake_announce(lang="zh", on_play=None, on_audio_finish=None, synth_if_missing=True):
        seen.update(lang=lang, synth_if_missing=synth_if_missing)
        return True

    monkeypatch.setattr(tts, "announce_greeting", fake_announce)
    monkeypatch.setattr(runtime, "tts_lang", "zh")
    monkeypatch.setattr(main, "_greeting_hooks", {"on_play": None, "on_audio_finish": None})
    got: list = []
    tts_service.subscribe(got.append)

    assert main._announce_greeting() is True
    assert main._greeting_played is True                       # 看门线程据此不再重复播
    assert seen == {"lang": "zh", "synth_if_missing": False}
    assert any("开机问候已开始播报" in m for m in got)


def test_announce_greeting_helper_keeps_flag_false_when_nothing_saved(monkeypatch):
    """没有存档音频（首次运行）：当场不播、标记保持 False → 看门线程预热完补播。"""
    import main
    import core.tts as tts
    import runtime

    monkeypatch.setattr(tts, "announce_greeting", lambda lang="zh", **kw: False)
    monkeypatch.setattr(runtime, "tts_lang", "zh")
    monkeypatch.setattr(main, "_greeting_hooks", {"on_play": None, "on_audio_finish": None})
    got: list = []
    tts_service.subscribe(got.append)

    assert main._announce_greeting() is False
    assert main._greeting_played is False
    assert any("开机问候未播报" in m for m in got)


def test_watch_tts_ready_skips_announcement_when_warm_up_fails(monkeypatch):
    """预热失败（服务没起来 / 合成不出来）就别播了：安静跳过，只留日志。"""
    import main
    import core.tts as tts

    events = []
    monkeypatch.setattr(tts_service, "wait_until_ready", lambda timeout, interval=0.5: True)
    monkeypatch.setattr(tts_service, "elapsed_since_start", lambda: 3.2)
    monkeypatch.setattr(tts, "warm_up", lambda: None)
    monkeypatch.setattr(
        tts, "announce_greeting", lambda lang="zh", **kw: events.append(("announce", lang)) or True
    )

    main._watch_tts_ready()

    assert events == []


# ------------------------------------------------------------ speak()：全部合成好再连播 + 回调契约


def _wait_until(predicate, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


def test_speak_calls_on_play_once_before_first_audio_then_finish(tts_mod, monkeypatch):
    """on_play 在第一段音频开播前调一次（全程只一次）；三段按原文顺序播；结束调 on_audio_finish。"""
    events: list = []
    finished = threading.Event()

    monkeypatch.setattr(tts_mod, "translate_for_tts", lambda text, lang: (text, lang))
    monkeypatch.setattr(
        tts_mod, "synthesize", lambda text, lang, use_cache=True: f"/fake/{text}.wav"
    )
    monkeypatch.setattr(tts_mod, "play_audio", lambda path: events.append(("play", path)))

    tts_mod.speak(
        "第一句话。第二句话。第三句话。",
        on_play=lambda: events.append("on_play"),
        on_audio_finish=lambda: (events.append("on_audio_finish"), finished.set()),
    )

    assert finished.wait(3.0), "speak 的后台线程没有回调 on_audio_finish"
    _wait_idle(tts_mod)
    assert events == [
        "on_play",
        ("play", "/fake/第一句话。.wav"),
        ("play", "/fake/第二句话。.wav"),
        ("play", "/fake/第三句话。.wav"),
        "on_audio_finish",
    ]
    assert tts_mod._IS_PLAYING is False


def test_speak_synthesizes_all_then_plays_without_gap(tts_mod, monkeypatch):
    """先全部合成完、再一口气连播：on_play 在最后一句合成完之后、第一段播放之前。

    实测 GPT-SoVITS 合成 ≈ 音频时长 ×1.3（合成比播放慢），边合成边播必然在句间空十几秒，
    听感就是「播到一半没声」。所以默认口播稿是「首句 + 尾句」摘要（见 tts_summary；
    短回答 ≤2 句或 ≤300 字才整篇全念），
    合成完再连播：段与段之间不留等合成的空档。
    """
    order: list = []
    finished = threading.Event()

    def fake_synth(text, lang, use_cache=True):
        order.append(f"synth:{text}")
        return f"/fake/{text}.wav"

    monkeypatch.setattr(tts_mod, "translate_for_tts", lambda text, lang: (text, lang))
    monkeypatch.setattr(tts_mod, "synthesize", fake_synth)
    monkeypatch.setattr(tts_mod, "play_audio", lambda path: order.append(("play", path)))

    tts_mod.speak(
        "第一句话。第二句话。",
        on_play=lambda: order.append("on_play"),
        on_audio_finish=lambda: (order.append("on_audio_finish"), finished.set()),
    )

    assert finished.wait(3.0), "speak 的后台线程没有回调 on_audio_finish"
    _wait_idle(tts_mod)
    assert order == [
        "synth:第一句话。",           # ① 串行、按原文顺序合成
        "synth:第二句话。",           # ② 两句都合成完
        "on_play",                   # ③ 才 on_play（UI 这时才开始打字）
        ("play", "/fake/第一句话。.wav"),
        ("play", "/fake/第二句话。.wav"),  # ④ 紧接着播：中间没有等合成的空档
        "on_audio_finish",
    ]
    assert tts_mod._IS_PLAYING is False


def test_speak_synthesizes_one_sentence_at_a_time(tts_mod, monkeypatch):
    """合成串行：单卡 GPT-SoVITS 2 并发只会互相排队（实测总耗时一样、单句慢一倍）。"""
    active = {"now": 0, "peak": 0}
    finished = threading.Event()
    barrier = threading.Event()

    def fake_synth(text, lang, use_cache=True):
        active["now"] += 1
        active["peak"] = max(active["peak"], active["now"])
        barrier.wait(0.02)  # 给「如果有并发」留出重叠窗口
        active["now"] -= 1
        return f"/fake/{text}.wav"

    monkeypatch.setattr(tts_mod, "translate_for_tts", lambda text, lang: (text, lang))
    monkeypatch.setattr(tts_mod, "synthesize", fake_synth)
    monkeypatch.setattr(tts_mod, "play_audio", lambda path: None)

    tts_mod.speak("第一句话。第二句话。第三句话。", on_audio_finish=finished.set)

    assert finished.wait(3.0)
    _wait_idle(tts_mod)
    assert active["peak"] == 1


def test_speak_all_synthesis_failed_calls_finish_but_not_on_play(tts_mod, monkeypatch):
    """全部分句合成失败：不调 on_play（没音频可播），但 on_audio_finish 一定要调（UI 兜底显示文字）。"""
    monkeypatch.setattr(tts_mod, "translate_for_tts", lambda text, lang: (text, lang))
    monkeypatch.setattr(tts_mod, "play_audio", lambda path: None)

    for fake_synth in (lambda *a, **k: None, lambda *a, **k: (_ for _ in ()).throw(RuntimeError("GPU 炸了"))):
        events: list = []
        finished = threading.Event()
        monkeypatch.setattr(tts_mod, "synthesize", fake_synth)

        tts_mod.speak(
            "这一句合成不出来。还有这一句也不行。",
            on_play=lambda: events.append("on_play"),
            on_audio_finish=lambda: (events.append("on_audio_finish"), finished.set()),
        )

        assert finished.wait(3.0)
        _wait_idle(tts_mod)
        assert events == ["on_audio_finish"]
        assert tts_mod._IS_PLAYING is False


def test_speak_no_valid_sentence_calls_finish_but_not_on_play(tts_mod, monkeypatch):
    """断句过滤后没有有效句子（每句 ≤3 字）：不进合成，也要回调 on_audio_finish。"""
    events: list = []
    finished = threading.Event()
    monkeypatch.setattr(tts_mod, "translate_for_tts", lambda text, lang: (text, lang))
    monkeypatch.setattr(
        tts_mod, "synthesize", lambda *a, **k: (_ for _ in ()).throw(AssertionError("不该合成"))
    )
    monkeypatch.setattr(
        tts_mod, "play_audio", lambda *a, **k: (_ for _ in ()).throw(AssertionError("不该播放"))
    )

    tts_mod.speak(
        "好。嗯。",
        on_play=lambda: events.append("on_play"),
        on_audio_finish=lambda: (events.append("on_audio_finish"), finished.set()),
    )

    assert finished.wait(3.0)
    _wait_idle(tts_mod)
    assert events == ["on_audio_finish"]
    assert tts_mod._IS_PLAYING is False


def test_new_speak_interrupts_playing_reply_and_only_latest_is_spoken(tts_mod, monkeypatch):
    """最新一条说了算（docs 10.13）：第一段还在念时用户又问了 → 旧的立刻静音，只念新的。

    复现 2026-12-25 22:54 的诊断：第一段回答 32.7s 还在念 → 用户追问 → 要么直接「忙，忽略」只剩字（旧版），
    要么等它念完才听得到新回复（10.12 的 FIFO）。现在的契约：
      - 正在播的那段：cancel 被 set → play_audio 立刻 PlaySound(None, 0) 静音并返回 False
      - 旧的 on_audio_finish 照常调（文字已经/照常显示，界面不吃亏）
      - 新的这条接着被念出来
    """
    events: list = []
    first_playing = threading.Event()
    second_done = threading.Event()

    def fake_play(path):
        events.append(("play", path))
        if path == "/fake/第一段回答正在念。.wav":
            first_playing.set()
            stop = tts_mod._current_stop()          # 正在跑的那条任务的取消旗（真 play_audio 也这样拿）
            if stop is not None and stop.wait(3.0):
                events.append(("stopped", path))    # 新问题来了：立刻静音
                return False
        return True

    monkeypatch.setattr(tts_mod, "translate_for_tts", lambda text, lang: (text, lang))
    monkeypatch.setattr(tts_mod, "synthesize", lambda text, lang, use_cache=True: f"/fake/{text}.wav")
    monkeypatch.setattr(tts_mod, "play_audio", fake_play)

    tts_mod.speak(
        "第一段回答正在念。",
        on_play=lambda: events.append("on_play:1"),
        on_audio_finish=lambda: events.append("finish:1"),
    )
    assert first_playing.wait(3.0), "第一段没有开播"

    tts_mod.speak(
        "第二段抢着来的回答。",
        on_play=lambda: events.append("on_play:2"),
        on_audio_finish=lambda: (events.append("finish:2"), second_done.set()),
    )
    assert second_done.wait(3.0), "新问题的那条没有被念出来"
    _wait_idle(tts_mod)
    assert events == [
        "on_play:1",
        ("play", "/fake/第一段回答正在念。.wav"),
        ("stopped", "/fake/第一段回答正在念。.wav"),   # 旧的中途被掐：立刻静音
        "finish:1",                                    # 但回调照常（文字兜底）
        "on_play:2",
        ("play", "/fake/第二段抢着来的回答。.wav"),
        "finish:2",
    ]
    assert tts_mod._IS_PLAYING is False


def test_new_speak_while_synthesizing_stops_old_reply_before_it_ever_plays(tts_mod, monkeypatch):
    """打断发生在合成期：旧的合成循环看到 cancel 就收手 —— 剩下句子不再合成、也不 on_play（不出声），
    但 on_audio_finish 照常调；新问题的那条正常念。"""
    events: list = []
    gate = threading.Event()
    first_synth = threading.Event()
    done = threading.Event()

    def fake_synth(text, lang, use_cache=True):
        events.append(("synth", text))
        if text == "旧回答第一句。":
            first_synth.set()
            gate.wait(3.0)          # 把旧的卡在「GPU 正在算这一句」
        return f"/fake/{text}.wav"

    monkeypatch.setattr(tts_mod, "translate_for_tts", lambda text, lang: (text, lang))
    monkeypatch.setattr(tts_mod, "synthesize", fake_synth)
    monkeypatch.setattr(tts_mod, "play_audio", lambda path: events.append(("play", path)))

    tts_mod.speak(
        "旧回答第一句。旧回答第二句。",
        on_play=lambda: events.append("on_play:1"),
        on_audio_finish=lambda: events.append("finish:1"),
    )
    assert first_synth.wait(3.0), "旧的合成没有开始"
    tts_mod.speak(
        "新问题的回答。",
        on_play=lambda: events.append("on_play:2"),
        on_audio_finish=lambda: (events.append("finish:2"), done.set()),
    )
    gate.set()
    assert done.wait(3.0), "新问题的回答没有被念出来"
    _wait_idle(tts_mod)

    assert events == [
        ("synth", "旧回答第一句。"),
        "finish:1",                                  # 没出声：on_play 没调，on_audio_finish 照常
        ("synth", "新问题的回答。"),                   # 「旧回答第二句。」没再合成（不浪费 GPU）
        "on_play:2",
        ("play", "/fake/新问题的回答。.wav"),
        "finish:2",
    ]


def test_queued_old_replies_are_skipped_but_finish_callbacks_still_fire(tts_mod, monkeypatch):
    """连来三条：只有最新一条被念。排队里被顶掉的旧回复跳过（不 on_play），但 on_audio_finish 照常调（文字不能丢）。"""
    events: list = []
    first_playing = threading.Event()
    gate = threading.Event()
    done = threading.Event()
    playing = {"now": 0, "peak": 0}

    def fake_play(path):
        playing["now"] += 1
        playing["peak"] = max(playing["peak"], playing["now"])
        events.append(("play", path))
        if path == "/fake/第一段。.wav":
            first_playing.set()
            stop = tts_mod._current_stop()
            if stop is not None:
                stop.wait(3.0)      # 新问题一来立刻静音（真 play_audio 此刻 PlaySound(None, 0) 并返回 False）
            gate.wait(3.0)          # 再拖一下，让第二、第三条都先排进队列
        playing["now"] -= 1
        return True

    monkeypatch.setattr(tts_mod, "translate_for_tts", lambda text, lang: (text, lang))
    monkeypatch.setattr(tts_mod, "synthesize", lambda text, lang, use_cache=True: f"/fake/{text}.wav")
    monkeypatch.setattr(tts_mod, "play_audio", fake_play)

    tts_mod.speak("第一段。", on_play=lambda: events.append("on_play:1"),
                  on_audio_finish=lambda: events.append("finish:1"))
    assert first_playing.wait(3.0), "第一段没有开播"
    tts_mod.speak("第二段。", on_play=lambda: events.append("on_play:2"),
                  on_audio_finish=lambda: events.append("finish:2"))
    tts_mod.speak("第三段。", on_play=lambda: events.append("on_play:3"),
                  on_audio_finish=lambda: (events.append("finish:3"), done.set()))

    assert _wait_until(lambda: tts_mod._PLAY_QUEUE.qsize() == 2), "后两条没有排进队列"
    gate.set()
    assert done.wait(3.0), "最新的那条没有被念出来"
    _wait_idle(tts_mod)

    assert events == [
        "on_play:1", ("play", "/fake/第一段。.wav"),
        "finish:1",                      # 正在念的被新问题打断
        "finish:2",                      # 排队里被顶掉：不念，但文字兜底照样回调
        "on_play:3", ("play", "/fake/第三段。.wav"), "finish:3",
    ]
    assert playing["peak"] == 1          # 声音通道一次只放一段：不叠着播
    assert tts_mod._IS_PLAYING is False


def test_speak_reports_user_waiting_only_while_synthesizing(tts_mod, monkeypatch):
    """「有人在等语音」计数只在合成循环里 >0（看图灵线程的 warm_up 要不要让位）。"""
    seen: list = []

    def fake_synth(text, lang, use_cache=True):
        seen.append(tts_service.user_waiting())
        return f"/fake/{text}.wav"

    monkeypatch.setattr(tts_mod, "translate_for_tts", lambda text, lang: (text, lang))
    monkeypatch.setattr(tts_mod, "synthesize", fake_synth)
    monkeypatch.setattr(tts_mod, "play_audio", lambda path: None)

    finished = threading.Event()
    tts_mod.speak("第一句话。第二句话。", on_audio_finish=finished.set)

    assert finished.wait(3.0)
    _wait_idle(tts_mod)
    assert seen == [1, 1]                          # 合成期间计数 = 1
    assert tts_service.user_waiting() == 0         # 合成完（播放 / 结束）立刻还回去


def test_eta_hint_mentions_cold_start_only_before_service_is_ready(tts_mod, monkeypatch):
    """服务还在冷启动时把话说清楚（别让人以为卡死了）；就绪后回到「约 N 秒后出声」。"""
    monkeypatch.setattr(tts_service, "boot_remaining", lambda: 30.0)
    monkeypatch.setattr(tts_service, "is_ready", lambda timeout=1.0: False)
    assert "冷启动" in tts_mod._eta_hint("一二三四五六七八")     # 8 字 → 约 2 秒

    monkeypatch.setattr(tts_service, "is_ready", lambda timeout=1.0: True)
    hint = tts_mod._eta_hint("一二三四五六七八")
    assert "冷启动" not in hint and "约 2 秒后出声" in hint

    monkeypatch.setattr(tts_service, "boot_remaining", lambda: 0.0)   # 不在冷启动窗口里
    monkeypatch.setattr(tts_service, "is_ready", lambda timeout=1.0: False)
    assert "冷启动" not in tts_mod._eta_hint("一二三四五六七八")


def test_speak_on_play_exception_does_not_stop_playback(tts_mod, monkeypatch):
    """on_play（UI 回调）抛异常不能把播放带崩；之后 play_audio / on_audio_finish 照常发生。"""
    played: list = []
    finished = threading.Event()

    monkeypatch.setattr(tts_mod, "translate_for_tts", lambda text, lang: (text, lang))
    monkeypatch.setattr(tts_mod, "synthesize", lambda text, lang, use_cache=True: "/fake/x.wav")
    monkeypatch.setattr(tts_mod, "play_audio", played.append)

    def bad_on_play():
        raise RuntimeError("界面回调炸了")

    tts_mod.speak("回调抛异常也不影响播放。", on_play=bad_on_play, on_audio_finish=finished.set)

    assert finished.wait(3.0)
    _wait_idle(tts_mod)
    assert played == ["/fake/x.wav"]
    assert tts_mod._IS_PLAYING is False


# ------------------------------------------------------------ play_audio（winsound 优先，playsound 兜底）


def _fake_winsound(calls: list, fail: bool = False):
    """假 winsound：**不带 SND_SYNC**（和 Python 3.10 真的 winsound 一样，写它就会 AttributeError）；
    SND_ASYNC 按真值给 1（改播放为可打断后 play_audio 会用 getattr(winsound, "SND_ASYNC", 1)）。"""

    def play_sound(path, flags):
        calls.append(("winsound", path, flags))
        if fail:
            raise RuntimeError("音频设备被占用")

    attrs = {"SND_FILENAME": 1, "SND_NODEFAULT": 4, "SND_ASYNC": 0x0001, "PlaySound": play_sound}
    return types.SimpleNamespace(**attrs)


def _fake_playsound(calls: list):
    return types.SimpleNamespace(playsound=lambda path: calls.append(("playsound", path)))


def test_play_audio_unreadable_wav_falls_back_to_blocking_sync(tts_mod, tmp_path, monkeypatch):
    """读不出 wav 时长（假 wav / 文件坏了）→ 退回同步阻塞播放：那一段不可打断，但至少能出声。

    正常路径是 SND_ASYNC 起播 + 自己按 wav 时长等（见下面两条）；这里是兜底。
    关键回归点：Python 3.10 的 winsound **没有 SND_SYNC 常量**（同步是默认），
    旧写法 `winsound.SND_SYNC` 会 AttributeError 后悄悄退回有泄漏的 playsound。
    """
    wav = tmp_path / "a.wav"
    wav.write_bytes(b"RIFF")
    calls: list = []
    monkeypatch.setitem(sys.modules, "winsound", _fake_winsound(calls))   # 不带 SND_SYNC
    monkeypatch.setitem(sys.modules, "playsound", _fake_playsound(calls))

    tts_mod.play_audio(str(wav))

    assert calls == [("winsound", str(wav), 1 | 4)]        # SND_FILENAME | SND_NODEFAULT（同步=默认）


def test_play_audio_falls_back_to_playsound_when_winsound_fails(tts_mod, tmp_path, monkeypatch):
    wav = tmp_path / "b.wav"
    wav.write_bytes(b"RIFF")
    calls: list = []
    monkeypatch.setitem(sys.modules, "winsound", _fake_winsound(calls, fail=True))
    monkeypatch.setitem(sys.modules, "playsound", _fake_playsound(calls))

    tts_mod.play_audio(str(wav))

    assert calls == [
        ("winsound", str(wav), 1 | 4),
        ("playsound", str(wav)),
    ]


def test_play_audio_async_waits_wav_duration_then_reports_played(tts_mod, tmp_path, monkeypatch):
    """读得出 wav 时长 → SND_ASYNC 起播 + 自己按时长等（50ms 一查 cancel）→ 播完返回 True。"""
    import wave

    wav = tmp_path / "d.wav"
    with wave.open(str(wav), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(8000)
        w.writeframes(b"\x00\x00" * 1600)          # 0.2 秒
    calls: list = []
    monkeypatch.setitem(sys.modules, "winsound", _fake_winsound(calls))
    monkeypatch.setitem(sys.modules, "playsound", _fake_playsound(calls))

    t0 = time.monotonic()
    ok = tts_mod.play_audio(str(wav))
    elapsed = time.monotonic() - t0

    assert ok is True
    assert calls == [("winsound", str(wav), 1 | 4 | 0x0001)]   # SND_FILENAME|SND_NODEFAULT|SND_ASYNC
    assert elapsed >= 0.2                     # 假 winsound 起播即返回：等的这 0.2s 是 _wait_playing 自己掐的表
    assert elapsed < 2.0


def test_play_audio_cancel_silences_immediately_and_returns_false(tts_mod, tmp_path, monkeypatch):
    """正在播时用户又问了新问题（cancel 被 set）→ PlaySound(None, 0) 立刻静音、返回 False，不等播完。"""
    import wave

    wav = tmp_path / "long.wav"
    with wave.open(str(wav), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(8000)
        w.writeframes(b"\x00\x00" * 24000)        # 3 秒
    calls: list = []
    monkeypatch.setitem(sys.modules, "winsound", _fake_winsound(calls))
    monkeypatch.setitem(sys.modules, "playsound", _fake_playsound(calls))

    cancel = threading.Event()
    tts_mod._ACTIVE_JOB = {"gen": 1, "cancel": cancel}   # 正在跑的那条（play_audio 经 _current_stop() 找到它）
    threading.Timer(0.15, cancel.set).start()

    t0 = time.monotonic()
    ok = tts_mod.play_audio(str(wav))
    elapsed = time.monotonic() - t0

    assert ok is False
    assert elapsed < 1.5                      # 没等 3 秒播完
    assert calls == [
        ("winsound", str(wav), 1 | 4 | 0x0001),   # 异步起播
        ("winsound", None, 0),                     # 被打断：立刻静音
    ]


def test_reset_playback_state_clears_latest_gen_and_active_job(tts_mod):
    """用例之间别串味：_reset_playback_state() 把「最新一条说了算」的账本也清零。"""
    tts_mod._LATEST_GEN = 7
    tts_mod._ACTIVE_JOB = {"gen": 7, "cancel": threading.Event()}

    tts_mod._reset_playback_state()

    assert tts_mod._LATEST_GEN == 0
    assert tts_mod._ACTIVE_JOB is None


def test_play_audio_missing_file_is_noop(tts_mod, tmp_path, monkeypatch):
    calls: list = []
    monkeypatch.setitem(sys.modules, "winsound", _fake_winsound(calls))
    monkeypatch.setitem(sys.modules, "playsound", _fake_playsound(calls))

    tts_mod.play_audio(str(tmp_path / "不存在.wav"))
    tts_mod.play_audio("")

    assert calls == []


def test_audio_seconds_sums_wav_durations_and_ignores_unreadable(tts_mod, tmp_path):
    """日志里那句「约 N 秒」是量 wav 时长加出来的；读不出来的路径忽略，不能影响播放。"""
    import wave

    wav = tmp_path / "a.wav"
    with wave.open(str(wav), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(8000)
        w.writeframes(b"\x00\x00" * 8000)  # 1 秒

    total = tts_mod._audio_seconds([str(wav), str(tmp_path / "不存在.wav"), ""])
    assert round(total, 2) == 1.0


# ------------------------------------------------------------ 状态通知（给界面记录窗看）


def test_notify_replays_backlog_after_subscribe_then_delivers_live():
    """窗口还没建好时发的状态先攒着，subscribe() 时一次性补发，之后实时送达。"""
    tts_service.notify("已拉起服务")
    tts_service.notify("已就绪")
    got: list = []

    tts_service.subscribe(got.append)

    assert got == ["已拉起服务", "已就绪"]
    tts_service.notify("预热完成")
    assert got == ["已拉起服务", "已就绪", "预热完成"]


def test_subscribe_does_not_replay_backlog_twice():
    tts_service.notify("只补发一次")
    first: list = []
    second: list = []
    tts_service.subscribe(first.append)
    tts_service.subscribe(second.append)

    assert first == ["只补发一次"]
    assert second == []


def test_notify_backlog_is_capped():
    for i in range(25):
        tts_service.notify(f"msg{i}")
    got: list = []
    tts_service.subscribe(got.append)

    assert len(got) == 20
    assert got[0] == "msg5" and got[-1] == "msg24"


def test_notify_isolates_listener_errors():
    """某个订阅者抛异常（比如窗口已经销毁）不影响其它订阅者收到这条状态。"""
    got: list = []

    def boom(_msg):
        raise RuntimeError("窗口已销毁")

    tts_service.subscribe(boom)
    tts_service.subscribe(got.append)
    tts_service.notify("仍要送达")

    assert got == ["仍要送达"]


def test_reset_listeners_clears_subscribers_and_backlog():
    tts_service.notify("旧积压")
    got: list = []
    tts_service.subscribe(got.append)
    tts_service.reset_listeners()
    tts_service.notify("新积压")
    fresh: list = []
    tts_service.subscribe(fresh.append)

    assert got == ["旧积压"]
    assert fresh == ["新积压"]


# ------------------------------------------------------------ 看门线程把状态推给记录窗


def test_watch_tts_ready_notifies_ready_warmup_and_greeting(monkeypatch):
    import main
    import core.tts as tts
    import runtime

    got: list = []
    tts_service.subscribe(got.append)
    monkeypatch.setattr(tts_service, "wait_until_ready", lambda timeout, interval=0.5: True)
    monkeypatch.setattr(tts_service, "elapsed_since_start", lambda: 34.0)
    monkeypatch.setattr(tts, "warm_up", lambda: 15.0)
    monkeypatch.setattr(tts, "announce_greeting", lambda lang="zh", **kw: True)
    monkeypatch.setattr(runtime, "tts_lang", "zh")
    monkeypatch.setattr(main, "_UI_READY", threading.Event())
    main._UI_READY.set()

    main._watch_tts_ready()

    assert any("语音服务已就绪" in m and "34.0" in m for m in got)
    assert any("预热完成" in m and "15.0" in m for m in got)
    assert any("开机问候已开始播报" in m for m in got)


def test_watch_tts_ready_notifies_when_service_was_already_running(monkeypatch):
    import main
    import core.tts as tts

    got: list = []
    tts_service.subscribe(got.append)
    monkeypatch.setattr(tts_service, "wait_until_ready", lambda timeout, interval=0.5: True)
    monkeypatch.setattr(tts_service, "elapsed_since_start", lambda: None)
    monkeypatch.setattr(tts, "warm_up", lambda: 0.1)
    monkeypatch.setattr(tts, "announce_greeting", lambda lang="zh", **kw: True)
    monkeypatch.setattr(main, "_UI_READY", threading.Event())
    main._UI_READY.set()

    main._watch_tts_ready()

    assert any("复用既有实例" in m for m in got)


def test_watch_tts_ready_notifies_when_timeout(monkeypatch):
    import main
    import core.tts as tts

    got: list = []
    tts_service.subscribe(got.append)
    monkeypatch.setattr(tts_service, "wait_until_ready", lambda timeout, interval=0.5: False)
    monkeypatch.setattr(tts, "warm_up", lambda: (_ for _ in ()).throw(AssertionError("不该预热")))

    main._watch_tts_ready()

    assert len(got) == 1 and "仍未就绪" in got[0]


def test_watch_tts_ready_notifies_when_warm_up_fails(monkeypatch):
    import main
    import core.tts as tts

    got: list = []
    tts_service.subscribe(got.append)
    monkeypatch.setattr(tts_service, "wait_until_ready", lambda timeout, interval=0.5: True)
    monkeypatch.setattr(tts_service, "elapsed_since_start", lambda: 12.0)
    monkeypatch.setattr(tts, "warm_up", lambda: None)
    monkeypatch.setattr(
        tts,
        "announce_greeting",
        lambda lang="zh", **kw: (_ for _ in ()).throw(AssertionError("不该播")),
    )

    main._watch_tts_ready()

    assert any("预热未完成" in m for m in got)
    assert not any("已开始播报" in m for m in got)


def test_watch_tts_ready_notifies_when_greeting_cannot_play(monkeypatch):
    import main
    import core.tts as tts
    import runtime

    got: list = []
    tts_service.subscribe(got.append)
    monkeypatch.setattr(tts_service, "wait_until_ready", lambda timeout, interval=0.5: True)
    monkeypatch.setattr(tts_service, "elapsed_since_start", lambda: 12.0)
    monkeypatch.setattr(tts, "warm_up", lambda: 1.0)
    monkeypatch.setattr(tts, "announce_greeting", lambda lang="zh", **kw: False)
    monkeypatch.setattr(runtime, "tts_lang", "zh")
    monkeypatch.setattr(main, "_UI_READY", threading.Event())
    main._UI_READY.set()

    main._watch_tts_ready()

    assert any("开机问候未播报" in m for m in got)


def test_watch_tts_ready_passes_sprite_hooks_to_announce_greeting(monkeypatch):
    """看门线程把「开播 / 播完」两个回调交给 announce_greeting → 立绘切「说话」→ 播完回「待机」。"""
    import main
    import core.tts as tts
    import runtime

    calls: list = []
    seen: dict = {}
    monkeypatch.setattr(tts_service, "wait_until_ready", lambda timeout, interval=0.5: True)
    monkeypatch.setattr(tts_service, "elapsed_since_start", lambda: None)
    monkeypatch.setattr(tts, "warm_up", lambda: 1.0)
    monkeypatch.setattr(runtime, "tts_lang", "zh")

    def fake_announce(lang="zh", on_play=None, on_audio_finish=None, **kw):
        seen["lang"] = lang
        seen["on_play"], seen["on_audio_finish"] = on_play, on_audio_finish
        seen["kw"] = kw
        return True

    monkeypatch.setattr(tts, "announce_greeting", fake_announce)
    monkeypatch.setattr(main, "_UI_READY", threading.Event())
    main._UI_READY.set()
    monkeypatch.setattr(
        main,
        "_greeting_hooks",
        {"on_play": lambda: calls.append("talk"), "on_audio_finish": lambda: calls.append("idle")},
    )

    main._watch_tts_ready()

    assert seen["lang"] == "zh"
    assert seen["kw"] == {"synth_if_missing": False}   # 看门线程补播也不许现合成（服务端在忙）
    assert callable(seen["on_play"]) and callable(seen["on_audio_finish"])
    seen["on_play"]()               # 播报线程开播前调 → 立绘切「说话」
    seen["on_audio_finish"]()       # 播完调 → 立绘回「待机」
    assert calls == ["talk", "idle"]


def test_watch_tts_ready_announces_anyway_when_ui_never_becomes_ready(monkeypatch):
    """UI 迟迟不就绪（等超时）：照样播问候，只是这一次立绘来不及切 —— 不卡死、不报错。"""
    import main
    import core.tts as tts
    import runtime

    got: list = []
    announced: list = []
    tts_service.subscribe(got.append)
    monkeypatch.setattr(tts_service, "wait_until_ready", lambda timeout, interval=0.5: True)
    monkeypatch.setattr(tts_service, "elapsed_since_start", lambda: None)
    monkeypatch.setattr(tts, "warm_up", lambda: 1.0)
    monkeypatch.setattr(runtime, "tts_lang", "zh")
    monkeypatch.setattr(
        tts, "announce_greeting", lambda lang="zh", **kw: announced.append(lang) or True
    )
    monkeypatch.setattr(main, "_UI_READY", threading.Event())   # 没人 set → 走超时分支
    monkeypatch.setattr(main, "UI_READY_WAIT_S", 0.05)

    main._watch_tts_ready()

    assert announced == ["zh"]
    assert any("还没就绪" in m for m in got)


def test_fire_greeting_hook_tolerates_missing_and_destroyed_window(monkeypatch):
    """窗口还没建好 / 已经销毁：钩子安静跳过，不能让播报线程抛异常。"""
    import main

    monkeypatch.setattr(main, "_greeting_hooks", {"on_play": None, "on_audio_finish": None})
    main._fire_greeting_hook("on_play")      # 窗口没建好
    main._fire_greeting_hook("没这个钩子")    # 名字不认识

    def boom():
        raise RuntimeError("already deleted")

    monkeypatch.setitem(main._greeting_hooks, "on_play", boom)
    main._fire_greeting_hook("on_play")      # 已销毁：吞掉 RuntimeError


# ------------------------------------------------------------ 退出：把 GPT-SoVITS 整棵进程树杀掉


class _FakePopen:
    """假 Popen：只记「有没有被 kill / wait」，poll() 用来模拟「自己已经退了」。"""

    def __init__(self, pid: int = 4321, alive: bool = True, wait_raises: bool = False):
        self.pid = pid
        self.alive = alive
        self.wait_raises = wait_raises
        self.killed = False
        self.waited = []

    def poll(self):
        return None if self.alive else 0

    def kill(self):
        self.killed = True
        self.alive = False

    def wait(self, timeout=None):
        self.waited.append(timeout)
        if self.wait_raises:
            raise OSError("wait 超时")
        self.alive = False   # wait() 之后进程已被回收 → poll() 不再返回 None
        return 0


def _patch_subprocess(monkeypatch, main, run):
    """把 main 眼里的 subprocess 换成只带 run / CREATE_NO_WINDOW 的假货（不碰真系统）。

    只 patch ``main.subprocess`` 这个模块级名字，不去改真正的 subprocess 模块，
    免得影响 pytest 自己或别的用例。
    """
    monkeypatch.setattr(main, "subprocess", types.SimpleNamespace(run=run, CREATE_NO_WINDOW=0))


def test_kill_tts_tree_uses_taskkill_tree_force(monkeypatch):
    r"""shell=True 拉起的 api_v2.bat 外面套了一层 cmd.exe：必须 taskkill /PID n /T /F 杀整棵树。

    只 proc.kill() 的话只死 cmd.exe，api_v2.bat 里的 runtime\python.exe api_v2.py
    会变成孤儿继续占着 9880 和显存（2026-12-25 实测到过：父进程已死、9880 仍在 Listen）。
    """
    import main

    calls = []

    def fake_run(cmd, **kw):
        calls.append((tuple(cmd), kw))
        return types.SimpleNamespace(returncode=0)

    _patch_subprocess(monkeypatch, main, fake_run)
    proc = _FakePopen(pid=4321)

    main._kill_tts_tree(proc)

    assert len(calls) == 1
    cmd, kw = calls[0]
    assert cmd == ("taskkill", "/PID", "4321", "/T", "/F")
    assert kw.get("timeout") == 10
    assert proc.killed is False            # taskkill 走通了就不再 proc.kill()
    assert proc.waited == [5]              # 回收 Popen 句柄


def test_kill_tts_tree_is_noop_for_none_or_exited(monkeypatch):
    """复用既有实例（tts_proc=None）/ 自己已经退了 → 什么都不做（幂等：atexit 和 finally 都会调）。"""
    import main

    def boom(*a, **kw):
        raise AssertionError("不该调 taskkill")

    _patch_subprocess(monkeypatch, main, boom)

    main._kill_tts_tree(None)             # 复用既有实例：不归我们杀
    main._kill_tts_tree(_FakePopen(alive=False))  # 用户自己关了那个黑框


def test_kill_tts_tree_twice_only_kills_once(monkeypatch):
    """atexit + finally 会各调一次：第二次看到 poll() 不为 None 就直接返回。"""
    import main

    calls = []
    _patch_subprocess(monkeypatch, main, lambda cmd, **kw: calls.append(tuple(cmd)))
    proc = _FakePopen(pid=99, alive=True)

    main._kill_tts_tree(proc)
    main._kill_tts_tree(proc)

    assert len(calls) == 1


def test_kill_tts_tree_falls_back_to_proc_kill(monkeypatch):
    """taskkill 不可用 / 超时 → 退回 proc.kill()（至少别把 cmd.exe 留着），且不把异常抛给退出流程。"""
    import main

    def fake_run(cmd, **kw):
        raise OSError("taskkill 不存在")

    _patch_subprocess(monkeypatch, main, fake_run)
    proc = _FakePopen()

    main._kill_tts_tree(proc)

    assert proc.killed is True
    assert proc.waited == [5]


def test_kill_tts_tree_swallows_wait_timeout(monkeypatch):
    """taskkill 之后 proc.wait(5) 超时也不能把退出流程炸掉（finally 里抛异常会盖住退出码）。"""
    import main

    _patch_subprocess(monkeypatch, main, lambda cmd, **kw: None)
    proc = _FakePopen(wait_raises=True)

    main._kill_tts_tree(proc)   # 不抛
    assert proc.waited == [5]


def test_main_registers_atexit_for_tts_tree(monkeypatch):
    """main() 在拉起 GPT-SoVITS 之后立刻注册 atexit：app.exec() 之前抛异常也不会漏掉孤儿进程。"""
    import main

    registered = []
    monkeypatch.setattr(main.atexit, "register", lambda fn, *a, **kw: registered.append((fn, a)))
    monkeypatch.setattr(main, "setup_logging", lambda level: None)
    fake_proc = _FakePopen(pid=777)
    monkeypatch.setattr(main, "_start_tts_service", lambda: fake_proc)
    monkeypatch.setattr(main.app_config, "ENABLE_TTS", False)

    class _Boom(RuntimeError):
        pass

    # 走到 import PyQt6 就炸：模拟「窗口还没建就出异常」，finally 还没包到
    monkeypatch.setitem(sys.modules, "PyQt6", None)
    monkeypatch.setitem(sys.modules, "PyQt6.QtWidgets", None)

    with pytest.raises(Exception):
        main.main()

    assert registered, "atexit 没注册：中途异常会把 GPT-SoVITS 留成孤儿"
    fn, args = registered[0]
    assert fn is main._kill_tts_tree and args == (fake_proc,)


# ------------------------------------------------------------ 谁在听 9880：复用路径也要记下 pid（退出时一并收掉）


_NETSTAT_SAMPLE = """活动连接

  协议  本地地址          外部地址          状态           PID
  TCP    127.0.0.1:9880         0.0.0.0:0              LISTENING       12864
  TCP    127.0.0.1:9881         0.0.0.0:0              LISTENING       999
  TCP    127.0.0.1:52100        127.0.0.1:9880         ESTABLISHED     4321
  TCP    127.0.0.1:9880         127.0.0.1:52100        ESTABLISHED     12864
  UDP    0.0.0.0:9880           *:*                                    555
"""


def _patch_netstat(monkeypatch, stdout="", exc=None):
    """把 tts_service 眼里的 subprocess 换成假货：只认 `netstat -ano`，不碰真系统。"""
    def fake_run(cmd, **kw):
        assert cmd == ["netstat", "-ano"]
        if exc is not None:
            raise exc
        return types.SimpleNamespace(stdout=stdout, returncode=0)

    monkeypatch.setattr(
        tts_service, "subprocess", types.SimpleNamespace(run=fake_run, CREATE_NO_WINDOW=0)
    )


def test_listener_pid_returns_pid_of_listening_socket(monkeypatch):
    """只认 LISTENING 行 + 本地地址那一列的端口：9881 的、ESTABLISHED 的、UDP 的都不算。"""
    _patch_netstat(monkeypatch, _NETSTAT_SAMPLE)
    assert tts_service.listener_pid(9880) == 12864


def test_listener_pid_follows_api_url_port(monkeypatch):
    """不传端口时用 config.env 的 TTS_API_URL 解析（这里换成 9881 → 999）。"""
    monkeypatch.setattr(app_config, "TTS_API_URL", "http://127.0.0.1:9881")
    _patch_netstat(monkeypatch, _NETSTAT_SAMPLE)
    assert tts_service.api_port() == 9881
    assert tts_service.listener_pid() == 999


def test_listener_pid_none_when_nobody_listens(monkeypatch):
    _patch_netstat(monkeypatch, "  TCP    127.0.0.1:52000   127.0.0.1:9880   ESTABLISHED   1\n")
    assert tts_service.listener_pid(9880) is None


def test_listener_pid_none_when_netstat_fails(monkeypatch):
    """netstat 不存在 / 超时 / 输出乱码 → None（拿不到 pid 就退回“复用但不杀”）。"""
    _patch_netstat(monkeypatch, exc=OSError("netstat 不存在"))
    assert tts_service.listener_pid(9880) is None
    _patch_netstat(monkeypatch, stdout="完全是乱码\nTCP x y\n")
    assert tts_service.listener_pid(9880) is None


def test_start_tts_service_reuse_returns_listener_pid(monkeypatch):
    """9880 已有人在听：复用、不 Popen；并记下监听者 pid 供退出时收掉。"""
    import main

    got: list = []
    tts_service.subscribe(got.append)
    monkeypatch.setattr(app_config, "ENABLE_TTS", True)
    monkeypatch.setattr(app_config, "TTS_KILL_ON_EXIT", True)
    monkeypatch.setattr(tts_service, "is_ready", lambda timeout=1.0: True)
    monkeypatch.setattr(tts_service, "listener_pid", lambda port=None: 12864)
    monkeypatch.setattr(
        main.subprocess, "Popen", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("不该再拉起"))
    )

    target = main._start_tts_service()

    assert target == 12864                      # int = “复用的那个监听者”，退出时按 pid 杀
    assert any("复用" in m and "12864" in m and "退出时会一并结束" in m for m in got)


def test_start_tts_service_reuse_without_pid_returns_none(monkeypatch):
    """is_ready 说是就绪，但 netstat 查不到 pid（权限/被挡）→ 照样复用，只是退出时不杀。"""
    import main

    got: list = []
    tts_service.subscribe(got.append)
    monkeypatch.setattr(app_config, "ENABLE_TTS", True)
    monkeypatch.setattr(app_config, "TTS_KILL_ON_EXIT", True)
    monkeypatch.setattr(tts_service, "is_ready", lambda timeout=1.0: True)
    monkeypatch.setattr(tts_service, "listener_pid", lambda port=None: None)

    assert main._start_tts_service() is None
    assert any("复用" in m and "退出时会一并结束" not in m for m in got)


def test_start_tts_service_reuse_keeps_external_when_kill_off(monkeypatch):
    """TTS_KILL_ON_EXIT=false：回到老行为——复用但退出不杀（外部实例不归我们管）。"""
    import main

    got: list = []
    tts_service.subscribe(got.append)
    monkeypatch.setattr(app_config, "ENABLE_TTS", True)
    monkeypatch.setattr(app_config, "TTS_KILL_ON_EXIT", False)
    monkeypatch.setattr(tts_service, "is_ready", lambda timeout=1.0: True)
    monkeypatch.setattr(tts_service, "listener_pid", lambda port=None: 12864)

    assert main._start_tts_service() is None
    assert any("复用" in m and "退出时会一并结束" not in m for m in got)


def test_start_tts_service_kills_nothing_when_tts_disabled(monkeypatch):
    import main

    monkeypatch.setattr(app_config, "ENABLE_TTS", False)
    monkeypatch.setattr(
        tts_service, "is_ready", lambda timeout=1.0: (_ for _ in ()).throw(AssertionError("不该探测"))
    )
    assert main._start_tts_service() is None


def test_start_tts_service_popen_when_port_free(monkeypatch, tmp_path):
    """9880 没人听：自己 Popen 拉起并 mark_started()，返回值是 Popen（退出时杀整棵树）。"""
    import main

    bat = tmp_path / "api_v2.bat"
    bat.write_text("@echo off\n", encoding="utf-8")
    started = []
    fake_proc = _FakePopen(pid=4321)
    monkeypatch.setattr(app_config, "ENABLE_TTS", True)
    monkeypatch.setattr(app_config, "TTS_BAT_PATH", str(bat))
    monkeypatch.setattr(tts_service, "is_ready", lambda timeout=1.0: False)
    monkeypatch.setattr(tts_service, "mark_started", lambda: started.append(True))
    monkeypatch.setattr(main.subprocess, "Popen", lambda path, shell=False: fake_proc)

    assert main._start_tts_service() is fake_proc
    assert started == [True]


def test_kill_tts_tree_by_pid_uses_taskkill_and_runs_once(monkeypatch):
    """复用路径拿到的是 int pid：taskkill /PID <pid> /T /F；atexit + finally 各调一次也只杀一次。"""
    import main

    calls = []

    def fake_run(cmd, **kw):
        calls.append(tuple(cmd))
        return types.SimpleNamespace(returncode=0)

    _patch_subprocess(monkeypatch, main, fake_run)

    main._kill_tts_tree(50001)
    main._kill_tts_tree(50001)

    assert calls == [("taskkill", "/PID", "50001", "/T", "/F")]


def test_kill_tts_tree_by_pid_survives_taskkill_failure(monkeypatch):
    """按 pid 杀失败（进程已不在 / 没权限）只记日志，不能把退出流程炸掉。"""
    import main

    _patch_subprocess(monkeypatch, main, lambda cmd, **kw: types.SimpleNamespace(returncode=128))

    main._kill_tts_tree(50002)   # 不抛
