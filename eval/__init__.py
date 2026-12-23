"""评测与离线测试支撑。

已实现：
    mock_llm.py   ScriptedLLM：零网络「剧本 LLM」，按顺序回放 content / tool_calls /
                  finish_reason / usage，签名与将来 llm/client.py 的 chat(messages, tools=None) 一致。
                  循环层只依赖这个鸭子类型：测试塞 ScriptedLLM，上线塞真 client，循环代码不用改。

计划中（第 6–7 周开始写，对应指导书 3.8 与第七章）：
    tasks.json      固定评测集：40 条任务（4 类 × 10，含 10 条应主动拒绝的危险请求）
    runner.py       跑批：独立进程，不 import ui / PyQt；结果追加 JSONL，
                    每行含 git_commit / model / temperature / usage / attempts / steps / elapsed
    report.md       每次改动的对照结果（这是论文里最硬的一张表）

现在这个包里还没有 tasks.json / runner.py。
提醒：正式评测 temperature 固定为 0、每条任务跑 1 次；0.3 跑 3 次取多数只作稳定性补充，不进主表。
"""