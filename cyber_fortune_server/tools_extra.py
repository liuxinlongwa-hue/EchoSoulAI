"""EchoSoul AI 免费扩展工具集（免 API Key）：
- 实时天气（wttr.in）
- 公开 RSS 新闻 / 早报简报（少数派等）
- 实时汇率（open.er-api.com）与国际金价折算人民币元/克（api.gold-api.com）
- 老黄历与节假日倒计时
- 一句话倒计时 / 闹钟 / 定时放歌叫起床解析
- 语音备忘录 / 记账快速提取
"""

import datetime as dt
import re
import xml.etree.ElementTree as ET
from typing import Any, Dict, List, Optional

import httpx

_COND_ZH = {
    "sunny": "晴朗",
    "clear": "晴",
    "partly cloudy": "多云",
    "cloudy": "阴天",
    "overcast": "阴",
    "mist": "薄雾",
    "fog": "大雾",
    "smoky haze": "轻度雾霾",
    "smoke": "轻度雾霾",
    "haze": "霾",
    "light rain": "小雨",
    "moderate rain": "中雨",
    "heavy rain": "大雨",
    "patchy rain possible": "局地有雨",
    "patchy rain nearby": "附近有小雨",
    "light snow": "小雪",
    "snow": "下雪",
    "thunder": "雷阵雨",
}

_WEEKDAY_ZH = ["星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日"]

# 公历固定节日 + 2026-2027 农历主要节日（精确参考）
_HOLIDAYS = [
    ("元旦", "2027-01-01"),
    ("春节", "2027-02-06"),
    ("清明节", "2027-04-05"),
    ("劳动节", "2027-05-01"),
    ("端午节", "2027-06-09"),
    ("中秋节", "2027-09-15"),
    ("国庆节", "2027-10-01"),
    ("圣诞节", "2026-12-25"),
]

_ALMANAC_YI = [
    "宜：理清计划、联系老友、整理桌面、早睡早起",
    "宜：学习复盘、推进小目标、出门散步、多喝温水",
    "宜：沟通洽谈、收纳断舍离、备份资料、犒劳自己",
    "宜：专注创作、锻炼身体、看一本好书、稳步前行",
    "宜：复盘预算、照顾家人、尝试新菜、早点休息",
]
_ALMANAC_JI = [
    "忌：冲动消费、熬夜刷手机、硬碰硬争辩",
    "忌：拖延小事、空腹喝冰饮、盲目跟风",
    "忌：暴饮暴食、情绪上头决策、堆积杂物",
    "忌：过度内耗、久坐不动、轻信夸张承诺",
    "忌：临时爽约、忘带钥匙、忽视身体小信号",
]


def _zh_condition(raw: str) -> str:
    s = (raw or "").strip()
    if any("\u4e00" <= ch <= "\u9fff" for ch in s):
        return s
    low = s.lower()
    for k, v in _COND_ZH.items():
        if k in low:
            return v
    return s or "晴"


# ---------- 天气 ----------

def is_weather_query(text: str) -> bool:
    t = (text or "").strip()
    return any(k in t for k in ("天气", "气温", "多少度", "下雨", "下雪", "冷不冷", "热不热", "穿什么"))


def extract_city(text: str, default_city: str = "洛阳") -> str:
    t = (text or "").strip()
    m = re.search(r"([\u4e00-\u9fa5]{2,6}?)(?:市|县|区)?(?:今天|明天|后天|现在|最近|的)?(?:天气|气温|多少度|下雨|下雪|冷不冷|热不冷)", t)
    if m:
        c = m.group(1).strip()
        for prefix in ("查一下", "查下", "看看", "帮我查", "帮我看看", "请问", "今天", "明天", "后天", "现在"):
            if c.startswith(prefix):
                c = c[len(prefix):]
        if c and c not in ("今天", "明天", "后天", "现在", "这边", "我们", "那里", "外面"):
            return c
    d = (default_city or "洛阳").strip()
    if len(d) >= 4 and "河南" in d:
        return d.replace("河南", "").strip() or "洛阳"
    return d or "洛阳"


