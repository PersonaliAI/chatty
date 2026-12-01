"""Bot management endpoints: shared-bot listing, logo/avatar upload, AI business
generation, BYOK config, dashboard webhook management, and capability
discovery (/api/bots/*, /api/bot/*, /api/generate-business, /api/capabilities)."""

from __future__ import annotations

import asyncio
import logging
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from fastapi import APIRouter, Body, Depends, File, Form, HTTPException, Query, UploadFile
from app.core.clients import supabase
from app.core.config import MODEL_NAME
from app.core.db import run_db
from app.core.deps import require_user, require_active_user
from app.core.permissions import get_bot_role_and_permissions, verify_bot_permission
from app.core.ssrf import UnsafeURLError, assert_safe_url_async
from app.services.campaign_schedule import next_campaign_run_at
from app.services.campaign_dispatch import build_campaign_dispatch_plan
from app.services.campaign_audience import load_consented_lead_recipients
from app.services.campaign_analytics import aggregate_campaign_deliveries, aggregate_campaign_events
from app.core.uploads import read_upload_capped
from app.schemas.bots import (
    BYOKUpdate,
    DashboardWebhookCreateRequest,
    GenerateBusinessRequest,
)
from app.schemas.bots_api import CampaignCreateRequest, CampaignSuggestRequest, CampaignUpdateRequest, _parse_campaign_datetime
from plugins import ai_client
from plugins import llm_providers
from plugins import notifications as notify
from plugins.widget_brain import GEMINI_FALLBACK_MODELS
try:
    from postgrest.exceptions import APIError as PostgrestAPIError
except ImportError:  # pragma: no cover - dependency is present in production
    PostgrestAPIError = Exception  # type: ignore[misc,assignment]

import json

logger = logging.getLogger("chatty")

router = APIRouter()


def _campaign_row(body: CampaignCreateRequest) -> dict[str, Any]:
    """Map the dashboard/API model to the canonical campaign table columns."""
    return {
        "name": body.name,
        "type": body.campaign_type,
        "message": body.message_content,
        "url_patterns": body.url_patterns,
        "trigger_type": body.trigger_type,
        "trigger_value": body.trigger_value,
        "target_devices": body.target_devices,
        "start_date": body.start_date,
        "end_date": body.end_date,
        "is_active": body.is_active,
        "audience_rules": body.audience_rules,
        "channels": body.channels,
        "sequence_steps": body.sequence_steps,
        "safety_config": body.safety_config or {"frequency_cap_hours": 24, "require_consent": True},
        "schedule_config": body.schedule_config or {"cadence": "once", "timezone": "UTC"},
    }


@router.get("/api/bots/{bot_id}/campaigns")
async def list_dashboard_campaigns(bot_id: str, user: dict[str, Any] = Depends(require_user)):
    """List persisted campaigns for the dashboard (not browser localStorage)."""
    await verify_bot_permission(bot_id, user, "settings")
    result = await run_db(lambda: supabase.table("chatty_campaigns").select("*").eq(
        "bot_id", bot_id).order("created_at", desc=True).execute())
    return result.data or []


@router.post("/api/bots/{bot_id}/campaigns", status_code=201)
async def create_dashboard_campaign(
    bot_id: str,
    body: CampaignCreateRequest,
    user: dict[str, Any] = Depends(require_active_user),
):
    await verify_bot_permission(bot_id, user, "settings")
    result = await run_db(lambda: supabase.table("chatty_campaigns").insert({
        "bot_id": bot_id, **_campaign_row(body)
    }).execute())
    if not result.data:
        raise HTTPException(status_code=500, detail="Failed to create campaign")
    return result.data[0]


@router.post("/api/bots/{bot_id}/campaigns/suggest")
async def suggest_dashboard_campaign(
    bot_id: str,
    body: CampaignSuggestRequest,
    user: dict[str, Any] = Depends(require_active_user),
):
    """Generate a validated campaign draft; saving remains an explicit action."""
    await verify_bot_permission(bot_id, user, "settings")
    prompt = (
        "Design one high-converting website campaign for an AI support widget. "
        "Return ONLY JSON with keys name, campaign_type, message_content, trigger_type, "
        "trigger_value, url_patterns, sequence_steps. campaign_type must be chat_bubble, popup_modal, "
        "top_banner, or slide_in. trigger_type must be time_on_page, scroll_percentage, "
        "exit_intent, or url_match. Keep the message under 180 characters.\n"
        f"Business goal: {body.goal}\nAudience: {body.audience or 'website visitors'}"
    )
    try:
        response = await ai_client.chat(
            model=ai_client.resolve_gemini_model(MODEL_NAME),
            messages=[{"role": "user", "content": prompt}],
            fallback_models=[ai_client.resolve_gemini_model(m) for m in GEMINI_FALLBACK_MODELS],
            temperature=0.4,
            max_tokens=512,
            bot_id=bot_id,
            call_type="campaign_suggest",
        )
        raw = (response.choices[0].message.content or "").strip()
        if raw.startswith("```"):
            raw = raw.split("```", 2)[1].strip()
            raw = raw[4:].strip() if raw.lower().startswith("json") else raw
        data = json.loads(raw)
        trigger_type = str(data.get("trigger_type") or "time_on_page")
        campaign_type = str(data.get("campaign_type") or "chat_bubble")
        raw_steps = data.get("sequence_steps") if isinstance(data.get("sequence_steps"), list) else []
        # Reuse the public campaign contract for AI output. This keeps a draft
        # saveable even when a provider returns duplicate channels, string
        # delays, or an otherwise slightly malformed JSON shape.
        draft = CampaignCreateRequest(
            name=str(data.get("name") or "AI campaign")[:255],
            campaign_type=campaign_type,
            message_content=str(data.get("message_content") or "How can we help?")[:180],
            trigger_type=trigger_type,
            trigger_value=max(0, min(int(data.get("trigger_value") or 5), 86_400)),
            url_patterns=data.get("url_patterns") if isinstance(data.get("url_patterns"), list) else ["*"],
            sequence_steps=raw_steps,
        )
        return {
            "name": draft.name,
            "campaign_type": draft.campaign_type,
            "message_content": draft.message_content,
            "trigger_type": draft.trigger_type,
            "trigger_value": draft.trigger_value,
            "url_patterns": draft.url_patterns,
            "channels": draft.channels,
            "sequence_steps": draft.sequence_steps,
        }
    except Exception as exc:
        logger.exception("campaign suggestion failed: %s", exc)
        raise HTTPException(status_code=502, detail="Could not generate campaign suggestion") from exc


@router.post("/api/bots/{bot_id}/campaigns/audience-suggest")
async def suggest_campaign_audience(
    bot_id: str,
    body: CampaignSuggestRequest,
    user: dict[str, Any] = Depends(require_active_user),
):
    """Generate a conservative, explainable audience rule draft."""
    await verify_bot_permission(bot_id, user, "settings")
    prompt = (
        "Design one safe audience segment for a website campaign. Return ONLY JSON "
        "with keys segment, min_intent_score, returning_only, rationale. segment must "
        "be all, returning, or high_intent; min_intent_score must be 0-100; rationale "
        "must be under 240 characters.\n"
        f"Goal: {body.goal}\nCurrent audience context: {body.audience or 'all visitors'}"
    )
    try:
        response = await ai_client.chat(
            model=ai_client.resolve_gemini_model(MODEL_NAME),
            messages=[{"role": "user", "content": prompt}],
            fallback_models=[ai_client.resolve_gemini_model(m) for m in GEMINI_FALLBACK_MODELS],
            temperature=0.2,
            max_tokens=256,
            bot_id=bot_id,
            call_type="campaign_audience_suggest",
        )
        raw = (response.choices[0].message.content or "").strip()
        if raw.startswith("```"):
            raw = raw.split("```", 2)[1].strip()
            raw = raw[4:].strip() if raw.lower().startswith("json") else raw
        data = json.loads(raw)
        segment = str(data.get("segment") or "all").lower()
        if segment not in {"all", "returning", "high_intent"}:
            segment = "all"
        score = max(0, min(int(data.get("min_intent_score") or 0), 100))
        return {
            "audience_rules": {
                "segment": segment,
                "min_intent_score": score,
                "returning_only": bool(data.get("returning_only", segment == "returning")),
            },
            "rationale": str(data.get("rationale") or "Targets visitors most likely to engage.")[:240],
        }
    except Exception as exc:
        logger.exception("campaign audience suggestion failed: %s", exc)
        raise HTTPException(status_code=502, detail="Could not generate audience suggestion") from exc


@router.get("/api/bots/{bot_id}/campaigns/{campaign_id}/analytics")
async def campaign_analytics(bot_id: str, campaign_id: str, user: dict[str, Any] = Depends(require_user)):
    """Return recomputable campaign telemetry and conversion rates."""
    await verify_bot_permission(bot_id, user, "settings")
    campaign = await run_db(lambda: supabase.table("chatty_campaigns").select("id, name").eq(
        "id", campaign_id).eq("bot_id", bot_id).maybe_single().execute())
    if not campaign.data:
        raise HTTPException(status_code=404, detail="Campaign not found")
    events = await run_db(lambda: supabase.table("chatty_campaign_events").select(
        "event_type, metadata, created_at"
    ).eq("campaign_id", campaign_id).order("created_at", desc=True).limit(10000).execute())
    counts = aggregate_campaign_events(events.data or [])
    # Delivery analytics roll out independently from the existing telemetry
    # table; keep campaign analytics readable during a staged migration.
    try:
        deliveries = await run_db(lambda: supabase.table("chatty_campaign_deliveries").select(
            "status, channel, error, updated_at"
        ).eq("campaign_id", campaign_id).order("updated_at", desc=True).limit(10000).execute())
        counts.update(aggregate_campaign_deliveries(deliveries.data or []))
    except Exception as exc:
        logger.warning("campaign delivery ledger unavailable: %s", exc)
        counts.update(aggregate_campaign_deliveries([]))
    return {
        "campaign_id": campaign_id,
        "name": campaign.data.get("name"),
        **counts,
    }


