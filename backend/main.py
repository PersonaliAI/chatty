"""Chatty Dedicated API Backend.

A dedicated FastAPI service that powers Chatty:
  * Widget chat stream, theme, and polling endpoints (/api/widget/*)
  * Visual Flow Architect AI Copilot engine (/api/flow/*)
  * Knowledge base document indexing, RAG, and website web crawler (/api/kb/*)
  * Dashboard Inbox, session locking, human live agent takeover (/api/admin/inbox/*)
  * Lead capture, dynamic schema management, and CSV exports (/api/leads/*)
  * Billing checkout and customer subscription management (/api/billing/*)
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import logging
import os
import random
import secrets
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import asyncio
import httpx
import jwt
from fastapi import (
    BackgroundTasks,
    Body,
    Depends,
    File,
    Form,
    Header,
    HTTPException,
    Request,
    UploadFile,
)
from fastapi.responses import JSONResponse, RedirectResponse, StreamingResponse, PlainTextResponse, Response
from google.genai import errors as genai_errors
from google.genai import types as genai_types
from pydantic import BaseModel

from plugins import agent_tools
from plugins import doc_rag
from plugins import google_integrations as g
from plugins import llm_providers
from plugins import microsoft_integrations as ms
from plugins import notifications as notify
from plugins.widget_brain import run_widget_assistant, GEMINI_FALLBACK_MODELS, MAX_TOOL_ROUNDS  # noqa: F401 - back-compat re-export
from app.services.widget_session_service import (
    _detect_sentiment_escalation,
    _log_unanswered_if_needed,
    _needs_human,
    _notify_new_conversation,
    _upsert_session,
    geoip_lookup,
)

from app.core import security as _sec
from app.core.ssrf import assert_safe_url_async, UnsafeURLError
from app.core.app_factory import create_app
from app.core.clients import genai_client, supabase
from app.core.db import run_db
from app.core.config import (
    ADMIN_BYPASS_EMAILS,
    ALLOWED_ORIGINS,
    FRONTEND_URL,
    FUNCTION_SECRET,
    LEMON_VARIANT_TO_PLAN,
    LEMON_WEBHOOK_SECRET,
    MODEL_NAME,
    SUPABASE_URL,
    require_function_secret,
)
from app.core.deps import get_monthly_token_usage, require_user
from app.core.logging_config import setup_structured_logging
from app.core.metrics import PROMETHEUS_CONTENT_TYPE, render_prometheus_metrics
from app.schemas.widget import WidgetChatResponse  # shared with /api/v1/chat (public_api, not yet split)

setup_structured_logging(
    level=getattr(logging, os.environ.get("LOG_LEVEL", "INFO").upper(), logging.INFO),
    json_format=os.environ.get("LOG_FORMAT", "json").strip().lower() != "text",
)
logger = logging.getLogger("chatty")

app = create_app()


@app.get("/health", tags=["Operations"])
@app.get("/health/live", tags=["Operations"])
async def healthcheck() -> dict[str, str]:
    """Liveness probe: confirms the HTTP process is accepting requests."""
    return {"status": "ok", "service": "chatty-api"}


async def _build_readiness_payload() -> tuple[dict[str, Any], bool]:
    from app.core.health_probes import check_database_health
    from app.core.circuit_breaker import CircuitBreakerRegistry

    configured = bool(str(SUPABASE_URL or "").strip())
    db_res = await check_database_health(timeout_sec=2.0)
    breakers = CircuitBreakerRegistry.get_instance().summary()
    is_ready = configured and db_res.get("status") == "healthy"
    payload = {
        "status": "ready" if is_ready else "not_ready",
        "service": "chatty-api",
        "database": db_res.get("status", "unknown"),
        "circuits": breakers.get("status", "healthy"),
        "dependencies": {"supabase_configured": configured},
    }
    return payload, is_ready


@app.get("/ready", tags=["Operations"])
@app.get("/health/ready", tags=["Operations"])
async def readinesscheck() -> JSONResponse:
    """Enterprise readiness contract verifying DB connectivity and circuit breakers."""
    payload, is_ready = await _build_readiness_payload()
    return JSONResponse(content=payload, status_code=200 if is_ready else 503)


@app.get("/health/deep", tags=["Operations"])
async def deep_healthcheck(
    x_function_secret: Optional[str] = Header(default=None),
) -> dict[str, Any]:
    """Deep enterprise diagnostics probe protected by X-Function-Secret."""
    try:
        configured = require_function_secret()
    except RuntimeError:
        configured = ""
    _sec.verify_function_secret(x_function_secret, configured)
    from app.core.health_probes import get_deep_health_report
    return await get_deep_health_report()


@app.get("/metrics", tags=["Operations"], response_class=PlainTextResponse)
async def prometheus_metrics(
    authorization: Optional[str] = Header(default=None),
    x_function_secret: Optional[str] = Header(default=None),
) -> PlainTextResponse:
    """Expose Prometheus text-format operational metrics."""
    metrics_token = os.environ.get("METRICS_TOKEN", "").strip()
    if metrics_token:
        bearer = ""
        if authorization and authorization.lower().startswith("bearer "):
            bearer = authorization.split(" ", 1)[1].strip()
        supplied = bearer or (x_function_secret or "").strip()
        if not supplied or not hmac.compare_digest(supplied, metrics_token):
            raise HTTPException(status_code=403, detail="Invalid or missing metrics token")
    return PlainTextResponse(
        content=render_prometheus_metrics(),
        media_type=PROMETHEUS_CONTENT_TYPE,
    )


# ---------------------------------------------------------------------------
# Plans / quotas - Kin uses token quotas; Chatty uses weighted AI credits.
# Free covers evaluation; paid tiers cover real use.
# ---------------------------------------------------------------------------

PLAN_QUOTAS: dict[str, int] = {
    # Kept for plan_for()'s key-membership check and for
    # chatty_quota_exceeded()'s combined Kin+Chatty message count (an edge
    # case: a single account that's both a Kin subscriber and a Chatty bot
    # owner) - Kin's own quota gate uses KIN_TOKEN_QUOTAS below instead;
    # these numbers are not enforced anywhere for Kin's own chat/API.
    "free": 100,
    "basic": 500,
    "pro": 3000,
    "executive": 15000,
    # Chatty-specific credit caps - values match what's advertised on Chatty's
    # pricing page (src/app/page.tsx): $19/$99/$399 for 1k/10k/40k msgs/mo.
    # The widget service applies server-calculated weights for long and
    # multimodal requests; this table remains the shared plan-cap registry.
    "chatty_hobby": 1000,
    "chatty_standard": 10000,
    "chatty_business": 40000,
}

# Real Kin quota gate, replacing the message-count model above (found
# 2026-07-20 to be structurally loss-making: a "message" can trigger 1-6
# internal Gemini calls depending on tool-calling complexity, so message
# count has near-zero correlation with actual LLM cost - a user asking
# simple questions and a user running multi-step agentic tasks paid the
# same price for wildly different cost). Token counts are billed at Gemini
# 3.5 Flash's real rates ($1.50/1M input, $9.00/1M output, ~$0.15/1M for
# cache-hit input - Gemini's automatic implicit caching already covers
# 65-96% of input tokens in production since the tool manifest + system
# prompt form a stable repeated prefix). These numbers target ~75% gross
# margin on LLM cost alone at FULL quota utilization, not just on average.
KIN_TOKEN_QUOTAS: dict[str, int] = {
    "free": 1_000_000,
    "basic": 3_000_000,
    "pro": 10_000_000,
    "executive": 30_000_000,
}

# Plans allowed to white-label (remove the "Powered by Chatty" mark).
WHITELABEL_PLANS = {"pro", "executive", "chatty_business"}

# Kin plan-gated features. These used to be advertised on pricing but only
# the message quota was actually enforced anywhere - audited and fixed.
PAID_PLANS = {"basic", "pro", "executive"}       # daily briefing
PRO_PLUS_PLANS = {"pro", "executive"}             # custom system prompt
PRIORITY_PLANS = {"pro", "executive"}             # more retries before
# falling back to the weaker model under capacity contention

# Retry attempts on the primary model before falling back to the lite one
# (see _gemini_generate) - Executive gets a real edge over Pro here, not
# just a bigger quota number.
_PRIORITY_ATTEMPTS = {"executive": 8, "pro": 6}


def priority_attempts(plan: str) -> int:
    return _PRIORITY_ATTEMPTS.get(plan, 4)


def _month_start_iso() -> str:
    now = datetime.now(tz=timezone.utc)
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat()


async def get_monthly_usage(user_id: str) -> int:
    """Count user-role messages persisted since the first of the current
    month. No longer used for Kin's own quota gate (see quota_state) -
    kept for chatty_quota_exceeded()'s combined Kin+Chatty message count."""
    try:
        res = await run_db(lambda: (
            supabase.table("messages")
            .select("id", count="exact", head=True)
            .eq("user_id", user_id)
            .eq("role", "user")
            .gte("created_at", _month_start_iso())
            .execute()
        ))
        return res.count or 0
    except Exception:  # noqa: BLE001
        logger.exception("usage count failed")
        return 0


