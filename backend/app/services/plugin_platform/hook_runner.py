"""Out-of-Process Lifecycle Hook Bus & External Knowledge Base (RAG) API.

Provides:
  1. `dispatch_hook`: Executes registered plugin lifecycle hooks
     (`before_incoming_message`, `after_rag_retrieval`, `before_outgoing_message`,
     `on_handoff`) via SSRF-safe HTTPS webhooks signed with Standard Webhooks
     headers, a strict 3s timeout budget, circuit breaker isolation, and per-hook
     `fail_open` vs `fail_closed` policy.
  2. `query_external_kb`: Queries an external Retrieval/KB API endpoint via
     SSRF-safe HTTPS POST and normalizes returned passages into standard Chatty
     citations.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import logging
import time
from typing import Any, Optional
from urllib.parse import urlparse

import httpx

from app.core import ssrf
from app.core.circuit_breaker import CircuitBreakerRegistry
from app.core.clients import supabase
from app.core.crypto import decrypt_secret
from app.core.db import run_db
from app.services.plugin_platform.channel_registry import sign_standard_webhook_headers
from app.services.plugin_platform.manifest import LIFECYCLE_HOOK_EVENTS, validate_plugin_manifest

logger = logging.getLogger("chatty.plugin_platform.hooks")

DEFAULT_HOOK_TIMEOUT_SECONDS = 3.0
DEFAULT_EXTERNAL_KB_TIMEOUT_SECONDS = 4.0
_VALID_HOOK_EVENTS = frozenset(LIFECYCLE_HOOK_EVENTS)

# Keys plugins are permitted to transform per lifecycle hook
_MUTABLE_HOOK_KEYS: dict[str, frozenset[str]] = {
    "before_incoming_message": frozenset({"text", "metadata", "tags"}),
    "after_rag_retrieval": frozenset({"knowledge_context", "sources", "metadata"}),
    "before_outgoing_message": frozenset({"reply", "sources", "metadata"}),
    "on_handoff": frozenset({"reason", "priority", "metadata", "summary"}),
}


class HookExecutionError(RuntimeError):
    """Raised when a `fail_closed` lifecycle hook fails or times out."""


@dataclass
class HookResult:
    ok: bool = True
    payload: dict[str, Any] = field(default_factory=dict)
    blocked: bool = False
    block_reason: Optional[str] = None
    executed_plugins: list[str] = field(default_factory=list)
    errors: list[dict[str, str]] = field(default_factory=list)


def _assert_https_url(url: str, label: str) -> str:
    cleaned = (url or "").strip()
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        raise ssrf.UnsafeURLError(f"{label} must use https:// (got {url!r})")
    return cleaned


async def _load_enabled_plugins(bot_id: str) -> list[dict[str, Any]]:
    if not bot_id:
        return []
    try:
        res = await run_db(
            lambda: supabase.table("chatty_installed_plugins")
            .select("*")
            .eq("bot_id", bot_id)
            .eq("enabled", True)
            .execute()
        )
        return res.data or []
    except Exception as exc:
        safe_bot_id = str(bot_id or "").replace("\r", "").replace("\n", "")[:64]
        logger.debug("Could not load installed plugins for bot=%s (%s)", safe_bot_id, type(exc).__name__)
        return []


def _extract_plugin_secret(plugin_row: dict[str, Any]) -> str:
    raw_enc = plugin_row.get("signing_secret_encrypted")
    if raw_enc:
        try:
            return decrypt_secret(str(raw_enc))
        except Exception:
            logger.warning("Failed to decrypt plugin signing secret for %s", plugin_row.get("plugin_id"))
    return ""


async def dispatch_hook(
    bot_id: str,
    event: str,
    payload: dict[str, Any],
    *,
    plugins: Optional[list[dict[str, Any]]] = None,
    timeout_sec: float = DEFAULT_HOOK_TIMEOUT_SECONDS,
) -> HookResult:
    """Dispatch a lifecycle hook event to all matching enabled plugins for `bot_id`.

    Executes webhooks sequentially so payload transformations compose cleanly.
    Honors each hook's `failure_policy` (`fail_open` vs `fail_closed`).
    """
    if event not in _VALID_HOOK_EVENTS:
        raise ValueError(f"Unsupported lifecycle hook event: {event!r}")

    current_payload = dict(payload or {})
    result = HookResult(ok=True, payload=current_payload)

    installed = plugins if plugins is not None else await _load_enabled_plugins(bot_id)
    if not installed:
        return result

    allowed_mutations = _MUTABLE_HOOK_KEYS.get(event, frozenset())

    for plugin_row in installed:
        if not plugin_row.get("enabled", True):
            continue
        raw_manifest = plugin_row.get("manifest")
        if not isinstance(raw_manifest, dict):
            continue
        try:
            manifest = validate_plugin_manifest(raw_manifest)
        except Exception as exc:
            logger.warning("Skipping invalid plugin manifest %s: %s", plugin_row.get("plugin_id"), exc)
            continue

        matching_hooks = [h for h in manifest.hooks if h.event == event]
        if not matching_hooks:
            continue

        signing_secret = _extract_plugin_secret(plugin_row)

        for hook_spec in matching_hooks:
            target_url = manifest.resolve_hook_url(hook_spec)
            eff_timeout = min(max(hook_spec.timeout_ms / 1000.0, 0.25), float(timeout_sec))
            envelope = {
                "event": event,
                "bot_id": bot_id,
                "plugin_id": manifest.id,
                "plugin_version": manifest.version,
                "timestamp": int(time.time()),
                "payload": current_payload,
            }
            raw_body = json.dumps(envelope, separators=(",", ":"), default=str).encode("utf-8")
            headers: dict[str, str] = {"Content-Type": "application/json"}
            if signing_secret:
                headers.update(sign_standard_webhook_headers(signing_secret, raw_body))

            breaker = CircuitBreakerRegistry.get_instance().get_or_create(
                f"plugin_hook:{bot_id}:{manifest.id}:{event}",
                failure_threshold=4,
                recovery_timeout=20.0,
            )

            async def _invoke_hook() -> dict[str, Any]:
                safe_url = _assert_https_url(target_url, f"hook {manifest.id}:{event}")
                async with httpx.AsyncClient(timeout=eff_timeout) as client:
                    resp = await ssrf.request_async(
                        client,
                        "POST",
                        safe_url,
                        content=raw_body,
                        headers=headers,
                        follow_redirects=False,
                    )
                if resp.status_code >= 400:
                    raise RuntimeError(f"HTTP {resp.status_code}")
                if not resp.content:
                    return {}
                parsed = resp.json()
                return parsed if isinstance(parsed, dict) else {}

            try:
                hook_resp = await breaker.call(_invoke_hook)
                result.executed_plugins.append(manifest.id)
            except Exception as exc:
                err_msg = str(exc)
                logger.warning(
                    "Lifecycle hook %s failed for plugin %s (policy=%s): %s",
                    event,
                    manifest.id,
                    hook_spec.failure_policy,
                    err_msg,
                )
                result.errors.append({"plugin_id": manifest.id, "error": err_msg})
                if hook_spec.failure_policy == "fail_closed":
                    result.ok = False
                    result.blocked = True
                    result.block_reason = f"Plugin '{manifest.id}' fail-closed hook error: {err_msg}"
                    raise HookExecutionError(result.block_reason) from exc
                continue

            if hook_resp.get("block") is True:
                result.blocked = True
                result.block_reason = str(hook_resp.get("block_reason") or f"Blocked by plugin {manifest.id}")
                return result

            # Merge permitted mutations from either top-level `payload` or flat response keys
            mut_source = hook_resp.get("payload") if isinstance(hook_resp.get("payload"), dict) else hook_resp
            for key in allowed_mutations:
                if key in mut_source and mut_source[key] is not None:
                    current_payload[key] = mut_source[key]

    result.payload = current_payload
    return result


# ---------------------------------------------------------------------------
# External Knowledge Base (RAG) API
# ---------------------------------------------------------------------------


def _normalize_external_kb_item(item: dict[str, Any], idx: int) -> Optional[dict[str, Any]]:
    content = str(
        item.get("content") or item.get("text") or item.get("snippet") or item.get("passage") or ""
    ).strip()
    if not content:
        return None
    title = str(
        item.get("title") or item.get("name") or item.get("source") or f"External KB Result {idx + 1}"
    ).strip()
    raw_url = item.get("url") or item.get("uri") or item.get("href")
    url: Optional[str] = None
    if isinstance(raw_url, str) and raw_url.strip().startswith(("https://", "http://")):
        url = raw_url.strip()
    raw_score = item.get("score", item.get("confidence", item.get("similarity", 0.75)))
    try:
        score = float(raw_score)
    except (TypeError, ValueError):
        score = 0.75
    confidence = round(min(1.0, max(0.0, score)), 3)
    return {
        "title": title[:160],
        "name": title[:120],
        "content": content,
        "snippet": content[:300],
        "url": url,
        "score": round(score, 6),
        "confidence": confidence,
        "type": "external_kb",
        "metadata": item.get("metadata") if isinstance(item.get("metadata"), dict) else {},
    }


async def query_external_kb(
    endpoint_url: str,
    api_key: Optional[str],
    query: str,
    top_k: int = 5,
    *,
    timeout_sec: float = DEFAULT_EXTERNAL_KB_TIMEOUT_SECONDS,
    auth_header: str = "Authorization",
) -> list[dict[str, Any]]:
    """Query an external Knowledge Base / RAG retrieval API over SSRF-safe HTTPS.

    Returns normalized citation entries ready for prompt grounding and citation UI.
    """
    clean_query = (query or "").strip()
    if not clean_query:
        return []

    safe_url = _assert_https_url(endpoint_url, "external_kb.endpoint_url")
    eff_top_k = min(max(int(top_k), 1), 20)
    eff_timeout = min(max(float(timeout_sec), 0.5), 15.0)

    headers: dict[str, str] = {
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    if api_key and api_key.strip():
        clean_key = api_key.strip()
        hdr = (auth_header or "Authorization").strip()
        if hdr.lower() == "authorization" and not clean_key.lower().startswith(("bearer ", "basic ", "apikey ")):
            headers[hdr] = f"Bearer {clean_key}"
        else:
            headers[hdr] = clean_key

    breaker = CircuitBreakerRegistry.get_instance().get_or_create(
        f"external_kb:{urlparse(safe_url).hostname}",
        failure_threshold=4,
        recovery_timeout=25.0,
    )

    async def _fetch() -> list[dict[str, Any]]:
        async with httpx.AsyncClient(timeout=eff_timeout) as client:
            resp = await ssrf.request_async(
                client,
                "POST",
                safe_url,
                json={"query": clean_query, "top_k": eff_top_k},
                headers=headers,
                follow_redirects=False,
            )
        if resp.status_code >= 400:
            raise RuntimeError(f"External KB API returned HTTP {resp.status_code}")
        data = resp.json()
        if isinstance(data, list):
            raw_items = data
        elif isinstance(data, dict):
            raw_items = (
                data.get("results")
                or data.get("citations")
                or data.get("documents")
                or data.get("chunks")
                or []
            )
        else:
            raw_items = []

        normalized: list[dict[str, Any]] = []
        for idx, entry in enumerate(raw_items):
            if not isinstance(entry, dict):
                continue
            item = _normalize_external_kb_item(entry, idx)
            if item is not None:
                normalized.append(item)
            if len(normalized) >= eff_top_k:
                break
        return normalized

    return await breaker.call(_fetch)


async def query_bot_external_kbs(
    bot_id: str,
    query: str,
    *,
    top_k: int = 4,
) -> list[dict[str, Any]]:
    """Query any enabled installed plugins declaring an `external_kb` spec for `bot_id`."""
    installed = await _load_enabled_plugins(bot_id)
    if not installed:
        return []

    citations: list[dict[str, Any]] = []
    for plugin_row in installed:
        raw_manifest = plugin_row.get("manifest")
        if not isinstance(raw_manifest, dict):
            continue
        try:
            manifest = validate_plugin_manifest(raw_manifest)
        except Exception:
            continue
        if not manifest.external_kb:
            continue

        api_key: Optional[str] = None
        if plugin_row.get("config_encrypted"):
            try:
                cfg = json.loads(decrypt_secret(str(plugin_row["config_encrypted"])))
                if isinstance(cfg, dict):
                    api_key = cfg.get("api_key") or cfg.get("token")
            except Exception:
                pass
        try:
            items = await query_external_kb(
                manifest.external_kb.endpoint_url,
                api_key,
                query,
                top_k=min(top_k, manifest.external_kb.max_results),
                timeout_sec=manifest.external_kb.timeout_ms / 1000.0,
                auth_header=manifest.external_kb.auth_header,
            )
            citations.extend(items)
        except Exception as exc:
            logger.warning("External KB query failed for plugin %s: %s", manifest.id, exc)
    return citations[:top_k]
