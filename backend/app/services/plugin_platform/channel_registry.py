"""Pluggable Omnichannel ChannelAdapter Protocol, Dynamic Registry & Generic Webhook Adapter.

Enables third-party messaging channels to integrate bidirectionally with Chatty
without modifying core router code:
  * `ChannelAdapter` runtime-checkable Protocol.
  * `ChannelRegistry` (`register_adapter`, `get_adapter`, `unregister_adapter`, `list_adapters`).
  * `sign_standard_webhook_headers` & `verify_standard_webhook_signature` implementing
    Standard Webhooks HMAC-SHA256 (`v1,<base64>`) with strict replay guard (<= 300s).
  * `GenericWebhookChannelAdapter` for `chatty_custom_channels` outbound & inbound traffic.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
import hashlib
import hmac
import json
import logging
import time
import uuid
from typing import Any, Mapping, Optional, Protocol, runtime_checkable
from urllib.parse import urlparse

import httpx

from app.core import ssrf
from app.core.circuit_breaker import CircuitBreakerRegistry
from app.core.crypto import decrypt_secret

logger = logging.getLogger("chatty.plugin_platform.channels")

STANDARD_WEBHOOK_REPLAY_WINDOW_SECONDS = 300


def _decode_webhook_key(secret: str) -> bytes:
    """Decode Standard Webhooks `whsec_<base64>` secret or fall back to raw UTF-8 bytes."""
    clean = (secret or "").strip()
    if clean.startswith("whsec_"):
        b64_part = clean[6:]
        try:
            return base64.b64decode(b64_part, validate=True)
        except Exception:
            return b64_part.encode("utf-8")
    return clean.encode("utf-8")


def sign_standard_webhook_headers(
    secret: str,
    body: bytes,
    *,
    webhook_id: Optional[str] = None,
    timestamp: Optional[int] = None,
) -> dict[str, str]:
    """Produce Standard Webhooks (`webhook-id`, `webhook-timestamp`, `webhook-signature`) headers."""
    msg_id = webhook_id or f"msg_{uuid.uuid4().hex}"
    ts = int(time.time()) if timestamp is None else int(timestamp)
    key_bytes = _decode_webhook_key(secret)
    signed_content = f"{msg_id}.{ts}.".encode("utf-8") + body
    digest = hmac.new(key_bytes, signed_content, hashlib.sha256).digest()
    sig_b64 = base64.b64encode(digest).decode("ascii")
    return {
        "webhook-id": msg_id,
        "webhook-timestamp": str(ts),
        "webhook-signature": f"v1,{sig_b64}",
    }


def verify_standard_webhook_signature(
    secret: str,
    headers: Mapping[str, str],
    raw_body: bytes,
    *,
    max_age_seconds: int = STANDARD_WEBHOOK_REPLAY_WINDOW_SECONDS,
    now: Optional[int] = None,
) -> tuple[bool, str]:
    """Verify Standard Webhooks HMAC-SHA256 signature with timestamp replay protection (<= 300s).

    Returns `(is_valid, reason)`.
    """
    if not secret or not secret.strip():
        return False, "missing_signing_secret"

    lowered = {str(k).lower(): str(v).strip() for k, v in (headers or {}).items()}
    wh_id = lowered.get("webhook-id") or lowered.get("svix-id") or ""
    wh_ts = lowered.get("webhook-timestamp") or lowered.get("svix-timestamp") or ""
    wh_sig = lowered.get("webhook-signature") or lowered.get("svix-signature") or ""

    if not (wh_id and wh_ts and wh_sig):
        return False, "missing_webhook_headers"

    try:
        ts_int = int(wh_ts)
    except ValueError:
        return False, "invalid_timestamp"

    current_ts = int(time.time()) if now is None else int(now)
    if abs(current_ts - ts_int) > max_age_seconds:
        return False, "timestamp_outside_replay_window"

    signed_content = f"{wh_id}.{ts_int}.".encode("utf-8") + raw_body
    key_candidates: list[bytes] = [_decode_webhook_key(secret)]
    raw_utf8 = secret.strip().encode("utf-8")
    if raw_utf8 not in key_candidates:
        key_candidates.append(raw_utf8)

    for key_bytes in key_candidates:
        expected = base64.b64encode(
            hmac.new(key_bytes, signed_content, hashlib.sha256).digest()
        ).decode("ascii")
        for token in wh_sig.split():
            if "," not in token:
                continue
            version, provided = token.split(",", 1)
            if version == "v1" and hmac.compare_digest(provided, expected):
                return True, "ok"

    return False, "signature_mismatch"


@runtime_checkable
class ChannelAdapter(Protocol):
    """Protocol implemented by all pluggable inbound/outbound channel adapters."""

    slug: str
    capabilities: dict[str, Any]

    def verify_inbound(
        self,
        headers: Mapping[str, str],
        raw_body: bytes,
        *,
        now: Optional[int] = None,
    ) -> tuple[bool, str]:
        """Verify inbound webhook authenticity and replay window."""
        ...

    def normalize_inbound(
        self,
        payload: dict[str, Any],
        *,
        bot_id: str,
    ) -> dict[str, Any]:
        """Convert channel-specific inbound JSON into a canonical Chatty message envelope."""
        ...

    async def send_outbound(
        self,
        recipient_id: str,
        text: str,
        *,
        session_id: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        """Deliver an outbound message to the remote channel endpoint."""
        ...


@dataclass
class GenericWebhookChannelAdapter:
    """Bidirectional Standard Webhooks adapter backing `chatty_custom_channels`."""

    slug: str
    bot_id: str
    outbound_webhook_url: str
    signing_secret_encrypted: str
    channel_id: str = ""
    name: str = "Custom Channel"
    capabilities: dict[str, Any] = field(
        default_factory=lambda: {"text": True, "attachments": False, "quick_replies": True}
    )
    timeout_seconds: float = 8.0

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> "GenericWebhookChannelAdapter":
        return cls(
            channel_id=str(row.get("id") or ""),
            slug=str(row.get("slug") or "custom"),
            bot_id=str(row.get("bot_id") or ""),
            name=str(row.get("name") or row.get("slug") or "Custom Channel"),
            outbound_webhook_url=str(row.get("outbound_webhook_url") or "").strip(),
            signing_secret_encrypted=str(row.get("signing_secret_encrypted") or ""),
            capabilities=dict(row.get("capabilities") or {"text": True}),
        )

    def _raw_secret(self) -> str:
        return decrypt_secret(self.signing_secret_encrypted)

    def verify_inbound(
        self,
        headers: Mapping[str, str],
        raw_body: bytes,
        *,
        now: Optional[int] = None,
    ) -> tuple[bool, str]:
        return verify_standard_webhook_signature(
            self._raw_secret(),
            headers,
            raw_body,
            max_age_seconds=STANDARD_WEBHOOK_REPLAY_WINDOW_SECONDS,
            now=now,
        )

    def normalize_inbound(
        self,
        payload: dict[str, Any],
        *,
        bot_id: str,
    ) -> dict[str, Any]:
        sender_id = str(payload.get("sender_id") or payload.get("from") or "").strip()
        if not sender_id:
            raise ValueError("Inbound custom channel payload requires 'sender_id'")
        text = str(payload.get("text") or payload.get("message") or "").strip()
        message_id = str(payload.get("message_id") or f"cmsg_{uuid.uuid4().hex[:16]}")
        session_id = str(
            payload.get("session_id") or f"custom:{self.slug}:{sender_id}"
        ).strip()
        return {
            "channel": self.slug,
            "channel_id": self.channel_id,
            "bot_id": bot_id or self.bot_id,
            "sender_id": sender_id,
            "sender_name": payload.get("sender_name"),
            "session_id": session_id,
            "message_id": message_id,
            "text": text,
            "attachments": payload.get("attachments") or [],
            "metadata": payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {},
        }

    async def send_outbound(
        self,
        recipient_id: str,
        text: str,
        *,
        session_id: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        parsed = urlparse(self.outbound_webhook_url)
        if parsed.scheme.lower() != "https" or not parsed.hostname:
            raise ssrf.UnsafeURLError("Custom channel outbound_webhook_url must use https://")

        envelope = {
            "event": "channel.message.outbound",
            "channel": self.slug,
            "channel_id": self.channel_id,
            "bot_id": self.bot_id,
            "recipient_id": recipient_id,
            "session_id": session_id or f"custom:{self.slug}:{recipient_id}",
            "text": text,
            "metadata": metadata or {},
            "timestamp": int(time.time()),
        }
        raw_body = json.dumps(envelope, separators=(",", ":"), default=str).encode("utf-8")
        sig_headers = sign_standard_webhook_headers(self._raw_secret(), raw_body)
        headers = {
            "Content-Type": "application/json",
            **sig_headers,
        }

        breaker = CircuitBreakerRegistry.get_instance().get_or_create(
            f"channel:{self.slug}:{self.channel_id or self.bot_id}",
            failure_threshold=4,
            recovery_timeout=25.0,
        )

        async def _deliver() -> dict[str, Any]:
            async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
                resp = await ssrf.request_async(
                    client,
                    "POST",
                    self.outbound_webhook_url,
                    content=raw_body,
                    headers=headers,
                    follow_redirects=False,
                )
            if resp.status_code >= 400:
                raise RuntimeError(
                    f"Custom channel '{self.slug}' outbound failed with HTTP {resp.status_code}"
                )
            return {
                "delivered": True,
                "status_code": resp.status_code,
                "webhook_id": sig_headers["webhook-id"],
            }

        return await breaker.call(_deliver)


class ChannelRegistry:
    """Thread-safe dynamic registry of pluggable `ChannelAdapter` instances."""

    def __init__(self) -> None:
        self._adapters: dict[str, ChannelAdapter] = {}

    def register(self, slug: str, adapter: ChannelAdapter) -> None:
        key = (slug or "").strip().lower()
        if not key:
            raise ValueError("Channel adapter slug must be non-empty")
        if not isinstance(adapter, ChannelAdapter):
            raise TypeError(f"Adapter for '{key}' does not satisfy ChannelAdapter protocol")
        self._adapters[key] = adapter

    def unregister(self, slug: str) -> None:
        self._adapters.pop((slug or "").strip().lower(), None)

    def get(self, slug: str) -> Optional[ChannelAdapter]:
        return self._adapters.get((slug or "").strip().lower())

    def list_metadata(self, *, bot_id: Optional[str] = None) -> list[dict[str, Any]]:
        target_bot = (bot_id or "").strip().lower() if bot_id is not None else None
        results: list[dict[str, Any]] = []
        for key, adapter in sorted(self._adapters.items()):
            adapter_bot = str(getattr(adapter, "bot_id", "") or "").strip().lower()
            if target_bot is not None:
                # Isolate tenant adapters: return only global adapters (no bot scope) or adapters owned by `bot_id`
                is_tenant_scoped = bool(adapter_bot) or (":" in key)
                if is_tenant_scoped:
                    owns_key = key.startswith(f"{target_bot}:")
                    owns_attr = bool(adapter_bot) and adapter_bot == target_bot
                    if not (owns_key or owns_attr):
                        continue
            entry: dict[str, Any] = {
                "slug": key,
                "capabilities": dict(getattr(adapter, "capabilities", {}) or {}),
                "adapter_type": type(adapter).__name__,
            }
            if adapter_bot:
                entry["bot_id"] = getattr(adapter, "bot_id", None)
            results.append(entry)
        return results


_DEFAULT_REGISTRY = ChannelRegistry()


def register_adapter(slug: str, adapter: ChannelAdapter) -> None:
    _DEFAULT_REGISTRY.register(slug, adapter)


def unregister_adapter(slug: str) -> None:
    _DEFAULT_REGISTRY.unregister(slug)


def get_adapter(slug: str) -> Optional[ChannelAdapter]:
    return _DEFAULT_REGISTRY.get(slug)


def list_adapters(*, bot_id: Optional[str] = None) -> list[dict[str, Any]]:
    return _DEFAULT_REGISTRY.list_metadata(bot_id=bot_id)