def plan_for(user: dict[str, Any]) -> str:
    email = (user.get("email") or "").strip().lower()
    if email in ADMIN_BYPASS_EMAILS:
        return "chatty_business"
    plan = (user.get("plan") or "free").lower()
    return plan if plan in PLAN_QUOTAS else "free"


def _fmt_tokens(n: int) -> str:
    """1000000 -> '1M', 3500000 -> '3.5M' - for user-facing quota messages."""
    if n >= 1_000_000:
        v = n / 1_000_000
        return f"{v:.1f}M".replace(".0M", "M")
    if n >= 1_000:
        return f"{n // 1_000}K"
    return str(n)


def quota_state(user: dict[str, Any]) -> tuple[int, int]:
    """Return (tokens_used_this_month, token_limit). Falls back to the Free
    token quota for a plan value KIN_TOKEN_QUOTAS doesn't recognize (e.g. a
    Chatty-only plan like chatty_hobby, if that account also messages Kin
    directly) rather than raising."""
    limit = KIN_TOKEN_QUOTAS.get(plan_for(user), KIN_TOKEN_QUOTAS["free"])
    return get_monthly_token_usage(user["id"])["total_tokens"], limit


async def get_chatty_monthly_usage(owner_auth_id: str) -> int:
    """Count visitor (user-role) messages across ALL of an owner's Chatty bots
    since the first of the current month. Widget LLM calls are billed to the
    bot owner, so they must count against the same monthly plan quota."""
    try:
        bots = await run_db(lambda: supabase.table("chatty_bots").select("id").eq("user_id", owner_auth_id).execute())
        bot_ids = [b["id"] for b in (bots.data or [])]
        if not bot_ids:
            return 0
        res = await run_db(lambda: (
            supabase.table("chatty_conversations")
            .select("id", count="exact", head=True)
            .in_("bot_id", bot_ids)
            .eq("role", "user")
            .gte("created_at", _month_start_iso())
            .execute()
        ))
        return res.count or 0
    except Exception:  # noqa: BLE001
        logger.exception("chatty usage count failed")
        return 0