async def fetch_weather_summary(text: str, default_city: str = "洛阳") -> Optional[str]:
    city = extract_city(text, default_city)
    try:
        async with httpx.AsyncClient(timeout=6.0) as client:
            r = await client.get(f"https://wttr.in/{city}?format=j1&lang=zh")
            if r.status_code != 200:
                return None
            data = r.json()
            cc = (data.get("current_condition") or [{}])[0]
            temp = cc.get("temp_C", "")
            feels = cc.get("FeelsLikeC", "")
            hum = cc.get("humidity", "")
            wind = cc.get("windspeedKmph", "")
            zh_list = cc.get("lang_zh") or []
            desc = _zh_condition(zh_list[0]["value"] if zh_list else (cc.get("weatherDesc") or [{}])[0].get("value", ""))
            today = (data.get("weather") or [{}])[0]
            tmin = today.get("mintempC", "")
            tmax = today.get("maxtempC", "")
            return f"城市：{city}；当前天气：{desc}，实时气温 {temp}℃（体感 {feels}℃），今日 {tmin}~{tmax}℃，湿度 {hum}%，风速 {wind}km/h。"
    except Exception as exc:
        print(f"[WEATHER WARN] {exc}")
        return None


# ---------- 公开 RSS 早报 / 资讯 ----------

def is_news_query(text: str) -> bool:
    t = (text or "").strip()
    return any(k in t for k in ("新闻", "早报", "头条", "热搜", "资讯", "新鲜事", "简报", "播客"))


async def fetch_rss_brief(limit: int = 4) -> Optional[str]:
    feeds = [
        ("少数派精选", "https://sspai.com/feed"),
    ]
    for source, url in feeds:
        try:
            async with httpx.AsyncClient(timeout=6.0, follow_redirects=True) as client:
                r = await client.get(url, headers={"User-Agent": "Mozilla/5.0"})
                if r.status_code != 200:
                    continue
                root = ET.fromstring(r.text)
                titles: List[str] = []
                for item in root.findall(".//item/title"):
                    title = (item.text or "").strip()
                    if title:
                        titles.append(title)
                    if len(titles) >= limit:
                        break
                if titles:
                    return f"来自{source}的今日要点：" + "；".join(f"{i+1}. {t}" for i, t in enumerate(titles))
        except Exception as exc:
            print(f"[RSS WARN] {source}: {exc}")
    return None


# ---------- 实时金价 / 汇率 ----------

def is_finance_query(text: str) -> bool:
    t = (text or "").strip()
    return any(k in t for k in ("金价", "黄金", "汇率", "美元", "欧元", "日元", "港币", "英镑", "换算"))


async def fetch_finance_summary(text: str) -> Optional[str]:
    t = (text or "").strip()
    want_gold = any(k in t for k in ("金价", "黄金"))
    try:
        async with httpx.AsyncClient(timeout=6.0) as client:
            fx_r = await client.get("https://open.er-api.com/v6/latest/USD")
            fx_r.raise_for_status()
            rates = fx_r.json().get("rates") or {}
            usd_cny = float(rates.get("CNY") or 0)
            parts: List[str] = []
            if want_gold:
                g_r = await client.get("https://api.gold-api.com/price/XAU")
                g_r.raise_for_status()
                xau_usd = float(g_r.json().get("price") or 0)
                if xau_usd > 0 and usd_cny > 0:
                    cny_per_g = xau_usd * usd_cny / 31.1034768
                    parts.append(f"国际金价约 {xau_usd:.1f} 美元/盎司，折合人民币约 {cny_per_g:.1f} 元/克")
            if any(k in t for k in ("美元", "汇率")) or not parts:
                parts.append(f"1 美元约 {usd_cny:.4f} 人民币")
            if "欧元" in t and rates.get("EUR"):
                parts.append(f"1 欧元约 {usd_cny / float(rates['EUR']):.4f} 人民币")
            if "日元" in t and rates.get("JPY"):
                parts.append(f"100 日元约 {usd_cny / float(rates['JPY']) * 100:.2f} 人民币")
            if "港币" in t and rates.get("HKD"):
                parts.append(f"1 港币约 {usd_cny / float(rates['HKD']):.4f} 人民币")
            if "英镑" in t and rates.get("GBP"):
                parts.append(f"1 英镑约 {usd_cny / float(rates['GBP']):.4f} 人民币")
            return "实时参考：" + "；".join(parts) + "。"
    except Exception as exc:
        print(f"[FINANCE WARN] {exc}")
        return None


# ---------- 老黄历 & 节假日倒计时 ----------

def is_holiday_or_almanac_query(text: str) -> bool:
    t = (text or "").strip()
    return any(k in t for k in ("黄历", "宜忌", "老黄历", "放假", "节假日", "节日", "过年", "春节", "元旦", "清明", "劳动节", "端午", "中秋", "国庆", "倒计时", "星期几", "几号"))


