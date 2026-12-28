# 面试精讲：把 Violet-RAG 的每个字讲明白（零基础版）

> 配套项目：**Agentic RAG 文档问答 Agent 全栈项目（Violet-RAG）**
> 适用场景：AI 应用开发工程师（LLM Agent / Agent 全栈方向）实习面试 / 课程答辩
> 用法：简历里每一句“技术栈 / 技术亮点 / 专业技能”都能在第 1～8 章找到对应的白话解释、代码位置和面试回答。
> 口径提醒：这个项目**已完成本地可验证实现，但真实 LLM 端到端评测、真实 PostgreSQL 联调和 Docker 启动尚未在本机实跑**。简历只写可复现的 27 项 pytest、前端构建和 60 题数据校验，不写任何未经实跑的准确率或延迟数字。

---

## 目录

| 章 | 内容 | 对应简历的哪一块 |
|---|---|---|
| 0 | 一分钟看懂项目 + 6 个基础名词 | 开胃菜，全部 |
| 1 | 技术栈那一行：13 个词逐个翻译 | 技术栈 |
| 2 | 亮点一：LangChain + LangGraph Agent 主循环 | 技术亮点 ① |
| 3 | 亮点二：可信引用与拒答 | 技术亮点 ② |
| 4 | 亮点三：RAG 与后端链路 | 技术亮点 ③ |
| 5 | 亮点四：SSE 与 Vue 3 全栈 | 技术亮点 ④ |
| 6 | 亮点五：评测工程 | 技术亮点 ⑤ |
| 7 | 亮点六：工程质量与部署文件 | 技术亮点 ⑥ |
| 8 | 专业技能 7 条：每条要会什么 | 专业技能 |
| 9 | 面试高频 18 问（带答题骨架） | 全部 |
| 10 | 三分钟项目自述稿（+ 1 分钟版） | 开口第一题 |
| 11 | 术语小词典 | 速查 |
| 12 | 答辩前自检清单 | 临上场用 |

> 阅读约定：**大白话** = 先建立直觉；**展开** = 真正的知识点；**代码在哪** = 被追问时能翻到的文件；**面试怎么说** = 可以直接背的句子。
> 文中的数字全部来自仓库；上场前请用第 12 章的命令复核一遍。

---

## 0. 先建立一张地图

### 0.1 这个项目到底是什么（大白话）

把它想成一个**只读你公司文档的 AI 资料员**：

- 你把 PDF / Markdown / TXT 上传到自己的文档库，后台会自动解析、切块、算向量、存进 pgvector；
- 你提问后，Agent 不是每次都把整篇文档塞给模型，而是**自己判断**要不要查资料、查什么关键词、结果够不够、要不要换个词再查或读取某个片段全文；
- 它拿到的每条证据都有一个 `chunk_id`；回答里的事实要标 `[chunk:ID]`；
- 后端会**二次校验**：模型写出来的引用，必须真的出现在本轮工具返回的证据里，否则不承认它是可信引用；
- 答案通过 SSE 一点点流到 Vue 前端，同时把“调了哪个工具、参数是什么、耗时多久”的 Agent 轨迹也实时显示出来；
- 如果文档里找不到依据，它应该明确拒答，而不是编一个看起来很合理的答案；
- 项目还配了一套 60 题评测集（40 道可答 / 20 道不可答），能校验数据、能跑端到端 harness，也能接 LLM Judge 出报告。

一句话：**普通 RAG 是“检索一次 → 拼上下文 → 回答”；这个项目把“要不要查、查几次、查什么、证据够不够”交给 Agent 循环，并且全链路都留了证据和轨迹。**

### 0.2 一句话架构图

```text
Vue 3（登录 / 文档库 / 上传 / 聊天）
      │  REST + POST /api/chat/stream（Bearer Token）
      ▼
Nginx（静态资源 + 反代，SSE 关闭 proxy_buffering）
      ▼
FastAPI
  ├─ 鉴权：Argon2 密码哈希 + JWT HS256
  ├─ 文档：校验 → 落盘 → SHA-256 幂等 → 后台解析切块 → Embedding
  ├─ 检索：PgVectorRetriever（强制 user_id 隔离，余弦距离 top-k）
  ├─ Redis：会话最近上下文缓存 + 上传幂等锁（故障自动降级）
  └─ LangGraph StateGraph
         agent ⇄ tools
         工具：search_kb / read_chunk
         状态：messages / steps / evidence / tool_traces
      │
      ├─ PostgreSQL 17 + pgvector（users / documents / chunks / conversations / messages / agent_steps）
      └─ SSE：meta → token → trace → citations → done / error
```

### 0.3 零基础先懂 6 个词

| 词 | 大白话 | 一句话展开 |
|---|---|---|
| **RAG（检索增强生成）** | 先翻资料，再回答 | 先从知识库找出相关片段，再把这些片段连同问题一起给 LLM，减少“凭空编”。 |
| **Embedding（向量）** | 把一段文字变成一串数字坐标 | 语义相近的文本，向量距离更近；检索时把问题也变成向量，找最近的片段。 |
| **Chunk（文档片段）** | 把长文档剪成小块 | 模型上下文有限，整篇塞不进去，所以按 500 字左右切块，块之间保留 80 字重叠。 |
| **pgvector** | PostgreSQL 的“向量检索插件” | 让数据库能存 `vector`、算余弦距离、建 HNSW 索引，不用再单独部署一个向量数据库。 |
| **Function Calling / Agent** | 模型先写“我要调哪个工具”，代码去执行 | 模型输出结构化的工具名和参数；真正执行的是后端；结果回填后模型再决定下一步。 |
| **SSE（Server-Sent Events）** | 服务器单向、持续往浏览器推消息 | 本项目用它把 token、工具轨迹、引用和结束事件逐条推给前端；比 WebSocket 更轻。 |

> **面试怎么说**：模型只负责“决策和生成”，检索、权限、引用校验、落库都在我自己的后端代码里，所以这条链路可控、可审计，也能测。

---

## 1. 技术栈那一行：13 个词逐个翻译

简历原文：**Python、FastAPI、LangChain、LangGraph、PostgreSQL/pgvector、Redis、SSE、Vue 3、TypeScript、Pinia、Element Plus、Docker Compose、Nginx**

| 词 | 大白话：是什么 | 在本项目里干什么 | 在哪看 |
|---|---|---|---|
| **Python** | 后端主力语言 | 3.11+ 类型注解、async/await、pytest；业务在 `backend/app`，评测在 `eval` | `backend/app/`、`eval/` |
| **FastAPI** | 用 Python 写 HTTP API 的框架 | 注册/登录、文档上传与删除、会话、SSE 聊天、健康检查；依赖注入拿当前用户和数据库会话 | `backend/app/main.py`、`backend/app/api/` |
| **LangChain** | LLM 应用组件库 | 用 `ChatOpenAI`、`OpenAIEmbeddings`、`bind_tools`、`@tool`、`ToolMessage`，把模型和工具接进统一消息协议 | `backend/app/agents/llm.py`、`agents/tools.py` |
| **LangGraph** | 用“状态机图”编排 Agent 的库 | `StateGraph` 两个节点：`agent` 与 `tools`；条件边决定继续查还是结束；支持 `astream` 流式拿 token 和状态 | `backend/app/agents/graph.py`、`state.py`、`runtime.py` |
| **PostgreSQL / pgvector** | 关系数据库 + 向量扩展 | 存用户、文档、chunks、会话、消息、工具步骤；`chunks.embedding` 是 `Vector(1536)`，用 HNSW 余弦索引 | `backend/app/models/`、`services/retrieval.py`、`db/session.py` |
| **Redis** | 内存键值数据库 | 存会话最近上下文（List，24h TTL）；上传时用 `SET NX EX` 拿 90s 锁；Redis 故障时降级，不阻断主链路 | `backend/app/services/cache.py`、`services/chat.py` |
| **SSE** | 服务端单向流式协议 | 后端发 `meta / token / trace / citations / done / error`；前端用 Fetch + `ReadableStream` 手解 | `backend/app/services/sse.py`、`api/chat.py`、`frontend/src/api/chat.ts` |
| **Vue 3** | 前端框架 | 四个页面：登录、文档库、上传、聊天；组件化显示消息、引用、轨迹和上传队列 | `frontend/src/views/`、`frontend/src/components/` |
| **TypeScript** | 给 JavaScript 加类型 | 定义 API 请求/响应、Citation、AgentStep、UiMessage 等类型，`vue-tsc --noEmit` 做类型检查 | `frontend/src/api/types.ts`、`tsconfig.json` |
| **Pinia** | Vue 的状态管理库 | 管理登录 token 和当前用户；路由守卫进入私有页面前拉 `/api/auth/me` | `frontend/src/stores/auth.ts` |
| **Element Plus** | Vue 3 的 UI 组件库 | 按钮、表单、弹层、消息提示、图标等；引用原文弹层用它的 `el-popover` | `frontend/src/main.ts`、`components/CitationBadge.vue` |
| **Docker Compose** | 一条命令编排多个容器 | 定义 `db / redis / app / web` 四个服务、健康检查、卷和依赖顺序 | `docker-compose.yml`、`docker/` |
| **Nginx** | 反向代理 + 静态资源服务器 | 托管 Vue 构建产物；反代 `/api` 与 `/health`；对 `/api/chat/stream` 关闭缓冲、延长超时；history 路由回退 `index.html` | `docker/nginx/default.conf` |

**简历和精讲里还会出现的词**：

| 词 | 一句话 | 项目里怎么用 |
|---|---|---|
| SQLAlchemy 2 async / asyncpg | Python 的异步 ORM / PostgreSQL 异步驱动 | 所有数据库查询都是 `await session.execute(...)`；连接时用 `register_vector` 注册 pgvector 编解码器 |
| JWT + Argon2 | 登录令牌 / 密码哈希 | Argon2 存密码哈希，JWT 的 `sub` 放 user_id，过期时间由配置控制 |
| Vite / Vue Router | 前端构建工具 / 路由 | `createWebHistory` 路由 + 登录守卫；Nginx 对未知路径回退 `index.html` |
| pytest / pnpm | Python 测试 / 前端包管理与脚本 | 27 项后端离线测试；`pnpm typecheck`、`pnpm build` |
| LLM Judge | 用另一个裁判提示词给回答打分 | 只在有模型配置时运行；没配置就抛 `JudgeUnavailable`，不伪造指标 |

---

## 2. 亮点一：LangChain + LangGraph Agent 主循环

简历原文：

> **LangChain + LangGraph Agent 主循环**：使用 ChatOpenAI + bind_tools 与 @tool 注册 search_kb / read_chunk，StateGraph 显式编排 agent ↔ tools 循环；维护 messages / steps / evidence / tool_traces，设置最大步数与强制无工具收口，避免无限循环。

这一句是项目的核心，拆成 8 个小节。

### 2.1 普通 RAG 与 Agentic RAG 的区别

**普通 RAG** 的流程基本固定：

```text
用户问题 → 必定检索一次 top-k → 把片段和问题拼进 prompt → 调一次 LLM → 回答
```

**Agentic RAG** 把“检索”变成模型可调用的工具：

```text
用户问题 → LLM 判断是否要查
          ├─ 不需要：直接回答（例如“你好”）
          └─ 需要：调用 search_kb
                    → 看片段够不够
                    → 不够就改写 query 再查，或 read_chunk 看全文
                    → 够了就带引用回答
                    → 到步数上限则禁止再调工具，强制基于已有证据收口
```

这样做的价值：**不是“每次盲目检索”，而是把检索策略交给模型，同时由代码控制最大步数、证据集合和终止条件。**

### 2.2 LangChain 在这项目里到底做了什么

LangChain 在这里不是“帮你自动写完 Agent”，而是提供标准零件：

| 零件 | 作用 | 本项目的用法 |
|---|---|---|
| `ChatOpenAI` | 统一 chat 模型客户端 | 从 `.env` 的 `CHAT_BASE_URL / CHAT_API_KEY / CHAT_MODEL` 创建，`temperature=0.0` |
| `OpenAIEmbeddings` | 统一 embedding 客户端 | `check_embedding_ctx_length=False`，兼容要求字符串 `input` 的 OpenAI 兼容端点；每批 64 条 |
| `@tool` | 把普通 async 函数变成 LangChain Tool | 自动生成参数 schema，注册 `search_kb(query, top_k)` 和 `read_chunk(chunk_id)` |
| `bind_tools` | 把工具 schema 绑定给模型 | `llm.bind_tools(tools)` 后，模型返回的 `AIMessage` 里会出现 `tool_calls` |
| `ToolMessage` | 工具回执消息 | 必须带同一个 `tool_call_id`，告诉模型“你刚才那次调用结果是什么” |

