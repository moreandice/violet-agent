"""crawler.weather() 的离线测试：错页不写缓存、缓存新鲜度按写入时间算。

不联网：把 ``crawler.SESSION`` 换成假对象、``CACHE_DIR`` 指到 tmp_path。

另外钉住一条「启动时间回归」：``import crawler`` **不许**把 akshare 拉进来
（它连带 pandas / numpy，约 3~4 秒）。以前 akshare 写在模块顶层，UI 为了 weather
一句 ``from crawler import weather`` 就替整条启动链路白付 3 秒（见 crawler._ak）。
"""

from __future__ import annotations

import importlib
import json
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest


@pytest.fixture()
def crawler_mod(tmp_path, monkeypatch):
    """crawler 模块本体：缓存目录指到 tmp_path，限流等待打桩成 0 秒。"""
    mod = sys.modules.get("crawler") or importlib.import_module("crawler")
    monkeypatch.setattr(mod, "CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(mod, "_wait_http_gap", lambda: None)
    return mod


class FakeResp:
    def __init__(self, text="", status_code=200):
        self.text = text
        self.status_code = status_code


class FakeSession:
    """只实现 .get()：记下每次 URL；resp 是异常就抛出去（模拟断网）。"""

    def __init__(self, resp):
        self.resp = resp
        self.calls: list[str] = []

    def get(self, url, timeout=None, **kw):
        self.calls.append(url)
        if isinstance(self.resp, Exception):
            raise self.resp
        return self.resp


def _use_session(monkeypatch, mod, resp):
    fake = FakeSession(resp)
    monkeypatch.setattr(mod, "SESSION", fake)
    return fake


def _cache_file(tmp_path: Path) -> Path:
    return tmp_path / "weather_宣城.json"


def test_weather_caches_real_text_and_reuses_it_across_calls(crawler_mod, tmp_path, monkeypatch):
    fake = _use_session(monkeypatch, crawler_mod, FakeResp("宣城: ☀️ +5°C 少云"))
    text = crawler_mod.weather("宣城")

    assert text == "宣城: ☀️ +5°C 少云"
    assert json.loads(_cache_file(tmp_path).read_text(encoding="utf-8"))["content"] == text
    assert len(fake.calls) == 1

    # 同一进程再问一次：命中磁盘缓存（按 cache_ts 算新鲜度），不再发请求
    assert crawler_mod.weather("宣城") == text
    assert len(fake.calls) == 1

    # 再模拟一次「重启后的新进程」：只剩磁盘缓存，同样不该再发请求
    assert crawler_mod.weather("宣城") == text
    assert len(fake.calls) == 1


def test_weather_html_error_page_is_not_written_to_cache(crawler_mod, tmp_path, monkeypatch):
    html = "<!DOCTYPE html>\n<html><head><title>wttr.in — Weather Report</title></head></html>"
    _use_session(monkeypatch, crawler_mod, FakeResp(html))

    text = crawler_mod.weather("宣城")

    assert text == crawler_mod.WEATHER_FAIL_TEXT
    assert "很抱歉" in text  # web.py 的 _looks_like_failure 认这个标记
    assert not _cache_file(tmp_path).exists()  # 错页没有写进缓存


@pytest.mark.parametrize("resp", [FakeResp("Too Many Requests", status_code=429), FakeResp("", status_code=200)])
def test_weather_non_200_or_empty_is_failure_and_not_cached(crawler_mod, tmp_path, monkeypatch, resp):
    _use_session(monkeypatch, crawler_mod, resp)
    assert crawler_mod.weather("宣城") == crawler_mod.WEATHER_FAIL_TEXT
    assert not _cache_file(tmp_path).exists()


def test_weather_network_error_returns_failure_text_and_keeps_no_cache(crawler_mod, tmp_path, monkeypatch):
    _use_session(monkeypatch, crawler_mod, ConnectionError("boom"))
    assert crawler_mod.weather("宣城") == crawler_mod.WEATHER_FAIL_TEXT
    assert not _cache_file(tmp_path).exists()


def test_weather_refetches_when_cache_is_older_than_cooldown(crawler_mod, tmp_path, monkeypatch):
    stale = {"content": "宣城: 旧数据", "times": time.time() - crawler_mod.COOLDOWN - 60}
    _cache_file(tmp_path).write_text(json.dumps(stale, ensure_ascii=False), encoding="utf-8")
    fake = _use_session(monkeypatch, crawler_mod, FakeResp("宣城: 新数据"))

    assert crawler_mod.weather("宣城") == "宣城: 新数据"
    assert len(fake.calls) == 1
    assert json.loads(_cache_file(tmp_path).read_text(encoding="utf-8"))["content"] == "宣城: 新数据"


@pytest.mark.parametrize(
    ("text", "bad"),
    [
        ("", True),
        ("   ", True),
        ("<!DOCTYPE html>...", True),
        ("<html><body>oops</body></html>", True),
        ("<title>wttr.in</title>", True),
        ("宣城: ☀️ +5°C", False),
    ],
)
def test_weather_looks_bad(crawler_mod, text, bad):
    assert crawler_mod._weather_looks_bad(text) is bad


# ------------------------------------------------------------ 启动时间回归：akshare 必须懒加载

ROOT = Path(__file__).resolve().parents[1]


def test_import_crawler_does_not_import_akshare():
    """``import crawler`` 不再连带 akshare（3~4 秒，连带 pandas / numpy）。

    以前 akshare 写在模块顶层：ui/mascot_window.py 为了 weather 一句
    ``from crawler import weather``，窗口出现就被拖到 ~4.7s（实测 2.78s 花在这条 import）。
    现在只有 money() / gold() 才真正用到它（crawler._ak）。
    """
    code = "import sys, crawler; print('akshare' in sys.modules)"
    done = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "False", "import crawler 又把 akshare 拉进来了（启动会 +3 秒）"


def test_ak_lazily_imports_and_caches(monkeypatch, crawler_mod):
    """_ak()：第一次调用才去 import akshare，之后复用同一个模块对象。"""
    monkeypatch.setattr(crawler_mod, "_akshare", None)
    fake = types.SimpleNamespace(fx_quote_baidu=lambda **kw: None)
    monkeypatch.setitem(sys.modules, "akshare", fake)

    assert crawler_mod._ak() is fake
    assert crawler_mod._ak() is fake  # 第二次直接拿缓存
