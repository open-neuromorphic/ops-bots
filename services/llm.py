import asyncio
import json
import logging
import re
import time
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence
import aiohttp
from pydantic import BaseModel

import config
from models.requests import LLMRequest, LLMUsageRecord
from services.http import get_session
from services.llm_usage import estimate_cost_usd, record_usage

logger = logging.getLogger(__name__)

_model_cooldown_until: dict[str, float] = {}
_DEPRECATED_MODELS = {"gemini-3.5-flash", "gemini-2.5-flash", "gemini-2.5-pro", "gemini-4-argon"}
_RETRYABLE_STATUSES = {429, 500, 502, 503, 504, 404}


class TaskType(Enum):
    STRONG = "strong"
    FAST = "fast"


class LLMResponse(BaseModel):
    content: str
    model_used: str
    model_id: str = ""
    thinking_level: Optional[str] = None
    service_tier: str = "standard"
    tool_calls: Optional[List[Dict[str, Any]]] = None
    input_tokens: int = 0
    output_tokens: int = 0
    estimated_cost_usd: float = 0.0


class LLMRequestCancelled(RuntimeError):
    """Raised when a caller cancels an in-flight retry/backoff sleep."""


class GeminiAPIError(RuntimeError):
    def __init__(
        self,
        status: int,
        model: str,
        message: str,
        retry_after: float | None = None,
        is_daily_quota: bool = False,
    ):
        self.status = status
        self.model = model
        self.message = message
        self.retry_after = retry_after
        self.is_daily_quota = is_daily_quota
        super().__init__(f"Gemini {model} HTTP {status}: {message}")


def clear_model_cooldowns() -> None:
    _model_cooldown_until.clear()


async def _sleep_cancellable(seconds: float, cancel_event: asyncio.Event | None) -> bool:
    """Sleeps up to `seconds`. Returns True if interrupted by cancel_event."""
    if seconds <= 0:
        return bool(cancel_event and cancel_event.is_set())
    if cancel_event is None:
        await asyncio.sleep(seconds)
        return False
    try:
        await asyncio.wait_for(cancel_event.wait(), timeout=seconds)
        return True
    except asyncio.TimeoutError:
        return False


def resolve_thinking_level(model: str, requested: Optional[str], task_type: str) -> str:
    lvl = (requested or (
        config.LLM_STRONG_THINKING_LEVEL if task_type == TaskType.STRONG.value else config.LLM_FAST_THINKING_LEVEL
    )).lower().strip()

    m = (model or "").lower()
    if m.startswith("gemini-4-"):
        if lvl == "minimal":
            return "LOW"
        if lvl in ("low", "medium", "high", "xhigh"):
            return lvl.upper()
        return "HIGH"

    if "gemini-3.8-flash" in m or "gemini-3.1-pro" in m:
        if lvl == "xhigh":
            return "HIGH"
        if lvl == "minimal":
            return "LOW"
        if lvl in ("low", "medium", "high"):
            return lvl.upper()
        return "HIGH"

    if lvl == "xhigh":
        return "HIGH"
    if lvl in ("minimal", "low", "medium", "high"):
        return lvl.upper()
    return "HIGH"


def get_gemini_model_chain(task_type: str) -> list[str]:
    extras = [m.strip() for m in getattr(config, "LLM_EXTRA_FALLBACK_MODELS", "").split(",") if m.strip()]
    if task_type == TaskType.STRONG.value:
        raw_chain = [config.LLM_STRONG_MODEL, config.LLM_STRONG_FALLBACK_MODEL] + extras
    else:
        raw_chain = [config.LLM_FAST_MODEL, config.LLM_STRONG_FALLBACK_MODEL] + extras + [config.LLM_STRONG_MODEL]

    chain: list[str] = []
    for m in raw_chain:
        name = (m or "").strip()
        if not name or name in chain:
            continue
        if name in _DEPRECATED_MODELS:
            logger.warning(f"Configured Gemini model '{name}' is deprecated; update secrets/.env.")
        chain.append(name)
    return chain