代码位置：`backend/app/agents/llm.py`、`agents/tools.py`、`agents/graph.py`。

### 2.3 LangGraph 的 State：一条问题在循环里要带什么

`AgentState` 定义在 `backend/app/agents/state.py`，有 5 个字段：

| 字段 | 内容 | 合并方式 |
|---|---|---|
| `messages` | system、历史 user/assistant、当前问题、AI 消息、ToolMessage | LangGraph 的 `add_messages` reducer，按消息追加/更新 |
| `steps` | 已执行的工具轮数 | 每执行一轮 tools 设为 `step_no` |
| `max_steps` | 本轮最多允许几轮工具调用（默认 3） | 从配置 `AGENT_MAX_STEPS` 传入 |
| `evidence` | 本轮工具真正返回过的 chunk，按 `chunk_id` 合并 | 自定义 `merge_evidence`：同一 chunk 后到的信息覆盖/补全旧信息 |
| `tool_traces` | 每次工具调用的可观察轨迹 | `operator.add` 列表拼接 |

`ToolTrace` 里有：`step_no`、`tool`、`args`、`elapsed_ms`、`result_chars`、`result_digest`（结果内容 SHA-1 前 12 位）、`error`。

> 为什么要有 `evidence`，不直接从回答里抓引用？  
> 因为回答是模型生成的，可能编造 `[chunk:999]`；`evidence` 是**工具实际返回的事实集合**，它才是引用校验的“账本”。

### 2.4 图怎么跑：两个节点 + 一条条件边

`build_agent_graph()` 的结构可以简化成：

```text
START → agent
          │
          ├─ AIMessage 有 tool_calls 且 steps < max_steps → tools → agent
          └─ 没有 tool_calls 或 steps >= max_steps → END
```

关键代码行为（`backend/app/agents/graph.py`）：

- `call_model`：如果 `steps < max_steps`，用 `llm_with_tools`（绑定了工具的模型）；否则改用**不带工具**的普通 `llm`；
- 到上限时，把 `FINAL_ROUND_INSTRUCTION` 拼进首条 system message，明确写“禁止再调用任何工具，只能基于已有工具结果回答；证据不足就拒答”；
- `route_after_agent`：只认最后一条 `AIMessage`，有 `tool_calls` 且还没到上限才去 `tools`，否则结束；
- `run_tools`：遍历这一轮所有 `tool_calls`，依次 `ainvoke`，把每个结果包成 `ToolMessage`，并把参数、耗时、摘要、错误写进 `ToolTrace`。

**为什么“到上限后换普通 llm”而不是继续绑工具？**  
因为仅靠提示词说“别再调工具”不保险；把工具从模型能力里拿掉，才是代码层保证。测试 `test_max_steps_forces_final_answer` 就验证了第 3 次调用时 system 里有“禁止再调用任何工具”，并且最终能给出答案。

### 2.5 两个工具：search_kb 和 read_chunk

`backend/app/agents/tools.py` 只有两个工具，刻意保持最小：

| 工具 | 输入 | 返回 | 什么时候用 |
|---|---|---|---|
| `search_kb` | `query: str`、`top_k: int = 5` | `query` + `results[]`（chunk_id、文件名、页码、seq、score、前 600 字 snippet） | 先按问题或改写后的关键词检索候选片段 |
| `read_chunk` | `chunk_id: int` | 某个 chunk 的完整原文和元数据 | 搜索结果的 snippet 不够判断时，读全文核对 |

两个细节：

1. `top_k` 在工具里会夹到 `1..10`，检索层再夹到 `1..20`，避免模型传一个夸张的数字把上下文撑爆；
2. `read_chunk` 不是“想读哪条就读哪条”：`PgVectorRetriever.get_chunk()` 会强制校验 `Document.user_id == 当前用户` 且 `status == ready`，还受本轮 `document_ids` 过滤限制。

### 2.6 流式 Agent：token 和 trace 怎么同时出来

`backend/app/agents/runtime.py` 的 `stream_agent()` 用：

```python
graph.astream(state, stream_mode=["messages", "values"])
```

同时监听两种流：

- `messages`：模型输出的小块。只保留 `langgraph_node == "agent"` 的块，并过滤 `tool_call_chunks`，把纯文本作为 `{"type": "token", "text": ...}` 产出；
- `values`：图的完整状态快照。每次发现 `tool_traces` 数量变多，就把新增的 trace 逐个产出；并在最后产出 `{"type": "result", "result": AgentRunResult}`。

`emitted_traces` 计数器保证同一个 trace 不会重复发给前端；`AgentRunResult` 再统一带出最终 `answer / steps / evidence / traces`。

### 2.7 工具失败、模型传错参数怎么办

`run_tools()` 对每次工具调用都有异常保护：

```python
try:
    payload = await tool_obj.ainvoke(args)
except Exception as exc:
    error = f"{type(exc).__name__}: {exc}"
    payload = {"error": error}
```

然后无论成功还是失败，都会生成一条 `ToolMessage` 回填给模型，并把 `error` 写进 `ToolTrace`。模型下一轮能看到“这次工具失败了”，可以改 query、换工具或直接拒答；**工具报错不会让整个 HTTP 流崩掉**。

如果模型幻觉出一个不存在的工具名，`tool_map.get(name)` 得到空，会走 `unknown tool: ...` 错误分支，同样回填。

### 2.8 为什么不用现成的黑盒 Agent

现成 Agent 当然更快，但这里想要 4 个确定性：

1. **步数上限自己控制**：`max_steps=3`，到点强制无工具收口；
2. **证据集合自己维护**：`evidence` 只收集工具真实返回的 chunk，为引用校验提供账本；
3. **trace 自己落库**：每次工具调用的参数、耗时、错误、结果摘要都进 `agent_steps`；
4. **流式协议自己掌控**：`astream` 同时拿 token 和 state，前端才能把“回答 + 工具轨迹 + 引用”拼成完整体验。

> **面试怎么说**：LangChain/LangGraph 给我标准消息协议、工具绑定和状态机能力，但循环的节点、路由、步数上限、证据聚合、错误回填和流式事件都是我在 `graph.py / state.py / runtime.py` 里显式定义的，所以行为可测、可追踪。

---

## 3. 亮点二：可信引用与拒答

简历原文：

> **可信引用与拒答**：要求模型以 [chunk:ID] 标注事实，后端只保留本轮 evidence 中真实存在的 chunk，前端将有效引用渲染为可点击原文弹层；无足够证据时拒答，避免“看似有引用”的伪引用。

### 3.1 为什么“有引用”不等于“引用可信”

大模型很会模仿格式。你让它写 `[chunk:12]`，它可能：

- 引用一个不存在的编号；
- 引用上一轮聊天里出现过的编号，但本轮根本没检索到；
- 检索到了 3 条，却给其中一条编造没出现过的数字；
- 根本没查文档，却仍然写一个看起来很像真的来源。

所以引用要分两层：

1. **模型愿意标**：靠 system prompt 约束格式和“不得编造”；
2. **系统允许它标**：靠后端用本轮 `evidence` 做白名单校验。第二层才是代码保证。

### 3.2 Prompt 里的三条硬规则

`backend/app/agents/prompts.py` 的 `AGENT_SYSTEM_PROMPT` 明确要求：

- 涉及文档内容必须先调用 `search_kb`；
- 每个事实性句子后标 `[chunk:ID]`；
- 只能使用工具返回过的证据，不得编造数字、条款、日期或结论；
- 证据不足时回答“根据当前文档无法确认”，并说明还缺什么，不要猜。

到 `max_steps` 时，`FINAL_ROUND_INSTRUCTION` 再强调一遍：只能用已有工具结果，证据不足就拒答，保留引用格式。

### 3.3 后端的引用白名单：`build_citations()`

代码在 `backend/app/services/sse.py`：

```python
CITATION_RE = re.compile(r"\[chunk:(\d+)\]")
```

1. `extract_citation_ids(answer)`：从回答里找出所有 `[chunk:ID]`，**去重且保留出现顺序**；
2. 把本轮 `evidence` 按整数 `chunk_id` 建索引；
3. 对回答里的每个 ID，只有 `evidence_map` 里存在才放进最终 `citations`；
4. 每个 citation 带 `chunk_id / document_id / filename / page_no / seq / score / snippet / text`。

也就是说：**模型写了 10 个引用，但本轮只查到 3 个 chunk，其他引用不会被后端承认。**

### 3.4 前端怎么展示“有效引用”和“无效标记”

- `ChatMessage.vue` 用正则 `\[chunk:(\d+)\]/g` 把回答切成“普通文本”和“引用段”；
- 每个引用段渲染成 `CitationBadge.vue`；
- 有效引用：点击弹层显示文件名、`chunk #ID`、第几页 / 片段 seq / 相似度，以及原文摘要；底部写“来源已通过本轮工具证据校验”；
- 如果回答里出现了不在 `citations` 数组里的编号：Badge 变红、加删除线，弹层显示“未找到对应证据——该引用标记没有出现在本轮 Agent 检索到的 chunk 中，系统不会把它列为可信引用”。

> 注意：前端只是**显示层**；真正的可信名单是后端 `build_citations()` 生成的 `citations`，并且这组 citations 会随 assistant message 写进数据库的 JSONB 字段，刷新会话也能还原。

### 3.5 “拒答”怎么保证

拒答有两层：

- **Prompt 层**：证据不足时明确说“根据当前文档无法确认”；
- **流程层**：到 `max_steps` 后移除工具并追加强制收口指令，让模型没有继续无限检索的出口，只能基于已有证据回答或拒答。

评测里把 20 道不可答题单独统计“是否拒答”，就是为了验证它会不会在没依据时硬编。

### 3.6 简历里为什么只写“评测口径”，不写“引用准确率 98%”

因为当前环境没有真实模型 Key、没有 Docker/PostgreSQL 实例，**端到端评测没有跑过**。仓库里的 `eval/reports/latest.md` 现在是 dry-run 报告，只证明：

- 数据集 60 行（40 可答 / 20 不可答）；
- 字段、唯一性校验通过；
- 可答题证据词在语料中可溯源 40/40；
- 真实 LLM + 检索端到端评测：**未运行**。

所以面试时正确说法是：“我把评测体系和数据校验做完了；真实指标要等环境起来后用一条命令生成，我不会先编数字。”

> **面试怎么说**：引用不是模型说可信就可信。我让模型输出 `[chunk:ID]`，后端用本轮工具 evidence 做白名单过滤，前端把没有证据的编号标红；这样即使模型编了编号，也不会被当成可信来源。

---


---

## 4. 亮点三：RAG 与后端链路

简历原文：

> **RAG 与后端链路**：FastAPI + async SQLAlchemy + PostgreSQL/pgvector 余弦 top-k 检索（按 user_id 隔离，HNSW 索引）；支持 PDF/MD/TXT 解析切块、Embedding、SHA-256 上传幂等；实现 JWT + Argon2、Redis 会话缓存与上传锁（故障降级）、request_id JSON 日志与 X-Request-ID。

这一句信息密度很高，面试官通常会从里面挑一个词往下钻。下面按“一次文档上传 + 一次问答检索”的顺序拆开。

### 4.1 后端分层：路由、服务、模型、数据层各干什么

项目没有把所有逻辑塞进 `api/*.py`，而是按职责拆开：

```text
backend/app/
  api/          接 HTTP：参数校验、取当前用户、返回响应 / StreamingResponse
  services/     业务：解析切块、embedding、检索、Redis、SSE、文档入库
  agents/       Agent：LLM 工厂、工具、状态、LangGraph 图、流式运行
  models/       SQLAlchemy ORM：users / documents / chunks / conversations / messages / agent_steps
  schemas/      Pydantic 请求与响应模型
  core/         配置、JWT/Argon2、日志、请求中间件
  db/           async engine、session factory、建表与 pgvector 注册
```

这样分的好处是每个文件都能单独读、单独测：

- API 层不关心 SQL 和切块细节；
- 服务层不依赖 FastAPI 的 `Request`；
- Agent 层只依赖 `Retriever` 协议，不关心底层是 pgvector 还是测试里的 `FakeRetriever`；
- 测试可以不启动 PostgreSQL、Redis、真实 LLM。

**代码在哪**：`backend/app/main.py` 注册路由与中间件；`api/` 是入口；`services/` 是业务；`models/` 是表；`schemas/__init__.py` 是 Pydantic 模型。

> **面试怎么说**：我把 API、业务服务、Agent 和数据访问分开，测试时能直接替换 retriever 和模型，不需要真库也能验证主循环与引用校验。