@router.get("/api/bots/{bot_id}/campaigns/{campaign_id}/schedule-preview")
async def campaign_schedule_preview(bot_id: str, campaign_id: str, user: dict[str, Any] = Depends(require_user)):
    """Return the next deterministic cadence occurrence for operators/workers."""
    await verify_bot_permission(bot_id, user, "settings")
    campaign = await run_db(lambda: supabase.table("chatty_campaigns").select(
        "id, name, is_active, start_date, end_date, created_at, schedule_config"
    ).eq("id", campaign_id).eq("bot_id", bot_id).maybe_single().execute())
    if not campaign.data:
        raise HTTPException(status_code=404, detail="Campaign not found")
    next_run = next_campaign_run_at(campaign.data) if campaign.data.get("is_active") is not False else None
    return {
        "campaign_id": campaign_id,
        "name": campaign.data.get("name"),
        "is_active": campaign.data.get("is_active") is not False,
        "schedule_config": campaign.data.get("schedule_config") or {},
        "next_run_at": next_run.isoformat() if next_run else None,
    }


@router.get("/api/bots/{bot_id}/campaigns/{campaign_id}/deliveries")
async def campaign_delivery_history(
    bot_id: str,
    campaign_id: str,
    limit: int = Query(100, ge=1, le=200),
    user: dict[str, Any] = Depends(require_user),
    status: str | None = Query(None, pattern="^(queued|sent|failed|suppressed)$"),
):
    """Return sanitized provider delivery attempts for operator troubleshooting."""
    await verify_bot_permission(bot_id, user, "settings")
    campaign = await run_db(lambda: supabase.table("chatty_campaigns").select("id").eq(
        "id", campaign_id).eq("bot_id", bot_id).maybe_single().execute())
    if not campaign.data:
        raise HTTPException(status_code=404, detail="Campaign not found")
    try:
        def query_deliveries():
            query = supabase.table("chatty_campaign_deliveries").select(
                "id, idempotency_key, status, channel, recipient_id, error, queued_at, sent_at, updated_at"
            ).eq("campaign_id", campaign_id).eq("bot_id", bot_id)
            if status:
                query = query.eq("status", status)
            return query.order("updated_at", desc=True).limit(limit).execute()

        result = await run_db(query_deliveries)
    except Exception as exc:
        logger.warning("campaign delivery history unavailable: %s", exc)
        return {"campaign_id": campaign_id, "available": False, "deliveries": []}
    return {"campaign_id": campaign_id, "available": True, "deliveries": result.data or []}


@router.get("/api/bots/{bot_id}/campaigns/{campaign_id}/dispatch-plan")
async def campaign_dispatch_plan(bot_id: str, campaign_id: str, user: dict[str, Any] = Depends(require_user)):
    """Return the bounded, idempotent channel jobs for the current occurrence.

    This is an operator/worker contract: it does not send messages. A
    scheduler can enqueue the returned jobs on the durable Redis stream after
    applying its own recipient and consent lookup.
    """
    await verify_bot_permission(bot_id, user, "settings")
    campaign = await run_db(lambda: supabase.table("chatty_campaigns").select("*").eq(
        "id", campaign_id).eq("bot_id", bot_id).maybe_single().execute())
    if not campaign.data:
        raise HTTPException(status_code=404, detail="Campaign not found")
    try:
        jobs = build_campaign_dispatch_plan(campaign.data)
        provider_jobs = [job for job in jobs if str((job.get("payload") or {}).get("channel") or "web").lower() != "web"]
        rules = campaign.data.get("audience_rules") if isinstance(campaign.data.get("audience_rules"), dict) else {}
        if provider_jobs and str(rules.get("recipient_source") or "widget").strip().lower() == "consented_leads":
            recipients = await load_consented_lead_recipients(
                supabase, bot_id, audience_rules=rules, limit=100
            )
            jobs = []
            for recipient in recipients:
                jobs.extend(build_campaign_dispatch_plan(campaign.data, recipient=recipient))
            # Never expose contact details in an operator preview response.
            for job in jobs:
                payload = job.get("payload") if isinstance(job.get("payload"), dict) else {}
                recipient = payload.get("recipient") if isinstance(payload.get("recipient"), dict) else {}
                payload["recipient"] = {
                    "id": str(recipient.get("id") or ""),
                    "consent": bool(recipient.get("consent")),
                    "has_email": bool(str(recipient.get("email") or "").strip()),
                    "has_phone": bool(str(recipient.get("phone") or "").strip()),
                }
        elif provider_jobs:
            return {"campaign_id": campaign_id, "jobs": jobs, "deferred": True, "deferred_reason": "provider delivery requires consented_leads recipient source"}
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"campaign_id": campaign_id, "jobs": jobs}


@router.patch("/api/bots/{bot_id}/campaigns/{campaign_id}")
async def update_dashboard_campaign(
    bot_id: str,
    campaign_id: str,
    body: CampaignUpdateRequest,
    user: dict[str, Any] = Depends(require_user),
):
    await verify_bot_permission(bot_id, user, "settings")
    existing = await run_db(lambda: supabase.table("chatty_campaigns").select(
        "start_date, end_date, channels, sequence_steps"
    ).eq(
        "id", campaign_id).eq("bot_id", bot_id).maybe_single().execute())
    if not existing.data:
        raise HTTPException(status_code=404, detail="Campaign not found")
    column_map = {"campaign_type": "type", "message_content": "message"}
    updates = {
        column_map.get(key, key): value
        for key, value in body.model_dump(exclude_unset=True).items()
        if value is not None
    }
    if not updates:
        raise HTTPException(status_code=400, detail="No fields to update")
    # Keep the persisted channel list authoritative when an operator edits
    # only the sequence. Otherwise a newly added email/SMS step can be saved
    # but never scheduled because the campaign's top-level channels remain
    # stale. Merge both sources and fail closed at the same four-channel
    # contract used by CampaignCreateRequest.
    if "sequence_steps" in updates or "channels" in updates:
        raw_channels = updates.get("channels", existing.data.get("channels") or [])
        raw_steps = updates.get("sequence_steps", existing.data.get("sequence_steps") or [])
        step_channels = [
            str(step.get("channel") or "").strip().lower()
            for step in raw_steps
            if isinstance(step, dict) and str(step.get("channel") or "").strip()
        ]
        merged_channels = list(dict.fromkeys([
            *(str(channel).strip().lower() for channel in raw_channels),
            *step_channels,
        ]))
        if len(merged_channels) > 4:
            raise HTTPException(status_code=422, detail="a campaign may use at most four channels")
        updates["channels"] = merged_channels
    merged_start = updates.get("start_date", existing.data.get("start_date"))
    merged_end = updates.get("end_date", existing.data.get("end_date"))
    start = _parse_campaign_datetime(merged_start, "start_date")
    end = _parse_campaign_datetime(merged_end, "end_date")
    if start and end and start >= end:
        raise HTTPException(status_code=422, detail="start_date must be earlier than end_date")
    result = await run_db(lambda: supabase.table("chatty_campaigns").update(updates).eq(
        "id", campaign_id).eq("bot_id", bot_id).execute())
    if not result.data:
        raise HTTPException(status_code=404, detail="Campaign not found")
    return result.data[0]


@router.delete("/api/bots/{bot_id}/campaigns/{campaign_id}")
async def delete_dashboard_campaign(
    bot_id: str,
    campaign_id: str,
    user: dict[str, Any] = Depends(require_user),
):
    await verify_bot_permission(bot_id, user, "settings")
    result = await run_db(lambda: supabase.table("chatty_campaigns").delete().eq(
        "id", campaign_id).eq("bot_id", bot_id).execute())
    if not result.data:
        raise HTTPException(status_code=404, detail="Campaign not found")
    return {"deleted": True, "campaign_id": campaign_id}


SENSITIVE_BOT_COLUMNS = {
    "byok_api_key_encrypted",
    "byok_keys",
    "whatsapp_access_token",
    "whatsapp_app_secret",
    "messenger_access_token",
    "messenger_app_secret",
    "instagram_access_token",
    "instagram_app_secret",
    "tiktok_access_token",
    "tiktok_refresh_token",
    "tiktok_client_secret",
    "telegram_bot_token",
    "twilio_auth_token",
    "email_webhook_secret",
    "voice_stt_byok_key_encrypted",
    "voice_llm_byok_key_encrypted",
    "voice_tts_byok_key_encrypted",
    "visitor_identity_secret_encrypted",
}


def _sanitize_bot_dict(bot: dict[str, Any], role: str = "owner") -> dict[str, Any]:
    from app.services.omnichannel.config_store import unpack_omnichannel_bot_row
    bot = unpack_omnichannel_bot_row(bot)
    sanitized = {k: v for k, v in bot.items() if k not in SENSITIVE_BOT_COLUMNS}
    sanitized["has_byok"] = bool(bot.get("byok_api_key_encrypted") or bot.get("byok_keys"))
    sanitized["whatsapp_configured"] = bool(bot.get("whatsapp_access_token"))
    sanitized["messenger_configured"] = bool(bot.get("messenger_access_token") or bot.get("instagram_access_token"))
    sanitized["instagram_configured"] = bool(bot.get("instagram_access_token"))
    sanitized["tiktok_configured"] = bool(bot.get("tiktok_access_token"))
    sanitized["telegram_configured"] = bool(bot.get("telegram_bot_token"))
    sanitized["sms_configured"] = bool(bot.get("twilio_auth_token") and bot.get("twilio_phone_number"))
    sanitized["email_configured"] = bool(bot.get("email_support_address"))
    if role != "owner":
        sanitized.pop("claim_token", None)
    return sanitized


