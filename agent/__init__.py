"""Agent 运行时。

已实现：
    trace.py   Step / AgentResult / JsonlTrace（JSONL 归档，字段满足评测可复现要求）
    guard.py   三层防护之二：步数熔断 + 重复调用检测（纯判断，无状态，离线可测）
    context.py trim_by_budget：按粗估 token 成组裁剪上下文（system / 当前任务固定保留）
    loop.py    ReAct 主循环：思考 → 选工具 → 执行 → 观察 → 再思考，直到给出答复。
               三个出口：1) 模型给出最终答复；2) 步数熔断；3) 模型调用失败/空回复。
               _handle 五步：Guard 防护 → 解析参数 → 查工具 → L3 二次确认（fail-safe 默认拒绝）
               → safe_run 执行。任何分支都产出一个 Step 并按同一 tool_call_id 回填给模型。

计划中：
    （长期记忆放在 memory/ 包：SQLite FTS5 经验库 + 用户画像）
    state.py    单次任务的状态对象——loop.py 已用局部变量承载，是否抽取看后续需要
"""