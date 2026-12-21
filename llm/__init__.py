"""模型调用层（第 2 周开始写，当前是空壳）。

计划中的文件（对应指导书 3.5 与 10.2）：
    client.py   封装 Chat Completions：tools 透传、tool_calls 回填、usage 统计、
                超时重试、on_event 回调
    prompts.py  系统提示词模板（人设 / 工具说明 / 输出格式约束）

现在这个包里没有任何实现。第 0 周的模型调用仍在 core/llm_api.py，
它只支持"传一句话、拿一句话"，不支持工具调用——这正是第 2 周要替换的原因。
"""