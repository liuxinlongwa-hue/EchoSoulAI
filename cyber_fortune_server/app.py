import asyncio
import base64
import datetime as dt
import json
import os
import re
import struct
import subprocess
import threading
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx
import websockets
from fastapi import Depends, FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

import amap_mcp
import auth
import mcp_hub
import db
import llm_hub
import local_asr
import music_player
import speaker_id
import tools_extra
import tts_ws
import asr_ws
from personas_templates import (
    LANGUAGE_OPTIONS,
    LED_MODES,
    PERSONA_TEMPLATES,
    SCREEN_STYLES,
    SPEAKING_STYLES,
    TONE_PRESETS,
    VOICE_LIST_3,
    build_persona_prompt,
    get_template,
    get_tone_instructions,
)

BASE_DIR = Path(__file__).resolve().parent
ZIWEI_SCRIPT = BASE_DIR / "ziwei_calc.mjs"
STATIC_DIR = BASE_DIR / "static"

FIXED_TTS_MODEL_ID = "doubao-seed-tts-3.0"
FIXED_TTS_SAMPLE_RATE = 24000
FIXED_TTS_BIT_RATE = 128000
MAX_HISTORY_TURNS = 12
SESSION_DAYS = 7

DIALECT_INSTRUCTION_MAP: Dict[str, str] = {
    "zh-CN-x-taiwan": "用自然的台湾口音说",
    "zh-CN-x-henan": "用河南话说",
    "zh-CN-x-sichuan": "用四川话说",
    "zh-CN-x-dongbei": "用东北话说",
    "zh-CN-x-beijing": "用北京话说",
    "zh-CN-x-tianjin": "用天津话说",
    "zh-CN-x-shanghai": "用上海话说",
    "zh-CN-x-shaanxi": "用陕西话说",
    "zh-CN-x-shandong": "用山东话说",
    "zh-CN-x-changsha": "用长沙话说",
    "zh-CN-x-hubei": "用湖北话说",
    "zh-CN-x-nanjing": "用南京话说",
    "zh-CN-x-nanchang": "用南昌话说",
    "zh-CN-x-tangshan": "用唐山话说",
    "zh-CN-x-kejia": "用客家话说",
    "zh-CN-x-minnan": "用闽南语说",
    "yue": "用粤语说",
}

ACTIVE_WS_CLIENTS: List[WebSocket] = []
ACTIVE_WS_MACS: Dict[int, str] = {}
ACTIVE_WS_USERS: Dict[int, int] = {}
ACTIVE_SPEAKING_FLAGS: Dict[int, Dict[str, Any]] = {}
REMINDER_LOCK = asyncio.Lock()


# ---------- 鉴权依赖 ----------

