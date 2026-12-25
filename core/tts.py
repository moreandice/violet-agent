"""GPT-SoVITS 语音合成 + 中→日翻译（m2m100）。

两条重要约定（都是"启动速度"踩出来的）：
1. **本模块 import 必须是毫秒级的**：m2m100（418M）改成惰性加载（见 `_get_m2m`）。
   以前模块一被 import 就加载模型（实测 19s），而 main.py 要在这之前把 GPT-SoVITS
   拉起来（冷启动 ~34s），两段等待只能串行；现在 import 完立刻拉起，两者并行。
2. **冷启动不是失败**：服务没起来时 synthesize() 先等它就绪（预算 TTS_READY_TIMEOUT）
   再重试一次；就绪后 warm_up() 先合成固定问候语，垫掉"首句 ~15s"的固定开销，
   并把音频永久存到 tts_output/permanent/（每次开机第一句用它，不清除）；
   播报由 announce_greeting() 负责（main.py 的看门线程在 warm_up() 之后调用）。
"""

import sys
import os
os.environ["HF_ENDPOINT"] = "https://hf-mirror.com"
import requests
import uuid
import threading
import re
import base64
import hashlib
import shutil
import time
from concurrent.futures import ThreadPoolExecutor, wait
from dotenv import load_dotenv
from functools import lru_cache

from core import tts_service
from core.tts_summary import summarize_for_tts  # 摘要播报（纯文本工具，独立模块）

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


TTS_POOL = ThreadPoolExecutor(max_workers=2)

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
    ja_text = ja_text.replace("大佐", "少佐")
    return ja_text

def _split_sentences(text: str) -> list:
    parts = re.split(r'(?<=[。！？])', text)
    return [p.strip() for p in parts if p.strip()]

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

def _tts_cache_path(text: str, lang: str) -> str:
    key = hashlib.md5(f"{text}|{lang}|{PROMPT_TEXT}|{REF_AUDIO}".encode()).hexdigest()
    return os.path.join(CACHE_DIR, f"{key}.wav")

def synthesize(text: str, lang: str, use_cache: bool = True) -> str | None:
    """调 GPT-SoVITS 合成一段文本 → 返回 wav 路径；失败返回 None。

    use_cache=False 跳过缓存直接合成（预热专用：GPU 冷进程的第一句要 ~15s，
    缓存命中垫不掉这个开销）。
    连接失败且服务还在冷启动窗口内：等它就绪（预算见 TTS_READY_TIMEOUT）再重试一次 ——
    这样"刚启动就问了一句"不会再直接掉进降级分支。
    """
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
        "top_k": 10,
        "top_p": 0.7,
        "temperature": 0.6,
        "text_split_method": "cut2",
        "speed_factor": 1.15,
        "media_type": "wav",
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
            with open(save_path, "wb") as f:
                f.write(resp.content)
            with open(cached, "wb") as f:
                f.write(resp.content)
            _log(f"[TTS生成新音频] {text[:10]}...")
            _mark_warmed()
            return save_path
        try:
            data = resp.json()
            b64 = data.get("audio") or data.get("data")
            if b64:
                with open(save_path, "wb") as f:
                    f.write(base64.b64decode(b64))
                with open(cached, "wb") as f:
                    f.write(base64.b64decode(b64))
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


def ensure_greeting_audio(lang: str = "zh", force: bool = False) -> str | None:
    """保证固定问候语（「客人您好，有什么可以帮助您？」）的音频已生成并永久保存。

    - 已经存过（permanent/greeting_{lang}.wav 非空）且 force=False → 直接复用，
      以后每次开机都不用为它再花 3~4 秒
    - 没存过 / force=True → 调 GPT-SoVITS 合成（use_cache=False：必须真跑一次推理，
      才垫得掉新进程"首句 ~15s"的固定开销），原子落盘（先写 .tmp 再 os.replace）
    返回 wav 路径；lang 不支持 / 合成失败 → None。
    """
    text = GREETING_TEXTS.get(lang)
    if not text:
        return None
    dest = greeting_audio_path(lang)
    if not force and os.path.isfile(dest) and os.path.getsize(dest) > 0:
        _log(f"[TTS] 固定问候音频复用（{lang}）：{os.path.basename(dest)}")
        return dest
    wav = synthesize(text, lang, use_cache=False)
    if not wav or not os.path.isfile(wav):
        return None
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


def warm_up() -> float | None:
    """服务就绪后先合成固定问候语，把"首句固定开销"从用户身上挪到启动阶段。

    固定问候语只有中文一版「客人您好，有什么可以帮助您？」——每次启动 runtime.tts_lang 都是 zh
    （/ja 只在当次会话内切、不落盘），开机永远不会播日语，所以不再预合成日文版。
    每次开机都真合成一遍（force=True）：新起的 GPT-SoVITS 进程第一句 ~15s（cuDNN 自动调优
    + 参考音频特征提取），必须真跑一次才垫得掉；顺带刷新 tts_output/permanent/ 里的存档
    （clear_history_audio 不清它）。返回本次预热耗时（秒）；已预热过 / 失败 → None。
    """
    if _WARMED:
        return None
    _mark_warmed()  # 先占位：并发时只预热一次
    t0 = time.monotonic()
    if ensure_greeting_audio("zh", force=True) is None:
        _log("[TTS] 预热失败：服务可能没起来（不影响文字回复，首句朗读会慢一点）")
        return None
    return time.monotonic() - t0


