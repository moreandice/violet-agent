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
│   └── tts_summary.py      口播稿：去 markdown → 口播句 → 短回答全念 / 长回答首句+尾句+提示；标题不占预算 + 点名朗读走全文（10.14 / 10.15） ← 新增（M4-3）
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
| `python -m pytest tests -q -rs` | 620 passed, 1 skipped（全量离线；skip 是 Windows 无符号链接权限的 1 条） |
| `python -m core.llm_api` | `[LLM] ok 8.72s model=doubao-seed-2-0-lite-260428 tokens=521` → `探针通过` |
| `python smoke_ui.py` | `WINDOW OK idle_null=False …` → `greeting_sprite: OK` → `CLOSED OK`，exit=0 |
| `python main.py` | 需在真实桌面上人工确认（置顶、透明、拖拽、录一句语音） |

探针通过说明 key、模型名、网络三件事都正常，日志同时写进 `data/logs/app_YYYYMMDD.log`。

### 语音（TTS）启动时间线

本机实测（RTX 4060 Laptop 8G）：GPT-SoVITS `api_v2.bat` 冷启动约 32–34 秒，首次合成另付 ~9–15 秒
（cuDNN 自动调优 + 参考音频特征提取），之后合成约 0.25 秒/字（16 字问候语 3.4–3.8 秒；77 字长句 ~18 秒，≈ 音频时长 ×1.3）。
**10.10 起改了 payload（cut5 + batch_size=8 + fragment_interval=0.1）**：一句话按标点切小句、同一个 batch 并行解码，60 字长句 7.67s → 2.5~3.5s（下面「之后」那一行和「合成比播放慢」那节写的是改前的数字）。优化后 `main.py` 的时间线：

| 时刻 | 发生什么 |
|---|---|
| t≈0s | 读配置 → 立刻后台 `Popen` 拉起 GPT-SoVITS（不等它） |
| t≈1.8s | 窗口可输入（窗口本身 4.7s→1.8s：`crawler` 里的 akshare 改成懒加载，见 10.9）；`core.tts` 不再在 import 时加载 m2m100（改成第一次翻译时才加载） |
| t≈4s | 窗口一建好就**立刻播报**开机问候「客人您好，有什么可以帮助您？」：直接读 `tts_output/permanent/greeting_zh.wav` 播，**不等服务、不等预热**（10.11；改前要等 62s 就绪 + 13s 预热 ≈ 进门 75s 才听见） |
| t≈33s | 看门线程探测到 9880 端口有 HTTP 响应（含 404）→ 日志 + **界面记录窗**同时打印「语音服务已就绪」 |
| t≈33–45s | 后台预热固定问候语（真合成一遍，垫掉 GPU 首调用开销）→ 记录窗打印「预热完成…可以开始演示了」；问候已在 t≈4s 播过，**不重复播**（首次运行没有存档时才在这里补播一次）。**若此刻用户的第一句正在等合成 → 预热让位**（不抢单 worker，见 10.12） |
| 之后 | 口播稿 ≤2 句 / ≤100 字（≈15 秒语音）**全部合成好再一口气连播**（改前约 20 秒后出声；10.10 后 2 句约 5~8 秒，段间零空档）；合成期间记录窗打印「正在合成语音：N 句 / M 字…」（冷启动窗口里会说清「还在冷启动，约 35 秒就绪」）；回复框等「音频可播」那一刻（`on_play`）才开始打字，合成失败时由 `on_audio_finish` 兜底显示文字；**新问题一来立刻打断上一段的朗读、只念最新这条**（10.13，被顶掉的旧回复文字照常显示）；启动窗口内的第一句会等就绪后自动重试一次 |

演示前若已手动开过 `api_v2.bat`（或上次没退干净的残留），`main.py` 探测到已就绪会直接复用，不会拉起第二个、也不报错；
复用时会用 `netstat -ano` 查出 9880 的监听 pid，**退出时连它一起 `taskkill /PID <pid> /T /F`**——约定是「退出 = 不用了，下次启动重新预热」。
不想要这个行为就在 `config.env` 里写 `TTS_KILL_ON_EXIT=false`（回到「别人起的实例不归我们管」）。
冷启动预算可在 `config.env` 里加 `TTS_READY_TIMEOUT=120` 覆盖（不写走默认）。

