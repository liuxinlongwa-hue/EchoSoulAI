"""EchoSoul AI 轻量级中文声纹识别（基于 sherpa-onnx + ERes2Net 38MB 模型，2C2G 友好）。"""

import json
import os
from pathlib import Path
import threading
from typing import Dict, List, Optional, Tuple

import numpy as np

BASE_DIR = Path(__file__).resolve().parent
MODELS_DIR = BASE_DIR / "models"
ERES2NET_LARGE_PATH = MODELS_DIR / "speaker_eres2net_large_zh.onnx"
CAMPPLUS_MODEL_PATH = MODELS_DIR / "speaker_campplus_zh.onnx"
ERES2NET_MODEL_PATH = MODELS_DIR / "speaker_eres2net_zh.onnx"
_SPK_PREF = (os.getenv("SPEAKER_MODEL") or "eres2net_large").strip().lower()
if _SPK_PREF == "campplus" and CAMPPLUS_MODEL_PATH.exists():
    SPEAKER_MODEL_PATH = CAMPPLUS_MODEL_PATH
    SPEAKER_MODEL_NAME = "CAM++ zh-cn"
elif _SPK_PREF == "base" and ERES2NET_MODEL_PATH.exists():
    SPEAKER_MODEL_PATH = ERES2NET_MODEL_PATH
    SPEAKER_MODEL_NAME = "ERes2Net Base zh"
elif ERES2NET_LARGE_PATH.exists():
    SPEAKER_MODEL_PATH = ERES2NET_LARGE_PATH
    SPEAKER_MODEL_NAME = "ERes2Net Large zh-cn"
elif CAMPPLUS_MODEL_PATH.exists():
    SPEAKER_MODEL_PATH = CAMPPLUS_MODEL_PATH
    SPEAKER_MODEL_NAME = "CAM++ zh-cn"
else:
    SPEAKER_MODEL_PATH = ERES2NET_MODEL_PATH
    SPEAKER_MODEL_NAME = "ERes2Net Base zh"
SPEAKERS_DB_PATH = MODELS_DIR / "speakers.json"
SPEAKERS_META_PATH = MODELS_DIR / "speakers_meta.json"

try:
    import sherpa_onnx
    _HAS_SHERPA = True
except Exception:
    sherpa_onnx = None
    _HAS_SHERPA = False

_EXTRACTOR = None
_LOCK = threading.Lock()
_SPEAKERS_CACHE: Optional[Dict[str, List[float]]] = None
_META_CACHE: Optional[Dict[str, Dict[str, str]]] = None
_LAST_EMA_TS: Dict[str, float] = {}


def adapt_speaker_ema(name: str, emb: np.ndarray, alpha: float = 0.05, min_interval_sec: float = 30.0) -> bool:
    """高置信度在线自适应 EMA 融合：把实机麦克风声纹以极小权重慢慢融入库里，越聊越准。"""
    import time
    if not name or emb is None or name not in _load_speakers():
        return False
    now = time.monotonic()
    if now - _LAST_EMA_TS.get(name, 0.0) < min_interval_sec:
        return False
    data = _load_speakers()
    old = np.array(data[name], dtype=np.float32)
    merged = (1.0 - alpha) * old + alpha * emb.astype(np.float32, copy=False)
    n = float(np.linalg.norm(merged))
    if n <= 1e-6:
        return False
    merged /= n
    data[name] = merged.tolist()
    _save_speakers(data)
    _LAST_EMA_TS[name] = now
    print(f"[SPEAKER-EMA] adapted '{name}' (alpha={alpha})")
    return True
# 短期临时声纹聚类（内存，30 分钟过期，最多 8 人），用来在对方自我介绍前先区分“朋友1 / 朋友2”
_TEMP_SPEAKERS: Dict[str, Dict] = {}
_TEMP_SEQ = 0
_TEMP_TTL_SEC = 1800.0
_TEMP_MAX = 8
_TEMP_CLUSTER_THRESHOLD = 0.50


def is_available() -> bool:
    return _HAS_SHERPA and SPEAKER_MODEL_PATH.exists()


