"""OAuth2 authorization server for third-party developer / MCP client
access to a Chatty user's account (spans every bot they own - unlike
chatty_api_keys, which are minted for exactly one bot).

Flow (authorization-code + mandatory PKCE, matching the MCP spec's current
auth recommendation):
  1. MCP client discovers this AS via GET /.well-known/oauth-protected-resource
     (served by the MCP endpoint itself) or /.well-known/oauth-authorization-server.
  2. MCP client registers itself: POST /oauth/register (RFC 7591).
  3. MCP client opens the user's browser to GET /oauth/authorize?... - this
     backend has no HTML of its own, so it redirects to Chatty's frontend
     consent page, which is what actually calls consent-info / authorize
     below (authenticated as the logged-in dashboard user).
  4. User approves -> POST /api/oauth/authorize -> auth code minted -> the
     frontend redirects the browser to client's redirect_uri?code=...&state=...
  5. MCP client's local callback receives the code, calls POST /oauth/token
     (with its PKCE code_verifier) to get an access + refresh token.
"""

from __future__ import annotations

import base64
import datetime
import hmac
import logging
import os
from typing import Any, Optional
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, Header, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from app.core import oauth as _oauth
from app.core import security as _sec
from app.core.clients import supabase
from app.core.config import (
    CHATTY_BACKEND_URL,
    CHATTY_FRONTEND_URL,
    OAUTH_DCR_ALLOWED_REDIRECT_HOSTS,
    OAUTH_DCR_INITIAL_ACCESS_TOKEN,
)
from app.core.db import run_db
from app.core.deps import require_user
from app.schemas.oauth import (
    AuthorizeDecisionRequest,
    ClientRegistrationRequest,
    ClientRegistrationResponse,
    TokenRequest,
)

logger = logging.getLogger("chatty")

router = APIRouter()

_BACKEND_BASE_URL = CHATTY_BACKEND_URL

_SCOPE_DESCRIPTIONS = {
    "chat": "Send messages to your bots and read their replies",
    "read": "Read your bots' configuration, leads, conversations, and analytics",
    "write": "Create bots and change their configuration, knowledge base, and webhooks",
    "admin": "Full access, including API key and webhook management",
}

_TOKEN_NO_STORE_HEADERS = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
}


# ---------------------------------------------------------------------------
# Discovery metadata
# ---------------------------------------------------------------------------


@router.get("/.well-known/oauth-authorization-server", tags=["OAuth2"])
async def oauth_authorization_server_metadata():
    metadata = {
        "issuer": _BACKEND_BASE_URL,
        "authorization_endpoint": f"{_BACKEND_BASE_URL}/oauth/authorize",
        "token_endpoint": f"{_BACKEND_BASE_URL}/oauth/token",
        "revocation_endpoint": f"{_BACKEND_BASE_URL}/oauth/revoke",
        "scopes_supported": list(_SCOPE_DESCRIPTIONS.keys()),
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "token_endpoint_auth_methods_supported": ["none", "client_secret_post", "client_secret_basic"],
        "code_challenge_methods_supported": ["S256"],
        "registration_endpoint": f"{_BACKEND_BASE_URL}/oauth/register",
    }
    return metadata


_MCP_RESOURCE_URL = f"{_BACKEND_BASE_URL}/mcp"


def _protected_resource_metadata() -> dict[str, Any]:
    return {
        "resource": _MCP_RESOURCE_URL,
        "authorization_servers": [_BACKEND_BASE_URL],
        "scopes_supported": list(_SCOPE_DESCRIPTIONS.keys()),
    }


# RFC 9728 (oauth-protected-resource) is ALSO auto-served by the MCP mount
# itself (app/routers/mcp.py, via FastMCP's AuthSettings.resource_server_url)
# - in theory at /.well-known/oauth-protected-resource/mcp per the spec's
# path-scoped convention. In practice this repo's local TestClient and the
# real deployed Cloud Run service disagreed about which of
# /.well-known/oauth-protected-resource and its /mcp-suffixed sibling
# FastMCP actually serves (a discrepancy not worth chasing further - root
# cause unconfirmed). These two explicit routes, registered ahead of the
# MCP mount in main.py's app.mount("/", ...) call, make both paths work
# deterministically regardless of environment, rather than depending on
# FastMCP's own registration for either.
@router.get("/.well-known/oauth-protected-resource", tags=["OAuth2"])
async def oauth_protected_resource_metadata_root():
    return _protected_resource_metadata()


@router.get("/.well-known/oauth-protected-resource/mcp", tags=["OAuth2"])
async def oauth_protected_resource_metadata_mcp():
    return _protected_resource_metadata()