async def chatty_quota_exceeded(owner_user: dict[str, Any], owner_auth_id: str) -> bool:
    """True when the bot owner has used up their monthly message allowance
    (Kin web messages + Chatty widget messages combined)."""
    email = (owner_user.get("email") or "").strip().lower()
    if email in ADMIN_BYPASS_EMAILS:
        return False
    limit = PLAN_QUOTAS[plan_for(owner_user)]
    if limit <= 0:  # 0 == unlimited
        return False
    used = (await get_monthly_usage(owner_user["id"])) + (await get_chatty_monthly_usage(owner_auth_id))
    return used >= limit


# Visitor-facing message when the bot owner is out of quota. Deliberately does
# NOT expose plan/billing details to end visitors.
WIDGET_QUOTA_REPLY = (
    "Sorry, the assistant is temporarily unavailable right now. "
    "Please try again later, or leave your contact details and the team will get back to you."
)


def _extract_usage(response) -> tuple[int, int]:
    """(prompt_tokens, completion_tokens) from a Gemini response, or (0, 0) if
    the SDK didn't return usage_metadata (e.g. mid-stream chunks)."""
    meta = getattr(response, "usage_metadata", None)
    if not meta:
        return 0, 0
    return (
        getattr(meta, "prompt_token_count", None) or 0,
        getattr(meta, "candidates_token_count", None) or 0,
    )





