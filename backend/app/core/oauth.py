"""OAuth2 authorization-code + PKCE core: token/code generation, hashing,
and PKCE verification. Kept separate from app/routers/oauth.py so the
resolve-a-bearer-token logic (used by both the public API and the MCP
server) can import just this, not the router module.

Design mirrors chatty_api_keys' existing pattern deliberately: opaque
random tokens, stored as SHA-256 hashes only, raw value shown to the
caller exactly once at issuance. Scopes reuse the same chat|read|write|admin
vocabulary as API keys (see app/core/security.py's check_scope) so a single
mental model - and a single check_scope() call - covers both auth methods.
"""

from __future__ import annotations

import base64
from contextvars import ContextVar, Token
import datetime
import hashlib
import secrets
import time
from typing import Any, Optional

from fastapi import HTTPException
from app.core.clients import supabase
from app.core.db import run_db

VALID_SCOPES = frozenset({"chat", "read", "write", "admin"})

_current_request_var: ContextVar[Any] = ContextVar("chatty_oauth_current_request", default=None)
_resolved_principal_cache_var: ContextVar[Optional[dict[str, dict[str, Any]]]] = ContextVar(
    "chatty_oauth_principal_cache",
    default=None,
)


def set_request_context(request: Any) -> tuple[Token, Token]:
    """Bind the active HTTP Request and an isolated per-request principal cache."""
    req_tok = _current_request_var.set(request)
    cache_tok = _resolved_principal_cache_var.set({})
    return req_tok, cache_tok


def reset_request_context(tokens: tuple[Token, Token]) -> None:
    """Restore previous request/cache ContextVar state at the end of a request."""
    req_tok, cache_tok = tokens
    _current_request_var.reset(req_tok)
    _resolved_principal_cache_var.reset(cache_tok)


def validate_scopes(scopes: list[str] | str) -> list[str]:
    """Validate and normalize requested OAuth/API-key scopes against VALID_SCOPES."""
    if isinstance(scopes, str):
        raw_list = scopes.split()
    elif isinstance(scopes, (list, tuple, set)):
        raw_list = [str(s).strip() for s in scopes if str(s).strip()]
    else:
        raise HTTPException(status_code=400, detail="scopes must be a non-empty list of valid scope names")

    if not raw_list:
        raise HTTPException(status_code=400, detail="At least one valid scope is required")

    invalid = [s for s in raw_list if s not in VALID_SCOPES]
    if invalid:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid scope(s): {', '.join(invalid)}. Allowed scopes: {', '.join(sorted(VALID_SCOPES))}",
        )
    # Deduplicate preserving order
    seen: set[str] = set()
    normalized: list[str] = []
    for s in raw_list:
        if s not in seen:
            seen.add(s)
            normalized.append(s)
    return normalized

ACCESS_TOKEN_TTL_SECONDS = 60 * 60          # 1 hour
REFRESH_TOKEN_TTL_SECONDS = 60 * 60 * 24 * 30  # 30 days
AUTH_CODE_TTL_SECONDS = 5 * 60               # 5 minutes, single-use

_ACCESS_TOKEN_PREFIX = "chatty_oat_"   # OAuth Access Token
_REFRESH_TOKEN_PREFIX = "chatty_ort_"  # OAuth Refresh Token
_CLIENT_ID_PREFIX = "chatty_client_"
_CLIENT_SECRET_PREFIX = "chatty_secret_"


