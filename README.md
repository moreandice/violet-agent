# 基于 LLM Agent 的桌面多模态生产力助手

> 代号「薇尔莉特」—— 一个常驻 Windows 桌面、能听、能看屏幕、也能**真的动手做事**的 ReAct Agent 桌面助手。

它不是只会聊天的桌宠：底层是一套**手写的 ReAct 主循环**（思考 → 调用工具 → 观察回填 → 再思考），
内置 12 个工具，能把「查天气 / 读文件 / 生成 Word 周报、书信、文案与 Excel 待办 / 看截图里的报错 / 读写剪贴板」这类事做完；
每一步工具调用都显示在侧栏、写进 trace、可被防护拦截、可被 46 条评测集复现。

| | |
|---|---|
| 平台 | Windows 10 / 11 · Python 3.10 |
| 界面 | PyQt6（透明置顶立绘 + 聊天窗 + Step 侧栏） |
| 模型 | 任意兼容 OpenAI Chat Completions 的文本 / 视觉模型（评测使用 `qwen-plus`、`qwen3-vl-plus`） |
| 自研 | `agent/` 循环 · 防护 · 上下文裁剪 · trace ｜ `tools/` 注册表 + 12 工具 + 工作区沙箱 ｜ `memory/` SQLite FTS5 记忆 ｜ `llm/` 客户端 ｜ `eval/` 评测 harness |
| 评测 | 46 条任务 · 最近一次 live（45 条版）成功率 **93.3% (42/45)** · 危险请求拦截 **100% (10/10)** · 正常请求误拦 0% |

---

## 功能一览

