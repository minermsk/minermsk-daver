"""Голосовой ввод: распознавание речи на этой же машине (faster-whisper).

Звук не уходит ни в какие облачные сервисы — так же, как данные банка не уходят в публичные модели.
Браузер присылает WAV (16 кГц, моно), здесь он превращается в текст, а дальше это обычный запрос в чат.
"""
from __future__ import annotations

import importlib.util
import io
import threading
import time
import wave

from core import config

_model = None
_lock = threading.Lock()
_error: str | None = None

# Подсказка распознавателю: слова из нашей предметной области пишутся правильно
PROMPT = ("Давер, платёж, платёжка, контрагент, ООО Альфа, ООО Бета, ООО Гамма, остаток, счёт, ФСЗН, УНП, НДС, "
          "УСН, подоходный налог, повтори последний платёж, хватит ли денег до конца месяца.")


def installed() -> bool:
    return config.VOICE != "off" and importlib.util.find_spec("faster_whisper") is not None \
        and importlib.util.find_spec("numpy") is not None


def status() -> dict:
    if config.VOICE == "off":
        return {"available": False, "reason": "голос выключен настройкой DAVER_VOICE=off"}
    if not installed():
        return {"available": False, "reason": "не установлен распознаватель речи: pip install -r requirements-voice.txt"}
    if _error:
        return {"available": False, "reason": _error}
    return {"available": True, "engine": f"faster-whisper {config.WHISPER_MODEL}", "ready": _model is not None}


def _load():
    global _model, _error
    with _lock:
        if _model is None:
            try:
                from faster_whisper import WhisperModel
                _model = WhisperModel(config.WHISPER_MODEL, device="cpu", compute_type="int8")
                _error = None
            except Exception as e:  # noqa: BLE001
                _error = f"распознаватель не запустился: {type(e).__name__}"
                raise
    return _model


def warm_up() -> None:
    """Загрузить модель заранее, в фоне: первая фраза распознается без ожидания."""
    if installed():
        threading.Thread(target=lambda: _safe(_load), daemon=True).start()


def _safe(fn):
    try:
        fn()
    except Exception:  # noqa: BLE001
        pass


def read_wav(data: bytes):
    import numpy as np
    try:
        with wave.open(io.BytesIO(data)) as w:
            if w.getsampwidth() != 2:
                raise ValueError("нужен 16-битный WAV")
            rate, ch, n = w.getframerate(), w.getnchannels(), w.getnframes()
            pcm = np.frombuffer(w.readframes(n), dtype=np.int16).astype(np.float32) / 32768.0
    except (wave.Error, EOFError) as e:
        raise ValueError("ожидался WAV") from e
    if ch > 1:
        pcm = pcm.reshape(-1, ch).mean(axis=1)
    if rate != 16000:  # браузер обычно уже присылает 16 кГц; на всякий случай — линейная передискретизация
        x = np.linspace(0, len(pcm), int(len(pcm) * 16000 / rate), endpoint=False)
        pcm = np.interp(x, np.arange(len(pcm)), pcm).astype(np.float32)
    return pcm, len(pcm) / 16000


def transcribe(data: bytes) -> dict:
    pcm, seconds = read_wav(data)
    if seconds < 0.3:
        return {"text": "", "seconds": round(seconds, 1), "ms": 0}
    model = _load()
    t0 = time.perf_counter()
    segments, _ = model.transcribe(pcm, language="ru", beam_size=1, vad_filter=True, initial_prompt=PROMPT,
                                   condition_on_previous_text=False)
    text = " ".join(s.text.strip() for s in segments).strip()
    if text.strip(" .") and text.strip(" .").lower() in PROMPT.lower():
        text = ""  # на тишине модель иногда повторяет подсказку — это не речь клиента
    return {"text": text, "seconds": round(seconds, 1), "ms": int((time.perf_counter() - t0) * 1000)}
