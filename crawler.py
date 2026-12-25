import requests
import json
import time
import os
import traceback

# akshare 懒加载（见 _ak）：它 import 一次要 3~4 秒（连带 pandas / numpy / bs4）。
# 以前写在模块顶层 → 只要谁 import 了 crawler 就付这 3~4 秒：
# ui/mascot_window.py 为了 weather 就 `from crawler import weather`，而它又在
# main() 建窗口的关键路径上 → 窗口出现被拖到 ~4.7s。weather / hot_news 根本用不到
# akshare，只有 money() / gold() 才用，所以挪到真正用它的那一刻再 import。
_akshare = None


def _ak():
    """懒加载 akshare 模块（第一次查汇率 / 金价时才 import）。"""
    global _akshare
    if _akshare is None:
        import akshare

        _akshare = akshare
    return _akshare

CACHE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "cache")
os.makedirs(CACHE_DIR, exist_ok=True)
CACHE_EXPIRE = 21600
COOLDOWN = 600
MIN_REQ_GAP = 3.0  

SESSION = requests.Session()
SESSION.headers.update({
    "User-Agent":"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36"
})

_last_global_http = 0.0

def _wait_http_gap():
    global _last_global_http
    now = time.time()
    diff = now - _last_global_http
    if diff < MIN_REQ_GAP:
        time.sleep(MIN_REQ_GAP - diff)
    _last_global_http = time.time()