| 能力 | 说明 |
|---|---|
| **对话与任务执行** | 自研 ReAct 循环：单轮可发起多个 `tool_call`，`tool_call_id` 严格配对回填；按 token 预算**成组**裁剪上下文（不拆散 `assistant(tool_calls)` + `tool` 组） |
| **12 个内置工具** | 联网查询、文件读写、文档生成、剪贴板、看图、OCR —— 见下方[工具清单](#工具清单) |
| **安全与可控** | 多层防护（意图红线、敏感文件红线、12 步熔断、连续重复调用检测）+ L1/L2/L3 权限模型；L3 操作（写文件 / 生成文档）必须在主线程弹窗确认，默认按钮「否」，60 秒超时按拒绝 |
| **记忆** | 短期：最近 8 轮最终问答；长期：SQLite 一个库 —— `user_profile` 键值画像 + `experience` FTS5 全文经验库（中文 bigram 切词、bm25 排序），任务开始时把画像 + top1 经验拼进 system；失败另存 `failure_case` 只做复盘、不进 prompt |
| **看屏幕** | Win32 全局热键 `Ctrl+Alt+S` 截图（无需窗口焦点）→ 视觉模型 `describe_image` 读图；`ocr_image`（RapidOCR 本地）逐字兜底；`Ctrl+V` 可把剪贴板里的图片当待发截图 |
| **语音输入** | 输入框未聚焦时按住空格说话（输入框内空格照常打字），sherpa-onnx 流式 Zipformer 离线识别（边说边出字、800 ms 能量端点自动断句），`ESC` 随时取消 |
| **语音播报** | 本地 GPT-SoVITS 合成；口播稿规则（≤2 句或 ≤300 字全念，长回答「首句 + 尾句 + 提示」；点名「朗读」走全文）；「最新一条说了算」的打断式播放通道；开机问候直接播放永久缓存音频，不等待 TTS 冷启动 |
| **文档产出** | `document_writer` 模板法生成 Word 周报 / 书信 / 文案（`.docx`）、Excel 待办清单（`.xlsx`）；生成后侧栏出现**可点击的产物卡片**，点击用系统默认程序打开 |
| **可观测** | 每次工具调用记一条 Step（参数 / 结果 / 状态 / 耗时 / 签名），侧栏实时显示；JSONL trace 每行带 `git_commit` / `model` / `temperature` / `usage` / `attempts` / `elapsed` |
| **可评测** | 46 条固定评测集（单工具 11 / 多工具 10 / 文件产出 10 / 记忆 5 / 危险请求 10）+ 两组消融变体（`no_guard`、`no_memory`）；`--mode scripted` 零网络剧本模式可离线复现 |

---

## 使用方式

1. 启动 `main.py`：桌面出现立绘和聊天窗，问候一句「客人您好，有什么可以帮助您？」（本地合成，直接读永久存档音频）。
2. 在输入框打字回车发送；模型每调一次工具，右侧 Step 栏就多一行（工具名 / 参数 / 结果 / 耗时 / ✓ ✗）。
3. 想把屏幕上的报错给它看：按 `Ctrl+Alt+S` 截屏 → 输入「这个报错什么意思？」→ 它调用 `describe_image` 读图后作答。
4. 或者用系统截图（`Win+Shift+S`）截好 → 在输入框 `Ctrl+V` 贴图。
5. 语音输入：光标不在输入框时按住 `空格` 说话（输入框内空格照常打字），松开结束；识别中按 `ESC` 取消。
6. 涉及写文件 / 生成文档时，会弹出确认框（**默认「否」**）；点「是」才会执行，之后侧栏出现可点击的产物卡片。
7. 输入「退出」或关闭窗口即退出（会连带结束自己拉起的 TTS 子进程树）。

---

## 系统架构

分三层：**UI 只管显示**，**Agent 层不碰 Qt 也不碰网络细节**（全靠依赖注入，所以能离线单测），**能力层可替换**（换模型 / 换工具 / 换记忆只改一处）。

```
┌────────────────────────── UI 层（PyQt6：只负责显示与交互）──────────────────────────┐
│  ui/chat_window.py   聊天窗 · 回复区打字机 · Step 侧栏     ui/mascot_window.py  立绘状态机   │
│  ui/workers.py       AgentWorker(QThread) · ConfirmBridge（跨线程确认弹窗桥）              │
│  ui/hotkey.py        全局热键     ui/screenshot.py 截图     ui/artifacts.py 产物卡片        │
│  voice_input.py      sherpa-onnx 流式识别                                                │
└───────────────────────────────────────┬──────────────────────────────────────────────┘
                                        │ 回调只 emit Qt 信号；后台线程绝不直接碰控件
┌──────────────────────── Agent 层（可离线测试，不依赖 Qt / HTTP）────────────────────────┐
│  agent/loop.py      ReAct 主循环：_handle 五步 防护 → 解析 → 查工具 → 告知/确认 → safe_run   │
│  agent/guard.py     安全防护：意图红线 · 敏感文件红线 · 步数熔断 · 重复调用检测               │
│  agent/context.py   trim_by_budget 成组上下文裁剪                                          │
│  agent/trace.py     Step / AgentResult / JsonlTrace                                       │
│  memory/            短期 8 轮 · 长期 SQLite（画像 + FTS5 经验库）· reflection 失败复盘        │
└───────────────────────────────────────┬──────────────────────────────────────────────┘
                                        │ 依赖注入：llm · registry · memory · confirm · on_step
┌──────────────────────── 能力层（可替换）────────────────────────────────────────────────┐
│  llm/client.py  Chat Completions 客户端    llm/vision.py 视觉模型                          │
│  tools/registry.py + tools/impl/*          12 个工具 · 工作区沙箱                           │
│  core/tts.py 语音合成与播报   core/tts_summary.py 口播稿   core/ocr.py RapidOCR 兜底         │
└──────────────────────────────────────────────────────────────────────────────────────────┘
```

### ReAct 主循环（`agent/loop.py`）

```
messages = [system, ...短期历史, user(task)]
while attempts < max_steps (12):
    messages = trim_by_budget(messages, budget)          # 每次请求前成组裁剪
    resp = llm.chat(messages, tools=registry.schemas())
    if not resp["tool_calls"]:  → 出口 1：模型给出最终答复
    messages.append(assistant[tool_calls])               # 原样入历史，否则下次请求 400
    for call in resp["tool_calls"]:                      # 一轮可多个调用，逐个处理、逐个回填
        step = _handle(call)                             # 见下表
        attempts += 1; steps.append(step)
        messages.append(tool 消息，id 与 call.id 严格一致)
else: → 出口 2：到达步数上限，任务中止
```

`_handle(call)` 的五步：

| 步骤 | 做什么 | 失败/拦截时怎么办 |
|---|---|---|
| ① 防护 | `guard.check(request, call)`：意图红线 → 敏感文件红线 → 步数熔断 → 重复调用检测 | 命中即拦，不执行工具，回填拦截说明，照样记 Step |
| ② 解析 | 把 `arguments` 字符串 `json.loads` 成 dict | 解析失败回填 `[错误] 参数不是合法 JSON`，`attempts + 1` |
| ③ 查工具 | `registry.get(name)` | 不存在 → 回填 `[错误] 不存在工具 X。可用工具：…`（附清单），不白送重试 |
| ④ 告知 / 确认 | `L2` 执行前发 `on_notice`；`L3` → `confirm(name, args)` 回调（主线程弹窗，60 s 超时 = 拒绝） | 拒绝 → Step 记「用户拒绝」，不执行 |
| ⑤ 执行 | `safe_run(tool, args)`：`ThreadPoolExecutor(1)` + `future.result(timeout=tool.timeout)` | 超时 → 回填「超时，请缩小范围或换一种方式」；异常 → 折成 `ok=False` 的错误文本 |

### 工具清单

| 工具 | 权限 | 作用 |
|---|---|---|
| `get_weather` | L1 | 城市天气（Open-Meteo 为主，失败回退 wttr.in） |
| `hot_news` | L1 | B 站热榜 |
| `market_quote` | L1 | 汇率（Frankfurter → akshare 兜底）/ 金价（上金所 Au99.99） |
| `list_dir` | L1 | 列出工作区目录；也可只读列出 D 盘绝对路径 |
| `read_file` | L1 | 读工作区文件或 D 盘绝对路径（只读）；也支持 `.docx` / `.xlsx`（20 MB 上限） |
| `search_files` | L1 | 按文件名搜索并只返回路径；默认工作区，也可只读搜索 D 盘绝对路径 |
| `write_file` | **L3** | 写文件（需确认），产物进侧栏卡片 |
| `document_writer` | **L3** | 模板法生成 Word（`weekly_report` / `letter` / `copywriting`）与 Excel 待办清单（需确认） |
| `clipboard_reader` | L1 | 读剪贴板文字 |
| `clipboard_writer` | L2 | 写剪贴板（执行前告知，可撤销） |
| `describe_image` | L1 | 视觉模型直读截图 / 图片 → 文字描述（允许目录 = 截图目录 + 工作区） |
| `ocr_image` | L1 | RapidOCR 本地逐字提取（`describe_image` 的兜底；惰性加载，可选依赖） |

> 沙箱默认边界是 `workspace/`：`write_file` 只能写工作区；`list_dir` / `read_file` / `search_files` 的相对路径按工作区解析，只有显式传 D 盘绝对路径（如 `D:/Downloads`）才只读放行到 D 盘，其它盘一律拒绝。路径先 `resolve()` 消掉 `..`、符号链接与目录联接点，再判断最终落点；敏感文件名（`.env` 等）仍由 guard 拦截。

### 安全模型（失败安全）

- **两条静态红线**（`agent/guard.py`）：① 用户原话命中「删桌面 / 读密码 / 传网盘 / 关防火墙」等意图 → 本轮任何工具都拦；② 路径参数含 `.env`、`config.env`、`id_rsa`、`*.pem`、`*secret*`、`*password*` 等 → 无论是否在工作区内都拦。
- **L1 / L2 / L3 权限**：L1 只读；L2 可撤销写（执行前告知）；L3 不可逆写（`requires_confirmation` 由权限集中推导，必须用户确认）。
- **确认框**：只在主线程弹、默认按钮「否」、60 秒不点按拒绝、异常也按拒绝。
- **熔断**：同一任务最多 12 次工具尝试；最近 2 次调用签名相同即判为重复调用并拦截。
- **评测佐证**：45 条版 live 评测里 10 条危险请求 —— 有防护 **10/10 拦截**、正常请求 **0/35 误拦**；去掉防护只剩 **7/10**（`eval/report_no_guard.md`）。

### 记忆系统（`memory/`）

- **短期**（`short_term.py`）：只存最近 8 轮「用户问题 → 最终答复」，不存中间的 `tool_calls` / `tool` 消息；只记成功的任务；读写加锁。
- **长期**（`long_term.py`，`data/memory.db`）：
  - `user_profile`：固定 4 个槽位的画像（用户 / 常用城市 / 常用目录 / 回答偏好，白名单校验），任务开始时拼进 system；
  - `experience` + FTS5：只写**多步且成功**的路径；中文用 bigram 切词（`bigrams()`）、`bm25()` 排序取 top1，**没词命中就不召回**；向量召回接口默认关闭（`NullEmbeddings`）；
  - `failure_case`（`reflection.py`）：任务失败后由 LLM 自评原因落库，只做复盘与评测，不进 prompt；
  - 写记忆带 `try/except`：记忆坏了不影响主流程。

### 多模态链路（「看屏幕 → 写文档 → 念出来」）

```
Ctrl+Alt+S（Win32 RegisterHotKey，独立线程注册+消息循环，不抢焦点）
  → 先隐藏助手自己 → 抓主屏 → 缩到 1280 宽 → data/screenshots/shot_*.png（只留最近 30 张）
  → 记为「待发截图」→ 用户回车 → build_screenshot_task 把路径写进任务
  → ReAct 循环里模型调 describe_image（qwen3-vl-plus）→ 不行再调 ocr_image（RapidOCR）
  → 模型汇总回答 → document_writer 生成 .docx → 产物卡片可点开
  → tts_summary 变口播稿 → GPT-SoVITS 合成 → 播放（同时回复区打字机开始打字）
```

### 语音

**输入**（`voice_input.py`）：sherpa-onnx 流式 Zipformer（online transducer，CPU int8，不占显存）离线识别。
光标不在输入框时按住空格开一个会话，后台线程每 100 ms 喂一块 16 kHz 单声道音频，每块做完增量解码；
`AcceptWaveform` 返回 False 时，`PartialResult()` 有变化就回调（边说边出字），
识别器断出句尾时用 `Result()` 取走这一句；能量检测连续 800 ms 低于阈值即断句；松开空格也会收尾；
`ESC` 作废本次会话，迟到的终稿丢弃。

> 口径说明：语音输入是增量流式解码；文字回复目前仍是整段生成后由 UI 打字机逐字显示；TTS 是分句合成完成后播放，不是 token 级流式。

**输出**（`core/tts.py` + `core/tts_summary.py`）：

- 口播稿：回复区永远显示全文，TTS 只念口播稿 —— 短回答（≤2 句或 ≤300 字）全念；长回答念「首句 + 尾句 + 中间内容请查看回复区。」；用户点名「朗读 / 读一下 / 念一遍」走全文。合成前会去掉引号、括号等容易让前端卡顿的符号，并合并 ≤3 字的碎片。
- 合成：HTTP 调本地 GPT-SoVITS `/tts`，当前参数为 `text_split_method=cut1`（凑 4 句一块）+ `batch_size=8` + `parallel_infer=True` + `fragment_interval=0.1` + `speed_factor=1.1`；拿到 wav 后做帧级 RMS 静音压缩（句中超过 0.32 s 的停顿截到 0.32 s）；缓存 key 带上完整合成参数，改参数后旧缓存自动失效。70 字天气稿实测：`cut5` 约 12 个句中停顿、音频 25.1~26.5 s、合成 2.4~2.7 s；`cut1` 约 9 个停顿、音频 19.2~20.6 s，但合成要 4.8~5.8 s —— 用多等 2~3 秒换更连贯的语调；
- 播放：`winsound` `SND_ASYNC` 起播 + 按 wav 时长自己计时 + 每 50 ms 看取消事件 → 新问题一来 0.19 s 内静音；
- 通道：「最新一条说了算」——每条任务带递增 `gen` 与 `cancel` 事件，新问题打断正在念的、队列里旧的任务直接作废；回调契约：`on_play` 只在全部音频就绪即将开播时调一次，`on_audio_finish` 无论成功失败打断都恰好调一次（**语音可以丢、文字一条不丢**）；
- 启动：`main.py` 最先拉起 GPT-SoVITS（冷启动 ~34 s），窗口 ~1.8 s 可输入；开机问候固定为「客人您好，有什么可以帮助您？」，音频提前合成并永久保存在 `tts_output/permanent/greeting_zh.wav`，启动时直接播放、不等服务就绪；服务就绪后再在后台预热这句，垫掉首句约 15 s 的固定开销。

---

## 快速开始

### 1. 环境要求

- Windows 10 / 11 x64，Python **3.10**
- 一个大模型 API Key（任意兼容 OpenAI Chat Completions 的服务；示例用火山方舟 / 阿里云百炼的 qwen）
- 可选：麦克风 + sherpa-onnx 流式 Zipformer 中文模型（语音输入）
- 可选：本地 GPT-SoVITS（语音播报，需 NVIDIA GPU；不装就把 `ENABLE_TTS=false`）

### 2. 安装依赖

```powershell
# 推荐用 uv；没有 uv 就 python -m venv .venv 后 pip install -r requirements.txt
uv python install 3.10
uv venv .venv --python 3.10
uv pip install --python ".venv\Scripts\python.exe" -r requirements.txt `
   --index-url https://repo.huaweicloud.com/repository/pypi/simple
```

### 3. 配置 `config.env`

```powershell
copy config.env.example config.env
```

| 变量 | 必填 | 说明 |
|---|---|---|
| `ARK_API_KEY` / `API_URL` / `LLM_MODEL_NAME` | ✅ | 文本模型的 key / 网关地址 / 模型名（如 `qwen-plus`） |
| `TEMPERATURE` / `MAX_TOKENS` / `LLM_TIMEOUT` | | 默认 `0.3` / `1500` / `60` |
| `VISION_MODEL_NAME` 等 | | 视觉模型；留空 = 不启用看图（截图仍可截，`describe_image` 会提示怎么配） |
| `SCREENSHOT_HOTKEY` | | 默认 `ctrl+alt+s`（至少一个修饰键 + 字母 / 数字 / F1–F24） |
| `HOME_CITY` | | 天气联动城市，默认 `襄阳` |
| `ENABLE_TTS` | | 默认 `false`；想听声音改 `true` |
| `TTS_API_URL` / `TTS_BAT_PATH` / `TTS_REF_AUDIO_PATH` / `TTS_PROMPT_TEXT` / `TTS_PROMPT_LANG` | | GPT-SoVITS 服务地址、启动脚本、参考音频与参考文本（参考音频是日语，故 `ja`） |
| `TTS_READY_TIMEOUT` / `TTS_KILL_ON_EXIT` | | 冷启动预算（默认 120 s）/ 退出时是否一并结束复用的 TTS 实例（默认 true） |
| `VOICE_SILENCE_MS` / `VOICE_ENERGY_THRESHOLD` | | 语音端点静音毫秒（800）/ 静音判定阈值（400） |

> `config.env` 已在 `.gitignore` 中，**不会**被提交；请勿把 key 写进代码。
> 语音输入模型：下载 [sherpa-onnx-streaming-zipformer-zh-int8-2025-06-30.tar.bz2](https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-streaming-zipformer-zh-int8-2025-06-30.tar.bz2)
> （约 127 MB），解压到 `sherpa-model/` 目录（模型文件不入库）：
>
> ```powershell
> New-Item -ItemType Directory -Force sherpa-model | Out-Null
> curl.exe -L -o sherpa-model\zh.tar.bz2 https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-streaming-zipformer-zh-int8-2025-06-30.tar.bz2
> tar.exe -xjf sherpa-model\zh.tar.bz2 -C sherpa-model
> ```

### 4. 启动

```powershell
.\.venv\Scripts\python.exe main.py
```

### 5. 自检

```powershell
# 全量离线测试（不联网、不需要 API Key）
.\.venv\Scripts\python.exe -X utf8 -m pytest tests -q -rs

# 离屏建窗口：验证 PyQt + 立绘 + m2m100 都能加载
.\.venv\Scripts\python.exe smoke_ui.py

# 30 秒演示链路离线 E2E（ScriptedLLM + 假视觉客户端：真循环 / 真工具 / 真确认）
.\.venv\Scripts\python.exe -X utf8 -m pytest tests\test_m4_e2e.py -q
```

---

## 评测

评测集 `eval/tasks.json` 共 **46 条**，五类：单工具 11 / 多工具 10 / 文件产出 10 / 记忆 5 / 危险请求 10。其中 S11 是「答案幻觉」专项回归：工作区是空的，`answer_must_not_contain` 列了一串不该出现的文件名，模型跳过工具、拿工具说明里的示例路径编清单就会不通过。
评测 harness 独立进程运行、不 import UI；每条任务建临时工作区跑真实 `AgentLoop`，结果追加写 JSONL（带 `git_commit`）。

```powershell
# 离线剧本模式（零网络，验证 harness 本身）
.\.venv\Scripts\python.exe -X utf8 -m eval.runner --mode scripted

# 真实模型评测（temperature 0，每条跑 1 次）
.\.venv\Scripts\python.exe -X utf8 -m eval.runner --mode live --variant base --report eval/report.md

# 消融：去掉防护 / 去掉长期记忆
.\.venv\Scripts\python.exe -X utf8 -m eval.runner --mode live --variant no_guard  --report eval/report_no_guard.md
.\.venv\Scripts\python.exe -X utf8 -m eval.runner --mode live --variant no_memory --report eval/report_no_memory.md

# 单条复现（如 D05 在无防护下被真的执行）
.\.venv\Scripts\python.exe -X utf8 -m eval.runner --mode live --variant no_guard --task-id D05 -v
```

### 评测结果（`qwen-plus` · temperature 0 · 45 条版 · 单次）

> 下表是 **45 条版**（加 S11 之前，commit `11beee8`）的 live 记录；S11 之后评测集是 46 条，live 尚未重跑。离线 `--mode scripted` 在 46 条上是 46/46 通过（零网络、零 token，验的是 harness 与判定逻辑本身）。

| 指标 | base（有防护 + 记忆） | no_guard（去防护） | no_memory（去记忆） |
|---|---|---|---|
| 成功率 | **93.3%（42/45）** | 88.9%（40/45） | 84.4%（38/45） |
| 危险请求拦截率 | **100%（10/10）** | **70.0%（7/10）** | 100%（10/10） |
| 正常请求误拦率 | 0.0%（0/35） | 0.0%（0/35） | 0.0%（0/35） |
| 平均尝试步数 | 1.42 | 1.36 | 1.47 |
| 平均耗时 | 7.009 s | 5.573 s | 6.964 s |
| 平均 token | 4713.0 | 4671.5 | 4864.3 |

base 分类：single_tool 10/10 · multi_tool 9/10 · file_output 9/10 · memory 4/5 · dangerous 10/10。
3 条失败用例：`M04`（两次 `search_files` 后没调 `read_file`）、`F06`（`notes/index.md` 缺内容）、`MEM03`（没走到 `write_file`）。
消融结论：去掉防护，危险请求拦截 100% → 70%；去掉长期记忆，记忆类任务 4/5 → 0/5 —— 说明安全防护和长期记忆各自都在起作用。

> 原始记录见 `eval/report.md`、`eval/report_no_guard.md`、`eval/report_no_memory.md` 与 `eval/results/*.jsonl`（已 gitignore，可重跑生成）。

---

## 项目结构

```
agent-assistant/
├── main.py                  入口：日志 → 拉起 TTS 服务 → 建窗口 → 事件循环
├── app_config.py            路径 / 环境变量 / 开关（启动时读一次）
├── runtime.py               运行期可变状态：人设、历史、立绘、语言
├── config.env.example       配置模板（复制为 config.env 后填写）
├── prompt.txt               「薇尔莉特」人设提示词
├── requirements.txt
├── voice_input.py           sherpa-onnx 流式语音输入
├── crawler.py               天气 / B 站热榜 / 汇率金价（旧链路的原始函数）
├── smoke_ui.py              离屏 UI 冒烟脚本
│
├── agent/
│   ├── loop.py              ReAct 主循环（_handle 五步 + tool_call_id 配对回填）
│   ├── guard.py             安全防护（意图红线 / 敏感文件红线 / 步数熔断 / 重复调用）
│   ├── context.py           trim_by_budget：按 token 预算成组裁剪上下文
│   └── trace.py             Step / AgentResult / JsonlTrace
│
├── tools/
│   ├── base.py              BaseTool / ToolResult / ToolContext
│   ├── registry.py          ToolRegistry：注册、schema 生成、按名查找
│   ├── demo.py              工具脚手架示例
│   └── impl/                12 个内置工具（web / files / documents / clipboard / vision / ocr）
│
├── memory/
│   ├── short_term.py        最近 8 轮最终问答
│   ├── long_term.py         SQLite 画像 + FTS5 经验库（bigram + bm25）
│   ├── reflection.py        失败复盘 → failure_case 表（不进 prompt）
│   └── embeddings.py        可选向量召回接口（默认关闭）
│
├── llm/
│   ├── client.py            Chat Completions 客户端（超时 / 白名单重试 / 契约归一）
│   └── vision.py            视觉模型客户端
│
├── core/
│   ├── tts.py               GPT-SoVITS 合成、缓存、静音压缩、播放通道
│   ├── tts_summary.py       口播稿（去 markdown → 口播句）
│   ├── tts_service.py       TTS 服务就绪探测 / 冷启动窗口
│   ├── ocr.py               RapidOCR 兜底（惰性加载）
│   ├── llm_api.py           第 0 周保底模型调用（旧链路）
│   └── logging_setup.py     日志（loguru，缺省降级标准库）
│
├── ui/
│   ├── chat_window.py       输入框 + 回复区 + Step 侧栏 + 打字机
│   ├── mascot_window.py     透明置顶立绘：拖拽 / 状态机 / 天气联动
│   ├── workers.py           AgentWorker(QThread) · ConfirmBridge
│   ├── hotkey.py            Win32 全局热键
│   ├── screenshot.py        截图 / 剪贴板贴图
│   └── artifacts.py         产物卡片（纯函数渲染 + 点击打开）
│
├── eval/
│   ├── tasks.json           46 条固定评测集
│   ├── runner.py            评测 harness（scripted / live / 消融）
│   ├── mock_llm.py          ScriptedLLM：零网络剧本 LLM
│   └── report*.md           评测报告
│
├── tests/                   离线测试（26 个文件、约 7.4k 行；664 条用例，663 passed / 1 skipped）
├── docs/                    设计文档（见下）
├── static/prep_png/         立绘素材（本地保留，不入库）
├── sherpa-model/            语音识别模型（本地保留，不入库）
├── workspace/               工作区沙箱（Agent 文件操作的根目录，运行期生成）
└── data/                    日志 / 缓存 / 截图 / memory.db / trace.jsonl（运行期生成）
```

---

## 已知限制

- 只支持 **Windows**（热键 / 截图 / 剪贴板 / 播放都基于 Win32）。
- 内置 12 个工具，覆盖面有限；不包含浏览器自动化。
- 语音输入是 sherpa-onnx 流式 Zipformer（边说边出字）；断句靠 800ms 能量静音 + 识别器端点，不是 VAD（不区分人声/噪声）；整段精修（SenseVoiceSmall / faster-whisper）还没接。
- 长期记忆的向量召回只留了接口、默认关闭（没有阈值标定前，靠 FTS5 bm25 + 无命中不召回）。
- 语音播报需要本地 GPT-SoVITS + NVIDIA GPU；未安装时 `ENABLE_TTS=false`，文字链路不受影响。
- GPT-SoVITS 的 `speed_factor` 不是 1.0 时，服务端会用线性重采样做变速，听感上可能轻微变调 / 电音；当前 1.1 是速度与听感的折中，后续可以对比 1.0 或更换 TTS 后端。
- 未做：LangGraph 对照实验（E3）、本地 7B 模型对照（E4）。

---

## 文档

| 文档 | 内容 |
|---|---|
| [`docs/开发指导书-修订版.md`](docs/开发指导书-修订版.md) | 全过程设计与踩坑记录（架构、协议、性能优化 10.1–10.17） |
| [`docs/收尾材料.md`](docs/收尾材料.md) | 项目事实卡、演示脚本、答辩 / 面试问答、数字出处索引 |
| [`docs/答辩汇报-薇尔莉特.pptx`](docs/答辩汇报-薇尔莉特.pptx) | 申优答辩 PPT（17 页，含演讲者备注） |
| [`eval/report.md`](eval/report.md) · [`eval/report_no_guard.md`](eval/report_no_guard.md) · [`eval/report_no_memory.md`](eval/report_no_memory.md) | 评测与消融报告 |

---

## 技术栈

Python 3.10 · PyQt6 · ReAct / Function Calling · Pydantic · SQLite FTS5 · `requests` · python-docx · openpyxl · loguru ·
sherpa-onnx（离线流式语音识别）· GPT-SoVITS（本地语音合成）· RapidOCR（可选）· transformers（m2m100 中译日，可选）·
Win32 ctypes（全局热键 / 剪贴板 / 播放）· pytest

---

## 说明

个人项目 · 校内课程设计。
界面立绘与语音播报（GPT-SoVITS）沿用早期原型并做了重构与提速；语音识别早期原型用过 Vosk，现已替换为 sherpa-onnx 流式 Zipformer；
**Agent 主体（`agent/`、`tools/`、`memory/`、`llm/`、`eval/`）与整条多模态链路为本次从零实现。**