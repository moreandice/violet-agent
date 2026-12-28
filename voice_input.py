"""sherpa-onnx 离线流式语音识别：惰性加载 + 边说边出字 + 800ms 能量静音端点（M4-3）。

识别引擎是 sherpa-onnx 的流式 Zipformer（online transducer，模型放在 sherpa-model/ 下，
CPU int8 推理，不用 GPU）。对 UI 只暴露 5 个函数（本模块不碰 Qt；回调来自后台线程，
Qt 侧必须经 pyqtSignal 转回主线程）：

    start_listening(on_partial=None, on_final=None)   按下空格：开一个新会话，后台线程收音
    stop_listening()                                  松开空格：只发"收尾"信号，不阻塞 UI，终稿走 on_final
    cancel_listening()                                ESC：作废本次会话，终稿不再回调
    stop_and_recognize() -> str                       阻塞等终稿并返回（脚本 / voice_input_async 用）
    voice_input_async(callback)                       旧接口兼容：后台线程里等终稿再回调一次

一次会话（一个后台线程干完）：
    惰性取模型 → 开 16k/mono/int16 麦克风流 → 每 100ms 读一块喂 SherpaStreamRecognizer
      ├─ AcceptWaveform 返回 False → PartialResult() 有变化就回调 on_partial（"边说边出字"）
      ├─ AcceptWaveform 返回 True  → 识别器自己断出一句，Result() 取走并累加
      └─ 能量检测：听到过声音之后，连续 800ms 低于阈值（或到达最长时长）→ 跳出循环
    → FinalResult() 拿终稿 → on_final 回调（每次会话最多一次）

SherpaStreamRecognizer 把 sherpa-onnx 的 OnlineRecognizer + stream 包成 Vosk
KaldiRecognizer 的四个方法，所以 _record_loop 的循环和测试里的 FakeRecognizer 都不用改。

断句只看音量（audio_rms），不分辨人声/噪声。说话太轻触发不了端点也没关系——
松开空格照样走 stop_listening() 收尾，识别结果不受影响。
"""

from __future__ import annotations

import json
import math
import struct
import threading
from pathlib import Path
from typing import Callable, Optional

import app_config

SAMPLE_RATE = 16000  # 模型要求 16k 单声道
CHUNK_MS = 100  # 每块 100ms：800ms 静音 = 连续 8 块
FRAMES_PER_CHUNK = SAMPLE_RATE * CHUNK_MS // 1000  # 1600 帧

NO_SPEECH_TEXT = "未检测到语音，请重试"
STOP_TIMEOUT_SECONDS = 5.0

# ---------------------------------------------------------------- 模型（惰性单例）

_model = None
_model_lock = threading.Lock()


def model_path() -> Path:
    return Path(app_config.SHERPA_MODEL_DIR)


def locate_model_files(model_dir) -> tuple[str, str, str, str]:
    """在模型目录里找齐流式 Zipformer 的 4 个文件：(tokens, encoder, decoder, joiner)。

    sherpa-onnx 各家模型的 onnx 文件名不统一（decoder.onnx / encoder.int8.onnx /
    encoder-epoch-99-avg-1.onnx …），所以按前缀找 encoder* / decoder* / joiner*，
    同一类有多个时优先 int8（体积小、CPU 快）。缺文件一律抛 FileNotFoundError。
    """
    d = Path(model_dir)
    tokens = d / "tokens.txt"
    if not tokens.is_file():
        raise FileNotFoundError(
            f"无法识别：Sherpa 模型未找到（{d}）。"
            "请下载 sherpa-onnx-streaming-zipformer-zh-int8-2025-06-30.tar.bz2，"
            "解压到 sherpa-model/ 目录"
        )
    onnx_files = sorted(d.glob("*.onnx"))
    picked: dict[str, str] = {}
    missing: list[str] = []
    for kind in ("encoder", "decoder", "joiner"):
        candidates = [p for p in onnx_files if p.name.startswith(kind)]
        if not candidates:
            missing.append(kind)
            continue
        int8 = [p for p in candidates if "int8" in p.name]
        picked[kind] = str((int8 or candidates)[0])
    if missing:
        raise FileNotFoundError(
            f"无法识别：Sherpa 模型文件不全（{d}），缺少 {' / '.join(missing)} 的 onnx"
        )
    return str(tokens), picked["encoder"], picked["decoder"], picked["joiner"]


