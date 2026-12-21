"""联网抓取工具：把 crawler.py 的老函数包成给模型用的 BaseTool（适配器模式）。

为什么不直接改 crawler.py：
- 老 UI（main.py 的天气挂件）还在用它的原始返回值，改动会牵连旧链路；
- crawler 出错时**不抛异常，而是返回一句"客人，很抱歉……"的中文串**——
  对聊天窗口没问题，但对 Agent 是毒药：模型会把失败当成功。所以适配层必须
  把它识别出来，转成 `ToolResult(ok=False, error=...)`；
- 以后换数据源只改这一层，schema 和工具名不动。

crawler 是懒加载的（它会 `import akshare`，约 2 秒）：只 import 本模块不会变慢，
第一次真正调用工具时才触发。
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from tools.base import BaseTool, ToolResult

# crawler 失败时返回的固定话术里的标记词（"客人，很抱歉……" / "……获取失败"）
_FAILURE_MARKERS = ("很抱歉", "暂时无法", "获取失败", "出现故障")


def _crawler():
    """懒加载 crawler 模块（import 它就要 2 秒的 akshare）。"""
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
        "查询指定城市当前的实时天气（气温、天气现象、体感、风力等），数据来自 wttr.in。"
        "当用户问“某地天气怎么样 / 冷不冷 / 热不热 / 会不会下雨 / 要不要带伞”时使用。"
        "限制：只返回当前天气，不支持历史天气，也不支持未来多日预报；一次只查一个城市，"
        "多个城市请分多次调用。"
    )
    args_schema = WeatherArgs
    permission = "L1"
    timeout = 15.0  # crawler 内部最多先等 3 秒（限流间隔）+ 5 秒请求超时

    def run(self, city: str) -> ToolResult:
        city = city.strip()
        if not city:
            return ToolResult(False, error="city 不能为空，请提供城市名（如 襄阳）。")
        text = (_crawler().weather(city) or "").strip()
        if not text:
            return ToolResult(False, error="天气服务返回空内容，可能网络不通或城市名无法识别。请稍后重试。")
        if _looks_like_failure(text):
            return ToolResult(
                False,
                error="天气服务暂时不可用（断网、被限流或返回了错误页）。可稍后重试，或告知用户暂时查不到。",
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
        "限制：只有这三项，不含股票、基金；某一项标注“获取失败”表示该项本次没取到。"
    )
    args_schema = MarketQuoteArgs
    permission = "L1"
    timeout = 30.0  # akshare 要连调 3 个接口，给足余量

    def run(self) -> ToolResult:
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