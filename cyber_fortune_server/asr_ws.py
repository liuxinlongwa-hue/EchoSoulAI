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
    body = gzip.compress(pcm_bytes) if pcm_bytes else b""
    flags = _FLAG_LAST_AUDIO if is_last else _FLAG_NONE
    return _build_header(_MSG_AUDIO_ONLY, flags, _SERIAL_NONE, _COMP_GZIP) + struct.pack(">I", len(body)) + body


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
        "enable_nonstream": True,          # 开启二遍精修（POI/音乐专有名词必需）
        "enable_poi_fc": True,             # 地图 POI 推荐词增强
        "enable_music_fc": True,           # 音乐/歌名识别增强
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
            chunk_size = 6400  # 200ms @ 16kHz int16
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
