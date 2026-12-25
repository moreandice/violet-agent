# agent-assistant

> 基于 LLM Agent 的桌面多模态生产力助手 —— **第 0 周骨架**
> 智科 24-1 · 来越

这个仓库是从旧项目 `D:\violet` 迁移出来的新工程。第 0 周只做一件事：**保住"能启动"，其余全部留空**。
Agent 循环、工具系统、记忆、评测都还没有实现，包是空的，等你按周往里写。

---

## 一、这一周到底做了什么

| 动作 | 说明 |
|---|---|
| 迁移窗口 | `main.py` 460 行拆成 `main.py` + `ui/` 三个模块，交互逻辑一行没改 |
| 隔离状态 | 原来的模块级全局变量（`is_sick` / `history` / `IMG_*` / `tts_lang` / `paused`）集中到 `runtime.py` |
| 收拢配置 | 所有路径与开关收进 `app_config.py`，不再出现 `open("prompt.txt")` 这种依赖工作目录的写法 |
| 接日志 | `core/logging_setup.py`，loguru 写 `data/logs/app_YYYYMMDD.log`，没装 loguru 时自动降级到标准库 |
| 调参数 | `MAX_TOKENS` 150 → **1500**，`TEMPERATURE` 0.7 → **0.3**（原因见下） |
| 建空包 | `agent/ tools/ memory/ llm/ eval/` 五个空壳，只放 docstring 说明将来放什么 |

### 为什么改这两个参数

- `MAX_TOKENS=150`：豆包这代模型一个汉字约 1–1.5 token，150 token 大约 100 来字，
  稍长一点的回答会被**硬截断在半句话上**。旧项目里"说到一半没了"就是这个原因。
- `TEMPERATURE=0.7`：第 5 周要跑评测（成功率 / 平均步数），温度不为 0 时同一个任务两次结果可能不同，
  数字没法对比。0.3 是"人设还活、但输出稳定"的折中。

### 顺手修掉的三个老问题

1. `crawler.search()` 在 `llm()` 里被调了**两次**（先判断 `startswith` 再取值），网络请求和 3 秒限速全翻倍。
2. 下雨天 `check_weather` 里 `sick_text` 只在小分支里赋值却在外面使用，天气连续两轮都是雨天会抛 `NameError`。
3. `config.env` 里 `TTS_BAT_PATH` 写死在绝对路径且无条件 `Popen`，现在加了 `ENABLE_TTS` 开关和存在性检查。

---

## 二、目录结构

```
agent-assistant/
├── main.py                 入口：日志 → 拉起 TTS 服务 → 建窗口 → 事件循环
├── app_config.py           路径 / 环境变量 / 开关（只读，启动时读一次）
├── runtime.py              运行期可变状态：人设、历史、立绘、语言
├── config.env              本地配置（已 gitignore，含你的 ARK key）
├── config.env.example      模板
├── prompt.txt              薇尔莉特人设（原样搬过来）
├── requirements.txt
├── crawler.py              天气 / B站热榜 / 汇率金价（原样，只改了缓存放哪）
├── voice_input.py          Vosk 伪流式：惰性加载 + PartialResult + 800ms 静音端点
│
├── core/
│   ├── logging_setup.py    loguru 封装 + 标准库兜底        ← 新增
│   ├── llm_api.py          第 0 周保底版模型调用            ← 第 2 周被 llm/client.py 取代
│   ├── tts.py              GPT-SoVITS + m2m100 中日翻译（m2m100 惰性加载，import 不再卡 19s）
│   ├── tts_service.py      TTS 服务就绪探测 / 冷启动窗口（只依赖 requests，毫秒级 import） ← 新增
│   └── tts_summary.py      摘要播报：去 markdown → 取前两句 → ≤80 字  ← 新增（M4-3）
│
├── ui/
│   ├── mascot_window.py    桌面立绘：拖拽 / 状态切换 / 天气联动
│   ├── chat_window.py      输入框 + 回复区 + 聊天记录窗 + 逐字打印
│   └── workers.py          AIWorker(QThread)，把模型调用挪出 UI 线程
│
├── agent/      ← 空：loop.py / guard.py / state.py         （第 3 周）
├── tools/      ← 空：base.py / registry.py / weather.py …  （第 1 周）
├── memory/     ← 空：short_term.py / long_term.py          （第 3–4 周）
├── llm/        ← 空：client.py / prompts.py                （第 2 周）
├── eval/       ← 空：tasks.json / runner.py                （第 5 周）
│
├── data/
│   ├── logs/               日志落地
│   └── cache/              天气与热榜缓存
├── static/prep_png/        8 张立绘（正常 4 张 + 病弱 4 张）
├── vosk-model/             语音识别模型（已 gitignore）
└── tts_output/             合成音频 + cache 子目录
```