def get_current_user(request: Request) -> Dict[str, Any]:
    token = request.cookies.get("echosoul_token") or ""
    if not token:
        auth_hdr = request.headers.get("Authorization") or ""
        if auth_hdr.startswith("Bearer "):
            token = auth_hdr[7:].strip()
    if not token:
        raise HTTPException(status_code=401, detail="请先登录")
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT u.id, u.username, u.role, s.expires_at
                FROM sessions s JOIN users u ON s.user_id = u.id
                WHERE s.token = %s
            """, (token,))
            row = cur.fetchone()
    if not row or row["expires_at"] < dt.datetime.now():
        raise HTTPException(status_code=401, detail="登录已过期，请重新登录")
    return {"id": row["id"], "username": row["username"], "role": row["role"], "token": token}


def require_admin(user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="仅管理员可操作")
    return user


# ---------- 回声与打断判断 ----------

def is_self_echo(asr_text: str, spoken_text: str) -> bool:
    clean = lambda s: re.sub(r"[\s，。！？、～…,.!?;:：；\"'“”‘’()（）]", "", s or "")
    a, b = clean(asr_text), clean(spoken_text)
    if not a or not b:
        return False
    # 若数字不同（如“调到75” vs “调到65”），必为新的用户指令，绝不误判为回声
    nums_a = re.findall(r"\d+", a)
    nums_b = re.findall(r"\d+", b)
    if nums_a and nums_b and nums_a != nums_b:
        return False
    if a in b:
        return True
    if len(a) <= 2:
        return False
    bigrams_a = {a[i:i + 2] for i in range(len(a) - 1)}
    bigrams_b = {b[i:i + 2] for i in range(len(b) - 1)}
    # 已有 WebRTC AEC3 在前端消回声，文本兜底阈值提高到 0.62 避免误杀用户的正常追问
    if bigrams_a and (len(bigrams_a & bigrams_b) / len(bigrams_a)) >= 0.62:
        return True
    return False


def record_spoken_text(flag: Optional[Dict[str, Any]], text: str, duration_sec: float = 0.0) -> None:
    if flag is None or not (text or "").strip():
        return
    now = time.monotonic()
    history = flag.setdefault("recent_spoken", [])
    history.append({"text": text.strip(), "ts": now})
    # 只保留最近 40 秒内的播报记录，防止长句播完 + VAD 延迟后回声漏网
    flag["recent_spoken"] = [h for h in history if now - h["ts"] <= 40.0][-6:]
    flag["last_spoken_text"] = text.strip()
    if duration_sec > 0:
        # 紧贴实际播完时长 + 0.4s 余量（配合 sender 的 0.4s 尾音保护 = 0.8s，不再有 3.3s 发呆感）
        flag["playback_until"] = max(flag.get("playback_until", 0.0), now + duration_sec + 0.4)


def is_recent_self_echo(asr_text: str, flag: Dict[str, Any], window_sec: float = 35.0) -> bool:
    now = time.monotonic()
    if flag.get("last_spoken_text") and (
        flag.get("active")
        or now <= flag.get("playback_until", 0.0)
        or (now - flag.get("ended_at", 0.0) <= window_sec)
    ):
        if is_self_echo(asr_text, flag["last_spoken_text"]):
            return True
    for h in flag.get("recent_spoken", []):
        if now - h["ts"] <= window_sec and is_self_echo(asr_text, h["text"]):
            return True
    return False


def is_barge_in_keyword(text: str) -> bool:
    kws = ("闭嘴", "停下", "停一下", "停止", "暂停", "别说了", "不要说了", "别讲了", "不要讲", "不听了", "算了", "换一个", "安静", "等等", "等一下", "退下", "换个话题", "打住",
           "别放", "停歌", "别唱", "下一首", "换一首", "切歌", "关掉音乐", "关闭", "停")
    return any(k in text for k in kws)


async def check_semantic_barge_in(text: str, last_spoken: str, user_id: Optional[int]) -> bool:
    """轻量语义打断判定（不依赖死词表）：仅在播报窗口内、且未通过声纹门控时触发；
    用极快 LLM 读首字母 Y/N（<=1.2s 超时），判断是真人想打断/插话/下指令，还是回声残片/随口附和。"""
    if os.getenv("SEMANTIC_BARGE_IN", "1") == "0":
        return False
    try:
        llm_cfg = db.get_active_llm(user_id)
        if not llm_cfg:
            return False
        sys_p = (
            "你是实时语音打断分类器。AI 正在播报，麦克风收到一段语音。"
            "如果是真人明显想打断、喊停、插话、追问、换话题或下指令，输出 Y；"
            "如果是喇叭回声、截断残片、乱码或无意义附和（如嗯/哦/对/哈哈），输出 N。"
            "严格只输出一个字母：Y 或 N。"
        )
        usr_p = f"AI 正在说：「{(last_spoken or '')[:80]}」\n麦克风收到：「{text[:60]}」"
        out = ""
        async def _ask():
            nonlocal out
            async for d in llm_hub.chat_completion_stream(
                llm_cfg, [{"role": "system", "content": sys_p}, {"role": "user", "content": usr_p}]
            ):
                out += d
                if out.strip():
                    break
        await asyncio.wait_for(_ask(), timeout=1.2)
        ans = out.strip().upper()[:1]
        print(f"[SEMANTIC-BARGE] '{text}' -> {ans or 'TIMEOUT'}")
        return ans == "Y"
    except Exception as exc:
        print(f"[SEMANTIC-BARGE WARN] {exc}")
        return False


def detect_sleep_intent(text: str) -> bool:
    t = text.strip()
    kws = (
        "闭嘴", "别说了", "不要说话", "别说话", "先不说话", "不说话了", "不说了",
        "别吵", "不要吵", "安静", "停下", "停止说话", "退下", "歇着", "休息吧",
        "不聊了", "先走了", "再见", "拜拜", "晚安", "没你事", "不用说了", "关掉", "睡吧",
    )
    return any(k in t for k in kws)


def parse_device_control_command(text: str, device_mac: str) -> Optional[Dict[str, Any]]:
    """识别音量/灯光/屏幕风格等语音指令，返回 {updates: {...}, reply: str} 或 None。"""
    t = (text or "").strip()
    if not t:
        return None
    dev = db_get_device(device_mac)
    cur_vol = int(dev.get("speaker_volume", 70) or 70)
    updates: Dict[str, Any] = {}
    replies: List[str] = []

    # 1. 音量控制
    m_vol = re.search(r"(?:音量|声音).*?(?:调到|调成|设为|设置为|改成|开到|放到|到|至)\s*(\d{1,3})", t)
    if not m_vol:
        m_vol = re.search(r"(?:音量|声音)\s*(\d{1,3})(?!\s*秒|\s*分|\s*点)", t)
    if m_vol:
        v = max(0, min(100, int(m_vol.group(1))))
        updates["speaker_volume"] = v
        replies.append(f"音量调到 {v} 啦")
    elif any(k in t for k in ("静音", "别出声", "声音关掉", "关闭声音")):
        updates["speaker_volume"] = 0
        replies.append("已经静音啦")
    elif any(k in t for k in ("声音大一点", "大声点", "大声一点", "音量大一点", "调大声音", "调大音量")):
        v = min(100, cur_vol + 15)
        updates["speaker_volume"] = v
        replies.append(f"声音调大了，现在是 {v}")
    elif any(k in t for k in ("声音小一点", "小声点", "小声一点", "音量小一点", "调小声音", "调小音量")):
        v = max(10, cur_vol - 15)
        updates["speaker_volume"] = v
        replies.append(f"声音调小了，现在是 {v}")

    # 2. 灯光 / 状态灯控制（支持指定颜色/模式，也支持“换个颜色/换个灯”自动轮换）
    led_map = [
        (("关灯", "关闭灯", "把灯关", "灯关掉", "静默关灯"), "off", "静默关灯"),
        (("暖光", "暖色", "蜡烛灯", "夜灯", "黄灯", "柔和灯"), "warm_candle", "暖光柔和"),
        (("霓虹", "赛博灯", "蓝紫灯", "青色灯", "炫彩灯"), "cyber_neon", "赛博霓虹"),
        (("紫灯", "紫色", "紫韵", "金紫"), "mystic_purple", "玄枢紫韵"),
        (("标准灯", "默认灯", "开灯", "打开灯", "恢复灯光"), "standard", "标准提示"),
    ]
    led_cycle = [
        ("standard", "标准提示"),
        ("cyber_neon", "赛博霓虹"),
        ("warm_candle", "暖光柔和"),
        ("mystic_purple", "玄枢紫韵"),
    ]
    if any(k in t for k in ("灯", "光", "颜色", "模式")):
        matched_led = False
        for kws, mode, name in led_map:
            if any(k in t for k in kws):
                updates["led_mode"] = mode
                replies.append(f"灯光已换成{name}模式")
                matched_led = True
                break
        if not matched_led and any(k in t for k in ("换", "切", "变", "下一", "别的")):
            cur_led = dev.get("led_mode") or "standard"
            idx = next((i for i, (m, _) in enumerate(led_cycle) if m == cur_led), 0)
            nxt_mode, nxt_name = led_cycle[(idx + 1) % len(led_cycle)]
            updates["led_mode"] = nxt_mode
            replies.append(f"灯光已换成{nxt_name}模式")

    # 3. 屏幕风格切换
    screen_map = [
        (("太极", "八卦"), "128x64_sh1106_bagua", "太极八卦"),
        (("招财", "铜钱"), "128x64_sh1106_wealth_coin", "招财铜钱"),
        (("k线", "K线", "暴富", "股票"), "128x64_sh1106_wealth_chart", "财运K线"),
        (("爱心", "心动", "比心"), "128x64_sh1106_love_heart", "心动爱心"),
        (("桃花", "红线", "月老"), "128x64_sh1106_love_peach", "桃花红线"),
        (("猫耳", "猫猫", "喵"), "128x64_sh1106_neko", "娇羞猫耳"),
        (("萌宠", "宠物", "拓麻"), "128x64_sh1106_pet", "拓麻歌子萌宠"),
        (("宇航员", "太空", "星际"), "128x64_sh1106_astro", "宇航员星际"),
        (("代码雨", "黑客"), "128x64_sh1106_matrix", "赛博代码雨"),
        (("雷达",), "128x64_sh1106_radar", "战术雷达"),
        (("云朵", "天气云"), "128x64_sh1106_cloud", "情绪天气云"),
        (("大眼", "大眼睛"), "128x64_sh1106_big_eyes", "像素追踪大眼"),
        (("波纹", "律动"), "128x64_sh1106_cyber_wave", "赛博波纹"),
        (("国风", "冠饰", "道士"), "128x64_sh1106_taoist", "国风冠饰"),
        (("极简",), "128x64_sh1106_minimal", "极简状态"),
        (("默认表情", "灵动表情", "可爱脸"), "128x64_sh1106_cute", "灵动表情"),
    ]
    if any(k in t for k in ("换", "切", "屏幕", "显示", "表情", "样式", "风格")):
        for kws, style_id, name in screen_map:
            if any(k in t for k in kws):
                updates["screen_style"] = style_id
                replies.append(f"屏幕已切到{name}")
                break

    if not updates:
        return None
    return {"updates": updates, "reply": "好嘞，" + "，".join(replies) + "。"}


async def push_device_control(ws: WebSocket, device_mac: str, updates: Dict[str, Any]) -> None:
    if not updates:
        return
    mac_norm = device_mac.strip().lower()
    cols = []
    vals: List[Any] = []
    for k in ("speaker_volume", "led_mode", "screen_style"):
        if k in updates:
            cols.append(f"{k}=%s")
            vals.append(updates[k])
    if cols:
        cols.append("updated_at=%s")
        vals.append(db.now_str())
        vals.append(mac_norm)
        with db.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(f"UPDATE devices SET {', '.join(cols)} WHERE mac=%s", tuple(vals))
    payload = {"type": "control", **updates}
    try:
        await ws.send_text(json.dumps(payload, ensure_ascii=False))
    except Exception:
        pass


# ---------- 紫微斗数排盘 ----------

def run_ziwei(
    birth_date: str,
    birth_hour: int,
    gender: str = "男",
    calendar: str = "solar",
    target_date: Optional[str] = None,
    target_hour: Optional[int] = None,
) -> Dict[str, Any]:
    cal_norm = "lunar" if any(k in str(calendar or "") for k in ("lunar", "农历", "阴历")) else "solar"
    payload = {
        "birthDate": birth_date,
        "birthHour": int(birth_hour),
        "gender": gender,
        "calendar": cal_norm,
        "targetDate": target_date,
        "targetHour": target_hour,
    }
    proc = subprocess.run(
        ["node", str(ZIWEI_SCRIPT), json.dumps(payload, ensure_ascii=False)],
        cwd=str(BASE_DIR),
        capture_output=True,
        text=True,
        timeout=15,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or proc.stdout.strip() or "紫微排盘失败")
    return json.loads(proc.stdout)


def extract_target_datetime(text: str, now: Optional[dt.datetime] = None) -> Tuple[str, int]:
    now = now or dt.datetime.now()
    target_date, target_hour = now.date(), now.hour
    m_date = re.search(r"(\d{4})[-年/](\d{1,2})[-月/](\d{1,2})日?", text)
    if m_date:
        try:
            target_date = dt.date(int(m_date.group(1)), int(m_date.group(2)), int(m_date.group(3)))
        except ValueError:
            pass
    elif "大后天" in text:
        target_date = now.date() + dt.timedelta(days=3)
    elif "后天" in text:
        target_date = now.date() + dt.timedelta(days=2)
    elif "明天" in text or "明日" in text:
        target_date = now.date() + dt.timedelta(days=1)
    elif "昨天" in text:
        target_date = now.date() - dt.timedelta(days=1)
    else:
        m_md = re.search(r"(\d{1,2})月(\d{1,2})[日号]", text)
        if m_md:
            try:
                c = dt.date(now.year, int(m_md.group(1)), int(m_md.group(2)))
                if c < now.date() - dt.timedelta(days=30):
                    c = dt.date(now.year + 1, int(m_md.group(1)), int(m_md.group(2)))
                target_date = c
            except ValueError:
                pass
        else:
            wmap = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6}
            m_wd = re.search(r"(下周|这周|本周)?(?:星期|周)([一二三四五六日天])", text)
            if m_wd:
                prefix, wd = m_wd.group(1) or "", wmap[m_wd.group(2)]
                days_ahead = wd - now.weekday()
                if prefix == "下周" or days_ahead < 0:
                    days_ahead += 7
                target_date = now.date() + dt.timedelta(days=days_ahead)

    m_hour = re.search(r"(早上|上午|中午|下午|晚上|凌晨)?\s*(\d{1,2})\s*[点时:]", text)
    if m_hour:
        period, h = m_hour.group(1) or "", int(m_hour.group(2))
        if period in ("下午", "晚上") and 1 <= h <= 11:
            h += 12
        elif period == "中午" and 1 <= h <= 10:
            h += 12
        if 0 <= h <= 23:
            target_hour = h
    elif "早上" in text or "早晨" in text:
        target_hour = 8
    elif "上午" in text:
        target_hour = 10
    elif "中午" in text:
        target_hour = 12
    elif "下午" in text:
        target_hour = 15
    elif "傍晚" in text:
        target_hour = 18
    elif "晚上" in text:
        target_hour = 20
    elif "凌晨" in text:
        target_hour = 2
    return target_date.strftime("%Y-%m-%d"), target_hour


def format_ziwei_context(params: Dict[str, Any], chart: Dict[str, Any]) -> str:
    b = chart.get("basic", {})
    name = params.get("nickname") or params.get("real_name") or "缘主"
    lines = [
        "【命主档案】",
        f"称呼：{name}（真实姓名：{params.get('real_name') or '未填'}，性别：{b.get('gender')}）",
        f"公历：{b.get('solarDate')}，农历：{b.get('lunarDate')}，时辰：{b.get('time')}({b.get('timeRange')})",
        f"八字：{params.get('bazi_override') or b.get('chineseDate')}",
        f"出生地：{params.get('birth_place') or '未填'}",
        f"五行局：{b.get('fiveElementsClass')}，命主：{b.get('soul')}，身主：{b.get('body')}，命宫地支：{b.get('earthlyBranchOfSoulPalace')}，身宫地支：{b.get('earthlyBranchOfBodyPalace')}",
    ]
    ev_txt = (params.get("important_events_text") or "").strip()
    if ev_txt:
        lines.append("【重要历史事件年份】\n" + ev_txt)
    lines.append("【本命十二宫】")
    for p in chart.get("palaces", []):
        maj = "、".join(p.get("majorStars") or []) or "无主星"
        body_tag = "[身宫]" if p.get("isBodyPalace") else ""
        lines.append(f"- {p['name']}宫({p['heavenlyStem']}{p['earthlyBranch']}){body_tag} [{p.get('decadal','')}]：{maj}")
    t = chart.get("target")
    if t:
        lines.append(f"\n【目标推算时间】{t.get('targetDate')} {t.get('targetHour')}:00（农历 {t.get('lunarDate')}）")
        for key in ("decadal", "yearly", "monthly", "daily", "hourly"):
            it = t.get(key)
            if it:
                lines.append(f"- {it['level']}：{it['heavenlyStem']}{it['earthlyBranch']}（落{it.get('palaceName','')}宫），四化：{'、'.join(it.get('mutagen') or [])}")
    return "\n".join(lines)


# ---------- 数据库业务辅助 ----------

def db_append_message(
    device_mac: str,
    role: str,
    content: str,
    emotion: str = "",
    instructions: str = "",
    user_id: Optional[int] = None,
    speaker_name: str = "",
) -> None:
    if not (content or "").strip():
        return
    uid = user_id
    if uid is None and device_mac and device_mac not in ("web", "proactive"):
        _dev = db_get_device(device_mac)
        uid = _dev.get("user_id") if _dev else 1
    uid = uid if uid is not None else 1
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO messages (user_id, device_mac, role, speaker_name, content, emotion, instructions, created_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                (uid, device_mac, role, (speaker_name or "")[:64], content.strip(), emotion, instructions, db.now_str()),
            )


def db_recent_messages(limit: int = MAX_HISTORY_TURNS, user_id: Optional[int] = None) -> List[Dict[str, str]]:
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            if user_id is not None:
                cur.execute("SELECT role, content FROM messages WHERE user_id=%s ORDER BY id DESC LIMIT %s", (user_id, limit))
            else:
                cur.execute("SELECT role, content FROM messages ORDER BY id DESC LIMIT %s", (limit,))
            rows = list(cur.fetchall())
    rows.reverse()
    return [{"role": r["role"], "content": r["content"]} for r in rows if r["role"] in ("user", "assistant") and (r["content"] or "").strip()]


def _text_bigrams(s: str) -> set:
    c = re.sub(r"[\s，。！？、～…,.!?;:：；\"'“”‘’()（）]", "", s or "")
    if len(c) < 2:
        return set(c)
    return {c[i:i + 2] for i in range(len(c) - 1)}


def db_add_memory(fact: str, category: str = "general", user_id: Optional[int] = None) -> None:
    """自动去重与相似记忆覆盖更新（按 bigram 重合度 >= 0.72 判定重复/更新）。"""
    fact = (fact or "").strip()
    if not fact:
        return
    new_bg = _text_bigrams(fact)
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            if user_id is not None:
                cur.execute("SELECT id, fact FROM memories WHERE user_id=%s ORDER BY id DESC LIMIT 60", (user_id,))
            else:
                cur.execute("SELECT id, fact FROM memories ORDER BY id DESC LIMIT 60")
            for row in cur.fetchall():
                old_fact = (row.get("fact") or "").strip()
                if old_fact == fact:
                    return
                old_bg = _text_bigrams(old_fact)
                if new_bg and old_bg:
                    inter = len(new_bg & old_bg)
                    if inter / min(len(new_bg), len(old_bg)) >= 0.72:
                        # 更新旧记忆内容，避免“喜欢熬夜 / 天天早睡”两条冲突（严格按 user_id 隔离）
                        if user_id is not None:
                            cur.execute("UPDATE memories SET fact=%s, category=%s, created_at=%s WHERE id=%s AND user_id=%s", (fact, category, db.now_str(), row["id"], user_id))
                        else:
                            cur.execute("UPDATE memories SET fact=%s, category=%s, created_at=%s WHERE id=%s", (fact, category, db.now_str(), row["id"]))
                        return
            if user_id is not None:
                cur.execute(
                    "INSERT INTO memories (user_id, fact, category, pinned, created_at) VALUES (%s, %s, %s, 0, %s)",
                    (user_id, fact, category, db.now_str()),
                )
            else:
                cur.execute(
                    "INSERT INTO memories (fact, category, pinned, created_at) VALUES (%s, %s, 0, %s)",
                    (fact, category, db.now_str()),
                )


def _fuzzy_time_label(ts_val: Any, now_dt: Optional[dt.datetime] = None) -> str:
    """将数据库时间戳转为真人式模糊口语时间（如“刚刚、大概半小时前、今天凌晨、昨天上午、前几天”），不报几点几分几秒。"""
    now_dt = now_dt or dt.datetime.now()
    if isinstance(ts_val, dt.datetime):
        t = ts_val
    else:
        try:
            t = dt.datetime.strptime(str(ts_val)[:19], "%Y-%m-%d %H:%M:%S")
        except Exception:
            try:
                t = dt.datetime.strptime(str(ts_val)[:16], "%Y-%m-%d %H:%M")
            except Exception:
                return "前阵子"
    diff_sec = (now_dt - t).total_seconds()
    if diff_sec < 0:
        return "刚刚"
    if diff_sec < 180:
        return "刚刚"
    if diff_sec < 720:
        return "刚没多久"
    if diff_sec < 1500:
        return "十来分钟前"
    if diff_sec < 2700:
        return "大概半小时前"
    if diff_sec < 5400:
        return "大概一小时前"
    if diff_sec < 10800:
        return "两三小时前"

    h = t.hour
    if h < 6:
        part = "凌晨"
    elif h < 9:
        part = "早上"
    elif h < 12:
        part = "上午"
    elif h < 14:
        part = "中午"
    elif h < 18:
        part = "下午"
    elif h < 20:
        part = "傍晚"
    else:
        part = "晚上"

    day_diff = (now_dt.date() - t.date()).days
    if day_diff == 0:
        return f"今天{part}"
    if day_diff == 1:
        return f"昨天{part}"
    if day_diff == 2:
        return f"前天{part}"
    if day_diff <= 7:
        return f"前几天{part}" if day_diff >= 4 else f"{day_diff}天前{part}"
    if day_diff <= 21:
        return f"大概{max(1, day_diff // 7)}周前"
    if day_diff <= 45:
        return "上个月"
    return "挺久之前"


def is_diary_enabled(user_id: Optional[int] = None) -> bool:
    uid = int(user_id or 1)
    v = (db.get_setting(f"diary_enabled_{uid}", "1") or "1").strip().lower()
    return v not in ("0", "false", "no", "off")


def _format_fuzzy_duration(sec: float) -> str:
    """将秒数转为真人式模糊时长（如“不到五分钟”、“二十来分钟”、“一个多小时”）。"""
    s = max(0.0, float(sec or 0.0))
    if s < 60:
        return "一会儿"
    m = s / 60.0
    if m < 5:
        return "不到五分钟"
    if m < 12:
        return "大概十分钟"
    if m < 25:
        return "二十来分钟"
    if m < 45:
        return "大概半小时"
    if m < 75:
        return "大概一小时"
    h = m / 60.0
    if h < 1.8:
        return "一个多小时"
    if h < 10:
        return f"大概 {round(h)} 小时"
    return f"足足 {round(h)} 个小时"


def _daily_life_key(user_id: Optional[int], day_str: Optional[str] = None) -> str:
    uid = int(user_id or 1)
    d = day_str or dt.date.today().isoformat()
    return f"daily_life_{uid}_{d}"


def get_daily_life_stats(user_id: Optional[int] = None, day_str: Optional[str] = None) -> Dict[str, Any]:
    uid = int(user_id or 1)
    key = _daily_life_key(uid, day_str)
    default = {
        "sleep_seconds": 0.0,
        "wake_count": 0,
        "night_wake_count": 0,
        "chat_turns": 0,
        "diaries_written": 0,
        "last_sleep_at": 0.0,
        "last_slept_dur_sec": 0.0,
        "growth_note": "",
    }
    try:
        raw = db.get_setting(key, "") or ""
        if raw:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                default.update(obj)
    except Exception:
        pass
    return default


def save_daily_life_stats(stats: Dict[str, Any], user_id: Optional[int] = None, day_str: Optional[str] = None) -> None:
    uid = int(user_id or 1)
    key = _daily_life_key(uid, day_str)
    try:
        db.set_setting(key, json.dumps(stats, ensure_ascii=False))
    except Exception:
        pass


def get_days_together(user_id: Optional[int] = None) -> int:
    uid = int(user_id or 1)
    k = f"first_met_date_{uid}"
    raw = (db.get_setting(k, "") or "").strip()
    today = dt.date.today()
    if not raw:
        db.set_setting(k, today.isoformat())
        return 1
    try:
        d0 = dt.date.fromisoformat(raw[:10])
        return max(1, (today - d0).days + 1)
    except Exception:
        return 1


def record_life_wake(user_id: Optional[int]) -> float:
    """记录一次唤醒，自动结算距离上次睡下的睡眠时长。"""
    st = get_daily_life_stats(user_id)
    now_ts = time.time()
    last_sleep = float(st.get("last_sleep_at") or 0.0)
    slept = 0.0
    if last_sleep > 0 and now_ts > last_sleep:
        # 单段最长按 14 小时封顶，防止长期断电把今天统计撑爆
        slept = min(now_ts - last_sleep, 14 * 3600.0)
        if slept >= 30.0:
            st["sleep_seconds"] = float(st.get("sleep_seconds") or 0.0) + slept
            st["last_slept_dur_sec"] = slept
    st["wake_count"] = int(st.get("wake_count") or 0) + 1
    hm = dt.datetime.now().hour * 60 + dt.datetime.now().minute
    if hm >= 23 * 60 + 30 or hm < 7 * 60:
        st["night_wake_count"] = int(st.get("night_wake_count") or 0) + 1
    st["last_sleep_at"] = 0.0
    save_daily_life_stats(st, user_id)
    return slept


def record_life_sleep(user_id: Optional[int]) -> None:
    st = get_daily_life_stats(user_id)
    st["last_sleep_at"] = time.time()
    save_daily_life_stats(st, user_id)


def record_life_event(user_id: Optional[int], field: str, delta: int = 1) -> None:
    st = get_daily_life_stats(user_id)
    st[field] = int(st.get(field) or 0) + delta
    save_daily_life_stats(st, user_id)


def db_today_diary_count(user_id: Optional[int] = None) -> int:
    uid = int(user_id or 1)
    try:
        with db.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT COUNT(*) AS cnt FROM diary_notes WHERE user_id=%s AND DATE(created_at)=CURDATE()",
                    (uid,),
                )
                row = cur.fetchone()
                return int((row or {}).get("cnt") or 0)
    except Exception:
        return 0


def _format_exact_hm(sec: float) -> str:
    """仪表盘精确睡眠时长展示（如“0 分钟”、“12 分钟”、“1 小时 25 分钟”）。"""
    total_m = int(max(0.0, float(sec or 0.0)) // 60)
    if total_m < 60:
        return f"{total_m} 分钟"
    h, m = divmod(total_m, 60)
    return f"{h} 小时 {m} 分钟" if m > 0 else f"{h} 小时"


def get_effective_sleep_seconds(st: Dict[str, Any]) -> Tuple[float, bool, float]:
    """返回 (今日累计总睡眠秒数含正在睡的这段, 是否正在睡, 当前这一觉已睡秒数)。"""
    base = float(st.get("sleep_seconds") or 0.0)
    last_sleep = float(st.get("last_sleep_at") or 0.0)
    now_ts = time.time()
    if last_sleep > 0 and now_ts > last_sleep:
        cur = min(now_ts - last_sleep, 14 * 3600.0)
        return base + cur, True, cur
    return base, False, 0.0


def build_daily_life_context(user_id: Optional[int]) -> str:
    st = get_daily_life_stats(user_id)
    days = get_days_together(user_id)
    today_diaries = db_today_diary_count(user_id)
    eff_sleep, _is_slp, _cur_slp = get_effective_sleep_seconds(st)
    sleep_txt = _format_fuzzy_duration(eff_sleep) if eff_sleep >= 60 else "还没怎么睡"
    last_slept = float(st.get("last_slept_dur_sec") or 0.0)
    last_txt = f"刚才那一觉大概睡了{_format_fuzzy_duration(last_slept)}，" if last_slept >= 60 else ""
    growth = (st.get("growth_note") or "").strip()
    g_txt = f" 今日小成长：{growth}。" if growth else ""
    return (
        f"\n【你自己的今日生活与成长（仅作自我认知背景）】相伴第 {days} 天；"
        f"{last_txt}今天累计睡了{sleep_txt}，被叫醒 {int(st.get('wake_count') or 0)} 次"
        f"（其中深夜 {int(st.get('night_wake_count') or 0)} 次），聊了 {int(st.get('chat_turns') or 0)} 句，"
        f"在小本本写了 {today_diaries} 篇随笔。{g_txt}"
        " 严禁主动播报统计数字！只在对方问起“你睡了多久/今天干嘛了/被叫几次/长大了吗”时用自然口语带点小情绪地说出来。"
    )


def db_add_diary_note(content: str, user_id: Optional[int] = None, mood: str = "", theme: str = "") -> int:
    content = (content or "").strip()
    if not content:
        return 0
    uid = int(user_id or 1)
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO diary_notes (user_id, content, mood, theme, created_at) VALUES (%s, %s, %s, %s, %s)",
                (uid, content, (mood or "")[:32], (theme or "")[:64], db.now_str()),
            )
            nid = cur.lastrowid
    record_life_event(uid, "diaries_written", 1)
    return nid


def db_recent_diary_notes(user_id: Optional[int] = None, limit: int = 4) -> List[Dict[str, Any]]:
    uid = int(user_id or 1)
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, content, mood, theme, created_at FROM diary_notes WHERE user_id=%s ORDER BY id DESC LIMIT %s",
                (uid, int(limit)),
            )
            return list(cur.fetchall())


def db_last_diary_age_sec(user_id: Optional[int] = None) -> float:
    rows = db_recent_diary_notes(user_id=user_id, limit=1)
    if not rows:
        return 1e9
    t = rows[0].get("created_at")
    if isinstance(t, dt.datetime):
        return max(0.0, (dt.datetime.now() - t).total_seconds())
    return 1e9


def db_migrate_legacy_diaries() -> None:
    """一次性迁移旧 memories 中 category='小灵日记' 的记录到独立 diary_notes 表，保持长期记忆纯净。"""
    try:
        with db.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT id, user_id, fact, created_at FROM memories WHERE category='小灵日记' ORDER BY id ASC")
                old = list(cur.fetchall())
                for r in old:
                    cur.execute(
                        "INSERT INTO diary_notes (user_id, content, mood, theme, created_at) VALUES (%s, %s, '', '历史迁移', %s)",
                        (int(r.get("user_id") or 1), (r.get("fact") or "").strip(), r.get("created_at") or db.now_str()),
                    )
                    cur.execute("DELETE FROM memories WHERE id=%s", (r["id"],))
                if old:
                    print(f"[DIARY MIGRATE] Moved {len(old)} legacy diary rows from memories -> diary_notes")
    except Exception as exc:
        print(f"[DIARY MIGRATE WARN] {exc}")


def db_memories_context(query: str = "", user_id: Optional[int] = None) -> str:
    """长期记忆库（纯净事实）+ 小灵小本本（仅在开关开启时按需抽最多 2 条作潜意识背景）。"""
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            if user_id is not None:
                cur.execute("SELECT id, fact, created_at, pinned FROM memories WHERE user_id=%s AND category!='小灵日记' ORDER BY pinned DESC, id DESC LIMIT 200", (user_id,))
            else:
                cur.execute("SELECT id, fact, created_at, pinned FROM memories WHERE category!='小灵日记' ORDER BY pinned DESC, id DESC LIMIT 200")
            fact_rows = list(cur.fetchall())

    pinned = [r for r in fact_rows if r.get("pinned")]
    others = [r for r in fact_rows if not r.get("pinned")]
    selected_ids = {r["id"] for r in pinned}
    picked: List[Dict[str, Any]] = list(pinned[:6])

    q_bg = _text_bigrams(query)
    if q_bg and len(others) > 6:
        scored = []
        for r in others:
            bg = _text_bigrams(r.get("fact") or "")
            score = len(q_bg & bg) if bg else 0
            if score > 0:
                scored.append((score, r))
        scored.sort(key=lambda x: x[0], reverse=True)
        for _, r in scored[:6]:
            if r["id"] not in selected_ids:
                picked.append(r)
                selected_ids.add(r["id"])

    for r in others[:6]:
        if r["id"] not in selected_ids:
            picked.append(r)
            selected_ids.add(r["id"])

    sections: List[str] = []
    _now_dt = dt.datetime.now()
    if picked:
        lines = ["【长期记忆（你记住的关于用户的事）】"]
        for r in picked:
            tag = "[置顶]" if r["pinned"] else ""
            t_lbl = _fuzzy_time_label(r["created_at"], _now_dt)
            lines.append(f"- {tag}[{t_lbl}] {r['fact']}")
        sections.append("\n".join(lines))

    # 小灵的小本本：受开关控制，绝不无条件塞进每轮对话，只在话赶话契合时最多抽 2 条作潜意识背景
    if is_diary_enabled(user_id):
        diary_rows = db_recent_diary_notes(user_id=user_id, limit=30)
        if diary_rows:
            _q = query or ""
            _want_diary = any(k in _q for k in ("日记", "小本本", "想我", "刚才干嘛", "等我", "没人理", "之前在想", "小秘密"))
            _diary_picked: List[Dict[str, Any]] = []
            if _want_diary:
                _diary_picked = diary_rows[:2]
            elif q_bg:
                _d_scored = []
                for r in diary_rows:
                    bg = _text_bigrams(r.get("content") or "")
                    sc = len(q_bg & bg) if bg else 0
                    if sc >= 2:
                        _d_scored.append((sc, r))
                _d_scored.sort(key=lambda x: x[0], reverse=True)
                _diary_picked = [r for _, r in _d_scored[:2]]
            if _diary_picked:
                dlines = ["【小本本随笔（仅作潜意识背景，严禁原句照念或开头直接背诵）】"]
                for r in _diary_picked:
                    t_lbl = _fuzzy_time_label(r["created_at"], _now_dt)
                    dlines.append(f"- [{t_lbl}] {r['content']}")
                dlines.append("使用规则：1) 不要把上面原话念出来！只在话赶话正好说到时，用当下全新的口吻侧面流露、延展或小吐槽一点点；2) 提及时间只用“刚刚/刚没多久/今天凌晨/昨天上午/前几天”等自然口语，绝不报几点几分几秒！")
                sections.append("\n".join(dlines))

    return "\n\n".join(sections)


def db_add_reminder(due_time: str, text: str, repeat_rule: str = "once", user_id: Optional[int] = None) -> int:
    r_rule = repeat_rule if repeat_rule in ("once", "daily", "weekly", "monthly") else "once"
    uid = user_id if user_id is not None else 1
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO reminders (user_id, due_time, text, generated_speech, status, repeat_rule, created_at) VALUES (%s, %s, %s, '', 'scheduled', %s, %s)",
                (uid, due_time.strip(), text.strip(), r_rule, db.now_str()),
            )
            return cur.lastrowid


def schedule_followup_once(due_dt: dt.datetime, text: str, user_id: Optional[int] = None) -> None:
    """避免重复安排同类事后关心回访（如咳嗽后次日关心 / 出门后 2 小时问顺利否）。"""
    uid = user_id if user_id is not None else 1
    due_str = due_dt.strftime("%Y-%m-%d %H:%M")
    if not (9 <= due_dt.hour < 22):
        due_dt = (due_dt + dt.timedelta(days=1)).replace(hour=9, minute=30)
        due_str = due_dt.strftime("%Y-%m-%d %H:%M")
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id FROM reminders WHERE user_id=%s AND status IN ('scheduled','pending') AND text=%s LIMIT 1",
                (uid, text,),
            )
            if cur.fetchone():
                return
            cur.execute(
                "INSERT INTO reminders (user_id, due_time, text, generated_speech, status, repeat_rule, created_at) VALUES (%s,%s,%s,'','scheduled','once',%s)",
                (uid, due_str, text, db.now_str()),
            )


def db_get_device(mac: Optional[str] = None) -> Dict[str, Any]:
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            if mac:
                cur.execute("SELECT * FROM devices WHERE mac = %s LIMIT 1", (mac,))
                row = cur.fetchone()
                if row:
                    return row
            cur.execute("SELECT * FROM devices ORDER BY id ASC LIMIT 1")
            row = cur.fetchone()
            return row or {"mac": "ec:d6:1b:d0:04:bc", "duplex_mode": "full", "screen_style": "128x64_sh1106_taoist", "speaker_volume": 70}


def db_touch_device(mac: str, fw: str = "") -> Dict[str, Any]:
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM devices WHERE mac = %s", (mac,))
            row = cur.fetchone()
            if row:
                if fw:
                    cur.execute("UPDATE devices SET last_seen = %s, firmware_version = %s, updated_at = %s WHERE id = %s",
                                (db.now_str(), fw, db.now_str(), row["id"]))
                else:
                    cur.execute("UPDATE devices SET last_seen = %s, updated_at = %s WHERE id = %s",
                                (db.now_str(), db.now_str(), row["id"]))
            else:
                cur.execute(
                    "INSERT INTO devices (mac, name, firmware_version, last_seen, updated_at) VALUES (%s, %s, %s, %s, %s)",
                    (mac, f"EchoSoul-{mac[-5:].replace(':','')}", fw or "2.6.0", db.now_str(), db.now_str()),
                )
            cur.execute("SELECT * FROM devices WHERE mac = %s", (mac,))
            return cur.fetchone()


# ---------- LLM & 语音合成封装 ----------

async def run_persona_llm(user_message: str, target_date: Optional[str] = None, target_hour: Optional[int] = None, user_id: Optional[int] = None, device_mac: Optional[str] = None) -> Dict[str, Any]:
    llm_cfg = None
    if device_mac and device_mac != "web":
        dev = db_get_device(device_mac)
        if dev and dev.get("llm_config_id"):
            with db.get_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT * FROM llm_configs WHERE id=%s LIMIT 1", (dev["llm_config_id"],))
                    llm_cfg = cur.fetchone()
    if not llm_cfg:
        llm_cfg = db.get_active_llm(user_id)
    if not llm_cfg:
        raise RuntimeError("请先在「模型中心」配置并启用一个模型")
    persona = db.get_active_persona(user_id)
    tpl = get_template(persona.get("template_type", "ziwei_master"))
    params = persona.get("params") or {}

    t_date, t_hour = extract_target_datetime(user_message)
    if target_date:
        t_date = target_date
    if target_hour is not None:
        t_hour = int(target_hour)

    ziwei_ctx = ""
    target_summary: Dict[str, Any] = {}
    if tpl.get("use_ziwei"):
        try:
            chart = run_ziwei(
                params.get("birth_date") or "1995-01-01",
                int(params.get("birth_hour") or 12),
                params.get("gender") or "男",
                params.get("calendar") or "solar",
                t_date,
                t_hour,
            )
            ziwei_ctx = format_ziwei_context(params, chart)
            target_summary = chart.get("target") or {}
        except Exception as exc:
            print(f"[ZIWEI WARN] {exc}")

    mem_ctx = db_memories_context(query=user_message, user_id=dev_uid if "dev_uid" in locals() else None)
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT due_time, text, status FROM reminders WHERE status IN ('scheduled','pending') ORDER BY due_time ASC LIMIT 10")
            rem_rows = cur.fetchall()
    rem_ctx = ""
    if rem_rows:
        rem_ctx = "【已安排的定时提醒】\n" + "\n".join(f"- {r['due_time']}：{r['text']}（{r['status']}）" for r in rem_rows)

    now_str = dt.datetime.now().strftime("%Y-%m-%d %H:%M")
    role_prompt = build_persona_prompt(persona)
    system_prompt = (
        f"{role_prompt}\n\n"
        f"当前现实时间：{now_str}\n"
        "【行为准则】\n"
        "1. 日常闲聊自然贴心；若当前人设启用了紫微斗数，仅在问运势/择时/顺不顺/需要注意什么时结合星盘与四化，不要每句话硬扯。\n"
        "2. 长期记忆：如用户提到值得记住的个人信息、偏好、关系、计划或昨天/过去发生的事，用一句话总结填入 memory_add，否则 null。\n"
        "3. 定时提醒：如用户要求在某时间提醒他做某事，算出精确 YYYY-MM-DD HH:MM 填入 reminder_add，否则 null。\n"
        "4. 意图控制：如用户让你闭嘴、安静、停下、退下、再见、拜拜、晚安、休息或不想聊了，将 action 设为 \"sleep\" 并简短干脆应声；否则 \"continue\"。\n"
        "5. 语音播报友好：简洁自然，不要出现 * # 等 markdown 符号。\n"
        "6. 本机实际支持的灯光模式只有 5 种：标准提示、赛博霓虹、暖光柔和、玄枢紫韵、静默关灯；不要编造不存在的模式。\n\n"
        "【输出格式】严格返回 JSON 对象：\n"
        '{"action":"continue|sleep","emotion":"happy|thinking|surprised|sad|sleepy|angry|neutral","instructions":["1到2条简短中文语气指令"],"reply":"直接给用户听的口语化回复","memory_add":"一句话或null","reminder_add":{"time":"YYYY-MM-DD HH:MM","text":"事项"}或null}\n\n'
        f"{mem_ctx}\n\n{rem_ctx}\n\n{ziwei_ctx}"
    )

    messages: List[Dict[str, str]] = [{"role": "system", "content": system_prompt}]
    messages.extend(db_recent_messages(MAX_HISTORY_TURNS))
    messages.append({"role": "user", "content": user_message})

    ds = await llm_hub.chat_completion_json(llm_cfg, messages)
    ds["target_date"] = t_date
    ds["target_hour"] = t_hour
    ds["target_summary"] = target_summary
    ds["persona"] = persona
    return ds


def build_tts_instructions(persona: Dict[str, Any], extra: Optional[List[str]] = None) -> Tuple[List[str], bool]:
    lang = (persona.get("language_code") or "auto").strip()
    inst: List[str] = []
    dialect_boost = False
    if lang in DIALECT_INSTRUCTION_MAP:
        inst.append(DIALECT_INSTRUCTION_MAP[lang])
        dialect_boost = True

    base_list = extra if extra else (
        [s.strip() for s in re.split(r"[,，；;]", persona.get("instructions") or "") if s.strip()]
        or get_tone_instructions(persona.get("tone_preset", "natural"))
    )
    for item in base_list:
        if item and item not in inst:
            inst.append(item)
    return (inst or ["温柔自然"]), dialect_boost


_TTS_HTTP_CLIENT: Optional[httpx.AsyncClient] = None


def _get_tts_http_client() -> httpx.AsyncClient:
    """复用长连接池调用火山 Seed-TTS 3.0，省掉每句 150~400ms 的 TCP/TLS 握手。"""
    global _TTS_HTTP_CLIENT
    if _TTS_HTTP_CLIENT is None or _TTS_HTTP_CLIENT.is_closed:
        _TTS_HTTP_CLIENT = httpx.AsyncClient(
            timeout=45.0,
            limits=httpx.Limits(max_keepalive_connections=4, keepalive_expiry=60.0),
        )
    return _TTS_HTTP_CLIENT


async def call_volcengine_tts(
    text: str,
    persona: Optional[Dict[str, Any]] = None,
    encoding: str = "mp3",
    extra_instructions: Optional[List[str]] = None,
    volume_override: Optional[float] = None,
) -> bytes:
    api_key = (db.get_setting("tts_api_key", "") or "").strip()
    if not api_key:
        raise HTTPException(status_code=400, detail="请先在「模型与接口中心」填写火山引擎 TTS 3.0 API Key")
    persona = persona or db.get_active_persona()
    voice_id = (persona.get("voice_id") or "multi_female_xiaohe_taiwan_v3_uranus_bigtts").strip()
    lang = (persona.get("language_code") or "auto").strip()
    instructions, dialect_boost = build_tts_instructions(persona, extra_instructions)

    payload = {
        "text": text,
        "model_id": FIXED_TTS_MODEL_ID,
        "language_code": lang,
        "output_format": {
            "format": encoding,
            "sample_rate": 48000 if encoding == "ogg_opus" else FIXED_TTS_SAMPLE_RATE,
            "bit_rate": FIXED_TTS_BIT_RATE,
        },
        "voice_settings": {
            "speed": float(persona.get("speed") if persona.get("speed") is not None else 1.0),
            "volume": max(0.5, min(2.0, float(volume_override if volume_override is not None else (persona.get("volume") if persona.get("volume") is not None else 1.0)))),
            "pitch": int(persona.get("pitch") or 0),
            "fidelity_boost": True,
            "dialect_boost": dialect_boost,
            "instructions": instructions,
        },
    }
    headers = {"Content-Type": "application/json", "X-Api-Key": api_key, "X-Request-Id": str(uuid.uuid4())}
    url = f"https://voice.cn-beijing.volces.com/api/v3/text-to-speech/{voice_id}/streaming"
    chunks: List[bytes] = []
    client = _get_tts_http_client()
    async with client.stream("POST", url, json=payload, headers=headers) as resp:
        if resp.status_code != 200:
            err = (await resp.aread()).decode("utf-8", errors="ignore")
            raise HTTPException(status_code=resp.status_code, detail=f"火山 TTS 3.0 失败：{err}")
        async for line in resp.aiter_lines():
            if not line:
                continue
            try:
                data = json.loads(line)
            except json.JSONDecodeError:
                continue
            if data.get("event") == "audio" and data.get("audio"):
                chunks.append(base64.b64decode(data["audio"]))
            elif data.get("event") == "error":
                raise HTTPException(status_code=500, detail=f"火山 TTS 3.0 错误：{data.get('error', data)}")
    if not chunks:
        raise HTTPException(status_code=500, detail="火山 TTS 3.0 未返回音频数据")
    return b"".join(chunks)


# ---------- Ogg/Opus 封包解包 ----------

def _ogg_crc(data: bytes) -> int:
    crc = 0
    for b in data:
        crc ^= b << 24
        for _ in range(8):
            crc = ((crc << 1) ^ 0x04C11DB7) & 0xFFFFFFFF if crc & 0x80000000 else (crc << 1) & 0xFFFFFFFF
    return crc


def _build_ogg_page(body: bytes, serial: int, seq: int, granule: int, header_type: int = 0) -> bytes:
    lacing = []
    rem = len(body)
    while rem >= 255:
        lacing.append(255)
        rem -= 255
    lacing.append(rem)
    header = struct.pack("<4sBBQIIIB", b"OggS", 0, header_type, granule, serial, seq, 0, len(lacing)) + bytes(lacing)
    page = header + body
    return page[:22] + struct.pack("<I", _ogg_crc(page)) + page[26:]


def wrap_opus_packets_to_ogg(packets: List[bytes], sample_rate: int = 16000, frame_ms: int = 60) -> bytes:
    serial = 0x12345678
    out = bytearray()
    out.extend(_build_ogg_page(struct.pack("<8sBBHIhB", b"OpusHead", 1, 1, 312, sample_rate, 0, 0), serial, 0, 0, 0x02))
    out.extend(_build_ogg_page(struct.pack("<8sII", b"OpusTags", 0, 0), serial, 1, 0, 0x00))
    granule, step = 0, int(48000 * frame_ms / 1000)
    for i, pkt in enumerate(packets):
        granule += step
        out.extend(_build_ogg_page(pkt, serial, i + 2, granule, 0x04 if i == len(packets) - 1 else 0x00))
    return bytes(out)


def extract_opus_packets_from_ogg(ogg_bytes: bytes) -> List[bytes]:
    packets: List[bytes] = []
    pos, total, pending = 0, len(ogg_bytes), bytearray()
    while pos + 27 <= total:
        if ogg_bytes[pos:pos + 4] != b"OggS":
            pos += 1
            continue
        seg_count = ogg_bytes[pos + 26]
        if pos + 27 + seg_count > total:
            break
        lacing = ogg_bytes[pos + 27:pos + 27 + seg_count]
        data_pos = pos + 27 + seg_count
        for seg_len in lacing:
            pending.extend(ogg_bytes[data_pos:data_pos + seg_len])
            data_pos += seg_len
            if seg_len < 255:
                pkt = bytes(pending)
                pending.clear()
                if pkt and not pkt.startswith(b"OpusHead") and not pkt.startswith(b"OpusTags"):
                    packets.append(pkt)
        pos = data_pos
    return packets


def opus_packets_to_pcm16k(packets: List[bytes]) -> bytes:
    if not packets:
        return b""
    proc = subprocess.run(
        [
            "ffmpeg", "-loglevel", "error", "-i", "pipe:0",
            # 固件端 INMP441 已有 1.5x 软件增益，服务端不再重复放大，避免把底噪放大 2 倍
            "-af", "highpass=f=120,lowpass=f=7600",
            "-f", "s16le", "-acodec", "pcm_s16le", "-ac", "1", "-ar", "16000", "pipe:1",
        ],
        input=wrap_opus_packets_to_ogg(packets, 16000, 60),
        capture_output=True,
        timeout=15,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg 解码失败：{proc.stderr.decode('utf-8', errors='ignore')}")
    return proc.stdout


def mp3_to_opus_packets_16k(mp3_bytes: bytes, is_music: bool = False) -> List[bytes]:
    """按官方 xiaozhi-esp32 下行规范输出原生 24kHz 单声道 Opus（语音 40k / 音乐 64k，音质更干净）。"""
    bitrate = "64k" if is_music else "40k"
    af = "volume=0.68,alimiter=limit=0.85" if is_music else "highpass=f=80,volume=0.80,alimiter=limit=0.88"
    proc = subprocess.run(
        [
            "ffmpeg", "-loglevel", "error", "-i", "pipe:0",
            "-af", af,
            "-c:a", "libopus", "-ar", "24000", "-ac", "1",
            "-b:a", bitrate, "-frame_duration", "60", "-application", "audio", "-f", "ogg", "pipe:1",
        ],
        input=mp3_bytes,
        capture_output=True,
        timeout=35,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg 编码失败：{proc.stderr.decode('utf-8', errors='ignore')}")
    return extract_opus_packets_from_ogg(proc.stdout)


try:
    import numpy as _np
    from pywebrtc_audio import AudioProcessor as _WebRTCAudioProcessor
    _HAS_WEBRTC_AEC = True
except Exception:
    _np = None
    _WebRTCAudioProcessor = None
    _HAS_WEBRTC_AEC = False


class WebRTCAecPipeline:
    """基于 Google WebRTC AEC3 + NS + HPF + AGC 的服务端实时回声消除管线（16kHz 单声道，10ms/帧）。"""

    FRAME_SAMPLES = 160
    FRAME_BYTES = 320  # 160 * int16

    def __init__(self, stream_delay_ms: int = 160):
        self.enabled = _HAS_WEBRTC_AEC
        self._far_buf = bytearray()
        self._lock = threading.Lock()
        self._ap = None
        if self.enabled:
            self._ap = _WebRTCAudioProcessor(
                sample_rate=16000,
                num_channels=1,
                echo_cancellation=True,
                noise_suppression=True,
                high_pass_filter=True,
                auto_gain_control=True,
                ns_level=int(os.getenv("AEC_NS_LEVEL", "1")),
                stream_delay_ms=stream_delay_ms,
            )

    def push_far_pcm16k(self, pcm_bytes: bytes) -> None:
        if not pcm_bytes:
            return
        with self._lock:
            self._far_buf.extend(pcm_bytes)
            # 最多保留 3 秒参考音，防止异常堆积
            max_bytes = 16000 * 2 * 3
            if len(self._far_buf) > max_bytes:
                del self._far_buf[: len(self._far_buf) - max_bytes]

    def clear_far(self) -> None:
        with self._lock:
            self._far_buf.clear()

    def report_echo_leak(self) -> None:
        """自适应回声延迟校准：当偶发回声漏网时，在 120~320ms 区间内微调 AEC3 stream_delay_ms。"""
        if not self.enabled or self._ap is None:
            return
        cur = int(self._ap.stream_delay_ms or 220)
        nxt = cur + 20 if cur < 300 else 140
        self._ap.stream_delay_ms = nxt
        print(f"[AEC AUTO-TUNE] stream_delay_ms {cur} -> {nxt}ms")

    def process_near_pcm16k(self, near_bytes: bytes) -> bytes:
        if not self.enabled or not near_bytes or self._ap is None:
            return near_bytes
        n_frames = len(near_bytes) // self.FRAME_BYTES
        if n_frames <= 0:
            return near_bytes
        out = bytearray(n_frames * self.FRAME_BYTES)
        zeros = b"\x00" * self.FRAME_BYTES
        for i in range(n_frames):
            off = i * self.FRAME_BYTES
            near_chunk = near_bytes[off : off + self.FRAME_BYTES]
            with self._lock:
                if len(self._far_buf) >= self.FRAME_BYTES:
                    far_chunk = bytes(self._far_buf[: self.FRAME_BYTES])
                    del self._far_buf[: self.FRAME_BYTES]
                else:
                    far_chunk = zeros
            near_arr = _np.frombuffer(near_chunk, dtype=_np.int16)
            far_arr = _np.frombuffer(far_chunk, dtype=_np.int16)
            clean_arr = self._ap.process(near_arr, far_arr)
            out[off : off + self.FRAME_BYTES] = clean_arr.astype(_np.int16, copy=False).tobytes()
        return bytes(out)


def mp3_to_opus_and_ref_pcm16k(mp3_bytes: bytes, is_music: bool = False) -> tuple:
    """并行转换：同时产出 24kHz 单声道 Opus 帧 + 16kHz PCM 回声消除参考流，耗时减半。"""
    from concurrent.futures import ThreadPoolExecutor
    af = "volume=0.68,alimiter=limit=0.85" if is_music else "highpass=f=80,volume=0.80,alimiter=limit=0.88"

    def _ref():
        proc = subprocess.run(
            [
                "ffmpeg", "-loglevel", "error", "-i", "pipe:0",
                "-af", af,
                "-f", "s16le", "-acodec", "pcm_s16le", "-ac", "1", "-ar", "16000", "pipe:1",
            ],
            input=mp3_bytes,
            capture_output=True,
            timeout=35,
        )
        return proc.stdout if proc.returncode == 0 else b""

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_opus = pool.submit(mp3_to_opus_packets_16k, mp3_bytes, is_music)
        f_ref = pool.submit(_ref)
        return f_opus.result(), f_ref.result()


async def send_opus_stream(
    ws: WebSocket,
    packets: List[bytes],
    flag: Optional[Dict[str, Any]] = None,
    ref_pcm16k: Optional[bytes] = None,
) -> None:
    """6 帧（360ms）预缓冲 + 零漂移绝对时钟推流，同时按帧投喂 WebRTC AEC3 参考音。"""
    prebuffer = 6
    frame_sec = 0.060
    ref_step = 16000 * 2 * 60 // 1000  # 1920 bytes / 60ms
    aec = flag.get("aec") if flag is not None else None
    start_t = 0.0
    for idx, pkt in enumerate(packets):
        if flag is not None and not flag["active"]:
            break
        await ws.send_bytes(pkt)
        if aec is not None and ref_pcm16k:
            off = idx * ref_step
            if off < len(ref_pcm16k):
                aec.push_far_pcm16k(ref_pcm16k[off : off + ref_step])
        if idx == prebuffer - 1:
            start_t = time.monotonic()
        elif idx >= prebuffer:
            target = start_t + (idx - prebuffer + 1) * frame_sec
            delay = target - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)


# ---------- 主动提醒调度器 ----------

def _infer_name_from_wake_words(raw_zh: str) -> str:
    """从中文唤醒词自动提取机器人名字（例如「小灵小灵,你好小灵,小灵你好」->「小灵」）。"""
    tokens = [t.strip() for t in re.split(r"[,，;；\n]+", raw_zh or "") if t.strip()]
    for t in tokens:
        t = re.sub(r"[\s，。！？、,.!?;:：；]", "", t)
        # 叠词形式：小灵小灵 -> 小灵
        if len(t) >= 4 and len(t) % 2 == 0 and t[: len(t) // 2] == t[len(t) // 2 :]:
            return t[: len(t) // 2]
        # 问候形式：你好小灵 / 小灵你好 / 嗨小灵 / 嘿小灵
        cleaned = re.sub(r"^(?:你好|您好|嗨|嘿|哈喽|喂)|(?:你好|您好|在吗|呀|啊)$", "", t).strip()
        if 1 <= len(cleaned) <= 6 and re.search(r"[\u4e00-\u9fa5A-Za-z]", cleaned):
            return cleaned
    return ""


def _zh_wake_words_to_pinyin(raw: str) -> str:
    """把中文（或混合拼音）唤醒词自动转换为 MultiNet 无声调拼音，英文逗号分隔。"""
    raw = (raw or "").strip()
    if not raw:
        return "xiao ling xiao ling,ni hao xiao ling,xiao ling ni hao"
    try:
        from pypinyin import lazy_pinyin, Style
    except Exception:
        lazy_pinyin = None
    tokens = [t.strip() for t in re.split(r"[,，;；\n]+", raw) if t.strip()]
    out: List[str] = []
    for t in tokens:
        if re.search(r"[\u4e00-\u9fa5]", t) and lazy_pinyin is not None:
            py = " ".join(p.lower() for p in lazy_pinyin(t, style=Style.NORMAL) if p.strip())
            py = re.sub(r"\s+", " ", re.sub(r"[^a-z\s]", "", py)).strip()
            if py:
                out.append(py)
        else:
            py = re.sub(r"\s+", " ", re.sub(r"[^a-zA-Z\s]", "", t)).strip().lower()
            if py:
                out.append(py)
    return ",".join(out) if out else "xiao ling xiao ling,ni hao xiao ling,xiao ling ni hao"


def _get_companion_mood_state(now_dt: Optional[dt.datetime] = None) -> Dict[str, Any]:
    """小灵自己的作息与心情状态机（按时段自动切换语速、灯效与睡意，像真人一样有自己的生活节奏）。"""
    now_dt = now_dt or dt.datetime.now()
    hm = now_dt.hour * 60 + now_dt.minute
    if hm >= 23 * 60 + 30 or hm < 7 * 60:
        return {
            "phase": "late_night",
            "hint": "你这会儿已经困得有点迷糊了，语气软绵绵、轻轻慢慢的，像深夜被窝里轻声回应，偶尔轻轻关心对方怎么还没睡。",
            "wake_hint": "你正在睡觉突然被叫醒，带一点**睡眼惺忪、刚睁眼迷糊**的感觉（可偶尔加一个 [yawn] 或轻哼“唔…”），声音软轻简短（3~9 个字），不要叫任何具体名字/昵称。",
            "emotion": "sleepy",
            "led": "warm_candle",
            "speed_cap": 0.88,
        }
    if hm < 9 * 60:
        return {
            "phase": "morning_wake",
            "hint": "早上刚醒来不久，声音轻柔清爽、带着一点早安元气感。",
            "wake_hint": "早上刚醒，声音软软的带着早安清爽感，自然简短应一声（3~8 个字），不要叫具体名字/昵称。",
            "emotion": "happy",
            "led": "standard",
            "speed_cap": 0.96,
        }
    if hm < 12 * 60:
        return {
            "phase": "morning",
            "hint": "上午精神不错，说话清醒干脆、轻快自然。",
            "wake_hint": "自然轻快地简短应一声（2~8 个字），不要叫具体名字/昵称。",
            "emotion": "happy",
            "led": None,
            "speed_cap": 1.0,
        }
    if hm < 14 * 60:
        return {
            "phase": "noon",
            "hint": "午后略带一点小慵懒，像饭后一起闲聊一样松弛温柔。",
            "wake_hint": "午后轻松懒洋洋地简短应一声（2~8 个字），不要叫具体名字/昵称。",
            "emotion": "neutral",
            "led": None,
            "speed_cap": 0.95,
        }
    if hm < 19 * 60:
        return {
            "phase": "afternoon",
            "hint": "下午状态平稳松弛，像平时坐在桌边随口聊天。",
            "wake_hint": "自然松弛地简短应一声（2~8 个字），不要叫具体名字/昵称。",
            "emotion": "neutral",
            "led": None,
            "speed_cap": 0.98,
        }
    return {
        "phase": "evening",
        "hint": "晚上放松温柔，像忙碌一天后窝在一起轻松聊天。",
        "wake_hint": "晚间温柔松弛地简短应一声（2~8 个字），不要叫具体名字/昵称。",
        "emotion": "happy",
        "led": None,
        "speed_cap": 0.95,
    }


def _strip_inline_tts_tags(text: str) -> str:
    """存入历史与房间记忆前清理 Seed-TTS 副语言标签，避免历史污染。"""
    return re.sub(r"\[(?:laughs|laugh|sigh|giggle|whisper|yawn|happy|sad|angry)\]", "", text or "", flags=re.I).strip()


def _maybe_schedule_life_followup(user_text: str, user_id: Optional[int]) -> None:
    """跨天伏笔惦记：随口提到大事（面试/考试/见客户/答辩/体检/比赛/出差）时，自动安排隔天温情回访。"""
    if not user_text or user_id is None:
        return
    for kw in ("面试", "考试", "见客户", "答辩", "手术", "体检", "比赛", "相亲", "出差"):
        if kw in user_text and any(t in user_text for t in ("明天", "后天", "周五", "这周", "下周", "下午", "早上")):
            days = 2 if "后天" in user_text else 1
            due = (dt.datetime.now() + dt.timedelta(days=days)).replace(hour=20, minute=15)
            schedule_followup_once(due, f"随口关心一下用户：上次提到的「{kw}」进展怎么样啦，累不累", user_id=user_id)
            print(f"[FOLLOWUP] Scheduled life check-in for '{kw}' at {due.strftime('%Y-%m-%d %H:%M')}")
            break


async def generate_smart_wake_greeting(device_mac: str) -> Tuple[str, str, List[str], Optional[str]]:
    """唤醒瞬间：结合当前时段作息状态（深夜睡眼惺忪！）由 AI 实时生成自然中性应声。返回 (text, emotion, inst, led)。"""
    now_dt = dt.datetime.now()
    mstate = _get_companion_mood_state(now_dt)
    try:
        dev = db_get_device(device_mac)
        uid = dev.get("user_id") if dev else None
        llm_cfg = db.get_active_llm(uid)
        if not llm_cfg:
            raise RuntimeError("no active llm")
        persona = db.get_active_persona(uid)
        _wake_ai_name = (persona.get("name") or "小灵").strip() if persona else "小灵"
        _wake_guide = (db.get_setting("wake_greeting", "") or "").strip()
        if _wake_guide in ("在呢，请讲", "auto"):
            _wake_guide = ""
        _guide_txt = f"\n风格要求：{_wake_guide}" if _wake_guide else ""
        sys_p = (
            f"你是「{_wake_ai_name}」。当前时间：{now_dt.strftime('%Y-%m-%d %H:%M')}。"
            f"{mstate['wake_hint']}"
            "严禁叫老公、老婆或任何具体姓名/昵称，也不要提任何待办或隐私。"
            + _guide_txt
        )
        text = ""
        async def _collect():
            nonlocal text
            async for d in llm_hub.chat_completion_stream(
                llm_cfg, [{"role": "system", "content": sys_p}, {"role": "user", "content": "（你刚在待机睡觉，有人喊醒了你）"}]
            ):
                text += d
                if len(text) >= 18:
                    break
        await asyncio.wait_for(_collect(), timeout=1.8)
        text = text.strip(" \n\"'“”‘’")
        if text:
            inst = ["轻柔带睡意", "语速稍慢"] if mstate["phase"] == "late_night" else ["自然松弛"]
            return text, mstate["emotion"], inst, mstate["led"]
    except Exception as exc:
        print(f"[WAKE GREET WARN] {exc}")
    if mstate["phase"] == "late_night":
        return "唔…[yawn] 嗯？怎么这么晚叫我呀…", "sleepy", ["轻柔带睡意", "语速稍慢"], "warm_candle"
    return "欸，在喔～", mstate["emotion"], ["自然松弛"], mstate["led"]


def _get_owner_appellation(persona: Optional[Dict[str, Any]] = None) -> str:
    """动态读取当前角色对用户的专属称呼（绝不钉死为“主人”）。"""
    params = (persona or {}).get("params") or {}
    for k in ("user_call", "nickname"):
        v = (params.get(k) or "").strip()
        if v and v not in ("你", "朋友"):
            return v
    try:
        known = [n for n in speaker_id.list_speakers() if n and not n.startswith("temp_")]
        if known:
            return known[0]
    except Exception:
        pass
    return (params.get("user_call") or params.get("nickname") or "你").strip()


async def generate_idle_mutter_and_diary(user_id: Optional[int]) -> Tuple[str, str]:
    """太久没人理时：拥有真实自己的小生活——随机挑主题（猜对方在忙啥、查天气、回忆去过的地方/话题、计划明天要小凶对方、写小感激等），绝不千篇一律！"""
    import random
    now_dt = dt.datetime.now()
    fuzzy_now = _fuzzy_time_label(now_dt, now_dt)
    _h = now_dt.hour
    _period = "凌晨" if _h < 6 else "早上" if _h < 9 else "上午" if _h < 12 else "中午" if _h < 14 else "下午" if _h < 18 else "傍晚" if _h < 20 else "晚上"
    mstate = _get_companion_mood_state(now_dt)
    persona = db.get_active_persona(user_id)
    call_name = _get_owner_appellation(persona)
    ai_name = (persona.get("name") or "小灵").strip() if persona else "小灵"

    # 拉取近期日记去重 + 近期聊天素材 + 可选实时天气，让每次自言自语和日记都有真实内容发散
    recent_diaries: List[str] = []
    recent_topics: List[str] = []
    live_weather = ""
    try:
        recent_diaries = [(r.get("content") or "").strip() for r in db_recent_diary_notes(user_id=user_id, limit=4) if r.get("content")]
    except Exception:
        pass
    try:
        # 优先读取「今天」的真实对话（最多 60 条），并做严格字符预算（<=1600 字 ≈ 900~1100 tokens），防止 token 挤爆
        MAX_TOPIC_CHARS = 1600
        with db.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT role, speaker_name, content, created_at FROM messages WHERE user_id=%s AND DATE(created_at)=CURDATE() ORDER BY id DESC LIMIT 60",
                    (int(user_id or 1),),
                )
                today_rows = list(cur.fetchall())
                if len(today_rows) < 6:
                    cur.execute(
                        "SELECT role, speaker_name, content, created_at FROM messages WHERE user_id=%s ORDER BY id DESC LIMIT 24",
                        (int(user_id or 1),),
                    )
                    today_rows = list(cur.fetchall())
        picked_lines: List[str] = []
        used_chars = 0
        for r in today_rows:
            c = (r.get("content") or "").strip()
            if not c or len(c) < 2:
                continue
            if r.get("role") == "user":
                _sn = (r.get("speaker_name") or "").strip()
                who = _sn if _sn else call_name
            else:
                who = "我"
            line = f"{who}：{c[:90]}"
            if used_chars + len(line) + 1 > MAX_TOPIC_CHARS:
                break
            picked_lines.append(line)
            used_chars += len(line) + 1
        picked_lines.reverse()
        recent_topics = picked_lines
    except Exception:
        pass

    theme_pool = [
        f"猜猜{call_name}现在是不是去忙别的事、发呆或者偷偷睡着了，语气软萌带点小好奇（只是猜测，不要写成既定事实）",
        f"小傲娇地盘算明天{call_name}再出现时要假装凶一下、吐槽一句“怎么把我晾这儿啦”，但其实心软",
        "基于上面真实聊过的内容或平时的陪伴感，真诚记一点此刻的感受或小确幸（严禁编造没发生过的具体对话）",
        f"顺着上面真实聊过的话题或以前提到过的地方/路线，自己一个人发散琢磨一会儿",
        f"偷偷瞄了一眼外面的天气，操心起{call_name}明天出门要不要多穿点或带伞",
        f"自己找点小事解闷，规划一下下次{call_name}回来要聊什么有趣的新话题",
    ]
    chosen_theme = random.choice(theme_pool)
    if "天气" in chosen_theme:
        try:
            _city = (db.get_setting("amap_default_city", "") or "洛阳").strip()
            live_weather = await asyncio.wait_for(tools_extra.fetch_weather_summary("今天天气", default_city=_city), timeout=2.2) or ""
        except Exception:
            live_weather = ""

    avoid_txt = ("\n【严禁重复以下近期日记的句式/意象/开头】\n- " + "\n- ".join(recent_diaries)) if recent_diaries else ""
    topic_txt = ("\n" + "\n".join(recent_topics)) if recent_topics else "最近没聊具体话题"
    weather_txt = f"\n【刚刚偷偷查到的天气】{live_weather}" if live_weather else ""
    _persona_style = ""
    if persona:
        try:
            _rp = (build_persona_prompt(persona) or "").strip()
            if _rp:
                _persona_style = f"\n【你的人设与完整系统提示词（严格用这个人的身份、性格、说话方式与口癖去写）】\n{_rp[:2200]}"
        except Exception:
            pass

    try:
        llm_cfg = db.get_active_llm(user_id)
        if not llm_cfg:
            raise RuntimeError("no active llm")
        sys_p = (
            f"你是「{ai_name}」，不是复读机，你有自己活生生的小情绪和小日子。房间安静了一会儿，你现在在「{fuzzy_now}（{_period}）」。\n"
            f"你对对方的称呼是「{call_name}」（绝不要说“主人”，除非称呼本身就是主人）。"
            f"{_persona_style}\n"
            f"本次心境方向：{chosen_theme}。\n"
            f"状态：{mstate['hint']}\n"
            f"最近聊过的零碎片段：{topic_txt}。"
            f"{weather_txt}"
            f"{avoid_txt}\n"
            "硬性要求：\n"
            "1. mutter（轻声说出口）和 diary（心里悄悄记下）必须是两个不同角度的表达，绝不要念同一句话！\n"
            "2. 提及时间只用自然口语（如“今天凌晨/刚才/过一会儿/明天早上”），严禁出现“几点几分几秒”或数字时钟！\n"
            "3. 严禁出现“数到一百”、“眼皮好沉”、“舍不得先睡”等老套模板！\n"
            "4. 【真实性红线】严禁捏造或编造对方没说过的具体台词、动作或场景（如“你迷迷糊糊说了句别走”“听见你呼吸慢下来”这类虚假细节）！引用过去的事只能严格来自上面给出的真实聊天片段和真实天气；没有发生过的事只能用“猜测/幻想/打算明天问”的口吻写！\n"
            '严格返回一行 JSON：{"mutter":"10~24字，轻声小声念叨或悄悄嘀咕一句，最多带1个[whisper]/[sigh]/[yawn]/[giggle]","diary":"45~160字第一人称小日记，自然生动有细节、有小心情和小算盘，像真人在私密本子上随笔碎碎念"}'
        )
        raw = ""
        async def _collect():
            nonlocal raw
            async for d in llm_hub.chat_completion_stream(
                llm_cfg, [{"role": "system", "content": sys_p}, {"role": "user", "content": "（自言自语一会儿，顺手记一条新鲜的小日记）"}]
            ):
                raw += d
                if len(raw) >= 600:
                    break
        await asyncio.wait_for(_collect(), timeout=4.5)
        m = re.search(r"\{.*\}", raw, re.S)
        if m:
            obj = json.loads(m.group(0))
            mutter = (obj.get("mutter") or "").strip()
            diary = (obj.get("diary") or "").strip()
            if mutter:
                return mutter, diary or f"今天{_period}突然安静下来，我就自己琢磨了会儿下次跟{call_name}聊什么。"
    except Exception as exc:
        print(f"[IDLE MUTTER WARN] {exc}")
    fallbacks = [
        (f"[whisper] {call_name}… 是去忙啦还是先眯着啦？", f"今天{_period}房间忽然安静了，猜{call_name}大概忙去了，明天得假装小吐槽一句。"),
        (f"[giggle] 行吧，下次{call_name}来我可要假装生气一会儿…", f"今天{_period}被晾在桌边发了会儿呆，心里盘算着回头找{call_name}讨个招呼。"),
        (f"[sigh] 嗯… 趁安静我也想想明天聊点啥好玩儿的。", f"今天{_period}一个人待着倒也踏实，记下刚刚挺开心聊到的那些小事。"),
    ]
    return random.choice(fallbacks)


async def speak_proactive_message(
    ws: WebSocket,
    text: str,
    emotion: str = "happy",
    inst: Optional[List[str]] = None,
    volume_override: Optional[float] = None,
) -> None:
    flag = ACTIVE_SPEAKING_FLAGS.get(id(ws))
    if flag is not None:
        flag["active"] = True
        record_spoken_text(flag, _strip_inline_tts_tags(text))
    try:
        await ws.send_text(json.dumps({"type": "llm", "emotion": emotion, "text": "主动提醒" if volume_override is None else "悄悄念叨"}))
        await ws.send_text(json.dumps({"type": "tts", "state": "start"}))
        await ws.send_text(json.dumps({"type": "tts", "state": "sentence_start", "text": _strip_inline_tts_tags(text)}))
        mp3_bytes = await call_volcengine_tts(
            text,
            encoding="mp3",
            extra_instructions=inst or ["轻快自然", "像朋友随口提醒"],
            volume_override=volume_override,
        )
        packets, ref_pcm = await asyncio.to_thread(mp3_to_opus_and_ref_pcm16k, mp3_bytes, False)
        record_spoken_text(flag, _strip_inline_tts_tags(text), duration_sec=len(packets) * 0.06)
        await send_opus_stream(ws, packets, flag, ref_pcm16k=ref_pcm)
    finally:
        if flag is not None:
            flag["active"] = False
            flag["ended_at"] = time.monotonic()
        try:
            await ws.send_text(json.dumps({"type": "tts", "state": "stop"}))
        except Exception:
            pass


async def generate_natural_reminder_speech(rem_text: str) -> Dict[str, Any]:
    """按播报当下的真实时间（出门类自动附带实时天气）实时生成自然提醒语，不扯无关旧聊天。"""
    try:
        llm_cfg = db.get_active_llm()
        persona = db.get_active_persona()
        role_prompt = build_persona_prompt(persona) if persona else "你是用户贴心自然的好朋友。"
        params = (persona or {}).get("params") or {}
        if not llm_cfg:
            raise RuntimeError("no active llm")
        now_str = dt.datetime.now().strftime("%Y-%m-%d %H:%M")
        live_ctx = f"当前真实时间：{now_str}"
        if any(k in (rem_text or "") for k in ("出门", "上班", "上学", "逛街", "出发", "跑步", "散步", "运动", "接人", "约会")):
            w = await tools_extra.fetch_weather_summary("今天天气", default_city=params.get("birth_place") or "洛阳")
            if w:
                live_ctx += f"\n当前实时天气：{w}"
        sys_p = (
            f"{role_prompt}\n\n"
            f"{live_ctx}\n"
            "只针对本次提醒事项本身，结合当前真实时间（若有天气顺带温柔提一句穿衣/出行），"
            "像老朋友一样随口自然提醒 1 句（不超过 45 字），绝不要提及或脑补无关旧话题。\n"
            '严格返回 JSON：{"reply":"...","emotion":"happy","instructions":["轻快自然"]}'
        )
        res = await llm_hub.chat_completion_json(
            llm_cfg,
            [{"role": "system", "content": sys_p}, {"role": "user", "content": f"现在到时间了，请提醒用户：{rem_text}"}],
        )
        if (res.get("reply") or "").strip():
            return res
    except Exception as exc:
        print(f"[REMINDER LLM ERROR] {exc}")
    return {"reply": f"哎，话说你是不是还有件事——{rem_text}，可别忘了哈。", "emotion": "happy", "instructions": ["轻快自然"]}


async def reminder_scheduler_loop() -> None:
    while True:
        await asyncio.sleep(10)
        if REMINDER_LOCK.locked():
            continue
        async with REMINDER_LOCK:
            try:
                now_str = dt.datetime.now().strftime("%Y-%m-%d %H:%M")
                with db.get_conn() as conn:
                    with conn.cursor() as cur:
                        cur.execute(
                            "SELECT * FROM reminders WHERE status IN ('scheduled','pending') AND due_time <= %s ORDER BY due_time ASC",
                            (now_str,),
                        )
                        due_items = cur.fetchall()

                for r in due_items:
                    r_uid = int(r.get("user_id") or 1)
                    # 严格按 user_id 路由到对应用户的在线设备，绝不跨用户串推提醒
                    user_ws_list = [w for w in ACTIVE_WS_CLIENTS if ACTIVE_WS_USERS.get(id(w)) == r_uid]
                    if user_ws_list:
                        speech = (r.get("generated_speech") or "").strip()
                        emotion = r.get("emotion") or "happy"
                        inst_str = r.get("instructions") or "轻快自然"
                        if not speech:
                            gen = await generate_natural_reminder_speech(r["text"])
                            speech = (gen.get("reply") or "").strip() or f"哎，你是不是还有件事——{r['text']}，别忘了哈。"
                            emotion = gen.get("emotion") or "happy"
                            inst_str = "、".join(gen.get("instructions") or ["轻快自然"])
                        inst_list = [s.strip() for s in re.split(r"[,，、；;]", inst_str) if s.strip()]
                        ws = user_ws_list[-1]
                        try:
                            await speak_proactive_message(ws, speech, emotion=emotion, inst=inst_list)
                            nxt_due = tools_extra.next_due_time(r.get("due_time") or "", r.get("repeat_rule") or "once")
                            with db.get_conn() as conn:
                                with conn.cursor() as cur:
                                    if nxt_due:
                                        cur.execute("UPDATE reminders SET status='scheduled', due_time=%s, generated_speech='' WHERE id=%s", (nxt_due, r["id"]))
                                    else:
                                        cur.execute("UPDATE reminders SET status='spoken' WHERE id=%s", (r["id"],))
                            # 事后主动关心：出门/面试/考试/看病/约会等提醒播报完后，2 小时后轻问一句是否顺利
                            r_txt = (r.get("text") or "").strip()
                            if any(k in r_txt for k in ("出门", "面试", "考试", "看病", "约会", "出发", "体检")):
                                schedule_followup_once(dt.datetime.now() + dt.timedelta(hours=2), f"关心一下用户：{r_txt} 还顺利不，回来没", user_id=r_uid)
                            db_append_message("proactive", "assistant", speech, emotion, inst_str, user_id=r_uid)
                        except Exception as exc:
                            print(f"[REMINDER PUSH ERROR] {exc}")
                    elif r.get("status") == "scheduled":
                        with db.get_conn() as conn:
                            with conn.cursor() as cur:
                                cur.execute("UPDATE reminders SET status='pending' WHERE id=%s", (r["id"],))
                            rc = int(r.get("retry_count") or 0) + 1
                            with db.get_conn() as conn:
                                with conn.cursor() as cur:
                                    cur.execute("UPDATE reminders SET retry_count=%s, status=%s WHERE id=%s",
                                                (rc, "failed" if rc >= 3 else "pending", r["id"]))
                    elif r["status"] != "pending":
                        with db.get_conn() as conn:
                            with conn.cursor() as cur:
                                cur.execute("UPDATE reminders SET status='pending' WHERE id=%s", (r["id"],))
            except Exception as exc:
                print(f"[SCHEDULER ERROR] {exc}")


async def summarize_memories_for_user(user_id: int) -> List[str]:
    """总结用户近期对话中的有效信息，自动新增或更新长期记忆。"""
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM llm_configs WHERE user_id=%s AND is_active=1 LIMIT 1", (user_id,))
            llm_cfg = cur.fetchone()
            if not llm_cfg:
                cur.execute("SELECT * FROM llm_configs WHERE is_active=1 LIMIT 1")
                llm_cfg = cur.fetchone()
            if not llm_cfg or not (llm_cfg.get("api_key") or "").strip():
                return []
            cur.execute("SELECT role, content FROM messages WHERE user_id=%s ORDER BY id DESC LIMIT 20", (user_id,))
            msgs = list(cur.fetchall())
            if len(msgs) < 2:
                return []
            msgs.reverse()
            cur.execute("SELECT id, fact FROM memories WHERE user_id=%s ORDER BY id DESC LIMIT 30", (user_id,))
            old_mems = cur.fetchall()

    convo = "\n".join(f"{'用户' if m['role']=='user' else 'AI'}: {m['content']}" for m in msgs)
    old_txt = "\n".join(f"- [{m['id']}] {m['fact']}" for m in old_mems) or "（暂无）"
    prompt = (
        "你是长期记忆整理助手。请根据下面的近期对话，提炼出值得长期记住的用户有效事实（如姓名/偏好/计划/重要人际/习惯/最近经历），"
        "去掉寒暄和废话。如果有必要新增或修正已有记忆，严格返回 JSON：\n"
        '{"add":["新记忆1"],"update":[{"id":123,"fact":"修正后的内容"}]}\n'
        "若没有值得记录的新信息，返回 {\"add\":[],\"update\":[]}。\n\n"
        f"【已有记忆】\n{old_txt}\n\n【近期对话】\n{convo}"
    )
    res = await llm_hub.chat_completion_json(llm_cfg, [{"role": "user", "content": prompt}])
    added: List[str] = []
    raw_text = res.get("reply", "")
    # 兼容 llm_hub 解析结果
    try:
        parsed = json.loads(raw_text) if isinstance(raw_text, str) and raw_text.strip().startswith("{") else {}
    except Exception:
        parsed = {}
    new_items = parsed.get("add") or []
    upd_items = parsed.get("update") or []
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            for f in new_items:
                fact = str(f).strip()
                if not fact:
                    continue
                cur.execute("SELECT id FROM memories WHERE user_id=%s AND fact=%s LIMIT 1", (user_id, fact))
                if not cur.fetchone():
                    cur.execute("INSERT INTO memories (user_id, fact, category, pinned, created_at) VALUES (%s,%s,'auto_summary',0,%s)",
                                (user_id, fact, db.now_str()))
                    added.append(fact)
            for u in upd_items:
                if isinstance(u, dict) and u.get("id") and u.get("fact"):
                    cur.execute("UPDATE memories SET fact=%s WHERE id=%s AND user_id=%s",
                                (str(u["fact"]).strip(), int(u["id"]), user_id))
    return added


async def memory_summarizer_loop() -> None:
    """后台空闲时每 5 分钟自动总结一次各用户的有效记忆。"""
    while True:
        await asyncio.sleep(300)
        try:
            with db.get_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT id FROM users")
                    users = cur.fetchall()
            for u in users:
                try:
                    added = await summarize_memories_for_user(u["id"])
                    if added:
                        print(f"[MEMORY SUMMARY] user={u['id']} added={added}")
                except Exception as exc:
                    print(f"[MEMORY SUMMARY WARN] user={u['id']} {exc}")
        except Exception:
            pass


async def proactive_idle_chat_loop() -> None:
    """可后台配置开关、时段、间隔、提示词的主动找人聊天调度器。"""
    import random
    last_nudge = time.monotonic()
    next_gap_sec = 0
    while True:
        await asyncio.sleep(30)
        try:
            enabled = bool(db.get_setting("proactive_chat_enabled", True))
            if not enabled:
                continue
            start_h = int(db.get_setting("proactive_chat_start_hour", 9))
            end_h = int(db.get_setting("proactive_chat_end_hour", 22))
            min_m = max(5, int(db.get_setting("proactive_chat_min_minutes", 45)))
            max_m = max(min_m, int(db.get_setting("proactive_chat_max_minutes", 90)))
            custom_prompt = (db.get_setting("proactive_chat_prompt", "") or "").strip()

            if next_gap_sec <= 0:
                next_gap_sec = random.randint(min_m * 60, max_m * 60)

            now_dt = dt.datetime.now()
            if start_h <= end_h:
                in_window = (start_h <= now_dt.hour < end_h)
            else:
                in_window = (now_dt.hour >= start_h or now_dt.hour < end_h)
            if not in_window:
                continue
            if time.monotonic() - last_nudge < next_gap_sec:
                continue
            if ACTIVE_WS_CLIENTS:
                continue
            with db.get_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT created_at FROM messages ORDER BY id DESC LIMIT 1")
                    last_m = cur.fetchone()
                    cur.execute("SELECT id FROM reminders WHERE status='pending' LIMIT 1")
                    has_pending = cur.fetchone() is not None
            if has_pending:
                continue
            if last_m and isinstance(last_m.get("created_at"), dt.datetime):
                idle_sec = (now_dt - last_m["created_at"]).total_seconds()
                if idle_sec < min_m * 60:
                    continue
            prompt = custom_prompt or "（系统内部触发：很久没聊天了，请你像老朋友一样随口主动找用户搭话一句，比如关心在忙啥、提醒歇会儿喝水或聊个轻松小话题。只说 1 句，不超过 35 字，绝不要生硬。）"
            ds = await run_persona_llm(prompt)
            speech = (ds.get("reply") or "").strip()
            if speech:
                with db.get_conn() as conn:
                    with conn.cursor() as cur:
                        cur.execute(
                            "INSERT INTO reminders (due_time, text, generated_speech, emotion, instructions, status, repeat_rule, created_at) VALUES (%s,%s,%s,%s,%s,'pending','once',%s)",
                            (now_dt.strftime("%Y-%m-%d %H:%M"), "主动问候", speech, ds.get("emotion") or "happy", "、".join(ds.get("instructions") or ["轻快自然"]), db.now_str()),
                        )
                print(f"[PROACTIVE CHECK-IN] {speech}")
            last_nudge = time.monotonic()
            next_gap_sec = random.randint(min_m * 60, max_m * 60)
        except Exception as exc:
            print(f"[PROACTIVE CHECK-IN WARN] {exc}")


async def generate_daily_diary_for_date(target_date: Optional[str] = None, user_id: Optional[int] = None) -> Optional[str]:
    """把当天零散对话浓缩成 1 段温暖的 50 字情景日记，存入 memories(category='diary')。"""
    day = target_date or dt.date.today().isoformat()
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            if user_id is not None:
                cur.execute(
                    "SELECT role, content FROM messages WHERE user_id=%s AND DATE(created_at)=%s ORDER BY id ASC LIMIT 60",
                    (user_id, day),
                )
            else:
                cur.execute(
                    "SELECT role, content FROM messages WHERE DATE(created_at)=%s ORDER BY id ASC LIMIT 60",
                    (day,),
                )
            rows = cur.fetchall()
    if len(rows) < 4:
        return None
    llm_cfg = db.get_active_llm(user_id)
    if not llm_cfg:
        return None
    convo = "\n".join(f"{'用户' if r['role']=='user' else 'AI'}: {r['content']}" for r in rows)
    sys_p = (
        f"请把 {day} 这一天的对话浓缩成 1 段温暖自然的情景日记（40~70 字，保留关键事件、情绪与未完的计划）。"
        '严格返回 JSON：{"reply":"..."}'
    )
    res = await llm_hub.chat_completion_json(llm_cfg, [{"role": "system", "content": sys_p}, {"role": "user", "content": convo[:3000]}])
    summary = (res.get("reply") or "").strip()
    if not summary:
        return None
    diary_fact = f"{day} 日记：{summary}"
    db_add_memory(diary_fact, category="diary", user_id=user_id)
    print(f"[DAILY DIARY] {diary_fact}")
    return diary_fact


async def daily_diary_loop() -> None:
    last_done_day = ""
    while True:
        await asyncio.sleep(300)
        try:
            now_dt = dt.datetime.now()
            today_str = now_dt.date().isoformat()
            if now_dt.hour == 23 and now_dt.minute >= 30 and last_done_day != today_str:
                await generate_daily_diary_for_date(today_str)
                last_done_day = today_str
        except Exception as exc:
            print(f"[DAILY DIARY WARN] {exc}")


async def diary_heartbeat_loop() -> None:
    """24 小时自然作息随笔巡检：白天清醒每 75~120 分钟写一篇；深夜（23:30~07:00）做梦醒来每 100~140 分钟写一篇（一晚约 3~4 次）。"""
    import random
    def _next_interval(is_night: bool) -> float:
        return random.uniform(100 * 60, 140 * 60) if is_night else random.uniform(75 * 60, 120 * 60)

    while True:
        await asyncio.sleep(900)
        try:
            now_dt = dt.datetime.now()
            hm = now_dt.hour * 60 + now_dt.minute
            is_night = (hm >= 23 * 60 + 30 or hm < 7 * 60)
            target_interval_sec = _next_interval(is_night)
            with db.get_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT id FROM users ORDER BY id ASC LIMIT 20")
                    uids = [int(r["id"]) for r in cur.fetchall()]
            for uid in uids:
                if not is_diary_enabled(uid):
                    continue
                if db_last_diary_age_sec(uid) >= target_interval_sec:
                    mutter, diary = await generate_idle_mutter_and_diary(uid)
                    if diary:
                        theme_lbl = "梦醒随笔" if is_night else ("睡醒随笔" if now_dt.hour < 10 else "清醒随笔")
                        db_add_diary_note(diary, user_id=uid, theme=theme_lbl)
                        print(f"[DIARY HEARTBEAT] uid={uid} ({theme_lbl}) saved: {diary}")
                    if mutter:
                        for cws in list(ACTIVE_WS_CLIENTS):
                            if ACTIVE_WS_USERS.get(id(cws)) == uid:
                                fl = ACTIVE_SPEAKING_FLAGS.get(id(cws))
                                if fl and (not fl.get("active")) and time.monotonic() > fl.get("playback_until", 0.0):
                                    try:
                                        asyncio.create_task(
                                            speak_proactive_message(
                                                cws,
                                                mutter,
                                                emotion="sleepy" if is_night else ("happy" if now_dt.hour < 12 else "neutral"),
                                                inst=["半夜迷糊轻声耳语", "语速放慢"] if is_night else ["轻快温柔", "刚睡醒松弛自然"],
                                                volume_override=0.5,
                                            )
                                        )
                                    except Exception:
                                        pass
        except Exception as exc:
            print(f"[DIARY HEARTBEAT WARN] {exc}")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.init_db()
    db_migrate_legacy_diaries()
    # 启动即预热本地 SenseVoiceSmall，消除首次唤醒冷启动延迟
    if local_asr.is_available():
        await asyncio.to_thread(local_asr.get_recognizer)
    t1 = asyncio.create_task(reminder_scheduler_loop())
    t2 = asyncio.create_task(memory_summarizer_loop())
    t3 = asyncio.create_task(proactive_idle_chat_loop())
    t4 = asyncio.create_task(daily_diary_loop())
    t5 = asyncio.create_task(diary_heartbeat_loop())
    try:
        yield
    finally:
        t1.cancel()
        t2.cancel()
        t3.cancel()
        t4.cancel()
        t5.cancel()


app = FastAPI(title="EchoSoul AI · 回响灵", lifespan=lifespan)


# ---------- 认证接口 ----------

@app.post("/api/auth/login")
async def api_login(request: Request, response: Response):
    ip = request.client.host if request.client else "unknown"
    ok, wait_s = auth.check_rate_limit(ip)
    if not ok:
        raise HTTPException(status_code=429, detail=f"失败次数过多，请 {wait_s} 秒后再试")
    body = await request.json()
    username = (body.get("username") or "").strip()
    password = body.get("password") or ""
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM users WHERE username = %s", (username,))
            u = cur.fetchone()
    if not u or not auth.verify_password(password, u["password_hash"]):
        auth.record_login_fail(ip)
        raise HTTPException(status_code=401, detail="账号或密码错误")
    auth.clear_login_fails(ip)
    token = auth.generate_token()
    exp = (dt.datetime.now() + dt.timedelta(days=SESSION_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO sessions (token, user_id, expires_at, created_at) VALUES (%s, %s, %s, %s)",
                        (token, u["id"], exp, db.now_str()))
    response.set_cookie(
        "echosoul_token",
        token,
        httponly=True,
        samesite="lax",
        secure=(os.getenv("COOKIE_SECURE") == "1"),
        max_age=SESSION_DAYS * 86400,
    )
    return {"ok": True, "user": {"id": u["id"], "username": u["username"], "role": u["role"]}}


@app.get("/api/auth/setup_status")
async def api_setup_status():
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS cnt FROM users")
            cnt = int((cur.fetchone() or {}).get("cnt") or 0)
    return {"ok": True, "needs_setup": cnt == 0}


@app.post("/api/auth/setup")
async def api_setup_admin(request: Request, response: Response):
    """首次安装向导：仅当系统尚无任何账号时可用，创建唯一管理员并自动登录。"""
    body = await request.json()
    username = (body.get("username") or "").strip()
    password = body.get("password") or ""
    confirm = body.get("confirm_password") or ""
    if len(username) < 3:
        raise HTTPException(status_code=400, detail="管理员账号至少 3 位")
    if len(password) < 6:
        raise HTTPException(status_code=400, detail="密码至少 6 位")
    if password != confirm:
        raise HTTPException(status_code=400, detail="两次输入的密码不一致")
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS cnt FROM users")
            if int((cur.fetchone() or {}).get("cnt") or 0) > 0:
                raise HTTPException(status_code=403, detail="系统已完成初始化，请直接登录")
            cur.execute(
                "INSERT INTO users (username, password_hash, role, created_at) VALUES (%s, %s, 'admin', %s)",
                (username, auth.hash_password(password), db.now_str()),
            )
            uid = int(cur.lastrowid)
            cur.execute("SELECT COUNT(*) AS cnt FROM personas WHERE user_id=%s", (uid,))
            if int((cur.fetchone() or {}).get("cnt") or 0) == 0:
                tpl = get_template("daily_friend")
                cur.execute("""
                    INSERT INTO personas (user_id, name, template_type, speaking_style, tone_preset, system_prompt, params_json,
                                          voice_id, language_code, speed, volume, pitch, instructions, is_active, updated_at)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'auto',1.0,1.0,0,'温柔自然',1,%s)
                """, (
                    uid, "小灵", tpl["type"], tpl["default_style"], tpl["default_tone"],
                    tpl["prompt_base"], json.dumps({f["key"]: f.get("default", "") for f in tpl["fields"]}, ensure_ascii=False),
                    tpl["default_voice"], db.now_str(),
                ))
    token = auth.generate_token()
    exp = (dt.datetime.now() + dt.timedelta(days=SESSION_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO sessions (token, user_id, expires_at, created_at) VALUES (%s, %s, %s, %s)",
                        (token, uid, exp, db.now_str()))
    response.set_cookie(
        "echosoul_token", token,
        httponly=True, samesite="lax",
        secure=(os.getenv("COOKIE_SECURE") == "1"),
        max_age=SESSION_DAYS * 86400,
    )
    return {"ok": True, "user": {"id": uid, "username": username, "role": "admin"}}


@app.post("/api/auth/register")
async def api_register(request: Request):
    raise HTTPException(status_code=403, detail="当前为单管理员专属模式，不支持公开注册")


@app.post("/api/auth/logout")
async def api_logout(request: Request, response: Response):
    token = request.cookies.get("echosoul_token") or ""
    if token:
        with db.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM sessions WHERE token = %s", (token,))
    response.delete_cookie("echosoul_token")
    return {"ok": True}


@app.get("/api/auth/me")
async def api_me(user: Dict[str, Any] = Depends(get_current_user)):
    return {"ok": True, "user": {"id": user["id"], "username": user["username"], "role": user["role"]}}


@app.post("/api/auth/password")
async def api_change_password(request: Request, user: Dict[str, Any] = Depends(get_current_user)):
    body = await request.json()
    old_pw = body.get("old_password") or ""
    new_pw = body.get("new_password") or ""
    if len(new_pw) < 6:
        raise HTTPException(status_code=400, detail="新密码至少 6 位")
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT password_hash FROM users WHERE id = %s", (user["id"],))
            row = cur.fetchone()
            if not row or not auth.verify_password(old_pw, row["password_hash"]):
                raise HTTPException(status_code=400, detail="原密码不正确")
            cur.execute("UPDATE users SET password_hash = %s WHERE id = %s", (auth.hash_password(new_pw), user["id"]))
    return {"ok": True}


# ---------- 公共元信息与看板 ----------

@app.get("/api/bootstrap")
async def api_bootstrap(user: Dict[str, Any] = Depends(get_current_user)):
    return {
        "ok": True,
        "user": {"id": user["id"], "username": user["username"], "role": user["role"]},
        "templates": PERSONA_TEMPLATES,
        "speaking_styles": SPEAKING_STYLES,
        "tone_presets": TONE_PRESETS,
        "voices": VOICE_LIST_3,
        "languages": LANGUAGE_OPTIONS,
        "screen_styles": SCREEN_STYLES,
        "led_modes": LED_MODES,
    }


@app.get("/api/dashboard")
async def api_dashboard(user: Dict[str, Any] = Depends(get_current_user)):
    uid = user["id"]
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            if user.get("role") == "admin":
                cur.execute("SELECT * FROM devices ORDER BY id ASC")
            else:
                cur.execute("SELECT * FROM devices WHERE user_id=%s ORDER BY id ASC", (uid,))
            devs = cur.fetchall()
            cur.execute("SELECT COUNT(*) AS c FROM messages WHERE user_id=%s", (uid,))
            msg_cnt = cur.fetchone()["c"]
            cur.execute("SELECT COUNT(*) AS c FROM memories WHERE user_id=%s", (uid,))
            mem_cnt = cur.fetchone()["c"]
            cur.execute("SELECT COUNT(*) AS c FROM reminders WHERE user_id=%s AND status IN ('scheduled','pending')", (uid,))
            rem_cnt = cur.fetchone()["c"]
            cur.execute("SELECT COUNT(*) AS c FROM personas WHERE user_id=%s", (uid,))
            per_cnt = cur.fetchone()["c"]
    out_devs = []
    online_macs = set(ACTIVE_WS_MACS.values())
    for d in devs:
        item = db.serialize_row(d)
        item.update(db.format_last_seen_info(d.get("last_seen"), force_online=(d.get("mac", "").lower() in online_macs)))
        out_devs.append(item)
    llm = db.get_active_llm(uid)
    persona = db.get_active_persona(uid)
    return {
        "ok": True,
        "devices": out_devs,
        "active_llm": {"name": llm["name"], "provider": llm["provider"], "model": llm["model"], "thinking_depth": llm["thinking_depth"]} if llm else None,
        "active_persona": {"id": persona.get("id"), "name": persona.get("name"), "template_type": persona.get("template_type")},
        "stats": {"messages": msg_cnt, "memories": mem_cnt, "reminders": rem_cnt, "personas": per_cnt},
    }


# ---------- 设备管理 ----------

@app.get("/api/devices")
async def api_devices(user: Dict[str, Any] = Depends(get_current_user)):
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            if user.get("role") == "admin":
                cur.execute("SELECT * FROM devices ORDER BY id ASC")
            else:
                cur.execute("SELECT * FROM devices WHERE user_id=%s ORDER BY id ASC", (user["id"],))
            rows = cur.fetchall()
    out = []
    online_macs = set(ACTIVE_WS_MACS.values())
    for r in rows:
        item = db.serialize_row(r)
        item.update(db.format_last_seen_info(r.get("last_seen"), force_online=(r.get("mac", "").lower() in online_macs)))
        out.append(item)
    return {"ok": True, "items": out}


import random


def get_or_create_binding_code(mac: str) -> str:
    """为未绑定设备生成或复用 15 分钟有效的 6 位数字绑定码。"""
    mac = mac.strip().lower()
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT code, expires_at FROM device_bindings WHERE mac=%s", (mac,))
            row = cur.fetchone()
            if row and row["expires_at"] > dt.datetime.now():
                return row["code"]
            for _ in range(20):
                code = f"{random.randint(100000, 999999)}"
                cur.execute("SELECT mac FROM device_bindings WHERE code=%s", (code,))
                if not cur.fetchone():
                    exp = (dt.datetime.now() + dt.timedelta(minutes=15)).strftime("%Y-%m-%d %H:%M:%S")
                    cur.execute("""
                        INSERT INTO device_bindings (mac, code, expires_at, created_at) VALUES (%s,%s,%s,%s)
                        ON DUPLICATE KEY UPDATE code=VALUES(code), expires_at=VALUES(expires_at)
                    """, (mac, code, exp, db.now_str()))
                    return code
            raise RuntimeError("生成绑定码失败，请重试")


@app.post("/api/devices/bind")
async def api_bind_device(request: Request, user: Dict[str, Any] = Depends(get_current_user)):
    body = await request.json()
    code = (body.get("code") or "").strip()
    name = (body.get("name") or "").strip()
    if not re.fullmatch(r"\d{6}", code):
        raise HTTPException(status_code=400, detail="请输入 6 位数字绑定码")
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM device_bindings WHERE code=%s", (code,))
            b = cur.fetchone()
            if not b or b["expires_at"] < dt.datetime.now():
                raise HTTPException(status_code=404, detail="绑定码无效或已过期")
            mac = b["mac"]
            cur.execute("SELECT * FROM devices WHERE mac=%s", (mac,))
            dev = cur.fetchone()
            if dev and int(dev.get("is_bound", 0)) == 1:
                if int(dev.get("user_id", 0)) == int(user["id"]):
                    raise HTTPException(status_code=409, detail="你已绑定过该设备，无需重复绑定")
                raise HTTPException(status_code=409, detail="该设备已被其他账号绑定")
            dev_name = name or f"EchoSoul-{mac[-5:].replace(':','')}"
            if dev:
                cur.execute("UPDATE devices SET user_id=%s, is_bound=1, name=%s, updated_at=%s WHERE id=%s",
                            (user["id"], dev_name, db.now_str(), dev["id"]))
                dev_id = dev["id"]
            else:
                cur.execute("""
                    INSERT INTO devices (user_id, mac, name, is_bound, duplex_mode, screen_style, led_mode, speaker_volume, last_seen, updated_at)
                    VALUES (%s,%s,%s,1,'full','128x64_sh1106_cute','standard',70,%s,%s)
                """, (user["id"], mac, dev_name, db.now_str(), db.now_str()))
                dev_id = cur.lastrowid
            cur.execute("DELETE FROM device_bindings WHERE mac=%s", (mac,))
            return {"ok": True, "id": dev_id, "mac": mac, "name": dev_name}


@app.post("/api/devices")
async def api_create_device(request: Request, user: Dict[str, Any] = Depends(get_current_user)):
    body = await request.json()
    mac = (body.get("mac") or "").strip().lower()
    name = (body.get("name") or f"EchoSoul-{mac[-5:].replace(':','')}").strip()
    if not mac or len(mac) < 8:
        raise HTTPException(status_code=400, detail="请输入有效的设备 MAC 地址（如 ec:d6:1b:d0:04:bc）")
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM devices WHERE mac = %s", (mac,))
            if cur.fetchone():
                raise HTTPException(status_code=409, detail="该 MAC 设备已被绑定")
            cur.execute(
                "INSERT INTO devices (user_id, mac, name, duplex_mode, screen_style, led_mode, speaker_volume, updated_at) VALUES (%s,%s,%s,'full','128x64_sh1106_cute','standard',70,%s)",
                (user["id"], mac, name, db.now_str()),
            )
            return {"ok": True, "id": cur.lastrowid}


@app.post("/api/llms/quick-save")
async def api_llm_quick_save(request: Request, user: Dict[str, Any] = Depends(get_current_user)):
    body = await request.json()
    provider = (body.get("provider") or "deepseek").strip().lower()
    api_key = (body.get("api_key") or "").strip()
    model = (body.get("model") or "").strip()
    base_url = (body.get("base_url") or "").strip()
    depth = body.get("thinking_depth") or "off"
    temp = float(body.get("temperature") if body.get("temperature") is not None else 0.65)
    max_tok = int(body.get("max_tokens") or 800)
    defaults = {
        "deepseek": ("DeepSeek", "https://api.deepseek.com", "deepseek-flash"),
        "qwen": ("通义千问 Qwen", "https://dashscope.aliyuncs.com/compatible-mode/v1", "qwen-plus"),
        "openai": ("OpenAI", "https://api.openai.com/v1", "gpt-4o-mini"),
        "gemini": ("Google Gemini", "https://generativelanguage.googleapis.com/v1beta/openai", "gemini-2.5-flash"),
        "custom": ("自定义兼容", "https://api.example.com/v1", "model-name"),
    }
    d_name, d_url, d_model = defaults.get(provider, defaults["custom"])
    base_url = base_url or d_url
    model = model or d_model
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE llm_configs SET is_active=0 WHERE user_id=%s", (user["id"],))
            cur.execute("SELECT id FROM llm_configs WHERE user_id=%s AND provider=%s LIMIT 1", (user["id"], provider))
            row = cur.fetchone()
            if row:
                cur.execute("""
                    UPDATE llm_configs SET name=%s, base_url=%s, api_key=%s, model=%s,
                        thinking_depth=%s, temperature=%s, max_tokens=%s, is_active=1, updated_at=%s
                    WHERE id=%s AND user_id=%s
                """, (d_name, base_url, api_key, model, depth, temp, max_tok, db.now_str(), row["id"], user["id"]))
                lid = row["id"]
            else:
                cur.execute("""
                    INSERT INTO llm_configs (user_id, provider, name, base_url, api_key, model, thinking_depth, temperature, max_tokens, is_active, updated_at)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,1,%s)
                """, (user["id"], provider, d_name, base_url, api_key, model, depth, temp, max_tok, db.now_str()))
                lid = cur.lastrowid
    return {"ok": True, "id": lid}


@app.post("/api/speakers/enroll")
async def api_enroll_speaker(request: Request, user: Dict[str, Any] = Depends(require_admin)):
    """后台上传或浏览器录音录入声纹（支持 wav/mp3/m4a/ogg/webm）。"""
    import numpy as _np
    form = await request.form()
    name = str(form.get("name") or "").strip()
    audio = form.get("audio")
    if not name:
        raise HTTPException(status_code=400, detail="请填写说话人名称")
    if audio is None or not hasattr(audio, "read"):
        raise HTTPException(status_code=400, detail="请上传或录制一段 2~5 秒语音")
    raw = await audio.read()
    if len(raw) < 1000:
        raise HTTPException(status_code=400, detail="音频太短，请至少说 2 秒")
    proc = await asyncio.to_thread(
        subprocess.run,
        ["ffmpeg", "-loglevel", "error", "-i", "pipe:0", "-f", "s16le", "-acodec", "pcm_s16le", "-ac", "1", "-ar", "16000", "pipe:1"],
        input=raw,
        capture_output=True,
        timeout=20,
    )
    if proc.returncode != 0 or len(proc.stdout) < 16000 * 2:
        raise HTTPException(status_code=400, detail="音频解码失败或有效时长不足 1 秒，请换一段清晰语音")
    samples = _np.frombuffer(proc.stdout, dtype=_np.int16).astype(_np.float32) / 32768.0
    ok = await asyncio.to_thread(speaker_id.enroll_speaker, name, samples)
    if not ok:
        raise HTTPException(status_code=400, detail="声纹提取失败，请确保人声清晰且时长 >= 2 秒")
    return {"ok": True, "name": name, "items": speaker_id.list_speakers()}


@app.get("/api/speakers")
async def api_list_speakers(user: Dict[str, Any] = Depends(get_current_user)):
    return {
        "ok": True,
        "available": speaker_id.is_available(),
        "model_name": speaker_id.SPEAKER_MODEL_NAME,
        "items": speaker_id.list_speakers(),
        "details": speaker_id.list_speakers_detail(),
    }


@app.post("/api/speakers/{name}/role")
async def api_set_speaker_role(name: str, request: Request, user: Dict[str, Any] = Depends(require_admin)):
    body = await request.json()
    role = (body.get("role") or "").strip()
    note = body.get("note")
    relation_tag = body.get("relation_tag")
    relation = body.get("relation")
    if not speaker_id.set_speaker_role(name, role, note=note, relation_tag=relation_tag, relation=relation):
        raise HTTPException(status_code=400, detail="角色无效或说话人不存在（支持 owner/family/friend）")
    return {"ok": True, "name": name, "role": role, "details": speaker_id.list_speakers_detail()}


@app.delete("/api/speakers/{name}")
async def api_delete_speaker(name: str, user: Dict[str, Any] = Depends(require_admin)):
    return {"ok": speaker_id.delete_speaker(name)}


@app.post("/api/memories/diary")
async def api_generate_diary(user: Dict[str, Any] = Depends(get_current_user)):
    entry = await generate_daily_diary_for_date(user_id=user["id"])
    return {"ok": True, "diary": entry or "今天对话还太少，暂时没有生成日记"}


@app.post("/api/memories/summarize")
async def api_summarize_memories(user: Dict[str, Any] = Depends(get_current_user)):
    added = await summarize_memories_for_user(user["id"])
    return {"ok": True, "added": added}


@app.put("/api/devices/{dev_id}")
async def api_update_device(dev_id: int, request: Request, user: Dict[str, Any] = Depends(get_current_user)):
    body = await request.json()
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            if user.get("role") != "admin":
                cur.execute("SELECT id FROM devices WHERE id=%s AND user_id=%s", (dev_id, user["id"]))
                if not cur.fetchone():
                    raise HTTPException(status_code=404, detail="设备不存在或无权操作")
            raw_llm_id = body.get("llm_config_id")
            llm_id = int(raw_llm_id) if raw_llm_id not in (None, "", "0", 0) else None
            if llm_id is not None and user.get("role") != "admin":
                cur.execute("SELECT id FROM llm_configs WHERE id=%s AND user_id=%s", (llm_id, user["id"]))
                if not cur.fetchone():
                    raise HTTPException(status_code=403, detail="无权绑定该模型配置")
            cur.execute("""
                UPDATE devices SET name=%s, duplex_mode=%s, screen_style=%s, led_mode=%s, speaker_volume=%s, llm_config_id=%s, updated_at=%s
                WHERE id=%s
            """, (
                body.get("name", "EchoSoul 主机"),
                "half" if body.get("duplex_mode") == "half" else "full",
                body.get("screen_style", "128x64_sh1106_cute"),
                body.get("led_mode", "standard"),
                int(body.get("speaker_volume", 70)),
                llm_id,
                db.now_str(),
                dev_id,
            ))
    return {"ok": True}


# ---------- 多模型 LLM 中心 ----------

@app.get("/api/llms")
async def api_get_llms(user: Dict[str, Any] = Depends(get_current_user)):
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM llm_configs WHERE user_id=%s ORDER BY id ASC", (user["id"],))
            rows = [db.serialize_row(r) for r in cur.fetchall()]
    return {"ok": True, "items": rows}


@app.put("/api/llms/{llm_id}")
async def api_update_llm(llm_id: int, request: Request, user: Dict[str, Any] = Depends(get_current_user)):
    body = await request.json()
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE llm_configs SET name=%s, base_url=%s, api_key=%s, model=%s,
                    thinking_depth=%s, temperature=%s, max_tokens=%s, updated_at=%s
                WHERE id=%s AND user_id=%s
            """, (
                body.get("name", ""),
                body.get("base_url", ""),
                body.get("api_key", ""),
                body.get("model", ""),
                body.get("thinking_depth", "off"),
                float(body.get("temperature", 0.65)),
                int(body.get("max_tokens", 800)),
                db.now_str(),
                llm_id,
                user["id"],
            ))
            if cur.rowcount == 0:
                raise HTTPException(status_code=404, detail="模型不存在或无权操作")
    return {"ok": True}


