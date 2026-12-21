TOOLS = {}                      # 全局注册表

def tool(fn):                   # ← 这就是"注册"
    TOOLS[fn.__name__] = fn
    return fn                   # ← 必须原样返回，否则函数在外面就变成 None 了

@tool
def get_weather(city: str) -> str:
    """查询某城市今天的天气。"""
    return f"{city} 晴 12℃"

@tool
def get_time() -> str:
    """返回当前时间。"""
    return "19:30"

print(TOOLS)                    # {'get_weather': <function ...>, 'get_time': <function ...>}
print(TOOLS["get_time"]())      # 19:30   ← 模型将来要的就是"按名字取到函数再调用"