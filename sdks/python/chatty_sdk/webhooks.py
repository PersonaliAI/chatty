"""Standard Webhooks & Legacy Chatty HMAC-SHA256 webhook signature verification."""

from __future__ import annotations

import base64
from dataclasses import dataclass
import hashlib
import hmac
import time
import uuid
from typing import Mapping, Optional, Union

DEFAULT_WEBHOOK_TOLERANCE_SECONDS = 300


@dataclass(frozen=True)
class WebhookVerificationResult:
    valid: bool
    scheme: str
    reason: str
    webhook_id: Optional[str] = None
    timestamp: Optional[int] = None

    def __bool__(self) -> bool:
        return self.valid


def _to_bytes(raw_body: Union[bytes, bytearray, memoryview, str]) -> bytes:
    if isinstance(raw_body, bytes):
        return raw_body
    if isinstance(raw_body, (bytearray, memoryview)):
        return bytes(raw_body)
    return str(raw_body).encode("utf-8")


def _decode_standard_webhook_key(secret: str) -> bytes:
    clean = (secret or "").strip()
    if clean.startswith("whsec_"):
        b64_part = clean[6:]
        try:
            return base64.b64decode(b64_part, validate=True)
        except Exception:
            return b64_part.encode("utf-8")
    return clean.encode("utf-8")


def sign_standard_webhook(
    raw_body: Union[bytes, bytearray, str],
    secret: str,
    *,
    webhook_id: Optional[str] = None,
    timestamp: Optional[int] = None,
) -> dict[str, str]:
    """Generate Standard Webhooks (`webhook-id`, `webhook-timestamp`, `webhook-signature`) headers."""
    body_bytes = _to_bytes(raw_body)
    msg_id = webhook_id or f"msg_{uuid.uuid4().hex}"
    ts = int(time.time()) if timestamp is None else int(timestamp)
    key_bytes = _decode_standard_webhook_key(secret)
    signed_content = f"{msg_id}.{ts}.".encode("utf-8") + body_bytes
    sig_b64 = base64.b64encode(hmac.new(key_bytes, signed_content, hashlib.sha256).digest()).decode("ascii")
    return {
        "webhook-id": msg_id,
        "webhook-timestamp": str(ts),
        "webhook-signature": f"v1,{sig_b64}",
    }


def verify_webhook_signature(
    raw_body: Union[bytes, bytearray, memoryview, str],
    headers: Mapping[str, str],
    secret: str,
    *,
    tolerance_seconds: int = DEFAULT_WEBHOOK_TOLERANCE_SECONDS,
    now: Optional[int] = None,
) -> WebhookVerificationResult:
    """Verify an inbound Chatty webhook delivery.

    Supports BOTH:
      1. Standard Webhooks (`webhook-id`, `webhook-timestamp`, `webhook-signature: v1,<base64>`)
         with replay window protection (`<= tolerance_seconds`, default 300s) and `hmac.compare_digest`.
      2. Legacy `X-Chatty-Signature` (`sha256=<hex>` or bare `<hex>` HMAC-SHA256 over raw body).
    """
    clean_secret = (secret or "").strip()
    if not clean_secret:
        return WebhookVerificationResult(False, "none", "missing_signing_secret")

    body_bytes = _to_bytes(raw_body)
    lowered = {str(k).lower(): str(v).strip() for k, v in (headers or {}).items() if v is not None}
    max_age = max(0, int(tolerance_seconds))
    current_ts = int(time.time()) if now is None else int(now)

    wh_id = lowered.get("webhook-id") or lowered.get("svix-id") or ""
    wh_ts = lowered.get("webhook-timestamp") or lowered.get("svix-timestamp") or ""
    wh_sig = lowered.get("webhook-signature") or lowered.get("svix-signature") or ""

    if wh_id or wh_ts or wh_sig:
        if not (wh_id and wh_ts and wh_sig):
            return WebhookVerificationResult(False, "standard-webhooks", "missing_webhook_headers")
        try:
            ts_int = int(wh_ts)
        except ValueError:
            return WebhookVerificationResult(False, "standard-webhooks", "invalid_timestamp", webhook_id=wh_id)

        if abs(current_ts - ts_int) > max_age:
            return WebhookVerificationResult(
                False,
                "standard-webhooks",
                "timestamp_outside_replay_window",
                webhook_id=wh_id,
                timestamp=ts_int,
            )

        signed_content = f"{wh_id}.{ts_int}.".encode("utf-8") + body_bytes
        decoded_key = _decode_standard_webhook_key(clean_secret)
        raw_utf8 = clean_secret.encode("utf-8")
        key_candidates = [decoded_key]
        if raw_utf8 != decoded_key:
            key_candidates.append(raw_utf8)

        tokens = [t for t in wh_sig.split() if "," in t]
        for key_bytes in key_candidates:
            expected_b64 = base64.b64encode(
                hmac.new(key_bytes, signed_content, hashlib.sha256).digest()
            ).decode("ascii")
            for token in tokens:
                version, provided = token.split(",", 1)
                if version == "v1" and hmac.compare_digest(provided, expected_b64):
                    return WebhookVerificationResult(
                        True,
                        "standard-webhooks",
                        "ok",
                        webhook_id=wh_id,
                        timestamp=ts_int,
                    )

        return WebhookVerificationResult(
            False,
            "standard-webhooks",
            "signature_mismatch",
            webhook_id=wh_id,
            timestamp=ts_int,
        )

    legacy_sig = lowered.get("x-chatty-signature") or ""
    if legacy_sig:
        provided_hex = legacy_sig[7:].strip().lower() if legacy_sig.lower().startswith("sha256=") else legacy_sig.strip().lower()
        expected_hex = hmac.new(clean_secret.encode("utf-8"), body_bytes, hashlib.sha256).hexdigest()
        if hmac.compare_digest(provided_hex, expected_hex):
            return WebhookVerificationResult(True, "legacy-chatty", "ok")
        return WebhookVerificationResult(False, "legacy-chatty", "signature_mismatch")

    return WebhookVerificationResult(False, "none", "missing_signature_headers")
