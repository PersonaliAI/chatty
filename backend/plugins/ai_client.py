"""Unified LLM/embedding client - every AI-provider call in the codebase
(Gemini via Vertex AI/AI Studio, and the BYOK OpenAI/Anthropic/OpenRouter
paths) routes through here via LiteLLM (https://github.com/BerriAI/litellm)
instead of calling each provider's SDK directly. One call surface means:

  - one place that knows how to retry/fall back across models,
  - one place that logs tokens + cost for every call, to chatty_ai_usage,
  - BYOK providers get the same call shape as Gemini instead of their own
    hand-rolled per-provider branch (see the old plugins/llm_providers.py).

Model name convention: callers pass a bare model name (e.g. "gemini-2.5-
flash", "claude-3-5-sonnet-latest") and resolve_model() prefixes it for
LiteLLM based on which provider it belongs to - mirrors the GEMINI_API_KEY
(AI Studio) vs Vertex AI dual path app/core/clients.py already had.
"""

from __future__ import annotations

import asyncio
import logging
import os
import ast
import inspect
import json
import re
import time
from typing import Any, Optional

import litellm

from app.core.circuit_breaker import CircuitBreaker, CircuitBreakerOpenError, CircuitBreakerRegistry
from app.core.clients import supabase
from app.core.config import GEMINI_API_KEY, GOOGLE_CLOUD_LOCATION, GOOGLE_CLOUD_PROJECT, OPENROUTER_API_KEY, USE_VERTEX_AI
from app.core.db import run_db

logger = logging.getLogger("chatty.ai")
_BACKGROUND_USAGE_TASKS: set[asyncio.Task[Any]] = set()


class PartialStreamError(RuntimeError):
    """A provider failed after text was already delivered to the caller.

    Retrying a stream after audio/UI output has started would replay the same
    answer from the fallback model. Voice callers hear that as stuttering or a
    repeated sentence, so callers must surface a recovery state instead.
    """

    def __init__(self, model: str, emitted_chars: int, cause: Exception):
        super().__init__(f"{model} stream failed after {emitted_chars} emitted characters")
        self.model = model
        self.emitted_chars = emitted_chars
        self.cause = cause


_TEXT_TOOL_CALL_MARKER_RE = re.compile(
    r"(?:^|\s)(?:tool_code|default_api\.)|print\s*\(\s*default_api\.",
    re.IGNORECASE,
)
_TEXT_TOOL_PREFIXES = ("tool_code", "<tool_code>", "default_api.", "print(default_api.")


def _extract_text_tool_calls(text: str) -> tuple[str, list[dict[str, Any]]]:
    """Convert Gemini-style textual tool syntax into normal tool calls.

    Some Gemini/LiteLLM combinations have emitted e.g.
    ``tool_code print(default_api.create_lead(...))`` as assistant text
    instead of populating ``message.tool_calls``. Treating that as visible
    content makes voice TTS speak internal implementation details. Parse only
    a constrained ``default_api.<name>(keyword=value, ...)`` expression with
    ``ast.literal_eval``; never execute model-produced Python.
    """
    if not text or not _TEXT_TOOL_CALL_MARKER_RE.search(text):
        return text, []

    calls: list[dict[str, Any]] = []
    spans: list[tuple[int, int]] = []
    cursor = 0
    while True:
        match = re.search(r"default_api\.([A-Za-z_]\w*)\s*\(", text[cursor:])
        if not match:
            break
        start = cursor + match.start()
        open_index = cursor + match.end() - 1
        depth = 0
        quote: str | None = None
        escaped = False
        close_index: int | None = None
        for index in range(open_index, len(text)):
            char = text[index]
            if quote:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == quote:
                    quote = None
                continue
            if char in ("'", '"'):
                quote = char
            elif char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
                if depth == 0:
                    close_index = index + 1
                    break
        if close_index is None:
            break

        source = text[start:close_index]
        try:
            expression = ast.parse(source, mode="eval").body
            if not isinstance(expression, ast.Call) or not isinstance(expression.func, ast.Attribute):
                raise ValueError("not a default_api call")
            if not isinstance(expression.func.value, ast.Name) or expression.func.value.id != "default_api":
                raise ValueError("unexpected tool receiver")
            if expression.args or any(keyword.arg is None for keyword in expression.keywords):
                raise ValueError("only named literal arguments are supported")
            arguments = {
                keyword.arg: ast.literal_eval(keyword.value)
                for keyword in expression.keywords
            }
        except (SyntaxError, ValueError, TypeError, MemoryError, RecursionError):
            cursor = close_index
            continue

        calls.append({
            "id": f"text-tool-call-{len(calls) + 1}",
            "type": "function",
            "function": {
                "name": expression.func.attr,
                "arguments": json.dumps(arguments, default=str),
            },
        })
        spans.append((start, close_index))
        cursor = close_index

    if not calls:
        # Even an unparseable tool marker must not be spoken. The caller will
        # produce a normal recovery answer instead of exposing model syntax.
        return "", []

    visible = text
    for start, end in reversed(spans):
        visible = visible[:start] + visible[end:]
    visible = re.sub(r"print\s*\(\s*\)", "", visible, flags=re.IGNORECASE)
    visible = re.sub(r"<\/?tool_code>", "", visible, flags=re.IGNORECASE)
    visible = re.sub(r"\btool_code\b", "", visible, flags=re.IGNORECASE)
    return visible.strip(), calls


