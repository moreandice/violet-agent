"""Agent 运行时。

已实现：
    trace.py   Step / AgentResult / JsonlTrace（JSONL 归档，字段满足评测可复现要求）
    guard.py   三层防护之二：步数熔断 + 重复调用检测（纯判断，无状态，离线可测）

计划中（对应指导书 3.4）：
    loop.py    ReAct 主循环：思考 → 选工具 → 执行 → 观察 → 再思考，直到给出答复
               （第三层防护「L3 二次确认」也在 loop._handle 里：它要弹窗、要等主线程）
    state.py   单次任务的状态对象（目标、步骤记录、中间结果）——等 loop.py 写出来再决定要不要抽
"""