def _parse_gemini_error(status: int, model: str, headers: Any, err_text: str) -> GeminiAPIError:
    retry_after: float | None = None
    if headers:
        ra = headers.get("Retry-After")
        if ra:
            try:
                retry_after = float(ra)
            except ValueError:
                pass

    if retry_after is None:
        m_delay = re.search(r'"retryDelay"\s*:\s*"([0-9.]+)s"', err_text)
        if m_delay:
            try:
                retry_after = float(m_delay.group(1))
            except ValueError:
                pass

    lower = err_text.lower()
    is_daily = (
        status == 429
        and (
            "perday" in lower
            or "rpd" in lower
            or "requestsperday" in lower
            or (retry_after is not None and retry_after > 120)
        )
    )
    return GeminiAPIError(
        status=status,
        model=model,
        message=err_text[:600],
        retry_after=retry_after,
        is_daily_quota=is_daily,
    )


def _clean_gemini_schema(schema: dict, defs: dict = None) -> dict:
    if defs is None:
        defs = schema.get("$defs", {})

    if isinstance(schema, dict):
        if "$ref" in schema:
            ref_key = schema["$ref"].split("/")[-1]
            resolved = defs.get(ref_key, {}).copy()
            return _clean_gemini_schema(resolved, defs)

        cleaned = {}
        for k, v in schema.items():
            if k in ("$defs", "title", "default", "additionalProperties"):
                continue

            if k == "anyOf" and isinstance(v, list):
                types = [t.get("type") for t in v if isinstance(t, dict) and "type" in t]
                if "null" in types:
                    non_null = [t for t in types if t != "null"]
                    if non_null:
                        cleaned["type"] = non_null[0]
                        cleaned["nullable"] = True
                    continue
                if types:
                    cleaned["type"] = types[0]
                    continue

            cleaned[k] = _clean_gemini_schema(v, defs)

        if "type" in cleaned and isinstance(cleaned["type"], str):
            cleaned["type"] = cleaned["type"].upper()

        return cleaned
    elif isinstance(schema, list):
        return [_clean_gemini_schema(item, defs) for item in schema]
    return schema


def _extract_gemini_text(data: dict, model: str) -> str:
    candidates = data.get("candidates") or []
    if not candidates:
        raise RuntimeError(f"Gemini {model} returned no candidates: {json.dumps(data)[:400]}")

    first = candidates[0]
    parts = (first.get("content") or {}).get("parts") or []
    text_chunks = [
        p["text"]
        for p in parts
        if isinstance(p, dict) and p.get("text") is not None and not p.get("thought")
    ]
    if not text_chunks:
        reason = first.get("finishReason", "UNKNOWN")
        raise RuntimeError(f"Gemini {model} returned no text parts (finishReason={reason}).")
    return "".join(text_chunks)


async def _call_gemini(
    request: LLMRequest,
    model_override: str | None = None,
    thinking_override: str | None = None,
    has_fallback: bool = False,
) -> LLMResponse:
    if not config.GEMINI_API_KEY:
        raise ValueError("GEMINI_API_KEY is not set.")

    model = model_override or request.model_override or (
        config.LLM_STRONG_MODEL if request.task_type == TaskType.STRONG.value else config.LLM_FAST_MODEL
    )
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

    contents = []
    if request.conversation:
        for msg in request.conversation:
            contents.append({"role": msg.role, "parts": [{"text": msg.content}]})

    parts = []
    if request.multimodal_data:
        for media in request.multimodal_data:
            parts.append({
                "inlineData": {
                    "mimeType": media["mime_type"],
                    "data": media["data"],
                }
            })

    parts.append({"text": request.prompt})
    contents.append({"role": "user", "parts": parts})

    payload: Dict[str, Any] = {"contents": contents}
    if request.system:
        payload["systemInstruction"] = {"parts": [{"text": request.system}]}

    effective_thinking = resolve_thinking_level(model, thinking_override or request.thinking_level, request.task_type)
    generation_config: Dict[str, Any] = {
        "thinkingConfig": {"thinkingLevel": effective_thinking}
    }
    if request.response_schema:
        generation_config["responseMimeType"] = "application/json"
        generation_config["responseSchema"] = _clean_gemini_schema(request.response_schema)
    payload["generationConfig"] = generation_config

    is_flex = request.service_tier == "flex"
    if is_flex:
        payload["serviceTier"] = "flex"

    headers = {"x-goog-api-key": config.GEMINI_API_KEY}
    session = await get_session()
    default_total = 600.0 if is_flex else (90.0 if has_fallback else 240.0)
    total_timeout = request.timeout_seconds or default_total
    read_timeout = min(total_timeout, 600.0 if is_flex else 240.0)
    connect_timeout = min(total_timeout, 15.0)
    timeout = aiohttp.ClientTimeout(
        total=total_timeout,
        connect=connect_timeout,
        sock_connect=connect_timeout,
        sock_read=read_timeout,
    )

    async with session.post(url, json=payload, headers=headers, timeout=timeout) as resp:
        if resp.status != 200:
            err_text = await resp.text()
            logger.error(f"Gemini API Error ({model}, HTTP {resp.status}): {err_text[:400]}")
            raise _parse_gemini_error(resp.status, model, resp.headers, err_text)

        data = await resp.json()
        content = _extract_gemini_text(data, model)
        usage = data.get("usageMetadata") or {}
        in_tok = int(usage.get("promptTokenCount") or 0)
        out_tok = int(usage.get("candidatesTokenCount") or 0) + int(usage.get("thoughtsTokenCount") or 0)

        raw_tier = str(data.get("serviceTier") or request.service_tier or "standard").lower()
        effective_tier = "standard" if raw_tier in ("", "unspecified") else raw_tier
        est_cost = estimate_cost_usd(model, in_tok, out_tok, effective_tier)

        tier_suffix = f", tier={effective_tier}" if effective_tier != "standard" else ""
        model_label = f"gemini ({model}, thinking={effective_thinking.lower()}{tier_suffix})"

        await asyncio.to_thread(
            record_usage,
            LLMUsageRecord(
                timestamp=datetime.now(timezone.utc).isoformat(),
                model=model,
                thinking_level=effective_thinking.lower(),
                service_tier=effective_tier,
                task_type=request.task_type,
                usage_tag=request.usage_tag,
                entry_id=request.entry_id,
                input_tokens=in_tok,
                output_tokens=out_tok,
                estimated_cost_usd=est_cost,
            ),
        )

        return LLMResponse(
            content=content,
            model_used=model_label,
            model_id=model,
            thinking_level=effective_thinking.lower(),
            service_tier=effective_tier,
            input_tokens=in_tok,
            output_tokens=out_tok,
            estimated_cost_usd=est_cost,
        )


