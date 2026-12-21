"""Agent 运行时。

已实现：
    trace.py   Step / AgentResult / JsonlTrace（JSONL 归档，字段满足评测可复现要求）

计划中（对应指导书 3.4）：
    loop.py    ReAct 主循环：思考 → 选工具 → 执行 → 观察 → 再思考，直到给出答复
    guard.py   三层防护：步数熔断、重复调用检测、不可逆操作二次确认
    state.py   单次任务的状态对象（目标、步骤记录、中间结果）
"""