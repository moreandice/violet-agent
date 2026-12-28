"""GPT-SoVITS 语音合成 + 中→日翻译（m2m100）。

两条重要约定（都是"启动速度"踩出来的）：
1. **本模块 import 必须是毫秒级的**：m2m100（418M）改成惰性加载（见 `_get_m2m`）。
   以前模块一被 import 就加载模型（实测 19s），而 main.py 要在这之前把 GPT-SoVITS
   拉起来（冷启动 ~34s），两段等待只能串行；现在 import 完立刻拉起，两者并行。
2. **冷启动不是失败**：服务没起来时 synthesize() 先等它就绪（预算 TTS_READY_TIMEOUT）
   再重试一次；就绪后 warm_up() 先合成固定问候语，垫掉"首句 ~15s"的固定开销。
3. **开机问候不等服务**（2026-12-25 晚）：问候音频永久存在 tts_output/permanent/，
   main() 建完窗口就 announce_greeting() 立刻播（0 延迟，不依赖 GPT-SoVITS 起没起）；
   看门线程的 warm_up() 在后台垫 GPU 首句，只在该文件缺失时才补写它
   （不覆盖正在播的文件：Windows 上覆盖被 winsound 占着的文件会 PermissionError）。
4. **合成快 ≠ 听感好**：cut5 并行切句会把一句切成 6~8 个小句，每个小句收尾都带
   0.4~0.9s 静音，听感是「念到一半卡住」。synthesize() 拿到 wav 后做一次静音压缩
   （_compact_silences：句中超过 SILENCE_GAP_CAP_S 的静音压到上限）。
   12.28 起 text_split_method 换成 cut1（凑 4 句一块，不再把「当前气温3.6℃，」这种
   9 字碎块单独送合成），句中停顿 12 → 9 个、同一段 70 字天气稿音频 25~26.5s → 19.2~20.6s；
   代价是合成 2.4 → 4.8~5.8s。静音压缩照旧保留（cut1 后模型在逗号处的停顿仍有 0.4~1.2s）。
5. **播报排队不丢**（2026-12-25 深夜；播报策略已被下面第 6 条取代，队列 / 单工人线程 / 声音锁保留）：`speak()` 不再「忙就忽略」—— 后来的任务排进
   `_PLAY_QUEUE`（FIFO），由唯一工人线程 `tts-playback` 一条一条做（声音通道 `_SOUND_LOCK`
   一次只放一段：winsound.PlaySound 是进程级单通道，两段同时放会互相打断）。
   预热 `warm_up()` 看到「用户首句正在等合成」就让位，不跟首句抢单 worker。
6. **新问题打断上一段**（2026-12-25 深夜二版，docs 10.13）：用户又问了新问题 → 正在念的
   那段立刻静音，队列里没轮到的旧回复直接作废，只念最新的这条。为此 play_audio() 改成
   「SND_ASYNC 起播 + 按 wav 时长自己等 + 盯 cancel 事件」—— winsound 的同步播放掐不断。
7. **念得顺**（2026-12-28）：① `_clean_for_tts()` 去掉引号 / 括号这类只给眼睛看的符号
   （只删符号、保留里面的字）—— GPT-SoVITS 的前端会拿 “” 当停连，句子里一个引号就能把
   一句劈成两半，客户端按 。！？ 切、服务端按标点切，两边对不上就是卡顿 / 破音；
   ② `_merge_short_sentences()` 把断句后的 ≤3 字碎片粘回相邻长句，别让碎片单独送合成
   （每块碎片模型都要「收一次尾」，听感一顿一顿）；③ `speed_factor` 12.28 试过 1.0 / 1.15，
   最后定在 1.1（**预热问候语和日常播报共用 `TTS_SYNTH_PARAMS` 这一份参数**，改一处两处都变）
   —— 非 1.0 服务端走 F.interpolate 线性重采样变速，会轻微变调 / 发电子音，还绕开并行的
   vits 分支；另外 permanent/greeting_zh.wav 是提前合成好的 wav，改参要删掉重生成才会跟着变。
   合成参数集中在 `TTS_SYNTH_PARAMS`，缓存 key 带 `TTS_CACHE_VERSION` + 整份参数：
   改参数 / 改清洗就自动换新 key，不会把旧参数的音频当新结果播出来。
"""

import sys
import os
os.environ["HF_ENDPOINT"] = "https://hf-mirror.com"
import requests
import uuid
import queue
import threading
import re
import base64
import hashlib
import json
import shutil
import time
from dotenv import load_dotenv
from functools import lru_cache

from core import tts_service
from core.tts_summary import (  # 口播稿纯函数（纯文本工具，独立模块）
    full_text_for_tts,
    is_read_aloud_request,
    summarize_for_tts,
)

TTS_SESSION = requests.Session()
MODEL_NAME = "facebook/m2m100_418M"

load_dotenv(os.path.join(os.path.dirname(__file__), "..", "config.env"))

# 国内直连 huggingface.co 基本连不通（WinError 10060），而模型只要下载过一次
# 就已经在本地缓存里了。所以默认先用 local_files_only 离线加载，失败再走网络。
M2M100_LOCAL_ONLY = os.getenv("M2M100_LOCAL_ONLY", "true").lower() == "true"

TTS_API_URL = tts_service.api_url()
REF_AUDIO = os.getenv("TTS_REF_AUDIO_PATH", "")
PROMPT_TEXT = os.getenv("TTS_PROMPT_TEXT", "")
PROMPT_LANG = os.getenv("TTS_PROMPT_LANG", "ja")
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_OUTPUT_RAW = os.getenv("TTS_OUTPUT_DIR", "./tts_output")
# 允许在 config.env 里写相对路径，但一律相对项目根目录，
# 免得"从哪个目录启动 python 就在哪里生成 tts_output"
OUTPUT_DIR = (
    _OUTPUT_RAW
    if os.path.isabs(_OUTPUT_RAW)
    else os.path.normpath(os.path.join(_PROJECT_ROOT, _OUTPUT_RAW))
)
TTS_TIMEOUT = int(os.getenv("TTS_TIMEOUT", "180"))
os.makedirs(OUTPUT_DIR, exist_ok=True)

# ===== 线程锁（日志防乱序） =====
_stderr_lock = threading.Lock()
def _log(*args):
    with _stderr_lock:
        print(*args, file=sys.stderr, flush=True)