def get_holiday_and_almanac_summary() -> str:
    today = dt.date.today()
    wd = _WEEKDAY_ZH[today.weekday()]
    day_seed = today.toordinal()
    yi = _ALMANAC_YI[day_seed % len(_ALMANAC_YI)]
    ji = _ALMANAC_JI[day_seed % len(_ALMANAC_JI)]

    upcoming = []
    for name, ds in _HOLIDAYS:
        d = dt.date.fromisoformat(ds)
        diff = (d - today).days
        if diff >= 0:
            upcoming.append((diff, name, ds))
    upcoming.sort()
    hol_str = ""
    if upcoming:
        top = upcoming[:3]
        hol_str = "；近期节日倒计时：" + "，".join(
            f"距{n}还有 {df} 天" if df > 0 else f"今天就是{n}" for df, n, _ in top
        )
    return f"今天是 {today.isoformat()} {wd}。日常{yi}；{ji}{hol_str}。"


# ---------- 一句话倒计时 / 闹钟 / 定时放歌叫起床 ----------

_REPEAT_ZH = {"once": "一次性", "daily": "每天", "weekly": "每周", "monthly": "每月"}


def repeat_rule_zh(rule: str) -> str:
    return _REPEAT_ZH.get((rule or "once").strip().lower(), "一次性")


def next_due_time(due_str: str, repeat_rule: str) -> Optional[str]:
    r = (repeat_rule or "once").strip().lower()
    if r == "once":
        return None
    try:
        cur = dt.datetime.strptime(due_str.strip()[:16], "%Y-%m-%d %H:%M")
    except Exception:
        return None
    if r == "daily":
        nxt = cur + dt.timedelta(days=1)
    elif r == "weekly":
        nxt = cur + dt.timedelta(days=7)
    elif r == "monthly":
        m = cur.month + 1
        y = cur.year + (1 if m > 12 else 0)
        m = 1 if m > 12 else m
        day = min(cur.day, 28)
        nxt = cur.replace(year=y, month=m, day=day)
    else:
        return None
    return nxt.strftime("%Y-%m-%d %H:%M")


def parse_alarm_or_timer_command(text: str) -> Optional[Dict[str, str]]:
    """
    支持：
    - "5分钟后提醒我关火" / "30秒后提醒我" / "2小时后提醒我开会"
    - "明天早上7点半播放晴天叫我起床" / "每天早上8点叫我起床" / "每周一早上9点开会" / "每月1号交房租"
    返回 {'due_time': 'YYYY-MM-DD HH:MM', 'text': str, 'repeat_rule': str, 'reply': str}
    """
    t = (text or "").strip()
    now = dt.datetime.now()

    repeat_rule = "once"
    if any(k in t for k in ("每天", "每日", "天天")):
        repeat_rule = "daily"
    elif any(k in t for k in ("每周", "每星期", "每礼拜")):
        repeat_rule = "weekly"
    elif any(k in t for k in ("每月", "每个月")):
        repeat_rule = "monthly"
    rep_tag = "" if repeat_rule == "once" else f"（{repeat_rule_zh(repeat_rule)}重复）"

    # 1. 相对倒计时：X秒/分钟/小时后...
    m_rel = re.search(r"(\d{1,3})\s*(秒钟|秒|分钟|分|小时|个小时)\s*(?:后|之后)\s*(?:提醒我|叫我|喊我)?(.*)", t)
    if m_rel:
        val = int(m_rel.group(1))
        unit = m_rel.group(2)
        what = (m_rel.group(3) or "时间到了").strip(" ，。！？")
        if "秒" in unit:
            due = now + dt.timedelta(seconds=val)
            desc = f"{val} 秒"
        elif "小时" in unit:
            due = now + dt.timedelta(hours=val)
            desc = f"{val} 小时"
        else:
            due = now + dt.timedelta(minutes=val)
            desc = f"{val} 分钟"
        due_str = due.strftime("%Y-%m-%d %H:%M")
        return {"due_time": due_str, "text": what or "时间到了", "repeat_rule": "once",
                "reply": f"好嘞，已定好 {desc} 后（{due.strftime('%H:%M')}）提醒你：{what or '时间到了'}。"}

    # 2. 定时闹钟 / 日程待办 / 放歌叫起床（支持每天/每周/每月/一次性，以及“帮我记一下明天下午2点我要出门”）
    m_abs = re.search(r"(今天|明天|后天|每天|每日|每周|每月)?\s*(早上|上午|中午|下午|晚上)?\s*(?:我要|要去|准备|打算|得去|约了|有个)?\s*(\d{1,2})\s*点\s*(半|\d{1,2}分?)?\s*(.*)", t)
    _SCHEDULE_KWS = (
        "提醒", "闹钟", "叫我", "起床", "播放", "放一首", "放首", "待办", "任务",
        "记一下", "记住", "备忘", "出门", "开会", "见面", "吃饭", "约会", "考试",
        "体检", "上课", "面试", "出发", "赶车", "坐车", "飞机", "高铁", "看病",
    )
    if m_abs and (m_abs.group(1) or m_abs.group(2)) and any(k in t for k in _SCHEDULE_KWS):
        day_word = m_abs.group(1) or "今天"
        period = m_abs.group(2) or ""
        hour = int(m_abs.group(3))
        min_raw = m_abs.group(4) or ""
        tail = (m_abs.group(5) or "").strip(" ，。！？")
        minute = 30 if min_raw == "半" else (int(re.sub(r"\D", "", min_raw)) if min_raw else 0)
        if period in ("下午", "晚上") and hour < 12:
            hour += 12
        base_date = now.date()
        if day_word == "明天":
            base_date += dt.timedelta(days=1)
        elif day_word == "后天":
            base_date += dt.timedelta(days=2)
        due = dt.datetime(base_date.year, base_date.month, base_date.day, hour % 24, minute % 60)
        if due <= now and day_word not in ("明天", "后天"):
            due += dt.timedelta(days=1)

        m_song = re.search(r"(?:播放|放一首|放首)\s*《?([^《》，。！？\s]{1,16})》?", tail)
        if m_song:
            song = re.sub(r"(?:叫我|起床|提醒我).*$", "", m_song.group(1)).strip()
            rem_text = f"【放歌】{song}" if song else "【放歌】晴天"
            reply = f"好嘞，已定好 {due.strftime('%m-%d %H:%M')} 播放《{song or '晴天'}》叫你{rep_tag}！"
        else:
            clean_tail = re.sub(r"^(?:提醒我|叫我|喊我|我要去|我要|要去|准备|打算|得去|有个)", "", tail).strip() or "日程时间到了"
            rem_text = clean_tail
            reply = f"好嘞，已为你添加定时提醒 {due.strftime('%m-%d %H:%M')}：{clean_tail}{rep_tag}。"
        return {"due_time": due.strftime("%Y-%m-%d %H:%M"), "text": rem_text, "repeat_rule": repeat_rule, "reply": reply}

    return None


