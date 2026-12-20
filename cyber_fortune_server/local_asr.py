"""EchoSoul AI 本地极速语音识别引擎（小智同款架构）：
- opuslib 内存直解（<0.1ms/帧，彻底摆脱 ffmpeg 子进程）
- Silero VAD 本地 1~2ms 说话起止检测（超灵敏、零云端超时）
- SenseVoiceSmall int8 本地识别（Apple Silicon M4 上 ~20~40ms 出字，免费离线）
"""

import ctypes.util
import os
from pathlib import Path
import threading
import time
from typing import Optional

import numpy as np

ASR_THREADS = int(os.getenv("ASR_THREADS", "2"))
_DECODE_SEM = threading.Semaphore(int(os.getenv("ASR_MAX_CONCURRENCY", "2")))

BASE_DIR = Path(__file__).resolve().parent
MODELS_DIR = BASE_DIR / "models"
VAD_MODEL_PATH = MODELS_DIR / "silero_vad.onnx"
SENSE_DIR = MODELS_DIR / "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17"
PARA_DIR = MODELS_DIR / "sherpa-onnx-paraformer-zh-2024-03-09"
ASR_ENGINE_PREF = (os.getenv("LOCAL_ASR_ENGINE") or "sensevoice").strip().lower()

# 兼容 macOS Homebrew libopus 路径
_orig_find_library = ctypes.util.find_library


def _patched_find_library(name: str):
    res = _orig_find_library(name)
    if res:
        return res
    if name == "opus":
        for p in ("/opt/homebrew/lib/libopus.dylib", "/usr/local/lib/libopus.dylib"):
            if os.path.exists(p):
                return p
    return None


ctypes.util.find_library = _patched_find_library

try:
    import opuslib
    _HAS_OPUSLIB = True
except Exception:
    opuslib = None
    _HAS_OPUSLIB = False

try:
    import sherpa_onnx
    _HAS_SHERPA = True
except Exception:
    sherpa_onnx = None
    _HAS_SHERPA = False

_RECOGNIZER = None
_ACTIVE_ENGINE = ""


def _has_paraformer() -> bool:
    return (PARA_DIR / "model.int8.onnx").exists() and (PARA_DIR / "tokens.txt").exists()


def _has_sensevoice() -> bool:
    return (SENSE_DIR / "model.int8.onnx").exists() and (SENSE_DIR / "tokens.txt").exists()


def is_available() -> bool:
    return (
        _HAS_OPUSLIB
        and _HAS_SHERPA
        and VAD_MODEL_PATH.exists()
        and (_has_paraformer() or _has_sensevoice())
    )


def get_active_engine() -> str:
    return _ACTIVE_ENGINE or ("sensevoice-int8" if (_has_sensevoice() and ASR_ENGINE_PREF != "paraformer") else "paraformer-zh-int8")


def get_recognizer():
    global _RECOGNIZER, _ACTIVE_ENGINE
    if _RECOGNIZER is None and is_available():
        if ASR_ENGINE_PREF != "paraformer" and _has_sensevoice():
            _RECOGNIZER = sherpa_onnx.OfflineRecognizer.from_sense_voice(
                model=str(SENSE_DIR / "model.int8.onnx"),
                tokens=str(SENSE_DIR / "tokens.txt"),
                num_threads=ASR_THREADS,
                use_itn=True,
                language="zh",
            )
            _ACTIVE_ENGINE = "sensevoice-int8"
            print(f"[LOCAL ASR] SenseVoiceSmall int8 loaded ({ASR_THREADS} threads, 2C2G-safe semaphore)")
        elif _has_paraformer():
            _RECOGNIZER = sherpa_onnx.OfflineRecognizer.from_paraformer(
                paraformer=str(PARA_DIR / "model.int8.onnx"),
                tokens=str(PARA_DIR / "tokens.txt"),
                num_threads=ASR_THREADS,
            )
            _ACTIVE_ENGINE = "paraformer-zh-int8"
            print(f"[LOCAL ASR] Paraformer-zh int8 loaded ({ASR_THREADS} threads, 2C2G-safe semaphore)")
    return _RECOGNIZER


