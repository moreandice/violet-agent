import sys
import os
os.environ["HF_ENDPOINT"] = "https://hf-mirror.com"
import requests
import uuid
import threading
import re
import base64
import hashlib
from concurrent.futures import ThreadPoolExecutor, wait
import torch
from dotenv import load_dotenv
from transformers import AutoTokenizer, AutoModelForSeq2SeqLM
from functools import lru_cache
from core.tts_summary import summarize_for_tts  # 摘要播报（纯文本工具，独立模块）

TTS_SESSION = requests.Session()
DEVICE = "cuda" if torch.cuda.is_available() else "cpu"
MODEL_NAME = "facebook/m2m100_418M"

# 国内直连 huggingface.co 基本连不通（WinError 10060），而模型只要下载过一次
# 就已经在本地缓存里了。所以默认先用 local_files_only 离线加载，失败再走网络。
M2M100_LOCAL_ONLY = os.getenv("M2M100_LOCAL_ONLY", "true").lower() == "true"

_MODEL_KW = dict(
    torch_dtype=torch.float16 if DEVICE == "cuda" else torch.float32,
    device_map="auto" if DEVICE == "cuda" else None,
    low_cpu_mem_usage=True,
    attn_implementation="sdpa",
)


def _load_m2m100(local_only: bool):
    tok = AutoTokenizer.from_pretrained(MODEL_NAME, local_files_only=local_only)
    mdl = AutoModelForSeq2SeqLM.from_pretrained(
        MODEL_NAME, local_files_only=local_only, **_MODEL_KW
    )
    return tok, mdl


try:
    tokenizer, model = _load_m2m100(local_only=M2M100_LOCAL_ONLY)
except Exception as _exc:  # 缓存里没有（第一次运行），退回联网下载
    if not M2M100_LOCAL_ONLY:
        raise
    print(f"[TTS] 本地缓存加载失败，改为联网下载：{type(_exc).__name__}: {_exc}", file=sys.stderr)
    tokenizer, model = _load_m2m100(local_only=False)
if DEVICE == "cpu":
    model.to(DEVICE)
model.eval()

load_dotenv(os.path.join(os.path.dirname(__file__), "..", "config.env"))


TTS_API_URL = os.getenv("TTS_API_URL", "http://127.0.0.1:9880").rstrip("/")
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

def check_api():
    try:
        requests.get(f"{TTS_API_URL}/", timeout=3)
        print(f"[TTS] API 连接正常 -> {TTS_API_URL}")
        return True
    except Exception:
        print(f"[TTS] 无法连接 {TTS_API_URL}")
        return False

# ===== 中日翻译模型 =====
@lru_cache(maxsize=1500)
def local_zh2ja(text: str) -> str:
    if not text.strip():
        return ""
    inputs = tokenizer(text, return_tensors="pt", truncation=True, max_length=512).to(DEVICE)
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

def _tts_cache_path(text: str, lang: str) -> str:
    key = hashlib.md5(f"{text}|{lang}|{PROMPT_TEXT}|{REF_AUDIO}".encode()).hexdigest()
    return os.path.join(CACHE_DIR, f"{key}.wav")

def synthesize(text: str, lang: str) -> str | None:
    cached = _tts_cache_path(text, lang)
    if os.path.exists(cached):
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
    try:
        resp = TTS_SESSION.post(f"{TTS_API_URL}/tts", json=payload, timeout=TTS_TIMEOUT)
        if resp.status_code == 200:
            ct = resp.headers.get("Content-Type", "")
            if "audio" in ct or "octet-stream" in ct or len(resp.content) > 500:
                with open(save_path, "wb") as f:
                    f.write(resp.content)
                with open(cached, "wb") as f:
                    f.write(resp.content)
                _log(f"[TTS生成新音频] {text[:10]}...")
                return save_path
            try:
                data = resp.json()
                b64 = data.get("audio") or data.get("data")
                if b64:
                    with open(save_path, "wb") as f:
                        f.write(base64.b64decode(b64))
                    with open(cached, "wb") as f:
                        f.write(base64.b64decode(b64))
                    return save_path
            except Exception:
                pass
    except Exception as e:
        _log(f"[TTS合成异常 {text[:10]}: {e}")
    return None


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

def clear_history_audio():
    if not os.path.isdir(OUTPUT_DIR):
        return
    all_files = os.listdir(OUTPUT_DIR)
    for fname in all_files:
        full_path = os.path.join(OUTPUT_DIR, fname)
        # 跳过缓存文件夹，永久音频不删除
        if os.path.isdir(full_path) and fname == "cache":
            continue
        if os.path.isfile(full_path) and full_path.endswith(".wav"):
            try:
                os.remove(full_path)
            except Exception as err:
                _log(f"[TTS清理临时音频失败 {fname}: {err}")
    _log("[TTS启动清理：临时音频已删除，持久缓存保留")