# ---------------------------------------------------------------------------
# Dynamic client registration (RFC 7591)
# ---------------------------------------------------------------------------


def _is_loopback_redirect(uri: str) -> bool:
    from urllib.parse import urlsplit
    parsed = urlsplit(uri)
    return parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost", "::1"}


def _validate_redirect_uri(uri: str) -> None:
    from urllib.parse import urlsplit
    parsed = urlsplit(uri)
    if parsed.fragment or parsed.username or parsed.password or not parsed.hostname:
        raise HTTPException(status_code=400, detail="redirect_uri must not contain a fragment or credentials")
    host = parsed.hostname.lower().rstrip(".")
    if _is_loopback_redirect(uri):
        return
    if parsed.scheme != "https":
        raise HTTPException(status_code=400, detail="redirect_uri must be https (or a loopback URL)")
    if OAUTH_DCR_ALLOWED_REDIRECT_HOSTS and host not in OAUTH_DCR_ALLOWED_REDIRECT_HOSTS:
        raise HTTPException(status_code=400, detail="redirect_uri host is not allowlisted")


def _matches_registered_redirect(requested_uri: str, registered_uris: list[str]) -> bool:
    if requested_uri in registered_uris:
        return True
    if _is_loopback_redirect(requested_uri):
        from urllib.parse import urlsplit
        req = urlsplit(requested_uri)
        for reg in registered_uris:
            if _is_loopback_redirect(reg):
                r = urlsplit(reg)
                # RFC 8252 §7.3: Native loopback redirect URIs may use any port chosen at runtime
                if (
                    req.scheme == r.scheme
                    and req.hostname in {"127.0.0.1", "localhost", "::1"}
                    and r.hostname in {"127.0.0.1", "localhost", "::1"}
                    and req.path.rstrip("/") == r.path.rstrip("/")
                ):
                    return True
    return False


def _allow_open_dcr() -> bool:
    return os.environ.get("OAUTH_ALLOW_OPEN_DCR", "false").strip().lower() in {"1", "true", "yes"}


def _validate_resource_indicator(resource: Optional[str]) -> Optional[str]:
    """RFC 8707 resource parameter validation: allow only this backend or its /mcp resource."""
    if resource is None or not str(resource).strip():
        return None
    normalized = str(resource).strip().rstrip("/")
    allowed = {
        _BACKEND_BASE_URL.rstrip("/"),
        _MCP_RESOURCE_URL.rstrip("/"),
    }
    if normalized not in allowed:
        raise HTTPException(
            status_code=400,
            detail="invalid_target: resource parameter does not match an authorized resource for this server",
        )
    return normalized


@router.post("/oauth/register", tags=["OAuth2"], response_model=ClientRegistrationResponse)
async def register_client(
    body: ClientRegistrationRequest,
    request: Request,
    authorization: Optional[str] = Header(None),
    x_initial_access_token: Optional[str] = Header(None),
):
    await _sec.check_ip_rate(request, limit=20, window=3600)

    presented = x_initial_access_token
    if authorization and authorization.lower().startswith("bearer "):
        presented = authorization[7:].strip()
    if OAUTH_DCR_INITIAL_ACCESS_TOKEN:
        if not presented or not hmac.compare_digest(presented, OAUTH_DCR_INITIAL_ACCESS_TOKEN):
            raise HTTPException(status_code=401, detail="A valid initial access token is required")
    elif not _allow_open_dcr():
        raise HTTPException(
            status_code=403,
            detail=(
                "Dynamic client registration is disabled. Configure OAUTH_DCR_INITIAL_ACCESS_TOKEN "
                "or explicitly set OAUTH_ALLOW_OPEN_DCR=true."
            ),
        )
    if not body.redirect_uris:
        raise HTTPException(status_code=400, detail="redirect_uris is required")
    if len(body.redirect_uris) > 10:
        raise HTTPException(status_code=400, detail="At most 10 redirect_uris are allowed")
    for uri in body.redirect_uris:
        _validate_redirect_uri(uri)

    is_confidential = body.token_endpoint_auth_method in ("client_secret_post", "client_secret_basic")
    client_id = _oauth.new_client_id()
    client_secret = _oauth.new_client_secret() if is_confidential else None

    row = {
        "client_id": client_id,
        "client_secret_hash": _oauth.hash_token(client_secret) if client_secret else None,
        "is_confidential": is_confidential,
        "client_name": body.client_name[:100],
        "redirect_uris": body.redirect_uris,
    }
    await run_db(lambda: supabase.table("chatty_oauth_clients").insert(row).execute())

    return ClientRegistrationResponse(
        client_id=client_id,
        client_secret=client_secret,
        client_name=row["client_name"],
        redirect_uris=body.redirect_uris,
        token_endpoint_auth_method=(
            body.token_endpoint_auth_method if is_confidential else "none"
        ),
    )


