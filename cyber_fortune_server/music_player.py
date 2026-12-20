"""EchoSoul AI 纯网络免费音乐播放模块：自动搜索网易云免费可播直链，无需本地曲库或 API Key。"""

import random
import re
from typing import Dict, Optional, Tuple

import httpx

DEFAULT_POPULAR_SONGS = [
    "晴天", "起风了", "夜曲", "稻香", "七里香",
    "光年之外", "小幸运", "后来", "平凡之路", "海阔天空",
    "告白气球", "突然好想你", "泡沫", "十年", "消愁",
]


def parse_music_command(text: str) -> Optional[Dict[str, str]]:
    """识别点歌/唱歌/停止放歌指令，返回 {'action': 'play'|'stop'|'next', 'query': str} 或 None。"""
    t = (text or "").strip()
    if not t:
        return None
    # 绝不匹配 AI 自己说出来的播报确认语（防止“好嘞，给你放一首晴天”无限自触发循环！）
    if t.startswith(("好嘞", "好的，给你", "正在播放", "已为你播放")):
        return None
    if any(k in t for k in ("停止播放", "别放了", "不要放了", "停止放歌", "停歌", "关掉音乐", "关闭音乐", "暂停音乐", "别唱了")):
        return {"action": "stop", "query": ""}
    if any(k in t for k in ("下一首", "换一首", "切歌", "换首歌", "再来一首")):
        return {"action": "next", "query": ""}

    m = re.search(r"(?:播放|放一首|放首|唱一首|唱首|来一首|来首|我想听|给我放|给我唱|听一首)\s*《?([^《》，。！？!?]{1,20})》?", t)
    if m:
        q = m.group(1).strip()
        if q in ("歌", "首歌", "一首歌", "音乐", "点歌", "曲子", "首歌吧", "歌吧", "音乐吧"):
            return {"action": "play", "query": ""}
        q = re.sub(r"(?:吧|啊|呀|哦|呢)$", "", q).strip()
        if q and not any(bad in q for bad in ("灯", "音量", "声音", "屏幕", "笑话", "故事", "天气")):
            return {"action": "play", "query": q}

    if any(k in t for k in ("唱首歌", "唱一首歌", "放首歌", "放一首歌", "播首歌", "放点音乐", "来点音乐", "播放音乐", "随便放一首", "我想听歌")):
        return {"action": "play", "query": ""}
    return None


async def fetch_song_bytes(query: str) -> Tuple[str, str, bytes]:
    """纯网络搜索网易云免费可播直链（自动跳过 VIP/404 歌曲）。"""
    q = (query or "").strip()
    search_kw = q if q else random.choice(DEFAULT_POPULAR_SONGS)
    headers = {"User-Agent": "Mozilla/5.0"}

    async with httpx.AsyncClient(timeout=18.0, follow_redirects=True, headers=headers) as client:
        r = await client.get("https://music.163.com/api/search/get", params={"s": search_kw, "type": 1, "limit": 10})
        r.raise_for_status()
        songs = (r.json().get("result") or {}).get("songs") or []
        if not songs:
            raise RuntimeError(f"没有找到「{search_kw}」的可播音源")

        for s in songs:
            sid = s.get("id")
            name = (s.get("name") or search_kw).strip()
            artists = " / ".join(a.get("name", "") for a in (s.get("artists") or []) if a.get("name"))
            if not sid:
                continue
            try:
                async with client.stream("GET", f"https://music.163.com/song/media/outer/url?id={sid}.mp3", timeout=15.0) as dl:
                    ctype = (dl.headers.get("content-type") or "").lower()
                    if dl.status_code != 200 or "text/html" in ctype:
                        continue
                    clen = int(dl.headers.get("content-length") or 0)
                    if clen > 12 * 1024 * 1024:
                        continue
                    buf = bytearray()
                    async for chunk in dl.aiter_bytes(65536):
                        buf.extend(chunk)
                        if len(buf) > 12 * 1024 * 1024:
                            buf.clear()
                            break
                    if len(buf) > 60_000:
                        return name, artists or "网络曲库", bytes(buf)
            except Exception:
                continue

    raise RuntimeError(f"「{search_kw}」暂时都是会员曲目或无法播放，可以换一首歌试试")
