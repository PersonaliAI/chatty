"""Widget chat/theme/feedback/polling endpoints (/api/widget/*)."""

from __future__ import annotations

import asyncio
import base64
import fnmatch
import hashlib
from html.parser import HTMLParser
import json
import logging
import os
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional


def _is_valid_email(value: str) -> bool:
    email = (value or "").strip()
    if len(email) < 5 or len(email) > 254:
        return False
    at = email.find("@")
    if at <= 0 or at != email.rfind("@") or at >= len(email) - 1:
        return False
    domain = email[at + 1:]
    return "." in domain and not domain.startswith(".") and not domain.endswith(".") and not any(ch.isspace() or ch in "<>()[\\],;:" for ch in email)


class _BookingTextParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._hidden = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() in {"script", "style"}:
            self._hidden += 1

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in {"script", "style"} and self._hidden:
            self._hidden -= 1

    def handle_data(self, data: str) -> None:
        if not self._hidden:
            self.parts.append(data)

import pytz
import httpx
import jwt

from fastapi import APIRouter, BackgroundTasks, Body, File, Form, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import StreamingResponse

from app.core.clients import supabase
from app.core.config import FUNCTION_SECRET, GEMINI_FALLBACK_MODELS, MODEL_NAME
from app.core.db import run_db
from app.core import ssrf
from app.core.uploads import read_upload_capped
from app.adapters.redis_jobs import RedisJobQueue
from app.services.chatty_quota_service import (
    OFFLINE_SUBSCRIPTION_INACTIVE_MESSAGE,
    WHITELABEL_PLANS,
    chatty_quota_exceeded,
    check_bot_owner_subscription,
    is_builtin_google_model,
    plan_for,
    usage_units_for_message,
)
from app.services.widget_session_service import (
    _detect_sentiment_escalation,
    _log_unanswered_if_needed,
    looks_unanswered,
    _needs_human,
    _notify_new_conversation,
    _upsert_session,
    geoip_lookup,
)
from app.services.whatsapp_service import (
    dispatch_whatsapp_booking_confirmation,
    dispatch_whatsapp_booking_rescheduled,
    dispatch_whatsapp_booking_cancelled,
    get_bot_whatsapp_secret,
    verify_whatsapp_booking_signature,
)
from plugins import ai_client
from app.schemas.widget import (
    WidgetBookingConfirmRequest,
    WidgetBookingRescheduleRequest,
    WidgetBookingCancelRequest,
    WidgetChatRequest,
    WidgetChatResponse,
    WidgetCsatRequest,
    WidgetFeedbackRequest,
    WidgetCampaignEventRequest,
    WidgetContactRequest,
    WidgetPushRegistrationRequest,
    WidgetMediaResponse,
    WidgetVerifyOriginRequest,
)
from app.schemas.kb import ArticleFeedbackRequest
from plugins import notifications as notify
from app.services.campaign_runtime import campaign_is_active_now
from app.services.campaign_audience import campaign_audience_matches
from app.services.flow_runtime import run_widget_flow
from app.services.pii_service import scrub_pii

# Bridged helpers still living in main.py (Phase 2 leaves these in place to
# avoid a large, risky helper-extraction pass alongside the route split).
from main import (
    WIDGET_MAX_CHARS,
    WIDGET_QUOTA_REPLY,
    _client_ip,
    _mint_widget_token,
    _normalize_host,
    _rate_limited_async,
    _widget_rate_limit_or_429,
)
from plugins.widget_brain import run_widget_assistant

logger = logging.getLogger("chatty")

router = APIRouter()

_WIDGET_JOB_QUEUE_URL = os.environ.get("CHATTY_JOB_QUEUE_URL", "").strip()
_widget_job_queue = (
    RedisJobQueue(_WIDGET_JOB_QUEUE_URL, stream="chatty:webhooks")
    if _WIDGET_JOB_QUEUE_URL else None
)


def _allow_ephemeral_jobs() -> bool:
    return os.environ.get("CHATTY_ALLOW_EPHEMERAL_JOBS", "false").strip().lower() in {"1", "true", "yes"}


@router.post("/api/widget/notifications/register")
async def register_widget_push(body: WidgetPushRegistrationRequest, request: Request):
    """Register a OneSignal/native push identity for future notifications."""
    if not body.bot_id or len(body.bot_id) > 80:
        raise HTTPException(status_code=422, detail="invalid bot id")
    platform = str(body.platform or "web").strip().lower()
    if platform not in {"web", "ios", "android", "react_native", "flutter", "webview"}:
        raise HTTPException(status_code=422, detail="unsupported push platform")
    external_id = str(body.external_id or body.session_id or "").strip()[:200]
    subscription_id = str(body.subscription_id or "").strip()[:200] or None
    if not external_id and not subscription_id:
        raise HTTPException(status_code=422, detail="external_id or subscription_id is required")
    bot_res = await run_db(lambda: supabase.table("chatty_bots").select("id").eq("id", body.bot_id).maybe_single().execute())
    if not bot_res.data:
        raise HTTPException(status_code=404, detail="bot not found")
    await _widget_rate_limit_or_429(
        {"id": body.bot_id, "allowed_domains": []}, body.bot_id,
        request.client.host if request.client else "unknown",
        request.headers.get("x-widget-token"),
    )
    metadata = body.metadata if isinstance(body.metadata, dict) else {}
    metadata = {str(k)[:80]: str(v)[:500] for k, v in list(metadata.items())[:20]}
    row = {
        "bot_id": body.bot_id,
        "session_id": (str(body.session_id)[:200] if body.session_id else None),
        "external_id": external_id or subscription_id,
        "subscription_id": subscription_id,
        "platform": platform,
        "channel": str(body.channel or "push")[:32],
        "metadata": metadata,
        "last_seen_at": datetime.now(timezone.utc).isoformat(),
    }
    try:
        result = await run_db(lambda: supabase.table("chatty_push_subscriptions").upsert(
            row, on_conflict="bot_id,external_id,platform"
        ).execute())
    except Exception as exc:
        logger.exception("push registration failed")
        raise HTTPException(status_code=503, detail="push registration unavailable") from exc
    return {"registered": True, "id": (result.data[0].get("id") if result.data else None)}


async def _enqueue_widget_ticket_escalation(
    *, bot_id: str, session_id: str, reason: str, priority: str,
    custom_message: str | None,
) -> str:
    payload = {
        "bot_id": bot_id,
        "session_id": session_id,
        "reason": reason,
        "priority": priority,
        "custom_message": custom_message,
        "concurrency_key": f"widget-ticket:{bot_id}:{session_id}",
    }
    digest = hashlib.sha256(
        f"{bot_id}:{session_id}:{reason}:{priority}:{custom_message or ''}".encode("utf-8")
    ).hexdigest()[:32]
    if _widget_job_queue:
        try:
            await _widget_job_queue.enqueue(
                name="widget.ticket_escalation",
                payload=payload,
                idempotency_key=f"widget.ticket_escalation:{digest}",
            )
            return "queued"
        except Exception:
            logger.warning("Widget ticket escalation queue failed; falling back to background", exc_info=True)
            return "background"
    if not _allow_ephemeral_jobs():
        raise HTTPException(status_code=503, detail="Durable job queue is required for widget ticket escalation")
    return "background"


async def _enqueue_widget_unanswered(
    *, bot_id: str, session_id: str, question: str, reply: str,
) -> str:
    if not question or not looks_unanswered(reply):
        return "skipped"
    payload = {
        "bot_id": bot_id,
        "session_id": session_id,
        "question": question[:2000],
        "reply": reply[:4000],
        "concurrency_key": f"widget-unanswered:{bot_id}:{session_id}",
    }
    digest = hashlib.sha256(
        f"{bot_id}:{session_id}:{question[:2000]}:{reply[:4000]}".encode("utf-8")
    ).hexdigest()[:32]
    if _widget_job_queue:
        try:
            await _widget_job_queue.enqueue(
                name="widget.unanswered",
                payload=payload,
                idempotency_key=f"widget.unanswered:{digest}",
            )
            return "queued"
        except Exception:
            logger.warning("Widget unanswered queue failed; falling back to background", exc_info=True)
            return "background"
    if not _allow_ephemeral_jobs():
        raise HTTPException(status_code=503, detail="Durable job queue is required for unanswered-question logging")
    return "background"


async def _schedule_widget_webhook(
    background_tasks: BackgroundTasks,
    *, bot_id: str, event: str, session_id: str, data: dict[str, Any],
) -> str:
    """Schedule webhook fan-out without making chat depend on Redis health.

    Webhook delivery is a side effect of a chat turn, not a prerequisite for
    generating the assistant reply.  A provider quota, transient network
    failure, or unavailable queue must therefore degrade webhook delivery to a
    best-effort background task instead of turning a successful chat into a
    5xx response.
    """
    if not _widget_job_queue:
        background_tasks.add_task(
            notify.enqueue_webhook_event, supabase, bot_id=bot_id, event=event,
            session_id=session_id, data=data,
        )
        return "background"
    try:
        await _widget_job_queue.enqueue(
            name="webhook.fanout",
            payload={"bot_id": bot_id, "event": event, "session_id": session_id, "data": data},
            idempotency_key=f"webhook.fanout:{uuid.uuid4().hex}",
        )
        return "queued"
    except Exception:
        logger.exception("Widget webhook queue unavailable; using best-effort background delivery")
        background_tasks.add_task(
            notify.enqueue_webhook_event, supabase, bot_id=bot_id, event=event,
            session_id=session_id, data=data,
        )
        return "background"

_ALLOWED_MEDIA_PREFIXES = ("image/", "audio/", "application/pdf", "text/")
_MEDIA_MAX_BYTES = 20 * 1024 * 1024  # 20MB
_TRANSCRIBE_MAX_BYTES = 10 * 1024 * 1024  # 10MB - voice notes, not full files
_TRANSCRIBE_PROMPT = (
    "Transcribe the spoken words in this audio to plain text, as best you "
    "can even if it's unclear or partial. Output ONLY the transcription - "
    "no commentary, no markdown, no quotes, no translation. Only output "
    "nothing if the audio is truly silent with no speech at all."
)
_AI_UNAVAILABLE_REPLY = (
    "I'm sorry, the assistant is temporarily unavailable. "
    "Please try again in a moment, or leave your contact details and our team will follow up."
)

_CAMPAIGN_BASE_COLUMNS = (
    "id,name,type,message,url_patterns,trigger_type,trigger_value,target_devices,"
    "is_active,start_date,end_date"
)
_CAMPAIGN_OPTIONAL_COLUMNS = "channels,audience_rules,safety_config"


def _campaign_projection_is_legacy_error(exc: Exception) -> bool:
    """Return whether the deployed database lacks newer campaign columns.

    Campaign delivery is an optional enhancement to the public widget. Older
    managed databases may still have the original campaign table without the
    intelligence columns. Keep those databases compatible while migrations
    catch up instead of turning every widget load into a 500.
    """
    return str(getattr(exc, "code", "")) == "42703" and "chatty_campaigns" in str(exc)


@router.get("/api/widget/campaigns")
async def widget_campaigns(
    bot_id: str,
    url_path: str = "/",
    device: str = "desktop",
    returning: bool = False,
    intent_score: int = 0,
):
    """Return active web campaigns for the public widget runtime.

    Campaigns are owner-managed but intentionally read-only here: the widget
    needs a small, bounded projection and must never receive dashboard-only
    counters or mutable configuration. Date windows, device targeting, and
    URL patterns are enforced server-side before the response is returned.
    """
    if not bot_id or len(bot_id) > 80:
        raise HTTPException(status_code=422, detail="invalid bot id")
    normalized_device = str(device or "desktop").strip().lower()
    if normalized_device not in {"desktop", "mobile"}:
        normalized_device = "desktop"
    clean_path = str(url_path or "/")[:512]
    try:
        bounded_intent_score = max(0, min(100, int(intent_score)))
    except (TypeError, ValueError):
        bounded_intent_score = 0
    table = supabase.table("chatty_campaigns")
    try:
        result = await run_db(lambda: table.select(
            f"{_CAMPAIGN_BASE_COLUMNS},{_CAMPAIGN_OPTIONAL_COLUMNS}"
        ).eq("bot_id", bot_id).eq("is_active", True).limit(100).execute())
    except Exception as exc:
        if _campaign_projection_is_legacy_error(exc):
            logger.warning(
                "Widget campaign intelligence columns are unavailable; using legacy projection",
                exc_info=True,
            )
            try:
                result = await run_db(lambda: supabase.table("chatty_campaigns").select(
                    _CAMPAIGN_BASE_COLUMNS
                ).eq("bot_id", bot_id).eq("is_active", True).limit(100).execute())
            except Exception:
                logger.warning("Widget campaign lookup unavailable; returning no campaigns", exc_info=True)
                return {"campaigns": []}
        else:
            logger.warning("Widget campaign lookup unavailable; returning no campaigns", exc_info=True)
            return {"campaigns": []}
    campaigns: list[dict[str, Any]] = []
    for row in result.data or []:
        if not campaign_is_active_now(row):
            continue
        if not campaign_audience_matches(
            row.get("audience_rules"),
            returning=bool(returning),
            intent_score=bounded_intent_score,
        ):
            continue
        devices = {str(value).strip().lower() for value in (row.get("target_devices") or [])}
        if devices and normalized_device not in devices:
            continue
        patterns = [str(value) for value in (row.get("url_patterns") or []) if str(value).strip()]
        if patterns and not any(fnmatch.fnmatch(clean_path, pattern) for pattern in patterns):
            continue
        channels = [str(value).strip().lower() for value in (row.get("channels") or ["web"])]
        if "web" not in channels:
            continue
        try:
            trigger_value = max(0, min(86_400, int(row.get("trigger_value") or 0)))
        except (TypeError, ValueError):
            trigger_value = 0
        campaigns.append({
            "id": row.get("id"),
            "name": str(row.get("name") or "Campaign")[:160],
            "type": str(row.get("type") or "chat_bubble"),
            "message": str(row.get("message") or "")[:2000],
            "trigger_type": str(row.get("trigger_type") or "time_on_page"),
            "trigger_value": trigger_value,
            "channels": ["web"],
            "audience_rules": row.get("audience_rules") or {},
            "safety_config": row.get("safety_config") or {"frequency_cap_hours": 24},
        })
    return {"campaigns": campaigns[:20]}




@router.post("/api/widget/verify-origin")
async def widget_verify_origin(body: WidgetVerifyOriginRequest):
    """Exchange the customer page's real Referer (captured server-side by the
    Next.js embed page, the one point in the flow where a browser exposes it
    genuinely) for a short-lived signed token the widget then attaches to
    every chat/media call. Never hard-fails - always returns a token, even
    when unverified, so a missing Referer just falls into the stricter rate
    tier rather than breaking the widget outright."""
    res = await run_db(lambda: supabase.table("chatty_bots").select("allowed_domains").eq("id", body.bot_id).execute())
    if not res.data:
        raise HTTPException(status_code=404, detail="Bot not found")
    bot = res.data[0]
    allowed = bot.get("allowed_domains") or []
    verified = (not allowed) or bool(
        _normalize_host(body.referer or "") and _normalize_host(body.referer or "") in {_normalize_host(a) for a in allowed if a}
    )
    token = _mint_widget_token(body.bot_id, verified)
    return {"token": token, "verified": verified}


@router.post("/api/widget/contact")
async def widget_contact(body: WidgetContactRequest, request: Request):
    """Save visitor contact details and create/update the session lead.

    Support follow-up and marketing permission are separate signals: every
    saved address can be used to continue the current conversation, while
    campaigns can only target rows with explicit marketing consent.
    """
    email = body.email.strip().lower()[:160]
    if not _is_valid_email(email):
        raise HTTPException(status_code=400, detail="email must be a valid email address")
    if len(body.bot_id) > 80 or len(body.session_id) > 160:
        raise HTTPException(status_code=422, detail="invalid identifiers")
    bot_res = await run_db(lambda: supabase.table("chatty_bots").select("*").eq("id", body.bot_id).maybe_single().execute())
    if not bot_res.data:
        raise HTTPException(status_code=404, detail="Bot not found")
    bot = bot_res.data
    await _widget_rate_limit_or_429(bot, body.bot_id, _client_ip(request), request.headers.get("x-widget-token"))
    visitor_name = (body.name or "").strip()[:120] or None
    existing = await run_db(lambda: supabase.table("chatty_sessions").select("id, visitor_name").eq(
        "bot_id", body.bot_id).eq("session_id", body.session_id).maybe_single().execute())
    if not existing.data:
        await _upsert_session(
            body.bot_id,
            body.session_id,
            f"Follow-up email saved: {email}",
            visitor_name=visitor_name,
            visitor_email=email,
        )
    else:
        session_update: dict[str, Any] = {"visitor_email": email}
        if visitor_name and not existing.data.get("visitor_name"):
            session_update["visitor_name"] = visitor_name
        await run_db(lambda: supabase.table("chatty_sessions").update(session_update).eq("id", existing.data["id"]).execute())

    # Upsert by bot + session so later name/phone/company capture enriches the
    # same lead rather than creating another row. Do not revoke an existing
    # opt-in from a save request that simply omitted the checkbox.
    lead_result = await run_db(lambda: supabase.table("chatty_leads").select("id,name,marketing_consent").eq(
        "bot_id", body.bot_id).eq("session_id", body.session_id).order("created_at", desc=True).limit(1).execute())
    consent = bool(body.marketing_consent)
    lead_update: dict[str, Any] = {"email": email}
    if visitor_name:
        lead_update["name"] = visitor_name
    if consent:
        lead_update.update({"marketing_consent": True, "marketing_consent_at": datetime.now(timezone.utc).isoformat()})
    if lead_result.data:
        lead_id = lead_result.data[0].get("id")
        final_consent = consent or bool(lead_result.data[0].get("marketing_consent"))
        final_name = visitor_name or lead_result.data[0].get("name")
        await run_db(lambda: supabase.table("chatty_leads").update(lead_update).eq("id", lead_id).execute())
        lead_created = False
    else:
        final_consent = consent
        final_name = visitor_name
        lead_insert = {
            "bot_id": body.bot_id,
            "session_id": body.session_id,
            "email": email,
            "name": visitor_name,
            "marketing_consent": consent,
            "marketing_consent_at": datetime.now(timezone.utc).isoformat() if consent else None,
        }
        created = await run_db(lambda: supabase.table("chatty_leads").insert(lead_insert).execute())
        lead_id = (created.data or [{}])[0].get("id") if created.data else None
        lead_created = bool(lead_id)

    try:
        email_payload = json.dumps({
            "email": email,
            "name": final_name,
            "marketing_consent": final_consent,
        })
        email_msg = f"Your follow-up email has been saved ({email}). [EMAIL_CAPTURED:{email_payload}]"
        bot_name = bot.get("name") or "Chatty"
        bot_av = bot.get("avatar_url") or bot.get("logo_url")
        await run_db(lambda: supabase.table("chatty_conversations").insert({
            "bot_id": body.bot_id,
            "session_id": body.session_id,
            "role": "assistant",
            "content": email_msg,
            "sender": "ai",
            "sender_name": bot_name,
            "sender_avatar": bot_av,
        }).execute())
    except Exception:
        logger.exception("Failed to record EMAIL_CAPTURED message in chatty_conversations")

    return {"saved": True, "lead_id": lead_id, "lead_created": lead_created, "marketing_consent": final_consent}