class LocalOpusDecoder:
    """进程内 16kHz 单声道 Opus 解码器（零子进程开销）。"""

    def __init__(self, sample_rate: int = 16000, channels: int = 1):
        self.sample_rate = sample_rate
        self.frame_size = sample_rate * 60 // 1000  # 960 samples / 60ms
        self._dec = opuslib.Decoder(sample_rate, channels) if _HAS_OPUSLIB else None

    def decode(self, packet: bytes) -> bytes:
        if not packet or self._dec is None:
            return b""
        try:
            return self._dec.decode(packet, self.frame_size)
        except Exception as exc:
            if not getattr(self, "_err_logged", False):
                self._err_logged = True
                print(f"[OPUSLIB DECODE ERR] len={len(packet)} err={exc}")
            return b""


class LocalVadAsrSession:
    """每条 WebSocket 连接独立的 Silero VAD + SenseVoiceSmall 实时识别会话。"""

    WINDOW_SIZE = 512  # 16kHz 下 32ms/帧

    def __init__(self, threshold: float = 0.38, min_silence_sec: float = 0.68):
        self.decoder = LocalOpusDecoder(16000, 1)
        self._pcm_tail = np.empty(0, dtype=np.float32)
        self._in_speech = False
        self._silence_ms = 0
        self.min_silence_ms = int(min_silence_sec * 1000)
        self.vad = None
        if is_available():
            cfg = sherpa_onnx.VadModelConfig()
            cfg.silero_vad.model = str(VAD_MODEL_PATH)
            cfg.silero_vad.threshold = threshold
            cfg.silero_vad.min_silence_duration = min_silence_sec
            cfg.silero_vad.min_speech_duration = float(os.getenv("VAD_MIN_SPEECH_SEC", "0.08"))
            cfg.silero_vad.max_speech_duration = 25.0
            cfg.sample_rate = 16000
            self.vad = sherpa_onnx.VoiceActivityDetector(cfg, buffer_size_in_seconds=30)
            get_recognizer()

    def feed_pcm16k(self, pcm_bytes: bytes, skip_decode: bool = False) -> list[dict]:
        """喂入 16kHz int16 PCM，返回 [{'text','ms','emotion','event','samples'}, ...] 列表。
        当 skip_decode=True（如已切换至云端火山 Seed-ASR 2.0）时，仅运行 ~1ms Silero VAD 切分，彻底跳过本地 SenseVoice CPU 推理。"""
        if not pcm_bytes or self.vad is None:
            return []
        rec = None if skip_decode else get_recognizer()
        if (not skip_decode) and rec is None:
            return []
        samples = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32) / 32768.0
        if self._pcm_tail.size > 0:
            samples = np.concatenate([self._pcm_tail, samples])

        pos = 0
        total = samples.size
        results: list[dict] = []
        while pos + self.WINDOW_SIZE <= total:
            frame = samples[pos : pos + self.WINDOW_SIZE]
            pos += self.WINDOW_SIZE
            self.vad.accept_waveform(frame)
            while not self.vad.empty():
                seg = self.vad.front
                seg_samples = np.array(seg.samples, dtype=np.float32) if seg.samples is not None else np.empty(0, dtype=np.float32)
                self.vad.pop()
                if seg_samples.size < 3200:  # <200ms 杂音忽略
                    continue
                if skip_decode:
                    results.append({"text": "", "ms": 0.0, "emotion": "", "event": "", "samples": seg_samples})
                    continue
                t0 = time.monotonic()
                with _DECODE_SEM:
                    s = rec.create_stream()
                    s.accept_waveform(16000, seg_samples)
                    rec.decode_stream(s)
                text = (s.result.text or "").strip()
                emo = (getattr(s.result, "emotion", "") or "").strip("<|>")
                evt = (getattr(s.result, "event", "") or "").strip("<|>")
                ms = (time.monotonic() - t0) * 1000
                # 保留有效中文/文本，或显著非语音事件（咳嗽/打喷嚏/笑声/哭声）
                is_special_evt = evt in ("Cough", "Sneeze", "Laughter", "Cry")
                if text or is_special_evt:
                    results.append({"text": text, "ms": ms, "emotion": emo, "event": evt, "samples": seg_samples})
        self._pcm_tail = samples[pos:]
        return results

    def reset(self) -> None:
        self._pcm_tail = np.empty(0, dtype=np.float32)
        self._in_speech = False
        self._silence_ms = 0
        if self.vad is not None:
            self.vad.reset()