### 4.2 鉴权：Argon2 存密码，JWT 带身份

1. **注册**：邮箱先 `strip().lower()`，查重；密码用 Argon2 哈希后入库，数据库里不存明文；
2. **登录**：用 Argon2 校验密码；成功返回 JWT；
3. **JWT**：HS256 签名，`sub` 存用户 ID，带签发时间 `iat` 与过期时间 `exp`，默认 1440 分钟；
4. **每个受保护接口**：`get_current_user()` 从 `Authorization: Bearer ...` 解 token、查用户；无效或过期统一 401；
5. 文档、会话、聊天接口都用 `current_user.id` 做查询条件，不信任前端传来的 user_id。

**为什么密码用 Argon2 而不是 SHA-256**：SHA-256 是为“快”设计的，泄露后容易被爆破；Argon2 是专门给密码设计的慢哈希，带盐、内存成本高。JWT 则是“服务器签发、服务器验签”的登录凭证，不是用来存密码的。

**代码在哪**：`backend/app/core/security.py`、`api/auth.py`、`api/deps.py`；离线测试在 `tests/test_security.py`。

> **面试怎么说**：认证做两层：密码只存 Argon2 哈希；接口身份由 JWT 解出来，再用当前用户 ID 去查数据。所有资源查询都带 `user_id`，不是只在前端隐藏按钮。

### 4.3 上传第一步：校验、清洗文件名、安全落盘

上传接口是 `POST /api/documents`，流程：

1. `safe_filename()`：去掉路径、控制字符和非法符号，限制长度；例如 `../../a.pdf` 只会留下文件名；
2. 只读 `upload_max_mb + 1` 个字节，避免把超大文件整个读进内存；
3. `validate_upload()` 检查扩展名（`.pdf / .md / .markdown / .txt`）、空文件、最大 20 MB；
4. 用 `uuid4().hex + 安全文件名` 落到 `upload_dir/{user_id}/`，避免同名覆盖；
5. 删除文件时先 `resolve()` 再检查目标必须在 `upload_dir` 内，防路径穿越。

**代码在哪**：`backend/app/services/documents.py` 的 `safe_filename / validate_upload / build_storage_path / remove_stored_file`，接口在 `api/documents.py`。

> **面试怎么说**：文件名不能直接当磁盘路径用。我做了角色分离、随机文件名、大小上限和删除前的根目录校验，核心是不让用户输入决定真实路径。

### 4.4 SHA-256 幂等与 Redis 上传锁：同一文件不重复解析

同一用户上传相同内容，应该返回原来的文档，而不是重复切块、重复花 Embedding 费用。

- `content_hash = sha256(file_bytes)`；
- 数据库唯一约束：`UniqueConstraint("user_id", "content_hash")`；
- 请求先查 `(user_id, content_hash)`，命中就 200 返回原文档；
- 并发时两个请求可能同时查不到，因此再用 Redis `SET key token NX EX 90` 抢锁，key 是 `violet:upload:lock:{user_id}:{hash}`；
- 抢不到锁且数据库仍没记录，返回 409“正在上传处理中”；
- 万一 Redis 不可用，`acquire_upload_lock()` 返回 `None`，不阻断上传，靠数据库唯一约束兜底；冲突时 `IntegrityError` 回滚再查一次；
- 释放锁用 Lua 脚本“只有 value 等于自己的 token 才删”，防误删其他请求的锁。

这里有两层幂等：**已存在的结果**用数据库唯一键保证；**正在进行的并发**用 Redis 锁减少重复工作。不是只写一句“用了 Redis 锁”。

**代码在哪**：`api/documents.py` 的 `upload_document()`；`services/cache.py` 的 `acquire_upload_lock()` / `release_upload_lock()`；`models/document.py` 的唯一约束。

> **面试怎么说**：相同内容用 SHA-256 去重，数据库唯一约束是最终兜底，Redis 锁只是提前挡住并发重复解析；Redis 挂了会降级，不会让上传不可用。

### 4.5 持久化一个文档，再在后台处理：pending → processing → ready / failed

上传请求不应该等 PDF 解析和几十次 Embedding 全跑完才返回，所以接口只做三件事：

1. 写原文件；
2. 写一条 `documents` 记录，初始 `status = pending`；
3. 用 FastAPI `BackgroundTasks` 调用 `process_document_background(document_id)`，立刻返回。

后台任务用**独立数据库 session**，因为请求级 session 在响应结束后会关闭。状态机是：

```text
pending → processing → ready
                    └→ failed（error 记录原因，chunk_count = 0）
```

`ingest_document()` 失败时会 rollback，并把文档标为 `failed`；前端文档库能显示状态、错误信息和 chunk 数。检索只查 `status = ready` 的文档。

**边界要说清楚**：`BackgroundTasks` 适合这个规模的作品集，但它是进程内任务，没有持久化重试队列；进程重启时正在处理的任务可能丢失。生产化可换 Celery / ARQ / RQ。

**代码在哪**：`api/documents.py` 的后台上传；`services/documents.py` 的 `ingest_document()` 与 `process_document_background()`；表字段在 `models/document.py`。

> **面试怎么说**：我把它做成异步状态机，而不是长请求阻塞。当前用 FastAPI BackgroundTasks 是轻量取舍，下一步会换成持久化任务队列并加失败重试。

### 4.6 中文友好切块：PDF 保留页码，TXT / MD 兼容 GB18030

`services/chunking.py` 的要点：

- 支持 `.pdf / .md / .markdown / .txt`；
- 文本解码依次尝试 `utf-8-sig`、`gb18030`、最后 `latin-1`，避免 Windows 常见 GBK 文件乱码；
- PDF 用 `pypdf.PdfReader`，每页单独抽取文本，`page_no` 从 1 开始；加密 PDF 直接报错；扫不出文字时提示“扫描版 PDF 需先做 OCR”；
- 用 LangChain `RecursiveCharacterTextSplitter`，分隔符按中文优先：
  `["\n\n", "\n", "。", "！", "？", "；", "，", " ", ""]`；
- 默认 `chunk_size=500`、`chunk_overlap=80`，并校验 `chunk_size >= 100`、`0 <= overlap < chunk_size`；
- `chunk_overlap` 让相邻块保留上下文，避免一句话被切断后两边都不完整；
- `seq` 是文档内块序号；`token_count` 用 `max(1, len(text) // 2)` 粗估，不引入额外 tokenizer。

**代码在哪**：`services/chunking.py`；对应测试 `tests/test_chunking.py`（Markdown 多块、GB18030 回退、非法类型、空文本、非法切块参数）。

> **面试怎么说**：切块按中文标点和段落递归切，保留 80 字重叠；PDF 保留页码；文本文件兼容 GB18030。扫描版 PDF 我没有假装能读，会明确提示需要 OCR。

### 4.7 Embedding：批量调用 + 维度校验

- `LangChainEmbedder` 实现 `Embedder` 协议，业务层只依赖 `embed_documents()` / `embed_query()`；
- 文档按每批 64 条调用 `OpenAIEmbeddings.aembed_documents()`，减少请求次数；
- 建表时 `chunks.embedding = Vector(EMBED_DIMENSION)`，默认 1536；
- 每次返回向量都校验长度必须等于 `EMBED_DIMENSION`，不一致直接报错，并提示需要改 `.env` 且重建表；
- 兼容端点参数坑：构造 `OpenAIEmbeddings` 时显式设 `check_embedding_ctx_length=False`，避免部分 OpenAI 兼容服务不认某些预处理参数；
- `EMBED_DIMENSION` 一旦建表就固定，改维度必须清空并重建 chunks 表 / 数据卷。

**代码在哪**：`services/embedding.py`、`agents/llm.py`、`models/chunk.py`；模型配置连通性可用 `scripts/check_models.py` 检查。

> **面试怎么说**：Embedding 最容易踩的坑是“模型实际返回维度和数据库列定义不一致”。我在适配层强制校验维度，并在报错里直接告诉你改环境变量和重建表。

### 4.8 pgvector 检索：余弦距离 + 用户隔离 + 文档范围过滤

`PgVectorRetriever.search(query, top_k)` 做的是：

1. 把问题 embedding 成查询向量；
2. 计算 `Chunk.embedding.cosine_distance(query_vector)`，按距离升序；
3. `JOIN documents`，强制条件：
   - `Document.user_id == 当前用户`
   - `Document.status == "ready"`
4. 如果前端选了文档范围，再加 `Chunk.document_id.in_(document_ids)`；
5. `top_k` 夹到 1～20，默认 5；
6. 把向量距离换成 `score = max(0.0, 1.0 - distance)` 展示给前端。

`get_chunk(chunk_id)` 也不是“按主键随便查”：同样校验文档属于当前用户、状态 ready、且在本次文档过滤范围内。这样即使模型被诱导传了别人的 `chunk_id`，也查不到。

**HNSW**：`models/chunk.py` 给 `embedding` 建了 HNSW 索引，`vector_cosine_ops` 对应余弦距离。HNSW 是近似最近邻图索引，数据量大时比全表逐条算距离快，代价是召回不是数学上 100% 精确。数据量很小时数据库也可能选择顺序扫描，这由优化器决定。

**代码在哪**：`services/retrieval.py`、`models/chunk.py`、`models/document.py`。

> **面试怎么说**：RAG 的第一安全边界不是 prompt，而是 SQL。我的检索和按 ID 取 chunk 都强制带 `user_id + ready + document_ids`；前端传什么 ID 都不能跨用户拿数据。

### 4.9 数据库与 pgvector：async SQLAlchemy + 连接注册向量类型

- `create_async_engine(..., pool_pre_ping=True)` 创建异步引擎；
- `async_sessionmaker(..., expire_on_commit=False)`，提交后仍可读对象字段；
- 每个连接建立时执行 `register_vector`，让 asyncpg 能识别 pgvector 的 `vector` 类型；
- `init_db()`：`CREATE EXTENSION IF NOT EXISTS vector`、`CREATE EXTENSION IF NOT EXISTS pg_trgm`，然后 `Base.metadata.create_all()`；
- 主要表：`users`、`documents`、`chunks`、`conversations`、`messages`、`agent_steps`；消息里的 `citations` 和工具步骤的 `args` 用 JSONB 保存。

**诚实边界**：当前机器没有 Docker / PostgreSQL 实例，所以真实建表、asyncpg 向量编解码、HNSW 查询、后台解析这条真库链路**尚未实跑**。离线单测和 dry-run 通过不等于数据库联调通过；环境齐后第一步应先跑 `scripts/check_models.py` 和 `docker compose up`，再用真实 harness 验证。

**代码在哪**：`backend/app/db/session.py`、`models/*.py`、`docker/postgres/init/01-extensions.sql`。

> **面试怎么说**：ORM 和向量类型注册已经写好，但我会主动说明当前只在离线测试验证过，真实数据库联调还没跑；不会把“代码写完”说成“线上已验证”。

### 4.10 Redis：会话缓存、TTL、缓存回源与故障降级

Redis 在这个项目里只做两件“加速但不承担唯一真相”的事：

1. **会话最近上下文**：key 为 `violet:chat:history:{conversation_id}`，List 存 JSON；写时 `rpush → ltrim 到最近 N 条 → expire 24h`；读时 miss 就回源 PostgreSQL，取最近 N 条 user / assistant 再按时间反转；
2. **上传幂等锁**：前面 4.4 已讲，`SET NX EX 90s`，Lua 释放。

为什么不会因为 Redis 不一致丢历史？因为**数据库才是完整历史**，Redis 只是最近窗口的缓存。Redis 读写异常都记 warning 后返回 `None` 或跳过，不阻断主链路。

还有一个细节：`to_langchain_history()` 只恢复纯文本 `HumanMessage / AIMessage`，不恢复历史里的 `tool_calls / ToolMessage`。因为 Function Calling 协议要求当前轮里的 assistant tool_calls 与 ToolMessage 严格配对，随便拼历史工具消息很容易破坏配对；历史只作为自然语言上下文更稳。

**代码在哪**：`services/cache.py`、`services/chat.py`、`api/chat.py`。

> **面试怎么说**：Redis 是缓存不是数据库，坏了就回源。历史只存用户和助手的最终文本，不存历史工具调用，避免破坏这一轮 Function Calling 的调用/回执配对。

### 4.11 请求级观测与 CORS：出问题能按 request_id 查日志

- `RequestContextMiddleware` 读取请求头 `X-Request-ID`，没有就生成 uuid 前 16 位；放进 `request.state`，响应头再带回来；
- 记录 method / path / status / duration_ms；聊天失败时 SSE `error` 事件里也带 `request_id`；
- `core/logging.py` 配置结构化 JSON 日志；
- CORS 白名单来自 `CORS_ORIGINS`，允许开发时 `localhost:5173` 访问后端，并暴露 `X-Request-ID`。