---

## 三、怎么跑

环境已经建好并验收过：`D:\agent-assistant\.venv`（uv + Python 3.10.20，76 个包）。

```powershell
cd D:\agent-assistant
.\.venv\Scripts\Activate.ps1
python main.py
```

不想激活也行，直接用绝对路径：

```powershell
D:\agent-assistant\.venv\Scripts\python.exe main.py
```

四条自检，从轻到重，都不需要人盯着屏幕：

```powershell
python -m pytest tests\test_m4_e2e.py -q   # 30 秒演示链路离线 E2E（零网络；需 python-docx）
python smoke_ui.py                        # 离屏建窗口，验证 PyQt + 立绘 + Vosk 都能加载
python -m core.llm_api                    # 只测模型链路，约 5–10 秒
python main.py                            # 真正启动桌面宠物
```

实测记录：

| 命令 | 结果 |
|---|---|
| `python -m pytest tests\test_m4_e2e.py -q` | 2 passed（需 `python-docx`；已装 1.2.0，未装时这 2 条自动 skipped） |
| `python -m pytest tests -q -rs` | 536 passed, 1 skipped（全量离线；skip 是 Windows 无符号链接权限的 1 条） |
| `python -m core.llm_api` | `[LLM] ok 8.72s model=doubao-seed-2-0-lite-260428 tokens=521` → `探针通过` |
| `python smoke_ui.py` | `WINDOW OK idle_null=False …` → `CLOSED OK`，exit=0 |
| `python main.py` | 需在真实桌面上人工确认（置顶、透明、拖拽、录一句语音） |

探针通过说明 key、模型名、网络三件事都正常，日志同时写进 `data/logs/app_YYYYMMDD.log`。

### 语音（TTS）启动时间线

本机实测（RTX 4060 Laptop 8G）：GPT-SoVITS `api_v2.bat` 冷启动约 32–34 秒，首次合成另付 ~9–15 秒
（cuDNN 自动调优 + 参考音频特征提取），之后每句 3.4–3.8 秒。优化后 `main.py` 的时间线：

| 时刻 | 发生什么 |
|---|---|
| t≈0s | 读配置 → 立刻后台 `Popen` 拉起 GPT-SoVITS（不等它） |
| t≈2s | 窗口可输入；`core.tts` 不再在 import 时加载 m2m100（改成第一次翻译时才加载） |
| t≈33s | 看门线程探测到 9880 端口有 HTTP 响应（含 404）→ 日志「语音服务已就绪」 |
| t≈33–45s | 后台预热固定问候语「客人您好，有什么可以帮助您？」（中文一版），垫掉首调用开销 → 日志「预热完成…可以开始演示了」；随后**自动播报**这句问候（音频在盘上，0 延迟） |
| 之后 | 文字先上屏再播报，每句 3–4 秒；启动窗口内的第一句会等就绪后自动重试一次 |

演示前若已手动开过 `api_v2.bat`，`main.py` 探测到已就绪会直接复用，不会拉起第二个、也不报错。
冷启动预算可在 `config.env` 里加 `TTS_READY_TIMEOUT=120` 覆盖（不写走默认）。