def _looks_like_text_tool_call(text: str) -> bool:
    """Return true once a streamed prefix is clearly internal tool syntax."""
    value = (text or "").lstrip().lower()
    if any(marker in value for marker in ("tool_code", "default_api.", "print(default_api.")):
        return True
    return any(prefix.startswith(value) for prefix in _TEXT_TOOL_PREFIXES if value)

# Drop kwargs a given provider doesn't support instead of raising - Gemini,
# Anthropic, and OpenAI don't all accept the same completion params (e.g.
# not every provider takes response_schema), and the old per-provider code
# in llm_providers.py handled this by only ever passing what that provider
# understood. This is LiteLLM's equivalent.
litellm.drop_params = True
litellm.telemetry = False

if GOOGLE_CLOUD_PROJECT:
    litellm.vertex_project = GOOGLE_CLOUD_PROJECT
    litellm.vertex_location = GOOGLE_CLOUD_LOCATION

_BYOK_PROVIDER_PREFIXES = ("openai/", "anthropic/", "openrouter/", "groq/")
_TRANSIENT_EXCEPTIONS = (
    litellm.RateLimitError,
    litellm.InternalServerError,
    litellm.ServiceUnavailableError,
    litellm.Timeout,
    litellm.APIConnectionError,
)


def _provider_breaker(litellm_model: str) -> CircuitBreaker:
    """Resolve the CircuitBreaker for an LLM/embedding provider."""
    provider, _ = _split_provider_model(litellm_model)
    service_name = "gemini" if provider in ("gemini", "vertex_ai") else (provider or "llm")
    return CircuitBreakerRegistry.get_instance().get_or_create(service_name)