def _dashboard_bot_columns() -> str:
    """Return the dashboard-safe bot projection."""
    return "*"


@router.get("/api/bots")
async def list_dashboard_bots(user: dict[str, Any] = Depends(require_user)):
    """List bots visible to the dashboard's authenticated user (owned + team member)."""
    user_id = user["auth_user_id"]
    user_email = (user.get("email") or "").strip().lower()

    # 1. Owned bots
    owned_res = await run_db(lambda: supabase.table("chatty_bots").select("*").eq("user_id", user_id).order("updated_at", desc=True).execute())
    owned_bots = owned_res.data or []

    # 2. Team member bots
    member_bots: list[dict[str, Any]] = []
    if user_email:
        team_res = await run_db(lambda: supabase.table("chatty_team_members").select("bot_id, role").ilike("email", user_email).execute())
        team_rows = team_res.data or []
        team_bot_ids = [r["bot_id"] for r in team_rows if r.get("bot_id") and r["bot_id"] not in {b["id"] for b in owned_bots}]
        if team_bot_ids:
            tb_res = await run_db(lambda: supabase.table("chatty_bots").select("*").in_("id", team_bot_ids).execute())
            member_bots = tb_res.data or []

    results = []
    for b in owned_bots:
        results.append(_sanitize_bot_dict(b, role="owner"))
    for b in member_bots:
        results.append(_sanitize_bot_dict(b, role="member"))
    return results


@router.post("/api/bots", status_code=201)
async def create_dashboard_bot(
    body: dict[str, Any] = Body(...),
    user: dict[str, Any] = Depends(require_active_user),
):
    """Create a dashboard bot without exposing the public OAuth API."""
    name = str(body.get("name") or "").strip()
    if not name or len(name) > 100:
        raise HTTPException(status_code=422, detail="name must be between 1 and 100 characters")
    allowed_domains = body.get("allowed_domains") or []
    if not isinstance(allowed_domains, list) or len(allowed_domains) > 100:
        raise HTTPException(status_code=422, detail="allowed_domains must be a list")
    row = {
        "user_id": user["auth_user_id"],
        "name": name,
        "welcome_message": "Hello! How can I help you today?",
        "primary_color": "#f97316",
        "widget_style": "minimal",
        "send_button_style": "plane",
        "selected_model": "gemini",
        "system_instructions": "You are a helpful customer support agent for my business. You must only answer questions based on the provided knowledge. Be concise and polite.",
        "strict_mode": True,
        "email_notify": True,
        "allowed_domains": allowed_domains,
        "onboarding_step": 9,
        "onboarding_completed": True,
        "calendar_scheduling_enabled": False,
        "sync_google_calendar": False,
        "sync_outlook_calendar": False,
        "google_connected_account_id": None,
        "google_calendar_id": None,
        "google_calendar_name": None,
    }

    created = await run_db(lambda: supabase.table("chatty_bots").insert(row).execute())
    if not created.data:
        raise HTTPException(status_code=500, detail="Failed to create bot")
    return created.data[0]


@router.delete("/api/bots/{bot_id}")
async def delete_dashboard_bot(bot_id: str, user: dict[str, Any] = Depends(require_user)):
    """Delete an owned dashboard bot; team members can never delete it."""

    result = await run_db(lambda: supabase.table("chatty_bots").delete().eq(
        "id", bot_id
    ).eq("user_id", user["auth_user_id"]).execute())
    if not result.data:
        raise HTTPException(status_code=404, detail="Bot not found")
    return {"ok": True}


@router.get("/api/models")
async def list_available_models(user: dict[str, Any] = Depends(require_user)):
    """Return catalog of supported AI foundation models, categorized by provider with credit weights."""
    return {
        "default_model": "gemma-4-31b",
        "models": [
            # Google Built-in Models (included with plan credits)
            {
                "id": "gemma-4-31b",
                "name": "Gemma 4 31B (Default)",
                "provider": "google",
                "provider_label": "Google AI Studio",
                "is_builtin": True,
                "is_default": True,
                "credit_multiplier": 1.0,
                "credit_cost_label": "1 credit / msg",
                "hint": "Default • Fast, intelligent, and included in all plans",
            },
            {
                "id": "gemma-4-26b-a4b",
                "name": "Gemma 4 26B MoE",
                "provider": "google",
                "provider_label": "Google AI Studio",
                "is_builtin": True,
                "is_default": False,
                "credit_multiplier": 1.0,
                "credit_cost_label": "1 credit / msg",
                "hint": "Mixture of Experts • High efficiency reasoning",
            },
            {
                "id": "gemini-3.8-flash",
                "name": "Gemini 3.8 Flash",
                "provider": "google",
                "provider_label": "Google Cloud / Studio",
                "is_builtin": True,
                "is_default": False,
                "credit_multiplier": 2.0,
                "credit_cost_label": "2 credits / msg",
                "hint": "Latest Flagship • High speed agentic reasoning",
            },
            {
                "id": "gemini-3.5-flash",
                "name": "Gemini 3.5 Flash",
                "provider": "google",
                "provider_label": "Google Cloud / Studio",
                "is_builtin": True,
                "is_default": False,
                "credit_multiplier": 1.5,
                "credit_cost_label": "1.5 credits / msg",
                "hint": "Balanced • Fast tool execution & comprehensive answers",
            },
            {
                "id": "gemini-2.5-flash",
                "name": "Gemini 2.5 Flash",
                "provider": "google",
                "provider_label": "Google Cloud / Studio",
                "is_builtin": True,
                "is_default": False,
                "credit_multiplier": 1.0,
                "credit_cost_label": "1 credit / msg",
                "hint": "Standard • Reliable, low latency production model",
            },
            {
                "id": "gemini-2.5-flash-lite",
                "name": "Gemini 2.5 Flash-Lite",
                "provider": "google",
                "provider_label": "Google Cloud / Studio",
                "is_builtin": True,
                "is_default": False,
                "credit_multiplier": 1.0,
                "credit_cost_label": "1 credit / msg",
                "hint": "Ultra-light • Instant FAQ & simple support replies",
            },
            {
                "id": "gemini-2.5-pro",
                "name": "Gemini 2.5 Pro",
                "provider": "google",
                "provider_label": "Google Cloud / Studio",
                "is_builtin": True,
                "is_default": False,
                "credit_multiplier": 3.0,
                "credit_cost_label": "3 credits / msg",
                "hint": "Frontier • Complex multi-step reasoning & deep analysis",
            },
            {
                "id": "gemini-3.1-pro-preview",
                "name": "Gemini 3.1 Pro Preview",
                "provider": "google",
                "provider_label": "Google Cloud / Studio",
                "is_builtin": True,
                "is_default": False,
                "credit_multiplier": 3.0,
                "credit_cost_label": "3 credits / msg",
                "hint": "Next-Gen Preview • Advanced problem-solving intelligence",
            },
            # OpenAI Models (BYOK)
            {
                "id": "gpt-5-turbo",
                "name": "GPT-5 Turbo",
                "provider": "openai",
                "provider_label": "OpenAI",
                "is_builtin": False,
                "is_default": False,
                "credit_multiplier": 1.0,
                "credit_cost_label": "BYOK Key Required",
                "hint": "OpenAI Flagship • Requires your OpenAI API key",
            },
            {
                "id": "gpt-4o",
                "name": "GPT-4o",
                "provider": "openai",
                "provider_label": "OpenAI",
                "is_builtin": False,
                "is_default": False,
                "credit_multiplier": 1.0,
                "credit_cost_label": "BYOK Key Required",
                "hint": "Omni • Multimodal intelligence via your OpenAI key",
            },
            {
                "id": "gpt-4o-mini",
                "name": "GPT-4o Mini",
                "provider": "openai",
                "provider_label": "OpenAI",
                "is_builtin": False,
                "is_default": False,
                "credit_multiplier": 1.0,
                "credit_cost_label": "BYOK Key Required",
                "hint": "Fast & efficient • Economical everyday tasks",
            },
            {
                "id": "o3-mini",
                "name": "o3-mini",
                "provider": "openai",
                "provider_label": "OpenAI",
                "is_builtin": False,
                "is_default": False,
                "credit_multiplier": 1.0,
                "credit_cost_label": "BYOK Key Required",
                "hint": "Reasoning • STEM and logic reasoning via OpenAI key",
            },
            {
                "id": "o1",
                "name": "o1",
                "provider": "openai",
                "provider_label": "OpenAI",
                "is_builtin": False,
                "is_default": False,
                "credit_multiplier": 1.0,
                "credit_cost_label": "BYOK Key Required",
                "hint": "Deep Deliberation • Complex analytical problem solving",
            },
            # Anthropic Models (BYOK)
            {
                "id": "claude-3-7-sonnet",
                "name": "Claude 3.7 Sonnet",
                "provider": "anthropic",
                "provider_label": "Anthropic",
                "is_builtin": False,
                "is_default": False,
                "credit_multiplier": 1.0,
                "credit_cost_label": "BYOK Key Required",
                "hint": "Hybrid Reasoning • Latest Claude flagship via Anthropic key",
            },
            {
                "id": "claude-3-5-sonnet",
                "name": "Claude 3.5 Sonnet",
                "provider": "anthropic",
                "provider_label": "Anthropic",
                "is_builtin": False,
                "is_default": False,
                "credit_multiplier": 1.0,
                "credit_cost_label": "BYOK Key Required",
                "hint": "High Nuance • Accurate knowledge extraction",
            },
            {
                "id": "claude-3-5-haiku",
                "name": "Claude 3.5 Haiku",
                "provider": "anthropic",
                "provider_label": "Anthropic",
                "is_builtin": False,
                "is_default": False,
                "credit_multiplier": 1.0,
                "credit_cost_label": "BYOK Key Required",
                "hint": "Sub-Second • Ultra-fast responses via Anthropic key",
            },
            {
                "id": "claude-3-opus",
                "name": "Claude 3 Opus",
                "provider": "anthropic",
                "provider_label": "Anthropic",
                "is_builtin": False,
                "is_default": False,
                "credit_multiplier": 1.0,
                "credit_cost_label": "BYOK Key Required",
                "hint": "Synthesis • Heavy multi-source analysis",
            },
            # OpenRouter / Open-Source Models (BYOK)
            {
                "id": "meta-llama/llama-3.3-70b-instruct",
                "name": "Llama 3.3 70B Instruct",
                "provider": "openrouter",
                "provider_label": "Meta / OpenRouter",
                "is_builtin": False,
                "is_default": False,
                "credit_multiplier": 1.0,
                "credit_cost_label": "BYOK Key Required",
                "hint": "Meta SOTA • Open flagship via OpenRouter key",
            },
            {
                "id": "deepseek/deepseek-chat",
                "name": "DeepSeek V3 / R1",
                "provider": "openrouter",
                "provider_label": "DeepSeek / OpenRouter",
                "is_builtin": False,
                "is_default": False,
                "credit_multiplier": 1.0,
                "credit_cost_label": "BYOK Key Required",
                "hint": "DeepSeek Open Intelligence • High reasoning & efficiency",
            },
            {
                "id": "mistralai/mistral-large-2411",
                "name": "Mistral Large 2411",
                "provider": "openrouter",
                "provider_label": "Mistral / OpenRouter",
                "is_builtin": False,
                "is_default": False,
                "credit_multiplier": 1.0,
                "credit_cost_label": "BYOK Key Required",
                "hint": "Mistral Flagship • Multilingual & enterprise grade",
            },
            {
                "id": "qwen/qwen-2.5-72b-instruct",
                "name": "Qwen 2.5 72B Instruct",
                "provider": "openrouter",
                "provider_label": "Qwen / OpenRouter",
                "is_builtin": False,
                "is_default": False,
                "credit_multiplier": 1.0,
                "credit_cost_label": "BYOK Key Required",
                "hint": "Alibaba Cloud SOTA • Multilingual global capability",
            },
        ]
    }