**固定问候语音（预热第一句）**：文字固定为「客人您好，有什么可以帮助您？」（`core/tts.py` 的
`GREETING_TEXT_ZH`，**只有中文一版**——每次启动 `runtime.tts_lang` 都是 `zh`，`/ja` 只在当次会话内
切换、不落盘，开机永远播不到日语）。合成完永久存在 `tts_output/permanent/greeting_zh.wav`：
`clear_history_audio()` 只清根目录下的临时 wav，**不清 permanent/**。每次开机都真合成一遍
（要的就是垫 GPU 首句开销，顺带刷新存档）。**合成完就播**：看门线程在 `warm_up()` 之后调
`announce_greeting(runtime.tts_lang)` 把 `permanent/greeting_zh.wav` 播出来（0 延迟）。它与 `speak()`
共用播报锁——问候正在播的 ~4 秒里若抢先提问，那条回复的语音会被跳过（文字照常上屏），不会两段声音叠在一起。

### 环境是怎么来的（换机复现时照这个走）

```powershell
# 1) 装一个干净的 3.10，不污染系统 Python
uv python install 3.10

# 2) 建环境（uv 建的 venv 不带 pip，别用 python -m pip）
uv venv .venv --python 3.10 --clear

# 3) 装依赖：索引走华为云，直连 pypi 在这台机器上只有 10 kB/s
uv pip install --python ".venv\Scripts\python.exe" -r requirements.txt `
   --index-url https://repo.huaweicloud.com/repository/pypi/simple
```

踩过的四个坑，都已写进 `requirements.txt` 的注释：

| 坑 | 现象 | 处理 |
|---|---|---|
| 清华镜像 403 | `Could not find a version that satisfies the requirement xxx (from versions: none)`，看起来像包不存在 | 换华为云 / 官方源 |
| pypi.org 太慢 | `Failed to download numpy … Request failed after 4 retries in 125.6s` | 同上 |
| playsound 1.3.0 装不上 | `OSError: could not get source code` | 锁 `playsound==1.2.2` |
| 缺 sentencepiece | `Unrecognized configuration class M2M100Config to build an AutoTokenizer` | 补 `sentencepiece` + `sacremoses` |

> `loguru` 已装（0.8.0），控制台带色、文件里带 `文件:行号`；
> 但 `core/logging_setup.py` 仍保留标准库兜底 —— 换一台没装 loguru 的机器照样能跑、照样落文件（两条路径都验过）。
>
> 顺带改了 m2m100 的加载方式：`core/tts.py` 现在默认 `local_files_only=True`。
> 原因是 transformers 5.x 加载 tokenizer 时会去 HF 列 repo 模板，国内直接 `WinError 10060` 超时，
> 连带整个界面起不来。缓存里有模型就离线走，没有才联网（`M2M100_LOCAL_ONLY=false` 可强制联网）。

---

## 四、第 0 周验收清单

- [ ] 窗口能起来，立绘透明、置顶、能拖、拖动时聊天框跟着走
- [ ] 单击立绘能弹出菜单，能隐藏/显示聊天记录
- [ ] 输入一句话，能收到回复（`ENABLE_TTS=false` 时直接显示文字）
- [ ] 按住空格能录音，松开能识别成文字并发送（失败会提示"未检测到语音"）；说话中按 ESC 取消本次语音输入
- [ ] `再见` 切睡觉立绘并暂停，`退出` 关窗
- [ ] `data/logs/app_*.log` 里能看到 `[LLM] ok 1.2s model=... tokens=...`
- [ ] 断网/写错 key 时界面不崩，回复区显示 `【异常】API调用失败:...`

---

## 五、接下来写什么（包已经留好，按周填）

| 周 | 目录 | 要产出的东西 | 验收 |
|---|---|---|---|
| 1 | `tools/` | `base.py` `registry.py` `weather.py`，3 个工具 | 用假 user_input 调 `run()`，返回结构对的 `ToolResult` |
| 2 | `llm/` | `client.py` 支持 tools 透传、tool_calls 回填、usage 统计 | 手工构造一次 tool_call，能把 `role=tool` 消息喂回去再拿到回答 |
| 3 | `agent/` | `loop.py` `guard.py` `state.py`，ReAct 循环 + 三层防护 | 一句话任务能自己走 2–3 步拿到结果，超过 6 步自动熔断 |
| 4 | `memory/` | `short_term.py` `long_term.py` | 长对话不超预算，跨会话能召回上次的结论 |
| 5 | `eval/` | `tasks.json` `runner.py`，45 条任务（五类） | 出一张成功率 / 平均步数 / 平均耗时表 |

> 详细拆解在 `D:\AI生成\基于LLM Agent的桌面多模态生产力助手-开发指导书.docx`
> 第三章（技术主线）、第五章（8 周路线）、第十章（代码参考）对着看。

---

## 六、几条别踩的坑

1. **不要在 `main.py` 顶部 import `ui.*`**。`ui.*` 会拉起 PyQt，放进来会让日志没配好就先卡住，
   报错也进不了日志文件；现在的写法是函数内延迟导入。`core.tts` 本身已经是惰性的（m2m100 第一次
   翻译才加载），但 PyQt/窗口初始化仍应排在日志与 TTS 拉起之后。
2. **UI 线程里不要碰网络**。`AIWorker` 是 QThread，Agent 循环上线后同样必须跑在 QThread 里，
   否则窗口直接假死。
3. **`config.env` 不要提交**。`.gitignore` 已经排除，密钥只在本地。
4. **改 `prompt.txt` 会改变人设基调**，但第 3 周起系统提示词里还要拼工具清单，
   所以别再往 `prompt.txt` 里写"请调用工具"这类指令——那是 `llm/prompts.py` 的活。