async def _verify_bot_owner(bot_id: str, user: dict):
    res = await run_db(lambda: supabase.table("chatty_bots").select("id").eq("id", bot_id).eq(
        "user_id", user["auth_user_id"]).execute())
    if not res.data:
        raise HTTPException(status_code=403, detail="Unauthorized")


async def _verify_bot_access(bot_id: str, user: dict) -> str:
    """Return the caller's role for a bot ('owner' | 'admin' | 'agent'), or
    raise 403. Used by collaborative endpoints so invited teammates can work a
    shared bot; owner-only actions keep using _verify_bot_owner."""
    owned = await run_db(lambda: supabase.table("chatty_bots").select("id").eq("id", bot_id).eq(
        "user_id", user["auth_user_id"]).execute())
    if owned.data:
        return "owner"
    email = (user.get("email") or "").strip().lower()
    if email:
        m = await run_db(lambda: supabase.table("chatty_team_members").select("role").eq(
            "bot_id", bot_id).eq("email", email).limit(1).execute())
        if m.data:
            return m.data[0].get("role") or "agent"
    raise HTTPException(status_code=403, detail="Unauthorized")


# ---------------------------------------------------------------------------
# Public Bot API + API key management
# ---------------------------------------------------------------------------

_API_KEY_PREFIX = "chatty_sk_"
# very simple in-memory sliding-window rate limit (per key, per process)
_RATE_LIMIT = 60          # requests
_RATE_WINDOW = 60         # seconds
_rate_state: dict[str, list[float]] = {}