def check_api() -> bool:
    """探一次 GPT-SoVITS：有 HTTP 响应就算就绪。

    连不上不代表坏了：多半是刚拉起、还在冷启动（实测 ~34s）。就绪后 main.py 的
    看门线程会写"已就绪"日志并做预热，不用用户干预。
    """
    if tts_service.is_ready(timeout=3):
        _log(f"[TTS] API 连接正常 -> {TTS_API_URL}")
        return True
    _log(f"[TTS] 语音服务尚未就绪（{TTS_API_URL}）：仍在启动或未开启，请稍后")
    return False


# ===== 中日翻译模型（m2m100，惰性加载） =====
_M2M_LOCK = threading.Lock()
_M2M = None  # (device, tokenizer, model)


def _get_m2m():
    """首次用到中→日翻译时才加载 m2m100（418M，实测 15~19s），之后复用。"""
    global _M2M
    if _M2M is not None:
        return _M2M
    with _M2M_LOCK:
        if _M2M is not None:
            return _M2M
        import torch
        from transformers import AutoTokenizer, AutoModelForSeq2SeqLM

        device = "cuda" if torch.cuda.is_available() else "cpu"
        model_kw = dict(
            torch_dtype=torch.float16 if device == "cuda" else torch.float32,
            device_map="auto" if device == "cuda" else None,
            low_cpu_mem_usage=True,
            attn_implementation="sdpa",
        )

        def _load(local_only: bool):
            tok = AutoTokenizer.from_pretrained(MODEL_NAME, local_files_only=local_only)
            mdl = AutoModelForSeq2SeqLM.from_pretrained(
                MODEL_NAME, local_files_only=local_only, **model_kw
            )
            return tok, mdl

        try:
            tokenizer, model = _load(local_only=M2M100_LOCAL_ONLY)
        except Exception as exc:  # 缓存里没有（第一次运行），退回联网下载
            if not M2M100_LOCAL_ONLY:
                raise
            _log(f"[TTS] 本地缓存加载失败，改为联网下载：{type(exc).__name__}: {exc}")
            tokenizer, model = _load(local_only=False)
        if device == "cpu":
            model.to(device)
        model.eval()
        _M2M = (device, tokenizer, model)
        return _M2M


@lru_cache(maxsize=1500)
def local_zh2ja(text: str) -> str:
    if not text.strip():
        return ""
    import torch

    device, tokenizer, model = _get_m2m()
    inputs = tokenizer(text, return_tensors="pt", truncation=True, max_length=512).to(device)
    forced_bos_token_id = tokenizer.get_lang_id("ja")
    with torch.no_grad():
        outputs = model.generate(
            **inputs,
            forced_bos_token_id=forced_bos_token_id,
            max_new_tokens=200,
            num_beams=2,
            repetition_penalty=1.2,
            early_stopping=True,
            use_cache=True
        )
    ja_text = tokenizer.decode(outputs[0], skip_special_tokens=True)
    ja_text = re.sub(r'\s+', ' ', ja_text).strip()
    ja_text = ja_text.replace("先生", "おきゃくさま")
    ja_text = ja_text.replace("センセイ", "おきゃくさま")
    ja_text = ja_text.replace("ゲスト", "おきゃくさま")
    #ja_text = ja_text.replace("大佐", "少佐")
    return ja_text

def _split_sentences(text: str) -> list:
    parts = re.split(r'(?<=[。！？])', text)
    return [p.strip() for p in parts if p.strip()]


# 只给眼睛看的符号：引号 / 括号。GPT-SoVITS 的前端拿它们当停连，句子里一个 “” 就能把
# 一句劈成两段；里面的字是要念的，所以只删符号、不删内容。直单引号 ' 不动（don't 靠它）。
_TTS_NOISE_RE = re.compile(r'[“”‘’「」『』（）()【】\[\]《》〈〉"]')


def _clean_for_tts(text: str) -> str:
    """念之前先洗一遍：去掉引号 / 括号（保留里面的字），多余空白折成一个空格。

    幂等：洗过的文本再洗一次结果不变，所以 synthesize() 里再调一次也安全。
    """
    cleaned = _TTS_NOISE_RE.sub("", str(text or ""))
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned.strip()


def _merge_short_sentences(parts: list, min_len: int = 4) -> list:
    """把断句后的短碎片（< min_len 字，即原来的 ≤3 字）粘回相邻长句。

    碎片单独送合成时，模型每句都要收一次尾，听感是「一句一顿」；粘到下一句（或上一句
    尾巴）只是多几个字，换回连贯。整段全是短句（如「好。嗯。」）时返回 []，调用方跳过合成。
    """
    merged = []
    pending = ""
    for part in parts:
        part = (part or "").strip()
        if not part:
            continue
        if len(part) < min_len:
            pending += part          # 先攒着：等下一句长句来了一起送，或粘到上一句尾巴
            continue
        merged.append(pending + part)
        pending = ""
    if pending and merged:
        merged[-1] += pending
        pending = ""
    return merged if not pending else []

def _translate_zh_to_ja(raw_text: str):
    raw_text_fix = raw_text
    try:
        raw_text_fix = raw_text_fix.replace("少佐", "少佐（しょうさ）")
        raw_text_fix = raw_text_fix.replace("自动手记人偶", "自動手記人形")

        parts = _split_sentences(raw_text_fix)
        if len(parts) <= 1:
            translated = local_zh2ja(raw_text_fix)
        else:
            translated = "".join(local_zh2ja(p) for p in parts)
        translated = re.sub(r"[.…・、。！？\s]+$","",translated)
        sentence_list = [s.strip() for s in _split_sentences(translated) if len(s.strip())>3]
        return translated, "ja"
    except Exception as e:
        _log(f"[TTS翻译失败，降级为中文] {e}")
        return raw_text, "zh"


CACHE_DIR = os.path.join(OUTPUT_DIR, "cache")
os.makedirs(CACHE_DIR, exist_ok=True)

# ===== 固定问候语：TTS 就绪后预热的第一句（也就是开机自动播报的那句） =====
# 只有中文一版：每次启动 runtime.tts_lang 都被重置成 "zh"（/ja 只在当次会话内生效、不落盘），
# 开机播报永远用不到日语版，所以日文常量 / 预合成 / greeting_ja.wav 已删。
# 合成完永久存放在 OUTPUT_DIR/permanent/（clear_history_audio 不清它）。
GREETING_TEXT_ZH = "客人您好，有什么可以帮助您？"
GREETING_TEXTS = {"zh": GREETING_TEXT_ZH}
PERMANENT_DIR = os.path.join(OUTPUT_DIR, "permanent")
os.makedirs(PERMANENT_DIR, exist_ok=True)