async def _call_gemini_with_fallback(request: LLMRequest) -> LLMResponse:
    chain = get_gemini_model_chain(request.task_type)
    if not chain:
        raise ValueError("No Gemini models configured.")

    now = time.monotonic()
    active_models = [m for m in chain if _model_cooldown_until.get(m, 0.0) <= now]
    if not active_models:
        active_models = sorted(chain, key=lambda m: _model_cooldown_until.get(m, 0.0))

    last_err: Exception | None = None
    for idx, model in enumerate(active_models):
        has_more = idx < len(active_models) - 1
        try:
            return await _call_gemini(request, model_override=model, has_fallback=has_more)
        except GeminiAPIError as e:
            last_err = e
            if e.status not in _RETRYABLE_STATUSES:
                raise e

            if e.status == 503 and resolve_thinking_level(model, request.thinking_level, request.task_type) == "XHIGH":
                try:
                    logger.warning(f"Gemini '{model}' returned 503 at XHIGH; stepping down to HIGH...")
                    return await _call_gemini(
                        request,
                        model_override=model,
                        thinking_override="high",
                        has_fallback=has_more,
                    )
                except GeminiAPIError as step_err:
                    e = step_err
                    last_err = step_err
                    if step_err.status not in _RETRYABLE_STATUSES:
                        raise step_err
                except (aiohttp.ClientError, asyncio.TimeoutError) as step_err:
                    last_err = step_err

            if e.status == 404:
                cooldown = 3600.0
            elif e.is_daily_quota:
                cooldown = 900.0
            elif e.retry_after is not None:
                cooldown = min(max(e.retry_after, 5.0), 300.0)
            else:
                cooldown = 60.0
            _model_cooldown_until[model] = time.monotonic() + cooldown

            if has_more:
                next_model = active_models[idx + 1]
                logger.warning(
                    f"Gemini model '{model}' hit HTTP {e.status} ({'daily quota' if e.is_daily_quota else 'rate/capacity'}). "
                    f"Falling back to '{next_model}'..."
                )
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            last_err = e
            _model_cooldown_until[model] = time.monotonic() + 60.0
            if has_more:
                next_model = active_models[idx + 1]
                logger.warning(f"Gemini transport/timeout error on '{model}': {e}. Falling back to '{next_model}'...")

    assert last_err is not None
    raise last_err


