"""TTS 冷启动优化（core/tts_service.py + core/tts.py 的就绪等待/预热）的离线测试。

不碰真 GPT-SoVITS、不联网、不加载 m2m100：HTTP 全部用假货替换。
"""

from __future__ import annotations

import time

import pytest
import requests

import app_config
from core import tts_service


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
    return tts


def _fake_synth(tmp_path, calls):
    """假 synthesize：把假 wav 字节写进临时目录并返回路径（ensure_greeting_audio 会去读它）。"""

    def fake(text, lang, use_cache=True):
        calls.append((text, lang, use_cache))
        out = tmp_path / f"fake_{lang}_{len(calls)}.wav"
        out.write_bytes(b"RIFF" + text.encode("utf-8"))
        return str(out)

    return fake


def test_warm_up_generates_fixed_greeting_zh_and_ja_permanently(tts_mod, tmp_path, monkeypatch):
    """就绪后预热的第一句固定为「客人您好，有什么可以帮助您？」：中/日两版都真合成并永久落盘。"""
    calls = []
    monkeypatch.setattr(tts_mod, "synthesize", _fake_synth(tmp_path, calls))

    cost = tts_mod.warm_up()
    assert isinstance(cost, float) and cost >= 0.0
    assert calls == [
        ("客人您好，有什么可以帮助您？", "zh", False),          # 必须绕过缓存，否则垫不掉 GPU 首句
        ("お客様、こんにちは。どのようなご用件でしょうか？", "ja", False),
    ]
    zh = tmp_path / "permanent" / "greeting_zh.wav"
    ja = tmp_path / "permanent" / "greeting_ja.wav"
    assert zh.is_file() and zh.read_bytes().startswith(b"RIFF")
    assert ja.is_file() and ja.read_bytes().startswith(b"RIFF")
    assert tts_mod.warm_up() is None   # 只预热一次
    assert len(calls) == 2


def test_warm_up_reuses_saved_ja_greeting_on_next_boot(tts_mod, tmp_path, monkeypatch):
    """日文问候存过就复用（省一次 ~3.5s 合成）；中文版每次都真合成一遍来垫 GPU 首句开销。"""
    ja = tmp_path / "permanent" / "greeting_ja.wav"
    ja.write_bytes(b"RIFF-saved-ja")
    calls = []
    monkeypatch.setattr(tts_mod, "synthesize", _fake_synth(tmp_path, calls))

    assert tts_mod.warm_up() is not None
    assert calls == [("客人您好，有什么可以帮助您？", "zh", False)]
    assert ja.read_bytes() == b"RIFF-saved-ja"   # 存档原样保留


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


def test_clear_history_audio_keeps_permanent_greeting_and_cache(tts_mod, tmp_path):
    """开机清理只删根目录下的临时 wav：permanent/（固定问候）和 cache/ 都不动。"""
    (tmp_path / "tmp_x.wav").write_bytes(b"x")
    (tmp_path / "permanent" / "greeting_zh.wav").write_bytes(b"keep")
    (tmp_path / "permanent" / "greeting_ja.wav").write_bytes(b"keep")
    (tmp_path / "cache" / "abc.wav").write_bytes(b"keep2")

    tts_mod.clear_history_audio()

    assert not (tmp_path / "tmp_x.wav").exists()
    assert (tmp_path / "permanent" / "greeting_zh.wav").read_bytes() == b"keep"
    assert (tmp_path / "permanent" / "greeting_ja.wav").read_bytes() == b"keep"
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