def hash_token(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def _new_opaque_token(prefix: str) -> str:
    return f"{prefix}{secrets.token_urlsafe(32)}"


def new_client_id() -> str:
    return _new_opaque_token(_CLIENT_ID_PREFIX)


def new_client_secret() -> str:
    return _new_opaque_token(_CLIENT_SECRET_PREFIX)


def new_authorization_code() -> str:
    return secrets.token_urlsafe(32)


def verify_pkce(code_verifier: Optional[str], code_challenge: Optional[str], method: Optional[str]) -> bool:
    """RFC 7636. `method` is "S256" (required in practice - plain is not
    accepted here) or absent (no PKCE was used at /authorize time, in which
    case a verifier must not be supplied either)."""
    if not code_challenge:
        return not code_verifier
    if not code_verifier:
        return False
    if method != "S256":
        return False
    digest = hashlib.sha256(code_verifier.encode()).digest()
    computed = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    return secrets.compare_digest(computed, code_challenge)


async def issue_tokens(*, client_id: str, user_id: str, scope: str) -> dict[str, Any]:
    """Mint a fresh access+refresh token pair and persist their hashes.
    Returns the RAW values - the only time they're ever available."""
    access_token = _new_opaque_token(_ACCESS_TOKEN_PREFIX)
    refresh_token = _new_opaque_token(_REFRESH_TOKEN_PREFIX)
    now = time.time()
    row = {
        "access_token_hash": hash_token(access_token),
        "refresh_token_hash": hash_token(refresh_token),
        "client_id": client_id,
        "user_id": user_id,
        "scope": scope,
        "access_expires_at": _iso(now + ACCESS_TOKEN_TTL_SECONDS),
        "refresh_expires_at": _iso(now + REFRESH_TOKEN_TTL_SECONDS),
    }
    await run_db(lambda: supabase.table("chatty_oauth_tokens").insert(row).execute())
    return {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "token_type": "Bearer",
        "expires_in": ACCESS_TOKEN_TTL_SECONDS,
        "scope": scope,
    }


def _iso(unix_ts: float) -> str:
    import datetime
    return datetime.datetime.fromtimestamp(unix_ts, tz=datetime.timezone.utc).isoformat()


async def resolve_access_token(authorization: Optional[str]) -> dict[str, Any]:
    """Validate a Bearer OAuth access token, return its token row (with
    user_id + scope). Raises 401 on anything invalid/expired/revoked."""
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Missing Bearer token")
    raw = authorization.split(" ", 1)[1].strip()
    if not raw.startswith(_ACCESS_TOKEN_PREFIX):
        raise HTTPException(status_code=401, detail="Not a valid OAuth access token")
    digest = hash_token(raw)
    res = await run_db(lambda: supabase.table("chatty_oauth_tokens").select("*").eq(
        "access_token_hash", digest).execute())
    row = res.data[0] if res.data else None
    if not row:
        raise HTTPException(status_code=401, detail="Invalid or expired access token")
    if row.get("revoked"):
        raise HTTPException(status_code=401, detail="Access token revoked")
    expires_value = row["access_expires_at"]
    expires_at = (expires_value if isinstance(expires_value, datetime.datetime)
                  else datetime.datetime.fromisoformat(str(expires_value).replace("Z", "+00:00")))
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=datetime.timezone.utc)
    if expires_at < datetime.datetime.now(datetime.timezone.utc):
        raise HTTPException(status_code=401, detail="Access token expired")
    result_row = dict(row)
    result_row["_expires_at_ts"] = int(expires_at.timestamp())
    return result_row




async def resolve_principal(authorization: Optional[str], request: Any = None) -> dict[str, Any]:
    """Unified auth for endpoints that accept EITHER an OAuth access token
    (chatty_oat_...) or a legacy per-bot API key (chatty_sk_...) - bot
    listing/creation only makes sense for the former (a user-scoped
    principal spanning every bot they own), while existing single-bot
    endpoints keep working for both by additionally checking bot ownership
    (see require_bot_access below).

    Returns a common shape:
      {"auth_type": "oauth", "user_id": ..., "scopes": [...], "client_id": ..., "expires_at": <int|None>}
      {"auth_type": "api_key", "user_id": ..., "scopes": [...], "bot_id": ..., "key_row": {...}, "expires_at": None}

    IMPORTANT: "user_id" here is always the Supabase **auth_user_id**, not
    the internal `users.id` - matching chatty_bots.user_id and
    chatty_api_keys.user_id's own convention (see bots.py, admin.py,
    crawl.py, onboarding.py, public_api.py: every one of them compares
    chatty_bots.user_id against user["auth_user_id"]). Both branches below
    already return the right thing (chatty_api_keys.user_id was always
    written as auth_user_id - see public_api.py's key-creation endpoint);
    the OAuth token issuance side (oauth.py's authorize_decision) is what
    has to store auth_user_id too, or every downstream require_bot_access
    check silently compares the wrong id space.
    """
    eff_request = request if request is not None else _current_request_var.get()
    cache = _resolved_principal_cache_var.get()
    cache_key = (authorization or "").strip()
    if cache is not None and cache_key and cache_key in cache:
        return cache[cache_key]

    raw = (authorization or "").split(" ", 1)[-1].strip()
    if raw.startswith(_ACCESS_TOKEN_PREFIX):
        token_row = await resolve_access_token(authorization)
        if eff_request is not None:
            from app.core import security as _sec
            await _sec.check_ip_rate(eff_request)
        expires_at_ts = token_row.get("_expires_at_ts")
        if expires_at_ts is None and token_row.get("access_expires_at"):
            try:
                exp_val = token_row["access_expires_at"]
                exp_dt = (
                    exp_val if isinstance(exp_val, datetime.datetime)
                    else datetime.datetime.fromisoformat(str(exp_val).replace("Z", "+00:00"))
                )
                if exp_dt.tzinfo is None:
                    exp_dt = exp_dt.replace(tzinfo=datetime.timezone.utc)
                expires_at_ts = int(exp_dt.timestamp())
            except Exception:
                expires_at_ts = None
        principal: dict[str, Any] = {
            "auth_type": "oauth",
            "user_id": token_row["user_id"],
            "scopes": (token_row.get("scope") or "").split(),
            "client_id": token_row["client_id"],
            "expires_at": expires_at_ts,
        }
        if cache is not None and cache_key:
            cache[cache_key] = principal
        return principal

    # API key path - resolved directly to avoid importing main.py (circular router imports)
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Missing Bearer API key")
    raw_key = authorization.split(" ", 1)[1].strip()
    key_hash = hash_token(raw_key)
    key_res = await run_db(lambda: supabase.table("chatty_api_keys").select("*").eq(
        "key_hash", key_hash).execute())
    key_row = key_res.data[0] if key_res.data else None
    if not key_row:
        raise HTTPException(status_code=401, detail="Invalid API key")
    if key_row.get("revoked"):
        raise HTTPException(status_code=401, detail="API key revoked")
    if eff_request is not None:
        from app.core import security as _sec
        _sec.check_ip_allowlist(key_row, eff_request)
        await _sec.check_ip_rate(eff_request)
        key_id = str(key_row.get("id") or "")
        if key_id and await _sec.ip_rate_limited(f"apikey:{key_id}", limit=60, window=60):
            raise HTTPException(
                status_code=429,
                detail="API key rate limit exceeded. Please slow down.",
                headers={"Retry-After": "60"},
            )
    principal = {
        "auth_type": "api_key",
        "user_id": key_row["user_id"],
        "scopes": key_row.get("scopes") or ["chat", "read"],
        "bot_id": key_row.get("bot_id"),
        "key_row": key_row,
        "expires_at": None,
    }
    if cache is not None and cache_key:
        cache[cache_key] = principal
    return principal


