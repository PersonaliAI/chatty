"""Builds the FastAPI app: metadata, middleware stack, and the CORS-on-error
exception handler. Route registration happens in main.py via include_router.
"""

from __future__ import annotations

import logging
from typing import Optional
from urllib.parse import urlparse

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.requests import Request as _StarletteRequest
from starlette.responses import Response as _StarletteResponse

from app.core import security as _sec
from app.core.config import ALLOWED_ORIGINS, SENTRY_DSN, SENTRY_ENV, SENTRY_TRACES_SAMPLE_RATE
from app.core.idempotency import IdempotencyMiddleware
from app.core.logging_config import EnterpriseLoggingMiddleware, redact_sensitive_text

logger = logging.getLogger("chatty")

_API_DESCRIPTION = """
## Chatty Public API - v1

Build custom integrations on top of your Chatty bots.

### Authentication

All `/api/v1/*` endpoints require a **Bearer API key**:

```
Authorization: Bearer chatty_sk_<your-key>
```

Generate keys in **Dashboard → API Keys**. Keys carry scopes that control
which endpoints they can call:

| Scope   | Grants access to |
|---------|-----------------|
| `chat`  | `POST /api/v1/chat` - send messages |
| `read`  | leads, conversations, analytics, knowledge list, usage stats |
| `write` | add / delete knowledge sources, clear conversation sessions |
| `admin` | all scopes combined |

### Rate limits

* **60 requests / minute** per API key
* **120 requests / minute** per IP address across all public endpoints
* HTTP `429` is returned when a limit is exceeded; retry after the
  `Retry-After` header (seconds).

### Error format

All errors return JSON:

```json
{ "detail": "Human-readable error message" }
```

### Versioning

The current stable version is **v1**. Breaking changes will be released under
a new version prefix.
"""

_OPENAPI_TAGS = [
    {
        "name": "Public API - Chat",
        "description": "Send messages to your bot programmatically.",
    },
    {
        "name": "Public API - Bot",
        "description": "Read public metadata about the bot tied to your API key.",
    },
    {
        "name": "Public API - Leads",
        "description": "Access leads captured by the bot.",
    },
    {
        "name": "Public API - Conversations",
        "description": "Browse and manage conversation sessions.",
    },
    {
        "name": "Public API - Knowledge",
        "description": "Add and manage knowledge sources for the bot (requires `write` scope).",
    },
    {
        "name": "Public API - Analytics",
        "description": "Usage and performance statistics for the bot.",
    },
    {
        "name": "Public API - Usage",
        "description": "API key usage statistics.",
    },
    {
        "name": "Dashboard - Bots",
        "description": "Bot management endpoints (Supabase session auth).",
    },
    {
        "name": "Dashboard - Inbox",
        "description": "Inbox / human handoff management (Supabase session auth).",
    },
    {
        "name": "Dashboard - Knowledge Base",
        "description": "Crawl and source management (Supabase session auth).",
    },
    {
        "name": "Dashboard - API Keys",
        "description": "Create, list, and revoke API keys (Supabase session auth).",
    },
    {
        "name": "Dashboard - Integrations",
        "description": "Google / Microsoft OAuth and integration management (Supabase session auth).",
    },
    {
        "name": "Widget",
        "description": "Unauthenticated endpoints consumed by the embed widget.",
    },
    {
        "name": "Cron",
        "description": "Internal cron endpoints - called by Cloud Scheduler, protected by FUNCTION_SECRET.",
    },
    {
        "name": "Health",
        "description": "Health-check endpoint.",
    },
]


def _init_sentry() -> None:
    """No-op when SENTRY_DSN is unset, so local/dev runs need no Sentry account."""
    if not SENTRY_DSN:
        return
    try:
        import sentry_sdk
        sentry_sdk.init(
            dsn=SENTRY_DSN,
            environment=SENTRY_ENV,
            traces_sample_rate=SENTRY_TRACES_SAMPLE_RATE,
            send_default_pii=False,
        )
        logger.info("Sentry error monitoring enabled")
    except Exception:  # noqa: BLE001
        logger.exception("Sentry init failed - continuing without it")


def _validate_widget_origin(raw_origin: Optional[str]) -> Optional[str]:
    """Validate an Origin header for public widget embed CORS.

    Returns the normalized origin string ONLY when it is a well-formed
    ``https://`` origin (or local dev ``http://localhost`` / ``http://127.0.0.1``
    or an explicitly allowlisted origin in ``ALLOWED_ORIGINS``). Never accepts
    ``*``, ``null``, non-http(s) schemes, embedded credentials, paths, or
    control characters.
    """
    if not raw_origin:
        return None
    origin = raw_origin.strip()
    if not origin or origin in ("*", "null"):
        return None
    if any(ord(c) < 32 or ord(c) == 127 for c in origin):
        return None
    parsed = urlparse(origin)
    if parsed.scheme not in ("https", "http"):
        return None
    if not parsed.hostname or parsed.username or parsed.password:
        return None
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment or parsed.params:
        return None
    host = parsed.hostname.lower()
    normalized = origin.rstrip("/")
    if parsed.scheme == "http" and host not in ("localhost", "127.0.0.1") and normalized not in ALLOWED_ORIGINS:
        return None
    return normalized