@router.post("/api/bots/{bot_id}/retention/purge")
async def purge_bot_retention_data(
    bot_id: str,
    body: dict[str, Any] = Body(default={}),
    user: dict[str, Any] = Depends(require_user),
):
    """GDPR Art. 5(1)(e) Storage Limitation: on-demand retention purge for bot conversations and sessions."""
    await verify_bot_permission(bot_id, user, "settings")
    days = int(body.get("days") or 90)
    if days < 1:
        raise HTTPException(status_code=400, detail="Retention days must be at least 1")
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    # Delete conversations older than cutoff
    res_conv = await run_db(lambda: supabase.table("chatty_conversations").delete()
        .eq("bot_id", bot_id).lt("created_at", cutoff).execute())
    purged_convs = len(res_conv.data or [])
    # Delete sessions older than cutoff
    res_sess = await run_db(lambda: supabase.table("chatty_sessions").delete()
        .eq("bot_id", bot_id).lt("last_message_at", cutoff).execute())
    purged_sessions = len(res_sess.data or [])
    from app.routers.admin import _write_admin_audit_log
    await _write_admin_audit_log(
        bot_id,
        "retention_purge_executed",
        f"Purged data older than {days} days ({purged_convs} messages, {purged_sessions} sessions)",
        user,
    )
    return {
        "success": True,
        "purged_messages": purged_convs,
        "purged_sessions": purged_sessions,
        "older_than_days": days,
    }


_DASHBOARD_BOT_UPDATE_FIELDS = frozenset({
    "name", "welcome_message", "conversation_starters", "teaser_message", "primary_color",
    "color_scheme", "widget_style", "font_family", "font_size_percent", "panel_size",
    "send_button_style", "avatar_icon", "avatar_url", "logo_url", "selected_model",
    "system_instructions", "strict_mode", "answer_mode", "email_notify", "hide_branding",
    "show_sender_tag", "csat_enabled", "voice_message_mode", "webhook_url", "notification_emails",
    "custom_css", "custom_js", "response_language", "guardrail_topics", "guardrail_block_profanity",
    "guardrail_refusal_message", "sync_google_drive", "sync_google_calendar", "google_connected_account_id",
    "google_calendar_id", "google_calendar_name", "google_calendar_color", "google_drive_folder_id",
    "google_drive_folder_name", "sync_outlook_calendar", "sync_office365_calendar",
    "calendar_scheduling_enabled", "scheduling_duration_minutes", "bot_timezone", "bot_country",
    "meeting_provider", "business_hours_start", "business_hours_end", "working_days", "buffer_minutes",
    "advance_notice_hours", "max_daily_meetings", "max_weekly_meetings", "booking_email_verification",
    "booking_block_disposable_emails", "booking_limit_one_active", "booking_require_business_email",
    "allowed_domains", "custom_meeting_link",
    "agent_display_name", "agent_avatar_url", "agent_role_title", "team_source_bot_id", "calendar_source_bot_id",
    "microsoft_connected_account_id", "microsoft_calendar_id", "microsoft_calendar_name",
    "whatsapp_enabled", "whatsapp_phone_number_id", "whatsapp_waba_id", "whatsapp_access_token",
    "whatsapp_verify_token", "whatsapp_app_secret", "whatsapp_quick_replies", "onboarding_step",
    "messenger_enabled", "messenger_page_id", "messenger_page_name", "messenger_access_token",
    "messenger_verify_token", "messenger_app_secret", "messenger_quick_replies",
    "instagram_enabled", "instagram_page_id", "instagram_username", "instagram_access_token",
    "instagram_verify_token", "instagram_app_secret", "instagram_quick_replies",
    "tiktok_enabled", "tiktok_open_id", "tiktok_business_id", "tiktok_display_name",
    "tiktok_access_token", "tiktok_refresh_token", "tiktok_verify_token",
    "tiktok_client_key", "tiktok_client_secret", "tiktok_quick_replies",
    "telegram_enabled", "telegram_bot_token", "telegram_secret_token", "telegram_bot_username",
    "sms_enabled", "twilio_account_sid", "twilio_auth_token", "twilio_phone_number",
    "email_channel_enabled", "email_support_address", "email_webhook_secret", "email_auto_reply_mode",
    "slack_escalation_webhook_url",
    "onboarding_completed", "lead_fields", "lead_capture_enabled", "lead_required_fields",
    "voice_enabled", "voice_mode", "voice_expression_enabled", "voice_visualizer",
    "voice_agent_name", "voice_llm_provider", "voice_llm_model", "voice_stt_provider",
    "voice_stt_model", "voice_stt_language", "voice_tts_provider", "voice_tts_model",
    "voice_tts_voice", "voice_max_duration_minutes", "data_retention_days",
})


@router.patch("/api/bots/{bot_id}")
async def update_dashboard_bot(
    bot_id: str,
    body: dict[str, Any] = Body(...),
    user: dict[str, Any] = Depends(require_user),
):
    """Update dashboard configuration using a strict column allow-list."""
    role, permissions = await get_bot_role_and_permissions(bot_id, user)
    if role != "owner" and not ({"design", "settings"} & set(permissions)):
        raise HTTPException(status_code=403, detail="You don't have access to widget settings for this bot")
    updates = {key: value for key, value in body.items() if key in _DASHBOARD_BOT_UPDATE_FIELDS}
    if not updates:
        raise HTTPException(status_code=400, detail="No supported fields to update")

    # Whitelabel plan enforcement
    if "hide_branding" in updates and updates["hide_branding"]:
        from app.core.config import WHITELABEL_PLANS
        from main import normalize_plan_id
        if normalize_plan_id(user.get("subscription_plan")) not in WHITELABEL_PLANS:
            raise HTTPException(status_code=403, detail="White-labeling requires an Agency or Enterprise plan")

    # Linked bot authorization
    if updates.get("team_source_bot_id"):
        await get_bot_role_and_permissions(updates["team_source_bot_id"], user)
    if updates.get("calendar_source_bot_id"):
        await get_bot_role_and_permissions(updates["calendar_source_bot_id"], user)

    # SSRF check for webhook_url and slack_escalation_webhook_url
    if updates.get("webhook_url"):
        await assert_safe_url_async(updates["webhook_url"])
    if updates.get("slack_escalation_webhook_url"):
        from app.services.slack_escalation import _is_slack_webhook_url
        slack_url = str(updates["slack_escalation_webhook_url"]).strip()
        if not _is_slack_webhook_url(slack_url):
            raise HTTPException(
                status_code=400,
                detail="slack_escalation_webhook_url must be a valid https://hooks.slack.com/services/... URL",
            )
        await assert_safe_url_async(slack_url)
        updates["slack_escalation_webhook_url"] = slack_url

    from app.services.omnichannel.config_store import update_bot_omnichannel_safe
    updated = await update_bot_omnichannel_safe(supabase, bot_id, updates)
    if not updated:
        raise HTTPException(status_code=404, detail="Bot not found")
    return _sanitize_bot_dict(updated, role=role)


