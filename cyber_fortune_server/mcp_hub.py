"""EchoSoul AI 扩展工具中心：
1. 内置 12306 高铁/动车余票与时刻查询（官方公开接口，零 Key）
2. 内置中国法定节假日/调休实时查询（timor.tech 免费接口）
3. 通用 Streamable HTTP MCP 热插拔客户端（填 URL + 可选 Token 即可接入任意 MCP）
"""

import datetime as dt
import json
import re
from typing import Any, Dict, List, Optional, Tuple

import httpx

_HTTP_CLIENT: Optional[httpx.AsyncClient] = None
_STATION_MAP: Optional[Dict[str, str]] = None  # 中文站名/城市名 -> 12306 三字电报码
_HOLIDAY_CACHE: Dict[str, Tuple[float, str]] = {}


def _get_client() -> httpx.AsyncClient:
    global _HTTP_CLIENT
    if _HTTP_CLIENT is None or _HTTP_CLIENT.is_closed:
        _HTTP_CLIENT = httpx.AsyncClient(
            timeout=httpx.Timeout(12.0, connect=5.0),
            follow_redirects=True,
            headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"},
            limits=httpx.Limits(max_connections=12, max_keepalive_connections=6, keepalive_expiry=60.0),
        )
    return _HTTP_CLIENT


# ==================== 1. 通用 MCP 热插拔客户端 ====================

def _build_mcp_headers(auth_header: str = "") -> Dict[str, str]:
    hdrs = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    ah = (auth_header or "").strip()
    if ah:
        if ah.lower().startswith(("bearer ", "basic ", "apikey ")):
            hdrs["Authorization"] = ah
        else:
            hdrs["Authorization"] = f"Bearer {ah}"
    return hdrs


async def mcp_rpc(url: str, method: str, params: Optional[Dict[str, Any]] = None, auth_header: str = "", req_id: int = 1) -> Dict[str, Any]:
    url = (url or "").strip()
    if not url.startswith(("http://", "https://")):
        raise ValueError("MCP URL 必须以 http:// 或 https:// 开头")
    client = _get_client()
    r = await client.post(
        url,
        headers=_build_mcp_headers(auth_header),
        json={"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}},
    )
    if r.status_code != 200:
        raise RuntimeError(f"HTTP {r.status_code}: {r.text[:160]}")
    text = r.text.strip()
    # 兼容 SSE data: {...} 返回格式
    if text.startswith("data:") or "\ndata:" in text:
        for line in reversed(text.splitlines()):
            line = line.strip()
            if line.startswith("data:"):
                raw = line[5:].strip()
                if raw and raw != "[DONE]":
                    text = raw
                    break
    data = json.loads(text)
    if "error" in data:
        raise RuntimeError(f"MCP 错误: {data['error']}")
    return data.get("result") or {}


async def mcp_list_tools(url: str, auth_header: str = "") -> List[Dict[str, Any]]:
    try:
        await mcp_rpc(
            url,
            "initialize",
            {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "EchoSoulAI", "version": "1.0"}},
            auth_header=auth_header,
            req_id=1,
        )
    except Exception:
        # 部分无状态 MCP 端点无需 initialize
        pass
    res = await mcp_rpc(url, "tools/list", {}, auth_header=auth_header, req_id=2)
    return list(res.get("tools") or [])


async def mcp_call_tool(url: str, tool_name: str, arguments: Dict[str, Any], auth_header: str = "") -> str:
    res = await mcp_rpc(url, "tools/call", {"name": tool_name, "arguments": arguments}, auth_header=auth_header, req_id=3)
    content = res.get("content") or []
    parts = [str(i.get("text") or "") for i in content if isinstance(i, dict) and i.get("type") == "text"]
    return "\n".join(parts).strip()[:1200]


# ==================== 2. 内置 12306 余票/时刻查询 ====================

def is_12306_query(text: str) -> bool:
    return any(k in text for k in ("高铁", "动车", "火车", "车次", "余票", "车票", "12306", "火车票", "硬座", "硬卧", "二等座", "一等座"))


