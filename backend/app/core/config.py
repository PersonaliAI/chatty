"""Environment-derived configuration constants, shared across the app."""

from __future__ import annotations

import json
import os

from dotenv import load_dotenv

# Self-loading: must happen before any os.environ.get() below, and before
# any other module reads env vars - since this is the first thing anything
# in app.core imports, loading .env here (rather than relying on main.py to
# call it first) guarantees correct env state regardless of import order.
load_dotenv()

def _require_env(name: str) -> str:
    """Fail loudly at startup instead of silently falling back to a
    hardcoded production credential. Strip any trailing newlines or whitespace
    (e.g. pasted into Secret Manager / Cloud Run) to prevent HTTP header corruption."""
    value = os.environ.get(name)
    if not value:
        raise RuntimeError(f"{name} environment variable is required but not set")
    value = value.strip()
    if not value:
        raise RuntimeError(f"{name} environment variable is empty after stripping whitespace")
    os.environ[name] = value
    return value


SUPABASE_URL = _require_env("SUPABASE_URL")
# Supabase's new Secret Key is the server-only replacement for the legacy
# service_role JWT. Keep the historical constant name for its call sites,
# but fail closed so deployments cannot silently retain a legacy JWT.
SUPABASE_SECRET_KEY = _require_env("SUPABASE_SECRET_KEY")
SUPABASE_JWT_SECRET = os.environ.get("SUPABASE_JWT_SECRET", "").strip()

# Primary model. Override with KIN_MODEL or (legacy) GEMMA_MODEL env vars.
#
# 2026-07-21: briefly tried gemini-2.5-flash-lite as primary for its ~15-22x
# lower cost, reverted the same day - confirmed in production, not just
# theorized: with a job-application request (a just-shared photo + resume,
# "need to apply this job"), the lite model repeatedly refused to call
# read_full_document and instead hallucinated "I can't access images" even
# after the resume/photo were successfully indexed and the existing
# no-tool-call refusal-detector forced a retry. flash (not flash-lite) is
# the brain; we only fall back to the lite model when flash is rate-limited.
MODEL_NAME = (
    os.environ.get("KIN_MODEL")
    or os.environ.get("GEMMA_MODEL")
    or "gemma-4-31b-it"
)

FUNCTION_SECRET = os.environ.get("FUNCTION_SECRET", "").strip()
_INITIAL_FUNCTION_SECRET = FUNCTION_SECRET


def require_function_secret() -> str:
    """Return FUNCTION_SECRET or fail closed with RuntimeError when unset/empty."""
    if FUNCTION_SECRET != _INITIAL_FUNCTION_SECRET:
        secret = (FUNCTION_SECRET or "").strip()
    else:
        secret = os.environ.get("FUNCTION_SECRET", "").strip()
    if not secret:
        raise RuntimeError("FUNCTION_SECRET must be set")
    return secret
# Hosted Chatty enforces the plan credit caps. A self-hosted operator that
# supplies its own model accounts can disable only that platform gate; usage
# telemetry and analytics remain enabled either way.
CHATTY_ENFORCE_AI_QUOTAS = os.environ.get("CHATTY_ENFORCE_AI_QUOTAS", "true").strip().lower() in {
    "1", "true", "yes", "on"
}
# Fail closed on customer BYOK errors by default so a broken/retired customer
# key or model never silently bills the platform's own Google/Vertex account.
# Operators who explicitly want BYOK failures to fall back to platform Gemini
# may set CHATTY_BYOK_FALLBACK_TO_PLATFORM=true.
BYOK_FALLBACK_TO_PLATFORM = os.environ.get("CHATTY_BYOK_FALLBACK_TO_PLATFORM", "false").strip().lower() in {
    "1", "true", "yes", "on"
}
# Polar.sh Platform Billing (Primary SaaS Subscription Gateway)
POLAR_ACCESS_TOKEN = os.environ.get("POLAR_ACCESS_TOKEN", "").strip()
POLAR_WEBHOOK_SECRET = os.environ.get("POLAR_WEBHOOK_SECRET", "").strip()
POLAR_ORGANIZATION_ID = os.environ.get("POLAR_ORGANIZATION_ID", "").strip()
POLAR_ENVIRONMENT = os.environ.get("POLAR_ENVIRONMENT", "live").strip().lower()

# Legacy Lemon Squeezy aliases (deprecated, kept for backwards compatibility)
LEMON_WEBHOOK_SECRET = (
    os.environ.get("LEMONSQUEEZY_WEBHOOK_SECRET")
    or os.environ.get("LEMON_SQUEEZY_WEBHOOK_SECRET", "")
)
LEMON_API_KEY = os.environ.get("LEMONSQUEEZY_API_KEY", "")
LEMON_STORE_ID = os.environ.get("LEMONSQUEEZY_STORE_ID", "")