def _get_extractor():
    global _EXTRACTOR
    if _EXTRACTOR is None and is_available():
        cfg = sherpa_onnx.SpeakerEmbeddingExtractorConfig(
            model=str(SPEAKER_MODEL_PATH),
            num_threads=int(os.getenv("SPEAKER_THREADS", "2")),
            provider="cpu",
        )
        _EXTRACTOR = sherpa_onnx.SpeakerEmbeddingExtractor(cfg)
        print(f"[SPEAKER-ID] {SPEAKER_MODEL_NAME} model loaded ({SPEAKER_MODEL_PATH.name})")
    return _EXTRACTOR


def _load_speakers() -> Dict[str, List[float]]:
    global _SPEAKERS_CACHE
    if _SPEAKERS_CACHE is not None:
        return _SPEAKERS_CACHE
    if SPEAKERS_DB_PATH.exists():
        try:
            _SPEAKERS_CACHE = json.loads(SPEAKERS_DB_PATH.read_text(encoding="utf-8"))
            return _SPEAKERS_CACHE
        except Exception:
            pass
    _SPEAKERS_CACHE = {}
    return _SPEAKERS_CACHE


def _save_speakers(data: Dict[str, List[float]]) -> None:
    global _SPEAKERS_CACHE
    _SPEAKERS_CACHE = data
    SPEAKERS_DB_PATH.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def _load_meta() -> Dict[str, Dict[str, str]]:
    global _META_CACHE
    if _META_CACHE is not None:
        return _META_CACHE
    if SPEAKERS_META_PATH.exists():
        try:
            _META_CACHE = json.loads(SPEAKERS_META_PATH.read_text(encoding="utf-8"))
            return _META_CACHE
        except Exception:
            pass
    # 首次迁移：默认把已录入的第一位（如 鲨鲨）标为 owner，其余为 friend
    data = _load_speakers()
    meta: Dict[str, Dict[str, str]] = {}
    for idx, name in enumerate(data.keys()):
        meta[name] = {
            "role": "owner" if idx == 0 else "friend",
            "source": "manual",
            "note": "核心主人" if idx == 0 else "熟悉的朋友",
        }
    _META_CACHE = meta
    try:
        SPEAKERS_META_PATH.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass
    return _META_CACHE


def _save_meta(meta: Dict[str, Dict[str, str]]) -> None:
    global _META_CACHE
    _META_CACHE = meta
    SPEAKERS_META_PATH.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")


def get_speaker_role(name: str) -> str:
    if not name or name == "guest" or name.startswith("temp_"):
        return "guest"
    meta = _load_meta()
    return (meta.get(name) or {}).get("role") or "friend"


def get_speaker_relation(name: str) -> str:
    meta = _load_meta()
    return ((meta.get(name) or {}).get("relation") or "").strip()


def update_speaker_relation(
    name: str,
    relation: str,
    role: Optional[str] = None,
    relation_tag: Optional[str] = None,
    allow_family_upgrade: bool = False,
) -> bool:
    """更新已录入说话人与主人的关系标签（AI 自由分析，如 网友/发小/同事/伴侣）和描述。语音端绝不允许把任何人升级为 owner。"""
    name = (name or "").strip()
    relation = (relation or "").strip()[:120]
    tag = (relation_tag or "").strip()[:12]
    if not name or not relation or name not in _load_speakers():
        return False
    meta = _load_meta()
    entry = dict(meta.get(name) or {})
    entry["relation"] = relation
    if tag:
        entry["relation_tag"] = tag
    cur_role = entry.get("role") or "friend"
    if cur_role != "owner" and role in ("friend", "family"):
        if role == "friend" or allow_family_upgrade:
            entry["role"] = role
    meta[name] = entry
    _save_meta(meta)
    print(f"[SPEAKER-REL] {name} -> tag={entry.get('relation_tag') or role} role={entry.get('role')} relation={relation}")
    return True


def get_relationship_graph_summary() -> Tuple[str, List[str]]:
    """返回 (关系摘要文本, 尚未弄清关系的说话人列表)。"""
    data = _load_speakers()
    meta = _load_meta()
    lines: List[str] = []
    unknown_rels: List[str] = []
    for name in data.keys():
        m = meta.get(name) or {}
        role = m.get("role") or "friend"
        if role == "owner":
            continue
        rel = (m.get("relation") or "").strip()
        rtag = (m.get("relation_tag") or "").strip() or ("家人" if role == "family" else "朋友")
        if rel:
            lines.append(f"- {name}（{rtag}）：{rel}")
        else:
            lines.append(f"- {name}（{rtag}）：具体关系还不太清楚")
            unknown_rels.append(name)
    return "\n".join(lines), unknown_rels