**代码在哪**：`core/middleware.py`、`core/logging.py`、`main.py`。

> **面试怎么说**：流式接口出错时 HTTP 状态码可能已经是 200，所以我让请求 ID 同时出现在响应头、后端日志和 SSE error 事件里，用户报一个 ID 就能定位到那一次请求。

---

## 5. 亮点四：SSE 与 Vue 3 全栈

简历原文：

> **SSE 与 Vue 3 全栈**：前端采用 Vue 3 + Vite + TypeScript + Vue Router + Pinia + Element Plus，四页面覆盖登录、文档库、上传与聊天；用 Fetch + ReadableStream 手解 SSE，支持停止生成、会话与文档范围过滤、引用原文和 Agent 轨迹；Nginx 针对流式接口关闭缓冲。

这一句同时覆盖协议、前端框架、交互和部署四块，下面逐项拆。

### 5.1 为什么用 SSE，而不是 WebSocket 或轮询

这个场景是“浏览器发一个问题，服务器持续把回答吐回来”，数据方向是**服务端 → 浏览器单向**：

- **轮询**：前端定时问“好了吗”，空转请求多，token 也无法自然逐字到达；
- **WebSocket**：全双工、长连接、需要自己处理连接升级/心跳/重连，适合双向实时协作；
- **SSE**：基于普通 HTTP 响应，`Content-Type: text/event-stream`，服务器按 `event:` / `data:` 帧持续写，单向推送刚好够用，协议轻、经过 Nginx 也容易调试。

但这里没有用浏览器原生 `EventSource`，因为：

1. 聊天接口是 `POST`，要带 JSON body（问题、会话 ID、文档范围）；`EventSource` 只支持 GET；
2. 要带 `Authorization: Bearer <JWT>`；`EventSource` 不方便自定义请求头；
3. 要支持“停止生成”，Fetch 的 `AbortController` 很直接。

所以前端用的是 **`fetch` + `ReadableStream` 手解 SSE**。这不是“自己造协议”，SSE 帧格式仍是标准的 `event:` + `data:` + 空行。

> **面试怎么说**：单向流式优先选 SSE；但我要 POST JSON、带 JWT、还要中止请求，所以不用 EventSource，而用 Fetch 读 ReadableStream，自己按 SSE 帧解析。

### 5.2 后端 SSE 事件协议：每种事件管什么

后端 `api/chat.py` 通过 `StreamingResponse` 返回生成器，事件由 `services/sse.py` 的 `sse_event(event, data)` 统一编码：

```text
event: token
data: {"text": "正式员工"}

```

事件类型：

| 事件 | 什么时候发 | 数据要点 | 前端拿它做什么 |
|---|---|---|---|
| `meta` | 用户消息落库后、开始调模型前 | `conversation_id / user_message_id / model` | 把临时会话换成真实会话 ID |
| `token` | Agent 每流出一个文本片段 | `text` | 追加到 assistant 消息气泡 |
| `trace` | 每完成一次工具调用 | `step_no / tool / args / elapsed_ms / result_digest / error` | 更新 Agent 轨迹面板 |
| `citations` | 回答结束、后端完成 evidence 白名单校验后 | 校验通过的 citations 数组 | 绑定到该条回答，供引用弹层使用 |
| `done` | 消息/步骤/引用落库完成 | `message_id / steps / citation_count / first_token_ms / elapsed_ms / answer` | 结束流式状态、刷新会话列表 |
| `error` | 模型配置缺失或服务端异常 | `code / message / request_id` | 显示错误，不把半截回答当成功 |

注意两个实现细节：

- `meta` 是确定会话 ID 后先发的；`token` 与 `trace` 在 Agent 运行过程中按实际发生顺序交错出现（通常是先 `trace` 再回答 `token`）；**不能把“事件表顺序”理解成所有 token 一定在 trace 前**；
- 失败时也尽量发结构化 `error`，并带 `request_id`，而不是直接断开连接让前端猜。

响应头很关键：

```text
Content-Type: text/event-stream; charset=utf-8
Cache-Control: no-cache, no-transform
Connection: keep-alive
X-Accel-Buffering: no
```

`X-Accel-Buffering: no` 是给 Nginx 的提示：这个响应不要缓冲。

**代码在哪**：`backend/app/services/sse.py`、`backend/app/api/chat.py`；编码有单测 `tests/test_sse.py`。

> **面试怎么说**：我把流式协议拆成 meta、token、trace、citations、done、error。尤其是 citations 放在回答收完后单独发，因为只有完整回答出来，后端才能做引用白名单校验。

### 5.3 前端 `streamChat()`：Fetch + ReadableStream 怎么手解帧

`frontend/src/api/chat.ts` 的核心步骤：

1. `fetch('/api/chat/stream', { method: 'POST', body: JSON.stringify(payload), signal })`，带 JSON 与 Bearer token；
2. 检查 `response.ok` 和 `response.body`；
3. `response.body.getReader()` 拿到字节流；
4. `TextDecoder('utf-8')` 用 `{ stream: true }` 增量解码，避免一个中文字符被网络包截成两半导致乱码；
5. 维护字符串 `buffer`，每次找 `\n\n` 作为一帧边界；网络分片可能刚好切在帧中间，所以不够一帧就留在 buffer；
6. 一帧里解析 `event:` 与一条或多条 `data:`，把 data 拼起来 `JSON.parse`；
7. 按事件名回调 `onMeta / onToken / onTrace / onCitations / onDone / onError`；
8. 流结束后再 `decoder.decode()` 冲掉残留字节，并处理最后没有空行的缓冲。

为什么值得手写：这里能展示对网络流、UTF-8 增量解码、帧边界、HTTP 错误与中止的理解，而不是只写一句 `await fetch().then(r => r.json())`。

**代码在哪**：`frontend/src/api/chat.ts`；事件与数据类型在 `api/types.ts`。

> **面试怎么说**：ReadableStream 给的是任意大小的字节块，不保证一条 SSE 消息刚好在一个 chunk 里；所以我要同时做增量 UTF-8 解码和 `\n\n` 缓冲，缺一个都会偶发解析失败或中文乱码。

### 5.4 停止生成、401 与切换会话

- `ChatView.vue` 保存一个 `abortController`；点“停止生成”就是 `abortController.abort()`；
- `fetch` 被中止后抛 `AbortError`，前端把该气泡的 `streaming` 设为 false；如果还没收到任何 token，显示“（已停止生成）”；
- 离开聊天页时 `onUnmounted()` 也 abort，避免后台继续占连接；
- `fetch` 遇到 401：清本地 token，派发 `violet:unauthorized` 事件，页面跳回登录；
- 打开另一个会话前如果正在流式输出，也会先停止，避免两个流往同一消息列表里写；
- 流结束后 `router.replace({ path: '/chat' })` 清掉 URL 上的临时查询参数，再刷新会话列表。

**注意**：中止的是浏览器这一侧连接；服务端生成器收到断开/取消后应停止，但已经落库的 user message 可能保留。这是流式系统常见的“半轮请求”一致性边界，面试时不要把它说成事务级回滚。

**代码在哪**：`frontend/src/views/ChatView.vue` 的 `stopStreaming()` / `sendMessage()` / `onUnmounted()`。

> **面试怎么说**：停止生成靠 AbortController 中止 Fetch；我会主动说明它中止的是传输链路，不代表服务端数据库做了跨请求事务回滚。

### 5.5 四个页面与核心组件分别负责什么

页面（`frontend/src/views/`）：

| 页面 | 路由 | 职责 |
|---|---|---|
| `LoginView.vue` | `/login` | 登录 / 注册，成功写入 token 并跳回目标页 |
| `DocumentsView.vue` | `/documents` | 文档库：列表、状态、chunk 数、删除、进入问答 |
| `UploadView.vue` | `/upload` | 上传文档：拖拽队列、进度、结果/错误提示 |
| `ChatView.vue` | `/chat` | 会话列表、文档范围筛选、消息流、停止生成、引用与轨迹 |

组件（`frontend/src/components/`）：

- `ChatMessage.vue`：把回答按 `[chunk:ID]` 切成普通文本与引用徽标；挂 `AgentTracePanel`；
- `CitationBadge.vue`：`el-popover` 显示文件名、chunk 序号、页码/片段 seq、相似度、原文；无效引用标红并划掉；
- `AgentTracePanel.vue`：折叠显示每次工具名、耗时、参数 JSON、错误、结果摘要；
- `UploadDropzone.vue`：文件选择/拖拽；
- `DocumentTable.vue`：文档表格展示与操作。

**代码在哪**：`frontend/src/views/`、`frontend/src/components/`。

> **面试怎么说**：前端不是只有聊天框：登录、文档管理、上传、聊天四个页面覆盖了完整用户路径；引用和 Agent 轨迹都是独立组件，不是把 HTML 硬拼在一个文件里。

### 5.6 Vue Router 守卫与 Pinia 登录态

- Router 使用 `createWebHistory()`，所以 Nginx 必须把非静态路径回退到 `index.html`；
- `/login` 是 `public`；`/documents /upload /chat` 进入前检查 token；
- 有 token 但没有 `user` 时，守卫先 `await auth.fetchMe()` 验证 token 是否还有效；失败就 `logout()` 并跳登录页，带上 `redirect`；
- 已登录用户访问 `/login` 会被送回 `/chat`；
- Pinia `useAuthStore()` 管 `token / user / loaded / isAuthenticated`，`token` 同步到本地存储；
- 每个页面路由还有 `meta.title`，`afterEach` 设置浏览器标题。

**代码在哪**：`frontend/src/router/index.ts`、`stores/auth.ts`、`api/token.ts`。

> **面试怎么说**：登录态不是“本地有字符串就算登录”。进私有路由时会调用 `/api/auth/me` 让后端验一次 token，过期就清掉并带 redirect 回登录页。

### 5.7 会话与文档范围过滤

`ChatView.vue` 里有两类范围：

- **会话列表**：`GET /api/conversations` 拉当前用户的历史会话；点击切会话时 `GET /api/conversations/{id}/messages` 一次取回消息、citations 和 steps，刷新页面也能还原证据与轨迹；
- **文档范围**：只列出 `status === 'ready'` 的文档，用户多选后发送 `document_ids`；后端检索和 `read_chunk` 都只在这个集合里查；
- URL 查询参数 `?doc=...` 可以从文档库跳到聊天并预选文档；`?conversation=...` 可以直达某个会话；
- 新建对话时 `conversation_id` 为空，后端创建会话后通过 `meta` 返回真实 ID。

**代码在哪**：`ChatView.vue` 的 `selectedDocumentIds`、`route.query` 监听；后端 `api/chat.py` 与 `services/retrieval.py`。

> **面试怎么说**：文档范围不是前端摆设，它会被写进这一轮 Retriever 的过滤条件；前端不选文档时才是全库，选了就只能在选中文档里查和取 chunk。

### 5.8 Nginx 对 SSE 的专门配置

`docker/nginx/default.conf` 里，普通 `/api/` 和流式 `/api/chat/stream` 分开写：

```nginx
location = /api/chat/stream {
    proxy_pass http://app:8000;
    proxy_http_version 1.1;
    proxy_set_header Connection "";
    proxy_buffering off;
    proxy_cache off;
    proxy_read_timeout 300s;
    proxy_send_timeout 300s;
    chunked_transfer_encoding on;
}
```

如果不开 `proxy_buffering off`，Nginx 可能把后端的小 token 缓存起来，凑一批才发给浏览器，看起来就像“明明用了 SSE 但一句话突然整段出现”。此外 `/assets/` 长缓存、其他路径 `try_files ... /index.html` 支持 Vue history 路由；`client_max_body_size 25m` 略大于后端 20 MB 上限。

**代码在哪**：`docker/nginx/default.conf`。

> **面试怎么说**：SSE 是应用和代理一起配的：后端要发 `text/event-stream` 和 `X-Accel-Buffering: no`，Nginx 要关 `proxy_buffering` 并放长超时，否则流式会被代理层重新“攒批”。

### 5.9 一次完整问答链路串讲

把前面所有散点串起来，面试官问“从输入到看到回答，发生什么”时按这条线答：