def _hash_api_key(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


async def _load_verified_principal(
    authorization: Optional[str],
    request: Optional["Request"] = None,
) -> dict[str, Any]:
    """Validate a Bearer credential, enforce IP allowlist + rate limit, and return non-secret metadata."""
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Missing Bearer API key")
    raw = authorization.split(" ", 1)[1].strip()
    lookup_hash = _hash_api_key(raw)
    res = await run_db(
        lambda: supabase.table("chatty_api_keys")
        .select(
            "id, bot_id, user_id, name, scopes, allowed_ips, revoked, "
            "key_prefix, last_used_at, request_count, created_at"
        )
        .eq("key_hash", lookup_hash)
        .execute()
    )
    row = res.data[0] if res.data else None
    if not row:
        raise HTTPException(status_code=401, detail="Invalid API key")
    if row.get("revoked"):
        raise HTTPException(status_code=401, detail="API key revoked")
    # IP allowlist (optional - only enforced when the credential has entries)
    if request is not None:
        _sec.check_ip_allowlist(row, request)
        await _sec.check_ip_rate(request)
    # Shared, cross-instance limiter (Upstash-backed, falls back to
    # in-memory) - same mechanism the widget path uses, so a key's 60/min
    # budget is enforced across all Cloud Run instances, not per-instance.
    if await _rate_limited_async(row["id"]):
        raise HTTPException(
            status_code=429,
            detail="Rate limit exceeded (60/min per key)",
            headers={"Retry-After": str(_RATE_WINDOW)},
        )
    return {
        "id": row.get("id"),
        "bot_id": row.get("bot_id"),
        "user_id": row.get("user_id"),
        "name": row.get("name"),
        "scopes": row.get("scopes"),
        "allowed_ips": row.get("allowed_ips"),
        "revoked": bool(row.get("revoked")),
        "key_prefix": row.get("key_prefix"),
        "last_used_at": row.get("last_used_at"),
        "request_count": row.get("request_count") or 0,
        "created_at": row.get("created_at"),
    }


_rate_state: dict[str, list[float]] = {}
_LAST_RATE_CLEANUP = 0.0


def _rate_limited(key_id: str, limit: int = _RATE_LIMIT, window: int = _RATE_WINDOW) -> bool:
    """In-memory sliding window. Per-process only - used as the fallback when
    the shared Upstash limiter is unconfigured or unreachable."""
    global _LAST_RATE_CLEANUP
    now = time.time()
    if now - _LAST_RATE_CLEANUP > 120 and len(_rate_state) > 1000:
        _LAST_RATE_CLEANUP = now
        stale_keys = [k for k, timestamps in _rate_state.items() if not timestamps or (now - timestamps[-1] > 300)]
        for k in stale_keys:
            _rate_state.pop(k, None)

    hits = [t for t in _rate_state.get(key_id, []) if now - t < window]
    if len(hits) >= limit:
        _rate_state[key_id] = hits
        return True
    hits.append(now)
    _rate_state[key_id] = hits
    return False


# Shared, cross-instance rate limiter backed by Upstash Redis (REST API).
# Fixed-window counter: key "rl:{id}:{bucket}" INCR'd per hit, auto-expiring
# after `window`. Falls back to the in-memory limiter on any error so a Redis
# outage degrades gracefully instead of blocking (or crashing) requests.
UPSTASH_REDIS_REST_URL = os.environ.get("UPSTASH_REDIS_REST_URL", "").rstrip("/")
UPSTASH_REDIS_REST_TOKEN = os.environ.get("UPSTASH_REDIS_REST_TOKEN", "")

_upstash_client: Optional[httpx.AsyncClient] = None


def _get_upstash_client() -> httpx.AsyncClient:
    global _upstash_client
    if _upstash_client is None or _upstash_client.is_closed:
        _upstash_client = httpx.AsyncClient(
            timeout=2.0,
            limits=httpx.Limits(max_connections=100, max_keepalive_connections=30),
        )
    return _upstash_client


async def _rate_limited_async(
    key_id: str, limit: int = _RATE_LIMIT, window: int = _RATE_WINDOW
) -> bool:
    if not (UPSTASH_REDIS_REST_URL and UPSTASH_REDIS_REST_TOKEN):
        return _rate_limited(key_id, limit, window)
    bucket = int(time.time()) // window
    rkey = f"rl:{key_id}:{bucket}"
    try:
        client = _get_upstash_client()
        resp = await client.post(
            f"{UPSTASH_REDIS_REST_URL}/pipeline",
            headers={"Authorization": f"Bearer {UPSTASH_REDIS_REST_TOKEN}"},
            json=[["INCR", rkey], ["EXPIRE", rkey, str(window)]],
        )
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, list) and len(data) > 0 and isinstance(data[0], dict) and "result" in data[0]:
            count = int(data[0]["result"])
            return count > limit
        return _rate_limited(key_id, limit, window)
    except Exception as exc:  # noqa: BLE001 - never let the limiter take down a request
        logger.warning("Upstash rate limiter unavailable (%s); using in-memory fallback", exc)
        return _rate_limited(key_id, limit, window)


def _client_ip(request: "Request") -> str:
    fwd = request.headers.get("x-forwarded-for", "")
    if fwd:
        # Cloud Run appends the real connecting client's IP as the LAST hop;
        # the first entry is attacker-controlled if the client sets this
        # header itself.
        return fwd.split(",")[-1].strip()
    return request.client.host if request.client else "unknown"


def _normalize_host(value: str) -> str:
    """example.com from https://www.Example.com:443/path -> example.com"""
    if not value:
        return ""
    v = value.strip().lower()
    v = v.split("://", 1)[-1]          # drop scheme
    v = v.split("/", 1)[0]             # drop path
    v = v.split(":", 1)[0]             # drop port
    if v.startswith("www."):
        v = v[4:]
    return v