def _schedule_usage_log(**kwargs: Any) -> None:
    """Fire-and-forget non-blocking AI usage telemetry."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    coro = _log_usage(**kwargs)
    task = loop.create_task(coro)
    _BACKGROUND_USAGE_TASKS.add(task)

    def _on_done(t: asyncio.Task[Any]) -> None:
        _BACKGROUND_USAGE_TASKS.discard(t)
        if not t.cancelled():
            exc = t.exception()
            if exc is not None:
                logger.debug("Background AI usage logging task error: %s", exc)

    task.add_done_callback(_on_done)


def _is_unrecoverable_key_error(exc: Exception) -> bool:
    """Return True if the error is an unrecoverable API key or permission failure.
    Retrying other models under the same provider/key is futile and adds 20-30s latency."""
    msg = str(exc).lower()
    return any(
        term in msg
        for term in (
            "api_key_service_blocked",
            "api_key_invalid",
            "permission_denied",
            "service_disabled",
            "billing_not_enabled",
            "account_deactivated",
        )
    )


def resolve_gemini_model(name: str) -> str:
    """Prefix a bare Gemini or Gemma model name for LiteLLM. Already-prefixed model
    strings (any provider) pass through unchanged."""
    if name.startswith(("openrouter/", "openai/", "anthropic/", "groq/", "vertex_ai/", "gemini/")):
        return name
    clean = name.strip()
    if clean in ("gemma", "gemma-4-31b", "gemma-4-31b-it"):
        clean = "gemma-4-31b-it"
    elif clean in ("gemma-4-26b-a4b", "gemma-4-26b-a4b-it"):
        clean = "gemma-4-26b-a4b-it"

    # Gemma 4 is hosted on Google AI Studio; route directly via generative language API
    if "gemma-4" in clean.lower():
        return f"gemini/{clean}"

    openrouter_key = os.environ.get("OPENROUTER_API_KEY") or OPENROUTER_API_KEY
    if openrouter_key and (
        name.startswith("google/gemma")
        or (not USE_VERTEX_AI and "gemma" in name.lower())
        or os.environ.get("USE_OPENROUTER", "").strip().lower() in ("1", "true", "yes")
    ):
        clean_or = clean if clean.startswith("google/") else f"google/{clean}"
        return f"openrouter/{clean_or}"
    if "/" in clean:
        return clean
    if USE_VERTEX_AI or not GEMINI_API_KEY:
        return f"vertex_ai/{clean}"
    return f"gemini/{clean}"


def resolve_byok_model(provider: str, model: str) -> str:
    """Prefix a bare BYOK model name for LiteLLM. `provider` is one of
    "openai" | "anthropic" | "openrouter", matching chatty_bots.byok_provider.
    Note: openrouter model IDs are themselves "vendor/model" (e.g.
    "mistralai/mistral-large"), so - unlike resolve_gemini_model - a bare
    slash in `model` doesn't mean it's already a fully-qualified litellm
    string; only an explicit provider prefix does."""
    if model.startswith((f"{provider}/",) + _BYOK_PROVIDER_PREFIXES):
        return model
    return f"{provider}/{model}"


def _split_provider_model(litellm_model: str) -> tuple[str, str]:
    if "/" in litellm_model:
        provider, bare = litellm_model.split("/", 1)
        return provider, bare
    return "unknown", litellm_model


async def _log_usage(
    *,
    response: Any,
    litellm_model: str,
    call_type: str,
    bot_id: Optional[str] = None,
    session_id: Optional[str] = None,
    is_byok: bool = False,
    latency_ms: Optional[int] = None,
    success: bool = True,
    error: Optional[str] = None,
    prompt_tokens_override: Optional[int] = None,
    completion_tokens_override: Optional[int] = None,
    total_tokens_override: Optional[int] = None,
    cost_usd_override: Optional[float] = None,
) -> None:
    usage = getattr(response, "usage", None)
    prompt_tokens = getattr(usage, "prompt_tokens", 0) or 0
    completion_tokens = getattr(usage, "completion_tokens", 0) or 0
    total_tokens = getattr(usage, "total_tokens", 0) or (prompt_tokens + completion_tokens)
    if prompt_tokens_override is not None:
        prompt_tokens = max(0, int(prompt_tokens_override))
    if completion_tokens_override is not None:
        completion_tokens = max(0, int(completion_tokens_override))
    if total_tokens_override is not None:
        total_tokens = max(0, int(total_tokens_override))
    cost: Optional[float] = None
    if cost_usd_override is not None:
        cost = float(cost_usd_override)
    elif response is not None:
        try:
            # LiteLLM records an exact provider-reported price in hidden
            # metadata for some providers. Prefer it, then fall back to the
            # model catalogue. Keep NULL when neither is available so the
            # analytics UI can distinguish unknown pricing from free calls.
            hidden_params = getattr(response, "_hidden_params", {}) or {}
            provider_cost = hidden_params.get("response_cost")
            if provider_cost is not None:
                cost = float(provider_cost)
            else:
                catalogue_cost = litellm.completion_cost(completion_response=response)
                cost = float(catalogue_cost) if catalogue_cost is not None else None
        except Exception:  # noqa: BLE001 - pricing unknown for this model (e.g. an unlisted BYOK model)
            cost = None
    provider, bare_model = _split_provider_model(litellm_model)
    try:
        await run_db(lambda: supabase.table("chatty_ai_usage").insert({
            "bot_id": bot_id,
            "session_id": session_id,
            "call_type": call_type,
            "provider": provider,
            "model": bare_model,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": total_tokens,
            "cost_usd": cost,
            "is_byok": is_byok,
            "success": success,
            "error": (error or "")[:2000] or None,
            "latency_ms": latency_ms,
        }).execute())
    except Exception:  # noqa: BLE001 - usage logging must never break the actual AI call
        logger.warning("failed to log AI usage for %s", litellm_model, exc_info=True)


async def log_external_usage(
    *,
    litellm_model: str,
    call_type: str,
    bot_id: Optional[str] = None,
    session_id: Optional[str] = None,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    total_tokens: Optional[int] = None,
    cost_usd: Optional[float] = None,
    success: bool = True,
    error: Optional[str] = None,
    latency_ms: Optional[int] = None,
) -> None:
    """Record usage for provider SDK calls outside LiteLLM.

    Some Google AI Studio multimodal endpoints are not exposed by LiteLLM's
    embedding adapter. Callers still use the official SDK, but send the
    provider-reported or documented usage estimate through this same analytics
    sink so per-bot cost reporting remains complete.
    """
    await _log_usage(
        response=None,
        litellm_model=litellm_model,
        call_type=call_type,
        bot_id=bot_id,
        session_id=session_id,
        success=success,
        error=error,
        latency_ms=latency_ms,
        prompt_tokens_override=prompt_tokens,
        completion_tokens_override=completion_tokens,
        total_tokens_override=total_tokens if total_tokens is not None else prompt_tokens + completion_tokens,
        cost_usd_override=cost_usd,
    )


async def chat(
    *,
    model: str,
    messages: list[dict],
    fallback_models: Optional[list[str]] = None,
    max_attempts: int = 4,
    bot_id: Optional[str] = None,
    session_id: Optional[str] = None,
    is_byok: bool = False,
    call_type: str = "chat",
    **kwargs: Any,
):
    """Non-streaming chat completion with retry-then-fallback, matching the
    old _gemini_generate's semantics: retry the primary model through
    max_attempts on transient errors (rate limit/5xx/timeout), then try each
    fallback model once in order. Every attempt (success or final failure)
    is logged to chatty_ai_usage. Returns a LiteLLM ModelResponse (OpenAI
    Chat Completions shape: response.choices[0].message.content/.tool_calls,
    response.usage.*)."""
    import asyncio
    import random

    candidates = [model]
    candidates.extend(
        m for m in (fallback_models or [])
        if m and m not in candidates
    )
    last_err: Optional[Exception] = None

    primary_breaker = _provider_breaker(model)
    for attempt in range(max_attempts):
        start = time.monotonic()
        try:
            attempt_kwargs = dict(kwargs)
            if model.startswith("openrouter/"):
                attempt_kwargs.setdefault("api_key", os.environ.get("OPENROUTER_API_KEY") or OPENROUTER_API_KEY)
            elif model.startswith("gemini/") or model.startswith("vertex_ai/"):
                attempt_kwargs.pop("api_key", None)
            attempt_kwargs.setdefault("timeout", 30.0)
            resp = await primary_breaker.call(
                litellm.acompletion, model=model, messages=messages, **attempt_kwargs
            )
            _schedule_usage_log(
                response=resp, litellm_model=model, call_type=call_type, bot_id=bot_id,
                session_id=session_id, is_byok=is_byok,
                latency_ms=int((time.monotonic() - start) * 1000),
            )
            return resp
        except CircuitBreakerOpenError as exc:
            last_err = exc
            logger.warning("Circuit breaker OPEN for %s; failing fast to fallback models: %s", model, exc)
            break
        except _TRANSIENT_EXCEPTIONS as exc:
            last_err = exc
            # If the error is a hard daily quota exhaustion (e.g. 429 RESOURCE_EXHAUSTED
            # with 20 RPD free tier limit or upstream rate limits), retrying the same model with 1s, 2s, 4s backoff
            # is futile and wastes up to 30s causing frontend timeouts. Immediately break
            # to fallback models if candidates remain!
            is_quota_exhausted = (
                isinstance(exc, litellm.RateLimitError)
                and any(term in str(exc).lower() for term in ("quota", "resource_exhausted", "free_tier_requests", "rate-limited", "rate_limited", "upstream"))
            )
            if attempt == max_attempts - 1 or (is_quota_exhausted and len(candidates) > 1):
                if is_quota_exhausted:
                    logger.warning("%s daily quota exhausted - trying fallback models immediately", model)
                break
            backoff = (2 ** attempt) * (1 + random.uniform(-0.2, 0.2))
            logger.warning(
                "%s transient error - retry %d/%d in %.1fs: %s",
                model, attempt + 1, max_attempts, backoff, exc,
            )
            await asyncio.sleep(backoff)
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            _schedule_usage_log(
                response=None, litellm_model=model, call_type=call_type, bot_id=bot_id,
                session_id=session_id, is_byok=is_byok, success=False, error=str(exc),
                latency_ms=int((time.monotonic() - start) * 1000),
            )
            if _is_unrecoverable_key_error(exc):
                logger.error("AI API key is blocked or unauthorized (%s) - failing fast without retrying fallbacks", exc)
                raise
            break

    for fallback_model in candidates[1:]:
        logger.warning("falling back from %s to %s", model, fallback_model)
        start = time.monotonic()
        fb_breaker = _provider_breaker(fallback_model)
        try:
            fb_kwargs = dict(kwargs)
            if fallback_model.startswith("openrouter/"):
                fb_kwargs.setdefault("api_key", os.environ.get("OPENROUTER_API_KEY") or OPENROUTER_API_KEY)
            elif fallback_model.startswith("gemini/") or fallback_model.startswith("vertex_ai/"):
                fb_kwargs.pop("api_key", None)
            fb_kwargs.setdefault("timeout", 30.0)
            resp = await fb_breaker.call(
                litellm.acompletion, model=fallback_model, messages=messages, **fb_kwargs
            )
            _schedule_usage_log(
                response=resp, litellm_model=fallback_model, call_type=call_type, bot_id=bot_id,
                session_id=session_id, is_byok=is_byok,
                latency_ms=int((time.monotonic() - start) * 1000),
            )
            return resp
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            _schedule_usage_log(
                response=None, litellm_model=fallback_model, call_type=call_type, bot_id=bot_id,
                session_id=session_id, is_byok=is_byok, success=False, error=str(exc),
                latency_ms=int((time.monotonic() - start) * 1000),
            )

    assert last_err is not None
    raise last_err


async def chat_stream(
    *,
    model: str,
    messages: list[dict],
    fallback_models: Optional[list[str]] = None,
    on_token=None,
    bot_id: Optional[str] = None,
    session_id: Optional[str] = None,
    call_type: str = "chat_stream",
    **kwargs: Any,
) -> dict:
    """Streaming counterpart to chat(). Invokes `await on_token(delta)` per
    visible text chunk. Returns {"text", "tool_calls", "message", "usage"} -
    "message" is the assistant message dict (with content/tool_calls) ready
    to append to the running `messages` list for a follow-up round. Falls
    back to each fallback model, then to the non-streaming chat() as a last
    resort, on any streaming error."""

    async def _run(m: str) -> dict:
        start = time.monotonic()
        # stream_options={"include_usage": True} is required for Gemini (and
        # most providers) to report token usage on a streamed response at
        # all - without it every chunk's .usage is None, confirmed empirically
        # (chatty_ai_usage rows were logging total_tokens=0/cost=None for
        # every streamed call before this was added). Raw chunks are kept so
        # litellm.stream_chunk_builder can reconstruct a usage-bearing
        # response afterward - the provider only attaches real usage to a
        # rebuilt/final response, not to any individual streamed chunk.
        run_kwargs = dict(kwargs)
        if m.startswith("openrouter/"):
            run_kwargs.setdefault("api_key", os.environ.get("OPENROUTER_API_KEY") or OPENROUTER_API_KEY)
        elif m.startswith("gemini/") or m.startswith("vertex_ai/"):
            run_kwargs.pop("api_key", None)
        run_kwargs.setdefault("timeout", 35.0)
        stream_breaker = _provider_breaker(m)
        stream = await stream_breaker.call(
            litellm.acompletion,
            model=m, messages=messages, stream=True,
            stream_options={"include_usage": True}, **run_kwargs,
        )
        raw_chunks: list = []
        text_parts: list[str] = []
        tool_calls: dict[int, dict] = {}
        emitted_chars = 0
        pending_text = ""
        suppress_internal_text = False

        async def _emit_text(delta_text: str) -> None:
            nonlocal emitted_chars, pending_text, suppress_internal_text
            if not on_token or suppress_internal_text:
                return
            candidate = pending_text + delta_text
            if _looks_like_text_tool_call(candidate):
                suppress_internal_text = True
                pending_text = ""
                return
            # Hold only a short prefix that could still become the
            # `tool_code` marker. Ordinary model text remains fully streamed.
            stripped = candidate.lstrip().lower()
            if stripped and len(stripped) < 16 and any(
                prefix.startswith(stripped) for prefix in _TEXT_TOOL_PREFIXES
            ):
                pending_text = candidate
                return
            pending_text = ""
            result = on_token(candidate)
            if inspect.isawaitable(result):
                await result
            emitted_chars += len(candidate)

        try:
            async for chunk in stream:
                raw_chunks.append(chunk)
                choice = chunk.choices[0] if chunk.choices else None
                if choice is None:
                    continue
                delta = choice.delta
                if delta and delta.content:
                    text_parts.append(delta.content)
                    await _emit_text(delta.content)
                if delta and delta.tool_calls:
                    for tc in delta.tool_calls:
                        slot = tool_calls.setdefault(tc.index, {
                            "id": tc.id, "type": "function",
                            "function": {"name": "", "arguments": ""},
                        })
                        if tc.id:
                            slot["id"] = tc.id
                        if tc.function and tc.function.name:
                            slot["function"]["name"] += tc.function.name
                        if tc.function and tc.function.arguments:
                            slot["function"]["arguments"] += tc.function.arguments
        except Exception as exc:
            if on_token and emitted_chars:
                _schedule_usage_log(
                    response=None,
                    litellm_model=m,
                    call_type=call_type,
                    bot_id=bot_id,
                    session_id=session_id,
                    success=False,
                    error=str(exc),
                    latency_ms=int((time.monotonic() - start) * 1000),
                )
                raise PartialStreamError(m, emitted_chars, exc) from exc
            raise
        raw_text = "".join(text_parts).strip()
        text, text_tool_calls = _extract_text_tool_calls(raw_text)
        if on_token and not suppress_internal_text and pending_text and not text_tool_calls:
            result = on_token(pending_text)
            if inspect.isawaitable(result):
                await result
            emitted_chars += len(pending_text)
        ordered_tool_calls = [tool_calls[k] for k in sorted(tool_calls)]
        if text_tool_calls:
            ordered_tool_calls.extend(text_tool_calls)
        message = {"role": "assistant", "content": text or None}
        if ordered_tool_calls:
            message["tool_calls"] = ordered_tool_calls

        usage = None
        rebuilt = None
        try:
            rebuilt = litellm.stream_chunk_builder(raw_chunks, messages=messages)
            usage = getattr(rebuilt, "usage", None)
        except Exception:  # noqa: BLE001 - usage/cost logging must never break the actual reply
            logger.warning("stream_chunk_builder failed for %s", m, exc_info=True)
        _schedule_usage_log(
            response=rebuilt, litellm_model=m, call_type=call_type,
            bot_id=bot_id, session_id=session_id,
            latency_ms=int((time.monotonic() - start) * 1000),
        )
        return {"text": text, "tool_calls": ordered_tool_calls, "message": message, "usage": usage}

    try:
        return await _run(model)
    except PartialStreamError as exc:
        logger.error(
            "stream aborted after visible output on %s; refusing fallback replay chars=%d",
            exc.model,
            exc.emitted_chars,
        )
        raise
    except Exception as exc:  # noqa: BLE001
        logger.exception("stream failed on %s", model)
        if _is_unrecoverable_key_error(exc):
            logger.error("AI API key is blocked or unauthorized (%s) - failing fast on stream", exc)
            raise
        stream_fallbacks: list[str] = []
        for fallback_model in (fallback_models or []):
            if fallback_model and fallback_model != model and fallback_model not in stream_fallbacks:
                stream_fallbacks.append(fallback_model)
        for fallback_model in stream_fallbacks:
            try:
                return await _run(fallback_model)
            except Exception as fb_exc:  # noqa: BLE001
                logger.exception("stream fallback failed on %s", fallback_model)
                if _is_unrecoverable_key_error(fb_exc):
                    raise
        # Last resort: non-streaming call (has its own retry + fallback chain).
        # Streaming providers can fail after opening a stream (or reject
        # stream_options entirely).  We already attempted every fallback above;
        # use one non-streaming pass as the final compatibility escape hatch
        # instead of replaying the primary model's full exponential retry loop.
        # This keeps an exhausted free-tier key from holding an HTTP stream open
        # for ~30 seconds before the visitor sees a useful error.
        resp = await chat(model=model, messages=messages, fallback_models=fallback_models,
                           max_attempts=1, bot_id=bot_id, session_id=session_id,
                           call_type=call_type, **kwargs)
        msg = resp.choices[0].message
        text, text_tool_calls = _extract_text_tool_calls((msg.content or "").strip())
        model_tool_calls = [tc.model_dump() for tc in (msg.tool_calls or [])] if getattr(msg, "tool_calls", None) else []
        all_tool_calls = [*model_tool_calls, *text_tool_calls]
        if on_token and text and not all_tool_calls:
            result = on_token(text)
            if inspect.isawaitable(result):
                await result
        return {
            "text": text,
            "tool_calls": all_tool_calls,
            "message": {
                "role": "assistant",
                "content": text or None,
                **({"tool_calls": all_tool_calls} if all_tool_calls else {}),
            },
            "usage": getattr(resp, "usage", None),
        }


async def embed(
    *,
    model: str,
    input: list[str] | str,
    bot_id: Optional[str] = None,
    session_id: Optional[str] = None,
    call_type: str = "embedding",
    **kwargs: Any,
):
    """Embedding call, logged the same way as chat(). Returns a LiteLLM
    EmbeddingResponse (response.data[i]["embedding"])."""
    start = time.monotonic()
    embed_kwargs = dict(kwargs)
    embed_kwargs.setdefault("timeout", 30.0)
    embed_breaker = _provider_breaker(model)
    try:
        resp = await embed_breaker.call(
            litellm.aembedding, model=model, input=input, **embed_kwargs
        )
        _schedule_usage_log(
            response=resp, litellm_model=model, call_type=call_type, bot_id=bot_id,
            session_id=session_id,
            latency_ms=int((time.monotonic() - start) * 1000),
        )
        return resp
    except Exception as exc:  # noqa: BLE001
        _schedule_usage_log(
            response=None, litellm_model=model, call_type=call_type, bot_id=bot_id,
            session_id=session_id,
            success=False, error=str(exc), latency_ms=int((time.monotonic() - start) * 1000),
        )
        raise