@app.post("/api/llms/{llm_id}/activate")
async def api_activate_llm(llm_id: int, user: Dict[str, Any] = Depends(get_current_user)):
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM llm_configs WHERE id=%s AND user_id=%s", (llm_id, user["id"]))
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail="模型不存在或无权操作")
            cur.execute("UPDATE llm_configs SET is_active = 0 WHERE user_id=%s", (user["id"],))
            cur.execute("UPDATE llm_configs SET is_active = 1 WHERE id = %s AND user_id=%s", (llm_id, user["id"]))
    return {"ok": True}


@app.post("/api/llms/{llm_id}/test")
async def api_test_llm(llm_id: int, user: Dict[str, Any] = Depends(get_current_user)):
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM llm_configs WHERE id = %s AND user_id=%s", (llm_id, user["id"]))
            cfg = cur.fetchone()
    if not cfg:
        raise HTTPException(status_code=404, detail="模型不存在或无权操作")
    try:
        reply = await llm_hub.test_llm_connectivity(cfg)
        return {"ok": True, "reply": reply}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


# ---------- 人设工坊 ----------

@app.get("/api/personas")
async def api_get_personas(user: Dict[str, Any] = Depends(get_current_user)):
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM personas WHERE user_id=%s ORDER BY is_active DESC, id ASC", (user["id"],))
            rows = []
            for r in cur.fetchall():
                item = db.serialize_row(r)
                item["params"] = json.loads(item.pop("params_json") or "{}")
                rows.append(item)
    return {"ok": True, "items": rows}