@router.post("/api/widget/campaign-events")
async def widget_campaign_event(body: WidgetCampaignEventRequest, request: Request):
    """Record campaign telemetry without trusting client-side counters.

    The endpoint is deliberately small and safe for public widget traffic:
    campaign ownership is checked against the bot, event types are allow-listed,
    metadata is bounded, and an idempotency key prevents retry double-counts.
    """
    event_type = body.event_type.strip().lower()
    if event_type not in {"impression", "click", "conversion"}:
        raise HTTPException(status_code=422, detail="event_type must be impression, click, or conversion")
    if len(body.bot_id) > 80 or len(body.campaign_id) > 80:
        raise HTTPException(status_code=422, detail="invalid campaign identifiers")
    campaign = await run_db(lambda: supabase.table("chatty_campaigns").select(
        "id, bot_id, is_active, start_date, end_date"
    ).eq("id", body.campaign_id).eq("bot_id", body.bot_id).maybe_single().execute())
    if not campaign.data:
        raise HTTPException(status_code=404, detail="Campaign not found")
    if not campaign_is_active_now(campaign.data):
        # Telemetry is best-effort for the public widget. Returning a stable
        # response avoids noisy client errors while preventing inactive or
        # out-of-window campaigns from polluting conversion analytics.
        return {"accepted": False, "inactive": True}
    bot = await run_db(lambda: supabase.table("chatty_bots").select("*").eq("id", body.bot_id).maybe_single().execute())
    if not bot.data:
        raise HTTPException(status_code=404, detail="Bot not found")
    await _widget_rate_limit_or_429(bot.data, body.bot_id, _client_ip(request), request.headers.get("x-widget-token"))
    idem = (body.idempotency_key or "").strip()[:128] or None
    metadata = body.metadata if isinstance(body.metadata, dict) else {}
    metadata = {str(k)[:64]: str(v)[:500] for k, v in list(metadata.items())[:20]}
    row = {
        "bot_id": body.bot_id,
        "campaign_id": body.campaign_id,
        "event_type": event_type,
        "session_id": (body.session_id or "")[:160] or None,
        "idempotency_key": idem,
        "metadata": metadata,
    }
    try:
        inserted = await run_db(lambda: supabase.table("chatty_campaign_events").insert(row).execute())
        return {"accepted": True, "duplicate": False, "event_id": (inserted.data or [{}])[0].get("id")}
    except Exception as exc:
        # A unique idempotency conflict is a successful replay; do not leak DB details.
        if idem:
            prior = await run_db(lambda: supabase.table("chatty_campaign_events").select("id").eq(
                "bot_id", body.bot_id).eq("idempotency_key", idem).maybe_single().execute())
            if prior.data:
                return {"accepted": True, "duplicate": True, "event_id": prior.data.get("id")}
        logger.warning("campaign event ingest failed: %s", exc)
        raise HTTPException(status_code=503, detail="Campaign telemetry temporarily unavailable") from exc


@router.post("/api/widget/chat", response_model=WidgetChatResponse)
async def widget_chat(
    body: WidgetChatRequest,
    request: Request,
    background_tasks: BackgroundTasks,
):
    bot_id = body.bot_id
    session_id = body.session_id
    text = scrub_pii(body.text)
    visitor_timezone = body.visitor_timezone
    visitor_name = scrub_pii((body.visitor_name or "").strip()[:120]) or None
    visitor_email = (body.visitor_email or "").strip().lower()[:160] or None
    if visitor_email and not _is_valid_email(visitor_email):
        raise HTTPException(status_code=400, detail="visitor_email must be a valid email address")

    # --- Input validation / abuse caps ---
    if not text or not text.strip():
        raise HTTPException(status_code=400, detail="text required")
    if len(text) > WIDGET_MAX_CHARS:
        raise HTTPException(status_code=400, detail=f"Message too long (max {WIDGET_MAX_CHARS} characters)")

    # 1. Fetch bot
    res = await run_db(lambda: supabase.table("chatty_bots").select("*").eq("id", bot_id).execute())
    if not res.data:
        raise HTTPException(status_code=404, detail="Bot not found")
    bot = res.data[0]
    bot_model = bot.get("selected_model")
    has_byok = bool(not is_builtin_google_model(bot_model) and bot.get("byok_api_key_encrypted"))
    usage_units = usage_units_for_message(text, model=bot_model, is_byok=has_byok)

    # --- Rate limit per bot + IP - unverified-origin traffic gets a much
    # tighter tier instead of an outright 403 (see _widget_rate_limit_or_429).
    ip = _client_ip(request)
    await _widget_rate_limit_or_429(bot, bot_id, ip, request.headers.get("x-widget-token"))

    # 2. Fetch owner & handle unclaimed sandbox demos
    owner_id = bot.get("user_id")
    is_unclaimed_demo = bool(bot.get("claim_status") == "unclaimed" or not owner_id)
    if is_unclaimed_demo:
        owner_id = owner_id or "demo_sandbox"
        owner_user = {
            "id": owner_id,
            "auth_user_id": owner_id,
            "email": "demo@personaliai.com",
            "plan": "demo",
            "role": "demo",
        }
        sub_info = {"is_active": True, "status": "demo_active", "reason": None, "offline_message": ""}
    else:
        res_user = await run_db(lambda: supabase.table("users").select("*").eq("auth_user_id", owner_id).execute())
        owner_user = res_user.data[0] if res_user.data else None
        if not owner_user:
            raise HTTPException(status_code=404, detail="Bot owner not found")
        # 2a. Guard: If trial expired or subscription inactive/past-due, show assistant as offline
        sub_info = await check_bot_owner_subscription(owner_user, owner_id)
    if not sub_info["is_active"]:
        try:
            await run_db(lambda: supabase.table("chatty_conversations").insert({
                "bot_id": bot_id, "session_id": session_id, "role": "user",
                "content": text, "sender": "visitor", "usage_units": usage_units,
            }).execute())
        except Exception:
            logger.exception("Failed to save user conversation message")

        try:
            await run_db(lambda: supabase.table("chatty_sessions").update({
                "needs_attention": True,
                "escalation_reason": f"Assistant offline ({sub_info['status']})",
                "priority": "normal",
                "ai_paused": True,
            }).eq("bot_id", bot_id).eq("session_id", session_id).execute())
        except Exception:
            pass

        offline_reply = sub_info["offline_message"]
        try:
            bot_name = bot.get("name") or "Chatty Assistant"
            bot_av = bot.get("avatar_url") or bot.get("logo_url")
            await run_db(lambda: supabase.table("chatty_conversations").insert({
                "bot_id": bot_id, "session_id": session_id, "role": "assistant",
                "content": offline_reply, "sender": "ai",
                "sender_name": bot_name,
                "sender_avatar": bot_av,
            }).execute())
        except Exception:
            pass

        return WidgetChatResponse(reply=offline_reply, session_id=session_id, ai_paused=True)

    # 2b. Session tracking + new-conversation email
    session_row, is_new = await _upsert_session(bot_id, session_id, text, visitor_name=visitor_name, visitor_email=visitor_email)
    if is_new and not is_unclaimed_demo:
        await _notify_new_conversation(bot, owner_user, text, session_id)
        await _schedule_widget_webhook(
            background_tasks, bot_id=bot_id, event="session.started",
            session_id=session_id, data={"first_message": text[:500]},
        )

    if body.offline_ticket:
        try:
            offline_update = {
                "needs_attention": True,
                "escalation_reason": "Offline support ticket submitted",
                "priority": "high",
                "ai_paused": True,
            }
            if visitor_name:
                offline_update["visitor_name"] = visitor_name
            if visitor_email:
                offline_update["visitor_email"] = visitor_email
            await run_db(lambda: supabase.table("chatty_sessions").update(offline_update).eq("bot_id", bot_id).eq("session_id", session_id).execute())
        except Exception:
            logger.exception("Failed to mark offline ticket session")
        mode = await _enqueue_widget_ticket_escalation(
            bot_id=bot_id, session_id=session_id,
            reason="Offline support ticket submitted", priority="high",
            custom_message=None,
        )
        if mode == "background":
            from app.routers.admin import _dispatch_ticket_to_agent
            background_tasks.add_task(_dispatch_ticket_to_agent, bot_id, session_id)

    # Handle visitor resuming AI assistant
    if body.resume_ai or text.startswith("[Visitor resumed AI]"):
        try:
            await run_db(lambda: supabase.table("chatty_sessions").update({
                "ai_paused": False,
                "needs_attention": False,
                "escalation_reason": None,
            }).eq("bot_id", bot_id).eq("session_id", session_id).execute())
            session_row["ai_paused"] = False
        except Exception:
            pass

    # Flag conversations where the visitor asks for a human or shows frustration.
    esc = _detect_sentiment_escalation(text, session_row.get("last_message"))
    if not esc and ("[Visitor requested live agent" in text or body.ai_paused):
        esc = "Visitor requested human agent"
    if esc and not (body.resume_ai or text.startswith("[Visitor resumed AI]")):
        try:
            upd = {"needs_attention": True, "escalation_reason": esc}
            if "Negative" in esc:
                upd["priority"] = "urgent"
            else:
                upd["priority"] = "high"
            if body.ai_paused or "human agent" in esc.lower() or "live agent" in esc.lower():
                upd["ai_paused"] = True
            await run_db(lambda: supabase.table("chatty_sessions").update(upd)
                .eq("bot_id", bot_id).eq("session_id", session_id).execute())
        except Exception:
            pass
        priority_val = "urgent" if "Negative" in esc else "high"
        mode = await _enqueue_widget_ticket_escalation(
            bot_id=bot_id, session_id=session_id, reason=esc,
            priority=priority_val, custom_message=text,
        )
        if mode == "background":
            from app.routers.admin import _dispatch_ticket_to_agent
            from app.services.slack_escalation import send_slack_escalation_alert
            background_tasks.add_task(_dispatch_ticket_to_agent, bot_id, session_id)
            background_tasks.add_task(send_slack_escalation_alert, bot_id, session_id, esc, priority_val, text)

    # 2b. Handle synthetic flow booking offer or flow tag events without recording fake user bubbles
    if text.startswith("[Calendar booking offered:"):
        prompt_text = text[len("[Calendar booking offered:") :].rstrip("]").strip() or "Let's schedule a meeting! Pick a convenient time below:"
        booking_reply = prompt_text if "[BOOKING_WIDGET]" in prompt_text else f"{prompt_text} [BOOKING_WIDGET]"
        try:
            bot_name = bot.get("name") or "Chatty"
            bot_av = bot.get("avatar_url") or bot.get("logo_url")
            await run_db(lambda: supabase.table("chatty_conversations").insert({
                "bot_id": bot_id, "session_id": session_id, "role": "assistant",
                "content": booking_reply, "sender": "ai",
                "sender_name": bot_name,
                "sender_avatar": bot_av,
            }).execute())
        except Exception:
            logger.exception("Failed to save flow booking widget message")
        return WidgetChatResponse(reply=booking_reply, session_id=session_id, ai_paused=bool(session_row.get("ai_paused")))

    if text.startswith("[Flow tag:"):
        return WidgetChatResponse(reply="", session_id=session_id, ai_paused=bool(session_row.get("ai_paused")))

    # 3. Save user message
    user_event_data = {
        "content": text,
        "visitor_name": visitor_name,
        "visitor_email": visitor_email,
        "offline_ticket": body.offline_ticket,
        "timezone": visitor_timezone,
        "channel": request.headers.get("x-chatty-channel") or "web",
        "platform": request.headers.get("x-chatty-platform") or request.headers.get("x-client-platform") or "",
        "user_agent": request.headers.get("user-agent") or "",
        "event_id": uuid.uuid4().hex,
    }
    try:
        await run_db(lambda: supabase.table("chatty_conversations").insert({
            "bot_id": bot_id, "session_id": session_id, "role": "user",
            "content": text, "sender": "visitor", "usage_units": usage_units,
        }).execute())
    except Exception:
        logger.exception("Failed to save user conversation message")

    flow_result = {"reply": "", "error": None}
    if not body.offline_ticket and not session_row.get("ai_paused"):
        try:
            flow_result = await run_widget_flow(
                supabase, bot_id=bot_id, event="message.user", session_id=session_id,
                data=user_event_data,
            )
        except Exception:
            logger.exception("Widget flow execution failed; continuing with the assistant")
    await _schedule_widget_webhook(
        background_tasks, bot_id=bot_id, event="message.user", session_id=session_id,
        data=user_event_data,
    )

    if body.offline_ticket or text.startswith("[Offline Support Ticket]"):
        offline_ack = "Thank you! Your follow-up email and message have been received. Our team will get back to you via email shortly."
        try:
            bot_name = bot.get("name") or "Chatty"
            bot_av = bot.get("avatar_url") or bot.get("logo_url")
            await run_db(lambda: supabase.table("chatty_conversations").insert({
                "bot_id": bot_id, "session_id": session_id, "role": "assistant",
                "content": offline_ack, "sender": "ai",
                "sender_name": bot_name,
                "sender_avatar": bot_av,
            }).execute())
        except Exception:
            logger.exception("Failed to save offline ticket confirmation")
        return WidgetChatResponse(reply=offline_ack, session_id=session_id, ai_paused=True)

    # 2c. If a human agent has taken over or visitor requested live handoff, record confirmation if explicit handoff request
    if "[Visitor requested live agent" in text or (body.ai_paused and not session_row.get("ai_paused")):
        handoff_ack = "Connecting you with our support team now. Our team has access to your full conversation history and will be right with you. [LIVE_AGENT_REQUESTED]"
        try:
            bot_name = bot.get("name") or "Chatty"
            bot_av = bot.get("avatar_url") or bot.get("logo_url")
            await run_db(lambda: supabase.table("chatty_conversations").insert({
                "bot_id": bot_id, "session_id": session_id, "role": "assistant",
                "content": handoff_ack, "sender": "ai",
                "sender_name": bot_name,
                "sender_avatar": bot_av,
            }).execute())
        except Exception:
            logger.exception("Failed to save live agent handoff confirmation")
        return WidgetChatResponse(reply=handoff_ack, session_id=session_id, ai_paused=True)

    if session_row.get("ai_paused") or body.ai_paused or (esc and "human agent" in esc.lower()):
        paused_reply = "Your message has been received and routed to our support team. A human specialist will reply right here shortly. [LIVE_AGENT_REQUESTED]\n\n[HANDOFF_ACTIONS]"
        try:
            bot_name = bot.get("name") or "Chatty"
            bot_av = bot.get("avatar_url") or bot.get("logo_url")
            await run_db(lambda: supabase.table("chatty_conversations").insert({
                "bot_id": bot_id, "session_id": session_id, "role": "assistant",
                "content": paused_reply, "sender": "ai",
                "sender_name": bot_name,
                "sender_avatar": bot_av,
            }).execute())
        except Exception:
            pass
        return WidgetChatResponse(reply=paused_reply, session_id=session_id, ai_paused=True)

    if flow_result.get("reply"):
        reply = str(flow_result["reply"])
        if flow_result.get("error"):
            logger.error("Widget flow completed with an error")
        try:
            bot_name = bot.get("name") or "Chatty"
            bot_av = bot.get("avatar_url") or bot.get("logo_url")
            await run_db(lambda: supabase.table("chatty_conversations").insert({
                "bot_id": bot_id, "session_id": session_id, "role": "assistant",
                "content": reply, "sender": "ai",
                "sender_name": bot_name,
                "sender_avatar": bot_av,
            }).execute())
        except Exception:
            logger.exception("Failed to save flow assistant reply")
        await _schedule_widget_webhook(
            background_tasks, bot_id=bot_id, event="message.assistant", session_id=session_id,
            data={"content": reply, "flow": True},
        )
        return WidgetChatResponse(reply=reply, session_id=session_id)

    # 3b. Quota gate - never spend model tokens once the owner is out of quota.
    # The visitor row is already recorded with its weighted units above, so
    # this check must evaluate the stored total rather than add the turn twice.
    if not is_unclaimed_demo and await chatty_quota_exceeded(owner_user, owner_id, recorded_units=usage_units):
        try:
            await run_db(lambda: supabase.table("chatty_sessions").update({
                "needs_attention": True,
                "escalation_reason": "Account quota exceeded",
                "priority": "high",
            }).eq("bot_id", bot_id).eq("session_id", session_id).execute())
        except Exception:
            pass
        try:
            await run_db(lambda: supabase.table("chatty_conversations").insert({
                "bot_id": bot_id, "session_id": session_id, "role": "assistant",
                "content": WIDGET_QUOTA_REPLY, "sender": "ai",
            }).execute())
        except Exception:
            logger.exception("Failed to save quota-exceeded reply")
        return WidgetChatResponse(reply=WIDGET_QUOTA_REPLY, session_id=session_id)

    # 4. Run assistant
    try:
        result = await run_widget_assistant(
            bot_id=bot_id, owner_user=owner_user, bot=bot,
            session_id=session_id, text=text, visitor_timezone=visitor_timezone,
            visitor_geo=await geoip_lookup(ip),
            flow_context=body.flow_context,
        )
    except Exception:
        logger.exception("Widget assistant run failed")
        raise HTTPException(status_code=502, detail="widget assistant failed")

    reply = result["reply"]
    has_notified_team = "[NOTIFIED_TEAM]" in reply
    reply = reply.replace("[NOTIFIED_TEAM]", "").strip()

    try:
        from app.services.omnichannel.escalation_bridge import is_team_handoff_promised
        if has_notified_team or is_team_handoff_promised(reply):
            await run_db(lambda: supabase.table("chatty_sessions").update({
                "needs_attention": True,
                "ai_paused": True,
                "escalation_reason": "Assistant notified support team of visitor inquiry",
                "priority": "high",
            }).eq("bot_id", bot_id).eq("session_id", session_id).execute())
    except Exception:
        logger.exception("Failed to update session handoff state in widget_chat")

    if looks_unanswered(reply) and "[HANDOFF_ACTIONS]" not in reply:
        reply = f"{reply.rstrip()}\n\n[HANDOFF_ACTIONS]"

    # 5. Save assistant reply
    try:
        bot_name = bot.get("name") or "Chatty"
        bot_av = bot.get("avatar_url") or bot.get("logo_url")
        await run_db(lambda: supabase.table("chatty_conversations").insert({
            "bot_id": bot_id, "session_id": session_id, "role": "assistant",
            "content": reply, "sender": "ai",
            "sender_name": bot_name,
            "sender_avatar": bot_av,
        }).execute())
    except Exception:
        logger.exception("Failed to save assistant conversation message")
    await _schedule_widget_webhook(
        background_tasks, bot_id=bot_id, event="message.assistant",
        session_id=session_id, data={"content": reply},
    )

    unanswered_mode = await _enqueue_widget_unanswered(
        bot_id=bot_id, session_id=session_id, question=text, reply=reply,
    )
    if unanswered_mode == "background":
        background_tasks.add_task(_log_unanswered_if_needed, bot_id, session_id, text, reply)

    return WidgetChatResponse(reply=reply, session_id=session_id, sources=result.get("sources") or None, flow_action=result.get("flow_action"))