def greeting_audio_path(lang: str) -> str:
    """固定问候音频的永久路径：tts_output/permanent/greeting_{lang}.wav（目前只有 zh 一版）"""
    return os.path.join(PERMANENT_DIR, f"greeting_{lang}.wav")

# ---- 合成参数：payload 与缓存 key 共用这一份 ----
# 调参只改这里：缓存 key 把整份参数算进去，改了就自动换新 key，不会拿旧参数的音频冒充新结果。
TTS_SYNTH_PARAMS = {
    "top_k": 10,
    "top_p": 0.7,
    "temperature": 0.6,
    # ---- 合成提速（2026-12-25 实测）+ 别卡顿（2026-12-28 实测）----
    # 瓶颈是 T2S 自回归解码（60 字长句里占 ~6s / 共 ~8s），所以要把长句切成几块并行解码：
    #   batch_size 8：切出来的块进同一个 batch 并行解码（同一句 60 字：batch1 6.3s → batch8 ~1.5s）
    #   fragment_interval 0.1：块之间补的静音。服务端默认 0.3s × 7 个缝 = 2.1s，听感发空
    #   parallel_infer True：服务端默认值，显式写上；关掉就退回逐条解码（实测 7.96s，白切）
    # text_split_method：12.25 用 "cut5"（见「，。？！：…」就切），12.28 换成 "cut1"（凑 4 句一块）。
    #   同一段 70 字天气稿（含 2.5℃ / 12.7℃ / 63% / 5.8 公里）实测：
    #     cut5 → 切 7 块（9/18/9/9/6/11/8 字，含「当前气温3.6℃，」这种 9 字碎块），每块各自收尾，
    #            句中 12 个 ≥0.1s 的停顿、音频 25.1~26.5s ——「读到摄氏度 / 数字就卡」就是它；合成 2.4~2.7s
    #     cut1 → 只切 2 块（27 + 43 字），断点落在语义完整处，9 个停顿、音频 19.2~20.6s；合成 4.8~5.8s
    #   176 字长文（6 句天气 + 建议）同样成立：cut5 音频 57.2~57.9s / 28 个停顿；cut1 45.9~51.4s / 22~25 个停顿（合成 5.6~6.7 → 7.7~8.0s）。
    #   → 多等 2~3 秒合成，换少 5~8 秒停顿 + 语调连贯。别再调回 cut5；听感快慢归下面的 speed_factor 管。
    "text_split_method": "cut1",
    "batch_size": 8,
    "fragment_interval": 0.1,
    "parallel_infer": True,
    # speed_factor：全链路就这一份参数 —— 预热问候语（warm_up / ensure_greeting_audio）、开机播报、
    #   日常 speak() 全是 1.1（12.28 定：1.0 原速偏慢，1.15 电音明显，取中间 1.1 = 快 10%）。
    #   注意：tts_output/permanent/greeting_zh.wav 是提前合成好的文件，改这里不会回改它 ——
    #   改语速后要删掉它重生成（ensure_greeting_audio），否则开机问候还是旧语速。
    #   代价：服务端对非 1.0 走 F.interpolate 线性重采样变速（GPT_SoVITS/module/models.py），
    #   会轻微变调 / 带电子音，还绕开 1.0 才有的并行 vits 分支 —— 「电音」的已知来源之一。
    #   合成快慢靠上面的 cut1 + batch8，不靠这一项。
    "speed_factor": 1.1,
    "media_type": "wav",
}

# 缓存版本：文本清洗 / 断句合并 / 合成参数一变就把它 +1，旧缓存自动失效。
# 旧文件留着不碍事（只是占空间）；permanent/ 里的固定问候不归这里管、不会被清掉。
TTS_CACHE_VERSION = "v2"


def _tts_cache_path(text: str, lang: str) -> str:
    params = json.dumps(TTS_SYNTH_PARAMS, sort_keys=True, ensure_ascii=False)
    raw = f"{TTS_CACHE_VERSION}|{text}|{lang}|{PROMPT_TEXT}|{REF_AUDIO}|{params}"
    key = hashlib.md5(raw.encode("utf-8")).hexdigest()
    return os.path.join(CACHE_DIR, f"{key}.wav")

# ===== 长句「念到一半卡住」：把句中过长的静音压短 =====
# 根因（2026-12-25 实测，59 字天气稿）：cut5 按逗号切成 8 个小句并行解码（见 payload 注释），
# 每个小句各自收尾都会带一段尾部静音（模型照着参考音频的结尾停，实测 0.4~0.9s）再加
# fragment_interval，于是句中插了 7~8 个 0.6~0.9s 的死寂、整段 17.7~19.1s
# （不切的 cut2 只有 13.5~14.3s）—— 听感就是「卡住了」。
# 12.28 换成 cut1 以后：句尾碎块没了，但模型自己在逗号处的停顿仍有 0.4~1.2s（实测 9 个），
# 这一步照旧保留 —— 把逗号停顿也压到 0.32s（不压的话 cut1 的音频还要再长 4~6 秒）。
# 服务端 audio_postprocess 只拼接、不裁剪，所以拿到 wav 后在这边压：
# 帧级 RMS 找静音段 → 句中超过上限的截到上限（切点落在静音中间 + 5ms 淡入淡出，避免咔哒）。
# 只动静音不动语音：阈值 0.01（-40 dBFS，实测静音 <0.01、语音 >0.05）、连续 ≥1 帧才算。
SILENCE_RMS_THRESHOLD = 0.01
SILENCE_FRAME_MS = 10                                          # RMS 统计帧长
SILENCE_GAP_CAP_S = float(os.getenv("TTS_SILENCE_GAP_CAP", "0.32"))  # 句中静音上限（秒）；0 = 关掉
SILENCE_FADE_MS = 5                                            # 切点淡入淡出


