"""FastAPI dependencies for unified authentication (Supabase JWT, OAuth2 access tokens, and API keys)."""

from __future__ import annotations

import json
import logging
from typing import Any, Optional

import jwt
from fastapi import Depends, Header, HTTPException, Request
from jwt import PyJWKClient

from app.core.clients import supabase
from app.core.config import SUPABASE_JWT_SECRET, SUPABASE_URL

logger = logging.getLogger("chatty.auth")

_JWKS_URL = f"{SUPABASE_URL}/auth/v1/.well-known/jwks.json"
_jwks_client = PyJWKClient(_JWKS_URL, cache_keys=True, lifespan=3600)

_SERVER_TOKEN_PREFIXES = ("chatty_oat_", "chatty_sk_")
_READ_ONLY_POST_PATHS = frozenset({
    "/api/v1/plugins/validate-manifest",
})
_SINGLE_BOT_FORBIDDEN_PREFIXES = (
    "/api/v1/orgs",
    "/api/account",
    "/api/billing",
    "/api/oauth",
    "/api/admin/affiliates",
)


def verify_supabase_jwt(authorization: Optional[str] = Header(None)) -> dict[str, Any]:
    """Verify a Supabase access-token JWT using JWKS, with legacy HS256 fallback."""
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="missing bearer token")
    token = authorization.split(" ", 1)[1].strip()

    last_err: Optional[Exception] = None
    try:
        signing_key = _jwks_client.get_signing_key_from_jwt(token).key
        claims = jwt.decode(
            token,
            signing_key,
            algorithms=["ES256", "RS256"],
            audience="authenticated",
        )
        if claims.get("sub"):
            return claims
    except Exception as exc:  # noqa: BLE001 - fall through to legacy
        last_err = exc

    if SUPABASE_JWT_SECRET:
        try:
            claims = jwt.decode(
                token,
                SUPABASE_JWT_SECRET,
                algorithms=["HS256"],
                audience="authenticated",
            )
            if claims.get("sub"):
                return claims
        except jwt.PyJWTError as exc:
            last_err = exc

    if last_err is not None:
        logger.debug("Supabase JWT verification failed: %s", type(last_err).__name__)
    raise HTTPException(status_code=401, detail="Invalid or expired token")


def get_user_by_auth_id(auth_user_id: str, email: Optional[str] = None) -> dict[str, Any]:
    res = (
        supabase.table("users")
        .select("*")
        .eq("auth_user_id", auth_user_id)
        .limit(1)
        .execute()
    )
    if not res.data:
        insert_data: dict[str, Any] = {"auth_user_id": auth_user_id}
        if email:
            insert_data["email"] = email.lower().strip()
        ins = supabase.table("users").insert(insert_data).execute()
        return ins.data[0]
    user = res.data[0]
    if email and not user.get("email"):
        clean_email = email.lower().strip()
        try:
            supabase.table("users").update({"email": clean_email}).eq("id", user["id"]).execute()
            user["email"] = clean_email
        except Exception:
            pass
    return user


def _required_scope_for_request(request: Request) -> str:
    method = (request.method or "GET").upper()
    path = request.url.path or ""
    if method in ("GET", "HEAD", "OPTIONS"):
        return "read"
    if path in _READ_ONLY_POST_PATHS or path.endswith("/external-kb/query"):
        return "read"
    return "write"


async def _extract_request_bot_id(request: Request) -> Optional[str]:
    bot_id = request.path_params.get("bot_id") or request.query_params.get("bot_id")
    if bot_id:
        return str(bot_id).strip()
    content_type = (request.headers.get("content-type") or "").lower()
    if (request.method or "").upper() in ("POST", "PUT", "PATCH", "DELETE") and "application/json" in content_type:
        try:
            raw = await request.body()
            if raw:
                parsed = json.loads(raw)
                if isinstance(parsed, dict) and parsed.get("bot_id"):
                    return str(parsed["bot_id"]).strip()
        except Exception:
            pass
    return None


def verify_bearer_jwt(authorization: Optional[str] = Header(None)) -> dict[str, Any]:
    return verify_supabase_jwt(authorization)


async def require_user(
    request: Request,
    authorization: Optional[str] = Header(None),
) -> dict[str, Any]:
    """Unified user authentication dependency.

    Supports:
      1. Server SDK OAuth2 access tokens (`chatty_oat_*`) — resolved via
         `app.core.oauth.resolve_principal` with scope enforcement (`read`/`write`/`admin`).
      2. Per-bot or user API keys (`chatty_sk_*`) — resolved via
         `app.core.oauth.resolve_principal`, enforcing scopes AND strict single-bot
         isolation (rejected with 403 on mismatched `bot_id` or org-wide/multi-bot routes).
      3. Standard Supabase Auth JWTs (JWKS / HS256) — 100% preserved existing path.
    """
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="missing bearer token")

    raw_token = authorization.split(" ", 1)[1].strip()
    if raw_token.startswith(_SERVER_TOKEN_PREFIXES):
        from app.core import oauth as _oauth

        principal = await _oauth.resolve_principal(authorization, request=request)
        _oauth.check_principal_scope(principal, _required_scope_for_request(request))

        if principal.get("auth_type") == "api_key":
            assigned_bot_id = principal.get("bot_id")
            path = request.url.path or ""
            if assigned_bot_id:
                if path.startswith(_SINGLE_BOT_FORBIDDEN_PREFIXES):
                    raise HTTPException(
                        status_code=403,
                        detail="Single-bot API keys are not authorized for organization or account-wide routes.",
                    )
                target_bot_id = await _extract_request_bot_id(request)
                if not target_bot_id:
                    if path not in _READ_ONLY_POST_PATHS:
                        raise HTTPException(
                            status_code=403,
                            detail="Single-bot API keys are restricted to bot-scoped endpoints for their assigned bot.",
                        )
                elif target_bot_id != str(assigned_bot_id):
                    raise HTTPException(
                        status_code=403,
                        detail="This API key is only authorized for its assigned bot",
                    )

        user_dict = await _oauth.user_dict_for_principal(principal)
        enriched = dict(user_dict)
        enriched["auth_type"] = principal.get("auth_type")
        enriched["principal_bot_id"] = principal.get("bot_id")
        enriched["scopes"] = list(principal.get("scopes") or [])
        return enriched

    claims = verify_bearer_jwt(authorization)
    return get_user_by_auth_id(claims["sub"], email=claims.get("email"))


async def require_active_user(user: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
    """Dependency that ensures the authenticated user has an active 14-day trial or paid subscription."""
    from app.services.chatty_quota_service import check_bot_owner_subscription
    sub = await check_bot_owner_subscription(user, str(user.get("auth_user_id") or ""))
    if not sub.get("is_active"):
        raise HTTPException(
            status_code=402,
            detail=f"Subscription inactive ({sub.get('status')}): {sub.get('reason') or 'Please upgrade your plan to access this feature.'}",
        )
    return user


def get_monthly_token_usage(user_id: str) -> dict[str, Any]:
    """Return monthly token usage for a user. Defaults to 0 if not tracked."""
    return {"total_tokens": 0}
