import json
import re
from typing import Any, Dict, List, Optional

import httpx


def parse_llm_json(raw: str) -> Dict[str, Any]:
    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            action = str(obj.get("action", "continue")).strip().lower()
            if action not in ("continue", "sleep"):
                action = "continue"
            reply = str(obj.get("reply", "")).strip()
            if not reply:
                reply = "好嘞，我先退下歇着啦。" if action == "sleep" else "我在呢，你接着说。"
            memory_add = obj.get("memory_add")
            memory_add = memory_add.strip() if isinstance(memory_add, str) and memory_add.strip() else None
            reminder_add = obj.get("reminder_add")
            if not (isinstance(reminder_add, dict) and reminder_add.get("time") and reminder_add.get("text")):
                reminder_add = None
            inst = [str(x).strip() for x in (obj.get("instructions") or []) if str(x).strip()]
            return {
                "reply": reply,
                "emotion": str(obj.get("emotion", "thinking")).strip() or "thinking",
                "instructions": inst or ["温柔自然"],
                "action": action,
                "memory_add": memory_add,
                "reminder_add": reminder_add,
            }
    except json.JSONDecodeError:
        pass
    if text.startswith("{") and ('"action"' in text or '"emotion"' in text):
        return {
            "reply": "嗯，我在呢，你接着说。",
            "emotion": "neutral",
            "instructions": ["温柔自然"],
            "action": "sleep" if '"sleep"' in text else "continue",
            "memory_add": None,
            "reminder_add": None,
        }
    if not text:
        return {
            "reply": "嗯，我在呢，刚才没接上话，你再说一次好吗？",
            "emotion": "neutral",
            "instructions": ["温柔自然"],
            "action": "continue",
            "memory_add": None,
            "reminder_add": None,
        }
    return {
        "reply": text,
        "emotion": "thinking",
        "instructions": ["温柔自然"],
        "action": "continue",
        "memory_add": None,
        "reminder_add": None,
    }


def _apply_thinking_depth(body: Dict[str, Any], provider: str, depth: str) -> None:
    """按不同厂商映射思考深度参数（off / low / medium / high）。"""
    d = (depth or "off").lower()
    if d == "off":
        if provider == "qwen":
            body["enable_thinking"] = False
        elif provider == "deepseek":
            # DeepSeek V4.1-Flash 默认开启思考（会多出 ~800ms+ reasoning_tokens），显式关闭后直降到 ~265ms！
            body["thinking"] = {"type": "disabled"}
        return
    if provider in ("openai", "gemini", "custom"):
        body["reasoning_effort"] = d
    elif provider == "qwen":
        body["enable_thinking"] = True
        body["thinking_budget"] = {"low": 512, "medium": 1536, "high": 4096}.get(d, 1024)
    elif provider == "deepseek":
        body["thinking"] = {"type": "enabled"}
        if "reasoner" in str(body.get("model", "")):
            body.pop("temperature", None)


_LLM_HTTP_CLIENT: Optional[httpx.AsyncClient] = None


def _get_llm_client() -> httpx.AsyncClient:
    """复用长连接池调用 DeepSeek/Qwen/OpenAI，省掉每轮 200~450ms TCP/TLS 握手。"""
    global _LLM_HTTP_CLIENT
    if _LLM_HTTP_CLIENT is None or _LLM_HTTP_CLIENT.is_closed:
        _LLM_HTTP_CLIENT = httpx.AsyncClient(
            timeout=45.0,
            limits=httpx.Limits(max_keepalive_connections=6, keepalive_expiry=90.0),
        )
    return _LLM_HTTP_CLIENT


