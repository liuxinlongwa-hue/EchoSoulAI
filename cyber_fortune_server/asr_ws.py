"""EchoSoul AI 火山引擎豆包语音 · Seed-ASR 2.0 双向流式 WebSocket 识别器。
- 接口：wss://openspeech.bytedance.com/api/v3/sauc/bigmodel_async
- 鉴权：复用新版豆包语音 X-Api-Key（与 Seed-TTS 3.0 同平台）
- 特点：解放 2C2G 服务器 CPU，保持本地 Silero VAD + WebRTC AEC3 + ERes2Net Large 声纹完全兼容。
"""

import asyncio
import gzip
import json
import struct
import time
import uuid
from typing import Tuple

import websockets

SAUC_URL = "wss://openspeech.bytedance.com/api/v3/sauc/bigmodel_async"
SAUC_RESOURCE_ID = "volc.seedasr.sauc.duration"

_MSG_FULL_CLIENT = 0x1
_MSG_AUDIO_ONLY = 0x2
_MSG_FULL_SERVER = 0x9
_MSG_ERROR_SERVER = 0xF

_FLAG_NONE = 0x0
_FLAG_LAST_AUDIO = 0x2

_SERIAL_NONE = 0x0
_SERIAL_JSON = 0x1

_COMP_NONE = 0x0
_COMP_GZIP = 0x1


def _build_header(msg_type: int, flags: int, serial: int, comp: int) -> bytes:
    return bytes([
        0x11,  # version=1, header_size=1 (4 bytes)
        ((msg_type & 0x0F) << 4) | (flags & 0x0F),
        ((serial & 0x0F) << 4) | (comp & 0x0F),
        0x00,
    ])


def _pack_full_client(payload_obj: dict) -> bytes:
    body = gzip.compress(json.dumps(payload_obj, ensure_ascii=False).encode("utf-8"))
    return _build_header(_MSG_FULL_CLIENT, _FLAG_NONE, _SERIAL_JSON, _COMP_GZIP) + struct.pack(">I", len(body)) + body


def _pack_audio(pcm_bytes: bytes, is_last: bool = False) -> bytes:
    """原始 PCM 几乎不可压缩，直接发裸帧省掉 2C2G gzip CPU 耗时与分包延迟。"""
    flags = _FLAG_LAST_AUDIO if is_last else _FLAG_NONE
    return _build_header(_MSG_AUDIO_ONLY, flags, _SERIAL_NONE, _COMP_NONE) + struct.pack(">I", len(pcm_bytes)) + pcm_bytes


def _parse_server_msg(raw: bytes) -> Tuple[str, str, bool]:
    """解析服务端二进制帧，返回 (text, emotion, is_final)。"""
    if not raw or len(raw) < 4:
        return "", "", False
    hdr_size = (raw[0] & 0x0F) * 4
    msg_type = (raw[1] >> 4) & 0x0F
    flags = raw[1] & 0x0F
    comp = raw[2] & 0x0F
    pos = hdr_size
    if msg_type == _MSG_ERROR_SERVER:
        return "", "", True
    if msg_type != _MSG_FULL_SERVER:
        return "", "", False
    # 若带序列号标志位（bit0=1），跳过 4 字节 sequence
    if flags & 0x01:
        pos += 4
    if pos + 4 > len(raw):
        return "", "", False
    payload_len = struct.unpack(">I", raw[pos : pos + 4])[0]
    pos += 4
    payload = raw[pos : pos + payload_len]
    if comp == _COMP_GZIP and payload:
        try:
            payload = gzip.decompress(payload)
        except Exception:
            return "", "", False
    try:
        obj = json.loads(payload.decode("utf-8", errors="ignore"))
    except Exception:
        return "", "", False
    result = obj.get("result") or {}
    text = (result.get("text") or "").strip()
    emotion = ""
    for u in result.get("utterances") or []:
        adds = u.get("additions") or {}
        e = (adds.get("emotion") or "").strip().upper()
        if e:
            emotion = "SURPRISED" if e == "SURPRISE" else e
    is_final = bool(flags & 0x02) or bool(flags & 0x03 == 0x03)
    return text, emotion, is_final


