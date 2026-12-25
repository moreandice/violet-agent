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
    monkeypatch.setattr(tts, "OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr(tts, "CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(tts, "_WARMED", False)
    return tts


def test_warm_up_synthesizes_one_sentence_without_cache(tts_mod, monkeypatch):
    monkeypatch.setattr(app_config, "TTS_WARMUP_TEXT", "你好，我在。")
    calls = []

    def fake_synth(text, lang, use_cache=True):
        calls.append((text, lang, use_cache))
        return "fake.wav"

    monkeypatch.setattr(tts_mod, "synthesize", fake_synth)
    cost = tts_mod.warm_up()
    assert isinstance(cost, float) and cost >= 0.0
    assert calls == [("你好，我在。", "zh", False)]  # 必须绕过缓存，否则垫不掉 GPU 首句
    assert tts_mod.warm_up() is None  # 只预热一次
    assert len(calls) == 1


def test_warm_up_can_be_disabled_by_empty_text(tts_mod, monkeypatch):
    monkeypatch.setattr(app_config, "TTS_WARMUP_TEXT", "   ")
    calls = []
    monkeypatch.setattr(tts_mod, "synthesize", lambda *a, **k: calls.append(1) or "x.wav")
    assert tts_mod.warm_up() is None
    assert calls == []


def test_warm_up_failure_is_quiet(tts_mod, monkeypatch):
    monkeypatch.setattr(app_config, "TTS_WARMUP_TEXT", "你好")
    monkeypatch.setattr(tts_mod, "synthesize", lambda *a, **k: None)
    assert tts_mod.warm_up() is None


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