def create_app() -> FastAPI:
    _init_sentry()

    app = FastAPI(
        title="Chatty API",
        version="1.0.0",
        description=_API_DESCRIPTION,
        contact={
            "name": "Chatty Support",
            "email": "support@personaliai.com",
        },
        license_info={
            "name": "MIT",
            "url": "https://opensource.org/licenses/MIT",
        },
        openapi_tags=_OPENAPI_TAGS,
        docs_url="/docs",
        redoc_url="/redoc",
        openapi_url="/openapi.json",
    )

    # Starlette executes middleware in LIFO order (last registered = outermost).
    # Desired request flow (outermost -> innermost):
    #   RequestID -> _widget_open_cors -> CORSMiddleware -> SecurityHeaders
    #   -> EnterpriseLogging -> Idempotency -> route handler
    # Register innermost first so RequestID wraps EnterpriseLogging and every
    # response carries X-Request-ID and security headers.
    app.add_middleware(IdempotencyMiddleware)
    app.add_middleware(EnterpriseLoggingMiddleware)
    app.add_middleware(_sec.SecurityHeadersMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=ALLOWED_ORIGINS,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["X-Request-ID", "Idempotent-Replayed"],
    )

    @app.middleware("http")
    async def _widget_open_cors(request: _StarletteRequest, call_next):
        """Public widget endpoints are embedded on customer domains, so they
        cannot use a static origin allowlist. Validate the request Origin before
        reflecting it with Allow-Credentials: true; NEVER emit '*' alongside
        Access-Control-Allow-Credentials: true."""
        if request.url.path.startswith("/api/widget/"):
            raw_origin = request.headers.get("origin")
            validated_origin = _validate_widget_origin(raw_origin)
            if request.method == "OPTIONS":
                headers: dict[str, str] = {
                    "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
                    # The signed visitor capability is required by the shared
                    # widget transport, including public theme reads. Keep an
                    # explicit allowlist rather than reflecting arbitrary headers.
                    "Access-Control-Allow-Headers": "Content-Type, Authorization, X-Widget-Token, X-Chatty-Visitor, X-Request-ID, Idempotency-Key",
                    "Access-Control-Max-Age": "86400",
                    "Vary": "Origin",
                }
                if validated_origin:
                    headers["Access-Control-Allow-Origin"] = validated_origin
                    headers["Access-Control-Allow-Credentials"] = "true"
                elif not raw_origin:
                    headers["Access-Control-Allow-Origin"] = "*"
                return _StarletteResponse(status_code=204, headers=headers)

            resp = await call_next(request)
            resp.headers["Vary"] = "Origin"
            if validated_origin:
                resp.headers["Access-Control-Allow-Origin"] = validated_origin
                resp.headers["Access-Control-Allow-Credentials"] = "true"
            elif not raw_origin:
                resp.headers["Access-Control-Allow-Origin"] = "*"
                if "access-control-allow-credentials" in resp.headers:
                    del resp.headers["access-control-allow-credentials"]
            else:
                if "access-control-allow-origin" in resp.headers:
                    del resp.headers["access-control-allow-origin"]
                if "access-control-allow-credentials" in resp.headers:
                    del resp.headers["access-control-allow-credentials"]
            return resp
        return await call_next(request)

    # Outermost middleware: assigns X-Request-ID and sets request_id_var before
    # logging, CORS, and route handlers execute.
    app.add_middleware(_sec.RequestIDMiddleware)

    # Global exception handler - ensure CORS headers are present on 500 responses.
    # Starlette's CORSMiddleware only wraps SUCCESSFUL responses by default; when
    # an unhandled exception escapes, the response has no CORS headers and the
    # browser reports "blocked by CORS policy" hiding the real 500.
    @app.exception_handler(Exception)
    async def _global_exception_handler(request: _StarletteRequest, exc: Exception):
        # Full details (exception type, message, traceback) go to server-side
        # logging (and Sentry, if configured - it auto-captures unhandled
        # exceptions once sentry_sdk.init() has run). Only a generic message
        # plus the request ID go back over the wire: the detailed text used
        # to be echoed straight into the HTTP response body, which could leak
        # internal details (DB driver errors, table/column names, internal
        # paths) to public/widget callers on any unhandled 500.
        request_id = getattr(request.state, "request_id", "")
        logger.exception(
            "unhandled exception on %s %s (request_id=%s)",
            request.method, request.url.path, request_id,
        )
        raw_origin = (request.headers.get("origin") or "").strip()
        headers: dict[str, str] = {"Vary": "Origin"}
        if request_id:
            headers["X-Request-ID"] = request_id
        if request.url.path.startswith("/api/widget/"):
            validated = _validate_widget_origin(raw_origin)
            if validated:
                headers["Access-Control-Allow-Origin"] = validated
                headers["Access-Control-Allow-Credentials"] = "true"
            elif not raw_origin:
                headers["Access-Control-Allow-Origin"] = "*"
        elif raw_origin and raw_origin in ALLOWED_ORIGINS:
            headers["Access-Control-Allow-Origin"] = raw_origin
            headers["Access-Control-Allow-Credentials"] = "true"
        detail = "internal server error"
        if request_id:
            detail = f"internal server error (request_id={request_id})"
        return JSONResponse(
            status_code=500,
            content={"detail": detail},
            headers=headers,
        )

    return app