# Resend inbound email (meeting reply capture - team scheduling Phase 4).
# RESEND_INBOUND_DOMAIN is the subdomain Resend's inbound routing is
# configured for (MX records point there); RESEND_INBOUND_WEBHOOK_SECRET is
# the `whsec_...` signing secret from the Resend webhook's dashboard page,
# used to verify the Svix-signed POST to /webhook/resend-inbound.
RESEND_INBOUND_DOMAIN = os.environ.get("RESEND_INBOUND_DOMAIN", "")
RESEND_INBOUND_WEBHOOK_SECRET = os.environ.get("RESEND_INBOUND_WEBHOOK_SECRET", "")

FRONTEND_URL = os.environ.get("FRONTEND_URL", "https://chatty.personaliai.com")
# Chatty's own frontend is the redirect fallback for Chatty OAuth flows. Keep
# FRONTEND_URL as a legacy alias for older deploy envs, but prefer the explicit
# Chatty name everywhere new code needs a product frontend URL.
CHATTY_FRONTEND_URL = os.environ.get("CHATTY_FRONTEND_URL", "https://chatty.personaliai.com")
# This service's own public URL - the OAuth issuer/resource identifiers the
# MCP server advertises must match the domain clients actually reach.
CHATTY_BACKEND_URL = os.environ.get("CHATTY_BACKEND_URL", "https://api.chatty.personaliai.com")
# OAuth Dynamic Client Registration is disabled unless an operator explicitly
# provisions an initial-access token.  This prevents arbitrary third parties
# from creating clients with attacker-controlled redirect URIs.
OAUTH_DCR_INITIAL_ACCESS_TOKEN = os.environ.get("OAUTH_DCR_INITIAL_ACCESS_TOKEN", "").strip()
OAUTH_DCR_ALLOWED_REDIRECT_HOSTS = {
    host.strip().lower().rstrip(".")
    for host in os.environ.get("OAUTH_DCR_ALLOWED_REDIRECT_HOSTS", "").split(",")
    if host.strip()
}
FLOW_BUILDER_URL = os.environ.get("FLOW_BUILDER_URL", "").strip()

# CORS origins are explicitly operator-configured via ALLOWED_ORIGINS; no
# vendor-hosted URLs are silently injected.
ALLOWED_ORIGINS = [
    o.strip()
    for o in os.environ.get(
        "ALLOWED_ORIGINS",
        "https://personaliai.com,https://chatty.personaliai.com,http://localhost:3000",
    ).split(",")
    if o.strip()
]

# Lemon Squeezy variant_id → plan name. Prefer dedicated env vars, then fall back
# to a comma-separated LEMON_VARIANT_PLANS list.
LEMON_VARIANT_TO_PLAN: dict[str, str] = {}
for _env_key, _plan in (
    ("LEMONSQUEEZY_VARIANT_BASIC", "basic"),
    ("LEMONSQUEEZY_VARIANT_PRO", "pro"),
    ("LEMONSQUEEZY_VARIANT_EXECUTIVE", "executive"),
    ("LEMONSQUEEZY_VARIANT_CHATTY_HOBBY", "chatty_hobby"),
    ("LEMONSQUEEZY_VARIANT_CHATTY_STANDARD", "chatty_standard"),
    ("LEMONSQUEEZY_VARIANT_CHATTY_BUSINESS", "chatty_business"),
    # Yearly variants map to the same plan - quota is monthly regardless of
    # billing interval, only price/frequency differs.
    ("LEMONSQUEEZY_VARIANT_CHATTY_HOBBY_YEARLY", "chatty_hobby"),
    ("LEMONSQUEEZY_VARIANT_CHATTY_STANDARD_YEARLY", "chatty_standard"),
    ("LEMONSQUEEZY_VARIANT_CHATTY_BUSINESS_YEARLY", "chatty_business"),
):
    _val = os.environ.get(_env_key)
    if _val:
        LEMON_VARIANT_TO_PLAN[_val.strip()] = _plan
for _v in os.environ.get("LEMON_VARIANT_PLANS", "").split(","):
    if ":" in _v:
        _k, _p = _v.strip().split(":", 1)
        LEMON_VARIANT_TO_PLAN[_k] = _p

# Polar.sh product_id → plan name mapping (loaded strictly from environment;
# defaults to empty dict so self-hosted deployments never inherit vendor UUIDs).
POLAR_PRODUCT_TO_PLAN: dict[str, str] = {}
_polar_json = os.environ.get("POLAR_PRODUCT_TO_PLAN_JSON", "").strip()
if _polar_json:
    try:
        _parsed_polar = json.loads(_polar_json)
        if isinstance(_parsed_polar, dict):
            for _k, _v in _parsed_polar.items():
                if str(_k).strip() and str(_v).strip():
                    POLAR_PRODUCT_TO_PLAN[str(_k).strip()] = str(_v).strip()
    except ValueError:
        pass
