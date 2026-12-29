"""BYOK (bring your own key) support for non-Gemini AI Models.

Supports OpenAI, Anthropic, OpenRouter, and Groq with full tool-calling parity
(`tools=` parameter forwarded through LiteLLM). Encryption at rest delegates
directly to `app.core.crypto` rather than maintaining a duplicate Fernet copy.
"""
from __future__ import annotations

import logging
from typing import Any, Optional

from app.core.crypto import decrypt_secret, encrypt_secret
from plugins import ai_client

logger = logging.getLogger("chatty.byok")

DEFAULT_MODELS = {
    "openai": "gpt-6.2-sol",
    "anthropic": "claude-sonnet-5-6",
    "openrouter": "mistralai/mistral-large",
    "groq": "llama-3.3-70b-versatile",
}

# Transparent upgrade map for legacy/retired vendor model IDs that may already
# be persisted in existing customer bot configurations (chatty_bots.selected_model
# or chatty_bots.byok_model). Keeps existing BYOK bots working without failing
# against shut-down vendor endpoints.
RETIRED_MODEL_REPLACEMENTS: dict[str, str] = {
    # Anthropic Claude 3 / 3.5 / 3.7 (all retired Oct 2025 – Feb 2026)
    "claude-3-7-sonnet": "claude-sonnet-5-6",
    "claude-3-7-sonnet-latest": "claude-sonnet-5-6",
    "claude-3-7-sonnet-20250219": "claude-sonnet-5-6",
    "claude-3-5-sonnet": "claude-sonnet-5-6",
    "claude-3-5-sonnet-latest": "claude-sonnet-5-6",
    "claude-3-5-sonnet-20241022": "claude-sonnet-5-6",
    "claude-3-5-sonnet-20240620": "claude-sonnet-5-6",
    "claude-3-5-haiku": "claude-haiku-5-5",
    "claude-3-5-haiku-latest": "claude-haiku-5-5",
    "claude-3-5-haiku-20241022": "claude-haiku-5-5",
    "claude-3-opus": "claude-opus-5-6",
    "claude-3-opus-latest": "claude-opus-5-6",
    "claude-3-opus-20240229": "claude-opus-5-6",
    # OpenAI retired (Oct/Dec 2026) & sunsetting Jan 14, 2027 models
    "o1": "gpt-6.3-astra",
    "o1-preview": "gpt-6.3-astra",
    "o1-mini": "gpt-6.2-sol",
    "o3": "gpt-6.3-astra",
    "o3-pro": "gpt-6.3-astra",
    "o3-mini": "gpt-6.2-sol",
    "o4-mini": "gpt-6.2-sol",
    "gpt-5-turbo": "gpt-6.2-sol",
    "gpt-5": "gpt-6.2-sol",
    "gpt-5-mini": "gpt-6-luna",
    "gpt-5-nano": "gpt-6-luna",
    "gpt-4o": "gpt-6.2-sol",
    "gpt-4o-mini": "gpt-6-luna",
    "gpt-4.1": "gpt-6.2-sol",
    "gpt-4.1-mini": "gpt-6-luna",
    "gpt-4.1-nano": "gpt-6-luna",
}

ALLOWED_BYOK_PROVIDERS = frozenset(DEFAULT_MODELS.keys())


def normalize_byok_model(provider: str, model: Optional[str]) -> str:
    """Resolve provider default and transparently upgrade retired vendor model IDs."""
    prov = (provider or "").strip().lower()
    raw = (model or "").strip() or DEFAULT_MODELS.get(prov, "")
    if not raw:
        return ""
    if prov in ("openai", "anthropic"):
        prefix = f"{prov}/"
        bare = raw[len(prefix):] if raw.lower().startswith(prefix) else raw
        replacement = RETIRED_MODEL_REPLACEMENTS.get(bare.lower())
        if replacement:
            logger.warning(
                "BYOK model %r for provider %s is retired; automatically routing to %r",
                raw,
                prov,
                replacement,
            )
            return f"{prefix}{replacement}" if raw.lower().startswith(prefix) else replacement
    return raw


def encrypt_api_key(raw: str) -> str:
    return encrypt_secret(raw)


