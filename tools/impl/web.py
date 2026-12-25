"""联网抓取工具：把 crawler.py 的老函数包成给模型用的 BaseTool（适配器模式）。

为什么不直接改 crawler.py：
- 老 UI（main.py 的天气挂件）还在用它的原始返回值，改动会牵连旧链路；
- crawler 出错时**不抛异常，而是返回一句"客人，很抱歉……"的中文串**——
  对聊天窗口没问题，但对 Agent 是毒药：模型会把失败当成功。所以适配层必须
  把它识别出来，转成 `ToolResult(ok=False, error=...)`；
- 以后换数据源只改这一层，schema 和工具名不动。

数据源策略（先新后旧，两级兜底）：
- 天气：**Open-Meteo**（开源、免 Key、JSON）→ 失败回退旧源 wttr.in（``crawler.weather``）；
- 汇率：**Frankfurter**（开源、ECB 数据）→ 失败回退旧源 akshare 百度报价（``crawler.money``）；
- 金价：``crawler.gold()``（akshare 上金所 Au99.99，只查这一项，不连带查汇率）；
- 热榜：仍走 crawler（B 站接口）。
新源只提供「拿数据 + 拼成中文」的函数（见 ``tools/impl/web_sources.py``），
本层负责挑源、兜底、把一切失败折成 ``ToolResult(ok=False)``。

crawler 与 akshare 都是懒加载的：只 import 本模块不会变慢；第一次真正调用工具时才
import crawler（它本身已是毫秒级）；只有走到 money() / gold()（akshare 兜底汇率 / 金价）
才会付 `import akshare` 的 3~4 秒 —— 那是用户明确问了汇率/金价才走的路，不在启动链路上。
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from tools.base import BaseTool, ToolResult
from tools.impl.web_sources import fetch_fx, fetch_weather

# crawler 失败时返回的固定话术里的标记词（"客人，很抱歉……" / "……获取失败"）
_FAILURE_MARKERS = ("很抱歉", "暂时无法", "获取失败", "出现故障")


def _crawler():
    """懒加载 crawler 模块（crawler 自身毫秒级；akshare 在 money/gold 里再懒一层）。"""
    import crawler

    return crawler


def _looks_like_failure(text: str) -> bool:
    """判断 crawler 的返回值是不是「假成功」：失败话术或 HTML 错误页。"""
    head = text[:300].lower()
    if "<!doctype html" in head or "<html" in head:
        return True
    return any(marker in text for marker in _FAILURE_MARKERS)


# ------------------------------------------------------------ 天气


class WeatherArgs(BaseModel):
    city: str = Field(
        min_length=1,
        max_length=30,
        description="城市名（中文即可，如 襄阳、北京、上海）。一次只传一个城市。",
    )


class GetWeatherTool(BaseTool):
    name = "get_weather"
    description = (
        "查询指定城市当前的实时天气（气温、天气现象、体感、风力、湿度、今日降水概率），"
        "数据来自 Open-Meteo（备用 wttr.in）。"
        "当用户问“某地天气怎么样 / 冷不冷 / 热不热 / 会不会下雨 / 要不要带伞”时使用。"
        "限制：只返回当前天气，不支持历史天气，也不支持未来多日预报；一次只查一个城市，"
        "多个城市请分多次调用。"
    )
    args_schema = WeatherArgs
    permission = "L1"
    # 预算：首选源最多 2 个请求 × 5 秒 = 10 秒；失败后兜底 crawler 最多 3 秒限流间隔 + 5 秒请求 = 8 秒
    timeout = 25.0

    def run(self, city: str) -> ToolResult:
        city = city.strip()
        if not city:
            return ToolResult(False, error="city 不能为空，请提供城市名（如 襄阳）。")

        # 首选源：Open-Meteo（开源、免费、免 Key，返回 JSON 而不是网页）
        try:
            return ToolResult(True, output=fetch_weather(city))
        except Exception:
            pass  # 首选源任何失败都只意味着「该走兜底了」

        # 兜底：旧源 wttr.in（crawler.weather）；失败话术 / HTML 错误页都转成 ok=False
        try:
            text = (_crawler().weather(city) or "").strip()
        except Exception as err:
            # 不在这里兜成 ok=False：交给 safe_run 统一折成「工具内部异常：…」，
            # 这样错误文案里同时保留「两级都失败」的上下文和原始异常。
            raise RuntimeError(
                "天气服务暂时不可用：首选源 Open-Meteo 与备用源 wttr.in 都失败"
                f"（{type(err).__name__}: {err}）"
            ) from err
        if not text:
            return ToolResult(False, error="天气服务返回空内容，可能网络不通或城市名无法识别。请稍后重试。")
        if _looks_like_failure(text):
            return ToolResult(
                False,
                error="天气服务暂时不可用（Open-Meteo 与备用源 wttr.in 都没拿到数据）。可稍后重试，或告知用户暂时查不到。",
            )
        return ToolResult(True, output=text)


# ------------------------------------------------------------ 热点


class HotNewsArgs(BaseModel):
    """无参数工具：模型调用时传 {}。"""


class HotNewsTool(BaseTool):
    name = "hot_news"
    description = (
        "获取 B 站今日热门视频榜单（前 5 条标题与播放量）。"
        "当用户问“最近有什么热点 / 热搜 / 热门视频 / 最近大事”时使用。无参数。"
        "限制：只覆盖 B 站热榜，不覆盖全网新闻。"
    )
    args_schema = HotNewsArgs
    permission = "L1"
    timeout = 20.0  # 3 秒限流间隔 + 10 秒请求超时 + 余量

    def run(self) -> ToolResult:
        text = (_crawler().hot_news() or "").strip()
        if not text:
            return ToolResult(False, error="资讯站点返回空内容，可能网络不通。请稍后重试。")
        if _looks_like_failure(text):
            return ToolResult(
                False,
                error="热点服务暂时不可用（断网或被限流）。可稍后重试，或告知用户暂时拿不到热点。",
            )
        return ToolResult(True, output=text)


# ------------------------------------------------------------ 汇率 / 金价


class MarketQuoteArgs(BaseModel):
    """无参数工具：模型调用时传 {}。"""


class MarketQuoteTool(BaseTool):
    name = "market_quote"
    description = (
        "获取最新财经行情：美元兑人民币、日元兑人民币汇率，以及上海金交所 Au99.99 金价。"
        "当用户问“汇率 / 美元 / 日元 / 人民币 / 金价 / 黄金多少钱”时使用。无参数。"
        "数据来自 Frankfurter（欧洲央行汇率，备用 akshare 百度报价）与 akshare 上海金交所。"
        "限制：只有这三项，不含股票、基金；某一项标注“获取失败”表示该项本次没取到。"
    )
    args_schema = MarketQuoteArgs
    permission = "L1"
    # 预算：首选汇率 2 个请求 × 5 秒 = 10 秒；金价 akshare 一个调用（限流间隔 3 秒 + 请求）；
    # 若汇率整体回退旧源，还要容下 crawler.money() 连调 3 个 akshare 接口的耗时
    timeout = 40.0

    def run(self) -> ToolResult:
        # 首选源：Frankfurter 拿两条汇率（开源、ECB 数据、JSON）
        try:
            fx = fetch_fx()
        except Exception:
            fx = None

        if fx is not None:
            # 汇率已由新源拿到；金价仍走 crawler.gold()（akshare 上金所，只查这一项）
            try:
                gold = (_crawler().gold() or "").strip()
            except Exception:
                gold = ""
            if not gold or "失败" in gold or _looks_like_failure(gold):
                gold = "上海金价获取失败"
            # 部分失败（金价没取到）仍是成功：失败项留在原文里给模型看
            return ToolResult(True, output="\n".join([*fx, gold]))

        # 兜底：新源整体失败 → 回退旧源 akshare（汇率 + 金价都从 crawler 出）
        text = (_crawler().money() or "").strip()
        if not text:
            return ToolResult(False, error="行情服务返回空内容，可能网络不通。请稍后重试。")
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        failed = [ln for ln in lines if "失败" in ln]
        if lines and len(failed) == len(lines):
            return ToolResult(
                False,
                error="行情数据全部获取失败（接口变动或网络不通）。可稍后重试，或告知用户暂时查不到。",
            )
        # 部分失败：ok=True，原文里的“xx 获取失败”交给模型自己看
        return ToolResult(True, output=text)


__all__ = [
    "WeatherArgs",
    "GetWeatherTool",
    "HotNewsArgs",
    "HotNewsTool",
    "MarketQuoteArgs",
    "MarketQuoteTool",
]