@router.post("/api/widget/chat/stream")
async def widget_chat_stream(body: WidgetChatRequest, request: Request, background_tasks: BackgroundTasks):
    """Server-Sent Events variant of /api/widget/chat. Streams the assistant's
    reply token-by-token so the widget can render it live. Event payloads:
      {"type":"token","text":"..."}   - one visible text delta
      {"type":"done","reply":"..."}   - final full reply (also persisted)
      {"type":"paused"}               - a human agent has taken over
      {"type":"error","detail":"..."} - fatal error
    The non-streaming /api/widget/chat remains for SDKs and as a fallback.
    """
    bot_id = body.bot_id
    session_id = body.session_id
    text = scrub_pii(body.text)
    visitor_timezone = body.visitor_timezone
    visitor_name = scrub_pii((body.visitor_name or "").strip()[:120]) or None
    visitor_email = (body.visitor_email or "").strip().lower()[:160] or None
    if visitor_email and not _is_valid_email(visitor_email):
        raise HTTPException(status_code=400, detail="visitor_email must be a valid email address")

    if not text or not text.strip():
        raise HTTPException(status_code=400, detail="text required")
    if len(text) > WIDGET_MAX_CHARS:
        raise HTTPException(status_code=400, detail=f"Message too long (max {WIDGET_MAX_CHARS} characters)")

    res = await run_db(lambda: supabase.table("chatty_bots").select("*").eq("id", bot_id).execute())
    if not res.data:
        raise HTTPException(status_code=404, detail="Bot not found")
    bot = res.data[0]
    bot_model = bot.get("selected_model")
    has_byok = bool(not is_builtin_google_model(bot_model) and bot.get("byok_api_key_encrypted"))
    usage_units = usage_units_for_message(text, model=bot_model, is_byok=has_byok)

    ip = _client_ip(request)
    await _widget_rate_limit_or_429(bot, bot_id, ip, request.headers.get("x-widget-token"))

    owner_id = bot.get("user_id")
    is_unclaimed_demo = bool(bot.get("claim_status") == "unclaimed" or not owner_id)
    if is_unclaimed_demo:
        owner_id = owner_id or "demo_sandbox"
        owner_user = {
            "id": owner_id,
            "auth_user_id": owner_id,
            "email": "demo@personaliai.com",
            "plan": "demo",
            "role": "demo",
        }
        sub_info = {"is_active": True, "status": "demo_active", "reason": None, "offline_message": ""}
    else:
        res_user = await run_db(lambda: supabase.table("users").select("*").eq("auth_user_id", owner_id).execute())
        owner_user = res_user.data[0] if res_user.data else None
        if not owner_user:
            raise HTTPException(status_code=404, detail="Bot owner not found")
        # Guard: If trial expired or subscription inactive/past-due, stream offline message
        sub_info = await check_bot_owner_subscription(owner_user, owner_id)
    if not sub_info["is_active"]:
        try:
            await run_db(lambda: supabase.table("chatty_conversations").insert({
                "bot_id": bot_id, "session_id": session_id, "role": "user",
                "content": text, "sender": "visitor", "usage_units": usage_units,
            }).execute())
        except Exception:
            logger.exception("Failed to save user conversation message")

        try:
            await run_db(lambda: supabase.table("chatty_sessions").update({
                "needs_attention": True,
                "escalation_reason": f"Assistant offline ({sub_info['status']})",
                "priority": "normal",
                "ai_paused": True,
            }).eq("bot_id", bot_id).eq("session_id", session_id).execute())
        except Exception:
            pass

        offline_reply = sub_info["offline_message"]
        try:
            bot_name = bot.get("name") or "Chatty Assistant"
            bot_av = bot.get("avatar_url") or bot.get("logo_url")
            await run_db(lambda: supabase.table("chatty_conversations").insert({
                "bot_id": bot_id, "session_id": session_id, "role": "assistant",
                "content": offline_reply, "sender": "ai",
                "sender_name": bot_name,
                "sender_avatar": bot_av,
            }).execute())
        except Exception:
            pass

        async def _offline_stream():
            yield f"data: {json.dumps({'type': 'token', 'text': offline_reply})}\n\n"
            yield f"data: {json.dumps({'type': 'done', 'reply': offline_reply})}\n\n"

        return StreamingResponse(_offline_stream(), media_type="text/event-stream")

    session_row, is_new = await _upsert_session(bot_id, session_id, text, visitor_name=visitor_name, visitor_email=visitor_email)
    if is_new and not is_unclaimed_demo:
        await _notify_new_conversation(bot, owner_user, text, session_id)
        await _schedule_widget_webhook(
            background_tasks, bot_id=bot_id, event="session.started",
            session_id=session_id, data={"first_message": text[:500]},
        )

    if body.offline_ticket:
        try:
            offline_update = {
                "needs_attention": True,
                "escalation_reason": "Offline support ticket submitted",
                "priority": "high",
                "ai_paused": True,
            }
            if visitor_name:
                offline_update["visitor_name"] = visitor_name
            if visitor_email:
                offline_update["visitor_email"] = visitor_email
            await run_db(lambda: supabase.table("chatty_sessions").update(offline_update).eq("bot_id", bot_id).eq("session_id", session_id).execute())
        except Exception:
            logger.exception("Failed to mark offline ticket session")
        mode = await _enqueue_widget_ticket_escalation(
            bot_id=bot_id, session_id=session_id,
            reason="Offline support ticket submitted", priority="high",
            custom_message=None,
        )
        if mode == "background":
            from app.routers.admin import _dispatch_ticket_to_agent
            background_tasks.add_task(_dispatch_ticket_to_agent, bot_id, session_id)

    # Handle visitor resuming AI assistant
    if body.resume_ai or text.startswith("[Visitor resumed AI]"):
        try:
            await run_db(lambda: supabase.table("chatty_sessions").update({
                "ai_paused": False,
                "needs_attention": False,
                "escalation_reason": None,
            }).eq("bot_id", bot_id).eq("session_id", session_id).execute())
            session_row["ai_paused"] = False
        except Exception:
            pass

    esc = _detect_sentiment_escalation(text, session_row.get("last_message"))
    if not esc and ("[Visitor requested live agent" in text or body.ai_paused):
        esc = "Visitor requested human agent"
    if esc and not (body.resume_ai or text.startswith("[Visitor resumed AI]")):
        try:
            upd = {"needs_attention": True, "escalation_reason": esc}
            if "Negative" in esc:
                upd["priority"] = "urgent"
            else:
                upd["priority"] = "high"
            if body.ai_paused or "human agent" in esc.lower() or "live agent" in esc.lower():
                upd["ai_paused"] = True
            await run_db(lambda: supabase.table("chatty_sessions").update(upd)
                .eq("bot_id", bot_id).eq("session_id", session_id).execute())
        except Exception:
            pass
        priority_val = "urgent" if "Negative" in esc else "high"
        mode = await _enqueue_widget_ticket_escalation(
            bot_id=bot_id, session_id=session_id, reason=esc,
            priority=priority_val, custom_message=text,
        )
        if mode == "background":
            from app.routers.admin import _dispatch_ticket_to_agent
            from app.services.slack_escalation import send_slack_escalation_alert
            background_tasks.add_task(_dispatch_ticket_to_agent, bot_id, session_id)
            background_tasks.add_task(send_slack_escalation_alert, bot_id, session_id, esc, priority_val, text)

    def _sse(obj: dict) -> str:
        return f"data: {json.dumps(obj)}\n\n"

    if text.startswith("[Calendar booking offered:"):
        prompt_text = text[len("[Calendar booking offered:") :].rstrip("]").strip() or "Let's schedule a meeting! Pick a convenient time below:"
        booking_reply = prompt_text if "[BOOKING_WIDGET]" in prompt_text else f"{prompt_text} [BOOKING_WIDGET]"
        try:
            bot_name = bot.get("name") or "Chatty"
            bot_av = bot.get("avatar_url") or bot.get("logo_url")
            await run_db(lambda: supabase.table("chatty_conversations").insert({
                "bot_id": bot_id, "session_id": session_id, "role": "assistant",
                "content": booking_reply, "sender": "ai",
                "sender_name": bot_name,
                "sender_avatar": bot_av,
            }).execute())
        except Exception:
            logger.exception("Failed to save stream flow booking widget message")
        async def _booking_gen():
            yield _sse({"type": "delta", "text": booking_reply})
            yield _sse({"type": "done", "session_id": session_id, "sources": []})
        return StreamingResponse(_booking_gen(), media_type="text/event-stream", background=background_tasks)

    if text.startswith("[Flow tag:"):
        async def _tag_gen():
            yield _sse({"type": "done", "session_id": session_id, "sources": []})
        return StreamingResponse(_tag_gen(), media_type="text/event-stream", background=background_tasks)

    user_event_data = {
        "content": text,
        "visitor_name": visitor_name,
        "visitor_email": visitor_email,
        "offline_ticket": body.offline_ticket,
        "timezone": visitor_timezone,
        "channel": request.headers.get("x-chatty-channel") or "web",
        "platform": request.headers.get("x-chatty-platform") or request.headers.get("x-client-platform") or "",
        "user_agent": request.headers.get("user-agent") or "",
        "event_id": uuid.uuid4().hex,
    }
    try:
        await run_db(lambda: supabase.table("chatty_conversations").insert({
            "bot_id": bot_id, "session_id": session_id, "role": "user",
            "content": text, "sender": "visitor", "usage_units": usage_units,
        }).execute())
    except Exception:
        logger.exception("Failed to save user conversation message")
    flow_result = {"reply": "", "error": None}
    if not body.offline_ticket and not session_row.get("ai_paused"):
        try:
            flow_result = await run_widget_flow(
                supabase, bot_id=bot_id, event="message.user", session_id=session_id,
                data=user_event_data,
            )
        except Exception:
            logger.exception("Widget stream flow execution failed; continuing with the assistant")
    await _schedule_widget_webhook(
        background_tasks, bot_id=bot_id, event="message.user", session_id=session_id,
        data=user_event_data,
    )

    if body.offline_ticket or text.startswith("[Offline Support Ticket]"):
        offline_ack = "Thank you! Your follow-up email and message have been received. Our team will get back to you via email shortly."
        try:
            bot_name = bot.get("name") or "Chatty"
            bot_av = bot.get("avatar_url") or bot.get("logo_url")
            await run_db(lambda: supabase.table("chatty_conversations").insert({
                "bot_id": bot_id, "session_id": session_id, "role": "assistant",
                "content": offline_ack, "sender": "ai",
                "sender_name": bot_name,
                "sender_avatar": bot_av,
            }).execute())
        except Exception:
            logger.exception("Failed to save stream offline ticket confirmation")
        async def _offline_gen():
            yield _sse({"type": "token", "text": offline_ack})
            yield _sse({"type": "done", "reply": offline_ack})
            yield _sse({"type": "paused"})
        return StreamingResponse(_offline_gen(), media_type="text/event-stream", background=background_tasks)

    if "[Visitor requested live agent" in text or (body.ai_paused and not session_row.get("ai_paused")):
        handoff_ack = "Connecting you with our support team now. Our team has access to your full conversation history and will be right with you. [LIVE_AGENT_REQUESTED]"
        try:
            bot_name = bot.get("name") or "Chatty"
            bot_av = bot.get("avatar_url") or bot.get("logo_url")
            await run_db(lambda: supabase.table("chatty_conversations").insert({
                "bot_id": bot_id, "session_id": session_id, "role": "assistant",
                "content": handoff_ack, "sender": "ai",
                "sender_name": bot_name,
                "sender_avatar": bot_av,
            }).execute())
        except Exception:
            logger.exception("Failed to save stream live agent handoff confirmation")
        async def _handoff_gen():
            yield _sse({"type": "token", "text": handoff_ack})
            yield _sse({"type": "done", "reply": handoff_ack})
            yield _sse({"type": "paused"})
        return StreamingResponse(_handoff_gen(), media_type="text/event-stream", background=background_tasks)

    # Human agent took over or live handoff in progress
    if session_row.get("ai_paused") or body.ai_paused or (esc and "human agent" in esc.lower()):
        paused_reply = "Your message has been received and routed to our support team. A human specialist will reply right here shortly. [LIVE_AGENT_REQUESTED]\n\n[HANDOFF_ACTIONS]"
        try:
            bot_name = bot.get("name") or "Chatty"
            bot_av = bot.get("avatar_url") or bot.get("logo_url")
            await run_db(lambda: supabase.table("chatty_conversations").insert({
                "bot_id": bot_id, "session_id": session_id, "role": "assistant",
                "content": paused_reply, "sender": "ai",
                "sender_name": bot_name,
                "sender_avatar": bot_av,
            }).execute())
        except Exception:
            pass
        async def _paused_gen():
            yield _sse({"type": "token", "text": paused_reply})
            yield _sse({"type": "done", "reply": paused_reply})
            yield _sse({"type": "paused"})
        return StreamingResponse(_paused_gen(), media_type="text/event-stream", background=background_tasks)

    if flow_result.get("reply"):
        reply = str(flow_result["reply"])
        if flow_result.get("error"):
            logger.error("Widget stream flow completed with an error")
        try:
            bot_name = bot.get("name") or "Chatty"
            bot_av = bot.get("avatar_url") or bot.get("logo_url")
            await run_db(lambda: supabase.table("chatty_conversations").insert({
                "bot_id": bot_id, "session_id": session_id, "role": "assistant",
                "content": reply, "sender": "ai",
                "sender_name": bot_name,
                "sender_avatar": bot_av,
            }).execute())
        except Exception:
            logger.exception("Failed to save flow stream reply")
        await _schedule_widget_webhook(
            background_tasks, bot_id=bot_id, event="message.assistant", session_id=session_id,
            data={"content": reply, "flow": True},
        )

        async def _flow_gen():
            yield _sse({"type": "token", "text": reply})
            yield _sse({"type": "done", "reply": reply, "flow": True})

        return StreamingResponse(_flow_gen(), media_type="text/event-stream", background=background_tasks)

    # Quota gate - save the graceful reply and stream it as a single message.
    # The visitor row is already recorded with its weighted units above.
    if not is_unclaimed_demo and await chatty_quota_exceeded(owner_user, owner_id, recorded_units=usage_units):
        try:
            await run_db(lambda: supabase.table("chatty_sessions").update({
                "needs_attention": True,
                "escalation_reason": "Account quota exceeded",
                "priority": "high",
            }).eq("bot_id", bot_id).eq("session_id", session_id).execute())
        except Exception:
            pass
        try:
            await run_db(lambda: supabase.table("chatty_conversations").insert({
                "bot_id": bot_id, "session_id": session_id, "role": "assistant",
                "content": WIDGET_QUOTA_REPLY, "sender": "ai",
            }).execute())
        except Exception:
            logger.exception("Failed to save quota-exceeded reply")

        async def _quota_gen():
            yield _sse({"type": "token", "text": WIDGET_QUOTA_REPLY})
            yield _sse({"type": "done", "reply": WIDGET_QUOTA_REPLY})
        return StreamingResponse(_quota_gen(), media_type="text/event-stream", background=background_tasks)

    visitor_geo = await geoip_lookup(ip)
    queue: asyncio.Queue = asyncio.Queue()
    streamed_any = False
    _DONE = object()

    async def _on_token(delta: str):
        nonlocal streamed_any
        streamed_any = True
        await queue.put(_sse({"type": "token", "text": delta}))

    async def _runner():
        try:
            result = await run_widget_assistant(
                bot_id=bot_id, owner_user=owner_user, bot=bot,
                session_id=session_id, text=text, visitor_timezone=visitor_timezone,
                visitor_geo=visitor_geo, on_token=_on_token,
                flow_context=body.flow_context,
            )
            reply = result["reply"]
            has_notified_team = "[NOTIFIED_TEAM]" in reply
            reply = reply.replace("[NOTIFIED_TEAM]", "").strip()

            try:
                from app.services.omnichannel.escalation_bridge import is_team_handoff_promised
                if has_notified_team or is_team_handoff_promised(reply):
                    await run_db(lambda: supabase.table("chatty_sessions").update({
                        "needs_attention": True,
                        "ai_paused": True,
                        "escalation_reason": "Assistant notified support team of visitor inquiry",
                        "priority": "high",
                    }).eq("bot_id", bot_id).eq("session_id", session_id).execute())
            except Exception:
                logger.exception("Failed to update session handoff state in widget_chat_stream")

            if looks_unanswered(reply) and "[HANDOFF_ACTIONS]" not in reply:
                reply = f"{reply.rstrip()}\n\n[HANDOFF_ACTIONS]"
            try:
                bot_name = bot.get("name") or "Chatty"
                bot_av = bot.get("avatar_url") or bot.get("logo_url")
                await run_db(lambda: supabase.table("chatty_conversations").insert({
                    "bot_id": bot_id, "session_id": session_id, "role": "assistant",
                    "content": reply, "sender": "ai",
                    "sender_name": bot_name,
                    "sender_avatar": bot_av,
                }).execute())
            except Exception:
                logger.exception("Failed to save assistant conversation message")
            try:
                await _schedule_widget_webhook(
                    background_tasks, bot_id=bot_id, event="message.assistant",
                    session_id=session_id, data={"content": reply},
                )
            except Exception:
                logger.warning("Failed to schedule widget webhook (non-fatal)", exc_info=True)
            try:
                unanswered_mode = await _enqueue_widget_unanswered(
                    bot_id=bot_id, session_id=session_id, question=text, reply=reply,
                )
                if unanswered_mode == "background":
                    background_tasks.add_task(_log_unanswered_if_needed, bot_id, session_id, text, reply)
            except Exception:
                logger.warning("Failed to enqueue unanswered check (non-fatal)", exc_info=True)
            await queue.put(_sse({"type": "done", "reply": reply, "sources": result.get("sources") or [], "flow_action": result.get("flow_action")}))
        except Exception:  # noqa: BLE001
            request_id = getattr(request.state, "request_id", "")
            logger.exception("Widget stream assistant failed (request_id=%s)", request_id or "unknown")
            # If the provider failed before emitting any tokens, complete the
            # SSE contract with a persisted, visitor-safe response instead of
            # leaving the composer spinning forever with no assistant turn.
            # Mid-stream failures keep the explicit error event so we never
            # append a second reply after partial model output.
            if not streamed_any:
                try:
                    await run_db(lambda: supabase.table("chatty_conversations").insert({
                        "bot_id": bot_id, "session_id": session_id, "role": "assistant",
                        "content": _AI_UNAVAILABLE_REPLY, "sender": "ai",
                    }).execute())
                    await _schedule_widget_webhook(
                        background_tasks, bot_id=bot_id, event="message.assistant",
                        session_id=session_id,
                        data={"content": _AI_UNAVAILABLE_REPLY, "degraded": True},
                    )
                except Exception:
                    logger.exception("Failed to persist degraded widget reply (request_id=%s)", request_id or "unknown")
                await queue.put(_sse({"type": "token", "text": _AI_UNAVAILABLE_REPLY}))
                await queue.put(_sse({"type": "done", "reply": _AI_UNAVAILABLE_REPLY, "degraded": True}))
            else:
                await queue.put(_sse({
                    "type": "error",
                    "detail": "The assistant connection was interrupted. Please try again.",
                }))
        finally:
            await queue.put(_DONE)

    async def _event_gen():
        task = asyncio.create_task(_runner())
        try:
            # Yield an initial comment frame immediately so reverse proxies and
            # browsers receive HTTP 200 headers with zero delay.
            yield ": ping\n\n"
            while True:
                item = await queue.get()
                if item is _DONE:
                    break
                yield item
        finally:
            if not task.done():
                task.cancel()

    return StreamingResponse(
        _event_gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        background=background_tasks,
    )


def _convert_audio_to_wav(data: bytes) -> bytes | None:
    """Transcode WebM/Opus/Matroska or arbitrary browser audio to standard 16kHz mono WAV."""
    try:
        import av
        import io
        input_io = io.BytesIO(data)
        output_io = io.BytesIO()
        with av.open(input_io) as in_container:
            in_stream = next((s for s in in_container.streams if s.type == "audio"), None)
            if not in_stream:
                return None
            with av.open(output_io, mode="w", format="wav") as out_container:
                out_stream = out_container.add_stream("pcm_s16le", rate=16000)
                out_stream.layout = "mono"
                for frame in in_container.decode(in_stream):
                    for packet in out_stream.encode(frame):
                        out_container.mux(packet)
                for packet in out_stream.encode():
                    out_container.mux(packet)
        return output_io.getvalue()
    except Exception:
        logger.warning("Audio transcoding with PyAV failed", exc_info=True)
        return None