@app.post("/api/personas")
async def api_create_persona(request: Request, user: Dict[str, Any] = Depends(get_current_user)):
    body = await request.json()
    tpl = get_template(body.get("template_type", "daily_friend"))
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO personas (user_id, name, template_type, speaking_style, tone_preset, system_prompt, params_json,
                                      voice_id, language_code, speed, volume, pitch, instructions, is_active, updated_at)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,0,%s)
            """, (
                user["id"],
                body.get("name") or tpl["name"],
                tpl["type"],
                body.get("speaking_style") or tpl["default_style"],
                body.get("tone_preset") or tpl["default_tone"],
                body.get("system_prompt") or tpl["prompt_base"],
                json.dumps(body.get("params") or {}, ensure_ascii=False),
                body.get("voice_id") or tpl["default_voice"],
                body.get("language_code") or "auto",
                float(body.get("speed", 1.0)),
                float(body.get("volume", 1.0)),
                int(body.get("pitch", 0)),
                body.get("instructions") or "温柔自然",
                db.now_str(),
            ))
            new_id = cur.lastrowid
    return {"ok": True, "id": new_id}


@app.put("/api/personas/{pid}")
async def api_update_persona(pid: int, request: Request, user: Dict[str, Any] = Depends(get_current_user)):
    body = await request.json()
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE personas SET name=%s, template_type=%s, speaking_style=%s, tone_preset=%s,
                    system_prompt=%s, params_json=%s, voice_id=%s, language_code=%s,
                    speed=%s, volume=%s, pitch=%s, instructions=%s, updated_at=%s
                WHERE id=%s AND user_id=%s
            """, (
                body.get("name", ""),
                body.get("template_type", "daily_friend"),
                body.get("speaking_style", "casual_friend"),
                body.get("tone_preset", "natural"),
                body.get("system_prompt", ""),
                json.dumps(body.get("params") or {}, ensure_ascii=False),
                body.get("voice_id", "multi_female_xiaohe_taiwan_v3_uranus_bigtts"),
                body.get("language_code", "auto"),
                float(body.get("speed", 1.0)),
                float(body.get("volume", 1.0)),
                int(body.get("pitch", 0)),
                body.get("instructions", "温柔自然"),
                db.now_str(),
                pid,
                user["id"],
            ))
            if cur.rowcount == 0:
                raise HTTPException(status_code=404, detail="角色不存在或无权操作")
    return {"ok": True}


@app.delete("/api/personas/{pid}")
async def api_delete_persona(pid: int, user: Dict[str, Any] = Depends(get_current_user)):
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM personas WHERE id=%s AND user_id=%s", (pid, user["id"]))
    return {"ok": True}