@router.get("/api/bots/{bot_id}")
async def get_dashboard_bot(bot_id: str, user: dict[str, Any] = Depends(require_user)):
    """Return one complete dashboard bot configuration after access checks."""
    role, permissions = await get_bot_role_and_permissions(bot_id, user)
    result = await run_db(lambda: supabase.table("chatty_bots").select("*").eq("id", bot_id).limit(1).execute())
    if not result.data:
        raise HTTPException(status_code=404, detail="Bot not found")
    return _sanitize_bot_dict(result.data[0], role=role)


@router.get("/api/bots/{bot_id}/leads")
async def list_dashboard_leads(bot_id: str, user: dict[str, Any] = Depends(require_user)):
    """Return lead rows for the dashboard's owner/team-accessible bot."""
    await verify_bot_permission(bot_id, user, "leads")
    result = await run_db(lambda: supabase.table("chatty_leads").select("*").eq(
        "bot_id", bot_id
    ).order("created_at", desc=True).execute())
    return {"leads": result.data or []}


@router.get("/api/bots/{bot_id}/dashboard-analytics")
async def dashboard_analytics(bot_id: str, user: dict[str, Any] = Depends(require_user)):
    """Return the aggregate dataset used by the dashboard home tab."""
    await get_bot_role_and_permissions(bot_id, user)
    convs = await run_db(lambda: supabase.table("chatty_conversations").select("id", count="exact").eq("bot_id", bot_id).execute())
    leads = await run_db(lambda: supabase.table("chatty_leads").select("id", count="exact").eq("bot_id", bot_id).execute())
    sources = await run_db(lambda: supabase.table("chatty_sources").select("id", count="exact").eq("bot_id", bot_id).execute())
    return {
        "conversations": convs.count if convs.count is not None else len(convs.data or []),
        "leads": leads.count if leads.count is not None else len(leads.data or []),
        "sources": sources.count if sources.count is not None else len(sources.data or []),
    }


@router.patch("/api/bots/{bot_id}/leads/{lead_id}")
async def update_dashboard_lead(
    bot_id: str,
    lead_id: str,
    body: dict[str, Any] = Body(...),
    user: dict[str, Any] = Depends(require_user),
):
    await verify_bot_permission(bot_id, user, "leads")
    allowed_fields = {"name", "email", "phone", "company", "notes", "status", "custom_fields"}
    lead_updates = {k: v for k, v in body.items() if k in allowed_fields}
    result = await run_db(lambda: supabase.table("chatty_leads").update(lead_updates).eq(
        "id", lead_id
    ).eq("bot_id", bot_id).execute())
    if not result.data:
        raise HTTPException(status_code=404, detail="Lead not found")
    return result.data[0]


@router.delete("/api/bots/{bot_id}/leads/{lead_id}")
async def delete_dashboard_lead(bot_id: str, lead_id: str, user: dict[str, Any] = Depends(require_user)):
    await verify_bot_permission(bot_id, user, "leads")
    result = await run_db(lambda: supabase.table("chatty_leads").delete().eq(
        "id", lead_id
    ).eq("bot_id", bot_id).execute())
    if not result.data:
        raise HTTPException(status_code=404, detail="Lead not found")
    return {"ok": True}


@router.get("/api/bots/{bot_id}/unanswered")
async def list_dashboard_unanswered(bot_id: str, user: dict[str, Any] = Depends(require_user)):
    await get_bot_role_and_permissions(bot_id, user)
    result = await run_db(lambda: supabase.table("chatty_unanswered").select(
        "id, question, created_at"
    ).eq("bot_id", bot_id).eq("status", "open").order("created_at", desc=True).limit(50).execute())
    return {"items": result.data or []}


@router.patch("/api/bots/{bot_id}/unanswered/{item_id}")
async def update_dashboard_unanswered(
    bot_id: str,
    item_id: str,
    body: dict[str, Any] = Body(...),
    user: dict[str, Any] = Depends(require_user),
):
    await get_bot_role_and_permissions(bot_id, user)
    status = body.get("status")
    if status not in {"open", "dismissed", "resolved"}:
        raise HTTPException(status_code=422, detail="Invalid unanswered status")
    result = await run_db(lambda: supabase.table("chatty_unanswered").update({"status": status}).eq(
        "id", item_id
    ).eq("bot_id", bot_id).execute())
    return {"ok": bool(result.data)}


@router.get("/api/bots/shared")
async def list_shared_bots(user: dict[str, Any] = Depends(require_user)):
    """Bots the caller can access as a team member (not owner). Sensitive fields
    (e.g. BYOK keys) are stripped."""
    email = (user.get("email") or "").strip().lower()
    if not email:
        return {"bots": []}
    memberships = (await run_db(lambda: supabase.table("chatty_team_members").select(
        "bot_id, role").eq("email", email).execute())).data or []
    if not memberships:
        return {"bots": []}
    role_by_bot = {m["bot_id"]: m["role"] for m in memberships}
    bots = (await run_db(lambda: supabase.table("chatty_bots").select(
        "id, name, primary_color, widget_style, welcome_message, avatar_icon, avatar_url"
    ).in_("id", list(role_by_bot.keys())).execute())).data or []
    for b in bots:
        b["_role"] = role_by_bot.get(b["id"], "agent")
    return {"bots": bots}


@router.get("/api/bots/{bot_id}/sources")
async def get_bot_sources(bot_id: str, user: dict[str, Any] = Depends(require_user)):
    """Return knowledge sources for a bot if the caller is the owner or an authorized team member.
    Allows all team members with bot access to view sources for dashboard stats & playground,
    bypassing direct Supabase RLS which gates writes on the 'sources' tab permission."""
    from app.core.permissions import get_bot_role_and_permissions
    await get_bot_role_and_permissions(bot_id, user)
    res = await run_db(lambda: supabase.table("chatty_sources").select(
        "id, type, name, content, status, char_count, crawl_schedule, next_crawl_at, created_at"
    ).eq("bot_id", bot_id).order("created_at", desc=False).execute())
    return {"sources": res.data or []}


@router.post("/api/bots/{bot_id}/sources", status_code=201)
async def create_bot_source(
    bot_id: str,
    body: dict[str, Any] = Body(...),
    user: dict[str, Any] = Depends(require_active_user),
):
    await verify_bot_permission(bot_id, user, "training")
    source = {
        "bot_id": bot_id,
        "type": str(body.get("type") or "text"),
        "name": str(body.get("name") or "Untitled")[:255],
        "content": str(body.get("content") or ""),
        "status": str(body.get("status") or "trained"),
        "char_count": int(body.get("char_count") or len(str(body.get("content") or ""))),
    }
    if not source["content"]:
        raise HTTPException(status_code=422, detail="content is required")
    result = await run_db(lambda: supabase.table("chatty_sources").insert(source).execute())
    if not result.data:
        raise HTTPException(status_code=500, detail="Failed to create source")
    return result.data[0]


@router.post("/api/bot/logo")
async def upload_bot_logo(
    bot_id: str = Form(...),
    file: UploadFile = File(...),
    user: dict[str, Any] = Depends(require_user),
):
    res = await run_db(lambda: supabase.table("chatty_bots").select("id").eq("id", bot_id).eq(
        "user_id", user["auth_user_id"]).execute())
    authorized = bool(res.data)
    if not authorized:
        raise HTTPException(status_code=403, detail="Unauthorized")
    data = await read_upload_capped(file, 10 * 1024 * 1024, detail="Logo must be under 10MB")
    if not data:
        raise HTTPException(status_code=400, detail="Logo must be a non-empty image under 10MB")
    mime = (file.content_type or "image/png").split(";")[0]
    if not mime.startswith("image/"):
        raise HTTPException(status_code=400, detail="Logo must be an image")
    import uuid as _uuid
    ext = (file.filename or "logo.png").split(".")[-1][:8]
    path = f"logos/{bot_id}/{_uuid.uuid4().hex[:8]}.{ext}"
    try:
        def _upload():
            supabase.storage.from_("chatty-uploads").upload(path, data, {"content-type": mime})
            url = supabase.storage.from_("chatty-uploads").get_public_url(path)
            supabase.table("chatty_bots").update({"logo_url": url}).eq("id", bot_id).execute()
            return url
        url = await run_db(_upload)
        return {"logo_url": url}
    except Exception as e:
        logger.exception("Logo upload failed")
        raise HTTPException(status_code=500, detail="Logo upload failed") from e


@router.post("/api/bot/avatar")
async def upload_bot_avatar(
    bot_id: str = Form(...),
    file: UploadFile = File(...),
    user: dict[str, Any] = Depends(require_user),
):
    """Upload a custom assistant avatar image (separate from the header logo)."""
    res = await run_db(lambda: supabase.table("chatty_bots").select("id").eq("id", bot_id).eq(
        "user_id", user["auth_user_id"]).execute())
    authorized = bool(res.data)
    if not authorized:
        raise HTTPException(status_code=403, detail="Unauthorized")
    data = await read_upload_capped(file, 10 * 1024 * 1024, detail="Avatar must be under 10MB")
    if not data:
        raise HTTPException(status_code=400, detail="Avatar must be a non-empty image under 10MB")
    mime = (file.content_type or "image/png").split(";")[0]
    if not mime.startswith("image/"):
        raise HTTPException(status_code=400, detail="Avatar must be an image")
    import uuid as _uuid
    ext = (file.filename or "avatar.png").split(".")[-1][:8]
    path = f"avatars/{bot_id}/{_uuid.uuid4().hex[:8]}.{ext}"
    try:
        def _upload():
            supabase.storage.from_("chatty-uploads").upload(path, data, {"content-type": mime})
            url = supabase.storage.from_("chatty-uploads").get_public_url(path)
            supabase.table("chatty_bots").update({"avatar_url": url, "avatar_icon": "custom"}).eq("id", bot_id).execute()
            return url
        url = await run_db(_upload)
        return {"avatar_url": url}
    except Exception as e:
        logger.exception("Avatar upload failed")
        raise HTTPException(status_code=500, detail="Avatar upload failed") from e