# ---------------------------------------------------------------------------
# Widget origin verification
#
# `host`/`Origin`/`Referer` on the actual /api/widget/chat call are useless
# for domain restriction: those requests run from JS *inside* the embed
# iframe (served from chatty.personaliai.com), so their Origin is always
# chatty.personaliai.com, never the customer's site. The customer's real
# page URL is only genuinely visible to a browser once - on the iframe's own
# initial document load - so the frontend captures it there (server-side,
# via next/headers) and exchanges it for a short-lived signed token via
# POST /api/widget/verify-origin. That token then rides along on every
# chat/media call instead of a re-trusted host field.
#
# This is defense-in-depth, not a hard guarantee: a non-browser client can
# still fake the Referer on that very first request. Unverified traffic is
# therefore throttled hard, never blocked outright, since legitimate
# visitors can also lack a Referer (strict Referrer-Policy, some browsers).
# ---------------------------------------------------------------------------

WIDGET_TOKEN_TTL = 120  # seconds


def _mint_widget_token(bot_id: str, verified: bool) -> str:
    secret = require_function_secret()
    payload = {"bot_id": bot_id, "verified": verified, "exp": int(time.time()) + WIDGET_TOKEN_TTL}
    return jwt.encode(payload, secret, algorithm="HS256")


def _widget_token_verified(token: Optional[str], bot_id: str) -> bool:
    if not token:
        return False
    secret = require_function_secret()
    try:
        claims = jwt.decode(token, secret, algorithms=["HS256"])
    except Exception:  # noqa: BLE001 - expired/invalid/tampered = unverified
        return False
    return claims.get("bot_id") == bot_id and bool(claims.get("verified"))


# Limits for the public widget endpoint
WIDGET_RATE_LIMIT = 30          # messages
WIDGET_RATE_WINDOW = 60         # seconds, per bot+IP
WIDGET_RATE_LIMIT_UNVERIFIED = 5   # messages
WIDGET_RATE_WINDOW_UNVERIFIED = 120  # seconds, per bot+IP - origin not verified
WIDGET_MAX_CHARS = 4000


async def _widget_rate_limit_or_429(bot: dict, bot_id: str, ip: str, token: Optional[str]) -> None:
    """Rate-limit a widget request. Bots with allowed_domains configured get a
    much tighter tier when the caller's origin token isn't verified, instead
    of the old hard 403 - see the "Widget origin verification" block above."""
    if bot.get("allowed_domains") and not _widget_token_verified(token, bot_id):
        if await _rate_limited_async(
            f"widget-unverified:{bot_id}:{ip}", WIDGET_RATE_LIMIT_UNVERIFIED, WIDGET_RATE_WINDOW_UNVERIFIED
        ):
            raise HTTPException(status_code=429, detail="Too many messages. Please slow down.")
        return
    if await _rate_limited_async(f"widget:{bot_id}:{ip}", WIDGET_RATE_LIMIT, WIDGET_RATE_WINDOW):
        raise HTTPException(status_code=429, detail="Too many messages. Please slow down.")


async def _fetch_via_firecrawl(u: str) -> str:
    """Scrape a URL to markdown via Firecrawl (JS-rendered). Returns "" when no
    key is configured or on any failure so the caller can fall back to Jina."""
    key = os.environ.get("FIRECRAWL_API_KEY", "").strip()
    if not key:
        return ""
    base = os.environ.get("FIRECRAWL_API_URL", "https://api.firecrawl.dev").strip().rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=60) as client:
            r = await client.post(
                f"{base}/v1/scrape",
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                json={"url": u, "formats": ["markdown"], "onlyMainContent": True},
            )
        if r.status_code >= 300:
            logger.warning("Firecrawl returned %s for %s; falling back to Jina", r.status_code, u)
            return ""
        data = r.json()
        markdown = ((data.get("data") or {}).get("markdown") or "").strip()
        if not data.get("success", True) or not markdown:
            return ""
        return markdown
    except Exception as exc:
        logger.warning("Firecrawl failed for %s (%s); falling back to Jina", u, exc)
        return ""