@router.post("/api/widget/transcribe")
async def widget_transcribe(
    request: Request,
    bot_id: str = Form(...),
    file: UploadFile = File(...),
):
    """Speech-to-text for the widget's voice-record button. Browser-side
    Web Speech API is unreliable inside cross-origin iframes (the widget
    always runs in one) even with mic permission granted, so transcription
    happens server-side via Gemini instead - works in every browser."""
    data = await read_upload_capped(
        file, _TRANSCRIBE_MAX_BYTES, detail="Recording too large (max 10MB)"
    )
    if not data:
        raise HTTPException(status_code=400, detail="Empty file")
    mime = (file.content_type or "audio/wav").split(";")[0]
    if not mime.startswith("audio/"):
        raise HTTPException(status_code=400, detail=f"Unsupported file type: {mime}")

    # Seamlessly transcode webm/matroska recordings produced by browsers to standard WAV
    if mime in ("audio/webm", "audio/x-matroska", "video/webm"):
        wav_data = _convert_audio_to_wav(data)
        if wav_data:
            data = wav_data
            mime = "audio/wav"
        else:
            raise HTTPException(status_code=400, detail="Unsupported audio format. Could not transcode webm recording.")

    res = await run_db(lambda: supabase.table("chatty_bots").select("allowed_domains").eq("id", bot_id).execute())
    if not res.data:
        raise HTTPException(status_code=404, detail="Bot not found")
    bot = res.data[0]

    ip = _client_ip(request)
    await _widget_rate_limit_or_429(bot, bot_id, ip, request.headers.get("x-widget-token"))

    fmt = (mime.split("/", 1)[1] if "/" in mime else "wav").split(";")[0].strip().lower()
    if fmt in ("x-wav", "vnd.wave", "wave"):
        fmt = "wav"
    elif fmt in ("mp3", "mpeg"):
        fmt = "mp3"
    elif fmt in ("ogg", "vorbis", "opus"):
        fmt = "ogg"
    elif fmt in ("webm",):
        fmt = "webm"
    elif fmt not in ("wav", "mp3", "ogg", "aac", "aiff", "flac", "webm"):
        fmt = "wav"

    try:
        resp = await ai_client.chat(
            model=ai_client.resolve_gemini_model(MODEL_NAME),
            fallback_models=[ai_client.resolve_gemini_model(m) for m in GEMINI_FALLBACK_MODELS],
            messages=[{
                "role": "user",
                "content": [
                    {"type": "text", "text": _TRANSCRIBE_PROMPT},
                    {"type": "input_audio", "input_audio": {
                        "data": base64.b64encode(data).decode(),
                        "format": fmt,
                    }},
                ],
            }],
            temperature=0,
            max_tokens=1024,
            bot_id=bot_id,
            call_type="widget_transcribe",
        )
        text = (resp.choices[0].message.content or "").strip()
        if not text:
            # Diagnose why - a mimetype/codec Gemini silently can't parse,
            # or a safety block, look identical from the client (empty
            # string) without this.
            try:
                finish_reason = resp.choices[0].finish_reason
                logger.warning("Widget transcription returned empty text")
            except Exception:  # noqa: BLE001
                logger.warning("Widget transcription returned empty text")
    except Exception:
        logger.exception("Widget transcription failed")
        raise HTTPException(status_code=502, detail="transcription failed")

    return {"text": text}


@router.post("/api/widget/chat/media", response_model=WidgetMediaResponse)
async def widget_chat_media(
    request: Request,
    background_tasks: BackgroundTasks,
    bot_id: str = Form(...),
    session_id: str = Form(...),
    text: str = Form(""),
    visitor_timezone: str = Form("UTC"),
    host: str = Form(""),
    file: UploadFile = File(...),
):
    """Multimodal widget message: upload an image/audio/file, store it, and let
    the assistant (Gemini) actually see/hear it."""
    data = await read_upload_capped(
        file, _MEDIA_MAX_BYTES, detail="File too large (max 20MB)"
    )
    if not data:
        raise HTTPException(status_code=400, detail="Empty file")
    mime = (file.content_type or "application/octet-stream").split(";")[0]
    if not mime.startswith(_ALLOWED_MEDIA_PREFIXES):
        raise HTTPException(status_code=400, detail=f"Unsupported file type: {mime}")
    # Seamlessly transcode webm/matroska audio from browsers to WAV so Gemini can hear it
    if mime in ("audio/webm", "audio/x-matroska", "video/webm"):
        wav_data = _convert_audio_to_wav(data)
        if wav_data:
            data = wav_data
            mime = "audio/wav"
        else:
            raise HTTPException(status_code=400, detail=f"Unsupported audio format: {mime}. Convert to wav, mp3, ogg, aac, aiff, or flac first.")

    res = await run_db(lambda: supabase.table("chatty_bots").select("*").eq("id", bot_id).execute())
    if not res.data:
        raise HTTPException(status_code=404, detail="Bot not found")
    bot = res.data[0]

    ip = _client_ip(request)
    await _widget_rate_limit_or_429(bot, bot_id, ip, request.headers.get("x-widget-token"))

    res_user = await run_db(lambda: supabase.table("users").select("*").eq("auth_user_id", bot["user_id"]).execute())
    if not res_user.data:
        raise HTTPException(status_code=404, detail="Bot owner not found")
    owner_user = res_user.data[0]
    sub_info = await check_bot_owner_subscription(owner_user, bot["user_id"])
    if not sub_info["is_active"]:
        return WidgetMediaResponse(
            reply=sub_info["offline_message"],
            session_id=session_id,
            media_url="",
            media_type="",
            ai_paused=True,
        )
    bot_model = bot.get("selected_model")
    has_byok = bool(not is_builtin_google_model(bot_model) and bot.get("byok_api_key_encrypted"))
    usage_units = usage_units_for_message(text, has_media=True, model=bot_model, is_byok=has_byok)

    # Quota gate BEFORE the storage write - an owner who's already out of
    # quota shouldn't also pay for storage on an upload the model will never
    # even look at.
    if await chatty_quota_exceeded(owner_user, bot["user_id"], additional_units=usage_units):
        try:
            await run_db(lambda: supabase.table("chatty_sessions").update({"needs_attention": True})
                .eq("bot_id", bot_id).eq("session_id", session_id).execute())
        except Exception:
            pass
        try:
            await run_db(lambda: supabase.table("chatty_conversations").insert({
                "bot_id": bot_id, "session_id": session_id, "role": "assistant",
                "content": WIDGET_QUOTA_REPLY,
            }).execute())
        except Exception:
            logger.exception("Failed to save quota-exceeded reply")
        return WidgetMediaResponse(reply=WIDGET_QUOTA_REPLY, session_id=session_id)

    # Upload to storage (service-role bypasses RLS); bucket is public for reads.
    import uuid as _uuid
    ext = (file.filename or "file").split(".")[-1][:8] if "." in (file.filename or "") else "bin"
    path = f"{bot_id}/{session_id}/{int(time.time())}-{_uuid.uuid4().hex[:8]}.{ext}"
    file_url = None
    try:
        await run_db(lambda: supabase.storage.from_("chatty-uploads").upload(
            path, data, {"content-type": mime, "upsert": "false"}
        ))
        file_url = await run_db(lambda: supabase.storage.from_("chatty-uploads").get_public_url(path))
    except Exception:
        logger.exception("Storage upload failed")

    # Record the visitor's message (with file reference) in history
    display = (text.strip() + ("\n" if text.strip() else "")) + f"[attachment: {file.filename or mime}]"
    user_msg_id = None
    try:
        ins_user = await run_db(lambda: supabase.table("chatty_conversations").insert({
            "bot_id": bot_id, "session_id": session_id, "role": "user",
            "content": display + (f"\n{file_url}" if file_url else ""),
            "usage_units": usage_units,
        }).execute())
        if ins_user and ins_user.data:
            user_msg_id = ins_user.data[0].get("id")
    except Exception:
        logger.exception("Failed to save media message")
    await _schedule_widget_webhook(
        background_tasks, bot_id=bot_id, event="message.user",
        session_id=session_id, data={"content": display},
    )

    try:
        result = await run_widget_assistant(
            bot_id=bot_id, owner_user=owner_user, bot=bot, session_id=session_id,
            text=text or "", visitor_timezone=visitor_timezone,
            media_bytes=data, media_mime=mime,
            visitor_geo=await geoip_lookup(ip),
        )
    except Exception:
        logger.exception("Widget media assistant run failed")
        raise HTTPException(status_code=502, detail="assistant failed")

    reply = result["reply"]
    has_notified_team = "[NOTIFIED_TEAM]" in reply
    reply = reply.replace("[NOTIFIED_TEAM]", "").strip()

    try:
        from app.services.omnichannel.escalation_bridge import is_team_handoff_promised
        if has_notified_team or is_team_handoff_promised(reply):
            await run_db(lambda: supabase.table("chatty_sessions").update({
                "needs_attention": True,
                "ai_paused": True,
                "escalation_reason": "Assistant notified support team of visitor inquiry",
                "priority": "high",
            }).eq("bot_id", bot_id).eq("session_id", session_id).execute())
    except Exception:
        logger.exception("Failed to update session handoff state in widget_chat_media")

    transcript = result.get("transcript") or ""

    # If audio was transcribed and visitor had not typed a caption, update the user's conversation row
    if transcript and not (text or "").strip() and user_msg_id:
        try:
            transcript_display = f"🎤 {transcript}\n[attachment: {file.filename or mime}]" + (f"\n{file_url}" if file_url else "")
            await run_db(lambda: supabase.table("chatty_conversations").update({
                "content": transcript_display,
            }).eq("id", user_msg_id).execute())
        except Exception:
            logger.warning("Failed to update user conversation with transcript", exc_info=True)

    try:
        await run_db(lambda: supabase.table("chatty_conversations").insert({
            "bot_id": bot_id, "session_id": session_id, "role": "assistant", "content": reply,
        }).execute())
    except Exception:
        logger.exception("Failed to save assistant reply")
    await _schedule_widget_webhook(
        background_tasks, bot_id=bot_id, event="message.assistant",
        session_id=session_id, data={"content": reply},
    )

    unanswered_mode = await _enqueue_widget_unanswered(
        bot_id=bot_id, session_id=session_id,
        question=transcript or text, reply=reply,
    )
    if unanswered_mode == "background":
        background_tasks.add_task(_log_unanswered_if_needed, bot_id, session_id, transcript or text, reply)

    return WidgetMediaResponse(reply=reply, session_id=session_id, file_url=file_url, file_type=mime, transcript=transcript or None)


@router.post("/api/widget/feedback")
async def widget_feedback(body: WidgetFeedbackRequest, request: Request):
    """Visitor rates the most recent AI answer in their session (CSAT)."""
    rating = body.rating if body.rating in ("up", "down") else None
    if not rating:
        raise HTTPException(status_code=400, detail="rating must be 'up' or 'down'")
    try:
        latest = await run_db(lambda: supabase.table("chatty_conversations").select("id")
            .eq("bot_id", body.bot_id).eq("session_id", body.session_id)
            .eq("role", "assistant").order("created_at", desc=True).limit(1).execute())
        if latest.data:
            await run_db(lambda: supabase.table("chatty_conversations").update({"feedback_rating": rating})
                .eq("id", latest.data[0]["id"]).execute())
    except Exception:
        logger.exception("widget feedback failed")
    return {"ok": True}


@router.post("/api/widget/csat")
async def widget_csat(body: WidgetCsatRequest, request: Request):
    """Visitor submits the post-chat 1-5 star rating + optional comment.

    Kept separate from /api/widget/feedback (per-message thumbs up/down,
    stored on chatty_conversations.feedback_rating for the Inbox tab's
    "Refine answers" review) - reusing that field for this would collide
    two different features on the same column and the same value range.
    """
    if not 1 <= body.rating <= 5:
        raise HTTPException(status_code=400, detail="rating must be between 1 and 5")
    try:
        recent = await run_db(lambda: supabase.table("chatty_csat_feedback")
            .select("id").eq("bot_id", body.bot_id).eq("session_id", body.session_id)
            .order("created_at", desc=True).limit(1).execute())
        if recent.data:
            existing_id = recent.data[0]["id"]
            await run_db(lambda: supabase.table("chatty_csat_feedback").update({
                "rating": body.rating,
                "comment": (body.comment or "").strip() or None,
            }).eq("id", existing_id).execute())
            return {"ok": True, "updated": True}
        await run_db(lambda: supabase.table("chatty_csat_feedback").insert({
            "bot_id": body.bot_id,
            "session_id": body.session_id,
            "rating": body.rating,
            "comment": (body.comment or "").strip() or None,
        }).execute())
    except HTTPException:
        raise
    except Exception:
        logger.exception("widget csat failed")
        raise HTTPException(status_code=502, detail="failed to save feedback")
    return {"ok": True}


@router.get("/api/widget/poll")
async def widget_poll(bot_id: str, session_id: str, after: str = ""):
    """Visitor's widget polls for human-agent replies + AI-pause state.
    Retained as a fallback for clients that can't use the SSE /live stream."""
    try:
        q = supabase.table("chatty_conversations").select("content,created_at,sender,sender_name,sender_avatar") \
            .eq("bot_id", bot_id).eq("session_id", session_id).eq("sender", "human") \
            .order("created_at", desc=False)
        if after:
            q = q.gt("created_at", after)
        res = await run_db(q.execute)
        msgs = res.data or []
        sess = await run_db(lambda: supabase.table("chatty_sessions").select("ai_paused,assigned_agent_name,assigned_agent_avatar").eq(
            "bot_id", bot_id).eq("session_id", session_id).execute())
        s_row = sess.data[0] if sess.data else {}
        ai_paused = bool(s_row.get("ai_paused"))
        return {
            "messages": msgs,
            "ai_paused": ai_paused,
            "assigned_agent_name": s_row.get("assigned_agent_name"),
            "assigned_agent_avatar": s_row.get("assigned_agent_avatar"),
        }
    except Exception:
        logger.exception("widget poll failed")
        return {"messages": [], "ai_paused": False}


