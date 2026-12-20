"""EchoSoul AI 高德地图官方 MCP 客户端（Streamable HTTP JSON-RPC，零额外依赖，2C2G 友好）。"""

import json
import re
from typing import Any, Dict, List, Optional, Tuple

import httpx

AMAP_MCP_BASE = "https://mcp.amap.com/mcp"
_HTTP_CLIENT: Optional[httpx.AsyncClient] = None


def _get_client() -> httpx.AsyncClient:
    global _HTTP_CLIENT
    if _HTTP_CLIENT is None or _HTTP_CLIENT.is_closed:
        _HTTP_CLIENT = httpx.AsyncClient(
            timeout=httpx.Timeout(12.0, connect=5.0),
            limits=httpx.Limits(max_connections=10, max_keepalive_connections=5, keepalive_expiry=60.0),
        )
    return _HTTP_CLIENT


def _build_url(api_key: str) -> str:
    return f"{AMAP_MCP_BASE}?key={(api_key or '').strip()}"


async def _rpc(api_key: str, method: str, params: Optional[Dict[str, Any]] = None, req_id: int = 1) -> Dict[str, Any]:
    key = (api_key or "").strip()
    if not key:
        raise ValueError("请先填写高德 API Key")
    client = _get_client()
    r = await client.post(
        _build_url(key),
        headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream"},
        json={"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}},
    )
    if r.status_code != 200:
        raise RuntimeError(f"高德 MCP HTTP {r.status_code}: {r.text[:160]}")
    data = r.json()
    if "error" in data:
        raise RuntimeError(f"高德 MCP 错误: {data['error']}")
    return data.get("result") or {}


async def list_tools(api_key: str) -> List[Dict[str, Any]]:
    res = await _rpc(api_key, "tools/list", {}, req_id=1)
    return list(res.get("tools") or [])


async def call_tool(api_key: str, tool_name: str, arguments: Dict[str, Any]) -> Any:
    res = await _rpc(api_key, "tools/call", {"name": tool_name, "arguments": arguments}, req_id=2)
    content = res.get("content") or []
    texts: List[str] = []
    for item in content:
        if isinstance(item, dict) and item.get("type") == "text":
            texts.append(item.get("text") or "")
    raw = "\n".join(texts).strip()
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except Exception:
        return raw


async def geocode(api_key: str, address: str, city: str = "") -> Optional[str]:
    args: Dict[str, Any] = {"address": address}
    if city:
        args["city"] = city
    res = await call_tool(api_key, "maps_geo", args)
    if isinstance(res, dict):
        # 兼容高德 MCP 不同返回层级
        for k in ("results", "return", "geocodes"):
            if isinstance(res.get(k), list) and res[k]:
                loc = res[k][0].get("location")
                if loc:
                    return str(loc)
        if res.get("location"):
            return str(res["location"])
    return None


async def fetch_weather(api_key: str, city: str) -> str:
    city = (city or "洛阳").strip()
    res = await call_tool(api_key, "maps_weather", {"city": city})
    if not isinstance(res, dict):
        return str(res)[:200] if res else ""
    forecasts = res.get("forecasts") or res.get("lives") or []
    if not forecasts:
        return ""
    f0 = forecasts[0]
    if "dayweather" in f0:
        return (
            f"{res.get('city', city)} {f0.get('date', '')}：白天{f0.get('dayweather', '')}"
            f"（最高 {f0.get('daytemp', '')}°C），夜间{f0.get('nightweather', '')}"
            f"（最低 {f0.get('nighttemp', '')}°C），风向{f0.get('daywind', '')}{f0.get('daypower', '')}级"
        )
    if "weather" in f0:
        return f"{f0.get('city', city)}当前天气：{f0.get('weather', '')}，{f0.get('temperature', '')}°C，湿度 {f0.get('humidity', '')}%"
    return json.dumps(f0, ensure_ascii=False)[:220]


def _extract_city(text: str, default_city: str) -> str:
    m = re.search(r"([\u4e00-\u9fa5]{2,5}?)(?:市|区|县)?(?:的)?(?:天气|气温|下雨|冷不冷|热不热)", text)
    if m:
        cand = m.group(1)
        for bad in ("今天", "明天", "后天", "现在", "这里", "那边", "外面", "请问", "查下", "看看", "一下", "帮我"):
            cand = cand.replace(bad, "")
        cand = cand.strip()
        if 2 <= len(cand) <= 4:
            return cand
    return default_city or "洛阳"


def is_map_or_poi_query(text: str) -> bool:
    kws = (
        "附近", "周边", "好吃", "烧烤", "火锅", "咖啡", "奶茶", "餐厅", "饭店", "小吃",
        "药店", "医院", "加油站", "酒店", "宾馆", "超市", "便利店", "银行", "停车场", "景点", "好玩",
        "怎么走", "路线", "导航", "多远", "距离", "多久能到", "开车去", "步行去", "骑车去", "坐公交", "坐地铁", "堵不堵",
    )
    return any(k in text for k in kws)


def _extract_route(text: str) -> Optional[Tuple[str, str, str]]:
    """提取 (起点, 终点, 出行方式)。兼容口语重复、填充词（“那个”“然后”“需要多远”）以及无“从”字句式。"""
    mode = "driving"
    if any(k in text for k in ("步行", "走路", "走过去")):
        mode = "walking"
    elif any(k in text for k in ("骑车", "骑行", "单车", "电动车")):
        mode = "bicycling"
    elif any(k in text for k in ("公交", "地铁", "坐车", "高铁")):
        mode = "transit"
    # 清理口语填充词
    clean = re.sub(r"(?:你帮我看一下|帮我看一下|帮我查一下|查一下|看一下|那个|然后|请问)", "", text)
    clean = re.sub(r"[，。！？?、啊呢吧呀啦哦]", "", clean).strip()
    # 1) 优先匹配“从 A 到/去 B”，使用最后一段有效的“从...到...”防止口语重复干扰
    matches = re.findall(r"从([^到去从]{1,24}?)(?:到|去)([^从要多怎需]{2,24})", clean)
    if matches:
        o_raw, d_raw = matches[-1]
        orig = re.sub(r"(?:开车|步行|走路|骑车|骑行|坐公交|坐地铁|打车|出发)+$", "", o_raw).strip()
        dest = re.sub(r"(?:的?距离|需要多远|要多远|有多远|多远|怎么走|多久能到|需要多久|要多久|多久|路线|导航|堵不堵|需)+$", "", d_raw).strip()
        if orig and dest:
            return orig, dest, mode
    # 2) 无“从”字句式：“我现在去洛阳站怎么走”“去洛阳站多远”
    m2 = re.search(r"(?:我现在|这里|出发|现在)?(?:开车|步行|走路|骑车|坐公交|坐地铁|打车)?去([^要多怎]{2,20}?)(?:的?距离|需要多远|要多远|有多远|多远|怎么走|多久能到|需要多久|要多久|多久|路线|导航|堵不堵)", clean)
    if m2:
        dest = m2.group(1).strip()
        if dest:
            return "当前位置", dest, mode
    return None


def _fmt_duration(sec_val: Any) -> str:
    try:
        sec = int(float(sec_val))
    except Exception:
        return ""
    mins = max(1, round(sec / 60))
    if mins >= 60:
        return f"{mins // 60} 小时 {mins % 60} 分钟"
    return f"{mins} 分钟"


def _fmt_distance(m_val: Any) -> str:
    try:
        m = float(m_val)
    except Exception:
        return ""
    if m >= 1000:
        return f"{m / 1000:.1f} 公里"
    return f"{int(m)} 米"


async def regeocode(api_key: str, location: str) -> str:
    res = await call_tool(api_key, "maps_regeocode", {"location": location})
    if isinstance(res, dict):
        if res.get("formatted_address"):
            return str(res["formatted_address"])
        rc = res.get("regeocode") or {}
        if isinstance(rc, dict) and rc.get("formatted_address"):
            return str(rc["formatted_address"])
        addr_comp = rc.get("addressComponent") if isinstance(rc, dict) and rc.get("addressComponent") else res
        if isinstance(addr_comp, dict):
            parts = [addr_comp.get("province"), addr_comp.get("city"), addr_comp.get("district"), addr_comp.get("township")]
            s = "".join(str(p) for p in parts if p and isinstance(p, str))
            if s:
                return s
    return ""


async def query_direction(
    api_key: str,
    origin_name: str,
    dest_name: str,
    mode: str = "driving",
    city: str = "",
    home_location: str = "",
) -> str:
    _is_here = any(k in origin_name for k in ("我", "这里", "这儿", "当前", "现在", "家", "出发"))
    if _is_here and home_location:
        o_loc = home_location
    else:
        o_loc = await geocode(api_key, origin_name, city)
    d_loc = await geocode(api_key, dest_name, city)
    # 容错：若高德地理编码失败，自动用城市前缀再试一次
    if not o_loc and city and not origin_name.startswith(city):
        o_loc = await geocode(api_key, f"{city}{origin_name}", city)
    if not d_loc and city and not dest_name.startswith(city):
        d_loc = await geocode(api_key, f"{city}{dest_name}", city)
    if not o_loc or not d_loc:
        return f"高德暂时没精准定位到「{origin_name}」或「{dest_name}」，可以再说具体一点的地名。"
    tool_map = {
        "driving": "maps_direction_driving",
        "walking": "maps_direction_walking",
        "bicycling": "maps_direction_bicycling",
        "transit": "maps_direction_transit_integrated",
    }
    tname = tool_map.get(mode, "maps_direction_driving")
    args: Dict[str, Any] = {"origin": o_loc, "destination": d_loc}
    if mode == "transit" and city:
        args["city"] = city
        args["cityd"] = city
    res = await call_tool(api_key, tname, args)
    if isinstance(res, dict):
        paths = res.get("paths") or res.get("transits") or []
        if isinstance(res.get("route"), dict):
            paths = res["route"].get("paths") or res["route"].get("transits") or paths
        if paths:
            p0 = paths[0]
            dist = _fmt_distance(p0.get("distance"))
            dur = _fmt_duration(p0.get("duration") or (p0.get("cost") or {}).get("duration"))
            mode_zh = {"driving": "驾车", "walking": "步行", "bicycling": "骑行", "transit": "公共交通"}.get(mode, "驾车")
            return f"从「{origin_name}」到「{dest_name}」{mode_zh}：约 {dist}，预计耗时 {dur}。"
    return f"已查询从「{origin_name}」到「{dest_name}」路线，但返回格式较简略。"


async def query_poi(api_key: str, text: str, default_city: str = "洛阳", home_location: str = "") -> str:
    kw = text
    for pat in (r"帮我(?:查|找|搜)(?:一下)?", r"请问", r"有没有", r"附近(?:有什么)?", r"周边(?:有什么)?", r"推荐(?:一家|几个|一下)?", r"在哪(?:里|儿)?", r"[，。！？?、]"):
        kw = re.sub(pat, "", kw)
    kw = kw.strip()[:16] or "美食"
    if home_location and any(k in text for k in ("附近", "周边")):
        res = await call_tool(api_key, "maps_around_search", {"keywords": kw, "location": home_location, "radius": "3000"})
    else:
        args: Dict[str, Any] = {"keywords": kw}
        if default_city:
            args["city"] = default_city
        res = await call_tool(api_key, "maps_text_search", args)
    pois = []
    if isinstance(res, dict):
        pois = res.get("pois") or []
    if not pois:
        return ""
    lines = []
    for p in pois[:4]:
        name = p.get("name") or ""
        addr = p.get("address") or ""
        if name:
            lines.append(f"{name}（{addr}）" if addr else name)
    return f"高德搜索「{default_city} · {kw}」结果：" + "；".join(lines)


async def auto_query(api_key: str, user_text: str, default_city: str = "洛阳", home_location: str = "") -> str:
    try:
        rt = _extract_route(user_text)
        if rt:
            o_name, d_name, mode = rt
            return await query_direction(api_key, o_name, d_name, mode=mode, city=default_city, home_location=home_location)
        if is_map_or_poi_query(user_text):
            return await query_poi(api_key, user_text, default_city=default_city, home_location=home_location)
    except Exception as exc:
        print(f"[AMAP-MCP WARN] {exc}")
    return ""


async def fetch_weather_from_text(api_key: str, user_text: str, default_city: str = "洛阳") -> str:
    try:
        city = _extract_city(user_text, default_city)
        return await fetch_weather(api_key, city)
    except Exception as exc:
        print(f"[AMAP-MCP WEATHER WARN] {exc}")
        return ""