**固定问候语音（预热第一句）**：文字固定为「客人您好，有什么可以帮助您？」（`core/tts.py` 的
`GREETING_TEXT_ZH`，**只有中文一版**——每次启动 `runtime.tts_lang` 都是 `zh`，`/ja` 只在当次会话内
切换、不落盘，开机永远播不到日语）。合成完永久存在 `tts_output/permanent/greeting_zh.wav`：
`clear_history_audio()` 只清根目录下的临时 wav，**不清 permanent/**。每次开机都真合成一遍
（要的就是垫 GPU 首句开销），但**不再覆盖存档**（10.11：播报与预热已解耦，播报时这个文件正被 winsound 占着，
Windows 上 `os.replace` 覆盖会 PermissionError）。**建完窗口就播**：`main()` 在 `_UI_READY.set()` 之后立刻
`_announce_greeting()` → `announce_greeting(..., synth_if_missing=False)`，只读盘不合成；没有存档（首次运行）
时预热完成后补播一次。它与 `speak()` **共用「声音通道」`_SOUND_LOCK`**（`winsound.PlaySound` 是进程级单通道，
一次只放一段）：问候正在播的 ~4 秒里若抢先提问，那条回复的语音**排队**等问候播完再念（10.12 改；旧版是直接跳过只剩字）；
反过来问候自己要播时若已经有声音在放，就跳过不插队（返回 `False`，不排队）。

**开机问候 → 立绘切「说话」**：问候开播那一刻（`announce_greeting` 的 `on_play` 回调）经 Qt 信号
`ChatWindow.greeting_started` 排队回主线程槽 `mascot.switch_talk()` 贴「说话」立绘，播完（`on_audio_finish`）
经 `greeting_finished` → `reset_idle()` 回待机。10.11 起主路径是「窗口建好 → 立刻播存档」，所以立绘一定已就位；
`main._UI_READY` 门闩（最多 20 秒，超时也照播）留给**首次运行没存档**时看门线程的补播路径。另外窗口构造里的两处同步网络
（`DesktopMascot` 的天气查询、`ChatWindow` 的 TTS 探活）已挪到后台线程 + `weather_ready` 信号回主线程，
修掉了「UI 先白屏卡住几秒（挂起）才听见问候」的观感；立绘加了 `_mode` 状态机，说话/思考中天气结果
回来重载立绘不会闪回待机。详见 `docs/开发指导书-修订版.md` 10.8。

**窗口启动 4.7s → 1.8s**：UI 为了查天气 `from crawler import weather`，而 `crawler.py` 顶层 `import akshare`（连带 pandas / numpy，实测 3.06s）—— 一个只有 `money()` / `gold()` 才用得到的库，把整条启动链路拖慢了 3 秒。改成 `_ak()` 函数级懒加载后 `import ui.mascot_window` 从 2.78s 降到 0.01s；另加一条回归测试钉死「import crawler 不许把 akshare 拉进来」。详见 10.9。
**TTS 合成提速 7.7s → 2.5~3.5s**：服务端四段耗时显示瓶颈是 T2S 自回归解码（60 字里占 5.97s）；`core/tts.py` 的 payload 从 `cut2`（凑 50 字一切 → 一句 60 字不切）改成 `cut5` + `batch_size=8` + `fragment_interval=0.1`，同一句切成 8 个小句并行解码（batch1 6.33s → batch4 2.97s → batch8 ~1.5s）。代价是音频时长 14→20s（逗号处一顿），回退开关就是把 `text_split_method` 改回 `cut2`。冷启动 33s 是 4 个模型加载（不是我们的账），只能靠服务常驻省。详见 10.10。
**开机问候立即播 + 长句不再「读到一半卡住」**（10.11）：问候从「等就绪 + 预热 ≈ 75s」变成**建完窗口 3.7s 就出声**（读永久存档，预热挪到后台且不再覆盖存档）；长句卡顿的根因是 cut5 每个小句的 EOS 尾静音（7~8 段 × 0.54~0.94s，5~7 秒死寂），客户端 `_compact_silences()` 按 10ms RMS 帧把**句中**静音压到 ≤0.32s、**语音采样一个不动**，`TTS_SILENCE_GAP_CAP` 可调、`=0` 可关。详见 10.11。
**播报「排队不丢」+ 预热「让位」**（10.12）：旧版 `speak()` 遇到「正在播」就丢掉本次语音（「[TTS] 忙，忽略本次语音请求」）——
连着追问时第二条回复只剩字；冷启动窗口里 `warm_up()` 还会和用户首句抢同一个单 worker（实测首句被拖 41 秒）。现在改成
**一条 FIFO 队列 + 一个工人线程 + 一把声音锁**（`_SOUND_LOCK`，`_IS_PLAYING` 退化成状态镜像），上一条播完接着念；
播报工人在合成期间把「有人在等」计数 ±1，`warm_up()` 看到就让位（返回 `0.0`，首句慢一点但不用多等十几秒）。详见 10.12。

**播报「最新一条说了算」（打断式）**（10.13）：10.12 的 FIFO 让新回复要等上一段念完（第一段 32.7s 还在念 → 追问要等 30 秒才听到答案）。
现在用户又问了新问题 → **正在念的那段立刻静音**（`winsound` 同步播放掐不断：实测另线程 `PlaySound(None, 0)` 会阻塞到播完；
必须 `SND_ASYNC` 起播 + 按 wav 时长自己等 + 每 50ms 查 cancel → 到点 `PlaySound(None, 0)`，实测 0.19s 停声），
排队里没轮到的旧回复直接作废、只念最新这条；`_LATEST_GEN`（单调递增编号）+ 每任务一个 `cancel` 事件 + `_STATE_LOCK` 记账，
`_SOUND_LOCK` 仍保证单通道。**语音可丢、文字不能丢**：被顶掉 / 被打断的任务照常回调 `on_audio_finish` → 回复框照样打字。详见 10.13。

**语音状态打印到记录窗**：`main.py` 里看门线程的就绪 / 预热完成 / 播报等状态都走 `_notify()` → 写 loguru 日志
的同时 `tts_service.notify()` 广播给界面（`ChatWindow.tts_status` 信号 → 主线程槽写记录窗）；窗口还没建好时
先攒在 `_BACKLOG`（上限 20 条），`ChatWindow` 起来 `subscribe()` 时一次性补发。`core/tts.py` 自己的合成/播放日志
也经 `tts_mod._log` 走同一个 Qt 信号进记录窗（不直接碰控件——Qt 控件非线程安全）。

**长回复「播到一半没声」的三个根因（已修）**：
- 口播稿旧版按 80 字硬截断（`picked[:80] + "…"`），会把一句话切成残句送进 TTS（实测 260 字回答被切成
  77 字 + 「我看到…」4 字，第二段音频只有 1.8 秒，听感就是“播一半没了”）。现在 `summarize_for_tts`
  **只在句子边界截断**：最多 2 句 / 100 字；下一句整句放不下就整句不念，第一句本身超预算也整句保留，不补 `…`。
- 旧播放用 `playsound`：它的 Windows 实现用 MCI `open` 打开音频却从不 `close`，多段连播会泄漏 alias，
  后面几段可能直接不出声。现在 `play_audio` 用 `winsound`（10.13 起是 **`SND_ASYNC` 起播 + 按 wav 时长自己等 + 盯 cancel**：
  同步播放掐不断；读不出时长才退回同步阻塞；Python 3.10 没有 `SND_SYNC` 常量），失败才退回 `playsound`。
- **（10.11 修）句子内部的「死寂」**：10.10 的 cut5 把长句按逗号切成小句并行解码（快了），但每个小句独立收尾带 0.4~0.9s 尾静音、
  服务端只拼接不裁剪 → 60 字句子句中有 7~10 处没声，听感又是「读到一半卡住」。现在客户端 `_compact_silences()`
  只压句中长于 `TTS_SILENCE_GAP_CAP`（默认 0.32s）的静音，语音采样原样保留（10.11）。
- **合成比播放慢**（10.10 前的数字；cut5 + batch8 后合成比播放快了）：实测 GPT-SoVITS 合成 ≈ 音频时长 × 1.3（约 0.25 秒/字）——77 字 → 13 秒音频要合成 18 秒。
  「第 1 句好了就开播、后面边播边合成」在这台机器上必然追不上（260 字回答 4 句：第 1 句播 11.8s，第 2 句
  26s 才合成完 → 中间 14 秒静音，又变成“播到一半没声”）。现在 `speak()` 改成**串行合成 → 全部合成好 → 一口气连播**：
  段间零空档；口播稿也因此压到 2 句 / 100 字（合成约 20 秒、播放约 15 秒）。2 并发合成一并去掉——
  实测单卡服务 2 并发只是互相排队（4 句总耗时 69.5s vs 68.8s 一样，单个请求反而慢一倍）。

**回复框「音频可播才打字」**：`_on_reply` 把 `on_play` / `on_audio_finish` 都接到「开始打字」的一次性回调：
`speak()` 在全部音频合成好、马上开播时回调 `on_play`（后台线程 → `play_started` 信号排队回主线程 → 打字机 +
立绘切「说话」）；合成期间记录窗先打印「正在合成语音：N 句 / M 字（约 X 秒后出声）…」；
合成失败 / 没有有效句子 / 抛异常时不调 `on_play`，由 `on_audio_finish` 兜底显示文字；**新问题一来就打断**：正在念的那段立刻静音、队列里的旧回复作废，只念最新这条（10.13）—— 被顶掉的那条仍会调 `on_audio_finish`，所以它的文字照样打出来。

**周报「读两句就停 / 分段后段不读」（10.14 已修）**：`summarize_for_tts` 的默认预算是 2 句 / 100 字，旧版断句把
「每个非空行」都算一个候选句 → 周报的 `# 标题` + `## 一、本周完成` 两行就把预算吃光、正文一句没念。现在
标题 / 整行加粗 / 短小节名是「下一句的前缀」（贴到下一句前面、不占句数，序号 `一、` 剥掉）；另外**用户点名
「朗读 / 读一下 / 念一遍」→ 走全文通道**（`full_text_for_tts`，去 markdown 后整篇念完、不摘要；代价是合成久一点，
是用户自己点的）。

**默认口播稿改成方案②（10.15）**：`summarize_for_tts` 现在是两档规则 —— **短回答**（口播句 ≤ 2 或 总字数 ≤ 100）**整篇全念**；
**长回答**只念「**首句 + 尾句** + 中间内容请查看回复区。」，尾句优先取带小节标签的句子（周报里就是「下周计划，…」）。
仍是规则抽取（0 token / 0 延迟、只在整句边界切）。另外 `read_file` 现在也能读 `.docx` / `.xlsx`（python-docx / openpyxl 惰性导入，
20 MB 上限，PDF / PPT 给「先转成 docx / txt」的提示），`document_writer` 新增 `letter`（书信）/ `copywriting`（文案）模板。
详见 `docs/开发指导书-修订版.md` 10.15。

**退出时关了什么（输入 `退出` / 关窗）**：
- 进程内：`ChatWindow.closeEvent` → 热键线程 `hotkey.stop()`（`PostThreadMessageW(WM_QUIT)` 让 `GetMessageW` 返回 → 注销热键后退出）
  → `cancel_listening()` 作废录音会话 → 若 `AgentWorker`（QThread，不是 daemon）还在跑就 `wait(3000)` 等它收尾
  （QThread 跑着就退进程会触发 Qt 的 “QThread: Destroyed while thread is still running” 直接 abort）；
  其余线程（看门 / 翻译 / 录音 / 播报）都是 daemon，进程退出即止。
- 子进程：`main.py` 的 `finally` → `_kill_tts_tree(tts_target)` → `taskkill /PID <pid> /T /F`。**旧写法 `tts_proc.kill()` 是漏的**：
  `shell=True` 拉起来的是 `cmd.exe /c api_v2.bat` 这层外壳，`kill()` 只杀 cmd.exe，`api_v2.bat` 里的
  `runtime\python.exe api_v2.py` 会变成孤儿，继续占着 9880 端口和几 G 显存（实测：旧写法子进程存活 1 个，`taskkill /T /F` 后 0 个）。
  `atexit.register(_kill_tts_tree, tts_target)` 兜底：`app.exec()` 之前任何一步抛异常也不会漏；`_kill_tts_tree` 是幂等的
  （`Popen` 看 `poll()` 非 None 直接返回、`pid` 记在 `_KILLED_PIDS` 里），finally 和 atexit 各调一次也只杀一次。
- **复用的既有实例也杀**（`tts_target` 是个 `int` pid）：9880 已有人在听时用 `netstat -ano` 查出监听者的 pid，
  退出时按 pid `taskkill /T /F`。**约定：退出 = 不用了，下次启动重新预热**——所以 9880 不会残留、显存不会一直占着，
  也不会出现「上次的孤儿被静默复用」。想保留「别人起的实例不动」就在 `config.env` 里写 `TTS_KILL_ON_EXIT=false`。
- 进程内那条 `_notify` 状态会打印在记录窗：「已有语音服务在跑（pid 12864），直接复用（不再拉起第二个）；退出时会一并结束它」。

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
- [ ] 按住空格能录音，松开能识别成文字并发送（失败会提示"未检测到语音"）；收音中 / 松开后的「识别中」按 ESC 都能取消本次语音输入，取消后不会再发送
- [ ] 输入框是打字区：鼠标点进输入框后按空格只是打空格、不会收音（要先点回复区/窗口空白把焦点还给窗口，空格才是语音）；回复书写中（输入框禁用）按空格也不会开始收音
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