def decrypt_api_key(enc: str) -> str:
    return decrypt_secret(enc)


def build_byok_extra_kwargs(provider: str, *, tools: Optional[list[dict[str, Any]]] = None, tool_choice: Optional[Any] = None) -> dict[str, Any]:
    """Construct provider-normalized LiteLLM kwargs including tool-calling parity."""
    extra: dict[str, Any] = {"max_tokens": 2048}
    if provider == "openrouter":
        extra["base_url"] = "https://openrouter.ai/api/v1"
    if provider != "anthropic":
        extra["temperature"] = 0.2
    if tools:
        extra["tools"] = tools
        if tool_choice is not None:
            extra["tool_choice"] = tool_choice
    return extra


async def generate_chat_completion(
    *,
    provider: str,
    api_key: str,
    model: Optional[str],
    messages: list[dict[str, Any]],
    tools: Optional[list[dict[str, Any]]] = None,
    tool_choice: Optional[Any] = None,
    bot_id: Optional[str] = None,
    session_id: Optional[str] = None,
) -> dict[str, Any]:
    """Full BYOK completion with tool-calling parity returning {text, tool_calls, message, usage}."""
    prov = (provider or "").strip().lower()
    if prov not in ALLOWED_BYOK_PROVIDERS:
        raise ValueError(f"Unknown BYOK provider: {provider}")
    resolved_model = normalize_byok_model(prov, model)
    if not resolved_model:
        raise ValueError(f"Unknown BYOK provider: {provider}")

    litellm_model = ai_client.resolve_byok_model(prov, resolved_model)
    extra = build_byok_extra_kwargs(prov, tools=tools, tool_choice=tool_choice)

    resp = await ai_client.chat(
        model=litellm_model,
        messages=messages,
        api_key=api_key,
        bot_id=bot_id,
        session_id=session_id,
        is_byok=True,
        call_type="byok_chat",
        **extra,
    )
    msg = resp.choices[0].message
    text = (getattr(msg, "content", None) or "").strip()
    raw_tool_calls = getattr(msg, "tool_calls", None) or []
    tool_calls: list[dict[str, Any]] = []
    for tc in raw_tool_calls:
        if isinstance(tc, dict):
            tool_calls.append(tc)
        elif hasattr(tc, "model_dump"):
            tool_calls.append(tc.model_dump())
        else:
            fn = getattr(tc, "function", None)
            tool_calls.append({
                "id": getattr(tc, "id", ""),
                "type": getattr(tc, "type", "function"),
                "function": {
                    "name": getattr(fn, "name", "") if fn else "",
                    "arguments": getattr(fn, "arguments", "{}") if fn else "{}",
                },
            })
    assistant_msg: dict[str, Any] = {"role": "assistant", "content": text or None}
    if tool_calls:
        assistant_msg["tool_calls"] = tool_calls
    return {
        "text": text,
        "tool_calls": tool_calls,
        "message": assistant_msg,
        "usage": getattr(resp, "usage", None),
    }


async def generate_simple_reply(
    *,
    provider: str,
    api_key: str,
    model: Optional[str],
    system_prompt: str,
    history: list[dict[str, Any]],
    user_text: str,
    tools: Optional[list[dict[str, Any]]] = None,
    tool_choice: Optional[Any] = None,
    bot_id: Optional[str] = None,
    session_id: Optional[str] = None,
) -> str:
    """Text-completion reply (optionally with tool declarations) via a customer-supplied key."""
    prov = (provider or "").strip().lower()
    resolved_model = normalize_byok_model(prov, model)
    if not resolved_model or prov not in ALLOWED_BYOK_PROVIDERS:
        raise ValueError(f"Unknown BYOK provider: {provider}")

    messages: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
    messages += [
        {"role": "user" if h.get("role") == "user" else "assistant", "content": h["content"]}
        for h in history if (h.get("content") or "").strip()
    ]
    messages.append({"role": "user", "content": user_text})

    result = await generate_chat_completion(
        provider=prov,
        api_key=api_key,
        model=resolved_model,
        messages=messages,
        tools=tools,
        tool_choice=tool_choice,
        bot_id=bot_id,
        session_id=session_id,
    )
    return result["text"]
