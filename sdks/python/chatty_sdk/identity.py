"""Pure-stdlib HS256 Contact Identity JWT minting & verification for Chatty.

100% RFC 7519 HS256 compliant with zero third-party crypto dependencies,
matching `backend/app/services/contact_identity.py` byte-for-byte.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import re
import time
from typing import Any, Mapping, Optional

MAX_TTL_SECONDS = 300
MAX_PROFILE_BYTES = 8192
MAX_CUSTOM_ATTRIBUTES = 30
_ATTR_KEY_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_]{0,63}$")

RESERVED_ATTRIBUTE_KEYS: frozenset[str] = frozenset({
    "role",
    "roles",
    "permissions",
    "token",
    "secret",
    "password",
    "user_id",
    "bot_id",
    "contact_id",
    "identity_verified",
    "session_id",
})


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(encoded: str) -> bytes:
    padding = "=" * (-len(encoded) % 4)
    return base64.urlsafe_b64decode((encoded + padding).encode("ascii"))


def _validate_custom_attributes(attrs: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(attrs, Mapping):
        raise ValueError("custom_attributes must be a mapping")
    if len(attrs) > MAX_CUSTOM_ATTRIBUTES:
        raise ValueError(f"custom_attributes cannot exceed {MAX_CUSTOM_ATTRIBUTES} keys")

    clean: dict[str, Any] = {}
    for key, val in attrs.items():
        if not isinstance(key, str) or not _ATTR_KEY_RE.fullmatch(key) or key.lower() in RESERVED_ATTRIBUTE_KEYS:
            raise ValueError(f"Reserved or invalid custom attribute key: {key!r}")
        if val is not None:
            if isinstance(val, bool):
                pass
            elif isinstance(val, int):
                pass
            elif isinstance(val, float):
                if not math.isfinite(val):
                    raise ValueError(f"Custom attribute {key!r} must be a finite number")
            elif isinstance(val, str):
                if len(val) > 500:
                    raise ValueError(f"Custom attribute {key!r} exceeds 500 character limit")
            else:
                raise ValueError(f"Custom attribute {key!r} must be a bounded scalar value")
        clean[key] = val
    return clean


def mint_identity_token(
    bot_id: str,
    signing_secret: str,
    user_id: str,
    *,
    email: Optional[str] = None,
    name: Optional[str] = None,
    phone: Optional[str] = None,
    avatar_url: Optional[str] = None,
    custom_attributes: Optional[Mapping[str, Any]] = None,
    ttl_seconds: int = MAX_TTL_SECONDS,
    issued_at: Optional[int] = None,
) -> str:
    """Mint an HS256 Contact Identity JWT compatible with `POST /api/widget/identity`.

    Args:
        bot_id: Target Chatty bot UUID (`aud` claim becomes `"chatty:<bot_id>"`).
        signing_secret: Bot's website contact-identity HS256 signing secret.
        user_id: Customer's verified user identifier (`sub` claim, 1-200 chars).
        email: Optional customer email (<= 200 chars).
        name: Optional customer display name (<= 200 chars).
        phone: Optional customer phone number (<= 200 chars).
        avatar_url: Optional HTTPS avatar URL (<= 2048 chars).
        custom_attributes: Optional scalar key/value pairs (<= 30 keys, non-reserved).
        ttl_seconds: Lifetime in seconds (`1 <= ttl_seconds <= 300`; default 300).
        issued_at: Optional Unix timestamp override for deterministic tests.

    Returns:
        Compact RFC 7519 HS256 JWT string (`header.payload.signature`).
    """
    clean_bot_id = (bot_id or "").strip()
    if not clean_bot_id:
        raise ValueError("bot_id is required")
    if not isinstance(signing_secret, str) or not signing_secret:
        raise ValueError("signing_secret is required")
    clean_user_id = (user_id or "").strip()
    if not clean_user_id or len(clean_user_id) > 200:
        raise ValueError("user_id must be a non-empty string of at most 200 characters")
    if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int) or not (1 <= ttl_seconds <= MAX_TTL_SECONDS):
        raise ValueError(f"ttl_seconds must be an integer between 1 and {MAX_TTL_SECONDS}")

    iat = int(time.time()) if issued_at is None else int(issued_at)
    if iat <= 0:
        raise ValueError("issued_at must be a positive Unix timestamp")

    profile: dict[str, Any] = {}
    for key, val, max_len in (
        ("name", name, 200),
        ("email", email, 200),
        ("phone", phone, 200),
        ("avatar_url", avatar_url, 2048),
    ):
        if val is not None:
            if not isinstance(val, str) or len(val) > max_len:
                raise ValueError(f"{key} must be a string of at most {max_len} characters")
            if key == "avatar_url" and val and not val.startswith("https://"):
                raise ValueError("avatar_url must use https://")
            profile[key] = val

    if custom_attributes is not None:
        profile["custom_attributes"] = _validate_custom_attributes(custom_attributes)

    if profile:
        encoded_profile = json.dumps(profile, allow_nan=False, separators=(",", ":")).encode("utf-8")
        if len(encoded_profile) > MAX_PROFILE_BYTES:
            raise ValueError(f"Serialized profile exceeds {MAX_PROFILE_BYTES} byte limit")

    claims: dict[str, Any] = {
        "sub": clean_user_id,
        "aud": f"chatty:{clean_bot_id}",
        "iss": "chatty-customer",
        "iat": iat,
        "exp": iat + ttl_seconds,
    }
    if profile:
        claims["profile"] = profile

    header_bytes = json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode("utf-8")
    payload_bytes = json.dumps(claims, allow_nan=False, separators=(",", ":")).encode("utf-8")
    signing_input = f"{_b64url_encode(header_bytes)}.{_b64url_encode(payload_bytes)}".encode("ascii")
    sig = hmac.new(signing_secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
    return f"{signing_input.decode('ascii')}.{_b64url_encode(sig)}"


def verify_identity_token(
    token: str,
    signing_secret: str,
    bot_id: str,
    *,
    now: Optional[float] = None,
) -> dict[str, Any]:
    """Verify an HS256 Contact Identity JWT using pure stdlib constant-time HMAC."""
    parts = (token or "").split(".")
    if len(parts) != 3:
        raise ValueError("Invalid JWT structure")
    header_b64, payload_b64, sig_b64 = parts

    header = json.loads(_b64url_decode(header_b64).decode("utf-8"))
    if not isinstance(header, dict) or header.get("alg") != "HS256":
        raise ValueError(f"Unsupported JWT algorithm: {header.get('alg')!r}")

    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    expected_sig = hmac.new(signing_secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
    actual_sig = _b64url_decode(sig_b64)
    if not hmac.compare_digest(expected_sig, actual_sig):
        raise ValueError("Invalid JWT signature")

    claims = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
    if not isinstance(claims, dict):
        raise ValueError("Invalid JWT payload")

    current = time.time() if now is None else float(now)
    if claims.get("iss") != "chatty-customer":
        raise ValueError("Invalid JWT issuer")
    if claims.get("aud") != f"chatty:{bot_id}":
        raise ValueError("Invalid JWT audience")

    iat = claims.get("iat")
    exp = claims.get("exp")
    if (
        isinstance(iat, bool)
        or isinstance(exp, bool)
        or not isinstance(iat, int)
        or not isinstance(exp, int)
        or not (0 < exp - iat <= MAX_TTL_SECONDS)
        or iat > current
        or exp <= current
    ):
        raise ValueError("Invalid or expired JWT lifetime")

    return claims