def play_audio(file_path: str):
    if not file_path or not os.path.exists(file_path):
        return
    try:
        from playsound import playsound
        # 修改：使用阻塞播放，播完函数才返回，解决多音频重叠
        playsound(file_path)
        return
    except Exception:
        pass
    try:
        import winsound
        # SND_SYNC同步阻塞
        winsound.PlaySound(file_path, winsound.SND_FILENAME | winsound.SND_SYNC)
    except Exception:
        pass

def translate_for_tts(text: str, target_lang: str):
    
    if target_lang == "ja" and not any('\u3040' <= c <= '\u30ff' for c in text):
        ja_text, lang = _translate_zh_to_ja(text)
        _log(f"[TTS翻译] {ja_text[:60]}...")
        return ja_text, lang
    return text, target_lang

# 全局互斥锁，放在文件靠前位置（不要写在函数里面）
_IS_PLAYING = False


def speak(text: str, lang: str = "zh", on_play=None, on_audio_finish=None):
    global _IS_PLAYING
    # 如果正在播放，直接忽略新语音，同时执行回调防止UI卡死
    if _IS_PLAYING:
        _log("[TTS] 忙，忽略本次语音请求")
        if on_audio_finish:
            on_audio_finish()
        return

    def _run_task():
        global _IS_PLAYING
        _IS_PLAYING = True
        try:
            # 翻译处理
            target_text, actual_lang = translate_for_tts(text, lang)
            sentence_list = [s.strip() for s in _split_sentences(target_text) if len(s.strip())>3]
            if not sentence_list:
                _log("[TTS]过滤之后没有有效句子，跳过合成")
                return
            # 所有句子并行提交任务
            future_map = {}
            for idx, seg in enumerate(sentence_list):
                fut = TTS_POOL.submit(synthesize, seg, actual_lang)
                future_map[fut] = idx
            # 等待全部分句合成完成
            done, _ = wait(future_map)
            # 按原文顺序整理音频
            audio_order = [None] * len(sentence_list)
            for fut in done:
                idx = future_map[fut]
                audio_order[idx] = fut.result()
            audio_list = [p for p in audio_order if p is not None]
            if not audio_list:
                _log("[TTS] 所有音频合成失败")
                return
            # 触发立绘说话动画
            if on_play is not None:
                on_play()
            # 连贯顺序播放，一段播完才下一段，增加异常捕获
            for audio_path in audio_list:
                try:
                    play_audio(audio_path)
                except Exception as e:
                    _log(f"[TTS片段播放异常] {e}")
            _log("[TTS] 全部音频播放完成")
        finally:
            # 无论成功/报错，一定释放锁，执行结束回调切回待机立绘
            _IS_PLAYING = False
            if on_audio_finish is not None:
                on_audio_finish()

    # 后台守护线程运行，不阻塞UI
    threading.Thread(target=_run_task, daemon=True).start()


def announce_greeting(lang: str = "zh") -> bool:
    """开机播报固定问候语：warm_up() 已把音频落盘，这里只负责「播」，0 延迟。

    - 音频已经在 permanent/ 里 → ensure_greeting_audio() 直接返回路径，不再合成；
      没存过（预热没跑到 / 语言不认识）→ 现场合成一次，失败就安静跳过
    - 与 speak() 共用 _IS_PLAYING 锁：问候正在播的这几秒里用户若抢先提问，
      那条回复的语音会被跳过（文字照常上屏），避免两段声音叠在一起
    - play_audio() 是阻塞播放，所以放后台守护线程里跑，调用方立刻返回
    返回 True = 已经开始播报；False = 没播（正忙 / 没有可用音频）。
    """
    global _IS_PLAYING
    if _IS_PLAYING:
        _log("[TTS] 正在播报，跳过开机问候")
        return False
    path = ensure_greeting_audio(lang)
    if not path or not os.path.isfile(path):
        _log(f"[TTS] 开机问候不可用（{lang}），跳过播报")
        return False
    # 在调用线程里先占锁再起线程：函数返回时锁已生效，不给 speak() 留竞态窗口
    _IS_PLAYING = True

    def _run():
        global _IS_PLAYING
        try:
            play_audio(path)
            _log(f"[TTS] 开机问候已播报（{lang}）：{os.path.basename(path)}")
        except Exception as err:
            _log(f"[TTS] 开机问候播放失败：{err}")
        finally:
            _IS_PLAYING = False

    threading.Thread(target=_run, name="tts-greeting", daemon=True).start()
    return True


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