# ---------------------------------------------------------------------------
# Authorization endpoint - this backend has no HTML pages, so GET /oauth/authorize
# just forwards the request to Chatty's own frontend, which renders the real
# consent screen and calls the two authenticated endpoints below.
# ---------------------------------------------------------------------------


@router.get("/oauth/authorize", tags=["OAuth2"])
async def authorize_redirect(
    client_id: str,
    redirect_uri: str,
    response_type: str = "code",
    scope: str = "chat read",
    state: Optional[str] = None,
    code_challenge: Optional[str] = None,
    code_challenge_method: Optional[str] = None,
    resource: Optional[str] = None,
):
    if response_type != "code":
        raise HTTPException(status_code=400, detail="Only response_type=code is supported")
    if not code_challenge or code_challenge_method != "S256":
        raise HTTPException(status_code=400, detail="PKCE with S256 is required")
    normalized_scopes = _oauth.validate_scopes(scope)
    validated_resource = _validate_resource_indicator(resource)
    client = await _get_client_or_404(client_id)
    if not _matches_registered_redirect(redirect_uri, client["redirect_uris"]):
        raise HTTPException(status_code=400, detail="redirect_uri does not match a registered URI for this client")
    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "scope": " ".join(normalized_scopes),
    }
    if state:
        params["state"] = state
    if validated_resource:
        params["resource"] = validated_resource
    if code_challenge:
        params["code_challenge"] = code_challenge
        params["code_challenge_method"] = code_challenge_method or "S256"
    return RedirectResponse(f"{CHATTY_FRONTEND_URL}/oauth/consent?{urlencode(params)}")


async def _get_client_or_404(client_id: str) -> dict[str, Any]:
    res = await run_db(lambda: supabase.table("chatty_oauth_clients").select("*").eq(
        "client_id", client_id).execute())
    client = res.data[0] if res.data else None
    if not client:
        raise HTTPException(status_code=400, detail="Unknown client_id")
    return client


@router.get("/api/oauth/consent-info", tags=["OAuth2"])
async def consent_info(
    client_id: str,
    scope: str = "chat read",
    user: dict[str, Any] = Depends(require_user),
):
    """Authenticated as the logged-in dashboard user - the frontend calls
    this to render "<App> wants to: ...". Requires login first, same as
    every other /api/* route in this backend; the frontend consent page is
    responsible for redirecting to /login if there's no session yet."""
    client = await _get_client_or_404(client_id)
    scopes = _oauth.validate_scopes(scope)
    return {
        "client_name": client["client_name"],
        "scopes": [{"id": s, "description": _SCOPE_DESCRIPTIONS.get(s, s)} for s in scopes],
        "user_email": user.get("email"),
    }


@router.post("/api/oauth/authorize", tags=["OAuth2"])
async def authorize_decision(
    body: AuthorizeDecisionRequest,
    user: dict[str, Any] = Depends(require_user),
):
    client = await _get_client_or_404(body.client_id)
    if not _matches_registered_redirect(body.redirect_uri, client["redirect_uris"]):
        raise HTTPException(status_code=400, detail="redirect_uri does not match a registered URI for this client")
    if not body.code_challenge or body.code_challenge_method != "S256":
        raise HTTPException(status_code=400, detail="PKCE with S256 is required")
    normalized_scope = " ".join(_oauth.validate_scopes(body.scope))

    if not body.approve:
        params = {"error": "access_denied"}
        if body.state:
            params["state"] = body.state
        return {"redirect_url": f"{body.redirect_uri}?{urlencode(params)}"}

    code = _oauth.new_authorization_code()
    row = {
        "code": code,
        "client_id": body.client_id,
        # auth_user_id, not the internal users.id - chatty_bots.user_id (and
        # every other bot-ownership check in this codebase: bots.py, admin.py,
        # crawl.py, onboarding.py, public_api.py) is keyed on auth_user_id.
        # Storing the internal id here would make OAuth-created bots invisible
        # to the dashboard and vice versa - every downstream principal["user_id"]
        # comparison (require_bot_access, bots_service.create_bot/list_bots)
        # depends on this being the same id space.
        "user_id": user["auth_user_id"],
        "redirect_uri": body.redirect_uri,
        "scope": normalized_scope,
        "code_challenge": body.code_challenge,
        "code_challenge_method": body.code_challenge_method,
        "expires_at": (datetime.datetime.now(datetime.timezone.utc)
                       + datetime.timedelta(seconds=_oauth.AUTH_CODE_TTL_SECONDS)).isoformat(),
    }
    await run_db(lambda: supabase.table("chatty_oauth_codes").insert(row).execute())

    params = {"code": code}
    if body.state:
        params["state"] = body.state
    return {"redirect_url": f"{body.redirect_uri}?{urlencode(params)}"}


