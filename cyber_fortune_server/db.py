import datetime as dt
import json
import os
import queue
import secrets
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional

import pymysql
from pymysql.cursors import DictCursor

from auth import hash_password

BASE_DIR = Path(__file__).resolve().parent

MYSQL_CONFIG = {
    "host": os.environ.get("MYSQL_HOST", "127.0.0.1"),
    "port": int(os.environ.get("MYSQL_PORT", "3306")),
    "user": os.environ.get("MYSQL_USER", "root"),
    "password": os.environ.get("MYSQL_PASSWORD", ""),
    "database": os.environ.get("MYSQL_DATABASE", "echosoul_ai"),
    "charset": "utf8mb4",
    "autocommit": False,
    "cursorclass": DictCursor,
}


def now_str() -> str:
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def ensure_database_exists() -> None:
    cfg = dict(MYSQL_CONFIG)
    db_name = cfg.pop("database")
    conn = pymysql.connect(**cfg)
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"CREATE DATABASE IF NOT EXISTS `{db_name}` "
                "CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
            )
        conn.commit()
    finally:
        conn.close()


_CONN_POOL: "queue.Queue[Any]" = queue.Queue(maxsize=12)


@contextmanager
def get_conn():
    conn = None
    try:
        conn = _CONN_POOL.get_nowait()
        conn.ping(reconnect=True)
    except queue.Empty:
        conn = pymysql.connect(**MYSQL_CONFIG)
    except Exception:
        try:
            if conn:
                conn.close()
        except Exception:
            pass
        conn = pymysql.connect(**MYSQL_CONFIG)
    try:
        yield conn
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        try:
            _CONN_POOL.put_nowait(conn)
        except queue.Full:
            try:
                conn.close()
            except Exception:
                pass


def get_or_create_device_token(mac: str) -> str:
    mac = (mac or "").strip().lower()
    if not mac:
        return ""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT device_token FROM devices WHERE mac=%s LIMIT 1", (mac,))
            row = cur.fetchone()
            if not row:
                return ""
            tok = (row.get("device_token") or "").strip()
            if not tok:
                tok = secrets.token_urlsafe(24)
                cur.execute("UPDATE devices SET device_token=%s, updated_at=%s WHERE mac=%s", (tok, now_str(), mac))
            return tok