1. 用户在 Vue 输入问题，选择会话与可选文档范围；
2. `streamChat()` POST `/api/chat/stream`，带 JWT；前端先乐观插入用户气泡和空的 assistant 气泡；
3. FastAPI 验 JWT、校验会话归属；新会话则创建；
4. 后端把 user message 落库，先发 `meta`；
5. 取最近上下文（Redis 优先，miss 回 DB），构造 `StateGraph`：ChatOpenAI + 两个工具 + Retriever；
6. Agent 自主 `search_kb` / `read_chunk`，每次 trace 通过 SSE 发；回答 token 通过 SSE 发；
7. 到步数上限强制无工具收口；回答完成后用本轮 evidence 做 `build_citations()` 白名单校验；
8. assistant message、citations、agent_steps 落 PostgreSQL，最近两轮纯文本追加 Redis；
9. 依次发 `citations`、`done`；
10. 前端把 token 拼成回答，渲染可点击引用与轨迹；刷新会话时从数据库读回同样结构。

> **面试怎么说**：这条链路的核心不是“前端调了个接口”，而是 Agent 决策、流式协议、引用校验、数据库落库、缓存降级和前端渲染在同一条链上闭环。

---

## 6. 亮点五：评测工程

简历原文：

> **评测工程**：自建 60 题（40 可答 / 20 不可答）与 2 份语料，实现 dry-run 数据校验、端到端 harness、LLM Judge 与 Markdown / JSONL 报告；数据集完整性及 40/40 证据词溯源校验通过，评测口径明确区分数据校验与模型效果。

这一句的重点不是“我跑了多少分”，而是“我知道 RAG/Agent 应该怎么测，并且没有伪造没跑过的数字”。

### 6.1 为什么 RAG / Agent 不能只看“回答像不像”

普通分类模型可以只看一个 accuracy，但 RAG / Agent 至少有五层会失败：

1. **检索没找到**：该查的 chunk 没进 top-k，模型再强也没证据；
2. **生成不忠实**：检索到了，但答案编了文档里没有的数字；
3. **引用是假的**：答案里写了 `[chunk:999]`，但本轮根本没查到；
4. **该拒答却硬答**：文档没有答案，模型仍给一个看似合理的结论；
5. **系统/延迟失败**：工具报错、SSE 断流、首 token 很慢、步数过多。

所以评测不能只问“对不对”，还要分别看可答题、不可答题、引用命中、拒答、错误、步数、引用数和延迟。项目用 40 道可答题 + 20 道不可答题把这几个维度拆开统计。

### 6.2 数据集：60 题、两个桶、每题有哪些字段

`eval/dataset/qa.jsonl` 每行一个 JSON，字段：

```json
{
  "id": "q001",
  "question": "标准工作时间为几点到几点？",
  "answerable": true,
  "reference": "标准工作时间为周一至周五 9:00–18:00，午休时间为 12:00–13:00。",
  "evidence_terms": ["9:00–18:00", "12:00–13:00"],
  "source": "员工手册.md"
}
```

- **60 题**：40 道可答 + 20 道不可答；
- 可答题有 `reference`（参考答案）、`evidence_terms`（原文里应出现的关键词）、`source`（语料文件名）；
- 不可答题 `answerable=false`，`source=null`，`evidence_terms=[]`，用来测“没依据时会不会拒答”；
- 2 份自造语料：`eval/corpus/员工手册.md` 与 `eval/corpus/IT安全规范.md`。

为什么要混入不可答题？如果只测可答题，一个“永远硬答”的系统也能拿到不低的正确率；只有不可答题才能把“幻觉/不拒答”暴露出来。

### 6.3 dry-run 到底校验了什么

`python -m eval.harness --dry-run` 做离线数据质检：

- 总数必须是 60；
- `answerable=true` 40 道、`false` 20 道；
- `id` 不重复，`question` 不重复且非空；
- 每题字段类型正确，可答题必须有 `reference` 与非空 `evidence_terms`；
- 可答题的 `source` 必须存在于 `eval/corpus/`；
- 可答题的 `evidence_terms` 至少有一个能在对应语料文本中找到；代码统计的 `grounded` 是“满足这一条件的可答题数量”，当前 **40/40**；
- 不可答题不应有 `evidence_terms`，`source` 必须为 `null`。

**注意口径**：代码检查的是“至少一个证据词能在语料中找到”，不是把每个词的语义正确性交给人工/AI 判断。它能挡住“题目写错文件名、关键词完全编造、空题目、重题、数量不对”这类数据错误，但不等于“数据集语义质量 100%”。

**代码在哪**：`eval/harness.py` 的 `load_dataset()` / `load_corpus()` / `validate_dataset()`；运行结果写 `eval/reports/latest.md`；测试在 `backend/tests/test_eval_dataset.py`。

> **面试怎么说**：dry-run 是数据质检，不是模型评测。它保证 60 题结构、40/20 配比、唯一性和证据词至少能在语料中命中；模型效果必须在服务起起来后跑端到端 harness 才算。

### 6.4 端到端 harness 的完整流程

`python -m eval.harness --base-url http://127.0.0.1:8000` 会按真实用户路径跑：

1. 自动注册（已存在则登录）一个评测账号，拿 JWT；
2. 上传 `eval/corpus` 下两份语料；重复内容靠 SHA-256 幂等返回原文档；
3. 轮询文档列表，直到两份文档都 `ready`（或超时/失败）；
4. 逐题调用真实的 `POST /api/chat/stream`，解析 SSE：收 answer、citations、steps、first_token_ms、elapsed_ms、error；
5. 对每道题计算：
   - 是否出现拒答标记（关键词启发式）；
   - citations 的 `text/snippet` 是否命中该题任一 `evidence_terms`；
   - 可答题若配置了 Judge，再交给 LLM Judge 判 `correct / partial / incorrect`；
6. 汇总指标，写 `eval/reports/latest.md` 和逐题 `latest.jsonl`；
7. 如果缺 `CHAT_API_KEY / CHAT_MODEL`，Judge 会抛 `JudgeUnavailable`，报告把 Judge 标成未评测，而不是填假数字。

**代码在哪**：`eval/harness.py` 的 `login_or_register / upload_document / wait_documents_ready / stream_question / compute_metrics / render_full_report`。

> **面试怎么说**：harness 走的是真实注册、上传、等向量化、SSE 问答，不是直接调内部函数；这样一次评测同时验证鉴权、文档处理、Agent、引用和流式链路。

### 6.5 指标口径：每个百分数到底分子分母是什么

| 指标 | 分子 / 分母 | 说明 |
|---|---|---|
| 引用证据命中率 | 可答题中 citation 命中 evidence_terms 的题数 / 40 | 看“答案引用的原文是否真的覆盖关键证据词” |
| LLM Judge 正确率 | Judge 判 `correct` 的可答题 / 已判题数 | 可同时报告 partial/incorrect 分布 |
| 不可答题拒答准确率 | 20 道不可答中判为拒答的题数 / 20 | 关键词 + 短回答启发式，需要人工抽查 |
| 可答题误拒答率 | 40 道可答中被判为拒答的题数 / 40 | 拒答过头也会伤害体验 |
| 请求错误数 | SSE error / HTTP 异常的题数 | 系统稳定性 |
| 平均 citations / steps | 仅可答题上取平均 | 看引用数量与 Agent 是否过度调用工具 |
| 首 token P50 / P95 | 所有成功记录的 `first_token_ms` 分位数 | P95 比平均值更能暴露长尾卡顿 |
| 总耗时 P50 / P95 | `elapsed_ms` 分位数 | 包括工具调用和完整生成 |

P50/P95 的算法是把值排序后取 `ceil(p% × N)` 位置；P95 表示 95% 的请求不超过这个值（小样本下只是分位数估计，不等于 SLA）。

**代码在哪**：`eval/harness.py` 的 `Metrics`、`compute_metrics()`、`percentile()`；指标说明也在 `README.md`「评测」一节。

> **面试怎么说**：我会在每个数字后面带分母，例如“x/40”，而不是只说 97%。另外引用命中是关键词命中，不是语义等价判断，所以我会结合 Judge 和逐题明细一起看。

### 6.6 LLM Judge：判什么、怎么解析、什么时候不可用

`eval/judge.py` 用单独的裁判 prompt，让模型只输出 JSON：

```json
{"verdict": "correct | partial | incorrect", "reason": "不超过 50 字的中文理由"}
```