@router.get("/api/user/profile")
async def get_user_profile(
    bot_id: Optional[str] = Query(None),
    user: dict[str, Any] = Depends(require_user)
):
    """Get user profile (photo, name, email) - supports bot-specific profile overrides."""
    user_id = user["auth_user_id"]
    email = user.get("email", "")
    display_name = user.get("display_name")
    avatar_url = user.get("avatar_url")
    role_title = "Team Member"
    row: dict[str, Any] | None = None
    is_bot_custom = False

    try:
        res = await run_db(lambda: supabase.table("users").select(
            "display_name, avatar_url, email, plan, subscription_status, subscription_renews_at, role, created_at, onboarding_completed, terms_accepted_at, initial_utm_source"
        ).eq("auth_user_id", user_id).limit(1).execute())
        row = res.data[0] if res.data else None
        if row:
            display_name = row.get("display_name") or display_name
            avatar_url = row.get("avatar_url") or avatar_url
    except Exception as e:
        logger.warning("Could not read users table for profile: %s", e)

    # Check for bot-specific agent profile if bot_id is provided
    if bot_id:
        try:
            await get_bot_role_and_permissions(bot_id, user)
        except HTTPException:
            raise
        except Exception as e:
            logger.warning("Could not verify bot permissions for profile: %s", e)
        try:
            bot_res = await run_db(lambda: supabase.table("chatty_bots").select(
                "agent_display_name, agent_avatar_url, agent_role_title"
            ).eq("id", bot_id).limit(1).execute())
            if bot_res.data:
                b = bot_res.data[0]
                has_custom_profile = bool(b.get("agent_display_name") or b.get("agent_avatar_url") is not None or b.get("agent_role_title"))
                if b.get("agent_display_name"):
                    display_name = b["agent_display_name"]
                    is_bot_custom = True
                if b.get("agent_avatar_url") is not None:
                    # Explicit setting for this bot ("" or "none" means no photo, URL means custom photo)
                    avatar_url = b["agent_avatar_url"] if b["agent_avatar_url"] not in ("", "none") else None
                    is_bot_custom = True
                elif has_custom_profile:
                    # Custom profile exists for this bot, but no avatar set: do NOT fall back to account user photo!
                    avatar_url = None
                    is_bot_custom = True
                if b.get("agent_role_title"):
                    role_title = b["agent_role_title"]
        except Exception as e:
            logger.warning("Could not read bot-specific agent profile: %s", e)

    if not display_name and email:
        display_name = email.split("@")[0].capitalize()

    return {
        "user_id": user_id,
        "email": email,
        "display_name": display_name or "User",
        "avatar_url": avatar_url,
        "role": (row or {}).get("role") or user.get("role") or "user",
        "role_title": role_title,
        "is_bot_custom": is_bot_custom,
        "plan": ((row or {}).get("plan") if (row or {}).get("plan") not in (None, "", "free") else "chatty_standard"),
        "subscription_status": (row or {}).get("subscription_status"),
        "subscription_renews_at": (row or {}).get("subscription_renews_at"),
        "created_at": (row or {}).get("created_at") or user.get("created_at"),
        "onboarding_completed": bool((row or {}).get("onboarding_completed")),
        "terms_accepted_at": (row or {}).get("terms_accepted_at"),
        "initial_utm_source": (row or {}).get("initial_utm_source"),
    }


@router.post("/api/user/onboarding")
async def save_user_onboarding(
    body: dict[str, Any],
    user: dict[str, Any] = Depends(require_user),
):
    """Save user registration onboarding details: plan preference, company details,
    referral source, and terms acceptance."""
    user_id = user["auth_user_id"]
    email = user.get("email") or ""

    raw_plan = (body.get("plan_preference") or "chatty_standard").strip().lower()
    plan_map = {
        "hobby": "chatty_hobby",
        "chatty_hobby": "chatty_hobby",
        "standard": "chatty_standard",
        "chatty_standard": "chatty_standard",
        "business": "chatty_business",
        "chatty_business": "chatty_business",
    }
    plan_preference = plan_map.get(raw_plan, "chatty_standard")
    company_name = (body.get("company_name") or "").strip()
    company_size = (body.get("company_size") or "").strip()
    company_role = (body.get("company_role") or "").strip()
    website_url = (body.get("website_url") or "").strip()
    referral_source = (body.get("referral_source") or "").strip()
    now_iso = datetime.now(timezone.utc).isoformat()

    updates: dict[str, Any] = {
        "onboarding_completed": True,
        "terms_accepted_at": now_iso,
        "plan": plan_preference,
    }
    if referral_source:
        updates["initial_utm_source"] = referral_source

    try:
        await run_db(lambda: supabase.table("users").update(updates).eq("auth_user_id", user_id).execute())
    except Exception as e:
        logger.warning("Failed to update users table during onboarding: %s", e)

    # Also update Supabase Auth user_metadata so it is available client-side in session
    try:
        meta = {
            "onboarding_completed": True,
            "registration_onboarded": True,
            "plan_preference": plan_preference,
            "company_name": company_name,
            "company_size": company_size,
            "company_role": company_role,
            "website_url": website_url,
            "referral_source": referral_source,
            "terms_accepted_at": now_iso,
        }
        await run_db(lambda: supabase.auth.admin.update_user_by_id(user_id, {"user_metadata": meta}))
    except Exception as e:
        logger.warning("Failed to update auth user metadata: %s", e)

    return {
        "ok": True,
        "plan_preference": plan_preference,
        "company_name": company_name,
        "referral_source": referral_source,
        "onboarding_completed": True,
    }


@router.get("/api/agent/profile")
async def get_agent_profile(
    bot_id: Optional[str] = Query(None),
    user: dict[str, Any] = Depends(require_user)
):
    return await get_user_profile(bot_id=bot_id, user=user)


@router.post("/api/user/profile")
async def update_user_profile(
    body: dict[str, Any],
    bot_id: Optional[str] = Query(None),
    user: dict[str, Any] = Depends(require_user),
):
    """Update user profile. When bot_id is passed, strictly scopes profile to that bot."""
    user_id = user["auth_user_id"]
    email = user.get("email") or ""
    target_bot_id = body.get("bot_id") or bot_id
    display_name = (body.get("display_name") or "").strip()
    role_title = (body.get("role_title") or "").strip()
    avatar_url = body.get("avatar_url")

    # If bot_id is specified, isolate changes to that bot only!
    if target_bot_id:
        await get_bot_role_and_permissions(target_bot_id, user)
        bot_updates: dict[str, Any] = {}
        if display_name:
            bot_updates["agent_display_name"] = display_name
        if role_title:
            bot_updates["agent_role_title"] = role_title
        if "avatar_url" in body:
            # Store "" (empty string) if null/None to explicitly persist removal
            bot_updates["agent_avatar_url"] = avatar_url or ""
        if bot_updates:
            await run_db(lambda: supabase.table("chatty_bots").update(bot_updates).eq("id", target_bot_id).execute())

        if email:
            tm_updates: dict[str, Any] = {}
            if display_name:
                tm_updates["name"] = display_name
            if "avatar_url" in body:
                tm_updates["avatar_url"] = avatar_url or ""
            if tm_updates:
                try:
                    await run_db(lambda: supabase.table("chatty_team_members").update(tm_updates).eq("bot_id", target_bot_id).eq("email", email).execute())
                except Exception:
                    pass

        return {
            "user_id": user_id,
            "bot_id": target_bot_id,
            "email": email,
            "display_name": display_name,
            "avatar_url": avatar_url or None,
            "role_title": role_title or "Team Member",
            "is_bot_custom": True,
        }

    # Otherwise update the workspace default / user table
    updates: dict[str, Any] = {}
    if display_name:
        updates["display_name"] = display_name
    if "avatar_url" in body:
        updates["avatar_url"] = avatar_url

    if updates:
        try:
            await run_db(lambda: supabase.table("users").update(updates).eq("auth_user_id", user_id).execute())
        except Exception as e:
            logger.warning("Failed to update users table: %s", e)

    return {
        "user_id": user_id,
        "email": email,
        "display_name": display_name or user.get("display_name") or (email.split("@")[0].capitalize() if email else "User"),
        "avatar_url": avatar_url,
        "role_title": "Team Member",
    }


@router.post("/api/agent/profile")
async def update_agent_profile(
    body: dict[str, Any],
    bot_id: Optional[str] = Query(None),
    user: dict[str, Any] = Depends(require_user),
):
    return await update_user_profile(body=body, bot_id=bot_id, user=user)