async def _fetch_url_content(u: str) -> str:
    """Fetch readable text content for a URL. Tries Firecrawl first when
    FIRECRAWL_API_KEY is set, then falls back to the Jina reader, with retry/backoff
    on rate limits. Returns "" on failure. Shared by manual crawl and scheduled re-crawl."""
    try:
        await assert_safe_url_async(u)
    except Exception as exc:
        logger.warning("SSRF check blocked URL fetch %s: %s", u, exc)
        return ""
    fc_content = await _fetch_via_firecrawl(u)
    if fc_content:
        return fc_content[:200000]
    content = ""
    # One Jina key covers Reader (crawl) + Search (web_search). When set, it
    # lifts the anonymous rate limits that otherwise cause 429 backoff.
    _jina_headers = {"User-Agent": "ChattyCrawler/1.0"}
    _jina_key = os.environ.get("JINA_API_KEY", "").strip()
    if _jina_key:
        _jina_headers["Authorization"] = f"Bearer {_jina_key}"
    async with httpx.AsyncClient(timeout=30, follow_redirects=True,
                                 headers=_jina_headers) as client:
        for attempt in range(3):
            try:
                r = await client.get(f"https://r.jina.ai/{u}")
                if r.status_code == 429:
                    await asyncio.sleep(2 * (attempt + 1))
                    continue
                if r.status_code < 300:
                    content = r.text
                break
            except Exception:
                if attempt == 2:
                    raise
                await asyncio.sleep(2 * (attempt + 1))
    return content[:200000]


_CRAWL_SCHEDULE_INTERVALS = {"daily": timedelta(days=1), "weekly": timedelta(days=7), "monthly": timedelta(days=30)}


def _next_crawl_at(schedule: str, now: Optional[datetime] = None) -> Optional[str]:
    interval = _CRAWL_SCHEDULE_INTERVALS.get(schedule)
    if not interval:
        return None
    return ((now or datetime.now(timezone.utc)) + interval).isoformat()


# ---------------------------------------------------------------------------
# Public REST API - v1
# All endpoints require: Authorization: Bearer chatty_sk_<key>
# ---------------------------------------------------------------------------


def _update_key_usage(key_row: dict[str, Any]) -> None:
    """Best-effort update of last_used_at and request_count."""
    try:
        supabase.rpc("increment_api_key_usage", {"p_key_id": key_row["id"]}).execute()
    except Exception:
        try:
            supabase.table("chatty_api_keys").update({
                "last_used_at": datetime.now(timezone.utc).isoformat(),
                "request_count": (key_row.get("request_count") or 0) + 1,
            }).eq("id", key_row["id"]).execute()
        except Exception:
            logger.warning("Failed to update API key usage")












# ---------------------------------------------------------------------------
# Routers (Phase 2 modularization). Imported here, at the bottom of the file,
# rather than right after `app = create_app()` - each router module bridges
# back into main.py for shared helpers/constants via `from main import ...`,
# and importing them earlier (while those names don't exist on the
# partially-initialized `main` module yet) would raise a circular ImportError.
# ---------------------------------------------------------------------------
from app.routers import admin as _router_admin  # noqa: E402
from app.routers import analytics as _router_analytics  # noqa: E402
from app.routers import bots as _router_bots  # noqa: E402
from app.routers import bots_api as _router_bots_api  # noqa: E402
from app.routers import crawl as _router_crawl  # noqa: E402
from app.routers import cron as _router_cron  # noqa: E402
from app.routers import documents as _router_documents  # noqa: E402
from app.routers import flow_builder as _router_flow_builder  # noqa: E402
from app.routers import integrations as _router_integrations  # noqa: E402
from app.routers import waha as _router_waha  # noqa: E402
from app.routers import enterprise as _router_enterprise  # noqa: E402
from app.routers import mcp as _router_mcp  # noqa: E402
from app.routers import oauth as _router_oauth  # noqa: E402
from app.routers import onboarding as _router_onboarding  # noqa: E402
from app.routers import public_api as _router_public_api  # noqa: E402
from app.routers import team as _router_team  # noqa: E402
from app.routers import webhooks as _router_webhooks  # noqa: E402
from app.routers import widget as _router_widget  # noqa: E402
from app.routers import email_inbound as _router_email_inbound  # noqa: E402
from app.routers import affiliate as _router_affiliate  # noqa: E402
from app.routers import multimodal as _router_multimodal  # noqa: E402
from app.routers import marketing as _router_marketing  # noqa: E402
from app.routers import woocommerce as _router_woocommerce  # noqa: E402
from app.routers import wordpress as _router_wordpress  # noqa: E402
from app.routers import voice as _router_voice  # noqa: E402
from app.routers import claim as _router_claim  # noqa: E402
from app.routers import storage as _router_storage  # noqa: E402
from app.routers import event_types as _router_event_types  # noqa: E402
from app.routers import payment_integrations as _router_payment_integrations  # noqa: E402
from app.routers import enterprise_iam as _router_enterprise_iam  # noqa: E402
from app.routers import plugin_platform as _router_plugin_platform  # noqa: E402