def set_speaker_role(name: str, role: str, note: Optional[str] = None, relation_tag: Optional[str] = None, relation: Optional[str] = None) -> bool:
    if role not in ("owner", "family", "friend"):
        return False
    if name not in _load_speakers():
        return False
    meta = _load_meta()
    entry = dict(meta.get(name) or {})
    entry["role"] = role
    if note is not None:
        entry["note"] = note[:120]
    if relation_tag is not None:
        entry["relation_tag"] = relation_tag.strip()[:12]
    if relation is not None:
        entry["relation"] = relation.strip()[:120]
    meta[name] = entry
    _save_meta(meta)
    return True


def list_speakers() -> List[str]:
    return list(_load_speakers().keys())


def list_speakers_detail() -> List[Dict[str, str]]:
    data = _load_speakers()
    meta = _load_meta()
    out = []
    for name in data.keys():
        m = meta.get(name) or {}
        out.append({
            "name": name,
            "role": m.get("role") or "friend",
            "source": m.get("source") or "manual",
            "note": m.get("note") or "",
            "relation": m.get("relation") or "",
            "relation_tag": m.get("relation_tag") or "",
        })
    return out


def delete_speaker(name: str) -> bool:
    data = _load_speakers()
    if name in data:
        del data[name]
        _save_speakers(data)
        meta = _load_meta()
        if name in meta:
            del meta[name]
            _save_meta(meta)
        return True
    return False


def extract_embedding(samples_f32: np.ndarray, sample_rate: int = 16000) -> Optional[np.ndarray]:
    if not is_available() or samples_f32 is None or len(samples_f32) < sample_rate * 0.8:
        return None
    ext = _get_extractor()
    if ext is None:
        return None
    with _LOCK:
        st = ext.create_stream()
        st.accept_waveform(sample_rate, samples_f32.astype(np.float32, copy=False))
        st.input_finished()
        if not ext.is_ready(st):
            return None
        emb = np.array(ext.compute(st), dtype=np.float32)
    norm = float(np.linalg.norm(emb))
    if norm > 1e-6:
        emb /= norm
    return emb


def enroll_embedding(
    name: str,
    emb: np.ndarray,
    role: str = "friend",
    source: str = "auto",
    note: str = "",
    allow_overwrite: bool = False,
) -> Tuple[bool, str]:
    """用已提取的归一化声纹向量入库。自动入库默认 allow_overwrite=False，防止陌生人冒充覆盖已有声纹！"""
    name = (name or "").strip()
    if not name or emb is None:
        return False, "invalid"
    norm = float(np.linalg.norm(emb))
    if norm <= 1e-6:
        return False, "invalid_emb"
    vec = (emb / norm).astype(np.float32)
    data = _load_speakers()
    if name in data and not allow_overwrite:
        return False, "exists"
    if name in data:
        old = np.array(data[name], dtype=np.float32)
        merged = old + vec
        n = float(np.linalg.norm(merged))
        if n > 1e-6:
            merged /= n
        data[name] = merged.tolist()
    else:
        data[name] = vec.tolist()
    _save_speakers(data)
    meta = _load_meta()
    if name not in meta:
        meta[name] = {
            "role": role if role in ("owner", "family", "friend") else "friend",
            "source": source,
            "note": note or ("聊天中自动认识的新朋友" if source == "auto" else ""),
        }
        _save_meta(meta)
    print(f"[SPEAKER-ID] Enrolled speaker: {name} (role={meta[name]['role']}, source={source})")
    return True, "ok"


def enroll_speaker(name: str, samples_f32: np.ndarray, role: str = "friend", source: str = "manual") -> bool:
    name = (name or "").strip()
    if not name:
        return False
    emb = extract_embedding(samples_f32)
    if emb is None:
        return False
    ok, _ = enroll_embedding(
        name,
        emb,
        role="owner" if (not _load_speakers() and role == "friend") else role,
        source=source,
        allow_overwrite=True,
    )
    return ok


def _cleanup_temp_speakers() -> None:
    import time
    now = time.monotonic()
    stale = [k for k, v in _TEMP_SPEAKERS.items() if now - v.get("ts", 0.0) > _TEMP_TTL_SEC]
    for k in stale:
        del _TEMP_SPEAKERS[k]


