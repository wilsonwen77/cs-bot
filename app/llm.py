"""LLM 呼叫層：統一介面包住模型，日後換廠商只改這個檔案。

DeepSeek 提供 OpenAI 相容的 API，所以直接用 openai 套件指向它的 base_url 即可。
要換成 Qwen（阿里雲百煉）或 Gemini 也只需改 config 的 base_url 與 model 名稱。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from typing import AsyncIterator
from urllib.parse import urlsplit

import httpx
from openai import AsyncOpenAI

from . import http_client
from .config import settings
from .usage_ledger import (UsageContext, UsageTransitionInvalid, begin, fail,
                           mark_dispatched, succeed)

logger = logging.getLogger(__name__)

_client = AsyncOpenAI(
    api_key=settings.llm_api_key or "unset",
    base_url=settings.llm_base_url,
    max_retries=0,
    timeout=20.0,
)

_JSON_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.MULTILINE)


class ProviderCallFailed(RuntimeError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(f"PROVIDER_CALL_FAILED:{code}")


def configured_provider_code(base_url: str) -> str:
    host = (urlsplit(base_url).hostname or "").lower()
    if host in {"127.0.0.1", "localhost"} and "11434" in (urlsplit(base_url).netloc or ""):
        return "ollama"
    if host == "api.deepseek.com" or host.endswith(".deepseek.com"):
        return "deepseek"
    if "dashscope" in host or host.endswith(".aliyuncs.com"):
        return "qwen"
    if host == "generativelanguage.googleapis.com" or host.endswith(".googleapis.com"):
        return "gemini"
    if host == "api.openai.com" or host.endswith(".openai.com"):
        return "openai"
    return "openai-compatible"


def configured_llm_provider() -> str:
    return (settings.llm_provider or "openai-compatible").strip().lower()


def _use_ollama_native() -> bool:
    return configured_llm_provider() in {"ollama", "ollama-native", "qwen-local"}


def _use_ollama_hybrid() -> bool:
    return configured_llm_provider() in {"hybrid", "ollama-hybrid", "qwen-hybrid"}


def _ollama_model_for(requested_model: str | None) -> str:
    if not requested_model:
        return settings.ollama_model_flash
    if requested_model == settings.model_pro:
        return settings.ollama_model_pro
    if requested_model == settings.model_flash or requested_model.startswith("deepseek"):
        return settings.ollama_model_flash
    return requested_model


def normalize_provider_error(exc: BaseException) -> str:
    name = type(exc).__name__.lower()
    status = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(getattr(exc, "response", None), "status_code", None)
    if isinstance(exc, TimeoutError) or "timeout" in name:
        return "timeout"
    if "cancel" in name:
        return "cancelled"
    if status in (401, 403) or "auth" in name:
        return "auth"
    if status == 429 or "ratelimit" in name or "rate_limit" in name:
        return "rate_limit"
    if isinstance(status, int) and 400 <= status < 500:
        return "provider_4xx"
    if isinstance(status, int) and status >= 500:
        return "provider_5xx"
    if "connect" in name or "network" in name:
        return "network"
    return "invalid_response"


def _usage_fields(resp) -> tuple[str, dict]:
    usage = getattr(resp, "usage", None)
    if usage is None:
        return "not_reported", {}
    prompt_details = getattr(usage, "prompt_tokens_details", None)
    completion_details = getattr(usage, "completion_tokens_details", None)
    cached_tokens = getattr(prompt_details, "cached_tokens", None)
    if cached_tokens is None:
        cached_tokens = getattr(usage, "prompt_cache_hit_tokens", None)
    fields = {
        "input_tokens": getattr(usage, "prompt_tokens", None),
        "output_tokens": getattr(usage, "completion_tokens", None),
        "cached_input_tokens": cached_tokens,
        "reasoning_tokens": getattr(completion_details, "reasoning_tokens", None),
    }
    if all(value is None for value in fields.values()):
        return "not_reported", {}
    return "reported", fields


async def _metered_create(usage_context: UsageContext, operation: str, requested_model: str, **kwargs):
    event_id = await begin(
        usage_context, operation, configured_provider_code(settings.llm_base_url), requested_model)
    if not await mark_dispatched(usage_context, event_id):
        raise UsageTransitionInvalid("USAGE_DISPATCH_TRANSITION_INVALID")
    started = time.monotonic()
    # 思考強度只在有設定時才傳。空字串＝完全不傳＝回到供應商預設。
    # 供應商認的是 reasoning_effort，實測過另外三種寫法：
    #   thinking={"type":"disabled"}      SDK 直接 TypeError
    #   reasoning_effort="minimal"        思考仍有 89 tok，沒關掉
    #   extra_body enable_thinking=False  思考仍有 54 tok，沒關掉
    # 只有 reasoning_effort="none" 真的歸零（也是最快的：890ms 對基準 3,230ms）。
    if settings.llm_reasoning_effort:
        kwargs.setdefault("reasoning_effort", settings.llm_reasoning_effort)
    try:
        resp = await _client.chat.completions.create(model=requested_model, **kwargs)
    except asyncio.CancelledError as exc:
        await fail(usage_context, event_id, "cancelled",
                   latency_ms=int((time.monotonic() - started) * 1000))
        raise
    except Exception as exc:
        code = normalize_provider_error(exc)
        await fail(usage_context, event_id, code,
                   latency_ms=int((time.monotonic() - started) * 1000))
        raise ProviderCallFailed(code) from None
    usage_state, token_fields = _usage_fields(resp)
    choice = resp.choices[0] if getattr(resp, "choices", None) else None
    await succeed(
        usage_context, event_id,
        actual_model=getattr(resp, "model", None),
        usage_state=usage_state,
        latency_ms=int((time.monotonic() - started) * 1000),
        finish_reason=getattr(choice, "finish_reason", None),
        provider_request_id=getattr(resp, "id", None),
        **token_fields,
    )
    return resp


async def _ollama_native_chat(
    usage_context: UsageContext,
    operation: str,
    requested_model: str,
    messages: list[dict],
    *,
    temperature: float,
    max_tokens: int,
    json_mode: bool = False,
    timeout_sec: float | None = None,
) -> str:
    actual_model = _ollama_model_for(requested_model)
    event_id = await begin(usage_context, operation, "ollama", actual_model)
    if not await mark_dispatched(usage_context, event_id):
        raise UsageTransitionInvalid("USAGE_DISPATCH_TRANSITION_INVALID")

    started = time.monotonic()
    payload = {
        "model": actual_model,
        "messages": messages,
        "stream": False,
        "think": settings.ollama_think,
        "keep_alive": settings.ollama_keep_alive,
        "options": {
            "temperature": temperature,
            "num_ctx": settings.ollama_num_ctx,
            "num_predict": min(max_tokens, settings.ollama_num_predict),
            "num_thread": settings.ollama_num_thread,
        },
    }
    if json_mode:
        payload["format"] = "json"

    try:
        # 共用連線池。實測每次重建要 307ms、共用只要 30ms——
        # 那 277ms 差額是連線建立成本，跟模型推論一點關係都沒有。
        resp = await http_client.get_client().post(
            f"{settings.ollama_base_url}/api/chat", json=payload,
            # 預設是前台那條路的 8 秒。非即時的內部工作可以自己指定更長的，
            # 否則長對話會被砍在 HTTP 層——呼叫端的 asyncio 逾時再寬也沒用。
            timeout=timeout_sec or settings.ollama_timeout_sec)
        resp.raise_for_status()
        body = resp.json()
        raw = ((body.get("message") or {}).get("content") or "").strip()
        if not raw:
            raise ProviderCallFailed("invalid_response")
    except asyncio.CancelledError:
        await fail(
            usage_context, event_id, "cancelled",
            latency_ms=int((time.monotonic() - started) * 1000),
        )
        raise
    except ProviderCallFailed as exc:
        await fail(
            usage_context, event_id, exc.code,
            latency_ms=int((time.monotonic() - started) * 1000),
        )
        raise
    except Exception as exc:
        code = normalize_provider_error(exc)
        await fail(
            usage_context, event_id, code,
            latency_ms=int((time.monotonic() - started) * 1000),
        )
        raise ProviderCallFailed(code) from None

    prompt_tokens = body.get("prompt_eval_count")
    output_tokens = body.get("eval_count")
    token_fields = {}
    usage_state = "not_reported"
    if prompt_tokens is not None or output_tokens is not None:
        usage_state = "reported"
        token_fields = {
            "input_tokens": prompt_tokens,
            "output_tokens": output_tokens,
        }
    await succeed(
        usage_context, event_id,
        actual_model=body.get("model") or actual_model,
        usage_state=usage_state,
        latency_ms=int((time.monotonic() - started) * 1000),
        finish_reason=body.get("done_reason"),
        provider_request_id=None,
        **token_fields,
    )
    return raw


async def _complete_via_ollama_or_fallback(
    usage_context: UsageContext,
    operation: str,
    requested_model: str,
    messages: list[dict],
    *,
    temperature: float,
    max_tokens: int,
    json_mode: bool = False,
) -> str:
    try:
        return await _ollama_native_chat(
            usage_context, operation, requested_model, messages,
            temperature=temperature, max_tokens=max_tokens, json_mode=json_mode,
        )
    except ProviderCallFailed:
        if not _use_ollama_hybrid():
            raise
    resp = await _metered_create(
        usage_context, operation, requested_model,
        messages=messages,
        temperature=temperature,
        max_tokens=max_tokens,
        **({"response_format": {"type": "json_object"}} if json_mode else {}),
    )
    return (resp.choices[0].message.content or "").strip()


async def complete(
    system: str,
    messages: list[dict],
    *,
    model: str | None = None,
    temperature: float = 0.2,
    max_tokens: int = 800,
    usage_context: UsageContext,
    operation: str,
) -> str:
    """一般文字補全。temperature 預設壓低——客服要的是穩定，不是創意。"""
    requested_model = model or settings.model_flash
    messages_with_system = [{"role": "system", "content": system}, *messages]
    if _use_ollama_native() or _use_ollama_hybrid():
        return await _complete_via_ollama_or_fallback(
            usage_context, operation, requested_model, messages_with_system,
            temperature=temperature, max_tokens=max_tokens,
        )
    resp = await _metered_create(
        usage_context, operation, requested_model,
        messages=messages_with_system,
        temperature=temperature,
        max_tokens=max_tokens,
    )
    return (resp.choices[0].message.content or "").strip()


async def complete_json(
    system: str,
    messages: list[dict],
    *,
    model: str | None = None,
    max_tokens: int = 1600,
    usage_context: UsageContext,
    operation: str,
) -> dict:
    """要求模型輸出 JSON 並解析。解析失敗時回傳保守結果（視同無法回答）。

    max_tokens 為什麼是 1600 而不是 800：
        中文一字約一 token，而答案還要包在 JSON 裡（多出欄位名與引號）。
        800 對隱私權政策這類長答案會截斷在 JSON 中間 → 解析失敗 →
        被判定成「答不出來」而轉真人。客戶明明有答案卻被轉走，
        而且那一次 API 費用照付。2026-08-04 評測時實際踩到。
    """
    requested_model = model or settings.model_flash
    messages_with_system = [{"role": "system", "content": system}, *messages]
    if _use_ollama_native() or _use_ollama_hybrid():
        raw = await _complete_via_ollama_or_fallback(
            usage_context, operation, requested_model, messages_with_system,
            temperature=0.1, max_tokens=max_tokens, json_mode=True,
        )
        return parse_json_safely(raw)
    resp = await _metered_create(
        usage_context, operation, requested_model,
        messages=messages_with_system,
        temperature=0.1,
        max_tokens=max_tokens,
        response_format={"type": "json_object"},
    )
    choice = resp.choices[0]
    raw = (choice.message.content or "").strip()

    # 截斷與「模型亂講」是兩種完全不同的問題，log 必須分得開，
    # 否則會像這次一樣，把「答案太長」誤診成「模型輸出格式錯誤」。
    if choice.finish_reason == "length":
        logger.warning(
            "回答被 max_tokens=%d 截斷（品牌內容可能偏長，考慮調高或要求模型精簡）",
            max_tokens,
        )
    return parse_json_safely(raw)


async def complete_json_local_qwen(
    system: str,
    messages: list[dict],
    *,
    max_tokens: int = 220,
    usage_context: UsageContext,
    operation: str = "llm_chitchat",
    model: str | None = None,
    timeout_sec: float | None = None,
) -> dict:
    """Use the local Qwen short-answer model regardless of the global provider.

    This is intentionally separate from `complete_json()`: production can keep
    DeepSeek/OpenAI-compatible as the main provider while the arbitration layer
    tries a bounded local Qwen candidate for safe short replies only.

    `model` 讓非即時的內部工作挑比較大的本機模型。預設仍是 `ollama_model_flash`，
    前台那幾條路徑一個字都不用改。加這個參數的理由是實測出來的
    （2026-09-06，21 場正式庫真實對話）：顧客卡分類在 3B 上會**編造**——
    一場只有 20 個「嗨」的對話被判成「電商顧客／訂單查詢」；
    同一份提示詞換 qwen3:4b 就正確地回空陣列。
    非即時工作慢兩秒沒人在等，判錯卻會讓客服照錯的方向接手。
    """
    raw = await _ollama_native_chat(
        usage_context,
        operation,
        model or settings.ollama_model_flash,
        [{"role": "system", "content": system}, *messages],
        temperature=0.2,
        max_tokens=max_tokens,
        json_mode=True,
        timeout_sec=timeout_sec,
    )
    return parse_json_safely(raw)


def parse_json_safely(raw: str) -> dict:
    """模型偶爾會把 JSON 包在 markdown 圍籬裡，或前後多講一句話。

    解析不出來時「寧可判定無法回答」，不要嘗試從自由文字裡硬撈答案——
    那正是幻覺溜出去的路徑。
    """
    if not raw:
        return {"answerable": False, "answer": "", "cited_chunk_ids": [], "confidence": 0.0}

    cleaned = _JSON_FENCE.sub("", raw).strip()
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        pass

    # 退一步：抓第一個 { 到最後一個 } 之間的內容
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start != -1 and end > start:
        try:
            return json.loads(cleaned[start : end + 1])
        except json.JSONDecodeError:
            pass

    logger.warning("模型輸出無法解析為 JSON，保守判定為無法回答（內容不寫入 log）")
    return {"answerable": False, "answer": "", "cited_chunk_ids": [], "confidence": 0.0}


async def stream(
    system: str,
    messages: list[dict],
    *,
    model: str | None = None,
    temperature: float = 0.2,
) -> AsyncIterator[str]:
    """串流輸出，給網站 widget 用（LINE 不支援串流）。"""
    resp = await _client.chat.completions.create(
        model=model or settings.model_flash,
        messages=[{"role": "system", "content": system}, *messages],
        temperature=temperature,
        stream=True,
    )
    async for chunk in resp:
        delta = chunk.choices[0].delta.content
        if delta:
            yield delta