async def _ensure_station_map() -> Dict[str, str]:
    global _STATION_MAP
    if _STATION_MAP:
        return _STATION_MAP
    client = _get_client()
    r = await client.get("https://kyfw.12306.cn/otn/resources/js/framework/station_name.js?station_version=1.9308")
    r.raise_for_status()
    m: Dict[str, str] = {}
    for chunk in r.text.split("@")[1:]:
        parts = chunk.split("|")
        if len(parts) >= 3 and parts[1] and parts[2]:
            name, code = parts[1].strip(), parts[2].strip()
            m[name] = code
    _STATION_MAP = m
    return m


def _extract_date(text: str) -> dt.date:
    today = dt.date.today()
    if "大后天" in text:
        return today + dt.timedelta(days=3)
    if "后天" in text:
        return today + dt.timedelta(days=2)
    if "明天" in text:
        return today + dt.timedelta(days=1)
    if "今天" in text:
        return today
    m = re.search(r"(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]", text)
    if m:
        month, day = int(m.group(1)), int(m.group(2))
        year = today.year
        try:
            d = dt.date(year, month, day)
            if d < today:
                d = dt.date(year + 1, month, day)
            return d
        except Exception:
            pass
    return today + dt.timedelta(days=1) if "票" in text else today


def _extract_train_od(text: str) -> Optional[Tuple[str, str]]:
    m = re.search(r"从\s*([\u4e00-\u9fa5]{2,6}?)(?:站)?\s*(?:到|去|开往)\s*([\u4e00-\u9fa5]{2,6}?)(?:站|的|高铁|动车|火车|有票|余票|车次|车票|票|，|。|\?|$)", text)
    if m:
        return m.group(1).strip(), m.group(2).strip()
    m2 = re.search(r"([\u4e00-\u9fa5]{2,5})\s*(?:到|去)\s*([\u4e00-\u9fa5]{2,5})\s*(?:的)?(?:高铁|动车|火车|车票|车次|余票)", text)
    if m2:
        o = re.sub(r"^(?:今天|明天|后天|大后天|帮我查|查一下|查询|看看|请问)", "", m2.group(1)).strip()
        d = m2.group(2).strip()
        if o and d:
            return o, d
    return None


def _resolve_station(smap: Dict[str, str], name: str) -> Tuple[str, str]:
    name = name.rstrip("站市")
    if name in smap:
        return name, smap[name]
    for suffix in ("东", "西", "南", "北", "龙门"):
        if name + suffix in smap:
            return name + suffix, smap[name + suffix]
    for k, v in smap.items():
        if k.startswith(name):
            return k, v
    return "", ""


async def query_12306_from_text(text: str) -> str:
    od = _extract_train_od(text)
    if not od:
        return ""
    o_raw, d_raw = od
    target_date = _extract_date(text)
    date_str = target_date.strftime("%Y-%m-%d")
    try:
        smap = await _ensure_station_map()
        o_name, o_code = _resolve_station(smap, o_raw)
        d_name, d_code = _resolve_station(smap, d_raw)
        if not o_code or not d_code:
            return f"12306 没找到「{o_raw}」或「{d_raw}」车站，请说标准站名。"
        async with httpx.AsyncClient(
            timeout=10.0,
            follow_redirects=True,
            headers={
                "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
                "Referer": "https://kyfw.12306.cn/otn/leftTicket/init",
            },
        ) as c:
            await c.get("https://kyfw.12306.cn/otn/leftTicket/init")
            url = (
                f"https://kyfw.12306.cn/otn/leftTicket/queryZ"
                f"?leftTicketDTO.train_date={date_str}"
                f"&leftTicketDTO.from_station={o_code}"
                f"&leftTicketDTO.to_station={d_code}"
                f"&purpose_codes=ADULT"
            )
            r = await c.get(url)
            if r.status_code != 200:
                return ""
            j = r.json()
            rows = (j.get("data") or {}).get("result") or []
            if not rows:
                return f"12306 查询 {date_str} {o_name}→{d_name} 暂无可售车次。"
            only_gd = any(k in text for k in ("高铁", "动车"))
            picked = []
            for row in rows:
                ps = row.split("|")
                if len(ps) < 33:
                    continue
                train_no = ps[3]
                if only_gd and not train_no.startswith(("G", "D", "C")):
                    continue
                start_t, arr_t, dur = ps[8], ps[9], ps[10]
                sec_seat = ps[30] or "--"  # 二等座
                fst_seat = ps[31] or "--"  # 一等座
                hard_seat = ps[29] or "--"  # 硬座
                hard_sleep = ps[28] or "--"  # 硬卧
                if train_no.startswith(("G", "D", "C")):
                    seat_txt = f"二等座:{sec_seat} 一等座:{fst_seat}"
                else:
                    seat_txt = f"硬座:{hard_seat} 硬卧:{hard_sleep}"
                picked.append(f"{train_no}({start_t}-{arr_t}, {dur}, {seat_txt})")
                if len(picked) >= 5:
                    break
            if not picked:
                return f"12306 查询 {date_str} {o_name}→{d_name} 暂无符合条件的高铁/动车。"
            return f"12306 实时余票（{date_str} {o_name}→{d_name}，前 {len(picked)} 趟）：" + "；".join(picked)
    except Exception as exc:
        print(f"[12306 WARN] {exc}")
        return ""