def cluster_temp_speaker(emb: np.ndarray) -> Tuple[str, int]:
    """在确认不是回声之后调用：把未知真人声纹聚到 temp_1/temp_2...，返回 (temp_key, turn_count)。"""
    import time
    global _TEMP_SEQ
    _cleanup_temp_speakers()
    now = time.monotonic()
    best_key = None
    best_score = -1.0
    for k, v in _TEMP_SPEAKERS.items():
        score = float(np.dot(emb, v["emb"]))
        if score > best_score:
            best_score = score
            best_key = k
    if best_key is not None and best_score >= _TEMP_CLUSTER_THRESHOLD:
        rec = _TEMP_SPEAKERS[best_key]
        merged = rec["emb"] * rec["count"] + emb
        n = float(np.linalg.norm(merged))
        if n > 1e-6:
            merged /= n
        rec["emb"] = merged
        rec["count"] += 1
        rec["ts"] = now
        return best_key, rec["count"]
    if len(_TEMP_SPEAKERS) >= _TEMP_MAX:
        oldest = min(_TEMP_SPEAKERS.items(), key=lambda kv: kv[1].get("ts", 0.0))[0]
        del _TEMP_SPEAKERS[oldest]
    _TEMP_SEQ += 1
    new_key = f"temp_{_TEMP_SEQ}"
    _TEMP_SPEAKERS[new_key] = {"emb": emb.copy(), "count": 1, "ts": now, "asked_name": False}
    return new_key, 1


def get_temp_speaker(temp_key: str) -> Optional[Dict]:
    _cleanup_temp_speakers()
    return _TEMP_SPEAKERS.get(temp_key)


def mark_temp_asked(temp_key: str) -> None:
    if temp_key in _TEMP_SPEAKERS:
        _TEMP_SPEAKERS[temp_key]["asked_name"] = True


def promote_temp_speaker(temp_key: str, name: str, role: str = "friend") -> Tuple[bool, str]:
    """把临时聚类说话人正式录入永久声纹库（不覆盖已有同名声纹，防止冒充）。"""
    rec = _TEMP_SPEAKERS.get(temp_key)
    if not rec:
        return False, "no_temp"
    ok, reason = enroll_embedding(
        name,
        rec["emb"],
        role=role,
        source="auto",
        note="聊天中认识的新朋友",
        allow_overwrite=False,
    )
    if ok:
        del _TEMP_SPEAKERS[temp_key]
    return ok, reason


def identify_speaker_with_emb(
    samples_f32: np.ndarray,
    threshold: float = 0.42,
    min_margin: float = 0.02,
) -> Tuple[Optional[str], float, Optional[np.ndarray]]:
    """返回 (speaker_name_or_None_if_no_enrolled_or_'guest', cosine_score, raw_emb)。
    使用 ERes2Net Large 时：跨麦克风短句偶发在 0.42~0.45，调到 0.42 仍远高于喇叭漏音 (0.00~0.27)；
    高分命中 (>=0.55) 时只在几乎打平 (<0.015) 才判不确定，避免误把 0.58 的本人判成 guest。
    """
    emb = extract_embedding(samples_f32)
    if emb is None:
        return None, 0.0, None
    data = _load_speakers()
    if not data:
        return None, 0.0, emb
    scored: List[Tuple[float, str]] = []
    for name, vec in data.items():
        ref = np.array(vec, dtype=np.float32)
        score = float(np.dot(emb, ref))
        scored.append((score, name))
    scored.sort(key=lambda x: x[0], reverse=True)
    best_score, best_name = scored[0]
    if best_score < threshold:
        return "guest", best_score, emb
    eff_margin = 0.015 if best_score >= 0.55 else min_margin
    if len(scored) >= 2 and (best_score - scored[1][0]) < eff_margin:
        return "guest", best_score, emb
    return best_name, best_score, emb


def identify_speaker(samples_f32: np.ndarray, threshold: float = 0.42, min_margin: float = 0.02) -> Tuple[Optional[str], float]:
    """兼容旧接口：返回 (speaker_name_or_None_if_no_enrolled_or_'guest', cosine_score)。"""
    name, score, _ = identify_speaker_with_emb(samples_f32, threshold=threshold, min_margin=min_margin)
    return name, score