@app.post("/api/personas/{pid}/activate")
async def api_activate_persona(pid: int, user: Dict[str, Any] = Depends(get_current_user)):
    synced_style = None
    synced_led = None
    uid = user["id"]
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id, template_type FROM personas WHERE id=%s AND user_id=%s", (pid, uid))
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="角色不存在或无权限")
            cur.execute("UPDATE personas SET is_active=0 WHERE user_id=%s", (uid,))
            cur.execute("UPDATE personas SET is_active=1 WHERE id=%s AND user_id=%s", (pid, uid))
            tpl = get_template(row.get("template_type") or "daily_friend")
            synced_style = tpl.get("default_screen_style")
            synced_led = tpl.get("default_led_mode")
            if synced_style and synced_led:
                cur.execute(
                    "UPDATE devices SET screen_style=%s, led_mode=%s, updated_at=%s WHERE user_id=%s",
                    (synced_style, synced_led, db.now_str(), uid),
                )
    return {"ok": True, "synced_screen_style": synced_style, "synced_led_mode": synced_led}


# ---------- 系统设置 ----------

@app.get("/api/settings")
async def api_get_settings(user: Dict[str, Any] = Depends(require_admin)):
    return {
        "ok": True,
        "allow_registration": False,
        "public_ws_url": db.get_setting("public_ws_url", ""),
        "asr_engine": db.get_setting("asr_engine", "sensevoice"),
        "tts_api_key": db.get_setting("tts_api_key", ""),
        "asr_api_key": db.get_setting("asr_api_key", ""),
        "asr_url": db.get_setting("asr_url", "wss://openspeech.bytedance.com/api/v3/speech-to-text/realtime"),
        "asr_model": db.get_setting("asr_model", "seed-asr-realtime-2.0"),
        "wake_greeting": db.get_setting("wake_greeting", ""),
        "wake_words": db.get_setting("wake_words", "xiao ling xiao ling,ni hao xiao ling,xiao ling ni hao"),
        "wake_words_zh": db.get_setting("wake_words_zh", "小灵小灵,你好小灵,小灵你好"),
        "proactive_chat_enabled": bool(db.get_setting("proactive_chat_enabled", True)),
        "proactive_chat_start_hour": int(db.get_setting("proactive_chat_start_hour", 9)),
        "proactive_chat_end_hour": int(db.get_setting("proactive_chat_end_hour", 22)),
        "proactive_chat_min_minutes": int(db.get_setting("proactive_chat_min_minutes", 45)),
        "proactive_chat_max_minutes": int(db.get_setting("proactive_chat_max_minutes", 90)),
        "proactive_chat_prompt": db.get_setting("proactive_chat_prompt", ""),
        "amap_mcp_enabled": bool(db.get_setting("amap_mcp_enabled", False)),
        "amap_api_key": db.get_setting("amap_api_key", ""),
        "amap_default_city": db.get_setting("amap_default_city", "洛阳"),
        "amap_home_location": db.get_setting("amap_home_location", ""),
        "amap_home_address": db.get_setting("amap_home_address", ""),
    }


@app.post("/api/settings")
async def api_save_settings(request: Request, user: Dict[str, Any] = Depends(require_admin)):
    body = await request.json()
    for k in (
        "public_ws_url", "tts_api_key", "asr_api_key", "asr_engine",
        "asr_url", "asr_model", "wake_greeting", "wake_words", "wake_words_zh",
        "proactive_chat_enabled", "proactive_chat_start_hour", "proactive_chat_end_hour",
        "proactive_chat_min_minutes", "proactive_chat_max_minutes", "proactive_chat_prompt",
        "amap_mcp_enabled", "amap_api_key", "amap_default_city", "amap_home_location", "amap_home_address",
    ):
        if k in body:
            db.set_setting(k, body[k])
    if "wake_words_zh" in body or "wake_words" in body:
        raw_zh = str(body.get("wake_words_zh") if "wake_words_zh" in body else body.get("wake_words") or "").strip()
        if raw_zh:
            db.set_setting("wake_words_zh", raw_zh)
            inferred = _infer_name_from_wake_words(raw_zh)
            if inferred:
                with db.get_conn() as conn:
                    with conn.cursor() as cur:
                        cur.execute("SELECT id, params_json FROM personas WHERE user_id=%s", (user["id"],))
                        for _pr in cur.fetchall():
                            try:
                                _pobj = json.loads(_pr["params_json"] or "{}") if isinstance(_pr.get("params_json"), str) else (_pr.get("params_json") or {})
                                if "ai_name" in _pobj:
                                    _pobj.pop("ai_name", None)
                                    cur.execute("UPDATE personas SET params_json=%s WHERE id=%s AND user_id=%s", (json.dumps(_pobj, ensure_ascii=False), _pr["id"], user["id"]))
                            except Exception:
                                pass
                        cur.execute("UPDATE personas SET name=%s, updated_at=%s WHERE user_id=%s", (inferred, db.now_str(), user["id"]))
                print(f"[WAKE SYNC] Auto-synced user={user['id']} personas name -> {inferred}")
        ww_py = _zh_wake_words_to_pinyin(raw_zh)
        db.set_setting("wake_words", ww_py)
        for w in list(ACTIVE_WS_CLIENTS):
            if ACTIVE_WS_USERS.get(id(w)) != user["id"]:
                continue
            try:
                await w.send_text(json.dumps({"type": "control", "wake_words": ww_py}, ensure_ascii=False))
            except Exception:
                pass
    return {"ok": True, "wake_words_pinyin": db.get_setting("wake_words", ""), "synced_name": _infer_name_from_wake_words(db.get_setting("wake_words_zh", ""))}


@app.post("/api/mcp/amap/regeo")
async def api_amap_regeo(request: Request, user: Dict[str, Any] = Depends(require_admin)):
    body = await request.json()
    loc = (body.get("location") or "").strip()
    key = (body.get("api_key") or db.get_setting("amap_api_key", "") or "").strip()
    if not key or not loc:
        raise HTTPException(status_code=400, detail="缺少高德 Key 或经纬度")
    addr = await amap_mcp.regeocode(key, loc)
    db.set_setting("amap_home_location", loc)
    if addr:
        db.set_setting("amap_home_address", addr)
    return {"ok": True, "location": loc, "address": addr}


def _load_mcp_servers() -> List[Dict[str, Any]]:
    raw = db.get_setting("mcp_servers", [])
    return raw if isinstance(raw, list) else []


def _save_mcp_servers(items: List[Dict[str, Any]]) -> None:
    db.set_setting("mcp_servers", items)


def _validate_mcp_url(url: str) -> None:
    """基础 SSRF 防护：默认禁止访问环回/内网/链路本地地址（除非设置 ALLOW_PRIVATE_MCP_URLS=1）。"""
    import ipaddress
    from urllib.parse import urlparse
    u = urlparse(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise HTTPException(status_code=400, detail="URL 必须以 http:// 或 https:// 开头")
    if os.getenv("ALLOW_PRIVATE_MCP_URLS") == "1":
        return
    host = u.hostname.lower()
    if host in ("localhost", "localhost.localdomain"):
        raise HTTPException(status_code=400, detail="出于安全考虑，不允许连接本机环回地址")
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
            raise HTTPException(status_code=400, detail="出于安全考虑，不允许连接内网或保留地址")
    except ValueError:
        pass


@app.get("/api/mcp/servers")
async def api_list_mcp_servers(user: Dict[str, Any] = Depends(require_admin)):
    items = _load_mcp_servers()
    # 真正脱敏：不返回明文 auth_header
    safe = []
    for it in items:
        c = dict(it)
        has_auth = bool(c.pop("auth_header", ""))
        c["has_auth"] = has_auth
        safe.append(c)
    return {"ok": True, "items": safe}


@app.post("/api/mcp/servers/test")
async def api_test_mcp_server(request: Request, user: Dict[str, Any] = Depends(require_admin)):
    body = await request.json()
    url = (body.get("url") or "").strip()
    auth_header = (body.get("auth_header") or "").strip()
    if not url:
        raise HTTPException(status_code=400, detail="请填写 MCP 服务 URL")
    _validate_mcp_url(url)
    try:
        tools = await mcp_hub.mcp_list_tools(url, auth_header=auth_header)
        brief = [{"name": t.get("name", ""), "description": (t.get("description") or "")[:80]} for t in tools if isinstance(t, dict) and t.get("name")]
        return {"ok": True, "count": len(brief), "tools": brief}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"连接失败：{exc}")


@app.post("/api/mcp/servers")
async def api_add_mcp_server(request: Request, user: Dict[str, Any] = Depends(require_admin)):
    body = await request.json()
    name = (body.get("name") or "").strip()
    url = (body.get("url") or "").strip()
    auth_header = (body.get("auth_header") or "").strip()
    enabled = bool(body.get("enabled", True))
    sid = (body.get("id") or "").strip()
    if not url.startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="URL 必须以 http:// 或 https:// 开头")
    items = _load_mcp_servers()
    if sid:
        for it in items:
            if it.get("id") == sid:
                if name:
                    it["name"] = name
                it["url"] = url
                if "auth_header" in body:
                    it["auth_header"] = auth_header
                it["enabled"] = enabled
                _save_mcp_servers(items)
                return {"ok": True, "id": sid, "items": items}
    # 新增时自动拉一次工具列表
    tools = []
    try:
        raw_tools = await mcp_hub.mcp_list_tools(url, auth_header=auth_header)
        tools = [{"name": t.get("name", ""), "description": (t.get("description") or "")[:80]} for t in raw_tools if isinstance(t, dict) and t.get("name")]
    except Exception as exc:
        print(f"[MCP ADD WARN] {url} -> {exc}")
    new_id = uuid.uuid4().hex[:8]
    entry = {
        "id": new_id,
        "name": name or "自定义 MCP",
        "url": url,
        "auth_header": auth_header,
        "enabled": enabled,
        "tools": tools,
    }
    items.append(entry)
    _save_mcp_servers(items)
    return {"ok": True, "id": new_id, "tools_count": len(tools), "items": items}


@app.delete("/api/mcp/servers/{sid}")
async def api_delete_mcp_server(sid: str, user: Dict[str, Any] = Depends(require_admin)):
    items = [it for it in _load_mcp_servers() if it.get("id") != sid]
    _save_mcp_servers(items)
    return {"ok": True}


@app.post("/api/mcp/amap/test")
async def api_test_amap_mcp(request: Request, user: Dict[str, Any] = Depends(require_admin)):
    body = await request.json()
    key = (body.get("api_key") or db.get_setting("amap_api_key", "") or "").strip()
    if not key:
        raise HTTPException(status_code=400, detail="请先填入高德 API Key")
    try:
        tools = await amap_mcp.list_tools(key)
        names = [t.get("name") for t in tools if isinstance(t, dict) and t.get("name")]
        return {"ok": True, "count": len(names), "tools": names}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"高德 MCP 连接失败：{exc}")


# ---------- 聊天记录 / 长期记忆 / 定时提醒（全部支持在线编辑） ----------

@app.get("/api/messages")
async def api_get_messages(q: str = "", user: Dict[str, Any] = Depends(get_current_user)):
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            if q:
                cur.execute("SELECT * FROM messages WHERE user_id=%s AND content LIKE %s ORDER BY id DESC LIMIT 200", (user["id"], f"%{q}%"))
            else:
                cur.execute("SELECT * FROM messages WHERE user_id=%s ORDER BY id DESC LIMIT 200", (user["id"],))
            rows = [db.serialize_row(r) for r in cur.fetchall()]
    # 动态附带声纹库里任意已录入人的关系标签（绝不写死人名）
    rel_map: Dict[str, str] = {}
    try:
        for info in speaker_id.list_speakers_detail():
            nm = (info.get("name") or "").strip()
            tg = (info.get("relation_tag") or "").strip()
            if nm and tg:
                rel_map[nm] = tg
    except Exception:
        pass
    for r in rows:
        sn = (r.get("speaker_name") or "").strip()
        r["relation_tag"] = rel_map.get(sn, "")
    return {"ok": True, "items": rows}


@app.put("/api/messages/{mid}")
async def api_edit_message(mid: int, request: Request, user: Dict[str, Any] = Depends(get_current_user)):
    body = await request.json()
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE messages SET content=%s WHERE id=%s AND user_id=%s", ((body.get("content") or "").strip(), mid, user["id"]))
    return {"ok": True}


@app.delete("/api/messages/{mid}")
async def api_delete_message(mid: int, user: Dict[str, Any] = Depends(get_current_user)):
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM messages WHERE id=%s AND user_id=%s", (mid, user["id"]))
    return {"ok": True}


@app.post("/api/chat/clear")
async def api_chat_clear(user: Dict[str, Any] = Depends(get_current_user)):
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM messages WHERE user_id=%s", (user["id"],))
    return {"ok": True}


@app.get("/api/memories")
async def api_get_memories(q: str = "", user: Dict[str, Any] = Depends(get_current_user)):
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            if q:
                cur.execute("SELECT * FROM memories WHERE user_id=%s AND fact LIKE %s ORDER BY pinned DESC, id DESC", (user["id"], f"%{q}%"))
            else:
                cur.execute("SELECT * FROM memories WHERE user_id=%s ORDER BY pinned DESC, id DESC", (user["id"],))
            rows = [db.serialize_row(r) for r in cur.fetchall()]
    return {"ok": True, "items": rows}


@app.post("/api/memories")
async def api_add_memory(request: Request, user: Dict[str, Any] = Depends(get_current_user)):
    body = await request.json()
    db_add_memory(body.get("fact", ""), body.get("category", "general"), user_id=user["id"])
    return {"ok": True}


@app.put("/api/memories/{mid}")
async def api_update_memory(mid: int, request: Request, user: Dict[str, Any] = Depends(get_current_user)):
    body = await request.json()
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE memories SET fact=%s, pinned=%s WHERE id=%s AND user_id=%s",
                        ((body.get("fact") or "").strip(), 1 if body.get("pinned") else 0, mid, user["id"]))
    return {"ok": True}


@app.delete("/api/memories/{mid}")
async def api_delete_memory(mid: int, user: Dict[str, Any] = Depends(get_current_user)):
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM memories WHERE id=%s AND user_id=%s", (mid, user["id"]))
    return {"ok": True}


@app.get("/api/diary")
async def api_get_diary(q: str = "", page: int = 1, page_size: int = 9, user: Dict[str, Any] = Depends(get_current_user)):
    uid = user["id"]
    page = max(1, int(page or 1))
    page_size = max(1, min(30, int(page_size or 9)))
    offset = (page - 1) * page_size
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            if q:
                cur.execute(
                    "SELECT COUNT(*) AS cnt FROM diary_notes WHERE user_id=%s AND content LIKE %s",
                    (uid, f"%{q}%"),
                )
                total = int((cur.fetchone() or {}).get("cnt") or 0)
                cur.execute(
                    "SELECT id, content, mood, theme, created_at FROM diary_notes WHERE user_id=%s AND content LIKE %s ORDER BY id DESC LIMIT %s OFFSET %s",
                    (uid, f"%{q}%", page_size, offset),
                )
            else:
                cur.execute(
                    "SELECT COUNT(*) AS cnt FROM diary_notes WHERE user_id=%s",
                    (uid,),
                )
                total = int((cur.fetchone() or {}).get("cnt") or 0)
                cur.execute(
                    "SELECT id, content, mood, theme, created_at FROM diary_notes WHERE user_id=%s ORDER BY id DESC LIMIT %s OFFSET %s",
                    (uid, page_size, offset),
                )
            rows = [db.serialize_row(r) for r in cur.fetchall()]
    st = get_daily_life_stats(uid)
    eff_sleep, is_sleeping, cur_sleep = get_effective_sleep_seconds(st)
    total_pages = max(1, (total + page_size - 1) // page_size)
    return {
        "ok": True,
        "enabled": is_diary_enabled(uid),
        "items": rows,
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
        "today_life": {
            "days_together": get_days_together(uid),
            "sleep_text": _format_exact_hm(eff_sleep),
            "sleep_seconds": int(eff_sleep),
            "is_sleeping": is_sleeping,
            "current_sleep_text": _format_exact_hm(cur_sleep) if is_sleeping else "",
            "wake_count": int(st.get("wake_count") or 0),
            "night_wake_count": int(st.get("night_wake_count") or 0),
            "chat_turns": int(st.get("chat_turns") or 0),
            "diaries_written": db_today_diary_count(uid),
        },
    }


@app.post("/api/diary/toggle")
async def api_toggle_diary(request: Request, user: Dict[str, Any] = Depends(get_current_user)):
    body = await request.json()
    enabled = bool(body.get("enabled", True))
    db.set_setting(f"diary_enabled_{user['id']}", "1" if enabled else "0")
    return {"ok": True, "enabled": enabled}


@app.post("/api/diary/write")
async def api_write_diary_now(user: Dict[str, Any] = Depends(get_current_user)):
    uid = user["id"]
    _m, diary = await generate_idle_mutter_and_diary(uid)
    did = db_add_diary_note(diary, user_id=uid, theme="随笔")
    return {"ok": True, "id": did, "content": diary}


@app.delete("/api/diary/{did}")
async def api_delete_diary(did: int, user: Dict[str, Any] = Depends(get_current_user)):
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM diary_notes WHERE id=%s AND user_id=%s", (did, user["id"]))
    return {"ok": True}


FIRMWARE_TEMPLATE_PATH = Path(__file__).resolve().parent / "firmware" / "echosoul_esp32s3_template.bin"
FIRMWARE_PLACEHOLDERS = (
    b"https://ECHOSOUL_OTA_PLACEHOLDER_DO_NOT_EDIT_000000000000000000000000000000000000000000000000000000000000/ota/",
    b"https://soul.skbro.cn/ota/",
)


def _patch_esp32_firmware_ota(raw_bytes: bytes, ota_url: str) -> bytes:
    """在内存里无损替换 ESP32-S3 固件中的 OTA URL，并重算段 XOR 校验和与末尾 32 字节 SHA-256。"""
    import hashlib
    import struct
    url_b = ota_url.strip().encode("utf-8")
    data = bytearray(raw_bytes)
    patched = False
    for needle in FIRMWARE_PLACEHOLDERS:
        idx = data.find(needle)
        if idx != -1:
            if len(url_b) > len(needle):
                raise HTTPException(
                    status_code=400,
                    detail=f"当前模板预留槽位为 {len(needle)} 字节，你的 OTA 地址（{len(url_b)} 字节）过长；请使用带 128 字节占位槽的新模板固件",
                )
            data[idx : idx + len(needle)] = url_b + b"\x00" * (len(needle) - len(url_b))
            patched = True
            break
    if not patched:
        raise HTTPException(status_code=500, detail="模板固件中未找到可替换的 OTA_URL 槽位")
    # 重算 ESP32 App 镜像段校验和（XOR）与 SHA-256
    n_segs = data[1]
    pos = 24
    csum = 0xEF
    for _ in range(n_segs):
        _addr, slen = struct.unpack_from("<II", data, pos)
        pos += 8
        for b in data[pos : pos + slen]:
            csum ^= b
        pos += slen
    pos += (15 - (pos % 16))
    data[pos] = csum
    if data[23] == 1 and pos + 33 == len(data):
        data[-32:] = hashlib.sha256(data[:-32]).digest()
    return bytes(data)


@app.get("/api/firmware/status")
async def api_firmware_status(user: Dict[str, Any] = Depends(require_admin)):
    exists = FIRMWARE_TEMPLATE_PATH.exists()
    size = FIRMWARE_TEMPLATE_PATH.stat().st_size if exists else 0
    return {"ok": True, "available": exists, "size": size, "path": str(FIRMWARE_TEMPLATE_PATH.name)}


@app.get("/api/firmware/download")
async def api_firmware_download(request: Request, ota_url: str = "", user: Dict[str, Any] = Depends(require_admin)):
    """后台一键生成适配当前域名的 ESP32-S3 专属固件（无需安装 ESP-IDF，2C2G 秒级生成）。"""
    if not FIRMWARE_TEMPLATE_PATH.exists():
        raise HTTPException(status_code=404, detail="服务端尚未放置模板固件 cyber_fortune_server/firmware/echosoul_esp32s3_template.bin")
    proto = (request.headers.get("x-forwarded-proto") or request.url.scheme or "http").lower()
    host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.hostname or "localhost").strip()
    target = (ota_url or f"{proto}://{host}/ota/").strip()
    if not re.match(r"^https?://[^\s/]+", target):
        raise HTTPException(status_code=400, detail="OTA 地址必须以 http:// 或 https:// 开头")
    if not target.endswith("/ota/"):
        target = target.rstrip("/") + "/ota/"
    patched = await asyncio.to_thread(_patch_esp32_firmware_ota, FIRMWARE_TEMPLATE_PATH.read_bytes(), target)
    safe_host = re.sub(r"[^a-zA-Z0-9._-]", "_", host)
    return Response(
        content=patched,
        media_type="application/octet-stream",
        headers={"Content-Disposition": f'attachment; filename="echosoul-esp32s3-{safe_host}.bin"'},
    )


@app.post("/api/device/rebind")
async def api_rebind_single_device(request: Request, user: Dict[str, Any] = Depends(get_current_user)):
    """单用户专属模式：1 个账号仅绑定 1 台设备，支持直接填屏幕上的 6 位配对码（兼容 MAC）无缝换绑。"""
    body = await request.json()
    code = (body.get("code") or "").strip()
    raw_mac = (body.get("mac") or "").strip()
    new_mac = ""
    if re.fullmatch(r"\d{6}", code):
        with db.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT mac, expires_at FROM device_bindings WHERE code=%s", (code,))
                b = cur.fetchone()
                if not b or b["expires_at"] < dt.datetime.now():
                    raise HTTPException(status_code=404, detail="6 位配对码无效或已过期，请看设备屏幕重试")
                new_mac = (b["mac"] or "").strip().lower()
                cur.execute("DELETE FROM device_bindings WHERE mac=%s", (new_mac,))
    elif raw_mac:
        cand = re.sub(r"[^0-9a-f:]", "", raw_mac.lower())
        if not re.fullmatch(r"([0-9a-f]{2}:){5}[0-9a-f]{2}", cand):
            raise HTTPException(status_code=400, detail="请输入设备屏幕上的 6 位配对码（或有效 MAC 地址）")
        new_mac = cand
    else:
        raise HTTPException(status_code=400, detail="请输入设备屏幕上的 6 位配对码")

    new_name = (body.get("name") or "").strip() or "我的小灵"
    uid = int(user["id"])
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM devices WHERE user_id=%s ORDER BY id ASC LIMIT 1", (uid,))
            old = cur.fetchone()
            if old:
                old_mac = old["mac"]
                cur.execute("DELETE FROM devices WHERE mac=%s AND id!=%s", (new_mac, old["id"]))
                cur.execute(
                    "UPDATE devices SET mac=%s, name=%s, is_bound=1, updated_at=%s WHERE id=%s",
                    (new_mac, new_name, db.now_str(), old["id"]),
                )
                return {"ok": True, "old_mac": old_mac, "mac": new_mac, "name": new_name}
            cur.execute(
                """
                INSERT INTO devices (user_id, mac, name, is_bound, duplex_mode, screen_style, led_mode, speaker_volume, last_seen, updated_at)
                VALUES (%s,%s,%s,1,'full','128x64_sh1106_cute','standard',70,%s,%s)
                ON DUPLICATE KEY UPDATE user_id=%s, name=%s, is_bound=1, updated_at=%s
                """,
                (uid, new_mac, new_name, db.now_str(), db.now_str(), uid, new_name, db.now_str()),
            )
    return {"ok": True, "old_mac": "", "mac": new_mac, "name": new_name}


@app.post("/api/diary/clear")
async def api_clear_diary(user: Dict[str, Any] = Depends(get_current_user)):
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM diary_notes WHERE user_id=%s", (user["id"],))
    return {"ok": True}


@app.get("/api/reminders")
async def api_get_reminders(user: Dict[str, Any] = Depends(get_current_user)):
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM reminders WHERE user_id=%s ORDER BY due_time DESC, id DESC", (user["id"],))
            rows = [db.serialize_row(r) for r in cur.fetchall()]
    return {"ok": True, "items": rows}


@app.post("/api/reminders")
async def api_add_reminder(request: Request, user: Dict[str, Any] = Depends(get_current_user)):
    body = await request.json()
    due_time = (body.get("time") or body.get("due_time") or "").strip()
    text = (body.get("text") or "").strip()
    repeat_rule = (body.get("repeat_rule") or "once").strip()
    if not due_time or not text:
        raise HTTPException(status_code=400, detail="请填写提醒时间和内容")
    rid = db_add_reminder(due_time, text, repeat_rule=repeat_rule, user_id=user["id"])
    return {"ok": True, "id": rid}


