"""EchoSoul AI 火山 Seed-TTS 3.0 双向流式 WebSocket 合成器（零 ffmpeg，内存直转 24kHz Opus + 16kHz AEC3 参考音）。"""

import asyncio
import base64
import ctypes.util
import json
import os
import time
import urllib.parse
import uuid
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np
import websockets

# 兼容 macOS Homebrew libopus 路径
_orig_find = ctypes.util.find_library


def _patched_find(name: str):
    r = _orig_find(name)
    if r:
        return r
    if name == "opus":
        for p in ("/opt/homebrew/lib/libopus.dylib", "/usr/local/lib/libopus.dylib"):
            if os.path.exists(p):
                return p
    return None


ctypes.util.find_library = _patched_find

try:
    import opuslib
    _HAS_OPUSLIB = True
except Exception:
    opuslib = None
    _HAS_OPUSLIB = False

SAMPLE_RATE_OUT = 24000
FRAME_SAMPLES_24K = 1440  # 60ms @ 24kHz
FRAME_BYTES_24K = FRAME_SAMPLES_24K * 2  # int16
SOFT_GAIN = 0.80  # 柔和增益防 MAX98357A 削波失真


def is_available() -> bool:
    return _HAS_OPUSLIB


def _pcm24k_to_16k(pcm24_i16: np.ndarray) -> bytes:
    """轻量 24kHz -> 16kHz 线性重采样（供 WebRTC AEC3 参考流使用，零子进程）。"""
    if pcm24_i16.size == 0:
        return b""
    n_out = int(pcm24_i16.size * 2 // 3)
    if n_out <= 0:
        return b""
    x_old = np.linspace(0.0, 1.0, pcm24_i16.size, endpoint=False)
    x_new = np.linspace(0.0, 1.0, n_out, endpoint=False)
    y = np.interp(x_new, x_old, pcm24_i16.astype(np.float32))
    return np.clip(y, -32768, 32767).astype(np.int16).tobytes()


class SeedTtsBidirectionSession:
    """单轮对话专用的火山 Seed-TTS 3.0 双向流式会话。"""

    def __init__(
        self,
        api_key: str,
        voice_id: str,
        language_code: str = "auto",
        speed: float = 1.0,
        volume: float = 1.0,
        pitch: int = 0,
        instructions: Optional[List[str]] = None,
        pcm_gain: float = SOFT_GAIN,
        dialect_boost: bool = False,
        fidelity_boost: bool = True,
    ):
        self.api_key = (api_key or "").strip()
        self.voice_id = urllib.parse.quote((voice_id or "multi_female_xiaohe_taiwan_v3_uranus_bigtts").strip(), safe="")
        self.language_code = (language_code or "auto").strip()
        self.speed = max(0.5, min(2.0, float(speed)))
        self.volume = max(0.5, min(2.0, float(volume)))
        self.pitch = max(-12, min(12, int(pitch)))
        self.instructions = list(instructions or [])
        self.pcm_gain = max(0.15, min(1.0, float(pcm_gain)))
        self.dialect_boost = bool(dialect_boost)
        self.fidelity_boost = bool(fidelity_boost)
        self.url = f"wss://voice.cn-beijing.volces.com/api/v3/text-to-speech/{self.voice_id}/streaming-input"
        self.ws: Optional[Any] = None
        self._enc = opuslib.Encoder(SAMPLE_RATE_OUT, 1, opuslib.APPLICATION_AUDIO) if _HAS_OPUSLIB else None
        if self._enc is not None:
            try:
                self._enc.bitrate = 40000
            except Exception:
                pass
        self._pcm_buf = bytearray()
        self._closed = False

    async def connect(self) -> None:
        hdrs = {"X-Api-Key": self.api_key, "X-Request-Id": str(uuid.uuid4())}
        self.ws = await websockets.connect(self.url, additional_headers=hdrs, open_timeout=6, max_size=4 * 1024 * 1024)
        init_payload: Dict[str, Any] = {
            "event": "init",
            "model_id": "doubao-seed-tts-3.0",
            "language_code": self.language_code,
            "output_format": {"format": "pcm", "sample_rate": SAMPLE_RATE_OUT},
            "voice_settings": {
                "speed": self.speed,
                "volume": self.volume,
                "pitch": self.pitch,
                "fidelity_boost": self.fidelity_boost,
                "dialect_boost": self.dialect_boost,
                "instructions": self.instructions,
            },
            "enable_inline_tag": True,
        }
        await self.ws.send(json.dumps(init_payload, ensure_ascii=False))
        ready_raw = await asyncio.wait_for(self.ws.recv(), timeout=6.0)
        ready = json.loads(ready_raw)
        if ready.get("event") != "ready":
            raise RuntimeError(f"Seed-TTS WS 未就绪: {ready}")

    async def send_text(self, content: str) -> None:
        if self.ws is None or self._closed or not content:
            return
        await self.ws.send(json.dumps({"event": "text", "content": content}, ensure_ascii=False))

    async def finish_input(self) -> None:
        if self.ws is None or self._closed:
            return
        await self.ws.send(json.dumps({"event": "close"}))

    async def interrupt(self) -> None:
        if self.ws is None or self._closed:
            return
        self._closed = True
        try:
            await self.ws.send(json.dumps({"event": "interrupt"}))
        except Exception:
            pass
        try:
            await self.ws.close()
        except Exception:
            pass

    def _encode_chunk(self, pcm_bytes: bytes, flush: bool = False) -> Tuple[List[bytes], bytes]:
        if pcm_bytes:
            self._pcm_buf.extend(pcm_bytes)
        packets: List[bytes] = []
        ref_parts: List[bytes] = []
        while len(self._pcm_buf) >= FRAME_BYTES_24K:
            raw = bytes(self._pcm_buf[:FRAME_BYTES_24K])
            del self._pcm_buf[:FRAME_BYTES_24K]
            arr = np.frombuffer(raw, dtype=np.int16).astype(np.float32) * self.pcm_gain
            arr_i16 = np.clip(arr, -32768, 32767).astype(np.int16)
            packets.append(self._enc.encode(arr_i16.tobytes(), FRAME_SAMPLES_24K))
            ref_parts.append(_pcm24k_to_16k(arr_i16))
        if flush and len(self._pcm_buf) > 0:
            pad_len = FRAME_BYTES_24K - len(self._pcm_buf)
            raw = bytes(self._pcm_buf) + b"\x00" * pad_len
            self._pcm_buf.clear()
            arr = np.frombuffer(raw, dtype=np.int16).astype(np.float32) * self.pcm_gain
            arr_i16 = np.clip(arr, -32768, 32767).astype(np.int16)
            packets.append(self._enc.encode(arr_i16.tobytes(), FRAME_SAMPLES_24K))
            ref_parts.append(_pcm24k_to_16k(arr_i16))
        return packets, b"".join(ref_parts)

    async def iter_opus_frames(self, is_active: Callable[[], bool]):
        """异步迭代输出 (opus_packet_bytes, ref_pcm16k_bytes)。"""
        if self.ws is None or self._enc is None:
            return
        try:
            async for raw_msg in self.ws:
                if not is_active() or self._closed:
                    break
                ev = json.loads(raw_msg)
                etype = ev.get("event")
                if etype == "audio":
                    b64 = ev.get("audio") or ""
                    if not b64:
                        continue
                    pcm = base64.b64decode(b64)
                    pkts, ref = self._encode_chunk(pcm, flush=False)
                    if pkts:
                        yield pkts, ref
                elif etype == "final":
                    pkts, ref = self._encode_chunk(b"", flush=True)
                    if pkts:
                        yield pkts, ref
                    break
                elif etype == "error":
                    print(f"[TTS-WS ERROR] {ev}")
                    break
        finally:
            self._closed = True
            try:
                await self.ws.close()
            except Exception:
                pass