def read_cache(cache_name:str):
    cache_path = os.path.join(CACHE_DIR, f"{cache_name}.json")
    if os.path.exists(cache_path):
        try:
            with open(cache_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
                if time.time() - data.get('times', 0) < CACHE_EXPIRE:
                    return data.get('content'), data.get("times",0)
        except Exception:
            pass
    return None, 0

def write_cache(cache_name:str,content:str):
    cache_path = os.path.join(CACHE_DIR, f"{cache_name}.json")
    save_path={
        "content":content,
        "times":time.time()
    }
    with open(cache_path, 'w', encoding='utf-8') as f:
        json.dump(save_path, f, ensure_ascii=False,indent=2)

WEATHER_FAIL_TEXT = "客人，很抱歉，获取该地天气信息失败，暂时无法为您播报。"


def _weather_looks_bad(text:str)->bool:
    """wttr.in 被限流 / 出错时回的是 HTML 页面（<title>wttr.in — Weather Report</title>）。

    这种「假成功」不能当天气返回，更不能写进缓存——否则 6 小时内的下一次查询
    读到的还是这张 HTML 错页（2026-12-25 的 bug：weather_宣城.json 里存的就是 HTML）。
    """
    head = text.lstrip()[:200].lower()
    if not head:
        return True
    return "<!doctype" in head or "<html" in head or "<title" in head


def weather(city:str)->str:
    cache_name = f"weather_{city}"
    content, cache_ts = read_cache(cache_name)
    # 新鲜度按缓存自己的写入时间 cache_ts 算。旧写法比的是 city_last_req（进程内字典，
    # 新进程里是 0）→ 跨进程第一次永远读不到缓存、必然重发一次请求，缓存形同虚设。
    if content and time.time() - cache_ts < COOLDOWN:
        return content
    try:
        _wait_http_gap()
        url = f"https://wttr.in/{city}?format=4&lang=zh"
        response = SESSION.get(url,timeout=5)
        content = response.text[:1000].strip()
        if response.status_code != 200 or _weather_looks_bad(content):
            # 不写缓存：这张错页不能留给下一次
            return WEATHER_FAIL_TEXT
        write_cache(cache_name,content)
        return content
    except Exception as e:
        traceback.print_exc()
        return WEATHER_FAIL_TEXT

def hot_news()->str:
    cache_name = "hot_news"
    content, cache_ts = read_cache(cache_name)
    current_ts = time.time()
    if content and (current_ts - cache_ts) < COOLDOWN:
        return content
    try:
        _wait_http_gap()
        url = "https://api.bilibili.com/x/web-interface/ranking/v2?rid=0"
        resp = SESSION.get(url,timeout=10)

        if resp.text.strip().startswith("<!DOCTYPE"):
            raise ValueError("接口返回HTML页面")
        js = resp.json()
        if js.get("code") != 0:
            raise ValueError(f"B站接口错误码 {js.get('code')}")
        video_list = js["data"]["list"]
        out = []
        for idx,item in enumerate(video_list[:5],1):
            title = item.get("title","").strip()
            play = item.get("play","")
            if title:
                out.append(f"{idx}. {title} 【播放:{play}】")
        if not out:
            raise ValueError("榜单为空")
        res_text = "\n".join(out)
        write_cache(cache_name,res_text)
        return res_text
    except Exception as e:
        traceback.print_exc()
        return "客人，很抱歉，当前连接资讯站点出现故障，暂时无法获取热点。"

def money()->str:
    cache_name = "money"
    content, cache_ts = read_cache(cache_name)
    current_ts = time.time()
    if content and (current_ts - cache_ts) < COOLDOWN:
        return content

    out_lines = []
    try:
        _wait_http_gap()
        df_usd = _ak().fx_quote_baidu(symbol="美元")
        price_usd = df_usd.iloc[0]["现价"]
        out_lines.append(f"美元兑人民币：{price_usd}")
    except Exception as e:
        traceback.print_exc()
        out_lines.append("美元汇率获取失败")

    try:
        df_jpy = _ak().fx_quote_baidu(symbol="日元")
        price_jpy = df_jpy.iloc[0]["现价"]
        out_lines.append(f"日元兑人民币：{price_jpy}")
    except Exception as e:
        traceback.print_exc()
        out_lines.append("日元汇率获取失败")

    try:
        df_gold = _ak().spot_hist_sge(symbol="Au99.99")
        latest = df_gold.iloc[-1]
        gold_price = latest["close"]
        gold_date = str(latest["date"])
        out_lines.append(f"上海Au99.99金价：{gold_price}  日期:{gold_date}")
    except Exception as e:
        traceback.print_exc()
        out_lines.append("上海金价获取失败")

    res_text = "\n".join(out_lines)
    write_cache(cache_name,res_text)
    return res_text

def gold()->str:
    """只查上海金交所 Au99.99 金价（一行文本），给 Agent 的 market_quote 工具用。

    为什么不直接复用 money()：money() 要连调 akshare 三个接口（美元、日元、金价），
    每个间隔 3 秒；Agent 的汇率已经由 Frankfurter 新源拿到，只需要金价这一项。
    money() 本身一行没动，老 UI 的返回值不受影响。
    """
    cache_name = "gold"
    content, cache_ts = read_cache(cache_name)
    current_ts = time.time()
    if content and (current_ts - cache_ts) < COOLDOWN:
        return content

    try:
        _wait_http_gap()
        df_gold = _ak().spot_hist_sge(symbol="Au99.99")
        latest = df_gold.iloc[-1]
        gold_price = latest["close"]
        gold_date = str(latest["date"])
        out = f"上海Au99.99金价：{gold_price}  日期:{gold_date}"
    except Exception:
        traceback.print_exc()
        out = "上海金价获取失败"

    write_cache(cache_name, out)
    return out

def search(user_input:str)->str:
    city_list= [
    "襄阳", "谷城", "宣城", "合肥", "芜湖", "蚌埠", "淮南", "马鞍山", "黄山",
    "北京", "上海", "天津", "重庆",
    "南京", "苏州", "无锡", "常州", "徐州", "扬州", "杭州", "宁波", "温州", "嘉兴",
    "广州", "深圳", "佛山", "东莞", "珠海", "汕头",
    "成都", "绵阳", "西安", "宝鸡", "武汉", "长沙", "郑州", "洛阳","大连","沈阳",
    "济南", "青岛", "烟台", "石家庄", "保定", "唐山",
    "福州", "厦门", "泉州", "南宁", "桂林", "昆明",
    "贵阳", "兰州", "西宁", "银川", "乌鲁木齐", "呼和浩特", "长春", "哈尔滨"
    ]
    target_cities = [city for city in city_list if city in user_input]
    if len(target_cities)>5:
        return "单次查询不要多于5个城市"
    weather_words = ["天气", "下雨", "气温", "热不热", "冷不冷", "带伞", "刮风"]
    news_words = ["热点", "热搜", "新闻", "最近大事", "知乎热榜"]
    money_words = ["汇率", "美元", "金价", "油价", "人民币"]
    if any(word in user_input for word in weather_words):
        out = ""
        for city in target_cities:
            out += weather(city) + "\n" + "-"*30 + "\n"
        if out.strip():
            return out.strip()
        return "请明确城市名称"
    elif any(word in user_input for word in news_words):
        return hot_news()+"\n\n"
    elif any(word in user_input for word in money_words):
        return money()+"\n\n"
    else:
        return "无时效性实时资讯，仅使用本地知识库与模型原生知识作答"