@router.get("/api/widget/live")
async def widget_live(bot_id: str, session_id: str, after: str = "", request: Request = None):
    """SSE stream of human-agent replies + AI-pause changes for a session -
    one persistent connection instead of repeated client polling. Emits only
    new events, then closes after ~4 min so the client reconnects (keeps
    Cloud Run request durations bounded)."""
    def _sse(obj: dict) -> str:
        return f"data: {json.dumps(obj)}\n\n"

    async def _gen():
        cursor = after
        last_paused: Optional[bool] = None
        deadline = time.time() + 240
        transient_failures = 0
        yield ": connected\n\n"
        while time.time() < deadline:
            if session_id.startswith("ci-"):
                from app.services.contact_identity import credential
                try:
                    await credential(bot_id, request.headers.get("x-chatty-visitor", "") if request else "")
                except HTTPException:
                    return
            try:
                q = supabase.table("chatty_conversations").select("content,created_at,sender,sender_name,sender_avatar") \
                    .eq("bot_id", bot_id).eq("session_id", session_id).eq("sender", "human") \
                    .order("created_at", desc=False)
                if cursor:
                    q = q.gt("created_at", cursor)
                res = await run_db(q.execute)
                for m in (res.data or []):
                    cursor = m["created_at"]
                    yield _sse({
                        "type": "message",
                        "content": m["content"],
                        "created_at": m["created_at"],
                        "sender": m.get("sender") or "human",
                        "sender_name": m.get("sender_name"),
                        "sender_avatar": m.get("sender_avatar"),
                    })
                sess = await run_db(lambda: supabase.table("chatty_sessions").select("ai_paused,assigned_agent_name,assigned_agent_avatar").eq(
                    "bot_id", bot_id).eq("session_id", session_id).execute())
                s_row = sess.data[0] if sess.data else {}
                paused = bool(s_row.get("ai_paused"))
                if paused != last_paused:
                    last_paused = paused
                    yield _sse({
                        "type": "ai_paused",
                        "value": paused,
                        "assigned_agent_name": s_row.get("assigned_agent_name"),
                        "assigned_agent_avatar": s_row.get("assigned_agent_avatar"),
                    })
                transient_failures = 0
            except (httpx.ConnectError, httpx.ReadError, httpx.ReadTimeout, httpx.RemoteProtocolError) as exc:
                # Supabase REST can reset an idle HTTP/2 connection while this
                # SSE stream is open. Keep the stream alive and reconnect on a
                # short bounded backoff instead of emitting an ERROR traceback
                # for a recoverable transport event.
                transient_failures += 1
                retry_after = min(8, 2 ** min(transient_failures - 1, 3))
                logger.warning(
                    "widget live check transient database transport failure; retrying",
                    extra={
                        "error_type": type(exc).__name__,
                        "retry_after_seconds": retry_after,
                    },
                )
                await asyncio.sleep(retry_after)
                continue
            except Exception:
                transient_failures = 0
                logger.exception("widget live check failed")
            await asyncio.sleep(2)
        yield _sse({"type": "reconnect"})

    return StreamingResponse(
        _gen(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/api/widget/theme")
async def widget_theme(bot_id: str, response: Response):
    """Public, unauthenticated bot config for the embed widget + launcher.
    Served from the backend (service role) so it works inside third-party
    iframes where the browser Supabase client is blocked by storage
    partitioning."""
    base_columns = (
        "user_id, name, primary_color, widget_style, logo_url, welcome_message, "
        "send_button_style, conversation_starters, teaser_message, avatar_icon, avatar_url, "
        "hide_branding, custom_css, custom_js, show_sender_tag, csat_enabled, "
        "color_scheme, calendar_scheduling_enabled, meeting_provider, lead_capture_enabled, "
        "lead_fields, lead_required_fields, agent_display_name, agent_avatar_url, agent_role_title"
    )
    try:
        res = await run_db(lambda: supabase.table("chatty_bots").select(
            f"{base_columns}, font_family, font_size_percent, voice_message_mode, panel_size, voice_enabled, voice_visualizer, voice_expression_enabled").eq("id", bot_id).execute())
    except Exception:
        try:
            # panel_size's migration (20260902070328) may not be applied to
            # this environment yet - retry without it before falling further back.
            res = await run_db(lambda: supabase.table("chatty_bots").select(
                f"{base_columns}, font_family, font_size_percent, voice_message_mode, voice_enabled, voice_visualizer").eq("id", bot_id).execute())
        except Exception:
            try:
                # voice_message_mode's migration (20260829020000) may not be
                # applied yet - retry without it before falling further back.
                res = await run_db(lambda: supabase.table("chatty_bots").select(
                    f"{base_columns}, font_family, font_size_percent").eq("id", bot_id).execute())
            except Exception:
                # font_family/font_size_percent's migration (20260829010000) may
                # not be applied to this environment yet either - PostgREST 400s
                # the whole select on an unknown column, which would otherwise
                # break every bot's widget theme, not just skip the new fields.
                # Falls back to the columns that are guaranteed to exist.
                res = await run_db(lambda: supabase.table("chatty_bots").select(
                    base_columns).eq("id", bot_id).execute())
    # Theme changes are operator-controlled and must be visible immediately
    # across dashboard previews and third-party embeds. Never let a browser,
    # CDN, or intermediary replay an older bot style after a successful save.
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Vary"] = "Origin"
    if not res.data:
        raise HTTPException(status_code=404, detail="Bot not found")
    b = res.data[0]
    # Evaluate owner account subscription and trial state
    owner_user = None
    sub_info = {"is_active": True, "status": "active", "reason": None, "offline_message": ""}
    try:
        owner_id = b.get("user_id")
        if owner_id:
            try:
                owner_res = await run_db(lambda: supabase.table("users").select(
                    "id, auth_user_id, email, plan, subscription_status, subscription_renews_at, created_at, trial_started_at"
                ).eq("auth_user_id", owner_id).limit(1).execute())
            except Exception:
                owner_res = await run_db(lambda: supabase.table("users").select(
                    "id, auth_user_id, email, plan, subscription_status, subscription_renews_at, created_at"
                ).eq("auth_user_id", owner_id).limit(1).execute())
            if not (owner_res and owner_res.data):
                try:
                    owner_res = await run_db(lambda: supabase.table("users").select(
                        "id, auth_user_id, email, plan, subscription_status, subscription_renews_at, created_at, trial_started_at"
                    ).eq("id", owner_id).limit(1).execute())
                except Exception:
                    pass
            if owner_res and owner_res.data:
                owner_user = owner_res.data[0]
                sub_info = await check_bot_owner_subscription(owner_user, owner_id)
            else:
                sub_info = {
                    "is_active": False,
                    "status": "subscription_inactive",
                    "reason": "Bot owner account not found",
                    "offline_message": OFFLINE_SUBSCRIPTION_INACTIVE_MESSAGE,
                }
    except Exception:
        logger.exception("Failed to check bot owner subscription in widget_theme")

    is_bot_active = bool(sub_info.get("is_active", True))

    # White-label is a paid-plan feature - enforce server-side so the flag
    # can't be flipped client-side on a free plan.
    hide_branding = bool(b.get("hide_branding"))
    if hide_branding:
        plan = plan_for(owner_user) if owner_user else "free"
        if plan not in WHITELABEL_PLANS:
            hide_branding = False

    # Build up to 3 team profiles prioritizing:
    # 1. Online people (agents in chatty_agent_presence where status == 'online' & active recently)
    # 2. Most recently appeared/replied people (chatty_conversations human sender)
    # 3. Owner & Team members with uploaded avatars
    candidates: list[dict[str, Any]] = []
    seen_keys: set[str] = set()

    def _add_candidate(name: str, avatar_url: Optional[str], role: str, is_online: bool, priority_score: int, key: str, last_seen_at: Optional[str] = None, locked_avatar: bool = False):
        clean_name = name.strip() if name else ""
        if not clean_name:
            return
        norm_key = key.strip().lower() if key else clean_name.lower()
        clean_av = avatar_url.strip() if isinstance(avatar_url, str) and avatar_url.strip() else None
        if clean_av and not (clean_av.startswith("http://") or clean_av.startswith("https://") or clean_av.startswith("data:image/") or clean_av.startswith("/")):
            clean_av = None

        # Check if already present by key or same display name
        for existing in candidates:
            if existing["_key"] == norm_key or existing["name"].lower() == clean_name.lower():
                # Upgrade existing candidate if this one has an avatar or is active online
                if clean_av and not existing["avatar_url"] and not existing.get("locked_avatar"):
                    existing["avatar_url"] = clean_av
                    existing["priority"] += 150
                if is_online and not existing["online"]:
                    existing["online"] = True
                    existing["priority"] += 100
                if last_seen_at and not existing.get("last_seen_at"):
                    existing["last_seen_at"] = last_seen_at
                return

        seen_keys.add(norm_key)
        candidates.append({
            "_key": norm_key,
            "name": clean_name,
            "avatar_url": clean_av,
            "role": role,
            "online": bool(is_online) and is_bot_active,
            "last_seen_at": last_seen_at,
            "priority": priority_score + (150 if clean_av else 0),
            "locked_avatar": locked_avatar,
        })

    # 1. Bot Owner (Primary identity of the bot)
    try:
        if b.get("user_id"):
            owner_res = await run_db(lambda: supabase.table("users").select("display_name, avatar_url, email").eq(
                "auth_user_id", b.get("user_id")).limit(1).execute())
            if owner_res.data:
                o = owner_res.data[0]
                has_custom = bool(b.get("agent_display_name") or b.get("agent_avatar_url") is not None or b.get("agent_role_title"))
                o_name = b.get("agent_display_name") or o.get("display_name") or (o.get("email", "").split("@")[0].capitalize() if o.get("email") else "Team Lead")
                if b.get("agent_avatar_url") is not None:
                    o_av = b["agent_avatar_url"] if b["agent_avatar_url"] not in ("", "none") else None
                elif has_custom:
                    o_av = None
                else:
                    o_av = o.get("avatar_url")
                _add_candidate(o_name, o_av, b.get("agent_role_title") or "Owner", False, 250, o.get("email") or o_name, locked_avatar=has_custom)
    except Exception:
        pass

    # 2. Online agents from presence table
    try:
        pres_res = await run_db(lambda: supabase.table("chatty_agent_presence").select(
            "user_id, agent_email, agent_name, status, last_seen_at"
        ).eq("bot_id", bot_id).eq("status", "online").order("last_seen_at", desc=True).limit(5).execute())
        for p in (pres_res.data or []):
            is_active_online = True
            ls = p.get("last_seen_at")
            if ls:
                try:
                    from datetime import datetime, timezone
                    dt = datetime.fromisoformat(ls.replace("Z", "+00:00"))
                    if (datetime.now(timezone.utc) - dt).total_seconds() > 900:
                        is_active_online = False
                except Exception:
                    pass

            p_name = p.get("agent_name") or ""
            p_email = p.get("agent_email") or ""
            p_av = None

            # Look up user details across email, user_id (id column), and auth_user_id
            try:
                u_res = None
                if p_email:
                    u_res = await run_db(lambda: supabase.table("users").select("avatar_url, display_name").eq("email", p_email).limit(1).execute())
                if (not u_res or not u_res.data) and p.get("user_id"):
                    u_res = await run_db(lambda: supabase.table("users").select("avatar_url, display_name").eq("id", p["user_id"]).limit(1).execute())
                if (not u_res or not u_res.data) and p.get("user_id"):
                    u_res = await run_db(lambda: supabase.table("users").select("avatar_url, display_name").eq("auth_user_id", p["user_id"]).limit(1).execute())
                if u_res and u_res.data:
                    if u_res.data[0].get("avatar_url"):
                        p_av = u_res.data[0]["avatar_url"]
                    if u_res.data[0].get("display_name"):
                        p_name = u_res.data[0]["display_name"]
                    elif not p_name and p.get("agent_name"):
                        p_name = p.get("agent_name")
            except Exception:
                pass

            if not p_name:
                p_name = p_email.split("@")[0].capitalize() if p_email else "Agent"

            if is_active_online or p_av:
                _add_candidate(p_name, p_av, "Online Agent" if is_active_online else "Agent", is_active_online, 200 if is_active_online else 80, p_email or p_name, ls)
    except Exception:
        pass

    # 3. Most recently appeared/replied human responders from conversations
    try:
        recent_res = await run_db(lambda: supabase.table("chatty_conversations").select(
            "sender_name, sender_avatar, created_at"
        ).eq("bot_id", bot_id).eq("sender", "human").order("created_at", desc=True).limit(8).execute())
        for r in (recent_res.data or []):
            r_name = r.get("sender_name")
            r_av = r.get("sender_avatar")
            if r_name:
                _add_candidate(r_name, r_av, "Support Specialist", False, 150, r_name)
    except Exception:
        pass

    # 4. Team members from chatty_team_members
    try:
        tm_res = await run_db(lambda: supabase.table("chatty_team_members").select("name, email, role, avatar_url").eq(
            "bot_id", bot_id).execute())
        for tm in (tm_res.data or []):
            tm_name = tm.get("name") or (tm.get("email", "").split("@")[0].capitalize() if tm.get("email") else "Agent")
            tm_av = tm.get("avatar_url")
            if not tm_av and tm.get("email"):
                try:
                    u_match = await run_db(lambda: supabase.table("users").select("avatar_url, display_name").eq("email", tm["email"]).limit(1).execute())
                    if u_match.data:
                        if not tm.get("name") and u_match.data[0].get("display_name"):
                            tm_name = u_match.data[0]["display_name"]
                        if u_match.data[0].get("avatar_url"):
                            tm_av = u_match.data[0]["avatar_url"]
                except Exception:
                    pass
            _add_candidate(tm_name, tm_av, tm.get("role") or "Agent", False, 50, tm.get("email") or tm_name)
    except Exception:
        pass

    # Sort candidates by priority, favoring profiles with real avatar photos
    candidates.sort(key=lambda c: c["priority"], reverse=True)
    with_avatars = [c for c in candidates if c.get("avatar_url")]
    without_avatars = [c for c in candidates if not c.get("avatar_url")]

    selected_cands = with_avatars[:3]
    if len(selected_cands) < 3:
        needed = 3 - len(selected_cands)
        selected_cands.extend(without_avatars[:needed])

    team_profiles: list[dict[str, Any]] = [
        {
            "name": c["name"],
            "avatar_url": c["avatar_url"],
            "role": c["role"],
            "online": c["online"],
            "last_seen_at": c.get("last_seen_at"),
        }
        for c in selected_cands
    ]

    return {
        "name": b.get("name") or "Chatty Assistant",
        "primary_color": b.get("primary_color") or "#f97316",
        "widget_style": b.get("widget_style") or "minimalist",
        "logo_url": b.get("logo_url"),
        "welcome_message": b.get("welcome_message") or "Hello! How can I help you today?",
        "send_button_style": b.get("send_button_style") or "plane",
        "conversation_starters": b.get("conversation_starters") or [],
        "teaser_message": b.get("teaser_message") or "👋 Need help? Chat with us.",
        "avatar_icon": b.get("avatar_icon") or "logo",
        "avatar_url": b.get("avatar_url"),
        "hide_branding": hide_branding,
        "custom_css": b.get("custom_css") or "",
        "custom_js": b.get("custom_js") or "",
        "show_sender_tag": bool(b.get("show_sender_tag")),
        "csat_enabled": bool(b.get("csat_enabled", True)),
        "color_scheme": b.get("color_scheme"),
        "font_family": b.get("font_family"),
        "font_size_percent": b.get("font_size_percent") or 100,
        "voice_message_mode": b.get("voice_message_mode") or "transcribe",
        "voice_enabled": bool(b.get("voice_enabled")),
        "voice_visualizer": b.get("voice_visualizer") or "wave",
        "voice_expression_enabled": bool(b.get("voice_expression_enabled", True)),
        "panel_size": b.get("panel_size") or "default",
        "calendar_scheduling_enabled": bool(b.get("calendar_scheduling_enabled")),
        "meeting_provider": b.get("meeting_provider") or "google_meet",
        "lead_capture_enabled": bool(b.get("lead_capture_enabled", False)),
        "lead_fields": b.get("lead_fields") or ["name", "email"],
        "lead_required_fields": b.get("lead_required_fields") or ["email"],
        "team_profiles": team_profiles,
        "is_active": is_bot_active,
        "agent_status": "online" if is_bot_active else "offline",
        "offline_reason": sub_info["status"] if not is_bot_active else None,
        "offline_message": sub_info["offline_message"] if not is_bot_active else None,
    }


@router.get("/api/widget/kb-sources")
async def widget_kb_sources(bot_id: str):
    """Public, unauthenticated knowledge-base articles for the /kb/[botId]
    help-center portal. Same pattern as widget_theme above - served via the
    backend (service role) rather than a direct anon Supabase read, so this
    always requires an explicit bot_id and never risks an unfiltered query
    returning every bot's sources (which a bare RLS policy on chatty_sources
    can't distinguish from a filtered one)."""
    res = await run_db(lambda: supabase.table("chatty_sources").select(
        "id, name, content, type").eq("bot_id", bot_id).execute())
    return {"sources": res.data or []}


# ---------------------------------------------------------------------------
# PUBLIC KNOWLEDGE BASE & HELP CENTER PORTAL
# ---------------------------------------------------------------------------

@router.get("/api/widget/kb/portal")
async def widget_kb_portal(bot_id: str):
    """Public Help Center portal data: bot branding, categories, promoted and recent articles."""
    # 1. Fetch bot details
    res_bot = await run_db(lambda: supabase.table("chatty_bots").select(
        "id, name, logo_url, avatar_icon, primary_color, color_scheme"
    ).eq("id", bot_id).execute())
    if not res_bot.data:
        raise HTTPException(status_code=404, detail="Bot not found")
    bot_info = res_bot.data[0]

    # 2. Fetch categories
    res_cat = await run_db(lambda: supabase.table("chatty_kb_categories")
        .select("id, name, slug, description, icon, order_index")
        .eq("bot_id", bot_id)
        .order("order_index")
        .order("created_at")
        .execute())
    categories = res_cat.data or []

    # 3. Fetch published public articles
    res_art = await run_db(lambda: supabase.table("chatty_kb_articles")
        .select("id, category_id, title, slug, subtitle, content, tags, is_promoted, order_index, view_count, helpful_count, not_helpful_count, created_at, updated_at")
        .eq("bot_id", bot_id)
        .eq("status", "published")
        .eq("visibility", "public")
        .order("order_index")
        .order("created_at", desc=True)
        .execute())
    articles = res_art.data or []

    # Map category article counts
    cat_counts: dict[str, int] = {}
    for a in articles:
        cid = a.get("category_id")
        if cid:
            cat_counts[cid] = cat_counts.get(cid, 0) + 1
    for c in categories:
        c["article_count"] = cat_counts.get(c["id"], 0)

    # Promoted & recent articles
    promoted_articles = [a for a in articles if a.get("is_promoted")]
    recent_articles = articles[:6]

    return {
        "bot": bot_info,
        "categories": categories,
        "promoted_articles": promoted_articles,
        "recent_articles": recent_articles,
        "articles": articles,
        "total_articles": len(articles),
    }


@router.get("/api/widget/kb/categories/{slug}")
async def widget_kb_category_detail(slug: str, bot_id: str):
    """Fetch public category details and its published articles."""
    res_cat = await run_db(lambda: supabase.table("chatty_kb_categories")
        .select("*")
        .eq("bot_id", bot_id)
        .eq("slug", slug)
        .execute())
    if not res_cat.data:
        raise HTTPException(status_code=404, detail="Category not found")
    category = res_cat.data[0]

    res_art = await run_db(lambda: supabase.table("chatty_kb_articles")
        .select("id, category_id, title, slug, subtitle, tags, is_promoted, order_index, view_count, helpful_count, not_helpful_count, created_at, updated_at")
        .eq("bot_id", bot_id)
        .eq("category_id", category["id"])
        .eq("status", "published")
        .eq("visibility", "public")
        .order("order_index")
        .order("created_at", desc=True)
        .execute())

    return {
        "category": category,
        "articles": res_art.data or [],
    }


@router.get("/api/widget/kb/articles/{slug}")
async def widget_kb_article_detail(slug: str, bot_id: str):
    """Fetch published public article detail, increment view count, and get related articles."""
    res_art = await run_db(lambda: supabase.table("chatty_kb_articles")
        .select("*, category:chatty_kb_categories(id, name, slug, icon)")
        .eq("bot_id", bot_id)
        .eq("slug", slug)
        .eq("status", "published")
        .eq("visibility", "public")
        .execute())
    if not res_art.data:
        raise HTTPException(status_code=404, detail="Article not found")
    article = res_art.data[0]

    # Increment view count
    current_views = article.get("view_count") or 0
    try:
        await run_db(lambda: supabase.table("chatty_kb_articles")
            .update({"view_count": current_views + 1})
            .eq("id", article["id"])
            .execute())
        article["view_count"] = current_views + 1
    except Exception:
        logger.exception("Failed to increment article view count")

    # Related articles in same category
    related = []
    if article.get("category_id"):
        res_rel = await run_db(lambda: supabase.table("chatty_kb_articles")
            .select("id, title, slug, subtitle, view_count")
            .eq("bot_id", bot_id)
            .eq("category_id", article["category_id"])
            .eq("status", "published")
            .eq("visibility", "public")
            .neq("id", article["id"])
            .limit(4)
            .execute())
        related = res_rel.data or []

    return {
        "article": article,
        "related": related,
    }


@router.post("/api/widget/kb/articles/{article_id}/feedback")
async def widget_kb_article_feedback(article_id: str, req: ArticleFeedbackRequest, request: Request):
    """Submit helpful/not helpful CSAT feedback on a knowledge base article."""
    res_art = await run_db(lambda: supabase.table("chatty_kb_articles")
        .select("id, helpful_count, not_helpful_count")
        .eq("id", article_id)
        .eq("bot_id", req.bot_id)
        .execute())
    if not res_art.data:
        raise HTTPException(status_code=404, detail="Article not found")
    article = res_art.data[0]

    ip = _client_ip(request)
    await run_db(lambda: supabase.table("chatty_kb_feedback").insert({
        "bot_id": req.bot_id,
        "article_id": article_id,
        "is_helpful": req.is_helpful,
        "comment": (req.comment or "").strip()[:1000],
        "user_ip": ip,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }).execute())

    field = "helpful_count" if req.is_helpful else "not_helpful_count"
    new_count = (article.get(field) or 0) + 1
    await run_db(lambda: supabase.table("chatty_kb_articles").update({field: new_count}).eq("id", article_id).execute())

    return {"success": True}


@router.get("/api/widget/kb/search")
async def widget_kb_search(bot_id: str, q: str = ""):
    """Instant search across published public articles, logging search queries for content gap analytics."""
    query = q.strip().lower()
    if not query:
        return {"articles": []}

    res = await run_db(lambda: supabase.table("chatty_kb_articles")
        .select("id, category_id, title, slug, subtitle, content, tags, category:chatty_kb_categories(name, slug)")
        .eq("bot_id", bot_id)
        .eq("status", "published")
        .eq("visibility", "public")
        .execute())
    articles = res.data or []

    matched = []
    for a in articles:
        title = (a.get("title") or "").lower()
        subtitle = (a.get("subtitle") or "").lower()
        content = (a.get("content") or "").lower()
        tags = [t.lower() for t in (a.get("tags") or [])]

        score = 0
        if query in title:
            score += 10
        if any(query in t for t in tags):
            score += 5
        if query in subtitle:
            score += 3
        if query in content:
            score += 1

        if score > 0:
            # Generate snippet
            snippet = ""
            if query in content:
                idx = content.find(query)
                start = max(0, idx - 40)
                end = min(len(content), idx + len(query) + 80)
                snippet = "…" + content[start:end].strip() + "…"
            elif a.get("subtitle"):
                snippet = a.get("subtitle")
            else:
                snippet = (a.get("content") or "")[:120]

            matched.append({
                "id": a["id"],
                "title": a["title"],
                "slug": a["slug"],
                "subtitle": a.get("subtitle") or "",
                "snippet": snippet,
                "category": a.get("category"),
                "score": score,
            })

    matched.sort(key=lambda x: x["score"], reverse=True)

    # Log search query for content gap analytics
    try:
        await run_db(lambda: supabase.table("chatty_kb_searches").insert({
            "bot_id": bot_id,
            "query": query[:200],
            "results_count": len(matched),
            "created_at": datetime.now(timezone.utc).isoformat(),
        }).execute())
    except Exception:
        logger.exception("Failed to log KB search query")

    return {"articles": matched[:20]}


# ---------------------------------------------------------------------------
# INTERACTIVE CALENDAR BOOKING ENDPOINTS
# ---------------------------------------------------------------------------


def _sanitize_booking_field(text: Optional[str], max_len: int = 100) -> str:
    if not text:
        return ""
    parser = _BookingTextParser()
    parser.feed(str(text)[: max_len * 8])
    clean = " ".join("".join(parser.parts).split())
    return "".join(ch for ch in clean[:max_len] if ch >= " " or ch in "\t\n\r").strip()


@router.get("/api/widget/booking/slots")
async def widget_booking_slots(
    bot_id: str,
    event_type_id: Optional[str] = None,
    visitor_timezone: Optional[str] = None,
    visitor_country: Optional[str] = None,
    days: int = 14,
    session_id: Optional[str] = None,
    request: Request = None,
):
    """Fetches real guaranteed available booking slots for the widget's inline
    calendar view, grouped by date in the visitor's local timezone.
    Deterministic booking slots backed by the managed application database."""
    res = await run_db(lambda: supabase.table("chatty_bots").select("*").eq("id", bot_id).execute())
    if not res.data:
        raise HTTPException(status_code=404, detail="Bot not found")
    bot = res.data[0]

    # Resolve event type duration, buffer, and notice rules if event_type_id is passed
    if event_type_id:
        try:
            et_query = await run_db(
                lambda: supabase.table("chatty_event_types")
                .select("*")
                .eq("bot_id", bot_id)
                .eq("is_active", True)
                .execute()
            )
            for et_item in (et_query.data or []):
                if et_item.get("id") == event_type_id or et_item.get("slug") == event_type_id:
                    if et_item.get("duration_minutes"):
                        bot["scheduling_duration_minutes"] = et_item["duration_minutes"]
                    if et_item.get("buffer_after_minutes") is not None:
                        bot["buffer_minutes"] = et_item["buffer_after_minutes"]
                    if et_item.get("min_notice_hours") is not None:
                        bot["advance_notice_hours"] = et_item["min_notice_hours"]
                    break
        except Exception:
            pass

    # Domain origin check and baseline rate limiting (when called via HTTP)
    if request:
        ip = _client_ip(request)
        await _widget_rate_limit_or_429(bot, bot_id, ip, request.headers.get("x-widget-token"))
        if await _rate_limited_async(f"booking_slots:{bot_id}:{ip}", limit=40, window=60):
            raise HTTPException(status_code=429, detail="Too many slot inquiries. Please slow down.")

    if not bot.get("calendar_scheduling_enabled"):
        return {
            "enabled": False,
            "message": "Scheduling is not enabled for this assistant.",
        }

    owner_res = await run_db(lambda: supabase.table("users").select("*").eq("auth_user_id", bot.get("user_id")).execute())
    if not owner_res.data:
        raise HTTPException(status_code=404, detail="Bot owner not found")
    owner_user = owner_res.data[0]

    from plugins import availability_engine as avail

    owner_tz_str = avail.resolve_owner_timezone(bot, owner_user)
    visitor_tz_str = visitor_timezone or "America/New_York"
    if visitor_tz_str == "UTC":
        visitor_tz_str = "America/New_York"
    try:
        pytz.timezone(visitor_tz_str)
    except Exception:
        visitor_tz_str = "America/New_York"

    now_utc = datetime.now(timezone.utc)
    members = await avail.get_bookable_members(supabase, bot_id, bot, owner_user)
    if not members:
        return {
            "enabled": False,
            "message": "No calendar connected for booking.",
        }

    slots = await avail.get_team_available_slots(
        supabase,
        bot_id=bot_id,
        bot=bot,
        members=members,
        owner_tz_str=owner_tz_str,
        now_utc=now_utc,
        visitor_tz_str=visitor_tz_str,
        near_utc=None,
        max_results=None,
        search_days=max(min(days, 30), 7),
    )

    slots_by_date: dict[str, list[dict[str, Any]]] = {}
    v_tz = pytz.timezone(visitor_tz_str)

    for s in slots:
        start_iso = s.get("start")
        if not start_iso:
            continue
        try:
            dt_utc = datetime.fromisoformat(start_iso.replace("Z", "+00:00"))
            dt_visitor = dt_utc.astimezone(v_tz)
            date_key = dt_visitor.strftime("%Y-%m-%d")
            time_label = dt_visitor.strftime("%I:%M %p").lstrip("0")

            slots_by_date.setdefault(date_key, []).append({
                "start": s["start"],
                "end": s["end"],
                "time_label": time_label,
                "visitor_local_label": s.get("visitor_local_label") or f"{date_key} at {time_label}",
                "owner_local_label": s.get("owner_local_label"),
                "host_timezone": s.get("host_timezone"),
                "eligible_hosts": s.get("eligible_hosts") or [],
            })
        except Exception:
            continue

    lead_fields = bot.get("lead_fields") or ["name", "email", "phone"]
    lead_required_fields = bot.get("lead_required_fields") or ["name", "email"]

    # Pre-populate visitor contact details if already known or captured in this session
    prefilled_lead: dict[str, Optional[str]] = {
        "name": None,
        "email": None,
        "phone": None,
        "company": None,
    }
    if session_id:
        try:
            # 1. Lookup in chatty_leads (saved via create_lead tool or earlier captures)
            lead_res = await run_db(
                lambda: supabase.table("chatty_leads")
                .select("name, email, phone, company, custom_fields")
                .eq("bot_id", bot_id)
                .eq("session_id", session_id)
                .order("created_at", desc=True)
                .limit(1)
                .execute()
            )
            if lead_res.data:
                row = lead_res.data[0]
                if row.get("name"):
                    prefilled_lead["name"] = str(row["name"]).strip()
                if row.get("email"):
                    prefilled_lead["email"] = str(row["email"]).strip().lower()
                if row.get("phone"):
                    prefilled_lead["phone"] = str(row["phone"]).strip()
                c_val = row.get("company") or (row.get("custom_fields") or {}).get("company")
                if c_val:
                    prefilled_lead["company"] = str(c_val).strip()

            # 2. Lookup in chatty_sessions for visitor_name / visitor_email fallback
            if not prefilled_lead["name"] or not prefilled_lead["email"]:
                sess_res = await run_db(
                    lambda: supabase.table("chatty_sessions")
                    .select("visitor_name, visitor_email")
                    .eq("bot_id", bot_id)
                    .eq("session_id", session_id)
                    .limit(1)
                    .execute()
                )
                if sess_res.data:
                    s_row = sess_res.data[0]
                    if not prefilled_lead["name"] and s_row.get("visitor_name"):
                        prefilled_lead["name"] = str(s_row["visitor_name"]).strip()
                    if not prefilled_lead["email"] and s_row.get("visitor_email"):
                        prefilled_lead["email"] = str(s_row["visitor_email"]).strip().lower()

            # 3. Fallback scan on recent visitor conversation turns if any fields remain missing
            if not (prefilled_lead["name"] and prefilled_lead["email"] and prefilled_lead["phone"]):
                conv_res = await run_db(
                    lambda: supabase.table("chatty_conversations")
                    .select("content, sender")
                    .eq("bot_id", bot_id)
                    .eq("session_id", session_id)
                    .eq("sender", "visitor")
                    .order("created_at", desc=True)
                    .limit(10)
                    .execute()
                )
                if conv_res.data:
                    for row in conv_res.data:
                        text_item = str(row.get("content") or "")
                        if not prefilled_lead["email"]:
                            email_match = re.search(r"\b([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})\b", text_item)
                            if email_match:
                                prefilled_lead["email"] = email_match.group(1).strip().lower()
                        if not prefilled_lead["phone"]:
                            phone_match = re.search(r"(?:\+?\d{1,3}[-.\s]?)?\(?\d{2,4}\)?[-.\s]?\d{3,4}[-.\s]?\d{3,4}", text_item)
                            if phone_match and len(re.sub(r"\D", "", phone_match.group(0))) >= 7:
                                prefilled_lead["phone"] = phone_match.group(0).strip()
                        if not prefilled_lead["name"]:
                            name_match = re.search(r"(?:my name is|i am|i'm|this is)\s+([A-Za-z]+(?:\s+[A-Za-z]+){1,2})", text_item, re.IGNORECASE)
                            if name_match:
                                cand = name_match.group(1).strip()
                                if cand.lower() not in ("interested", "looking", "trying", "here", "ready", "fine", "good"):
                                    prefilled_lead["name"] = cand
        except Exception:
            logger.exception("Failed to look up prefilled lead details for booking slots")

    active_event_types = []
    try:
        et_res = await run_db(
            lambda: supabase.table("chatty_event_types")
            .select("id, title, slug, duration_minutes, price_cents, currency, description")
            .eq("bot_id", bot_id)
            .eq("is_active", True)
            .order("duration_minutes", desc=False)
            .execute()
        )
        active_event_types = et_res.data or []
    except Exception:
        pass

    return {
        "enabled": True,
        "bot_id": bot_id,
        "duration_minutes": int(bot.get("scheduling_duration_minutes") or 30),
        "event_types": active_event_types,
        "visitor_timezone": visitor_tz_str,
        "visitor_country": (visitor_country or "").strip().upper()[:2] or None,
        "owner_timezone": owner_tz_str,
        "provider": bot.get("meeting_provider") or "google_meet",
        "available_dates": sorted(slots_by_date.keys()),
        "slots_by_date": slots_by_date,
        "lead_fields": lead_fields,
        "lead_required_fields": lead_required_fields,
        "booking_require_business_email": bool(bot.get("booking_require_business_email")),
        "booking_block_disposable_emails": bool(bot.get("booking_block_disposable_emails")),
        "booking_email_verification": bool(bot.get("booking_email_verification")),
        "prefilled_lead": prefilled_lead,
    }


@router.post("/api/widget/booking/confirm")
async def widget_booking_confirm(
    body: WidgetBookingConfirmRequest,
    request: Request = None,
):
    """Direct booking confirmation from the widget's interactive calendar UI.
    Validates attendee inputs, invokes server-side scheduling tools, creates/updates
    lead in chatty_leads, and stores the confirmed meeting in chatty_meetings."""
    res = await run_db(lambda: supabase.table("chatty_bots").select("*").eq("id", body.bot_id).execute())
    if not res.data:
        raise HTTPException(status_code=404, detail="Bot not found")
    bot = res.data[0]

    if not bot.get("calendar_scheduling_enabled"):
        raise HTTPException(status_code=400, detail="Scheduling is disabled for this assistant.")

    # 1. Origin verification and rate limiting (per bot + IP, when called via HTTP)
    if request:
        ip = _client_ip(request)
        await _widget_rate_limit_or_429(bot, body.bot_id, ip, request.headers.get("x-widget-token"))

        # Dedicated booking attempts rate limit per IP: max 5 bookings per 5 minutes
        if await _rate_limited_async(f"booking_confirm:{body.bot_id}:{ip}", limit=5, window=300):
            raise HTTPException(status_code=429, detail="Too many booking attempts. Please wait a few minutes before trying again.")

    owner_res = await run_db(lambda: supabase.table("users").select("*").eq("auth_user_id", bot.get("user_id")).execute())
    if not owner_res.data:
        raise HTTPException(status_code=404, detail="Bot owner not found")
    owner_user = owner_res.data[0]

    # 2. Input Sanitization & Validation
    visitor_name = _sanitize_booking_field(body.name, max_len=80)
    invalid_names = {"guest", "visitor", "user", "attendee", "none", "null", "ues", "uesues", "yes", "test", "asdf", "admin", "bot"}
    if len(visitor_name) < 2 or visitor_name.lower() in invalid_names or "@" in visitor_name:
        raise HTTPException(status_code=400, detail="Please enter your full name.")

    visitor_email = (body.email or "").strip().lower()
    if len(visitor_email) > 100 or not _is_valid_email(visitor_email):
        raise HTTPException(status_code=400, detail="Please enter a valid email address.")

    # Dedicated booking attempts rate limit per email: max 3 bookings per 10 minutes
    if await _rate_limited_async(f"booking_confirm_email:{body.bot_id}:{visitor_email}", limit=3, window=600):
        raise HTTPException(status_code=429, detail="Too many booking attempts for this email address. Please wait a few minutes.")

    # Idempotency / Double-submit guard for the exact same slot and email: 1 booking per 10 seconds
    if await _rate_limited_async(f"booking_slot_lock:{body.bot_id}:{visitor_email}:{body.start_time}", limit=1, window=10):
        raise HTTPException(status_code=409, detail="A booking for this time slot is already being processed. Please check your calendar or refresh.")

    # 3. Abuse Protection Defenses: Disposable / Business Email Checks
    from plugins.agent_tools import CONSUMER_EMAIL_DOMAINS, DISPOSABLE_EMAIL_DOMAINS
    domain = visitor_email.split("@")[-1].lower() if "@" in visitor_email else ""

    if bot.get("booking_block_disposable_emails") and domain in DISPOSABLE_EMAIL_DOMAINS:
        raise HTTPException(status_code=400, detail=f"Disposable email addresses (@{domain}) are not accepted. Please use a permanent email address.")

    if bot.get("booking_require_business_email") and domain in CONSUMER_EMAIL_DOMAINS:
        raise HTTPException(status_code=400, detail=f"Personal email addresses (@{domain}) are not accepted. Please use a corporate or business email.")

    # 4. Optional / Lead Fields Sanitization & Required Checks
    visitor_phone = _sanitize_booking_field(body.phone, max_len=35) if body.phone else None
    visitor_company = _sanitize_booking_field(body.company, max_len=100) if body.company else None
    visitor_notes = _sanitize_booking_field(body.notes, max_len=500) if body.notes else None

    lead_required = bot.get("lead_required_fields") or ["name", "email"]
    if "phone" in lead_required and not visitor_phone:
        raise HTTPException(status_code=400, detail="Phone number is required.")
    if "company" in lead_required and not visitor_company:
        raise HTTPException(status_code=400, detail="Company name is required.")

    # 5. Booking Limit: 1 Active Booking Per Email
    if bot.get("booking_limit_one_active"):
        try:
            active_res = await run_db(
                lambda: supabase.table("chatty_meetings")
                .select("id, start_time, status")
                .eq("bot_id", body.bot_id)
                .eq("attendee_email", visitor_email)
                .gte("start_time", datetime.now(timezone.utc).isoformat())
                .neq("status", "cancelled")
                .limit(1)
                .execute()
            )
            if active_res.data:
                raise HTTPException(
                    status_code=400,
                    detail="You already have an upcoming scheduled meeting. Please reschedule or cancel your existing meeting first.",
                )
        except HTTPException:
            raise
        except Exception:
            logger.exception("Failed checking active booking limit")

    # 6. Slot Timing & Integrity Validation
    try:
        dt_start = datetime.fromisoformat(body.start_time.replace("Z", "+00:00"))
        dt_end = datetime.fromisoformat(body.end_time.replace("Z", "+00:00"))
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid start or end time format. Expected ISO-8601 timestamps.")

    if dt_end <= dt_start:
        raise HTTPException(status_code=400, detail="Invalid meeting slot: end time must be after start time.")

    now_utc = datetime.now(timezone.utc)
    if dt_start.tzinfo is None:
        dt_start = dt_start.replace(tzinfo=timezone.utc)
    if dt_end.tzinfo is None:
        dt_end = dt_end.replace(tzinfo=timezone.utc)

    if dt_start < (now_utc - timedelta(minutes=5)):
        raise HTTPException(status_code=400, detail="Cannot schedule meetings in the past. Please select an upcoming slot.")

    if dt_start > (now_utc + timedelta(days=90)):
        raise HTTPException(status_code=400, detail="Cannot schedule meetings more than 90 days in advance.")

    duration_mins = (dt_end - dt_start).total_seconds() / 60
    if duration_mins < 10 or duration_mins > 240:
        raise HTTPException(status_code=400, detail="Invalid meeting duration.")

    provider = bot.get("meeting_provider") or "google_meet"
    use_ms = provider == "teams"
    tool_name = "create_outlook_event" if use_ms else "create_calendar_event"

    summary = f"Demo Meeting with {visitor_name}"
    desc_lines = [
        f"Attendee: {visitor_name} ({visitor_email})",
        f"Timezone: {body.visitor_timezone or 'UTC'}",
    ]
    if body.visitor_country:
        desc_lines.append(f"Country: {body.visitor_country.strip().upper()[:2]}")
    if visitor_phone:
        desc_lines.append(f"Phone: {visitor_phone}")
    if visitor_company:
        desc_lines.append(f"Company: {visitor_company}")
    if visitor_notes:
        desc_lines.append(f"Notes: {visitor_notes}")
    description = "\n".join(desc_lines)

    tool_args: dict[str, Any] = {
        "summary": summary,
        "subject": summary,
        "start": body.start_time,
        "end": body.end_time,
        "attendees": [visitor_email],
        "description": description,
        "body": description,
        "online_meeting": True,
        "color_id": bot.get("google_calendar_color") or "auto_multiple",
    }
    if body.verification_code:
        tool_args["verification_code"] = body.verification_code.strip()

    context = {
        "bot_id": body.bot_id,
        "bot": bot,
        "session_id": body.session_id,
        "visitor_timezone": body.visitor_timezone,
        "visitor_country": body.visitor_country,
        "source": "widget",
    }

    from plugins import agent_tools
    exec_res = await agent_tools.execute(
        tool_name,
        tool_args,
        user=owner_user,
        supabase=supabase,
        context=context,
    )

    if "error" in exec_res:
        return {
            "success": False,
            "error": exec_res["error"],
            "otp_sent": bool(exec_res.get("otp_sent")),
        }

    # Update phone / company / notes in chatty_leads if provided
    try:
        lead_update: dict[str, Any] = {}
        if visitor_phone:
            lead_update["phone"] = visitor_phone
        custom_fields: dict[str, Any] = {}
        if visitor_company:
            custom_fields["company"] = visitor_company
        if visitor_notes:
            custom_fields["notes"] = visitor_notes
        if body.visitor_timezone:
            custom_fields["visitor_timezone"] = body.visitor_timezone
        if custom_fields:
            lead_update["custom_fields"] = custom_fields
        if body.session_id:
            lead_update["session_id"] = body.session_id

        if lead_update:
            await run_db(lambda: supabase.table("chatty_leads").update(lead_update).eq("bot_id", body.bot_id).eq("email", visitor_email).execute())
    except Exception:
        logger.exception("Failed to update extra lead details after booking")

    formatted_time = agent_tools._format_invitation_time(body.start_time, body.visitor_timezone)
    meeting_link = (
        exec_res.get("hangout_link")
        or exec_res.get("online_meeting_url")
        or exec_res.get("meeting_link")
        or exec_res.get("html_link")
        or "https://meet.google.com/"
    )

    raw_assigned_email = exec_res.get("assigned_to_email") or (owner_user.get("email") or "")
    assigned_email = raw_assigned_email.strip().lower() if isinstance(raw_assigned_email, str) else None

    raw_assigned_name = exec_res.get("assigned_to_name") or exec_res.get("_assigned_to_name")
    assigned_name = raw_assigned_name.strip() if isinstance(raw_assigned_name, str) else None

    if not assigned_name and assigned_email:
        try:
            tm_res = await run_db(lambda: supabase.table("chatty_team_members").select("name").eq("bot_id", body.bot_id).ilike("email", assigned_email).limit(1).execute())
            if tm_res and isinstance(tm_res.data, list) and len(tm_res.data) > 0 and isinstance(tm_res.data[0], dict):
                raw_n = tm_res.data[0].get("name")
                if isinstance(raw_n, str) and raw_n.strip():
                    assigned_name = raw_n.strip()
        except Exception:
            pass
    if not assigned_name and assigned_email and assigned_email == (owner_user.get("email") or "").strip().lower():
        raw_owner_name = owner_user.get("name") or owner_user.get("full_name")
        if isinstance(raw_owner_name, str) and raw_owner_name.strip():
            assigned_name = raw_owner_name.strip()
        else:
            assigned_name = assigned_email

    meeting_id_val = exec_res.get("meeting_id") or exec_res.get("id")
    booking_meta = json.dumps({
        "id": meeting_id_val,
        "formatted_time": formatted_time,
        "meeting_link": meeting_link,
        "summary": summary,
        "start_time": body.start_time,
        "end_time": body.end_time,
        "attendee_name": visitor_name,
        "attendee_email": visitor_email,
        "assigned_to_email": assigned_email,
        "assigned_to_name": assigned_name or assigned_email,
    })

    # Append confirmation to chatty_conversations so the chat history records the scheduled event
    confirmation_msg = (
        f"Your demo is scheduled for {formatted_time}.\n\n"
        f"Meeting Link: {meeting_link}\n\n"
        f"A calendar invitation has been sent to {visitor_email}. See you there! [BOOKING_CONFIRMED:{booking_meta}]"
    )
    if body.session_id:
        try:
            await run_db(lambda: supabase.table("chatty_conversations").insert({
                "bot_id": body.bot_id,
                "session_id": body.session_id,
                "role": "assistant",
                "content": confirmation_msg,
                "created_at": datetime.now(timezone.utc).isoformat(),
            }).execute())
        except Exception:
            logger.exception("Failed to record booking confirmation in chatty_conversations")

    # Dispatch booking confirmation to WhatsApp or Omnichannel (Telegram, SMS, Messenger, Instagram, TikTok)
    if body.session_id:
        if body.session_id.startswith("wa:"):
            wa_phone = body.session_id[3:].strip()
            secret = get_bot_whatsapp_secret(bot)
            sig_valid = False
            if body.t and body.sig:
                sig_valid = verify_whatsapp_booking_signature(
                    bot_id=body.bot_id,
                    phone=wa_phone,
                    timestamp=body.t,
                    signature=body.sig,
                    secret=secret,
                )
            else:
                logger.warning("Rejected unsigned WhatsApp booking confirmation notification (missing t/sig)")

            if sig_valid:
                try:
                    await dispatch_whatsapp_booking_confirmation(
                        bot=bot,
                        phone=wa_phone,
                        formatted_time=formatted_time,
                        meeting_link=meeting_link,
                        attendee_email=visitor_email,
                        attendee_name=visitor_name,
                    )
                    logger.info("WhatsApp booking confirmation sent")
                except Exception:
                    logger.exception("Failed to dispatch WhatsApp booking confirmation")
        elif body.session_id.startswith(("tg:", "sms:", "fb:", "ig:", "tt:")):
            try:
                from app.services.omnichannel.booking_bridge import dispatch_channel_booking_notification
                await dispatch_channel_booking_notification(
                    bot=bot,
                    session_id=body.session_id,
                    event_type="confirmed",
                    formatted_time=formatted_time,
                    meeting_link=meeting_link,
                    attendee_email=visitor_email,
                    attendee_name=visitor_name,
                )
            except Exception:
                safe_session_id = str(body.session_id).replace("\r", "").replace("\n", "")[:80]
                logger.exception("Failed to dispatch omnichannel booking confirmation for session %s", safe_session_id)

    # Trigger Visual Flow Canvas & Webhooks (meeting.booked)
    try:
        from app.services.booking.flow_trigger_service import BookingFlowTriggerService
        flow_svc = BookingFlowTriggerService(supabase)
        await flow_svc.emit_meeting_booked(
            bot_id=body.bot_id,
            meeting={
                "id": str(meeting_id_val),
                "title": summary,
                "attendee_name": visitor_name,
                "attendee_email": visitor_email,
                "start_time": body.start_time,
                "end_time": body.end_time,
                "meeting_link": meeting_link,
                "event_type_id": getattr(body, "event_type_id", None),
            },
            session_id=body.session_id,
        )
    except Exception:
        logger.exception("Failed to trigger flow for meeting.booked")

    booking_token_val = _sign_booking_token(body.bot_id, str(meeting_id_val), visitor_email) if meeting_id_val else None

    return {
        "success": True,
        "meeting_id": meeting_id_val,
        "booking_token": booking_token_val,
        "meeting_link": meeting_link,
        "formatted_time": formatted_time,
        "summary": summary,
        "start_time": body.start_time,
        "end_time": body.end_time,
        "attendee_name": visitor_name,
        "attendee_email": visitor_email,
        "assigned_to_email": assigned_email,
        "assigned_to_name": assigned_name or assigned_email,
    }


def _sign_booking_token(bot_id: str, meeting_id: str, attendee_email: str, ttl_seconds: int = 86400 * 14) -> Optional[str]:
    """Mint a short-lived HS256 token proving ownership of a specific booking."""
    secret = (FUNCTION_SECRET or "").strip()
    if not (secret and bot_id and meeting_id and attendee_email):
        return None
    now = int(time.time())
    payload = {
        "iss": "chatty-booking",
        "aud": f"chatty-booking:{bot_id}",
        "sub": str(meeting_id),
        "email": attendee_email.strip().lower(),
        "iat": now,
        "exp": now + ttl_seconds,
    }
    return jwt.encode(payload, secret, algorithm="HS256")


def _verify_booking_token(token: str, bot_id: str) -> Optional[dict[str, Any]]:
    """Verify a signed booking ownership token. Returns claims dict or None."""
    secret = (FUNCTION_SECRET or "").strip()
    if not (secret and token and bot_id):
        return None
    try:
        claims = jwt.decode(
            token.strip(),
            secret,
            algorithms=["HS256"],
            audience=f"chatty-booking:{bot_id}",
            issuer="chatty-booking",
            options={"require": ["sub", "email", "iat", "exp", "aud", "iss"]},
        )
        if not claims.get("sub") or not claims.get("email"):
            return None
        return claims
    except Exception:
        return None


async def _verify_booking_mutation_ownership(
    *,
    bot: dict[str, Any],
    bot_id: str,
    meeting: dict[str, Any],
    visitor_email: str,
    session_id: Optional[str],
    t: Optional[str] = None,
    sig: Optional[str] = None,
    booking_token: Optional[str] = None,
    request: Optional[Request] = None,
    action_label: str = "modify",
) -> None:
    """Fail-closed booking ownership verification for reschedule/cancel.

    Never trusts self-asserted `chatty_leads.email` (which an attacker could set via
    `POST /api/widget/contact` in an unrelated session). Authorizes ONLY via:
      (a) `meeting.session_id == verified_ci_session` or exact `meeting.lead_id` created by
          that verified `ci-` session (never by email matching),
      (b) signed HS256 `booking_token` matching `(bot_id, meeting_id, attendee_email)`,
      (c) verified HMAC `chatty_contacts` identity (`external_user_id` set + matching email),
      (d) authenticated dashboard operator JWT with `inbox` permission, or
      (e) validly signed WhatsApp booking link (`wa:` + fresh `t` + valid `sig`).
    """
    eff_booking_token = (
        booking_token
        or (request.headers.get("x-booking-token") if request else None)
        or (request.query_params.get("booking_token") if request else None)
    )
    if eff_booking_token:
        claims = _verify_booking_token(eff_booking_token, bot_id)
        if not claims:
            raise HTTPException(status_code=403, detail=f"Invalid or expired booking token to {action_label} this booking.")
        if (
            str(claims.get("sub")) == str(meeting.get("id"))
            and str(claims.get("email") or "").strip().lower() == visitor_email
        ):
            return
        raise HTTPException(status_code=403, detail="Booking token does not match this booking.")

    # Authenticated dashboard operator JWT
    if request is not None:
        auth_header = request.headers.get("authorization") or ""
        if auth_header.lower().startswith("bearer "):
            try:
                from app.core.deps import verify_supabase_jwt, get_user_by_auth_id
                from app.core.permissions import verify_bot_permission
                jwt_claims = verify_supabase_jwt(auth_header)
                if jwt_claims.get("sub"):
                    op_user = get_user_by_auth_id(jwt_claims["sub"], jwt_claims.get("email"))
                    await verify_bot_permission(bot_id, op_user, "inbox")
                    return
            except HTTPException:
                raise
            except Exception:
                pass

    # Signed WhatsApp booking link (unsigned wa: sessions always fail closed)
    if session_id and session_id.startswith("wa:"):
        if t and sig:
            wa_phone = session_id[3:].strip()
            secret = get_bot_whatsapp_secret(bot)
            if verify_whatsapp_booking_signature(
                bot_id=bot_id,
                phone=wa_phone,
                timestamp=t,
                signature=sig,
                secret=secret,
            ):
                return
        raise HTTPException(status_code=403, detail="Invalid or expired signed booking link.")

    if not session_id or not str(session_id).strip():
        raise HTTPException(
            status_code=403,
            detail=f"For security, a verified session or signed booking link is required to {action_label} this booking.",
        )

    verified_contact_email: Optional[str] = None
    if request is not None:
        # Over HTTP without booking_token/operator JWT/signed wa:, require a credentialed ci- session
        if not session_id.startswith("ci-"):
            raise HTTPException(
                status_code=403,
                detail=f"For security, a verified session or signed booking link is required to {action_label} this booking.",
            )
        from app.services.contact_identity import credential
        clean_bot_id = bot_id.replace("-", "").lower()
        visitor_token = (
            request.headers.get("x-chatty-visitor", "")
            or request.cookies.get("chatty_visitor", "")
            or (request.cookies.get(f"chatty_visitor_{clean_bot_id}", "") if clean_bot_id else "")
        )
        cred_row = await credential(bot_id, visitor_token)
        norm_session = session_id[:-7] if session_id.endswith("-search") else session_id
        if cred_row["session_id"] != norm_session:
            bindings = (
                await run_db(
                    lambda: supabase.table("chatty_visitor_credentials")
                    .select("contact_id")
                    .eq("bot_id", cred_row["bot_id"])
                    .eq("session_id", norm_session)
                    .limit(1)
                    .execute()
                )
            ).data or []
            if not bindings or bindings[0]["contact_id"] != cred_row["contact_id"]:
                raise HTTPException(status_code=403, detail="Conversation credential mismatch")
        if cred_row.get("contact_id"):
            try:
                c_res = await run_db(
                    lambda: supabase.table("chatty_contacts")
                    .select("external_user_id, profile")
                    .eq("bot_id", bot_id)
                    .eq("id", cred_row["contact_id"])
                    .limit(1)
                    .execute()
                )
                if c_res and c_res.data:
                    contact_row = c_res.data[0]
                    # Only trust profile email when backed by HMAC-verified external_user_id
                    if contact_row.get("external_user_id"):
                        prof = contact_row.get("profile") or {}
                        if isinstance(prof, dict) and prof.get("email"):
                            verified_contact_email = str(prof["email"]).strip().lower()
            except Exception:
                pass
        if verified_contact_email and verified_contact_email == visitor_email:
            return

    if meeting.get("session_id") and meeting.get("session_id") == session_id:
        return

    try:
        leads_res = await run_db(
            lambda: supabase.table("chatty_leads")
            .select("id")
            .eq("bot_id", bot_id)
            .eq("session_id", session_id)
            .execute()
        )
        session_leads = leads_res.data or []
        session_lead_ids = {row["id"] for row in session_leads if row.get("id")}

        # Strictly require exact lead_id created in this session (NEVER match self-asserted email!)
        is_authorized = bool(
            meeting.get("lead_id") and meeting.get("lead_id") in session_lead_ids
        )
        if not is_authorized:
            from plugins.agent_tools import _get_booking_otp_state
            otp_state = await _get_booking_otp_state(bot_id, session_id, visitor_email)
            if not (otp_state and otp_state.get("verified")):
                raise HTTPException(
                    status_code=403,
                    detail=f"For security, bookings from previous sessions can only be {action_label}d using the link in your confirmation email.",
                )
    except HTTPException:
        raise
    except Exception:
        logger.exception("Failed session ownership check on %s; failing closed", action_label)
        raise HTTPException(
            status_code=403,
            detail=f"Unable to verify booking ownership to {action_label} this booking.",
        )


async def _lookup_widget_meeting(
    bot_id: str,
    raw_meeting_id: Optional[str],
    attendee_email: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    """Defensively look up a meeting row in chatty_meetings.
    Supports:
    1. Primary key UUID (chatty_meetings.id)
    2. Provider event id (chatty_meetings.provider_event_id, e.g. Google Calendar event ID or Outlook event ID)
    Never falls back to unverified attendee_email lookup.
    Prevents PostgreSQL 22P02 'invalid input syntax for type uuid' errors when the client has a provider event ID.
    """
    _ = attendee_email  # Retained in signature for caller compatibility; never used for lookup
    clean_meeting_id = str(raw_meeting_id or "").strip()
    is_uuid = False
    if clean_meeting_id:
        try:
            import uuid
            uuid.UUID(clean_meeting_id)
            is_uuid = True
        except (ValueError, AttributeError):
            is_uuid = False

    # 1. Primary key UUID lookup
    if is_uuid:
        res = await run_db(
            lambda: supabase.table("chatty_meetings")
            .select("*")
            .eq("id", clean_meeting_id)
            .eq("bot_id", bot_id)
            .execute()
        )
        if res.data:
            return res.data[0]

    # 2. Provider event ID lookup (Google Calendar event ID, Outlook ID, etc.)
    if clean_meeting_id:
        res = await run_db(
            lambda: supabase.table("chatty_meetings")
            .select("*")
            .eq("provider_event_id", clean_meeting_id)
            .eq("bot_id", bot_id)
            .execute()
        )
        if res.data:
            return res.data[0]

    return None


@router.post("/api/widget/booking/reschedule")
async def widget_booking_reschedule(
    body: WidgetBookingRescheduleRequest,
    request: Request = None,
):
    """Direct meeting reschedule from the widget's interactive calendar UI.
    Validates attendee ownership/session, verifies slot schedule and availability,
    updates Google/Outlook calendar events, updates chatty_meetings, and sends
    updated notifications."""
    res = await run_db(lambda: supabase.table("chatty_bots").select("*").eq("id", body.bot_id).execute())
    if not res.data:
        raise HTTPException(status_code=404, detail="Bot not found")
    bot = res.data[0]

    if not bot.get("calendar_scheduling_enabled"):
        raise HTTPException(status_code=400, detail="Scheduling is disabled for this assistant.")

    # 1. Origin verification and rate limiting (per bot + IP, when called via HTTP)
    visitor_email = (body.attendee_email or "").strip().lower()
    if request:
        ip = _client_ip(request)
        await _widget_rate_limit_or_429(bot, body.bot_id, ip, request.headers.get("x-widget-token"))

        # Dedicated rate limit per IP: max 5 reschedules per 5 minutes
        if await _rate_limited_async(f"booking_resched:{body.bot_id}:{ip}", limit=5, window=300):
            raise HTTPException(status_code=429, detail="Too many reschedule attempts. Please wait a few minutes before trying again.")

    # Dedicated rate limit per email: max 5 reschedules per 5 minutes
    if visitor_email and await _rate_limited_async(f"booking_resched_email:{body.bot_id}:{visitor_email}", limit=5, window=300):
        raise HTTPException(status_code=429, detail="Too many reschedule attempts for this email address. Please wait a few minutes.")

    # 2. Meeting lookup and status verification (defensive UUID / provider_event_id / attendee fallback)
    meeting = await _lookup_widget_meeting(body.bot_id, body.meeting_id, visitor_email)
    if not meeting:
        raise HTTPException(status_code=404, detail="Meeting not found.")

    if meeting.get("status") == "cancelled":
        raise HTTPException(status_code=400, detail="This meeting has already been cancelled. Please book a new meeting instead.")

    if meeting.get("attendee_email", "").strip().lower() != visitor_email:
        raise HTTPException(status_code=403, detail="The email address provided does not match this booking.")

    # 3. Fail-closed Session / Booking-Token Ownership Verification (always enforced)
    await _verify_booking_mutation_ownership(
        bot=bot,
        bot_id=body.bot_id,
        meeting=meeting,
        visitor_email=visitor_email,
        session_id=body.session_id,
        t=body.t,
        sig=body.sig,
        request=request,
        action_label="reschedule",
    )

    # 4. Slot Timing & Integrity Validation
    try:
        dt_start = datetime.fromisoformat(body.new_start_time.replace("Z", "+00:00"))
        dt_end = datetime.fromisoformat(body.new_end_time.replace("Z", "+00:00"))
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid start or end time format. Expected ISO-8601 timestamps.")

    if dt_end <= dt_start:
        raise HTTPException(status_code=400, detail="Invalid meeting slot: end time must be after start time.")

    now_utc = datetime.now(timezone.utc)
    if dt_start.tzinfo is None:
        dt_start = dt_start.replace(tzinfo=timezone.utc)
    if dt_end.tzinfo is None:
        dt_end = dt_end.replace(tzinfo=timezone.utc)

    if dt_start < (now_utc - timedelta(minutes=5)):
        raise HTTPException(status_code=400, detail="Cannot reschedule to a past time. Please select an upcoming slot.")

    if dt_start > (now_utc + timedelta(days=90)):
        raise HTTPException(status_code=400, detail="Cannot schedule meetings more than 90 days in advance.")

    duration_mins = (dt_end - dt_start).total_seconds() / 60
    if duration_mins < 10 or duration_mins > 240:
        raise HTTPException(status_code=400, detail="Invalid meeting duration.")

    # 5. Resolve bot owner & host user
    owner_res = await run_db(lambda: supabase.table("users").select("*").eq("auth_user_id", bot.get("user_id")).execute())
    if not owner_res.data:
        raise HTTPException(status_code=404, detail="Bot owner not found")
    owner_user = owner_res.data[0]

    from plugins.agent_tools import _resolve_meeting_host, reschedule_meeting_core, _format_invitation_time
    from plugins import availability_engine as avail

    host_user = await _resolve_meeting_host(supabase, meeting, owner_user)
    owner_tz_str = avail.resolve_owner_timezone(bot, host_user)
    visitor_tz_str = body.visitor_timezone or meeting.get("timezone") or owner_tz_str

    slot_start_utc = dt_start.astimezone(timezone.utc)
    slot_end_utc = dt_end.astimezone(timezone.utc)

    # 6. Industrial-standard cross-timezone business schedule validation
    bh_start = int(bot.get("business_hours_start") if bot.get("business_hours_start") is not None else 9)
    bh_end = int(bot.get("business_hours_end") if bot.get("business_hours_end") is not None else 17)
    work_days = await avail.get_effective_working_days(supabase, body.bot_id, bot)
    adv_hours = int(bot.get("advance_notice_hours") or 0)

    sched_err = avail.validate_slot_against_business_schedule(
        slot_start_utc=slot_start_utc,
        slot_end_utc=slot_end_utc,
        owner_tz_str=owner_tz_str,
        business_hours_start=bh_start,
        business_hours_end=bh_end,
        working_days=work_days,
        advance_notice_hours=adv_hours,
        visitor_tz_str=visitor_tz_str,
    )
    if sched_err:
        raise HTTPException(status_code=400, detail=sched_err)

    # 7. Availability conflict check
    buffer_minutes = int(bot.get("buffer_minutes") or 0)
    use_ms = (bot.get("meeting_provider") or "google_meet") == "teams"
    try:
        available = await avail.is_slot_available(
            supabase, host_user, bot=bot, use_ms_calendar=use_ms,
            start_utc=slot_start_utc, end_utc=slot_end_utc,
            buffer_minutes=buffer_minutes,
        )
    except Exception:
        logger.exception("Reschedule availability check failed; falling open")
        available = True

    if not available:
        raise HTTPException(status_code=400, detail="That new time slot is no longer available. Please choose another time.")

    # 8. Execute reschedule core
    core_res = await reschedule_meeting_core(
        meeting, slot_start_utc, slot_end_utc, bot, body.bot_id, host_user, supabase,
        performed_by="visitor_widget",
    )
    if "error" in core_res:
        raise HTTPException(status_code=400, detail=core_res["error"])

    formatted_time = _format_invitation_time(body.new_start_time, visitor_tz_str)
    meeting_link = meeting.get("meeting_link") or "https://meet.google.com/"

    # 9. Record confirmation message in chatty_conversations
    assigned_email = meeting.get("assigned_to_email") or host_user.get("email")
    assigned_name = meeting.get("assigned_to_name")
    if not assigned_name and assigned_email:
        try:
            tm_res = await run_db(lambda: supabase.table("chatty_team_members").select("name").eq("bot_id", body.bot_id).ilike("email", assigned_email).limit(1).execute())
            if tm_res and isinstance(tm_res.data, list) and len(tm_res.data) > 0 and isinstance(tm_res.data[0], dict):
                raw_n = tm_res.data[0].get("name")
                if isinstance(raw_n, str) and raw_n.strip():
                    assigned_name = raw_n.strip()
            if not assigned_name and host_user:
                u_name = host_user.get("name") or host_user.get("full_name")
                if isinstance(u_name, str) and u_name.strip():
                    assigned_name = u_name.strip()
        except Exception:
            pass
    resched_summary = meeting.get("title") or f"Demo Meeting with {meeting.get('attendee_name') or 'Guest'}"
    if body.session_id:
        try:
            resched_meta = json.dumps({
                "id": meeting["id"],
                "formatted_time": formatted_time,
                "meeting_link": meeting_link,
                "summary": resched_summary,
                "start_time": body.new_start_time,
                "end_time": body.new_end_time,
                "attendee_name": meeting.get("attendee_name") or "Guest",
                "attendee_email": visitor_email,
                "assigned_to_email": assigned_email,
            })
            confirmation_msg = (
                f"Your meeting has been rescheduled to {formatted_time}.\n\n"
                f"Meeting Link: {meeting_link}\n\n"
                f"A calendar invitation update has been sent to {visitor_email}. [BOOKING_CONFIRMED:{resched_meta}]"
            )
            await run_db(lambda: supabase.table("chatty_conversations").insert({
                "bot_id": body.bot_id,
                "session_id": body.session_id,
                "role": "assistant",
                "content": confirmation_msg,
                "created_at": datetime.now(timezone.utc).isoformat(),
            }).execute())
        except Exception:
            logger.exception("Failed to record reschedule in chatty_conversations")

    # Dispatch booking reschedule notice to WhatsApp or Omnichannel (Telegram, SMS, Messenger, Instagram, TikTok)
    if body.session_id:
        if body.session_id.startswith("wa:"):
            wa_phone = body.session_id[3:].strip()
            secret = get_bot_whatsapp_secret(bot)
            sig_valid = False
            if body.t and body.sig:
                sig_valid = verify_whatsapp_booking_signature(
                    bot_id=body.bot_id,
                    phone=wa_phone,
                    timestamp=body.t,
                    signature=body.sig,
                    secret=secret,
                )
            else:
                logger.warning("Rejected unsigned WhatsApp booking reschedule notification (missing t/sig)")

            if sig_valid:
                try:
                    await dispatch_whatsapp_booking_rescheduled(
                        bot=bot,
                        phone=wa_phone,
                        formatted_time=formatted_time,
                        meeting_link=meeting_link,
                        attendee_email=visitor_email,
                        attendee_name=meeting.get("attendee_name") or "Guest",
                    )
                    logger.info("WhatsApp booking reschedule notice sent")
                except Exception:
                    logger.exception("Failed to dispatch WhatsApp booking reschedule notice")
        elif body.session_id.startswith(("tg:", "sms:", "fb:", "ig:", "tt:")):
            try:
                from app.services.omnichannel.booking_bridge import dispatch_channel_booking_notification
                await dispatch_channel_booking_notification(
                    bot=bot,
                    session_id=body.session_id,
                    event_type="rescheduled",
                    formatted_time=formatted_time,
                    meeting_link=meeting_link,
                    attendee_email=visitor_email,
                    attendee_name=meeting.get("attendee_name") or "Guest",
                )
            except Exception:
                safe_session_id = str(body.session_id).replace("\r", "").replace("\n", "")[:80]
                logger.exception("Failed to dispatch omnichannel booking reschedule for session %s", safe_session_id)

    return {
        "success": True,
        "meeting_id": meeting["id"],
        "meeting_link": meeting_link,
        "formatted_time": formatted_time,
        "summary": resched_summary,
        "start_time": body.new_start_time,
        "end_time": body.new_end_time,
        "attendee_name": meeting.get("attendee_name") or "Guest",
        "attendee_email": visitor_email,
        "assigned_to_email": assigned_email,
        "assigned_to_name": assigned_name or assigned_email,
    }


@router.post("/api/widget/booking/cancel")
async def widget_booking_cancel(
    body: WidgetBookingCancelRequest,
    request: Request = None,
):
    """Direct meeting cancellation from the widget UI.
    Validates attendee ownership/session, deletes calendar provider event,
    updates chatty_meetings row to 'cancelled', and emails confirmations."""
    res = await run_db(lambda: supabase.table("chatty_bots").select("*").eq("id", body.bot_id).execute())
    if not res.data:
        raise HTTPException(status_code=404, detail="Bot not found")
    bot = res.data[0]

    visitor_email = (body.attendee_email or "").strip().lower()
    if request:
        ip = _client_ip(request)
        await _widget_rate_limit_or_429(bot, body.bot_id, ip, request.headers.get("x-widget-token"))

        if await _rate_limited_async(f"booking_cancel:{body.bot_id}:{ip}", limit=5, window=300):
            raise HTTPException(status_code=429, detail="Too many cancellation attempts. Please wait a few minutes.")

    # Meeting lookup (defensive UUID / provider_event_id / attendee fallback)
    meeting = await _lookup_widget_meeting(body.bot_id, body.meeting_id, visitor_email)
    if not meeting:
        raise HTTPException(status_code=404, detail="Meeting not found.")

    if meeting.get("status") == "cancelled":
        return {"success": True, "meeting_id": meeting.get("id") or body.meeting_id, "status": "cancelled", "message": "Meeting is already cancelled."}

    if meeting.get("attendee_email", "").strip().lower() != visitor_email:
        raise HTTPException(status_code=403, detail="The email address provided does not match this booking.")

    # Fail-closed Session / Booking-Token Ownership Verification (always enforced)
    await _verify_booking_mutation_ownership(
        bot=bot,
        bot_id=body.bot_id,
        meeting=meeting,
        visitor_email=visitor_email,
        session_id=body.session_id,
        t=body.t,
        sig=body.sig,
        request=request,
        action_label="cancel",
    )

    owner_res = await run_db(lambda: supabase.table("users").select("*").eq("auth_user_id", bot.get("user_id")).execute())
    if not owner_res.data:
        raise HTTPException(status_code=404, detail="Bot owner not found")
    owner_user = owner_res.data[0]

    from plugins.agent_tools import cancel_meeting_core, _format_invitation_time
    cancel_res = await cancel_meeting_core(
        meeting, bot, body.bot_id, owner_user, supabase, performed_by="visitor_widget",
    )
    if "error" in cancel_res:
        raise HTTPException(status_code=400, detail=cancel_res["error"])

    formatted_time = _format_invitation_time(meeting.get("start_time", ""), meeting.get("timezone"))

    if body.session_id:
        try:
            cancellation_msg = f"Your appointment originally scheduled for {formatted_time} has been cancelled."
            await run_db(lambda: supabase.table("chatty_conversations").insert({
                "bot_id": body.bot_id,
                "session_id": body.session_id,
                "role": "assistant",
                "content": cancellation_msg,
                "created_at": datetime.now(timezone.utc).isoformat(),
            }).execute())
        except Exception:
            logger.exception("Failed to record cancellation in chatty_conversations")

    # Dispatch booking cancellation notice to WhatsApp or Omnichannel (Telegram, SMS, Messenger, Instagram, TikTok)
    if body.session_id:
        if body.session_id.startswith("wa:"):
            wa_phone = body.session_id[3:].strip()
            secret = get_bot_whatsapp_secret(bot)
            sig_valid = False
            if body.t and body.sig:
                sig_valid = verify_whatsapp_booking_signature(
                    bot_id=body.bot_id,
                    phone=wa_phone,
                    timestamp=body.t,
                    signature=body.sig,
                    secret=secret,
                )
            else:
                logger.warning("Rejected unsigned WhatsApp booking cancellation notification (missing t/sig)")

            if sig_valid:
                try:
                    await dispatch_whatsapp_booking_cancelled(
                        bot=bot,
                        phone=wa_phone,
                        formatted_time=formatted_time,
                        attendee_name=meeting.get("attendee_name") or "Guest",
                        reason=body.reason,
                    )
                    logger.info("WhatsApp booking cancellation notice sent")
                except Exception:
                    logger.exception("Failed to dispatch WhatsApp booking cancellation notice")
        elif body.session_id.startswith(("tg:", "sms:", "fb:", "ig:", "tt:")):
            try:
                from app.services.omnichannel.booking_bridge import dispatch_channel_booking_notification
                await dispatch_channel_booking_notification(
                    bot=bot,
                    session_id=body.session_id,
                    event_type="cancelled",
                    formatted_time=formatted_time,
                    attendee_name=meeting.get("attendee_name") or "Guest",
                    reason=body.reason,
                )
            except Exception:
                safe_session_id = str(body.session_id).replace("\r", "").replace("\n", "")[:80]
                logger.exception("Failed to dispatch omnichannel booking cancellation for session %s", safe_session_id)

    return {
        "success": True,
        "meeting_id": meeting.get("id") or body.meeting_id,
        "status": "cancelled",
        "message": "Meeting has been cancelled.",
    }


async def _format_meeting_obj(m: dict[str, Any], bot_id: str) -> dict[str, Any]:
    from plugins.agent_tools import _format_invitation_time
    raw_email = m.get("assigned_to_email")
    assigned_email = raw_email.strip().lower() if isinstance(raw_email, str) else None
    coordinator_name = assigned_email
    if assigned_email:
        try:
            tm_res = await run_db(lambda: supabase.table("chatty_team_members").select("name").eq("bot_id", bot_id).ilike("email", assigned_email).limit(1).execute())
            if tm_res and isinstance(tm_res.data, list) and len(tm_res.data) > 0 and isinstance(tm_res.data[0], dict):
                raw_n = tm_res.data[0].get("name")
                if isinstance(raw_n, str) and raw_n.strip():
                    coordinator_name = raw_n.strip()
            else:
                u_res = await run_db(lambda: supabase.table("users").select("name, full_name").ilike("email", assigned_email).limit(1).execute())
                if u_res and isinstance(u_res.data, list) and len(u_res.data) > 0 and isinstance(u_res.data[0], dict):
                    raw_un = u_res.data[0].get("name") or u_res.data[0].get("full_name")
                    if isinstance(raw_un, str) and raw_un.strip():
                        coordinator_name = raw_un.strip()
        except Exception:
            pass

    return {
        "id": m["id"],
        "formatted_time": _format_invitation_time(m["start_time"], m.get("timezone")),
        "summary": m.get("title") or f"Demo Meeting with {m.get('attendee_name') or 'Guest'}",
        "start_time": m["start_time"],
        "end_time": m["end_time"],
        "attendee_name": m.get("attendee_name") or "Guest",
        "attendee_email": m["attendee_email"],
        "meeting_link": m.get("meeting_link") or "https://meet.google.com/",
        "assigned_to_email": assigned_email,
        "assigned_to_name": coordinator_name or assigned_email,
    }


@router.get("/api/widget/booking/active")
async def widget_booking_active(
    bot_id: str,
    session_id: Optional[str] = None,
    email: Optional[str] = None,
    booking_token: Optional[str] = None,
    t: Optional[str] = None,
    sig: Optional[str] = None,
    request: Request = None,
):
    """Retrieve any currently scheduled upcoming meeting for a verified session or signed booking token.

    Security invariant: NEVER disclose private meeting links (Google Meet / Zoom / Teams)
    or booking details based solely on an unverified email address or uncredentialed session.
    """
    now_iso = datetime.now(timezone.utc).isoformat()
    clean_email = (email or "").strip().lower()
    eff_booking_token = (
        booking_token
        or (request.headers.get("x-booking-token") if request else None)
    )

    # 1. Signed booking token path (stateless cryptographic proof of booking ownership)
    if eff_booking_token:
        claims = _verify_booking_token(eff_booking_token, bot_id)
        if not claims:
            raise HTTPException(status_code=401, detail="Invalid or expired booking token.")
        token_meeting_id = str(claims.get("sub") or "").strip()
        token_email = str(claims.get("email") or "").strip().lower()
        if clean_email and clean_email != token_email:
            raise HTTPException(status_code=403, detail="Email does not match booking token.")
        res = await run_db(
            lambda: supabase.table("chatty_meetings")
            .select("id, bot_id, attendee_name, attendee_email, start_time, end_time, title, status, meeting_link, assigned_to_email, timezone")
            .eq("bot_id", bot_id)
            .eq("id", token_meeting_id)
            .eq("attendee_email", token_email)
            .eq("status", "scheduled")
            .gte("end_time", now_iso)
            .limit(1)
            .execute()
        )
        if res.data:
            return {
                "success": True,
                "has_active": True,
                "meeting": await _format_meeting_obj(res.data[0], bot_id),
            }
        return {"success": False, "has_active": False, "meeting": None}

    # 2. Verify caller authorization when invoked over HTTP
    verified_contact_email: Optional[str] = None
    if request is not None:
        is_dashboard_operator = False
        auth_header = request.headers.get("authorization") or ""
        if auth_header.lower().startswith("bearer "):
            try:
                from app.core.deps import verify_supabase_jwt, get_user_by_auth_id
                from app.core.permissions import verify_bot_permission
                jwt_claims = verify_supabase_jwt(auth_header)
                if jwt_claims.get("sub"):
                    op_user = get_user_by_auth_id(jwt_claims["sub"], jwt_claims.get("email"))
                    await verify_bot_permission(bot_id, op_user, "inbox")
                    is_dashboard_operator = True
            except HTTPException:
                raise
            except Exception:
                is_dashboard_operator = False

        if not is_dashboard_operator:
            if session_id and session_id.startswith("ci-"):
                from app.services.contact_identity import credential
                clean_bot_id = bot_id.replace("-", "").lower()
                visitor_token = (
                    request.headers.get("x-chatty-visitor", "")
                    or request.cookies.get("chatty_visitor", "")
                    or (request.cookies.get(f"chatty_visitor_{clean_bot_id}", "") if clean_bot_id else "")
                )
                cred_row = await credential(bot_id, visitor_token)
                norm_session = session_id[:-7] if session_id.endswith("-search") else session_id
                if cred_row["session_id"] != norm_session:
                    bindings = (
                        await run_db(
                            lambda: supabase.table("chatty_visitor_credentials")
                            .select("contact_id")
                            .eq("bot_id", cred_row["bot_id"])
                            .eq("session_id", norm_session)
                            .limit(1)
                            .execute()
                        )
                    ).data or []
                    if not bindings or bindings[0]["contact_id"] != cred_row["contact_id"]:
                        raise HTTPException(status_code=403, detail="Conversation credential mismatch")
                if cred_row.get("contact_id"):
                    try:
                        c_res = await run_db(
                            lambda: supabase.table("chatty_contacts")
                            .select("external_user_id, profile")
                            .eq("bot_id", bot_id)
                            .eq("id", cred_row["contact_id"])
                            .limit(1)
                            .execute()
                        )
                        if c_res and c_res.data:
                            contact_row = c_res.data[0]
                            # Only trust email when backed by HMAC-verified contact identity
                            if contact_row.get("external_user_id"):
                                prof = contact_row.get("profile") or {}
                                if isinstance(prof, dict) and prof.get("email"):
                                    verified_contact_email = str(prof["email"]).strip().lower()
                    except Exception:
                        pass
            elif session_id and session_id.startswith("wa:") and t and sig:
                bot_res = await run_db(lambda: supabase.table("chatty_bots").select("*").eq("id", bot_id).limit(1).execute())
                bot_row = bot_res.data[0] if (bot_res and bot_res.data) else None
                wa_secret = get_bot_whatsapp_secret(bot_row) if bot_row else ""
                if not bot_row or not verify_whatsapp_booking_signature(
                    bot_id=bot_id,
                    phone=session_id[3:].strip(),
                    timestamp=t,
                    signature=sig,
                    secret=wa_secret,
                ):
                    raise HTTPException(status_code=401, detail="Invalid or expired signed booking link.")
            else:
                raise HTTPException(
                    status_code=401,
                    detail="Authentication required: provide a valid credentialed visitor session or signed booking token.",
                )

    # 3. Never allow bare unverified email lookup (even on direct calls without session_id)
    if not session_id or not str(session_id).strip():
        raise HTTPException(
            status_code=401,
            detail="Authentication required: provide a valid credentialed visitor session or signed booking token.",
        )

    # 4. Session-scoped lookup (exact session lead_id / HMAC-verified contact email / session booking marker)
    # NEVER query meetings by self-asserted chatty_leads.email!
    try:
        leads_res = await run_db(
            lambda: supabase.table("chatty_leads")
            .select("id")
            .eq("bot_id", bot_id)
            .eq("session_id", session_id)
            .execute()
        )
        lead_ids = [r["id"] for r in (leads_res.data or []) if r.get("id")]

        if clean_email and verified_contact_email and clean_email != verified_contact_email:
            raise HTTPException(
                status_code=403,
                detail="The email address provided does not match this verified session.",
            )

        m = None
        if lead_ids:
            res = await run_db(
                lambda: supabase.table("chatty_meetings")
                .select("id, bot_id, attendee_name, attendee_email, start_time, end_time, title, status, meeting_link, assigned_to_email, timezone")
                .eq("bot_id", bot_id)
                .eq("status", "scheduled")
                .gte("end_time", now_iso)
                .in_("lead_id", lead_ids)
                .order("start_time", desc=False)
                .limit(1)
                .execute()
            )
            if res.data:
                candidate = res.data[0]
                cand_email = str(candidate.get("attendee_email") or "").strip().lower()
                if not clean_email or cand_email == clean_email:
                    m = candidate

        # HMAC-verified contact email lookup (never self-asserted chatty_leads.email)
        if not m and verified_contact_email:
            res = await run_db(
                lambda: supabase.table("chatty_meetings")
                .select("id, bot_id, attendee_name, attendee_email, start_time, end_time, title, status, meeting_link, assigned_to_email, timezone")
                .eq("bot_id", bot_id)
                .eq("status", "scheduled")
                .gte("end_time", now_iso)
                .eq("attendee_email", verified_contact_email)
                .order("start_time", desc=False)
                .limit(1)
                .execute()
            )
            if res.data:
                m = res.data[0]

        # Fallback: inspect chatty_conversations for BOOKING_CONFIRMED marker within this verified session
        if not m:
            conv_res = await run_db(
                lambda: supabase.table("chatty_conversations")
                .select("content")
                .eq("bot_id", bot_id)
                .eq("session_id", session_id)
                .eq("role", "assistant")
                .ilike("content", "%BOOKING_CONFIRMED:%")
                .order("created_at", desc=True)
                .limit(1)
                .execute()
            )
            if conv_res.data and conv_res.data[0].get("content"):
                raw_content = conv_res.data[0]["content"]
                match = re.search(r"\[BOOKING_CONFIRMED:(\{.*?\})\]", raw_content)
                if match:
                    try:
                        meta = json.loads(match.group(1))
                        mid = meta.get("id")
                        if mid:
                            meet_res = await run_db(
                                lambda: supabase.table("chatty_meetings")
                                .select("id, bot_id, attendee_name, attendee_email, start_time, end_time, title, status, meeting_link, assigned_to_email, timezone")
                                .eq("bot_id", bot_id)
                                .eq("id", mid)
                                .eq("status", "scheduled")
                                .gte("end_time", now_iso)
                                .limit(1)
                                .execute()
                            )
                            if meet_res.data:
                                candidate = meet_res.data[0]
                                cand_email = str(candidate.get("attendee_email") or "").strip().lower()
                                if not clean_email or cand_email == clean_email:
                                    m = candidate
                    except Exception:
                        pass

        if m:
            return {
                "success": True,
                "has_active": True,
                "meeting": await _format_meeting_obj(m, bot_id),
            }
    except HTTPException:
        raise
    except Exception:
        logger.exception("Failed looking up active meeting by session")

    return {"success": False, "has_active": False, "meeting": None}