def _get_model():
    """返回 sherpa-onnx 流式识别器单例；第一次真要识别时才 import + 读盘（惰性加载）。

    模型目录缺失 / 依赖缺失都抛异常，文案统一以"无法识别"开头，UI 依此判定失败。
    """
    global _model
    if _model is not None:
        return _model
    with _model_lock:
        if _model is None:
            path = model_path()
            if not path.is_dir():
                raise FileNotFoundError(
                    f"无法识别：Sherpa 模型未找到（{path}）。"
                    "请下载 sherpa-onnx-streaming-zipformer-zh-int8-2025-06-30.tar.bz2，"
                    "解压到 sherpa-model/ 目录"
                )
            tokens, encoder, decoder, joiner = locate_model_files(path)
            try:
                import sherpa_onnx
            except ImportError as err:  # pragma: no cover - 依赖缺失的环境
                raise RuntimeError(
                    "无法识别：缺少 sherpa-onnx 依赖，请先执行 pip install sherpa-onnx"
                ) from err
            _model = sherpa_onnx.OnlineRecognizer.from_transducer(
                tokens=tokens,
                encoder=encoder,
                decoder=decoder,
                joiner=joiner,
                num_threads=2,
                sample_rate=SAMPLE_RATE,
                feature_dim=80,
                enable_endpoint_detection=True,
                rule1_min_trailing_silence=2.4,
                rule2_min_trailing_silence=1.2,
                rule3_min_utterance_length=300,  # 说满 300s 才强断；真正的兜底是 VOICE_MAX_SECONDS
                decoding_method="greedy_search",
                provider="cpu",
            )
    return _model


def reset_model() -> None:
    """测试专用：清掉模型单例（下次识别重新加载）。"""
    global _model
    with _model_lock:
        _model = None


# ---------------------------------------------------------------- 纯函数（好单测）


def parse_partial(raw: str) -> str:
    """解析 PartialResult() 的 JSON → 去空格的中间文本；坏 JSON / 缺字段一律返回 ""。"""
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return ""
    if not isinstance(data, dict):
        return ""
    return str(data.get("partial") or "").replace(" ", "")


def parse_final(raw: str) -> str:
    """解析 Result() / FinalResult() 的 JSON → 去空格（词间空格）的终稿文本；容错同 parse_partial。"""
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return ""
    if not isinstance(data, dict):
        return ""
    return str(data.get("text") or "").replace(" ", "")


def audio_rms(chunk: bytes) -> float:
    """int16 单声道 PCM 的均方根能量（0 ~ 32768）。空块 / 奇数长度都安全。"""
    if not chunk:
        return 0.0
    n = len(chunk) // 2
    if n <= 0:
        return 0.0
    samples = struct.unpack(f"<{n}h", chunk[: n * 2])
    return math.sqrt(sum(s * s for s in samples) / n)


def pcm16_to_float(chunk: bytes) -> list[float]:
    """int16 单声道 PCM（bytes）→ [-1, 1) 的 float 列表：sherpa-onnx 的 accept_waveform 吃这个。"""
    if not chunk:
        return []
    n = len(chunk) // 2
    if n <= 0:
        return []
    return [s / 32768.0 for s in struct.unpack(f"<{n}h", chunk[: n * 2])]


class EndpointDetector:
    """能量静音端点：先"听到过声音"，其后连续 silence_ms 毫秒低于阈值才算说完。

    不是 VAD：只看音量，不分辨人声/噪声。所以
    - 环境吵 → 调高 VOICE_ENERGY_THRESHOLD 或调大 VOICE_SILENCE_MS；
    - 说话轻 → 可能一直触发不了，松开空格手动收尾即可（不影响识别文本）。
    """

    def __init__(
        self,
        chunk_ms: int = CHUNK_MS,
        silence_ms: int = 800,
        threshold: float = 400.0,
    ) -> None:
        self.chunk_ms = max(1, int(chunk_ms))
        self.silence_chunks = max(1, math.ceil(silence_ms / self.chunk_ms))
        self.threshold = float(threshold)
        self.voiced = False  # 是否已经听到过"有声"块（避免刚按下就断句）
        self.silence_run = 0  # 已连续静音的块数
        self.total_ms = 0  # 已收音的时长（给最长时长兜底用）

    def feed(self, chunk: bytes) -> bool:
        """喂一个音频块；返回 True 表示"这一句说完了"（或需要人工收尾）。"""
        self.total_ms += self.chunk_ms
        if audio_rms(chunk) >= self.threshold:
            self.voiced = True
            self.silence_run = 0
            return False
        if self.voiced:
            self.silence_run += 1
        return self.silence_run >= self.silence_chunks


