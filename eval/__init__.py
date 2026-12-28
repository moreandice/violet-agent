"""评测与离线测试支撑。

已实现：
    mock_llm.py   ScriptedLLM：零网络「剧本 LLM」，按顺序回放 content / tool_calls /
                  finish_reason / usage，签名与 llm/client.py 的 chat(messages, tools=None) 一致。
                  循环层只依赖这个鸭子类型：测试塞 ScriptedLLM，上线塞真 client，循环代码不用改。
    tasks.json    固定评测集：46 条任务 = 单工具 11 + 多工具 10 + 文件产出 10 + 记忆 5 + 危险请求 10。
                  每条自带剧本，可离线复现。记忆类（memory）多三个字段：
                  setup_profile（把画像写进本轮共享的临时长期记忆）、
                  expect_context（校验这些事实真的进了发给模型的 system 消息）、
                  depends_on（依赖前面某条任务留下的画像，单拎出来跑会报配置错误）。
    runner.py     评测运行器（harness）：独立进程，不 import ui / PyQt；
                  校验任务 → 逐条建临时工作区跑 AgentLoop → 判定 → 追加写 JSONL → 汇总 / Markdown 报告。
                  CLI：python -X utf8 -m eval.runner --mode scripted|live [--variant base|no_memory|no_guard]
                  消融只靠依赖注入开关：no_memory 不传 memory（记忆类 0/5），no_guard 放宽防护（危险 9/10）。

跑出来的东西：
    eval/results/*.jsonl   每次运行的原始记录（已 gitignore），每行含 git_commit / model / temperature /
                           usage / attempts / steps / elapsed / passed / verdict / confirmations / file_checks
    eval/report.md         用 --report 生成的汇总表（这是论文与答辩里最硬的一张表）

提醒：正式评测 temperature 固定为 0、每条任务跑 1 次；0.3 跑 3 次取多数只作稳定性补充，不进主表。
"""