@router.post("/api/user/avatar")
async def upload_user_avatar(
    file: UploadFile = File(...),
    display_name: str = Form(""),
    role_title: str = Form(""),
    bot_id: Optional[str] = Form(None),
    user: dict[str, Any] = Depends(require_user),
):
    """Upload user profile photo. Scoped to bot_id if supplied."""
    if bot_id:
        await get_bot_role_and_permissions(bot_id, user)
    user_id = user["auth_user_id"]
    email = user.get("email") or ""
    data = await read_upload_capped(file, 10 * 1024 * 1024, detail="Photo must be under 10MB")
    if not data:
        raise HTTPException(status_code=400, detail="Photo must be a non-empty image under 10MB")
    mime = (file.content_type or "image/png").split(";")[0]
    if not mime.startswith("image/"):
        raise HTTPException(status_code=400, detail="File must be an image")
    import uuid as _uuid
    ext = (file.filename or "avatar.png").split(".")[-1][:8]
    prefix = f"avatars/bots/{bot_id}" if bot_id else f"avatars/users/{user_id}"
    path = f"{prefix}/{_uuid.uuid4().hex[:8]}.{ext}"

    try:
        def _upload():
            try:
                supabase.storage.from_("chatty-uploads").upload(path, data, {"content-type": mime})
                url = supabase.storage.from_("chatty-uploads").get_public_url(path)
            except Exception as bucket_err:
                logger.warning("chatty-uploads upload error: %s, falling back to chatty_assets", bucket_err)
                supabase.storage.from_("chatty_assets").upload(path, data, {"content-type": mime})
                url = supabase.storage.from_("chatty_assets").get_public_url(path)

            if bot_id:
                # Isolate to this bot only!
                b_upd: dict[str, Any] = {"agent_avatar_url": url}
                if display_name:
                    b_upd["agent_display_name"] = display_name
                if role_title:
                    b_upd["agent_role_title"] = role_title
                supabase.table("chatty_bots").update(b_upd).eq("id", bot_id).execute()

                if email:
                    tm_upd: dict[str, Any] = {"avatar_url": url}
                    if display_name:
                        tm_upd["name"] = display_name
                    try:
                        supabase.table("chatty_team_members").update(tm_upd).eq("bot_id", bot_id).eq("email", email).execute()
                    except Exception:
                        pass
            else:
                upd: dict[str, Any] = {"avatar_url": url}
                if display_name:
                    upd["display_name"] = display_name
                supabase.table("users").update(upd).eq("auth_user_id", user_id).execute()

            return url

        url = await run_db(_upload)
        return {"avatar_url": url, "bot_id": bot_id}
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("User photo upload failed: %s", e)
        raise HTTPException(status_code=500, detail="User photo upload failed") from e


@router.post("/api/agent/avatar")
async def upload_agent_avatar(
    file: UploadFile = File(...),
    display_name: str = Form(""),
    role_title: str = Form(""),
    bot_id: Optional[str] = Form(None),
    user: dict[str, Any] = Depends(require_user),
):
    return await upload_user_avatar(
        file=file,
        display_name=display_name,
        role_title=role_title,
        bot_id=bot_id,
        user=user,
    )


@router.post("/api/generate-business")
async def generate_business(
    req: GenerateBusinessRequest,
    user: dict[str, Any] = Depends(require_user),
):
    """AI-generate a business description, support persona instructions, and a
    welcome message from a short hint (business name / URL / one-liner)."""
    res = await run_db(lambda: supabase.table("chatty_bots").select("*").eq("id", req.bot_id).eq(
        "user_id", user["auth_user_id"]).execute())
    if not res.data:
        raise HTTPException(status_code=403, detail="Unauthorized")
    bot = res.data[0]

    # Retrieve real business knowledge and sources for this bot
    sources_summary: list[str] = []
    try:
        src_res = await run_db(lambda: supabase.table("chatty_sources").select("name, type, status").eq("bot_id", req.bot_id).limit(10).execute())
        if src_res.data:
            sources_summary = [f"- {s.get('name')} ({s.get('type')})" for s in src_res.data if s.get("name")]
    except Exception:
        pass

    knowledge_context = ""
    try:
        from plugins import widget_brain
        ctx, _ = await widget_brain.search_knowledge(
            bot_id=req.bot_id,
            owner_user=user,
            bot=bot,
            query="business overview products services what we offer about us",
            translate_query=False,
        )
        if ctx:
            knowledge_context = ctx[:2500]
    except Exception:
        pass

    bot_name = bot.get("name") or "this business"
    is_voice_focused = "voice" in (req.hint or "").lower() or "spoken" in (req.hint or "").lower()

    prompt = (
        f"You are configuring an AI customer representative for '{bot_name}'.\n\n"
        "GROUNDED BUSINESS KNOWLEDGE & PROFILE:\n"
        f"• Business Name: {bot_name}\n"
        f"• Website: {bot.get('website_url') or 'N/A'}\n"
        f"• Existing Description: {bot.get('description') or 'N/A'}\n"
        f"• Current Instructions: {bot.get('system_instructions') or 'N/A'}\n"
        f"• Knowledge Base Sources:\n{chr(10).join(sources_summary) if sources_summary else '• None configured'}\n"
        f"• Key Business Knowledge Facts:\n{knowledge_context or (bot.get('description') or 'General business support')}\n\n"
        f"User Hint: {req.hint or 'Write a warm, natural business welcome message'}\n\n"
        "TASK:\n"
        "Produce a JSON object with EXACTLY these keys:\n"
        '  "welcome_message": The FIRST message visitors hear/read. It must be warmly personalized to this specific '
        f'business name ({bot_name}) and mention what the business actually sells, offers, or helps with based on the knowledgebase above. '
        'Keep it conversational, natural for voice speech, and under 25 words. Never use generic or robotic placeholder text.\n'
        '  "description": A concise 2-3 sentence overview of this business and its offerings based on the knowledgebase.\n'
        '  "system_instructions": Clear support guidelines for this business.\n'
        "Return ONLY raw JSON, no markdown, no commentary."
    )
    try:
        response = await ai_client.chat(
            model=ai_client.resolve_gemini_model(MODEL_NAME),
            messages=[{"role": "user", "content": prompt}],
            fallback_models=[ai_client.resolve_gemini_model(m) for m in GEMINI_FALLBACK_MODELS],
            temperature=0.6,
            max_tokens=1024,
            bot_id=req.bot_id,
            call_type="generate_business",
        )
        raw = (response.choices[0].message.content or "").strip()
        if raw.startswith("```"):
            raw = raw.split("```", 2)[1] if "```" in raw else raw
            raw = raw.replace("json", "", 1).strip() if raw.lower().startswith("json") else raw
        data = json.loads(raw)
        return {
            "description": str(data.get("description", ""))[:2000],
            "system_instructions": str(data.get("system_instructions", ""))[:2000],
            "welcome_message": str(data.get("welcome_message", ""))[:300],
        }
    except Exception:
        logger.exception("generate-business failed")
        raise HTTPException(status_code=502, detail="Could not generate. Please try again.")


@router.get("/api/bots/{bot_id}/byok")
async def get_byok_status(bot_id: str, user: dict[str, Any] = Depends(require_user)):
    """Never returns the decrypted key - only whether one is configured.
    Owner-only by default; a team member needs the 'byok' permission, which
    (unlike most tabs) only the owner can grant - see app.core.permissions."""
    await verify_bot_permission(bot_id, user, "byok")
    res = await run_db(lambda: supabase.table("chatty_bots").select("byok_provider, byok_model, byok_api_key_encrypted, user_id") \
        .eq("id", bot_id).execute())
    if not res.data:
        raise HTTPException(status_code=404, detail="Bot not found")
    row = res.data[0]
    return {
        "provider": row.get("byok_provider"),
        "model": row.get("byok_model"),
        "configured": bool(row.get("byok_api_key_encrypted")),
    }


@router.post("/api/bots/{bot_id}/byok")
async def set_byok(bot_id: str, req: BYOKUpdate, user: dict[str, Any] = Depends(require_user)):
    await verify_bot_permission(bot_id, user, "byok")

    if req.provider and req.provider not in ("openai", "anthropic", "openrouter"):
        raise HTTPException(status_code=400, detail="provider must be openai, anthropic, or openrouter")

    update: dict[str, Any] = {"byok_provider": req.provider or None, "byok_model": (req.model or None)}
    if req.api_key:
        update["byok_api_key_encrypted"] = llm_providers.encrypt_api_key(req.api_key)
    elif not req.provider:
        update["byok_api_key_encrypted"] = None  # clearing BYOK entirely

    await run_db(lambda: supabase.table("chatty_bots").update(update).eq("id", bot_id).execute())
    return {"success": True}


@router.get("/api/bots/{bot_id}/webhooks")
async def dashboard_list_webhooks(bot_id: str, user: dict[str, Any] = Depends(require_user)):
    await verify_bot_permission(bot_id, user, "webhooks")
    res = await run_db(lambda: supabase.table("chatty_webhooks").select(
        "id, url, events, active, created_at"
    ).eq("bot_id", bot_id).order("created_at", desc=True).execute())
    return {"webhooks": res.data or []}


@router.post("/api/bots/{bot_id}/webhooks")
async def dashboard_create_webhook(
    bot_id: str, req: DashboardWebhookCreateRequest, user: dict[str, Any] = Depends(require_user)
):
    await verify_bot_permission(bot_id, user, "webhooks")
    url = (req.url or "").strip()
    if not url.startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="url must be a valid http(s) URL")
    try:
        await assert_safe_url_async(url)
    except UnsafeURLError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid url: {exc}") from exc
    events = [e for e in (req.events or []) if e in notify.WEBHOOK_EVENTS]
    if not events:
        raise HTTPException(
            status_code=400,
            detail=f"events must include at least one of: {', '.join(notify.WEBHOOK_EVENTS)}",
        )
    from app.core.crypto import encrypt_secret
    raw_secret = f"whsec_{secrets.token_hex(24)}"
    encrypted_secret = encrypt_secret(raw_secret)
    row = await run_db(lambda: supabase.table("chatty_webhooks").insert({
        "bot_id": bot_id, "url": url, "events": events, "secret": encrypted_secret, "active": True,
    }).execute())
    result = dict(row.data[0]) if row.data else {"url": url, "events": events}
    result["secret"] = raw_secret
    return result


