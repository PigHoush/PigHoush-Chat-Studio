# -*- coding: utf-8 -*-
"""PigHoush Chat Studio —— 本地语音识别（ASR）。

- 复用内置 Whisper-large-v3-turbo（本地快照，离线运行，不联网下载）。
- 懒加载单例：首次口述时加载，之后复用；模型路径可在 `config.json` 的
  `asr.model_path` 覆盖，默认指向本工程内 `models/asr/` 的本地快照。
- 音频约定为 16kHz 单声道 PCM WAV（前端重采样后上传）；标准库 `wave` 解码，
  不依赖额外音频后端；非 16kHz 时兜底用 torchaudio 重采样。
"""
import io
import threading
import wave
from pathlib import Path
from typing import Optional, Tuple

import numpy as np

BASE_DIR = Path(__file__).resolve().parent

# 默认复用本工程内已缓存的本地快照（自包含，不依赖兄弟工程目录）；
# 路径相对工程根推导，整体搬目录后仍可用，不写死盘符。
_DEFAULT_MODEL = (
    BASE_DIR / "models" / "asr"
    / "models--openai--whisper-large-v3-turbo"
    / "snapshots" / "41f01f3fe87f28c78e2fbf8b568835947dd65ed9"
)

_lock = threading.Lock()
_processor = None
_model = None
_status = {"state": "unloaded", "msg": ""}


def _resolve_path(cfg_path: str) -> Path:
    p = Path(cfg_path) if cfg_path else _DEFAULT_MODEL
    if not p.is_absolute():
        p = BASE_DIR / p
    return p


def available(model_path: str = "") -> Tuple[bool, str]:
    p = _resolve_path(model_path)
    if p.exists():
        return True, str(p)
    return False, f"未找到 ASR 模型：{p}"


def _load(model_path: str = "") -> None:
    global _processor, _model
    if _model is not None:
        return
    with _lock:
        if _model is not None:
            return
        ok, info = available(model_path)
        if not ok:
            raise FileNotFoundError(info)
        _status["state"] = "loading"
        _status["msg"] = "正在加载本地语音识别模型…"

        import os
        import torch
        from transformers import WhisperProcessor, WhisperForConditionalGeneration

        os.environ.setdefault("HF_HUB_OFFLINE", "1")
        os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
        dev = "cuda" if torch.cuda.is_available() else "cpu"
        dtype = torch.float16 if dev == "cuda" else torch.float32
        _processor = WhisperProcessor.from_pretrained(info)
        _model = WhisperForConditionalGeneration.from_pretrained(
            info, dtype=dtype
        ).to(dev)
        _status["state"] = "loaded"
        _status["msg"] = f"已加载（{dev}）"


def _decode_wav(audio_bytes: bytes, target_sr: int = 16000) -> np.ndarray:
    wf = wave.open(io.BytesIO(audio_bytes), "rb")
    try:
        n = wf.getnframes()
        sr = wf.getframerate()
        ch = wf.getnchannels()
        sw = wf.getsampwidth()
        raw = wf.readframes(n)
    finally:
        wf.close()

    if sw == 2:
        pcm = np.frombuffer(raw, dtype=np.int16)
    elif sw == 1:
        pcm = (np.frombuffer(raw, dtype=np.uint8).astype(np.int16) - 128) * 256
    else:
        pcm = np.frombuffer(raw, dtype=np.int32).astype(np.int16)

    if ch > 1:
        pcm = pcm.reshape(-1, ch).mean(axis=1).astype(np.int16)

    audio = pcm.astype(np.float32) / 32768.0
    if sr != target_sr:
        import torch
        import torchaudio

        audio = torchaudio.functional.resample(
            torch.from_numpy(audio), sr, target_sr
        ).numpy()
    return audio


def transcribe(
    audio_bytes: bytes,
    model_path: str = "",
    language: Optional[str] = None,
    sample_rate: int = 16000,
) -> dict:
    _load(model_path)
    if not audio_bytes:
        raise ValueError("音频内容为空")

    audio = _decode_wav(audio_bytes, sample_rate)
    inputs = _processor(audio, sampling_rate=sample_rate, return_tensors="pt")
    feats = inputs.input_features.to(_model.device, dtype=_model.dtype)

    kw: dict = {}
    if language and language != "auto":
        kw["language"] = language

    out = _model.generate(feats, **kw)
    text = _processor.batch_decode(out, skip_special_tokens=True)[0].strip()
    return {"text": text, "language": language or "auto", "sr": sample_rate}


def status(model_path: str = "") -> dict:
    ok, info = available(model_path)
    if _model is not None:
        msg = _status["msg"]
    else:
        msg = info
    return {
        "ready": _model is not None,
        "state": _status["state"],
        "msg": msg,
        "model_path": info,
        "model_exists": ok,
    }
