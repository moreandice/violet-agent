"""tools/impl/web_sources.py 的单元测试：纯函数解析 + 用假 _get_json 模拟 Open-Meteo / Frankfurter。

全部离线：不联网、不 import requests（requests 在 _get_json 里懒加载）。
"""

from __future__ import annotations

import pytest

from tools.impl import web_sources as ws
from tools.impl.web_sources import (
    WebSourceError,
    describe_fx,
    describe_weather,
    fetch_fx,
    fetch_weather,
    weather_code_text,
)


# ------------------------------------------------------------------ WMO 代码 → 中文


def test_weather_code_text_maps_known_codes_and_keeps_unknown():
    assert weather_code_text(0) == "晴"
    assert weather_code_text(61) == "小雨"
    assert weather_code_text(95) == "雷阵雨"
    assert weather_code_text("63") == "中雨"  # 字符串数字也认
    assert weather_code_text(123) == "未知天气(123)"  # 未知代码原样回显，不崩
    assert weather_code_text(None) == "未知天气(None)"
    assert weather_code_text("abc") == "未知天气(abc)"


# ------------------------------------------------------------------ 天气拼句


PLACE = {"name": "襄阳", "country": "中国", "admin1": "湖北省"}
CURRENT = {
    "temperature_2m": 21.4,
    "apparent_temperature": 20.0,
    "relative_humidity_2m": 63,
    "weather_code": 2,
    "wind_speed_10m": 8.6,
}
DAILY = {
    "precipitation_probability_max": [15],
    "temperature_2m_max": [24.2],
    "temperature_2m_min": [13.8],
}


def test_describe_weather_contains_all_expected_fields():
    text = describe_weather("襄阳", PLACE, CURRENT, DAILY)
    assert text.startswith("襄阳（中国 湖北省）：多云")
    assert "气温 21.4℃" in text and "体感 20.0℃" in text
    assert "湿度 63%" in text
    assert "风速 8.6 km/h" in text
    assert "今日降水概率 15%" in text
    assert "今日 13.8~24.2℃" in text


def test_describe_weather_tolerates_missing_fields():
    # 只有 weather_code，别的字段都没有：不能抛异常，缺的写「未知」，daily 整块缺席就跳过
    text = describe_weather("襄阳", {}, {"weather_code": 0}, {})
    assert "襄阳：晴" in text
    assert "气温 未知℃" in text
    assert "湿度 未知%" in text
    assert "降水概率" not in text  # daily 没给就不硬编
    assert "今日 " not in text.replace("今日降水", "")


# ------------------------------------------------------------------ 汇率拼句


def test_describe_fx_formats_two_lines_with_date():
    usd = {"date": "2026-12-23", "rates": {"CNY": 7.1234}}
    jpy = {"date": "2026-12-23", "rates": {"CNY": 0.04912}}
    lines = describe_fx(usd, jpy)
    assert lines == [
        "美元兑人民币：7.1234（2026-12-23）",
        "日元兑人民币：0.0491（2026-12-23）",
    ]


def test_describe_fx_missing_rate_raises_web_source_error():
    with pytest.raises(WebSourceError, match="CNY"):
        describe_fx({"date": "2026-12-23", "rates": {}}, {"rates": {"CNY": 0.049}})
    with pytest.raises(WebSourceError):
        describe_fx({"rates": {"CNY": 7.1}}, {})


# ------------------------------------------------------------------ fetch_*：假 _get_json


def test_fetch_weather_geocodes_then_forecasts(monkeypatch):
    calls: list[tuple[str, dict]] = []

    def fake_get_json(url, params, timeout=ws.DEFAULT_TIMEOUT):
        calls.append((url, dict(params)))
        if url == ws.OPEN_METEO_GEOCODE:
            return {"results": [dict(PLACE, latitude=32.0, longitude=112.1)]}
        return {"current": CURRENT, "daily": DAILY}

    monkeypatch.setattr(ws, "_get_json", fake_get_json)
    text = fetch_weather("襄阳")

    assert "襄阳（中国 湖北省）：多云" in text
    assert "今日降水概率 15%" in text
    assert calls[0][0] == ws.OPEN_METEO_GEOCODE and calls[0][1]["name"] == "襄阳"
    assert calls[1][0] == ws.OPEN_METEO_FORECAST
    assert calls[1][1]["latitude"] == 32.0 and calls[1][1]["longitude"] == 112.1


@pytest.mark.parametrize(
    "geo",
    [{}, {"results": []}, {"results": [{"name": "襄阳"}]}, None],
)
def test_fetch_weather_bad_geocode_raises(monkeypatch, geo):
    monkeypatch.setattr(ws, "_get_json", lambda *a, **k: geo)
    with pytest.raises(WebSourceError):
        fetch_weather("不存在的城市")


def test_fetch_fx_requests_usd_and_jpy(monkeypatch):
    seen: list[dict] = []

    def fake_get_json(url, params, timeout=ws.DEFAULT_TIMEOUT):
        seen.append(dict(params))
        assert url == ws.FRANKFURTER_LATEST
        return {"date": "2026-12-23", "rates": {"CNY": 7.1 if params["from"] == "USD" else 0.049}}

    monkeypatch.setattr(ws, "_get_json", fake_get_json)
    lines = fetch_fx()
    assert lines[0].startswith("美元兑人民币：7.1000")
    assert lines[1].startswith("日元兑人民币：0.0490")
    assert [p["from"] for p in seen] == ["USD", "JPY"]
    assert all(p["to"] == "CNY" for p in seen)