for _env_key, _plan in (
    ("POLAR_PRODUCT_STARTER", "chatty_hobby"),
    ("POLAR_PRODUCT_GROWTH", "chatty_standard"),
    ("POLAR_PRODUCT_BUSINESS", "chatty_business"),
    ("POLAR_PRODUCT_BASIC", "basic"),
    ("POLAR_PRODUCT_PRO", "pro"),
    ("POLAR_PRODUCT_EXECUTIVE", "executive"),
    ("POLAR_PRODUCT_CHATTY_HOBBY", "chatty_hobby"),
    ("POLAR_PRODUCT_CHATTY_STANDARD", "chatty_standard"),
    ("POLAR_PRODUCT_CHATTY_BUSINESS", "chatty_business"),
    ("POLAR_PRODUCT_CHATTY_HOBBY_YEARLY", "chatty_hobby"),
    ("POLAR_PRODUCT_CHATTY_STANDARD_YEARLY", "chatty_standard"),
    ("POLAR_PRODUCT_CHATTY_BUSINESS_YEARLY", "chatty_business"),
):
    _val = os.environ.get(_env_key)
    if _val and _val.strip():
        POLAR_PRODUCT_TO_PLAN[_val.strip()] = _plan
for _v in os.environ.get("POLAR_PRODUCT_PLANS", "").split(","):
    if ":" in _v:
        _k, _p = _v.strip().split(":", 1)
        if _k.strip() and _p.strip():
            POLAR_PRODUCT_TO_PLAN[_k.strip()] = _p.strip()

def _normalized_api_key(name: str) -> str:
    """Accept pasted trailing whitespace, reject embedded header controls."""
    value = os.environ.get(name, "").strip()
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise RuntimeError(f"{name} contains invalid control characters")
    if name in os.environ:
        # Provider SDKs also read the environment directly.
        os.environ[name] = value
    return value


GEMINI_API_KEY = _normalized_api_key("GEMINI_API_KEY")
GOOGLE_CLOUD_PROJECT = os.environ.get("GOOGLE_CLOUD_PROJECT")
GOOGLE_CLOUD_LOCATION = os.environ.get("GOOGLE_CLOUD_LOCATION", "global")
USE_VERTEX_AI = (
    os.environ.get("USE_VERTEX_AI", "").strip().lower() in ("1", "true", "yes")
    or os.environ.get("VERTEX_AI", "").strip().lower() in ("1", "true", "yes")
    or not bool(GEMINI_API_KEY)
)

# Ordered fallback chain tried in sequence whenever a Gemini call fails
# (quota/429, transient 5xx, or any other error) - the free-tier AI Studio
# key's daily quota varies wildly per model (e.g. 20 RPD on gemini-2.5-flash
# vs 500 RPD on gemini-3.1-flash-lite), so a single fallback isn't enough to
# ride out a busy day. Gemini 3.x models require a thought_signature on
# every function-call part in a multi-turn conversation, which the manual
# tool-calling loop in plugins/widget_brain.py doesn't propagate - if a
# later round in an ongoing conversation breaks on one of those for that
# reason, it's just another failure this same chain retries past, landing
# back on a 2.5 model (no signature requirement) for that round instead of
# hard-failing.
GEMINI_FALLBACK_MODELS: list[str] = [
    m.strip() for m in os.environ.get(
        "KIN_FALLBACK_MODELS",
        # Prioritize active Flash-Lite, Flash, and Gemma 4 models (gemini-1.5-flash is retired)
        "gemini-2.5-flash-lite,gemini-2.5-flash,gemma-4-31b-it",
    ).split(",") if m.strip()
]
# Back-compat: some call sites/log messages still refer to a single fallback name.
GEMINI_FALLBACK_MODEL = GEMINI_FALLBACK_MODELS[0] if GEMINI_FALLBACK_MODELS else "gemini-2.5-flash-lite"

SENTRY_DSN = os.environ.get("SENTRY_DSN", "").strip()
SENTRY_ENV = os.environ.get("SENTRY_ENV", "production")
SENTRY_TRACES_SAMPLE_RATE = float(os.environ.get("SENTRY_TRACES_SAMPLE_RATE", "0.05"))

OPENROUTER_API_KEY = os.environ.get("OPENROUTER_API_KEY", "")

# Admin / billing bypass emails (comma-separated, opt-in via env; empty by default)
ADMIN_BYPASS_EMAILS: set[str] = {
    e.strip().lower()
    for e in os.environ.get("ADMIN_BYPASS_EMAILS", "").split(",")
    if e.strip()
}