# ---------------------------------------------------------------- 麦克风流


class _MicStream:
    """pyaudio 录音流的薄封装：只暴露 read(n) / close()，测试可注入假流。"""

    def __init__(self) -> None:
        import pyaudio

        self._pa = pyaudio.PyAudio()
        try:
            self._stream = self._pa.open(
                format=pyaudio.paInt16,
                channels=1,
                rate=SAMPLE_RATE,
                input=True,
                frames_per_buffer=FRAMES_PER_CHUNK,
            )
            self._stream.start_stream()
        except Exception:
            self._pa.terminate()
            raise

    def read(self, frames: int) -> bytes:
        return self._stream.read(frames, exception_on_overflow=False)

    def close(self) -> None:
        try:
            self._stream.stop_stream()
            self._stream.close()
        finally:
            self._pa.terminate()


def _open_stream():
    """开麦克风（模块级函数 = 测试的注入点）。"""
    return _MicStream()


# sherpa-onnx 的 OnlineRecognizer 是会话之间共用的（stream 才是每个会话一个），
# 同一时刻只让一个线程碰它：正常只有一个会话，只有"连按空格"时新旧线程会重叠几毫秒。
_decode_lock = threading.Lock()


def _make_recognizer(model):
    """建识别器（模块级函数 = 测试的注入点）：sherpa 识别器包成 Vosk 风格接口。"""
    return SherpaStreamRecognizer(model)


class SherpaStreamRecognizer:
    """把 sherpa-onnx 的 OnlineRecognizer + stream 包成 Vosk ``KaldiRecognizer`` 的四个方法。

    这样 _record_loop 的循环一行都不用改，tests/test_voice.py 的 FakeRecognizer 也还是同一套接口。
    语义对照：

        AcceptWaveform(chunk)  喂一块 100ms 音频并解码；识别器自己断出句尾时返回 True
        PartialResult()        {"partial": 当前这句的半成品}   —— 边说边出字
        Result()               {"text": 刚断出来的那一句}      —— AcceptWaveform 返回 True 后取
        FinalResult()          {"text": 剩下还没收尾的部分}    —— 收尾（松开空格/静音端点）时取
    """

    def __init__(self, recognizer, sample_rate: int = SAMPLE_RATE) -> None:
        self._rec = recognizer
        self._rate = sample_rate
        self._stream = recognizer.create_stream()
        self._piece = ""  # 最近一次端点断出来的句子，等 Result() 取走

    def AcceptWaveform(self, chunk: bytes) -> bool:
        samples = pcm16_to_float(chunk)
        if not samples:
            return False
        with _decode_lock:  # 模型是所有会话共用的，连按空格时新旧线程可能重叠几毫秒
            self._stream.accept_waveform(self._rate, samples)
            while self._rec.is_ready(self._stream):
                self._rec.decode_stream(self._stream)
            if not self._rec.is_endpoint(self._stream):
                return False
            self._piece = (self._rec.get_result(self._stream) or "").strip()
            self._rec.reset(self._stream)
        return True

    def PartialResult(self) -> str:
        with _decode_lock:
            return json.dumps({"partial": self._rec.get_result(self._stream) or ""})

    def Result(self) -> str:
        piece, self._piece = self._piece, ""
        return json.dumps({"text": piece})

    def FinalResult(self) -> str:
        with _decode_lock:
            while self._rec.is_ready(self._stream):
                self._rec.decode_stream(self._stream)
            text = self._rec.get_result(self._stream) or ""
            self._rec.reset(self._stream)
        return json.dumps({"text": text})


# ---------------------------------------------------------------- 会话与收音线程