from app.routers import contact_identity as _router_contact_identity
from app.services.contact_identity import guard_widget_session
app.include_router(_router_contact_identity.router)
app.include_router(_router_claim.router)
app.include_router(_router_marketing.router)
app.include_router(_router_widget.router, dependencies=[Depends(guard_widget_session)])
app.include_router(_router_webhooks.router)
app.include_router(_router_email_inbound.router)
app.include_router(_router_affiliate.router)
app.include_router(_router_multimodal.router)
app.include_router(_router_woocommerce.router)
app.include_router(_router_wordpress.router)
app.include_router(_router_voice.router)
app.include_router(_router_team.router)
app.include_router(_router_admin.router)
app.include_router(_router_analytics.router)
app.include_router(_router_bots.router)
app.include_router(_router_storage.router)
app.include_router(_router_bots_api.router)
app.include_router(_router_crawl.router)
app.include_router(_router_documents.router)
app.include_router(_router_flow_builder.router, dependencies=[Depends(guard_widget_session)])
app.include_router(_router_integrations.router)
app.include_router(_router_waha.router)
app.include_router(_router_enterprise.router)
app.include_router(_router_onboarding.router)
app.include_router(_router_cron.router)
app.include_router(_router_public_api.router)
app.include_router(_router_oauth.router)
app.include_router(_router_event_types.router)
app.include_router(_router_payment_integrations.router)
app.include_router(_router_enterprise_iam.router)
app.include_router(_router_plugin_platform.router)
# Full ASGI sub-app (not a FastAPI router - the MCP SDK builds its own
# Starlette app with its own auth middleware), mounted at root so its
# internal route (streamable_http_path, "/mcp") becomes the final path.
# Registered last: Starlette tries specific routes/routers above first and
# only falls through to this mount for paths none of them matched, so it
# can't shadow any other endpoint.
app.mount("/", _router_mcp.mcp_asgi_app)


# mcp_asgi_app carries its own internal lifespan (it's a separate Starlette
# app), but Starlette/FastAPI never runs a mounted sub-app's lifespan on its
# own - only the ROOT app's lifespan fires. Without this, FastMCP's
# StreamableHTTPSessionManager.run() (which sets up the task group every
# session depends on) never executes, and every real MCP client connection
# fails after OAuth succeeds with "RuntimeError: Task group is not
# initialized. Make sure to use run()." - this had no test coverage because
# TestClient's `with` context and the app never being exercised as a
# long-lived ASGI server both papered over it locally.
@contextlib.asynccontextmanager
async def _lifespan(_app):
    from concurrent.futures import ThreadPoolExecutor
    from app.core import db as _core_db

    # If a previous test client ran lifespan shutdown in the same process,
    # ensure the DB executor is live before serving requests.
    if getattr(_core_db._DB_EXECUTOR, "_shutdown", False):
        _core_db._DB_EXECUTOR = ThreadPoolExecutor(
            max_workers=64, thread_name_prefix="chatty-db-worker"
        )
    try:
        async with _router_mcp.mcp.session_manager.run():
            yield
    finally:
        try:
            _core_db._DB_EXECUTOR.shutdown(wait=False, cancel_futures=True)
        except Exception:
            logger.warning("Failed to shut down DB executor cleanly", exc_info=True)


app.router.lifespan_context = _lifespan


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        app,
        host=os.environ.get("HOST", "127.0.0.1"),
        port=int(os.environ.get("PORT", 8080)),
    )