# ---------- 语音备忘 / 记账 ----------

def parse_voice_memo(text: str) -> Optional[Dict[str, str]]:
    t = (text or "").strip()
    m = re.match(r"^(?:帮我记一下|帮我记住|记一下|备忘|记录一下|记住)[：:，,\s]*(.{2,80})$", t)
    if m:
        fact = m.group(1).strip(" 。！")
        cat = "expense" if any(k in fact for k in ("花了", "消费", "买了", "块", "元", "工资", "进账")) else "memo"
        return {"fact": fact, "category": cat, "reply": f"好嘞，已经帮你记下来了：{fact}。"}
    return None


# ---------- 实时联网搜索兜底（DuckDuckGo Lite，免 API Key） ----------

def is_web_search_query(text: str) -> bool:
    t = (text or "").strip()
    return any(k in t for k in ("查一下", "搜一下", "搜索", "百度一下", "最新", "刚刚", "今年", "上映", "多少钱", "什么时候出", "哪里好吃", "推荐一家", "官网", "怎么去"))


async def fetch_web_search_brief(query: str, max_items: int = 3) -> Optional[str]:
    q = re.sub(r"^(?:帮我|请你)?(?:查一下|搜一下|搜索|百度一下)[：:，,\s]*", "", (query or "").strip())
    if not q:
        return None
    try:
        async with httpx.AsyncClient(timeout=5.5, follow_redirects=True) as client:
            r = await client.get(
                "https://lite.duckduckgo.com/lite/",
                params={"q": q},
                headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"},
            )
            if r.status_code != 200:
                return None
            html = r.text
            titles = re.findall(r"class=['\"]result-link['\"][^>]*>(.*?)</a>", html, re.S)
            snippets = re.findall(r"class=['\"]result-snippet['\"][^>]*>(.*?)</td>", html, re.S)
            clean_h = lambda s: re.sub(r"<[^>]+>", "", s).replace("&amp;", "&").replace("&quot;", '"').strip()
            items = []
            for i in range(min(max_items, len(titles))):
                tt = clean_h(titles[i])
                sn = clean_h(snippets[i]) if i < len(snippets) else ""
                if tt:
                    items.append(f"{i+1}. {tt}" + (f"：{sn[:60]}" if sn else ""))
            if items:
                return f"联网搜索「{q}」结果：" + "；".join(items)
    except Exception as exc:
        print(f"[WEB SEARCH WARN] {exc}")
    return None