- `correct`：核心事实与参考答案一致，没有矛盾；
- `partial`：答对一部分，但遗漏关键信息或有不影响主结论的模糊表述；
- `incorrect`：核心事实错误、答非所问、关键结论缺失；
- 调 Judge 前会先去掉回答里的 `[chunk:数字]`，避免格式差异干扰事实判断；
- `parse_verdict()` 兼容 ```json 围栏，也兼容前后有多余文字（提取第一个 `{` 到最后一个 `}`）；非法 JSON 或非法 verdict 一律按 `incorrect` 处理并记录原因；
- 没有 `CHAT_API_KEY / CHAT_MODEL` 时抛 `JudgeUnavailable`，不静默跳过、不伪造。

**Judge 的天然局限**：当前 Judge 默认也走 `CHAT_*` 这套配置，可能与问答模型同源，存在“自己判自己”的偏差；更严谨应换独立模型、人工双标一小批做校准。这个局限在 README 已写明。

**代码在哪**：`eval/judge.py`；解析单测在 `test_eval_dataset.py`。

> **面试怎么说**：Judge 不是标准答案，它只是一个可扩展的自动评审器；我把它的 JSON 解析、失败回落和同源偏差都说清楚，避免把它包装成绝对真值。

### 6.7 当前真实状态：只有 dry-run，没有任何模型效果数字

`eval/reports/latest.md` 现在的内容是：

- 模式：**数据校验（dry-run）**；
- 数据集 60 行（40 可答 / 20 不可答）；
- 字段与唯一性校验通过；
- 语料可溯源性 40/40；
- 端到端评测（真实 LLM + 检索）：**未运行**；
- 页面里没有引用命中率、Judge 正确率、拒答率、延迟等数字。

原因很直接：本机没有 Docker/PostgreSQL/pgvector/Redis 运行环境，也没有真实模型 API Key，所以无法走真实上传 → 向量化 → 检索 → LLM → SSE 的完整链路。**代码写好、单测通过、数据校验通过，与真实模型效果是四件不同的事。**

简历和精讲因此只写“已通过 40/40 数据校验”，不写“准确率 90%+”。

**代码/证据在哪**：`eval/reports/latest.md`、`README.md` 的「验收状态」。

> **面试怎么说**：我把能证明的和还没证明的分开写。当前证据只能支持“评测体系与数据质检完成、离线单测通过”；真实指标要等服务起起来跑 `python -m eval.harness --base-url ...` 才有。

### 6.8 评测局限与下一步

- 只有 60 题、单轮问答、2 份短语料，规模和领域覆盖都有限；
- 拒答靠 `REFUSAL_PATTERNS` + “回答不超过 160 字”启发式，可能把“短但认真回答”误判成拒答，也可能漏掉礼貌式硬答；
- 引用命中按 evidence_terms 字符串匹配，无法判断语义等价；
- 没有单独评估“检索 recall@k”“rerank 增益”“引用真假率”的标注集；
- 没有跨轮指代、长文档、表格、扫描件 OCR 的评测；
- Judge 与问答同源风险；
- 没有浏览器端 Playwright 自动验收。

**下一步优先级**：先把真实环境跑通并生成一份报告，人工抽查至少 10 道错题；再扩到 100～200 题，加入人工标注的拒答/引用真假样本；如果检索成为瓶颈，再引入混合检索与 rerank，并用同一套 harness 做前后对比。

> **面试怎么说**：这份评测工程最大的价值是“可复现的口径和诚实的状态”，不是包装出漂亮数字。下一步我会先跑通真实评测，再用错题分析决定是改检索、改 prompt 还是改拒答逻辑。

---

## 7. 亮点六：工程质量与部署文件

简历原文：

> **工程质量**：后端 27 项 pytest、Vue 类型检查与生产构建通过；提供 Docker Compose 四服务、健康检查、Nginx SSE 配置、Makefile 与 Windows 一键验收脚本，测试与运行说明可复现。

### 7.1 27 项 pytest 分别覆盖什么

运行过的是 **27 passed**，7 个测试文件，全部是离线测试（不需要真库、Redis、真实模型）：

| 测试文件 | 条数 | 覆盖点 |
|---|---:|---|
| `test_agent_graph.py` | 4 | `search_kb` 后回答并聚合 evidence/trace；达到 `max_steps` 后强制无工具收口；无需工具直接回答；`stream_agent` 同时产出 trace/token/result |
| `test_chunking.py` | 5 | Markdown 多块与 seq；GB18030 回退；不支持后缀；空文本；非法切块参数 |
| `test_eval_dataset.py` | 7 | 60/40/20 配比；语料白名单；证据词溯源；坏证据词能报错；拒答启发式；citation hit；Judge JSON 围栏解析与非法输出回落 |
| `test_health.py` | 1 | `/health` 返回 ok 与 version |
| `test_llm.py` | 2 | 构造 `ChatOpenAI` / `OpenAIEmbeddings`，确认 `check_embedding_ctx_length=False`；缺配置的报错列出变量名 |
| `test_security.py` | 4 | Argon2 哈希与校验；坏哈希容错；JWT 往返与过期；篡改/错密钥拒绝 |
| `test_sse.py` | 4 | 引用 ID 去重保序；只保留本轮 evidence 中的引用；畸形 evidence 跳过；SSE 帧格式 |

**为什么这 27 条有价值**：它们没有追求“数量很多”，而是卡住最容易回归的协议边界：Agent 步数收口、流式事件、引用白名单、切块、JWT、评测数据。

**命令**：

```powershell
python -m pytest -c backend\pyproject.toml -q backend\tests
```

> **面试怎么说**：我的测试重点不是覆盖率数字，而是锁住协议不变量，比如“模型编造的 chunk_id 一定进不了 citations”“到步数上限后一定不再绑定工具”。

### 7.2 离线可测的关键：依赖注入 + 确定性替身

真实 Agent 测试最痛的是 LLM 不确定、数据库/网络不可用。项目用三处替换把它变确定性：

1. **`ScriptedChatModel`**：继承 LangChain `BaseChatModel`，按预设顺序返回 `AIMessage`；第一条是 `tool_call`，第二条是文本回答；`bind_tools` 只记录绑定的工具名。这样测试能断言“模型第二次调用时已经收到 ToolMessage”“max_steps 后给的是无工具模型和收口指令”；
2. **`FakeRetriever`**：只实现 `search / get_chunk`，返回内存里的 `RetrievedChunk`，不连 pgvector；
3. **`Embedder` Protocol**：文档服务只依赖 `embed_documents / embed_query`，测试或未来换厂商不需要改业务层。

这不是为了测试而测试：它证明 Agent 图的控制流、状态合并、引用白名单是纯逻辑可验证的，不靠“运气跑一次看起来对”。

**代码在哪**：`backend/tests/test_agent_graph.py`、`services/embedding.py`、`agents/retriever.py`。

> **面试怎么说**：我把不确定的模型和检索放在接口后面，用脚本模型跑确定性测试；这样改 prompt、改状态字段时能立刻知道有没有破坏循环和收口。

### 7.3 前端类型检查与生产构建

已实跑：

```powershell
cd frontend
pnpm typecheck   # vue-tsc --noEmit
pnpm build       # vite build
```

结果：类型检查通过，生产构建通过；构建日志显示 **1660 modules transformed**。同时有一个已知警告：主包 chunk 超过 500 kB，因为 Element Plus 当前是全量引入，不是功能错误，后续可按需引入 / 自动导入拆包。

仓库同时验证过干净依赖安装：在空目录复制 `package.json`、`pnpm-lock.yaml`、`pnpm-workspace.yaml` 后 `pnpm install --frozen-lockfile` 成功，说明不是靠本机残留 `node_modules` 才能构建。

**代码在哪**：`frontend/package.json`、`frontend/tsconfig.json`、`frontend/vite.config.ts`。

> **面试怎么说**：前端不仅跑过 dev，还能通过严格类型检查和生产构建；我知道当前构建有 500 kB 以上大包警告，原因是 Element Plus 全量引入，这是可量化的优化项。

### 7.4 Docker Compose 四服务：db / redis / app / web

`docker-compose.yml` 定义四个服务：

| 服务 | 镜像 / 构建 | 端口 | 作用 |
|---|---|---|---|
| `db` | `pgvector/pgvector:pg17` | 5432 | PostgreSQL 17 + pgvector，初始化启用 `vector` 与 `pg_trgm` |
| `redis` | `redis:7-alpine` | 6379 | 会话缓存与上传锁，AOF 开启 |
| `app` | `docker/backend/Dockerfile` | 8000 | FastAPI / uvicorn；非 root `appuser`；`/health` 健康检查；上传文件挂 `appdata` |
| `web` | `docker/frontend/Dockerfile` | 8080→80 | Node 22 构建 Vue，Nginx 1.27 运行静态资源并反代 `/api`、`/health` |

依赖与健康：

- `app` `depends_on` db 和 redis 的 `service_healthy`；
- `web` 依赖 `app` 健康；
- `app` 与 `web` 都有 `HEALTHCHECK`；
- 后端镜像先复制依赖声明再安装，最大化利用 Docker 层缓存；运行用户不是 root。

**诚实状态**：这台机器没有 Docker / WSL，所以 `docker compose up` **没有真跑过**。Compose、Dockerfile、Nginx 是静态核对过的交付物，不声称“已部署上线”。

**代码在哪**：`docker-compose.yml`、`docker/backend/Dockerfile`、`docker/frontend/Dockerfile`、`docker/postgres/init/01-extensions.sql`。

> **面试怎么说**：部署文件按四服务拆好，健康检查和依赖顺序都有，但我会明确说当前环境没 Docker，容器启动还没实测；环境就绪后的第一件事是跑 compose 和模型自检。

### 7.5 一键验收脚本、Makefile 与模型自检

- `scripts/verify.ps1`：依次跑 Python `compileall`、后端 `pytest`、评测 dry-run、`pnpm typecheck`、`pnpm build`；任一步非零就整体失败；
- `Makefile`：`install / test / typecheck / build / eval / eval-full / check / up / up-middleware / down / logs`，Linux/macOS 或装了 make 的环境可用；
- `scripts/check_models.py`：不启动数据库，只检查 3 件事——Embedding 接口可用且维度等于 `EMBED_DIMENSION`、Chat 普通对话可用、Chat 支持 Function Calling（能否产生 `tool_calls`）；并对 401/404/429/网络错误给出排查提示。

**代码在哪**：`scripts/verify.ps1`、`Makefile`、`scripts/check_models.py`。

> **面试怎么说**：交付不是丢一个 README。我把离线验收和模型连通性自检都做成了命令；模型自检特意验证 Function Calling，因为模型即使能聊天，不支持 tool_calls 也跑不了这个 Agent。

### 7.6 Git 迭代：9 次小步提交

仓库当前 `git rev-list --count HEAD` 为 **9**，从骨架、文档收敛、LangChain/LangGraph 改造、Vue 全栈/评测/部署，到兼容端点修复与简历，有连续的小步提交记录。它不是一次把全部代码堆进去再无历史。

**命令**：

```powershell
git -C D:\violet-rag rev-list --count HEAD
git -C D:\violet-rag log --oneline
```

> **面试怎么说**：提交历史能看出演进路径：先定 Agentic RAG 边界，再把 Agent 层换成 LangGraph，再补全栈和评测；不是最后一次性生成的“黑盒仓库”。

### 7.7 已知限制与改进路线（要主动说）

当前最需要补的短板，按优先级：

1. **真实环境联调**：Docker、真实 PostgreSQL/pgvector、Redis、真实模型 Key 跑通；验证 asyncpg 向量编解码、建表、HNSW 查询、后台文档处理；
2. **真实评测报告**：跑 60 题 harness，记录引用命中、Judge 分布、拒答、P50/P95，再基于错题迭代；
3. **后台任务可靠性**：`BackgroundTasks` 换 Celery / ARQ，支持失败重试与进程重启恢复；
4. **数据库迁移**：`create_all` 换 Alembic；`EMBED_DIMENSION` 变更要有迁移/重建方案；
5. **检索质量**：纯向量 top-k 之外，评估混合检索（关键词 + 向量）与 rerank；补 retrieval recall 指标；
6. **文档能力**：扫描版 PDF OCR、表格/版式解析、更大文件策略；
7. **安全与配额**：登录限流、聊天配额、多租户 RBAC、对象存储、上传病毒扫描；
8. **前端体验与 E2E**：Playwright 浏览器 E2E、Element Plus 按需引入减小包体、移动端适配；
9. **可观测性**：指标监控、trace 持久化检索、告警；当前只有请求 ID + JSON 日志。

**代码在哪**：`README.md`「已知限制」「需要你手动完成的步骤」。

> **面试怎么说**：我不会说“项目完美”。当前最硬的短板是真实数据库与真实 LLM 端到端还没在本机跑过；下一步先跑通再测，而不是继续堆功能。

---

## 8. 专业技能 7 条：每条你要会到什么程度

简历把两段项目经历汇总成 7 条专业技能。面试官不会逐条朗读，但会从你写的关键词里抽一个问。下面每条都给出“必须会”和“自检问题”。

| 简历条目 | 你必须能答出的知识点 | 自检问题 |
|---|---|---|
| **LLM Agent 开发**：LangChain / LangGraph、ChatOpenAI、bind_tools、@tool、StateGraph、Function Calling、ReAct、步数上限、强制收口、evidence 聚合、工具 trace、拒答策略 | 第 2、3 章全部。能说清模型只产出 `tool_calls`，执行在后端；`messages/steps/evidence/tool_traces` 各有 reducer；到 `max_steps` 换无工具模型；工具异常也要回填 `ToolMessage` 保持配对 | “为什么用 LangGraph 不用黑盒 Agent？”“tool_call_id 为什么必须配对？”“到 3 步后怎么强制结束？”“工具报错主循环会不会崩？”“evidence 是谁写的？” |
| **RAG 与检索**：文档解析切块、Embedding、pgvector 余弦相似度 top-k、HNSW、用户 / 文档隔离、引用回查、评分口径 | 第 4 章。切块 500/80、中文分隔符、PDF 页码、GB18030 回退；Embedding 维度校验；`cosine_distance` 升序；`score=1-distance`；SQL 强制 `user_id + ready + document_ids`；引用白名单只认本轮 evidence | “文档怎么切？”“为什么保留 overlap？”“pgvector 里余弦距离和相似度是什么关系？”“前端传了别人的 chunk_id 会怎样？”“HNSW 是精确还是近似？” |
| **后端与数据**：Python 3.11+、FastAPI、异步 SQLAlchemy / asyncpg、PostgreSQL、Redis、SQLite；JWT + Argon2、SSE、请求级结构化日志、幂等、缓存故障降级 | 第 4、5 章。async 路由/引擎/session；Argon2 慢哈希；JWT `sub/exp`；SHA-256 幂等 + Redis 锁 + DB 唯一约束；Redis 缓存 miss 回源、故障不阻断；`X-Request-ID`；SSE 响应头。SQLite 来自桌面项目，别和本项目的 PostgreSQL 混说 | “为什么密码不用 SHA-256？”“JWT 里放什么？”“相同文件重复上传怎么处理？”“Redis 挂了聊天还能用吗？”“SSE 为什么不是 WebSocket？” |
| **前端与流式交互**：Vue 3、Vite、TypeScript、Vue Router、Pinia、Element Plus；Fetch + ReadableStream 解析 SSE、流式渲染、停止生成、组件化 | 第 5 章。为什么不用 EventSource（POST + Bearer + Abort）；增量 UTF-8 解码；按 `\n\n` 缓冲；`AbortController`；路由守卫 `/auth/me`；Pinia 管登录态；引用与轨迹组件 | “Fetch 怎么解析 SSE？”“chunk 边界切在中文中间会怎样？”“停止生成怎么实现？”“刷新页面引用和轨迹还在吗？”“为什么 Nginx 要关 proxy_buffering？” |
| **大模型应用与多模态**：OpenAI 兼容接口、多模型切换、提示词设计、超时 / 限流重试；sherpa-onnx 流式语音（原型 Vosk）、RapidOCR、GPT-SoVITS、Win32 热键 / 截图 / 剪贴板 / 音频播放 | 两个项目合起来：本项目用 `CHAT_BASE_URL/API_KEY/MODEL` 与 `EMBED_*` 切换兼容端点；桌面项目做语音、OCR、TTS、全局热键。能区分“我接入的开源组件”与“我写的主循环/护栏/评测” | “怎么换模型厂商？”“配置错和服务端 5xx 哪个该重试？”“sherpa-onnx 的流式解码 / PartialResult 是什么？”“GPT-SoVITS 是自研的吗？”（答：开源组件，我负责接入与调度） |
| **工程与评测**：pytest、pnpm、Git、Docker / Compose、Nginx、健康检查、PowerShell 一键验收；dry-run、端到端 harness、LLM Judge、可复现报告 | 第 6、7 章。27 个离线测试覆盖点；ScriptedChatModel / FakeRetriever；60 题结构；dry-run 和 E2E 的区别；Judge JSON 解析；Docker 四服务；`verify.ps1`；为什么当前没有模型效果数字 | “dry-run 能证明模型效果吗？”“为什么要构造不可答题？”“Judge 输出不合法怎么办？”“Docker 跑过吗？”（诚实答：当前环境没跑） |
| **开发习惯**：先验证再下结论；用离线测试、构建、可复现实验作交付依据；Codex / Claude Code / DSH 辅助开发 | 能举具体例子：用 27 个离线测试锁定 Agent/引用协议；用 `pnpm build` 发现 Element Plus 大包警告；用 dry-run 发现并修正数据结构；没有真 Key 就坚持不写指标 | “你怎么保证 AI 写的代码是对的？”“举一个你因为验证而改变结论的例子。”“为什么简历不写准确率？” |

### 8.1 两个项目的技能边界怎么区分

- **Violet-RAG**：LangChain + LangGraph、pgvector、FastAPI、SSE、Vue 3、评测工程；
- **桌面助手**：手写 ReAct 主循环、PyQt6、SQLite FTS5、sherpa-onnx 流式语音 / RapidOCR / GPT-SoVITS、Win32；
- 两者共同点：Agent 循环、Function Calling、工具、安全、评测；
- 不要混说：不要在本项目里说“自研 ReAct 主循环”（Violet 用的是 LangGraph 显式图），也不要在桌面项目里说“用了 pgvector / Vue”。

> **面试怎么说**：桌面项目证明我能从零把主循环、工具和安全做出来；Violet-RAG 证明我能用 LangChain/LangGraph 做工程化的 Agent 全栈，并把引用、流式和评测闭环。

---

## 9. 面试高频 18 问（答题骨架）

回答统一用“一句结论 → 一两个代码证据 → 一句取舍/边界”。

| # | 问题 | 答题骨架（先一句结论，再给证据） |
|---|---|---|
| 1 | 介绍一下这个项目 | 见第 10 章。定位：Agentic RAG 文档问答 Agent，全栈但核心在 Agent；上传→解析切块→pgvector；LangGraph 自主检索；引用白名单；SSE + Vue；60 题评测。 |
| 2 | Agentic RAG 和普通 RAG 有什么区别？ | 普通 RAG 是固定“检索一次→拼上下文→回答”；本项目的 Agent 在 `agent ↔ tools` 循环里决定查不查、查什么、要不要读整块、证据够不够，最多 3 步后强制收口。 |
| 3 | 为什么用 LangChain + LangGraph，不自己写循环？ | 桌面项目我已经手写过 ReAct，能说明原理；这个项目选 LangGraph 是为了显式状态、条件边、`astream` 同时拿 token 和 values，以及 LangChain 统一消息/工具协议，少写易错的胶水。不是“黑盒 Agent”。 |
| 4 | `StateGraph` 的 State 有哪些字段？reducer 是什么？ | `messages` 用 `add_messages` 合并消息；`steps` 整数、`max_steps` 配置；`evidence` 用 `merge_evidence` 按 chunk_id 去重合并；`tool_traces` 用 `operator.add` 追加。State 是图在节点间传的唯一上下文。 |
| 5 | agent 和 tools 两个节点怎么循环？在哪里结束？ | `agent` 调绑定工具的模型；若返回 `AIMessage.tool_calls` 且 `steps < max_steps`，条件边去 `tools`；`tools` 执行后回 `agent`；没有工具调用或步数到上限就 `END`。 |
| 6 | 为什么要 `max_steps` + 强制无工具收口？ | 防止模型无限重试/死循环；到上限时不是简单抛错，而是换普通模型（不 bind_tools）+ 把“禁止再调用任何工具，只能基于已有结果回答，证据不足就拒答”的指令并入 system，让用户仍得到收口答案。 |
| 7 | 两个工具分别干嘛？为什么还要 `read_chunk`？ | `search_kb(query, top_k=5)` 把问题转向量，按用户/文档范围余弦检索，返回 chunk_id、文件名、页码、seq、score 和前 600 字摘要；`read_chunk(chunk_id)` 读取某块完整文本，用于摘要不够时深挖。同样强制 user_id 和 ready。 |
| 8 | 工具失败或模型调了不存在的工具怎么办？ | `run_tools` 对每个 tool call 捕获异常，把 `{"error": ...}` 作为 ToolMessage 回填，并写一条带 error 的 trace；无论成败都回 `tool_call_id` 对应的 ToolMessage，保证 Function Calling 配对，主循环不崩，让模型决定重试或拒答。 |
| 9 | 怎么防止模型伪造 `[chunk:ID]`？ | Prompt 只约束“应该标”；真正保证是后端 `build_citations(answer, evidence)`：正则提取 ID，按本轮 evidence 的整数 chunk_id 建白名单，只保留命中项；前端对未命中 ID 标红划掉。 |
| 10 | 证据不足拒答怎么保证？ | 两层：system prompt 明确只能使用工具证据，不足就答“根据当前文档无法确认”；流程上到步数上限移除工具并加强制收口，堵住无限检索和硬编。评测另有 20 道不可答题专门统计。 |
| 11 | 怎么保证用户 A 看不到用户 B 的文档？ | 不靠前端隐藏。所有查询都带当前 JWT 解出的 `user_id`；`PgVectorRetriever.search` 和 `get_chunk` 都 join documents 并校验 `user_id + status=ready`；有文档范围时再加 `document_id in (...)`；会话/消息接口同样校验归属。 |
| 12 | 上传幂等和并发怎么处理？ | 同用户同内容用 SHA-256 做唯一键；先查已有直接返回 200；并发窗口用 Redis `SET NX EX 90s` 锁，key 含 user_id+hash；Redis 不可用返回 None 降级，最终靠数据库 `(user_id, content_hash)` 唯一约束兜底，冲突回滚再查。 |
| 13 | 为什么要切块？切块参数和 Embedding 维度怎么定？ | 模型上下文有限，整篇塞成本高且噪声大；按中文标点递归切，默认 500 字/80 重叠，PDF 保留页码，GB18030 文本能读。Embedding 默认 1536；适配层强制检查返回维度等于 `EMBED_DIMENSION`，不一致报错，改维度需重建 chunks。 |
| 14 | pgvector 里余弦距离、score、HNSW 是什么关系？ | `cosine_distance` 越小越相似，SQL `ORDER BY distance LIMIT top_k`；展示用 `score=max(0, 1-distance)`。HNSW 是近似最近邻索引，用 `vector_cosine_ops` 加速；小数据量优化器可能顺序扫描，近似索引也不保证 100% 精确召回。 |
| 15 | 为什么用 SSE？前端怎么解析？怎么停止？ | 服务端单向推送，SSE 比 WebSocket 轻；但接口是 POST JSON + Bearer JWT，所以不用 EventSource，用 `fetch` + `ReadableStream` 读字节，`TextDecoder({stream:true})` 增量解 UTF-8，按 `\n\n` 缓冲分帧，解析 `event/data`；`AbortController.abort()` 停止。Nginx 关 `proxy_buffering`。 |
| 16 | Redis 缓存什么？一致性怎么保证？为什么历史不存工具消息？ | 缓存最近会话纯文本（List，ltrim 到上限，24h TTL）和上传锁；数据库才是完整真相，Redis miss 回源 DB，读写异常降级。历史只恢复 Human/AI 文本，不恢复历史 `tool_calls/ToolMessage`，避免破坏当前轮 Function Calling 的调用/回执配对。 |
| 17 | 评测怎么设计？dry-run 和端到端有什么区别？为什么没有准确率？ | 60 题 40 可答/20 不可答，2 份语料；dry-run 只做数据质检（数量、字段、唯一性、来源、证据词可溯源 40/40）；端到端 harness 才真实注册/上传/SSE 问答，算引用命中、Judge、拒答、错误、步数、P50/P95。本机没 Docker 和模型 Key，E2E 未跑，所以不写模型指标。 |
| 18 | 当前最大局限是什么？如果重做先改什么？ | 最大局限是真实 DB/LLM 端到端未实跑；优先跑通 compose + `check_models.py` + harness 并抽查错题。工程化再改：BackgroundTasks→Celery/ARQ、create_all→Alembic、纯向量→混合检索/rerank、扫描 PDF OCR、限流/RBAC/对象存储、Playwright E2E、Element Plus 按需引入。 |

> **答题小技巧**：第 9 问、第 11 问、第 12 问、第 17 问最能体现“不是只调 API”。每个回答都尽量落到一个具体函数名或文件名，再补一句边界。

---

## 10. 三分钟项目自述稿（+ 1 分钟版）

### 10.1 三分钟版（可直接背）

> 面试官您好，我想介绍 **Violet-RAG**。它是我独立做的一个 Agentic RAG 文档问答 Agent 全栈项目，定位不是“套壳聊天”，而是把文档上传、检索、Agent 决策、可信引用、流式输出和评测做成一条闭环。用户上传 PDF、Markdown 或 TXT 后，系统会解析切块、做 Embedding 存进 PostgreSQL/pgvector；提问时，Agent 会自己判断是否检索、检索什么、要不要读取某个片段全文，最后给出带 `[chunk:ID]` 引用的答案。
>
> 架构上，前端是 Vue 3 + TypeScript + Pinia + Element Plus 四个页面：登录、文档库、上传和聊天；请求经 Nginx 到 FastAPI；后端用 async SQLAlchemy 访问 pgvector，Redis 做会话缓存和上传幂等锁；核心 Agent 用 **LangChain + LangGraph**：`ChatOpenAI` 通过 `bind_tools` 绑定 `search_kb` 和 `read_chunk` 两个 `@tool`，`StateGraph` 显式编排 agent 和 tools 两个节点。
>
> 我最想讲三个设计。第一，**Agent 循环是可控的**：State 显式保存 messages、steps、max_steps、evidence、tool_traces；最多三步，到上限后换不带工具的模型，并追加“禁止再调用工具、只能基于已有证据回答”的收口指令，避免无限循环。每次工具调用都有 trace，包括参数、耗时、错误和结果摘要。
>
> 第二，**引用不是模型说可信就可信**：Prompt 要求每个事实标 `[chunk:ID]`，但后端 `build_citations` 会用本轮 evidence 做白名单，模型写出的 chunk_id 如果不在本轮真实检索结果里，就不会进入 citations；前端再把没有证据的编号标红划掉。证据不足时，Prompt 和收口指令都要求拒答。
>
> 第三，**这是全栈和评测一起做的**：上传支持 SHA-256 幂等，数据库唯一约束兜底，Redis 锁挡并发，Redis 挂了自动降级；JWT + Argon2 做鉴权；回答走 SSE，前端用 Fetch + ReadableStream 手解帧，支持停止生成、引用原文弹层和 Agent 轨迹。评测上我做了 60 题，40 道可答、20 道不可答，有 dry-run 数据校验、端到端 harness 和 LLM Judge。
>
> 目前已经实跑通过的是：后端 **27 项 pytest**、Python 编译检查、Vue 类型检查和生产构建、60 题 dry-run 且 40/40 可答题至少有一个证据词能在语料中溯源；但我也要诚实说明，当前机器没有 Docker 和真实模型 Key，所以真实 PostgreSQL 联调、真实 LLM 端到端问答和真实评测指标还没跑，我不会先编数字。下一步就是先把 compose 和模型自检跑通，生成真实报告，再根据错题优化检索或拒答。我的短板是生产化还在路上，比如 BackgroundTasks 要换任务队列、要加 Alembic 和混合检索；但这条链路的 Agent 控制、引用校验和全栈工程边界我是清楚的。

### 10.2 一分钟版

> 我独立做了一个 Agentic RAG 文档问答 Agent 全栈项目 Violet-RAG。用户上传文档后，我用 FastAPI 异步解析切块、Embedding 存 pgvector；问答核心是 LangChain + LangGraph 的显式 StateGraph，模型通过 Function Calling 自主调用 `search_kb` 和 `read_chunk`，最多三步，到上限强制无工具收口。最关键的可靠性设计是后端会按本轮 evidence 白名单校验模型输出的 `[chunk:ID]`，并支持证据不足拒答。前后端用 SSE 流式返回 token、Agent 轨迹和引用，前端是 Vue 3 四页面。评测我做了 60 题、40 可答/20 不可答，有 dry-run 和端到端 harness；目前 27 项后端 pytest、Vue 类型检查构建、40/40 数据溯源校验已通过，但真实 LLM 端到端和 Docker 真库联调还没在本机跑，等环境起来再生成真实指标，不先编数字。

**背诵结构**：一句话定位 → 一句架构 → 三个设计（可控 Agent 循环 / 引用白名单 / 全栈与评测）→ 可复现数字（27 pytest、60 题、40/40 dry-run）→ 一句诚实边界 → 一句短板与下一步。

---

## 11. 术语小词典

### 11.1 RAG 与 Agent

| 术语 | 一句话 |
|---|---|
| LLM / 大模型 | 根据上下文预测下一个 token 的模型 |
| token | 模型计长、计费和处理文本的基本单位 |
| 上下文窗口 | 模型一次最多能看到的 token 数 |
| RAG | 检索增强生成：先查资料，再把资料放进上下文让模型回答 |
| Agentic RAG | 把“要不要查、查什么、够不够、查几次”交给 Agent 循环的 RAG |
| Embedding | 把文本映射成稠密向量，语义相近的文本向量距离更近 |
| chunk | 从长文档切出来的文本片段 |
| chunk overlap | 相邻块之间重叠的字符数，减少边界语义丢失 |
| vector | 一组浮点数，表示文本在向量空间中的位置 |
| pgvector | PostgreSQL 的向量类型与相似度检索扩展 |
| 余弦相似度 / 余弦距离 | 方向越接近相似度越高；`distance = 1 - similarity`，距离越小越相似 |
| HNSW | 近似最近邻图索引，用少量召回精度换大规模检索速度 |
| top-k | 按相似度取前 k 个结果，本项目默认 5，限制 1～20 |
| 混合检索 / rerank | 关键词+向量混合召回 / 对候选再精排；本项目目前未实现，是后续方向 |
| OCR | 光学字符识别，本项目扫描版 PDF 目前只提示需 OCR |
| Function Calling | 模型输出结构化工具名和参数的协议 |
| tool_calls | assistant 消息里“我要调哪些工具”的清单 |
| tool_call_id | 工具调用与对应 ToolMessage 回执的配对 ID |
| ToolMessage | 工具执行结果回填给模型的消息角色 |
| ReAct | 想→做→看→再想的 Agent 循环范式 |
| LangChain | LLM 应用组件库：消息、模型、工具、Embedding 等统一接口 |
| LangGraph | 用有状态图编排 Agent 的库；本项目的 `StateGraph` 有 agent/tools 两节点 |
| StateGraph | LangGraph 的显式状态机；节点读写共享 State，条件边决定下一步 |
| reducer | 合并 State 更新的函数，如 `add_messages`、`operator.add`、`merge_evidence` |
| bind_tools | 把工具 JSON Schema 绑定给聊天模型，让模型能产出 `tool_calls` |
| `@tool` | 把普通函数注册成 LangChain 工具的装饰器 |
| evidence | 本轮工具实际返回并聚合的 chunk 证据列表 |
| trace | 一次工具调用的结构化执行记录：step、tool、args、耗时、摘要、错误 |
| chunk_id | chunks 表主键；回答中的 `[chunk:ID]` 指向它 |
| citation | 后端白名单校验后返回给前端的可信引用对象 |
| 引用白名单 | 只允许本轮 evidence 中存在的 chunk_id 进入 citations |
| LLM Judge | 用裁判提示词让 LLM 按 `correct/partial/incorrect` 判断答案 |
| dry-run | 只做离线数据校验，不调用真实模型/服务 |
| harness | 端到端评测驱动：注册、上传、等 ready、逐题 SSE 问答、汇总报告 |
| P50 / P95 | 分位数；P95 表示 95% 的样本不超过该值，用于看长尾延迟 |

### 11.2 后端、数据与部署

| 术语 | 一句话 |
|---|---|
| FastAPI | Python 异步 Web 框架，本项目提供 REST 与 SSE 接口 |
| 异步 / async / await | 单线程事件循环中等待 I/O 时切换任务，适合数据库、HTTP、流式输出 |
| SQLAlchemy async | SQLAlchemy 2.x 的异步 ORM / 查询层 |
| asyncpg | PostgreSQL 的异步 Python 驱动 |
| ORM | 用 Python 类映射数据库表；本项目有 users/documents/chunks/conversations/messages/agent_steps |
| PostgreSQL | 关系数据库；本项目存业务表与向量 |
| JSONB | PostgreSQL 的二进制 JSON 类型；本项目存 citations、trace args |
| Alembic | SQLAlchemy 的数据库迁移工具；本项目尚未使用，当前 `create_all` |
| Redis | 内存键值库；本项目做会话缓存与上传锁 |
| TTL | 键的过期时间；会话缓存 24h |
| `SET NX EX` | 只有 key 不存在才设置，并带过期秒数，用作分布式锁 |
| Lua compare-and-del | 只有锁 value 等于自己的 token 才删除，避免误删别人的锁 |
| 缓存降级 | Redis 异常时跳过缓存、回源数据库，不阻断主请求 |
| 幂等 | 同一请求重复执行结果一致；本项目同用户同 SHA-256 文件返回原文档 |
| SHA-256 | 内容哈希，用来判断上传文件是否相同 |
| BackgroundTasks | FastAPI 的进程内后台任务机制；本项目用于解析/Embedding，但不是持久队列 |
| Celery / ARQ | 独立任务队列方案，用于生产化的重试与恢复 |
| JWT | 带签名的登录令牌；本项目 HS256，`sub` 存 user_id，带 `exp` |
| Argon2 | 密码专用慢哈希；本项目用它保存密码哈希 |
| SSE | Server-Sent Events，服务端单向流式推送文本帧 |
| `text/event-stream` | SSE 的 Content-Type |
| `X-Accel-Buffering: no` | 告诉 Nginx 不要缓冲这个响应 |
| `proxy_buffering off` | Nginx 关闭代理缓冲，让 token 及时下发 |
| CORS | 浏览器跨域访问策略；本项目按 `CORS_ORIGINS` 白名单放行 |
| request_id / `X-Request-ID` | 请求关联 ID；日志、响应头和 SSE error 共用，便于排障 |
| Docker Compose | 用 YAML 编排多个容器；本项目 db/redis/app/web 四服务 |
| Nginx | 静态资源服务器 + 反向代理；本项目还负责 Vue history 回退与 SSE 配置 |
| healthcheck | 容器健康检查；本项目 `/health` 与 Nginx 首页都配置 |
| RBAC / 对象存储 | 基于角色的权限控制 / S3 等外部文件存储；本项目尚未实现，是生产化方向 |

### 11.3 前端与测试

| 术语 | 一句话 |
|---|---|
| Vue 3 | 前端框架；本项目四个页面与多个组件 |
| Vite | Vue 的开发服务器与生产构建工具 |
| TypeScript | JavaScript 加静态类型；本项目 `vue-tsc --noEmit` 检查 |
| Vue Router | 前端路由；本项目 `createWebHistory` + 登录守卫 |
| Pinia | Vue 状态管理；本项目存 token 与当前用户 |
| Element Plus | Vue 3 UI 组件库；本项目用了表单、弹层、消息等 |
| ReadableStream | 浏览器 Fetch 响应体提供的字节流接口 |
| TextDecoder | 把字节流增量解码成字符串；`{stream:true}` 处理多字节字符被拆包 |
| `\n\n` 帧边界 | SSE 一条事件以空行结束；前端按它切完整帧 |
| AbortController / AbortSignal | 取消 Fetch 请求；本项目“停止生成”用它 |
| `proxy_buffering` | Nginx 代理缓冲开关；SSE 必须关 |
| pytest | Python 测试框架；本项目 27 项离线测试 |
| pnpm | Node 包管理器；本项目 `typecheck` / `build` 脚本 |
| Playwright E2E | 浏览器端到端自动化；本项目尚未实现 |
| 依赖注入 | 从外部传入依赖；本项目测试替换 retriever / model，不连真库 |
| ScriptedChatModel / FakeRetriever | 测试替身：按脚本返回消息 / 内存检索结果 |
| 消融实验 | 拆掉某组件看指标变化；本项目目前未做真实消融，桌面项目做过 |

---

## 12. 答辩前自检清单

### A. 用仓库复核简历里的数字与状态

在 `D:\violet-rag` 根目录运行（Windows PowerShell）：

```powershell
Set-Location D:\violet-rag