def init_db() -> None:
    ensure_database_exists()
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS users (
                    id INT AUTO_INCREMENT PRIMARY KEY,
                    username VARCHAR(64) NOT NULL UNIQUE,
                    password_hash VARCHAR(255) NOT NULL,
                    role VARCHAR(20) NOT NULL DEFAULT 'user',
                    created_at DATETIME NOT NULL
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS sessions (
                    token VARCHAR(128) PRIMARY KEY,
                    user_id INT NOT NULL,
                    expires_at DATETIME NOT NULL,
                    created_at DATETIME NOT NULL,
                    INDEX idx_user (user_id)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS settings (
                    `key` VARCHAR(100) PRIMARY KEY,
                    `value` LONGTEXT NOT NULL,
                    updated_at DATETIME NOT NULL
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS llm_configs (
                    id INT AUTO_INCREMENT PRIMARY KEY,
                    provider VARCHAR(32) NOT NULL,
                    name VARCHAR(64) NOT NULL,
                    base_url VARCHAR(255) NOT NULL,
                    api_key VARCHAR(512) NOT NULL DEFAULT '',
                    model VARCHAR(128) NOT NULL,
                    thinking_depth VARCHAR(16) NOT NULL DEFAULT 'off',
                    temperature DOUBLE NOT NULL DEFAULT 0.65,
                    max_tokens INT NOT NULL DEFAULT 800,
                    is_active TINYINT(1) NOT NULL DEFAULT 0,
                    updated_at DATETIME NOT NULL
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS personas (
                    id INT AUTO_INCREMENT PRIMARY KEY,
                    name VARCHAR(64) NOT NULL,
                    template_type VARCHAR(32) NOT NULL,
                    speaking_style VARCHAR(32) NOT NULL DEFAULT 'casual_friend',
                    tone_preset VARCHAR(32) NOT NULL DEFAULT 'natural',
                    system_prompt LONGTEXT NOT NULL,
                    params_json LONGTEXT NOT NULL,
                    voice_id VARCHAR(128) NOT NULL DEFAULT 'multi_female_xiaohe_taiwan_v3_uranus_bigtts',
                    language_code VARCHAR(32) NOT NULL DEFAULT 'auto',
                    speed DOUBLE NOT NULL DEFAULT 1.0,
                    volume DOUBLE NOT NULL DEFAULT 1.0,
                    pitch INT NOT NULL DEFAULT 0,
                    instructions VARCHAR(255) NOT NULL DEFAULT '温柔自然',
                    is_active TINYINT(1) NOT NULL DEFAULT 0,
                    updated_at DATETIME NOT NULL
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS devices (
                    id INT AUTO_INCREMENT PRIMARY KEY,
                    mac VARCHAR(32) NOT NULL UNIQUE,
                    uuid VARCHAR(64) NOT NULL DEFAULT '',
                    name VARCHAR(64) NOT NULL DEFAULT 'EchoSoul 桌面端',
                    firmware_version VARCHAR(32) NOT NULL DEFAULT '2.6.0',
                    duplex_mode VARCHAR(16) NOT NULL DEFAULT 'full',
                    screen_style VARCHAR(64) NOT NULL DEFAULT '128x64_sh1106_taoist',
                    speaker_volume INT NOT NULL DEFAULT 70,
                    active_persona_id INT NULL,
                    last_seen DATETIME NULL,
                    updated_at DATETIME NOT NULL
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS messages (
                    id INT AUTO_INCREMENT PRIMARY KEY,
                    device_mac VARCHAR(32) NOT NULL DEFAULT 'web',
                    role VARCHAR(16) NOT NULL,
                    content LONGTEXT NOT NULL,
                    emotion VARCHAR(32) NOT NULL DEFAULT '',
                    instructions VARCHAR(255) NOT NULL DEFAULT '',
                    created_at DATETIME NOT NULL,
                    INDEX idx_created (created_at)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS memories (
                    id INT AUTO_INCREMENT PRIMARY KEY,
                    fact TEXT NOT NULL,
                    category VARCHAR(32) NOT NULL DEFAULT 'general',
                    pinned TINYINT(1) NOT NULL DEFAULT 0,
                    created_at DATETIME NOT NULL
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS diary_notes (
                    id INT AUTO_INCREMENT PRIMARY KEY,
                    user_id INT NOT NULL DEFAULT 1,
                    content TEXT NOT NULL,
                    mood VARCHAR(32) NOT NULL DEFAULT '',
                    theme VARCHAR(64) NOT NULL DEFAULT '',
                    created_at DATETIME NOT NULL,
                    INDEX idx_diary_user_id (user_id)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS reminders (
                    id INT AUTO_INCREMENT PRIMARY KEY,
                    due_time VARCHAR(32) NOT NULL,
                    text TEXT NOT NULL,
                    generated_speech TEXT NOT NULL,
                    emotion VARCHAR(32) NOT NULL DEFAULT 'happy',
                    instructions VARCHAR(255) NOT NULL DEFAULT '轻快自然',
                    status VARCHAR(20) NOT NULL DEFAULT 'scheduled',
                    retry_count INT NOT NULL DEFAULT 0,
                    created_at DATETIME NOT NULL,
                    INDEX idx_status_due (status, due_time)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
            """)

            cur.execute("""
                CREATE TABLE IF NOT EXISTS device_bindings (
                    mac VARCHAR(32) PRIMARY KEY,
                    code VARCHAR(12) NOT NULL UNIQUE,
                    expires_at DATETIME NOT NULL,
                    created_at DATETIME NOT NULL
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
            """)
            # 兼容旧表：若缺少 led_mode / user_id / is_bound 字段则自动补齐
            cur.execute("SHOW COLUMNS FROM devices LIKE 'led_mode'")
            if not cur.fetchone():
                cur.execute("ALTER TABLE devices ADD COLUMN led_mode VARCHAR(32) NOT NULL DEFAULT 'standard' AFTER screen_style")
            cur.execute("SHOW COLUMNS FROM reminders LIKE 'repeat_rule'")
            if not cur.fetchone():
                cur.execute("ALTER TABLE reminders ADD COLUMN repeat_rule VARCHAR(16) NOT NULL DEFAULT 'once' AFTER status")
            cur.execute("SHOW COLUMNS FROM messages LIKE 'speaker_name'")
            if not cur.fetchone():
                cur.execute("ALTER TABLE messages ADD COLUMN speaker_name VARCHAR(64) NOT NULL DEFAULT '' AFTER role")
            cur.execute("SHOW COLUMNS FROM devices LIKE 'is_bound'")
            if not cur.fetchone():
                cur.execute("ALTER TABLE devices ADD COLUMN is_bound TINYINT(1) NOT NULL DEFAULT 1")
            cur.execute("SHOW COLUMNS FROM devices LIKE 'llm_config_id'")
            if not cur.fetchone():
                cur.execute("ALTER TABLE devices ADD COLUMN llm_config_id INT NULL")
            cur.execute("SHOW COLUMNS FROM devices LIKE 'chip_info'")
            if not cur.fetchone():
                cur.execute("ALTER TABLE devices ADD COLUMN chip_info VARCHAR(128) NOT NULL DEFAULT '待上报'")
                cur.execute("UPDATE devices SET chip_info=%s WHERE mac=%s", ("ESP32-S3 · 16MB Flash / 8MB PSRAM", "ec:d6:1b:d0:04:bc"))
            cur.execute("SHOW COLUMNS FROM devices LIKE 'device_token'")
            if not cur.fetchone():
                cur.execute("ALTER TABLE devices ADD COLUMN device_token VARCHAR(64) NOT NULL DEFAULT ''")
            for tbl in ("llm_configs", "personas", "devices", "messages", "memories", "reminders"):
                cur.execute(f"SHOW COLUMNS FROM `{tbl}` LIKE 'user_id'")
                if not cur.fetchone():
                    cur.execute(f"ALTER TABLE `{tbl}` ADD COLUMN user_id INT NOT NULL DEFAULT 1, ADD INDEX idx_user_id (user_id)")

            # 1. 若通过环境变量显式指定 ADMIN_DEFAULT_PASSWORD 则自动创建管理员；否则留空，交由首次打开网页时的初始化向导设置
            cur.execute("SELECT COUNT(*) AS cnt FROM users")
            user_cnt = int((cur.fetchone() or {}).get("cnt") or 0)
            if user_cnt == 0 and os.getenv("ADMIN_DEFAULT_PASSWORD"):
                init_pw = os.getenv("ADMIN_DEFAULT_PASSWORD")
                cur.execute(
                    "INSERT INTO users (username, password_hash, role, created_at) VALUES (%s, %s, %s, %s)",
                    ("admin", hash_password(init_pw), "admin", now_str()),
                )
                print("[SECURITY] Initial admin created from ADMIN_DEFAULT_PASSWORD")
            elif user_cnt == 0:
                print("[SETUP] No admin account found — first visit to the Web UI will open the admin setup wizard.")

            # 2. 初始化默认系统设置（首账号存在后默认关闭公开注册）
            _seed_defaults_from_legacy(cur)


def _set_setting_if_missing(cur, key: str, value: Any) -> None:
    cur.execute("SELECT `key` FROM settings WHERE `key` = %s", (key,))
    if not cur.fetchone():
        cur.execute(
            "INSERT INTO settings (`key`, `value`, updated_at) VALUES (%s, %s, %s)",
            (key, json.dumps(value, ensure_ascii=False), now_str()),
        )


def _seed_defaults_from_legacy(cur) -> None:
    cfg_path = BASE_DIR / "config.json"
    legacy: Dict[str, Any] = {}
    if cfg_path.exists():
        try:
            legacy = json.loads(cfg_path.read_text(encoding="utf-8"))
        except Exception:
            legacy = {}

    tts = legacy.get("tts", {})
    asr = legacy.get("asr", {})
    llm = legacy.get("llm", {})
    prof = legacy.get("profile", {})
    srv = legacy.get("server", {})

    _set_setting_if_missing(cur, "allow_registration", False)
    _set_setting_if_missing(cur, "public_ws_url", srv.get("public_ws_url", "ws://192.168.1.4:8090/ws"))
    _set_setting_if_missing(cur, "tts_api_key", tts.get("api_key", ""))
    _set_setting_if_missing(cur, "asr_api_key", asr.get("api_key", ""))
    _set_setting_if_missing(cur, "asr_url", asr.get("url", "wss://openspeech.bytedance.com/api/v3/speech-to-text/realtime"))
    _set_setting_if_missing(cur, "asr_model", asr.get("model", "seed-asr-realtime-2.0"))

    # 初始化多供应商 LLM 配置（DeepSeek / Qwen / OpenAI / Gemini / Custom）
    cur.execute("SELECT COUNT(*) AS cnt FROM llm_configs")
    if cur.fetchone()["cnt"] == 0:
        defaults = [
            ("deepseek", "DeepSeek（官方）", llm.get("base_url") or "https://api.deepseek.com", llm.get("api_key", ""), llm.get("model") or "deepseek-chat", "off", 0.65, 800, 1),
            ("qwen", "通义千问 Qwen", "https://dashscope.aliyuncs.com/compatible-mode/v1", "", "qwen-plus", "off", 0.7, 800, 0),
            ("openai", "OpenAI", "https://api.openai.com/v1", "", "gpt-4o-mini", "off", 0.7, 800, 0),
            ("gemini", "Google Gemini（兼容端）", "https://generativelanguage.googleapis.com/v1beta/openai", "", "gemini-2.5-flash", "off", 0.7, 800, 0),
            ("custom", "自定义 OpenAI 兼容", "https://api.example.com/v1", "", "model-name", "off", 0.7, 800, 0),
        ]
        for row in defaults:
            cur.execute("""
                INSERT INTO llm_configs (provider, name, base_url, api_key, model, thinking_depth, temperature, max_tokens, is_active, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """, (*row, now_str()))

    # 初始化默认人设（迁移原紫微算命档案）
    cur.execute("SELECT COUNT(*) AS cnt FROM personas")
    if cur.fetchone()["cnt"] == 0:
        ev_lines = []
        for ev in prof.get("important_events") or []:
            if ev.get("year") or ev.get("event"):
                ev_lines.append(f"{ev.get('year', '')} {ev.get('event', '')}".strip())
        params = {
            "real_name": prof.get("real_name", ""),
            "nickname": prof.get("nickname", ""),
            "gender": prof.get("gender", "男"),
            "calendar": prof.get("calendar", "solar"),
            "birth_date": prof.get("birth_date", "1995-01-01"),
            "birth_hour": prof.get("birth_hour", 12),
            "birth_place": prof.get("birth_place", ""),
            "bazi_override": prof.get("bazi_override", ""),
            "focus_area": "事业、财运、日常择时",
            "important_events_text": "\n".join(ev_lines),
        }
        cur.execute("""
            INSERT INTO personas (name, template_type, speaking_style, tone_preset, system_prompt, params_json,
                                  voice_id, language_code, speed, volume, pitch, instructions, is_active, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """, (
            "紫微玄枢（主用）",
            "ziwei_master",
            "casual_friend",
            "natural",
            llm.get("system_extra", ""),
            json.dumps(params, ensure_ascii=False),
            tts.get("voice_id", "multi_female_xiaohe_taiwan_v3_uranus_bigtts"),
            tts.get("language_code", "auto"),
            float(tts.get("speed", 1.0)),
            float(tts.get("volume", 1.0)),
            int(tts.get("pitch", 0)),
            tts.get("instructions", "温柔自然"),
            1,
            now_str(),
        ))

    # 初始化默认设备（MAC 取自现有硬件）
    cur.execute("SELECT COUNT(*) AS cnt FROM devices")
    if cur.fetchone()["cnt"] == 0:
        cur.execute("""
            INSERT INTO devices (mac, uuid, name, firmware_version, duplex_mode, screen_style, speaker_volume, last_seen, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        """, (
            "ec:d6:1b:d0:04:bc",
            "51d4f3c7-cc1e-4a52-898d-d1bbb8a13039",
            "EchoSoul S3 主机",
            "2.6.0",
            "full",
            "128x64_sh1106_taoist",
            70,
            None,
            now_str(),
        ))

    # 迁移历史聊天记录
    hist_path = BASE_DIR / "chat_history.json"
    cur.execute("SELECT COUNT(*) AS cnt FROM messages")
    if cur.fetchone()["cnt"] == 0 and hist_path.exists():
        try:
            items = json.loads(hist_path.read_text(encoding="utf-8"))
            for it in items:
                content = (it.get("content") or "").strip()
                if content and it.get("role") in ("user", "assistant"):
                    cur.execute(
                        "INSERT INTO messages (device_mac, role, content, created_at) VALUES (%s, %s, %s, %s)",
                        ("ec:d6:1b:d0:04:bc", it["role"], content, now_str()),
                    )
        except Exception:
            pass

    # 迁移长期记忆
    mem_path = BASE_DIR / "memory.json"
    cur.execute("SELECT COUNT(*) AS cnt FROM memories")
    if cur.fetchone()["cnt"] == 0 and mem_path.exists():
        try:
            items = json.loads(mem_path.read_text(encoding="utf-8"))
            for it in items:
                fact = (it.get("fact") or "").strip()
                if fact:
                    cur.execute(
                        "INSERT INTO memories (fact, category, pinned, created_at) VALUES (%s, %s, %s, %s)",
                        (fact, "general", 0, now_str()),
                    )
        except Exception:
            pass

    # 迁移定时提醒
    rem_path = BASE_DIR / "reminders.json"
    cur.execute("SELECT COUNT(*) AS cnt FROM reminders")
    if cur.fetchone()["cnt"] == 0 and rem_path.exists():
        try:
            items = json.loads(rem_path.read_text(encoding="utf-8"))
            for it in items:
                cur.execute("""
                    INSERT INTO reminders (due_time, text, generated_speech, emotion, instructions, status, retry_count, created_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                """, (
                    it.get("time", ""),
                    it.get("text", ""),
                    it.get("generated_speech", ""),
                    it.get("emotion", "happy"),
                    "、".join(it.get("instructions") or []) if isinstance(it.get("instructions"), list) else str(it.get("instructions") or "轻快自然"),
                    it.get("status", "scheduled"),
                    int(it.get("retry_count", 0)),
                    now_str(),
                ))
        except Exception:
            pass


# ---------- 常用 CRUD 辅助函数 ----------

def get_setting(key: str, default: Any = None) -> Any:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT `value` FROM settings WHERE `key` = %s", (key,))
            row = cur.fetchone()
            if not row:
                return default
            try:
                return json.loads(row["value"])
            except Exception:
                return row["value"]


def set_setting(key: str, value: Any) -> None:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO settings (`key`, `value`, updated_at) VALUES (%s, %s, %s)
                ON DUPLICATE KEY UPDATE `value` = VALUES(`value`), updated_at = VALUES(updated_at)
            """, (key, json.dumps(value, ensure_ascii=False), now_str()))


def get_active_llm(user_id: Optional[int] = None) -> Optional[Dict[str, Any]]:
    with get_conn() as conn:
        with conn.cursor() as cur:
            if user_id is not None:
                # 严格多用户隔离：绝不回退借用他人/管理员的 API Key
                cur.execute("SELECT * FROM llm_configs WHERE user_id = %s AND is_active = 1 LIMIT 1", (user_id,))
                row = cur.fetchone()
                if not row:
                    cur.execute("SELECT * FROM llm_configs WHERE user_id = %s AND api_key != '' ORDER BY id ASC LIMIT 1", (user_id,))
                    row = cur.fetchone()
                return row
            cur.execute("SELECT * FROM llm_configs WHERE is_active = 1 ORDER BY id ASC LIMIT 1")
            row = cur.fetchone()
            if not row:
                cur.execute("SELECT * FROM llm_configs ORDER BY id ASC LIMIT 1")
                row = cur.fetchone()
            return row


def get_active_persona(user_id: Optional[int] = None) -> Dict[str, Any]:
    with get_conn() as conn:
        with conn.cursor() as cur:
            if user_id is not None:
                # 严格多用户隔离：绝不回退读取他人/管理员的人设
                cur.execute("SELECT * FROM personas WHERE user_id = %s AND is_active = 1 LIMIT 1", (user_id,))
                row = cur.fetchone()
                if not row:
                    cur.execute("SELECT * FROM personas WHERE user_id = %s ORDER BY id ASC LIMIT 1", (user_id,))
                    row = cur.fetchone()
                if row:
                    row["params"] = json.loads(row.pop("params_json") or "{}")
                    return row
                return {"id": 0, "name": "小灵", "template_type": "daily_friend", "params": {}}
            cur.execute("SELECT * FROM personas WHERE is_active = 1 ORDER BY id ASC LIMIT 1")
            row = cur.fetchone()
            if not row:
                cur.execute("SELECT * FROM personas ORDER BY id ASC LIMIT 1")
                row = cur.fetchone()
            if not row:
                return {"id": 0, "name": "默认", "template_type": "daily_friend", "params": {}}
            row["params"] = json.loads(row.pop("params_json") or "{}")
            return row


def format_last_seen_info(last_seen: Optional[dt.datetime], force_online: bool = False) -> Dict[str, Any]:
    if force_online:
        return {
            "online": True,
            "last_seen": last_seen.strftime("%Y-%m-%d %H:%M:%S") if last_seen else now_str(),
            "last_seen_text": "在线",
        }
    if not last_seen:
        return {"online": False, "last_seen": "", "last_seen_text": "离线 · 未上线"}
    diff = (dt.datetime.now() - last_seen).total_seconds()
    if diff <= 35:
        return {
            "online": True,
            "last_seen": last_seen.strftime("%Y-%m-%d %H:%M:%S"),
            "last_seen_text": "在线",
        }
    if diff < 60:
        text = f"离线 · {max(1, int(diff))} 秒前在线"
    elif diff < 3600:
        text = f"离线 · {max(1, int(diff // 60))} 分钟前在线"
    elif diff < 86400:
        text = f"离线 · {int(diff // 3600)} 小时前在线"
    else:
        text = f"离线 · {int(diff // 86400)} 天前在线"
    return {
        "online": False,
        "last_seen": last_seen.strftime("%Y-%m-%d %H:%M:%S"),
        "last_seen_text": text,
    }


def serialize_row(row: Dict[str, Any]) -> Dict[str, Any]:
    out = {}
    for k, v in row.items():
        if isinstance(v, dt.datetime):
            out[k] = v.strftime("%Y-%m-%d %H:%M:%S")
        else:
            out[k] = v
    return out