class _Session:
    """一次"按下空格 → 出终稿"的会话。

    后台线程只读 stop_event / cancelled；主线程只改这两个标志（cancelled 在 lock 里改）。
    text 只在 finished 置位前写入，主线程等 finished 之后再读，不用额外加锁。
    """

    def __init__(
        self,
        on_partial: Optional[Callable[[str], None]] = None,
        on_final: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.on_partial = on_partial
        self.on_final = on_final
        self.stop_event = threading.Event()  # 松开空格 / 取消 / 超时
        self.finished = threading.Event()  # 后台线程已收尾（text 可读）
        self.lock = threading.Lock()
        self.cancelled = False
        self.delivered = False  # on_final 是否已交付（保证每次会话最多回调一次）
        self.text = ""
        self.partial = ""


def _emit(callback: Optional[Callable[[str], None]], text: str) -> None:
    """调回调；回调（UI 信号）抛异常不能把录音线程弄死。"""
    if callback is None:
        return
    try:
        callback(text)
    except Exception:
        pass


def _friendly_error(err: Exception) -> str:
    """"无法识别：…" 统一文案：模型缺失/依赖缺失原样透传，其余异常补类型名。"""
    text = str(err).strip()
    if text.startswith("无法识别"):
        return text
    name = type(err).__name__
    return f"无法识别：{name}: {text}" if text else f"无法识别：{name}"


def _record_loop(session: _Session) -> None:
    """后台线程主体：收音 → 增量识别回调 → 断句 → FinalResult → on_final。"""
    stream = None
    recognizer = None
    text = ""
    try:
        recognizer = _make_recognizer(_get_model())
        stream = _open_stream()
        detector = EndpointDetector(
            silence_ms=app_config.VOICE_SILENCE_MS,
            threshold=app_config.VOICE_ENERGY_THRESHOLD,
        )
        max_ms = app_config.VOICE_MAX_SECONDS * 1000
        while not session.stop_event.is_set():
            chunk = stream.read(FRAMES_PER_CHUNK)
            if not chunk:  # 麦克风流断了：当正常收尾
                break
            if recognizer.AcceptWaveform(chunk):
                # 识别器自己断出一句（句尾端点）：取走累加，partial 归零
                piece = parse_final(recognizer.Result())
                if piece:
                    text += piece
                session.partial = ""  # 这一句已经收走，下一句的半成品重新开始比
            else:
                partial = parse_partial(recognizer.PartialResult())
                if partial and partial != session.partial:
                    session.partial = partial
                    _emit(session.on_partial, text + partial)
            if detector.feed(chunk) or detector.total_ms >= max_ms:
                break
        tail = parse_final(recognizer.FinalResult())
        if tail:
            text += tail
    except Exception as err:  # 模型缺失 / 麦克风打不开 / 识别器异常
        text = _friendly_error(err)
    finally:
        if stream is not None:
            try:
                stream.close()
            except Exception:
                pass

    final_text = text.strip() or NO_SPEECH_TEXT
    with session.lock:
        cancelled = session.cancelled
        deliver = (not cancelled) and (not session.delivered)
        if deliver:
            session.delivered = True
        session.text = "" if cancelled else final_text
    if deliver:
        _emit(session.on_final, session.text)
    session.finished.set()


# ---------------------------------------------------------------- 对外接口

_state_lock = threading.Lock()
_session: Optional[_Session] = None
_last_text = ""


def start_listening(
    on_partial: Optional[Callable[[str], None]] = None,
    on_final: Optional[Callable[[str], None]] = None,
) -> None:
    """按下空格：开一个新会话（上一次若还没收尾，先作废，保证结果不串台）。"""
    global _session, _last_text
    with _state_lock:
        old = _session
        if old is not None and not old.finished.is_set():
            with old.lock:
                old.cancelled = True
            old.stop_event.set()
        _last_text = ""
        session = _Session(on_partial=on_partial, on_final=on_final)
        _session = session
    threading.Thread(
        target=_record_loop, args=(session,), daemon=True, name="voice-input"
    ).start()


def stop_listening() -> None:
    """松开空格：只发"收尾"信号（不阻塞 UI）；终稿会经 on_final 送回。"""
    session = _session
    if session is not None:
        session.stop_event.set()


def cancel_listening() -> None:
    """ESC：作废当前会话——线程照常退出，但终稿不再回调。"""
    global _session
    with _state_lock:
        session = _session
        _session = None
    if session is not None:
        with session.lock:
            session.cancelled = True
        session.stop_event.set()


def stop_and_recognize() -> str:
    """阻塞等当前会话收尾并返回终稿（脚本 / voice_input_async 用；UI 走 on_final）。"""
    global _last_text
    session = _session
    if session is None:
        return _last_text or NO_SPEECH_TEXT
    session.stop_event.set()
    session.finished.wait(timeout=STOP_TIMEOUT_SECONDS)
    text = session.text or NO_SPEECH_TEXT
    _last_text = text
    return text


def voice_input_async(callback: Callable[[str], None]) -> None:
    """旧接口兼容：后台线程里等终稿，再回调一次（没传 on_final 的调用方用它）。"""

    def task() -> None:
        callback(stop_and_recognize())

    threading.Thread(target=task, daemon=True, name="voice-input-cb").start()


def reset_state() -> None:
    """测试专用：清掉模型单例与会话状态。"""
    global _session, _last_text
    with _state_lock:
        _session = None
        _last_text = ""
    reset_model()