def _compact_silences(wav_bytes: bytes, cap_s: float | None = None) -> bytes:
    """把 wav 里「句中长于上限的静音段」压到上限；语音一个采样都不动。

    返回新的 wav 字节；没有超长静音 / 不是 16-bit PCM / 解析失败 → 原样返回（不重编码）。
    numpy 在这里局部 import：core.tts 的 import 必须是毫秒级的（见模块 docstring）。
    """
    if cap_s is None:
        cap_s = SILENCE_GAP_CAP_S
    if cap_s <= 0:
        return wav_bytes
    try:
        import io
        import wave

        import numpy as np

        with wave.open(io.BytesIO(wav_bytes), "rb") as w:
            params = w.getparams()
            raw = w.readframes(params.nframes)
        if params.sampwidth != 2 or params.nchannels < 1 or not raw:
            return wav_bytes
    except Exception:  # 不是 wav（测试假数据 / 服务端回了别的东西）→ 当没这回事
        return wav_bytes

    ch, sr = params.nchannels, params.framerate
    samples = np.frombuffer(raw, dtype="<i2").astype(np.float32).reshape(-1, ch) / 32768.0
    mono = samples.mean(axis=1) if ch > 1 else samples[:, 0]
    frame = max(1, int(sr * SILENCE_FRAME_MS / 1000))       # 一帧多少采样
    nwin = len(mono) // frame
    if nwin < 3:
        return wav_bytes
    rms = np.sqrt((mono[: nwin * frame].reshape(nwin, frame) ** 2).mean(axis=1))
    silent = rms < SILENCE_RMS_THRESHOLD

    cap_samples = int(cap_s * sr)
    cuts: list[tuple[int, int]] = []          # 要剪掉的采样区间 [start, end)（单声道计）
    i = 0
    while i < nwin:
        if not silent[i]:
            i += 1
            continue
        j = i
        while j < nwin and silent[j]:
            j += 1
        start, end = i * frame, j * frame
        # 只压「句中」的静音：贴着文件头 / 文件尾的那段不动（句与句之间的自然停顿靠它）
        if i > 0 and j < nwin and end - start > cap_samples:
            cut_start = start + cap_samples // 2
            cuts.append((cut_start, end - (cap_samples - cap_samples // 2)))
        i = j
    if not cuts:
        return wav_bytes

    keep = np.ones(len(mono), dtype=bool)
    for s0, e0 in cuts:
        keep[s0:e0] = False
    out = samples[keep]                      # 语音部分逐采样原样保留
    fade = min(int(sr * SILENCE_FADE_MS / 1000), 64)
    removed = 0
    for s0, e0 in cuts:                      # 拼接口做个短淡入淡出（都在静音里，听不出来，只防咔哒）
        pos = s0 - removed
        if fade > 0 and pos >= fade and pos + fade <= len(out):
            ramp = np.linspace(0.0, 1.0, fade, dtype=np.float32)[:, None]
            out[pos - fade:pos] *= ramp[::-1]
            out[pos:pos + fade] *= ramp
        removed += e0 - s0

    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(ch)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(np.clip(out * 32768.0, -32768, 32767).astype("<i2").tobytes())
    return buf.getvalue()


def _write_audio(save_path: str, cached: str, wav_bytes: bytes) -> None:
    """刚合成的 wav 落盘（临时文件 + 缓存）：先压掉句中过长的静音，再写。"""
    wav_bytes = _compact_silences(wav_bytes)
    with open(save_path, "wb") as f:
        f.write(wav_bytes)
    with open(cached, "wb") as f:
        f.write(wav_bytes)


def synthesize(text: str, lang: str, use_cache: bool = True) -> str | None:
    """调 GPT-SoVITS 合成一段文本 → 返回 wav 路径；失败返回 None。

    use_cache=False 跳过缓存直接合成（预热专用：GPU 冷进程的第一句要 ~15s，
    缓存命中垫不掉这个开销）。
    连接失败且服务还在冷启动窗口内：等它就绪（预算见 TTS_READY_TIMEOUT）再重试一次 ——
    这样"刚启动就问了一句"不会再直接掉进降级分支。
    """
    text = _clean_for_tts(text)   # 直接调 synthesize 的也不再带引号/括号进去
    cached = _tts_cache_path(text, lang)
    if use_cache and os.path.exists(cached):
        _log(f"[TTS缓存命中] {text[:10]}...")
        return cached
    save_path = os.path.join(OUTPUT_DIR, f"{uuid.uuid4().hex[:8]}.wav")
    payload = {
        "text": text,
        "text_lang": lang,
        "ref_audio_path": REF_AUDIO,
        "prompt_text": PROMPT_TEXT,
        "prompt_lang": PROMPT_LANG,
        **TTS_SYNTH_PARAMS,   # 参数定义在上面的 TTS_SYNTH_PARAMS，改一处即可
    }
    resp = None
    for attempt in (1, 2):
        try:
            resp = TTS_SESSION.post(f"{TTS_API_URL}/tts", json=payload, timeout=TTS_TIMEOUT)
            break
        except Exception as e:
            budget = tts_service.boot_remaining()  # >0 = 服务还在冷启动，值得等
            if attempt == 1 and budget > 0:
                waited_from = budget
                if tts_service.wait_until_ready(budget):
                    _log(f"[TTS] 语音服务刚就绪（等了 {waited_from - tts_service.boot_remaining():.0f}s），重试本次合成")
                    continue
            _log(f"[TTS合成异常 {text[:10]}: {e}")
            return None
    if resp is None:
        return None
    if resp.status_code == 200:
        ct = resp.headers.get("Content-Type", "")
        if "audio" in ct or "octet-stream" in ct or len(resp.content) > 500:
            _write_audio(save_path, cached, resp.content)
            _log(f"[TTS生成新音频] {text[:10]}...")
            _mark_warmed()
            return save_path
        try:
            data = resp.json()
            b64 = data.get("audio") or data.get("data")
            if b64:
                _write_audio(save_path, cached, base64.b64decode(b64))
                _mark_warmed()
                return save_path
        except Exception:
            pass
    return None


_WARMED = False


def _mark_warmed() -> None:
    """记下"这个 GPT-SoVITS 进程已经跑过至少一次真合成"。"""
    global _WARMED
    _WARMED = True


def _greeting_saved(lang: str) -> bool:
    """永久问候音频在不在盘上（非空）。"""
    dest = greeting_audio_path(lang)
    return os.path.isfile(dest) and os.path.getsize(dest) > 0


def _save_greeting_permanently(wav: str, lang: str) -> str | None:
    """把合成好的问候 wav 原子落盘到 permanent/greeting_{lang}.wav（先 .tmp 再 os.replace）。"""
    dest = greeting_audio_path(lang)
    try:
        os.makedirs(PERMANENT_DIR, exist_ok=True)
        tmp = dest + ".tmp"
        shutil.copyfile(wav, tmp)
        os.replace(tmp, dest)
    except OSError as err:
        _log(f"[TTS] 固定问候音频永久保存失败（{lang}）：{err}")
        return None
    _log(f"[TTS] 固定问候音频已永久保存（{lang}）：{os.path.basename(dest)}")
    return dest


def ensure_greeting_audio(lang: str = "zh") -> str | None:
    """保证固定问候语（「客人您好，有什么可以帮助您？」）的音频已生成并永久保存。

    - 已经存过（permanent/greeting_{lang}.wav 非空）→ 直接复用，0 延迟、不再合成
    - 没存过 → 调 GPT-SoVITS 合成（use_cache=False：必须真跑一次推理），原子落盘
    返回 wav 路径；lang 不支持 / 合成失败 → None。
    """
    text = GREETING_TEXTS.get(lang)
    if not text:
        return None
    dest = greeting_audio_path(lang)
    if _greeting_saved(lang):
        _log(f"[TTS] 固定问候音频复用（{lang}）：{os.path.basename(dest)}")
        return dest
    wav = synthesize(text, lang, use_cache=False)
    if not wav or not os.path.isfile(wav):
        return None
    return _save_greeting_permanently(wav, lang)


def warm_up() -> float | None:
    """服务就绪后在后台真合成一遍问候语，把"首句固定开销"从用户身上挪到启动阶段。

    固定问候语只有中文一版「客人您好，有什么可以帮助您？」——每次启动 runtime.tts_lang 都是 zh
    （/ja 只在当次会话内切、不落盘），开机永远不会播日语，所以不再预合成日文版。
    每次开机都真合成一遍：新起的 GPT-SoVITS 进程第一句 ~15s（cuDNN 自动调优 + 参考音频
    特征提取），必须真跑一次才垫得掉。

    **不再覆盖 permanent/greeting_zh.wav**（2026-12-25 晚）：开机问候现在一建好窗口就播
    （main.py 建完窗口直接 announce_greeting，不再等预热），所以预热跑的时候那个文件
    可能正被 winsound 播着 —— Windows 上覆盖被占用的文件会 PermissionError，而且覆盖
    也没收益：预热要的是「GPU 真跑过一次」，合成已经发生了。只有存档缺失（首次运行 /
    被删过）时才把这次合成的结果补存进去。

    返回本次预热耗时（秒）；已预热过 / 失败 → None；让位给用户首句（没垫）→ 0.0。
    """
    if _WARMED:
        return None
    _mark_warmed()  # 先占位：并发时只预热一次
    # 让位（2026-12-25 深夜）：用户首句正在等合成（user_waiting > 0）→ 这次预热不抢单 worker
    # （uvicorn 单 worker、推理同步：预热抢了就轮到首句白等十几秒，见上面 22:53:56 那笔实测）。
    # 代价：这次没垫掉「进程内第一句 ~15s」，首句会慢一点；返回 0.0 = 「让位了」不是 None = 「失败」。
    # 注意：main 的看门线程是「等就绪 → 再 warm_up()」，所以到这里 is_ready 通常已经是 True，
    # 让位判断不能挂在「还没就绪」的分支里（先等就绪，再决定让不让）。
    budget = tts_service.boot_remaining()
    if budget > 0 and not tts_service.is_ready(timeout=0.3):
        tts_service.wait_until_ready(budget)   # 等就绪的这段时间里用户那句也在排队
    if tts_service.user_waiting() > 0:
        _log("[TTS] 预热让位：用户首句正在等合成，这次不抢单 worker（首句多付一次冷启动 ~15s）")
        return 0.0
    t0 = time.monotonic()
    wav = synthesize(GREETING_TEXT_ZH, "zh", use_cache=False)
    if not wav or not os.path.isfile(wav):
        _log("[TTS] 预热失败：服务可能没起来（不影响文字回复，首句朗读会慢一点）")
        return None
    if not _greeting_saved("zh"):
        _save_greeting_permanently(wav, "zh")   # 首次运行：顺手把永久存档补上
    return time.monotonic() - t0


# 异步播放自己按时长等：多久看一次「有没有被新问题取消」/ 尾巴多留一点别掐掉最后一个字
_PLAY_POLL_S = 0.05
_PLAY_TAIL_S = 0.08


def _wav_seconds_or_none(path: str) -> "float | None":
    """wav 的时长（秒）；读不出来（不是合法 wav / 文件坏了）→ None。"""
    try:
        import wave

        with wave.open(path, "rb") as w:
            rate = w.getframerate() or 0
            if rate <= 0:
                return None
            return w.getnframes() / float(rate)
    except Exception:
        return None


def _wait_playing(seconds: float, stop: "threading.Event | None") -> bool:
    """对着表等这段音频播完；stop 被 set（用户问了新问题）→ 立刻返回 False（该静音了）。"""
    deadline = time.monotonic() + seconds
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return True
        step = min(_PLAY_POLL_S, remaining)
        if stop is None:
            time.sleep(step)
        elif stop.wait(step):
            return False


def play_audio(file_path: str) -> bool:
    """播一个 wav：播完（或被新问题打断）才返回。True = 正常播完；False = 被打断 / 没播成。

    为什么是「SND_ASYNC 起播 + 自己按时长等」而不是默认的同步阻塞播放（2026-12-25 实测）：
      同步播放（不加 SND_ASYNC）**掐不断** —— 另开一个线程调 ``PlaySound(None, 0)`` 想停它，
      会一直阻塞到那段音频自然播完（3.0s 的测试音：停的调用等了 3.23s 才返回）。
      而 SND_ASYNC 起播后 ``PlaySound(None, 0)`` 立刻生效（实测 0.19s 返回、声音马上停）。
      所以：SND_ASYNC 起播 → 拿 wav 头里的时长当计时器 → 每 50ms 看一眼 cancel 事件
      （正在跑的那条 job 的 cancel，见 _current_stop）→ 被取消就 PlaySound(None, 0) 立刻静音。
    兜底：读不出时长（假 wav / 文件坏了）→ 退回同步阻塞播放（那一段不可打断，但至少能出声）。
    """
    if not file_path or not os.path.exists(file_path):
        return False
    try:
        import winsound

        flags = winsound.SND_FILENAME | winsound.SND_NODEFAULT
        secs = _wav_seconds_or_none(file_path)
        if secs is None:
            winsound.PlaySound(file_path, flags)          # 同步：不可打断，兜底
            return True
        winsound.PlaySound(file_path, flags | getattr(winsound, "SND_ASYNC", 0x0001))
    except Exception as err:
        _log(f"[TTS] winsound 播放失败，改试 playsound：{err}")
    else:
        if _wait_playing(secs + _PLAY_TAIL_S, _current_stop()):
            return True
        try:
            winsound.PlaySound(None, 0)                   # 被打断：立刻停声
        except Exception as err:
            _log(f"[TTS] 停止播放失败：{err}")
        return False
    try:
        from playsound import playsound
        playsound(file_path)
        return True
    except Exception as err:
        _log(f"[TTS] playsound 播放失败：{err}")
        return False


def translate_for_tts(text: str, target_lang: str):
    
    if target_lang == "ja" and not any('\u3040' <= c <= '\u30ff' for c in text):
        ja_text, lang = _translate_zh_to_ja(text)
        _log(f"[TTS翻译] {ja_text[:60]}...")
        return ja_text, lang
    return text, target_lang


def _audio_seconds(paths) -> float:
    """把所有分句 wav 的时长加起来（只给日志用；读不出来就忽略，不影响播放）。"""
    import wave

    total = 0.0
    for path in paths:
        try:
            with wave.open(path, "rb") as w:
                total += w.getnframes() / float(w.getframerate() or 1)
        except Exception:
            pass
    return total


# ------------------------------------------------------------ 「有人在等语音」计数
# 播报工人在「合成循环」期间把它 +1 / -1（只在合成时算，播放不算）；看门线程的 warm_up()
# 看到 >0 就让位：冷启动窗口里 uvicorn 是单 worker（workers=1、推理同步），预热和用户首句
# 抢的是同一张卡 —— 抢了首句就白等十几秒（2026-12-25 实测 22:53:56~22:54:07 被预热占了 10.8s）。
def _user_waiting(delta: int) -> None:
    tts_service.notify_user_waiting(delta)


def user_waiting_count() -> int:
    """现在有几条语音任务正在等合成（测试 / 日志用）。"""
    return tts_service.user_waiting()


# ------------------------------------------------------------ 播报通道：最新一条说了算（打断式）
#
# 三个版本（都是被真机上的现象一步步逼出来的）：
#   ① 布尔 `_IS_PLAYING` 忙就忽略 → 22:54 实测：第一段回答还在念（32.7s）时追问，
#      第二段回复撞上「[TTS] 忙，忽略本次语音请求」→ 只剩字没有声。
#   ② FIFO 排队不丢（docs 10.12）→ 不丢了，但第一段念完才轮到第二段：用户要等 30 秒才听到新回复。
#   ③ 打断式（现在，docs 10.13）：用户又问了新问题 → 正在念的那段**立刻静音**，队列里没轮到的
#      旧回复直接作废，只念最新的这条（对话场景要的是「改口」，不是「排队」）。
# 声音通道仍然只有一个（`_SOUND_LOCK`）：winsound.PlaySound 是进程级单通道，两段同时放会互相打断；
# 而 winsound 的同步播放**掐不断**（见 play_audio 的 docstring），所以播放改成
# 「SND_ASYNC 起播 + 按 wav 时长自己等 + 盯 cancel 事件」。
_SOUND_LOCK = threading.Lock()   # 真正的「声音通道」互斥：合成 + 播放全程持有（开机问候也走它）
_IS_PLAYING = False              # 状态镜像（日志 / 测试 / 界面观察用）：现在有没有在播或在合成
_PLAY_QUEUE: "queue.Queue[dict]" = queue.Queue()
_PLAY_WORKER_LOCK = threading.Lock()
_PLAY_WORKER: "threading.Thread | None" = None

# 「最新一条说了算」的账本，统一由 _STATE_LOCK 保护：
_STATE_LOCK = threading.Lock()
_LATEST_GEN = 0                    # speak() 的递增编号：gen 比它小 = 已被更新的问题顶掉
_ACTIVE_JOB: "dict | None" = None  # 工人正在做的那一条（job 里有 cancel 事件）


def _current_stop() -> "threading.Event | None":
    """正在跑的那条播报任务的「取消旗」；没有任务在跑 → None（开机问候就用 None）。"""
    with _STATE_LOCK:
        job = _ACTIVE_JOB
    return job.get("cancel") if job else None


def _is_superseded(job: dict) -> bool:
    """这条任务是不是已经被更新的问题顶掉了（gen 比 _LATEST_GEN 小）。"""
    with _STATE_LOCK:
        return job.get("gen", 0) < _LATEST_GEN


def _fire_finish(job: dict) -> None:
    """被跳过 / 被打断的任务也要把 on_audio_finish 调出去：界面靠它兜底显示文字。"""
    cb = job.get("on_audio_finish")
    if cb is not None:
        try:
            cb()
        except Exception as err:
            _log(f"[TTS] on_audio_finish 回调异常：{err}")


def _ensure_play_worker() -> None:
    """懒启动唯一的播报工人线程（daemon）：从队列里一条一条取出来做，没活就阻塞等。"""
    global _PLAY_WORKER
    with _PLAY_WORKER_LOCK:
        if _PLAY_WORKER is not None and _PLAY_WORKER.is_alive():
            return
        _PLAY_WORKER = threading.Thread(
            target=_play_worker_loop, args=(_PLAY_QUEUE,), name="tts-playback", daemon=True
        )
        _PLAY_WORKER.start()


def _play_worker_loop(queue_obj: "queue.Queue[dict] | None" = None) -> None:
    """队列对象按参数绑死：测试里 ``_reset_playback_state()`` 会换新队列，
    旧工人线程只认自己那条旧队列（卡在 get() 上，不会再跟新工人抢新队列的活）。

    每取一条：先看它是不是已经被更新的问题顶掉了（gen < _LATEST_GEN）→ 跳过（只把文字
    兜底回调出去）；否则等声音通道、开工。等锁（开机问候 / 上一条在收尾）这段时间里也可能
    来更新的问题，所以拿到锁之后再判一次。
    """
    global _ACTIVE_JOB      # 不声明 global 的话下面的赋值只会建局部变量：_current_stop() 永远拿到 None，打断就失效
    q = _PLAY_QUEUE if queue_obj is None else queue_obj
    while True:
        job = q.get()
        try:
            skipped = False
            with _SOUND_LOCK:                      # 前一段（或开机问候）收完尾才轮到我
                if _is_superseded(job):
                    skipped = True
                else:
                    with _STATE_LOCK:
                        _ACTIVE_JOB = job
                    try:
                        _run_speak_job(job)
                    finally:
                        with _STATE_LOCK:
                            if _ACTIVE_JOB is job:
                                _ACTIVE_JOB = None
            if skipped:
                _log("[TTS] 旧回复已被新问题顶掉：不念了（文字照常显示）")
                _fire_finish(job)
        except Exception as err:  # 工人线程不能死：死了后面排队的永远播不出来
            _log(f"[TTS] 播报工人线程异常：{err}")
        finally:
            q.task_done()


def _eta_hint(target_text: str) -> str:
    """「正在合成语音」括号里那句话：服务还在冷启动就把话说明白，别让人以为卡死了。"""
    per_char = len(target_text) / 4.0
    if tts_service.boot_remaining() > 0 and not tts_service.is_ready(timeout=0.3):
        return f"（语音服务还在冷启动，约 35 秒就绪后自动合成，之后约 {per_char:.0f} 秒出声）"
    return f"（约 {per_char:.0f} 秒后出声）"


def _run_speak_job(job: dict) -> None:
    """播一条任务：翻译 → 拆句 → 串行合成 → 全部好了 on_play → 一口气连播 → on_audio_finish。

    job["cancel"] 被 set = 用户又问了新问题 → 尽快收手：合成循环每句之前看一眼、播放循环
    每段之前看一眼；正在放的那一段由 play_audio() 自己盯（被打断会立刻静音并返回 False）。
    """
    global _IS_PLAYING
    text = job["text"]
    lang = job["lang"]
    on_play = job.get("on_play")
    on_audio_finish = job.get("on_audio_finish")
    cancel = job.get("cancel") or threading.Event()
    _IS_PLAYING = True
    try:
        target_text, actual_lang = translate_for_tts(_clean_for_tts(text), lang)
        sentence_list = _merge_short_sentences(_split_sentences(target_text))
        if not sentence_list:
            _log("[TTS]过滤之后没有有效句子，跳过合成")
            return
        _log(
            f"[TTS] 正在合成语音：{len(sentence_list)} 句 / {len(target_text)} 字"
            f"{_eta_hint(target_text)}…"
        )
        audio_paths = []
        _user_waiting(+1)  # 「有人在等语音」：看门线程的 warm_up 看到就让位，不抢单 worker
        try:
            for seg in sentence_list:  # 串行：一句好了再下一句，不跟单卡服务抢
                if cancel.is_set():     # 合成到一半用户又问了新的 → 别再浪费 GPU 合成旧的
                    break
                try:
                    audio_path = synthesize(seg, actual_lang)
                except Exception as err:
                    _log(f"[TTS] 分句合成异常：{err}")
                    continue
                if not audio_path:
                    _log("[TTS] 有一句合成失败，跳过这一句")
                    continue
                audio_paths.append(audio_path)
        finally:
            _user_waiting(-1)
        if cancel.is_set():
            _log("[TTS] 被新问题打断：这段不念了（文字照常显示）")
            return
        if not audio_paths:
            _log("[TTS] 所有音频合成失败")
            return
        _log(f"[TTS] 语音已合成好（{len(audio_paths)} 段 / 约 {_audio_seconds(audio_paths):.0f} 秒），开始播放")
        if on_play is not None:  # 音频能播了 → 通知 UI 开始打字
            try:
                on_play()
            except Exception as err:
                _log(f"[TTS] on_play 回调异常：{err}")
        for audio_path in audio_paths:  # 一口气连播：段与段之间没有静音空档
            if cancel.is_set():
                break
            try:
                play_audio(audio_path)   # 正在放的那段被打断时，它会立刻静音并返回
            except Exception as err:
                _log(f"[TTS片段播放异常] {err}")
        if cancel.is_set():
            _log("[TTS] 播报被新问题打断：已静音，改念最新这条")
        else:
            _log("[TTS] 全部音频播放完成")
    except Exception as err:  # translate 失败之类：记一笔，别把工人线程带崩
        _log(f"[TTS] 播报异常：{err}")
    finally:
        # 无论成功/报错/被打断，一定释放状态、执行结束回调（UI 拿它兜底显示文字 / 切回待机立绘）
        _IS_PLAYING = False
        if on_audio_finish is not None:
            try:
                on_audio_finish()
            except Exception as err:
                _log(f"[TTS] on_audio_finish 回调异常：{err}")


def speak(text: str, lang: str = "zh", on_play=None, on_audio_finish=None):
    """把一段文本交给播报通道（后台线程跑，调用方立刻返回）。**最新一条说了算**。

    调 speak() 说明用户刚问了一个新问题，所以：
      - 正在念的上一段 → 立刻打断（它的 cancel 事件被 set：play_audio 立刻静音 / 合成循环
        下一句之前就停；它照常调 on_audio_finish，界面那边已经开始打的字不受影响）
      - 队列里还没轮到的旧回复 → 直接作废（工人取到它时 gen 比 _LATEST_GEN 小就跳过，只调
        on_audio_finish 让文字上屏）
    旧版（docs 10.12）是「排队不丢」：第一段 30 秒的朗读念完才轮到新回复 → 用户要等 30 秒
    才听到答案。对话场景要的是「改口」：你说新问题，它马上停下旧的、答新的。

    回调契约（UI 靠它决定「什么时候可以往回复框打字」）：
      - ``on_play``：**全部**音频已经合成好、马上要开播的那一刻调一次（全程只调一次）；
        没有任何可播音频（没有有效句子 / 全部分句合成失败 / 抛异常 / 没开播就被顶掉）→ 不会调
      - ``on_audio_finish``：无论成功、失败、被打断、被顶掉都调一次 → UI 拿它兜底显示文字

    为什么「先全部合成完、再一口气连播」而不是边合成边播：
      实测这台机器（RTX 4060 Laptop）GPT-SoVITS 合成 ≈ 音频时长 × 1.3（约 0.25 秒/字）：
      77 字 → 13 秒音频，要合成 18 秒。合成比播放慢，边合成边播的话第 1 句播完时第 2 句
      还没好，中间就是十几秒静音 —— 听感就是「播到一半没声了」（2026-12-25 实测：260 字
      回答 4 句，第 1 句播 11.8s，第 2 句 26s 才合成完 → 14 秒空档）。
      所以默认口播稿是「首句 + 尾句」摘要（见 core/tts_summary.py）——12.28 起字数为
      「句数 ≤2 或 ≤300 字」时整篇全念，超过才摘要。
      全部合成好再连播：中间零空档；on_play 一响，声音和回复框打字同时开始。
    合成本身也串行：GPT-SoVITS 服务端单卡一次只算一句，2 并发只会互相排队
    （实测 4 句：串行 69.5s、2 并发 68.8s，总耗时一样，但单个请求被拖慢一倍）。
    （10.10 补充）句子内部的提速交给服务端：synthesize() 的 payload 改成 batch_size=8 +
    text_split_method（10.10 是 cut5，12.28 换 cut1，见 TTS_SYNTH_PARAMS 注释）—— 把长句
    切成几块、同一个 batch 并行解码，60 字长句 7.7s → 2.4~3.0s。上面「2 并发没用」
    只针对两条 HTTP 请求；把 2 句并成 1 条请求也没收益（实测 1 次 3.50s vs 2 次 3.61s），
    所以这里逐句调 synthesize() 的结构不动（逐句缓存、单句失败可跳过也继续有效）。
    """
    global _LATEST_GEN
    job = {
        "text": text,
        "lang": lang,
        "on_play": on_play,
        "on_audio_finish": on_audio_finish,
        "cancel": threading.Event(),
    }
    with _STATE_LOCK:
        _LATEST_GEN += 1
        job["gen"] = _LATEST_GEN
        active = _ACTIVE_JOB
        preempted = active is not None and active["gen"] < job["gen"]
        if preempted:
            active["cancel"].set()      # 正在念的那段：立刻停（它自己在合成/播放循环里收尾）
    _ensure_play_worker()
    _PLAY_QUEUE.put(job)
    if preempted:
        _log("[TTS] 新问题来了：打断上一段播报，改念这条")


def announce_greeting(
    lang: str = "zh", on_play=None, on_audio_finish=None, synth_if_missing: bool = True
) -> bool:
    """开机播报固定问候语：音频早在 permanent/ 里，这里只负责「播」，0 延迟。

    - 音频已经在 permanent/ 里 → 直接播，不合成（main() 建完窗口就调它，所以是"立即播放"）
    - 没存过（首次运行 / 被删过）：``synth_if_missing=True`` 时现场合成一次（要等 GPT-SoVITS，
      冷启动 35s+，只能在后台线程里干）；main() 传 False —— 它是在 UI 线程上调的，不能等，
      这种"还没存过"的情况留给看门线程预热完再补播
    - 与 speak() 共用「声音通道」``_SOUND_LOCK``：问候正在播的这几秒里用户抢先提问，
      那条回复**排队**等问候播完再念（旧版是直接丢、只剩字）；反过来问候要播时若已经
      有声音在放，就跳过不插队（返回 False）—— 问候只在开机那一下，不排队
    - play_audio() 是阻塞播放，所以放后台守护线程里跑，调用方立刻返回
    返回 True = 已经开始播报；False = 没播（正忙 / 没有可用音频）。

    回调契约（与 speak() 同一个思路，UI 靠它切立绘）：
      - ``on_play``：音频即将开播的那一刻调一次（后台线程里调 → UI 只能经 Qt 信号回主线程）；
        没播（正忙 / 没有可用音频，即返回 False）时**不会**调
      - ``on_audio_finish``：播完 / 播放出错都调一次（用来把立绘切回待机）；返回 False 时也不调
    """
    global _IS_PLAYING
    if not _SOUND_LOCK.acquire(blocking=False):
        _log("[TTS] 正在播报，跳过开机问候")
        return False
    try:
        if synth_if_missing:
            path = ensure_greeting_audio(lang)
        else:
            path = greeting_audio_path(lang) if lang in GREETING_TEXTS else None
            if path and not _greeting_saved(lang):
                _log(f"[TTS] 开机问候还没有存档音频（{lang}）：等预热完成再补播")
                path = None
        if not path or not os.path.isfile(path):
            _log(f"[TTS] 开机问候不可用（{lang}），跳过播报")
            _SOUND_LOCK.release()
            return False
        _IS_PLAYING = True
    except Exception:
        _SOUND_LOCK.release()
        raise

    def _run():
        global _IS_PLAYING
        try:
            if on_play is not None:  # 要出声了 → 通知 UI 切「说话」立绘
                try:
                    on_play()
                except Exception as err:
                    _log(f"[TTS] on_play 回调异常：{err}")
            play_audio(path)
            _log(f"[TTS] 开机问候已播报（{lang}）：{os.path.basename(path)}")
        except Exception as err:
            _log(f"[TTS] 开机问候播放失败：{err}")
        finally:
            _IS_PLAYING = False
            _SOUND_LOCK.release()      # 先放通道，再回调（回调里可能马上又来一单）
            if on_audio_finish is not None:  # 播完 → 立绘切回待机
                try:
                    on_audio_finish()
                except Exception as err:
                    _log(f"[TTS] on_audio_finish 回调异常：{err}")

    threading.Thread(target=_run, name="tts-greeting", daemon=True).start()
    return True


def _reset_playback_state() -> None:
    """测试用：清空排队、换一把新锁、丢掉工人线程引用（别让上一条用例的线程串到这一条）。

    注意只换引用不 join 旧线程：旧线程是 daemon，卡在旧队列的 get() 上不会有人再喂它，
    进程退出自动收掉 —— 测试里这么干最省事，也不会在用例之间抢 _SOUND_LOCK。
    """
    global _SOUND_LOCK, _IS_PLAYING, _PLAY_QUEUE, _PLAY_WORKER, _LATEST_GEN, _ACTIVE_JOB
    with _PLAY_WORKER_LOCK:
        _PLAY_WORKER = None
    _PLAY_QUEUE = queue.Queue()
    _SOUND_LOCK = threading.Lock()
    _IS_PLAYING = False
    with _STATE_LOCK:
        _LATEST_GEN = 0
        _ACTIVE_JOB = None
    tts_service.reset_user_waiting()


def clear_history_audio():
    if not os.path.isdir(OUTPUT_DIR):
        return
    all_files = os.listdir(OUTPUT_DIR)
    for fname in all_files:
        full_path = os.path.join(OUTPUT_DIR, fname)
        # 跳过子目录：cache（合成缓存）和 permanent（固定问候音频）都永久保留，不删
        if os.path.isdir(full_path) and fname in ("cache", "permanent"):
            continue
        if os.path.isfile(full_path) and full_path.endswith(".wav"):
            try:
                os.remove(full_path)
            except Exception as err:
                _log(f"[TTS清理临时音频失败 {fname}: {err}")
    _log("[TTS启动清理：临时音频已删除，持久缓存与固定问候音频保留")