class SeedAsrStreamSession:
    """真·边说边发双向流式 Seed-ASR 2.0 会话（开口即建连并流式推送 PCM，闭嘴发结束帧 ~100~200ms 出字）。
    内置边界保护：
    - 预缓冲首帧不丢字（pre_roll）
    - 连接未就绪时先本地队列缓存，就绪后自动追发
    - 超时/断网自动优雅关闭并允许上层无感回退
    """

    def __init__(
        self,
        api_key: str,
        city_name: str = "",
        hotwords: list[str] | None = None,
    ):
        self.api_key = (api_key or "").strip()
        self.city_name = (city_name or "").strip()
        self.hotwords = list(hotwords or [])
        self.t0 = time.monotonic()
        self._ws = None
        self._pending: list[bytes] = []
        self._ready = False
        self._closed = False
        self._finishing = False
        self._text = ""
        self._emo = ""
        self._done_evt = asyncio.Event()
        self._lock = asyncio.Lock()
        self._task: asyncio.Task | None = None
        self._err: Exception | None = None

    def _build_init_req(self) -> dict:
        req_cfg: dict = {
            "model_name": "bigmodel",
            "enable_itn": True,
            "enable_punc": True,
            "enable_ddc": True,
            "show_utterances": True,
            "enable_emotion_detection": True,
            "enable_accelerate_text": True,
            "accelerate_score": 10,
            "end_window_size": 300,
            "enable_nonstream": False,
        }
        ctx_obj: dict = {}
        if self.city_name:
            cn = self.city_name
            if cn and not cn.endswith(("市", "区", "县")):
                cn = cn + "市"
            ctx_obj["loc_info"] = {"city_name": cn}
        if self.hotwords:
            clean_hw = [w.strip() for w in self.hotwords if w and w.strip()][:20]
            if clean_hw:
                ctx_obj["hotwords"] = [{"word": w} for w in clean_hw]
        if ctx_obj:
            req_cfg["corpus"] = {"context": json.dumps(ctx_obj, ensure_ascii=False)}
        return {
            "user": {"uid": "echosoul"},
            "audio": {"format": "pcm", "codec": "raw", "rate": 16000, "bits": 16, "channel": 1},
            "request": req_cfg,
        }

    def start(self, pre_roll_pcm: bytes = b"") -> None:
        if pre_roll_pcm:
            self._pending.append(pre_roll_pcm)
        self._task = asyncio.create_task(self._run())

    async def _run(self) -> None:
        headers = {
            "X-Api-Key": self.api_key,
            "X-Api-Resource-Id": SAUC_RESOURCE_ID,
            "X-Api-Request-Id": str(uuid.uuid4()),
            "X-Api-Connect-Id": str(uuid.uuid4()),
        }
        try:
            async with websockets.connect(
                SAUC_URL,
                additional_headers=headers,
                open_timeout=4.0,
                max_size=4 * 1024 * 1024,
            ) as ws:
                self._ws = ws
                await ws.send(_pack_full_client(self._build_init_req()))
                async with self._lock:
                    self._ready = True
                    # 追发建连期间积压的音频
                    for chunk in self._pending:
                        if chunk:
                            await ws.send(_pack_audio(chunk, is_last=False))
                    self._pending.clear()
                    if self._finishing:
                        await ws.send(_pack_audio(b"", is_last=True))

                async for msg in ws:
                    if self._closed:
                        break
                    if isinstance(msg, bytes):
                        txt, emo, is_final = _parse_server_msg(msg)
                        if txt:
                            self._text = txt
                        if emo:
                            self._emo = emo
                        if is_final:
                            break
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            self._err = exc
        finally:
            self._closed = True
            self._ready = False
            self._ws = None
            self._done_evt.set()

    async def push_pcm(self, pcm_bytes: bytes) -> None:
        if not pcm_bytes or self._closed or self._finishing:
            return
        async with self._lock:
            if self._ready and self._ws is not None:
                try:
                    await self._ws.send(_pack_audio(pcm_bytes, is_last=False))
                except Exception:
                    self._closed = True
            elif len(self._pending) < 120:
                self._pending.append(pcm_bytes)

    async def finish(self, timeout_sec: float = 3.5) -> Tuple[str, str, float]:
        """用户说完时调用：发出结束帧并等待已流式计算好的最终文字。"""
        t_fin = time.monotonic()
        async with self._lock:
            self._finishing = True
            if self._ready and self._ws is not None:
                try:
                    await self._ws.send(_pack_audio(b"", is_last=True))
                except Exception:
                    pass
        try:
            await asyncio.wait_for(self._done_evt.wait(), timeout=timeout_sec)
        except asyncio.TimeoutError:
            await self.cancel()
        if self._err is not None and not self._text:
            raise self._err
        return self._text.strip(), self._emo, (time.monotonic() - t_fin) * 1000.0

    async def cancel(self) -> None:
        self._closed = True
        ws = self._ws
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass
        if self._task is not None and not self._task.done():
            self._task.cancel()
        self._done_evt.set()