# ------------------------------------------------------------------ _get_json：HTTP 失败折成 WebSourceError


class FakeResp:
    def __init__(self, status_code=200, payload=None, json_error=False):
        self.status_code = status_code
        self._payload = payload
        self._json_error = json_error

    def json(self):
        if self._json_error:
            raise ValueError("not json")
        return self._payload


def test_get_json_wraps_request_exception(monkeypatch):
    import types

    fake_requests = types.SimpleNamespace(get=lambda *a, **k: (_ for _ in ()).throw(TimeoutError("boom")))
    monkeypatch.setitem(__import__("sys").modules, "requests", fake_requests)
    with pytest.raises(WebSourceError, match="TimeoutError"):
        ws._get_json("http://x", {})


def test_get_json_rejects_non_200_and_non_json(monkeypatch):
    import sys
    import types

    def make(resp):
        return types.SimpleNamespace(get=lambda *a, **k: resp)

    monkeypatch.setitem(sys.modules, "requests", make(FakeResp(status_code=503)))
    with pytest.raises(WebSourceError, match="HTTP 503"):
        ws._get_json("http://x", {})

    monkeypatch.setitem(sys.modules, "requests", make(FakeResp(json_error=True)))
    with pytest.raises(WebSourceError, match="不是 JSON"):
        ws._get_json("http://x", {})

    monkeypatch.setitem(sys.modules, "requests", make(FakeResp(payload={"ok": 1})))
    assert ws._get_json("http://x", {}) == {"ok": 1}


def test_web_sources_import_does_not_import_requests():
    import subprocess
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    code = (
        "import sys; import tools.impl.web_sources; "
        "raise SystemExit(1 if 'requests' in sys.modules else 0)"
    )
    proc = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", code],
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr

# ------------------------------------------------------------------ 定位兜底：Open-Meteo 缺中文名 → Photon


PHOTON_STATION = {
    "type": "Feature",
    "properties": {"osm_key": "railway", "osm_value": "station", "name": "宣城", "city": "宣城市"},
    "geometry": {"type": "Point", "coordinates": [118.769, 30.949]},
}
PHOTON_CITY = {
    "type": "Feature",
    "properties": {
        "osm_key": "place",
        "osm_value": "city",
        "name": "宣城市",
        "state": "安徽省",
        "country": "中国",
    },
    "geometry": {"type": "Point", "coordinates": [118.754, 30.941]},
}


def _weather_fake(monkeypatch, *, geo, photon):
    """假 _get_json：按 URL 分流（geocode / photon / forecast），并记录每次调用。"""
    calls: list[tuple[str, dict]] = []

    def fake_get_json(url, params, timeout=ws.DEFAULT_TIMEOUT):
        calls.append((url, dict(params)))
        if url == ws.OPEN_METEO_GEOCODE:
            return geo
        if url == ws.PHOTON_SEARCH:
            return photon
        return {"current": CURRENT, "daily": DAILY}

    monkeypatch.setattr(ws, "_get_json", fake_get_json)
    return calls


def test_fetch_weather_falls_back_to_photon_when_open_meteo_has_no_city(monkeypatch):
    # 2026-12-25 实测：Open-Meteo geocoding 查「宣城」返回空 results，Photon 能查到
    calls = _weather_fake(
        monkeypatch, geo={"results": []}, photon={"features": [PHOTON_STATION, PHOTON_CITY]}
    )
    text = fetch_weather("宣城")

    assert "宣城市（中国 安徽省）：多云" in text
    assert calls[1][0] == ws.PHOTON_SEARCH and calls[1][1]["q"] == "宣城"
    assert calls[2][0] == ws.OPEN_METEO_FORECAST  # 定位换了，实况接口还是 Open-Meteo
    assert calls[2][1]["latitude"] == 30.941 and calls[2][1]["longitude"] == 118.754


def test_photon_feature_skips_non_place():
    # 首位是火车站，必须跳过它拿 osm_key == "place" 的城市
    assert ws._photon_feature({"features": [PHOTON_STATION, PHOTON_CITY]}) is PHOTON_CITY
    assert ws._photon_feature({"features": [PHOTON_STATION]}) is None
    assert ws._photon_feature({}) is None
    assert ws._photon_feature(None) is None
    # 坐标不完整（只有经度）的也不能要
    broken = {"properties": {"osm_key": "place"}, "geometry": {"coordinates": [1.0]}}
    assert ws._photon_feature({"features": [broken]}) is None


def test_fetch_weather_raises_when_both_geocoders_fail(monkeypatch):
    _weather_fake(monkeypatch, geo={"results": []}, photon={"features": []})
    with pytest.raises(WebSourceError, match="Photon"):
        fetch_weather("不存在的地方")


def test_fetch_weather_propagates_photon_network_error(monkeypatch):
    def fake_get_json(url, params, timeout=ws.DEFAULT_TIMEOUT):
        if url == ws.OPEN_METEO_GEOCODE:
            return {"results": []}
        raise WebSourceError("请求失败：TimeoutError: boom")

    monkeypatch.setattr(ws, "_get_json", fake_get_json)
    with pytest.raises(WebSourceError, match="TimeoutError"):
        fetch_weather("宣城")
