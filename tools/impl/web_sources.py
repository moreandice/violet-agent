"""开源免费数据源（无需 API Key）：天气走 Open-Meteo，汇率走 Frankfurter。

为什么换源（live 评测暴露的问题）：
- 天气旧源 wttr.in 经常被限流，直接返回一张 HTML 错误页 → 工具只能报「暂时不可用」；
- 汇率旧源是 akshare 的百度报价接口，同样经常拿不到数。
新源都是公开、免费、不用注册的开源项目：
- 天气 **Open-Meteo**（https://open-meteo.com ，CC BY 4.0）
    geocoding-api.open-meteo.com/v1/search   城市名 → 经纬度
    api.open-meteo.com/v1/forecast           当前实况 + 今日降水概率
  定位兜底 **Photon**（https://photon.komoot.io ，OSM 数据）：Open-Meteo 的地名索引缺
  一部分中文市名（项目城市表 59 个里 宣城/淮南/常州/扬州/温州/汕头/厦门/泉州 8 个返回空），
  这时用它再定一次位，拿到经纬度后仍走 Open-Meteo 的实况接口。
- 汇率 **Frankfurter**（https://frankfurter.dev ，数据来自欧洲央行 ECB）
    api.frankfurter.app/latest?from=USD&to=CNY

契约：成功返回**给人看的中文文本**；任何失败都抛 ``WebSourceError``（带人话原因）。
``tools/impl/web.py`` 捕获后回退旧源（wttr.in / akshare），两条路都失败工具才对外报错。

两条纪律：
- ``requests`` 只在函数里懒加载：``import tools.impl.web`` 不触发网络库导入（无头评测会检查）；
- 解析 / 拼句写成纯函数（``describe_weather`` / ``describe_fx`` / ``weather_code_text``），
  不联网也能单测。
"""

from __future__ import annotations

from typing import Any, Mapping

OPEN_METEO_GEOCODE = "https://geocoding-api.open-meteo.com/v1/search"
OPEN_METEO_FORECAST = "https://api.open-meteo.com/v1/forecast"
PHOTON_SEARCH = "https://photon.komoot.io/api/"
FRANKFURTER_LATEST = "https://api.frankfurter.app/latest"

# 秒：单次 HTTP 请求上限。天气要串 2 个请求（定位 + 实况）、汇率也是 2 个，
# 所以最坏 2×5=10 秒，仍给工具层的「失败后回退旧源」留出余量（见 web.py 的 timeout）。
DEFAULT_TIMEOUT = 5.0

__all__ = [
    "WebSourceError",
    "weather_code_text",
    "describe_weather",
    "describe_fx",
    "fetch_weather",
    "fetch_fx",
    "DEFAULT_TIMEOUT",
    "PHOTON_SEARCH",
]


class WebSourceError(RuntimeError):
    """首选源拿不到数据（断网 / 超时 / 返回错误页 / 城市查不到）。调用方据此回退旧源。"""


def _get_json(url: str, params: Mapping[str, Any], timeout: float = DEFAULT_TIMEOUT) -> Any:
    """GET 一个 JSON 接口；任何不像 JSON 的东西都折成 WebSourceError。"""
    import requests  # 懒加载：import 本模块不应该把 requests 也拉进来

    try:
        resp = requests.get(
            url, params=dict(params), timeout=timeout, headers={"User-Agent": "agent-assistant/1.0"}
        )
    except Exception as err:  # 断网 / DNS / 超时
        raise WebSourceError(f"请求失败：{type(err).__name__}: {err}") from err
    if resp.status_code != 200:
        raise WebSourceError(f"HTTP {resp.status_code}")
    try:
        return resp.json()
    except ValueError as err:
        raise WebSourceError("返回的不是 JSON（多半是错误页 / 限流页）") from err


# ------------------------------------------------------------------ 天气：Open-Meteo

# WMO 天气代码 → 中文（Open-Meteo 文档 的 weather_code 表）
_WMO_CODES: dict[int, str] = {
    0: "晴",
    1: "大致晴朗",
    2: "多云",
    3: "阴",
    45: "雾",
    48: "雾凇",
    51: "小毛毛雨",
    53: "毛毛雨",
    55: "大毛毛雨",
    56: "冻毛毛雨",
    57: "强冻毛毛雨",
    61: "小雨",
    63: "中雨",
    65: "大雨",
    66: "冻雨",
    67: "强冻雨",
    71: "小雪",
    73: "中雪",
    75: "大雪",
    77: "米雪",
    80: "阵雨",
    81: "强阵雨",
    82: "暴雨",
    85: "阵雪",
    86: "强阵雪",
    95: "雷阵雨",
    96: "雷阵雨伴小冰雹",
    99: "雷阵雨伴大冰雹",
}


def weather_code_text(code: Any) -> str:
    """WMO 天气代码 → 中文。未知代码原样回显，保住信息、不崩。"""
    try:
        return _WMO_CODES.get(int(code), f"未知天气({code})")
    except (TypeError, ValueError):
        return f"未知天气({code})"


def _num(value: Any, fmt: str = "{:.1f}") -> str:
    """数字格式化；缺字段写「未知」而不是抛异常。"""
    try:
        return fmt.format(float(value))
    except (TypeError, ValueError):
        return "未知"


def _first(daily: Mapping[str, Any], key: str) -> Any:
    """Open-Meteo 的 daily 是一天一个元素的列表；取今天（第 0 个）。"""
    seq = daily.get(key) or []
    if isinstance(seq, (list, tuple)) and seq:
        return seq[0]
    return None