# ==================== 3. 内置节假日 / 调休实时查询 ====================

def is_holiday_query(text: str) -> bool:
    return any(k in text for k in ("放假", "节假日", "调休", "补班", "法定", "下个假", "元旦", "春节", "清明", "五一", "端午", "中秋", "国庆", "倒计时", "工作日"))


async def query_holiday_from_text(text: str) -> str:
    import time
    today = dt.date.today()
    t_str = today.strftime("%Y-%m-%d")
    cache_key = f"hol:{t_str}"
    if len(_HOLIDAY_CACHE) > 32:
        _now_m = time.monotonic()
        for _k in [k for k, v in _HOLIDAY_CACHE.items() if _now_m - v[0] >= 3600]:
            _HOLIDAY_CACHE.pop(_k, None)
    cached = _HOLIDAY_CACHE.get(cache_key)
    if cached and (time.monotonic() - cached[0] < 3600):
        base_info = cached[1]
    else:
        parts = []
        try:
            client = _get_client()
            r1 = await client.get(f"https://timor.tech/api/holiday/next/{t_str}")
            if r1.status_code == 200:
                h = (r1.json() or {}).get("holiday") or {}
                if h.get("name"):
                    parts.append(f"下一个法定节假日是「{h['name']}」（{h.get('date', '')}），距今 {h.get('rest', '')} 天")
            r2 = await client.get(f"https://timor.tech/api/holiday/info/{t_str}")
            if r2.status_code == 200:
                tinfo = (r2.json() or {}).get("type") or {}
                if tinfo.get("name"):
                    parts.append(f"今天（{t_str}）是：{tinfo['name']}")
        except Exception as exc:
            print(f"[HOLIDAY WARN] {exc}")
        base_info = "；".join(parts)
        if base_info:
            _HOLIDAY_CACHE[cache_key] = (time.monotonic(), base_info)
    # 若用户问的是“明天/后天/某天放假或补班吗”
    extra = ""
    if any(k in text for k in ("明天", "后天", "大后天")) or re.search(r"\d{1,2}\s*月\s*\d{1,2}", text):
        td = _extract_date(text)
        if td != today:
            try:
                client = _get_client()
                r3 = await client.get(f"https://timor.tech/api/holiday/info/{td.strftime('%Y-%m-%d')}")
                if r3.status_code == 200:
                    j3 = r3.json() or {}
                    t3 = j3.get("type") or {}
                    h3 = j3.get("holiday") or {}
                    if h3.get("holiday") is False and h3.get("name"):
                        extra = f"；{td.strftime('%Y-%m-%d')} 为调休补班（{h3['name']}）"
                    elif t3.get("name"):
                        extra = f"；{td.strftime('%Y-%m-%d')} 是：{t3['name']}"
            except Exception:
                pass
    return (base_info + extra).strip("；")