async def _call_llama(request: LLMRequest, endpoint: str) -> LLMResponse:
    url = endpoint if "/chat/completions" in endpoint else f"{endpoint.rstrip('/')}/v1/chat/completions"
    messages = []
    if request.system:
        messages.append({"role": "system", "content": request.system})
    if request.conversation:
        messages.extend([msg.model_dump() for msg in request.conversation])
    messages.append({"role": "user", "content": request.prompt})

    payload: Dict[str, Any] = {"messages": messages, "temperature": 0.2, "max_tokens": request.max_tokens}
    if request.response_schema:
        payload["response_format"] = {
            "type": "json_object",
            "schema": request.response_schema,
        }

    session = await get_session()
    timeout = aiohttp.ClientTimeout(total=1800, connect=5, sock_connect=5, sock_read=1800)
    async with session.post(url, json=payload, timeout=timeout) as resp:
        if resp.status != 200:
            err_text = await resp.text()
            raise RuntimeError(f"Llama.cpp returned HTTP {resp.status}: {err_text}")
        data = await resp.json()
        content = data["choices"][0]["message"]["content"]
        return LLMResponse(
            content=content,
            model_used="llama.cpp (local)",
            model_id="llama.cpp",
            service_tier="local",
        )


async def route(request: LLMRequest) -> LLMResponse:
    local_endpoint = config.LLAMA_CPP_ENDPOINT or "http://127.0.0.1:8080"

    if request.model_override:
        if not config.GEMINI_API_KEY:
            raise ValueError("GEMINI_API_KEY is required when model_override is specified.")
        return await _call_gemini(request, model_override=request.model_override, has_fallback=False)

    if config.GEMINI_API_KEY and (request.multimodal_data or request.task_type == TaskType.STRONG.value):
        return await _call_gemini_with_fallback(request)

    try:
        return await _call_llama(request, local_endpoint)
    except (aiohttp.ClientConnectorError, asyncio.TimeoutError) as e:
        logger.warning(f"Local AI Server unreachable/timeout ({e}). Falling back to Gemini API...")
        if config.GEMINI_API_KEY:
            return await _call_gemini_with_fallback(request)
        raise ValueError("Local LLM failed and GEMINI_API_KEY is not set.")
    except Exception as e:
        logger.warning(f"Local AI Server error: {e}. Falling back to Gemini API...")
        if config.GEMINI_API_KEY:
            return await _call_gemini_with_fallback(request)
        raise e


async def route_with_retry(
    request: LLMRequest,
    max_attempts: int = 3,
    *,
    backoff_schedule: Sequence[float] | None = None,
    retry_cb: Callable[[int, int, float, Exception], Awaitable[None]] | None = None,
    cancel_event: asyncio.Event | None = None,
) -> LLMResponse:
    for attempt in range(max_attempts):
        if cancel_event and cancel_event.is_set():
            raise LLMRequestCancelled("Cancelled before LLM attempt.")
        try:
            return await route(request)
        except GeminiAPIError as e:
            if e.status not in _RETRYABLE_STATUSES or attempt == max_attempts - 1:
                raise e
            if e.is_daily_quota:
                if request.model_override or all(
                    _model_cooldown_until.get(m, 0.0) > time.monotonic()
                    for m in get_gemini_model_chain(request.task_type)
                ):
                    raise e
            if backoff_schedule:
                sched = float(backoff_schedule[min(attempt, len(backoff_schedule) - 1)])
                wait_time = min(max(e.retry_after or 0.0, sched), 180.0)
            else:
                wait_time = min(e.retry_after or (5.0 * (2 ** attempt)), 65.0)
            logger.warning(
                f"Gemini busy (last HTTP {e.status}). Retrying in {wait_time:.1f}s (Attempt {attempt + 1}/{max_attempts})..."
            )
            if retry_cb:
                await retry_cb(attempt + 1, max_attempts, wait_time, e)
            if await _sleep_cancellable(wait_time, cancel_event):
                raise LLMRequestCancelled("Cancelled while waiting to retry Gemini.")
        except (ValueError, LLMRequestCancelled):
            raise
        except Exception as e:
            if attempt == max_attempts - 1:
                raise e
            if backoff_schedule:
                wait_time = min(float(backoff_schedule[min(attempt, len(backoff_schedule) - 1)]), 180.0)
            else:
                wait_time = float(3 ** attempt)
            logger.warning(f"LLM Error: {e}. Retrying in {wait_time:.1f}s...")
            if retry_cb:
                await retry_cb(attempt + 1, max_attempts, wait_time, e)
            if await _sleep_cancellable(wait_time, cancel_event):
                raise LLMRequestCancelled("Cancelled while waiting to retry LLM.")