def describe_weather(
    city: str,
    place: Mapping[str, Any],
    current: Mapping[str, Any],
    daily: Mapping[str, Any],
) -> str:
    """把 Open-Meteo 的定位结果 + 实况 + 今日预报拼成一句中文（纯函数，可离线单测）。"""
    name = str(place.get("name") or city).strip() or city
    where = " ".join(
        part for part in (str(place.get("country") or "").strip(), str(place.get("admin1") or "").strip()) if part
    )
    head = f"{name}（{where}）" if where else name

    parts = [
        f"{head}：{weather_code_text(current.get('weather_code'))}，气温 {_num(current.get('temperature_2m'))}℃"
        f"（体感 {_num(current.get('apparent_temperature'))}℃）",
        f"湿度 {_num(current.get('relative_humidity_2m'), '{:.0f}')}%",
        f"风速 {_num(current.get('wind_speed_10m'))} km/h",
    ]
    rain = _first(daily, "precipitation_probability_max")
    if rain is not None:
        parts.append(f"今日降水概率 {_num(rain, '{:.0f}')}%")
    hi, lo = _first(daily, "temperature_2m_max"), _first(daily, "temperature_2m_min")
    if hi is not None and lo is not None:
        parts.append(f"今日 {_num(lo)}~{_num(hi)}℃")
    return "，".join(parts) + "。"


def _photon_feature(payload: Any) -> dict | None:
    """从 Photon 的 FeatureCollection 里挑一条「城市级」结果（osm_key == "place"）。

    Photon 按相关度排序，第一条经常是火车站 / 公司（查「宣城」首位是宣城站），
    所以只认 osm_key == "place" 的；一条都没有就返回 None（交给外层当定位失败）。
    """
    features = (payload or {}).get("features") or []
    for feat in features:
        if not isinstance(feat, Mapping):
            continue
        props = feat.get("properties") or {}
        coords = (feat.get("geometry") or {}).get("coordinates") or []
        if props.get("osm_key") == "place" and len(coords) >= 2:
            return feat
    return None


def _photon_place(feat: Mapping[str, Any]) -> tuple[dict, float, float]:
    """Photon feature → (describe_weather 用的 place 字典, 纬度, 经度)。"""
    props = feat.get("properties") or {}
    lon, lat = (feat.get("geometry") or {}).get("coordinates")[:2]
    place = {
        "name": props.get("name") or props.get("city") or "",
        "country": props.get("country") or "",
        "admin1": props.get("state") or "",
    }
    return place, float(lat), float(lon)


def _locate_city(city: str, timeout: float = DEFAULT_TIMEOUT) -> tuple[dict, Any, Any]:
    """城市名 → (place, 纬度, 经度)。Open-Meteo geocoding 查不到时用 Photon 兜底。

    两条都失败抛 WebSourceError（调用方据此回退 wttr.in）。
    """
    geo = _get_json(
        OPEN_METEO_GEOCODE,
        {"name": city, "count": 1, "language": "zh", "format": "json"},
        timeout,
    )
    results = (geo or {}).get("results") or []
    if results:
        place = results[0]
        lat, lon = place.get("latitude"), place.get("longitude")
        if lat is None or lon is None:
            raise WebSourceError("Open-Meteo 定位结果里没有经纬度")
        return place, lat, lon

    feat = _photon_feature(_get_json(PHOTON_SEARCH, {"q": city, "limit": 5}, timeout))
    if feat is None:
        raise WebSourceError(f"查不到这个城市：{city}（Open-Meteo 与 Photon 都没有结果）")
    return _photon_place(feat)


def fetch_weather(city: str, timeout: float = DEFAULT_TIMEOUT) -> str:
    """城市名 → 经纬度（Open-Meteo，缺中文名时 Photon 兜底）→ Open-Meteo 当前实况。

    任何失败抛 WebSourceError（调用方回退 wttr.in）。
    """
    place, lat, lon = _locate_city(city, timeout)
    payload = _get_json(
        OPEN_METEO_FORECAST,
        {
            "latitude": lat,
            "longitude": lon,
            "current": "temperature_2m,apparent_temperature,relative_humidity_2m,weather_code,wind_speed_10m",
            "daily": "precipitation_probability_max,temperature_2m_max,temperature_2m_min",
            "timezone": "auto",
            "forecast_days": 1,
        },
        timeout,
    )
    return describe_weather(
        city, place, (payload or {}).get("current") or {}, (payload or {}).get("daily") or {}
    )


# ------------------------------------------------------------------ 汇率：Frankfurter


def describe_fx(usd: Mapping[str, Any], jpy: Mapping[str, Any]) -> list[str]:
    """把两次 Frankfurter 返回拼成两行中文（纯函数，可离线单测）。"""
    usd_rate = (usd.get("rates") or {}).get("CNY")
    jpy_rate = (jpy.get("rates") or {}).get("CNY")
    if usd_rate is None or jpy_rate is None:
        raise WebSourceError("Frankfurter 返回里没有 CNY 汇率")
    date = str(usd.get("date") or jpy.get("date") or "").strip()
    suffix = f"（{date}）" if date else ""
    return [
        f"美元兑人民币：{float(usd_rate):.4f}{suffix}",
        f"日元兑人民币：{float(jpy_rate):.4f}{suffix}",
    ]


def fetch_fx(timeout: float = DEFAULT_TIMEOUT) -> list[str]:
    """Frankfurter：USD→CNY、JPY→CNY。失败抛 WebSourceError（调用方回退 akshare 百度源）。"""
    usd = _get_json(FRANKFURTER_LATEST, {"from": "USD", "to": "CNY"}, timeout)
    jpy = _get_json(FRANKFURTER_LATEST, {"from": "JPY", "to": "CNY"}, timeout)
    return describe_fx(usd or {}, jpy or {})