async def recognize_pcm16k(
    api_key: str,
    pcm16k_bytes: bytes,
    timeout_sec: float = 6.0,
    city_name: str = "",
    hotwords: list[str] | None = None,
) -> Tuple[str, str, float]:
    """通过火山 Seed-ASR 2.0 双向流式 WS 识别 16kHz int16 单声道 PCM，返回 (text, emotion, elapsed_ms)。"""
    if not api_key or not pcm16k_bytes:
        return "", "", 0.0
    t0 = time.monotonic()
    headers = {
        "X-Api-Key": api_key.strip(),
        "X-Api-Resource-Id": SAUC_RESOURCE_ID,
        "X-Api-Request-Id": str(uuid.uuid4()),
        "X-Api-Connect-Id": str(uuid.uuid4()),
    }
    req_cfg: dict = {
        "model_name": "bigmodel",
        "enable_itn": True,
        "enable_punc": True,
        "enable_ddc": True,                # 语义顺滑：去除口语磕巴、重复词、无意义语气词
        "show_utterances": True,           # 返回分句详情（含情绪 additions）
        "enable_emotion_detection": True,  # 情绪检测：angry/happy/neutral/sad/surprise
        "enable_accelerate_text": True,    # 首字加速
        "accelerate_score": 10,
        "end_window_size": 300,            # 判停静音窗口 300ms，与本地 Silero VAD 对齐
        "enable_nonstream": False,         # 关闭二遍精修，避免每句额外多等 500~800ms
    }
    ctx_obj: dict = {}
    if city_name:
        cn = city_name.strip()
        if cn and not cn.endswith(("市", "区", "县")):
            cn = cn + "市"
        ctx_obj["loc_info"] = {"city_name": cn}
    if hotwords:
        clean_hw = [w.strip() for w in hotwords if w and w.strip()][:20]
        if clean_hw:
            ctx_obj["hotwords"] = [{"word": w} for w in clean_hw]
    if ctx_obj:
        req_cfg["corpus"] = {"context": json.dumps(ctx_obj, ensure_ascii=False)}

    init_req = {
        "user": {"uid": "echosoul"},
        "audio": {"format": "pcm", "codec": "raw", "rate": 16000, "bits": 16, "channel": 1},
        "request": req_cfg,
    }
    last_text = ""
    last_emo = ""
    async with websockets.connect(SAUC_URL, additional_headers=headers, open_timeout=5, max_size=4 * 1024 * 1024) as ws:
        await ws.send(_pack_full_client(init_req))

        async def _send():
            chunk_size = 16000  # 500ms @ 16kHz int16，减少小包往返次数
            total = len(pcm16k_bytes)
            pos = 0
            while pos < total:
                end = min(pos + chunk_size, total)
                is_last = (end >= total)
                await ws.send(_pack_audio(pcm16k_bytes[pos:end], is_last=is_last))
                pos = end

        async def _recv():
            nonlocal last_text, last_emo
            async for msg in ws:
                if isinstance(msg, bytes):
                    txt, emo, is_final = _parse_server_msg(msg)
                    if txt:
                        last_text = txt
                    if emo:
                        last_emo = emo
                    if is_final:
                        break

        await asyncio.wait_for(asyncio.gather(_send(), _recv()), timeout=timeout_sec)
    return last_text.strip(), last_emo, (time.monotonic() - t0) * 1000.0