async def chat_completion_stream(
    llm_cfg: Dict[str, Any],
    messages: List[Dict[str, str]],
):
    """流式输出纯文本 token（OpenAI 兼容 SSE），用于超低延迟首句 TTS 边生成边播。"""
    api_key = (llm_cfg.get("api_key") or "").strip()
    if not api_key:
        raise RuntimeError(f"请先在「模型与接口中心」填写 {llm_cfg.get('name', '当前模型')} 的 API Key")

    provider = (llm_cfg.get("provider") or "deepseek").lower()
    base_url = (llm_cfg.get("base_url") or "https://api.deepseek.com").rstrip("/")
    model = (llm_cfg.get("model") or "deepseek-chat").strip()
    max_tokens = int(llm_cfg.get("max_tokens") or 600)
    temperature = float(llm_cfg.get("temperature") if llm_cfg.get("temperature") is not None else 0.75)

    body: Dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "stream": True,
    }
    _apply_thinking_depth(body, provider, llm_cfg.get("thinking_depth", "off"))
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    url = f"{base_url}/chat/completions"

    client = _get_llm_client()
    async with client.stream("POST", url, headers=headers, json=body) as resp:
        if resp.status_code != 200:
            err = (await resp.aread()).decode("utf-8", errors="ignore")
            raise RuntimeError(f"{provider} 流式请求失败({resp.status_code})：{err[:200]}")
        async for line in resp.aiter_lines():
            if not line or not line.startswith("data:"):
                continue
            data_str = line[5:].strip()
            if data_str == "[DONE]":
                break
            try:
                chunk = json.loads(data_str)
                delta = ((chunk.get("choices") or [{}])[0].get("delta") or {}).get("content") or ""
                if delta:
                    yield delta
            except json.JSONDecodeError:
                continue


async def chat_completion_json(
    llm_cfg: Dict[str, Any],
    messages: List[Dict[str, str]],
) -> Dict[str, Any]:
    api_key = (llm_cfg.get("api_key") or "").strip()
    if not api_key:
        raise RuntimeError(f"请先在「模型与接口中心」填写 {llm_cfg.get('name', '当前模型')} 的 API Key")

    provider = (llm_cfg.get("provider") or "deepseek").lower()
    base_url = (llm_cfg.get("base_url") or "https://api.deepseek.com").rstrip("/")
    model = (llm_cfg.get("model") or "deepseek-chat").strip()
    max_tokens = int(llm_cfg.get("max_tokens") or 800)
    temperature = float(llm_cfg.get("temperature") if llm_cfg.get("temperature") is not None else 0.65)
    depth = llm_cfg.get("thinking_depth") or "off"

    body: Dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "response_format": {"type": "json_object"},
        "stream": False,
    }
    _apply_thinking_depth(body, provider, depth)

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    endpoint = f"{base_url}/chat/completions"
    async with httpx.AsyncClient(timeout=45.0) as client:
        resp = await client.post(endpoint, json=body, headers=headers)
        if resp.status_code != 200:
            # 部分兼容端不支持 response_format，自动降级重试
            body.pop("response_format", None)
            resp = await client.post(endpoint, json=body, headers=headers)
        if resp.status_code != 200:
            raise RuntimeError(f"{provider} 调用失败 ({resp.status_code}): {resp.text[:300]}")
        data = resp.json()
        raw = (data["choices"][0]["message"].get("content") or "").strip()
        if not raw:
            plain_body = {
                "model": model,
                "messages": messages,
                "temperature": temperature,
                "max_tokens": min(max_tokens, 400),
                "stream": False,
            }
            r2 = await client.post(endpoint, json=plain_body, headers=headers)
            if r2.status_code == 200:
                raw = (r2.json()["choices"][0]["message"].get("content") or "").strip()
        return parse_llm_json(raw)


async def test_llm_connectivity(llm_cfg: Dict[str, Any]) -> str:
    res = await chat_completion_json(
        llm_cfg,
        [
            {"role": "system", "content": '请严格返回JSON：{"action":"continue","emotion":"happy","instructions":["轻快自然"],"reply":"用一句简短中文打招呼"}'},
            {"role": "user", "content": "测试连通性"},
        ],
    )
    return res["reply"]