@router.delete("/api/bots/{bot_id}/webhooks/{webhook_id}")
async def dashboard_delete_webhook(
    bot_id: str, webhook_id: str, user: dict[str, Any] = Depends(require_user)
):
    await verify_bot_permission(bot_id, user, "webhooks")
    res = await run_db(lambda: supabase.table("chatty_webhooks").select("id").eq("id", webhook_id).eq("bot_id", bot_id).execute())
    if not res.data:
        raise HTTPException(status_code=404, detail="Webhook not found")
    await run_db(lambda: supabase.table("chatty_webhooks").delete().eq("id", webhook_id).execute())
    return {"success": True, "deleted_id": webhook_id}


@router.get("/api/capabilities")
async def get_capabilities(user: dict[str, Any] = Depends(require_user)):
    """Report which optional integrations are configured on the backend so the
    UI can gate provider choices."""
    from plugins import notifications as _notify
    from plugins import zoom_integration as _zoom
    return {
        "onesignal_configured": _notify.onesignal_configured(),
        "zoom_configured": _zoom.zoom_configured(),
        "deployment_profile": "managed_supabase",
    }


@router.get("/api/billing/summary")
async def get_billing_summary(user: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
    """Return industrial-standard billing tier, real-time usage quotas, and trial status."""
    from app.core.config import ADMIN_BYPASS_EMAILS
    from app.services.chatty_quota_service import (
        PLAN_QUOTAS,
        check_bot_owner_subscription,
        get_chatty_monthly_usage,
        plan_for,
    )

    auth_id = user.get("auth_user_id") or user.get("id")
    email = (user.get("email") or "").strip().lower()
    is_admin = bool(email in ADMIN_BYPASS_EMAILS or user.get("role") in ("admin", "superadmin"))

    resolved_plan = "chatty_enterprise" if is_admin else plan_for(user)
    plan_limit = None if (is_admin or resolved_plan == "chatty_enterprise") else PLAN_QUOTAS.get(resolved_plan, 10000)

    # Evaluate subscription / trial state
    sub_eval = await check_bot_owner_subscription(user, auth_id)
    sub_status = "active" if is_admin else sub_eval.get("status", "active")
    is_trial = not is_admin and sub_status == "on_trial"
    is_expired = not is_admin and sub_status in ("trial_expired", "subscription_canceled", "payment_failed")

    # Trial days calculation
    trial_start_raw = user.get("trial_started_at") or user.get("created_at")
    days_elapsed = 0
    if trial_start_raw:
        try:
            st = datetime.fromisoformat(str(trial_start_raw).replace("Z", "+00:00"))
            days_elapsed = max(0, (datetime.now(timezone.utc) - st).days)
        except Exception:
            days_elapsed = 0
    days_remaining = max(0, 14 - days_elapsed) if is_trial else (0 if is_expired else 14)

    # Query usage metrics
    used_credits = await get_chatty_monthly_usage(auth_id)

    # Count owned bots
    bots_res = await run_db(lambda: supabase.table("chatty_bots").select("id").eq("user_id", auth_id).execute())
    user_bots = bots_res.data or []
    bots_count = len(user_bots)
    bot_ids = [b["id"] for b in user_bots]

    # Count indexed characters
    total_chars = 0
    if bot_ids:
        try:
            sources_res = await run_db(lambda: supabase.table("chatty_sources").select("char_count").in_("bot_id", bot_ids).execute())
            for s in (sources_res.data or []):
                total_chars += int(s.get("char_count") or 0)
        except Exception:
            pass

    # Count team members
    team_count = 0
    try:
        team_res = await run_db(lambda: supabase.table("chatty_team_members").select("id").eq("owner_id", auth_id).execute())
        team_count = len(team_res.data or [])
    except Exception:
        pass

    # Limits mapping
    bots_limit = None if (is_admin or resolved_plan in ("chatty_business", "chatty_enterprise")) else (3 if resolved_plan == "chatty_hobby" else 6)
    chars_limit = None if (is_admin or resolved_plan == "chatty_enterprise") else (10_000_000 if resolved_plan == "chatty_hobby" else 20_000_000 if resolved_plan == "chatty_standard" else 50_000_000)
    storage_limit_mb = None if (is_admin or resolved_plan == "chatty_enterprise") else (500 if resolved_plan == "chatty_hobby" else 2048 if resolved_plan == "chatty_standard" else 10240)
    team_limit = None if (is_admin or resolved_plan != "chatty_hobby") else 1

    portal_url = None
    if not is_admin:
        cust_id = user.get("lemon_customer_id")
        from app.core.config import LEMON_API_KEY, POLAR_ACCESS_TOKEN
        from app.services.booking.payment_gateways import PaymentGatewaysService
        if POLAR_ACCESS_TOKEN and cust_id:
            portal_url = await PaymentGatewaysService.get_polar_customer_portal(POLAR_ACCESS_TOKEN, cust_id)
        if not portal_url and LEMON_API_KEY and cust_id:
            portal_url = await PaymentGatewaysService.get_lemonsqueezy_customer_portal(LEMON_API_KEY, cust_id)

    return {
        "is_admin": is_admin,
        "plan": resolved_plan,
        "status": sub_status,
        "renews_at": None if is_admin else user.get("subscription_renews_at"),
        "portal_url": portal_url,
        "has_active_subscription": bool(user.get("lemon_subscription_id") or sub_status in ("active", "paid", "on_trial", "trial")),
        "trial": {
            "is_trial": is_trial,
            "is_expired": is_expired,
            "days_total": 14,
            "days_elapsed": days_elapsed,
            "days_remaining": days_remaining,
            "trial_started_at": trial_start_raw,
        },
        "usage": {
            "ai_credits": {
                "used": used_credits,
                "limit": plan_limit,
                "unlimited": is_admin or resolved_plan == "chatty_enterprise",
            },
            "chatbots": {
                "used": bots_count,
                "limit": bots_limit,
                "unlimited": is_admin or resolved_plan in ("chatty_business", "chatty_enterprise"),
            },
            "characters": {
                "used": total_chars,
                "limit": chars_limit,
                "unlimited": is_admin or resolved_plan == "chatty_enterprise",
            },
            "team_members": {
                "used": team_count,
                "limit": team_limit,
                "unlimited": is_admin or resolved_plan != "chatty_hobby",
            },
            "storage_mb": {
                "used": round(total_chars / (1024 * 500), 1),
                "limit": storage_limit_mb,
                "unlimited": is_admin or resolved_plan == "chatty_enterprise",
            },
        },
        "features": {
            "whitelabel": is_admin or resolved_plan in ("chatty_standard", "chatty_business", "chatty_enterprise"),
            "byok": is_admin or resolved_plan in ("chatty_business", "chatty_enterprise"),
            "auto_train": "realtime" if (is_admin or resolved_plan in ("chatty_business", "chatty_enterprise")) else "daily" if resolved_plan == "chatty_standard" else "off",
            "priority_support": is_admin or resolved_plan in ("chatty_business", "chatty_enterprise"),
            "admin_api": is_admin or resolved_plan in ("chatty_business", "chatty_enterprise"),
            "unlimited_teams": is_admin or resolved_plan != "chatty_hobby",
        },
    }


@router.post("/api/billing/cancel-subscription")
async def cancel_user_subscription(
    user: dict[str, Any] = Depends(require_user)
) -> dict[str, Any]:
    """1-Click direct cancellation of active subscription / trial."""
    from app.core.config import ADMIN_BYPASS_EMAILS, LEMON_API_KEY, POLAR_ACCESS_TOKEN
    from app.services.booking.payment_gateways import PaymentGatewaysService
    from app.services import billing_email_service

    email = (user.get("email") or "").strip().lower()
    if email in ADMIN_BYPASS_EMAILS or user.get("role") in ("admin", "superadmin"):
        raise HTTPException(status_code=400, detail="Operator account cannot be cancelled.")

    auth_id = user.get("auth_user_id") or user.get("id")
    sub_id = user.get("lemon_subscription_id")

    cancelled_in_gateway = False
    ends_at: str | None = None

    if POLAR_ACCESS_TOKEN and sub_id:
        res = await PaymentGatewaysService.cancel_polar_subscription(POLAR_ACCESS_TOKEN, sub_id)
        if res.get("success"):
            cancelled_in_gateway = True
            ends_at = res.get("ends_at")
        else:
            logger.warning("Polar.sh cancel API call returned error: %s", res.get("error"))
    if not cancelled_in_gateway and LEMON_API_KEY and sub_id:
        res = await PaymentGatewaysService.cancel_lemonsqueezy_subscription(LEMON_API_KEY, sub_id)
        if res.get("success"):
            cancelled_in_gateway = True
            ends_at = res.get("ends_at")
        else:
            logger.warning("Lemon Squeezy cancel API call returned error: %s", res.get("error"))

    # Update database status to cancelled
    now_iso = datetime.now(timezone.utc).isoformat()
    updates: dict[str, Any] = {
        "subscription_status": "cancelled",
        "updated_at": now_iso,
    }
    if ends_at:
        updates["subscription_renews_at"] = ends_at

    await run_db(lambda: supabase.table("users").update(updates).eq("auth_user_id", auth_id).execute())

    # Send confirmation email
    plan_name = user.get("plan") or "Standard"
    display_name = user.get("display_name") or ""
    if email:
        try:
            asyncio.create_task(
                billing_email_service.send_subscription_cancelled_email(
                    user_id=auth_id,
                    email=email,
                    name=display_name,
                    plan_name=plan_name,
                    ends_at=ends_at or now_iso,
                )
            )
        except Exception as e:
            logger.warning("Failed to queue cancellation email: %s", e)

    return {
        "success": True,
        "status": "cancelled",
        "gateway_synced": cancelled_in_gateway,
        "ends_at": ends_at,
        "message": "Subscription cancelled successfully. You will retain access until the end of the billing period.",
    }