# ---------------------------------------------------------------------------
# Token endpoint - RFC 6749 §3.2 requires application/x-www-form-urlencoded,
# not JSON. Off-the-shelf OAuth2 client libraries (which is what real MCP
# clients use) send exactly this and nothing else, so this has to be Form(...)
# fields for actual interoperability, not a Pydantic JSON body.
# ---------------------------------------------------------------------------


def _extract_basic_client_creds(
    authorization: Optional[str],
    client_id: Optional[str],
    client_secret: Optional[str],
) -> tuple[Optional[str], Optional[str]]:
    if authorization and authorization.lower().startswith("basic "):
        try:
            decoded = base64.b64decode(authorization[6:].strip()).decode("utf-8")
            if ":" in decoded:
                basic_id, basic_secret = decoded.split(":", 1)
                return client_id or basic_id, client_secret or basic_secret
        except Exception:
            raise HTTPException(status_code=401, detail="Invalid Basic authorization header")
    return client_id, client_secret


@router.post("/oauth/token", tags=["OAuth2"])
async def token(
    grant_type: str = Form(...),
    code: Optional[str] = Form(None),
    redirect_uri: Optional[str] = Form(None),
    client_id: Optional[str] = Form(None),
    client_secret: Optional[str] = Form(None),
    code_verifier: Optional[str] = Form(None),
    refresh_token: Optional[str] = Form(None),
    resource: Optional[str] = Form(None),
    authorization: Optional[str] = Header(None),
):
    _validate_resource_indicator(resource)
    eff_client_id, eff_client_secret = _extract_basic_client_creds(authorization, client_id, client_secret)
    body = TokenRequest(
        grant_type=grant_type,
        code=code,
        redirect_uri=redirect_uri,
        client_id=eff_client_id,
        client_secret=eff_client_secret,
        code_verifier=code_verifier,
        refresh_token=refresh_token,
    )
    if body.grant_type == "authorization_code":
        result = await _grant_authorization_code(body)
        return JSONResponse(content=result, headers=_TOKEN_NO_STORE_HEADERS)
    if body.grant_type == "refresh_token":
        result = await _grant_refresh_token(body)
        return JSONResponse(content=result, headers=_TOKEN_NO_STORE_HEADERS)
    raise HTTPException(status_code=400, detail=f"Unsupported grant_type: {body.grant_type}")


async def _authenticate_client(client_id: Optional[str], client_secret: Optional[str]) -> dict[str, Any]:
    if not client_id:
        raise HTTPException(status_code=401, detail="client_id is required")
    client = await _get_client_or_404(client_id)
    if client["is_confidential"]:
        expected_hash = str(client.get("client_secret_hash") or "")
        if not client_secret or not expected_hash or not hmac.compare_digest(_oauth.hash_token(client_secret), expected_hash):
            raise HTTPException(status_code=401, detail="Invalid client credentials")
    return client


async def _grant_authorization_code(body: TokenRequest):
    if not body.code or not body.redirect_uri:
        raise HTTPException(status_code=400, detail="code and redirect_uri are required")
    client = await _authenticate_client(body.client_id, body.client_secret)

    res = await run_db(lambda: supabase.table("chatty_oauth_codes").select("*").eq("code", body.code).execute())
    code_row = res.data[0] if res.data else None
    if not code_row:
        raise HTTPException(status_code=400, detail="Invalid authorization code")

    expires_value = code_row["expires_at"]
    expires_at = (expires_value if isinstance(expires_value, datetime.datetime)
                  else datetime.datetime.fromisoformat(str(expires_value).replace("Z", "+00:00")))
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=datetime.timezone.utc)
    if (
        code_row["used"]
        or expires_at < datetime.datetime.now(datetime.timezone.utc)
        or code_row["client_id"] != client["client_id"]
        or code_row["redirect_uri"] != body.redirect_uri
    ):
        raise HTTPException(status_code=400, detail="Authorization code is invalid, expired, or already used")

    if not _oauth.verify_pkce(body.code_verifier, code_row.get("code_challenge"), code_row.get("code_challenge_method")):
        raise HTTPException(status_code=400, detail="PKCE verification failed")

    # Single-use atomic conditional update: only succeed if row was still unused.
    consume_res = await run_db(
        lambda: supabase.table("chatty_oauth_codes")
        .update({"used": True})
        .eq("code", body.code)
        .eq("used", False)
        .execute()
    )
    if not getattr(consume_res, "data", None):
        raise HTTPException(status_code=400, detail="Authorization code has already been used")

    return await _oauth.issue_tokens(client_id=client["client_id"], user_id=code_row["user_id"], scope=code_row["scope"])


