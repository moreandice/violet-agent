import vosk
import json
import threading
import os
from pathlib import Path

_MODEL_PATH = str(Path(__file__).parent / "vosk-model" / "vosk-model-small-cn-0.22")

if not os.path.exists(_MODEL_PATH):
    raise FileNotFoundError(
        f"Vosk模型未找到: {_MODEL_PATH}\n"
        f"请下载 vosk-model-small-cn-0.22.zip 解压到 vosk-model 目录"
    )

_model = vosk.Model(_MODEL_PATH)

_recording = False
_audio_buffer = []


def _record_thread():
    """后台持续收音，存入缓冲区"""
    import pyaudio
    global _recording, _audio_buffer

    p = pyaudio.PyAudio()
    stream = p.open(
        format=pyaudio.paInt16, channels=1, rate=16000,
        input=True, frames_per_buffer=4096,
    )
    stream.start_stream()

    while _recording:
        data = stream.read(4096, exception_on_overflow=False)
        _audio_buffer.append(data)

    stream.stop_stream()
    stream.close()
    p.terminate()


def start_listening():
    """开始收音"""
    global _recording, _audio_buffer
    _recording = True
    _audio_buffer = []
    threading.Thread(target=_record_thread, daemon=True).start()


def stop_and_recognize() -> str:
    """停止收音并识别"""
    global _recording, _audio_buffer
    _recording = False

    if not _audio_buffer:
        return "未检测到语音，请重试"

    rec = vosk.KaldiRecognizer(_model, 16000)
    for chunk in _audio_buffer:
        rec.AcceptWaveform(chunk)
    result = json.loads(rec.FinalResult())
    text = result.get("text", "").strip().replace(" ", "")
    print(f"[语音输入] 识别结果：{text}")
    return text if text else "未检测到语音，请重试"


def voice_input_async(callback):
    def task():
        res = stop_and_recognize()
        callback(res)
    threading.Thread(target=task, daemon=True).start()