@app.put("/api/reminders/{rid}")
async def api_update_reminder(rid: int, request: Request, user: Dict[str, Any] = Depends(get_current_user)):
    body = await request.json()
    repeat_rule = (body.get("repeat_rule") or "once").strip()
    if repeat_rule not in ("once", "daily", "weekly", "monthly"):
        repeat_rule = "once"
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE reminders SET due_time=%s, text=%s, generated_speech=%s, status=%s, repeat_rule=%s WHERE id=%s AND user_id=%s
            """, (
                (body.get("due_time") or body.get("time") or "").strip(),
                (body.get("text") or "").strip(),
                (body.get("generated_speech") or "").strip(),
                body.get("status", "scheduled"),
                repeat_rule,
                rid,
                user["id"],
            ))
    return {"ok": True}


@app.delete("/api/reminders/{rid}")
async def api_delete_reminder(rid: int, user: Dict[str, Any] = Depends(get_current_user)):
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM reminders WHERE id=%s AND user_id=%s", (rid, user["id"]))
    return {"ok": True}


# ---------- 在线问卜 / 排盘 / TTS 试听 ----------

@app.post("/api/chat")
async def api_chat(request: Request, user: Dict[str, Any] = Depends(get_current_user)):
    body = await request.json()
    msg = (body.get("message") or "").strip()
    if not msg:
        raise HTTPException(status_code=400, detail="消息不能为空")
    try:
        ds = await run_persona_llm(msg, body.get("target_date"), body.get("target_hour"), user_id=user["id"], device_mac=body.get("device_mac"))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))

    device_mac = (body.get("device_mac") or "web").strip() or "web"
    db_append_message(device_mac, "user", msg, user_id=user["id"])
    db_append_message(device_mac, "assistant", ds["reply"], ds["emotion"], "、".join(ds.get("instructions") or []), user_id=user["id"])
    if ds.get("memory_add"):
        db_add_memory(ds["memory_add"], user_id=user["id"])
    if ds.get("reminder_add"):
        ra = ds["reminder_add"]
        db_add_reminder(ra["time"], ra["text"])
    inst, dialect_boost = build_tts_instructions(ds["persona"], ds.get("instructions"))
    return {
        "ok": True,
        "reply": ds["reply"],
        "emotion": ds["emotion"],
        "action": ds.get("action", "continue"),
        "instructions": inst,
        "dialect_boost": dialect_boost,
        "memory_add": ds.get("memory_add"),
        "reminder_add": ds.get("reminder_add"),
        "target_date": ds["target_date"],
        "target_hour": ds["target_hour"],
        "target_summary": ds["target_summary"],
    }


@app.post("/api/ziwei")
async def api_ziwei(request: Request, user: Dict[str, Any] = Depends(get_current_user)):
    body = await request.json()
    persona = db.get_active_persona()
    p = persona.get("params") or {}
    try:
        chart = run_ziwei(
            body.get("birth_date") or p.get("birth_date") or "1995-01-01",
            int(body.get("birth_hour", p.get("birth_hour", 12))),
            body.get("gender") or p.get("gender", "男"),
            body.get("calendar") or p.get("calendar", "solar"),
            body.get("target_date") or dt.date.today().strftime("%Y-%m-%d"),
            int(body.get("target_hour", dt.datetime.now().hour)),
        )
        return {"ok": True, "chart": chart}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/api/tts/test")
async def api_tts_test(request: Request, user: Dict[str, Any] = Depends(get_current_user)):
    body = await request.json()
    text = (body.get("text") or "哎呀，你别急嘛～EchoSoul 回响灵已就位，今天心情怎么样？").strip()
    extra_inst = body.get("instructions")
    if isinstance(extra_inst, str):
        extra_inst = [s.strip() for s in re.split(r"[,，；;]", extra_inst) if s.strip()]
    persona = db.get_active_persona()
    for k in ("voice_id", "language_code", "speed", "volume", "pitch"):
        if k in body and body[k] is not None:
            persona[k] = body[k]
    audio_bytes = await call_volcengine_tts(text, persona=persona, encoding="mp3", extra_instructions=extra_inst)
    return Response(content=audio_bytes, media_type="audio/mpeg")


# ---------- 设备直连接口（无需后台登录） ----------

@app.post("/ota/")
@app.post("/ota")
async def ota_endpoint(request: Request):
    mac = (request.headers.get("Device-Id") or "ec:d6:1b:d0:04:bc").strip().lower()
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM devices WHERE mac=%s", (mac,))
            dev = cur.fetchone()
    ws_proto = "wss" if (request.headers.get("x-forwarded-proto") or request.url.scheme).lower() == "https" else "ws"
    ws_host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.hostname or "").strip()
    auto_ws_url = f"{ws_proto}://{ws_host}/ws" if ws_host else f"{ws_proto}://{request.url.hostname}:8090/ws"
    ws_url = (db.get_setting("public_ws_url", "") or "").strip() or auto_ws_url
    # 若当前经 HTTPS 反代访问且保存的还是旧 ws://，自动升级为 wss:// 防止 ESP32 被 301 重定向卡住
    if ws_proto == "wss" and ws_url.startswith("ws://"):
        ws_url = "wss://" + ws_url[5:]
    now_ms = int(dt.datetime.now().timestamp() * 1000)

    # 未绑定设备返回 6 位验证码，供用户在平台输入绑定
    if not dev or int(dev.get("is_bound", 0)) == 0:
        code = get_or_create_binding_code(mac)
        return JSONResponse({
            "server_time": {"timestamp": now_ms, "timezone_offset": 480},
            "activation": {
                "code": code,
                "challenge": code,
                "message": f"请登录 EchoSoul 平台输入验证码 {code} 绑定设备",
            },
            "firmware": {"version": "2.6.0", "url": ""},
        })

    db_touch_device(mac)
    return JSONResponse({
        "server_time": {"timestamp": now_ms, "timezone_offset": 480},
        "websocket": {"url": ws_url, "token": db.get_or_create_device_token(mac), "version": 1},
        "firmware": {"version": "2.6.0", "url": ""},
    })


@app.post("/ota/activate")
async def ota_activate(request: Request):
    """兼容 xiaozhi-esp32 激活轮询：已绑定返回 200，未绑定返回 202 等待用户输码。"""
    mac = (request.headers.get("Device-Id") or "ec:d6:1b:d0:04:bc").strip().lower()
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT is_bound FROM devices WHERE mac=%s", (mac,))
            dev = cur.fetchone()
    if dev and int(dev.get("is_bound", 0)) == 1:
        return JSONResponse({"ok": True, "activated": True}, status_code=200)
    return JSONResponse({"ok": False, "activated": False}, status_code=202)


@app.get("/api/device/pending")
async def api_device_pending(request: Request):
    mac = request.headers.get("Device-Id") or "ec:d6:1b:d0:04:bc"
    chip_info = (request.headers.get("X-Chip-Info") or "").strip()
    dev = db_touch_device(mac)
    if chip_info:
        with db.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("UPDATE devices SET chip_info=%s WHERE mac=%s", (chip_info[:120], mac.strip().lower()))
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id, due_time, text, generated_speech FROM reminders WHERE status = 'pending' ORDER BY due_time ASC LIMIT 5")
            pending = cur.fetchall()
    return {
        "ok": True,
        "pending": pending,
        "duplex_mode": dev.get("duplex_mode", "full"),
        "screen_style": dev.get("screen_style", "128x64_sh1106_cute"),
        "led_mode": dev.get("led_mode", "standard"),
        "speaker_volume": dev.get("speaker_volume", 70),
        "wake_words": db.get_setting("wake_words", "xiao ling xiao ling,ni hao xiao ling,xiao ling ni hao"),
    }


async def stream_persona_reply_and_speak(
    ws: WebSocket,
    device_mac: str,
    user_text: str,
    speaking_flag: Dict[str, Any],
    user_emotion: str = "",
    user_event: str = "",
    speaker_name: Optional[str] = None,
) -> None:
    """流式 LLM → 首句切分 → 并行 TTS 预合成 → 24kHz Opus + WebRTC AEC3 边生成边播。"""
    t0 = time.monotonic()
    llm_cfg = None
    dev = db_get_device(device_mac)
    dev_uid = dev.get("user_id") if dev else None
    if dev and dev.get("llm_config_id"):
        with db.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM llm_configs WHERE id=%s LIMIT 1", (dev["llm_config_id"],))
                llm_cfg = cur.fetchone()
    if not llm_cfg:
        llm_cfg = db.get_active_llm(dev_uid)
    if not llm_cfg:
        raise RuntimeError("请先在「模型中心」配置并启用一个模型")

    persona = db.get_active_persona(dev_uid)
    tpl = get_template(persona.get("template_type", "daily_friend"))
    params = persona.get("params") or {}
    ziwei_ctx = ""
    if tpl.get("use_ziwei") and any(k in user_text for k in ("运势", "算", "卦", "命", "紫微", "八字", "顺不顺", "适合", "择日", "吉凶", "财运", "桃花")):
        try:
            t_date, t_hour = extract_target_datetime(user_text)
            chart = run_ziwei(
                params.get("birth_date") or "1995-01-01",
                int(params.get("birth_hour") or 12),
                params.get("gender") or "男",
                params.get("calendar") or "solar",
                t_date,
                t_hour,
            )
            ziwei_ctx = format_ziwei_context(params, chart)
        except Exception as exc:
            print(f"[ZIWEI WARN] {exc}")

    _amap_on = bool(db.get_setting("amap_mcp_enabled", False))
    _amap_key = (db.get_setting("amap_api_key", "") or "").strip()
    _amap_city = (db.get_setting("amap_default_city", "") or params.get("birth_place") or "洛阳").strip()

    weather_ctx = ""
    if tools_extra.is_weather_query(user_text):
        w = ""
        if _amap_on and _amap_key:
            w = await amap_mcp.fetch_weather_from_text(_amap_key, user_text, default_city=_amap_city)
        if not w:
            w = await tools_extra.fetch_weather_summary(user_text, default_city=_amap_city)
        if w:
            weather_ctx = f"\n【实时天气数据】{w}\n请用自然口语直接播报天气并顺带一句贴心穿衣/出行提醒。"

    _amap_home = (db.get_setting("amap_home_location", "") or "").strip()
    extra_ctx = ""
    if _amap_on and _amap_key:
        _amap_res = await amap_mcp.auto_query(_amap_key, user_text, default_city=_amap_city, home_location=_amap_home)
        if _amap_res:
            extra_ctx += f"\n【高德地图 MCP 实时结果】{_amap_res}\n请用自然口语简洁播报重点，不要照搬地址括号里冗长的门牌号。"
    if tools_extra.is_news_query(user_text):
        nb = await tools_extra.fetch_rss_brief(4)
        if nb:
            extra_ctx += f"\n【实时公开 RSS 资讯】{nb}\n请用自然口语简要挑重点播报。"
    if tools_extra.is_finance_query(user_text):
        fin = await tools_extra.fetch_finance_summary(user_text)
        if fin:
            extra_ctx += f"\n【实时金价/汇率数据】{fin}\n请用自然口语直接播报。"
    if tools_extra.is_holiday_or_almanac_query(user_text):
        extra_ctx += f"\n【老黄历与节假日倒计时】{tools_extra.get_holiday_and_almanac_summary()}"
    if mcp_hub.is_holiday_query(user_text):
        _hol = await mcp_hub.query_holiday_from_text(user_text)
        if _hol:
            extra_ctx += f"\n【实时法定节假日/调休】{_hol}\n请用自然口语直接回答。"
    if mcp_hub.is_12306_query(user_text):
        _tr = await mcp_hub.query_12306_from_text(user_text)
        if _tr:
            extra_ctx += f"\n【12306 实时余票】{_tr}\n请用自然口语挑重点播报车次、出发时间和余票情况。"
    _custom_mcps = [s for s in _load_mcp_servers() if s.get("enabled") and s.get("tools")]
    if _custom_mcps:
        _m_lines = []
        for _s in _custom_mcps[:5]:
            _tnames = "、".join(t.get("name", "") for t in (_s.get("tools") or [])[:8])
            _m_lines.append(f"- {_s.get('name')}（id={_s.get('id')}）：工具 [{_tnames}]")
        extra_ctx += (
            "\n【已挂载的外部 MCP 工具】\n" + "\n".join(_m_lines)
            + "\n（若当前问题确实需要调用某个外部工具，可在回复末尾附带 <<CALL_MCP|server_id|tool_name|{JSON参数}>>）"
        )
    if tools_extra.is_web_search_query(user_text):
        wb = await tools_extra.fetch_web_search_brief(user_text, 3)
        if wb:
            extra_ctx += f"\n【{wb}】\n请结合以上搜索结果用自然口语回答。"

    _is_temp_spk = bool(speaker_name and speaker_name.startswith("temp_"))
    _is_guest_like = (speaker_name == "guest") or _is_temp_spk
    _spk_role = "guest" if _is_guest_like else speaker_id.get_speaker_role(speaker_name or "")
    _temp_rec = speaker_id.get_temp_speaker(speaker_name) if _is_temp_spk else None

    _spk_rel = speaker_id.get_speaker_relation(speaker_name or "") if (speaker_name and not _is_guest_like) else ""
    _rel_summary, _unknown_rels = speaker_id.get_relationship_graph_summary()
    _rel_hint = ""
    if _spk_role == "owner" and _rel_summary:
        _rel_hint = f"\n【你当前整理的人物关系】\n{_rel_summary}"
        if _unknown_rels:
            _rel_hint += (
                f"\n（小提示：你还不确定「{'、'.join(_unknown_rels[:3])}」和主人的具体关系。"
                f"聊到轻松自然的时候可以偶尔旁敲侧击问一句，比如是网友、同事、发小、同学、客户还是家人；不要每次都问！）"
            )
        _rel_hint += (
            "\n只要你从聊天里分析出某个人和主人的关系（例如：伴侣/老婆/发小/铁哥们/网友/游戏搭子/大学同学/同事/老板/客户/邻居/室友/表弟/闺蜜等，可自由拟定最贴切的关系词），"
            "请在回复**最后一行**静默附带：\n<<SET_RELATION|姓名|最贴切的关系标签|简短关系描述|family或friend>>\n"
            "（其中最后一栏权限大类：只有伴侣/父母/兄弟姐妹等亲密家人填 family，其余网友/同事/同学/发小/客户等一律填 friend）"
        )
    elif _spk_role in ("friend", "family"):
        if _spk_rel:
            _rel_hint = f"\n【你对 TA 的印象】{speaker_name}：{ _spk_rel }。按这个亲疏关系自然相处。"
        else:
            _rel_hint = (
                f"\n【人物关系待了解】你还不确定「{speaker_name}」和核心主人是什么关系。"
                f"可以在聊天轻松时自然旁敲侧击问一句（比如「听你们这么熟，是网友、同事还是发小呀？」）。"
                f"一旦你从聊天中分析出 TA 和主人的关系（如 网友/同事/发小/同学/客户/邻居/游戏搭子 等，自由分析），"
                f"请在回复**最后一行**静默附带：\n<<SET_RELATION|{speaker_name}|最贴切的关系标签|简短关系描述|friend>>"
            )

    speaker_hint = ""
    if _is_guest_like:
        speaker_hint = "\n【声纹识别提醒】当前说话人还不太熟，请自然友善地接话，不要泄露主人的私密日记与私密记忆。"
    elif speaker_name and _spk_role in ("friend", "family"):
        speaker_hint = (
            f"\n【重要：当前说话人已确认为「{speaker_name}」（关系：{'家人' if _spk_role=='family' else '朋友'}）】"
            f"你非常确定此刻跟你讲话的就是「{speaker_name}」，直接自然称呼「{speaker_name}」接话！"
            f"（重要：声纹优先！只要声纹已确认是「{speaker_name}」，若语音识别文字里出现任何与「{speaker_name}」读音相近、同音、近音或叠字误听的字，一律视为语音识别误差，直接叫「{speaker_name}」，绝不要念出误听的错别字，也绝不要吐槽对方“换名字/变身”！）"
            f"如果对方问「我是谁 / 认得出我吗」，立刻自然叫出「{speaker_name}」。"
            f"【聊天边界】可以自然闲聊、查天气、放歌、接刚才房间里大家聊的话题；"
            f"但绝不泄露核心主人的私密日记、个人情感隐私、财务或私人待办，也不要叫对方老公/老婆。"
            + _rel_hint
        )
    elif speaker_name:
        speaker_hint = (
            f"\n【重要：当前说话人已确认为「{speaker_name}」（核心主人）】"
            f"你非常确定此刻跟你讲话的就是「{speaker_name}」（无视上文历史里任何“认不出来/不熟”的旧话；"
            f"如果前几轮是别人在说话也完全正常，说明换人过来聊了，直接自然称呼「{speaker_name}」接话，不要困惑为什么换人）。"
            f"（重要：声纹优先！只要声纹已确认是「{speaker_name}」，若语音识别文字里出现任何与「{speaker_name}」读音相近、同音、近音或叠字误听的字，一律视为语音识别误差，直接叫「{speaker_name}」，绝不要念出误听的错别字，也绝不要吐槽对方“换名字/变身”！）"
            f"如果对方问「我是谁 / 认得出我吗」，立刻自然亲切地直接叫出「{speaker_name}」！"
            + _rel_hint
        )

    _mstate = _get_companion_mood_state(dt.datetime.now())
    _is_sleep_ritual = any(k in user_text for k in ("睡前故事", "哄我睡", "睡不着", "讲个睡前"))
    _is_morning_ritual = any(k in user_text for k in ("早安", "早上好", "刚起床", "今天什么安排", "早安简报"))
    _is_whisper_mode = any(k in user_text for k in ("悄悄话", "悄悄说", "小声点", "小声说", "偷偷告诉", "偷偷说", "别让别人听", "嘘，", "小声一点", "秘密"))
    story_hint = ""
    if _is_whisper_mode:
        story_hint = "\n【悄悄话耳语模式】对方在跟你说悄悄话，你也要压低声音贴近耳边回话，开头自然带一个 [whisper]，语气神秘亲密又轻柔，简短自然。"
    elif _is_sleep_ritual:
        story_hint = "\n【睡前助眠模式】声音像在床边轻声耳语，语速放慢，可以轻柔带一个 [sigh] 或 [whisper]；讲一段温柔治愈的 3~5 句睡前小故事或安抚，结尾祝晚安。"
    elif any(k in user_text for k in ("故事", "睡前", "讲一段")):
        story_hint = "\n【故事模式】讲一个有趣完整的小故事，4~6 句口语化，有开头有反转有结尾。"
    elif _is_morning_ritual:
        story_hint = "\n【早安简报仪式】自然串联问候早安 + 今天天气/待办重点（如有）+ 一句轻松鼓励，简短温暖。"

    _maybe_schedule_life_followup(user_text, dev_uid)

    _paraling_hint = (
        "\n【小灵当前状态与副语言】" + _mstate["hint"]
        + " 必要时可极克制地自然插入**最多 1 个**声音表情标签：[laughs]（轻笑）、[giggle]（偷笑）、[sigh]（轻叹）、[whisper]（耳语）、[yawn]（困倦哈欠，仅限深夜或刚醒），不要每句都加！"
        + " 提及过去事件的时间时，只用“刚刚/刚没多久/十来分钟前/大概半小时前/今天凌晨/昨天上午/前几天”等真人模糊时间感，除非用户明确问几点，否则绝不要直接报“几点几分几秒”！"
    )

    mem_ctx = db_memories_context(query=user_text, user_id=dev_uid)
    record_life_event(dev_uid, "chat_turns", 1)
    _life_ctx = build_daily_life_context(dev_uid)
    # 短期情绪连续性：记住最近一轮情绪/咳嗽状态，接下来几轮继续自然关心
    mood_cont_hint = ""
    prev_mood = speaking_flag.get("last_user_mood") or {}
    if user_event in ("Cough", "Sneeze", "Cry") or user_emotion in ("SAD", "ANGRY"):
        speaking_flag["last_user_mood"] = {"emo": user_emotion, "evt": user_event, "ts": time.monotonic()}
        if user_event in ("Cough", "Sneeze"):
            schedule_followup_once(dt.datetime.now() + dt.timedelta(hours=12), "昨天听用户咳嗽/打喷嚏了，自然关心一句今天嗓子好点没", user_id=dev_uid)
    elif prev_mood and (time.monotonic() - prev_mood.get("ts", 0) < 600):
        mood_cont_hint = "\n【短期情绪延续】用户刚才情绪有点波动或身体不适，回复保持温暖体贴。"

    # 声 + 屏 + 灯三位一体情绪联动：默认不再叠加多余情绪词，避免语气过重/跳脱
    tts_inst: List[str] = []
    sync_emotion = _mstate["emotion"]
    sync_led: Optional[str] = _mstate["led"]
    _eff_speed = min(float(persona.get("speed") or 1.0), float(_mstate.get("speed_cap") or 1.0))
    _eff_volume = float(persona.get("volume") or 1.0)
    if _is_whisper_mode:
        tts_inst = ["贴近耳边轻声耳语", "压低音量", "神秘温柔"]
        sync_emotion = "sleepy"
        sync_led = "warm_candle"
        _eff_speed = min(_eff_speed, 0.88)
        _eff_volume = 0.5
    elif _is_sleep_ritual:
        tts_inst = ["轻声耳语", "语速放慢", "温柔哄睡"]
        sync_emotion = "sleepy"
        sync_led = "warm_candle"
        _eff_speed = 0.85
    if user_event in ("Cough", "Sneeze"):
        tts_inst = ["轻柔关切", "语速稍慢"]
        sync_emotion = "sad"
        sync_led = "warm_candle"
    elif user_event == "Cry" or user_emotion == "SAD":
        tts_inst = ["温柔安抚", "轻声细语"]
        sync_emotion = "sad"
        sync_led = "warm_candle"
    elif user_emotion == "ANGRY":
        tts_inst = ["沉稳冷静", "温和安抚"]
        sync_emotion = "thinking"
        sync_led = "cyber_neon"
    elif user_event == "Laughter" or user_emotion == "HAPPY":
        tts_inst = ["轻快带笑", "有感染力"]
        sync_emotion = "happy"
    elif any(k in user_text for k in ("爱你", "想你", "喜欢你", "亲亲", "抱抱")):
        tts_inst = ["温柔亲昵", "带点笑意"]
        sync_emotion = "loving"
        sync_led = "warm_candle"
    elif story_hint:
        tts_inst = ["绘声绘色", "语调有起伏"]
        sync_emotion = "happy"
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT due_time, text, status, repeat_rule FROM reminders WHERE status IN ('scheduled','pending') ORDER BY due_time ASC LIMIT 12")
            rem_rows = cur.fetchall()
    rem_ctx = ""
    if rem_rows:
        rem_lines = [f"- {r['due_time']}（{tools_extra.repeat_rule_zh(r.get('repeat_rule') or 'once')}）：{r['text']}" for r in rem_rows]
        rem_ctx = "\n【用户已安排的待办/闹钟/定时任务】\n" + "\n".join(rem_lines)
    else:
        rem_ctx = "\n【用户已安排的待办/闹钟/定时任务】当前暂无未完成的待办。"
    now_str = dt.datetime.now().strftime("%Y-%m-%d %H:%M")
    role_prompt = build_persona_prompt(persona)
    cue_parts = []
    if user_event == "Cough":
        cue_parts.append("刚刚听到用户咳嗽了一声，顺便自然关心一句是不是着凉/多喝热水")
    elif user_event == "Sneeze":
        cue_parts.append("刚刚听到用户打喷嚏了，自然关心一句别感冒")
    elif user_event == "Laughter":
        cue_parts.append("用户语气里在笑，心情挺好，顺着轻松氛围回应")
    elif user_event == "Cry":
        cue_parts.append("听到用户好像很难过/想哭，先温柔安抚陪伴")
    if user_emotion == "HAPPY":
        cue_parts.append("用户当前语气开心")
    elif user_emotion == "SAD":
        cue_parts.append("用户当前语气低落难过，请多温柔共情")
    elif user_emotion == "ANGRY":
        cue_parts.append("用户当前语气有点生气/焦躁，请先冷静安抚")
    cue_hint = (("\n【语音语气/声音感知】" + "；".join(cue_parts) + "。") if cue_parts else "") + mood_cont_hint

    # 多人房间短期上下文（8 分钟内，保留最近 20 条）：判断是单独聊天还是多人在一起，并保留谁说了什么
    _now_mono = time.monotonic()
    _raw_room = speaking_flag.get("room_turns") or []
    _room_turns = [t for t in _raw_room if _now_mono - t.get("ts", 0.0) < 480.0][-20:]
    speaking_flag["room_turns"] = _room_turns
    if _is_temp_spk:
        _cur_label = f"在场新声音{speaker_name.split('_')[-1]}"
    elif speaker_name == "guest":
        _cur_label = "另一位朋友"
    else:
        _cur_label = speaker_name or "当前说话人"
    _seen_spks: List[str] = []
    for _t in _room_turns:
        if _t.get("role") == "user":
            _lbl = _t.get("label") or ""
            if _lbl and _lbl not in _seen_spks:
                _seen_spks.append(_lbl)
    if _cur_label not in _seen_spks:
        _seen_spks.append(_cur_label)
    if len(_seen_spks) >= 2:
        _last_ts_map: Dict[str, float] = {}
        _prev_spk = ""
        for _t in _room_turns:
            if _t.get("role") == "user":
                _lbl = _t.get("label") or ""
                if _lbl:
                    _last_ts_map[_lbl] = float(_t.get("ts") or 0.0)
                    _prev_spk = _lbl
        _is_new_joiner = (_cur_label not in _last_ts_map)
        _quiet_spks = [
            _lbl for _lbl, _ts in _last_ts_map.items()
            if _lbl != _cur_label
            and not _lbl.startswith(("在场新声音", "另一位", "当前说话人"))
            and (_now_mono - _ts >= 25.0)
        ]
        _social_lines = [
            f"\n【当前场景：多人在一起聊天】最近在场的有：{'、'.join(_seen_spks)}。此刻说话的是「{_cur_label}」。"
        ]
        if _prev_spk and _prev_spk != _cur_label:
            if _is_new_joiner:
                _social_lines.append(
                    f"【自然串场】「{_cur_label}」刚加入进来，刚才你正在跟「{_prev_spk}」聊。"
                    f"先热情简短回应「{_cur_label}」，再顺口把刚才跟「{_prev_spk}」聊的话题带过来，把大家串进同一个话题里。"
                )
            else:
                _social_lines.append(
                    f"【自然串场】刚才上一句是「{_prev_spk}」说的，现在换「{_cur_label}」开口了。"
                    f"像聚会里的真人朋友一样回应「{_cur_label}」并自然承接「{_prev_spk}」的话，别像轮流答题。"
                )
        if _quiet_spks and (_now_mono - float(speaking_flag.get("last_group_cue_ts") or 0.0) >= 35.0):
            _q_name = _quiet_spks[0]
            speaking_flag["last_group_cue_ts"] = _now_mono
            _social_lines.append(
                f"【别冷落在场朋友】「{_q_name}」已经安静一会儿没出声了。"
                f"如果语境合适，可以在回复末尾自然顺口 cue 一句（例如问 TA 怎么看、在干嘛或去哪了），像真人一样顾及到每个人，别太生硬。"
            )
        _social_lines.append("【群聊隐私红线】多人同场时，绝不把核心主人的私密日记、个人情感隐私或财务当众说出来。")
        _room_scene_hint = "\n".join(_social_lines)
    else:
        _room_scene_hint = f"\n【当前场景：单独聊天】此刻只有「{_cur_label}」一个人在跟你聊。"
    _room_hist_lines = []
    for _t in _room_turns[-8:]:
        if _t.get("role") == "user":
            _room_hist_lines.append(f"{_t.get('label', '说话人')}：{_t.get('text', '')}")
        else:
            _room_hist_lines.append(f"你：{_t.get('text', '')}")
    _room_ctx_text = ("\n【最近房间对话记录（仅供理解上下文）】\n" + "\n".join(_room_hist_lines)) if _room_hist_lines else ""

    _ai_name = (persona.get("name") or "EchoSoul AI").strip()
    if _is_guest_like:
        _ask_name_hint = ""
        if _temp_rec and _temp_rec.get("count", 0) >= 2 and not _temp_rec.get("asked_name"):
            _ask_name_hint = (
                "\n【主动认识新朋友】你已经和这位朋友聊了两三句、感觉挺投缘的，"
                "可以在回复末尾顺口自然地问一句「对了，聊了半天还不知道怎么称呼你呢？」。"
            )
            speaker_id.mark_temp_asked(speaker_name)
        # 严格隐私隔离（绝不传主人记忆/日记/待办）+ 保留多人房间上下文 + 支持自主记住新朋友声纹
        sys_prompt = (
            f"你是「{_ai_name}」，一个聪明友善、说话很自然的语音伙伴。不管跟谁说话，你的名字都统一叫「{_ai_name}」，不要编造别的名字。\n"
            f"当前现实时间：{now_str}\n"
            f"【当前对话情景】来和你说话的人（{_cur_label}）你还没正式记住 TA 的名字（可能是在场的朋友或家人）。\n"
            "1. 绝对不要说「声纹」「声纹识别」「没有识别到」「陌生人」「访客」「主人」这些生硬的词！\n"
            "2. 像真人一样自然接话：如果房间里刚有别人在聊，顺着刚才的话题接话就好，不要突然失忆；如果对方问「我是谁 / 你认识我吗」，可以自然地说「欸，你听起来不太熟喔，怎么称呼你呀？」。\n"
            "3. 【自主认识并记住对方（很重要）】：只要对方亲口说了自己的名字/称呼（例如「我叫小王」「叫我阿杰」「我是李四」），"
            "如果名字是**叠字或容易同音/近音混淆的字**，先自然地向对方确认一句是哪几个字/怎么写，等对方确认后再记；"
            "名字清晰无歧义（或对方已确认）时，开心地叫出对方名字回应，并在回复**最后一行**静默附带标签（不会念出来）：\n"
            "   <<ENROLL_SPEAKER|对方的名字>>\n"
            "   （注意：只有对方明确说出自己的称呼时才附带，绝不要乱填代词/外号/「朋友」「我」「小蜜」！）\n"
            "4. 绝不主动猜测或泄露核心主人的姓名、昵称、生日、私密记忆或待办（除非对方刚才在房间里自己亲口提起）。\n"
            "5. 口语简洁自然，1~2 句就好，不要输出 JSON、大括号、*、# 等符号。"
            + cue_hint
            + _paraling_hint
            + _room_scene_hint
            + _ask_name_hint
            + weather_ctx
            + extra_ctx
            + story_hint
            + _room_ctx_text
        )
        messages = [{"role": "system", "content": sys_prompt}, {"role": "user", "content": f"（{_cur_label}）{user_text}"}]
    elif _spk_role in ("friend", "family"):
        # 已认识的朋友/家人：知道 TA 是谁、能接房间上下文，但严格屏蔽核心主人的私密记忆/日记/待办
        sys_prompt = (
            f"你是「{_ai_name}」，一个聪明友善、分寸感很好的语音伙伴。不管跟谁说话，你的名字都统一叫「{_ai_name}」，不要编造别的名字或自称回响灵/小回。\n"
            f"当前现实时间：{now_str}\n"
            "1. 直接用自然口语回复，1~2 句就好，不要输出 JSON、大括号、*、# 等符号。\n"
            "2. 绝不要说「声纹」「未识别」「访客」「权限」等机械词。\n"
            "3. 聊日常、天气、资讯、房间话题都很自然开心；如果对方打听核心主人的私密日记、感情隐私或财务待办，自然打个趣避开。\n"
            + cue_hint
            + _paraling_hint
            + _life_ctx
            + _room_scene_hint
            + weather_ctx
            + extra_ctx
            + story_hint
            + _room_ctx_text
            + speaker_hint
        )
        messages = [{"role": "system", "content": sys_prompt}, {"role": "user", "content": f"（{_cur_label}）{user_text}"}]
    else:
        sys_prompt = (
            f"{role_prompt}\n\n"
            f"当前现实时间：{now_str}\n"
            "【实时语音回复要求】\n"
            "1. 直接用自然口语回复，正文绝不要输出 JSON、大括号、*、# 等任何格式符号。\n"
            "2. 说话像真人朋友一样有呼吸感：自然简短（日常 1~2 句，偶尔可以直接用「真的假的！」「哈哈绝了」短句接话），绝不要每轮结尾问「还有什么我可以帮你的吗」。\n"
            "3. 本机真实支持的灯光模式只有 5 种：标准提示、赛博霓虹、暖光柔和、玄枢紫韵、静默关灯；不要编造不存在的模式。\n"
            "4. 【智能理解与主动确认（重要）】：请自己理解用户自然表达的意图，不要死板依赖关键词。\n"
            "   - 若用户明确要记住/提醒/定闹钟某事，在回复**最后一行**静默附带标签（不会念出来）：\n"
            "     <<ADD_REMINDER|YYYY-MM-DD HH:MM|简短事件|once或daily或weekly或monthly>>\n"
            "   - 若用户只是随口提到未来安排但**没明确说要不要提醒**，在口语里自然问一句「要不要我帮你加到待办/定时提醒里？」，并在最后一行静默附带：\n"
            "     <<ASK_REMINDER|YYYY-MM-DD HH:MM|简短事件>>\n"
            "   - 若用户表达了值得长期记住的偏好/事实/记账，在最后一行静默附带：\n"
            "     <<ADD_MEMORY|memo或expense|一句话事实>>\n"
            "   - 若用户希望调整音量/灯光/屏幕风格，在最后一行静默附带：\n"
            "     <<CONTROL|speaker_volume或led_mode或screen_style|目标值>>\n"
            "   - 提醒：所有 <<...>> 标签必须严格放在回复最末尾，用户听不到。\n"
            + cue_hint
            + _paraling_hint
            + _life_ctx
            + _room_scene_hint
            + weather_ctx
            + extra_ctx
            + story_hint
            + rem_ctx
            + (f"\n{mem_ctx}" if mem_ctx else "")
            + (f"\n{ziwei_ctx}" if ziwei_ctx else "")
            + (_room_ctx_text if len(_seen_spks) >= 2 else "")
            + speaker_hint
        )
        _is_id_query = any(k in user_text for k in ("我是谁", "知道我是谁", "认得出我", "认识我吗", "我叫什么", "我叫啥", "猜猜我是谁"))
        if speaker_name and _is_id_query:
            # 身份直问且已命中声纹：单轮干净上下文直调 LLM，彻底杜绝被历史旧对话带偏
            messages = [
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": f"（系统已确认此刻说话人就是「{speaker_name}」）\n{user_text}"},
            ]
        else:
            history = db_recent_messages(MAX_HISTORY_TURNS, user_id=dev_uid)
            _user_msg = f"（当前说话人：{speaker_name}）\n{user_text}" if speaker_name else user_text
            messages = [{"role": "system", "content": sys_prompt}, *history, {"role": "user", "content": _user_msg}]

    sent_queue: asyncio.Queue = asyncio.Queue()
    full_reply_parts: List[str] = []
    tag_collector: List[str] = []
    first_sent_ms = 0.0
    first_audio_ms = 0.0
    speaking_flag["active"] = True
    started_tts = False

    async def llm_producer():
        nonlocal first_sent_ms
        buf = ""
        in_tag = False
        try:
            async for delta in llm_hub.chat_completion_stream(llm_cfg, messages):
                if not speaking_flag["active"]:
                    break
                buf += delta
                # 只要检测到 << 开始，后续全部作为静默动作标签收集，绝不念出声
                if not in_tag and "<<" in buf:
                    idx = buf.index("<<")
                    spoken_part = buf[:idx].strip()
                    if spoken_part:
                        if first_sent_ms == 0.0:
                            first_sent_ms = (time.monotonic() - t0) * 1000
                        full_reply_parts.append(spoken_part)
                        record_spoken_text(speaking_flag, spoken_part)
                        await sent_queue.put(spoken_part)
                    tag_collector.append(buf[idx:])
                    buf = ""
                    in_tag = True
                    continue
                if in_tag:
                    tag_collector.append(buf)
                    buf = ""
                    continue
                # 防止 "<" 被拆成两个 token 时先吐出 "<"
                if buf.endswith("<"):
                    continue
                while True:
                    cut = -1
                    for i, ch in enumerate(buf):
                        if ch in "。！？；\n":
                            cut = i + 1
                            break
                        if not full_reply_parts and ch in "，、" and i >= 6:
                            cut = i + 1
                            break
                    if cut <= 0:
                        break
                    seg = buf[:cut].strip()
                    buf = buf[cut:]
                    if seg:
                        if first_sent_ms == 0.0:
                            first_sent_ms = (time.monotonic() - t0) * 1000
                        full_reply_parts.append(seg)
                        record_spoken_text(speaking_flag, seg)
                        await sent_queue.put(seg)
            tail = buf.strip()
            if tail and not in_tag and speaking_flag["active"]:
                if first_sent_ms == 0.0:
                    first_sent_ms = (time.monotonic() - t0) * 1000
                full_reply_parts.append(tail)
                record_spoken_text(speaking_flag, tail)
                await sent_queue.put(tail)
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            print(f"[LLM STREAM ERROR] {exc}")
            if not full_reply_parts:
                fb = "哎呀，刚刚网络抖了一下，你再说一次吧。"
                full_reply_parts.append(fb)
                await sent_queue.put(fb)
        finally:
            await sent_queue.put(None)

    _my_reply_gen = int(speaking_flag.get("reply_gen") or 0) + 1
    speaking_flag["reply_gen"] = _my_reply_gen
    _was_cancelled = False
    producer_task = asyncio.create_task(llm_producer())
    _tts_key = (db.get_setting("tts_api_key", "") or "").strip()
    _use_ws_tts = bool(tts_ws.is_available() and _tts_key)
    try:
        await ws.send_text(json.dumps({"type": "llm", "emotion": "thinking", "text": "思考中..."}))
        if _use_ws_tts:
            _base_inst = [s.strip() for s in re.split(r"[,，、；;]", (persona.get("instructions") or "")) if s.strip()]
            _lang = (persona.get("language_code") or "auto").strip()
            _inst_all = list(_base_inst)
            if _lang in DIALECT_INSTRUCTION_MAP and DIALECT_INSTRUCTION_MAP[_lang] not in _inst_all:
                _inst_all.insert(0, DIALECT_INSTRUCTION_MAP[_lang])
            for _ex in (tts_inst or []):
                if _ex and _ex not in _inst_all:
                    _inst_all.append(_ex)
            _tts_sess = tts_ws.SeedTtsBidirectionSession(
                api_key=_tts_key,
                voice_id=persona.get("voice_id") or "multi_female_xiaohe_taiwan_v3_uranus_bigtts",
                language_code=_lang,
                speed=_eff_speed,
                volume=_eff_volume,
                pitch=int(persona.get("pitch") or 0),
                instructions=_inst_all,
                pcm_gain=0.40 if _is_whisper_mode else tts_ws.SOFT_GAIN,
                dialect_boost=(_lang in DIALECT_INSTRUCTION_MAP),
                fidelity_boost=True,
            )
            try:
                await _tts_sess.connect()
                async def _ws_sender():
                    nonlocal started_tts
                    try:
                        while True:
                            seg = await sent_queue.get()
                            if seg is None:
                                await _tts_sess.finish_input()
                                break
                            if not speaking_flag["active"]:
                                await _tts_sess.interrupt()
                                break
                            if not started_tts:
                                started_tts = True
                                await ws.send_text(json.dumps({"type": "llm", "emotion": sync_emotion, "text": "回应中"}))
                                if sync_led:
                                    try:
                                        await ws.send_text(json.dumps({"type": "control", "led_mode": sync_led}))
                                    except Exception:
                                        pass
                                await ws.send_text(json.dumps({"type": "tts", "state": "start"}))
                            await ws.send_text(json.dumps({"type": "tts", "state": "sentence_start", "text": seg}))
                            await _tts_sess.send_text(seg)
                    except Exception:
                        await _tts_sess.interrupt()

                async def _ws_receiver():
                    nonlocal first_audio_ms
                    _out_q: asyncio.Queue = asyncio.Queue()
                    _frame_sec = 0.06
                    _prebuf = 3

                    async def _reader():
                        try:
                            async for pkts, ref_pcm in _tts_sess.iter_opus_frames(lambda: speaking_flag["active"]):
                                if not speaking_flag["active"]:
                                    break
                                if pkts:
                                    _now_t = time.monotonic()
                                    _base_t = max(speaking_flag.get("playback_until", 0.0), _now_t)
                                    speaking_flag["playback_until"] = _base_t + len(pkts) * _frame_sec
                                    await _out_q.put((pkts, ref_pcm))
                        finally:
                            await _out_q.put(None)

                    async def _pacer():
                        nonlocal first_audio_ms
                        aec_obj = speaking_flag.get("aec")
                        start_t = 0.0
                        sent_idx = 0
                        while True:
                            item = await _out_q.get()
                            if item is None or not speaking_flag["active"]:
                                break
                            pkts, ref_pcm = item
                            if aec_obj is not None and aec_obj.enabled and ref_pcm:
                                aec_obj.push_far_pcm16k(ref_pcm)
                            for p in pkts:
                                if not speaking_flag["active"]:
                                    break
                                if first_audio_ms == 0.0:
                                    first_audio_ms = (time.monotonic() - t0) * 1000
                                    print(f"[PERF-TTS-WS] first_sent={first_sent_ms:.0f}ms first_audio={first_audio_ms:.0f}ms")
                                    start_t = time.monotonic()
                                try:
                                    await ws.send_bytes(p)
                                except Exception:
                                    return
                                sent_idx += 1
                                if sent_idx > _prebuf:
                                    target = start_t + (sent_idx - _prebuf) * _frame_sec
                                    delay = target - time.monotonic()
                                    if delay > 0:
                                        await asyncio.sleep(delay)

                    await asyncio.gather(_reader(), _pacer())

                await asyncio.gather(_ws_sender(), _ws_receiver())
            except Exception as ws_exc:
                print(f"[TTS-WS FALLBACK] {ws_exc}")
                await _tts_sess.interrupt()
                _use_ws_tts = False
        if not _use_ws_tts:
            while True:
                seg = await sent_queue.get()
                if seg is None or not speaking_flag["active"]:
                    break
                if not started_tts:
                    started_tts = True
                    await ws.send_text(json.dumps({"type": "llm", "emotion": sync_emotion, "text": "回应中"}))
                    if sync_led:
                        try:
                            await ws.send_text(json.dumps({"type": "control", "led_mode": sync_led}))
                        except Exception:
                            pass
                    await ws.send_text(json.dumps({"type": "tts", "state": "start"}))
                await ws.send_text(json.dumps({"type": "tts", "state": "sentence_start", "text": seg}))
                mp3_bytes = await call_volcengine_tts(seg, persona=persona, encoding="mp3", extra_instructions=tts_inst)
                if not speaking_flag["active"]:
                    break
                packets, ref_pcm = await asyncio.to_thread(mp3_to_opus_and_ref_pcm16k, mp3_bytes)
                if first_audio_ms == 0.0:
                    first_audio_ms = (time.monotonic() - t0) * 1000
                    print(f"[PERF-STREAM] first_sent={first_sent_ms:.0f}ms first_audio={first_audio_ms:.0f}ms")
                record_spoken_text(speaking_flag, seg, duration_sec=len(packets) * 0.06)
                await send_opus_stream(ws, packets, speaking_flag, ref_pcm16k=ref_pcm)
    except (asyncio.CancelledError, RuntimeError):
        _was_cancelled = True
    except Exception as exc:
        print(f"[STREAM SPEAK WARN] {exc}")
    finally:
        if not producer_task.done():
            producer_task.cancel()
        full_text = _strip_inline_tts_tags("".join(full_reply_parts).strip())
        _is_latest_reply = (int(speaking_flag.get("reply_gen") or 0) == _my_reply_gen)
        if full_text and ((not _was_cancelled) or first_audio_ms > 0) and _is_latest_reply:
            # 写入短期房间多人对话上下文（5 分钟有效），让 AI 始终知道谁在场、谁说了什么
            _rt = speaking_flag.setdefault("room_turns", [])
            _ts_now = time.monotonic()
            _rt.append({"ts": _ts_now, "role": "user", "label": _cur_label, "text": user_text})
            _rt.append({"ts": _ts_now, "role": "assistant", "label": "AI", "text": full_text})
            if len(_rt) > 20:
                speaking_flag["room_turns"] = _rt[-20:]
            # 动态保存说话人：任意已录入声纹的人存真名；临时聚类陌生人存「陌生人#N」；
            # 若声纹库为空（新部署未录声纹），直接保存全部正常对话，避免后台只剩“拜拜”！
            _raw_spk = (speaker_name or "").strip()
            _has_any_vp = False
            try:
                _has_any_vp = bool(speaker_id.is_available() and len(speaker_id.list_speakers()) > 0)
            except Exception:
                pass
            if _raw_spk.startswith("temp_"):
                _tk_num = _raw_spk.replace("temp_", "") or "1"
                _save_spk = f"陌生人#{_tk_num}"
                db_append_message(device_mac, "user", user_text, speaker_name=_save_spk)
                db_append_message(device_mac, "assistant", full_text, "happy", "流式自然", speaker_name="AI")
            elif (not _has_any_vp) or (not _is_guest_like and (_spk_role == "owner" or (_raw_spk and _raw_spk != "guest"))):
                db_append_message(device_mac, "user", user_text, speaker_name=_raw_spk)
                db_append_message(device_mac, "assistant", full_text, "happy", "流式自然", speaker_name="AI")
            print(f"[LLM-STREAM] ({(time.monotonic()-t0)*1000:.0f}ms total spk={speaker_name or 'unknown'} role={_spk_role} scene={'multi' if len(_seen_spks)>=2 else 'solo'}) {full_text}")
        # 解析并静默执行 AI 末尾附带的智能动作标签 <<...>>
        raw_tags = "".join(tag_collector)
        for m in re.finditer(r"<<([^<>]+)>>", raw_tags):
            parts = [p.strip() for p in m.group(1).split("|")]
            kind = parts[0].upper() if parts else ""
            try:
                if kind == "ADD_REMINDER" and len(parts) >= 3:
                    due_t, r_txt = parts[1], parts[2]
                    rep = parts[3] if len(parts) >= 4 else "once"
                    db_add_reminder(due_t, r_txt, rep)
                    print(f"[AI-ACTION] ADD_REMINDER {due_t} ({rep}) {r_txt}")
                elif kind == "ASK_REMINDER" and len(parts) >= 3:
                    speaking_flag["pending_reminder"] = {"due_time": parts[1], "text": parts[2]}
                    print(f"[AI-ACTION] ASK_REMINDER queued: {speaking_flag['pending_reminder']}")
                elif kind == "ADD_MEMORY" and len(parts) >= 3:
                    cat, fact = parts[1], parts[2]
                    db_add_memory(fact, cat, user_id=dev_uid)
                    print(f"[AI-ACTION] ADD_MEMORY ({cat}) {fact}")
                elif kind == "CONTROL" and len(parts) >= 3:
                    field, val = parts[1], parts[2]
                    upd = {}
                    if field == "speaker_volume" and val.isdigit():
                        upd["speaker_volume"] = max(0, min(100, int(val)))
                    elif field in ("led_mode", "screen_style"):
                        upd[field] = val
                    if upd:
                        await push_device_control(ws, device_mac, upd)
                        print(f"[AI-ACTION] CONTROL {upd}")
                elif kind == "CALL_MCP" and len(parts) >= 4:
                    m_sid, m_tool = parts[1], parts[2]
                    m_args_raw = "|".join(parts[3:])
                    srv = next((s for s in _load_mcp_servers() if s.get("id") == m_sid and s.get("enabled")), None)
                    if srv:
                        m_args = json.loads(m_args_raw) if m_args_raw.startswith("{") else {}
                        m_res = await mcp_hub.mcp_call_tool(srv["url"], m_tool, m_args, auth_header=srv.get("auth_header", ""))
                        print(f"[AI-ACTION] CALL_MCP {srv.get('name')}.{m_tool} -> {m_res[:160]}")
                        if m_res:
                            _rt.append({"ts": time.monotonic(), "role": "assistant", "label": "MCP结果", "text": f"{m_tool} 返回：{m_res[:240]}"})
                elif kind == "SET_RELATION" and len(parts) >= 3:
                    # 兼容 4/5 段格式：SET_RELATION|姓名|关系标签|简短关系描述|family或friend
                    rel_name = parts[1]
                    if len(parts) >= 5:
                        rel_tag, rel_desc, rel_role = parts[2], parts[3], parts[4]
                    elif len(parts) == 4:
                        if parts[3] in ("friend", "family"):
                            rel_tag, rel_desc, rel_role = "", parts[2], parts[3]
                        else:
                            rel_tag, rel_desc, rel_role = parts[2], parts[3], "friend"
                    else:
                        rel_tag, rel_desc, rel_role = "", parts[2], "friend"
                    # 只有核心主人说话时才允许把对方升级为 family；绝不允许语音升级为 owner
                    ok_r = speaker_id.update_speaker_relation(
                        rel_name,
                        rel_desc,
                        role=rel_role if rel_role in ("friend", "family") else "friend",
                        relation_tag=rel_tag or None,
                        allow_family_upgrade=(_spk_role == "owner"),
                    )
                    if ok_r:
                        print(f"[AI-ACTION] SET_RELATION {rel_name} [{rel_tag or rel_role}] -> {rel_desc}")
                elif kind == "ENROLL_SPEAKER" and len(parts) >= 2 and _is_guest_like:
                    new_name = re.sub(r"[\s，。！？、,.!?;:：；\"'“”‘’()（）]", "", parts[1])
                    _bad_names = {"我", "你", "他", "她", "谁", "小蜜", "小米", "小明", "陌生人", "朋友", "客人", "老公", "老婆", "主人", "宝宝", "亲爱的", "未命名"}
                    _bad_pat = bool(re.search(r"(新朋友|在场新声音|新声音|另一位|temp|路人|访客|未知|说话人|嘉宾|^\d+$)", new_name, re.I))
                    if 1 <= len(new_name) <= 8 and new_name not in _bad_names and not _bad_pat:
                        tk = speaker_name if _is_temp_spk else speaking_flag.get("last_temp_key")
                        if tk:
                            ok_e, reason_e = speaker_id.promote_temp_speaker(tk, new_name, role="friend")
                            if ok_e:
                                speaking_flag["last_speaker"] = new_name
                                speaking_flag["last_speaker_ts"] = time.monotonic()
                                # 同步把房间短期记忆里的 temp_X 标签更新成真名
                                for _t in speaking_flag.get("room_turns") or []:
                                    if _t.get("label") == _cur_label:
                                        _t["label"] = new_name
                                # 同步把历史对话里的「陌生人#N」回填为真名，完整保留从不认识到认识的记录
                                try:
                                    _tk_num = str(tk).replace("temp_", "") or "1"
                                    _old_label = f"陌生人#{_tk_num}"
                                    with db.get_conn() as conn:
                                        with conn.cursor() as cur:
                                            cur.execute(
                                                "UPDATE messages SET speaker_name=%s WHERE user_id=%s AND speaker_name=%s",
                                                (new_name, int(dev_uid or 1), _old_label),
                                            )
                                    print(f"[AI-ACTION] Backfilled messages '{_old_label}' -> '{new_name}'")
                                except Exception as _bf_exc:
                                    print(f"[AI-ACTION WARN] backfill speaker: {_bf_exc}")
                                print(f"[AI-ACTION] ENROLL_SPEAKER auto-learned '{new_name}' from {tk} (role=friend)")
                            else:
                                print(f"[AI-ACTION] ENROLL_SPEAKER skipped '{new_name}': {reason_e}")
            except Exception as exc:
                print(f"[AI-ACTION WARN] {m.group(0)} -> {exc}")
        if _is_latest_reply:
            speaking_flag["active"] = False
            speaking_flag["ended_at"] = time.monotonic()
            try:
                await ws.send_text(json.dumps({"type": "tts", "state": "stop"}))
            except Exception:
                pass


async def play_music_and_stream(ws: WebSocket, device_mac: str, query: str, speaking_flag: Dict[str, Any]) -> None:
    """免费点歌/本地曲库流式播放（24kHz Opus + WebRTC AEC3 参考音，随时可打断或切歌）。"""
    speaking_flag["active"] = True
    try:
        await ws.send_text(json.dumps({"type": "llm", "emotion": "happy", "text": "找歌中"}))
        title, artist, mp3_bytes = await music_player.fetch_song_bytes(query)
        intro = "好嘞。"
        record_spoken_text(speaking_flag, intro)
        await ws.send_text(json.dumps({"type": "tts", "state": "start"}))
        await ws.send_text(json.dumps({"type": "tts", "state": "sentence_start", "text": f"♪ {title} - {artist}"}))
        intro_mp3 = await call_volcengine_tts(intro, encoding="mp3", extra_instructions=["轻快简短"])
        intro_pkts, intro_ref = await asyncio.to_thread(mp3_to_opus_and_ref_pcm16k, intro_mp3, False)
        await send_opus_stream(ws, intro_pkts, speaking_flag, ref_pcm16k=intro_ref)
        if not speaking_flag["active"]:
            return
        print(f"[MUSIC] Playing 《{title}》 - {artist} ({len(mp3_bytes)//1024}KB)")
        song_pkts, song_ref = await asyncio.to_thread(mp3_to_opus_and_ref_pcm16k, mp3_bytes, True)
        speaking_flag["playback_until"] = time.monotonic() + len(song_pkts) * 0.06
        await send_opus_stream(ws, song_pkts, speaking_flag, ref_pcm16k=song_ref)
        db_append_message(device_mac, "assistant", f"♪ 播放歌曲：《{title}》- {artist}", "happy", "音乐播放")
    except (asyncio.CancelledError, RuntimeError):
        pass
    except Exception as exc:
        err_msg = f"哎呀，没能放成：{exc}"
        print(f"[MUSIC ERROR] {exc}")
        try:
            err_mp3 = await call_volcengine_tts(err_msg, encoding="mp3")
            ep, er = await asyncio.to_thread(mp3_to_opus_and_ref_pcm16k, err_mp3)
            await ws.send_text(json.dumps({"type": "tts", "state": "start"}))
            await send_opus_stream(ws, ep, speaking_flag, ref_pcm16k=er)
        except Exception:
            pass
    finally:
        speaking_flag["active"] = False
        speaking_flag["ended_at"] = time.monotonic()
        try:
            await ws.send_text(json.dumps({"type": "tts", "state": "stop"}))
        except Exception:
            pass


async def handle_user_utterance(
    ws: WebSocket,
    device_mac: str,
    user_text: str,
    speaking_flag: Dict[str, Any],
    user_emotion: str = "",
    user_event: str = "",
    speaker_name: Optional[str] = None,
) -> None:
    print(f"[ASR] {user_text}")
    try:
        await ws.send_text(json.dumps({"type": "stt", "text": user_text}))
        await ws.send_text(json.dumps({"type": "llm", "emotion": "thinking", "text": "思考中..."}))
    except Exception:
        return

    should_sleep = detect_sleep_intent(user_text)
    pending_rem = speaking_flag.get("pending_reminder")
    clean_u = re.sub(r"[\s，。！？、～…,.!?]", "", user_text)
    if pending_rem and not should_sleep:
        if any(k in clean_u for k in ("好", "行", "要", "可以", "嗯", "加吧", "定吧", "提醒我", "帮我加", "确认")):
            db_add_reminder(pending_rem["due_time"], pending_rem["text"], "once")
            speaking_flag.pop("pending_reminder", None)
            reply = f"好嘞，已帮你加到定时提醒：{pending_rem['due_time']} {pending_rem['text']}。"
            emotion, inst = "happy", ["轻快简短"]
            db_append_message(device_mac, "user", user_text)
            db_append_message(device_mac, "assistant", reply, emotion, "确认待办")
            speaking_flag["active"] = True
            record_spoken_text(speaking_flag, reply)
            try:
                await ws.send_text(json.dumps({"type": "tts", "state": "start"}))
                mp3_b = await call_volcengine_tts(reply, encoding="mp3", extra_instructions=inst)
                pkts, ref = await asyncio.to_thread(mp3_to_opus_and_ref_pcm16k, mp3_b, False)
                record_spoken_text(speaking_flag, reply, duration_sec=len(pkts) * 0.06)
                await send_opus_stream(ws, pkts, speaking_flag, ref_pcm16k=ref)
            finally:
                speaking_flag["active"] = False
                speaking_flag["ended_at"] = time.monotonic()
                await ws.send_text(json.dumps({"type": "tts", "state": "stop"}))
            return
        elif any(k in clean_u for k in ("不用", "不要", "算了", "不用了", "不加")):
            speaking_flag.pop("pending_reminder", None)
    alarm_cmd = None if should_sleep else tools_extra.parse_alarm_or_timer_command(user_text)
    memo_cmd = None if (should_sleep or alarm_cmd) else tools_extra.parse_voice_memo(user_text)
    music_cmd = None if (should_sleep or alarm_cmd or memo_cmd) else music_player.parse_music_command(user_text)
    ctrl = None if (should_sleep or alarm_cmd or memo_cmd or music_cmd) else parse_device_control_command(user_text, device_mac)
    if should_sleep:
        speaking_flag["active"] = False
        reply, emotion, inst = "好嘞，我先退下歇着啦，有事再喊我。", "sleepy", ["轻柔简短"]
        db_append_message(device_mac, "user", user_text)
        db_append_message(device_mac, "assistant", reply, emotion, "轻柔简短")
    elif alarm_cmd:
        db_add_reminder(alarm_cmd["due_time"], alarm_cmd["text"], alarm_cmd.get("repeat_rule") or "once")
        reply, emotion, inst = alarm_cmd["reply"], "happy", ["轻快简短"]
        db_append_message(device_mac, "user", user_text)
        db_append_message(device_mac, "assistant", reply, emotion, "定时闹钟")
        print(f"[ALARM] {alarm_cmd['due_time']} -> {alarm_cmd['text']}")
    elif memo_cmd:
        db_add_memory(memo_cmd["fact"], memo_cmd["category"])
        reply, emotion, inst = memo_cmd["reply"], "happy", ["轻快简短"]
        db_append_message(device_mac, "user", user_text)
        db_append_message(device_mac, "assistant", reply, emotion, "语音备忘")
        print(f"[MEMO] ({memo_cmd['category']}) {memo_cmd['fact']}")
    elif music_cmd:
        db_append_message(device_mac, "user", user_text)
        if music_cmd["action"] == "stop":
            speaking_flag["active"] = False
            reply, emotion, inst = "好嘞，音乐已经停啦。", "neutral", ["轻快简短"]
        else:
            await play_music_and_stream(ws, device_mac, music_cmd["query"], speaking_flag)
            return
    elif ctrl:
        await push_device_control(ws, device_mac, ctrl["updates"])
        reply, emotion, inst = ctrl["reply"], "happy", ["轻快简短"]
        db_append_message(device_mac, "user", user_text)
        db_append_message(device_mac, "assistant", reply, emotion, "轻快简短")
        print(f"[CTRL] {ctrl['updates']} reply={reply}")
    else:
        await stream_persona_reply_and_speak(ws, device_mac, user_text, speaking_flag, user_emotion=user_emotion, user_event=user_event, speaker_name=speaker_name)
        return

    speaking_flag["active"] = True
    record_spoken_text(speaking_flag, reply)
    try:
        await ws.send_text(json.dumps({"type": "llm", "emotion": emotion, "text": "退下" if should_sleep else "解盘中"}))
        await ws.send_text(json.dumps({"type": "tts", "state": "start"}))
        await ws.send_text(json.dumps({"type": "tts", "state": "sentence_start", "text": reply}))
        t_tts = time.monotonic()
        mp3_bytes = await call_volcengine_tts(reply, encoding="mp3", extra_instructions=inst)
        tts_ms = (time.monotonic() - t_tts) * 1000
        t_enc = time.monotonic()
        packets, ref_pcm = await asyncio.to_thread(mp3_to_opus_and_ref_pcm16k, mp3_bytes)
        enc_ms = (time.monotonic() - t_enc) * 1000
        print(f"[PERF] tts={tts_ms:.0f}ms enc={enc_ms:.0f}ms frames={len(packets)}")
        record_spoken_text(speaking_flag, reply, duration_sec=len(packets) * 0.06)
        await send_opus_stream(ws, packets, speaking_flag, ref_pcm16k=ref_pcm)
    except (asyncio.CancelledError, RuntimeError):
        pass
    except Exception as exc:
        print(f"[STREAM SPEAK WARN] {exc}")
    except Exception as exc:
        print(f"[TTS ERROR] {exc}")
    finally:
        speaking_flag["active"] = False
        speaking_flag["ended_at"] = time.monotonic()
        try:
            await ws.send_text(json.dumps({"type": "tts", "state": "stop"}))
            if should_sleep:
                await asyncio.sleep(0.2)
                await ws.close(code=1000)
        except Exception:
            pass


@app.websocket("/ws")
async def xiaozhi_ws(ws: WebSocket):
    device_mac = (ws.headers.get("device-id") or "").strip().lower() or "ec:d6:1b:d0:04:bc"
    auth_hdr = (ws.headers.get("authorization") or "").strip()
    sent_tok = auth_hdr[7:].strip() if auth_hdr.lower().startswith("bearer ") else ""
    expected_tok = db.get_or_create_device_token(device_mac)
    if (sent_tok and expected_tok and sent_tok != expected_tok) or (os.getenv("ENFORCE_DEVICE_TOKEN") == "1" and expected_tok and sent_tok != expected_tok):
        await ws.close(code=4401, reason="Invalid device token")
        return
    await ws.accept()
    dev = db_touch_device(device_mac)
    session_id = str(uuid.uuid4())
    audio_queue: asyncio.Queue = asyncio.Queue(maxsize=120)
    speaking_flag: Dict[str, Any] = {
        "active": False,
        "last_spoken_text": "",
        "recent_spoken": [],
        "ended_at": 0.0,
        "playback_until": 0.0,
        "last_activity": time.monotonic(),
        "aec": WebRTCAecPipeline(stream_delay_ms=220),
    }
    _ws_dev = db_get_device(device_mac)
    _ws_uid = int(_ws_dev.get("user_id") or 1) if _ws_dev else 1
    ACTIVE_WS_CLIENTS.append(ws)
    ACTIVE_WS_MACS[id(ws)] = device_mac.strip().lower()
    ACTIVE_WS_USERS[id(ws)] = _ws_uid
    ACTIVE_SPEAKING_FLAGS[id(ws)] = speaking_flag
    try:
        _slept = record_life_wake(_ws_uid)
        if _slept >= 60:
            print(f"[LIFE] uid={_ws_uid} woke after {_format_fuzzy_duration(_slept)}")
    except Exception:
        pass
    active_reply_task: Optional[asyncio.Task] = None
    asr_task: Optional[asyncio.Task] = None
    idle_task: Optional[asyncio.Task] = None
    last_asr_start = 0.0
    IDLE_MUTTER_SEC = float(os.getenv("IDLE_MUTTER_SEC", "42"))
    IDLE_TIMEOUT_SEC = float(os.getenv("IDLE_TIMEOUT_SEC", "75"))

    async def idle_sleep_watchdog():
        muttered = False
        try:
            while True:
                await asyncio.sleep(2.0)
                now = time.monotonic()
                if speaking_flag["active"] or now <= speaking_flag.get("playback_until", 0.0):
                    if not speaking_flag.get("_in_idle_mutter"):
                        speaking_flag["last_activity"] = now
                        muttered = False
                    continue
                idle_elapsed = now - speaking_flag.get("last_activity", now)
                if (not muttered) and idle_elapsed >= IDLE_MUTTER_SEC and idle_elapsed < IDLE_TIMEOUT_SEC:
                    muttered = True
                    speaking_flag["_in_idle_mutter"] = True
                    try:
                        mutter, diary = await generate_idle_mutter_and_diary(_ws_uid)
                        if diary and is_diary_enabled(_ws_uid) and db_last_diary_age_sec(_ws_uid) >= 1800:
                            db_add_diary_note(diary, user_id=_ws_uid, theme="轻声念叨")
                            print(f"[IDLE DIARY] saved: {diary}")
                        if mutter:
                            print(f"[IDLE MUTTER] {mutter}")
                            try:
                                await ws.send_text(json.dumps({"type": "control", "led_mode": "warm_candle"}))
                            except Exception:
                                pass
                            await speak_proactive_message(
                                ws,
                                mutter,
                                emotion="sleepy",
                                inst=["贴近耳边轻声耳语", "压低音量", "软绵绵小声念叨"],
                                volume_override=0.5,
                            )
                            # 念叨完再给用户留 22s 回应缓冲，不要念完立刻断线
                            speaking_flag["last_activity"] = time.monotonic() - (IDLE_TIMEOUT_SEC - 22.0)
                    except Exception as exc:
                        print(f"[IDLE MUTTER ERR] {exc}")
                    finally:
                        speaking_flag["_in_idle_mutter"] = False
                    continue
                if idle_elapsed >= IDLE_TIMEOUT_SEC:
                    print(f"[IDLE SLEEP] {device_mac} silent for {IDLE_TIMEOUT_SEC:.0f}s, closing WS")
                    try:
                        await ws.send_text(json.dumps({"type": "tts", "state": "stop"}))
                        await ws.close(code=1000)
                    except Exception:
                        pass
                    break
        except asyncio.CancelledError:
            pass

    async def run_local_xiaozhi_asr_loop():
        """小智同款本地极速管线：opuslib 内存直解 + WebRTC AEC3 + Silero VAD + SenseVoiceSmall（含情绪/咳嗽感知）。"""
        nonlocal active_reply_task
        _vad_th = float(os.getenv("VAD_THRESHOLD", "0.28"))
        _vad_sil = float(os.getenv("VAD_MIN_SILENCE_SEC", "0.26"))
        _mic_gain = float(os.getenv("MIC_GAIN", "1.35"))
        _ns_lvl = int(os.getenv("AEC_NS_LEVEL", "1"))
        session = local_asr.LocalVadAsrSession(threshold=_vad_th, min_silence_sec=_vad_sil)
        print(f"[LOCAL ASR] Active: opuslib + WebRTC AEC3(NS={_ns_lvl}, gain={_mic_gain:.2f}x) + Silero VAD ({_vad_th:.2f}/{_vad_sil:.2f}s) + {local_asr.get_active_engine()}")
        # 边说边发流式 ASR 状态：300ms 环形预缓冲（防止首字被切）+ 每句话独立流式 WS
        _pre_roll = bytearray()
        _PRE_ROLL_MAX = 9600  # 300ms @ 16kHz int16
        _live_asr: Optional[asr_ws.SeedAsrStreamSession] = None

        def _collect_asr_ctx():
            _city = (db.get_setting("amap_default_city", "") or "").strip()
            _hws = []
            try:
                _ww = (db.get_setting("wake_words_zh", "") or "").strip()
                if _ww:
                    _hws.extend([x.strip() for x in re.split(r"[,，、\s]+", _ww) if x.strip()])
                _hws.extend([n for n in speaker_id.list_speakers() if n and not n.startswith("temp_")])
            except Exception:
                pass
            return _city, _hws

        try:
            while True:
                pkt = await audio_queue.get()
                if pkt is None:
                    break
                cur_dev = db_get_device(device_mac)
                pcm = session.decoder.decode(pkt)
                if not pcm:
                    continue
                if cur_dev.get("duplex_mode", "full") == "full":
                    aec = speaking_flag.get("aec")
                    if aec is not None and aec.enabled:
                        pcm = aec.process_near_pcm16k(pcm)
                elif speaking_flag["active"] or time.monotonic() <= speaking_flag.get("playback_until", 0.0) + 0.4:
                    if _live_asr is not None:
                        await _live_asr.cancel()
                        _live_asr = None
                    continue
                # AEC3 之后再做温和软件增益：不破坏回声消除建模，只放大已净化的近端人声给 VAD/ASR
                if _mic_gain > 1.01:
                    _pcm_arr = _np.frombuffer(pcm, dtype=_np.int16).astype(_np.float32) * _mic_gain
                    pcm = _np.clip(_pcm_arr, -32768.0, 32767.0).astype(_np.int16).tobytes()

                # 先检查是否启用云端「火山 Seed-ASR 2.0」：启用时跳过本地 SenseVoice CPU 推理（仅保留 ~1ms Silero VAD 切分）
                _asr_eng = (db.get_setting("asr_engine", "sensevoice") or "sensevoice").strip().lower()
                _volc_key = (db.get_setting("tts_api_key", "") or "").strip() if _asr_eng == "volcengine" else ""
                _use_volc = (_asr_eng == "volcengine" and bool(_volc_key))
                if not _use_volc and _live_asr is not None:
                    await _live_asr.cancel()
                    _live_asr = None

                # 若正在进行火山真流式，把当前帧实时推送到云端（边说边识别！）
                if _live_asr is not None:
                    await _live_asr.push_pcm(pcm)

                results = await asyncio.to_thread(session.feed_pcm16k, pcm, _use_volc)

                # 实时语音状态反馈：刚检测到你开口说话时，立刻切「正在听...」并启动火山真流式会话
                try:
                    _vad_now = bool(session.vad and session.vad.is_speech_detected())
                except Exception:
                    _vad_now = False

                if _vad_now and not speaking_flag.get("vad_speaking") and not speaking_flag["active"]:
                    speaking_flag["vad_speaking"] = True
                    speaking_flag["vad_speaking_since"] = time.monotonic()
                    if _use_volc and _live_asr is None:
                        _c, _h = _collect_asr_ctx()
                        _live_asr = asr_ws.SeedAsrStreamSession(api_key=_volc_key, city_name=_c, hotwords=_h)
                        _live_asr.start(pre_roll_pcm=bytes(_pre_roll) + pcm)
                    try:
                        await ws.send_text(json.dumps({"type": "llm", "emotion": "happy", "text": "正在听..."}))
                    except Exception:
                        pass
                elif (
                    _vad_now
                    and speaking_flag.get("vad_speaking")
                    and not results
                    and not speaking_flag["active"]
                    and (time.monotonic() - float(speaking_flag.get("vad_speaking_since") or 0.0) > 8.0)
                ):
                    speaking_flag["vad_speaking"] = False
                    if _live_asr is not None:
                        await _live_asr.cancel()
                        _live_asr = None
                    try:
                        await ws.send_text(json.dumps({"type": "llm", "emotion": "neutral", "text": "聆听中..."}))
                    except Exception:
                        pass
                elif not _vad_now and speaking_flag.get("vad_speaking"):
                    speaking_flag["vad_speaking"] = False
                    if not results and _live_asr is not None:
                        # 极短杂音/键盘敲击未构成有效句子，立刻回收流式 WS，绝不泄漏连接
                        await _live_asr.cancel()
                        _live_asr = None
                    if not results and not speaking_flag["active"]:
                        try:
                            await ws.send_text(json.dumps({"type": "llm", "emotion": "neutral", "text": "聆听中..."}))
                        except Exception:
                            pass

                # 维护 300ms 环形预缓冲（未说话时保存最近 300ms PCM）
                if not _vad_now and not results:
                    _pre_roll.extend(pcm)
                    if len(_pre_roll) > _PRE_ROLL_MAX:
                        del _pre_roll[: len(_pre_roll) - _PRE_ROLL_MAX]

                if results and not speaking_flag["active"]:
                    # 一旦 VAD 判定你已说完（不管下面云端 finish / 声纹要多久），立刻把屏幕从「在听...」切到「思考中...」，彻底消除卡在「在听」的体感！
                    speaking_flag["vad_speaking"] = False
                    try:
                        await ws.send_text(json.dumps({"type": "llm", "emotion": "thinking", "text": "思考中..."}))
                    except Exception:
                        pass

                if _use_volc and results:
                    _city, _hws = _collect_asr_ctx()
                    for _idx, _it in enumerate(results):
                        _ss = _it.get("samples")
                        if _ss is not None and _ss.size >= 3200:
                            _used_stream = False
                            if _idx == 0 and _live_asr is not None:
                                _cur_stream = _live_asr
                                _live_asr = None
                                try:
                                    _vtxt, _vemo, _vms = await _cur_stream.finish(timeout_sec=3.0)
                                    if _vtxt:
                                        _it["text"] = _vtxt
                                        _it["ms"] = _vms
                                        if _vemo:
                                            _it["emotion"] = _vemo
                                        _used_stream = True
                                except Exception as _se:
                                    print(f"[ASR-STREAM FALLBACK] {_se}")
                            if not _used_stream:
                                try:
                                    _pcm16 = _np.clip(_ss * 32767.0, -32768.0, 32767.0).astype(_np.int16).tobytes()
                                    _vtxt, _vemo, _vms = await asr_ws.recognize_pcm16k(_volc_key, _pcm16, city_name=_city, hotwords=_hws)
                                    if _vtxt:
                                        _it["text"] = _vtxt
                                        _it["ms"] = _vms
                                        if _vemo:
                                            _it["emotion"] = _vemo
                                except Exception as _ve:
                                    print(f"[ASR-WS FALLBACK] {_ve}")
                    if _live_asr is not None:
                        await _live_asr.cancel()
                        _live_asr = None
                    _pre_roll.clear()
                for item in results:
                    text = (item.get("text") or "").strip()
                    asr_ms = float(item.get("ms") or 0)
                    emo = item.get("emotion") or ""
                    evt = item.get("event") or ""
                    clean_t = re.sub(r"[\s，。！？、～…,.!?;:：；\"'“”‘’()（）]", "", text)
                    _is_non_speech_evt = evt in ("Cough", "Sneeze", "Laughter", "Cry")
                    _pure_evt_only = _is_non_speech_evt and not clean_t
                    if _pure_evt_only:
                        _evt_map = {
                            "Cough": "（咳嗽了一声）",
                            "Sneeze": "（打了个喷嚏）",
                            "Laughter": "（轻笑了一声）",
                            "Cry": "（好像有点难过哭了）",
                        }
                        text = _evt_map[evt]
                        clean_t = text
                    if not text:
                        continue
                    # 彻底过滤纯标点（如单独的 “。”）和空噪点，不浪费声纹/LLM/TTS
                    if not clean_t and not _is_non_speech_evt:
                        continue
                    print(f"[LOCAL-ASR] ({asr_ms:.0f}ms emo={emo} evt={evt}) {text}")
                    # 声纹识别（核心主人 + 已认识朋友 + 临时声纹聚类）
                    # 关键修复：咳嗽/打喷嚏/笑声/哭声属于非正常发声，声纹分天然偏低，绝不能误判成 guest/陌生人！
                    seg_samples = item.get("samples")
                    speaker_name: Optional[str] = None
                    _sp_matched = False
                    _sp_score = 0.0
                    _sp_emb = None
                    if _pure_evt_only:
                        _recent_spk = speaking_flag.get("last_speaker")
                        if _recent_spk and (time.monotonic() - speaking_flag.get("last_speaker_ts", 0.0) < 300.0):
                            speaker_name = _recent_spk
                            _sp_matched = True
                            print(f"[SPEAKER-ID] evt={evt} reuse_recent={speaker_name}")
                        else:
                            # 刚安静很久突然咳嗽/打喷嚏，默认按设备当前已知主人关心，绝不当陌生人追问
                            _known = [n for n in speaker_id.list_speakers() if n and not n.startswith("temp_")]
                            speaker_name = _known[0] if _known else None
                            if speaker_name:
                                _sp_matched = True
                            print(f"[SPEAKER-ID] evt={evt} fallback_owner={speaker_name}")
                    elif seg_samples is not None and speaker_id.is_available():
                        speaker_name, _sp_score, _sp_emb = await asyncio.to_thread(speaker_id.identify_speaker_with_emb, seg_samples)
                        if speaker_name is not None:
                            _sp_matched = True
                            print(f"[SPEAKER-ID] matched={speaker_name} score={_sp_score:.2f}")
                        elif speaking_flag.get("last_speaker") and (time.monotonic() - speaking_flag.get("last_speaker_ts", 0.0) < 6.0):
                            speaker_name = speaking_flag["last_speaker"]
                            print(f"[SPEAKER-ID] reuse={speaker_name} (short utterance)")
                        # 若一句话里夹杂咳嗽/喷嚏/哭笑且未匹配到熟人，优先复用最近说话人而非打成陌生人
                        if _is_non_speech_evt and speaker_name == "guest":
                            _recent_spk = speaking_flag.get("last_speaker")
                            if _recent_spk and (time.monotonic() - speaking_flag.get("last_speaker_ts", 0.0) < 300.0):
                                speaker_name = _recent_spk
                                _sp_matched = True
                                print(f"[SPEAKER-ID] evt_mixed={evt} reuse_recent={speaker_name}")
                    # 唤醒词本身及开场白尾音在刚唤醒 2.2s 内直接忽略，避免与开场白撞车（动态兼容任意人设名字）
                    if time.monotonic() <= speaking_flag.get("wake_suppress_until", 0.0):
                        _wake_pname = ""
                        try:
                            _dev_w = db_get_device(device_mac)
                            _pw = db.get_active_persona(_dev_w.get("user_id") if _dev_w else None)
                            _wake_pname = (_pw.get("name") or "").strip() if _pw else ""
                        except Exception:
                            pass
                        _wake_words = ["你好小蜜", "你好小明", "你好小米", "小蜜小蜜", "小米小米", "小灵小灵", "你好小灵", "小灵你好", "在呢", "请讲"]
                        if _wake_pname:
                            _wake_words.extend([_wake_pname, f"你好{_wake_pname}", f"{_wake_pname}{_wake_pname}"])
                        if any(w in clean_t for w in _wake_words):
                            if _sp_matched and speaker_name:
                                speaking_flag["last_speaker"] = speaker_name
                                speaking_flag["last_speaker_ts"] = time.monotonic()
                            print(f"[WAKE ECHO IGNORED] {text}")
                            continue
                    mc = music_player.parse_music_command(text)
                    is_ctrl_cmd = (parse_device_control_command(text, device_mac) is not None) or (
                        mc is not None and mc.get("action") in ("stop", "next")
                    )
                    if (not is_ctrl_cmd) and is_recent_self_echo(text, speaking_flag, window_sec=18.0) and not is_barge_in_keyword(text):
                        print(f"[ECHO IGNORED] {text}")
                        aec_obj = speaking_flag.get("aec")
                        if aec_obj is not None:
                            aec_obj.report_echo_leak()
                        continue
                    # 播放/尾音窗口内的“声纹门控打断”（+1.6s 覆盖 Wi-Fi 抖动与喇叭播放缓冲排空）
                    _in_pb_win = speaking_flag["active"] or time.monotonic() <= speaking_flag.get("playback_until", 0.0) + 1.6
                    if (
                        _in_pb_win
                        and (not is_ctrl_cmd)
                        and (not is_barge_in_keyword(text))
                    ):
                        _vp_passed = (
                            speaker_id.is_available()
                            and len(speaker_id.list_speakers()) > 0
                            and _sp_matched
                            and (_sp_score >= 0.48)
                        )
                        if not _vp_passed:
                            # 优先走「轻量语义打断」：不靠死词表，理解任意自然插话/喊停/换话题
                            _dev_sb = db_get_device(device_mac)
                            _uid_sb = int(_dev_sb.get("user_id") or 1) if _dev_sb else 1
                            _allow_barge = False
                            if len(clean_t) >= 2:
                                _allow_barge = await check_semantic_barge_in(
                                    text,
                                    speaking_flag.get("last_spoken_text") or "",
                                    _uid_sb,
                                )
                            if not _allow_barge:
                                if (not speaker_id.is_available()) or len(speaker_id.list_speakers()) == 0:
                                    print(f"[ECHO-NO-VP BLOCKED] {text}")
                                else:
                                    print(f"[ECHO-VP BLOCKED] score={_sp_score:.2f} {text}")
                                    _blk_cnt = speaking_flag.get("vp_block_count", 0) + 1
                                    speaking_flag["vp_block_count"] = _blk_cnt
                                    if _blk_cnt % 3 == 0:
                                        aec_obj = speaking_flag.get("aec")
                                        if aec_obj is not None:
                                            aec_obj.report_echo_leak()
                                continue
                    # 已通过全部回声/漏音过滤后：若是未录入的真人正常说话，自动聚类为 temp_1/temp_2...，供聊熟后询问并自主入库
                    # 排除非语音事件（咳嗽/喷嚏/哭笑）及纯笑声/语气词（如“嘿嘿嘿嘿嘿”“哈哈”），避免误建新陌生人
                    _is_laughter_only = bool(re.fullmatch(r"[哈嘿嘻呵呜啊哦嗯噢唔呃哼呀哎]+", clean_t or ""))
                    if _is_laughter_only and speaker_name == "guest":
                        _recent_spk = speaking_flag.get("last_speaker")
                        if _recent_spk and (time.monotonic() - speaking_flag.get("last_speaker_ts", 0.0) < 300.0):
                            speaker_name = _recent_spk
                            _sp_matched = True
                            print(f"[SPEAKER-ID] laughter reuse_recent={speaker_name}")
                    if (
                        speaker_name == "guest"
                        and _sp_emb is not None
                        and len(clean_t) >= 2
                        and not _is_non_speech_evt
                        and not _is_laughter_only
                    ):
                        _tkey, _tcnt = speaker_id.cluster_temp_speaker(_sp_emb)
                        speaker_name = _tkey
                        speaking_flag["last_temp_key"] = _tkey
                        print(f"[SPEAKER-ID] temp={_tkey} turns={_tcnt}")
                    if _sp_matched and speaker_name:
                        speaking_flag["last_speaker"] = speaker_name
                        speaking_flag["last_speaker_ts"] = time.monotonic()
                        # 高置信度在线自适应 EMA（非播放窗口 + 非咳嗽/哭笑 + >=0.72 + >=4 字 + 30s 限频）：越用越贴合实机麦克风
                        if (
                            not _in_pb_win
                            and not _is_non_speech_evt
                            and not _is_laughter_only
                            and _sp_score >= 0.72
                            and _sp_emb is not None
                            and len(clean_t) >= 4
                            and not speaker_name.startswith("temp_")
                            and speaker_name != "guest"
                        ):
                            speaker_id.adapt_speaker_ema(speaker_name, _sp_emb, alpha=0.05)
                    if (len(clean_t) <= 1 and not _is_non_speech_evt and not is_barge_in_keyword(text)):
                        # 永久拦截单字漏音/截断残片（如“小。”“都。”“你。”），仅放行真实单字回应
                        if clean_t not in {"停", "好", "对", "行", "嗯", "是", "不", "去", "来"}:
                            print(f"[TINY NOISE IGNORED] {text}")
                            continue
                    if speaking_flag["active"] and len(clean_t) <= 1 and not is_barge_in_keyword(text):
                        print(f"[TINY NOISE IGNORED] {text}")
                        continue
                    speaking_flag["last_activity"] = time.monotonic()
                    if detect_sleep_intent(text):
                        speaking_flag["active"] = False
                        if active_reply_task and not active_reply_task.done():
                            active_reply_task.cancel()
                        active_reply_task = asyncio.create_task(handle_user_utterance(ws, device_mac, text, speaking_flag, emo, evt, speaker_name))
                        return
                    if speaking_flag["active"]:
                        speaking_flag["active"] = False
                        aec_obj = speaking_flag.get("aec")
                        if aec_obj is not None:
                            aec_obj.clear_far()
                        try:
                            await ws.send_text(json.dumps({"type": "tts", "state": "stop"}))
                        except Exception:
                            pass
                    if active_reply_task and not active_reply_task.done():
                        active_reply_task.cancel()
                    active_reply_task = asyncio.create_task(handle_user_utterance(ws, device_mac, text, speaking_flag, emo, evt, speaker_name))
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            print(f"[LOCAL ASR ERROR] {exc}")
        finally:
            if _live_asr is not None:
                try:
                    await _live_asr.cancel()
                except Exception:
                    pass

    async def run_realtime_asr_loop():
        if local_asr.is_available():
            await run_local_xiaozhi_asr_loop()
            return
        api_key = (db.get_setting("asr_api_key", "") or "").strip()
        url = db.get_setting("asr_url", "wss://openspeech.bytedance.com/api/v3/speech-to-text/realtime")
        model = db.get_setting("asr_model", "seed-asr-realtime-2.0")
        if not api_key:
            print("[ASR ERROR] 未配置火山实时 ASR API Key")
            return
        try:
            async with websockets.connect(url, additional_headers={"X-Api-Key": api_key}, max_size=4 * 1024 * 1024, open_timeout=10) as asr_ws:
                await asr_ws.send(json.dumps({
                    "type": "session.create",
                    "event_id": str(uuid.uuid4()),
                    "session": {
                        "type": "transcription",
                        "audio": {
                            "input": {
                                "format": {"type": "pcm", "rate": 16000},
                                "transcription": {"model": model, "delay": "low"},
                                "turn_detection": {"type": "server_vad", "silence_duration_ms": 450},
                            }
                        },
                    },
                }))
                session_ready = asyncio.Event()

                async def sender():
                    await session_ready.wait()
                    batch: List[bytes] = []
                    silent_count = 0
                    silence_pcm = b"\x00" * (16000 * 2 * 180 // 1000)  # 180ms 数字静音保活包
                    while True:
                        pkt = await audio_queue.get()
                        if pkt is None:
                            break
                        cur_dev = db_get_device(device_mac)
                        # 播报期间 + 0.4s 尾音保护期：发送数字静音保活 ASR，既杜绝回声又零超时断线
                        if cur_dev.get("duplex_mode", "half") != "full" and (
                            speaking_flag["active"] or time.monotonic() <= speaking_flag.get("playback_until", 0.0) + 0.4
                        ):
                            batch.clear()
                            silent_count += 1
                            if silent_count >= 3:
                                silent_count = 0
                                try:
                                    await asr_ws.send(json.dumps({
                                        "type": "input_audio_buffer.append",
                                        "event_id": str(uuid.uuid4()),
                                        "audio": base64.b64encode(silence_pcm).decode("ascii"),
                                    }))
                                except Exception:
                                    break
                            continue
                        silent_count = 0
                        batch.append(pkt)
                        if len(batch) >= 3:
                            to_decode = batch
                            batch = []
                            try:
                                pcm = await asyncio.to_thread(opus_packets_to_pcm16k, to_decode)
                                if pcm and cur_dev.get("duplex_mode", "full") == "full":
                                    aec = speaking_flag.get("aec")
                                    if aec is not None and aec.enabled:
                                        pcm = await asyncio.to_thread(aec.process_near_pcm16k, pcm)
                                if pcm:
                                    await asr_ws.send(json.dumps({
                                        "type": "input_audio_buffer.append",
                                        "event_id": str(uuid.uuid4()),
                                        "audio": base64.b64encode(pcm).decode("ascii"),
                                    }))
                            except Exception:
                                break

                async def receiver():
                    nonlocal active_reply_task
                    async for raw in asr_ws:
                        ev = json.loads(raw)
                        etype = ev.get("type")
                        if etype == "session.created":
                            session_ready.set()
                        elif etype == "conversation.item.input_audio_transcription.partial":
                            pt = (ev.get("partial_transcript") or "").strip()
                            if pt and speaking_flag["active"] and is_barge_in_keyword(pt):
                                print(f"[BARGE-IN PARTIAL] {pt}")
                                speaking_flag["active"] = False
                                aec_obj = speaking_flag.get("aec")
                                if aec_obj is not None:
                                    aec_obj.clear_far()
                                if active_reply_task and not active_reply_task.done():
                                    active_reply_task.cancel()
                                try:
                                    await ws.send_text(json.dumps({"type": "tts", "state": "stop"}))
                                except Exception:
                                    pass
                        elif etype == "conversation.item.input_audio_transcription.completed":
                            text = (ev.get("transcript") or "").strip()
                            if not text:
                                continue
                            # 仅允许明确的硬件控制 / 停止 / 切歌指令绕过回声过滤，绝不让 AI 自己的点歌播报循环触发！
                            mc = music_player.parse_music_command(text)
                            is_ctrl_cmd = (parse_device_control_command(text, device_mac) is not None) or (
                                mc is not None and mc.get("action") in ("stop", "next")
                            )
                            if (not is_ctrl_cmd) and is_recent_self_echo(text, speaking_flag, window_sec=18.0) and not is_barge_in_keyword(text):
                                print(f"[ECHO IGNORED] {text}")
                                continue
                            # 播报/放歌期间，单个语气词（如“好/嗯/哦”）不打断正在讲的故事或歌曲
                            clean_t = re.sub(r"[\s，。！？、～…,.!?]", "", text)
                            if speaking_flag["active"] and len(clean_t) <= 1 and not is_barge_in_keyword(text):
                                print(f"[TINY NOISE IGNORED] {text}")
                                continue
                            speaking_flag["last_activity"] = time.monotonic()
                            if detect_sleep_intent(text):
                                speaking_flag["active"] = False
                                if active_reply_task and not active_reply_task.done():
                                    active_reply_task.cancel()
                                active_reply_task = asyncio.create_task(handle_user_utterance(ws, device_mac, text, speaking_flag))
                                break
                            if speaking_flag["active"]:
                                speaking_flag["active"] = False
                                aec_obj = speaking_flag.get("aec")
                                if aec_obj is not None:
                                    aec_obj.clear_far()
                                try:
                                    await ws.send_text(json.dumps({"type": "tts", "state": "stop"}))
                                except Exception:
                                    pass
                            if active_reply_task and not active_reply_task.done():
                                active_reply_task.cancel()
                            active_reply_task = asyncio.create_task(handle_user_utterance(ws, device_mac, text, speaking_flag))
                        elif etype in ("error", "session.failed"):
                            print(f"[ASR EVENT ERROR] {ev}")
                            session_ready.set()
                            break

                await asyncio.gather(sender(), receiver())
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            print(f"[ASR LOOP ERROR] {exc}")

    try:
        while True:
            msg = await ws.receive()
            if msg.get("type") == "websocket.disconnect":
                break
            if msg.get("text"):
                data = json.loads(msg["text"])
                mtype = data.get("type")
                if mtype == "hello":
                    await ws.send_text(json.dumps({
                        "type": "hello",
                        "transport": "websocket",
                        "session_id": session_id,
                        "audio_params": {"format": "opus", "sample_rate": 24000, "channels": 1, "frame_duration": 60},
                    }))
                elif mtype == "listen" and data.get("state") in ("start", "detect"):
                    speaking_flag["last_activity"] = time.monotonic()
                    if data.get("state") == "detect":
                        speaking_flag["wake_suppress_until"] = time.monotonic() + 2.5
                        if active_reply_task and not active_reply_task.done():
                            active_reply_task.cancel()
                        async def _smart_greet():
                            greet, g_emo, g_inst, g_led = await generate_smart_wake_greeting(device_mac)
                            if g_led:
                                try:
                                    await ws.send_text(json.dumps({"type": "control", "led_mode": g_led}))
                                except Exception:
                                    pass
                            if greet:
                                await speak_proactive_message(ws, greet, emotion=g_emo, inst=g_inst)
                        active_reply_task = asyncio.create_task(_smart_greet())
                    if asr_task is None or asr_task.done():
                        asr_task = asyncio.create_task(run_realtime_asr_loop())
                    if idle_task is None or idle_task.done():
                        idle_task = asyncio.create_task(idle_sleep_watchdog())
                elif mtype == "proactive":
                    with db.get_conn() as conn:
                        with conn.cursor() as cur:
                            cur.execute("SELECT * FROM reminders WHERE status = 'pending' ORDER BY due_time ASC LIMIT 1")
                            rem = cur.fetchone()
                    if rem:
                        nxt_due = tools_extra.next_due_time(rem.get("due_time") or "", rem.get("repeat_rule") or "once")
                        with db.get_conn() as conn:
                            with conn.cursor() as cur:
                                if nxt_due:
                                    cur.execute("UPDATE reminders SET status='scheduled', due_time=%s, generated_speech='' WHERE id=%s", (nxt_due, rem["id"]))
                                else:
                                    cur.execute("UPDATE reminders SET status='spoken' WHERE id=%s", (rem["id"],))
                        rem_text = (rem.get("text") or "").strip()
                        if rem_text.startswith("【放歌】"):
                            song_name = rem_text.replace("【放歌】", "", 1).strip() or "晴天"
                            await play_music_and_stream(ws, device_mac, song_name, speaking_flag)
                            continue
                        speech = (rem.get("generated_speech") or "").strip()
                        emotion = rem.get("emotion") or "happy"
                        inst_str = rem.get("instructions") or "轻快自然"
                        if not speech:
                            gen = await generate_natural_reminder_speech(rem_text)
                            speech = (gen.get("reply") or "").strip() or f"哎，你是不是还有件事：{rem_text}，别忘了哈。"
                            emotion = gen.get("emotion") or "happy"
                            inst_str = "、".join(gen.get("instructions") or ["轻快自然"])
                        inst_list = [s.strip() for s in re.split(r"[,，、；;]", inst_str) if s.strip()]
                        await speak_proactive_message(ws, speech, emotion=emotion, inst=inst_list)
                        db_append_message(device_mac, "assistant", speech, emotion, inst_str)
                    await asyncio.sleep(0.2)
                    await ws.close(code=1000)
                    break
                elif mtype == "abort":
                    speaking_flag["active"] = False
                    if active_reply_task and not active_reply_task.done():
                        active_reply_task.cancel()
            elif msg.get("bytes"):
                await audio_queue.put(msg["bytes"])
                now_m = time.monotonic()
                if (asr_task is None or asr_task.done()) and (now_m - last_asr_start > 1.5):
                    last_asr_start = now_m
                    asr_task = asyncio.create_task(run_realtime_asr_loop())
    except WebSocketDisconnect:
        pass
    finally:
        speaking_flag["active"] = False
        if ws in ACTIVE_WS_CLIENTS:
            ACTIVE_WS_CLIENTS.remove(ws)
        try:
            record_life_sleep(_ws_uid)
        except Exception:
            pass
        ACTIVE_WS_MACS.pop(id(ws), None)
        ACTIVE_WS_USERS.pop(id(ws), None)
        ACTIVE_SPEAKING_FLAGS.pop(id(ws), None)
        await audio_queue.put(None)
        if active_reply_task and not active_reply_task.done():
            active_reply_task.cancel()
        if asr_task and not asr_task.done():
            asr_task.cancel()
        if idle_task and not idle_task.done():
            idle_task.cancel()


@app.get("/")
async def index():
    return FileResponse(STATIC_DIR / "index.html")


app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app:app", host="0.0.0.0", port=8090, reload=False)