async def record_api_key_usage(key_id: str) -> None:
    """Increment request_count atomically and set last_used_at to now()."""
    if not key_id:
        return
    try:
        await run_db(lambda: supabase.rpc("increment_api_key_usage", {"p_key_id": key_id}).execute())
    except Exception:
        try:
            import datetime
            now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
            await run_db(lambda: supabase.table("chatty_api_keys").update({
                "last_used_at": now_iso,
            }).eq("id", key_id).execute())
        except Exception:
            pass


def check_principal_scope(principal: dict[str, Any], required: str) -> None:
    scopes = principal.get("scopes") or []
    if "admin" in scopes or required in scopes:
        return
    raise HTTPException(
        status_code=403,
        detail=f"Missing required scope '{required}'. Granted scopes: {scopes}.",
    )


async def user_dict_for_principal(principal: dict[str, Any]) -> dict[str, Any]:
    """Bridges an OAuth/API-key principal into the full `users` row shape
    app.core.permissions.verify_bot_permission expects (auth_user_id +
    email, for its owner-vs-team-member RBAC check) while preserving
    `auth_type`, `principal_bot_id`, and `scopes` for downstream boundary checks."""
    from app.core.deps import get_user_by_auth_id  # local import avoids a cycle

    user = await run_db(lambda: get_user_by_auth_id(principal["user_id"]))
    enriched = dict(user)
    enriched["auth_type"] = principal.get("auth_type")
    enriched["principal_bot_id"] = principal.get("bot_id")
    enriched["scopes"] = list(principal.get("scopes") or [])
    return enriched


async def require_bot_access(principal: dict[str, Any], bot_id: str) -> dict[str, Any]:
    """Confirms `principal` may act on `bot_id`, returning the bot row.

    - api_key principals are only ever scoped to the one bot their key was
      minted for (unrelated to this specific bot_id -> 403, not a lookup).
    - oauth principals may act on any bot they own (chatty_bots.user_id
      matches the token's user_id) - checked by an actual query, since one
      user can own several bots.
    """
    if principal.get("auth_type") == "api_key":
        if principal.get("bot_id"):
            if principal["bot_id"] != bot_id:
                raise HTTPException(status_code=403, detail="This API key is only authorized for its assigned bot")

    res = await run_db(lambda: supabase.table("chatty_bots").select("*").eq("id", bot_id).execute())
    bot = res.data[0] if res.data else None
    if not bot:
        raise HTTPException(status_code=404, detail="Bot not found")
    if principal["auth_type"] == "oauth" and bot.get("user_id") != principal["user_id"]:
        raise HTTPException(status_code=404, detail="Bot not found")
    if principal.get("auth_type") == "api_key" and not principal.get("bot_id"):
        if not principal.get("user_id") or bot.get("user_id") != principal["user_id"]:
            raise HTTPException(status_code=403, detail="This API key is not authorized for this bot")
    return bot