# 提交次数（简历相关说明写 9）
git rev-list --count HEAD

# 选对本机 Python：有 .venv 就用它，否则用 python
$py = if (Test-Path .\.venv\Scripts\python.exe) { '.\.venv\Scripts\python.exe' } else { 'python' }

# 语法、后端 27 项测试、评测 dry-run
& $py -m compileall -q backend\app eval
& $py -m pytest -c backend\pyproject.toml -q backend\tests
& $py -m eval.harness --dry-run
Get-Content .\eval\reports\latest.md

# 前端类型检查与生产构建（构建输出会看到 1660 modules 与 chunk 警告）
Set-Location .\frontend
pnpm typecheck
pnpm build
```

**真实环境联调与真实评测（当前本机未跑，必须另行完成）**：

```powershell
Set-Location D:\violet-rag

# 先把 .env.example 复制为 .env，填 CHAT_* / EMBED_*；EMBED_DIMENSION 与模型一致
# 不要把真实 Key 提交到 Git 或贴进聊天

docker compose up -d --build
docker compose ps

# 不启动 Docker 也能先测模型接口：Embedding 维度、Chat、Function Calling
& $py .\scripts\check_models.py

# 服务起来后生成真实端到端评测报告（会刷新 latest.md / latest.jsonl）
& $py -m eval.harness --base-url http://127.0.0.1:8000
Get-Content .\eval\reports\latest.md
```

再次强调：`--dry-run` 的 60/40/20、40/40 只是**数据校验**；只有 `--base-url` 跑完，才有资格在简历里写引用命中率、Judge 正确率、拒答率、P50/P95 等模型效果数字。

### B. 能不看稿讲清这些（每题 30 秒内）

- [ ] 普通 RAG 与 Agentic RAG 的区别
- [ ] LangGraph 的两个节点、条件边、结束条件
- [ ] `AgentState` 五个字段及各自 reducer / 作用
- [ ] 为什么 `max_steps` 到上限要“换无工具模型 + 强制收口”，而不是只 raise
- [ ] `search_kb` 与 `read_chunk` 的分工，及工具失败如何回填 `ToolMessage`
- [ ] 为什么 `tool_call_id` 必须配对
- [ ] 引用白名单 `build_citations` 的步骤；前端无效引用怎么显示
- [ ] 拒答的两层保证（Prompt + 流程收口），以及评测里的 20 道不可答题
- [ ] 用户隔离为什么靠 SQL 条件而不是前端隐藏
- [ ] 上传幂等三层：SHA-256、Redis 锁、数据库唯一约束；Redis 挂了怎么降级
- [ ] 切块参数、中文分隔符、PDF 页码、GB18030 回退、扫描版 PDF 的限制
- [ ] Embedding 维度校验与兼容端点 `check_embedding_ctx_length=False`
- [ ] pgvector 的 `cosine_distance`、score 换算、HNSW 近似性
- [ ] 为什么不用 EventSource；Fetch + ReadableStream 如何增量解 UTF-8 和分帧
- [ ] AbortController 停止生成的实际边界（传输取消，不是跨请求事务回滚）
- [ ] Nginx 为什么要关 `proxy_buffering`、延长超时、history 回退
- [ ] Redis 历史为什么只放纯文本，不放历史 `tool_calls / ToolMessage`
- [ ] 60 题结构与 dry-run vs 端到端 harness 的区别
- [ ] 当前真实验收边界：27 pytest / typecheck / build / dry-run 通过；Docker、真库、真实 LLM E2E 未跑
- [ ] 三个最优先改进：真环境联调与真实评测、持久化任务队列、Alembic / 混合检索 / OCR / 限流 RBAC / Playwright

### C. 不要说的三句话

- **“真实评测准确率 XX%，首字延迟 XX ms。”**——当前没有跑真实 E2E，任何这类数字都是编造；只能说“评测体系和 dry-run 已完成，真实指标待环境就绪后生成”。
- **“已经 Docker 部署上线 / 真库端到端跑通了。”**——当前机器没有 Docker，真实 PostgreSQL/pgvector、Redis、LLM 问答未实跑；要明确区分“文件已写好、静态核对过”和“运行已通过”。
- **“这个项目全部从零自研。”**——LangChain、LangGraph、pgvector、Redis、Vue、Element Plus、Nginx 都是现成组件；你负责的是架构边界、Agent 状态机与工具、引用白名单、上传幂等/降级、SSE/Vue 交互、测试与评测。AI 编程工具可以用于辅助，但设计与取舍、验证与口径要自己负责。

---

**最后一句**：这份精讲的底线是“简历上每个字都能落到代码或命令上；没跑过的数字绝不写，没验证过的状态绝不吹”。把第 12 章的命令实际跑一遍，再按第 10 章各讲三遍，基本就准备好了。