async def _grant_refresh_token(body: TokenRequest):
    if not body.refresh_token:
        raise HTTPException(status_code=400, detail="refresh_token is required")
    client = await _authenticate_client(body.client_id, body.client_secret)

    refresh_digest = _oauth.hash_token(body.refresh_token)
    res = await run_db(lambda: supabase.table("chatty_oauth_tokens").select("*").eq(
        "refresh_token_hash", refresh_digest).execute())
    old = res.data[0] if res.data else None
    if not old:
        raise HTTPException(status_code=400, detail="Invalid refresh token")

    if old["revoked"] or old["client_id"] != client["client_id"]:
        raise HTTPException(status_code=400, detail="Refresh token is invalid or revoked")
    if old.get("refresh_expires_at"):
        refresh_value = old["refresh_expires_at"]
        refresh_expires = (refresh_value if isinstance(refresh_value, datetime.datetime)
                           else datetime.datetime.fromisoformat(str(refresh_value).replace("Z", "+00:00")))
        if refresh_expires.tzinfo is None:
            refresh_expires = refresh_expires.replace(tzinfo=datetime.timezone.utc)
        if refresh_expires < datetime.datetime.now(datetime.timezone.utc):
            raise HTTPException(status_code=400, detail="Refresh token expired")

    # Rotate atomically: revoke only if still active so concurrent refreshes cannot double-mint.
    revoke_res = await run_db(
        lambda: supabase.table("chatty_oauth_tokens")
        .update({"revoked": True})
        .eq("id", old["id"])
        .eq("revoked", False)
        .execute()
    )
    if not getattr(revoke_res, "data", None):
        raise HTTPException(status_code=400, detail="Refresh token has already been rotated or revoked")
    return await _oauth.issue_tokens(client_id=client["client_id"], user_id=old["user_id"], scope=old["scope"])


# ---------------------------------------------------------------------------
# Revocation (RFC 7009)
# ---------------------------------------------------------------------------


@router.post("/oauth/revoke", tags=["OAuth2"])
async def revoke_token(
    token: str = Form(...),
    token_type_hint: Optional[str] = Form(None),
    client_id: Optional[str] = Form(None),
    client_secret: Optional[str] = Form(None),
    authorization: Optional[str] = Header(None),
):
    # RFC 7009 §2.1: Confidential clients must authenticate; unknown tokens still return 200.
    eff_client_id, eff_client_secret = _extract_basic_client_creds(authorization, client_id, client_secret)
    authenticated_client: Optional[dict[str, Any]] = None
    if eff_client_id:
        authenticated_client = await _authenticate_client(eff_client_id, eff_client_secret)

    digest = _oauth.hash_token(token)
    lookup_res = await run_db(
        lambda: supabase.table("chatty_oauth_tokens")
        .select("id, client_id, revoked")
        .or_(f"access_token_hash.eq.{digest},refresh_token_hash.eq.{digest}")
        .execute()
    )
    rows = getattr(lookup_res, "data", None) or []
    if not rows:
        return {"status": "ok"}

    token_row = rows[0]
    token_client_id = token_row.get("client_id")
    if token_client_id:
        owner_res = await run_db(
            lambda: supabase.table("chatty_oauth_clients")
            .select("client_id, is_confidential, client_secret_hash")
            .eq("client_id", token_client_id)
            .execute()
        )
        owner_client = (getattr(owner_res, "data", None) or [None])[0]
        if owner_client and owner_client.get("is_confidential"):
            if not authenticated_client or authenticated_client.get("client_id") != token_client_id:
                raise HTTPException(status_code=401, detail="Confidential client authentication required to revoke this token")
        elif authenticated_client and authenticated_client.get("client_id") != token_client_id:
            return {"status": "ok"}

    await run_db(
        lambda: supabase.table("chatty_oauth_tokens")
        .update({"revoked": True})
        .eq("id", token_row["id"])
        .execute()
    )
    return {"status": "ok"}
